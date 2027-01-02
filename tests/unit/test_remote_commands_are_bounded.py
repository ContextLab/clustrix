"""A host that stops answering cannot hold the caller forever (R2).

``execute_remote_command`` read a command's output with no timeout and the
connection had no keepalive, so a host that went silent -- a dropped VPN, a
hung login node, a NAT that forgot the connection -- blocked the read for
ever. Every job status poll goes through that read, so ``job_wait_timeout``
never fired and the call never returned.

Real SSH server (``tests/ssh_server.py``), real commands. The silent host is
a real command that prints nothing for longer than the bound; the bound is
lowered for the test so it takes seconds, not minutes.
"""

import time

import pytest

from clustrix import executor_connections
from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager

from tests.ssh_server import LocalSSHServer

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-bounded-commands"


@pytest.fixture
def connection(tmp_path):
    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=PASSWORD) as server:
        manager = ConnectionManager(
            ClusterConfig(
                cluster_type="ssh",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password=PASSWORD,
                ssh_host_key_policy="auto_add",
                remote_work_dir=server.root,
            )
        )
        manager.setup_ssh_connection()
        manager.server = server
        try:
            yield manager
        finally:
            manager.disconnect()


def _config(host, port):
    return ClusterConfig(
        cluster_type="ssh",
        cluster_host=host,
        cluster_port=port,
        username="tester",
        password=PASSWORD,
        ssh_host_key_policy="auto_add",
        ssh_connect_timeout=5,
    )


def test_connect_replaces_a_session_the_host_dropped(connection):
    """connect() checked only that a client object existed, so a session the
    host had closed was kept and never reconnected."""
    for transport in list(connection.server._transports):
        transport.close()
    dropped = connection.ssh_client.get_transport()
    deadline = time.monotonic() + 10
    while dropped.is_active() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not dropped.is_active()

    connection.connect()

    out, _ = connection.execute_remote_command("echo back", check=True)
    assert out.strip() == "back"


def test_a_failed_connect_leaves_the_manager_plainly_not_connected():
    """The client whose connect failed was kept, so the next command raised
    an AttributeError from inside paramiko instead of saying why."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    manager = ConnectionManager(_config("127.0.0.1", closed_port))

    with pytest.raises(OSError):
        manager.setup_ssh_connection()

    assert manager.ssh_client is None
    with pytest.raises(RuntimeError, match="not connected"):
        manager.execute_remote_command("echo hi")


def test_a_command_that_goes_silent_is_abandoned_with_a_reason(connection, monkeypatch):
    monkeypatch.setattr(executor_connections, "REMOTE_COMMAND_TIMEOUT", 2)
    started = time.monotonic()

    with pytest.raises(TimeoutError) as raised:
        connection.execute_remote_command("sleep 60")

    elapsed = time.monotonic() - started
    print(f"abandoned after {elapsed:.1f}s: {raised.value}")
    assert elapsed < 20
    assert "sleep 60" in str(raised.value)
    assert "2s" in str(raised.value)


def test_the_connection_still_works_after_a_command_was_abandoned(
    connection, monkeypatch
):
    monkeypatch.setattr(executor_connections, "REMOTE_COMMAND_TIMEOUT", 2)
    with pytest.raises(TimeoutError):
        connection.execute_remote_command("sleep 60")

    out, _ = connection.execute_remote_command("echo still-here", check=True)
    assert out.strip() == "still-here"


def test_a_command_that_answers_in_time_is_unaffected(connection, monkeypatch):
    """The bound is on silence, not on the whole command: output arriving
    more often than the bound keeps a long command alive."""
    monkeypatch.setattr(executor_connections, "REMOTE_COMMAND_TIMEOUT", 2)
    out, _ = connection.execute_remote_command(
        "for i in 1 2 3 4; do echo $i; sleep 1; done", check=True
    )
    assert out.split() == ["1", "2", "3", "4"]


def test_the_connection_sends_keepalives(connection):
    transport = connection.ssh_client.get_transport()
    interval = transport.packetizer._Packetizer__keepalive_interval
    assert interval == executor_connections.KEEPALIVE_INTERVAL > 0


def test_sftp_channels_are_bounded_too(connection):
    sftp = connection._open_sftp()
    try:
        assert (
            sftp.get_channel().gettimeout()
            == executor_connections.REMOTE_COMMAND_TIMEOUT
        )
    finally:
        sftp.close()


def test_a_failed_long_command_is_quoted_short(connection):
    """A probe naming thousands of paths is megabytes long; the error said
    all of it before the reason."""
    command = "true " + "x" * 50_000 + "; echo the-reason >&2; exit 3"

    with pytest.raises(RuntimeError) as raised:
        connection.execute_remote_command(command, check=True)

    message = str(raised.value)
    assert len(message) < 1000
    assert "exit 3" in message
    assert f"({len(command)} characters in all)" in message
    assert "the-reason" in message
