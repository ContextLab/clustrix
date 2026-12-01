"""A divided loop gives what a direct call gives, or raises what it raises.

Each case is a script run as ``__main__`` in a fresh interpreter, the way a
user runs one. A worker's ``__main__`` is not the script, and a worker
imports each project module afresh; a test that ran in pytest's own process
would see neither. Each case calls the function directly, then through
``@cluster(cores=3)``. It prints both outcomes, and for a caller-held
collector, what the collector holds afterwards.

The cases come from two independent reviews of 5b42079. Every one of them
gave a different answer through ``@cluster`` there.
"""

import json
import os
import subprocess
import sys
import textwrap

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_HEADER = '''
import json, logging, sys
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
from clustrix import cluster


def outcome(call, args, show):
    try:
        result = ["returned", repr(call(*args))]
    except BaseException as error:
        result = ["raised", type(error).__name__, str(error)]
    return result + ([show(args)] if show else [])


def compare(name, fn, make_args, show=None, before=None, calls=1):
    """Print the direct call's outcome and each @cluster call's."""
    if before:
        before()
    direct = outcome(fn, make_args(), show)
    divided = []
    wrapped = cluster(cores=3)(fn)
    for _ in range(calls):
        if before:
            before()
        divided.append(outcome(wrapped, make_args(), show))
    print(json.dumps({"case": name, "direct": direct, "divided": divided}),
          flush=True)


def divided_state(fn):
    import clustrix.decorator as D
    return {
        "measured": fn.__code__ in D._SECONDS_PER_ITERATION,
        "abandoned": fn.__code__ in D._ABANDONED,
    }


def report(name, fn, args, **extra):
    """``args``: the arguments, or a function making them afresh per call."""
    make = args if callable(args) else (lambda: args)
    direct = outcome(fn, make(), None)
    divided = outcome(cluster(cores=3)(fn), make(), None)
    # An extra given as a function is read after both calls.
    extra = {k: (v() if callable(v) else v) for k, v in extra.items()}
    print(json.dumps({"case": name, "direct": direct, "divided": [divided],
                      "state": divided_state(fn), **extra}), flush=True)
'''


def _run(tmp_path, script, modules=None, flags=()):
    """Run ``script`` as __main__ beside ``modules``, under the interpreter
    ``flags`` given (``-O``); return its cases."""
    for module, source in (modules or {}).items():
        (tmp_path / f"{module}.py").write_text(textwrap.dedent(source))
    (tmp_path / "case.py").write_text(_HEADER + textwrap.dedent(script))
    finished = subprocess.run(
        [sys.executable, *flags, "case.py"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), ROOT])},
        capture_output=True,
        text=True,
        timeout=600,
    )
    print(finished.stdout)
    print(finished.stderr[-6000:])
    assert finished.returncode == 0, finished.stderr[-3000:]
    cases = [
        json.loads(line)
        for line in finished.stdout.splitlines()
        if line.startswith('{"case"')
    ]
    assert cases, "the script printed no case"
    return cases


def _assert_agrees(cases):
    wrong = [
        (case["case"], case["direct"], outcome)
        for case in cases
        for outcome in case["divided"]
        if outcome != case["direct"]
    ]
    assert not wrong, "\n".join(
        f"{name}: direct {direct!r}, divided {divided!r}"
        for name, direct, divided in wrong
    )


def test_a_first_piece_that_drew_from_its_own_generator_does_not_raise_for_the_call(
    tmp_path,
):
    """The callable argument draws from ``random``, which the caller seeded.
    A worker's generator is not the caller's, so the first piece meets an
    error the direct call never meets. Its success would be refused by the
    generator check, so its error must not be trusted either."""
    cases = _run(
        tmp_path,
        """
        import random

        FIRST = random.Random(5).random()


        def draws(items, fn):
            out = []
            for x in items:
                v = fn()
                if x == 0 and v != FIRST:
                    raise ValueError("draw %r at %d" % (v, x))
                out.append(round(v, 6))
            return out


        if __name__ == "__main__":
            compare(
                "random through a lambda",
                draws,
                lambda: (list(range(9)), lambda: random.random()),
                before=lambda: random.seed(5),
                calls=3,
            )
        """,
    )
    assert cases[0]["direct"][0] == "returned"
    _assert_agrees(cases)


def test_a_first_piece_without_the_callers_module_state_does_not_raise_for_the_call(
    tmp_path,
):
    """A project module's ``CONFIG`` is set by the caller after import. A
    worker imports the module afresh and finds it empty, so the first piece
    raises KeyError. The ``unlike`` check refuses the same piece's success,
    so its error is not the direct call's either."""
    cases = _run(
        tmp_path,
        """
        import cfgmod


        def configured(n):
            out = []
            for i in range(n):
                out.append(cfgmod.scaled(i))
            return out


        if __name__ == "__main__":
            cfgmod.setup(3)
            compare("module set after import", configured, lambda: (9,))
        """,
        modules={"cfgmod": """
            CONFIG = {}


            def setup(scale):
                CONFIG["scale"] = scale


            def scaled(x):
                return x * CONFIG["scale"]
            """},
    )
    assert cases[0]["direct"] == ["returned", repr([3 * i for i in range(9)])]
    _assert_agrees(cases)


_READ_BACK = """
HOLDER = {}


def attach(x):
    HOLDER["out"] = x


def seen():
    return HOLDER["out"]


class Box:
    @property
    def seen(self):
        return HOLDER["out"]

    def count(self):
        return len(HOLDER["out"])


class Meta(type):
    @property
    def seen(cls):
        return HOLDER["out"]


class Klass(metaclass=Meta):
    pass


def through_a_function(n):
    out = []
    attach(out)
    for i in range(n):
        out.append(len(seen()))
    return out


def through_a_property(n, box):
    out = []
    attach(out)
    for i in range(n):
        out.append(len(box.seen))
    return out


def through_a_method(n, box):
    out = []
    attach(out)
    for i in range(n):
        out.append(box.count())
    return out


def through_a_metaclass_property(n, klass):
    out = []
    attach(out)
    for i in range(n):
        out.append(len(klass.seen))
    return out
"""


@pytest.mark.parametrize("where", ["__main__", "a project module"])
def test_a_collector_the_loop_reads_back_through_code_is_seen(tmp_path, where):
    """The loop collects into ``out``, which a module global also holds, and
    reads it back through a function, a property, a method or a metaclass
    property. A piece does not perform its writes, so its reads would be
    stale: the loop must run in order. In ``__main__`` this came back
    ``[0]*9`` with no warning."""
    calls = """
            compare("function", m.through_a_function, lambda: (9,))
            compare("property", m.through_a_property, lambda: (9, m.Box()))
            compare("method", m.through_a_method, lambda: (9, m.Box()))
            compare(
                "metaclass property",
                m.through_a_metaclass_property,
                lambda: (9, m.Klass),
            )
    """
    if where == "__main__":
        script = (
            _READ_BACK
            + "\nif __name__ == '__main__':\n    import __main__ as m\n"
            + textwrap.indent(textwrap.dedent(calls), "    ")
        )
        cases = _run(tmp_path, script)
    else:
        script = (
            "import holdermod as m\n\nif __name__ == '__main__':\n"
            + textwrap.indent(textwrap.dedent(calls), "    ")
        )
        cases = _run(tmp_path, script, modules={"holdermod": _READ_BACK})
    assert len(cases) == 4
    for case in cases:
        assert case["direct"] == ["returned", repr(list(range(9)))], case
    _assert_agrees(cases)


def test_a_value_pickled_by_name_from_main_does_not_fail_the_call(tmp_path):
    """An ``lru_cache`` function, and an object whose ``__reduce__`` returns
    a global's name, pickle as a reference to ``__main__``. A worker's
    ``__main__`` is not the script, so the worker cannot load the task.
    The direct call works, so the call must too."""
    cases = _run(
        tmp_path,
        """
        import functools


        @functools.lru_cache(maxsize=None)
        def square(i):
            return i * i


        class ByName:
            step = 2

            def __reduce__(self):
                return "BY_NAME"


        BY_NAME = ByName()


        def cached(n):
            out = []
            for i in range(n):
                out.append(square(i))
            return out


        def by_name(n):
            out = []
            for i in range(n):
                out.append(i * BY_NAME.step)
            return out


        if __name__ == "__main__":
            compare("lru_cache", cached, lambda: (9,))
            compare("__reduce__ by name", by_name, lambda: (9,))
        """,
    )
    assert cases[0]["direct"] == ["returned", repr([i * i for i in range(9)])]
    assert cases[1]["direct"] == ["returned", repr([2 * i for i in range(9)])]
    _assert_agrees(cases)


def test_an_iteration_that_raises_a_base_exception_leaves_what_a_direct_call_leaves(
    tmp_path,
):
    """A BaseException that is not an Exception, raised by the user's own
    code in an iteration, is the loop's error like any other. A direct call
    leaves the caller's collector holding the iterations before it; the
    divided call left it empty."""
    cases = _run(
        tmp_path,
        """
        class Stop(BaseException):
            pass


        def stops(items, acc):
            for x in items:
                if x == 5:
                    raise Stop("at 5")
                acc.append(x * 10)
            return acc


        def stops_at_a_piece_s_first_item(items, acc):
            # Item 3 begins the second of three pieces, so the first piece's
            # overlap witness runs it too, and must keep what it raises.
            for x in items:
                if x == 3:
                    raise Stop("at 3")
                acc.append(x * 10)
            return acc


        def interrupts(items, acc):
            for x in items:
                if x == 5:
                    raise KeyboardInterrupt("at 5")
                acc.append(x * 10)
            return acc


        def exits(items, acc):
            for x in items:
                if x == 5:
                    raise GeneratorExit("at 5")
                acc[x] = x * 10
            return acc


        if __name__ == "__main__":
            show = lambda args: repr(args[1])
            compare("Stop", stops, lambda: (list(range(9)), []), show)
            compare(
                "Stop at a piece's first item",
                stops_at_a_piece_s_first_item,
                lambda: (list(range(9)), []),
                show,
            )
            compare(
                "KeyboardInterrupt", interrupts, lambda: (list(range(9)), []), show
            )
            compare("GeneratorExit", exits, lambda: (list(range(9)), {}), show)
        """,
    )
    assert cases[0]["direct"] == ["raised", "Stop", "at 5", "[0, 10, 20, 30, 40]"]
    _assert_agrees(cases)


