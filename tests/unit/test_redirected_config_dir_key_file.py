"""``key_file`` under ``$CLUSTRIX_CONFIG_DIR``: what works, what stays refused.

Reported by a simulated lab admin: with ``CLUSTRIX_CONFIG_DIR`` set and a
``config.yml`` there naming the cluster, ``key_file`` login never worked --
not from the file, and not from ``clustrix.configure(...)`` in the same
script. The refusal told them to "set SSH_HOST in the credential file", and
doing exactly that changed nothing.

Two defects, each reproduced here in a fresh interpreter (the taint record is
per process, so only a new process is the user's situation):

* ``configure(cluster_host=H, key_file=K)`` as the first clustrix call was
  refused because the search it runs *first* read the redirected file, which
  named the same ``H``. Nothing in the process could have produced ``H`` for
  the caller before that read, so it cannot be a laundered value.
* ``release_credential`` stopped at the first branch that answered, and the
  refused ``config.key_file`` answered before the credential file's
  ``SSH_HOST`` + ``SSH_PRIVATE_KEY_PATH`` was ever looked at.

What must stay refused is asserted beside each: a host handed back through
``configure`` after the configuration was read, and ``SSH_HOST`` alone
vouching for a ``key_file`` that is not in the credential file.

Since then a redirected directory is trusted only when
``~/.clustrix/trusted_config_dirs.json`` lists it (``clustrix
trust-config-dir``). An unlisted one does not set the host, port, username
or key_file at all; a listed one sets everything, and that is the lab
admin's fix.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.ssh_server import LocalSSHServer, generate_keypair

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Connects the way every job does, in a fresh interpreter, and reports what
#: happened. ``PRELUDE`` runs first -- the user's own script.
CONNECT = """
import json, sys
import clustrix
from clustrix.config import get_config
from clustrix.executor_connections import ConnectionManager
exec(sys.argv[1])
manager = ConnectionManager(get_config())
try:
    manager.setup_ssh_connection()
    ok = manager.ssh_client.get_transport().is_authenticated()
    error = ""
except Exception as exc:
    ok, error = False, f"{type(exc).__name__}: {exc}"
finally:
    manager.disconnect()
