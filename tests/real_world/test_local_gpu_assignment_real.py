"""A divided local loop given no ``gpus`` spreads its pieces over the GPUs.

Run on a machine with two or more NVIDIA GPUs; skipped elsewhere, with the
count ``nvidia-smi`` reported. Nothing stands in for the driver: each
piece asks the CUDA driver itself (``libcuda``, through ``ctypes``) how many
devices it can see, which is the number ``CUDA_VISIBLE_DEVICES`` leaves it.

    pytest tests/real_world/test_local_gpu_assignment_real.py -m real_world -s
"""

import ctypes
import os
import time

import pytest

from clustrix import cluster, configure
from clustrix.loop_workers import available_cpus
from clustrix.utils import local_gpu_devices

DEVICES = local_gpu_devices()

pytestmark = pytest.mark.skipif(
    len(DEVICES) < 2,
    reason=(
        f"Needs 2 or more NVIDIA GPUs; nvidia-smi reported {len(DEVICES)} "
        "usable here."
    ),
)


def devices_cuda_reports() -> int:
    """How many devices the CUDA driver shows this process."""
    cuda = ctypes.CDLL("libcuda.so.1")
    if cuda.cuInit(0) != 0:
        raise RuntimeError("cuInit failed")
    count = ctypes.c_int()
    if cuda.cuDeviceGetCount(ctypes.byref(count)) != 0:
        raise RuntimeError("cuDeviceGetCount failed")
    return count.value


def what_each_piece_sees(n):
    seen = []
    for _ in range(n):
        time.sleep(0.05)
        seen.append(
            (
                os.environ.get("CUDA_VISIBLE_DEVICES"),
                devices_cuda_reports(),
                os.getpid(),
            )
        )
    return seen


def test_pieces_are_given_different_gpus_one_each():
    configure(cluster_type="local", cluster_host=None)
    workers = available_cpus()
    print(f"\nGPUs usable here: {DEVICES}; CPUs: {workers}")

    seen = cluster(parallel=True)(what_each_piece_sees)(2 * workers)

    pieces = {pid: (devices, count) for devices, count, pid in seen}
    print("CUDA_VISIBLE_DEVICES by piece:", sorted(pieces.values()))
    assert os.getpid() not in pieces, "the loop was not divided"
    assigned = {devices for devices, _ in pieces.values()}
    print("distinct CUDA_VISIBLE_DEVICES values:", sorted(assigned))
    assert len(assigned) >= 2
    assert assigned <= set(DEVICES)
    assert all(count == 1 for _, count in pieces.values()), pieces