def test_a_proxy_whose_iteration_runs_python_code_is_iterated_once(tmp_path):
    """A ``mappingproxy`` is written in C, but iterating it runs the wrapped
    mapping's ``__iter__``. Here that hands each key out once, like a queue.
    Run in order, the loop must not iterate it a second time. The first
    function is refused (it reads the decimal context), so it runs in
    order. The second is divided once, then measured as too short and run
    in this process."""
    cases = _run(
        tmp_path,
        """
        import decimal
        import types
        from collections.abc import Mapping

        CALLS = {"n": 0}


        class Drain(Mapping):
            def __init__(self, keys):
                self.keys_ = list(keys)

            def __getitem__(self, k):
                return k

            def __len__(self):
                return len(self.keys_)

            def __iter__(self):
                CALLS["n"] += 1
                while self.keys_:
                    yield self.keys_.pop(0)


        def refused(src):
            out = []
            for x in src:
                out.append(x * 2 + decimal.getcontext().prec)
            return out


        def divided(src):
            out = []
            for x in src:
                out.append(x * 2)
            return out


        def proxy():
            CALLS["n"] = 0
            return (types.MappingProxyType(Drain(range(6))),)


        if __name__ == "__main__":
            show = lambda args: CALLS["n"]
            compare("refused", refused, proxy, show)
            compare("divided", divided, proxy, show, calls=2)
        """,
    )
    assert cases[0]["direct"] == ["returned", repr([2 * x + 28 for x in range(6)]), 1]
    _assert_agrees(cases)


def test_a_proxy_over_a_generator_is_not_listed_ahead_of_the_loop(tmp_path):
    """A mappingproxy hands iteration to the wrapped mapping's generator. One
    that raises after three keys must raise after three iterations, leaving
    the caller's collector as a direct call does, not before the first. One
    whose iteration reads what the loop changes must read it as it goes."""
    cases = _run(
        tmp_path,
        """
        import types
        from collections.abc import Mapping


        class Half(Mapping):
            def __getitem__(self, k):
                return k

            def __len__(self):
                return 6

            def __iter__(self):
                for k in range(6):
                    if k == 3:
                        raise RuntimeError("source ran out")
                    yield k


        class Reads(Mapping):
            def __init__(self, state):
                self.state = state

            def __getitem__(self, k):
                return k

            def __len__(self):
                return 6

            def __iter__(self):
                for k in range(6):
                    yield k + self.state["bump"]


        def collects(src, acc):
            for x in src:
                acc.append(x * 2)
            return acc


        def bumps(src, state):
            out = []
            for x in src:
                state["bump"] = 100
                out.append(x)
            return out


        def reads():
            return (types.MappingProxyType(Reads(STATE)), STATE)


        STATE = {}

        if __name__ == "__main__":
            compare(
                "raises half way",
                collects,
                lambda: (types.MappingProxyType(Half()), []),
                show=lambda args: repr(args[1]),
            )
            compare(
                "reads what the loop changes",
                bumps,
                reads,
                before=lambda: STATE.update(bump=0),
                calls=2,
            )
        """,
    )
    assert cases[0]["direct"] == [
        "raised",
        "RuntimeError",
        "source ran out",
        "[0, 2, 4]",
    ]
    assert cases[1]["direct"] == ["returned", repr([0, 101, 102, 103, 104, 105])]
    _assert_agrees(cases)


def test_a_warning_the_caller_made_an_error_is_raised_where_a_direct_call_raises_it(
    tmp_path,
):
    """Under ``simplefilter("error")`` a direct call raises the warning in the
    iteration that warns, leaving what the iterations before it collected. A
    worker recorded it instead, and the caller raised it after every piece
    had run, with nothing collected."""
    cases = _run(
        tmp_path,
        """
        import warnings


        def warns(items, acc):
            for x in items:
                if x == 4:
                    warnings.warn("late", UserWarning)
                acc.append(x)
            return acc


        if __name__ == "__main__":
            warnings.simplefilter("error", UserWarning)
            compare(
                "warning as error",
                warns,
                lambda: (list(range(9)), []),
                show=lambda args: repr(args[1]),
            )
        """,
    )
    assert cases[0]["direct"] == ["raised", "UserWarning", "late", "[0, 1, 2, 3]"]
    _assert_agrees(cases)


def test_an_iteration_error_that_cannot_be_sent_back_is_not_replaced(tmp_path):
    """An exception holding a lock cannot be pickled, whole or in parts, so a
    worker can only describe it. The description must not be raised for the
    loop's own error: the loop runs in order and raises the real one."""
    cases = _run(
        tmp_path,
        """
        import threading


        class Held(Exception):
            def __init__(self, message):
                super().__init__(message)
                self.lock = threading.Lock()


        def holds(items, acc):
            for x in items:
                if x == 1:
                    raise Held("first piece")
                acc.append(x)
            return acc


        if __name__ == "__main__":
            compare(
                "unpicklable error",
                holds,
                lambda: (list(range(9)), []),
                show=lambda args: repr(args[1]),
            )
        """,
    )
    assert cases[0]["direct"] == ["raised", "Held", "first piece", "[0]"]
    _assert_agrees(cases)


def test_an_interrupt_signalled_to_a_worker_is_not_run_again(tmp_path):
    """SIGINT sent to a worker while it runs an iteration raises
    KeyboardInterrupt there, inside the loop. That is the signal's, not the
    loop's: the call raises it and runs nothing again in order (each
    iteration that ran wrote its own file once)."""
    cases = _run(
        tmp_path,
        """
        import os, signal, time

        HERE = os.getcwd()


        def slow(items):
            out = []
            for x in items:
                marker = os.path.join(HERE, "ran-%d-%d" % (x, os.getpid()))
                with open(marker, "w") as handle:
                    handle.write("x")
                if x == 4:
                    os.kill(os.getpid(), signal.SIGINT)
                    time.sleep(5)
                out.append(x)
            return out


        if __name__ == "__main__":
            from clustrix import cluster
            wrapped = cluster(cores=3)(slow)
            try:
                wrapped(list(range(9)))
                outcome = "returned"
            except KeyboardInterrupt:
                outcome = "KeyboardInterrupt"
            except BaseException as error:
                outcome = type(error).__name__
            ran = sorted(name for name in os.listdir(HERE) if name.startswith("ran-"))
            by_item = {}
            for name in ran:
                _, item, pid = name.split("-")
                by_item.setdefault(int(item), set()).add(int(pid))
            print(json.dumps({"case": "worker SIGINT", "direct": outcome,
                              "divided": [sorted(map(len, by_item.values())),
                                          os.getpid() in set().union(*by_item.values())]}),
                  flush=True)
        """,
    )
    case = cases[0]
    assert case["direct"] == "KeyboardInterrupt", case
    counts, ran_here = case["divided"]
    # No item ran twice, and none ran in this process: nothing ran in order.
    assert set(counts) == {1}, counts
    assert ran_here is False


def test_the_mark_of_an_error_whose_pickle_drops_its_attributes_still_arrives(
    tmp_path,
):
    """The mark that says which iteration raised, and whether the piece
    could be trusted, is kept beside the exception, not on it. An exception
    whose pickle is ``(cls, args)`` (``json.JSONDecodeError``), or that
    refuses ``setattr``, lost it on the way back, and was raised as it was:
    an error the first piece met only through a worker's own generator, or
    one only a later piece met, was raised where a direct call returns."""
    cases = _run(
        tmp_path,
        """
        import json, os, random, time

        FIRST = random.Random(5).random()
        MARKER = os.path.join(os.getcwd(), "first-iteration-ran")


        class Frozen(Exception):
            def __setattr__(self, name, value):
                raise AttributeError("frozen")


        class Reduced(Exception):
            def __reduce__(self):
                return (Reduced, self.args)


        def make(kind, text):
            if kind == "json":
                return json.JSONDecodeError(text, "doc", 0)
            return {"frozen": Frozen, "reduced": Reduced}[kind](text)


        def seeded(items, fn, kind):
            out = []
            for x in items:
                v = fn()
                if x == 0 and v != FIRST:
                    raise make(kind, "a draw the caller never made")
                out.append(round(v, 6))
            return out


        def later(items, kind):
            out = []
            for x in items:
                if x == 0:
                    time.sleep(1.0)
                    open(MARKER, "w").close()
                elif not os.path.exists(MARKER):
                    raise make(kind, "no marker at %d" % x)
                out.append(x)
            return out


        def fresh():
            random.seed(5)
            if os.path.exists(MARKER):
                os.remove(MARKER)


        if __name__ == "__main__":
            for kind in ("json", "reduced", "frozen"):
                compare(
                    "seeded " + kind,
                    seeded,
                    lambda: (list(range(9)), lambda: random.random(), kind),
                    before=fresh,
                )
                compare("later " + kind, later, lambda: (list(range(9)), kind),
                        before=fresh)
        """,
    )
    assert all(case["direct"][0] == "returned" for case in cases), cases
    _assert_agrees(cases)