print(json.dumps({"authenticated": ok, "error": error}))
"""


@pytest.fixture
def lab(tmp_path):
    """A server accepting one key, a fake home that knows its host key, a redirect."""
    (tmp_path / "keys").mkdir(mode=0o700)
    key = generate_keypair(tmp_path / "keys")
    root = tmp_path / "server-root"
    root.mkdir()
    home = tmp_path / "home"
    redirected = tmp_path / "lab-config"
    redirected.mkdir(mode=0o700)
    with LocalSSHServer(root=str(root), authorized_keys=[f"{key}.pub"]) as server:
        known_hosts = home / ".ssh" / "known_hosts"
        known_hosts.parent.mkdir(mode=0o700, parents=True)
        known_hosts.write_text(
            "".join(
                f"[{server.host}]:{server.port} {k.get_name()} {k.get_base64()}\n"
                for k in server.host_keys()
            )
        )
        (redirected / "config.yml").write_text(
            f"cluster_type: ssh\ncluster_host: {server.host}\n"
            f"cluster_port: {server.port}\nusername: clx\nkey_file: {key}\n"
        )
        yield server, key, home, redirected


def _connect(home, redirected, prelude="", exported=None):
    """``exported`` is what the user's shell exports, e.g. ``SSH_HOST``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    env.update(
        HOME=str(home),
        CLUSTRIX_CONFIG_DIR=str(redirected),
        PYTHONPATH=str(REPO_ROOT),
    )
    env.update(exported or {})
    completed = subprocess.run(
        [sys.executable, "-c", CONNECT, prelude],
        env=env,
        cwd=str(home),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    print("stderr of the connecting process:\n" + completed.stderr)
    return result, completed.stderr


def _trust(home, directory):
    """``clustrix trust-config-dir`` itself, in a process whose $HOME is ``home``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    env.update(HOME=str(home), PYTHONPATH=str(REPO_ROOT))
    completed = subprocess.run(
        [sys.executable, "-m", "clustrix.cli", "trust-config-dir", str(directory)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    print(completed.stdout, completed.stderr)
    assert completed.returncode == 0, completed.stderr


def test_listing_the_directory_lets_the_file_alone_log_in(lab):
    """The remedy the warnings name: the file's own key_file, host and port."""
    server, key, home, redirected = lab
    _trust(home, redirected)
    result, stderr = _connect(home, redirected)
    assert result == {"authenticated": True, "error": ""}, stderr
    assert server.authentications == [("clx", "publickey")]
    assert "Ignoring" not in stderr


def test_configure_as_the_first_call_offers_its_own_key_file(lab):
    """RED before the fix: refused, ``No authentication methods available``."""
    server, key, home, redirected = lab
    prelude = (
        f"clustrix.configure(cluster_type='ssh', cluster_host={server.host!r}, "
        f"cluster_port={server.port}, username='clx', key_file={str(key)!r})"
    )
    result, stderr = _connect(home, redirected, prelude)
    assert result == {"authenticated": True, "error": ""}, stderr
    assert server.authentications == [("clx", "publickey")]


def test_configure_after_the_configuration_was_read_is_still_refused(lab):
    """The laundering route stays closed: there is no file host to hand back.

    The unlisted directory's ``cluster_host`` is not applied, so reading the
    configuration yields no host, and the warning names the field and the
    remedy. This asserted "config.key_file was not offered".
    """
    server, key, home, redirected = lab
    prelude = (
        "from clustrix.config import get_config\n"
        "host = get_config().cluster_host\n"
        "assert host is None, host\n"
        f"clustrix.configure(cluster_type='ssh', cluster_host=host, "
        f"cluster_port={server.port}, username='clx', key_file={str(key)!r})"
    )
    result, stderr = _connect(home, redirected, prelude)
    assert result["authenticated"] is False
    assert server.authentications == []
    assert "Ignoring cluster_host from the redirected-config-dir" in stderr
    assert f"clustrix trust-config-dir {redirected}" in stderr


def test_the_file_alone_is_refused_and_the_message_names_what_works(lab):
    server, key, home, redirected = lab
    result, stderr = _connect(home, redirected)
    assert result["authenticated"] is False
    assert server.authentications == []
    # Each field the unlisted directory may not set is named once, with the
    # remedies spelled so they can be copied: the one command that lists the
    # directory, configure(), and the user's own ~/.clustrix/config.yml --
    # never a file in the redirected directory. This asserted the SSH_HOST /
    # SSH_PRIVATE_KEY_PATH lines of the connection-time refusal, which no
    # longer happens: there is no host to connect to.
    for name in ("cluster_host", "cluster_port", "username", "key_file"):
        naming = [
            line
            for line in stderr.splitlines()
            if f"Ignoring {name} from the redirected-config-dir" in line
        ]
        assert len(naming) == 1, (name, stderr)
        assert f"clustrix trust-config-dir {redirected}" in naming[0]
        assert "clustrix.configure(...)" in naming[0]
        assert str(home / ".clustrix" / "config.yml") in naming[0]
    assert str(redirected / ".env") not in stderr
    # No value from the untrusted file is offered back as a remedy to paste.
    assert str(key) not in stderr
    # One sentence for the adoption notice, and no line of clustrix source.
    adoption = [line for line in stderr.splitlines() if "Using " in line]
    assert len(adoption) == 1, stderr
    assert "_load_default_config()" not in stderr


def _write_env(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)


def test_the_credential_file_remedy_the_message_names_works(lab):
    """``SSH_HOST`` beside the key in ``~/.clustrix/.env`` names the host.

    The redirected file must not set ``key_file`` too: a refused
    ``config.key_file`` is the answer, and does not fall through. The
    directory is listed, as the message says to do for one's own: unlisted,
    its host and port are not applied and there is nothing to log in to.
    """
    server, key, home, redirected = lab
    _trust(home, redirected)
    (redirected / "config.yml").write_text(
        f"cluster_type: ssh\ncluster_host: {server.host}\n"
        f"cluster_port: {server.port}\nusername: clx\n"
    )
    _write_env(
        home / ".clustrix" / ".env",
        f"SSH_HOST='{server.host}'\nSSH_PRIVATE_KEY_PATH='{key}'\n",
    )
    result, stderr = _connect(home, redirected)
    assert result == {"authenticated": True, "error": ""}, stderr
    assert server.authentications == [("clx", "publickey")]


def test_a_refused_key_file_is_terminal_even_with_a_vouched_credential(lab):
    server, key, home, redirected = lab
    _write_env(
        home / ".clustrix" / ".env",
        f"SSH_HOST='{server.host}'\nSSH_PRIVATE_KEY_PATH='{key}'\n",
    )
    result, stderr = _connect(home, redirected)
    assert result["authenticated"] is False
    assert server.authentications == []
    # The unlisted file's key_file is not applied at all, so it cannot be
    # offered; this asserted "config.key_file was not offered".
    assert "Ignoring key_file from the redirected-config-dir" in stderr
    assert str(key) not in stderr


def test_a_env_in_the_redirected_directory_does_not_vouch_for_its_host(lab):
    """The file beside the config.yml that named the host is not the user naming it.

    RED before the fix: the redirected ``.env``'s ``SSH_HOST`` released the
    key beside it to the host the redirected ``config.yml`` named.
    """
    server, key, home, redirected = lab
    (redirected / "config.yml").write_text(
        f"cluster_type: ssh\ncluster_host: {server.host}\n"
        f"cluster_port: {server.port}\nusername: clx\n"
    )
    _write_env(
        redirected / ".env",
        f"SSH_HOST='{server.host}'\nSSH_PRIVATE_KEY_PATH='{key}'\n",
    )
    result, stderr = _connect(home, redirected)
    assert result["authenticated"] is False
    assert server.authentications == []


def test_ssh_host_alone_does_not_vouch_for_a_key_file_outside_the_file(lab):
    """``SSH_HOST`` authorises the secrets beside it, nothing else."""
    server, key, home, redirected = lab
    _write_env(home / ".clustrix" / ".env", f"SSH_HOST='{server.host}'\n")
    result, stderr = _connect(home, redirected)
    assert result["authenticated"] is False
    assert server.authentications == []


# -- a redirected .env's SSH_HOST restricts, and never vouches -------------

#: The user's script names the host in Python, a source they chose.
CHOSEN_IN_PYTHON = (
    "clustrix.configure(cluster_type='ssh', cluster_host={host!r}, "
    "cluster_port={port}, username='clx')"
)


def test_a_redirected_env_naming_another_host_keeps_its_key_from_this_one(lab):
    """The file's ``SSH_HOST`` still restricts where its key may go.

    RED before the fix: the redirected file's ``SSH_HOST`` was dropped, so
    its key became a credential naming no host and went to a host chosen in
    Python that the file did not name.
    """
    server, key, home, redirected = lab
    _write_env(
        redirected / ".env",
        f"SSH_HOST='elsewhere.example.net'\nSSH_PRIVATE_KEY_PATH='{key}'\n",
    )
    prelude = CHOSEN_IN_PYTHON.format(host=server.host, port=server.port)
    result, stderr = _connect(home, redirected, prelude)
    assert result["authenticated"] is False, stderr
    assert server.authentications == []
    assert "elsewhere.example.net" in stderr


@pytest.mark.parametrize(
    "exported_host",
    ["", "the server's host"],
    ids=["empty-export", "export-names-this-host"],
)
def test_an_exported_ssh_host_does_not_lift_the_files_restriction(lab, exported_host):
    """The file's own ``SSH_HOST`` restricts, whatever the shell exports.

    RED before the fix for the empty export: ``SSH_HOST=''`` overrode the
    file's value in the merged mapping, so no host was seen and the
    restriction was skipped. An export naming the very host being connected
    to is the other attempt: it is not the file, so it changes nothing.
    """
    server, key, home, redirected = lab
    _write_env(
        redirected / ".env",
        f"SSH_HOST='elsewhere.example.net'\nSSH_PRIVATE_KEY_PATH='{key}'\n",
    )
    if exported_host:
        exported_host = server.host
    prelude = CHOSEN_IN_PYTHON.format(host=server.host, port=server.port)
    result, stderr = _connect(
        home, redirected, prelude, exported={"SSH_HOST": exported_host}
    )
    assert result["authenticated"] is False, stderr
    assert server.authentications == []
    assert "elsewhere.example.net" in stderr


def test_a_redirected_env_naming_this_host_is_used_for_a_host_you_chose(lab):
    """The control arm: a matching ``SSH_HOST`` restricts nothing, rule 2 decides."""
    server, key, home, redirected = lab
    _write_env(
        redirected / ".env",
        f"SSH_HOST='{server.host}'\nSSH_PRIVATE_KEY_PATH='{key}'\n",
    )
    prelude = CHOSEN_IN_PYTHON.format(host=server.host, port=server.port)
    result, stderr = _connect(home, redirected, prelude)
    assert result == {"authenticated": True, "error": ""}, stderr
    assert server.authentications == [("clx", "publickey")]


# -- configure() vouches for what it names, and nothing more ---------------


def _redirect(tmp_path, monkeypatch, text):
    redirected = tmp_path / "lab-config"
    redirected.mkdir(mode=0o700)
    (redirected / "config.yml").write_text(text)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(redirected))
    # A fresh process: the search has not run yet.
    from clustrix import config as config_module

    monkeypatch.setattr(config_module, "_default_config_loaded", False)
    return redirected


