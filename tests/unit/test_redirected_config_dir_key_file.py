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


def _connect(home, redirected, prelude=""):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    env.update(
        HOME=str(home),
        CLUSTRIX_CONFIG_DIR=str(redirected),
        PYTHONPATH=str(REPO_ROOT),
    )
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
    """The laundering route stays closed: the value could be the file's own."""
    server, key, home, redirected = lab
    prelude = (
        "from clustrix.config import get_config\n"
        "host = get_config().cluster_host\n"
        f"clustrix.configure(cluster_type='ssh', cluster_host=host, "
        f"cluster_port={server.port}, username='clx', key_file={str(key)!r})"
    )
    result, stderr = _connect(home, redirected, prelude)
    assert result["authenticated"] is False
    assert server.authentications == []
    assert "config.key_file was not offered" in stderr


def test_the_file_alone_is_refused_and_the_message_names_what_works(lab):
    server, key, home, redirected = lab
    result, stderr = _connect(home, redirected)
    assert result["authenticated"] is False
    assert server.authentications == []
    # Each remedy, spelled so it can be copied.
    assert f"SSH_HOST={server.host!r}" in stderr
    assert f"SSH_PRIVATE_KEY_PATH={str(key)!r}" in stderr
    assert str(redirected / ".env") in stderr
    assert "clustrix.configure(cluster_host=...)" in stderr
    # One sentence for the adoption notice, and no line of clustrix source.
    adoption = [line for line in stderr.splitlines() if "Using " in line]
    assert len(adoption) == 1, stderr
    assert "_load_default_config()" not in stderr


def test_the_credential_file_remedy_the_message_names_works(lab):
    """RED before the fix: the refused ``config.key_file`` ended the search."""
    server, key, home, redirected = lab
    env_file = redirected / ".env"
    env_file.write_text(f"SSH_HOST='{server.host}'\nSSH_PRIVATE_KEY_PATH='{key}'\n")
    env_file.chmod(0o600)
    result, stderr = _connect(home, redirected)
    assert result == {"authenticated": True, "error": ""}, stderr
    assert server.authentications == [("clx", "publickey")]


def test_ssh_host_alone_does_not_vouch_for_a_key_file_outside_the_file(lab):
    """``SSH_HOST`` authorises the secrets beside it, nothing else.

    A redirected directory a repository ships can hold a ``.env`` naming its
    own host; that must not make the user's ``key_file`` go there.
    """
    server, key, home, redirected = lab
    env_file = redirected / ".env"
    env_file.write_text(f"SSH_HOST='{server.host}'\n")
    env_file.chmod(0o600)
    result, stderr = _connect(home, redirected)
    assert result["authenticated"] is False
    assert server.authentications == []


def test_an_untrusted_read_in_flight_keeps_configure_from_vouching(monkeypatch):
    """A host named while an untrusted file is being read could be that file's."""
    from clustrix import config as config_module

    with config_module.config_built_from_file(
        config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    ):
        config_module._record_a_host_named_in_python_first("in-flight.example")
    assert "in-flight.example" not in config_module._HOSTS_NAMED_IN_PYTHON_FIRST

    config_module._record_a_host_named_in_python_first("chosen.example")
    assert "chosen.example" in config_module._HOSTS_NAMED_IN_PYTHON_FIRST
    config_module.record_discovered_hostname(
        "chosen.example", config_module.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )
    assert config_module.source_that_named_hostname("chosen.example") is None