def test_warning_filters_reach_a_worker_as_the_caller_has_them(tmp_path):
    """A filter by module matches the loop's own module (the split's code
    used to run under another name); a compiled, case-sensitive pattern
    keeps its case; and a filter whose category cannot be pickled, after the
    last error filter, does not stop a loop it cannot affect."""
    cases = _run(
        tmp_path,
        """
        import re, threading, warnings


        def warns(n):
            out = []
            for i in range(n):
                if i == 4:
                    warnings.warn("careful %d" % i)
                out.append(i)
            return out


        class Odd(UserWarning):
            lock = threading.Lock()


        def under(setup):
            def run_with(fn):
                def call(*args):
                    with warnings.catch_warnings():
                        warnings.resetwarnings()
                        setup()
                        return fn(*args)
                return call
            return run_with


        def compare_under(name, setup):
            wrap = under(setup)
            direct = outcome(wrap(warns), (9,), None)
            divided = [outcome(wrap(cluster(cores=3)(warns)), (9,), None)]
            print(json.dumps({"case": name, "direct": direct, "divided": divided}),
                  flush=True)


        def case_sensitive():
            warnings.filters.insert(0, ("error", re.compile("CAREFUL"), Warning, None, 0))
            warnings._filters_mutated() if hasattr(warnings, "_filters_mutated") else None


        if __name__ == "__main__":
            compare_under(
                "module __main__",
                lambda: warnings.filterwarnings("error", module="__main__"),
            )
            compare_under(
                "-W error::UserWarning:__main__",
                lambda: warnings._setoption("error::UserWarning:__main__"),
            )
            compare_under("case-sensitive pattern", case_sensitive)
            compare_under(
                "unpicklable category ignored",
                lambda: warnings.simplefilter("ignore", Odd),
            )
        """,
    )
    assert [case["direct"][0] for case in cases] == [
        "raised",
        "raised",
        "returned",
        "returned",
    ]
    _assert_agrees(cases)


def test_a_collector_reached_through_a_bound_method_a_partial_or_a_dispatcher(
    tmp_path,
):
    """``HOLDER.get`` bound to a global, a ``functools.partial`` over a
    helper, and a ``functools.singledispatch`` helper each read the
    collector back. The search went past the dict behind a bound builtin
    without counting it, and did not enter a library's wrapper."""
    cases = _run(
        tmp_path,
        """
        import functools

        HOLDER = {}
        BOUND = HOLDER.get


        def peek(key):
            return HOLDER[key]


        PARTIAL = functools.partial(peek, "out")


        @functools.singledispatch
        def dispatched(x):
            return HOLDER["out"]


        def via_bound(n):
            out = []
            HOLDER["out"] = out
            for i in range(n):
                out.append(len(BOUND("out")))
            return out


        def via_partial(n):
            out = []
            HOLDER["out"] = out
            for i in range(n):
                out.append(len(PARTIAL()))
            return out


        def via_dispatch(n):
            out = []
            HOLDER["out"] = out
            for i in range(n):
                out.append(len(dispatched(i)))
            return out


        if __name__ == "__main__":
            for fn in (via_bound, via_partial, via_dispatch):
                compare(fn.__name__, fn, lambda: (9,))
        """,
    )
    for case in cases:
        assert case["direct"] == ["returned", repr(list(range(9)))], case
    _assert_agrees(cases)


# -- review C and D of 3d15549, by class ---------------------------------------
#
# Each class below is a way a worker could still differ from the caller; the
# cases are the reviews' probes (probesC, probesD) and the plan review's
# counterexamples. ``divided_state`` (in the header) reports whether the call was divided
# (its loop measured) and whether it was abandoned after the pieces ran.


def test_an_object_a_module_global_holds_keeps_its_identity_in_a_piece(tmp_path):
    """C1: ``x is hm.MISSING`` with ``hm.MISSING = object()``, an instance
    sentinel, a list used as a marker, a class attribute sentinel and
    ``dataclasses.MISSING``: a piece got a copy of the object, so ``is``
    was false there."""
    cases = _run(
        tmp_path,
        """
        import dataclasses
        import hm


        def is_missing(items):
            out = []
            for x in items:
                out.append("missing" if x is hm.MISSING else x)
            return out


        def through_a_helper(items):
            out = []
            for x in items:
                out.append(hm.is_missing(x))
            return out


        def raises_on_it(items):
            out = []
            for x in items:
                if x is hm.MISSING2:
                    raise KeyError("missing value")
                out.append(x)
            return out


        def list_marker(items):
            out = []
            for x in items:
                out.append("marker" if x is hm._marker else x)
            return out


        def class_sentinel(items):
            out = []
            for x in items:
                out.append("end" if x is hm.Tok.END else x)
            return out


        def stdlib_sentinel(items):
            out = []
            for x in items:
                out.append("missing" if x is dataclasses.MISSING else x)
            return out


        if __name__ == "__main__":
            compare("is hm.MISSING", is_missing,
                    lambda: ([1, hm.MISSING, 3, hm.MISSING, 5, 6, hm.MISSING, 8, 9],))
            compare("through a helper", through_a_helper,
                    lambda: ([1, hm.MISSING2, 3, 4, 5, 6, hm.MISSING2, 8, 9],))
            compare("raises on it", raises_on_it,
                    lambda: ([1, 2, 3, 4, 5, 6, hm.MISSING2, 8, 9],))
            compare("list marker", list_marker,
                    lambda: ([1, hm._marker, 3, 4, 5, 6, hm._marker, 8, 9],))
            compare("class sentinel", class_sentinel,
                    lambda: ([1, 2, hm.Tok.END, 4, 5, 6, 7, hm.Tok.END, 9],))
            compare("dataclasses.MISSING", stdlib_sentinel,
                    lambda: ([1, dataclasses.MISSING, 3, 4, 5, 6, 7, 8, 9],))
        """,
        modules={"hm": """
            MISSING = object()


            class _Sentinel:
                def __repr__(self):
                    return "MISSING2"


            MISSING2 = _Sentinel()
            _marker = []


            class Tok:
                END = object()


            def is_missing(x):
                return x is MISSING2
            """},
    )
    _assert_agrees(cases)


def test_an_object_shared_by_items_arguments_and_globals_stays_one_object(tmp_path):
    """E1 (review E of fac6b45; a regression since 3d15549): once any
    project module is loaded, a piece's values (the arguments and globals
    the loop reads) and its items were pickled apart, each with its own
    memo, so an object both held arrived as two copies: ``n is root`` for
    ``f(ns, ns[0])``, a dict keyed by an item, ``x in [a]``, ``x is SENT``
    for a ``__main__`` global, ``x is Box.END`` and function-keyed dispatch
    all gave another answer than a direct call."""
    cases = _run(
        tmp_path,
        """
        import ast
        import time
        import hm

        SENT = object()


        class Box:
            END = object()


        def helper(v):
            return v


        def other(v):
            return -v


        HANDLERS = {helper: "h", other: "o"}


        class P:
            pass


        def is_root(ns, root):
            out = []
            for n in ns:
                time.sleep(0.01)
                out.append((n is root, hm.pid()))
            return out


        def is_arg(xs, ref):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((x is ref, hm.pid()))
            return out


        def in_list(xs, lst):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((x in lst, hm.pid()))
            return out


        def indexed(xs, table):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((table.get(x, "missing"), hm.pid()))
            return out


        def is_sent(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((x is SENT, hm.pid()))
            return out


        def is_end(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((x is Box.END, hm.pid()))
            return out


        def dispatch(fs):
            out = []
            for f in fs:
                time.sleep(0.01)
                out.append((HANDLERS.get(f, "missing"), hm.pid()))
            return out


        def compare(name, fn, make_args, **options):
            # Each iteration reports its process (``hm.pid()``): the call
            # must have run in pieces, and agree with a direct call apart
            # from that.
            import os
            direct = outcome(fn, make_args(), None)
            divided = outcome(cluster(cores=3, **options)(fn), make_args(), None)
            pieces = None
            if divided[0] == "returned":
                rows = ast.literal_eval(divided[1])
                pieces = len({pid for _, pid in rows} - {os.getpid()})
                divided = ["returned", repr([value for value, _ in rows])]
            if direct[0] == "returned":
                values = ast.literal_eval(direct[1])
                direct = ["returned", repr([value for value, _ in values])]
            print(json.dumps({"case": name, "direct": direct, "divided": [divided],
                              "pieces": pieces}), flush=True)


        if __name__ == "__main__":
            a, b = P(), P()
            ns = [P() for _ in range(6)]
            compare("n is root", is_root, lambda: (ns, ns[0]))
            compare("x is an argument", is_arg, lambda: ([a, b, a, b, a, b], a))
            compare("x in [a]", in_list, lambda: ([a, b, a, b, a, b], [a]))
            compare("dict keyed by items", indexed,
                    lambda: ([a, b, a, b, a, b], {a: 1, b: 2}))
            compare("x is a __main__ global", is_sent,
                    lambda: ([SENT, 1, SENT, 2, 3, SENT],))
            compare("x is Box.END", is_end,
                    lambda: ([Box.END, 1, Box.END, 2, 3, 4],))
            compare("function-keyed dispatch", dispatch,
                    lambda: ([helper, other, helper, other, helper, other],))
        """,
        modules={"hm": """
            import os

            SCALE = 1


            def pid():
                return os.getpid() * SCALE
            """},
    )
    _assert_agrees(cases)
    undivided = [case["case"] for case in cases if not case["pieces"]]
    assert not undivided, f"ran in order, not in pieces: {undivided}"


