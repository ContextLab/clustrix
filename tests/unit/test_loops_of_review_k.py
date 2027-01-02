"""Loops that the fourth review found to differ, by cause.

Each is run as it is and divided, and the two are compared; or it breaks a rule,
and has to be refused.
"""

import array
import asyncio
import collections
import contextlib
import dataclasses
import datetime
import importlib
import inspect
import io
import itertools
import logging
import subprocess
import sys
import threading
import warnings

import numpy as np
import pandas as pd
import pytest
import scipy.sparse

import clustrix.loop_workers
from clustrix import cluster
from clustrix.config import configure
from clustrix.parallelize import LoopError
from tests.unit.loop_outcomes import refused, same


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    configure(cluster_type="local", cluster_host=None)
    for name in clustrix.loop_workers.THREAD_COUNT_VARIABLES:
        monkeypatch.setenv(name, "1")


@pytest.fixture(autouse=True, scope="module")
def no_workers_left():
    yield
    clustrix.loop_workers._close_shared_pool()


def same_script(tmp_path, source, *options):
    """Run a script whose functions are marked ``@mark``, as they are and
    divided; what it prints has to agree. Returns that."""
    marks = (
        "def mark(function): return function\n",
        "from clustrix import cluster; mark = cluster(parallel=True, cores=2)\n",
    )
    shown = []
    for mark in marks:
        script = tmp_path / "script.py"
        script.write_text(mark + source)
        done = subprocess.run(
            [sys.executable, *options, str(script)], capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        shown.append((done.stdout, done.stderr))
    assert shown[1] == shown[0]
    return shown[0][0]


# --------------------------------------------------------------------------
# 1. Tensors arrive as they were
# --------------------------------------------------------------------------


def _flattens(tensor):
    try:
        tensor.view(-1)
    except RuntimeError:
        return False
    return True


def _layout(tensor):
    return [
        tensor.tolist(),
        str(tensor.dtype),
        tensor.is_contiguous(),
        tensor.is_conj(),
        tensor.is_neg(),
        tensor.is_leaf,
        tensor.requires_grad,
        _flattens(tensor),
    ]


TENSORS = {
    "owned": lambda t: t.arange(12.0).reshape(3, 4).T.clone(),
    "row": lambda t: t.arange(60.0).reshape(5, 12)[2],
    "column": lambda t: t.arange(60.0).reshape(5, 12)[:, 3],
    "part": lambda t: t.arange(60.0).reshape(5, 12)[1:4, 2:5],
    "steps": lambda t: t.arange(60.0).reshape(5, 12)[::2, ::3],
    "expanded": lambda t: t.ones(3, 1).expand(3, 4),
    "windows": lambda t: t.arange(6.0).unfold(0, 3, 1),
    "empty": lambda t: t.empty(0, 3),
    "number": lambda t: t.arange(4.0)[1],
    "conjugate": lambda t: t.tensor([1 + 2j, 3 - 4j]).conj(),
    "imaginary": lambda t: t.tensor([1 + 2j, 3 - 4j]).conj().imag,
    "bytes": lambda t: t.arange(6, dtype=t.int8).reshape(2, 3).T,
    "half": lambda t: t.ones(3, dtype=t.bfloat16),
    "channels": lambda t: t.ones(2, 3, 4, 5).to(memory_format=t.channels_last),
    "leaf": lambda t: t.ones(2, requires_grad=True),
}


@pytest.mark.parametrize("kind", TENSORS)
def test_a_tensor_keeps_its_layout(kind):
    torch = pytest.importorskip("torch")

    def both_ways(given, n):
        out = []
        for i in range(n):
            out.append((given, _layout(given)))
        return [(_layout(value), seen) for value, seen in out]

    def as_item(items):
        out = []
        for value in items:
            out.append(_layout(value))
        return out

    given = TENSORS[kind](torch)
    found = same(both_ways, lambda: (given, 2))
    assert found[1][1] == found[1][2], found
    same(as_item, lambda: ((TENSORS[kind](torch) for _ in range(3)),))


def test_a_view_that_fails_in_the_second_pass():
    torch = pytest.importorskip("torch")

    def stride(n, out):
        a = torch.arange(12.0).reshape(3, 4).T.clone()
        for i in range(n):
            out.append(i)
            if i == 1:
                a.view(-1)
        return out

    assert same(stride, lambda: (4, []))[0] is RuntimeError


def test_a_tensor_that_comes_back_can_be_resized():
    torch = pytest.importorskip("torch")

    def after_resize(n):
        out = []
        for i in range(n):
            out.append(torch.ones(2) * i)
        return [value.resize_(1).sum().item() for value in out]

    def in_the_pass(given, n):
        out = []
        for i in range(n):
            out.append(given.clone().resize_(3).shape[0])
        return out

    same(after_resize)
    same(in_the_pass, lambda: (torch.ones(2), 3))


def test_a_row_does_not_send_its_table():
    torch = pytest.importorskip("torch")
    piece = importlib.import_module("clustrix.parallelize")._PIECE
    table = torch.ones(1000, 1000)
    for part in (table[3], table[:, 3], table[:, 2:4]):
        sent = piece.sent(part, piece.Carried(in_caller=True))
        assert len(sent) < 20_000, part.shape


def test_a_tensor_with_a_history_is_not_sent():
    torch = pytest.importorskip("torch")

    def captured(n):
        weight = torch.tensor(2.0, requires_grad=True)
        square = weight * weight
        out = []
        for i in range(n):
            out.append((square + i).item())
        return out

    def items(rows):
        out = []
        for row in rows:
            out.append(row.sum().item())
        return out

    def detached(n):
        weight = torch.tensor(2.0, requires_grad=True)
        square = (weight * weight).detach()
        out = []
        for i in range(n):
            out.append((square + i).item())
        return out

    weight = torch.ones(3, 2, requires_grad=True)
    refused(captured, 3, match="`square`.*part of an autograd graph.*detach")
    refused(items, weight * 2, match="an item .*part of an autograd graph")
    same(detached)


# --------------------------------------------------------------------------
# 2. A list takes what iterating gives, at that moment
# --------------------------------------------------------------------------

RECORD = [("x", int)]
STARTS = {
    "list": lambda: [0, 0],
    "deque": lambda: collections.deque([1]),
    "bytes": bytearray,
    "array": lambda: np.zeros(2, int),
}


@pytest.mark.parametrize("start", STARTS)
@pytest.mark.parametrize("how", ["numbers", "bytes", "array"])
def test_a_memoryview_is_added(start, how):
    def added(n, out):
        for i in range(n):
            if how == "numbers":
                part = memoryview(np.array([i + 1, 10]))
            elif how == "bytes":
                part = memoryview(bytes([i + 1, 10]))
            else:
                part = memoryview(array.array("l", [i + 1, 10]))
            out += part
        return out

    assert type(STARTS[start]()).__name__ in str(
        same(added, lambda: (4, STARTS[start]()))
    )


def test_a_record_that_changes_after_it_was_added():
    def extended(n):
        out = []
        for i in range(n):
            record = np.zeros(1, dtype=RECORD)
            record["x"] = i
            out.extend(record)
            record["x"] += 10
        return [int(v["x"]) for v in out]

    def into_a_slice(n):
        out = [0] * n
        for i in range(n):
            record = np.zeros(1, dtype=RECORD)
            record["x"] = i
            out[i : i + 1] = record
            record["x"] += 10
        return [int(v["x"]) for v in out]

    def through_an_iterator(n):
        out = []
        for i in range(n):
            record = np.rec.array([(i,)], dtype=RECORD)
            out += iter(record)
            record.x += 10
        return [int(v["x"]) for v in out]

    assert same(extended) == ["list", 10, 11, 12, 13]
    same(into_a_slice)
    same(through_an_iterator)


@pytest.mark.parametrize("kind", ["csr_array", "csr_matrix"])
def test_rows_of_a_sparse_matrix(kind):
    sparse = pytest.importorskip("scipy.sparse")

    def rows(n):
        out = []
        for i in range(n):
            matrix = getattr(sparse, kind)([[i, i + 1]])
            out.extend(matrix)
            matrix.data[:] = -1
        return [row.toarray() for row in out]

    same(rows)


def test_rows_of_a_tensor_or_an_array_whose_shape_changes():
    torch = pytest.importorskip("torch")

    def transposed(n):
        out = []
        for i in range(n):
            table = torch.ones(2, 3) * i
            out.extend(table)
            table.t_()
        return out

    def scaled(n):
        out = []
        for i in range(n):
            table = torch.ones(2, 3) * i
            out += table
            table.mul_(2)
        return out

    def resized(n):
        out = []
        for i in range(n):
            table = np.ones((2, 2)) * i
            out.extend(table)
            table.resize(4, refcheck=False)
        return out

    for function in (transposed, scaled, resized):
        assert len(same(function)) == 9


def test_a_value_without_elements_is_an_error_in_the_pass():
    torch = pytest.importorskip("torch")

    def caught(n):
        out = []
        for i in range(n):
            try:
                out.extend(torch.tensor(i))
            except TypeError:
                out.append(i)
        return out

    assert same(caught) == ["list", 0, 1, 2, 3]


def test_the_items_of_a_dict_that_is_cleared():
    def items(n):
        out = []
        for i in range(n):
            found = {i: []}
            out += found.items()
            found[i].append(i)
            found.clear()
        return out

    same(items)


def test_a_row_of_objects():
    def rows(n):
        table = np.empty((n, 2), object)
        for i in range(n):
            row = [i, "text"]
            table[i, :] = row
            row[0] = -1
        return table

    same(rows)


class NoNumber:
    def __index__(self):
        return self.missing


def test_an_index_that_is_no_number():
    """Each kind of container says so with an error of its own."""

    def write(out, n):
        for i in range(n):
            out[NoNumber()] = i

    assert same(write, lambda: (np.zeros(3), 2))[0] is IndexError
    assert same(write, lambda: ([1, 2], 2))[0] is AttributeError


def test_true_is_not_the_second_place_of_an_array():
    def write(n):
        out = np.empty(n, object)
        for i in range(n):
            out[bool(i)] = {i}
            out[bool(i)].add(3)
        return out

    refused(write, 1, match="may change an object that the same pass has stored")


# --------------------------------------------------------------------------
# 3. An item is as it was when it was yielded
# --------------------------------------------------------------------------


def test_functions_that_are_yielded():
    """One is changed before each yield; the other is made for each."""

    def one(n):
        def jobs():
            def score(x):
                return x

            for j in range(n):
                score.gain = j
                score.__name__ = f"score{j}"
                score.__annotations__["x"] = j
                yield score

        return [(u.gain, u.__name__, u.__annotations__["x"], u(3)) for u in jobs()]

    def each(n):
        def jobs():
            for i in range(n):

                def transform(x: float, *, by: int = i) -> float:
                    "Adds."
                    return x + i

                transform.itself = transform
                yield transform

        return [
            (*sorted(f.__annotations__), f.__doc__, f.__qualname__, f(1))
            + (f.__kwdefaults__["by"], f.itself is f)
            for f in jobs()
        ]

    same(one)
    same(each)


def test_one_group_twice_in_an_item():
    def both(text):
        pairs = ((g, g) for _, g in itertools.groupby(text))
        return [(a is b, list(a), list(b)) for a, b in pairs]

    def first(text):
        pairs = ((g, g) for _, g in itertools.groupby(text))
        return [(next(a), list(b)) for a, b in pairs]

    same(both, lambda: ("aabb",))
    same(first, lambda: ("aabbb",))


def test_groups_that_are_mapped():
    def built_in(text):
        groups = ((k, map(ord, g)) for k, g in itertools.groupby(text))
        return [sum(g) for _, g in groups]

    def of_a_dict(text):
        weight = {"a": 1, "b": 2, "c": 3}
        groups = (map(weight.get, g) for _, g in itertools.groupby(text))
        return [sum(g) for g in groups]

    def with_a_variable(text):
        weight = {"a": 1, "b": 2, "c": 3}
        groups = (map(lambda c: weight[c], g) for _, g in itertools.groupby(text))
        return [sum(g) for g in groups]

    def shared(text):
        letters = iter(text)
        return [next(x) for x, _ in ((letters, i) for i in range(3))]

    for function in (built_in, of_a_dict, with_a_variable):
        same(function, lambda: ("aabbbc",))
    refused(shared, "abcd", match="changes an item the loop goes over")


def _table(cells):
    return pd.DataFrame({"key": ["a", "a", "b"], "cell": cells})


CELLS = {
    "dates": lambda: [datetime.date(2020, 1, day) for day in (1, 2, 3)],
    "lists": lambda: [[1], [2], [3]],
}


@pytest.mark.parametrize("cells", CELLS)
def test_a_pass_may_change_its_own_group_or_row(cells):
    def groups(table):
        out = []
        for _, group in table.groupby("key"):
            group["z"] = 1
            out.append((len(group), int(group.z.sum())))
        return out

    def rows(table):
        out = []
        for number, row in table.iterrows():
            row["z"] = number
            out.append(len(row))
        return out

    same(groups, lambda: (_table(CELLS[cells]()),))
    if pd.__version__ >= "3":
        same(rows, lambda: (_table(CELLS[cells]()),))
    else:  # a row can be a view of the table, and does not say whether it is
        refused(rows, _table(CELLS[cells]()), match="changes an item")


def test_a_list_in_a_cell_is_in_the_table_too():
    def groups(table):
        for _, group in table.groupby("key"):
            group.cell.iloc[0].append(5)

    def rows(table):
        for _, row in table.iterrows():
            row["cell"].append(5)

    def tuples(table):
        for row in table.itertuples():
            row.cell.append(5)

    for function in (groups, rows, tuples):
        refused(function, _table([[1], [2], [3]]), match=r"an item .* \(a \w+\)")


# --------------------------------------------------------------------------
# 4. Classes and functions of the program stay what they are
# --------------------------------------------------------------------------

OWN_CLASSES = """
import abc, collections

class Model:
    registry = {}
    def __init_subclass__(cls):
        Model.registry[cls.__name__] = cls
    def __init__(self, slope):
        self.slope = slope

class Linear(Model):
    def predict(self, x):
        return self.slope * x

SETTINGS = {"scale": 1}
LOG = []

class Simulation:
    settings = SETTINGS
    log = LOG
    def __init__(self, x):
        self.x = x
    def value(self):
        return self.x * SETTINGS["scale"] * self.settings["scale"]

class Shape(abc.ABC):
    @abc.abstractmethod
    def area(self): ...

class Square(Shape):
    def area(self):
        return 1

@mark
def fitted(n):
    out = []
    for slope in range(n):
        out.append(Linear(slope))
    return out

@mark
def simulated(n):
    out = []
    for x in range(n):
        out.append(Simulation(x))
    return out

@mark
def squares(n):
    out = []
    for _ in range(n):
        out.append(Square())
    return out

@mark
def counted(n):
    out = collections.Counter()
    for i in range(n):
        out[Linear] += i
    return out

if __name__ == "__main__":
    models = fitted(3)
    print(Model.registry["Linear"] is Linear, type(models[2]) is Linear)
    print(Model.registry["Linear"](3).predict(2), models[2].predict(2))
    runs = simulated(3)
    SETTINGS["scale"] = 10
    LOG.append("done")
    print([run.value() for run in runs], runs[0].log, Simulation(5).value())
    print(all(isinstance(s, Shape) and type(s) is Square for s in squares(2)))
    print(counted(4)[Linear])
"""


def test_a_class_of_the_script_is_not_filled_again(tmp_path):
    shown = same_script(tmp_path, OWN_CLASSES)
    assert shown.splitlines()[2] == "[0, 100, 200] ['done'] 500"


OWN_FUNCTIONS = """
SCALE = 2

def helper(x):
    return x * SCALE

@mark
def made(n):
    out = []
    for i in range(n):
        class Step:
            number = i
            def value(self):
                return helper(1) + self.number
        out.append((lambda x, i=i: helper(x) + SCALE + i, Step()))
    return out

if __name__ == "__main__":
    found = made(3)
    SCALE = 10
    print([(f(1), step.value()) for f, step in found])
    print([f.__globals__ is globals() for f, _ in found], found[0][0].__qualname__)
    print(type(found[0][1]).__qualname__)
"""


def test_a_function_made_in_a_pass_reads_the_globals_of_the_script(tmp_path):
    shown = same_script(tmp_path, OWN_FUNCTIONS)
    assert shown.startswith("[(20, 10), (21, 11), (22, 12)]")


KINDS = """
import enum, typing

class Point(typing.NamedTuple):
    x: int
    y: float = 2.0

class Settings(dict):
    __getattr__ = dict.__getitem__

class Planet(enum.Enum):
    EARTH = (5, 1)
    MARS = (6, 2)
    HOME = (5, 1)
    def __init__(self, mass, moons):
        self.mass = mass
        self.moons = moons

class Labelled(enum.Enum):
    def __new__(cls, value, label):
        made = object.__new__(cls)
        made._value_ = value
        made.label = label
        return made
    ONE = 1, "one"
    TWO = 2, "two"

class Weight(float, enum.Enum):
    LIGHT = 1.5

DEFAULTS = Settings(rate=4)

@mark
def points(n):
    out = []
    for i in range(n):
        out.append(Point(i))
    return out

@mark
def rates(configs):
    out = []
    for config in configs:
        out.append(config.rate * 2 + DEFAULTS.rate)
    return out

@mark
def members(n):
    out = []
    for _ in range(n):
        two = Labelled(2)
        out.append((Planet.MARS.moons, Planet.HOME.mass, two.label, Planet.HOME))
        out.append(Weight.LIGHT * 2)
    return out

if __name__ == "__main__":
    found = points(3)
    print(found, type(found[0]) is Point, found[1]._asdict(), found[1].x)
    print(rates([Settings(rate=1), Settings(rate=2)]))
    found = members(2)
    print(found, found[0][3] is Planet.EARTH, list(Planet.__members__))
"""


def test_named_tuples_enums_and_dicts_with_attributes(tmp_path):
    same_script(tmp_path, KINDS)


# --------------------------------------------------------------------------
# 7. Checks that missed, or that spoke where nothing was wrong
# --------------------------------------------------------------------------


def by_labels(dtype=None):
    labels = pd.MultiIndex.from_product([["s1", "s2"], ["a", "b"]])
    return pd.DataFrame({"v": [0, 1, 2, 3]}, index=labels, dtype=dtype)


def changed_through_a_helper(frame):
    def bump(i):
        frame.iat[i, 0] = i + 5

    done = []
    for i in range(len(frame)):
        bump(i)
        done.append(i)
    return done


def columns_added_through_a_helper(frame):
    def add(i):
        frame.insert(1, ("x", str(i)), i)

    done = []
    for i in range(3):
        add(i)
        done.append(i)
    return done


def test_a_change_of_a_frame_with_a_multiindex_is_seen():
    refused(changed_through_a_helper, by_labels(), match="the loop changes `frame`")
    refused(
        columns_added_through_a_helper, by_labels().T, match="the loop changes `frame`"
    )


def drawn_from_a_cell(frame):
    out = []
    for _ in range(4):
        out.append(int(frame.iloc[0, 0].integers(1000)))
    return out


def test_a_generator_in_a_cell_of_a_frame_is_seen():
    frame = by_labels(object)
    frame.iat[0, 0] = np.random.default_rng(3)
    refused(drawn_from_a_cell, frame, match="draws random numbers")


class SentOnce:
    """Its state can be taken once: what arrives cannot be sent again."""

    def __init__(self):
        self.counts = [0]
        self.arrived = False

    def __getstate__(self):
        if self.arrived:
            raise TypeError("already sent")
        return self.counts

    def __setstate__(self, counts):
        self.counts = counts
        self.arrived = True


def counted_in_an_object(counter):
    def count(i):
        counter.counts[0] += i

    out = []
    for i in range(4):
        count(i)
        out.append(i)
    return out


def only_read(counter):
    out = []
    for i in range(4):
        out.append(counter.counts[0] + i)
    return out


def test_a_change_of_what_cannot_be_sent_again_is_seen():
    divided = cluster(parallel=True, cores=2)(counted_in_an_object)
    with pytest.warns(UserWarning, match=r"the loop changed `counter`.* is lost"):
        divided(SentOnce())
    same(only_read, lambda: (SentOnce(),))


def through_a_column(n):
    frame = pd.DataFrame({"a": np.ones(n), "b": 1.0})
    column = frame.a.to_numpy()
    for i in range(n):
        frame.iat[i, 0] = column.sum() + 1
    return frame


def through_the_data_of_a_sparse_matrix(n):
    matrix = scipy.sparse.csr_matrix(np.eye(n))
    data = matrix.data
    for i in range(n):
        matrix[i, i] = data.sum() + 1
    return matrix.toarray()


def through_an_array_of_numbers(n):
    numbers = array.array("d", [1.0] * n)
    view = np.frombuffer(numbers)
    for i in range(n):
        numbers[i] = view.sum() + 1
    return list(numbers)


def through_a_memoryview(n):
    numbers = bytearray([1] * n)
    view = memoryview(numbers)
    for i in range(n):
        numbers[i] = sum(view) + 1
    return numbers


def through_what_is_under_an_array(n):
    numbers = bytearray([1] * n)
    view = np.frombuffer(numbers, dtype="u1")
    for i in range(n):
        view[i] = sum(numbers) + 1
    return numbers


def through_a_frame_around_an_array(n):
    numbers = np.ones((n, 2))
    frame = pd.DataFrame(numbers, copy=False)
    for i in range(n):
        numbers[i] = frame.iloc[:, 0].sum() + 1
    return numbers


@pytest.mark.parametrize(
    "loop",
    [
        through_a_column,
        through_the_data_of_a_sparse_matrix,
        through_an_array_of_numbers,
        through_a_memoryview,
        through_what_is_under_an_array,
        through_a_frame_around_an_array,
    ],
)
def test_a_view_of_what_is_collected_into(loop):
    refused(loop, 4, match="also reaches it through")


def another_column(n):
    frame = pd.DataFrame({"a": np.arange(n) * 1.0, "b": 1.0})
    column = frame["a"].to_numpy()
    for i in range(n):
        frame.loc[i, "b"] = column.sum() + frame_part(column, i)
    return frame


def frame_part(column, i):
    return column[i] * 2


def each_of_another_column(n):
    frame = pd.DataFrame({"a": np.arange(n) * 1.0, "b": 1.0})
    for i, value in enumerate(frame["a"].to_numpy()):
        frame.loc[i, "b"] = value * 2
    return frame


def groups_of_the_frame(n):
    frame = pd.DataFrame({"a": np.arange(2 * n) * 1.0, "b": 1.0})
    frame["g"] = frame.index % n
    for i, (_, part) in enumerate(frame.groupby("g")):
        frame.loc[i, "b"] = part["a"].sum()
    return frame


@pytest.mark.parametrize(
    "loop", [another_column, each_of_another_column, groups_of_the_frame]
)
def test_a_view_of_what_the_loop_does_not_write_to(loop):
    same(loop)


SEEDED_IN_A_HELPER = """
@mark
def drawn(n):
    def one(i):
        import numpy as np
        from numpy.random import seed
        seed(i)
        return float(np.random.rand())
    out = []
    for i in range(n):
        out.append(one(i))
    return out

if __name__ == "__main__":
    print(drawn(4))
"""


def test_a_library_that_a_helper_imports_and_seeds(tmp_path):
    same_script(tmp_path, SEEDED_IN_A_HELPER)


# --------------------------------------------------------------------------
# 5. A kept worker does not carry a setting into the next call
# --------------------------------------------------------------------------

SETTINGS_OF_A_MODULE = """
VERBOSE = False
OPTIONS = {"solver": {"steps": 10}}

class Solver:
    tolerance = 0.1
"""

CHANGES = [
    "torch.set_default_dtype(torch.float64)",
    "torch.set_grad_enabled(False)",
    "pd.set_option('display.max_rows', 3)",
    "matplotlib.rcParams['lines.linewidth'] = 9",
    "sys.setrecursionlimit(5000)",
    "decimal.getcontext().prec = 5",
    "np.seterr(divide='raise')",
    "np.set_printoptions(precision=2)",
    "logging.getLogger().setLevel(10)",
    "settings_k.VERBOSE = True",
    "settings_k.OPTIONS['solver']['steps'] = 20",
    "setattr(importlib.import_module('settings_k').Solver, 'tolerance', 9)",
    "pass",
]

CHANGING = """
import decimal, importlib, logging, os, sys
import matplotlib, numpy as np, pandas as pd
import settings_k
try:
    import torch
except ImportError:
    torch = None
from clustrix import cluster

@cluster(parallel=True, cores=2)
def changing(n):
    out = []
    for i in range(n):
        {change}
        out.append(os.getpid())
    return out

@cluster(parallel=True, cores=2)
def looking(n):
    out = []
    for _ in range(n):
        out.append(
            (
                os.getpid(),
                torch and torch.get_default_dtype(),
                torch and torch.is_grad_enabled(),
                pd.get_option("display.max_rows"),
                matplotlib.rcParams["lines.linewidth"],
                sys.getrecursionlimit(),
                decimal.getcontext().prec,
                np.geterr()["divide"],
                np.get_printoptions()["precision"],
                logging.getLogger().level,
                settings_k.VERBOSE,
                settings_k.OPTIONS["solver"]["steps"],
                settings_k.Solver.tolerance,
            )
        )
    return out
"""


@pytest.fixture
def module_of_settings(tmp_path, monkeypatch):
    (tmp_path / "settings_k.py").write_text(SETTINGS_OF_A_MODULE)
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path
    sys.modules.pop("settings_k", None)


@pytest.mark.parametrize("change", CHANGES)
def test_a_setting_changed_in_a_pass_is_not_there_in_the_next_call(
    module_of_settings, change
):
    if "torch" in change:
        pytest.importorskip("torch")
    path = module_of_settings / "changing_k.py"
    path.write_text(CHANGING.format(change=change))
    space = {"__name__": "changing_k"}
    exec(compile(path.read_text(), str(path), "exec"), space)
    before = {found[1:] for found in space["looking"](8)}
    workers = list(clustrix.loop_workers._SHARED._all)
    if "Solver" in change:  # the next call is the one that would see it
        with contextlib.suppress(LoopError):
            space["changing"](8)
    else:
        space["changing"](8)
    after = space["looking"](8)
    assert len(before) == 1 and {found[1:] for found in after} == before
    if change == "pass":  # nothing changed, so the workers were kept
        # One may have been added: a single worker can take every pass of a call
        # as short as these, and the next call then has room for a second.
        assert workers and all(worker.alive() for worker in workers)
        assert set(workers) <= set(clustrix.loop_workers._SHARED._all)


# --------------------------------------------------------------------------
# 6. A pass has the configuration of the program, not the one of its files
# --------------------------------------------------------------------------

CONFIGURED = """
import os, pathlib
from clustrix import cluster, configure, get_config

home = pathlib.Path(__file__).parent / "settings"
home.mkdir(exist_ok=True)
os.environ["CLUSTRIX_CONFIG_DIR"] = str(home)
(home / "config.yml").write_text(
    "cluster_type: slurm\\ndefault_memory: 7GB\\n"
)

@cluster()
def helper(i):
    return i, os.environ.get("SLURM_JOB_ID")

@mark
def configured(n):
    out = []
    for i in range(n):
        found = get_config()
        out.append((found.cluster_type, found.cluster_host, found.default_memory))
        out.append((found.password, helper(i)))
    return out

if __name__ == "__main__":
    configure(cluster_type="local", cluster_host=None, default_memory="3GB")
    configure(password="example-not-for-the-disk")
    print(configured(4))
    configure(default_memory="2GB")
    print(configured(2))
    written = [path for path in home.parent.rglob("*") if path.is_file()]
    print([path.name for path in written if b"for-the" in path.read_bytes()])
"""


def test_a_pass_has_the_configuration_of_the_program(tmp_path):
    shown = same_script(tmp_path, CONFIGURED).splitlines()
    assert "('local', None, '3GB'), ('example-not-for-the-disk', (0, None))" in shown[0]
    assert "('local', None, '2GB')" in shown[1]
    assert shown[2] == "['script.py']"  # where the program says it


# --------------------------------------------------------------------------
# 8. What a pass sees of Python is what an ordinary loop sees
# --------------------------------------------------------------------------


def warned_in_its_own_way(n):
    out = []
    for i in range(n):
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            warnings.warn("always shown")
        warnings.warn("as the caller says")
        out.append(i)
    return out


def warned_about_the_caller(n):
    out = []
    for i in range(n):
        warnings.warn("of the caller", stacklevel=2)
        warnings.warn("of its caller", stacklevel=3)
        out.append(i)
    return out


def warned_from_now_on(n):
    out = []
    for i in range(n):
        warnings.simplefilter("always")
        warnings.warn("from now on")
        out.append(i)
    return out


def shown_warnings(function, policy):
    with warnings.catch_warnings(record=True) as found:
        warnings.resetwarnings()
        warnings.simplefilter(policy)
        try:
            result = function(4)
        except UserWarning as error:
            result = repr(error)
    return result, [(str(w.message), w.filename, w.lineno) for w in found]


@pytest.mark.parametrize("policy", ["default", "ignore", "error", "always", "once"])
@pytest.mark.parametrize(
    "loop", [warned_in_its_own_way, warned_about_the_caller, warned_from_now_on]
)
def test_warnings_are_filtered_once_and_say_where(loop, policy):
    plain, divided = [
        shown_warnings(function, policy)
        for function in (loop, cluster(parallel=True, cores=2)(loop))
    ]
    assert divided == plain
    if loop is warned_in_its_own_way and policy != "error":
        assert [text for text, *_ in plain[1]].count("always shown") == 4


def parameters_of_each_pass(n, rate=0.1):
    steps = 3
    out = []
    for i in range(n):
        half = i / 2
        seen = {k: v for k, v in locals().items() if isinstance(v, (int, float))}
        out.append((list(seen), seen, half))
    return out, steps


def names_of_each_pass(n):
    out = []
    for i in range(n):
        out.append((sorted(vars()), dir(), "{i} of {n}".format(**locals())))
    return out


def shown_with_what_is_collected(n):
    out = []
    for i in range(n):
        out.append(str(locals()))
    return out


def test_locals_has_the_names_of_the_loop_only():
    same(parameters_of_each_pass)
    same(names_of_each_pass)
    refused(shown_with_what_is_collected, 4, match=r"reaches it through `locals\(\)`")


OFFSET = 5


def evaluated(n):
    out = []
    for i in range(n):
        space = {}
        exec("found = i + OFFSET", {**globals(), "i": i}, space)
        out.append(space["found"])
        out.append(eval("OFFSET * i") + globals()["OFFSET"])
    return out


def test_a_global_variable_that_only_a_text_names():
    same(evaluated)


STREAMS = """
import codecs, io, sys
import streams_k

@mark
def looked_at(n):
    out = []
    for i in range(n):
        stream = sys.stdout
        try:
            stream.write(i)
        except TypeError as error:
            print("bad", i, error)
        try:
            stream.read()
        except OSError as error:
            print(type(error).__name__, error)
        out.append((stream.readable(), stream.writable(), stream.seekable()))
        out.append((stream.write_through, stream.line_buffering, stream.mode))
    return out

@mark
def changed(n):
    out = []
    for i in range(n):
        sys.stdout.reconfigure(errors="replace", line_buffering=True)
        print(streams_k.word, i)
        out.append((sys.stdout.errors, sys.stdout.line_buffering))
    return out

@mark
def wrapped(n):
    out = []
    for i in range(n):
        writer = codecs.getwriter("utf-8")(sys.stdout.buffer)
        writer.write(f"na\\u00efve {i}\\n")
        text = io.TextIOWrapper(sys.stdout.buffer, "utf-8", write_through=True)
        text.write(f"text {i}\\n")
        text.detach()
        out.append(i)
    return out

if __name__ == "__main__":
    print(looked_at(3), flush=True)
    print(changed(3), flush=True)
    print(wrapped(3))
"""


@pytest.mark.parametrize("options", [(), ("-u",)])
def test_the_output_streams_are_as_in_the_program(tmp_path, options):
    (tmp_path / "streams_k.py").write_text(
        "import sys\nsys.stdout.reconfigure(encoding='utf-8')\nword = 'word'\n"
    )
    same_script(tmp_path, STREAMS, *options)


def test_a_wrapper_around_output_that_goes_to_a_file(tmp_path):
    """Such a stream can seek, so ``TextIOWrapper`` asks it where it is."""
    shown = []
    for mark in (
        "def mark(function): return function\n",
        "from clustrix import cluster; mark = cluster(parallel=True, cores=2)\n",
    ):
        (tmp_path / "script.py").write_text(
            mark + "import io, sys\n"
            "@mark\n"
            "def wrapped(n):\n"
            "    out = []\n"
            "    for i in range(n):\n"
            "        text = io.TextIOWrapper(sys.stdout.buffer, 'utf-8')\n"
            "        text.write(f'text {i}\\n')\n"
            "        text.detach()\n"
            "        out.append(i)\n"
            "    return out\n"
            "if __name__ == '__main__': print(wrapped(3))\n"
        )
        with open(tmp_path / "out", "w") as out:
            subprocess.run(
                [sys.executable, tmp_path / "script.py"], stdout=out, check=True
            )
        shown.append((tmp_path / "out").read_text())
    assert shown[0] == shown[1] == "text 0\ntext 1\ntext 2\n[0, 1, 2]\n"


class WithoutOnes(logging.Filter):
    def filter(self, record):
        return "1" not in record.getMessage()


def looked_at_the_logger(n):
    out = []
    logger = logging.getLogger("review_k")
    for i in range(n):
        handler = logger.handlers[0]
        logger.warning("message %d", i)
        out.append((handler.level, len(handler.filters), len(logger.filters)))
    return out


def test_handlers_have_their_levels_and_filters():
    logger = logging.getLogger("review_k")
    text = io.StringIO()
    handler = logging.StreamHandler(text)
    handler.setLevel(30)
    handler.addFilter(WithoutOnes())
    logger.addHandler(handler)
    logger.addFilter(WithoutOnes())
    try:
        found = same(looked_at_the_logger)
    finally:
        logger.removeHandler(handler)
        logger.filters.clear()
    assert "30, 1, 1" in repr(found)
    assert text.getvalue() == "message 0\nmessage 2\nmessage 3\n" * 4


def lines_at(path, places, newline):
    out = []
    file = open(path, encoding="utf-8", newline=newline)
    for place in places:
        file.seek(place)
        out.append(file.readline())
    file.close()
    return out


@pytest.mark.filterwarnings("ignore:.*the loop changed `file`")
@pytest.mark.parametrize("newline", [None, ""])
def test_a_place_in_a_text_file(tmp_path, newline):
    path = tmp_path / "words.txt"
    path.write_bytes("a\u00e9\r\nna\u00efve\r\n\u00fc\u00fc\r\n".encode())
    with open(path, encoding="utf-8", newline=newline) as file:
        places = [file.tell()]
        while file.readline():
            places.append(file.tell())
    expected = lines_at(path, places, newline)
    for cores in (1, 2):
        divided = cluster(parallel=True, cores=cores)(lines_at)
        assert divided(path, places, newline) == expected


# --------------------------------------------------------------------------
# 10. A function that is only marked ``@cluster()``
# --------------------------------------------------------------------------


def with_defaults(n=3, *, k=2):
    return n + k


def answering(n, step=1):
    try:
        sent = yield n
        while sent:
            sent = yield sent * 2
    except KeyError:
        yield "told"
    return n + step


async def answering_later(n, step=1):
    try:
        sent = yield n
        while sent:
            sent = yield sent * 2
    except KeyError:
        yield "told"


async def later(n=1):
    return n


def spoken_to(function):
    made = function(5)
    found = [next(made), made.send(4), made.throw(KeyError())]
    with pytest.raises(StopIteration) as ended:
        next(made)
    return found + [ended.value.value]


async def spoken_to_later(function):
    made = function(5)
    found = [await made.asend(None), await made.asend(4)]
    found.append(await made.athrow(KeyError()))
    await made.aclose()
    return found + [item async for item in function(9)]


@pytest.mark.parametrize("function", [with_defaults, answering, answering_later, later])
def test_inspect_says_the_same_of_a_marked_function(function):
    marked = cluster()(function)
    for look in (
        inspect.signature,
        inspect.getfullargspec,
        inspect.iscoroutinefunction,
        lambda of: (of.__defaults__, of.__kwdefaults__, of.__name__, of.__doc__),
    ):
        assert look(marked) == look(function)
    assert marked.__wrapped__ is function


def test_a_marked_generator_function_answers_as_one():
    assert spoken_to(cluster()(answering)) == spoken_to(answering) == [5, 8, "told", 6]
    plain, marked = [
        asyncio.run(spoken_to_later(function))
        for function in (answering_later, cluster()(answering_later))
    ]
    assert plain == marked == [5, 8, "told", 9]


# --------------------------------------------------------------------------
# Found by the random programs
# --------------------------------------------------------------------------


class Twice(list):
    def __iter__(self):
        return (value for value in [*super().__iter__()] * 2)


class Upper(dict):
    def items(self):
        return [(key.upper(), value) for key, value in super().items()]


def with_their_own_way(given):
    out = []
    for i in range(3):
        out.append(Twice([i, 1]))
        out.append(Upper(a=i))
        out.append((len(given[0]), list(given[1])))
    return [list.__len__(x) for x in out[::3]], [dict.keys(x) for x in out[1::3]], out


def test_a_container_that_is_gone_through_in_its_own_way():
    same(with_their_own_way, lambda: ((Twice([1, 2]), Upper(b=2)),))


@dataclasses.dataclass
class WithoutItsNumber:
    value: object

    def __index__(self):
        return self.size


def written_at_a_broken_index(n):
    out = np.empty(n, dtype=object)
    for i in range(n):
        out[WithoutItsNumber(i)] = [1]
        out[WithoutItsNumber(i)].extend([2])
    return out


def test_an_array_says_itself_what_is_wrong_with_an_index():
    with pytest.raises(IndexError, match="only integers"):
        written_at_a_broken_index(3)
    with pytest.raises(IndexError, match="only integers"):
        cluster(parallel=True, cores=2)(written_at_a_broken_index)(3)


def pairs_into_dictionaries(n):
    given, yielded, rows = {}, {}, {}

    def same_pair_again(i):
        pair = [i, 0]
        yield pair
        pair[0] = i + 10
        yield pair

    for i in range(n):
        pair = [i, 1]
        given |= [pair]
        pair[1] = 99
        yielded |= same_pair_again(i)
        rows |= np.full((2, 2), i)
    return given, yielded, rows


def updated_with(n, value):
    out = {}
    for _ in range(n):
        out |= value
    return out


def test_a_dictionary_takes_the_parts_of_each_pair_at_once():
    same(pairs_into_dictionaries, lambda: (4,))
    for value in ([1], [[1]], 5, "ab", ["ab"], [(1, 2, 3)], {"a": 1}, pd.Series([1])):
        same(updated_with, lambda: (2, value))


def test_a_tensor_that_is_marked_as_conjugate_or_negative_keeps_the_mark():
    torch = pytest.importorskip("torch")

    def write(n, value):
        out = np.zeros((n, 1))
        for i in range(n):
            out[i] = value
        return out

    conjugate = torch.tensor([1 + 1j]).conj()
    same(write, lambda: (2, conjugate))
    same(write, lambda: (2, conjugate.imag))

    def add(n, value):
        total = torch.zeros(1, dtype=value.dtype)
        for _ in range(n):
            total += value
        return total

    with pytest.raises(TypeError, match="update sequence element #0"):
        cluster(parallel=True, cores=2)(updated_with)(2, torch.ones(2))
    same(add, lambda: (3, conjugate))
    same(add, lambda: (3, conjugate.imag))


@cluster(parallel=True)
def marked_squares(n):
    out = []
    for i in range(n):
        out.append(i * i)
    return out


@cluster(parallel=True)
def marked_calls(n):
    out = []
    for function in (lambda: i for i in range(n)):  # noqa: B023
        out.append(function())
    return out


def calls_two_marked_functions(n):
    out = []
    for i in range(n):
        out.append((marked_squares(2), marked_calls(3)))
    return out


def test_two_marked_functions_in_one_pass():
    """The first ran a piece in the process of the pass, and put copies of their
    methods into clustrix's own classes: the second did not end."""
    same(calls_two_marked_functions, lambda: (4,))
    same(calls_two_marked_functions, lambda: (4,))


@pytest.mark.parametrize("kind", ["Int64", "float64", "datetime64[ns]"])
def test_an_array_of_pandas_that_shows_what_is_collected(kind):
    def first_of(n, take, column, value):
        zeros = pd.array([0] * n, dtype=kind)
        table = pd.DataFrame({"q": zeros, "w": zeros.copy()})
        shown, out = take(table[column]), []
        for i in range(n):
            table.loc[i, "q"] = value
            out.append(str(shown[0]))
        return list(map(str, table["q"])), out

    value = pd.Timestamp(5) if kind.startswith("date") else 1

    def of(take, column):
        return lambda: (3, take, column, value)

    refused(
        first_of,
        *of(lambda column: column.array, "q")(),
        match="also reaches it through `shown`",
    )
    same(first_of, of(lambda column: column.array.copy(), "q"))
    same(first_of, of(lambda column: column.array, "w"))


class Looking(dict):
    """A dict with attributes, which looks for each name that it lacks."""

    def __init__(self, **given):
        super().__init__(given)
        object.__setattr__(self, "seen", 3)

    def __getattr__(self, name):
        return self[name]


class LookingInside:
    def __init__(self, **given):
        self.inside = given

    def __getattr__(self, name):
        return self.__dict__["inside"][name]


class LookingSlots(list):
    __slots__ = ("one", "other")

    def __getattr__(self, name):
        return {"x": 5}[name]


def test_objects_that_answer_for_names_they_do_not_have():
    def look(one):
        slots = LookingSlots([1, 2])
        slots.one = one
        out = []
        for item in [Looking(x=1), LookingInside(x=2), slots]:
            out.append((item, item.x))
        return [
            (type(item), x, item.x, str(vars(item)) if x != 5 else item.one, *item)
            for item, x in out
            if not isinstance(item, LookingInside)
        ] + [item.inside for item, _ in out if isinstance(item, LookingInside)]

    same(look, lambda: (4,))


class LookingLocal(threading.local):
    def __getattr__(self, name):
        return 5


def test_an_object_with_more_in_it_than_python_sees_is_not_sent():
    def use(n, given):
        out = []
        for _ in range(n):
            out.append(given.x)
        return out

    refused(use, 3, LookingLocal(), match="cannot be sent")


def test_a_value_that_came_in_a_pair_and_is_changed():
    def added_to(n):
        out = {}
        for i in range(n):
            value = [i, 1]
            pair = [i, value]
            out |= [pair]
            pair[1] = 5
            out[i] += [i]
            value.append(2)
        return out

    def written_into(n):
        out = {}
        for i in range(n):
            value = [[i], i]
            out |= ((i, value), ("last", value))
            out[i][0] = -i
            value.append(3)
        return out

    def replaced(n):
        out = {}
        for i in range(n):
            value = [[i, 1.5], [2, i]]
            out[i] = value
            out |= value
            out[i] += 1
            value.pop()
        return out

    for function in (added_to, written_into, replaced):
        same(function, lambda: (4,))


def test_a_refusal_that_the_pass_catches_is_what_is_reported():
    """And not what goes wrong in the pass because of it."""

    def collect(n):
        out = [0.0, 0.0]
        for i in range(n):
            try:
                out += np.ones(2)
            except Exception:
                print("caught")
            out += i
        return out

    refused(collect, 3, match="adds an array to a list")
