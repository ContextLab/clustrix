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
'''


def _run(tmp_path, script, modules=None):
    """Run ``script`` as __main__ beside ``modules``; return its cases."""
    for module, source in (modules or {}).items():
        (tmp_path / f"{module}.py").write_text(textwrap.dedent(source))
    (tmp_path / "case.py").write_text(_HEADER + textwrap.dedent(script))
    finished = subprocess.run(
        [sys.executable, "case.py"],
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
