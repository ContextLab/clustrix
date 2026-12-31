"""Which writes a divided loop makes after it, and that they come out the same.

Invariant P (clustrix/AGENTS.md): a write is made after the loop only onto an
exact type through a listed operation, so that making it later runs no code
the loop's other calls could have seen the effect of. Each loop here runs in
two interpreters, directly and through ``@cluster``.
"""

import pytest

from tests.property.differential import run_cases
from tests.property.loop_corpus import Loop, as_case

XS = "ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)\nobserve = lambda: None\n"

#: Loops whose collectors are all listed: each divides, and agrees.
DIVIDED = {
    "nested_containers": """
from collections import Counter, OrderedDict, defaultdict, deque

def f(xs):
    groups, counts, seen = defaultdict(list), Counter(), set()
    deep = defaultdict(lambda: defaultdict(list))
    last, ordered, rows = deque(maxlen=3), OrderedDict(), {}
    for x in xs:
        groups[x % 3].append(x)
        deep[x % 2][x % 3].append(x)
        counts[x % 3] += 1
        counts.update({"n": x})
        seen.add((x % 4, "k"))
        last.append(x)
        ordered[-x] = x
        rows[x] = []
        rows[x].append(x * 2)
        rows[x].extend([x * 3, 1])
    return (dict(groups), {k: dict(v) for k, v in deep.items()}, counts,
            sorted(seen), list(last), list(ordered.items()), rows)
""",
    "numbers_and_text": """
from decimal import Decimal
from fractions import Fraction

def f(xs):
    total, text, part, exact, rows = 0.1, "", Fraction(0), Decimal(0), []
    for x in xs:
        total += x / 3
        text = text + str(x)
        part += Fraction(1, x)
        exact += Decimal(x) / 7
        rows += [x, None]
    return total, text, part, exact, rows
""",
    "a_plain_object_s_list": """
class Run:
    def __init__(self):
        self.losses, self.total, self.best = [], 0, None

class Slotted:
    __slots__ = ("seen",)

def f(xs):
    run, slotted = Run(), Slotted()
    slotted.seen = set()
    for x in xs:
        run.losses.append(x * 0.5)
        run.total += x
        run.best = x
        slotted.seen.add(x)
    return run.losses, run.total, run.best, sorted(slotted.seen)
""",
    "keys_of_a_dataclass": """
from dataclasses import dataclass

@dataclass(frozen=True)
class Key:
    a: int
    b: str

def f(xs):
    found, seen = {}, set()
    for x in xs:
        found[Key(x % 3, "k")] = x
        seen.add(Key(x % 2, "s"))
    return sorted((k.a, v) for k, v in found.items()), len(seen)
""",
}

NUMPY = {
    "arrays": """
import numpy as np

def f(xs):
    a, b, total = np.zeros(9), np.zeros((9, 3)), np.zeros(2)
    objects = np.empty(9, dtype=object)
    for x in xs:
        a[x] = x / 3
        b[x, 1:] = np.ones(2) * x
        b[x][0] = -x
        total += np.array([x, 1.0])
        objects[x] = {"x": x}
    return a.tolist(), b.tolist(), total.tolist(), objects.tolist()
""",
}

TORCH = {
    "tensors": """
import torch

def f(xs):
    a, total = torch.zeros(9), torch.zeros(2)
    for x in xs:
        a[x] = x / 3
        total += torch.tensor([float(x), 1.0])
    return a.tolist(), total.tolist()
""",
}

#: What a write to a frame's column warns of, seen where it is made.
SEEN = """
import warnings
import pandas as pd
SEEN = []
warnings.simplefilter("always")
warnings.showwarning = lambda m, c, f, line, *a: SEEN.append(
    (c.__name__, str(m), line)
)
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
observe = lambda: list(SEEN)

def shown(df):
    return (list(df.columns), [str(t) for t in df.dtypes], list(df.index),
            [list(map(str, df.iloc[:, at])) for at in range(df.shape[1])])
"""