def test_an_object_a_module_global_shares_with_items_or_globals_keeps_it_one_job(
    tmp_path,
):
    """E1(b) (plan review of review E): each module global a piece is sent
    is a pickle of its own, so an object with no name of its own that a
    global holds and an item (or another global) also holds arrived as two:
    ``x in m.REG`` over ``list(m.REG)`` and ``m.HOLD["k"] is m.REG[0]`` were
    false in every piece, with no warning. Found before any piece runs: the
    loop runs in order and says why. Values (strings, numbers, tuples of
    them) shared that way do not count: those loops are still divided."""
    cases = _run(
        tmp_path,
        """
        import ast, logging, time
        import modr

        logging.getLogger("clustrix").setLevel(logging.INFO)


        def in_reg(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((x in modr.REG, modr.pid()))
            return out


        def held(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((modr.HOLD["k"] is modr.REG[0], modr.pid()))
            return out


        def named(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((x in modr.NAMES, modr.pid()))
            return out


        def compare(name, fn, make_args, **options):
            import os
            direct = outcome(fn, make_args(), None)
            divided = outcome(cluster(cores=3, **options)(fn), make_args(), None)
            rows = ast.literal_eval(divided[1])
            pieces = len({pid for _, pid in rows} - {os.getpid()})
            divided = ["returned", repr([value for value, _ in rows])]
            values = ast.literal_eval(direct[1])
            direct = ["returned", repr([value for value, _ in values])]
            print(json.dumps({"case": name, "direct": direct, "divided": [divided],
                              "pieces": pieces}), flush=True)


        if __name__ == "__main__":
            compare("x in m.REG", in_reg, lambda: (list(modr.REG) + [1, 2],))
            compare("m.HOLD is m.REG[0]", held, lambda: (list(range(6)),))
            compare("strings shared", named, lambda: (list(modr.NAMES) + ["z"],))
        """,
        modules={"modr": """
            import os


            class P:
                pass


            REG = [P() for _ in range(4)]
            HOLD = {"k": REG[0]}
            NAMES = ["alpha", "beta", "gamma", "delta", "eps"]


            def pid():
                return os.getpid()
            """},
    )
    _assert_agrees(cases)
    pieces = {case["case"]: case["pieces"] for case in cases}
    assert pieces["x in m.REG"] == 0 and pieces["m.HOLD is m.REG[0]"] == 0, pieces
    assert pieces["strings shared"] >= 2, pieces


_E2_COMPARE = """
        def compare(name, fn, make_args, **options):
            # Each iteration reports its process: the call must have run
            # in pieces, and agree with a direct call apart from that.
            import os
            direct = outcome(fn, make_args(), None)
            divided = outcome(cluster(cores=3, **options)(fn), make_args(), None)
            pieces = None
            if divided[0] == "returned":
                rows = ast.literal_eval(divided[1])
                pieces = len({pid for _, pid in rows} - {os.getpid()})
                divided = ["returned", repr([value for value, _ in rows])]
            if direct[0] == "returned":
                values = ast.literal_eval(direct[1])
                direct = ["returned", repr([value for value, _ in values])]
            print(json.dumps({"case": name, "direct": direct, "divided": [divided],
                              "pieces": pieces}), flush=True)
"""


def test_process_settings_a_piece_computes_under_are_the_caller_s(tmp_path):
    """E2 (review E): a piece ran under its own process's settings, not the
    caller's: ``sys.set_int_max_str_digits``, the recursion limit, the
    locale, pandas options, matplotlib ``rcParams`` and torch's default
    dtype each changed what an iteration computed, silently. Each is
    carried to the piece; each case must run in pieces and agree."""
    for library in ("pandas", "matplotlib", "torch"):
        pytest.importorskip(library)
    cases = _run(
        tmp_path,
        """
        import ast, locale, os, sys, time
        import matplotlib
        import pandas as pd
        import torch
        """
        + _E2_COMPARE
        + """

        def lengths(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                try:
                    out.append((len(str(10 ** x)), os.getpid()))
                except ValueError:
                    out.append(("too long", os.getpid()))
            return out


        def deep(n):
            return 0 if n == 0 else 1 + deep(n - 1)


        def recursion(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                try:
                    out.append((deep(x), os.getpid()))
                except RecursionError:
                    out.append(("too deep", os.getpid()))
            return out


        def limits(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append(((sys.getrecursionlimit(),
                             sys.get_int_max_str_digits()), os.getpid()))
            return out


        def grouped(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append(("{:n}".format(x),
                            os.getpid()))
            return out


        def frames(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((repr(pd.Series([x / 7])), os.getpid()))
            return out


        def widths(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((float(matplotlib.rcParams["lines.linewidth"]), os.getpid()))
            return out


        def dtypes(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((str(torch.tensor([x / 3]).dtype), os.getpid()))
            return out


        if __name__ == "__main__":
            sys.set_int_max_str_digits(700)
            compare("int max str digits", lengths,
                    lambda: ([10, 600, 800, 20, 900, 30],))
            sys.setrecursionlimit(300)
            compare("recursion limit", recursion,
                    lambda: ([10, 400, 20, 500, 30, 40],))
            # E5 (probe p11): reading them is a read, so this divides.
            compare("reading the limits", limits, lambda: (list(range(6)),))
            sys.setrecursionlimit(1000)
            for name in ("en_US.UTF-8", "en_US.utf8", "C.UTF-8"):
                try:
                    locale.setlocale(locale.LC_NUMERIC, name)
                    break
                except locale.Error:
                    pass
            print("LC_NUMERIC", locale.setlocale(locale.LC_NUMERIC), flush=True)
            compare("locale", grouped, lambda: ([1234567, 7654321, 1000, 99999,
                                                  123, 4567890],))
            pd.set_option("display.precision", 2)
            compare("pandas option", frames, lambda: (list(range(1, 7)),))
            matplotlib.rcParams["lines.linewidth"] = 4.5
            compare("matplotlib rcParams", widths, lambda: (list(range(6)),),
                    trust=["matplotlib", "cycler"])
            torch.set_default_dtype(torch.float64)
            compare("torch default dtype", dtypes, lambda: (list(range(6)),))
        """,
    )
    _assert_agrees(cases)
    undivided = [case["case"] for case in cases if not case["pieces"]]
    assert not undivided, f"ran in order, not in pieces: {undivided}"


def test_a_worker_runs_under_the_caller_s_interpreter_flags(tmp_path):
    """E2: under ``python -O`` ``sys.flags.optimize`` is 1 and an ``assert``
    in a module the worker compiles itself does not run; a local worker
    started without ``-O`` saw 0 and raised the AssertionError a direct
    call never meets."""
    cases = _run(
        tmp_path,
        """
        import ast, os, sys, time
        import checks
        """
        + _E2_COMPARE
        + """

        def checked(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append(((checks.small(x), sys.flags.optimize), os.getpid()))
            return out


        if __name__ == "__main__":
            compare("assert under -O", checked, lambda: (list(range(6)),))
        """,
        modules={"checks": """
            def small(x):
                assert x < 3, x
                return x
            """},
        flags=("-O",),
    )
    _assert_agrees(cases)
    expected = repr([(x, 1) for x in range(6)])
    assert cases[0]["direct"] == ["returned", expected], cases
    assert cases[0]["pieces"], cases


def test_a_library_function_the_caller_replaced_keeps_the_loop_in_order(tmp_path):
    """E3 (review E): ``json.dumps = lambda ...`` in the caller; a worker
    imports json as it is, so each piece called the library's own dumps
    and returned what a direct call never does. A project function, lambda,
    class or partial found where the body reads a library module's
    attribute keeps the loop in order. The library's own function divides
    as before."""
    cases = _run(
        tmp_path,
        """
        import ast, fractions, functools, json, os, textwrap, time
        """
        + _E2_COMPARE
        + """

        def dumped(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((json.dumps(x), os.getpid()))
            return out


        def shortened(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((textwrap.shorten(x, 8), os.getpid()))
            return out


        def fraction(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((str(fractions.Fraction(x, 3)), os.getpid()))
            return out


        def short(text, width, marker):
            return text[:width] + marker


        class Third:
            def __init__(self, numerator, denominator):
                self.text = "%d thirds" % numerator

            def __str__(self):
                return self.text


        def patched(module, name, value, *case):
            # The harness prints with json.dumps: each patch is undone
            # before the case is printed.
            own = getattr(module, name)
            setattr(module, name, value)
            try:
                return outcome(*case)
            finally:
                setattr(module, name, own)


        def compare_patched(name, module, attribute, value, fn, make_args):
            direct = patched(module, attribute, value, fn, make_args(), None)
            divided = patched(module, attribute, value,
                              cluster(cores=3)(fn), make_args(), None)
            pieces = None
            if divided[0] == "returned":
                rows = ast.literal_eval(divided[1])
                pieces = len({pid for _, pid in rows} - {os.getpid()})
                divided = ["returned", repr([value for value, _ in rows])]
            if direct[0] == "returned":
                values = ast.literal_eval(direct[1])
                direct = ["returned", repr([value for value, _ in values])]
            print(json.dumps({"case": name, "direct": direct, "divided": [divided],
                              "pieces": pieces}), flush=True)


        if __name__ == "__main__":
            compare("json.dumps unpatched", dumped, lambda: (list(range(6)),))
            compare_patched("json.dumps = lambda", json, "dumps",
                            lambda obj, **kwargs: "patched %r" % (obj,),
                            dumped, lambda: (list(range(6)),))
            compare_patched("textwrap.shorten = partial", textwrap, "shorten",
                            functools.partial(short, marker="~"), shortened,
                            lambda: (["a long sentence %d" % i for i in range(6)],))
            compare_patched("fractions.Fraction = a project class", fractions,
                            "Fraction", Third, fraction, lambda: (list(range(6)),))
        """,
    )
    _assert_agrees(cases)
    pieces = {case["case"]: case["pieces"] for case in cases}
    assert len(pieces) == 4, cases
    assert pieces.pop("json.dumps unpatched") >= 2, cases
    assert not any(pieces.values()), pieces


