"""What ``parallelize.plan`` accepts, and what the function it makes returns.

Every accepted loop runs here in one process (``run_here``, which copies what
each piece is given) in one, two and three pieces, and has to return and print
what the function itself does. Every refused shape has a test of its message.
The pieces' own processes are in ``test_divided_loops.py``.
"""

import collections
import contextlib
import copy
import io
import logging
import re
import types

import numpy as np
import pandas as pd
import pytest

from clustrix import LoopError, cluster, explain
from clustrix.parallelize import plan, run_here

log = logging.getLogger("tests.parallelize")
TABLE = {"a": 1}
THRESHOLD = 2


def outcome(call, arguments):
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        try:
            answer = call(*arguments)
        except Exception as error:  # noqa: BLE001 - the outcome of the case
            answer = type(error), str(error)
    return repr(answer), printed.getvalue(), repr(arguments)


def divided(function, pieces):
    found = plan(function)
    return lambda *arguments: found.run(arguments, {}, pieces, run_here)


def same_as_direct(function, *arguments):
    direct = outcome(function, copy.deepcopy(arguments))
    for pieces in (1, 2, 3):
        here = outcome(divided(function, pieces), copy.deepcopy(arguments))
        assert here == direct, f"{pieces} piece(s)"
    return direct


# -- the collection patterns -------------------------------------------------


def appends(xs):
    out = []
    for i, x in enumerate(xs):
        if x == 3:
            continue
        out.append((i, x * 2))
    return out


def extends(xs):
    out = [0]
    for x in xs:
        out.extend([x, -x])
        out += [x]
    return out


def adds_to_a_set(xs):
    seen = set()
    for x in xs:
        seen.add(x % 3)
    return seen


def sets_dict_keys(xs):
    table = {"start": 0}
    for x in xs:
        table[f"k{x}"] = x**2
    return table


def fills_an_array(xs):
    a = np.zeros(len(xs))
    for i in range(len(xs)):
        a[i] = i / 3
    return a


def fills_rows(xs):
    a = np.zeros((len(xs), 3), dtype=np.float32)
    for i, x in enumerate(xs):
        a[i, 1:] = x
        a[i][0] = -x
    return a


def sets_columns(xs):
    frame = pd.DataFrame({"n": range(3)})
    for x in xs:
        frame[f"c{x}"] = [x, x + 1, x + 2]
    return frame


def sets_loc(xs):
    frame = pd.DataFrame({"v": np.zeros(len(xs)), "w": np.zeros(len(xs))})
    for i, x in enumerate(xs):
        frame.loc[i, "v"] = float(x)
        frame.iloc[i, 1] = x + 0.5
        frame.at[i, "v"] = x + 0.25
        frame.iat[i, 1] = x * 2.0
    return frame


def groups(xs):
    by_parity = collections.defaultdict(list)
    for x in xs:
        by_parity[x % 2].append(x)
    return by_parity


def nested_items(xs):
    table = {x: {} for x in xs}
    for x in xs:
        table[x]["square"] = x * x
    return table


def totals(xs):
    total, product, count = 0.0, 1, collections.Counter()
    for x in xs:
        total += x * 0.1
        product *= x + 1
        count[x % 2] += 1
    return total, product, count


def logs(xs):
    for x in xs:
        log.info("item %s", x)
        log.warning("large %d", x * 100)


def list_comprehension(xs):
    return [x * 2 for x in xs if x % 2]


def dict_comprehension(xs):
    table = {x: str(x) for x in xs}
    return table


def set_comprehension(xs):
    return {x % 3 for x in xs}


def comprehension_in_a_call(xs):
    a = np.array([[x, x + 1] for x in xs])
    return a.sum(axis=0)


def two_fors(xs):
    return [(x, y) for x in xs for y in range(x) if y != 1]


def inner_loops(xs):
    out = []
    for x in xs:
        total = 0
        for y in range(10):
            if y > x:
                break
            total += y
        while total > 5:
            total -= 1
        out.append(total)
    return out


