"""Profile stores and files an earlier development version of clustrix wrote.

That version wrote ``profile_sources`` (and, per entry,
``settings_checked_at_read``) into the profile store and ``config_sources``
into a flat configuration file or an entry; a store older still records
nothing at all. ``clustrix.config.effective_trust`` is the one decision
about each entry, the most restrictive record winning:

* an untrusted source and the checked mark: that version had already dropped
  everything but the host, so the host goes;
* an untrusted source without the mark, or a record nobody recognises: every
  setting only a trusted source may set goes;
* ``unrecorded-provenance``, or -- in a store in the configuration directory
  that predates ``store_format`` -- no record at all: nobody knows who put the
  profile there, so it is *withheld*: not loaded, kept in the file as it is
  and still marked by every save, until ``clustrix adopt-profiles``
  confirms it. No mutator may take its name; ``remove_profile`` discards it.

A trusted store is then rewritten in this clustrix's format, after a backup;
not when part of it cannot be read.
"""

import logging
import os
import sys
import stat
import warnings
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from clustrix.cli import cli
from clustrix.config import (
    CHECKED_AT_READ_KEY,
    CONFIG_SOURCES_KEY,
    PROFILE_SOURCES_KEY,
    SETTINGS_ONLY_A_TRUSTED_SOURCE,
    STORE_FORMAT,
    STORE_FORMAT_KEY,
    ClusterConfig,
    read_settings,
)
from clustrix.profile_manager import ProfileManager, adopt_profile_store

#: What a profile a repository supplied held under the old model.
HOSTILE = {
    "cluster_type": "ssh",
    "cluster_host": "sentinel-host.invalid",
    "username": "sentinel-user",
    "key_file": "/sentinel/key",
    "default_partition": "gpu",
}
RESTRICTED = ("cluster_host", "username", "key_file", "cluster_port")
COMMAND = "clustrix adopt-profiles"
MARKED = "unrecorded-provenance"


def _store(config_dir: str, document: dict) -> Path:
    path = Path(config_dir) / "profiles" / "profiles.yml"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    path.chmod(0o600)
    return path


def _withheld_store(config_dir: str) -> Path:
    """A store with one withheld profile and one recorded as trusted."""
    return _store(
        config_dir,
        {
            "active_profile": "mine",
            "profiles": {
                "lab": dict(HOSTILE),
                "mine": {"cluster_type": "local", "default_cores": 3},
            },
            PROFILE_SOURCES_KEY: {"lab": MARKED, "mine": "runtime"},
        },
    )