def test_an_error_s_arguments_are_the_caller_s_own_objects(tmp_path):
    """E4 (review E): the first piece's error is raised as itself, but its
    ``args`` were the piece's copies: ``error.args[0] is xs[1]`` (an item)
    and ``error.args[1] is ref`` (a value the loop was handed) held for a
    direct call and not for a divided one. The caller's own objects are put
    back where the piece found its item or value, by identity."""
    cases = _run(
        tmp_path,
        """
        import os, time


        class P:
            pass


        def fails(xs, ref):
            out = []
            for x in xs:
                time.sleep(0.01)
                if x.bad:
                    raise ValueError(x, ref, "plain")
                out.append(os.getpid())
            return out


        def identities(fn):
            xs = [P() for _ in range(9)]
            for n, x in enumerate(xs):
                x.bad = n == 1
            ref = P()
            try:
                fn(xs, ref)
            except ValueError as error:
                return [error.args[0] is xs[1], error.args[1] is ref,
                        error.args[2]]
            return "returned"


        if __name__ == "__main__":
            direct = identities(fails)
            divided = identities(cluster(cores=3)(fails))
            print(json.dumps({"case": "error args", "direct": direct,
                              "divided": [divided]}), flush=True)
        """,
    )
    _assert_agrees(cases)
    assert cases[0]["direct"] == [True, True, "plain"], cases


def test_a_generator_refused_once_does_not_keep_a_later_list_from_dividing(tmp_path):
    """E5 (review E): a call over a generator runs in order (its items are
    made as the loop goes); that reason was cached for the function, so a
    later call over a list ran in order too. The reason is about the call's
    values: it is said, not remembered."""
    cases = _run(
        tmp_path,
        """
        import os, time


        def pids(values):
            out = []
            for value in values:
                time.sleep(0.01)
                out.append(os.getpid())
            return out


        if __name__ == "__main__":
            wrapped = cluster(cores=3)(pids)
            over_a_generator = wrapped(v for v in range(6))
            over_a_list = wrapped(list(range(6)))
            print(json.dumps({
                "case": "generator then list",
                "direct": [0, True],
                "divided": [[
                    len(set(over_a_generator) - {os.getpid()}),
                    len(set(over_a_list) - {os.getpid()}) >= 2,
                ]],
                "state": divided_state(pids),
            }), flush=True)
        """,
    )
    _assert_agrees(cases)
    assert not cases[0]["state"]["abandoned"], cases


def test_a_loop_s_warnings_are_shown_as_a_direct_call_shows_them(tmp_path):
    """E5 (review E): under Python's default filters a DeprecationWarning
    from code in ``__main__`` (``datetime.utcnow()``) is shown once; a
    divided loop's was dropped, issued as from ``<dynamic-code>``, which no
    filter for ``__main__`` matches. And a warning under "default" was
    shown again on every call: the registry that dedupes re-issued warnings
    was emptied whenever the interpreter's filter version moved, which
    clustrix's own catch_warnings blocks do. Counted over two calls."""
    cases = _run(
        tmp_path,
        """
        import datetime, os, time, warnings

        seen = []


        def show(message, category, filename, lineno, file=None, line=None):
            seen.append([category.__name__, os.path.basename(filename)])


        warnings.showwarning = show


        def stamps(values):
            out = []
            for value in values:
                time.sleep(0.01)
                datetime.datetime.utcnow()
                out.append(os.getpid())
            return out


        def warns(values):
            out = []
            for value in values:
                time.sleep(0.01)
                warnings.warn("odd value", UserWarning)
                out.append(os.getpid())
            return out


        def counted(fn, wrap):
            del seen[:]
            call = cluster(cores=3)(fn) if wrap else fn
            pieces = 0
            for _ in range(2):
                pieces += len(set(call(list(range(6)))) - {os.getpid()})
            return [list(map(list, sorted(set(map(tuple, seen))))), len(seen),
                    pieces > 0 if wrap else True]


        if __name__ == "__main__":
            for name, fn in (("utcnow", stamps), ("default filter", warns)):
                if name == "default filter":
                    warnings.simplefilter("default")
                print(json.dumps({"case": name, "direct": counted(fn, False),
                                  "divided": [counted(fn, True)]}), flush=True)
        """,
    )
    _assert_agrees(cases)
    assert [case["direct"][1] for case in cases] == [1, 1], cases


def test_numpy_print_options_hold_for_the_overlap_witness_too(tmp_path):
    """E5 (review E, probe p21): each piece runs the next piece's first item
    again (the overlap witness). It ran outside the caller's NumPy print
    options, so its repr of an array differed from the piece's own and the
    loop was refused as dependent. The witness runs under them too."""
    pytest.importorskip("numpy")
    cases = _run(
        tmp_path,
        """
        import ast, os, time
        import numpy as np
        """
        + _E2_COMPARE
        + """

        def shown(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((repr(np.array([x / 7])), os.getpid()))
            return out


        if __name__ == "__main__":
            np.set_printoptions(precision=2)
            compare("printoptions", shown, lambda: (list(range(1, 10)),))
        """,
    )
    _assert_agrees(cases)
    assert cases[0]["pieces"], cases


def test_a_source_the_body_grows_is_iterated_live_or_not_divided(tmp_path):
    """C2 (a regression in 3d15549): a list subclass, a dict subclass and an
    OrderedDict, grown through a callback the body calls, were run again in
    order over a snapshot. A direct call sees the appended 99, or raises."""
    cases = _run(
        tmp_path,
        """
        from collections import OrderedDict


        class L(list):
            pass


        class DD(dict):
            pass


        def loop(items, cb):
            out = []
            for x in items:
                cb(x)
                out.append(x)
            return out


        def mk_list(kind):
            def mk():
                lst = kind(range(9))

                def cb(x, lst=lst):
                    if x == 3:
                        lst.append(99)

                return (lst, cb)

            return mk


        def mk_dict(kind):
            def mk():
                d = kind.fromkeys(range(9))

                def cb(x, d=d):
                    if x == 3:
                        d[300] = 1

                return (d, cb)

            return mk


        if __name__ == "__main__":
            compare("list subclass", loop, mk_list(L))
            compare("dict subclass", loop, mk_dict(DD))
            compare("OrderedDict", loop, mk_dict(OrderedDict))
        """,
    )
    _assert_agrees(cases)


def test_a_source_whose_iteration_runs_python_code_still_divides_when_unreached(
    tmp_path,
):
    """C2's other side: a tqdm wrapper, a DataFrame's rows, a GroupBy and a
    DataLoader run Python code to iterate, and the body cannot reach them.
    They are listed once, as a direct call consumes them, and still
    divide."""
    pytest.importorskip("pandas")
    cases = _run(
        tmp_path,
        """
        import importlib.util
        import pandas as pd


        def over_rows(frame):
            out = []
            for _, row in frame.iterrows():
                out.append(int(row["a"]) * 2)
            return out


        def over_groups(frame):
            out = []
            for key, group in frame.groupby("k"):
                out.append((key, int(group["a"].sum())))
            return out


        def over_tqdm(items):
            from tqdm import tqdm

            out = []
            for x in tqdm(items, disable=True):
                out.append(x * 3)
            return out


        def over_loader(n):
            from torch.utils.data import DataLoader

            out = []
            for batch in DataLoader(list(range(n)), batch_size=2):
                out.append(int(batch.sum()))
            return out


        if __name__ == "__main__":
            frame = pd.DataFrame({"a": range(12), "k": [i % 4 for i in range(12)]})
            report("iterrows", over_rows, (frame,))
            report("groupby", over_groups, (frame,))
            if importlib.util.find_spec("tqdm"):
                report("tqdm", over_tqdm, (list(range(12)),))
            if importlib.util.find_spec("torch"):
                report("DataLoader", over_loader, (12,))
        """,
    )
    _assert_agrees(cases)
    for case in cases:
        assert case["state"] == {"measured": True, "abandoned": False}, case


