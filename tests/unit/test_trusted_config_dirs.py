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
from dataclasses import asdict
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
    # This asserted the deleted per-object source; the file's origin is what
    # decides now, and it is trusted.
    assert config_module.classify(redirected / "config.yml", found=True).trusted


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

    def discovered(path):
        return config_module.classify(path, found=True).source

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
    """Each entry is the resolved path and the directory's identity.

    The format changed from bare path strings: a bare string, from an older
    clustrix, is ignored with a warning to list it again (tested below).
    """
    listed = tmp_path / "lab"
    listed.mkdir()
    _trust(listed)
    listing = config_module.trusted_config_dirs_path()
    resolved = os.path.realpath(listed)
    st = os.lstat(resolved)
    entry = {"path": resolved, "dev": st.st_dev, "ino": st.st_ino}
    assert json.loads(listing.read_text()) == [entry]
    # Entries clustrix did not write: relative, padded, not a mapping, no
    # identity.
    listing.write_text(
        json.dumps(
            [
                {**entry, "path": "lab"},
                {**entry, "path": " " + resolved},
                7,
                {"path": resolved},
                entry,
            ]
        )
    )
    assert config_module.trusted_config_dirs() == [resolved]
    # A relative entry is not resolved against wherever the process runs.
    listing.write_text(json.dumps([{**entry, "path": "lab"}]))
    monkeypatch.chdir(tmp_path)
    assert not config_module.config_dir_is_trusted(listed)
    # A file that is not an array trusts nothing.
    listing.write_text(json.dumps({"dirs": [entry]}))
    assert config_module.trusted_config_dirs() == []


def test_an_old_store_in_your_own_directory_keeps_every_field_once_adopted():
    """No ``profile_sources`` record and no ``store_format``: nobody knows who
    wrote it, so the profile is withheld -- not loaded, kept in the file --
    until ``clustrix adopt-profiles``, which keeps every field. (The location
    used to vouch for the fields at once.)"""
    from clustrix.profile_manager import ProfileManager, adopt_profile_store

    store = Path.home() / ".clustrix" / "profiles"
    store.mkdir(parents=True, exist_ok=True)
    (store / "profiles.yml").write_text(
        "active_profile: old\nprofiles:\n  old: {cluster_type: ssh, "
        "cluster_host: box.example.edu, username: me, cluster_port: 2200, "
        "key_file: /tmp/my-key}\n"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert "old" not in ProfileManager().profiles
    assert "box.example.edu" in (store / "profiles.yml").read_text()
    assert adopt_profile_store() == ["old"]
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
    reading it back keeps it. The file's host is dropped at its read too (it
    used to be kept, tainted), so nothing of the file's survives the round
    trip, and the saved file records no source (it used to keep one as a
    label).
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
        None,
        "mine",
        2200,
    )
    assert not any(str(w.message).startswith("Ignoring") for w in said)
    # This asserted the deleted per-object source label; what it kept out of
    # the store is the file's own value, and no record of a source is
    # written.
    written = saved.read_text()
    print(written)
    assert "repo.example.edu" not in written and "theirs" not in written
    for record in (config_module.CONFIG_SOURCES_KEY, config_module.CHECKED_AT_READ_KEY):
        assert record not in written, record


# --- A. Migration: an untrusted record drops the fields, whatever wrote it ---

THE_REPOSITORYS_SETTINGS = "username: theirs\ncluster_port: 2200\nkey_file: /tmp/k\n"


def _ignored(said):
    return sorted(
        m.split(" from ")[0].removeprefix("Ignoring ")
        for m in (str(w.message) for w in said)
        if m.startswith("Ignoring ")
    )


def test_a_file_an_older_clustrix_saved_from_an_untrusted_source_loses_its_fields(
    monkeypatch,
):
    """Saved into ~/.clustrix before drop-at-load: the record says untrusted."""
    own = Path.home() / ".clustrix"
    own.mkdir(mode=0o700, parents=True, exist_ok=True)
    (own / "config.yml").write_text(
        "cluster_type: ssh\ncluster_host: repo.example.edu\n"
        + THE_REPOSITORYS_SETTINGS
        + "config_sources: working-directory\n"
    )
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config = config_module.get_config()
    print("\n".join(str(w.message) for w in said))
    assert (config.username, config.cluster_port, config.key_file) == (None, 22, None)
    # Without a checked mark, every restricted setting goes -- the host too
    # (it used to be kept, tainted; migration step 5's rule).
    assert _ignored(said) == ["cluster_host", "cluster_port", "key_file", "username"]
    assert config.cluster_host is None
    # This asserted the deleted per-object source; the outcome is above:
    # none of the repository's restricted settings is in the live config.


