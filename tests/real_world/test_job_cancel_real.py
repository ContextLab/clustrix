"""Cancelling real jobs: ``AsyncJobResult.cancel()`` and ``clustrix cancel KEY``.

A job that sleeps for minutes is submitted to the local SLURM controller or
``sshd`` and cancelled while it runs. Afterwards the scheduler must no
longer have it -- ``squeue`` does not list it, or on an ssh host its
process is gone -- and its record says ``cancelled``.

The second test is a script that ends with an ``async_submit=True`` job
outstanding: Python waits for it at exit, and has to say so, naming the
job and how to stop; ``clustrix cancel KEY`` from outside then stops the
job, and the script ends.

Run as ``tests/real_world/test_local_sshd_slurm.py`` describes.
"""

import json
import os
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest
from click.testing import CliRunner

import clustrix
from clustrix import cluster, configure
from clustrix.cli import cli
from tests.real_world.test_job_status_real import PACKAGE_ROOT, _target
from tests.real_world.test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    USER,
    _remote,
    host_facts,
    pytestmark,
)

#: Cancelling makes one or two scheduler calls over an open connection.
CANCEL_SECONDS = 10


def nap(seconds):
    import time

    time.sleep(seconds)
    return "rested"


def _record(key: str) -> dict:
    return json.loads((Path.home() / ".clustrix" / "jobs" / f"{key}.json").read_text())


def _still_there(kind: str, record: dict) -> bool:
    if kind == "slurm":
        listed = _remote(f"squeue -h -j {record['job_id']} -o %i").stdout
        print("squeue:", repr(listed.strip()))
        return bool(listed.strip())
    # Not `kill -0`: a killed process whose parent is gone stays a zombie
    # (state Z) where PID 1 does not reap -- the test container's does not
    # -- and `kill -0` succeeds on a zombie. It has exited all the same.
    state = _remote(f"ps -o stat= -p {int(record['pid'])} || true").stdout.strip()
    print("process state:", repr(state))
    return bool(state) and not state.startswith("Z")


def _gone_soon(kind: str, record: dict) -> bool:
    """Whether the job leaves the scheduler within 30 s of being cancelled.

    A cancelled SLURM job stays in squeue for a moment while it completes
    (state CG); measured here, one to a few seconds.
    """
    deadline = time.monotonic() + 30
    while _still_there(kind, record):
        if time.monotonic() > deadline:
            return False
        time.sleep(1)
    return True


def _wait_for_running(handle) -> None:
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        state = handle.status()
        if handle.scheduler_job_id and state == "running":
            return
        assert state in ("queued", "running"), state
        time.sleep(1)
    pytest.fail("the job never started running")


@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_cancel_stops_the_job_on_the_cluster(kind, host_facts):
    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-cancel-{uuid.uuid4().hex[:10]}"
    configure(**_target(kind, work))
    try:
        handle = cluster(parallel=False, async_submit=True)(nap)(300)
        _wait_for_running(handle)
        record = _record(handle.key)
        assert record["job_id"] == handle.scheduler_job_id
        assert _still_there(kind, record)

        started = time.monotonic()
        assert handle.cancel() is True
        took = time.monotonic() - started
        print(f"cancel() took {took:.1f}s")
        assert took < CANCEL_SECONDS

        assert _gone_soon(kind, record), "the job is still running"
        assert _record(handle.key)["state"] == "cancelled"
        assert handle.get_status() == "cancelled"
        assert handle.status() == "cancelled"
        with pytest.raises(RuntimeError, match="was cancelled"):
            handle.get_result(timeout=60)
        # The wait ended too: the handle's thread is done.
        assert handle.is_complete()
        assert _record(handle.key)["state"] == "cancelled"
        assert clustrix.status(handle.key)["live"] == "cancelled"
        # Nothing left to stop.
        assert handle.cancel() is False
    finally:
        _remote(f"rm -rf ~/{work}")


EXIT_DRIVER = """
import logging, sys
from clustrix import cluster, configure

configure(cluster_type="slurm", cluster_host={host!r}, cluster_port={port!r},
          username={user!r}, key_file={key!r}, ssh_host_key_policy="auto_add",
          remote_work_dir=sys.argv[1], replicate_local_environment=False,
          job_poll_interval=1)

def nap(seconds):
    import time
    time.sleep(seconds)
    return "rested"

handle = cluster(parallel=False, async_submit=True)(nap)(300)
print("SUBMITTED", handle.job_id, flush=True)
if sys.argv[2:] == ["get_result"]:
    handle.get_result()
# Otherwise the script ends here, with the job outstanding.
"""