def test_a_project_module_s_changed_state_is_seen_however_the_body_reads_it(
    tmp_path,
):
    """C3: the caller set ``hm2.SCALE = 5`` after importing; a piece imports
    hm2 afresh. Only a read written as ``hm2.SCALE`` was compared. Read by
    ``getattr``, ``attrgetter``, ``partial(getattr, ...)``, ``vars``, the
    module's ``__dict__``, ``importlib.import_module``, ``sys.modules`` or
    ``__import__``, the piece saw 1. A function-valued global rebound at run
    time (``hm2.LOSS = hm2.loss_b``) was not compared at all."""
    cases = _run(
        tmp_path,
        """
        import functools, operator
        import hm, hm2


        def through_get(items, get, *a):
            out = []
            for x in items:
                out.append(x * get(*a))
            return out


        def getattr_on_an_argument(items, m):
            out = []
            for x in items:
                out.append(x * getattr(m, "SCALE"))
            return out


        def imported_by_name(items, how):
            out = []
            for x in items:
                out.append(hm.scaled(x, how))
            return out


        def through_a_rebound_function(items):
            out = []
            for x in items:
                out.append(hm2.LOSS(x))
            return out


        if __name__ == "__main__":
            hm2.SCALE = 5
            hm2.LOSS = hm2.loss_b
            R = lambda: list(range(9))
            compare("partial getattr", through_get,
                    lambda: (R(), functools.partial(getattr, hm2, "SCALE")))
            compare("dict getitem", through_get,
                    lambda: (R(), hm2.__dict__.__getitem__, "SCALE"))
            compare("attrgetter", through_get,
                    lambda: (R(), operator.attrgetter("SCALE"), hm2))
            compare("vars", through_get,
                    lambda: (R(), functools.partial(operator.getitem, vars(hm2)),
                             "SCALE"))
            compare("getattr builtin", through_get, lambda: (R(), getattr, hm2, "SCALE"))
            compare("getattr on an argument", getattr_on_an_argument,
                    lambda: (R(), hm2))
            for how in ("import_module", "sys.modules", "__import__"):
                compare(how, imported_by_name, lambda: (R(), how))
            compare("rebound function", through_a_rebound_function, lambda: (R(),))
        """,
        modules={
            "hm2": """
            SCALE = 1


            def loss_a(x):
                return x + 1


            def loss_b(x):
                return x * 100


            LOSS = loss_a
            """,
            "hm": """
            import importlib, sys


            def scaled(x, how):
                if how == "import_module":
                    m = importlib.import_module("hm" + "2")
                elif how == "sys.modules":
                    m = sys.modules["hm" + "2"]
                else:
                    m = __import__("hm2")
                return x * m.SCALE
            """,
        },
    )
    _assert_agrees(cases)


def test_a_changed_global_that_cannot_be_sent_runs_the_loop_once_in_order(
    tmp_path,
):
    """C3's invariant: when a project module's global the loop reaches is
    not what the module's file makes it, and the caller's value cannot be
    sent (it holds a lock, it is too big to digest here, or its pickle is
    too big to send, which only the piece's process finds), the loop runs in
    order before any piece runs -- so what it does besides computing (here,
    a file written per iteration, named by the process writing it) happens
    only in the caller's process. A piece that ran would leave a file named
    by its worker's process."""
    cases = _run(
        tmp_path,
        """
        import os
        import hm3, hm4, hm5


        def holder(items, directory):
            out = []
            for x in items:
                out.append(x * hm3.HOLDER.k)
                with open("%s/%d-%d.txt" % (directory, x, os.getpid()), "w") as f:
                    f.write(str(x))
            return out


        def many(items, directory):
            out = []
            for x in items:
                out.append(x + len(hm4.MANY))
                with open("%s/%d-%d.txt" % (directory, x, os.getpid()), "w") as f:
                    f.write(str(x))
            return out


        def big(items, directory):
            out = []
            for x in items:
                out.append(x + len(hm5.BIG))
                with open("%s/%d-%d.txt" % (directory, x, os.getpid()), "w") as f:
                    f.write(str(x))
            return out


        def writers(directory):
            return sorted({name.split("-")[1] for name in os.listdir(directory)})


        if __name__ == "__main__":
            R = list(range(9))
            for name, fn, change in (
                ("holds a lock", holder,
                 lambda: setattr(hm3, "HOLDER", hm3.Holder(5))),
                ("too many to digest", many,
                 lambda: setattr(hm4, "MANY", list(range(300_000)))),
                ("too big to send", big,
                 lambda: setattr(hm5, "BIG", b"x" * 2_000_000)),
            ):
                change()
                directory = os.path.abspath(name.replace(" ", "_"))
                os.mkdir(directory)
                report(name, fn, lambda: (R, directory),
                       writers=lambda: writers(directory),
                       here="%d.txt" % os.getpid(),
                       files=lambda: len(os.listdir(directory)))
        """,
        modules={
            "hm3": """
            import threading


            class Holder:
                def __init__(self, k):
                    self.k = k
                    self.lock = threading.Lock()


            HOLDER = Holder(1)
            """,
            "hm4": """
            MANY = []
            """,
            "hm5": """
            BIG = b""
            """,
        },
    )
    _assert_agrees(cases)
    assert len(cases) == 3
    for case in cases:
        assert case["direct"][0] == "returned", case
        assert case["state"]["abandoned"], case
        # Only the caller's process wrote: one file per iteration.
        assert case["writers"] == [case["here"]], case
        assert case["files"] == 9, case


def test_classes_builtins_and_aliases_a_module_holds_are_the_callers(tmp_path):
    """From the audit of C3. A project module's global the caller set to a
    class (``hm.MODE = dict``) or a builtin function (``hm.ROUND =
    math.ceil``) was left out of the table, so a piece read the file's.
    Two globals the file binds to one list (``A = []; B = A``) and the
    caller to two were one object in a piece. A global of the caller's
    ``__main__`` named like an attribute the body reads (``x.lock``, with a
    module-level ``lock = threading.Lock()``) was sent, and could not be."""
    cases = _run(
        tmp_path,
        """
        import math, operator, threading
        import hm4

        lock = threading.Lock()
        GET_MODE = operator.attrgetter("MODE")
        GET_ROUND = operator.attrgetter("ROUND")


        def mode(items):
            out = []
            for x in items:
                out.append(GET_MODE(hm4).__name__)
            return out


        def rounded(items):
            out = []
            for x in items:
                out.append(GET_ROUND(hm4)(x + 0.5))
            return out


        def aliased(items):
            out = []
            for x in items:
                out.append(hm4.A is hm4.B)
            return out


        class WithLock:
            def __init__(self, k):
                self.lock = k


        def reads_lock(items):
            out = []
            for x in items:
                out.append(x.lock + 1)
            return out


        if __name__ == "__main__":
            hm4.MODE = dict
            hm4.ROUND = math.ceil
            hm4.B = []
            R = lambda: list(range(9))
            compare("a class", mode, lambda: (R(),))
            compare("a builtin function", rounded, lambda: (R(),))
            compare("two objects, one in the file", aliased, lambda: (R(),))
            report("an attribute named like a global", reads_lock,
                   lambda: ([WithLock(i) for i in range(9)],))
        """,
        modules={
            "hm4": """
            import math


            class Opt:
                pass


            MODE = Opt
            ROUND = math.floor
            A = []
            B = A
            """,
        },
    )
    _assert_agrees(cases)
    named = cases[-1]
    assert not named["state"]["abandoned"], named


def test_a_module_a_piece_imports_that_no_table_covered_is_compared_after(
    tmp_path,
):
    """A piece is sent the globals of the modules the loop reaches, those
    they import, and those an earlier call's pieces had -- not every module
    of the project, which cost each call a third of a second in a process
    holding the test suite's. A module a piece imports while it runs and
    no table held (here by unpickling an item, whose class's method reads
    its module's ``SCALE``, set by the caller without naming the module)
    is reported by the piece and compared here after it ran: it differs,
    so the loop runs again in order, and the answer is the direct call's.
    The next call's table holds that module's globals: the workers that
    ran the first keep it, and the caller's ``SCALE`` is put in place
    before the pieces run."""
    cases = _run(
        tmp_path,
        """
        import importlib, pickle, sys


        def uses(items):
            out = []
            for blob in items:
                out.append(pickle.loads(blob).scaled())
            return out


        def uses_again(items):
            out = []
            for blob in items:
                out.append(pickle.loads(blob).scaled())
            return out


        def blobs():
            return ([pickle.dumps(sys.modules["hm6"].Thing(x)) for x in range(9)],)


        if __name__ == "__main__":
            importlib.import_module("hm6").SCALE = 5
            report("imported while it ran", uses, blobs)
            report("loaded by an earlier call's piece", uses_again, blobs)
        """,
        modules={
            "hm6": """
            SCALE = 1


            class Thing:
                def __init__(self, x):
                    self.x = x

                def scaled(self):
                    return self.x * SCALE
            """,
        },
    )
    _assert_agrees(cases)
    for case in cases:
        assert case["direct"] == ["returned", repr([x * 5 for x in range(9)])]
    assert cases[0]["state"]["abandoned"], cases[0]
    assert not cases[1]["state"]["abandoned"], cases[1]


def test_an_async_call_computes_under_the_callers_decimal_context(tmp_path):
    """From the audit of C3: with ``async_submit=True`` the call ran in a
    pool thread, whose ``decimal`` context is its own (a context variable),
    so the pieces computed with 28 digits where the caller had set 5."""
    cases = _run(
        tmp_path,
        """
        import decimal


        def thirds(items):
            out = []
            for x in items:
                out.append(str(decimal.Decimal(x) / 3))
            return out


        if __name__ == "__main__":
            decimal.getcontext().prec = 5
            direct = ["returned", repr(thirds(list(range(1, 10))))]
            future = cluster(cores=3, async_submit=True)(thirds)(list(range(1, 10)))
            divided = ["returned", repr(future.get_result(timeout=300))]
            print(json.dumps({"case": "async decimal", "direct": direct,
                              "divided": [divided]}), flush=True)
        """,
    )
    _assert_agrees(cases)
    assert "0.33333" in cases[0]["direct"][1]


