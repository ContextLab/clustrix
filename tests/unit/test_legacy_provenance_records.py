"""Profile stores and files an earlier development version of clustrix wrote.

That version wrote ``profile_sources`` (and, per entry,
``settings_checked_at_read``) into the profile store and ``config_sources``
into a flat configuration file, so that a profile a repository supplied
stayed refused after a mutator copied it into ``~/.clustrix``; a store older
still records nothing at all. This clustrix removes what an untrusted source
set when the file is read, so a record found now is applied once:

* an untrusted source and the checked mark: that version had already dropped
  everything but the host, so the host goes;
* an untrusted source without the mark, or a record nobody recognises: every
  setting only a trusted source may set goes;
* ``unrecorded-provenance``, or -- in a store in the configuration directory
  that predates ``store_format`` -- no record at all: nobody knows who put the
  profile there, so it is *withheld*: it loads without those settings until
  ``clustrix adopt-profiles`` confirms it, and every rewrite and save keeps
  its entry and its marker until then.

A trusted store is then rewritten in this clustrix's format, after a backup;
not when part of it cannot be read.
"""

import logging
import os
import stat
import warnings
from pathlib import Path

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
from clustrix.profile_manager import ProfileManager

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


def _store(config_dir: str, document: dict) -> Path:
    path = Path(config_dir) / "profiles" / "profiles.yml"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    path.chmod(0o600)
    return path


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


def _withheld(config: ClusterConfig) -> bool:
    defaults = ClusterConfig()
    return all(getattr(config, f) == getattr(defaults, f) for f in RESTRICTED)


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
                "unknown": "unrecorded-provenance",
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
        assert _withheld(profiles[name]), name
        assert profiles[name].default_partition == "gpu"
    # A trusted record: kept whole.
    assert profiles["trusted"].cluster_host == "mine.example.edu"
    # "Nobody knows", and no record at all in an old store: withheld.
    for name in ("unknown", "silent"):
        assert _withheld(profiles[name]), name
        assert profiles[name].default_partition == "gpu"
    named = [m for m in messages if COMMAND in m]
    assert len(named) == 1 and "silent" in named[0] and "unknown" in named[0]

    # Rewritten in this format, after a backup; the withheld entries are as
    # they were and still marked, the others as they were read.
    backup = path.with_name("profiles.yml.before-store-format-2.bak")
    assert backup.exists() and stat.S_IMODE(os.stat(backup).st_mode) == 0o600
    assert "sentinel-user" in backup.read_text(encoding="utf-8")
    rewritten = _on_disk(path)
    print(rewritten)
    assert rewritten[STORE_FORMAT_KEY] == STORE_FORMAT
    assert rewritten[PROFILE_SOURCES_KEY] == {
        "unknown": "unrecorded-provenance",
        "silent": "unrecorded-provenance",
    }
    assert CHECKED_AT_READ_KEY not in rewritten
    assert rewritten["profiles"]["unknown"]["cluster_host"] == "also-mine.example.edu"
    for name in ("unchecked", "unrecognised"):
        entry = rewritten["profiles"][name]
        assert not set(RESTRICTED + ("ssh_port",)) & {
            k for k, v in entry.items() if v not in (None, 22)
        }, entry


def test_the_marker_survives_restarts_and_saves_until_adoption(
    isolate_config_dir, caplog
):
    path = _store(
        isolate_config_dir,
        {
            "active_profile": "unknown",
            "profiles": {"unknown": dict(HOSTILE), "other": {"cluster_type": "local"}},
            PROFILE_SOURCES_KEY: {"unknown": "unrecorded-provenance"},
        },
    )
    manager, _ = _restored(caplog)
    assert _withheld(manager.profiles["unknown"])
    # "other" has no record in a store that predates the format: withheld too.
    # A save of an unrelated change keeps both entries and their markers.
    manager.create_profile("new", ClusterConfig(cluster_type="local"))
    saved = _on_disk(path)
    assert saved[PROFILE_SOURCES_KEY] == {
        "unknown": "unrecorded-provenance",
        "other": "unrecorded-provenance",
    }
    assert saved["profiles"]["unknown"]["cluster_host"] == "sentinel-host.invalid"

    again, messages = _restored(caplog)
    assert _withheld(again.profiles["unknown"])
    assert any(COMMAND in m for m in messages)

    assert "Adopted 2 profile(s): other, unknown" in _adopt()  # file order
    assert path.with_name("profiles.yml.before-adoption.bak").exists()
    adopted = _on_disk(path)
    assert PROFILE_SOURCES_KEY not in adopted
    assert adopted[STORE_FORMAT_KEY] == STORE_FORMAT

    confirmed, messages = _restored(caplog)
    assert confirmed.profiles["unknown"].cluster_host == "sentinel-host.invalid"
    assert confirmed.profiles["unknown"].key_file == "/sentinel/key"
    assert messages == []
    assert "Nothing to adopt" in _adopt()


