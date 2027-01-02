"""
How clustrix reports and recovers from failures, run for real.

Every test makes something genuinely fail -- an exception raised in a worker
process, a worker process that exits without replying, an allocation numpy
refuses, a port nothing listens on, an SSH server that goes away mid-session
-- and asserts what clustrix does about it: which exception reaches the
caller, what it says, and that the next call works.

The functions submitted here do not catch their own failures. A test whose
function handles its own error and returns a dict saying so exercises only
that function; this file used to be made of such tests.
"""

import os
import socket

import numpy as np
import paramiko
import pytest

from clustrix import cluster, configure
from clustrix.config import ClusterConfig
from clustrix.executor import ClusterExecutor
from clustrix.loop_workers import WorkerDied, available_cpus, in_worker

WORKERS = min(4, available_cpus())

needs_workers = pytest.mark.skipif(
    WORKERS < 2, reason="a divided loop needs at least two CPUs"
)


class ItemRefused(ValueError):
    """Raised by an iteration; a subclass, so its type is checked exactly."""


def _double_unless(items, bad):
    doubled = []
    for item in items:
        if item == bad:
            raise ItemRefused(f"item {item} refused")
        doubled.append(item * 2)
    return doubled


def _exit_in_worker_at(items, bad):
    doubled = []
    for item in items:
        if item == bad and in_worker():
            os._exit(3)
        doubled.append(item * 2)
    return doubled


def _allocate_at(items, bad):
    sizes = []
    for item in items:
        # ~7 EiB: numpy refuses this before asking the OS, on any machine.
        sizes.append(np.zeros(10**18).nbytes if item == bad else item)
    return sizes


class TestLocalFailures:
    """Failures in the local backend, undivided and divided."""

    def test_an_undivided_call_raises_the_function_s_own_exception(self):
        configure(cluster_type="local")
        raised = ItemRefused("from the function itself")

        @cluster(cores=1)
        def fails():
            raise raised

        with pytest.raises(ItemRefused) as caught:
            fails()
        assert caught.value is raised

    @needs_workers
    def test_an_exception_in_a_worker_arrives_as_itself(self):
        configure(cluster_type="local")
        divided = cluster(parallel=True, cores=WORKERS)(_double_unless)

        with pytest.raises(ItemRefused, match="item 5 refused"):
            divided(list(range(8)), 5)
        assert divided(list(range(8)), None) == [i * 2 for i in range(8)]

    @needs_workers
    def test_a_memory_error_in_a_worker_arrives_as_a_memory_error(self):
        configure(cluster_type="local")
        divided = cluster(parallel=True, cores=WORKERS)(_allocate_at)

        with pytest.raises(MemoryError):
            divided(list(range(8)), 2)

    @needs_workers
    def test_a_worker_that_dies_is_reported_and_the_next_call_works(self):
        """A worker process that exits without replying raises WorkerDied,
        naming its exit status, rather than hanging or returning a partial
        result; the pool replaces it and the next divided call is correct."""
        configure(cluster_type="local")
        divided = cluster(parallel=True, cores=WORKERS)(_exit_in_worker_at)

        with pytest.raises(WorkerDied, match="exit status 3"):
            divided(list(range(8)), 5)

        recovered = cluster(parallel=True, cores=WORKERS)(_double_unless)
        assert recovered(list(range(8)), None) == [i * 2 for i in range(8)]


def _closed_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class TestConnectionFailures:
    """Failures to reach, or to keep, an SSH host."""

    def test_a_refused_connection_raises_an_os_error(self):
        executor = ClusterExecutor(
            ClusterConfig(
                cluster_type="ssh",
                cluster_host="127.0.0.1",
                cluster_port=_closed_port(),
                username="nobody",
                ssh_host_key_policy="auto_add",
            )
        )
        with pytest.raises(OSError, match="Unable to connect"):
            executor.connect()

    @pytest.mark.real_world
    def test_cluster_unavailable_recovery(self):
        """An unresolvable scheduler host raises at connect.

        There is no fallback to local execution for a remote backend.
        ``.invalid`` is an IANA-reserved TLD guaranteed never to resolve, so
        ``connect()`` raises ``socket.gaierror`` -- an ``OSError``. Marked
        real_world because the lookup goes to the system resolver.
        """
        config = ClusterConfig()
        config.cluster_type = "slurm"
        config.cluster_host = "nonexistent.cluster.invalid"
        config.username = "testuser"

        executor = ClusterExecutor(config)

        with pytest.raises(OSError):
            executor.connect()

    def test_a_dropped_session_fails_loudly_and_reconnecting_works(self, tmp_path):
        """The server goes away under a connected executor: the next command
        raises paramiko's "not active" error rather than returning empty
        output, and disconnecting and connecting to a server that is up
        again gives a working session.

        ``disconnect()`` first, because ``connect()`` is a no-op while a
        client object is held, live or not."""
        from tests.ssh_server import LocalSSHServer

        first = LocalSSHServer(root=tmp_path, password="pw").__enter__()
        config = ClusterConfig(
            cluster_type="ssh",
            cluster_host=first.host,
            cluster_port=first.port,
            username="tester",
            password="pw",
            ssh_host_key_policy="auto_add",
        )
        executor = ClusterExecutor(config)
        try:
            executor.connect()
            out, _ = executor._execute_remote_command("echo before")
            assert out == "before\n"
        finally:
            first.close()

        with pytest.raises(paramiko.SSHException, match="not active"):
            executor._execute_remote_command("echo during")

        with LocalSSHServer(root=tmp_path, password="pw") as second:
            config.cluster_port = second.port
            try:
                executor.disconnect()
                executor.connect()
                out, _ = executor._execute_remote_command("echo after")
                assert out == "after\n"
            finally:
                executor.disconnect()