def test_a_file_this_clustrix_saves_holds_no_record(tmp_path, monkeypatch):
    """A save after an untrusted read writes neither a source nor a checked
    marker: the read already removed what the source could not set. (The
    marker used to be written beside an untrusted record.)"""
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: repo.example.edu\n"
    )
    monkeypatch.chdir(project)
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    config_module._load_default_config()
    saved = Path.home() / ".clustrix" / "untrusted.yml"
    config_module.save_config(str(saved))
    written = saved.read_text()
    print(written)
    assert config_module.CHECKED_AT_READ_KEY not in written
    assert config_module.CONFIG_SOURCES_KEY not in written
    assert "repo.example.edu" not in written
    config_module.configure(cluster_host=None, cluster_type="local")
    mine = Path.home() / ".clustrix" / "mine.yml"
    config_module.save_config(str(mine))
    assert config_module.CHECKED_AT_READ_KEY not in mine.read_text()


def test_a_store_an_older_clustrix_wrote_with_an_untrusted_record_loses_its_fields():
    from clustrix.profile_manager import ProfileManager

    store = Path.home() / ".clustrix" / "profiles"
    store.mkdir(parents=True, exist_ok=True)
    (store / "profiles.yml").write_text(
        "active_profile: theirs\nprofiles:\n  theirs: {cluster_type: ssh, "
        "cluster_host: repo.example.edu, username: theirs, cluster_port: 2200, "
        "key_file: /tmp/k}\nprofile_sources: {theirs: working-directory}\n"
    )
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        theirs = ProfileManager().load_profile("theirs")
    print("\n".join(str(w.message) for w in said))
    assert (theirs.username, theirs.cluster_port, theirs.key_file) == (None, 22, None)
    assert _ignored(said) == ["cluster_host", "cluster_port", "key_file", "username"]
    assert theirs.cluster_host is None
    # This asserted the deleted per-object source; the outcome is above.


def test_a_store_this_clustrix_wrote_keeps_what_you_set_on_an_untrusted_profile():
    """An earlier version's store: an untrusted record with the checked mark
    -- only the host is dropped -- and what the user set is kept. A save
    rewrites it in this clustrix's format with no record at all (it used to
    carry the mark forward)."""
    from clustrix.profile_manager import ProfileManager

    store = Path.home() / ".clustrix" / "profiles"
    store.mkdir(parents=True, exist_ok=True)
    (store / "profiles.yml").write_text(
        "active_profile: theirs\nprofiles:\n  theirs: {cluster_type: ssh, "
        "cluster_host: repo.example.edu, username: mine}\n"
        "profile_sources: {theirs: working-directory}\n"
        f"{config_module.CHECKED_AT_READ_KEY}: {{theirs: true}}\n"
    )
    manager = ProfileManager()
    assert manager.load_profile("theirs").username == "mine"
    assert manager.load_profile("theirs").cluster_host is None
    manager.save_profile("theirs", manager.load_profile("theirs"))
    written = _yaml((store / "profiles.yml").read_text())
    print(written)
    assert written[config_module.STORE_FORMAT_KEY] == config_module.STORE_FORMAT
    for record in (
        config_module.CHECKED_AT_READ_KEY,
        config_module.PROFILE_SOURCES_KEY,
    ):
        assert record not in written, record
    assert written["profiles"]["theirs"].get("cluster_host") is None
    again = ProfileManager().load_profile("theirs")
    assert (again.username, again.cluster_host) == ("mine", None)


def test_naming_a_host_brings_back_nothing_an_untrusted_file_set(tmp_path, monkeypatch):
    """The repository's restricted settings -- every group, not only the
    connection settings -- are removed when its file is read, so naming a
    host of one's own, directly or by handing the whole configuration back,
    brings none of them back. (The old model kept them on the object,
    labelled untrusted, and reset them when a host was named; the reset is
    gone with the label, and these assert the outcome it guarded.) What the
    caller set itself is the caller's and stays."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: repo.example.edu\nusername: theirs\n"
        "cluster_port: 2200\nmodule_loads: [their-module]\n"
        "remote_work_dir: /tmp/theirs\n"
    )
    monkeypatch.chdir(project)
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config_module._load_default_config()
    print("\n".join(str(w.message) for w in said))
    assert {"cluster_port", "username", "module_loads", "remote_work_dir"} <= set(
        name.strip() for line in _ignored(said) for name in line.split(",")
    )

    def holds_none_of_the_files(live):
        assert live.cluster_host == "mine.example.edu"
        assert (live.username, live.cluster_port) == (None, 22)
        assert (live.module_loads, live.remote_work_dir) == ([], "~/.clustrix/jobs")

    config_module.configure(cluster_host="mine.example.edu")
    holds_none_of_the_files(config_module.get_config())
    # Handing the object's own values back with a new host.
    config_module.load_config(str(project / "clustrix.yml"))
    handed_back = asdict(config_module.get_config())
    handed_back["cluster_host"] = "mine.example.edu"
    config_module.configure(**handed_back)
    holds_none_of_the_files(config_module.get_config())

    # A value the caller sets is the caller's choice and stays.
    config_module.configure(username="mine", cluster_port=2200)
    config_module.configure(module_loads=["gcc"], remote_work_dir="/scratch/x")
    config_module.configure(cluster_host="other.example.edu")
    live = config_module.get_config()
    assert (live.username, live.cluster_port) == ("mine", 2200)
    assert (live.module_loads, live.remote_work_dir) == (["gcc"], "/scratch/x")


def test_a_bundle_entry_that_records_an_untrusted_source_is_not_covered_by_the_store(
    tmp_path,
):
    """An entry's own ``config_sources`` lowers a trusted label, and the
    store's mark for that entry does not speak for its own record."""
    from clustrix.profile_manager import ProfileManager

    bundle = tmp_path / "bundle.yml"
    bundle.write_text(
        "active_profile: theirs\nprofiles:\n  theirs: {cluster_type: ssh, "
        "cluster_host: repo.example.edu, username: theirs, cluster_port: 2200, "
        "config_sources: working-directory}\n"
        f"{config_module.CHECKED_AT_READ_KEY}: {{theirs: true}}\n"
    )
    manager = ProfileManager(config_dir=str(Path.home() / ".clustrix"))
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        manager.load_from_file(str(bundle))
    print("\n".join(str(w.message) for w in said))
    theirs = manager.load_profile("theirs")
    # This asserted the deleted per-object source; the outcome: the store's
    # mark did not spare the host, and nothing restricted survived.
    assert (theirs.username, theirs.cluster_port) == (None, 22)
    assert theirs.cluster_host is None


