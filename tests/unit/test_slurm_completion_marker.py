"""How a SLURM job that has left the queue is judged finished (R3, R4).

Once ``squeue`` stops listing a job, clustrix decides from the job directory.
That decision used to be made from two things that cannot carry it:

* ``result.pkl`` existing. It exists a moment before its signature does, so
  a prompt poll fetched a result and then refused it as unsigned.
* the words ``error``, ``failed``, ``exception`` or ``traceback`` in the
  last lines of ``slurm-*.out``. That is the user's own output: a function
  that printed "error bars computed" was reported failed.

It is now decided the way the ``ssh`` backend decides it: the job script
writes ``job.exit`` -- its exit status -- last, from an ``EXIT`` trap, and
nothing else is read. And it is decided over the connection the executor
already holds: each check used to build a ``ClusterFilesystem``, which opened
and authenticated a new SSH connection every time.

The SSH server is real (``tests/ssh_server.py``) and the files are real; the
job directories are written by hand because this machine has no SLURM. The
trap itself is run for real by bash in the last test.
"""

import logging
import pathlib
import subprocess
import threading
import time

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager
from clustrix.executor_scheduler_status import SchedulerStatusManager
from clustrix.utils import create_job_script

from tests.ssh_server import LocalSSHServer

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-slurm-completion"


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=PASSWORD) as running:
        yield running


@pytest.fixture
def connection(server):
    config = ClusterConfig(
        cluster_type="slurm",
        cluster_host=server.host,
        cluster_port=server.port,
        username="tester",
        password=PASSWORD,
        ssh_host_key_policy="auto_add",
        remote_work_dir=server.root,
    )
    manager = ConnectionManager(config)
    manager.setup_ssh_connection()
    try:
        yield manager
    finally:
        manager.disconnect()


def _job_dir(connection, name):
    directory = pathlib.Path(connection.config.remote_work_dir) / name
    directory.mkdir()
    return directory


def _status(connection, name, directory):
    manager = SchedulerStatusManager(connection.config, connection)
    active = {name: {"remote_dir": str(directory)}}
    return manager.check_job_status(name, active), active[name]


def test_the_users_own_output_does_not_fail_a_job(connection):
    """A function that printed the word "error" and succeeded is completed.

    The result appears a moment after the output does -- here, two seconds
    after the first look, as on a filesystem that is slow to show it.
    """
    directory = _job_dir(connection, "job-out")
    (directory / "slurm-7.out").write_text(
        "VENV2 - Executing function\nerror bars computed; traceback depth 3\n"
    )

    def finish():
        time.sleep(2)
        (directory / "result.pkl").write_bytes(b"r")
        (directory / "result.pkl.hmac").write_text("t")
        (directory / "job.exit").write_text("0\n")

    finisher = threading.Thread(target=finish)
    finisher.start()
    try:
        status, _ = _status(connection, "job-out", directory)
    finally:
        finisher.join()
    assert status == "completed"


def test_a_result_without_the_completion_record_is_not_completed(connection, caplog):
    """``result.pkl`` alone means the job is still writing its signature."""
    directory = _job_dir(connection, "job-partial")
    (directory / "result.pkl").write_bytes(b"r")

    with caplog.at_level(logging.INFO, logger="clustrix.executor_scheduler_status"):
        status, _ = _status(connection, "job-partial", directory)
    assert status != "completed", caplog.text
    assert status == "unknown"


def test_a_nonzero_exit_record_is_failed_with_its_status(connection):
    directory = _job_dir(connection, "job-exit3")
    (directory / "job.exit").write_text("3\n")

    status, info = _status(connection, "job-exit3", directory)
    assert status == "failed"
    assert info["exit_status"] == "3"


def test_exit_zero_without_a_result_is_failed(connection):
    directory = _job_dir(connection, "job-noresult")
    (directory / "job.exit").write_text("0\n")

    status, info = _status(connection, "job-noresult", directory)
    assert status == "failed"
    assert "wrote no result" in info["exit_status"]


def test_status_checks_reuse_the_executors_connection(server, connection):
    """R4: each check opened and authenticated a connection of its own."""
    directory = _job_dir(connection, "job-conn")
    (directory / "result.pkl").write_bytes(b"r")
    (directory / "job.exit").write_text("0\n")
    before = len(server.authentications)

    for _ in range(3):
        assert _status(connection, "job-conn", directory)[0] == "completed"

    assert len(server.authentications) == before, server.authentications


def test_a_probe_that_cannot_run_is_reported_not_read_as_pending(
    server, connection, caplog
):
    """With command channels refused, every look fails; that is said, and
    the verdict is "unknown" -- not "running", not "failed"."""
    directory = _job_dir(connection, "job-dead")
    (directory / "job.exit").write_text("0\n")
    server.refuse_further_execs()

    with caplog.at_level(logging.WARNING, logger="clustrix.executor_scheduler_status"):
        status, _ = _status(connection, "job-dead", directory)
    assert status == "unknown"
    assert any("job-dead" in r.getMessage() for r in caplog.records), caplog.text


def test_the_slurm_script_writes_the_record_last_for_real(tmp_path):
    """Run the generated script's trap in bash: a script that stops early
    still records its status, and the record names it."""
    script = create_job_script(
        "slurm",
        {"cores": 1, "memory": "1GB", "time": "00:05:00"},
        str(tmp_path),
        ClusterConfig(pre_execution_commands=["exit 4"]),
        venv_info={"venv1_path": "/nonexistent/v1", "venv2_path": "/nonexistent/v2"},
    )
    (tmp_path / "job.sh").write_text(script)
    ran = subprocess.run(["bash", str(tmp_path / "job.sh")], capture_output=True)

    assert ran.returncode == 4
    assert (tmp_path / "job.exit").read_text().strip() == "4"
    assert not (tmp_path / "job.exit.tmp").exists()
