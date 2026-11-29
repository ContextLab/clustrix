"""A changed host key, and an unknown one, explained with commands that work.

Reported by simulated users:

* a host whose key changed gave paramiko's raw ``BadHostKeyException`` --
  two base64 blobs, no fingerprints, nothing about what to do;
* the unknown-host message's ``ssh-keyscan ... >> ~/.ssh/known_hosts`` failed
  on an account that had never used ssh, because ``~/.ssh`` did not exist.

Both run against a real SSH server, and the commands the messages print are
run through a real bash with ``$HOME`` pointed at the test's own home
(``tests/conftest.py`` isolates it; the real ``~/.ssh`` is never touched).
"""

import os
import re
import subprocess
from pathlib import Path

import paramiko
import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager
from clustrix.ssh_security import (
    HostKeyChangedError,
    HostKeyVerificationError,
    configure_host_key_policy,
    trust_offered_host_key,
    user_known_hosts_path,
)
from tests.ssh_server import LocalSSHServer, generate_keypair


def _connect(server, policy="reject"):
    client = paramiko.SSHClient()
    configure_host_key_policy(client, ClusterConfig(ssh_host_key_policy=policy))
    try:
        client.connect(
            server.host,
            port=server.port,
            username="tester",
            password="pw",
            look_for_keys=False,
            allow_agent=False,
            timeout=10,
        )
    finally:
        client.close()


def _record_an_impostor_key(server, tmp_path):
    """known_hosts holds a key the server does not have: a changed host key."""
    with pytest.raises(HostKeyVerificationError) as refused:
        _connect(server)
    directory = tmp_path / "impostor"
    directory.mkdir()
    impostor = paramiko.Ed25519Key.from_private_key_file(
        str(generate_keypair(directory))
    )
    error = refused.value
    error.key = impostor
    trust_offered_host_key(error)
    return impostor


def _bash(command):
    """Run a printed command the way a user pastes it."""
    completed = subprocess.run(
        ["bash", "-c", command],
        env=dict(os.environ, HOME=str(Path.home())),
        capture_output=True,
        text=True,
        timeout=60,
    )
    print(f"$ {command}\n{completed.stdout}{completed.stderr}")
    return completed


@pytest.mark.parametrize("policy", ["reject", "auto_add"])
def test_a_changed_key_is_named_with_both_fingerprints_and_never_accepted(
    tmp_path, policy
):
    with LocalSSHServer(root=str(tmp_path), password="pw") as server:
        _record_an_impostor_key(server, tmp_path)
        before = user_known_hosts_path().read_text()

        with pytest.raises(HostKeyChangedError) as changed:
            _connect(server, policy)

        message = str(changed.value)
        print(message)
        name = f"[{server.host}]:{server.port}"
        assert isinstance(changed.value, paramiko.BadHostKeyException)
        assert f"The SSH host key of {name} has CHANGED" in message
        assert len(re.findall(r"SHA256:[A-Za-z0-9+/]{43}", message)) == 2
        assert "administrators" in message
        assert f"ssh-keygen -R '{name}'" in message
        # Never accepted: the file is exactly as it was.
        assert user_known_hosts_path().read_text() == before


def test_the_printed_commands_pin_exactly_the_offered_key(tmp_path):
    """Remove the old entry, append the offered key, connect -- no rescan."""
    with LocalSSHServer(root=str(tmp_path), password="pw") as server:
        _record_an_impostor_key(server, tmp_path)
        with pytest.raises(HostKeyChangedError) as changed:
            _connect(server)
        message = str(changed.value)
        assert "ssh-keyscan" not in message
        assert "auto_add" not in message

        remove = re.search(r"^  (ssh-keygen -R .*)$", message, re.M)
        pin = re.search(r"^  (mkdir -p .*)$", message, re.M)
        assert _bash(remove.group(1)).returncode == 0
        assert _bash(pin.group(1)).returncode == 0

        offered = server.host_keys()[0]
        assert offered.get_base64() in user_known_hosts_path().read_text()
        _connect(server)