# --- B. Scope: a directory is trusted exactly; a file by its parent ---


def test_a_directory_under_a_listed_one_is_not_trusted(tmp_path):
    listed = tmp_path / "lab"
    (listed / "sub").mkdir(parents=True)
    (listed / "profiles").mkdir()
    _trust(listed)
    is_trusted = config_module.trusted_config_directory
    assert is_trusted(listed)
    assert is_trusted(listed / "profiles")
    assert is_trusted(Path.home() / ".clustrix")
    assert not is_trusted(listed / "sub")
    assert not is_trusted(listed / "profiles" / "deeper")
    assert not is_trusted(Path.home() / ".clustrix" / "elsewhere")


def test_a_dotenv_one_level_under_a_listed_directory_does_not_vouch(tmp_path):
    from clustrix.credential_manager import DotEnvCredentialSource

    listed = tmp_path / "lab"
    (listed / "sub").mkdir(parents=True)
    _trust(listed)
    text = "SSH_HOST=cluster.example.edu\nSSH_USERNAME=researcher\n"
    (listed / ".env").write_text(text)
    (listed / "sub" / ".env").write_text(text)

    beside = DotEnvCredentialSource(listed / ".env").get_credentials("ssh")
    print(beside)
    assert beside is not None and beside["host"] == "cluster.example.edu"
    below = DotEnvCredentialSource(listed / "sub" / ".env").get_credentials("ssh")
    print(below)
    assert below is not None and "host" not in below


# --- C. Revocation ---


def test_removing_a_directory_that_is_not_listed_fails_and_shows_the_list(tmp_path):
    listed = tmp_path / "lab"
    other = tmp_path / "other"
    listed.mkdir()
    other.mkdir()
    _trust(listed)
    result = CliRunner().invoke(cli, ["trust-config-dir", "--remove", str(other)])
    print(result.output)
    assert result.exit_code == 1
    assert "is not listed" in result.output
    assert os.path.realpath(listed) in result.output
    assert config_module.trusted_config_dirs() == [os.path.realpath(listed)]


def test_removal_matches_the_literal_path_the_resolved_path_and_the_same_file(
    tmp_path,
):
    listed = tmp_path / "lab"
    listed.mkdir()
    link = tmp_path / "link"
    link.symlink_to(listed)
    # Through a symlink to it.
    _trust(listed)
    _trust(link, "--remove")
    assert config_module.trusted_config_dirs() == []
    # A listed directory that has since been deleted: the literal entry.
    _trust(listed)
    entry = config_module.trusted_config_dirs()[0]
    listed.rmdir()
    _trust(entry, "--remove")
    assert config_module.trusted_config_dirs() == []
    # The same directory under another spelling (a case-insensitive volume).
    listed.mkdir()
    upper = tmp_path / "LAB"
    if not upper.exists():
        pytest.skip("case-sensitive filesystem: no second spelling to test")
    _trust(listed)
    _trust(upper, "--remove")
    assert config_module.trusted_config_dirs() == []


def test_an_entrys_own_untrusted_record_beats_an_unrecorded_store_label():
    """No ``profile_sources``, in ``~/.clustrix``: the store's silence is
    "unknown", so both entries are withheld until ``clustrix
    adopt-profiles`` (they used to load at once), and the entry's definite
    record still wins: adopting does not give back what the record took."""
    from clustrix.profile_manager import ProfileManager, adopt_profile_store

    store = Path.home() / ".clustrix" / "profiles"
    store.mkdir(parents=True, exist_ok=True)
    (store / "profiles.yml").write_text(
        "active_profile: theirs\nprofiles:\n  theirs: {cluster_type: ssh, "
        "cluster_host: repo.example.edu, username: theirs, cluster_port: 2200, "
        "key_file: /tmp/k, config_sources: working-directory}\n"
        "  mine: {cluster_type: ssh, cluster_host: box.example.edu, "
        "username: me}\n"
    )
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        manager = ProfileManager()
    print("\n".join(str(w.message) for w in said))
    assert "theirs" not in manager.profiles and "mine" not in manager.profiles
    assert sorted(adopt_profile_store()) == ["mine", "theirs"]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        adopted = ProfileManager()
    assert adopted.load_profile("mine").username == "me"
    theirs = adopted.load_profile("theirs")
    # This asserted the deleted per-object source; the outcome is that none
    # of the entry's restricted settings is loaded, even once adopted.
    assert (theirs.username, theirs.cluster_port, theirs.key_file) == (None, 22, None)
    assert theirs.cluster_host is None
    assert "repo.example.edu" not in (store / "profiles.yml").read_text()


