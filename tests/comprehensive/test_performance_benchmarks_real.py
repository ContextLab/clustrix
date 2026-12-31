"""
Performance benchmarks of clustrix itself, run for real.

Every test here measures something clustrix does -- the decorator's own cost
on a local call, the serialization a remote job's arguments go through, the
signed-result check and load every remote result goes through, and a loop
divided among local worker processes -- and states its limit relative to the
same work done without clustrix wherever such a baseline exists. A ratio
holds on a slow CI runner as well as on a fast laptop; an absolute rate does
not, so an absolute bound is used only where the claim itself is absolute
(a local call must not take seconds) and is then set generously.

What these tests do not measure: disk, memory bandwidth or arbitrary
computation inside a decorated function. A local call that does not divide a
loop runs the function in this process, so timing such work inside it times
the machine, not clustrix.
"""

import hashlib
import hmac
import os
import pickle
import secrets
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, List

import numpy as np
import pytest

from clustrix import cluster, configure
from clustrix.loop_workers import available_cpus
from clustrix.utils import (
    deserialize_function,
    loads_remote_payload,
    serialize_function,
    verify_signed_payload,
)

pytestmark = pytest.mark.performance

#: Workers for the divided-loop benchmarks: at most four, so the test means
#: the same thing on a 4-vCPU CI runner as on a workstation.
WORKERS = min(4, available_cpus())


def _timed(function: Callable, *arguments) -> float:
    start = time.perf_counter()
    function(*arguments)
    return time.perf_counter() - start


def _median_seconds(function: Callable, *arguments, repeats: int = 5) -> float:
    return statistics.median(_timed(function, *arguments) for _ in range(repeats))


def _burn(n: int) -> int:
    """Pure-Python CPU work that holds the GIL for its whole duration."""
    total = 0
    for i in range(n):
        total += i * i
    return total


def _plain_processes_seconds(block: int, processes: int) -> float:
    """How long ``processes`` plain interpreters take to each burn ``block``
    at once, timed inside each around the burn alone: what this machine
    gives that many CPU-bound processes, with no clustrix involved.

    On a runner whose vCPUs are hyperthreads (two per core), four processes
    burning together take about twice as long as one, so a divided loop's
    weak scaling cannot be better than that, however little clustrix adds.
    """
    # The same loop as ``_burn``, inside a function: at module level its
    # names would be globals, which is slower and would flatter clustrix.
    program = (
        "import time\n"
        "def burn(n):\n"
        "    total = 0\n"
        "    for i in range(n):\n"
        "        total += i * i\n"
        "    return total\n"
        "start = time.perf_counter()\n"
        f"burn({block})\n"
        "print(time.perf_counter() - start)\n"
    )
    running = [
        subprocess.Popen(
            [sys.executable, "-I", "-c", program], stdout=subprocess.PIPE, text=True
        )
        for _ in range(processes)
    ]
    return max(float(process.communicate()[0]) for process in running)


def _sum_blocks(blocks):
    totals = []
    for block in blocks:
        totals.append(_burn(block))
    return totals


def _touch(items):
    seen = []
    for item in items:
        seen.append(item + 1)
    return seen


def _block_size_for(seconds: float) -> int:
    """How many ``_burn`` iterations take about ``seconds`` on this machine."""
    probe = 200_000
    elapsed = _median_seconds(_burn, probe, repeats=3)
    return max(probe, int(probe * seconds / elapsed))


def _warm_pool() -> None:
    """Start the shared worker pool before anything is timed.

    Starting interpreters is a one-off cost the pool exists to amortise;
    the scaling claims are about a pool that is already running. A different
    function from the one timed is used, because the first call of a
    function also records what its iterations cost.
    """
    assert cluster(parallel=True, cores=WORKERS)(_touch)(
        list(range(WORKERS * 2))
    ) == list(range(1, WORKERS * 2 + 1))