def test_a_legacy_store_without_any_record_is_withheld_until_adopted(
    isolate_config_dir, caplog
):
    path = _store(
        isolate_config_dir,
        {"active_profile": "lab", "profiles": {"lab": dict(HOSTILE)}},
    )
    manager, messages = _restored(caplog)
    assert _withheld(manager.profiles["lab"])
    assert any(COMMAND in m for m in messages)
    assert _on_disk(path)[PROFILE_SOURCES_KEY] == {"lab": "unrecorded-provenance"}

    _adopt()
    confirmed, messages = _restored(caplog)
    assert confirmed.profiles["lab"].cluster_host == "sentinel-host.invalid"
    assert messages == []


def test_editing_a_withheld_profile_makes_it_what_you_typed(isolate_config_dir, caplog):
    """Changing it is not confirming the withheld values -- they are not in
    it -- so what is saved is the profile as edited, unmarked."""
    path = _store(
        isolate_config_dir,
        {
            "profiles": {"lab": dict(HOSTILE)},
            PROFILE_SOURCES_KEY: {"lab": "unrecorded-provenance"},
        },
    )
    manager, _ = _restored(caplog)
    edited = ClusterConfig(**{**manager.profiles["lab"].__dict__})
    edited.cluster_host = "typed.example.edu"
    manager.save_profile("lab", edited)
    saved = _on_disk(path)
    assert PROFILE_SOURCES_KEY not in saved
    assert saved["profiles"]["lab"]["cluster_host"] == "typed.example.edu"
    assert "sentinel-user" not in path.read_text(encoding="utf-8")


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


def test_a_store_with_an_unreadable_entry_is_backed_up_and_not_rewritten(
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

    assert _withheld(manager.profiles["lab"])
    assert any("could not be read" in m for m in messages)
    assert path.read_bytes() == before
    backup = path.with_name("profiles.yml.before-store-format-2.bak")
    assert backup.read_bytes() == before
    assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600


def test_saving_writes_the_format_and_no_record(isolate_config_dir):
    manager = ProfileManager()
    manager.create_profile("lab", ClusterConfig(cluster_type="local"))
    saved = _on_disk(manager.store_path)
    assert saved[STORE_FORMAT_KEY] == STORE_FORMAT
    for key in (PROFILE_SOURCES_KEY, CHECKED_AT_READ_KEY, CONFIG_SOURCES_KEY):
        assert key not in saved


def test_a_flat_file_record_is_applied_at_every_read_and_never_passed_on(tmp_path):
    """A flat file is the user's to edit (comments and all), so it is not
    rewritten; the rule is the same at every read."""
    for checked in (True, False):
        path = tmp_path / f"config-{checked}.yml"
        document = dict(
            HOSTILE, ssh_port=2222, **{CONFIG_SOURCES_KEY: "working-directory"}
        )
        if checked:
            document[CHECKED_AT_READ_KEY] = True
        path.write_text(yaml.safe_dump(document), encoding="utf-8")
        before = path.read_bytes()

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            settings = read_settings(str(path), found=False)

        held = settings.document
        print(checked, held)
        assert settings.had_records
        assert CONFIG_SOURCES_KEY not in held and CHECKED_AT_READ_KEY not in held
        if checked:
            assert "cluster_host" not in held
            assert held["username"] == "sentinel-user"
        else:
            assert not {
                k
                for k, v in held.items()
                if k in SETTINGS_ONLY_A_TRUSTED_SOURCE or k == "ssh_port"
                if v is not None
            }
        assert held["default_partition"] == "gpu"
        assert path.read_bytes() == before