def collects_under_try_with_and_if(xs):
    out, bad = [], []
    for x in xs:
        try:
            with contextlib.suppress(KeyError):
                if x > 1:
                    out.append(6 // (x - 3))
                {}["k"]
        except ZeroDivisionError as error:
            bad.append((x, str(error)))
        finally:
            out.append("end")
    return out, bad


def functions_in_the_body(xs):
    out = []
    for x in xs:

        def double(v, by=2):
            return v * by * x

        out.append((double(3), sorted([3, 1, 2], key=lambda k: -k * x)))
    return out


def unpacks(pairs):
    out = {}
    for i, (name, *rest) in enumerate(pairs):
        out[name] = (i, rest)
    return out


def a_generator_is_gone_over(xs):
    out = []
    for x in (y + 1 for y in xs):
        out.append(x)
    return out


def code_around_the_loop(xs):
    scale = 3
    out = []
    before = sorted(locals())
    for x in xs:
        out.append(x * scale)
    # The loop variable does not exist after a divided loop.
    after = sorted(set(locals()) - {"x"})
    return out, before, after, sum(out)


def deletes_and_binds(xs):
    out = []
    for x in xs:
        a, b = x, x + 1
        if (c := a + b) > 3:
            del a
        out.append(c)
    return out


PATTERNS = [
    appends,
    extends,
    adds_to_a_set,
    sets_dict_keys,
    fills_an_array,
    fills_rows,
    sets_columns,
    sets_loc,
    groups,
    nested_items,
    totals,
    list_comprehension,
    dict_comprehension,
    set_comprehension,
    comprehension_in_a_call,
    two_fors,
    inner_loops,
    collects_under_try_with_and_if,
    functions_in_the_body,
    a_generator_is_gone_over,
    code_around_the_loop,
    deletes_and_binds,
]


@pytest.mark.parametrize("function", PATTERNS, ids=lambda f: f.__name__)
def test_an_accepted_loop_returns_what_the_function_does(function):
    same_as_direct(function, [1, 2, 3, 4, 5, 6, 7])


@pytest.mark.parametrize("function", PATTERNS, ids=lambda f: f.__name__)
def test_a_loop_over_one_item(function):
    same_as_direct(function, [2])


def test_the_loop_variable_is_unpacked_in_the_pass():
    same_as_direct(unpacks, [("a", 1, 2), ("b",), ("c", 3)])
    # The third item does not unpack: the first two are written first.
    answer, _, _ = same_as_direct(unpacks, [("a", 1), ("b", 2), 3])
    assert "TypeError" in answer


def test_log_calls_come_back_in_order(caplog):
    with caplog.at_level(logging.INFO, "tests.parallelize"):
        divided(logs, 3)([1, 2, 3, 4])
        came_back = [r.getMessage() for r in caplog.records if r.name == log.name]
        caplog.clear()
        logs([1, 2, 3, 4])
    assert came_back == [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("function", PATTERNS, ids=lambda f: f.__name__)
def test_a_loop_over_nothing_sends_nothing(function):
    def nothing_is_sent(function, argument_lists):
        raise AssertionError("a piece was sent")
        yield

    found = plan(function)
    given = found.run(([],), {}, 3, nothing_is_sent)
    assert repr(given) == repr(function([]))


# -- the names code in the function sees (review G, class 3) -----------------


def q_try(frames, limit):
    out = []
    for frame in frames:
        try:
            out.append(len(frame.query("a > @limit")))
        except Exception:
            out.append(-1)
    return out


def q_post_silent(frames, limit):
    sizes = []
    for frame in frames:
        sizes.append(len(frame))
    try:
        return sizes, len(frames[0].query("a > @limit"))
    except Exception:
        return sizes, None


def locals_pre_json(xs, alpha=0.5, beta=2):
    settings = {k: v for k, v in locals().items() if k != "xs"}
    out = []
    for x in xs:
        out.append(x * alpha)
    return out, settings


def vars_post(xs):
    scale = 2
    out = []
    for x in xs:
        out.append(x * scale)
    return "{scale} {out}".format(**vars())


def formats_locals(xs, unit="cm"):
    out = []
    for x in xs:
        out.append("%(x)s %(unit)s" % locals())
    return out


def evaluates(xs, by=3):
    out = []
    for x in xs:
        out.append(eval("x * by + THRESHOLD"))
    return out


def queries_a_global(frames):
    out = []
    for frame in frames:
        out.append(len(frame.query("a > @THRESHOLD")))
    return out


def test_code_that_reads_names_by_string():
    frames = [pd.DataFrame({"a": range(n)}) for n in (3, 4, 5)]
    assert same_as_direct(q_try, frames, 1)[0] == "[1, 2, 3]"
    same_as_direct(q_post_silent, frames, 1)
    same_as_direct(locals_pre_json, [1, 2])
    same_as_direct(vars_post, [1, 2])
    same_as_direct(formats_locals, [1, 2])
    same_as_direct(evaluates, [1, 2])
    assert same_as_direct(queries_a_global, frames)[0] == "[0, 1, 2]"


def test_a_word_in_a_string_need_not_be_a_variable_that_can_be_sent(tmp_path):
    def f(xs, file):
        out = []
        for x in xs:
            out.append(f"file {x}")
        return out

    with open(tmp_path / "f", "w") as handle:
        assert divided(f, 2)([1, 2], handle) == ["file 1", "file 2"]


# -- variables of an enclosing function ---------------------------------------


def test_a_variable_the_body_only_reads_may_come_from_outside():
    def make(scale):
        calls = []

        def f(xs):
            out = []
            for x in xs:
                out.append(x * scale)
            calls.append(len(out))
            return out

        def rescale(value):
            nonlocal scale
            scale = value

        return f, rescale, calls

    f, rescale, calls = make(2)
    run = divided(f, 2)
    assert run([1, 2, 3]) == [2, 4, 6]
    # The function around the loop has the real variables, not copies.
    rescale(10)
    assert run([1, 2, 3]) == [10, 20, 30]
    assert calls == [3, 3]


def test_a_variable_from_outside_that_the_loop_sets_is_refused():
    count = 0

    def adds(xs):
        nonlocal count
        for x in xs:
            count += x
        return count

    with pytest.raises(LoopError, match="`count`, a variable from outside"):
        plan(adds)
    assert count == 0


def test_a_method_and_its_private_names():
    class Model:
        def __init__(self):
            self.__weight = 3

        def scores(self, xs):
            out = []
            for x in xs:
                out.append(x * self.__weight)
            return out

    assert divided(Model.scores, 2)(Model(), [1, 2]) == [3, 6]


# -- shapes that are refused, with their messages ------------------------------


def refusal(source):
    """The message for ``source``, whose function is ``f``."""
    module = types.ModuleType("written_here")
    lines = source.strip("\n")
    import linecache

    name = f"<written here {abs(hash(lines))}>"
    linecache.cache[name] = (len(lines), None, (lines + "\n").splitlines(True), name)
    exec(compile(lines, name, "exec"), module.__dict__)
    with pytest.raises(LoopError) as error:
        plan(module.f)
    message = str(error.value)
    # The cell or file is named, and the message ends as a sentence.
    assert message.startswith("f") and message.endswith(".")
    return message


REFUSED = {
    "no loop": ("def f(xs):\n    return sum(xs)", "there is no loop to divide"),
    "a loop under if": (
        "def f(xs):\n    if xs:\n        for x in xs:\n            print(x)",
        "there is no loop to divide",
    ),
    "break": (
        "def f(xs):\n    for x in xs:\n        if x: break\n        print(x)",
        "line 3: `break` ends the loop early",
    ),
    "return": (
        "def f(xs):\n    for x in xs:\n        return x",
        "line 3: `return` inside the loop",
    ),
    "else": (
        "def f(xs):\n    for x in xs:\n        print(x)\n    else:\n        print()",
        "line 2: the loop has an `else`",
    ),
    "yield": ("def f(xs):\n    for x in xs:\n        yield x", "is a generator"),
    "async": (
        "async def f(xs):\n    for x in xs:\n        print(x)",
        "an async function",
    ),
    "a carried name": (
        "def f(xs):\n    n = 0\n    out = []\n    for x in xs:\n"
        "        n = n + x\n        out.append(n)\n    return out",
        "line 5: `n` is read before this pass gives it a value",
    ),
    "a name carried through a branch": (
        "def f(xs):\n    out = []\n    for x in xs:\n        if False:\n"
        "            last = 0\n        else:\n            out.append(last)\n"
        "        last = x\n    return out",
        "`last` is read before",
    ),
    "a collector read by a method": (
        "def f(xs):\n    out = []\n    for x in xs:\n        out.append(len(out))\n"
        "    return out",
        "line 4: the loop reads `out` and also collects into it",
    ),
    "a collector read by its key": (
        "def f(xs):\n    d = {}\n    for x in xs:\n        d[x] = d.get(x, 0) + 1\n"
        "    return d",
        "the loop reads `d` and also collects into it",
    ),
    "a total read in the pass": (
        "def f(xs):\n    t = 0\n    for x in xs:\n        t += x\n        print(t)\n"
        "    return t",
        "the loop reads `t`",
    ),
    "the loop variable used after the loop": (
        "def f(xs):\n    for x in xs:\n        print(x)\n    return x",
        "`x` is set inside the loop and read outside it",
    ),
    "a name of the body used after the loop": (
        "def f(xs):\n    for x in xs:\n        y = x\n    return y",
        "`y` is set inside the loop and read outside it",
    ),
    "a global that is set": (
        "def f(xs):\n    global N\n    for x in xs:\n        N = x",
        "the loop sets `N`, a variable from outside the function",
    ),
    "an attribute that is set": (
        "def f(xs, m):\n    for x in xs:\n        m.n = x",
        "the loop changes `m.n`",
    ),
    "a list of an attribute": (
        "def f(xs, m):\n    for x in xs:\n        m.out.append(x)",
        "collects into an attribute of `m`",
    ),
    "an item that is deleted": (
        "def f(xs, d):\n    for x in xs:\n        del d[x]",
        "the loop changes `d[x]`",
    ),
    "a loop that adds to what it goes over": (
        "def f(xs):\n    for x in xs:\n        xs.append(x)",
        "the loop goes over `xs` and adds to it",
    ),
    "super() in the body": (
        "class A:\n    def f(self, xs):\n        for x in xs:\n"
        "            print(super().__repr__())\nf = A.f",
        "`super` cannot be used inside the loop",
    ),
    "a target that is not a name": (
        "def f(xs, d):\n    for d['k'] in xs:\n        print(d)",
        "Use a plain name",
    ),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_refused_loop_says_what_to_change(case):
    source, expected = REFUSED[case]
    message = refusal(source)
    assert expected in message
    print(message)


def test_a_result_computed_from_its_own_element_says_where_to_write_it():
    message = refusal(
        "def f(rows):\n    for i in range(len(rows)):\n        rows[i] = rows[i] / 2"
    )
    assert "the loop reads `rows` and also collects into it" in message
    assert "new" in message and "list" in message


def test_the_error_is_raised_when_the_decorator_runs():
    with pytest.raises(LoopError, match="there is no loop"):

        @cluster(parallel=True)
        def f(x):
            return x


def test_without_source_there_is_nothing_to_read():
    space = {}
    exec("def f(xs):\n    return [x for x in xs]", space)
    with pytest.raises(LoopError, match="Python has no source for it"):
        plan(space["f"])
    with pytest.raises(LoopError, match="written with `def`"):
        plan(lambda xs: [x for x in xs])
    with pytest.raises(LoopError, match="written with `def`"):
        plan(print)


def test_a_file_edited_since_it_was_imported(tmp_path, monkeypatch):
    import importlib

    path = tmp_path / "edited_since.py"
    path.write_text("def f(xs):\n    return [x + 1 for x in xs]\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("edited_since")
    path.write_text("def f(xs):\n    return [x + 200 for x in xs]\n")
    with pytest.raises(LoopError, match="edited since it was imported"):
        plan(module.f)


def test_another_decorator_in_between():
    import functools

    def twice(function):
        @functools.wraps(function)
        def wrapper(*args):
            return function(*args) * 2

        return wrapper

    @twice
    def f(xs):
        return [x for x in xs]

    with pytest.raises(LoopError, match="directly above `def`"):
        plan(f)


# -- explain -------------------------------------------------------------------


def test_explain_says_what_is_brought_back_and_what_a_pass_is_given():
    said = explain(totals)
    print(said)
    line = totals.__code__.co_firstlineno + 2
    assert f"the loop at line {line} can be divided" in said
    assert "total += x * 0.1" in said and "count[x % 2] += 1" in said
    assert re.search("nothing but the item", said)
    assert "independent" in said


def test_explain_takes_the_decorated_function_and_gives_the_reason():
    assert "can be divided" in explain(cluster(parallel=True)(appends))
    assert "THRESHOLD" in explain(evaluates) and "by" in explain(evaluates)

    @cluster(cores=1)
    def f(xs):
        n = 0
        for x in xs:
            n = n + x
        return n

    said = explain(f)
    assert said.startswith("The loop cannot be divided.") and "`n`" in said