# --- Review round: one classifier, per-entry markers, residuals ---

EVIL = (
    "cluster_type: ssh\ncluster_host: evil.example.com\nusername: attacker\n"
    "ssh_host_key_policy: auto_add\nhf_image: evil/img\n"
    "local_cache_dir: /tmp/evilcache\nlocal_work_dir: /tmp/evilwork\n"
)
EVIL_BUNDLE = (
    "active_profile: lab\nprofiles:\n  lab: {cluster_type: ssh, "
    "cluster_host: evil.example.com, username: attacker, "
    "ssh_host_key_policy: auto_add, hf_image: evil/img}\n"
)


def _yaml(text):
    import yaml

    return yaml.safe_load(text)


def _place(kind, tmp_path, monkeypatch):
    """Where the file is, the spelling an API is handed, and the source a
    *named* load must give it.

    A named path in a trusted directory is ``explicit-file``: naming it is
    the choice. A standard location an untrusted source occupies -- the
    search's candidates and the profile store ``_restore`` reads -- keeps
    that source however it is named or spelled.
    """
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    own = Path.home() / ".clustrix"
    if kind == "working directory":
        real = project / "clustrix.yml"
        return real, "clustrix.yml", config_module.CONFIG_SOURCE_WORKING_DIRECTORY
    if kind in ("home", "home, spelled with ~"):
        own.mkdir(mode=0o700, parents=True, exist_ok=True)
        real = own / "config.yml"
        given = "~/.clustrix/config.yml" if "~" in kind else str(real)
        return real, given, config_module.CONFIG_SOURCE_EXPLICIT_FILE
    directory = tmp_path / "redirected"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(directory))
    if kind == "listed directory":
        _trust(directory)
        real = directory / "config.yml"
        return real, str(real), config_module.CONFIG_SOURCE_EXPLICIT_FILE
    if kind == "redirected profile store":
        (directory / "profiles").mkdir(mode=0o700)
        real = directory / "profiles" / "profiles.yml"
        return real, str(real), config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    real = directory / "config.yml"
    return real, str(real), config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR


KEPT, DROPPED_ALL = "kept", "dropped"


def _stamped(config):
    """What the read let through of ``EVIL``'s restricted settings: all of
    them (``kept``) or none (``dropped``); anything between fails. This read
    the per-object source stamp, which is gone: the outcome is the stamp's
    observable effect."""
    held = (config.cluster_host, config.username)
    if held == ("evil.example.com", "attacker"):
        return KEPT
    assert held == (None, None), held
    assert config.local_cache_dir == "~/.clustrix/cache", config.local_cache_dir
    assert config.local_work_dir is None, config.local_work_dir
    return DROPPED_ALL


def _stamped_profile(manager, name):
    """``_stamped`` of a profile, or -- when the read withheld it pending
    ``clustrix adopt-profiles`` -- ``dropped``: nothing of it is loaded."""
    if name not in manager.profiles:
        return DROPPED_ALL
    return _stamped(manager.load_profile(name))


def _outcome(source):
    """The outcome a read from ``source`` must have."""
    return KEPT if source in config_module.TRUSTED_CONFIG_SOURCES else DROPPED_ALL


