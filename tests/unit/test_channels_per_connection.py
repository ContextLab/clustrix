"""One connection, many threads: channels stay under the host's MaxSessions.

OpenSSH refuses a channel open past ``MaxSessions`` (10 by default) open
channels on one connection. Twenty concurrent ``execute_remote_command``
calls over one ``ConnectionManager`` against the real sshd in the
``clustrix-local-cluster`` container came back 10 ``ok``, 4
``ChannelException(2, 'Connect failed')`` and 6 ``SSHException: Unable to
open channel.``. These tests run the same calls against the in-process
server with its ``max_sessions`` set the way sshd's is; nothing is mocked.
"""

import collections
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko
import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import (
    MAX_CHANNELS_PER_CONNECTION,
    ConnectionManager,
)
from tests.ssh_server import LocalSSHServer

PASSWORD = "hunter2"


def _manager(server, root):
    config = ClusterConfig(
        cluster_type="ssh",
        cluster_host=server.host,
        cluster_port=server.port,
        username="tester",
        password=PASSWORD,
        ssh_host_key_policy="auto_add",
        remote_work_dir=str(root),
    )
    manager = ConnectionManager(config)
    manager.setup_ssh_connection()
    return manager


def _outcomes(calls, threads=20):
    counted = collections.Counter()

    def one(call):
        try:
            counted[f"ok: {call()!r}"] += 1
        except Exception as exc:  # every outcome is counted and printed
            counted[f"{type(exc).__name__}: {exc}"] += 1

    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, calls))
    print(dict(counted))
    return counted


def test_the_bound_is_below_openssh_default_max_sessions():
    """Below 10 with room for the cached SFTP channel beside it."""
    assert 1 <= MAX_CHANNELS_PER_CONNECTION <= 8


@pytest.mark.parametrize("max_sessions", [10, 3])
def test_twenty_concurrent_commands_on_one_connection_all_run(tmp_path, max_sessions):
    """At sshd's default cap every call is held under it; at a cap below
    clustrix's own bound the refused opens wait for one of this
    connection's channels to close and try again."""
    with LocalSSHServer(
        root=str(tmp_path), password=PASSWORD, max_sessions=max_sessions
    ) as server:
        manager = _manager(server, tmp_path)
        try:
            counted = _outcomes(
                [
                    lambda: manager.execute_remote_command(
                        "sleep 0.3; echo ok", check=True
                    )[0]
                ]
                * 20
            )
        finally:
            manager.disconnect()
    assert counted == {"ok: 'ok\\n'": 20}


def test_twenty_concurrent_transfers_on_one_connection_all_complete(tmp_path):
    """SFTP channels count against MaxSessions as well."""
    with LocalSSHServer(
        root=str(tmp_path), password=PASSWORD, max_sessions=10
    ) as server:
        manager = _manager(server, tmp_path)
        try:

            def write_and_read(index):
                path = str(tmp_path / f"file_{index}")
                manager.create_remote_file(path, f"content {index}")
                return manager.read_remote_file(path, 1024, "test file")

            counted = _outcomes(
                [lambda index=index: write_and_read(index) for index in range(20)]
            )
        finally:
            manager.disconnect()
    assert counted == {f"ok: {f'content {i}'.encode()!r}": 1 for i in range(20)}


def test_a_host_that_refuses_every_channel_is_reported_not_waited_on(tmp_path):
    """With none of this connection's channels open there is nothing to wait
    for: the refusal is the host's answer, and it is raised within the
    short grace allowed for a channel still closing."""
    with LocalSSHServer(
        root=str(tmp_path), password=PASSWORD, max_sessions=0
    ) as server:
        manager = _manager(server, tmp_path)
        try:
            started = time.monotonic()
            with pytest.raises(paramiko.ChannelException) as refused:
                manager.execute_remote_command("echo never")
            elapsed = time.monotonic() - started
        finally:
            manager.disconnect()
    print(f"refused after {elapsed:.2f}s: {refused.value}")
    assert refused.value.code == paramiko.OPEN_FAILED_CONNECT_FAILED
    assert elapsed < 10
    assert "echo never" not in server.commands