def test_library_settings_the_caller_made_are_the_pieces_settings(tmp_path):
    """C3, library state: ``np.seterr(divide="raise")`` makes a division by
    zero raise in a direct call; a piece's fresh NumPy returned inf. The
    same for ``np.set_printoptions`` and the ``decimal`` context."""
    pytest.importorskip("numpy")
    cases = _run(
        tmp_path,
        """
        import decimal
        import numpy as np


        def divides(items):
            out = []
            for x in items:
                out.append(float(np.float64(1.0) / np.float64(x)))
            return out


        def prints(items):
            out = []
            for x in items:
                out.append(repr(np.array([x / 3.0])))
            return out


        def decimals(items):
            out = []
            for x in items:
                out.append(str(decimal.Decimal(1) / decimal.Decimal(x + 3)))
            return out


        if __name__ == "__main__":
            np.seterr(divide="raise")
            np.set_printoptions(precision=2)
            decimal.getcontext().prec = 5
            compare("seterr", divides, lambda: ([3, 2, 1, 0, 4, 5, 6, 7, 8],))
            compare("printoptions", prints, lambda: (list(range(9)),))
            compare("decimal context", decimals, lambda: (list(range(9)),))
        """,
    )
    _assert_agrees(cases)


def test_a_project_module_with_ordinary_state_still_divides(tmp_path):
    """C3's guard against over-refusal: a project module holding a logger,
    a lock, a compiled pattern and an ABC still lets a loop that calls it
    divide."""
    cases = _run(
        tmp_path,
        """
        import util


        def uses_util(items):
            out = []
            for x in items:
                out.append(util.double(x))
            return out


        if __name__ == "__main__":
            report("util", uses_util, (list(range(12)),))
        """,
        modules={"util": """
            import abc, logging, re, threading

            log = logging.getLogger(__name__)
            LOCK = threading.Lock()
            PATTERN = re.compile(r"[0-9]+")


            class Base(abc.ABC):
                @abc.abstractmethod
                def run(self):
                    ...


            class Impl(Base):
                def run(self):
                    return 2


            def double(x):
                return x * Impl().run()
            """},
    )
    _assert_agrees(cases)
    assert cases[0]["state"] == {"measured": True, "abandoned": False}, cases


def test_a_body_that_records_warnings_counts_what_a_direct_call_counts(tmp_path):
    """C4: the worker's filters were only those up to the last "error" one,
    every other action made "always": under ``simplefilter("ignore")`` a body
    recording with ``catch_warnings(record=True)`` counted each warning, and
    a "once" filter ahead of an error filter let every later one raise."""
    cases = _run(
        tmp_path,
        """
        import warnings


        def noisy(x):
            if x % 2:
                warnings.warn("odd %d" % x)
            return x


        def records(items):
            out = []
            for x in items:
                with warnings.catch_warnings(record=True) as w:
                    noisy(x)
                out.append(len(w))
            return out


        def catches(items):
            out = []
            for x in items:
                try:
                    noisy(x)
                    out.append("ok")
                except UserWarning:
                    out.append("raised")
            return out


        def quietly(items):
            out = []
            for x in items:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    out.append(noisy(x))
            return out


        def under(setup):
            def wrap(fn):
                def call(*args):
                    with warnings.catch_warnings():
                        warnings.resetwarnings()
                        setup()
                        return fn(*args)
                return call
            return wrap


        def compare_under(name, fn, setup):
            wrap = under(setup)
            direct = outcome(wrap(fn), (list(range(9)),), None)
            divided = outcome(wrap(cluster(cores=3)(fn)), (list(range(9)),), None)
            print(json.dumps({"case": name, "direct": direct, "divided": [divided]}),
                  flush=True)


        if __name__ == "__main__":
            compare_under("ignore + record", records,
                          lambda: warnings.simplefilter("ignore"))
            compare_under(
                "ignore before error + record",
                records,
                lambda: (warnings.simplefilter("error", RuntimeWarning),
                         warnings.simplefilter("ignore", UserWarning)),
            )
            compare_under(
                "once before error",
                catches,
                lambda: (warnings.simplefilter("error"),
                         warnings.filterwarnings("once", message="odd 1")),
            )
            compare_under("default + record", records,
                          lambda: warnings.simplefilter("default"))
            compare_under("catch_warnings without record", quietly,
                          lambda: warnings.simplefilter("error"))
        """,
    )
    _assert_agrees(cases)


def test_a_library_that_enters_catch_warnings_still_divides(tmp_path):
    """C4's guard against over-refusal: scikit-learn and pandas enter
    ``catch_warnings()`` (without ``record``) many times inside one call; a
    loop over such calls still divides."""
    cases = _run(
        tmp_path,
        """
        import warnings


        def helper(x):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return (x + x + 1) / 2


        def fits(items):
            out = []
            for x in items:
                out.append(helper(x))
            return out


        if __name__ == "__main__":
            report("fits", fits, (list(range(12)),))
        """,
    )
    _assert_agrees(cases)
    assert cases[0]["state"] == {"measured": True, "abandoned": False}, cases


def test_an_error_s_chain_arrives_as_the_iteration_made_it(tmp_path):
    """C5: ``raise ParseError(s) from e`` came back with the worker's
    traceback as its cause; the implicit context, ``from None`` and the
    members of an ExceptionGroup lost theirs."""
    cases = _run(
        tmp_path,
        """
        import sys


        class ParseError(Exception):
            pass


        def chain(error):
            seen = []
            while error is not None and len(seen) < 6:
                seen.append([type(error).__name__, str(error),
                             bool(error.__suppress_context__)])
                if sys.version_info >= (3, 11) and isinstance(error, BaseExceptionGroup):
                    seen.append([chain(e) for e in error.exceptions])
                error = error.__cause__ or (
                    None if error.__suppress_context__ else error.__context__
                )
            return seen


        def explicit(items):
            out = []
            for s in items:
                try:
                    out.append(int(s))
                except ValueError as e:
                    raise ParseError(s) from e
            return out


        def implicit(items):
            out = []
            for s in items:
                try:
                    out.append(int(s))
                except ValueError:
                    raise ParseError(s)
            return out


        def from_none(items):
            out = []
            for s in items:
                try:
                    out.append(int(s))
                except ValueError:
                    raise ParseError(s) from None
            return out


        def grouped(items):
            out = []
            for s in items:
                try:
                    out.append(int(s))
                except ValueError as e:
                    inner = ParseError(s)
                    inner.__cause__ = e
                    raise ExceptionGroup("parsing", [inner])
            return out


        def run_chain(fn):
            def call(items):
                try:
                    return fn(items)
                except BaseException as error:
                    return chain(error)
            return call


        def compare_chain(name, fn):
            items = ["1", "x"] + [str(i) for i in range(10)]
            direct = run_chain(fn)(items)
            divided = run_chain(cluster(cores=3)(fn))(items)
            print(json.dumps({"case": name, "direct": direct, "divided": [divided]}),
                  flush=True)


        if __name__ == "__main__":
            compare_chain("explicit", explicit)
            compare_chain("implicit", implicit)
            compare_chain("from None", from_none)
            if sys.version_info >= (3, 11):
                compare_chain("ExceptionGroup", grouped)
        """,
    )
    _assert_agrees(cases)


def test_a_body_that_reads_frames_or_addresses_runs_in_order(tmp_path):
    """C6: a body that reads its caller's frame (``sys._getframe(1)``,
    ``inspect.currentframe().f_back``) got KeyError in a piece, and that
    first-piece error was trusted; one that reads an object by its address
    (``ctypes.cast(id(a), py_object)``) crashed the worker; a warning with
    ``stacklevel=2`` under a filter by module was matched against another
    frame. Each is refused before any piece runs, and the run in order
    names the function as itself (``co_name`` was ``__cx_rest``)."""
    cases = _run(
        tmp_path,
        """
        import ctypes, inspect, sys, warnings


        def caller_name():
            return sys._getframe(1).f_code.co_name


        def names(items):
            acc = []
            for x in items:
                acc.append(caller_name())
            return acc


        def frame_peek(items, peek):
            acc = []
            for x in items:
                acc.append(peek())
            return acc


        def address_peek(items, acc, peek, addr):
            for x in items:
                acc.append(peek(addr))
            return acc


        def helper(x):
            warnings.warn("w%d" % x, UserWarning, stacklevel=2)


        def stacklevel(items):
            out = []
            for x in items:
                if x == 1:
                    helper(x)
                out.append(x)
            return out


        def under_module_filter(fn):
            def call(items):
                with warnings.catch_warnings():
                    warnings.filterwarnings("error", module="__main__")
                    return fn(items)
            return call


        def by_address():
            a = []
            return (list(range(9)), a,
                    lambda ad: len(ctypes.cast(ad, ctypes.py_object).value), id(a))


        if __name__ == "__main__":
            R = lambda: list(range(9))
            compare("co_name", names, lambda: (R(),))
            compare("_getframe", frame_peek,
                    lambda: (R(), lambda: len(sys._getframe(1).f_locals["acc"])))
            compare("inspect frame", frame_peek,
                    lambda: (R(), lambda: len(inspect.currentframe().f_back.f_locals["acc"])))
            compare("ctypes id", address_peek, by_address)
            direct = outcome(under_module_filter(stacklevel), (R(),), None)
            divided = outcome(under_module_filter(cluster(cores=3)(stacklevel)),
                              (R(),), None)
            print(json.dumps({"case": "stacklevel=2", "direct": direct,
                              "divided": [divided]}), flush=True)
        """,
    )
    _assert_agrees(cases)


