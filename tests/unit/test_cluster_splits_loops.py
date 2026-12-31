"""``@cluster`` dividing a loop among worker processes, through the decorator.

``test_parallelize.py`` tests the engine with an in-test backend and
``test_loop_workers.py`` tests the pool on its own. This module is the
join: the public decorator, the real analysis, real worker processes. Every
test calls a decorated function the way a user would and compares it with
calling the same function undecorated.

Nothing is simulated. "It ran somewhere else" is established by the loop
recording ``os.getpid()``; "it ran here" likewise.
"""

import contextlib
import functools
import inspect
import io
import json
import logging
import os
import pathlib
import queue
import random
import subprocess
import sys
import threading
import time
import traceback
import weakref

import _reachable_state_model
import _too_big_model
import pytest

import clustrix
from clustrix import cluster, configure, explain
from clustrix import decorator as decorator_module
from clustrix.decorator import MIN_SECONDS_WORTH_DIVIDING
from clustrix.loop_workers import (
    REMOTE_TRACEBACK_NOTE,
    available_cpus,
    shared_pool,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the worker pool's tests are POSIX-only"
)

CPUS = available_cpus()


def physical_cores_this_process_may_use():
    """How many distinct physical cores the CPUs this process may use sit on.

    ``available_cpus`` counts logical CPUs. On a machine with simultaneous
    multithreading two of them share one core's execution units, so four
    CPU-bound processes on "4 CPUs" that are two cores finish in about half
    the time, not a quarter: GitHub's 4-vCPU Linux runner measured 1.63x
    (0.92 s against 1.50 s). A speed bound has to be set from the cores.

    Linux: the distinct ``core_cpus_list`` (older kernels:
    ``thread_siblings_list``) of the CPUs in the affinity mask. macOS:
    ``hw.physicalcpu`` (there is no affinity mask). Anything else, or a
    topology that cannot be read, raises: guessing would make the bound
    either meaningless or unpassable.
    """
    if hasattr(os, "sched_getaffinity"):
        cores = set()
        for cpu in os.sched_getaffinity(0):
            topology = f"/sys/devices/system/cpu/cpu{cpu}/topology"
            for name in ("core_cpus_list", "thread_siblings_list"):
                try:
                    with open(f"{topology}/{name}") as siblings:
                        cores.add(siblings.read().strip())
                    break
                except OSError:
                    continue
            else:
                raise RuntimeError(f"cannot read the core of CPU {cpu} in {topology}")
        return len(cores)
    if sys.platform == "darwin":
        answer = subprocess.run(
            ["sysctl", "-n", "hw.physicalcpu"],
            capture_output=True,
            text=True,
            check=True,
        )
        return int(answer.stdout.strip())
    raise RuntimeError(f"no way to count physical cores on {sys.platform}")


needs_two_cpus = pytest.mark.skipif(
    CPUS < 2,
    reason=(
        f"this process may use {CPUS} CPU: with one, @cluster runs the loop "
        "here and there are no worker processes to observe"
    ),
)


@pytest.fixture(autouse=True)
def nothing_measured_yet():
    """Every test starts as a fresh process would: no loop timed so far.

    What a loop cost last time decides whether it is divided this time, and
    that record is per function and process-wide -- so without this, which
    tests ran earlier would decide what each test observes.
    """
    decorator_module._SECONDS_PER_ITERATION.clear()
    decorator_module._ABANDONED.clear()


# --------------------------------------------------------------------------
# Work
# --------------------------------------------------------------------------


def spin(rounds):
    """A fixed amount of arithmetic -- not a fixed amount of time.

    A loop that waits on the clock finishes in the same wall time however
    few CPUs it shares, so it cannot show that work was divided.
    """
    total = 0
    for value in range(rounds):
        total += value * value
    return total


@pytest.fixture(scope="module")
def rounds():
    """How many rounds of ``spin`` take about 0.12 s on this machine.

    The fastest of several probes: one probe of a few milliseconds, taken
    while the CPU was busy with an earlier test's processes (or on a slower
    core), made ``rounds`` a third of what it should be, and a loop sized
    to cost 0.48 s measured 0.17 s -- under the threshold the test is about.
    """
    probe = 200_000
    fastest = float("inf")
    for _ in range(5):
        started = time.perf_counter()
        spin(probe)
        fastest = min(fastest, time.perf_counter() - started)
    return max(probe, int(probe * 0.12 / fastest))


def squares_and_pids(values, rounds):
    """The loop most of these tests divide: independent, collected in order."""
    out = []
    for value in values:
        spin(rounds)
        out.append((value * value, os.getpid()))
    return out


def values_of(result):
    return [value for value, _ in result]


def pids_of(result):
    return {pid for _, pid in result}


def records(caplog, level, containing):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "clustrix.decorator"
        and record.levelno == level
        and containing in record.getMessage()
    ]


# --------------------------------------------------------------------------
# The loop is divided, and the answer is the function's own
# --------------------------------------------------------------------------


@needs_two_cpus
def test_a_cpu_bound_loop_is_divided_among_other_processes_and_is_faster(rounds):
    """Eight iterations of about 0.2 s each -- few and expensive, the case in
    which running one iteration alone first to time it cost the most."""
    values = list(range(8))
    work = int(rounds * 0.2 / 0.12)
    workers = min(4, CPUS)
    divided = cluster(cores=4)(squares_and_pids)

    # The pool is kept between calls; starting its interpreters is paid once
    # and is not what is being measured.
    divided(values[:workers], work)

    started = time.perf_counter()
    direct = squares_and_pids(values, work)
    sequential_seconds = time.perf_counter() - started

    started = time.perf_counter()
    split = divided(values, work)
    split_seconds = time.perf_counter() - started

    # The work can run at once on at most this many cores: the speed-up
    # cannot exceed it, however many logical CPUs the workers are spread on.
    cores = min(workers, physical_cores_this_process_may_use())
    print(
        f"\n{len(values)} iterations, {workers} workers on {CPUS} CPUs "
        f"({cores} physical cores usable): sequential "
        f"{sequential_seconds:.2f}s, split {split_seconds:.2f}s "
        f"({sequential_seconds / split_seconds:.2f}x)"
    )

    assert values_of(split) == values_of(direct) == [v * v for v in values]
    pids = pids_of(split)
    assert os.getpid() not in pids, "an iteration ran in the calling process"
    assert len(pids) == workers, pids
    if cores >= 2:
        # Divided ideally the loop takes 1/cores of the sequential time; not
        # divided (all in one process, or the workers queued on one core) it
        # takes the whole of it, plus the pool's overhead. The bound is the
        # midpoint of those two: 0.75 on two cores, 0.625 on four. On one
        # core the two outcomes take the same time and nothing separates them.
        bound = (1 + 1 / cores) / 2
        assert split_seconds < bound * sequential_seconds, (
            f"dividing among {workers} workers on {cores} physical cores took "
            f"{split_seconds:.2f}s against {sequential_seconds:.2f}s "
            f"sequentially; divided it should take under {bound:.3f} of that"
        )


@needs_two_cpus
def test_cores_bounds_the_workers_one_call_uses(rounds):
    """The shared pool may be wider than this call asked for."""
    shared_pool(CPUS)  # as wide as it will get, before asking for two

    result = cluster(cores=2)(squares_and_pids)(list(range(8)), rounds)

    assert values_of(result) == [v * v for v in range(8)]
    assert len(pids_of(result)) == 2 and os.getpid() not in pids_of(result)


@needs_two_cpus
def test_cores_minus_one_uses_the_cpus_this_process_may_use(rounds):
    values = list(range(4 * CPUS))

    result = cluster(cores=-1)(squares_and_pids)(values, rounds)

    assert values_of(result) == [v * v for v in values]
    pids = pids_of(result)
    assert os.getpid() not in pids
    assert 2 <= len(pids) <= CPUS, pids


@needs_two_cpus
def test_more_cores_than_cpus_is_capped_at_the_cpus(rounds):
    values = list(range(4 * CPUS))

    result = cluster(cores=4 * CPUS)(squares_and_pids)(values, rounds)

    assert values_of(result) == [v * v for v in values]
    assert len(pids_of(result)) <= CPUS


def test_one_core_runs_the_loop_in_this_process(rounds, caplog):
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=1)(squares_and_pids)([1, 2, 3], rounds // 50)

    assert values_of(result) == [1, 4, 9]
    assert pids_of(result) == {os.getpid()}
    assert not records(caplog, logging.WARNING, "has no effect here")


def test_parallel_false_runs_the_loop_in_this_process(rounds, caplog):
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4, parallel=False)(squares_and_pids)(
            [1, 2, 3], rounds // 50
        )

    assert values_of(result) == [1, 4, 9]
    assert pids_of(result) == {os.getpid()}
    # Four workers were asked for and none will exist: that is said.
    assert len(records(caplog, logging.WARNING, "@cluster(cores=4)")) == 1


def labelled(values, seconds):
    """Its cost per iteration is whatever the caller says it is."""
    out = []
    for value in values:
        time.sleep(seconds)
        out.append((value * value, os.getpid()))
    return out


@needs_two_cpus
def test_a_tiny_loop_is_divided_once_to_measure_it_and_then_runs_here(caplog):
    decorated = cluster(cores=4)(labelled)
    here = {os.getpid()}

    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        first = decorated(list(range(40)), 0)
        assert not records(caplog, logging.INFO, "too short"), caplog.text
        second = decorated(list(range(40)), 0)

    assert values_of(first) == values_of(second) == [v * v for v in range(40)]
    assert os.getpid() not in pids_of(first), "never measured: it is divided"
    assert pids_of(second) == here, "measured as tiny: it runs in this process"
    said = records(caplog, logging.INFO, "too short to be worth dividing")
    assert len(said) == 1 and "labelled" in said[0], caplog.text
    assert "runs in this process" in said[0]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def labelled_reading_a_big_value(values):
    """Iterations that do nothing, reaching a value slow to digest."""
    import _slow_to_fingerprint_model as model

    out = []
    for value in values:
        time.sleep(0)
        out.append((value * value + model.first(), os.getpid()))
    return out


@needs_two_cpus
def test_what_a_piece_s_checks_cost_is_not_counted_as_its_iterations(caplog):
    """The time stored for the next call's decision was the whole piece's:
    the state digests before and after the iterations as well as the
    iterations. Here the digests of a module holding 45000 one-item lists
    (90000 objects to walk) take far longer than forty iterations that do
    nothing, so the loop was measured as worth dividing and divided again.
    Only the ``for`` statement is timed now."""
    decorated = cluster(cores=4)(labelled_reading_a_big_value)
    here = {os.getpid()}

    code = labelled_reading_a_big_value.__code__
    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        first = decorated(list(range(40)))
        measured = decorator_module._SECONDS_PER_ITERATION[code] * 40
        second = decorated(list(range(40)))
    print(caplog.text, f"the divided call measured {measured:.4f}s for 40 iterations")

    assert values_of(first) == values_of(second) == [v * v for v in range(40)]
    assert os.getpid() not in pids_of(first), "never measured: it is divided"
    assert measured < MIN_SECONDS_WORTH_DIVIDING / 4
    assert pids_of(second) == here, "measured as tiny: it runs in this process"


@needs_two_cpus
def test_a_real_run_after_a_smoke_test_says_it_was_not_divided(caplog):
    """A simulated user ran a small test first, then the real sweep: the
    real one ran undivided on the smoke test's measurement, and only an
    INFO line said so. It is a WARNING once the run turns out long."""
    decorated = cluster(cores=4)(labelled)
    six = list(range(6))
    decorated(six, 0)  # the smoke test: divided, measured as cheap

    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        result = decorated(six, MIN_SECONDS_WORTH_DIVIDING / 2)

    assert pids_of(result) == {os.getpid()}
    said = records(caplog, logging.WARNING, "this call took")
    assert len(said) == 1 and "The next call is divided" in said[0], caplog.text


@needs_two_cpus
def test_the_decision_follows_the_cost_as_it_changes_between_calls():
    """Each call is judged by the measurement the call before it left, and
    every call leaves one -- divided or not."""
    decorated = cluster(cores=4)(labelled)
    here = {os.getpid()}
    six = list(range(6))
    expensive = MIN_SECONDS_WORTH_DIVIDING  # per iteration: 6 of them is 6x over

    def ran_here(seconds):
        result = decorated(six, seconds)
        assert values_of(result) == [v * v for v in six]
        return pids_of(result) == here

    assert not ran_here(0), "1: never measured, so divided -- and found cheap"
    assert ran_here(0), "2: known cheap, so run here"
    assert ran_here(expensive), "3: still believed cheap -- and found expensive"
    assert not ran_here(expensive), "4: known expensive, so divided"
    assert not ran_here(0), "5: still believed expensive -- and found cheap"
    assert ran_here(0), "6: known cheap again"


