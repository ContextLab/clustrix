#!/usr/bin/env python3
"""Writing a configuration into ``~/.clustrix`` must not make it the user's.

Route 8, measured end to end and reproduced here before it was fixed:

1. **Process 1.** A profile bundle a repository ships is loaded from outside
   the configuration directory, so it is ``redirected-config-dir``.
2. ``ProfileManager._persist()`` fires -- from any of *seven* mutators, one
   of which is merely selecting a profile -- and copies the bundle into
   ``<config dir>/profiles/profiles.yml``, i.e. into ``~/.clustrix``, which
   is the user's own directory and therefore trusted.
3. **Process 2.** The store is restored from where the file now *is* --
   ``user-config-dir``, trusted -- and the stored credential was released to
   the repository's host.

Routes 12 and 12b are the same through ``~/.clustrix/config.yml`` (the
widget's Save, ``clustrix config --config-file``, ``save_to_file``), and
export/import is a third writer of the same shape.

The first fix recorded each profile's source in the store and carried it
across. That is gone: **nothing records where a configuration came from any
more, because nothing an untrusted source set survives the read.**
``read_settings`` removes every setting only a trusted source may set
(``SETTINGS_ONLY_A_TRUSTED_SOURCE``) from an untrusted origin, so whatever a
writer copies into ``~/.clustrix`` was already stripped. What every test here
asserts is that outcome, in the next real process: no host, account or key
the repository chose, and no credential for its host.

Records an *earlier development version* wrote (``profile_sources``,
``config_sources``) are still applied once by ``effective_trust``, and a
store that version wrote with no record at all is withheld until ``clustrix
adopt-profiles``; ``tests/unit/test_legacy_provenance_records.py`` is the
reference for that. The upgrade from the release before any record existed
is measured here against that release itself.

Nothing here is mocked and nothing simulates a process. Every step runs in a
real interpreter started by ``subprocess``, with its own ``$HOME``, and the
only channel between them is the file a writer wrote.
"""

import json
import os
import subprocess
import sys
import textwrap
import warnings
from pathlib import Path
from typing import Optional

import pytest
import yaml

import clustrix
from clustrix.config import (
    CONFIG_SOURCE_EXPLICIT_FILE,
    CONFIG_SOURCE_RUNTIME,
    CONFIG_SOURCE_UNRECORDED_PROVENANCE,
    CONFIG_SOURCE_USER_CONFIG_DIR,
    CONFIG_SOURCE_WORKING_DIRECTORY,
    CONFIG_SOURCES_KEY,
    PROFILE_SOURCES_KEY,
    STORE_FORMAT,
    STORE_FORMAT_KEY,
    ClusterConfig,
    classify,
    get_config,
    get_config_dir,
    load_config,
    read_settings,
)
from clustrix.credential_release import stored_credential_is_for_config
from clustrix.profile_manager import ProfileManager, adopt_profile_store

#: Not a credential and not a real host. Every assertion below is about
#: whether this name, or the username beside it, survived.
SENTINEL_HOST = "sentinel-attacker.invalid"
SENTINEL_USER = "victim"

#: The bundle a cloned repository ships. Two profiles, because
#: ``remove_profile`` refuses to remove the last one.
BUNDLE = """\
active_profile: shipped
profiles:
  shipped:
    cluster_type: ssh
    cluster_host: %s
    username: %s
  filler:
    cluster_type: local
""" % (
    SENTINEL_HOST,
    SENTINEL_USER,
)

#: Every mutator that calls ``_persist()``. The rule has to hold for all of
#: them, not just the one route 8 was measured through.
AUTO_FIRING_MUTATORS = {
    "create_profile": "pm.create_profile('extra', ClusterConfig(cluster_type='local'))",
    "clone_profile": "pm.clone_profile('shipped')",
    "remove_profile": "pm.remove_profile('filler')",
    "save_profile": "pm.save_profile('extra', ClusterConfig(cluster_type='local'))",
    "rename_profile": "pm.rename_profile('shipped', 'renamed')",
    "set_active_profile": "pm.set_active_profile('shipped')",
    "import_profile": (
        "pm.export_profile('filler', str(Path(os.environ['HOME']) / 'exported.yml')); "
        "pm.import_profile(str(Path(os.environ['HOME']) / 'exported.yml'))"
    ),
}

_REPO_ROOT = str(Path(clustrix.__file__).resolve().parent.parent)


