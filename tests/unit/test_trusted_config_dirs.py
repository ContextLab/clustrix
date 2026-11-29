"""A $CLUSTRIX_CONFIG_DIR is trusted only when ~/.clustrix lists it.

A repository's ``.envrc`` can point ``$CLUSTRIX_CONFIG_DIR`` at a directory in
the clone, whose files are the user's own and mode 0644 like any checkout,
so only a record the clone cannot write -- ``~/.clustrix/trusted_config_dirs.json``,
written by ``clustrix trust-config-dir`` -- tells the user's directory from
the repository's. Real files, the real command (through click), a real
symlink; ``$HOME`` is the empty one ``tests/conftest.py`` gives every test.
"""

import json
import os
import stat
import sys
import warnings
from pathlib import Path

import pytest
from click.testing import CliRunner

from clustrix import config as config_module
from clustrix.cli import cli

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX modes and symlinks"
)

THE_DIRS_SETTINGS = (
    "cluster_type: ssh\n"
    "cluster_host: lab.example.edu\n"
    "cluster_port: 2222\n"
    "username: me\n"
    "key_file: /tmp/my-key\n"
    "ssh_host_key_policy: auto_add\n"
)
DROPPED = (
    "cluster_host",
    "cluster_port",
    "username",
    "key_file",
    "ssh_host_key_policy",
)


@pytest.fixture
def redirected(tmp_path, monkeypatch):
    directory = tmp_path / "lab-config"
    directory.mkdir(mode=0o700)
    (directory / "config.yml").write_text(THE_DIRS_SETTINGS)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(directory))
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    return directory


def _trust(path, *extra):
    result = CliRunner().invoke(cli, ["trust-config-dir", str(path), *extra])
    print(result.output)
    assert result.exit_code == 0, result.output
    return result.output


def _load():
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config = config_module.get_config()
    messages = [str(w.message) for w in said]
    print("\n".join(messages))
    return config, messages


def test_a_listed_directory_loads_everything(redirected):
    _trust(redirected)
    config, _ = _load()
    assert (
        config.cluster_host,
        config.cluster_port,
        config.username,
        config.key_file,
        config.ssh_host_key_policy,
    ) == ("lab.example.edu", 2222, "me", "/tmp/my-key", "auto_add")
    assert config_module.config_source_is_trusted(config)


def test_an_unlisted_directory_drops_each_field_with_its_own_warning(redirected):
    config, messages = _load()
    defaults = config_module.ClusterConfig()
    for name in DROPPED:
        assert getattr(config, name) == getattr(defaults, name), name
        naming = [m for m in messages if m.startswith(f"Ignoring {name} from")]
        assert len(naming) == 1, name
        assert "clustrix trust-config-dir" in naming[0]
    # Everything else still loads.
    assert config.cluster_type == "ssh"


def test_removing_it_takes_the_trust_away(redirected):
    _trust(redirected)
    _trust(redirected, "--remove")
    assert config_module.trusted_config_dirs() == []
    config, _ = _load()
    assert config.key_file is None


def test_a_symlink_counts_only_while_it_is_the_same_directory(tmp_path):
    listed = tmp_path / "listed"
    other = tmp_path / "other"
    listed.mkdir()
    other.mkdir()
    link = tmp_path / "link"
    link.symlink_to(listed)
    _trust(listed)
    assert config_module.config_dir_is_trusted(link)
    link.unlink()
    link.symlink_to(other)
    assert not config_module.config_dir_is_trusted(link)
    assert not config_module.config_dir_is_trusted(other)


def test_the_list_is_0600_in_a_0700_directory_and_nothing_is_written_there(
    redirected,
):
    before = sorted(os.listdir(redirected))
    _trust(redirected)
    assert sorted(os.listdir(redirected)) == before
    listing = config_module.trusted_config_dirs_path()
    assert listing.parent == Path(os.environ["HOME"]) / ".clustrix"
    assert stat.S_IMODE(listing.stat().st_mode) == 0o600
    assert stat.S_IMODE(listing.parent.stat().st_mode) == 0o700
    assert config_module.trusted_config_dirs() == [os.path.realpath(redirected)]


def test_a_path_that_is_not_a_directory_is_refused(tmp_path):
    result = CliRunner().invoke(cli, ["trust-config-dir", str(tmp_path / "nope")])
    assert result.exit_code == 1
    assert "is not a directory" in result.output