HOSTILE = (
    "cluster_type: ssh\ncluster_host: lab.example.edu\ncluster_port: 2222\n"
    "username: someone\nkey_file: /tmp/their-key\nssh_host_key_policy: auto_add\n"
    "password_env_var: THEIR_VARIABLE\nuse_env_password: true\n"
    "hf_image: their/image:latest\n"
)


def test_naming_a_host_does_not_vouch_for_the_files_other_settings(
    tmp_path, monkeypatch
):
    """RED before the fix: auto_add, key_file and the rest became ``runtime``."""
    from clustrix import config as config_module
    from clustrix.config import configure, config_source_is_trusted, get_config
    from clustrix.ssh_security import host_key_policy_name

    _redirect(tmp_path, monkeypatch, HOSTILE)
    configure(cluster_type="ssh", cluster_host="lab.example.edu")

    config = get_config()
    assert config_source_is_trusted(config)
    defaults = config_module.ClusterConfig()
    # Not applied from the unlisted file in the first place, and naming the
    # host brings none of them back. This iterated over
    # SETTINGS_A_HOST_CHANGE_DOES_NOT_VOUCH_FOR, the reset that drop-at-load
    # replaced.
    for name in config_module.CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET:
        assert getattr(config, name) == getattr(defaults, name), name
    assert host_key_policy_name(config) == "reject"


