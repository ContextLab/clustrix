"""Property tests: loop division on generated loops (#126).

``tests/unit/test_parallelize.py`` holds the loops someone thought of. These
are generated: a function with one top-level loop, built from pieces that
keep iterations independent (temporaries, branches, ``try``, helpers,
closures) and pieces that do not (a value carried to the next iteration,
``break``, ``return`` in the loop, a read of what is being collected, a write
to an argument, a value used after the loop), with every kind of collector
write ``plan`` knows (``append``, ``+=``, ``acc = acc + ...``, ``insert``,
``extend``, ``acc[k] = v``, ``add``) over lists, dicts, sets, numbers and
strings, iterating lists, ranges, iterators and generators.

The properties:

* ``plan`` and ``explain`` never raise, whatever the loop;
* when ``plan`` divides a loop, running it divided returns exactly what a
  direct call returns -- the same value, or the same exception -- and leaves
  the arguments exactly as a direct call does. That is checked with chunks
  run in this process on separately unpickled copies of the environment,
  and, for fewer examples, in real ``loop_workers`` subprocesses.

The source is registered with ``linecache`` under a unique name, which is
how ``inspect.getsourcelines`` finds the source of code from ``exec``.
"""

import copy
import itertools
import linecache

import cloudpickle
import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from clustrix import parallelize
from clustrix.loop_workers import WorkerPool, timed_call

_COUNTER = itertools.count()

#: Statements that keep iterations independent. ``t`` is the iteration's own
#: temporary; every body starts by assigning it.
INDEPENDENT = [
    "t = t + x",
    "t = t * 2 - k",
    "if t % 3 == 0:\n    t = -t",
    "t = k // x if x else t",
    "t = k // x",  # may raise ZeroDivisionError: both runs must raise it
    "u = [t, x]\nt = sum(u)",
    "t = abs(t) % 11",
    "f = lambda y: y + t\nt = f(1)",
    "try:\n    t = k // x\nexcept ZeroDivisionError:\n    t = -1",
    "s = {t, x}\nt = len(s) + t",
    "t = helper(t)",
]

#: Statements that make an iteration depend on another, or on the caller.
DEPENDENT = [
    "t = t + prev",  # with "prev = t" after the write, below
    "if t > 5:\n    break",
    "k = k + 1",
    "seen.append(x)\nt = t + len(seen)",
    "if xs:\n    xs[0] = t",
    "t = t + len(acc)",
    "if t == 4:\n    return 'early'",
    "last = t",  # used after the loop, below
]

WRITES = {
    "list": (
        "[]",
        [
            "acc.append(t)",
            "acc += [t]",
            "acc.extend([t, x])",
            "acc.insert(0, t)",
            "acc = acc + [t]",
            "acc.append((x, t))",
            "try:\n    acc.append(k // x)\nexcept ZeroDivisionError:\n    acc.append(None)",
        ],
    ),
    "dict": ("{}", ["acc[x] = t", "acc[t] = x", "acc.update({x: t})"]),
    "set": ("set()", ["acc.add(t)", "acc.add((x, t % 3))"]),
    "int": ("0", ["acc += t", "acc = acc + t", "acc -= t", "acc = t + acc"]),
    "float": ("0.0", ["acc += t / 7", "acc = acc + t * 0.1"]),
    "str": ("''", ["acc += str(t)", "acc = acc + str(t) + ','"]),
}

ITERABLES = [
    "xs",
    "range(len(xs))",
    "list(xs)",
    "iter(xs)",
    "reversed(xs)",
    "(v * 2 for v in xs)",
    "sorted(xs)",
]

ENDINGS = ["return acc", "return acc, k", "n = len(xs)\nreturn acc, n"]


def _indent(text: str, by: int) -> str:
    return "\n".join(" " * by + line for line in text.split("\n"))


@st.composite
def loops(draw):
    """Source of one function ``f(xs, k)`` with one top-level loop."""
    kind = draw(st.sampled_from(sorted(WRITES)))
    init, writes = WRITES[kind]
    middle = draw(st.lists(st.sampled_from(INDEPENDENT + DEPENDENT), max_size=3))
    write = draw(st.sampled_from(writes))
    body = ["t = x * k", *middle, write]
    if "t = t + prev" in middle:
        body.append("prev = t")
    ending = draw(st.sampled_from(ENDINGS))
    if "last = t" in middle:
        ending = "return acc, last"
    lines = [
        "def f(xs, k):",
        "    prev = 0",
        "    seen = []",
        f"    acc = {init}",
        f"    for x in {draw(st.sampled_from(ITERABLES))}:",
        *(_indent(statement, 8) for statement in body),
        _indent(ending, 4),
    ]
    return "\n".join(lines) + "\n"


def helper(value):
    """A module-level function the loop body may call."""
    return value * 3 + 1


def _compile(source: str):
    filename = f"<clustrix-property-loop-{next(_COUNTER)}>"
    linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)
    namespace = {"__name__": "clustrix_property_loops", "helper": helper}
    exec(compile(source, filename, "exec"), namespace)
    return namespace["f"]


def _outcome(call):
    """What a call did: ("value", result) or ("raised", type, message)."""
    try:
        return ("value", call())
    except Exception as error:  # noqa: BLE001 - any exception is an outcome
        return ("raised", type(error), str(error))


def in_process(body, env, chunks):
    """Each chunk on its own unpickled copy, as a backend ships it."""
    shipped = cloudpickle.dumps(env)
    return [body(cloudpickle.loads(shipped), chunk) for chunk in chunks]


arguments = st.tuples(st.lists(st.integers(-3, 6), max_size=12), st.integers(-3, 5))


def _check(source, xs, k, jobs, map_chunks):
    func = _compile(source)
    plan = parallelize.plan(func)
    assert isinstance(plan.explain(), str)
    assert isinstance(parallelize.explain(func), str)
    if not plan.parallelizable:
        event("refused")
        return
    event("divided")

    direct_args = copy.deepcopy(xs)
    expected = _outcome(lambda: func(direct_args, k))
    split_args = copy.deepcopy(xs)
    got = _outcome(
        lambda: parallelize.run(plan, func, (split_args, k), {}, map_chunks, jobs)
    )

    assert got == expected, f"\n{source}\nxs={xs!r} k={k!r} jobs={jobs}"
    assert split_args == direct_args, "the divided run changed the arguments"


@given(source=loops(), args=arguments, jobs=st.integers(1, 5))
def test_a_divided_loop_returns_what_a_direct_call_does(source, args, jobs):
    xs, k = args
    _check(source, xs, k, jobs, in_process)


@pytest.fixture(scope="module")
def pool():
    with WorkerPool(2, [{}]) as workers:
        yield workers


@settings(max_examples=25, suppress_health_check=[HealthCheck.too_slow])
@given(source=loops(), args=arguments, jobs=st.integers(2, 4))
def test_a_loop_divided_among_real_workers_returns_what_a_direct_call_does(
    source, args, jobs, pool
):
    """The local backend's own workers: separate processes, pickled chunks."""

    def map_chunks(body, env, chunks):
        timed = pool.map(timed_call, [(body, env, chunk) for chunk in chunks])
        return [result for _, result in timed]

    xs, k = args
    _check(source, xs, k, jobs, map_chunks)