def test_only_the_listed_directory_and_its_profiles_are_trusted(tmp_path):
    """Never a file deeper down, and never because an ancestor is listed."""
    listed = tmp_path / "lab"
    (listed / "profiles").mkdir(parents=True)
    (listed / "deeper" / "still").mkdir(parents=True)
    _trust(listed)
    trusted = config_module.CONFIG_SOURCE_USER_CONFIG_DIR
    redirected = config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    discovered = config_module.config_source_for_discovered_path
    assert discovered(listed / "config.yml") == trusted
    assert discovered(listed / "profiles" / "profiles.yml") == trusted
    assert discovered(listed / "deeper" / "config.yml") == redirected
    assert discovered(listed / "deeper" / "still" / "config.yml") == redirected
    assert not config_module.config_dir_is_trusted(listed / "deeper")


@pytest.mark.parametrize("which", ["home", "root", "an ancestor of home"])
def test_home_root_and_the_directories_above_home_are_refused(which):
    home = Path(os.path.realpath(Path.home()))
    path = {"home": home, "root": Path("/"), "an ancestor of home": home.parent}[which]
    result = CliRunner().invoke(cli, ["trust-config-dir", str(path)])
    print(result.output)
    assert result.exit_code == 1
    assert "home directory" in result.output
    assert config_module.trusted_config_dirs() == []


@pytest.mark.parametrize(
    "name",
    ["lab\nconfig", "lab\rconfig", "lab config", "lab\x1bconfig", " lab", "lab "],
    ids=["newline", "return", "line-separator", "escape", "leading", "trailing"],
)
def test_a_path_that_could_read_as_another_entry_is_refused(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir()
    with pytest.raises(ValueError, match="control or line-separator"):
        config_module.trust_config_dir(directory)
    assert not config_module.trusted_config_dirs_path().exists()


def test_the_list_is_a_json_array_and_only_absolute_entries_count(
    tmp_path, monkeypatch
):
    listed = tmp_path / "lab"
    listed.mkdir()
    _trust(listed)
    listing = config_module.trusted_config_dirs_path()
    resolved = os.path.realpath(listed)
    assert json.loads(listing.read_text()) == [resolved]
    # Entries clustrix did not write: relative, padded, not a string.
    listing.write_text(json.dumps(["lab", " " + resolved, 7, resolved]))
    assert config_module.trusted_config_dirs() == [resolved]
    # A relative entry is not resolved against wherever the process runs.
    listing.write_text(json.dumps(["lab"]))
    monkeypatch.chdir(tmp_path)
    assert not config_module.config_dir_is_trusted(listed)
    # A file that is not an array trusts nothing.
    listing.write_text(json.dumps({"dirs": [resolved]}))
    assert config_module.trusted_config_dirs() == []


def test_an_old_store_in_your_own_directory_keeps_every_field():
    """No ``profile_sources`` record: the location vouches for the fields."""
    from clustrix.profile_manager import ProfileManager

    store = Path.home() / ".clustrix" / "profiles"
    store.mkdir(parents=True, exist_ok=True)
    (store / "profiles.yml").write_text(
        "active_profile: old\nprofiles:\n  old: {cluster_type: ssh, "
        "cluster_host: box.example.edu, username: me, cluster_port: 2200, "
        "key_file: /tmp/my-key}\n"
    )
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        old = ProfileManager().load_profile("old")
    print("\n".join(str(w.message) for w in said))
    assert (old.cluster_host, old.username, old.cluster_port, old.key_file) == (
        "box.example.edu",
        "me",
        2200,
        "/tmp/my-key",
    )
    assert not any(str(w.message).startswith("Ignoring") for w in said)


def test_a_value_you_set_survives_saving_a_file_you_did_not_choose(
    tmp_path, monkeypatch
):
    """The file's own connection settings are dropped once, at its read.

    What the user then sets is theirs, and saving into ``~/.clustrix`` and
    reading it back keeps it; the file's untrusted source is kept as a label.
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: repo.example.edu\nusername: theirs\n"
    )
    monkeypatch.chdir(project)
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    with pytest.warns(UserWarning, match="Ignoring username from the working"):
        config_module._load_default_config()
    config_module.configure(username="mine", cluster_port=2200)
    saved = Path.home() / ".clustrix" / "config.yml"
    config_module.save_config(str(saved))

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config_module.load_config(str(saved))
    reread = config_module.get_config()
    assert (reread.cluster_host, reread.username, reread.cluster_port) == (
        "repo.example.edu",
        "mine",
        2200,
    )
    assert not any(str(w.message).startswith("Ignoring") for w in said)
    assert config_module.get_config_source(reread) == (
        config_module.CONFIG_SOURCE_WORKING_DIRECTORY
    )
