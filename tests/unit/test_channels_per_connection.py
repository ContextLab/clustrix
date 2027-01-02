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
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko
import pytest

from clustrix import executor_connections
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


# -- every wait is bounded ---------------------------------------------------

#: A command that never exits and never goes quiet, so no read times out.
CHATTY_FOREVER = "while true; do echo x; sleep 0.2; done"


def _in_thread(call):
    """Run ``call`` on a daemon thread; return the thread and its outcome."""
    outcome = {}

    def run():
        started = time.monotonic()
        try:
            outcome["value"] = call()
        except BaseException as exc:  # recorded for the assertions
            outcome["error"] = exc
        outcome["seconds"] = time.monotonic() - started

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def test_waiting_for_a_slot_gives_up_after_the_command_timeout(tmp_path, monkeypatch):
    """Every slot held by a command that never exits: the next call used to
    wait for a slot with no deadline at all."""
    monkeypatch.setattr(executor_connections, "REMOTE_COMMAND_TIMEOUT", 2)
    with LocalSSHServer(root=str(tmp_path), password=PASSWORD) as server:
        manager = _manager(server, tmp_path)
        try:
            holders = [
                _in_thread(lambda: manager.execute_remote_command(CHATTY_FOREVER))
                for _ in range(MAX_CHANNELS_PER_CONNECTION)
            ]
            deadline = time.monotonic() + 10
            while manager._channels_opened < MAX_CHANNELS_PER_CONNECTION:
                assert time.monotonic() < deadline, "the holders never opened"
                time.sleep(0.05)
            waiter, outcome = _in_thread(
                lambda: manager.execute_remote_command("echo late")
            )
            waiter.join(15)
            print("waiter:", outcome)
            assert not waiter.is_alive(), "the slot wait has no deadline"
            assert isinstance(outcome.get("error"), TimeoutError)
            message = str(outcome["error"])
            assert server.host in message
            assert str(MAX_CHANNELS_PER_CONNECTION) in message
            assert "echo late" not in server.commands
            assert all(thread.is_alive() for thread, _ in holders)
        finally:
            manager.disconnect()


def test_an_exit_status_that_never_comes_times_out_and_frees_the_slot(
    tmp_path, monkeypatch
):
    """The output ends (both streams closed) but the command runs on: the
    exit status ``check=True`` waits for used to be awaited forever, holding
    the slot. A slow server (``exec_reply_delay``) changes nothing."""
    monkeypatch.setattr(executor_connections, "REMOTE_COMMAND_TIMEOUT", 2)
    with LocalSSHServer(
        root=str(tmp_path), password=PASSWORD, exec_reply_delay=0.2
    ) as server:
        manager = _manager(server, tmp_path)
        try:
            caller, outcome = _in_thread(
                lambda: manager.execute_remote_command(
                    "exec >/dev/null 2>&1; sleep 600", check=True
                )
            )
            caller.join(15)
            print("caller:", outcome)
            assert not caller.is_alive(), "recv_exit_status waited forever"
            assert isinstance(outcome.get("error"), TimeoutError)
            assert server.host in str(outcome["error"])
            assert manager._channels_open == manager._channels_opened == 0
        finally:
            manager.disconnect()


def test_threads_that_are_all_refused_do_not_keep_each_other_waiting(tmp_path):
    """None of eight calls ever gets a channel. Each used to count the
    others' slots -- taken while they too were only retrying -- as channels
    that might close, and all eight retried forever."""
    with LocalSSHServer(
        root=str(tmp_path), password=PASSWORD, max_sessions=0
    ) as server:
        manager = _manager(server, tmp_path)
        try:
            callers = [
                _in_thread(lambda: manager.execute_remote_command("echo never"))
                for _ in range(MAX_CHANNELS_PER_CONNECTION)
            ]
            for thread, _ in callers:
                thread.join(20)
            outcomes = [outcome for _, outcome in callers]
            print(outcomes)
            assert not any(thread.is_alive() for thread, _ in callers)
            assert all(
                isinstance(o.get("error"), paramiko.SSHException) for o in outcomes
            )
        finally:
            manager.disconnect()


def test_a_refused_open_has_its_own_deadline(tmp_path, monkeypatch):
    """The host allows one channel and a command that never exits has it:
    the refused call may wait for it to close, but not for ever."""
    monkeypatch.setattr(executor_connections, "REMOTE_COMMAND_TIMEOUT", 2)
    with LocalSSHServer(
        root=str(tmp_path), password=PASSWORD, max_sessions=1
    ) as server:
        manager = _manager(server, tmp_path)
        try:
            holder, _ = _in_thread(
                lambda: manager.execute_remote_command(CHATTY_FOREVER)
            )
            deadline = time.monotonic() + 10
            while manager._channels_opened < 1:
                assert time.monotonic() < deadline, "the holder never opened"
                time.sleep(0.05)
            caller, outcome = _in_thread(
                lambda: manager.execute_remote_command("echo refused")
            )
            caller.join(15)
            print("caller:", outcome)
            assert not caller.is_alive(), "the refused open retried forever"
            assert isinstance(outcome.get("error"), paramiko.ChannelException)
            assert holder.is_alive()
        finally:
            manager.disconnect()