FRAMES = {
    "new_and_existing_columns": """
def f(xs):
    df = pd.DataFrame({"c1": [1, 2, 3], "c2": [4, 5, 6]})
    for x in xs:
        df["c%d" % (x % 4)] = [x, x * 2, x * 3]
    return shown(df)
""",
    "aligned_to_the_index": """
def f(xs):
    df = pd.DataFrame({"a": [1, 2, 3]}, index=[2, 0, 1])
    for x in xs:
        df[x] = pd.Series([x, x + 1, x + 2], index=[0, 1, 5])
    return shown(df)
""",
    "duplicate_column_names": """
def f(xs):
    df = pd.DataFrame([[1, 2, 3], [4, 5, 6]], columns=["a", "a", "b"])
    for x in xs:
        df["a"] = [x, -x]
        df["b"] = float(x)
    return shown(df)
""",
    "dtype_changes": """
def f(xs):
    df = pd.DataFrame({"a": [1, 2]})
    for x in xs:
        df["a"] = ["s%d" % x, None] if x % 2 else [x / 2, 1.5]
        df["when"] = pd.Timestamp(2020, 1, x)
        df[("t", x)] = [x > 3, x > 4]
    return shown(df)
""",
    "a_wrong_length": """
KEPT = pd.DataFrame({"a": [1, 2, 3]})

def f(xs):
    df = pd.DataFrame({"a": [1, 2, 3]})
    HELD.append(df)
    for x in xs:
        df["c%d" % x] = list(range(3 if x < 6 else 2))
    return shown(df)

HELD = []
observe = lambda: [shown(df) for df in HELD]
""",
    "a_frame_with_no_rows": """
def f(xs):
    df = pd.DataFrame()
    for x in xs:
        df["c%d" % x] = [x, x + 1]
    return shown(df)
""",
    "a_fragmented_frame_warns": """
PIECES = pd.concat([pd.DataFrame({"c%d" % i: [i]}) for i in range(103)], axis=1)

def f(xs):
    df = PIECES.copy(deep=False)
    for x in xs:
        df["new%d" % x] = [x]
    return shown(df)
""",
    "a_slice_of_another_frame_warns": """
def f(xs):
    whole = pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6]})
    df = whole[whole["a"] > 1]
    for x in xs:
        df["b"] = [x, x + 1]
    return shown(df)
""",
}

#: Loops with a write whose later making would run code no check has read, or
#: change something other than the collector: each runs in order.
IN_ORDER = {
    "a_list_s_subclass": """
class Log(list):
    def append(self, x):
        super().append((len(self), x))

def f(xs):
    out = Log()
    for x in xs:
        out.append(x)
    return list(out)
""",
    "a_method_of_its_own": """
class Results:
    def __init__(self):
        self.rows = []
    def add(self, x):
        self.rows.append(x)

def f(xs):
    results = Results()
    for x in xs:
        results.add(x)
    return results.rows
""",
    "a_list_the_class_holds": """
class Shared:
    rows = []

def f(xs):
    a, b, seen = Shared(), Shared(), []
    for x in xs:
        a.rows.append(x)
        seen.append(len(b.rows))
    return seen
""",
    "a_key_that_counts_its_hashes": """
COUNT = [0]

class Key:
    def __init__(self, v):
        self.v = v
    def __hash__(self):
        COUNT.append(self.v)
        return hash(self.v)
    def __eq__(self, other):
        return self.v == other.v

def f(xs):
    found, seen = {}, []
    for x in xs:
        found[Key(x)] = x
        seen.append(len(COUNT))
    return seen, len(found)
""",
    "a_number_that_counts_its_sums": """
COUNT = [0]

class Metres:
    def __init__(self, v):
        self.v = v
    def __radd__(self, other):
        COUNT.append(self.v)
        return other + self.v

def f(xs):
    total, seen = 0, []
    for x in xs:
        total += Metres(x)
        seen.append(len(COUNT))
    return total, seen
""",
    "a_factory_that_counts": """
from collections import defaultdict
COUNT = [0]

def made():
    COUNT.append(1)
    return []

def f(xs):
    groups, seen = defaultdict(made), []
    for x in xs:
        groups[x].append(x)
        seen.append(len(COUNT))
    return dict(groups), seen
""",
    "a_value_written_into_later": """
COUNT = [0]

class Row:
    def append(self, x):
        COUNT.append(x)

def f(xs):
    rows, seen = {}, []
    for x in xs:
        rows[x] = Row()
        rows[x].append(x)
        seen.append(len(COUNT))
    return len(rows), seen
""",
    "a_handler_that_counts": """
import logging
COUNT = [0]

class Counts(logging.Handler):
    def emit(self, record):
        COUNT.append(record.msg)

LOG = logging.getLogger("cx.collectors")
LOG.setLevel(logging.INFO)
LOG.addHandler(Counts())

def f(xs):
    log, seen = LOG, []
    for x in xs:
        log.info(x)
        seen.append(len(COUNT))
    return seen
""",
}


