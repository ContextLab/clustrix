"""Live job status, asked of a real scheduler without waiting (#183).

A real job is submitted to the local SLURM controller or ``sshd`` and its
status is asked for while it runs: through ``AsyncJobResult.status()``,
``clustrix.status(key)``, ``clustrix.jobs(live=True)`` and ``clustrix
status KEY``. Each answer has to come back in a few seconds while the job
is still going, move from queued/running to completed, and never carry the
result's HMAC key. A divided loop is followed piece by piece.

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
from tests.real_world.test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    USER,
    _remote,
    host_facts,
    pytestmark,
)

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))

#: A status call never waits for the job; this is generous for one SSH
#: connection and one scheduler query.
STATUS_SECONDS = 5


def _target(kind: str, work: str) -> dict:
    return dict(
        cluster_type=kind,
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir=f"~/{work}",
        replicate_local_environment=False,
        job_poll_interval=1,
    )


def _timed(call):
    started = time.monotonic()
    value = call()
    took = time.monotonic() - started
    assert took < STATUS_SECONDS, f"a status call took {took:.1f}s"
    return value


def nap(seconds):
    import time

    time.sleep(seconds)
    return "rested"


@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_status_follows_a_running_job_without_waiting(kind, host_facts):
    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-status-{uuid.uuid4().hex[:10]}"
    configure(**_target(kind, work))
    try:
        handle = cluster(parallel=False, async_submit=True)(nap)(20)
        seen = []
        deadline = time.monotonic() + 400
        while time.monotonic() < deadline:
            state = _timed(handle.status)
            if not seen or seen[-1] != state:
                seen.append(state)
                print("status:", state, "after", round(handle.get_runtime()), "s")
            if handle.key is not None and state in ("queued", "running"):
                found = _timed(lambda: clustrix.status(handle.key))
                assert found["live"] in ("queued", "running", "completed")
                assert found["job_id"] and found["submitted_at"]
                assert "result_key" not in found
                (listed,) = _timed(lambda: clustrix.jobs(live=True))
                assert listed["key"] == handle.key and listed["live"]
                shown = CliRunner().invoke(cli, ["status", handle.key])
                print(shown.output)
                assert shown.exit_code == 0 and "live " in shown.output
                record = Path.home() / ".clustrix" / "jobs" / f"{handle.key}.json"
                secret = json.loads(record.read_text())["result_key"]
                assert secret not in shown.output
                assert secret not in str(found) and secret not in str(listed)
            if state == "completed":
                break
            time.sleep(1)
        print("statuses seen:", seen)
        assert "running" in seen or "queued" in seen
        assert seen[-1] == "completed"
        assert handle.get_result(timeout=60) == "rested"
        assert clustrix.status(handle.key)["live"] == "completed"
    finally:
        _remote(f"rm -rf ~/{work}")


LOOP_DRIVER = """
import sys
from clustrix import cluster, configure

work = sys.argv[1]
configure(cluster_type="slurm", cluster_host={host!r}, cluster_port={port!r},
          username={user!r}, key_file={key!r}, ssh_host_key_policy="auto_add",
          remote_work_dir=work, replicate_local_environment=False,
          job_poll_interval=1, max_parallel_jobs=4)

def step(i):
    import time
    time.sleep(2 + 8 * i)
    return i

@cluster(parallel=True, cores=1, memory="200MB", time="00:10:00")
def staggered(n):
    out = []
    for i in range(n):
        out.append(step(i))
    return out

print("RESULT", staggered(4), flush=True)
"""


def test_status_of_a_divided_loop_piece_by_piece(host_facts, tmp_path):
    if not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-status-loop-{uuid.uuid4().hex[:10]}"
    configure(**_target("slurm", work))
    script = tmp_path / "loop.py"
    script.write_text(
        textwrap.dedent(LOOP_DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    # The driver shares this test's home, so its records are the ones
    # clustrix.status reads here.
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
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        summaries = []
        group = None
        deadline = time.monotonic() + 400
        while time.monotonic() < deadline and driver.poll() is None:
            groups = {e.get("group") for e in clustrix.jobs() if e.get("group")}
            if groups:
                (group,) = groups
                found = _timed(lambda: clustrix.status(group))
                if not summaries or summaries[-1] != found["summary"]:
                    summaries.append(found["summary"])
                    print(found["summary"], [p["live"] for p in found["pieces"]])
            time.sleep(1)
        out, err = driver.communicate(timeout=120)
        assert driver.returncode == 0, err[-3000:]
        assert "RESULT [0, 1, 2, 3]" in out
        print("summaries seen:", summaries)
        assert group is not None
        middle = [s for s in summaries if s not in ("0 of 4 done", "4 of 4 done")]
        assert middle, f"no piece-by-piece progress was seen: {summaries}"
        final = clustrix.status(group)
        assert final["summary"] == "4 of 4 done" and final["live"] == "completed"
        shown = CliRunner().invoke(cli, ["status", group])
        print(shown.output)
        assert "4 of 4 done" in shown.output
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