def test_exit_says_what_it_waits_for_and_cancel_key_ends_it(host_facts, tmp_path):
    if not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-cancel-exit-{uuid.uuid4().hex[:10]}"
    configure(**_target("slurm", work))
    script = tmp_path / "ends_early.py"
    script.write_text(
        textwrap.dedent(EXIT_DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    home = Path.home()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    driver = subprocess.Popen(
        [sys.executable, str(script), f"~/{work}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    try:
        key = None
        deadline = time.monotonic() + 300
        while key is None and time.monotonic() < deadline:
            listed = [e for e in clustrix.jobs() if e["state"] == "submitted"]
            if listed:
                key = listed[0]["key"]
            else:
                assert driver.poll() is None, driver.communicate()[0][-3000:]
                time.sleep(1)
        assert key is not None, "the driver never submitted its job"
        record = _record(key)
        assert _still_there("slurm", record)

        shown = CliRunner().invoke(cli, ["cancel", key[:12]])
        print(shown.output)
        assert shown.exit_code == 0, shown.output
        assert "cancelled" in shown.output and record["result_key"] not in shown.output
        assert _gone_soon("slurm", record), "squeue still lists the job"
        assert _record(key)["state"] == "cancelled"

        # The script's wait sees the job end, and Python exits.
        out, _ = driver.communicate(timeout=120)
        print(out[-3000:])
        assert "Python is exiting and first waits for 1 async @cluster job" in out
        # The script ends right after the call, so the notice comes before
        # the scheduler has given the job an id (seen: "still being
        # submitted"); with an id it names it and the key.
        assert (
            "slurm job still being submitted (`clustrix jobs` lists its key" in out
            or f"slurm job {record['job_id']}, key {key}" in out
        )
        assert (
            "Press Ctrl-C (or send SIGTERM) to cancel them" in out
            and "clustrix cancel KEY" in out
        )
        # A job cancelled by someone else is not recorded as failed over it.
        assert _record(key)["state"] == "cancelled"
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.communicate()
        listed = _remote("squeue -h -u $(id -un) -o '%i %Z'").stdout
        mine = [
            line.split()[0] for line in listed.splitlines() if f"/{work}/" in line + "/"
        ]
        if mine:
            _remote("scancel " + " ".join(mine))
        _remote(f"rm -rf ~/{work}")


@pytest.mark.parametrize(
    "waiting_in, signame",
    [("exit", "SIGINT"), ("get_result", "SIGINT"), ("exit", "SIGTERM")],
)
def test_ctrl_c_cancels_an_outstanding_async_job(
    waiting_in, signame, host_facts, tmp_path
):
    """Ctrl-C stops the job on the cluster, as it does a waiting call's.

    It used to end the wait and leave the job running (at exit), or not end
    the wait at all until the job finished (in ``get_result``). SIGTERM --
    ``kill``, a batch system's time limit -- during the wait at exit left a
    HuggingFace job billing until it was cancelled by hand; it now cancels
    too, and the process still ends by SIGTERM.
    """
    import signal

    if not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-cancel-int-{uuid.uuid4().hex[:10]}"
    configure(**_target("slurm", work))
    script = tmp_path / "driver.py"
    script.write_text(
        textwrap.dedent(EXIT_DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    home = Path.home()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    driver = subprocess.Popen(
        [sys.executable, str(script), f"~/{work}", waiting_in],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    try:
        key = None
        deadline = time.monotonic() + 300
        while key is None and time.monotonic() < deadline:
            assert driver.poll() is None, driver.communicate()[0][-3000:]
            listed = [e for e in clustrix.jobs() if e["state"] == "submitted"]
            key = listed[0]["key"] if listed else None
            time.sleep(0.5)
        assert key is not None, "the driver never submitted its job"
        record = _record(key)
        assert _still_there("slurm", record)
        time.sleep(2)  # into the wait

        interrupted = time.monotonic()
        driver.send_signal(getattr(signal, signame))
        out, _ = driver.communicate(timeout=60)
        took = time.monotonic() - interrupted
        print(f"after {signame} ({took:.1f}s):", out[-3000:])
        assert took < 20, f"{signame} did not end the wait promptly"
        if signame == "SIGTERM":
            assert driver.returncode == -signal.SIGTERM, driver.returncode
        if waiting_in == "exit":
            # Caught by the exit hook, which cancels and lets Python exit.
            assert "Cancelled async_" in out and f", {record['job_id']}" in out
        else:
            assert "KeyboardInterrupt" in out
            assert "Interrupted: cancelled job async_" in out
        assert _gone_soon("slurm", record), "squeue still lists the job"
        assert _record(key)["state"] == "cancelled"
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.communicate()
        listed = _remote("squeue -h -u $(id -un) -o '%i %Z'").stdout
        mine = [
            line.split()[0] for line in listed.splitlines() if f"/{work}/" in line + "/"
        ]
        if mine:
            _remote("scancel " + " ".join(mine))
        _remote(f"rm -rf ~/{work}")


# -- a failing piece of a divided loop ----------------------------------------


def _piece(value, error_name):
    import time

    if value == 0:
        raise {"TimeoutError": TimeoutError, "ValueError": ValueError}[error_name](
            f"piece {value} failed"
        )  # a literal mapping: the piece is pickled by value
    time.sleep(240)
    return value


ERRORS = {"TimeoutError": TimeoutError, "ValueError": ValueError}


def _all_pieces(values, error_name):
    out = []
    for value in values:
        out.append(_piece(value, error_name))
    return out


@pytest.mark.parametrize("error_name", ["TimeoutError", "ValueError"])
def test_a_failing_piece_cancels_the_loop_s_other_jobs(error_name, host_facts, caplog):
    """One piece fails; the loop's other pieces must leave the queue.

    Any ``TimeoutError`` -- the environment build's ``venv_setup_timeout``,
    a socket's, or this one, which the function raised -- used to be
    re-raised with every other piece left running on the cluster. Only
    ``job_wait_timeout`` (``JobWaitTimeout``) leaves them, as it leaves a
    single job.
    """
    if not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-loopfail-{uuid.uuid4().hex[:10]}"
    configure(**_target("slurm", work), max_parallel_jobs=4)
    run = cluster(parallel=True, cores=1, memory="200MB", time="00:10:00")(_all_pieces)
    try:
        with pytest.raises(ERRORS[error_name]) as raised:
            run([0, 1, 2, 3], error_name)
        print(type(raised.value).__name__, raised.value)
        pieces = [e for e in clustrix.jobs() if e.get("group")]
        print([(e["job_id"], e["piece"], e["state"]) for e in pieces])
        assert len(pieces) == 4, pieces
        others = [e for e in pieces if e["piece"][0] != 0]
        assert [e["state"] for e in others] == ["cancelled"] * 3
        for entry in others:
            assert _gone_soon("slurm", entry), f"squeue still lists {entry['job_id']}"
        said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        ids = ", ".join(
            str(e["job_id"]) for e in sorted(others, key=lambda e: e["piece"])
        )
        assert any(
            f"_all_pieces: the loop's job(s) {ids}, still queued or running, "
            "were cancelled, because the loop has ended early" in text
            for text in said
        ), said
    finally:
        listed = _remote("squeue -h -u $(id -un) -o '%i %Z'").stdout
        mine = [
            line.split()[0] for line in listed.splitlines() if f"/{work}/" in line + "/"
        ]
        if mine:
            _remote("scancel " + " ".join(mine))
        _remote(f"rm -rf ~/{work}")


def test_ssh_cancel_says_done_only_when_the_job_is_stopped(host_facts):
    """Each outcome of the ssh cancel command, on a host with ``/proc``.

    Before, any output -- a recycled pid left alone, nothing at all -- was
    taken as cancelled and the job dropped from the executor. Now only
    ``killed`` (signalled, confirmed) and ``gone`` return; anything else
    raises and the job stays this executor's.
    """
    from clustrix.executor_core import ClusterExecutor
    from clustrix.config import ClusterConfig

    work = f"clustrix-cancelchk-{uuid.uuid4().hex[:10]}"
    job_dir = f"{work}/job_1_0123abcd"
    _remote(f"mkdir -p ~/{job_dir}")
    started = _remote(
        f"cd ~/{job_dir} && (nohup sleep 300 >/dev/null 2>&1 & echo $!); "
        "cd /tmp && (nohup sleep 300 >/dev/null 2>&1 & echo $!)"
    ).stdout.split()
    in_job, elsewhere = (int(p) for p in started)
    home = _remote("echo $HOME").stdout.strip()
    try:
        with ClusterExecutor(ClusterConfig(**_target("ssh", work))) as executor:
            manager = executor.scheduler_manager
            executor.connect()

            def track(job_id, pid):
                manager.active_jobs[job_id] = {
                    "remote_dir": f"{home}/{job_dir}",
                    "pid": pid,
                }

            track("ssh_1_0123abcd", elsewhere)
            with pytest.raises(RuntimeError, match="pid was reused") as refused:
                manager.cancel_job("ssh_1_0123abcd")
            print(refused.value)
            assert "ssh_1_0123abcd" in manager.active_jobs
            assert _still_there("ssh", {"pid": elsewhere}), "a recycled pid was killed"

            track("ssh_2_0123abcd", in_job)
            manager.cancel_job("ssh_2_0123abcd")
            assert "ssh_2_0123abcd" not in manager.active_jobs
            assert _gone_soon("ssh", {"pid": in_job})

            track("ssh_3_0123abcd", 4194000)  # above any pid in use
            manager.cancel_job("ssh_3_0123abcd")
            assert "ssh_3_0123abcd" not in manager.active_jobs
    finally:
        _remote(f"kill {in_job} {elsewhere} 2>/dev/null; rm -rf ~/{work}; true")