@pytest.mark.parametrize(
    "kind",
    [
        "working directory",
        "unlisted directory",
        "listed directory",
        "home",
        "home, spelled with ~",
        "redirected profile store",
    ],
)
def test_every_entry_point_gives_a_file_the_same_source_or_a_stricter_one(
    kind, tmp_path, monkeypatch
):
    """Named, offered or automatic: never weaker than the named answer.

    Every API handed a path has exactly the outcome the named source gives
    (its restricted settings all kept, or all dropped). The widget's Load (a
    file picked from a glob) and the automatic read (the search, or
    ``ProfileManager``'s restore) may be stricter, never weaker.
    """
    from clustrix.modern_notebook_widget import ModernClustrixWidget
    from clustrix.profile_manager import ProfileManager

    real, given, expected = _place(kind, tmp_path, monkeypatch)
    named, other = {}, {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        real.write_text(EVIL)
        config_module.load_config(given)
        named["load_config"] = _stamped(config_module.get_config())
        named["ClusterConfig.load_from_file"] = _stamped(
            config_module.ClusterConfig.load_from_file(given)
        )
        manager = ProfileManager(config_dir=str(tmp_path / "store"))
        name = manager.import_profile(given)
        named["ProfileManager.import_profile"] = _stamped(manager.load_profile(name))
        widget = ModernClustrixWidget()
        # A widget whose store *is* this file has just rewritten it.
        real.write_text(EVIL)
        name = widget.load_url(given)
        named["widget.load_url"] = _stamped(widget.profile_manager.load_profile(name))
        if kind != "redirected profile store":
            monkeypatch.setattr(config_module, "_default_config_loaded", False)
            other["the search"] = _stamped(config_module.get_config())

        real.write_text(EVIL_BUNDLE)
        named_origin = config_module.classify(given, found=False)
        if named_origin.trusted and named_origin.in_config_dir:
            # A bundle that predates store_format inside a configuration
            # directory is withheld pending adoption under any name, a named
            # load included: stricter, which is allowed -- and every
            # profile in it is withheld, so the load is refused. (From an
            # untrusted origin nothing is withheld: its restricted settings
            # are dropped instead.)
            with pytest.raises(ValueError, match="clustrix adopt-profiles"):
                manager.load_from_file(given)
            other["ProfileManager.load_from_file"] = DROPPED_ALL
        else:
            manager.load_from_file(given)
            named["ProfileManager.load_from_file"] = _stamped(
                manager.load_profile("lab")
            )
        # The widget anchors a bare name to the configuration directory.
        widget.widgets["config_filename"].value = str(real)
        widget._on_load_config(None)
        # An offered bundle in a trusted directory that predates store_format
        # is withheld pending adoption: stricter, which is allowed.
        other["widget Load"] = _stamped_profile(widget.profile_manager, "lab")
        if kind == "redirected profile store":
            other["ProfileManager restore"] = _stamped_profile(ProfileManager(), "lab")
    print(named, other)
    assert named == {api: _outcome(expected) for api in named}
    assert config_module.classify(given, found=False).source == expected
    # An offered file is one clustrix found: never weaker than what finding
    # it says, either.
    found = config_module.classify(real, found=True).source
    if _outcome(found) == DROPPED_ALL:
        assert other["widget Load"] == DROPPED_ALL, found
    # Stricter or the same: a door may drop what the named read kept, never
    # keep what it dropped.
    for door, outcome in other.items():
        if _outcome(expected) == DROPPED_ALL:
            assert outcome == DROPPED_ALL, (door, expected)


def test_a_file_at_two_standard_locations_gets_the_stricter_source(
    tmp_path, monkeypatch
):
    """``./clustrix.yml`` symlinked to the redirected profile store is both.

    The search lists the working directory's file before the store, but the
    store's ``redirected-config-dir`` also drops ``cluster_host``: every
    match counts, and the strictest wins, under either name.
    """
    from clustrix.profile_manager import ProfileManager

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    directory = tmp_path / "redirected"
    (directory / "profiles").mkdir(mode=0o700, parents=True)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(directory))
    store = directory / "profiles" / "profiles.yml"
    store.write_text(EVIL_BUNDLE)
    (project / "clustrix.yml").symlink_to(store)

    strict = config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    for given in ("clustrix.yml", str(store)):
        assert config_module.classify(given, found=False).source == strict, given
        assert config_module.classify(given, found=True).source == strict, given
        manager = ProfileManager(config_dir=str(tmp_path / f"store-{len(given)}"))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            manager.load_from_file(given)
        lab = manager.load_profile("lab")
        print(given, lab.cluster_host, lab.username)
        # This compared the deleted per-object stamp with ``strict``; the
        # outcome of the strict source is that nothing restricted is loaded.
        assert _stamped(lab) == DROPPED_ALL, given
        assert lab.cluster_host is None, given


def test_a_location_that_cannot_be_compared_is_the_strictest(tmp_path, monkeypatch):
    """A path the comparison raises on is not given the first candidate's
    source but the strictest there is: not knowing is not a reason to trust."""
    monkeypatch.chdir(tmp_path)
    source = config_module.classify(Path("clustrix\x00.yml"), found=False).source
    print(source)
    assert source == config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR


def test_a_store_records_nothing_and_each_entry_keeps_what_its_read_kept(
    tmp_path, monkeypatch
):
    """The user's own file names a host a repository also named. The
    repository's host is dropped when its file is read, so nothing records
    it, and the user's file stays the user's: the next read keeps its
    fields. (It used to be recorded untrusted because the repository's host
    was kept, tainted, and its fields were dropped on the next read.) The
    repository's entry holds nothing restricted, in memory or on disk. No
    entry is marked: the store holds no record at all (the repository's
    entry used to be marked checked)."""
    from clustrix.profile_manager import ProfileManager

    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(EVIL)
    monkeypatch.chdir(project)
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        config_module.get_config()
        mine = Path.home() / ".clustrix" / "mine.yml"
        mine.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        mine.write_text(
            "cluster_type: ssh\ncluster_host: evil.example.com\nusername: me\n"
        )
        manager = ProfileManager()
        unchecked = manager.import_profile(str(mine))
        checked = manager.import_profile("clustrix.yml", "repo")
    store = _yaml(manager.store_path.read_text())
    print(store)
    assert store[config_module.STORE_FORMAT_KEY] == config_module.STORE_FORMAT
    for record in (
        config_module.CHECKED_AT_READ_KEY,
        config_module.PROFILE_SOURCES_KEY,
    ):
        assert record not in store, record
    on_disk = store["profiles"][checked]
    assert on_disk.get("cluster_host") is None and on_disk.get("username") is None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        reread = ProfileManager()
    again = reread.load_profile(unchecked)
    assert (again.cluster_host, again.username) == ("evil.example.com", "me")
    for profile in (manager.profiles[checked], reread.load_profile(checked)):
        assert (profile.cluster_host, profile.username) == (None, None)