def test_under_auto_add_the_change_says_not_to_just_reconnect(tmp_path):
    """After ``ssh-keygen -R``, auto_add would accept whatever came next."""
    with LocalSSHServer(root=str(tmp_path), password="pw") as server:
        _record_an_impostor_key(server, tmp_path)
        with pytest.raises(HostKeyChangedError) as changed:
            _connect(server, "auto_add")
        assert changed.value.policy == "auto_add"
        message = str(changed.value)
        assert "do NOT just remove the old entry and reconnect" in message
        assert "ssh_host_key_policy='reject'" in message


@pytest.mark.parametrize(
    "hostname", ["-oProxyCommand=touch pwned", "host;touch pwned", "$(id)", "a b"]
)
def test_a_hostname_that_is_not_one_is_refused_before_connecting(hostname):
    client = paramiko.SSHClient()
    configure_host_key_policy(client, ClusterConfig())
    with pytest.raises(ValueError, match="is not a hostname or IP address"):
        client.connect(hostname, port=22, username="tester", timeout=1)


def test_the_unknown_host_command_appends_the_offered_key_not_a_rescan(tmp_path):
    with LocalSSHServer(root=str(tmp_path), password="pw") as server:
        with pytest.raises(HostKeyVerificationError) as unknown:
            _connect(server)
        message = str(unknown.value)
        assert "ssh-keyscan" not in message
        add = re.search(r"^       (mkdir -p .*)$", message, re.M)
        assert server.host_keys()[0].get_base64() in add.group(1)


def test_the_unknown_host_command_works_on_an_account_with_no_ssh_directory(
    tmp_path, monkeypatch
):
    fresh = tmp_path / "never-used-ssh"
    fresh.mkdir()
    monkeypatch.setenv("HOME", str(fresh))
    assert not user_known_hosts_path().parent.exists()
    with LocalSSHServer(root=str(tmp_path), password="pw") as server:
        with pytest.raises(HostKeyVerificationError) as unknown:
            _connect(server)
        message = str(unknown.value)
        print(message)
        assert "trust_offered_host_key" in message

        add = re.search(r"^       (mkdir -p .*)$", message, re.M)
        assert _bash(add.group(1)).returncode == 0
        assert oct(user_known_hosts_path().parent.stat().st_mode & 0o777) == "0o700"
        assert oct(user_known_hosts_path().stat().st_mode & 0o777) == "0o600"
        _connect(server)


def test_the_job_connection_path_reports_the_change_too(tmp_path):
    with LocalSSHServer(root=str(tmp_path), password="pw") as server:
        _record_an_impostor_key(server, tmp_path)
        manager = ConnectionManager(
            ClusterConfig(
                cluster_type="ssh",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password="pw",
            )
        )
        with pytest.raises(HostKeyChangedError, match="CHANGED"):
            manager.setup_ssh_connection()


def test_the_docs_quote_the_changed_key_message_as_it_is_printed():
    """RED before the fix: troubleshooting.rst quoted "The host key for
    '<host>' has changed", which no clustrix message says, so searching the
    docs for the error found nothing."""
    offered = paramiko.RSAKey.generate(1024)
    recorded = paramiko.RSAKey.generate(1024)
    host = "login.hpc.example.edu"
    text = str(HostKeyChangedError(host, offered, recorded, port=22))
    quoted = text.splitlines()[0].replace(host, "<host>").split(", so clustrix")[0]
    print(quoted)
    docs = Path(__file__).resolve().parents[2] / "docs" / "source"
    for page in ("troubleshooting.rst", "ssh_setup.rst"):
        flattened = " ".join((docs / page).read_text().split())
        assert quoted in flattened, page
    for label in ("Expected (known_hosts):", "Offered now:"):
        assert label in text
        assert label in (docs / "ssh_setup.rst").read_text()