@needs_two_cpus
def test_the_threshold_is_about_the_whole_loop_not_one_iteration(caplog):
    """Each iteration is well under the threshold; forty of them are not.

    An iteration sleeps rather than spins. What a second call decides comes
    from what the first one measured, and spin rounds calibrated at the
    start of the module measured 0.17 s here instead of 0.48 s once the
    machine's load had changed in between. A sleep is never shorter than
    asked, whatever else the machine is doing.
    """
    per_iteration = 0.012
    decorated = cluster(cores=2)(labelled)
    decorated(list(range(40)), per_iteration)  # measured in the workers

    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        result = decorated(list(range(40)), per_iteration)

    assert per_iteration < MIN_SECONDS_WORTH_DIVIDING < per_iteration * 40
    assert values_of(result) == [v * v for v in range(40)]
    assert not records(caplog, logging.INFO, "too short"), caplog.text
    assert len(pids_of(result)) == 2 and os.getpid() not in pids_of(result)


def small_job(values):
    out = []
    for value in values:
        out.append(spin(100) + value)
    return out


@needs_two_cpus
def test_a_small_function_called_thousands_of_times_does_not_pay_for_a_pool():
    """Why a loop is not simply always divided. A round trip to a worker is
    measured in milliseconds; this function takes a fraction of one.

    The bound is about the pool, not about the decorator itself: a decorated
    call that runs here still costs some tens of microseconds more than a
    bare one (configuration, binding the arguments), which is a small part
    of this function and would be most of an empty one."""
    arguments = list(range(60))
    decorated = cluster(cores=4)(small_job)
    expected = small_job(arguments)
    assert decorated(arguments) == expected  # the one divided, measuring call

    # Ten alternating blocks of 200 calls each, each side its fastest block
    # times ten (timeit's rule: contention only ever adds time). Timing the
    # 2000 of each in two windows compared two different loads: under
    # ``pytest -n 8`` the decorated window often had other tests' pools
    # starting in it, and came out at 2.0x for a cost of 1.4x.
    plain_blocks, decorated_blocks = [], []
    for _ in range(10):
        started = time.perf_counter()
        for _ in range(200):
            small_job(arguments)
        plain_blocks.append(time.perf_counter() - started)
        started = time.perf_counter()
        for _ in range(200):
            result = decorated(arguments)
        decorated_blocks.append(time.perf_counter() - started)
    plain_seconds = 10 * min(plain_blocks)
    decorated_seconds = 10 * min(decorated_blocks)

    print(
        f"\n2000 calls: undecorated {plain_seconds:.3f}s "
        f"({plain_seconds / 2000 * 1e6:.0f} us each), decorated "
        f"{decorated_seconds:.3f}s ({decorated_seconds / plain_seconds:.2f}x)"
    )
    assert result == expected
    assert decorated_seconds < 2 * plain_seconds


# --------------------------------------------------------------------------
# Loops the analysis refuses run here, unsplit
# --------------------------------------------------------------------------


def running_total(values):
    """Each iteration needs the one before it."""
    seen = []
    previous = 0
    for value in values:
        previous = previous + value
        seen.append((previous, os.getpid()))
    return seen


def first_negative(values):
    found = []
    for value in values:
        if value < 0:
            found.append((value, os.getpid()))
            break
    return found


AUDIT_TRAIL = []


def audited(values):
    out = []
    for value in values:
        AUDIT_TRAIL.append(value)
        out.append((value + 1, os.getpid()))
    return out


def noisy(values):
    out = []
    for value in values:
        out.append((value + random.random(), os.getpid()))
    return out


@pytest.mark.parametrize(
    "function, arguments, reason",
    [
        (running_total, ([1, 2, 3, 4],), "previous is read before the iteration"),
        (first_negative, ([3, -1, -2, 5],), "break stops the loop early"),
        (
            audited,
            ([1, 2, 3],),
            "AUDIT_TRAIL is not created in this function and the loop changes it",
        ),
        (
            noisy,
            ([1, 2, 3],),
            "random.random() uses a random generator shared by the whole process",
        ),
    ],
    ids=["carried-value", "break", "global-write", "unseeded-rng"],
)
def test_a_refused_loop_runs_here_and_says_once_that_cores_went_unused(
    function, arguments, reason, caplog
):
    random.seed(1234)
    AUDIT_TRAIL.clear()
    direct = function(*arguments)
    trail_after_direct = list(AUDIT_TRAIL)

    decorated = cluster(cores=4)(function)
    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        results = []
        for _ in range(3):
            random.seed(1234)
            AUDIT_TRAIL.clear()
            results.append(decorated(*arguments))

    for result in results:
        assert values_of(result) == values_of(direct)
        assert pids_of(result) <= {os.getpid()}, "a refused loop left this process"
    assert AUDIT_TRAIL == trail_after_direct, "the global was not written here"

    # Three calls, one warning: the throttle of _warn_cores_unused (#152).
    warned = records(caplog, logging.WARNING, "@cluster(cores=4) has no effect here")
    assert len(warned) == 1, warned
    assert f"{function.__name__} has no loop that can be split" in warned[0]
    assert "clustrix.explain(function)" in warned[0]
    # ... and what it points at has the reason, on the wrapper too.
    assert reason in explain(decorated)
    assert reason in explain(function)
    # The decision itself is logged every time, as information.
    assert len(records(caplog, logging.INFO, "runs unsplit")) == 3


def test_declining_without_a_cores_request_is_a_decision_not_a_warning(caplog):
    """Nobody asked for workers, so there is nothing to be sorry about."""
    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        result = cluster(running_total)([1, 2, 3])

    assert values_of(result) == [1, 3, 6]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text
    said = records(caplog, logging.INFO, "running_total runs unsplit")
    assert len(said) == 1 and "carries a value from the previous iteration" in said[0]


def test_a_function_whose_source_is_gone_runs_here_and_says_why(caplog):
    namespace = {"os": os}
    exec(
        "def made_by_exec(values):\n"
        "    out = []\n"
        "    for value in values:\n"
        "        out.append((value * 3, os.getpid()))\n"
        "    return out\n",
        namespace,
    )
    decorated = cluster(cores=4)(namespace["made_by_exec"])

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = decorated([1, 2, 3])

    assert values_of(result) == [3, 6, 9] and pids_of(result) == {os.getpid()}
    assert len(records(caplog, logging.WARNING, "made_by_exec has no loop")) == 1
    assert "its source is not available" in explain(decorated)


# --------------------------------------------------------------------------
# Checks that need real values: the split is abandoned, the answer is not
# --------------------------------------------------------------------------


# Changes its argument. Compiled from a string, so its source cannot be read:
# with source, the change is found before anything runs (test_parallelize),
# and these tests are about the checks that run behind that.
exec(
    "def bump(counter, amount):\n"
    "    counter['total'] += amount\n"
    "    return counter['total']\n"
)


def tallied(values, counter):
    out = []
    for value in values:
        out.append(bump(counter, value))  # noqa: F821 -- defined by the exec above
    return out


def collected_into(values, out, seen):
    for value in values:
        out.append(value + len(seen))
    return list(out)


# Changes the row it is handed. Compiled from a string, so its source
# cannot be read: a change in sight is refused before anything runs
# (review D5), and this test is about the check that runs behind that.
exec("def extend_row(row):\n    row.append(sum(row))\n")


def rows_extended(rows):
    lengths = []
    for row in rows:
        extend_row(row)  # noqa: F821 -- defined by the exec above
        lengths.append(len(row))
    return lengths


def _tallied_case():
    counter = {"total": 100}
    return (list(range(1, 9)), counter), counter


def _aliased_case():
    shared = [10]
    return ([1, 2, 3, 4], shared, shared), shared


def _rows_case():
    rows = [[1, 2], [3], [4, 5, 6], [7]]
    return (rows,), rows


@needs_two_cpus
@pytest.mark.parametrize(
    "function, case, reason",
    [
        (tallied, _tallied_case, "the loop changed counter"),
        (collected_into, _aliased_case, "seen can reach an object out collects into"),
        (rows_extended, _rows_case, "the loop changed the items being looped over"),
    ],
    ids=["hidden-mutation", "aliased-collector", "items-mutated"],
)
def test_a_split_found_unsafe_at_run_time_is_abandoned_for_the_direct_answer(
    function, case, reason, caplog
):
    arguments, watched = case()
    direct = function(*arguments)
    state_after_direct = repr(watched)

    arguments, watched = case()
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(function)(*arguments)

    assert result == direct
    assert (
        repr(watched) == state_after_direct
    ), "the caller's object is not as a direct call leaves it"
    said = records(caplog, logging.WARNING, f"{function.__name__}: not split")
    assert len(said) == 1 and reason in said[0], caplog.text


@needs_two_cpus
def test_a_loop_abandoned_once_is_not_divided_again(caplog):
    """Dividing it again would run the chunks, throw them away and run the
    loop a second time on every call: twice the work, and twice anything
    the loop does besides computing. One warning, then it simply runs."""
    decorated = cluster(cores=4)(tallied)
    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        arguments, _ = _tallied_case()
        first = decorated(*arguments)
        caplog.clear()

        arguments, counter = _tallied_case()
        second = decorated(*arguments)

    direct_arguments, direct_counter = _tallied_case()
    assert first == second == tallied(*direct_arguments)
    assert counter == direct_counter
    assert records(caplog, logging.WARNING, "not split") == []
    assert len(records(caplog, logging.INFO, "found on an earlier call")) == 1


@needs_two_cpus
def test_the_first_abandonment_warns_that_side_effects_happened_twice(caplog):
    arguments, _ = _tallied_case()
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        cluster(cores=4)(tallied)(*arguments)

    (said,) = records(caplog, logging.WARNING, "not split")
    assert "happened in that attempt as well" in said
    assert "parallel=False" in said


def make_tiny(offset):
    """A new function object on every call -- one code object throughout."""

    @cluster(cores=4)
    def tiny(values):
        return [(value + offset, os.getpid()) for value in values]

    return tiny


@needs_two_cpus
def test_what_was_learned_about_a_loop_belongs_to_its_code_not_one_function_object():
    """A function defined inside another is recreated per call of the outer
    one. Kept against the function object, its loop was "never measured"
    every time, and so was divided every time."""
    first = make_tiny(1)([1, 2, 3])
    again = make_tiny(2)([1, 2, 3])

    assert [value for value, _ in first] == [2, 3, 4]
    assert [value for value, _ in again] == [3, 4, 5]
    assert all(pid != os.getpid() for _, pid in first), "measured in workers once"
    assert all(pid == os.getpid() for _, pid in again), "then known to be tiny"


def printing_tally(values, counter):
    out = []
    for value in values:
        print(f"adding {value}")
        out.append(bump(counter, value))  # noqa: F821 -- defined by the exec above
    return out


@needs_two_cpus
def test_an_abandoned_split_does_not_print_the_loop_s_output_twice(capsys):
    """The chunks ran, and printed, before the split was found unsafe. The
    loop then runs again here and prints for itself; replaying what the
    workers captured as well showed every line twice."""
    result = cluster(cores=4)(printing_tally)([1, 2, 3, 4], {"total": 0})

    assert result == [1, 3, 6, 10]
    assert capsys.readouterr().out == "".join(f"adding {v}\n" for v in [1, 2, 3, 4])


# --------------------------------------------------------------------------
# Exceptions and output
# --------------------------------------------------------------------------


class Unlucky(Exception):
    pass


def trips_on(values, bad, rounds):
    out = []
    for value in values:
        spin(rounds)
        print(f"reached {value}")
        if value in bad:
            raise Unlucky(f"value {value} is not allowed")
        out.append(value)
    return out