def test_sys_exit_in_an_iteration_exits_as_a_direct_call_does(tmp_path):
    """C7, locally: ``sys.exit(3)`` in the first piece is raised as
    ``SystemExit(3)``; in a later piece the loop runs in order, which
    raises it at the same iteration a direct call does."""
    cases = _run(
        tmp_path,
        """
        import sys


        def exits(items, at):
            out = []
            for x in items:
                if x == at:
                    sys.exit(3)
                out.append(x)
            return out


        if __name__ == "__main__":
            compare("first piece", exits, lambda: (list(range(9)), 1))
            compare("later piece", exits, lambda: (list(range(9)), 7))
        """,
    )
    _assert_agrees(cases)


def test_a_class_of_the_script_with_closures_still_divides(tmp_path):
    """D1: cloudpickle gives every function it ships by value the file name
    ``<dynamic-code>``, which is also the generated body's: every method of
    a ``@dataclass`` of ``__main__`` (and every ``super()`` closure) looked
    like a function defined in the loop body, and the loop was abandoned
    after its pieces had run."""
    cases = _run(
        tmp_path,
        """
        from dataclasses import dataclass


        @dataclass
        class Result:
            name: str
            value: float


        class Base:
            def scale(self, x):
                return x * 2


        class Child(Base):
            def scale(self, x):
                return super().scale(x) + 1


        def evaluate(items):
            out = []
            for i in items:
                out.append(Result("item%d" % i, Child().scale(i)))
            return out


        if __name__ == "__main__":
            report("dataclass", evaluate, (list(range(12)),))
        """,
    )
    _assert_agrees(cases)
    assert cases[0]["state"] == {"measured": True, "abandoned": False}, cases


def test_a_with_statement_s_refusal_names_what_is_on_its_line(tmp_path):
    """D2: ``with Image.open(p) as im:`` was refused as "__aenter__ on a
    value ... which may be one numpy.asarray() makes", though the statement
    is not async and asarray is on another line, and the suggested
    ``trust=[...]`` was cut off. A library context manager whose
    ``__enter__`` returns itself divides when its type is known."""
    pytest.importorskip("PIL")
    pytest.importorskip("numpy")
    cases = _run(
        tmp_path,
        """
        import logging, os
        import numpy as np
        from PIL import Image

        said = []


        class Keep(logging.Handler):
            def emit(self, record):
                said.append(record.getMessage())


        logging.getLogger("clustrix").addHandler(Keep())


        def thumbnails(paths, size):
            stats = []
            for p in paths:
                with Image.open(p) as im:
                    im = im.convert("L").resize((size, size))
                    arr = np.asarray(im)
                stats.append((os.path.basename(p), int(arr.sum())))
            return stats


        if __name__ == "__main__":
            os.makedirs("imgs", exist_ok=True)
            for i in range(9):
                Image.fromarray(
                    (np.arange(64 * 64).reshape(64, 64) * (i + 1) % 256).astype("uint8")
                ).save("imgs/im%d.png" % i)
            paths = sorted(os.path.join("imgs", f) for f in os.listdir("imgs"))
            report("PIL", thumbnails, (paths, 16), said=said)
        """,
    )
    _assert_agrees(cases)
    said = " ".join(cases[0]["said"])
    assert "__aenter__" not in said and "asarray" not in said, said
    assert cases[0]["state"] == {"measured": True, "abandoned": False}, cases


def _plan_of(tmp_path, monkeypatch, source, name):
    """``parallelize.plan`` of ``name`` defined in a module file, as a
    user's function is (plan reads the source)."""
    import importlib
    import textwrap

    from clustrix import parallelize

    module = f"planned_{name}"
    (tmp_path / f"{module}.py").write_text(textwrap.dedent(source))
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(module, None)
    func = getattr(importlib.import_module(module), name)
    return func, parallelize.plan(func)


def test_the_refusal_of_a_sync_with_names_enter_and_a_whole_trust_example(
    tmp_path, monkeypatch
):
    """D2, the message: a ``with`` over a value whose type cannot be told
    names ``__enter__``, not ``__aenter__``, and the ``trust=`` it suggests
    is a complete list of complete strings."""
    import ast

    _, plan = _plan_of(
        tmp_path,
        monkeypatch,
        """
        def f(items, opener):
            out = []
            for p in items:
                with opener(p) as fh:
                    out.append(fh.read())
            return out
        """,
        "f",
    )
    text = plan.explain()
    print(text)
    assert "__aenter__" not in text, text
    if "trust=" in text:
        start = text.index("trust=") + len("trust=")
        end = text.index("]", start) + 1
        suggested = ast.literal_eval(text[start:end])
        assert all(isinstance(entry, str) and entry for entry in suggested), text


def test_a_comprehension_variable_after_the_loop_is_not_the_loop_s(
    tmp_path, monkeypatch
):
    """D4: ``[p[0] for p in params]`` after a loop that assigns ``p`` was
    read as the loop's ``p`` used after it; a comprehension's variable is
    its own. A walrus target in a comprehension binds in the function: the
    split must still give the direct answer."""
    from clustrix import cluster

    own, plan = _plan_of(
        tmp_path,
        monkeypatch,
        """
        def own(datasets):
            params = []
            for x, y in datasets:
                p = (x + y, x - y)
                params.append(p)
            return params, [p[0] for p in params]
        """,
        "own",
    )
    assert plan.parallelizable, plan.explain()
    data = [(i, 2 * i) for i in range(12)]
    assert cluster(cores=3)(own)(data) == own(data)

    walrus, plan = _plan_of(
        tmp_path,
        monkeypatch,
        """
        def walrus(datasets):
            params = []
            for x, y in datasets:
                p = (x + y, x - y)
                params.append(p)
            seen = [(p := q) for q in params[:1]]
            return params, seen, p
        """,
        "walrus",
    )
    print(plan.explain())
    assert cluster(cores=3)(walrus)(data) == walrus(data)


def test_a_body_that_changes_its_own_item_is_refused_before_anything_runs(
    tmp_path,
):
    """D5: ``rec["name"] = ...`` changes the caller's record, which a piece
    cannot. explain() said SPLIT and the run abandoned the split after the
    pieces had run, so what they did happened twice. It is refused before
    running, as explain() says; a record rebound first (``rec =
    dict(rec)``) is the iteration's own and divides."""
    cases = _run(
        tmp_path,
        """
        import clustrix


        def clean(records):
            for rec in records:
                rec["name"] = rec["name"].strip().lower()
            return records


        def copied(records):
            out = []
            for rec in records:
                rec = dict(rec)
                rec["name"] = rec["name"].strip().lower()
                out.append(rec)
            return out


        if __name__ == "__main__":
            for fn in (clean, copied):
                recs = lambda: ([{"name": "  Name%d " % i} for i in range(9)],)
                said = str(clustrix.explain(fn))
                report(fn.__name__, fn, recs, explain=said)
        """,
    )
    _assert_agrees(cases)
    clean, copied = cases
    # A loop run in pieces is measured, kept or abandoned: this one never
    # ran in pieces.
    assert not clean["state"]["measured"], clean
    assert "not split" in clean["explain"].lower(), clean["explain"]
    assert copied["state"] == {"measured": True, "abandoned": False}, copied


def test_a_kept_worker_s_module_state_from_an_earlier_call_changes_no_answer(
    tmp_path,
):
    """Review E follow-up: local workers are kept between calls, and with
    them whatever an earlier call's pieces left in a project module. Call 1
    changes ``kmod.SEEN`` in the workers through a helper no check reads
    (compiled by ``exec``, so it has no source). The caller then sets
    ``kmod.SCALE`` and ``kmod.SEEN`` to values of its own; call 2 reads
    both. Before any piece of call 2 runs, each worker's globals of the
    modules it has (``_SEEN_MODULES``) are compared with the caller's and
    the caller's put in place, so the kept state is never what call 2
    reads: it gives the direct call's answer, from the same workers."""
    cases = _run(
        tmp_path,
        """
        import os, time
        import kmod


        def first(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((kmod.note(x), os.getpid()))
            return out


        def second(xs):
            out = []
            for x in xs:
                time.sleep(0.01)
                out.append((kmod.scaled(x), os.getpid()))
            return out


        if __name__ == "__main__":
            values = list(range(9))
            once = cluster(cores=3)(first)(values)
            kmod.SEEN[:] = ["caller"]
            kmod.SCALE = 5
            direct = second(values)
            divided = cluster(cores=3)(second)(values)
            # Where call 1's pieces ran (it then ran again in order here).
            first_pids = {int(p) for p in open("ran_in").read().split()}
            assert [v for v, _ in once] == values
            second_pids = {pid for _, pid in divided}
            print(json.dumps({
                "case": "kept worker",
                "direct": [v for v, _ in direct],
                "divided": [[v for v, _ in divided]],
                "pieces": len(second_pids - {os.getpid()}),
                "same_workers": sorted(first_pids & second_pids - {os.getpid()}),
            }), flush=True)
        """,
        modules={"kmod": """
            SCALE = 1
            SEEN = []
            # No source for the analysis to read: its change to SEEN is
            # made in whichever process runs it.
            # It logs where it ran, so the test can tell the workers apart.
            exec(
                "def note(x):\\n"
                "    import os\\n"
                "    SEEN.append(x)\\n"
                "    with open('ran_in', 'a') as log:\\n"
                "        log.write(str(os.getpid()) + ' ')\\n"
                "    return x\\n",
                globals(),
            )


            def scaled(x):
                return x * SCALE + len(SEEN)
            """},
    )
    case = cases[0]
    print(case)
    assert case["divided"][0] == case["direct"], case
    assert case["direct"] == [x * 5 + 1 for x in range(9)]
    assert case["pieces"] >= 2, "call 2 ran in pieces"
    assert case["same_workers"], "call 2 ran in workers call 1 had used"
