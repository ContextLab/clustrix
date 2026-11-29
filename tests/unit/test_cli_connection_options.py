"""The CLI can configure a real connection and says what went wrong with one.

Reported by simulated users:

* ``clustrix config`` had no ``--port``, ``--key-file``, ``--partition`` or
  ``--remote-work-dir``, so the README's CLI could not describe a cluster
  on port 2222 with a key, and ``status`` then tried port 22;
* with a wrong port, ``status`` led with a message about stored credentials
  instead of saying the connection was refused;
* ``clustrix ssh-setup`` looked only in ``~/.ssh`` and said "No existing
  working SSH keys found" for the configured ``key_file``, which worked.

Each runs the installed ``clustrix`` entry point in a fresh process against
a real SSH server, with ``$HOME`` and the configuration directory isolated.
"""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from tests.ssh_server import LocalSSHServer, generate_keypair

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def account(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    key = generate_keypair(keys)
    root = tmp_path / "server-root"
    root.mkdir()
    home = tmp_path / "home"
    with LocalSSHServer(root=str(root), authorized_keys=[f"{key}.pub"]) as server:
        known_hosts = home / ".ssh" / "known_hosts"
        known_hosts.parent.mkdir(mode=0o700, parents=True)
        known_hosts.write_text(
            "".join(
                f"[{server.host}]:{server.port} {k.get_name()} {k.get_base64()}\n"
                for k in server.host_keys()
            )
        )
        yield server, key, home


def _clustrix(home, *args, cwd=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    env.pop("CLUSTRIX_CONFIG_DIR", None)
    env.update(HOME=str(home), PYTHONPATH=str(REPO_ROOT))
    completed = subprocess.run(
        [sys.executable, "-c", "from clustrix.cli import cli; cli()", *args],
        env=env,
        cwd=str(cwd or home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    print(f"$ clustrix {' '.join(args)}\n{completed.stdout}{completed.stderr}")
    return completed


def _configure(home, server, key, port=None):
    return _clustrix(
        home,
        "config",
        "--cluster-type",
        "slurm",
        "--cluster-host",
        server.host,
        "--port",
        str(port or server.port),
        "--username",
        "clx",
        "--key-file",
        str(key),
        "--partition",
        "debug",
        "--remote-work-dir",
        "/scratch/clx/jobs",
    )


def test_config_takes_port_key_partition_and_work_dir(account):
    server, key, home = account
    assert _configure(home, server, key).returncode == 0

    shown = _clustrix(home, "config")
    for line in (
        f"cluster_port: {server.port}",
        f"key_file: {key}",
        "default_partition: debug",
        "remote_work_dir: /scratch/clx/jobs",
    ):
        assert line in shown.stdout

    status = _clustrix(home, "status")
    assert status.returncode == 0, status.stdout + status.stderr
    assert "Connected" in status.stdout
    assert server.authentications == [("clx", "publickey")]


def test_a_wrong_port_says_connection_refused_and_nothing_about_credentials(
    account,
):
    server, key, home = account
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    assert _configure(home, server, key, port=closed_port).returncode == 0

    status = _clustrix(home, "status")
    assert status.returncode == 1
    assert f"Connection refused on {server.host}:{closed_port}" in status.stdout
    assert "credential" not in status.stdout + status.stderr


def test_ssh_setup_finds_the_configured_key_file(account):
    """RED before the fix: it prompted for a password, which stdin cannot give."""
    server, key, home = account
    assert _configure(home, server, key).returncode == 0

    setup = _clustrix(
        home,
        "ssh-setup",
        "--host",
        server.host,
        "--user",
        "clx",
        "--port",
        str(server.port),
    )
    assert setup.returncode == 0, setup.stdout + setup.stderr
    assert f"Found working SSH key: {key}" in setup.stdout


def test_ssh_setup_does_not_try_a_key_file_an_untrusted_file_named(account, tmp_path):
    """A cloned repository's ``clustrix.yml`` naming ``key_file`` and its own
    host must not have that key tried: the key goes through the credential
    gate, which refuses a working-directory file. Only ``--key-file`` given
    on the command line is used as given."""
    server, key, home = account
    project = tmp_path / "cloned-repo"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        f"cluster_type: ssh\ncluster_host: {server.host}\n"
        f"cluster_port: {server.port}\nusername: clx\nkey_file: {key}\n"
    )

    setup = _clustrix(
        home,
        "ssh-setup",
        "--host",
        server.host,
        "--user",
        "clx",
        "--port",
        str(server.port),
        cwd=project,
    )
    assert "Found working SSH key" not in setup.stdout
    assert setup.returncode != 0
    assert server.authentications == []

    named = _clustrix(
        home,
        "ssh-setup",
        "--host",
        server.host,
        "--user",
        "clx",
        "--port",
        str(server.port),
        "--key-file",
        str(key),
        cwd=project,
    )
    assert named.returncode == 0, named.stdout + named.stderr
    assert f"Found working SSH key: {key}" in named.stdout
