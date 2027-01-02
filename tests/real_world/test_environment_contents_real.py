"""What a job's environment on a real cluster holds, and where torch comes from.

Run against the SLURM container ``scripts/setup_local_slurm.sh`` sets up
(the same host is also an ``ssh`` host without a GPU), and skipped, with the
reason, when the environment names no such host.

- A divided loop that uses only pandas asked SLURM for torch and nine more
  packages: the run-time RNG check generated into each chunk held
  ``import torch``. The job reports its own ``sys.prefix``; the
  ``requirements.txt`` beside that environment is read back over ssh.
- On an ``ssh`` host with no NVIDIA GPU, torch is installed from PyTorch's
  CPU-only index instead of PyPI's build with several GB of CUDA libraries.
"""

import os
import posixpath
import shlex
import subprocess

import pytest

from clustrix import cluster, configure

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

WORK = "~/clustrix-realworld-tests"


def _ssh(command):
    return subprocess.run(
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
            command,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )


def _configure(cluster_type, **extra):
    probe = _ssh("command -v sbatch || true; echo reachable")
    if "reachable" not in probe.stdout:
        pytest.skip(f"The test host {HOST}:{PORT} refused the login: {probe.stderr}")
    if cluster_type == "slurm" and "sbatch" not in probe.stdout:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    configure(
        cluster_type=cluster_type,
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir=WORK,
        job_poll_interval=1,
        job_wait_timeout=600,
        venv_setup_timeout=1500,
        default_cores=1,
        default_memory="500MB",
        default_time="00:20:00",
        replicate_local_environment=False,
        **extra,
    )


def _installed_pins(prefix):
    """The pins the environment at ``prefix`` was built from."""
    listing = _ssh(f"cat {shlex.quote(posixpath.dirname(prefix))}/requirements.txt")
    assert listing.returncode == 0, listing.stderr
    return {line.split("==")[0].lower() for line in listing.stdout.split()}


def test_a_divided_pandas_loop_on_slurm_does_not_install_torch():
    pytest.importorskip("pandas")
    # Without torch installed here there is nothing that could be mirrored,
    # and the test would pass for the wrong reason.
    pytest.importorskip("torch")
    _configure("slurm")

    @cluster(parallel=True)
    def per_subject(n):
        import sys

        import pandas as pd

        df = pd.DataFrame({"s": [i % 4 for i in range(n)], "v": list(range(n))})
        out = {}
        for s in sorted(df["s"].unique()):
            out[int(s)] = (float(df[df["s"] == s]["v"].mean()), sys.prefix)
        return out

    result = per_subject(40)
    print(result)
    assert sorted(result) == [0, 1, 2, 3]
    assert [mean for mean, _ in result.values()] == [18.0, 19.0, 20.0, 21.0]
    prefixes = {prefix for _, prefix in result.values()}
    for prefix in prefixes:
        pins = _installed_pins(prefix)
        print(prefix, sorted(pins))
        assert "pandas" in pins
        assert "torch" not in pins


def _which_torch():
    import sys
    from importlib import metadata

    import torch

    cuda_only = sorted(
        dist.metadata["Name"]
        for dist in metadata.distributions()
        if dist.metadata["Name"].lower().startswith(("nvidia-", "cuda-", "triton"))
    )
    return torch.__version__, float(torch.ones(3).sum()), cuda_only, sys.prefix


@pytest.mark.parametrize(
    "backend, extra",
    [
        # Chosen by itself: an ssh host whose nvidia-smi lists no GPU.
        ("ssh", {}),
        # Asked for: a SLURM cluster without GPUs (the build runs on the
        # login node, so nothing there is probed).
        ("slurm", {"torch_index": "cpu"}),
    ],
)
def test_torch_comes_from_the_cpu_index_without_its_cuda_packages(backend, extra):
    torch = pytest.importorskip("torch")
    gpus = _ssh("nvidia-smi -L 2>/dev/null || true")
    if "GPU" in gpus.stdout:
        pytest.skip(f"{HOST} has an NVIDIA GPU; this is about a host without one.")
    _configure(backend, **extra)

    version, total, cuda_only, prefix = cluster(_which_torch)()
    print(version, total, cuda_only, prefix)
    assert version == torch.__version__.split("+")[0] + "+cpu"
    assert total == 3.0
    # PyPI's Linux torch pulls in nvidia-*, cuda-* and triton; the CPU build
    # none of them.
    assert cuda_only == []
