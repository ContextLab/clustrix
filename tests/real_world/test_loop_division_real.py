"""Loops a simulated user found divided wrongly, or not divided, run on SLURM.

Each case below was reported against ``dev@7d3ff16`` by a simulated sweep
scientist: a generator the loop body never names gave every piece the same
draws ("distinct replicates: 1 of 12"; on SLURM, 16 iterations in 4 jobs
repeated the first 4 values); ``os.makedirs("results")`` before the loop
made every piece raise FileNotFoundError; ``itertools.product`` was never
divided on Python 3.12; ``with open(...) as fh`` in the body was refused
with a false reason; a failing iteration was not named.

The functions live in a project module written to a temporary directory,
as a lab's code would, so they travel to the cluster by value. Run against
the SLURM controller ``scripts/setup_local_slurm.sh`` sets up, and skipped,
with the reason, when the environment names no such host.
"""

import importlib
import logging
import os
import subprocess
import sys

import pytest

from clustrix import cluster, configure, explain

HOST = os.environ.get("CLUSTRIX_TEST_SSH_HOST")
PORT = int(os.environ.get("CLUSTRIX_TEST_SSH_PORT", "22"))
USER = os.environ.get("CLUSTRIX_TEST_SSH_USER")
KEY = os.environ.get("CLUSTRIX_TEST_SSH_KEY")

pytestmark = [
    pytest.mark.skipif(
        not (HOST and USER and KEY),
        reason=(
            "No local test cluster named: set CLUSTRIX_TEST_SSH_HOST, "
            "CLUSTRIX_TEST_SSH_USER and CLUSTRIX_TEST_SSH_KEY "
            "(scripts/setup_local_slurm.sh creates one)."
        ),
    ),
    pytest.mark.timeout(1800),
]