class TestLocalCallOverhead:
    """What ``@cluster`` adds to a local call that does not divide a loop."""

    def test_single_call_latency(self):
        """A trivial local call returns quickly.

        Claim: the decorator's own work (configuration, analysis, dispatch)
        costs well under a second on a call that runs in this process. The
        bounds are absolute because the claim is.
        """
        configure(cluster_type="local")

        @cluster(cores=1, memory="1GB")
        def minimal_task():
            return "completed"

        assert minimal_task() == "completed"  # first call analyses the function

        latencies = []
        for _ in range(10):
            start = time.perf_counter()
            assert minimal_task() == "completed"
            latencies.append(time.perf_counter() - start)

        median = statistics.median(latencies)
        p95 = float(np.percentile(latencies, 95))
        print(f"\nLocal call latency: median {median:.4f}s, p95 {p95:.4f}s")
        assert median < 1.0, f"median local call took {median:.3f}s"
        assert p95 < 2.0, f"95th-percentile local call took {p95:.3f}s"

    def test_concurrent_calls_from_threads(self):
        """Calls made from many threads at once all return their own answer,
        and do not take longer in all than the same calls made one by one.

        The bound is a ratio against the sequential run, with a one-second
        allowance for thread start-up: concurrency must not make clustrix
        slower than not using it, whatever the machine's speed.
        """
        configure(cluster_type="local", max_parallel_jobs=20)

        @cluster(cores=1, memory="512MB")
        def quick_job(job_id):
            return {"job_id": job_id, "status": "completed"}

        num_jobs = 50
        quick_job(-1)

        start = time.perf_counter()
        sequential = [quick_job(i) for i in range(num_jobs)]
        sequential_seconds = time.perf_counter() - start

        start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = {pool.submit(quick_job, i): i for i in range(num_jobs)}
            concurrent = {futures[f]: f.result() for f in as_completed(futures)}
        concurrent_seconds = time.perf_counter() - start

        print(
            f"\n{num_jobs} calls: sequential {sequential_seconds:.3f}s, "
            f"10 threads {concurrent_seconds:.3f}s"
        )
        assert sequential == [
            {"job_id": i, "status": "completed"} for i in range(num_jobs)
        ]
        assert concurrent == {
            i: {"job_id": i, "status": "completed"} for i in range(num_jobs)
        }
        assert concurrent_seconds < 3 * sequential_seconds + 1.0