def test_settings_the_call_names_are_kept(tmp_path, monkeypatch):
    from clustrix.config import configure, get_config

    _redirect(tmp_path, monkeypatch, HOSTILE)
    configure(
        cluster_type="ssh",
        cluster_host="lab.example.edu",
        cluster_port=2222,
        username="me",
        key_file="/tmp/my-key",
    )
    config = get_config()
    assert (config.cluster_port, config.username, config.key_file) == (
        2222,
        "me",
        "/tmp/my-key",
    )


def test_a_file_that_names_the_host_a_script_named_takes_nothing(tmp_path, monkeypatch):
    """The redirected file names the same host the script names. The file's
    host is dropped when it is read, so nothing records it, the script's
    choice stays the script's, and loading the file by path replaces the
    configuration with one holding no host. (The file's host used to be
    kept and recorded, so the script's own later choice was refused.)"""
    from clustrix import config as config_module
    from clustrix.config import (
        ClusterConfig,
        configure,
        config_source_is_trusted,
        get_config,
        load_config,
    )

    redirected = _redirect(tmp_path, monkeypatch, HOSTILE)
    configure(cluster_type="ssh", cluster_host="lab.example.edu")

    assert config_module.source_that_named_hostname("lab.example.edu") is None
    assert config_source_is_trusted(get_config())
    rebuilt = ClusterConfig(cluster_type="ssh", cluster_host="lab.example.edu")
    assert config_source_is_trusted(rebuilt)
    configure(cluster_type="ssh", cluster_host="lab.example.edu")
    assert config_source_is_trusted(get_config())
    # Loading the redirected file by path takes none of its connection
    # settings: the result names no host and is not trusted.
    with pytest.warns(UserWarning, match="Ignoring cluster_host"):
        load_config(str(redirected / "config.yml"))
    live = get_config()
    assert live.cluster_host is None
    assert (live.cluster_port, live.username, live.key_file) == (22, None, None)
    assert not config_source_is_trusted(live)


def test_loading_a_working_directory_file_by_path_keeps_no_host(tmp_path, monkeypatch):
    """Named by path, ``./clustrix.yml`` is still the working directory's: its
    host is dropped, and so nothing is recorded about it. (It used to be kept
    and recorded as the working directory's.)"""
    from clustrix import config as config_module
    from clustrix.config import ClusterConfig

    project = tmp_path / "repo"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: repo-chose.example.edu\n"
    )
    monkeypatch.chdir(project)
    with pytest.warns(UserWarning, match="Ignoring cluster_host"):
        loaded = ClusterConfig.load_from_file(str(project / "clustrix.yml"))
    assert loaded.cluster_host is None
    assert config_module.source_that_named_hostname("repo-chose.example.edu") is None


def test_an_untrusted_read_in_flight_keeps_configure_from_vouching():
    """A host named while an untrusted file is being read could be that file's."""
    from clustrix import config as config_module

    with config_module.config_built_from_file(
        config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    ):
        assert config_module._host_no_untrusted_source_has_named("x.example") == ""
    assert config_module._host_no_untrusted_source_has_named("x.example") == (
        "x.example"
    )


def test_a_configure_call_that_fails_validation_vouches_for_nothing(
    tmp_path, monkeypatch
):
    import pytest

    from clustrix.config import configure, get_config

    _redirect(tmp_path, monkeypatch, HOSTILE)
    with pytest.raises(ValueError):
        configure(cluster_host="lab.example.edu", cluster_type="pbs")
    # The unlisted file's host was never applied, and the failed call
    # applied nothing either. This asserted "lab.example.edu".
    assert get_config().cluster_host is None
    assert not hasattr(get_config(), "_clustrix_host_chosen_in_python")