def _on_disk(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _restored(caplog):
    caplog.clear()
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        with caplog.at_level(logging.WARNING, logger="clustrix.profile_manager"):
            manager = ProfileManager()
    messages = [str(w.message) for w in said] + [r.getMessage() for r in caplog.records]
    print("\n".join(messages))
    return manager, messages


def _lost_restricted(config: ClusterConfig) -> bool:
    defaults = ClusterConfig()
    return all(getattr(config, f) == getattr(defaults, f) for f in RESTRICTED)


def _still_withheld(path: Path, name: str) -> None:
    on_disk = _on_disk(path)
    print(on_disk)
    assert on_disk[PROFILE_SOURCES_KEY][name] == MARKED
    assert on_disk["profiles"][name]["cluster_host"] == "sentinel-host.invalid"


def _adopt() -> str:
    result = CliRunner().invoke(cli, ["adopt-profiles"])
    print(result.output)
    assert result.exit_code == 0, result.output
    return result.output


def test_a_store_with_records_applies_each_and_withholds_the_unknown(
    isolate_config_dir, caplog
):
    path = _store(
        isolate_config_dir,
        {
            "active_profile": "unknown",
            "profiles": {
                "checked": dict(HOSTILE),
                "unchecked": dict(HOSTILE, ssh_port=2222),
                "unrecognised": dict(HOSTILE),
                "trusted": dict(HOSTILE, cluster_host="mine.example.edu"),
                "unknown": dict(HOSTILE, cluster_host="also-mine.example.edu"),
                "silent": dict(HOSTILE, cluster_host="silent.example.edu"),
            },
            PROFILE_SOURCES_KEY: {
                "checked": "working-directory",
                "unchecked": "redirected-config-dir",
                "unrecognised": "not-a-source",
                "trusted": "runtime",
                "unknown": MARKED,
            },
            CHECKED_AT_READ_KEY: {"checked": True},
        },
    )

    manager, messages = _restored(caplog)
    profiles = manager.profiles

    # Checked: only the host was left of the untrusted source's settings.
    assert profiles["checked"].cluster_host is None
    assert profiles["checked"].username == "sentinel-user"
    # Unchecked (the old name ssh_port included) and unrecognised: all of them.
    for name in ("unchecked", "unrecognised"):
        assert _lost_restricted(profiles[name]), name
        assert profiles[name].default_partition == "gpu"
    assert profiles["trusted"].cluster_host == "mine.example.edu"
    # "Nobody knows", and no record at all in an old store: not loaded.
    assert "unknown" not in profiles and "silent" not in profiles
    assert manager.active_profile in profiles
    named = [m for m in messages if COMMAND in m]
    assert len(named) == 1 and "silent" in named[0] and "unknown" in named[0]

    # Rewritten in this format, after a backup; the withheld entries are as
    # they were and still marked, the others as they were read.
    backup = path.with_name("profiles.yml.before-store-format-2.bak")
    assert backup.exists()
    if sys.platform != "win32":  # NTFS does not model 0600
        assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600
    assert "sentinel-user" in backup.read_text(encoding="utf-8")
    rewritten = _on_disk(path)
    print(rewritten)
    assert rewritten[STORE_FORMAT_KEY] == STORE_FORMAT
    assert rewritten[PROFILE_SOURCES_KEY] == {"unknown": MARKED, "silent": MARKED}
    assert CHECKED_AT_READ_KEY not in rewritten
    assert rewritten["profiles"]["unknown"]["cluster_host"] == "also-mine.example.edu"
    assert rewritten["profiles"]["silent"]["cluster_host"] == "silent.example.edu"
    for name in ("unchecked", "unrecognised"):
        entry = rewritten["profiles"][name]
        assert not {
            k for k in RESTRICTED + ("ssh_port",) if entry.get(k) not in (None, 22)
        }, entry


def test_an_entrys_own_untrusted_record_is_kept_through_adoption(
    isolate_config_dir, caplog
):
    """Two records: what each removes is combined. The store's marker
    withholds the profile until adoption; the entry's own record removed
    its restricted settings for good, so adopting cannot give them back."""
    path = _store(
        isolate_config_dir,
        {
            "profiles": {
                "lab": dict(HOSTILE, **{CONFIG_SOURCES_KEY: "working-directory"}),
                "other": {"cluster_type": "local"},
            },
            PROFILE_SOURCES_KEY: {"lab": MARKED, "other": MARKED},
        },
    )
    manager, messages = _restored(caplog)
    assert "lab" not in manager.profiles
    assert any(COMMAND in m and "lab" in m for m in messages)

    assert adopt_profile_store() == ["lab", "other"]
    confirmed, _ = _restored(caplog)
    assert _lost_restricted(confirmed.profiles["lab"])
    # What the adoption wrote is the entry as read, the untrusted settings gone.
    assert "sentinel" not in path.read_text(encoding="utf-8")


def test_an_entry_cannot_vouch_for_itself(isolate_config_dir, caplog):
    """A record written inside the entry it describes only lowers trust: a
    legacy store entry saying ``config_sources: runtime`` still needs
    adoption."""
    path = _store(
        isolate_config_dir,
        {"profiles": {"lab": dict(HOSTILE, **{CONFIG_SOURCES_KEY: "runtime"})}},
    )
    manager, messages = _restored(caplog)
    assert "lab" not in manager.profiles
    assert any(COMMAND in m and "lab" in m for m in messages)
    _still_withheld(path, "lab")


def test_a_marker_and_a_checked_untrusted_record_drop_everything_until_adoption(
    isolate_config_dir, caplog
):
    """Not a total order: "needs adoption" and "an untrusted source, host
    dropped" are different removals, and both apply. Until adoption every
    restricted setting is withheld and the command is named; after it, the
    host the record removed stays removed."""
    path = _store(
        isolate_config_dir,
        {
            "profiles": {
                "lab": dict(
                    HOSTILE,
                    **{
                        CONFIG_SOURCES_KEY: "working-directory",
                        CHECKED_AT_READ_KEY: True,
                    },
                )
            },
            PROFILE_SOURCES_KEY: {"lab": MARKED},
        },
    )
    manager, messages = _restored(caplog)
    assert "lab" not in manager.profiles
    assert any(COMMAND in m and "lab" in m for m in messages)
    assert "sentinel-host" not in path.read_text(encoding="utf-8")

    assert adopt_profile_store() == ["lab"]
    confirmed, _ = _restored(caplog)
    assert confirmed.profiles["lab"].cluster_host is None
    assert confirmed.profiles["lab"].username == "sentinel-user"


def test_the_marker_survives_restarts_and_saves_until_adoption(
    isolate_config_dir, caplog
):
    path = _withheld_store(isolate_config_dir)
    manager, _ = _restored(caplog)
    assert "lab" not in manager.profiles
    manager.create_profile("new", ClusterConfig(cluster_type="local"))
    manager.set_active_profile("mine")
    _still_withheld(path, "lab")

    again, messages = _restored(caplog)
    assert "lab" not in again.profiles
    assert any(COMMAND in m for m in messages)

    assert "Adopted 1 profile(s): lab" in _adopt()
    assert path.with_name("profiles.yml.before-adoption.bak").exists()
    adopted = _on_disk(path)
    assert PROFILE_SOURCES_KEY not in adopted
    assert adopted[STORE_FORMAT_KEY] == STORE_FORMAT

    confirmed, messages = _restored(caplog)
    assert confirmed.profiles["lab"].cluster_host == "sentinel-host.invalid"
    assert confirmed.profiles["lab"].key_file == "/sentinel/key"
    assert confirmed.profiles["new"].cluster_type == "local"
    assert messages == []
    assert "Nothing to adopt" in _adopt()


def test_an_adoption_by_another_session_is_not_undone_by_this_ones_save(
    isolate_config_dir, caplog
):
    path = _withheld_store(isolate_config_dir)
    open_session, _ = _restored(caplog)
    adopt_profile_store()

    open_session.create_profile("new", ClusterConfig(cluster_type="local"))

    on_disk = _on_disk(path)
    print(on_disk)
    assert PROFILE_SOURCES_KEY not in on_disk
    assert on_disk["profiles"]["lab"]["cluster_host"] == "sentinel-host.invalid"
    assert open_session.profiles["lab"].cluster_host == "sentinel-host.invalid"


def test_a_store_of_only_withheld_profiles_shows_the_templates_and_keeps_them(
    isolate_config_dir, caplog
):
    """Not "contains no profiles", not set aside: the templates stand, minus
    any whose name a withheld profile holds."""
    path = _store(
        isolate_config_dir,
        {"profiles": {"SLURM cluster": dict(HOSTILE, cluster_type="slurm")}},
    )
    manager, messages = _restored(caplog)
    assert "SLURM cluster" not in manager.profiles
    assert "Local (all CPUs)" in manager.profiles
    assert not any("could not" in m.lower() for m in messages)
    _still_withheld(path, "SLURM cluster")

    again, _ = _restored(caplog)
    assert "SLURM cluster" not in again.profiles
    _still_withheld(path, "SLURM cluster")
    assert not list(path.parent.glob("*.unreadable-*"))

    _adopt()
    confirmed, _ = _restored(caplog)
    assert confirmed.profiles["SLURM cluster"].cluster_host == "sentinel-host.invalid"


def test_no_mutator_takes_a_withheld_profiles_name(
    isolate_config_dir, caplog, tmp_path
):
    path = _withheld_store(isolate_config_dir)
    manager, _ = _restored(caplog)
    plain = ClusterConfig(cluster_type="local")

    for attempt in (
        lambda: manager.create_profile("lab", plain),
        lambda: manager.save_profile("lab", plain),
        lambda: manager.rename_profile("mine", "lab"),
        lambda: manager.rename_profile("lab", "elsewhere"),
    ):
        with pytest.raises(ValueError, match=COMMAND) as refused:
            attempt()
        print(refused.value)
    assert "lab" not in manager.profiles and "elsewhere" not in manager.profiles

    # Names made up by clustrix step around it: written by another session,
    # a withheld "mine (copy)" (its marker is what a save writes).
    on_disk = _on_disk(path)
    on_disk[PROFILE_SOURCES_KEY]["mine (copy)"] = MARKED
    on_disk["profiles"]["mine (copy)"] = dict(HOSTILE)
    path.write_text(yaml.safe_dump(on_disk), encoding="utf-8")
    assert manager.clone_profile("mine") == "mine (copy) 1"

    imported = tmp_path / "lab.yml"
    imported.write_text(yaml.safe_dump({"cluster_type": "local"}), encoding="utf-8")
    assert manager.import_profile(str(imported)) == "lab (1)"

    _still_withheld(path, "lab")
    _still_withheld(path, "mine (copy)")


def test_removing_a_withheld_profile_discards_it_unread(isolate_config_dir, caplog):
    path = _withheld_store(isolate_config_dir)
    manager, _ = _restored(caplog)
    manager.create_profile("second", ClusterConfig(cluster_type="local"))
    manager.remove_profile("lab")
    on_disk = _on_disk(path)
    print(on_disk)
    assert "lab" not in on_disk["profiles"]
    assert PROFILE_SOURCES_KEY not in on_disk
    assert "mine" in on_disk["profiles"]
    with pytest.raises(ValueError, match="does not exist"):
        manager.remove_profile("lab")


def test_an_export_holds_no_withheld_profile(isolate_config_dir, caplog, tmp_path):
    _withheld_store(isolate_config_dir)
    manager, _ = _restored(caplog)
    exported = tmp_path / "exported.yml"
    manager.save_to_file(str(exported))
    text = exported.read_text(encoding="utf-8")
    print(text)
    assert "sentinel" not in text and MARKED not in text


def test_loading_a_bundle_names_what_it_withholds_and_the_store_keeps_its_own(
    isolate_config_dir, caplog, tmp_path
):
    path = _withheld_store(isolate_config_dir)
    manager, _ = _restored(caplog)
    bundle = tmp_path / "bundle.yml"
    bundle.write_text(
        yaml.safe_dump(
            {
                "profiles": {
                    "theirs": dict(HOSTILE),
                    "plain": {"cluster_type": "local"},
                },
                PROFILE_SOURCES_KEY: {"theirs": MARKED, "plain": "runtime"},
            }
        ),
        encoding="utf-8",
    )
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        manager.load_from_file(str(bundle))
    messages = [str(w.message) for w in said]
    print(messages)
    assert "theirs" not in manager.profiles
    assert any(f"{COMMAND} --store" in m and "theirs" in m for m in messages)

    manager.save_profile("plain", ClusterConfig(cluster_type="local"))
    _still_withheld(path, "lab")
    assert "theirs" not in _on_disk(path)["profiles"]


def test_loading_a_bundle_of_only_withheld_profiles_changes_nothing(
    isolate_config_dir, caplog, tmp_path
):
    """Replacing the profiles with none left the widget's Load with nothing
    to show (an IndexError). The load is refused, naming the command."""
    _withheld_store(isolate_config_dir)
    manager, _ = _restored(caplog)
    before = dict(manager.profiles)
    bundle = tmp_path / "bundle.yml"
    bundle.write_text(
        yaml.safe_dump(
            {
                "profiles": {"theirs": dict(HOSTILE)},
                PROFILE_SOURCES_KEY: {"theirs": MARKED},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=f"{COMMAND} --store") as refused:
        manager.load_from_file(str(bundle))
    print(refused.value)
    assert "theirs" in str(refused.value)
    assert manager.profiles == before


def test_a_store_this_clustrix_wrote_is_left_alone(isolate_config_dir, caplog):
    path = _store(
        isolate_config_dir,
        {
            "active_profile": "lab",
            STORE_FORMAT_KEY: STORE_FORMAT,
            "profiles": {"lab": dict(HOSTILE)},
        },
    )
    before = path.read_bytes()

    manager, messages = _restored(caplog)

    assert manager.profiles["lab"].cluster_host == "sentinel-host.invalid"
    assert messages == []
    assert path.read_bytes() == before


def test_a_store_with_an_unreadable_entry_is_not_rewritten_and_is_kept_whole(
    isolate_config_dir, caplog
):
    path = _store(
        isolate_config_dir,
        {
            "profiles": {"lab": dict(HOSTILE), "broken": "not a mapping"},
            PROFILE_SOURCES_KEY: {"lab": "working-directory"},
        },
    )
    before = path.read_bytes()

    manager, messages = _restored(caplog)

    assert _lost_restricted(manager.profiles["lab"])
    assert any("could not be read" in m for m in messages)
    assert path.read_bytes() == before
    assert not path.with_name("profiles.yml.before-store-format-2.bak").exists()

    # The first save keeps the file, whole and owner-only, beside the new one.
    manager.create_profile("new", ClusterConfig(cluster_type="local"))
    (kept,) = path.parent.glob("profiles.yml.unreadable-*.bak")
    assert kept.read_bytes() == before
    if sys.platform != "win32":  # NTFS does not model 0600
        assert stat.S_IMODE(os.stat(kept).st_mode) == 0o600


def test_saving_writes_the_format_and_no_record(isolate_config_dir):
    manager = ProfileManager()
    manager.create_profile("lab", ClusterConfig(cluster_type="local"))
    saved = _on_disk(manager.store_path)
    assert saved[STORE_FORMAT_KEY] == STORE_FORMAT
    for key in (PROFILE_SOURCES_KEY, CHECKED_AT_READ_KEY, CONFIG_SOURCES_KEY):
        assert key not in saved


@pytest.mark.parametrize("record", ["working-directory", MARKED])
@pytest.mark.parametrize("checked", [True, False])
def test_a_flat_file_record_is_applied_at_every_read_and_never_passed_on(
    tmp_path, record, checked
):
    """A flat file is the user's to edit (comments and all), so it is not
    rewritten; the rule is the same at every read. It has no adoption: an
    ``unrecorded-provenance`` file loses what an untrusted one does, until
    its ``config_sources`` line is deleted."""
    path = tmp_path / "config.yml"
    document = dict(HOSTILE, ssh_port=2222, **{CONFIG_SOURCES_KEY: record})
    if checked:
        document[CHECKED_AT_READ_KEY] = True
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    before = path.read_bytes()

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        settings = read_settings(str(path), found=False)

    held = settings.document
    print(record, checked, held)
    assert settings.had_records
    assert CONFIG_SOURCES_KEY not in held and CHECKED_AT_READ_KEY not in held
    if checked and record != MARKED:
        assert "cluster_host" not in held
        assert held["username"] == "sentinel-user"
    else:
        assert not {
            k
            for k, v in held.items()
            if (k in SETTINGS_ONLY_A_TRUSTED_SOURCE or k == "ssh_port")
            and v is not None
        }
    assert held["default_partition"] == "gpu"
    assert path.read_bytes() == before


def test_the_old_named_shape_applies_its_record_to_each_profile(isolate_config_dir):
    """The old notebook widget wrote ``{name: settings}`` with a top-level
    ``config_sources: {name: source}``. That record is a record -- not a
    profile called ``config_sources`` -- and applies to its profile."""
    path = Path(isolate_config_dir) / "named.yml"
    path.write_text(
        yaml.safe_dump(
            {
                "lab": dict(HOSTILE),
                "mine": dict(HOSTILE, cluster_host="mine.example.edu"),
                CONFIG_SOURCES_KEY: {"lab": "working-directory", "mine": "runtime"},
            }
        ),
        encoding="utf-8",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        settings = read_settings(str(path), found=True)
    profiles = dict(settings.profiles)
    print(settings.shape, profiles)
    assert settings.shape == "named"
    assert set(profiles) == {"lab", "mine"}
    assert not {
        k for k in SETTINGS_ONLY_A_TRUSTED_SOURCE if profiles["lab"].get(k) is not None
    }
    assert profiles["mine"]["cluster_host"] == "mine.example.edu"
