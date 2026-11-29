"""Job status, read from a real host over real SSH (executor_scheduler_status).

``SchedulerStatusManager`` decides a job's status from what one shell
command on the cluster answers: the ``job.exit`` record the job writes last,
whether the job's process is alive, ``result.pkl``. Here those are real
files in a real job directory and real processes, on the in-process SSH
server (``tests/ssh_server.py``); every answer is what the shipped probe got
back from a real shell.

The SLURM path is driven the same way: this machine has no ``squeue`` or
``sacct``, so those calls fail for real and the status falls through, as on
a cluster whose job has left the queue, to ``job.exit``.
"""

import os
import signal
import sys

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager
from clustrix.executor_scheduler_status import SchedulerStatusManager

from tests.ssh_server import LocalSSHServer

if sys.platform == "win32":
    pytest.skip("the status probe is POSIX shell", allow_module_level=True)

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-status-over-ssh"


@pytest.fixture
def served(tmp_path):
    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=PASSWORD) as server:
        yield server, root


def _status_manager(server, cluster_type):
    config = ClusterConfig(
        cluster_type=cluster_type,
        cluster_host=server.host,
        cluster_port=server.port,
        username="tester",
        password=PASSWORD,
        ssh_host_key_policy="auto_add",
        remote_work_dir=server.root,
    )
    connection = ConnectionManager(config)
    connection.setup_ssh_connection()
    return SchedulerStatusManager(config, connection), connection


@pytest.fixture
def ssh_status(served):
    server, root = served
    manager, connection = _status_manager(server, "ssh")
    try:
        yield manager, root
    finally:
        connection.disconnect()


@pytest.fixture
def slurm_status(served, monkeypatch):
    server, root = served
    manager, connection = _status_manager(server, "slurm")
    # One look for job.exit instead of five spread over 15 s; the count is
    # a value on this instance, not behaviour.
    monkeypatch.setattr(manager, "_EXIT_RECORD_ATTEMPTS", 1)
    try:
        yield manager, root
    finally:
        connection.disconnect()


def _job(root, name, *, exit_status=None, result=False):
    directory = root / name
    directory.mkdir()
    if exit_status is not None:
        (directory / "job.exit").write_text(f"{exit_status}\n")
    if result:
        (directory / "result.pkl").write_bytes(b"signed elsewhere")
    return directory


def _dead_pid():
    """A pid that existed and is gone: a child that has been reaped."""
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    return pid


class TestSsh:
    def test_an_exit_record_of_zero_with_a_result_is_completed(self, ssh_status):
        manager, root = ssh_status
        directory = _job(root, "job_ok", exit_status=0, result=True)
        jobs = {"j": {"remote_dir": str(directory), "pid": _dead_pid()}}

        assert manager.check_job_status("j", jobs) == "completed"

    def test_a_nonzero_exit_record_is_failed_and_kept(self, ssh_status):
        manager, root = ssh_status
        directory = _job(root, "job_bad", exit_status=3, result=True)
        jobs = {"j": {"remote_dir": str(directory), "pid": _dead_pid()}}

        assert manager.check_job_status("j", jobs) == "failed"
        assert jobs["j"]["exit_status"] == "3"

    def test_exit_zero_without_a_result_is_failed(self, ssh_status):
        manager, root = ssh_status
        directory = _job(root, "job_empty", exit_status=0)
        jobs = {"j": {"remote_dir": str(directory), "pid": _dead_pid()}}

        assert manager.check_job_status("j", jobs) == "failed"
        assert jobs["j"]["exit_status"] == "0, but it wrote no result"

    def test_a_live_process_with_no_record_is_running(self, ssh_status, tmp_path):
        manager, root = ssh_status
        directory = _job(root, "job_running")
        out, _ = manager.connection_manager.execute_remote_command(
            "nohup sleep 60 >/dev/null 2>&1 & echo $!", check=True
        )
        pid = int(out.strip())
        try:
            jobs = {"j": {"remote_dir": str(directory), "pid": pid}}
            assert manager.check_job_status("j", jobs) == "running"
        finally:
            os.kill(pid, signal.SIGKILL)

    def test_a_process_that_is_gone_without_a_record_is_failed(self, ssh_status):
        manager, root = ssh_status
        directory = _job(root, "job_killed")
        jobs = {"j": {"remote_dir": str(directory), "pid": _dead_pid()}}

        assert manager.check_job_status("j", jobs) == "failed"
        assert jobs["j"]["exit_status"] == "unrecorded: its process is gone"

    def test_a_job_with_no_pid_is_unknown_not_guessed(self, ssh_status):
        manager, root = ssh_status
        directory = _job(root, "job_old", exit_status=0, result=True)

        assert manager.check_job_status("j", {"j": {"remote_dir": str(directory)}}) == (
            "unknown"
        )

    def test_a_missing_job_directory_raises(self, ssh_status, tmp_path):
        manager, root = ssh_status
        jobs = {"j": {"remote_dir": str(root / "never-made"), "pid": _dead_pid()}}

        with pytest.raises(RuntimeError, match="Remote command failed"):
            manager.check_job_status("j", jobs)


class TestSlurmJobExit:
    """No squeue or sacct here: the job has, as far as SLURM says, left."""

    def test_an_exit_record_of_zero_with_a_result_is_completed(self, slurm_status):
        manager, root = slurm_status
        directory = _job(root, "job_ok", exit_status=0, result=True)
        jobs = {"123": {"remote_dir": str(directory)}}

        assert manager.check_job_status("123", jobs) == "completed"

    def test_a_nonzero_exit_record_is_failed_and_kept(self, slurm_status):
        manager, root = slurm_status
        directory = _job(root, "job_bad", exit_status=137, result=False)
        jobs = {"123": {"remote_dir": str(directory)}}

        assert manager.check_job_status("123", jobs) == "failed"
        assert jobs["123"]["exit_status"] == "137"

    def test_no_record_and_no_accounting_is_unknown(self, slurm_status, caplog):
        manager, root = slurm_status
        directory = _job(root, "job_lost")
        jobs = {"123": {"remote_dir": str(directory)}}

        assert manager.check_job_status("123", jobs) == "unknown"
        assert any(
            "wrote no completion record" in r.getMessage() for r in caplog.records
        )

    def test_an_unreadable_job_directory_is_unknown(self, slurm_status):
        manager, root = slurm_status
        jobs = {"123": {"remote_dir": str(root / "never-made")}}

        assert manager.check_job_status("123", jobs) == "unknown"


def test_a_job_directory_that_is_gone_is_said_at_once(served, caplog):
    """Not retried five times over 15 s: no wait brings a directory back.

    ``cleanup_on_success`` removes a job's directory once its result is
    delivered, and ``clustrix.status`` asking at that moment took 15 s
    (measured on the local SLURM container) before this.
    """
    import time

    server, root = served
    manager, connection = _status_manager(server, "slurm")
    try:
        jobs = {"123": {"remote_dir": str(root / "removed")}}
        started = time.monotonic()
        assert manager.check_job_status("123", jobs) == "unknown"
        took = time.monotonic() - started
    finally:
        connection.disconnect()
    print(f"answered in {took:.2f}s")
    assert took < 3
    assert any("is gone" in r.getMessage() for r in caplog.records)
