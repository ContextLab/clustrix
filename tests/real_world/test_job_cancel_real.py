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

        deadline = time.monotonic() + 30
        while _still_there(kind, record) and time.monotonic() < deadline:
            time.sleep(1)
        assert not _still_there(kind, record), "the job is still running"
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
# The script ends here, with the job outstanding.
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
        assert not _still_there("slurm", record), "squeue still lists the job"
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
        assert "press Ctrl-C" in out and "clustrix cancel KEY" in out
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


def test_ctrl_c_at_exit_leaves_the_job_for_clustrix_cancel(host_facts, tmp_path):
    """What the exit notice says: Ctrl-C ends the wait and the job runs on."""
    import signal

    if not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-cancel-int-{uuid.uuid4().hex[:10]}"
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
        assert driver.stdout is not None
        seen = []
        for line in driver.stdout:
            seen.append(line)
            if line.startswith("To stop waiting, press Ctrl-C"):
                break
        print("".join(seen))
        key = None
        deadline = time.monotonic() + 300
        while key is None and time.monotonic() < deadline:
            listed = [e for e in clustrix.jobs() if e["state"] == "submitted"]
            key = listed[0]["key"] if listed else None
            time.sleep(0.5)
        assert key is not None, "the driver never submitted its job"
        record = _record(key)

        driver.send_signal(signal.SIGINT)
        out, _ = driver.communicate(timeout=60)
        print("after Ctrl-C:", out[-2000:])
        # It ended (communicate returned). Python reports a KeyboardInterrupt
        # during its thread shutdown as ignored and exits 0 -- measured.
        assert driver.returncode is not None and "KeyboardInterrupt" in out
        # The job runs on, and is still recorded as submitted.
        assert _still_there("slurm", record)
        assert _record(key)["state"] == "submitted"

        (outcome,) = clustrix.cancel(key)
        print(outcome["outcome"])
        assert outcome["outcome"] == "cancelled" and "result_key" not in outcome
        assert not _still_there("slurm", record), "squeue still lists the job"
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