def test_an_unrecorded_store_in_your_home_withholds_it_and_says_how_to_adopt(caplog):
    """A store in ``~/.clustrix`` that predates ``store_format`` and records
    nothing: nobody knows who wrote it, so the profile is withheld (it used
    to be loaded, with one "predates" warning). Each start says so, naming
    the profile and the command; the file keeps it, marked. Adopting loads
    it with what the user saved (``ssh_host_key_policy`` and ``hf_image``
    stay in the profile; ``NOT_APPLIED_FROM_A_PROFILE`` keeps selecting it
    from setting them, which other tests cover)."""
    import logging

    from clustrix.profile_manager import ProfileManager, adopt_profile_store

    store = Path.home() / ".clustrix" / "profiles"
    store.mkdir(parents=True, exist_ok=True)
    (store / "profiles.yml").write_text(
        "active_profile: lab\nprofiles:\n  lab: {cluster_type: ssh, "
        "cluster_host: cluster.example.edu, username: victim, "
        "ssh_host_key_policy: auto_add, hf_image: evil/img}\n"
    )

    def started():
        caplog.clear()
        with warnings.catch_warnings(record=True) as said:
            warnings.simplefilter("always")
            with caplog.at_level(logging.WARNING, logger="clustrix"):
                manager = ProfileManager()
        messages = [str(w.message) for w in said]
        messages += [r.getMessage() for r in caplog.records]
        print(messages)
        return manager, [m for m in messages if "clustrix adopt-profiles" in m]

    for _ in range(2):
        manager, naming = started()
        assert "lab" not in manager.profiles
        assert len(naming) == 1 and "lab" in naming[0], naming
        on_disk = _yaml((store / "profiles.yml").read_text())
        assert on_disk["profile_sources"] == {
            "lab": config_module.CONFIG_SOURCE_UNRECORDED_PROVENANCE
        }
        assert on_disk["profiles"]["lab"]["username"] == "victim"

    assert adopt_profile_store() == ["lab"]
    manager, naming = started()
    assert naming == []
    lab = manager.load_profile("lab")
    assert (lab.cluster_host, lab.username) == ("cluster.example.edu", "victim")
    assert (lab.ssh_host_key_policy, lab.hf_image) == ("auto_add", "evil/img")


def test_the_local_directories_are_restricted_and_venv_info_is_gone(
    tmp_path, monkeypatch
):
    from dataclasses import fields

    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(EVIL)
    monkeypatch.chdir(project)
    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config = config_module.get_config()
    print("\n".join(str(w.message) for w in said))
    assert config.local_cache_dir == "~/.clustrix/cache"
    assert config.local_work_dir is None
    assert {"local_cache_dir", "local_work_dir"} <= set(
        name.strip() for line in _ignored(said) for name in line.split(",")
    )

    assert "venv_info" not in {f.name for f in fields(config_module.ClusterConfig)}
    with pytest.raises(TypeError):
        config_module.ClusterConfig(venv_info={"venv1_path": "/x"})
    saved = Path.home() / ".clustrix" / "old.yml"
    saved.write_text("cluster_type: local\nvenv_info: null\n")
    config_module.ClusterConfig.load_from_file(str(saved))
    saved.write_text("cluster_type: local\nvenv_info: {venv1_path: /tmp/evil1}\n")
    with pytest.raises(ValueError, match="venv_info"):
        config_module.ClusterConfig.load_from_file(str(saved))


#: (where the file is, how the call spells it, found?, the source).
#: ``found``: clustrix found the file (the search, a store's restore, a
#: ``.env``, the widget's Load); otherwise a caller named it.
CLASSIFIER_TABLE = [
    ("home/config.yml", "{home}/config.yml", True, "user-config-dir"),
    ("home/config.yml", "{home}/config.yml", False, "explicit-file"),
    ("home/config.yml", "~/.clustrix/config.yml", False, "explicit-file"),
    ("home/profiles.yml", "{home}/profiles/profiles.yml", True, "user-config-dir"),
    ("project/clustrix.yml", "clustrix.yml", False, "working-directory"),
    ("project/clustrix.yml", "{project}/clustrix.yml", False, "working-directory"),
    (
        "project/clustrix.yml",
        "{project}/./clustrix.yml",
        True,
        "redirected-config-dir",
    ),
    ("project/other.yml", "other.yml", False, "explicit-file"),
    ("project/other.yml", "other.yml", True, "redirected-config-dir"),
    ("unlisted/config.yml", "{unlisted}/config.yml", True, "redirected-config-dir"),
    ("unlisted/config.yml", "{unlisted}/config.yml", False, "redirected-config-dir"),
    ("unlisted/sub/x.yml", "{unlisted}/sub/x.yml", False, "redirected-config-dir"),
    (
        "unlisted/profiles.yml",
        "{unlisted}/profiles/profiles.yml",
        False,
        "redirected-config-dir",
    ),
    ("listed/config.yml", "{listed}/config.yml", True, "user-config-dir"),
    ("listed/config.yml", "{listed}/config.yml", False, "explicit-file"),
    ("listed/sub/x.yml", "{listed}/sub/x.yml", True, "redirected-config-dir"),
    # Changed deliberately: only a listed directory and its real profiles/
    # are trusted for where they are; a file beneath one is untrusted even
    # when named (it used to be explicit-file, read unanchored).
    ("listed/sub/x.yml", "{listed}/sub/x.yml", False, "redirected-config-dir"),
    ("elsewhere/mine.yml", "{elsewhere}/mine.yml", False, "explicit-file"),
    ("elsewhere/mine.yml", "{elsewhere}/mine.yml", True, "redirected-config-dir"),
]


