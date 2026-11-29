"""Stores and files an earlier development version left provenance records in.

That version wrote ``profile_sources`` (and, per entry,
``settings_checked_at_read``) into the profile store, and ``config_sources``
into a flat configuration file, so a profile a repository supplied stayed
refused after being copied into ``~/.clustrix``. This clustrix removes what
an untrusted source set when the file is read and writes no records, so a
record found now is applied once:

* none, or ``unrecorded-provenance``: the profile is the user's own save and
  is kept whole (a store holding records for others names its restricted
  settings in a warning);
* an untrusted source and the checked mark: that version had already dropped
  everything but the host, so the host goes;
* an untrusted source without the mark (or a record nobody recognises): every
  setting only a trusted source may set goes;

and a profile store in a trusted location is then rewritten without records.
None of these records was in a release: 0.1.x has no profile store.
"""

import logging
import warnings
from pathlib import Path

import yaml

from clustrix.config import (
    CHECKED_AT_READ_KEY,
    CONFIG_SOURCES_KEY,
    PROFILE_SOURCES_KEY,
    SETTINGS_ONLY_A_TRUSTED_SOURCE,
    get_config,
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


def _store(config_dir: str, document: dict) -> Path:
    path = Path(config_dir) / "profiles" / "profiles.yml"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    path.chmod(0o600)
    return path


def _restored(caplog):
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        with caplog.at_level(logging.WARNING, logger="clustrix.profile_manager"):
            manager = ProfileManager()
    messages = [str(w.message) for w in said] + [r.getMessage() for r in caplog.records]
    print("\n".join(messages))
    return manager, messages


def test_a_store_with_records_is_applied_once_and_rewritten_without_them(
    isolate_config_dir, caplog
):
    path = _store(
        isolate_config_dir,
        {
            "active_profile": "mine",
            "profiles": {
                "checked": dict(HOSTILE),
                "unchecked": dict(HOSTILE),
                "unrecognised": dict(HOSTILE),
                "trusted": dict(HOSTILE, cluster_host="mine.example.edu"),
                "mine": dict(HOSTILE, cluster_host="also-mine.example.edu"),
            },
            PROFILE_SOURCES_KEY: {
                "checked": "working-directory",
                "unchecked": "redirected-config-dir",
                "unrecognised": "not-a-source",
                "trusted": "runtime",
                "mine": "unrecorded-provenance",
            },
            CHECKED_AT_READ_KEY: {"checked": True},
        },
    )

    manager, messages = _restored(caplog)
    profiles = manager.profiles

    # Checked: only the host was left of the untrusted source's settings.
    assert profiles["checked"].cluster_host is None
    assert profiles["checked"].username == "sentinel-user"
    assert any("Ignoring cluster_host" in m for m in messages)
    # Unchecked, and a record nobody recognises: every restricted setting.
    for name in ("unchecked", "unrecognised"):
        for field in ("cluster_host", "username", "key_file"):
            assert not getattr(profiles[name], field), (name, field)
        assert profiles[name].default_partition == "gpu"
    # Trusted, and "I do not know": kept whole, the second named in a warning.
    assert profiles["trusted"].cluster_host == "mine.example.edu"
    assert profiles["mine"].cluster_host == "also-mine.example.edu"
    assert profiles["mine"].key_file == "/sentinel/key"
    assert any("holds no record" in m and "mine: " in m for m in messages)

    # Rewritten without records, holding exactly what was read.
    rewritten = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(rewritten) == {"active_profile", "profiles"}
    assert "sentinel-host.invalid" not in path.read_text(encoding="utf-8")
    assert rewritten["profiles"]["mine"]["cluster_host"] == "also-mine.example.edu"

    # Once: the next session reads an ordinary store and says nothing.
    caplog.clear()
    again, messages = _restored(caplog)
    assert messages == []
    assert again.profiles["mine"].cluster_host == "also-mine.example.edu"
    assert again.profiles["checked"].cluster_host is None


def test_a_store_without_records_is_this_releases_and_is_left_alone(
    isolate_config_dir, caplog
):
    path = _store(
        isolate_config_dir,
        {"active_profile": "lab", "profiles": {"lab": dict(HOSTILE)}},
    )
    before = path.read_bytes()

    manager, messages = _restored(caplog)

    assert manager.profiles["lab"].cluster_host == "sentinel-host.invalid"
    assert messages == []
    assert path.read_bytes() == before


def test_saving_writes_no_record(isolate_config_dir):
    manager = ProfileManager()
    manager.create_profile("lab", get_config())
    text = manager.store_path.read_text(encoding="utf-8")
    for key in (PROFILE_SOURCES_KEY, CHECKED_AT_READ_KEY, CONFIG_SOURCES_KEY):
        assert key not in text


def test_a_flat_file_record_is_applied_at_every_read_and_never_passed_on(tmp_path):
    """A flat file is the user's to edit (comments and all), so it is not
    rewritten; the rule is the same at every read."""
    for checked, gone in ((True, {"cluster_host"}), (False, None)):
        path = tmp_path / f"config-{checked}.yml"
        document = dict(HOSTILE, **{CONFIG_SOURCES_KEY: "working-directory"})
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
        dropped = {f for f in ("cluster_host", "username", "key_file") if f not in held}
        if gone is None:
            assert set(SETTINGS_ONLY_A_TRUSTED_SOURCE).isdisjoint(held)
        else:
            assert dropped == gone
        assert held["default_partition"] == "gpu"
        assert path.read_bytes() == before
