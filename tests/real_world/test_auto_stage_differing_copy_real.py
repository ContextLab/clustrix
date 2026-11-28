"""A job whose input is on the cluster at the same path, with other data (#176).

``tests/unit/test_auto_stage.py`` shows ``prepare`` refusing such a call and,
with ``auto_stage_on_mismatch="use_cluster"``, planning to read the
cluster's copy. Nothing showed a *job* doing either. Here a real job runs on
the local test cluster (``scripts/setup_local_slurm.sh``) over ssh and
through SLURM: the file this machine has and the file the cluster has at the
same absolute path hold different data, and the job's answer says which one
it read.

The path is under ``/tmp``, which both machines have and both accounts may
write; it is passed as an argument, which may name a path anywhere.
"""

import os
import shutil
import uuid
from pathlib import Path

import pytest

from clustrix import cluster, configure
from clustrix.staging import StagingError

from .test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    USER,
    _remote,
    pytestmark,
)

WORK_DIR = "~/clustrix-differing-copy-tests"
RESOURCES = dict(cores=1, memory="200MB", time="00:05:00")
HERE = "rows from this machine\n"
THERE = "rows the cluster has\n"


@pytest.fixture(params=["ssh", "slurm"])
def differing(request):
    if request.param == "slurm" and _remote("command -v sbatch").returncode != 0:
        pytest.skip(f"{HOST} has no sbatch, so SLURM cannot be tested")
    directory = f"/tmp/clustrix-differs-{uuid.uuid4().hex[:12]}"
    path = f"{directory}/table.csv"
    os.makedirs(directory)
    Path(path).write_text(HERE)
    made = _remote(
        f"umask 077; mkdir {directory} && printf %s '{THERE}' > {path} && cat {path}"
    )
    if made.stdout != THERE:
        shutil.rmtree(directory, ignore_errors=True)
        pytest.skip(f"{USER}@{HOST} could not create {path}: {made.stderr}")
    configure(
        cluster_type=request.param,
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir=WORK_DIR,
        job_poll_interval=1,
        job_wait_timeout=300,
        replicate_local_environment=False,
        auto_stage_on_mismatch="error",
    )
    try:
        yield path
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        _remote(f"rm -rf {directory}")


@cluster(parallel=False, **RESOURCES)
def reads(path):
    with open(path) as handle:
        return handle.read()


def test_a_job_on_a_differing_copy_is_stopped_before_it_runs(differing):
    with pytest.raises(StagingError) as refused:
        reads(differing)

    message = str(refused.value)
    print(message)
    assert f"{differing} exists on the cluster too" in message
    assert "different file" in message and "use_cluster" in message
    assert (
        _remote(f"ls -d {WORK_DIR}/job_* 2>/dev/null").stdout.strip() == ""
    ), "a job directory was made for a call that was refused"


def test_asked_to_use_the_cluster_s_copy_the_job_reads_it(differing, caplog):
    configure(auto_stage_on_mismatch="use_cluster")

    with caplog.at_level("WARNING", logger="clustrix.auto_stage"):
        text = reads(differing)

    assert text == THERE, "the job read something other than the cluster's copy"
    warned = [r.getMessage() for r in caplog.records]
    print(warned)
    assert any(differing in message for message in warned), warned