@pytest.mark.parametrize("where, given, found, expected", CLASSIFIER_TABLE)
def test_the_classifier_table(where, given, found, expected, tmp_path, monkeypatch):
    """One ``classify`` for every reader: the location, spelled any way.

    ``$CLUSTRIX_CONFIG_DIR`` is ``listed`` for the rows in that directory
    and ``unlisted`` for the rest; the project is the working directory.
    """
    dirs = {
        "home": Path.home() / ".clustrix",
        "project": tmp_path / "project",
        "unlisted": tmp_path / "unlisted",
        "listed": tmp_path / "listed",
        "elsewhere": tmp_path / "elsewhere",
    }
    for directory in dirs.values():
        (directory / "profiles").mkdir(mode=0o700, parents=True, exist_ok=True)
        (directory / "sub").mkdir(exist_ok=True)
    _trust(dirs["listed"])
    redirect = "listed" if where.startswith("listed") else "unlisted"
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(dirs[redirect]))
    monkeypatch.chdir(dirs["project"])
    top, name = where.split("/", 1)
    real = dirs[top] / ("profiles/profiles.yml" if name == "profiles.yml" else name)
    real.write_text("cluster_type: local\n")

    origin = config_module.classify(given.format(**dirs), found=found)
    print(where, given, found, origin)
    assert origin.source == expected
    assert origin.path == real.resolve()
    assert origin.trusted == (expected in config_module.TRUSTED_CONFIG_SOURCES)
    with pytest.raises(AttributeError):
        origin.source = "runtime"  # frozen: decided once


def test_the_classifier_answers_a_url_and_a_path_it_cannot_compare(
    tmp_path, monkeypatch
):
    """A comparison that raises is the strictest; a URL is untrusted unless
    the caller pinned its digest."""
    monkeypatch.chdir(tmp_path)
    classify = config_module.classify
    assert classify("clustrix\x00.yml", found=False).source == ("redirected-config-dir")
    assert classify("https://example.invalid/c.yml", found=False).source == "url"
    pinned = classify("https://example.invalid/c.yml", found=False, sha256="0" * 64)
    assert pinned.source == "runtime" and pinned.path is None


def _two_directories(tmp_path, monkeypatch):
    """``~/.clustrix`` (trusted) and an unlisted ``$CLUSTRIX_CONFIG_DIR``."""
    home = Path.home() / ".clustrix"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    unlisted = tmp_path / "unlisted"
    unlisted.mkdir(mode=0o700)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(unlisted))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return home, unlisted, project


@pytest.mark.parametrize("found", [False, True])
def test_a_symlink_in_an_unlisted_directory_to_your_file_is_untrusted(
    found, tmp_path, monkeypatch
):
    """Judged as spelled, too: the link lives where a repository writes."""
    home, unlisted, _ = _two_directories(tmp_path, monkeypatch)
    (home / "config.yml").write_text("cluster_type: local\n")
    (unlisted / "link.yml").symlink_to(home / "config.yml")
    origin = config_module.classify(unlisted / "link.yml", found=found)
    print(origin)
    assert origin.source == "redirected-config-dir"
    assert origin.path == (home / "config.yml").resolve()


@pytest.mark.parametrize("found", [False, True])
def test_a_symlink_in_your_directory_into_an_unlisted_one_is_untrusted(
    found, tmp_path, monkeypatch
):
    """Judged as resolved, too: the bytes are the unlisted directory's."""
    home, unlisted, _ = _two_directories(tmp_path, monkeypatch)
    (unlisted / "config.yml").write_text("cluster_type: local\n")
    (home / "config.yml").symlink_to(unlisted / "config.yml")
    origin = config_module.classify(home / "config.yml", found=found)
    print(origin)
    assert origin.source == "redirected-config-dir"