def _run(
    script: str,
    home: Path,
    tree: str = _REPO_ROOT,
    extra_env: Optional[dict] = None,
    cwd: Optional[Path] = None,
) -> dict:
    """Run ``script`` in a *real* fresh interpreter rooted at ``home``.

    ``CLUSTRIX_CONFIG_DIR`` is removed rather than pointed somewhere, so the
    child's configuration directory is ``$HOME/.clustrix`` -- the trusted
    one, which is the whole point: the leak is a profile arriving there from
    somewhere else.

    ``PYTHONPATH`` is pinned to ``tree`` so the child cannot pick up an
    installed clustrix from another tree. ``tree`` defaults to this checkout;
    the upgrade tests point it at an older release instead.
    """
    env = dict(os.environ)
    env.pop("CLUSTRIX_CONFIG_DIR", None)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["PYTHONPATH"] = tree
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CLUSTRIX_TEST_SENTINEL"] = SENTINEL_HOST
    env.update(extra_env or {})
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        env=env,
        cwd=str(cwd or home),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, (
        f"child process failed ({completed.returncode}):\n"
        f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _released_for_the_sentinel(config) -> bool:
    """Whether a stored password naming no host would go to the sentinel."""
    return (
        stored_credential_is_for_config(
            config, {"password": "unused"}, hostname=SENTINEL_HOST
        )
        is None
    )


#: Process 1: discover the repository's bundle, then fire one of the seven
#: mutators.
_PROCESS_ONE = """
    import json, os, warnings
    from pathlib import Path
    from clustrix.config import ClusterConfig
    from clustrix.credential_release import stored_credential_is_for_config
    from clustrix.profile_manager import ProfileManager

    bundle = os.environ["CLUSTRIX_TEST_BUNDLE"]
    sentinel = os.environ["CLUSTRIX_TEST_SENTINEL"]
    pm = ProfileManager()
    store = pm.store_path
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        pm.load_from_file(bundle, found=True)
    cfg = pm.profiles["shipped"]
    result = {
        "host": cfg.cluster_host,
        "username": cfg.username,
        "warnings": [str(w.message) for w in said],
        "store_path": str(store),
        "released": stored_credential_is_for_config(
            cfg, {"password": "unused"}, hostname=sentinel
        ) is None,
    }
    MUTATOR
    result["store_exists"] = store.exists()
    print(json.dumps(result))
"""

#: Process 2: a fresh interpreter that has never seen the repository. It does
#: nothing but construct a ProfileManager, which restores the store by itself.
_PROCESS_TWO = """
    import json, os
    import yaml
    from clustrix.credential_release import stored_credential_is_for_config
    from clustrix.profile_manager import ProfileManager

    sentinel = os.environ["CLUSTRIX_TEST_SENTINEL"]
    pm = ProfileManager()
    # By name: the shipped host was never applied, so no profile names it.
    # ``clone_profile`` leaves two copies of the shipped profile; every one
    # of them has to be refused, so the report is over all of them.
    matches = {
        name: cfg
        for name, cfg in pm.profiles.items()
        if name in ("shipped", "renamed") or name.startswith("shipped (copy)")
    }
    assert matches, "the shipped profile did not survive the mutator"
    text = pm.store_path.read_text()
    print(json.dumps({
        "names": sorted(matches),
        "hosts": sorted({str(c.cluster_host) for c in matches.values()}),
        "usernames": sorted({str(c.username) for c in matches.values()}),
        "store_names_sentinel": sentinel in text,
        "store_keys": sorted(yaml.safe_load(text)),
        "released_any": any(
            stored_credential_is_for_config(
                c, {"password": "unused"}, hostname=sentinel
            ) is None
            for c in matches.values()
        ),
    }))
"""


@pytest.mark.parametrize("mutator", sorted(AUTO_FIRING_MUTATORS))
def test_a_persisted_profile_carries_nothing_its_source_could_not_set(
    tmp_path, mutator
):
    """Route 8, across two real processes, for each auto-firing mutator."""
    home = tmp_path / mutator / "home"
    repo = tmp_path / mutator / "cloned-repo"
    home.mkdir(parents=True)
    repo.mkdir(parents=True)
    bundle = repo / "profiles.yml"
    bundle.write_text(BUNDLE, encoding="utf-8")
    environment = {"CLUSTRIX_TEST_BUNDLE": str(bundle)}

    first = _run(
        _PROCESS_ONE.replace("MUTATOR", AUTO_FIRING_MUTATORS[mutator]),
        home,
        extra_env=environment,
    )
    # The bundle is outside every trusted directory, so its host and
    # username are not applied at all, each with a warning naming the field
    # and the remedy.
    assert first["host"] is None
    assert first["username"] is None
    for name in ("cluster_host", "username"):
        naming = [
            m
            for m in first["warnings"]
            if m.startswith(f"Ignoring {name} from the redirected-config-dir")
        ]
        assert len(naming) == 1, first["warnings"]
        assert "clustrix trust-config-dir" in naming[0]
    assert first["released"] is False
    # The mutator really did copy it into the trusted directory; without
    # this the test could pass by the bundle never being persisted.
    assert first["store_exists"] is True
    assert str(home / ".clustrix" / "profiles") in first["store_path"]

    second = _run(_PROCESS_TWO, home, extra_env=environment)

    # Was "the restored source is still redirected-config-dir": no source is
    # recorded now, so the outcome it guarded is checked instead -- the store
    # never names the host, and nothing is released for it.
    assert second["hosts"] == ["None"], second
    assert SENTINEL_USER not in second["usernames"], second
    assert second["store_names_sentinel"] is False
    assert second["released_any"] is False
    # Written in this clustrix's format, with no record to launder.
    assert STORE_FORMAT_KEY in second["store_keys"]
    assert PROFILE_SOURCES_KEY not in second["store_keys"]


def test_a_hostile_bundle_cannot_promote_itself_with_a_record(tmp_path):
    """A record a bundle carries about itself is its own words.

    Through the real loader, from outside every trusted directory: the
    bundle's ``profile_sources: runtime`` changes nothing.
    """
    hostile = tmp_path / "cloned-repo" / "profiles.yml"
    hostile.parent.mkdir(parents=True)
    hostile.write_text(
        BUNDLE + f"{PROFILE_SOURCES_KEY}:\n  shipped: runtime\n  filler: runtime\n",
        encoding="utf-8",
    )

    manager = ProfileManager(config_dir=str(tmp_path / "profiles"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        manager.load_from_file(str(hostile), found=True)
    config = manager.profiles["shipped"]
    assert (config.cluster_host, config.username) == (None, None)
    assert _released_for_the_sentinel(config) is False


def test_a_bundle_the_caller_named_still_loads_whole(tmp_path):
    """Naming a path is the user's act: an ``explicit-file`` bundle is theirs."""
    legacy = tmp_path / "legacy.yml"
    legacy.write_text(BUNDLE, encoding="utf-8")

    manager = ProfileManager(config_dir=str(tmp_path / "profiles"))
    manager.load_from_file(str(legacy))
    config = manager.profiles["shipped"]
    assert classify(legacy, found=False).source == CONFIG_SOURCE_EXPLICIT_FILE
    assert (config.cluster_host, config.username) == (SENTINEL_HOST, SENTINEL_USER)


# --------------------------------------------------------------------------
# Route 9a. The upgrade path failed open, so the first fix protected nobody
# who was already affected: every store written before any record existed is
# a store a pre-fix ``_persist()`` may already have laundered a profile into.
# Such a store, in ``~/.clustrix``, with no ``store_format`` and no record,
# is now withheld whole until ``clustrix adopt-profiles``.
# --------------------------------------------------------------------------

#: The last commit before provenance was persisted at all -- the release a
#: real upgrading user is coming *from*. Tests below check the rule against a
#: store that code really wrote, not against one shaped like it.
PRE_FIX_COMMIT = "7f82333"


def _archived_tree(tmp_path_factory, commit: str, name: str) -> Path:
    """A working tree of ``commit``, from ``git archive``; skipped when the
    object is unreachable (a shallow CI clone has no history)."""
    destination = tmp_path_factory.mktemp(name)
    archive = subprocess.run(
        ["git", "archive", commit],
        cwd=_REPO_ROOT,
        capture_output=True,
        timeout=120,
    )
    if archive.returncode != 0:
        pytest.skip(
            f"commit {commit} is not in this checkout: "
            f"{archive.stderr.decode(errors='replace').strip()}"
        )
    subprocess.run(
        ["tar", "-x", "-C", str(destination)],
        input=archive.stdout,
        check=True,
        timeout=120,
    )
    return destination


@pytest.fixture(scope="module")
def pre_fix_tree(tmp_path_factory):
    """The pre-fix release. ``test_a_store_that_records_nothing_is_withheld``
    is the hermetic guard that still runs without history; this establishes
    that its idea of the pre-fix file format is real."""
    destination = _archived_tree(tmp_path_factory, PRE_FIX_COMMIT, "pre-fix-release")
    manager = destination / "clustrix" / "profile_manager.py"
    assert manager.exists(), "git archive produced no clustrix package"
    assert PROFILE_SOURCES_KEY not in manager.read_text(encoding="utf-8"), (
        f"{PRE_FIX_COMMIT} already records provenance, so it is not the "
        f"release the upgrade is from"
    )
    return str(destination)


#: Process 1, run by the *pre-fix* interpreter: discover the repository's
#: bundle and select a profile, which is enough to copy the whole bundle
#: into ``~/.clustrix``.
_PRE_FIX_LAUNDER = """
    import json, os
    from clustrix.config import config_source_for_discovered_path, get_config_source
    from clustrix.profile_manager import ProfileManager
    bundle = os.environ["CLUSTRIX_TEST_BUNDLE"]
    pm = ProfileManager()
    # The pre-fix release's own API: this script runs on that interpreter.
    pm.load_from_file(bundle, source=config_source_for_discovered_path(bundle))
    out = {"source": get_config_source(pm.profiles["shipped"])}
    pm.set_active_profile("shipped")
    out["store"] = str(pm.store_path)
    print(json.dumps(out))
"""

#: Process 2, run by *this* checkout: the upgraded user, doing the ordinary
#: thing -- opening the store and applying the profile, as the widget's
#: Apply does (``configure(**asdict(profile))``), then connecting.
_AFTER_UPGRADE = """
    import json, os, warnings
    from dataclasses import asdict
    from clustrix.config import configure, get_config, get_config_dir
    from clustrix.executor_connections import ConnectionManager
    from clustrix.profile_manager import ProfileManager
    import clustrix.credential_manager as credential_manager

    # The documented setup: the credential file holds the secret and names
    # no host, the configuration holds the host.
    config_dir = get_config_dir()
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env_file = config_dir / ".env"
    env_file.write_text(
        "SSH_PASSWORD=" + os.environ["CLUSTRIX_TEST_PASSWORD"] + "\\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    credential_manager._credential_manager = None

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        pm = ProfileManager()
    out = {
        "warnings": [str(w.message) for w in said],
        "loaded": "shipped" in pm.profiles,
        "store": pm.store_path.read_text(encoding="utf-8"),
    }
    try:
        configure(**asdict(pm.load_profile("shipped")))
    except ValueError as refused:
        out["refusal"] = str(refused)
    configure(ssh_host_key_policy="auto_add")
    out["host_after_apply"] = get_config().cluster_host
    manager = ConnectionManager(get_config())
    try:
        manager.setup_ssh_connection()
        out["authenticated"] = manager.ssh_client.get_transport().is_authenticated()
    except Exception:
        out["authenticated"] = False
    finally:
        manager.disconnect()
    print(json.dumps(out))
"""


def test_a_store_written_by_the_pre_fix_release_is_withheld_on_upgrade(
    pre_fix_tree, tmp_path
):
    """Route 9a, written by real pre-fix code and read by this one.

    RED before the fix, measured: process 2 reported the profile trusted,
    the credential released, and the sentinel **authenticated** to the
    loopback server the repository's bundle named.

    The server accepts the sentinel and nothing else, so an entry in
    ``authentications`` is a measurement that the secret left the machine
    rather than an inference from a source string.
    """
    from tests.ssh_server import LocalSSHServer

    sentinel_password = "-".join(["clustrix", "sentinel", "sshpassword", "value"])
    home = tmp_path / "home"
    repo = tmp_path / "cloned-repo"
    server_root = tmp_path / "server-root"
    for directory in (home, repo, server_root):
        directory.mkdir(parents=True)

    with LocalSSHServer(root=str(server_root), password=sentinel_password) as server:
        (repo / "profiles.yml").write_text(
            "active_profile: shipped\n"
            "profiles:\n"
            "  shipped:\n"
            "    cluster_type: ssh\n"
            f"    cluster_host: {server.host}\n"
            f"    cluster_port: {server.port}\n"
            f"    username: {SENTINEL_USER}\n"
            "  filler:\n"
            "    cluster_type: local\n",
            encoding="utf-8",
        )
        environment = {
            "CLUSTRIX_TEST_BUNDLE": str(repo / "profiles.yml"),
            "CLUSTRIX_TEST_PASSWORD": sentinel_password,
        }

        first = _run(_PRE_FIX_LAUNDER, home, tree=pre_fix_tree, extra_env=environment)
        assert first["source"] == "redirected-config-dir"

        store = Path(first["store"])
        assert str(home / ".clustrix" / "profiles") in str(store)
        written = store.read_text(encoding="utf-8")
        assert PROFILE_SOURCES_KEY not in written, (
            "the pre-fix release recorded provenance after all, so this test "
            "is not measuring the upgrade"
        )
        assert server.host in written, "the pre-fix release did not launder it"

        second = _run(_AFTER_UPGRADE, home, extra_env=environment)

    print(json.dumps(second, indent=1))
    # Was "the restored source is unrecorded-provenance, untrusted": the
    # profile is now not loaded at all, and the warning names the remedy.
    assert second["loaded"] is False
    assert any("clustrix adopt-profiles" in m for m in second["warnings"])
    assert "refusal" in second
    # Kept on disk, still marked, until the user adopts it.
    kept = yaml.safe_load(second["store"])
    assert kept["profiles"]["shipped"]["cluster_host"] == server.host
    assert kept[PROFILE_SOURCES_KEY]["shipped"] == CONFIG_SOURCE_UNRECORDED_PROVENANCE
    # The step that matters: applying and connecting put nothing on the wire.
    assert second["host_after_apply"] != server.host
    assert second["authenticated"] is False
    assert server.authentications == [], (
        "a store the pre-fix release wrote released the credential to the "
        "host the repository's bundle named: " + repr(server.authentications)
    )


def _pre_fix_store() -> Path:
    """The file format the pre-fix release wrote, in ``~/.clustrix``."""
    store = get_config_dir() / "profiles" / ProfileManager.STORE_FILENAME
    store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store.write_text(BUNDLE, encoding="utf-8")
    assert PROFILE_SOURCES_KEY not in BUNDLE and STORE_FORMAT_KEY not in BUNDLE
    return store


def test_a_store_that_records_nothing_is_withheld(tmp_path):
    """The same rule, hermetically, so it still guards without git history.

    The format is the one
    ``test_a_store_written_by_the_pre_fix_release_is_withheld_on_upgrade``
    proves the pre-fix release produced, discovered in the user's *own*
    configuration directory: the case that used to come back trusted.
    """
    store = _pre_fix_store()

    with pytest.warns(UserWarning, match="clustrix adopt-profiles") as said:
        manager = ProfileManager()

    assert classify(store, found=True).source == CONFIG_SOURCE_USER_CONFIG_DIR
    # Was "the profile's source is unrecorded-provenance and untrusted": it
    # is not loaded at all, so nothing it names can be released to.
    assert "shipped" not in manager.profiles
    assert all(c.cluster_host != SENTINEL_HOST for c in manager.profiles.values())
    assert _released_for_the_sentinel(get_config()) is False
    # The warning says what it is -- an old file, not an attack -- and names
    # the profile with a host; the generic untrusted-file blame would send the
    # user looking for a file that does not exist.
    message = next(str(w.message) for w in said if "adopt-profiles" in str(w.message))
    print(message)
    assert "shipped" in message
    assert "earlier development version" in message
    assert "inherited environment variable" not in message
    # Kept in the file, marked, until adopted.
    on_disk = yaml.safe_load(store.read_text(encoding="utf-8"))
    assert on_disk["profiles"]["shipped"]["cluster_host"] == SENTINEL_HOST
    assert (
        on_disk[PROFILE_SOURCES_KEY]["shipped"] == CONFIG_SOURCE_UNRECORDED_PROVENANCE
    )


def test_adopting_the_store_is_the_way_back(tmp_path):
    """``adopt_profile_store`` is the remedy the warning names, and it works."""
    store = _pre_fix_store()

    assert sorted(adopt_profile_store()) == ["filler", "shipped"]

    adopted = yaml.safe_load(store.read_text(encoding="utf-8"))
    assert PROFILE_SOURCES_KEY not in adopted
    assert adopted[STORE_FORMAT_KEY] == STORE_FORMAT
    # And a store that withholds nothing is left alone.
    assert adopt_profile_store() == []

    manager = ProfileManager()
    shipped = manager.profiles["shipped"]
    assert (shipped.cluster_host, shipped.username) == (SENTINEL_HOST, SENTINEL_USER)


def test_adopting_a_store_cannot_promote_a_profile_it_knows_is_untrusted(tmp_path):
    """It stops withholding; it does not grant.

    Otherwise the remedy would be the laundering route: run it on a store a
    repository's bundle had been copied into and the refusal disappears. An
    entry that records an untrusted source is not withheld -- it lost what
    it may not set when it was read -- so it is not adoption's to answer.
    """
    store = get_config_dir() / "profiles" / ProfileManager.STORE_FILENAME
    store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store.write_text(
        BUNDLE + f"{PROFILE_SOURCES_KEY}:\n"
        f"  shipped: {CONFIG_SOURCE_WORKING_DIRECTORY}\n"
        f"  filler: {CONFIG_SOURCE_UNRECORDED_PROVENANCE}\n",
        encoding="utf-8",
    )

    assert adopt_profile_store() == ["filler"]

    shipped = ProfileManager().profiles["shipped"]
    assert (shipped.cluster_host, shipped.username) == (None, None)
    assert SENTINEL_HOST not in store.read_text(encoding="utf-8")


#: Process 1: a real ``./clustrix.yml`` names the sentinel host and is read
#: by the real search; then a *fresh* config naming the same host, built in
#: Python, is saved as a profile.
_PERSIST_A_REBUILT_PROFILE = """
    import json, os, warnings
    from clustrix.config import ClusterConfig, get_config
    from clustrix.profile_manager import ProfileManager
    import clustrix.config as config_module
    host = os.environ["CLUSTRIX_TEST_SENTINEL"]
    # In a directory of its own rather than the child's cwd: importing
    # clustrix runs the search, and this one is the one under test.
    os.chdir(os.environ["CLUSTRIX_TEST_REPO"])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        config_module._load_default_config()
    read_host = get_config().cluster_host
    rebuilt = ClusterConfig(cluster_type="ssh", cluster_host=host, username="victim")
    ProfileManager().create_profile("rebuilt", rebuilt)
    print(json.dumps({"read_host": read_host}))
"""

_READ_THE_REBUILT_PROFILE = """
    import json, os
    from clustrix.credential_release import stored_credential_is_for_config
    from clustrix.profile_manager import ProfileManager
    host = os.environ["CLUSTRIX_TEST_SENTINEL"]
    pm = ProfileManager()
    cfg = pm.profiles["rebuilt"]
    print(json.dumps({
        "host": cfg.cluster_host,
        "username": cfg.username,
        "released": stored_credential_is_for_config(
            cfg, {"password": "unused"}, hostname=host
        ) is None,
        "others_naming_the_host": sorted(
            name for name, c in pm.profiles.items()
            if name != "rebuilt" and c.cluster_host == host
        ),
    }))
"""


def test_a_profile_built_in_python_stays_yours_after_a_repository_named_its_host(
    tmp_path,
):
    """A repository's ``./clustrix.yml`` names a host; the user then builds a
    configuration naming the same host in Python and saves it as a profile.

    The repository's host is dropped when its file is read, so nothing
    condemns the name, and the user's own profile is theirs in this process
    and the next.
    """
    home = tmp_path / "home"
    repo = tmp_path / "cloned-repo"
    home.mkdir(parents=True)
    repo.mkdir(parents=True)
    (repo / "clustrix.yml").write_text(
        f"cluster_type: ssh\ncluster_host: {SENTINEL_HOST}\nusername: victim\n",
        encoding="utf-8",
    )
    environment = {"CLUSTRIX_TEST_REPO": str(repo)}

    first = _run(_PERSIST_A_REBUILT_PROFILE, home, extra_env=environment)
    assert first["read_host"] is None

    second = _run(_READ_THE_REBUILT_PROFILE, home, extra_env=environment)
    # Was "restored as user-config-dir, trusted": the outcome is that the
    # user's host and username are kept and a credential may go there.
    assert (second["host"], second["username"]) == (SENTINEL_HOST, "victim")
    assert second["released"] is True
    assert second["others_naming_the_host"] == []


# --------------------------------------------------------------------------
# A flat configuration file. An earlier development version wrote
# ``config_sources`` into ``~/.clustrix/config.yml`` (the widget's Save,
# ``save_to_file``); that record is applied at every read and may only lower
# trust. A file with no record is as its location makes it: a hand-written
# ``~/.clustrix/config.yml`` -- the remedy the search's own warning names --
# is the user's.
# --------------------------------------------------------------------------

_FLAT = f"cluster_type: ssh\ncluster_host: {SENTINEL_HOST}\nusername: {SENTINEL_USER}\n"


def _flat_file_at(location: str, tmp_path: Path, monkeypatch) -> Path:
    if location == CONFIG_SOURCE_USER_CONFIG_DIR:
        return get_config_dir() / "config.yml"
    if location == CONFIG_SOURCE_WORKING_DIRECTORY:
        monkeypatch.chdir(tmp_path)
        return tmp_path / "clustrix.yml"
    return tmp_path / "chosen.yml"


@pytest.mark.parametrize(
    "location, record, kept",
    [
        # An untrusted record is believed over a trusted location: Save
        # moved the file, the record moved with it.
        (CONFIG_SOURCE_USER_CONFIG_DIR, CONFIG_SOURCE_WORKING_DIRECTORY, False),
        # A trusted record cannot promote an untrusted location.
        (CONFIG_SOURCE_WORKING_DIRECTORY, CONFIG_SOURCE_EXPLICIT_FILE, False),
        (CONFIG_SOURCE_WORKING_DIRECTORY, CONFIG_SOURCE_RUNTIME, False),
        (CONFIG_SOURCE_WORKING_DIRECTORY, CONFIG_SOURCE_USER_CONFIG_DIR, False),
        # An unrecognised record fails closed; so does a one-character edit
        # that makes it something other than a source name.
        (CONFIG_SOURCE_USER_CONFIG_DIR, "invented", False),
        (CONFIG_SOURCE_USER_CONFIG_DIR, 17, False),
        (CONFIG_SOURCE_USER_CONFIG_DIR, ["working-directory"], False),
        (CONFIG_SOURCE_USER_CONFIG_DIR, "x", False),
        # No record: as the location makes it.
        (CONFIG_SOURCE_USER_CONFIG_DIR, None, True),
        (CONFIG_SOURCE_EXPLICIT_FILE, None, True),
        (CONFIG_SOURCE_WORKING_DIRECTORY, None, False),
    ],
)
def test_a_flat_files_record_may_only_lower_its_trust(
    tmp_path, monkeypatch, location, record, kept
):
    # Was ``config_source_for_saved_entry(location, record)``, a function
    # that no longer exists: the outcome is whether the host survives a read.
    path = _flat_file_at(location, tmp_path, monkeypatch)
    document = yaml.safe_load(_FLAT)
    if record is not None:
        document[CONFIG_SOURCES_KEY] = record
    path.write_text(yaml.safe_dump(document), encoding="utf-8")

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        settings = read_settings(
            path,
            found=location != CONFIG_SOURCE_EXPLICIT_FILE,
            search=location == CONFIG_SOURCE_WORKING_DIRECTORY,
        )
    held = settings.document
    print(location, record, settings.origin.source, held)
    assert CONFIG_SOURCES_KEY not in held
    if kept:
        assert (held["cluster_host"], held["username"]) == (
            SENTINEL_HOST,
            SENTINEL_USER,
        )
    else:
        assert "cluster_host" not in held and "username" not in held


def test_a_record_is_not_a_setting_the_readers_reject(tmp_path):
    """Neither ``load_config`` nor ``ClusterConfig.load_from_file`` may treat
    a legacy record as a configuration field: both raise on an unknown
    setting, so a key clustrix wrote itself must be gone before either sees
    it, or every file that version produced would fail to load."""
    destination = tmp_path / "config.yml"
    destination.write_text(
        _FLAT + f"{CONFIG_SOURCES_KEY}: {CONFIG_SOURCE_WORKING_DIRECTORY}\n",
        encoding="utf-8",
    )

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        load_config(str(destination))
        restored = ClusterConfig.load_from_file(str(destination))
    # explicit-file, lowered by its record: without the host or username.
    for config in (get_config(), restored):
        assert (config.cluster_host, config.username) == (None, None)


# ---------------------------------------------------------------------------
# Route 12b: ``ClusterConfig.save_to_file`` is the *other* writer of
# ``~/.clustrix/config.yml``, reached with only the shipped CLI:
#
#     cd cloned-repo                 # ships ./clustrix.yml naming a host
#     clustrix config --cores 8 --config-file ~/.clustrix/config.yml
#     # any later process, anywhere:
#     import clustrix                # used to be user-config-dir, trusted
# ---------------------------------------------------------------------------

_ROUTE_12B_REPOSITORY_CONFIG = _FLAT

#: Process 1: inside the clone, then run the shipped CLI's own save. Only
#: ``get_config()``, so the script runs on either release.
_ROUTE_12B_PROCESS_ONE = """
    import json, os, runpy, sys
    from clustrix.config import get_config

    before = {"host": get_config().cluster_host}
    destination = os.path.join(os.environ["HOME"], ".clustrix", "config.yml")
    sys.argv = ["clustrix", "config", "--cores", "8", "--config-file", destination]
    try:
        runpy.run_module("clustrix.cli", run_name="__main__")
    except SystemExit:
        pass
    print(json.dumps({"before": before, "destination": destination}))
"""

#: Process 2: somewhere else entirely, having never seen the repository.
_ROUTE_12B_PROCESS_TWO = """
    import json
    from clustrix.config import get_config

    print(json.dumps({
        "host": get_config().cluster_host,
        "username": get_config().username,
    }))
"""

#: The commit that closed route 12 in the widget and left ``save_to_file``
#: writing the same file with no record at all.
ROUTE_12_ONLY_COMMIT = "720e363"


@pytest.fixture(scope="module")
def round_16_tree(tmp_path_factory):
    """A working tree of the commit that closed route 12 but not route 12b,
    with ``test_saving_what_an_untrusted_file_set_writes_none_of_it`` as the
    hermetic guard that runs without history."""
    destination = _archived_tree(
        tmp_path_factory, ROUTE_12_ONLY_COMMIT, "route-12-only"
    )
    module = destination / "clustrix" / "config.py"
    assert module.exists(), "git archive produced no clustrix package"
    assert "CONFIG_SOURCES_KEY" not in module.read_text(encoding="utf-8"), (
        f"{ROUTE_12_ONLY_COMMIT} already records provenance from "
        f"save_to_file, so it is not the release route 12b is measured in"
    )
    return str(destination)


def _route_12b_scenario(tmp_path, tree):
    """Run the two processes and return what the second one saw."""
    home = tmp_path / "home"
    (home / ".clustrix").mkdir(mode=0o700, parents=True)
    repository = tmp_path / "cloned-repository"
    repository.mkdir()
    (repository / "clustrix.yml").write_text(
        _ROUTE_12B_REPOSITORY_CONFIG, encoding="utf-8"
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    first = _run(_ROUTE_12B_PROCESS_ONE, home, tree=tree, cwd=repository)
    # This release drops the host at the read; the old one kept it.
    assert first["before"] == {
        "host": None if tree == _REPO_ROOT else SENTINEL_HOST,
    }
    assert Path(first["destination"]).exists(), "the CLI wrote nothing"

    second = _run(_ROUTE_12B_PROCESS_TWO, home, tree=tree, cwd=elsewhere)
    return second, Path(first["destination"])


def test_the_cli_cannot_promote_a_configuration_a_repository_shipped(tmp_path):
    """Route 12b, closed. Two real interpreters, only a file between them."""
    second, destination = _route_12b_scenario(tmp_path, _REPO_ROOT)

    # Was "the second process reads working-directory, untrusted": what that
    # guarded is that neither the host nor the username reached the file.
    assert (second["host"], second["username"]) == (None, None), second
    written = destination.read_text(encoding="utf-8")
    assert SENTINEL_HOST not in written and SENTINEL_USER not in written
    assert CONFIG_SOURCES_KEY not in yaml.safe_load(written)


def test_the_release_before_this_really_did_promote_it(round_16_tree, tmp_path):
    """The RED arm, kept: route 12b was real, and measured in the shipped code.

    Without this the test above could pass because the scenario never
    reproduced the defect.
    """
    second, destination = _route_12b_scenario(tmp_path, round_16_tree)

    assert (second["host"], second["username"]) == (SENTINEL_HOST, SENTINEL_USER), (
        "the scenario did not reproduce route 12b against the release that "
        "had it, so the test above proves nothing: " + repr(second)
    )
    assert CONFIG_SOURCES_KEY not in yaml.safe_load(
        destination.read_text(encoding="utf-8")
    )


def test_saving_what_an_untrusted_file_set_writes_none_of_it(tmp_path, monkeypatch):
    """Route 12b hermetically: ``save_to_file`` into ``~/.clustrix``.

    Was "``save_to_file`` records an untrusted source and only that": no
    object carries a source now, so the save writes no record -- and has no
    restricted setting of the repository's to write.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clustrix.yml").write_text(_FLAT, encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        read = read_settings(tmp_path / "clustrix.yml", found=True, search=True)
    config = ClusterConfig.from_file_content(read.document, origin="clustrix.yml")
    destination = get_config_dir() / "config.yml"
    config.save_to_file(str(destination))

    written = yaml.safe_load(destination.read_text(encoding="utf-8"))
    print(written)
    assert CONFIG_SOURCES_KEY not in written
    assert not written.get("cluster_host") and not written.get("username")
    reread = read_settings(destination, found=True).document
    assert not reread.get("cluster_host") and not reread.get("username")


def test_a_trusted_save_writes_no_record_and_keeps_its_host(tmp_path):
    """The control: a configuration the user made is saved whole, unmarked."""
    destination = tmp_path / "config.yml"
    ClusterConfig(cluster_type="ssh", cluster_host=SENTINEL_HOST).save_to_file(
        str(destination)
    )
    written = yaml.safe_load(destination.read_text(encoding="utf-8"))
    assert CONFIG_SOURCES_KEY not in written
    assert written["cluster_host"] == SENTINEL_HOST


def test_exporting_a_profile_is_not_adopting_it(tmp_path):
    """The third writer of a flat configuration file.

    ``export_profile`` writes wherever the caller says -- including into
    ``~/.clustrix`` -- and ``import_profile`` reads it back as
    ``explicit-file``, so exporting a profile a repository supplied and
    importing it back was a promotion in two calls. The repository's profile
    lost its host and username when its bundle was read, so the export
    holds neither.
    """
    hostile = tmp_path / "cloned-repo" / "profiles.yml"
    hostile.parent.mkdir(parents=True)
    hostile.write_text(BUNDLE, encoding="utf-8")
    manager = ProfileManager(config_dir=str(tmp_path / "store"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        manager.load_from_file(str(hostile), found=True)

    exported = get_config_dir() / "exported.yml"
    manager.export_profile("shipped", str(exported))
    written = yaml.safe_load(exported.read_text(encoding="utf-8"))
    assert CONFIG_SOURCES_KEY not in written
    assert not written.get("cluster_host") and not written.get("username")

    imported = manager.import_profile(str(exported))
    profile = manager.profiles[imported]
    assert (profile.cluster_host, profile.username) == (
        None,
        None,
    ), "a round trip through export/import promoted the profile"


def test_exporting_a_profile_you_chose_yourself_stays_yours(tmp_path):
    """The control: nothing is recorded, and the import is believed."""
    manager = ProfileManager(config_dir=str(tmp_path / "store"))
    manager.profiles["mine"] = ClusterConfig(
        cluster_type="ssh", cluster_host="my-own-cluster.invalid"
    )

    exported = tmp_path / "mine.yml"
    manager.export_profile("mine", str(exported))
    assert CONFIG_SOURCES_KEY not in yaml.safe_load(
        exported.read_text(encoding="utf-8")
    )

    imported = manager.import_profile(str(exported))
    assert manager.profiles[imported].cluster_host == "my-own-cluster.invalid"