@needs_two_cpus
def test_an_exception_in_an_iteration_arrives_as_itself_with_the_worker_s_traceback(
    rounds, capsys
):
    values = list(range(16))
    decorated = cluster(cores=4)(trips_on)

    # 2 is in the first of the four pieces: only its error arrives from a
    # worker (a later piece's runs the loop again in order here:
    # test_a_later_pieces_error_is_raised_as_a_direct_call_raises_it).
    with pytest.raises(Unlucky) as raised:
        decorated(values, {2, 13}, rounds // 4)

    # The one a sequential run would have hit first, not whichever chunk
    # happened to finish first.
    assert raised.value.args == ("value 2 is not allowed",)
    # The worker's traceback is a note, not the cause (review C5).
    assert raised.value.__cause__ is None
    assert any(n.startswith(REMOTE_TRACEBACK_NOTE) for n in raised.value.__notes__)
    shown = "".join(traceback.format_exception(raised.value))
    assert "Unlucky: value 2 is not allowed" in shown
    # The worker's frame is the generated loop body, named after the
    # function (review C6: it was ``__cx_body``) and numbered as the user's
    # editor numbers the line that raised. (Its file name is not the user's:
    # cloudpickle replaces a shipped code object's with "<dynamic-code>".)
    lines, first = inspect.getsourcelines(trips_on)
    raising = first + next(i for i, line in enumerate(lines) if "raise" in line)
    assert f"line {raising}, in trips_on" in shown, shown

    # What the iterations before the failing one printed is not lost.
    printed = capsys.readouterr().out
    assert printed.startswith("".join(f"reached {v}\n" for v in range(3))), printed


def announces(values, rounds):
    out = []
    for value in values:
        spin(rounds)
        print(f"item {value}")
        out.append(value)
    print("after the loop")
    return out


@needs_two_cpus
def test_what_the_loop_prints_appears_once_in_iteration_order(rounds, capsys):
    values = list(range(16))

    assert cluster(cores=4)(announces)(values, rounds // 4) == values

    assert capsys.readouterr().out == (
        "".join(f"item {v}\n" for v in values) + "after the loop\n"
    )


# --------------------------------------------------------------------------
# The shapes a function comes in
# --------------------------------------------------------------------------


class Scaler:
    def __init__(self, factor):
        self.factor = factor

    @cluster(cores=4)
    def scale(self, values):
        out = []
        for value in values:
            out.append((self.factor * value, os.getpid()))
        return out

    def scale_directly(self, values):
        return [self.factor * value for value in values]


@cluster(cores=4)
def flexible(first, *rest, scale=2, offset=0, **named):
    out = []
    for value in (first, *rest):
        out.append((value * scale + offset + sum(named.values()), os.getpid()))
    return out


def make_scaled(multiplier):
    shift = multiplier + 1

    @cluster(cores=4)
    def scaled(values):
        out = []
        for value in values:
            out.append((multiplier * value + shift, os.getpid()))
        return out

    return scaled


def triple(value):
    return 3 * value


@cluster(cores=4)
def all_tripled(values):
    return [(triple(value), os.getpid()) for value in values]


@cluster(cores=4)
def tripled_by_key(values):
    return {value: (triple(value), os.getpid()) for value in values if value % 2}


@needs_two_cpus
def test_a_method_is_divided_and_sees_self():
    scaler = Scaler(7)

    result = scaler.scale([1, 2, 3, 4])

    assert values_of(result) == scaler.scale_directly([1, 2, 3, 4])
    assert os.getpid() not in pids_of(result)
    assert "SPLIT" in explain(Scaler.scale)


@needs_two_cpus
def test_star_args_keyword_only_defaults_and_double_star_are_bound_as_python_does():
    result = flexible(1, 2, 3, offset=10, extra=100, more=1000)
    assert values_of(result) == [v * 2 + 10 + 1100 for v in (1, 2, 3)]
    assert os.getpid() not in pids_of(result)

    assert values_of(flexible(5)) == [10]
    assert values_of(flexible(5, 6, scale=3)) == [15, 18]
    with pytest.raises(TypeError):
        flexible()  # the function's own signature still refuses this


@needs_two_cpus
def test_a_closure_defined_inside_another_function_keeps_its_outer_variables():
    result = make_scaled(5)([1, 2, 3])
    assert values_of(result) == [5 * v + 6 for v in (1, 2, 3)]
    assert os.getpid() not in pids_of(result)

    # Two closures over different values are two functions, not one plan.
    assert values_of(make_scaled(2)([1, 2, 3])) == [2 * v + 3 for v in (1, 2, 3)]


@needs_two_cpus
def test_a_body_that_is_only_a_comprehension_is_divided():
    result = all_tripled([1, 2, 3, 4, 5])
    assert values_of(result) == [3, 6, 9, 12, 15]
    assert os.getpid() not in pids_of(result)

    by_key = tripled_by_key([1, 2, 3, 4, 5])
    assert {key: value for key, (value, _) in by_key.items()} == {1: 3, 3: 9, 5: 15}
    assert list(by_key) == [1, 3, 5], "insertion order is the loop's order"
    assert os.getpid() not in {pid for _, pid in by_key.values()}


def test_an_empty_loop_returns_what_the_function_returns():
    assert cluster(cores=4)(squares_and_pids)([], 1) == []
    assert all_tripled([]) == []


def test_explain_works_on_the_decorated_function():
    decorated = cluster(cores=4)(squares_and_pids)

    account = explain(decorated)

    assert account == explain(squares_and_pids) == clustrix.explain(decorated)
    assert account.startswith("squares_and_pids:")
    assert "for value in values` -- SPLIT" in account
    assert "collected in order: out" in account
    assert "code before the loop runs in the caller" in account


# --------------------------------------------------------------------------
# What changes between calls
# --------------------------------------------------------------------------

FACTOR = 2

#: Three iterations of this are comfortably worth dividing, on every call.
PAUSE = 0.4 * MIN_SECONDS_WORTH_DIVIDING


def uses_a_global(values):
    out = []
    for value in values:
        time.sleep(PAUSE)
        out.append((value * FACTOR, os.getpid()))
    return out


@needs_two_cpus
def test_configure_between_calls_is_honoured_by_an_already_decorated_function():
    """The plan is made once per function; where it runs is decided per call."""
    decorated = cluster(cores=4)(uses_a_global)
    here = {os.getpid()}

    assert os.getpid() not in pids_of(decorated([1, 2, 3]))

    configure(auto_parallel=False)
    assert pids_of(decorated([1, 2, 3])) == here

    configure(auto_parallel=True)
    assert os.getpid() not in pids_of(decorated([1, 2, 3]))

    configure(default_cores=1)  # the decorator's own cores=4 still wins
    assert os.getpid() not in pids_of(decorated([1, 2, 3]))

    bare = cluster(uses_a_global)  # ... and without one, the default decides
    assert pids_of(bare([1, 2, 3])) == here
    configure(default_cores=2)
    assert os.getpid() not in pids_of(bare([1, 2, 3]))


@needs_two_cpus
def test_a_global_rebound_between_calls_is_seen_by_the_workers(monkeypatch):
    decorated = cluster(cores=4)(uses_a_global)
    assert values_of(decorated([1, 2, 3])) == [2, 4, 6]

    monkeypatch.setattr(sys.modules[__name__], "FACTOR", 10)

    result = decorated([1, 2, 3])
    assert values_of(result) == [10, 20, 30] == values_of(uses_a_global([1, 2, 3]))
    assert os.getpid() not in pids_of(result)


# --------------------------------------------------------------------------
# Several callers at once, and a caller that is itself a worker
# --------------------------------------------------------------------------


@needs_two_cpus
def test_four_threads_calling_at_once_each_get_their_own_answer():
    # Slept, not spun, for the reason test_the_threshold_is_about_the_whole_
    # loop_not_one_iteration gives: the calls in the race are divided only
    # if the first call measured them as worth it.
    decorated = cluster(cores=4)(labelled)
    work = 0.03  # twelve of these are worth dividing
    assert 12 * work > MIN_SECONDS_WORTH_DIVIDING
    decorated([0, 1], work)  # the pool exists before the race starts
    answers, errors = {}, []

    def call(index):
        try:
            answers[index] = decorated(list(range(index, index + 12)), work)
        except BaseException as error:  # noqa: BLE001 - asserted on below
            errors.append(repr(error))

    threads = [threading.Thread(target=call, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert errors == []
    assert sorted(answers) == [0, 1, 2, 3]
    for index, result in answers.items():
        assert values_of(result) == [v * v for v in range(index, index + 12)]
    everywhere = set().union(*(pids_of(result) for result in answers.values()))
    assert os.getpid() not in everywhere
    # Four callers share the workers; they do not each bring their own.
    assert len(everywhere) <= shared_pool(1).size, everywhere


@cluster(cores=4)
def inner_loop(values, rounds):
    out = []
    for value in values:
        spin(rounds)
        out.append((value, os.getpid()))
    return out


@cluster(cores=4)
def outer_loop(count, rounds):
    out = []
    for index in range(count):
        out.append((os.getpid(), inner_loop([index, index + 1, index + 2], rounds)))
    return out


@needs_two_cpus
def test_a_divided_loop_that_calls_a_decorated_function_does_not_divide_again(rounds):
    """Each worker would otherwise start ``cores`` workers of its own: this
    test's four-worker loop was measured running in twenty processes."""
    result = outer_loop(8, rounds // 3)

    assert [values_of(inner) for _, inner in result] == [
        [index, index + 1, index + 2] for index in range(8)
    ]
    outer_pids = {pid for pid, _ in result}
    assert os.getpid() not in outer_pids and len(outer_pids) >= 2
    for outer_pid, inner in result:
        assert pids_of(inner) == {
            outer_pid
        }, "the inner loop left the worker that called it: a pool inside a pool"
    assert len(outer_pids) <= min(4, CPUS)


# --------------------------------------------------------------------------
# What an adversarial review found
# --------------------------------------------------------------------------


class Guarded:
    """An object a direct call is happy with and pickle is not."""

    def __init__(self, factor):
        self.factor = factor
        self.lock = threading.Lock()

    @cluster(cores=4)
    def scale(self, values):
        out = []
        for value in values:
            out.append((self.factor * value, os.getpid()))
        return out


@needs_two_cpus
def test_a_loop_reading_something_that_cannot_be_pickled_runs_here(caplog):
    """D2. ``TypeError: cannot pickle '_thread.lock' object`` used to come
    out of the decorated call, where calling the function directly works."""
    guarded = Guarded(3)

    with caplog.at_level(logging.INFO, logger="clustrix"):
        result = guarded.scale([1, 2, 3, 4])

    print(caplog.text)
    assert values_of(result) == [3, 6, 9, 12]
    assert pids_of(result) == {os.getpid()}
    assert "'self' (a Guarded)" in caplog.text
    assert "_thread.lock" not in caplog.text, "what pickling said is not logged"


def reads_where_it_is(names):
    out = []
    for name in names:
        with open(name) as handle:
            out.append(
                (handle.read(), os.environ.get("CLUSTRIX_TEST_MODE"), os.getpid())
            )
    return out


@needs_two_cpus
def test_a_divided_loop_sees_the_directory_and_environment_of_this_call(
    tmp_path, monkeypatch
):
    """W1. The pool's workers are older than the ``os.chdir``."""
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        for index in range(4):
            (tmp_path / name / f"{index}.txt").write_text(f"{name} {index}")
    names = [f"{index}.txt" for index in range(4)]
    decorated = cluster(cores=4)(reads_where_it_is)

    monkeypatch.chdir(tmp_path / "first")
    monkeypatch.delenv("CLUSTRIX_TEST_MODE", raising=False)
    before = decorated(names)
    decorator_module._SECONDS_PER_ITERATION.clear()  # divide the next call too
    monkeypatch.chdir(tmp_path / "second")
    monkeypatch.setenv("CLUSTRIX_TEST_MODE", "fast")
    after = decorated(names)

    assert [(text, mode) for text, mode, _ in before] == [
        (f"first {index}", None) for index in range(4)
    ]
    assert [(text, mode) for text, mode, _ in after] == [
        (f"second {index}", "fast") for index in range(4)
    ]
    assert os.getpid() not in {pid for _, _, pid in before + after}


def complains(values, rounds):
    import warnings

    out = []
    for value in values:
        spin(rounds)
        print(f"err {value}", file=sys.stderr)
        warnings.warn(f"value {value} is deprecated", DeprecationWarning)
        out.append(value)
    return out


@needs_two_cpus
def test_stderr_and_warnings_from_the_loop_arrive_where_they_belong(rounds, capsys):
    """W4, W5. Standard error came out on standard output, and a warning
    was text there too, invisible to ``warnings.catch_warnings``."""
    import warnings

    values = list(range(8))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert cluster(cores=4)(complains)(values, rounds // 4) == values

    shown = capsys.readouterr()
    assert shown.out == ""
    assert shown.err == "".join(f"err {v}\n" for v in values)
    assert [str(w.message) for w in caught] == [
        f"value {v} is deprecated" for v in values
    ]
    assert {w.category for w in caught} == {DeprecationWarning}


@needs_two_cpus
def test_ctrl_c_during_a_divided_loop_returns_at_once_and_leaves_no_workers(tmp_path):
    """W3. It used to return only when every chunk had finished."""
    import signal
    import subprocess
    import textwrap

    script = tmp_path / "driver.py"
    script.write_text(textwrap.dedent("""
            import signal, time
            from clustrix import cluster

            signal.signal(signal.SIGINT, signal.default_int_handler)

            @cluster(cores=2)
            def slow(n):
                out = []
                for i in range(n):
                    time.sleep(1.5)
                    out.append(i)
                return out

            print("READY", flush=True)
            print("FINISHED", slow(8), flush=True)
            """))
    driver = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={
            **os.environ,
            "CLUSTRIX_CONFIG_DIR": str(tmp_path),
            # The package under test, wherever this test was collected from.
            "PYTHONPATH": os.path.dirname(os.path.dirname(clustrix.__file__)),
        },
    )
    try:
        assert driver.stdout.readline().strip() == "READY"
        time.sleep(1.5)
        interrupted = time.perf_counter()
        os.kill(driver.pid, signal.SIGINT)
        out, err = driver.communicate(timeout=60)
        elapsed = time.perf_counter() - interrupted
    finally:
        try:
            os.killpg(driver.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    print(f"exited {elapsed:.2f}s after SIGINT, status {driver.returncode}\n{err}")
    assert "KeyboardInterrupt" in err and "FINISHED" not in out
    assert elapsed < 3, f"waited {elapsed:.1f}s for a loop with 6s still to run"
    left = subprocess.run(
        ["pgrep", "-g", str(driver.pid), "-f", "clustrix.loop_workers"],
        capture_output=True,
        text=True,
    ).stdout.split()
    assert left == [], f"worker processes left behind: {left}"


# -- #176 W2: SIGTERM while waiting for jobs --------------------------------


class TestSigtermStopsTheCall:
    """The handler itself, with real signals. That it cancels real jobs is
    ``tests/real_world/test_sigterm_cancels_jobs_real.py``."""

    @pytest.fixture(autouse=True)
    def default_disposition(self):
        """Each test starts from the default, whatever an earlier test in
        this process left installed, and puts that back afterwards."""
        import signal

        previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
        yield
        signal.signal(signal.SIGTERM, previous)

    def test_a_real_sigterm_unwinds_the_block_and_the_process_dies_by_it(
        self, tmp_path
    ):
        import signal
        import subprocess
        import sys
        import textwrap

        script = tmp_path / "driver.py"
        script.write_text(textwrap.dedent("""
                import signal, time
                from clustrix.decorator import _sigterm_stops_the_call

                try:
                    with _sigterm_stops_the_call():
                        try:
                            print("WAITING", flush=True)
                            time.sleep(60)
                        except BaseException as error:
                            print("UNWOUND", type(error).__name__, flush=True)
                            raise
                finally:
                    print("NOT REACHED", flush=True)
                """))
        driver = subprocess.Popen(
            [sys.executable, str(script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **os.environ,
                "PYTHONPATH": os.path.dirname(os.path.dirname(clustrix.__file__)),
            },
        )
        assert driver.stdout.readline().strip() == "WAITING"
        driver.send_signal(signal.SIGTERM)
        out, err = driver.communicate(timeout=30)

        assert out.strip() == "UNWOUND _Terminated"
        assert driver.returncode == -signal.SIGTERM
        assert "cancelled" in err

    def test_a_handler_the_program_installed_is_never_replaced(self):
        import signal

        from clustrix.decorator import _sigterm_stops_the_call

        def mine(signum, frame):
            pass

        previous = signal.signal(signal.SIGTERM, mine)
        try:
            with _sigterm_stops_the_call():
                assert signal.getsignal(signal.SIGTERM) is mine
            assert signal.getsignal(signal.SIGTERM) is mine
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_the_default_is_replaced_only_inside_the_block(self):
        import signal

        from clustrix.decorator import _sigterm_stops_the_call

        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        with _sigterm_stops_the_call():
            assert callable(signal.getsignal(signal.SIGTERM))
            with _sigterm_stops_the_call():  # a decorated call inside another
                pass
            assert callable(signal.getsignal(signal.SIGTERM))
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL

    def test_a_call_from_another_thread_touches_nothing(self):
        import signal
        import threading

        from clustrix.decorator import _sigterm_stops_the_call

        seen = []

        def call():
            with _sigterm_stops_the_call():
                seen.append(signal.getsignal(signal.SIGTERM))

        thread = threading.Thread(target=call)
        thread.start()
        thread.join()

        assert seen == [signal.SIG_DFL]


# --------------------------------------------------------------------------
# Cases an adversarial review of the loop checks divided into wrong answers
# --------------------------------------------------------------------------
#
# Each is called undecorated and through @cluster(cores=4), from the same
# starting state, and the two must agree -- in the result and in what the
# call left behind.


def batches(log):
    for t in range(4):
        log.append(t)
        yield t


def progress():
    import itertools

    log = []
    out = []
    for x in itertools.chain.from_iterable([batches(log)]):
        out.append((x, len(log)))
    return out


def two_then_fails():
    yield 10
    yield 20
    raise RuntimeError("the source broke")


def collects_until_the_source_breaks(into):
    import itertools

    for x in itertools.chain.from_iterable([two_then_fails()]):
        into.append(x)
    return into


class LazyIterable:
    """Produces its items only when iterated, and says when it was."""

    def __init__(self, log):
        self.log = log

    def __iter__(self):
        self.log.append("iterated")
        return iter([2, 3])


def chained_with_a_lazy_iterable():
    import itertools

    log = []
    out = []
    for x in itertools.chain(range(2), LazyIterable(log)):
        out.append((x, len(log)))
    return out


@needs_two_cpus
def test_chain_from_iterable_over_a_generator_is_not_listed_early():
    """Listing the chain before the loop ran the generator inside its list
    to the end first: every iteration saw the whole log ([(0, 4), ...])."""
    expected = progress()
    assert expected == [(0, 1), (1, 2), (2, 3), (3, 4)]

    assert cluster(cores=4)(progress)() == expected


@needs_two_cpus
def test_a_source_that_breaks_half_way_leaves_what_a_direct_call_leaves():
    direct: list = []
    with pytest.raises(RuntimeError, match="the source broke"):
        collects_until_the_source_breaks(direct)
    assert direct == [10, 20]

    decorated: list = []
    with pytest.raises(RuntimeError, match="the source broke"):
        cluster(cores=4)(collects_until_the_source_breaks)(decorated)
    assert decorated == direct


@needs_two_cpus
def test_chain_over_an_object_that_iterates_lazily_is_not_listed_early():
    expected = chained_with_a_lazy_iterable()
    assert expected == [(0, 0), (1, 0), (2, 1), (3, 1)]

    assert cluster(cores=4)(chained_with_a_lazy_iterable)() == expected


class CountingRandom(random.Random):
    """Its state is a counter in its __dict__: getstate() does not show it,
    and the pickle a piece is sent leaves it out."""

    def __init__(self):
        super().__init__(0)
        self.n = 0

    def random(self):
        self.n += 1
        return self.n


MYR = CountingRandom()
KEYED = {random.Random(3): "noise"}
HIDDEN = random.Random(5)
HIDDEN_NAME = "HIDDEN"


def reset_review_generators():
    """Back to the starting state, in place: a worker that imports this
    module gets the same objects in the same state either way."""
    MYR.seed(0)
    MYR.n = 0
    for generator in KEYED:
        generator.seed(3)
    HIDDEN.seed(5)


def counts(k):
    out = []
    for _ in range(k):
        out.append(MYR.random())
    return out


def from_a_key():
    for generator in KEYED:
        return generator.random()


def keyed(k):
    out = []
    for _ in range(k):
        out.append(from_a_key())
    return out


def by_globals():
    return globals()["HIDDEN"].random()


def by_getattr():
    return getattr(sys.modules[__name__], HIDDEN_NAME).random()


def through_globals(k):
    out = []
    for _ in range(k):
        out.append(by_globals())
    return out


def through_getattr(k):
    out = []
    for _ in range(k):
        out.append(by_getattr())
    return out


def globals_in_the_body(k):
    out = []
    for _ in range(k):
        out.append(globals()["HIDDEN"].random())
    return out


@needs_two_cpus
@pytest.mark.parametrize(
    "func",
    [counts, keyed, through_globals, through_getattr, globals_in_the_body],
    ids=lambda f: f.__name__,
)
def test_a_generator_reached_another_way_gives_the_sequential_draws(func):
    reset_review_generators()
    expected = func(8)
    assert len(set(expected)) == 8, expected
    reset_review_generators()

    result = cluster(cores=4)(func)(8)

    print(result)
    assert result == expected
    reset_review_generators()


class Stepper:
    """Counts its steps; its pickle leaves the count out, as an optimizer's
    pickle may leave out what it was given. A piece is sent a fresh one, so
    a change to it is lost there and no fingerprint sees it."""

    def __init__(self):
        self.n = 0

    def step(self):
        self.n += 1
        return self.n

    def __iadd__(self, other):
        self.n += other
        return self

    def __reduce__(self):
        return (Stepper, ())


def by_setattr(o):
    setattr(o, "n", o.n + 1)
    return o.n


def by_returned_step(o):
    return o.step()


def by_assigned_step(o):
    v = o.step()
    return v


def by_augmented(o):
    o += 1
    return o.n


def by_alias(o):
    p = o
    p.step()
    return o.n


def by_vars(o):
    vars(o)["n"] += 1
    return o.n


def by_a_helper_s_return(o):
    return by_returned_step(o)


def stepped_by_setattr(o, k):
    out = []
    for _ in range(k):
        out.append(by_setattr(o))
    return out


def stepped_by_returned_step(o, k):
    out = []
    for _ in range(k):
        out.append(by_returned_step(o))
    return out


def stepped_by_assigned_step(o, k):
    out = []
    for _ in range(k):
        out.append(by_assigned_step(o))
    return out


def stepped_by_augmented(o, k):
    out = []
    for _ in range(k):
        out.append(by_augmented(o))
    return out


def stepped_by_alias(o, k):
    out = []
    for _ in range(k):
        out.append(by_alias(o))
    return out


def stepped_by_vars(o, k):
    out = []
    for _ in range(k):
        out.append(by_vars(o))
    return out


def stepped_by_a_helper_s_return(o, k):
    out = []
    for _ in range(k):
        out.append(by_a_helper_s_return(o))
    return out


def stepped_in_the_body(o, k):
    out = []
    for _ in range(k):
        out.append(o.step())
    return out


@needs_two_cpus
@pytest.mark.parametrize(
    "func, found",
    [
        (stepped_by_setattr, "from source"),
        (stepped_by_alias, "from source"),
        (stepped_by_vars, "from source"),
        # A method whose result is used may only read its object (regex
        # match, a pandas query); reading these from source refused correct
        # loops by the dozen. The change is seen at run time instead: the
        # state of what each piece was sent is compared around it.
        (stepped_by_returned_step, "at run time"),
        (stepped_by_assigned_step, "at run time"),
        (stepped_by_augmented, "at run time"),
        (stepped_by_a_helper_s_return, "at run time"),
        (stepped_in_the_body, "at run time"),
    ],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_a_change_to_an_argument_the_pickle_does_not_carry_is_not_lost(
    func, found, caplog
):
    expected = func(Stepper(), 8)
    assert expected == list(range(1, 9))

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        assert cluster(cores=4)(func)(Stepper(), 8) == expected

    print(explain(func), caplog.text)
    if found == "from source":
        assert not explain(func).count("SPLIT"), explain(func)
    else:
        assert "not split -- the loop changed o" in caplog.text


class Remembers:
    """Its pickle drops what it remembers: a copy starts empty."""

    def __init__(self, seen=()):
        self.seen = list(seen)

    def __reduce__(self):
        return (Remembers, ())


def counts_what_it_remembers(memory, k):
    out = []
    for i in range(k):
        out.append(len(memory.seen) + i)
    return out


@needs_two_cpus
def test_a_value_whose_pickle_drops_its_state_is_not_divided(caplog):
    """A piece would be sent an empty copy and answer from it."""
    memory = Remembers([1, 2, 3])
    expected = counts_what_it_remembers(memory, 8)

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(counts_what_it_remembers)(memory, 8)

    assert result == expected
    assert (
        "the pickle of memory does not keep its state, so a change to it in a "
        "piece could not be seen" in caplog.text
    )


@needs_two_cpus
def test_the_values_of_common_libraries_keep_their_state_and_are_divided():
    """The pickle check must not refuse what pickles faithfully."""
    import datetime
    import pathlib
    import re
    from fractions import Fraction

    import numpy as np

    values = {
        "pattern": re.compile(r"a+b"),
        "path": pathlib.Path("/tmp/x.txt"),
        "when": datetime.datetime(2026, 1, 2, 3, 4, 5),
        "array": np.arange(12.0).reshape(3, 4),
        "fraction": Fraction(1, 3),
        "nested": {"a": [1, 2, {3, 4}], "b": (np.float64(2.5), None)},
        "generator": np.random.default_rng(3),
    }

    def uses_them(values, k):
        out = []
        for i in range(k):
            out.append((bool(values["pattern"].match("aab")), i, os.getpid()))
        return out

    result = cluster(cores=4)(uses_them)(values, 8)

    assert [r[:2] for r in result] == [(True, i) for i in range(8)]
    assert os.getpid() not in {r[2] for r in result}, "it was divided"


def _library_value(which):
    if which == "pandas":
        pd = pytest.importorskip("pandas")
        return pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    if which == "sklearn":
        np = pytest.importorskip("numpy")
        linear = pytest.importorskip("sklearn.linear_model")
        return linear.LogisticRegression().fit(np.random.rand(20, 3), [0, 1] * 10)
    torch = pytest.importorskip("torch")
    net = torch.nn.Sequential(torch.nn.Linear(3, 2), torch.nn.BatchNorm1d(2))
    opt = torch.optim.Adam(net.parameters())
    net(torch.rand(4, 3)).sum().backward()
    opt.step()  # an optimizer with state: its pickle rebuilds private fields
    return {"net": net, "opt": opt, "tensor": torch.arange(6.0)}


def reads_a_library_value(value, k):
    out = []
    for i in range(k):
        out.append((type(value).__name__, i, os.getpid()))
    return out


@needs_two_cpus
@pytest.mark.parametrize("which", ["pandas", "sklearn", "torch"])
def test_a_library_value_that_pickles_faithfully_is_divided(which):
    """Comparing a value with its pickled copy must not refuse a trained
    torch optimizer (whose pickle drops private attributes it rebuilds), a
    DataFrame or a fitted estimator."""
    value = _library_value(which)

    result = cluster(cores=4)(reads_a_library_value)(value, 8)

    assert [r[1] for r in result] == list(range(8))
    assert os.getpid() not in {r[2] for r in result}, "it was divided"


exec("def counts_in_state():\n" "    STATE['n'] += 1\n" "    return STATE['n']\n")
STATE = {"n": 0}


def counts_through_a_helper_without_source(k):
    out = []
    for _ in range(k):
        out.append(counts_in_state())  # noqa: F821 -- defined by the exec above
    return out


def counts_in_sight():
    STATE["n"] += 1
    return STATE["n"]


def counts_through_a_helper(k):
    out = []
    for _ in range(k):
        out.append(counts_in_sight())
    return out


COUNTER = __import__("itertools").count()


def takes_a_number():
    return next(COUNTER)


def numbers(k):
    out = []
    for _ in range(k):
        out.append(takes_a_number())
    return out


TOTAL = 0


def adds_one():
    global TOTAL
    TOTAL += 1
    return TOTAL


def totals(k):
    out = []
    for _ in range(k):
        out.append(adds_one())
    return out


def reset_module_globals():
    global COUNTER, TOTAL
    STATE["n"] = 0
    COUNTER = __import__("itertools").count()
    TOTAL = 0


@needs_two_cpus
@pytest.mark.parametrize(
    "func, found",
    [
        (counts_through_a_helper, "from source"),
        (numbers, "from source"),
        (totals, "from source"),
        (counts_through_a_helper_without_source, "at run time"),
    ],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_a_helper_that_changes_a_module_global_gives_the_sequential_answer(
    func, found, caplog
):
    """Divided, each piece counted from its own copy: [1, 2, 1, 2, ...]."""
    reset_module_globals()
    expected = func(8)
    assert len(set(expected)) == 8, expected
    reset_module_globals()

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(func)(8)

    reset_module_globals()
    print(explain(func), caplog.text)
    assert result == expected
    if found == "from source":
        assert "changes the module global" in explain(func)
    else:
        assert "the loop changed the global STATE" in caplog.text


class CountingIterator:
    """An iterator of its own: each item it produces is logged."""

    def __init__(self, log):
        self.log = log
        self.i = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self.i == 4:
            raise StopIteration
        self.i += 1
        self.log.append(self.i)
        return self.i


def _sources(log):
    """The iterators a second review hid a generator behind."""
    import itertools

    return {
        "zip": zip(batches(log), range(8)),
        "zip_longest": itertools.zip_longest(batches(log), range(2)),
        "enumerate(zip)": enumerate(zip(batches(log), "abcd")),
        "zip(*[gen, range])": zip(*[batches(log), range(8)]),
        "chain(zip)": itertools.chain(zip(batches(log), range(8))),
        "zip(custom iterator)": zip(CountingIterator(log), range(8)),
    }


def walks_a_held_source(which):
    log = []
    out = []
    for item in _sources(log)[which]:
        out.append((repr(item), len(log)))
    return out


@needs_two_cpus
@pytest.mark.parametrize("which", sorted(_sources([])), ids=str)
def test_a_generator_held_by_a_zip_is_not_listed_early(which):
    """zip's sources are held in a tuple, which was taken for a plain
    container: the generator inside was run to its end before the first
    iteration, so every iteration saw the whole log."""
    expected = walks_a_held_source(which)
    assert expected[0][1] == 1, expected

    assert cluster(cores=4)(walks_a_held_source)(which) == expected


class Holder:
    pass


HELD = Holder()
HELD.r = random.Random(2)
HELD_REF = weakref.ref(HELD)
HELD_PROXY = weakref.proxy(HELD)
HELD_BY_VALUE = weakref.WeakValueDictionary({"held": HELD})


def through_a_ref():
    return HELD_REF().r.random()


def through_a_proxy():
    return HELD_PROXY.r.random()


def through_a_weak_dict():
    return HELD_BY_VALUE["held"].r.random()


def draws_through_a_ref(k):
    out = []
    for _ in range(k):
        out.append(through_a_ref())
    return out


def draws_through_a_proxy(k):
    out = []
    for _ in range(k):
        out.append(through_a_proxy())
    return out


def draws_through_a_weak_dict(k):
    out = []
    for _ in range(k):
        out.append(through_a_weak_dict())
    return out


@needs_two_cpus
@pytest.mark.parametrize(
    "func",
    [draws_through_a_ref, draws_through_a_proxy, draws_through_a_weak_dict],
    ids=lambda f: f.__name__,
)
def test_a_generator_behind_a_weak_reference_gives_the_sequential_draws(func):
    HELD.r.seed(2)
    expected = func(8)
    assert len(set(expected)) == 8
    HELD.r.seed(2)

    result = cluster(cores=4)(func)(8)

    HELD.r.seed(2)
    assert result == expected


RESULTS = []


def get_results():
    return RESULTS


@contextlib.contextmanager
def opened(target):
    yield target


def record(n):
    for i in range(n):
        with opened(get_results()) as results:
            results.append(i)
    return len(RESULTS)


@needs_two_cpus
def test_a_module_list_a_helper_hands_the_body_is_watched(caplog):
    """The documented example of what no check saw: a direct call returns
    8, the divided one returned 0 -- each worker appended to its own copy.
    The globals the called functions name are now fingerprinted too."""
    RESULTS.clear()
    expected = record(8)
    RESULTS.clear()

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(record)(8)

    print(caplog.text)
    RESULTS.clear()
    assert result == expected == 8
    assert "the loop changed the global RESULTS" in caplog.text


@functools.lru_cache(maxsize=None)
def slow_square(x):
    return x * x


def squares_cached(values):
    out = []
    for value in values:
        out.append((slow_square(value), os.getpid()))
    return out


@needs_two_cpus
def test_a_function_cache_is_treated_as_code_and_does_not_stop_division():
    """lru_cache's cache fills in each worker and is not compared: what it
    returns is what the function computes, cached or not."""
    slow_square.cache_clear()
    result = cluster(cores=4)(squares_cached)(list(range(8)))

    assert [r[0] for r in result] == [v * v for v in range(8)]
    assert os.getpid() not in {r[1] for r in result}, "it was divided"


# --------------------------------------------------------------------------
# A third adversarial review: state the loop reaches other than by name
# --------------------------------------------------------------------------


class CountsOnItsClass:
    n = 0

    def bump(self, x):
        type(self).n += 1
        return x * 100 + type(self).n


ON_ITS_CLASS = CountsOnItsClass()


def bumps_a_class_attribute(xs):
    out = []
    for x in xs:
        out.append(ON_ITS_CLASS.bump(x))
    return out


class CountsStatically:
    n = 0

    @staticmethod
    def bump():
        CountsStatically.n += 1
        return CountsStatically.n


def bumps_through_a_staticmethod(xs):
    out = []
    for x in xs:
        out.append(CountsStatically.bump() * 100 + x)
    return out


class RegistersHere:
    items: list = []

    @classmethod
    def register(cls, x):
        cls.items.append(x)
        return len(cls.items)


def registers_through_a_classmethod(xs):
    out = []
    for x in xs:
        out.append(RegistersHere.register(x))
    return out


def registers_in_another_module(xs):
    out = []
    for x in xs:
        out.append(_reachable_state_model.Registry.register(x))
    return out


def _counting_closure():
    count = 0

    def counted(x):
        nonlocal count
        count += 1
        return x * 100 + count

    return counted


COUNTED = _counting_closure()


def counts_in_a_closure(xs):
    out = []
    for x in xs:
        out.append(COUNTED(x))
    return out


# The same, compiled from a string: no source to read the nonlocal from,
# so only the run-time digest of its closure can see the change.
exec(
    "def _unseen_counting_closure():\n"
    "    count = 0\n"
    "    def counted(x):\n"
    "        nonlocal count\n"
    "        count += 1\n"
    "        return x * 100 + count\n"
    "    return counted\n"
)
UNSEEN_COUNTED = _unseen_counting_closure()  # noqa: F821 -- defined by the exec


def counts_in_an_unseen_closure(xs):
    out = []
    for x in xs:
        out.append(UNSEEN_COUNTED(x))
    return out


def remembers_in_a_default(x, seen=[]):  # noqa: B006 -- the case under test
    seen.append(x)
    return len(seen)


def fills_a_default(xs):
    out = []
    for x in xs:
        out.append(remembers_in_a_default(x))
    return out


def remembers_in_a_keyword_default(x, *, seen={}):  # noqa: B006
    seen[x] = len(seen)
    return len(seen)


def fills_a_keyword_default(xs):
    out = []
    for x in xs:
        out.append(remembers_in_a_keyword_default(x))
    return out


def counts_in_a_module_it_imports(x):
    import _reachable_state_model as model

    model.counter += 1
    return model.counter


def imports_then_counts(xs):
    out = []
    for x in xs:
        out.append(counts_in_a_module_it_imports(x))
    return out


def counts_in_a_module_it_loads(x):
    import importlib

    model = importlib.import_module("_reachable_state_model")
    model.counter += 1
    return model.counter


def loads_then_counts(xs):
    out = []
    for x in xs:
        out.append(counts_in_a_module_it_loads(x))
    return out


def _reset_reachable_state():
    CountsOnItsClass.n = 0
    CountsStatically.n = 0
    RegistersHere.items.clear()
    _reachable_state_model.reset()
    COUNTED.__closure__[0].cell_contents = 0
    UNSEEN_COUNTED.__closure__[0].cell_contents = 0
    remembers_in_a_default.__defaults__[0].clear()
    remembers_in_a_keyword_default.__kwdefaults__["seen"].clear()


@needs_two_cpus
@pytest.mark.parametrize(
    "func, changed",
    [
        (bumps_a_class_attribute, "the class attribute n of CountsOnItsClass"),
        (bumps_through_a_staticmethod, "the class attribute n of CountsStatically"),
        (registers_through_a_classmethod, "the class attribute items of RegistersHere"),
        (registers_in_another_module, "the class attribute items of Registry"),
        (counts_in_an_unseen_closure, "the variable count of _unseen_counting_closure"),
        (fills_a_default, "the default values of remembers_in_a_default"),
        (
            fills_a_keyword_default,
            "the keyword defaults of remembers_in_a_keyword_default",
        ),
        (imports_then_counts, "the global counter of _reachable_state_model"),
        (loads_then_counts, "the global counter of _reachable_state_model"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_state_a_called_function_reaches_is_watched(func, changed, caplog):
    """Divided, each piece counted from its own copy: [1, 2, 1, 2, ...]. The
    state digest covers what the functions the body calls reach -- their
    classes, closures, defaults and the modules they import -- not only the
    globals they name."""
    _reset_reachable_state()
    expected = func(list(range(8)))
    assert len(set(expected)) == 8, expected
    _reset_reachable_state()

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(func)(list(range(8)))

    _reset_reachable_state()
    print(caplog.text)
    assert result == expected
    assert f"the loop changed {changed}" in caplog.text


def steps_with_the_module_s_setting(xs):
    out = []
    for x in xs:
        out.append((_reachable_state_model.step(x), os.getpid()))
    return out


@needs_two_cpus
def test_a_module_setting_changed_here_after_import_is_not_lost_in_the_pieces(
    caplog,
):
    """A persona's ``model.DT = 0.01`` before the call (``s4_state`` C): a
    worker imports the module from its file, where DT is 0.1, and every
    piece computed with that. The digest compared a piece only with itself,
    so nothing saw it. Then each piece compared the caller's digest with its
    own and the loop ran in order. Now (review C3) the caller's DT is sent
    with the pieces and put in the worker's module, its state checked there,
    before any iteration runs: the loop is divided and computes with 0.01."""
    xs = list(range(8))
    _reachable_state_model.DT = 0.01
    try:
        expected = [x * 0.01 for x in xs]
        with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
            result = cluster(cores=4)(steps_with_the_module_s_setting)(xs)
        dt_after = _reachable_state_model.DT
    finally:
        _reachable_state_model.DT = 0.1
    print(caplog.text, result)

    assert values_of(result) == expected
    assert os.getpid() not in pids_of(result), "it was not divided"
    assert "not split" not in caplog.text
    assert dt_after == 0.01


def records_each_step(xs, seen):
    for x in xs:
        seen.append(_reachable_state_model.step(x))
    return len(seen)


@needs_two_cpus
def test_a_piece_made_like_the_caller_contributes_its_appends_once(caplog):
    """A worker's module holds DT 0.1 where the caller's holds 0.01. This
    test used to require that such a piece's results be dropped and the
    loop run in order; since review C3 the caller's DT is put in the
    worker's module before any iteration runs, so the loop is divided.
    ``seen`` is the caller's list: it holds each piece's logged appends
    once, in order, every one computed with the caller's DT."""
    xs = list(range(8))
    seen = []
    _reachable_state_model.DT = 0.01
    try:
        expected_seen = []
        expected = records_each_step(xs, expected_seen)
        with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
            result = cluster(cores=4)(records_each_step)(xs, seen)
        dt_after = _reachable_state_model.DT
    finally:
        _reachable_state_model.DT = 0.1
    print(caplog.text, seen)

    assert "not split" not in caplog.text
    assert result == expected == 8
    assert seen == expected_seen == [x * 0.01 for x in xs]
    assert dt_after == 0.01


def bumps_the_last_of_many(x):
    """Through ``import_module``, which no static check follows."""
    import importlib

    model = importlib.import_module("_too_big_model")
    model.MANY[-1].n += 1
    return model.MANY[-1].n


def counts_past_the_limit(xs):
    out = []
    for x in xs:
        out.append(bumps_the_last_of_many(x))
    return out


@needs_two_cpus
def test_state_too_big_to_digest_is_not_divided(caplog):
    """Each piece counted from its own copy, [1, 2, 1, 2, ...], unseen: the
    change was to the object after the 100000th (``_too_big_model.MANY``),
    whose pickle leaves it out, and the digest wrote "..." for
    everything past the limit, the same before and after. Over the limit is now a refusal, before anything
    runs, never a partial digest."""
    _too_big_model.reset()
    expected = counts_past_the_limit(list(range(8)))
    _too_big_model.reset()

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(counts_past_the_limit)(list(range(8)))
    _too_big_model.reset()
    print(caplog.text)

    assert result == expected == list(range(1, 9))
    assert "the global MANY of _too_big_model" in caplog.text
    assert "more than 100000 objects" in caplog.text
    assert "the loop changed" not in caplog.text, "refused before running"


def test_a_closure_variable_a_helper_changes_is_named_as_one():
    """It was called "the module global count"."""
    explanation = explain(counts_in_a_closure)
    print(explanation)
    assert "COUNTED() changes the variable count of _counting_closure" in explanation
    assert "module global" not in explanation


JOBS = queue.Queue()
for _job in range(100):
    JOBS.put(_job)


def takes_a_job():
    return JOBS.get()


def takes_jobs(xs):
    out = []
    for x in xs:
        out.append(takes_a_job() * 100 + x)
    return out


@needs_two_cpus
def test_state_that_cannot_be_read_keeps_the_loop_in_order(caplog):
    """A queue cannot be pickled, so neither its state nor a change to it
    can be read: each worker took jobs 0, 1 from its own copy."""
    left = JOBS.qsize()
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(takes_jobs)(list(range(8)))

    print(caplog.text)
    first = 100 - left
    assert result == [(first + i) * 100 + i for i in range(8)]
    assert (
        f"the global JOBS of {__name__} (a Queue) cannot be read, so a change "
        "to it in a piece could not be seen" in caplog.text
    )


def accumulates_a_gradient(xs):
    torch = __import__("torch")
    w = torch.ones(1, requires_grad=True)
    out = []
    for x in xs:
        (w * x).sum().backward()
        out.append(float(w.grad))
    return out


def accumulates_into_an_argument(w, xs):
    out = []
    for x in xs:
        (w * x).sum().backward()
        out.append(float(w.grad))
    return out


@needs_two_cpus
@pytest.mark.parametrize("handed", [False, True], ids=["made-here", "argument"])
def test_a_gradient_backward_accumulates_is_a_change(handed, caplog):
    torch = pytest.importorskip("torch")
    expected = [float(sum(range(i + 1))) for i in range(8)]

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        if handed:
            result = cluster(cores=4)(accumulates_into_an_argument)(
                torch.ones(1, requires_grad=True), list(range(8))
            )
        else:
            result = cluster(cores=4)(accumulates_a_gradient)(list(range(8)))

    print(caplog.text)
    assert result == expected
    assert "the loop changed w" in caplog.text


def reads_through_a_tensor_of_its_array(n):
    import numpy as np

    torch = __import__("torch")
    out = np.zeros(n)
    t = torch.from_numpy(out)
    for i in range(n):
        out[i] = (float(t[i - 1]) + 1) if i else 1.0
    return out.tolist()


def reads_through_an_array_of_its_tensor(n):
    torch = __import__("torch")
    out = torch.zeros(n)
    v = out.numpy()
    for i in range(n):
        out[i] = (float(v[i - 1]) + 1) if i else 1.0
    return out.tolist()


def reads_through_a_view_of_its_tensor(n):
    torch = __import__("torch")
    out = torch.zeros(n)
    v = out.view(-1)
    for i in range(n):
        out[i] = (float(v[i - 1]) + 1) if i else 1.0
    return out.tolist()


@needs_two_cpus
@pytest.mark.parametrize(
    "func, reader",
    [
        (reads_through_a_tensor_of_its_array, "t"),
        (reads_through_an_array_of_its_tensor, "v"),
        (reads_through_a_view_of_its_tensor, "v"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_a_tensor_or_array_sharing_a_collectors_memory_is_not_read_only(
    func, reader, caplog
):
    """torch.from_numpy, .numpy() and .view share memory without reaching
    each other: each piece read zeros where the loop had written."""
    pytest.importorskip("torch")
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(func)(8)

    print(caplog.text)
    assert result == [float(i + 1) for i in range(8)]
    assert f"{reader} can reach an object out collects into" in caplog.text


SCRATCH = io.StringIO()


class Tally(dict):
    def bump(self):
        self.n = getattr(self, "n", 0) + 1
        return self.n


TALLY = Tally(a=1)


def peeks_and_bumps():
    return SCRATCH.tell() + TALLY.bump()


def tallies(xs):
    out = []
    for x in xs:
        out.append(peeks_and_bumps() + x * 100)
    return out


@needs_two_cpus
def test_a_value_left_alone_is_not_named_as_changed(caplog):
    """Reading a StringIO's state makes its empty __dict__, which its pickle
    then holds: the untouched SCRATCH was named as changed with TALLY."""
    TALLY.n = 0
    expected = tallies(list(range(8)))
    TALLY.n = 0

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(tallies)(list(range(8)))

    TALLY.n = 0
    print(caplog.text)
    assert result == expected
    assert "the loop changed the global TALLY" in caplog.text
    assert "SCRATCH" not in caplog.text


def _frame():
    import numpy as np

    pd = pytest.importorskip("pandas")
    return pd.DataFrame({"k": list("aabbccdd"), "v": range(8), "w": np.arange(8.0)})


def over_columns(df):
    out = {}
    for col in df.columns:
        out[col] = str(df[col].iloc[0])
    return out


def over_rows(df):
    out = []
    for _, row in df.iterrows():
        out.append(row["v"] * 2)
    return out


def over_files(d):
    out = []
    for p in pathlib.Path(d).glob("*.txt"):
        out.append(p.name)
    return sorted(out)


def over_a_bar(xs):
    tqdm = pytest.importorskip("tqdm").tqdm
    out = []
    for x in tqdm(xs, disable=True):
        out.append(x * x)
    return out


@needs_two_cpus
@pytest.mark.parametrize(
    "which, named",
    [
        # Path.glob() is a generator up to 3.12 and returns a map from 3.13.
        (
            "files",
            (
                "it runs over a map, which"
                if sys.version_info >= (3, 13)
                else "it runs over Path.glob(), a generator, which"
            ),
        ),
    ],
)
def test_what_a_loop_runs_over_is_named_by_its_type(which, named, caplog, tmp_path):
    """Each was reported as "it runs over a generator": the generator is
    what the object handed out, not what the code wrote. (An Index and
    DataFrame.iterrows() were cases here too, until they were listed as
    listable in library_calls.json; a tqdm bar was, until review C: an
    object a library iterates is listed when the body cannot reach it. The
    test below has them now.)"""
    for i in range(3):
        (tmp_path / f"f{i}.txt").write_text("x")
    func, args = {
        "columns": (over_columns, lambda: (_frame(),)),
        "rows": (over_rows, lambda: (_frame(),)),
        "files": (over_files, lambda: (str(tmp_path),)),
        "bar": (over_a_bar, lambda: (list(range(8)),)),
    }[which]
    expected = func(*args())

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(func)(*args())

    print(caplog.text)
    assert result == expected
    assert named in caplog.text
    assert "a generator, which" not in caplog.text.replace(named, "")


@needs_two_cpus
@pytest.mark.parametrize("func", [over_columns, over_rows, over_a_bar])
def test_a_loop_over_an_index_or_iterrows_is_divided(func, caplog):
    """``listable`` in library_calls.json: iterating an Index or
    ``df.iterrows()`` reads only the frame, so the items are listed first.
    A tqdm bar is a library's iteration the body cannot reach: listed too
    (review C)."""
    make = (lambda: list(range(8))) if func is over_a_bar else _frame
    expected = func(make())

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(func)(make())

    print(caplog.text)
    assert result == expected
    assert "runs over" not in caplog.text and "not split" not in caplog.text


def assigns_to_parts(dfs):
    pd = pytest.importorskip("pandas")
    parts = []
    for d in dfs:
        parts.append(d.assign(z=d["v"] * 2))
    return pd.concat(parts).to_dict()


@needs_two_cpus
def test_a_frame_that_shares_memory_under_copy_on_write_is_divided(caplog):
    """d.assign(...) shares d's arrays, which looked like a view of an
    array the loop was handed; under copy-on-write nothing can write
    through it. The loop fell back having changed nothing."""
    pd = pytest.importorskip("pandas")
    if int(pd.__version__.split(".")[0]) < 3:
        pytest.skip("copy-on-write is always on only from pandas 3")
    frame = _frame()
    dfs = [frame.iloc[i : i + 2].copy() for i in range(0, 8, 2)]
    expected = assigns_to_parts(dfs)

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(assigns_to_parts)(dfs)

    print(caplog.text)
    assert result == expected
    assert "not split" not in caplog.text


# --------------------------------------------------------------------------
# What the loop's calls do decides whether it is divided (plan step 4)
# --------------------------------------------------------------------------


def plots_each_value(values, seconds, path):
    """The probe: plt.plot in the body, savefig after the loop."""
    import matplotlib.pyplot as plt

    plt.figure()
    out = []
    for value in values:
        time.sleep(seconds)
        plt.plot([0, 1], [value, value])
        out.append((value, os.getpid()))
    lines = len(plt.gca().get_lines())
    plt.savefig(path)
    plt.close()
    return out, lines


@needs_two_cpus
def test_the_pyplot_probe_runs_in_order_and_draws_every_line(tmp_path, caplog):
    """Divided, each piece drew into its own process's current figure and
    the caller's figure held none of the eight lines: the saved plot was
    empty and no check said so. ``matplotlib.pyplot.plot`` is listed as
    changing state of the process no check reads, so the loop runs here."""
    pytest.importorskip("matplotlib")
    import matplotlib

    matplotlib.use("Agg")
    values = list(range(8))
    expected, expected_lines = plots_each_value(values, 0.0, tmp_path / "direct.png")
    assert expected_lines == 8

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result, lines = cluster(cores=4)(plots_each_value)(
            values, 0.05, tmp_path / "divided.png"
        )
    print(caplog.text)

    assert lines == 8
    assert values_of(result) == values_of(expected)
    assert pids_of(result) == {os.getpid()}
    assert "matplotlib.pyplot.plot() changes state of the process" in caplog.text


def formats_each_address(values, seconds):
    import email.utils

    out = []
    for value in values:
        time.sleep(seconds)
        out.append((email.utils.formataddr(("n", f"{value}@x")), os.getpid()))
    return out


@needs_two_cpus
def test_a_library_clustrix_does_not_list_runs_in_order_unless_trusted(caplog):
    values = list(range(8))
    expected = formats_each_address(values, 0.0)

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(formats_each_address)(values, 0.05)
    print(caplog.text)

    assert values_of(result) == values_of(expected)
    assert pids_of(result) == {os.getpid()}
    assert "email.utils.formataddr() is not in clustrix's table" in caplog.text
    assert "@cluster(trust=['email'])" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        trusted = cluster(cores=4, trust=["email"])(formats_each_address)
        result = trusted(values, 0.05)
    print(caplog.text)

    assert values_of(result) == values_of(expected)
    assert os.getpid() not in pids_of(result)
    assert "unrecognised" not in caplog.text


def writes_a_file_per_value(values, seconds, directory):
    # It used to append every value to one file, and the test accepted the
    # lines in any order: divided, the pieces appended in the order they
    # ran, which is not what a direct call writes. Appending now keeps a
    # loop in order (test_parallelize: a file opened for appending).
    out = []
    for value in values:
        time.sleep(seconds)
        with open(os.path.join(directory, f"{value}.txt"), "w") as handle:
            handle.write(f"{value}\n")
        out.append((value, os.getpid()))
    return out


def made_by_a_project_object(values, seconds):
    out = []
    for value in values:
        time.sleep(seconds)
        holder = _reachable_state_model.make_holder()
        out.append((holder.compute(value), os.getpid()))
    return out


@needs_two_cpus
@pytest.mark.parametrize("tier", ["safe", "effects", "unresolved"])
def test_a_loop_whose_calls_are_safe_have_effects_or_are_unresolved_is_divided(
    tier, tmp_path, caplog
):
    """Only stateful and unknown calls keep a loop from being divided. One
    that writes files or calls a method of a value it makes is divided as
    before (the overlap witness is what it gives up), and its effects
    happen once each."""
    values = list(range(8))
    if tier == "safe":
        func, extra = labelled, ()
    elif tier == "effects":
        func, extra = writes_a_file_per_value, (str(tmp_path),)
    else:
        func, extra = made_by_a_project_object, ()
    expected = func(values, 0.0, *extra)
    if tier == "effects":
        for written_file in tmp_path.iterdir():
            written_file.unlink()

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(func)(values, 0.05, *extra)
    print(caplog.text)

    assert values_of(result) == values_of(expected)
    assert os.getpid() not in pids_of(result)
    assert "not split" not in caplog.text
    if tier == "effects":
        written = {p.name: p.read_text() for p in tmp_path.iterdir()}
        assert written == {f"{v}.txt": f"{v}\n" for v in values}


@pytest.mark.parametrize(
    "trust, why",
    [
        ("email", "must be a list of package names"),
        (["email", 3], "is not a package name"),
        (["email utils"], "is not a package name"),
        (["email."], "is not a package name"),
        (None, "must be a list of package names"),
    ],
)
def test_trust_is_a_list_of_package_names(trust, why):
    with pytest.raises(ValueError, match=why):
        cluster(trust=trust)


def ends_in_the_last_directory(directories, seconds):
    out = []
    for directory in directories:
        time.sleep(seconds)
        os.chdir(directory)
        out.append((len(str(directory)), os.getpid()))
    return out, os.getcwd()


@needs_two_cpus
def test_a_loop_that_changes_the_working_directory_runs_in_order(tmp_path, caplog):
    """Divided, each worker changed its own working directory and the
    caller's stayed where it was: the function returned the directory it
    started in. ``os.chdir`` is listed as changing state of the process."""
    directories = [tmp_path / f"d{i}" for i in range(8)]
    for directory in directories:
        directory.mkdir()
    started = os.getcwd()
    try:
        expected = ends_in_the_last_directory(directories, 0.0)
        os.chdir(started)
        with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
            result = cluster(cores=4)(ends_in_the_last_directory)(directories, 0.05)
        print(caplog.text)
        ended = os.getcwd()
    finally:
        os.chdir(started)

    assert result[1] == expected[1] == ended == os.path.realpath(directories[-1])
    assert pids_of(result[0]) == {os.getpid()}
    assert "os.chdir() changes state of the process" in caplog.text


_INSTALLED_LIBRARY = '''
"""An installed library whose operator changes its own module state."""
ADDED = []


class Thing:
    def __add__(self, other):
        ADDED.append(other)
        return other
'''

_PROJECT_USING_IT = """
import time

import cxoplib

PROTOTYPES = [cxoplib.Thing()]


def prototype():
    return PROTOTYPES[0]


def adds(xs):
    out = []
    for x in xs:
        time.sleep(0.1)
        thing = prototype()
        out.append(thing + x)
    return out, len(cxoplib.ADDED)
"""

_RUN_BOTH = """
import json
import logging
import sys

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
from clustrix import cluster, configure

configure(cluster_type="local")
import cxproject

direct = cxproject.adds(list(range(8)))
import cxoplib

cxoplib.ADDED.clear()
divided = cluster(cores=4)(cxproject.adds)(list(range(8)))
print(json.dumps({"direct": direct, "divided": divided}))
"""


@needs_two_cpus
def test_an_operator_of_an_installed_library_reached_through_a_container(tmp_path):
    """``cxoplib`` is installed (a dist-info in the user site, which clustrix
    counts as installed); its ``Thing.__add__`` appends to a list in its own
    module, which no digest enters. The loop gets its Thing from a list a
    project helper reads, so the ``+`` is on a value of untold type.
    Divided, each worker appended to its own list and the caller's stayed
    empty: (…, 0) instead of (…, 8)."""
    userbase = tmp_path / "userbase"
    probe = subprocess.run(
        [sys.executable, "-c", "import site; print(site.getusersitepackages())"],
        env={**os.environ, "PYTHONUSERBASE": str(userbase)},
        capture_output=True,
        text=True,
        check=True,
    )
    site_packages = pathlib.Path(probe.stdout.strip())
    site_packages.mkdir(parents=True)
    (site_packages / "cxoplib.py").write_text(_INSTALLED_LIBRARY)
    info = site_packages / "cxoplib-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: cxoplib\nVersion: 1.0\n"
    )
    (info / "top_level.txt").write_text("cxoplib\n")
    project = tmp_path / "project"
    project.mkdir()
    (project / "cxproject.py").write_text(_PROJECT_USING_IT)
    (project / "run_both.py").write_text(_RUN_BOTH)
    repository = pathlib.Path(clustrix.__file__).resolve().parent.parent
    env = {
        **os.environ,
        "PYTHONUSERBASE": str(userbase),
        "PYTHONPATH": os.pathsep.join(
            [str(project), str(site_packages), str(repository)]
        ),
    }
    run = subprocess.run(
        [sys.executable, str(project / "run_both.py")],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    print(run.stderr)
    assert run.returncode == 0, run.stderr
    outcome = json.loads(run.stdout.strip().splitlines()[-1])
    print(outcome)
    assert outcome["direct"] == [list(range(8)), 8]
    assert outcome["divided"] == outcome["direct"]
    assert "cxoplib" in run.stderr and "not split" in run.stderr


def test_explain_says_which_call_keeps_the_loop_in_order():
    pytest.importorskip("matplotlib")
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot  # noqa: F401  (loaded, as a session that plots has it)

    text = explain(plots_each_value)
    print(text)
    assert "its calls: the loop runs in order" in text
    assert "matplotlib.pyplot.plot() changes state of the process" in text

    text = explain(formats_each_address)
    print(text)
    assert "email.utils.formataddr() is not in clustrix's table" in text
    trusted = explain(cluster(cores=4, trust=["email"])(formats_each_address))
    print(trusted)
    assert "its calls: nothing found that keeps the loop in order" in trusted


_LIBRARY_VALUES = []


def adds_to_what_a_list_holds(values):
    out = []
    for value in values:
        held = _LIBRARY_VALUES[0]
        out.append(held + value)
    return out


def test_explain_names_the_library_class_found_in_what_the_loop_reaches():
    """Whether a list holds a library object is a fact of the moment, not of
    the code: explain says which class, and where the loop reached it."""
    import email.message

    _LIBRARY_VALUES[:] = [email.message.Message()]
    try:
        text = explain(adds_to_what_a_list_holds)
    finally:
        _LIBRARY_VALUES.clear()
    print(text)
    assert (
        "__add__ on a value whose type cannot be told, which may be one "
        "email.message.Message() makes (email.message.Message was met at line "
    ) in text
    assert "its calls: nothing found" in explain(adds_to_what_a_list_holds)


# -- log records from a divided loop -----------------------------------------
#
# Measured: a module-level logger with a handler added in the caller got no
# record from a divided loop; each piece logged to its worker's logger,
# which has no such handler, and the records were lost without a word.


class _KeepsRecords(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


SHARED_LOGGER = logging.getLogger("clustrix_test_shared_logger")


def logs_through_a_module_logger(values, seconds):
    out = []
    for value in values:
        time.sleep(seconds)
        SHARED_LOGGER.warning("value %d", value)
        out.append((value, os.getpid()))
    return out


def logs_through_its_own_logger(values, seconds):
    log = logging.getLogger("clustrix_test_shared_logger")
    out = []
    for value in values:
        time.sleep(seconds)
        log.warning("value %d", value)
        out.append((value, os.getpid()))
    return out


@pytest.fixture
def kept_records():
    handler = _KeepsRecords()
    SHARED_LOGGER.addHandler(handler)
    try:
        yield handler.messages
    finally:
        SHARED_LOGGER.removeHandler(handler)


def test_a_loop_logging_through_a_module_logger_runs_in_order(kept_records, caplog):
    """Its records reach the caller's handlers only if it runs here."""
    values = list(range(8))
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(logs_through_a_module_logger)(values, 0.05)
    print(caplog.text)

    assert values_of(result) == values
    assert kept_records == [f"value {v}" for v in values]
    assert "hands a record to the handlers of the process it runs in" in caplog.text


def test_a_loop_logging_through_a_logger_bound_before_it_is_divided(caplog):
    """``log`` is the function's own variable: its calls are logged, and
    made here after the loop, in order, so the records reach the handlers."""
    values = list(range(8))
    written = io.StringIO()
    handler = logging.StreamHandler(written)
    SHARED_LOGGER.addHandler(handler)
    try:
        with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
            result = cluster(cores=4)(logs_through_its_own_logger)(values, 0.05)
    finally:
        SHARED_LOGGER.removeHandler(handler)
    print(caplog.text)

    assert values_of(result) == values
    assert os.getpid() not in pids_of(result)
    assert written.getvalue().splitlines() == [f"value {v}" for v in values]
    assert "not split" not in caplog.text


def test_a_loop_logging_to_a_handler_of_the_user_s_runs_in_order(kept_records, caplog):
    """Its ``emit`` is code of yours: made after the loop, what it changes
    (``handler.messages``) would not be there for the loop to read."""
    values = list(range(8))
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(logs_through_its_own_logger)(values, 0.05)
    print(caplog.text)

    assert values_of(result) == values
    assert pids_of(result) == {os.getpid()}
    assert kept_records == [f"value {v}" for v in values]
    assert "logs through a _KeepsRecords" in caplog.text


# --------------------------------------------------------------------------
# What the checks read of the user's objects runs none of their code, and
# what they must run (a pickle's __reduce__) cannot crash the call
# --------------------------------------------------------------------------


class MetaRefusingItsAttributes(type):
    def __getattribute__(cls, name):
        if name in ("__flags__", "__mro__", "__dict__", "__module__", "__qualname__"):
            raise RuntimeError(f"{name} is not to be read through the metaclass")
        return super().__getattribute__(name)


class Scaled(metaclass=MetaRefusingItsAttributes):
    def __init__(self, factor):
        self.factor = factor


def scales_each(values, scaled):
    out = []
    for v in values:
        out.append(v * scaled.factor)
    return out


@needs_two_cpus
def test_a_loop_reading_an_object_whose_metaclass_raises_gives_the_direct_answer(
    rounds,
):
    values = list(range(8))
    direct = scales_each(values, Scaled(3))

    assert cluster(cores=4)(scales_each)(values, Scaled(3)) == direct


class MetaRefusingEveryDunder(type):
    """Raises for ``__class__`` too: ``isinstance(cls, X)`` asks a class
    for its ``__class__`` when its metaclass is not ``X``, so the checks
    that walk what the loop reads meet the error themselves. Hostile only
    while ``refusing`` is set: any other test that scans ``gc.get_objects()``
    with ``isinstance`` would meet it too."""

    refusing = False

    def __getattribute__(cls, name):
        if (
            type.__getattribute__(MetaRefusingEveryDunder, "refusing")
            and name.startswith("__")
            and name.endswith("__")
        ):
            raise RuntimeError(f"{name} is not to be read through the metaclass")
        return super().__getattribute__(name)


class Offset(metaclass=MetaRefusingEveryDunder):
    amount = 5


def offsets_each(values):
    out = []
    for v in values:
        out.append(v + Offset.amount)
    return out


@needs_two_cpus
def test_a_loop_whose_checks_meet_an_error_runs_in_order_with_the_direct_answer(
    caplog,
):
    values = list(range(8))
    direct = offsets_each(values)

    MetaRefusingEveryDunder.refusing = True
    try:
        with caplog.at_level(logging.WARNING, logger="clustrix"):
            result = cluster(cores=4)(offsets_each)(values)
    finally:
        MetaRefusingEveryDunder.refusing = False
    print(caplog.text)

    assert result == direct
    assert "could not check what the loop reads (RuntimeError" in caplog.text


class RefusesItsClass:
    """``for v in obj`` asks only the type for ``__iter__``; ``isinstance``
    asks the object for ``__class__``, which this raises for."""

    def __init__(self, values):
        self.values = values

    def __getattribute__(self, name):
        if name == "__class__":
            raise RuntimeError("__class__ is not to be read")
        return super().__getattribute__(name)

    def __iter__(self):
        return iter(object.__getattribute__(self, "values"))


def doubles_each(values):
    out = []
    for v in values:
        out.append(v * 2)
    return out


@needs_two_cpus
def test_a_loop_over_an_object_refusing_its_class_gives_the_direct_answer():
    direct = doubles_each(RefusesItsClass(list(range(8))))

    assert cluster(cores=4)(doubles_each)(RefusesItsClass(list(range(8)))) == direct


def scales_each_by_its_factor(values, scaled):
    """``scales_each`` under its own name: clustrix remembers a fallback by
    the function's code, and the test above leaves one."""
    out = []
    for v in values:
        out.append(v * scaled.factor)
    return out


class RefusesToBePickled:
    reduced = 0

    def __init__(self, factor):
        self.factor = factor

    def __reduce__(self):
        type(self).reduced += 1
        raise RuntimeError("this object cannot be pickled")


@needs_two_cpus
def test_a_loop_reaching_an_object_whose_reduce_raises_gives_the_direct_answer(
    caplog,
):
    """The checks pickle what the loop reads to fingerprint it; a
    ``__reduce__`` that raises must make the loop run in order, with the
    direct answer, never the call raise."""
    values = list(range(8))
    direct = scales_each_by_its_factor(values, RefusesToBePickled(2))

    with caplog.at_level(logging.WARNING, logger="clustrix"):
        result = cluster(cores=4)(scales_each_by_its_factor)(
            values, RefusesToBePickled(2)
        )
    print(caplog.text)

    assert result == direct
    assert RefusesToBePickled.reduced > 0  # the checks did try


# --------------------------------------------------------------------------
# A loop over what a helper changes: run in order, it is the user's loop
# --------------------------------------------------------------------------

# Compiled from strings, as ``bump`` above: no source, so no static check sees
# the change, and the run-time checks and the in-order run behind them are
# what is tested. A direct call reads each item when it reaches it, after the
# helper changed the array; an in-order run over a list made beforehand would
# read them as they were.
exec(  # nosec B102
    "def bump_all(a):\n" "    a += 1\n" "def add_a_key(d):\n" "    d[len(d)] = 0\n"
)


def over_an_array(a):
    out = []
    for v in a:
        out.append(float(v))
        bump_all(a)  # noqa: F821 -- defined by the exec above
    return out


def over_its_flat_iterator(a):
    out = []
    for v in a.flat:
        out.append(float(v))
        bump_all(a)  # noqa: F821
    return out


def over_a_series_over_values(series, values):
    out = []
    for v in series:
        out.append(float(v))
        bump_all(values)  # noqa: F821
    return out


def over_a_view(a, view):
    out = []
    for v in view:
        out.append(float(v))
        bump_all(a)  # noqa: F821
    return out


def over_an_array_and_stops_at_three(a):
    out = []
    for v in a:
        out.append(float(v))
        bump_all(a)  # noqa: F821
        if v >= 3:
            raise ValueError(f"stopped at {v}")
    return out


def over_a_dict_that_grows(d):
    out = []
    for key in d:
        out.append(key)
        add_a_key(d)  # noqa: F821
    return out


def over_an_array_logging_its_level(a):
    out = []
    for v in a:
        out.append(float(v))
        SHARED_LOGGER.setLevel(logging.INFO)
        bump_all(a)  # noqa: F821
    return out


def _numpy_cases():
    np = pytest.importorskip("numpy")
    pandas = pytest.importorskip("pandas")

    def series_case():
        values = np.zeros(8)
        return (pandas.Series(values, copy=False), values), values

    def view_case():
        a = np.zeros(8)
        return (a, a[:]), a

    return {
        "array": (over_an_array, lambda: ((lambda a: ((a,), a))(np.zeros(8)))),
        "flat": (over_its_flat_iterator, lambda: ((lambda a: ((a,), a))(np.zeros(8)))),
        "series": (over_a_series_over_values, series_case),
        "view": (over_a_view, view_case),
        "logging": (
            over_an_array_logging_its_level,
            lambda: ((lambda a: ((a,), a))(np.zeros(8))),
        ),
    }


@needs_two_cpus
@pytest.mark.parametrize("kind", ["array", "flat", "series", "view", "logging"])
def test_a_loop_over_what_a_helper_changes_gives_the_direct_answer(kind, caplog):
    function, case = _numpy_cases()[kind]
    arguments, watched = case()
    direct = function(*arguments)
    state_after_direct = repr(watched)

    arguments, watched = case()
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(function)(*arguments)
    print(caplog.text)

    assert result == direct
    assert repr(watched) == state_after_direct


@needs_two_cpus
def test_a_loop_that_raises_after_a_piece_ran_raises_and_leaves_the_array_as_a_direct_call():
    """One piece stops at 3; the others ran. Nothing they did reaches the
    caller's array: it is left as a direct call leaves it, bumped four
    times, and the same error is raised."""
    np = pytest.importorskip("numpy")
    a = np.zeros(8)
    with pytest.raises(ValueError) as direct:
        over_an_array_and_stops_at_three(a)
    after_direct = repr(a)

    b = np.zeros(8)
    with pytest.raises(ValueError) as divided:
        cluster(cores=4)(over_an_array_and_stops_at_three)(b)

    assert str(divided.value) == str(direct.value)
    assert repr(b) == after_direct


@needs_two_cpus
def test_a_dict_that_grows_while_looped_over_raises_as_in_a_direct_call():
    with pytest.raises(RuntimeError) as direct:
        over_a_dict_that_grows({0: 0, 1: 0, 2: 0, 3: 0})

    with pytest.raises(RuntimeError) as divided:
        cluster(cores=4)(over_a_dict_that_grows)({0: 0, 1: 0, 2: 0, 3: 0})

    assert type(divided.value) is type(direct.value)
    assert str(divided.value) == str(direct.value)


def make_an_array_with_its_own_iteration(np, size):
    class Counted(np.ndarray):
        iterations = 0

        def __iter__(self):
            type(self).iterations += 1
            return np.ndarray.__iter__(self)

    return Counted, np.zeros(size).view(Counted)


@needs_two_cpus
def test_an_array_subclass_with_its_own_iteration_is_iterated_once_as_in_a_direct_call():
    np = pytest.importorskip("numpy")
    kind, a = make_an_array_with_its_own_iteration(np, 8)
    direct = over_an_array(a)
    direct_iterations = kind.iterations
    after_direct = repr(np.asarray(a))

    kind, b = make_an_array_with_its_own_iteration(np, 8)
    result = cluster(cores=4)(over_an_array)(b)

    assert result == direct
    assert repr(np.asarray(b)) == after_direct
    assert kind.iterations == direct_iterations


# -- a piece after the first raised: the loop runs in order -----------------
#
# A later piece starts from a copy of what the loop reads, without what the
# iterations before it changed. Its error may be one a direct call never
# meets: here ``bump_all`` (no source, so nothing sees what it does) moves
# ``holder`` on every iteration, and only a piece that did not run the
# earlier ones finds it still 0. The first piece starts where a direct call
# does, so its error is the direct call's; any later piece's error makes the
# loop run in order, and what that does is the answer.


def raises_on_a_holder_still_zero(xs, holder):
    out = []
    for i, v in enumerate(xs):
        if i > 0 and holder[0] == 0:
            raise ValueError(f"holder still 0 at {i}")
        out.append(v)
        bump_all(holder)  # noqa: F821
    return out


@needs_two_cpus
def test_a_later_piece_raising_where_a_direct_call_does_not_returns_the_direct_answer(
    caplog,
):
    np = pytest.importorskip("numpy")
    holder = np.zeros(1)
    direct = raises_on_a_holder_still_zero(list(range(8)), holder)
    after_direct = repr(holder)

    holder = np.zeros(1)
    with caplog.at_level(logging.WARNING, logger="clustrix"):
        result = cluster(cores=4)(raises_on_a_holder_still_zero)(list(range(8)), holder)
    print(caplog.text)

    assert result == direct == list(range(8))
    assert repr(holder) == after_direct
    assert "raised ValueError" in caplog.text
    assert "run again in order" in caplog.text


def prints_and_fails_at_six(values, rounds):
    out = []
    for value in values:
        spin(rounds)
        print(f"out {value}")
        print(f"err {value}", file=sys.stderr)
        if value == 6:
            raise LookupError(f"nothing is filed under {value}")
        out.append(value)
    return out


@needs_two_cpus
def test_a_later_pieces_error_is_raised_as_a_direct_call_raises_it(rounds, capsys):
    """Iteration 7 of 8 raises in a direct call too. What the pieces printed
    before it is not shown: the loop runs again in order, which prints it,
    once, and raises the error a direct call raises, with no note that it
    came from a divided loop."""
    values = list(range(8))
    with pytest.raises(LookupError) as direct:
        prints_and_fails_at_six(values, rounds // 4)
    printed_directly = capsys.readouterr()

    with pytest.raises(LookupError) as divided:
        cluster(cores=4)(prints_and_fails_at_six)(values, rounds // 4)
    printed = capsys.readouterr()

    assert str(divided.value) == str(direct.value)
    assert not any(
        "Raised in" in note for note in getattr(divided.value, "__notes__", [])
    )
    assert (
        printed.out == printed_directly.out == "".join(f"out {v}\n" for v in range(7))
    )
    assert printed.err == printed_directly.err


@needs_two_cpus
@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_the_first_pieces_error_is_raised_with_the_note_naming_its_iteration(
    rounds, capsys
):
    """The first piece runs the first iterations from the caller's own state,
    as a direct call does: its error is the direct call's, raised with the
    note, and what the pieces printed up to it is shown once."""
    values = [6] + list(range(7))
    with pytest.raises(LookupError):
        prints_and_fails_at_six(values, rounds // 4)
    printed_directly = capsys.readouterr()

    with pytest.raises(LookupError) as divided:
        cluster(cores=4)(prints_and_fails_at_six)(values, rounds // 4)
    printed = capsys.readouterr()

    notes = "\n".join(divided.value.__notes__)
    assert "Raised in iteration 1 of 8 (item 6)" in notes, notes
    assert printed.out == printed_directly.out == "out 6\n"
