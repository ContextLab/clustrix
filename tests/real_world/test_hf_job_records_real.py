"""Job records on HuggingFace Jobs, on real ``cpu-basic`` jobs (#183).

The same record ssh and slurm keep: written before ``run_job`` with the
job's result key, given the job id after. Here a client is killed while its
job runs; the job's live status is read, ``clustrix.resume(key)`` collects
the HMAC-verified result from the job's logs, and an identical call with
``reuse_results=True`` reuses it without a new job. A second job is
cancelled through its async handle.

Requires ``HF_TOKEN`` (a token that may run jobs in the namespace) and
optionally ``CLUSTRIX_HF_NAMESPACE``. Two short ``cpu-basic`` jobs, billed.
"""

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import clustrix
from clustrix import cluster, configure

TOKEN = os.environ.get("HF_TOKEN")
NAMESPACE = os.environ.get("CLUSTRIX_HF_NAMESPACE")
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))

pytestmark = [
    pytest.mark.skipif(
        not TOKEN,
        reason=(
            "No HuggingFace token: set HF_TOKEN (and CLUSTRIX_HF_NAMESPACE "
            "for an organisation) to submit real HF Jobs."
        ),
    ),
    pytest.mark.timeout(1800),
]


def _configure():
    configure(
        cluster_type="huggingface",
        hf_token=TOKEN,
        hf_namespace=NAMESPACE,
        hf_flavor="cpu-basic",
        hf_job_timeout="15m",
    )


def _record(key: str) -> dict:
    return json.loads((Path.home() / ".clustrix" / "jobs" / f"{key}.json").read_text())


DRIVER = """
import logging, os, sys
from clustrix import cluster, configure

logging.basicConfig(level=logging.INFO)  # "Reusing ..." is INFO

configure(cluster_type="huggingface", hf_token=os.environ["HF_TOKEN"],
          hf_namespace=os.environ.get("CLUSTRIX_HF_NAMESPACE"),
          hf_flavor="cpu-basic", hf_job_timeout="15m")

def slow_square(x):
    import time
    time.sleep(40)
    return x * x

reuse = sys.argv[1:] == ["reuse"]
print("RESULT", cluster(parallel=False, reuse_results=reuse)(slow_square)(7),
      flush=True)
"""


def test_a_killed_clients_hf_job_is_resumed_and_then_reused(tmp_path):
    _configure()
    script = tmp_path / "driver.py"
    script.write_text(textwrap.dedent(DRIVER))
    home = Path.home()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    driver = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    key = None
    try:
        deadline = time.monotonic() + 600
        while key is None and time.monotonic() < deadline:
            assert driver.poll() is None, driver.communicate()[0][-3000:]
            listed = [e for e in clustrix.jobs() if e["state"] == "submitted"]
            key = listed[0]["key"] if listed else None
            time.sleep(1)
        assert key is not None, "the driver never submitted its job"
        # Killed outright: nothing of the client survives to collect it.
        driver.send_signal(signal.SIGKILL)
        driver.communicate(timeout=30)
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.communicate()

    record = _record(key)
    print({k: v for k, v in record.items() if k != "result_key"})
    assert record["backend"] == "huggingface" and record["job_id"]
    assert record["remote_dir"] is None and len(record["result_key"]) == 64
    assert record["target"]["hf_namespace"] == NAMESPACE

    started = time.monotonic()
    found = clustrix.status(key)
    took = time.monotonic() - started
    print("status:", found["live"], found["note"], f"{took:.1f}s")
    assert took < 15
    assert found["live"] in ("queued", "running", "completed")
    assert record["result_key"] not in json.dumps(found)

    assert clustrix.resume(key) == 49
    assert _record(key)["state"] == "delivered"
    assert clustrix.status(key)["live"] == "completed"

    # Its folder went with that delivery, as a job directory does on ssh, so
    # the identical call -- the same function, in a new process -- asking for
    # reuse runs it once more and keeps what it returned. (The result used to
    # be in the job's log, which outlasts the job.)
    kept = subprocess.run(
        [sys.executable, str(script), "reuse"],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
    )
    assert "RESULT 49" in kept.stdout, kept.stderr[-3000:]
    assert _record(key)["job_id"] != record["job_id"]
    record = _record(key)

    # The next one takes it, and submits nothing.
    again = subprocess.run(
        [sys.executable, str(script), "reuse"],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
    )
    reused = [line for line in again.stderr.splitlines() if "Reusing" in line]
    print(again.stdout, reused)
    assert again.returncode == 0, again.stderr[-3000:]
    assert "RESULT 49" in again.stdout
    assert reused and record["job_id"] in reused[0]
    assert "Submitting HuggingFace Job" not in again.stderr
    assert _record(key)["job_id"] == record["job_id"]


def nap(seconds):
    import time

    time.sleep(seconds)
    return "rested"


def test_cancelling_an_hf_job_through_its_handle():
    from clustrix.hf_jobs import HFJobsManager

    _configure()
    handle = cluster(parallel=False, async_submit=True)(nap)(600)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        state = handle.status()
        if handle.scheduler_job_id and state == "running":
            break
        assert state in ("queued", "running"), state
        time.sleep(2)
    else:
        pytest.fail("the job never started running")
    job_id = handle.scheduler_job_id
    assert _record(handle.key)["job_id"] == job_id

    assert handle.cancel() is True
    assert _record(handle.key)["state"] == "cancelled"
    manager = HFJobsManager(clustrix.get_config())
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        stage = str(
            manager.api.inspect_job(
                job_id=job_id, namespace=manager._namespace()
            ).status.stage
        ).upper()
        print("HF stage:", stage)
        if stage in ("CANCELED", "CANCELLED", "ERROR"):
            break
        time.sleep(3)
    assert stage in ("CANCELED", "CANCELLED"), stage
    with pytest.raises(RuntimeError, match="was cancelled"):
        handle.get_result(timeout=300)
    assert _record(handle.key)["state"] == "cancelled"
    assert clustrix.status(handle.key)["live"] == "cancelled"