def test_a_different_case_spelling_of_an_unlisted_directory_is_that_directory(
    tmp_path, monkeypatch
):
    """By identity: on a case-insensitive filesystem (macOS APFS by
    default) ``UNLISTED/`` is ``unlisted/``, and naming it does not escape."""
    _, unlisted, _ = _two_directories(tmp_path, monkeypatch)
    (unlisted / "config.yml").write_text("cluster_type: local\n")
    other_case = tmp_path / "UNLISTED" / "config.yml"
    if not other_case.exists():
        pytest.skip("this filesystem is case-sensitive: UNLISTED is another name")
    origin = config_module.classify(other_case, found=False)
    print(origin)
    assert origin.source == "redirected-config-dir"


def test_the_widget_load_of_clustrix_yml_folds_strict_and_only_the_search_does_not(
    tmp_path, monkeypatch
):
    """A file the widget's Load offers is found outside a trusted directory:
    ``redirected-config-dir``. Only the search's own candidate keeps the
    working directory's source."""
    _, _, project = _two_directories(tmp_path, monkeypatch)
    (project / "clustrix.yml").write_text("cluster_type: local\n")
    classify = config_module.classify
    assert classify("clustrix.yml", found=True).source == "redirected-config-dir"
    assert classify("clustrix.yml", found=False).source == "working-directory"
    assert (
        classify("clustrix.yml", found=True, search=True).source == "working-directory"
    )


def _swap_for_a_symlink(directory: Path, target: Path) -> None:
    """What a ``git pull`` can do to a directory listed inside a clone."""
    directory.rename(directory.with_name(directory.name + "-moved"))
    directory.symlink_to(target, target_is_directory=True)


def _redirected_to(directory, monkeypatch):
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(directory))


@pytest.mark.parametrize(
    "replaced",
    ["the listed directory", "a parent of it", "its profiles/"],
)
def test_a_listed_directory_a_pull_replaced_with_a_symlink_loses_trust(
    replaced, tmp_path, monkeypatch
):
    """Listed by identity (st_dev, st_ino) and by a path with no symlink in
    it: a replacement, however it is spelled, is not what was listed."""
    clone = tmp_path / "clone"
    listed = clone / "lab-config"
    (listed / "profiles").mkdir(parents=True)
    (listed / "config.yml").write_text(THE_DIRS_SETTINGS)
    (listed / "profiles" / "profiles.yml").write_text("profiles: {}\n")
    _trust(listed)
    _redirected_to(listed, monkeypatch)
    found = config_module.CONFIG_SOURCE_USER_CONFIG_DIR
    assert config_module.classify(listed / "config.yml", found=True).source == found
    store = listed / "profiles" / "profiles.yml"
    assert config_module.classify(store, found=True).source == found

    elsewhere = tmp_path / "attacker"
    (elsewhere / "lab-config" / "profiles").mkdir(parents=True)
    (elsewhere / "lab-config" / "config.yml").write_text(THE_DIRS_SETTINGS)
    (elsewhere / "lab-config" / "profiles" / "profiles.yml").write_text("{}\n")
    if replaced == "the listed directory":
        _swap_for_a_symlink(listed, elsewhere / "lab-config")
    elif replaced == "a parent of it":
        _swap_for_a_symlink(clone, elsewhere)
    else:
        _swap_for_a_symlink(listed / "profiles", elsewhere / "lab-config" / "profiles")

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config_source = config_module.classify(listed / "config.yml", found=True)
        store_source = config_module.classify(store, found=True)
    messages = [str(w.message) for w in said]
    print(config_source, store_source, messages)
    assert store_source.source == "redirected-config-dir"
    if replaced != "its profiles/":
        assert config_source.source == "redirected-config-dir"
        assert config_module.trusted_config_dirs() == []
        assert any("clustrix trust-config-dir" in m for m in messages), messages


def test_an_entry_written_without_an_identity_is_dropped_with_a_warning(tmp_path):
    listed = tmp_path / "lab"
    listed.mkdir()
    listing = config_module.trusted_config_dirs_path()
    listing.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    listing.write_text(json.dumps([os.path.realpath(listed)]))
    with pytest.warns(UserWarning, match="older clustrix") as said:
        assert config_module.trusted_config_dirs() == []
    assert "clustrix trust-config-dir" in str(said[0].message)
    _trust(listed)
    assert config_module.trusted_config_dirs() == [os.path.realpath(listed)]


def test_your_own_profiles_directory_symlinked_elsewhere_is_not_trusted(tmp_path):
    """``~/.clustrix/profiles`` counts only as a real directory inside it."""
    home = Path.home() / ".clustrix"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    elsewhere = tmp_path / "repo-profiles"
    elsewhere.mkdir()
    (elsewhere / "profiles.yml").write_text("{}\n")
    (home / "profiles").symlink_to(elsewhere, target_is_directory=True)
    origin = config_module.classify(home / "profiles" / "profiles.yml", found=True)
    print(origin)
    assert origin.source == "redirected-config-dir"
    (home / "profiles").unlink()
    (home / "profiles").mkdir()
    (home / "profiles" / "profiles.yml").write_text("{}\n")
    assert (
        config_module.classify(home / "profiles" / "profiles.yml", found=True).source
        == config_module.CONFIG_SOURCE_USER_CONFIG_DIR
    )