def outcomes(loops, prefix=""):
    cases = [
        as_case(Loop(name, prefix + source, True, "-"))
        for name, source in loops.items()
    ]
    return {found.case.route: found for found in run_cases(cases, shards=2)}


def agree(found):
    print("direct: ", found.direct)
    print("divided:", found.divided)
    print("said:   ", found.said)
    assert not found.direct.startswith("harness error"), found.direct
    assert found.divided == found.direct
    assert not found.differs, found.shares


@pytest.fixture(scope="module")
def listed():
    return outcomes(DIVIDED, XS)


@pytest.mark.parametrize("name", DIVIDED)
def test_a_loop_that_collects_into_listed_types_divides(name, listed):
    agree(listed[name])
    assert "raised" not in listed[name].direct
    assert not listed[name].fell_back


@pytest.mark.parametrize(
    "library, loops", [("numpy", NUMPY), ("torch", TORCH)], ids=["numpy", "torch"]
)
def test_a_loop_that_fills_an_array_divides(library, loops):
    pytest.importorskip(library)
    for found in outcomes(loops, XS).values():
        agree(found)
        assert "raised" not in found.direct
        assert not found.fell_back


@pytest.fixture(scope="module")
def framed():
    pytest.importorskip("pandas")
    return outcomes(FRAMES, SEEN)


@pytest.mark.parametrize("name", FRAMES)
def test_a_frame_s_columns_are_written_as_a_direct_call_writes_them(name, framed):
    found = framed[name]
    agree(found)
    if name == "a_wrong_length":
        # The same error, and the same columns written before it.
        assert "ValueError" in found.direct and "'c5'" in found.direct
        assert "'c6'" not in found.direct
        return
    assert "raised" not in found.direct
    assert not found.fell_back
    if name == "a_fragmented_frame_warns":
        assert "PerformanceWarning" in found.direct


@pytest.fixture(scope="module")
def unlisted():
    return outcomes(IN_ORDER, XS)


@pytest.mark.parametrize("name", IN_ORDER)
def test_a_write_that_would_run_other_code_later_keeps_the_loop_in_order(
    name, unlisted
):
    agree(unlisted[name])
    assert "raised" not in unlisted[name].direct
    assert unlisted[name].fell_back


def test_a_frame_s_key_that_is_not_a_label_keeps_the_loop_in_order():
    pytest.importorskip("pandas")
    found = outcomes(
        {"a_mask": """
def f(xs):
    df = pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6]})
    for x in xs:
        df[["a", "b"]] = x
    return shown(df)
"""},
        SEEN,
    )["a_mask"]
    agree(found)
    assert found.fell_back


KEY_THAT_COUNTS = """
import os
HASHED = []
class Key:
    def __init__(self, v):
        self.v = v
    def __hash__(self):
        HASHED.append(1)
        return 7
    def __eq__(self, other):
        return self.v == other.v
def note(x):
    with open("ran_%s.log" % __name__, "a") as log:
        log.write("%d\\n" % x)
    return x
def f():
    out = {}
    for x in range(8):
        out[KEY] = note(x)
    return list(out.values())
ARGS = lambda: ()
observe = lambda: sorted(open("ran_%s.log" % __name__).read().split())
"""


def test_a_key_s_own_code_is_found_before_a_loop_with_effects_runs():
    """A key whose ``__hash__`` does more than compute keeps the loop in
    order. Found only in what the pieces logged, the lines they wrote to a
    file were there twice."""
    found = outcomes({"counts": KEY_THAT_COUNTS.replace("KEY]", "Key(x)]")})["counts"]
    agree(found)
    assert found.fell_back
    assert "after the loop had been run in pieces" not in str(found.said)


def test_a_class_the_loop_does_not_use_does_not_keep_it_in_order():
    found = outcomes({"unused": KEY_THAT_COUNTS.replace("KEY]", "x]")})["unused"]
    agree(found)
    assert not found.fell_back