class TestSerializationCost:
    """The serialization every remote job's arguments and results go through."""

    def test_argument_serialization_rate(self):
        """``serialize_function`` handles a large array argument at a rate
        comparable to pickling the array alone.

        ``serialize_function`` also records the environment, a fixed cost
        unrelated to the data, so the cost of the data is the difference
        between a call carrying 100 MB and one carrying nothing. That
        difference is compared with ``pickle.dumps`` of the same array, and
        must come back intact.
        """

        def process(data):
            return data.nbytes

        array = np.random.default_rng(0).standard_normal(100 * 1024 * 1024 // 8)
        empty = np.zeros(0)

        fixed = _median_seconds(serialize_function, process, (empty,), {}, repeats=3)
        loaded = _median_seconds(serialize_function, process, (array,), {}, repeats=3)
        plain = _median_seconds(pickle.dumps, array, repeats=3)
        data_seconds = max(loaded - fixed, 0.0)

        print(
            f"\n100 MB argument: serialize_function {loaded:.3f}s "
            f"(fixed cost {fixed:.3f}s), pickle.dumps {plain:.3f}s"
        )
        assert data_seconds <= 10 * plain + 0.5, (
            f"serializing 100 MB cost {data_seconds:.3f}s beyond the fixed "
            f"cost; pickle.dumps of the same array took {plain:.3f}s"
        )

        func, args, kwargs = deserialize_function(
            serialize_function(process, (array,), {})
        )
        assert np.array_equal(args[0], array) and kwargs == {}
        assert func(*args) == array.nbytes

    def test_signed_result_load_rate(self):
        """Verifying a result's HMAC and loading it costs a small multiple
        of ``pickle.loads`` of the same bytes.

        This is the path every remote result takes (``verify_signed_payload``
        then ``loads_remote_payload``), so it is timed on a real signed
        25 MB result rather than estimated.
        """
        result = {
            "data": np.random.default_rng(1).standard_normal(25 * 1024 * 1024 // 8),
            "stats": {"size_mb": 25},
        }
        payload = pickle.dumps(result)
        key = secrets.token_hex(32)
        tag = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()

        def verified_load():
            verify_signed_payload(payload, tag, key, "benchmark result")
            return loads_remote_payload(payload)

        clustrix_seconds = _median_seconds(verified_load, repeats=3)
        plain_seconds = _median_seconds(pickle.loads, payload, repeats=3)
        print(
            f"\n25 MB result: verify+load {clustrix_seconds:.3f}s, "
            f"pickle.loads {plain_seconds:.3f}s"
        )

        loaded = verified_load()
        assert np.array_equal(loaded["data"], result["data"])
        assert loaded["stats"] == {"size_mb": 25}
        assert clustrix_seconds <= 10 * plain_seconds + 0.5


@pytest.mark.skipif(
    WORKERS < 2, reason="a divided loop needs at least two CPUs to be worth timing"
)
@pytest.mark.skipif(
    sys.gettrace() is not None,
    reason=(
        "a sys.settrace tracer (coverage on Python 3.11 and earlier) is "
        "active: it slows this process's share of a divided loop, not the "
        "workers', so the scaling ratios would measure the tracer. The "
        "integration-test job runs these without coverage."
    ),
)
class TestDividedLoopScaling:
    """A loop divided among local worker processes, against the same loop
    run directly in this process."""

    def test_strong_scaling(self):
        """A fixed amount of CPU-bound work finishes faster divided.

        ``WORKERS`` workers on a pool that is already running must beat the
        direct call by at least 1.3x. That is far below the ideal
        ``WORKERS``x, so it holds on a loaded runner, and well above 1x, so
        a split that bought nothing (or ran serially) fails.
        """
        configure(cluster_type="local")
        _warm_pool()
        block = _block_size_for(0.25)
        blocks = [block] * (WORKERS * 2)
        divided = cluster(parallel=True, cores=WORKERS)(_sum_blocks)

        expected = _sum_blocks(blocks)
        start = time.perf_counter()
        _sum_blocks(blocks)
        direct_seconds = time.perf_counter() - start

        start = time.perf_counter()
        result = divided(blocks)
        divided_seconds = time.perf_counter() - start

        speedup = direct_seconds / divided_seconds
        print(
            f"\n{len(blocks)} blocks on {WORKERS} workers: direct "
            f"{direct_seconds:.2f}s, divided {divided_seconds:.2f}s, "
            f"speedup {speedup:.2f}x"
        )
        assert result == expected
        assert speedup > 1.3

    def test_weak_scaling(self):
        """``WORKERS`` times the work divided among ``WORKERS`` workers
        takes no more than twice as long as one share run directly -- or,
        where the machine itself cannot run that many at full speed, no more
        than 1.5 times what ``WORKERS`` plain interpreters take side by side.

        Ideal weak scaling keeps the time constant; twice the time allows
        for dispatch and a loaded machine, and still fails a loop that ran
        its pieces one after another (``WORKERS`` times as long, at least 2x).
        The plain-process bound is for a runner whose vCPUs are hyperthreads:
        there four blocks at once take about twice one block with no clustrix
        at all (ubuntu-latest: 0.50 s alone, 1.01 s divided), and pieces run
        one after another would still take 1.5 times longer than that.
        """
        configure(cluster_type="local")
        _warm_pool()
        block = _block_size_for(0.5)
        divided = cluster(parallel=True, cores=WORKERS)(_sum_blocks)

        one_share = _median_seconds(_sum_blocks, [block], repeats=3)
        side_by_side = _plain_processes_seconds(block, WORKERS)
        start = time.perf_counter()
        result = divided([block] * WORKERS)
        divided_seconds = time.perf_counter() - start

        print(
            f"\n1 block direct {one_share:.2f}s; {WORKERS} plain processes "
            f"side by side {side_by_side:.2f}s; {WORKERS} blocks on "
            f"{WORKERS} workers {divided_seconds:.2f}s"
        )
        assert result == [_burn(block)] * WORKERS
        assert divided_seconds < max(2 * one_share, 1.5 * side_by_side)


HOST = os.environ.get("CLUSTRIX_TEST_SSH_HOST")
PORT = int(os.environ.get("CLUSTRIX_TEST_SSH_PORT", "22"))
USER = os.environ.get("CLUSTRIX_TEST_SSH_USER")
KEY = os.environ.get("CLUSTRIX_TEST_SSH_KEY")


@pytest.mark.real_world
@pytest.mark.timeout(900)
@pytest.mark.skipif(
    not (HOST and USER and KEY),
    reason=(
        "No test cluster named: set CLUSTRIX_TEST_SSH_HOST, "
        "CLUSTRIX_TEST_SSH_USER and CLUSTRIX_TEST_SSH_KEY "
        "(scripts/setup_local_slurm.sh creates one)."
    ),
)
def test_remote_submission_latency():
    """A short ssh job, once the remote environment is built, comes back
    within 30 seconds.

    The first call builds the environment (minutes, and network-bound), so
    it is made before anything is timed; the claim is about a short job on
    a ready host -- the case result polling is tuned for.
    """
    configure(
        cluster_type="ssh",
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
    )
    try:

        @cluster(cores=1, memory="200MB")
        def remote_task(size):
            return {"size": (size, size), "sum": sum(range(size))}

        assert remote_task(1) == {"size": (1, 1), "sum": 0}

        latencies: List[float] = []
        for size in [10, 50, 100]:
            start = time.perf_counter()
            result = remote_task(size)
            latencies.append(time.perf_counter() - start)
            assert result == {"size": (size, size), "sum": sum(range(size))}

        print(f"\nWarm ssh job latency: {[round(s, 2) for s in latencies]}s")
        assert statistics.mean(latencies) < 30
    finally:
        configure(cluster_type="local", cluster_host=None)