PROJECT = """
import itertools
import os

import numpy as np

rng = np.random.default_rng(0)
RNG = np.random.default_rng(42)


class Network:
    def __init__(self, seed):
        self.rng = np.random.default_rng(seed)

    def run(self, a):
        return a + self.rng.normal()


NET = Network(1)


def noisy(a):
    return a + rng.normal()


def with_default(a, generator=RNG):
    return a + generator.normal()


def replicates(n):
    out = []
    for i in range(n):
        out.append(noisy(float(i)))
    return out


def through_a_default(n):
    out = []
    for i in range(n):
        out.append(with_default(float(i)))
    return out


def through_a_module_level_object(n):
    out = []
    for i in range(n):
        out.append(NET.run(float(i)))
    return out


def through_a_module_attribute(n):
    import sweep_project

    out = []
    for i in range(n):
        out.append(i + sweep_project.RNG.normal())
    return out


def outputs_per_iteration(n):
    os.makedirs("results", exist_ok=True)
    written = []
    for i in range(n):
        np.save(f"results/result_{i}.npy", np.array(float(i)))
        written.append(float(np.load(f"results/result_{i}.npy")))
    return written


def over_a_product(a, b):
    out = []
    for x, y in itertools.product(a, b):
        out.append((x, y, os.environ.get("SLURM_JOB_ID")))
    return out


def writes_each_file(n):
    sizes = []
    for i in range(n):
        path = f"file_{i}.txt"
        with open(path, "w") as fh:
            fh.write("x" * i)
        sizes.append((os.path.getsize(path), os.environ.get("SLURM_JOB_ID")))
    return sizes


def tiny(n):
    out = []
    for i in range(n):
        out.append(i * i % 7)
    return out


def signalled_once(values, marker, at):
    import signal
    import time

    out = []
    for value in values:
        if value == at and os.environ.get("SLURM_JOB_ID"):
            # Once: a run of the loop again in order, as one more job, would
            # go past it and return.
            try:
                os.close(os.open(os.path.expanduser(marker), os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                pass
            else:
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(2)
        out.append(value)
    return out


def fails_for_one(settings):
    out = {}
    for setting in settings:
        if setting["alpha"] == 0.7:
            raise ValueError("diverged")
        out[setting["alpha"]] = setting["alpha"] * 2
    return out
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "sweep_project.py").write_text(PROJECT)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("sweep_project", None)
    module = importlib.import_module("sweep_project")
    yield module
    sys.modules.pop("sweep_project", None)


@pytest.fixture
def slurm():
    try:
        probe = subprocess.run(
            [
                "ssh",
                "-i",
                str(KEY),
                "-p",
                str(PORT),
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "LogLevel=ERROR",
                "-o",
                "BatchMode=yes",
                f"{USER}@{HOST}",
                "command -v sbatch || true; echo reachable",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"The test host {HOST}:{PORT} could not be reached: {exc}")
    if "reachable" not in probe.stdout:
        pytest.skip(f"The test host {HOST}:{PORT} refused the login: {probe.stderr}")
    if "sbatch" not in probe.stdout:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    configure(
        cluster_type="slurm",
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir="~/clustrix-realworld-tests",
        job_poll_interval=1,
        job_wait_timeout=900,
        venv_setup_timeout=1500,
        replicate_local_environment=False,
        max_parallel_jobs=4,
        default_cores=1,
        default_memory="500MB",
        default_time="00:10:00",
    )


@pytest.mark.parametrize(
    "name",
    [
        "replicates",
        "through_a_default",
        "through_a_module_level_object",
        "through_a_module_attribute",
    ],
)
def test_a_generator_the_body_does_not_name_gives_the_sequential_draws(
    slurm, project, name, caplog
):
    func = getattr(project, name)
    expected = func(16)
    importlib.reload(project)  # every generator back at its seed
    func = getattr(project, name)

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=1)(func)(16)

    print(caplog.text)
    assert result == expected
    assert len(set(result)) == 16
    # Found by the generator search, or -- where the module travelled by
    # value and the object's pickle holds the generator -- as a change to
    # the name itself; either way the pieces' draws were thrown away.
    assert f"{name}: not split -- the loop changed" in caplog.text


def test_a_directory_made_before_the_loop_runs_the_function_as_one_job(
    slurm, project, caplog
):
    assert "on ssh and slurm the whole function runs as one job" in explain(
        project.outputs_per_iteration
    )
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=1)(project.outputs_per_iteration)(8)

    assert result == [float(i) for i in range(8)]
    assert "runs as one job, its loop undivided" in caplog.text


def test_itertools_product_is_divided_into_jobs(slurm, project):
    a, b = [1, 2, 3, 4], ["x", "y"]
    result = cluster(cores=1)(project.over_a_product)(a, b)

    assert [(x, y) for x, y, _ in result] == [(x, y) for x in a for y in b]
    assert len({job for _, _, job in result}) == 4, result


def test_a_file_written_with_with_in_the_body_is_divided_into_jobs(slurm, project):
    assert "SPLIT" in explain(project.writes_each_file)
    result = cluster(cores=1)(project.writes_each_file)(8)

    assert [size for size, _ in result] == list(range(8))
    assert len({job for _, job in result}) == 4, result


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_a_failing_iteration_is_named_in_the_error(slurm, project):
    # The failing setting is second, in the first job: only the first
    # piece's error is the direct call's and named. (It was eighth, in a
    # later job, whose error now runs the loop in order, without the note.)
    settings = [{"alpha": a / 10} for a in range(12)]
    settings[1], settings[7] = settings[7], settings[1]

    with pytest.raises(ValueError, match="diverged") as raised:
        cluster(cores=1)(project.fails_for_one)(settings)

    notes = "\n".join(raised.value.__notes__)
    print(notes)
    assert "Raised in iteration 2 of 12 (a dict of 1 item)" in notes
    assert "alpha" not in notes


@pytest.mark.parametrize("at", [0, 2])
def test_a_sigint_a_job_receives_is_not_taken_for_the_loop_s_error(slurm, project, at):
    """A SIGINT delivered to a job (``scancel --signal=INT``, an
    administrator) is not an error the loop raised. It was reported with the
    iteration's mark, so the caller raised it as the direct call's error, or
    ran the loop again in order; and the overlap witness, which also runs
    the next piece's first item, swallowed it there. The job signals itself
    once, at the first piece's first item (0) or the second piece's (2), and
    the call must fail with no iteration named and no second run."""
    import uuid

    marker = f"~/clustrix-realworld-tests/sigint-{uuid.uuid4().hex}"
    values = list(range(8))

    with pytest.raises(BaseException) as raised:
        result = cluster(cores=1)(project.signalled_once)(values, marker, at)
        print("returned", result)

    notes = "\n".join(getattr(raised.value, "__notes__", []))
    print(type(raised.value), raised.value, notes)
    assert isinstance(raised.value, KeyboardInterrupt), raised.value
    assert "Raised in iteration" not in notes, notes
    assert not hasattr(raised.value, "_clustrix_failed_item")


def test_a_loop_too_short_for_its_jobs_is_reported_and_runs_as_one_job_next(
    slurm, project, caplog
):
    """A simulated user's 1000 tiny iterations became 100 sbatch jobs and
    took 207 s for 0.0005 s of work, with no word about it. The divided run
    measures its work and what the jobs cost, says so, and the next call
    runs as one job."""
    configure(max_parallel_jobs=20)
    decorated = cluster(cores=1)(project.tiny)

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        first = decorated(1000)
    print(caplog.text)
    assert "tiny: its loop ran as 20 job(s)" in caplog.text
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        second = decorated(1000)

    print(caplog.text)
    assert first == second == [i * i % 7 for i in range(1000)]
    assert "tiny: its loop is too short to be worth dividing into jobs" in (caplog.text)
    assert "running its loop as" not in caplog.text
