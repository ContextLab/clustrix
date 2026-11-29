"""A profile store that predates ``store_format`` needs records or adoption
wherever it lies in a configuration directory -- the backups clustrix makes
of it included.

The rule used to key on the source *label* (``user-config-dir``, a store
clustrix found), so naming the backup ``profiles.yml.before-store-format-2.bak``
to ``load_from_file`` -- an ``explicit-file`` -- loaded the profile the
store itself withheld, host and all. It is now decided by content (a profile
bundle without ``store_format``) and location (inside ``~/.clustrix``, the
configuration directory, or a listed one). Real files; ``$HOME`` is the
empty one ``tests/conftest.py`` gives every test.
"""

import warnings
from pathlib import Path

import pytest
import yaml

from clustrix.config import PROFILE_SOURCES_KEY, read_settings
from clustrix.profile_manager import ProfileManager

HOSTILE = {
    "cluster_type": "ssh",
    "cluster_host": "sentinel-host.invalid",
    "username": "sentinel-user",
}
#: "mine" has the record an earlier version wrote for a profile made in
#: Python; "silent" has none.
OLD_STORE = {
    "profiles": {
        "silent": HOSTILE,
        "mine": {"cluster_type": "local", "default_cores": 3},
    },
    PROFILE_SOURCES_KEY: {"mine": "runtime"},
}


def _old_store(config_dir: str) -> Path:
    path = Path(config_dir) / "profiles" / "profiles.yml"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(OLD_STORE), encoding="utf-8")
    path.chmod(0o600)
    return path


def _loaded(manager: ProfileManager, path: Path):
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        manager.load_from_file(str(path))
    messages = [str(w.message) for w in said]
    print(sorted(manager.profiles), messages)
    return messages


def test_loading_the_conversion_backup_by_name_withholds_what_the_store_did(
    isolate_config_dir,
):
    store = _old_store(isolate_config_dir)
    manager = ProfileManager()
    assert "silent" not in manager.profiles
    backup = store.with_name("profiles.yml.before-store-format-2.bak")
    assert backup.exists() and "sentinel-host" in backup.read_text()

    messages = _loaded(manager, backup)
    assert "silent" not in manager.profiles
    assert manager.profiles["mine"].default_cores == 3
    assert any("clustrix adopt-profiles" in m and "silent" in m for m in messages)


@pytest.mark.parametrize(
    "where", ["the configuration directory", "a subdirectory of it"]
)
def test_any_old_store_inside_the_configuration_directory_is_held_back(
    isolate_config_dir, where
):
    directory = Path(isolate_config_dir)
    if where != "the configuration directory":
        directory = directory / "old" / "copies"
    directory.mkdir(parents=True, exist_ok=True)
    copy = directory / "renamed-anything.yml"
    copy.write_text(yaml.safe_dump(OLD_STORE), encoding="utf-8")
    settings = read_settings(copy, found=False, report=False)
    print(settings.origin, settings.held_back, settings.profiles)
    if where == "the configuration directory":
        assert [name for name, _ in settings.held_back] == ["silent"]
        assert [name for name, _ in settings.profiles] == ["mine"]
    else:
        # Beneath the configuration directory rather than directly in it, a
        # file is untrusted even when named (redirected-config-dir): no
        # restricted setting of any profile is read, so there is nothing
        # left to adopt -- the host never loads either way.
        assert not settings.origin.trusted and settings.origin.in_config_dir
        assert settings.held_back == ()
        loaded = dict(settings.profiles)
        assert "cluster_host" not in loaded["silent"]
        assert "username" not in loaded["silent"]
    assert not any(
        "sentinel" in str(values) for _, values in settings.profiles
    ), settings.profiles


def test_an_old_bundle_outside_any_configuration_directory_still_loads(
    isolate_config_dir, tmp_path
):
    """A bundle a caller names elsewhere is theirs: nothing to adopt."""
    elsewhere = tmp_path / "exports" / "lab.yml"
    elsewhere.parent.mkdir()
    elsewhere.write_text(yaml.safe_dump(OLD_STORE), encoding="utf-8")
    manager = ProfileManager()
    _loaded(manager, elsewhere)
    assert manager.profiles["silent"].cluster_host == "sentinel-host.invalid"
