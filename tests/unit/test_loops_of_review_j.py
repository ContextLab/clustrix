"""The loops that the fourth pair of reviews found wrong, by cause."""

import array
import collections
import contextlib
import dataclasses
import functools
import io
import itertools
import linecache
import os
import random
import subprocess
import sys
import traceback
import warnings

import cloudpickle
import numpy as np
import pandas as pd
import pytest
import tqdm

import clustrix.loop_workers
from clustrix import LoopError, cluster, parallelize
from clustrix.config import configure
from tests.unit.loop_outcomes import refused, same


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    configure(cluster_type="local", cluster_host=None)
    # Or each worker is given its share of the CPUs, and another number of
    # workers, as in :func:`same`, means new ones.
    for name in clustrix.loop_workers.THREAD_COUNT_VARIABLES:
        monkeypatch.setenv(name, "1")


@pytest.fixture(autouse=True, scope="module")
def no_workers_left():
    yield
    clustrix.loop_workers._close_shared_pool()


# --------------------------------------------------------------------------
# 2. What is sent arrives as it was
# --------------------------------------------------------------------------


class Reading:
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class Labelled(Reading):
    pass


class Mixed:
    __slots__ = ("value", "__dict__")

    def __init__(self, value):
        self.value = value


class Private:
    __slots__ = ("__value",)

    def __init__(self, value):
        self.__value = value

    @property
    def value(self):
        return self.__value


@pytest.mark.parametrize("kind", [Reading, Labelled, Mixed, Private])
def test_the_slots_of_an_item_arrive(kind):
    def values(n):
        out = []
        for item in [kind(i) for i in range(n)]:
            out.append(getattr(item, "value", -1))
        return out

    assert same(values) == ["list", 0, 1, 2, 3]


@pytest.mark.parametrize("kind", [Reading, Labelled, Mixed, Private])
def test_slotted_objects_are_collected(kind):
    def made(n):
        out = []
        for i in range(n):
            out.append(kind(i))
        return [(type(item) is kind, item.value) for item in out]

    same(made)


@dataclasses.dataclass(frozen=True, slots=True)
class Problem(Exception):
    row: int

    def __str__(self):
        return f"row {self.row}"


def test_a_frozen_slotted_exception():
    def caught(n):
        out = []
        for i in range(n):
            try:
                raise Problem(i)
            except Problem as error:
                out.append(error)
        return [(error.row, str(error)) for error in out]

    def raised(n):
        out = []
        for i in range(n):
            if i == 2:
                raise Problem(i)
            out.append(i)
        return out

    same(caught)
    same(raised)


def test_the_fields_of_built_in_exceptions():
    def caught(n):
        out = []
        for i in range(n):
            try:
                __import__(f"imaginary_format_{i}")
            except ImportError as error:
                out.append(error)
            out.append(ImportError("no", name=f"n{i}", path=f"p{i}"))
            try:
                (i).missing
            except AttributeError as error:
                out.append(error)
            try:
                missing_name  # noqa: B018
            except NameError as error:
                out.append(error)
        return [(e.name, getattr(e, "path", ""), str(e)) for e in out]

    same(caught)


def doubled_records(make):
    def changed(n):
        out = []
        for record in np.sort(make(n), order="a"):
            record["a"] *= 2
            out.append(int(record["a"]))
        return out

    return changed


def records(n):
    return np.array([(n - i, i) for i in range(n)], dtype=[("a", int), ("b", float)])


def test_a_record_can_be_written():
    same(doubled_records(records))


def test_a_collected_record_can_be_written():
    def collected(n):
        table, out = records(n), []
        for record in table:
            out.append(record.copy())
        for record in out:
            record["a"] += 10
        return [int(record["a"]) for record in out]

    same(collected)


def test_a_pass_that_writes_to_the_callers_records():
    def cleared(table):
        for record in table:
            record["a"] = 0
        return table

    refused(cleared, records(4), match="changes an item the loop goes over")


def test_callbacks_that_a_generator_yields():
    def called(n):
        out = []
        for function in (lambda: i for i in range(n)):  # noqa: B023
            out.append(function())
        return out

    def over_one_list(n):
        out, held = [], []

        def callbacks():
            for i in range(n):
                held.append(i)
                yield lambda: list(held)

        for function in callbacks():
            out.append(function())
        return out

    same(called)
    same(over_one_list)


def test_a_warning_holds_what_it_did_when_it_was_raised():
    def warned(n):
        for i in range(n):
            seen = [i]
            warnings.warn(UserWarning(seen))
            seen.append(3)

    def texts(function):
        with warnings.catch_warnings(record=True) as found:
            warnings.simplefilter("always")
            function(4)
        return [str(one.message) for one in found]

    expected = texts(warned)
    assert expected == ["[0, 3]", "[1, 3]", "[2, 3]", "[3, 3]"]
    shown = texts(cluster(parallel=True, cores=2)(warned))
    # An ordinary call prints each where it is raised; what ``record=True``
    # keeps is the live object.
    assert shown == ["[0]", "[1]", "[2]", "[3]"]


def test_functions_of_the_script_as_keys():
    def counted(functions):
        out = collections.Counter()
        for function in functions:
            out[function] += 1
        return [out[function] for function in functions], len(out)

    def first():
        pass

    def second():
        pass

    same(counted, lambda: ([first, second, first],))


def test_rows_of_a_tensor_are_sent_without_the_rest():
    torch = pytest.importorskip("torch")
    table = torch.arange(40_000.0).reshape(40, 1000)
    sent = parallelize._PIECE.sent(list(table), parallelize._carried())
    assert len(sent) < 2 * table.numel() * table.element_size()

    def sums(table):
        out = []
        for row in table:
            out.append(float(row.sum()))
        return out

    same(sums, lambda: (table.clone(),))


# --------------------------------------------------------------------------
# 1. What a write keeps of its value is decided when it runs
# --------------------------------------------------------------------------


def two_names(n):
    out = {}
    for i in range(n):
        record = {"score": None}
        out[i] = record
        out[i]["score"] = i * 10
        record["copy"] = record["score"]
    return out


def changed_by_name_afterwards(n):
    out = [None] * n
    for i in range(n):
        record = {"score": None}
        out[i - n] = record
        out[i]["score"] = i
        record["score"] += 100
    return out


def array_in_a_dict(n):
    out, sums = {}, []
    for i in range(n):
        row = np.zeros(2)
        out[i] = row
        out[i] += i
        sums.append(row.sum())
    return out, sums


def appended_then_changed(n):
    out, seen = [], []
    for i in range(n):
        record = {"s": 0}
        out.append(record)
        out[-1]["s"] = i
        out[-1]["t"] = [i]
        seen.append(record["s"])
        record["s"] += 1
    return out, seen


def built_in_place(n):
    out = []
    for i in range(n):
        out.append([])
        out[i].append(i)
        out[i] += [i + 1]
    return out


def nested_objects(n):
    out = {"a": {}, "b": {}}
    for i in range(n):
        part = [i]
        out["a"][i] = {"part": part}
        out["a"][i]["part"].append(7)
        out["b"][i] = len(part)
        out["a"][i]["part"] += part
        part.append(8)
    return out


def replaced_and_changed(n):
    out = [None] * n
    for i in range(n):
        first, second = [1], [2]
        out[i] = first
        out[i] = second
        out[i].append(i)
        first.append(9)
        out[i] = (i,)
        out[i] += (len(second),)
    return out


def one_object_twice(n):
    out, by_name = [], {}
    for i in range(n):
        record = {"i": i}
        out.append(record)
        by_name[str(i)] = record
        by_name[str(i)]["more"] = len(record)
    return out, by_name, all(a is b for a, b in zip(out, by_name.values()))


def extended_then_changed(n):
    out = []
    for i in range(n):
        one, two = [i], [i + 1]
        out.extend([one, two])
        out[-2].append("one")
        two.append(len(one))
    return out


def merged_then_changed(n):
    out = {}
    for i in range(n):
        record = []
        out |= {i: record}
        out[i].append(i)
        record.append(len(record))
    return out


@pytest.mark.parametrize(
    "function",
    [
        two_names,
        changed_by_name_afterwards,
        array_in_a_dict,
        appended_then_changed,
        built_in_place,
        nested_objects,
        replaced_and_changed,
        one_object_twice,
        extended_then_changed,
        merged_then_changed,
    ],
)
def test_a_pass_changes_what_it_has_stored(function):
    same(function)


def test_what_a_pass_stored_at_a_place_that_is_not_known():
    def by_position(n):
        out = []
        for i in range(n):
            record = {"s": 0}
            out.append(record)
            out[i]["s"] = 1
            record["s"] = 2
        return out

    refused(by_position, 4, match="uses by another name")


def test_a_change_that_fails_in_the_pass():
    def tried(n):
        out, failed = {}, []
        for i in range(n):
            out[i] = [i]
            try:
                out[i][5] = 1
            except IndexError as error:
                failed.append(str(error))
        return out, failed

    same(tried)


def tuples_of_lists(n):
    out = {0: [], 1: []}
    for i in range(n):
        hits = [i]
        out[i % 2] += (("record", hits),)
        hits.append(99)
    return out


def lists_of_lists(n):
    out = []
    for i in range(n):
        hits, more = [i], [[i]]
        out += more
        out.extend([hits])
        more.append("not this")
        more[0].append("but this")
        hits.append(99)
    return out


def list_and_array(n):
    total = [0.0, 0.0]
    for i in range(n):
        step = np.array([[i, i + 1.0]])
        total += step
        step[:] = 50
    return total


def list_and_wrong_shape(n):
    total = [0.0] * 3
    for i in range(n):
        total += np.array([[i, i + 1]])
    return total


def list_and_scalar_array(n):
    total = [1.0, 2.0]
    for i in range(n):
        total += np.array(i)
    return total


def repeated(n):
    out = [1]
    for _ in range(n):
        out *= np.int64(2)
    return out


def rows_of_an_array(n):
    out = []
    for i in range(n):
        table = np.full((2, 2), i)
        out.extend(table)
        table[0] = 50
    return out


def elements_of_an_array(n):
    out = []
    for i in range(n):
        row = np.full(2, i)
        out.extend(row)
        row[0] = 50
    return out


def merged_sets(n):
    out = set()
    for i in range(n):
        found = {i}
        out |= found
        found.add(-i)
    return out


def counted(n):
    out = collections.Counter()
    for i in range(n):
        found = collections.Counter("ab")
        out += found
        found["c"] = 5
    return out


def list_of_bytes(n):
    out = bytearray()
    for i in range(n):
        part = bytearray([i])
        out += part
        part[0] = 200
        out.extend(x for x in [i])
    return bytes(out)


def arrays_of_array(n):
    out, slots = array.array("q"), array.array("q", [0] * n)
    for i in range(n):
        part = array.array("q", [i])
        out += part
        out.extend(part)
        slots[i] = part[0]
        part[0] = 200
    return out.tolist(), slots.tolist()


def keyed_lists(n):
    out = collections.defaultdict(list)
    for i in range(n):
        hits = [i]
        out[i % 2] += [hits]
        out[i % 2] += (x for x in [hits])
        out["k"].append(hits)
        hits.append(9)
    return out


def keyed_sets(n):
    out = {"a": set(), "b": {1}}
    for i in range(n):
        found = {i}
        out["a"] |= found
        out["b"] ^= found
        found.add(50)
    return out


def object_slots(n):
    out = np.empty(n, dtype=object)
    for i in range(n):
        found = [i]
        out[i] = found
        found.append(2)
    return out


def object_slots_of_two(n):
    out = np.empty((n, 2), dtype=object)
    for i in range(n):
        found = [i]
        out[i, 0] = found
        out[i, 1] = np.zeros(1)
        out[i, 1] += i
        found.append(2)
    return [[x for x in row] for row in out]


@pytest.mark.parametrize(
    "function",
    [
        tuples_of_lists,
        lists_of_lists,
        list_and_array,
        list_and_wrong_shape,
        list_and_scalar_array,
        repeated,
        rows_of_an_array,
        elements_of_an_array,
        merged_sets,
        counted,
        list_of_bytes,
        arrays_of_array,
        keyed_lists,
        keyed_sets,
        object_slots,
        object_slots_of_two,
    ],
)
def test_what_an_operator_keeps(function):
    same(function)


def test_rows_of_a_tensor_that_changes_afterwards():
    torch = pytest.importorskip("torch")

    def kept(n):
        out = collections.defaultdict(list)
        for i in range(n):
            row = torch.full((2,), float(i))
            out[i % 2] += row
            row.mul_(3)
        return {k: [float(x) for x in v] for k, v in out.items()}

    def copied(n):
        out = torch.zeros(n, 2)
        for i in range(n):
            row = torch.full((2,), float(i))
            out[i] = row
            row.mul_(3)
        return out

    same(kept)
    same(copied)


def test_a_list_of_lists_and_an_array():
    def added(n):
        total = [[0.0, 0.0]]
        for i in range(n):
            step = np.array([[i, 1.0]])
            total += step
            step[0] = 70
        return total

    def added_frame(n):
        total = [0.0, 1.0]
        for i in range(n):
            total += pd.DataFrame({"a": [i, i], "b": [1, 1]})
        return total

    same(added)
    same(added_frame)


class Position:
    def __init__(self, at):
        self.at = at

    def __index__(self):
        return self.at


def index_in_the_index(n):
    out, ix = np.zeros(n), np.arange(n)
    for i in range(n):
        value = np.array([i + 1.0])
        out[ix[i : i + 1][0]] = value[0]
        value[0] = 50
    return out


def slices_made_when_it_runs(n):
    xs, ys = [None] * n, [None] * n
    for i in range(n):
        where = slice(i, i + 1)
        x, y = [[i]], [[i + 1]]
        xs[where], ys[where] = x, y
        x[0].append("seen")
        x.append("not seen")
    return xs, ys


def indices_that_change(n):
    numbers, listed = np.zeros(n), [0] * n
    for i in range(n):
        at, where = array.array("q", [i]), np.array([i])
        position = Position(i)
        numbers[at] = i + 1
        numbers[where] += 10
        listed[position] = i
        listed[position : Position(i + 1)] = [i + 5]
        at[0] = where[0] = position.at = 0
    return numbers, listed


def fancy_indices(n):
    table = np.zeros((n, 3))
    for i in range(n):
        columns = [0, 2]
        table[i, columns] = [i, i + 1]
        columns[0] = 1
        table[i, ...] += 1
        table[..., 1][i] = 4
    return table


@pytest.mark.parametrize(
    "function",
    [
        index_in_the_index,
        slices_made_when_it_runs,
        indices_that_change,
        fancy_indices,
    ],
)
def test_an_index_is_what_it_was_when_the_statement_ran(function):
    same(function)


def into_an_array_and_a_dict(n):
    numbers, kept = np.zeros((n, 2)), {}
    for i in range(n):
        one, two = np.full(2, i), np.full(2, i)
        numbers[i], kept[i] = one, two
        one += 50
        two += 50
    return numbers, kept


def with_a_star(n):
    first, rest = [0] * n, {}
    for i in range(n):
        first[i], *rest[i] = range(i, i + 3)
    return first, rest


def nested_targets(n):
    a, b, c = {}, {}, {}
    for i in range(n):
        a[i], (b[i], c[i]) = i, "xy"
    return a, b, c


def variable_and_collection(n):
    out, more = {}, []
    for i in range(n):
        size, out[i] = i + 1, [i]
        more.append(size)
    return out, more


def wrong_number(n):
    a, b, failed = {}, {}, []
    for i in range(n):
        try:
            a[i], b[i] = range(i)
        except ValueError as error:
            failed.append(str(error))
    return a, b, failed


@pytest.mark.parametrize(
    "function",
    [
        into_an_array_and_a_dict,
        with_a_star,
        nested_targets,
        variable_and_collection,
        wrong_number,
    ],
)
def test_a_value_that_is_unpacked(function):
    same(function)


def test_an_iterator_that_fails_half_way():
    def half(n):
        out = []
        for i in range(n):
            try:
                out.extend(10 // (2 - x) for x in range(i + 1))
            except ZeroDivisionError:
                out.append("failed")
        return out

    same(half)


def test_sparse_matrices():
    sparse = pytest.importorskip("scipy.sparse")

    def filled(n):
        out = sparse.lil_array((n, 3))
        for i in range(n):
            row = np.arange(3.0)
            out[i, :] = row
            row[:] = 9
            out[i, 0] = i
        return out.toarray()

    same(filled)


def test_a_numeric_cell_beside_text():
    def filled(names):
        frame = pd.DataFrame({"name": names, "mean": 0.0, "low": 0.0})
        for i in range(len(names)):
            values = np.array([i, 2.0])
            frame.loc[i, "mean"] = values[0]
            frame.loc[i, ["mean", "low"]] = values
            values[:] = 50
        return frame

    same(filled, lambda: (["a", "b", "c"],))


# --------------------------------------------------------------------------
# 3. One object that two places hold
# --------------------------------------------------------------------------


def set_learning_rate(configurations):
    seen = []
    for configuration in configurations:
        seen.append(configuration["opt"]["lr"])
        configuration["opt"]["lr"] = configuration["l"]
    return seen


def test_a_part_that_every_item_shares():
    base = {"opt": {"lr": 0}}
    refused(
        set_learning_rate,
        [dict(base, l=rate) for rate in (1, 2)],
        match="changes an item the loop goes over",
    )
    fresh = lambda: (
        [{"opt": {"lr": 0}, "l": rate} for rate in (1, 2, 3)],
    )  # noqa: E731
    with pytest.raises(LoopError, match="changes an item"):
        cluster(parallel=True, cores=2)(set_learning_rate)(*fresh())


def scaled(items):
    out = []
    for item in items():
        item["x"] *= 2
        out.append(item["x"].sum())
    return out


def test_arrays_in_fresh_dicts():
    table = np.ones((4, 3))
    caller_s = [
        lambda: [{"x": table, "k": k} for k in range(3)],
        lambda: ({"x": row} for row in table),
        lambda: [{"x": table[i:]} for i in range(3)],
        lambda: [{"x": table[i : i + 1]} for i in range(3)],
    ]
    for items in caller_s:
        refused(scaled, items, match="changes an item the loop goes over")

    def parts_that_overlap():
        whole = np.ones(6)
        return [{"x": whole[i : i + 2]} for i in range(4)]

    def parts_side_by_side():
        whole = np.ones((3, 4))
        return [{"x": whole[:, i]} for i in range(4)]

    refused(scaled, parts_that_overlap, match="changes an item")
    same(scaled, lambda: (parts_side_by_side,))
    same(scaled, lambda: (lambda: [{"x": np.ones(2) * k} for k in range(4)],))


def test_views_of_tensors():
    torch = pytest.importorskip("torch")
    table = torch.ones(4, 3)
    for items in (
        lambda: [{"x": row} for row in table],
        lambda: [{"x": table[i:]} for i in range(3)],
    ):
        refused(scaled, items, match="changes an item the loop goes over")

    def parts_that_overlap():
        whole = torch.ones(6)
        return [{"x": whole[i : i + 2]} for i in range(4)]

    def rows():
        return [{"x": row} for row in torch.ones(4, 3)]

    refused(scaled, parts_that_overlap, match="changes an item")
    same(scaled, lambda: (rows,))


def test_two_parts_of_one_item_that_overlap():
    def first_of_each(n):
        out = []
        for row, start in [(r, r[:1]) for r in np.ones((n, 3))]:
            row += 1
            out.append(float(start[0]))
        return out

    refused(first_of_each, 4, match="changes an item")


def test_a_list_in_a_cell_of_a_data_frame():
    def tagged(frame):
        for _, row in frame.iterrows():
            row["tags"].append("seen")
        return frame["tags"].tolist()

    frame = pd.DataFrame({"a": [1, 2], "tags": [["x"], ["y"]]})
    refused(tagged, frame, match="changes an item the loop goes over")


def kept_in_a_dict(n):
    out = {"a": [], "b": []}
    alias = out["a"]
    lengths = []
    for i in range(n):
        out["a"].append(i)
        lengths.append(len(alias))
    return out, lengths


def kept_in_a_list(n):
    rows = [[0] * n for _ in range(n)]
    first = {"row": rows[0]}
    seen = []
    for i in range(n):
        rows[i][0] = i
        seen.append(sum(first["row"]))
    return rows, seen


def test_another_name_of_what_is_collected_into():
    refused(kept_in_a_dict, 4, match="reaches it through")
    refused(kept_in_a_list, 4, match="reaches it through")


def test_another_view_of_what_is_collected_into():
    torch = pytest.importorskip("torch")

    def conjugate(n):
        out = torch.zeros(n, dtype=torch.complex64)
        view, seen = out.conj(), []
        for i in range(n):
            out[i] = 1j * i
            seen.append(complex(view[0]))
        return out, seen

    def imaginary(n):
        out = torch.zeros(n, dtype=torch.complex64)
        view, seen = out.conj().imag, []
        for i in range(n):
            out[i] = 1j * i
            seen.append(float(view[0]))
        return out, seen

    def offset(n):
        memory = torch.zeros(3 * n)
        out, view, seen = memory[:n], memory[n - 1 :], []
        for i in range(n):
            out[i] = i
            seen.append(float(view.sum()))
        return out, seen

    def apart(n):
        memory = torch.zeros(3 * n)
        out, view, seen = memory[:n], memory[n:], []
        for i in range(n):
            out[i] = i
            seen.append(float(view.sum()))
        return out, seen

    for function in (conjugate, imaginary, offset):
        refused(function, 4, match="reaches it through")
    same(apart)


def test_a_default_argument_that_is_collected_into():
    def counted(n):
        out = []

        def helper(x, seen=out):
            return len(seen) + x

        def named(x, *, seen=out):
            return len(seen) + x

        for i in range(n):
            out.append(named(i) if i % 2 else helper(i))
        return out

    refused(counted, 4, match="reaches it through")


def test_what_a_helper_keeps():
    def in_a_default(n):
        out = []

        def helper(x, seen=[]):  # noqa: B006
            seen.append(x)
            return len(seen)

        for i in range(n):
            out.append(helper(i))
        return out

    def in_an_attribute(n):
        out = []

        def helper(x):
            helper.calls += 1
            return helper.calls

        helper.calls = 0
        for i in range(n):
            out.append(helper(i))
        return out

    class Counter:
        __slots__ = ("seen",)

        def __init__(self):
            self.seen = []

        def add(self, x):
            self.seen.append(x)
            return len(self.seen)

    def in_a_slot(n):
        out, counter = [], Counter()
        add = counter.add
        for i in range(n):
            out.append(add(i))
        return out

    def in_a_list_of_functions(n):
        count = 0

        def add():
            nonlocal count
            count += 1
            return count

        out, steps = [], [add]
        for i in range(n):
            out.append(i + sum(step() for step in steps))
        return out

    for function in (in_a_default, in_an_attribute, in_a_list_of_functions):
        refused(function, 4, match="changes")
    with pytest.warns(UserWarning, match="the loop changed"):
        cluster(parallel=True, cores=1)(in_a_slot)(4)


CALLS = 0


def count_calls():
    global CALLS
    CALLS += 1
    return CALLS


def test_a_global_that_a_helper_sets():
    def counted(n):
        out = []
        for _ in range(n):
            out.append(count_calls())
        return out

    cloudpickle.register_pickle_by_value(sys.modules[__name__])
    try:
        refused(counted, 4, match="`CALLS`")
    finally:
        cloudpickle.unregister_pickle_by_value(sys.modules[__name__])


def tree(tmp_path):
    for folder in ("a/x", "b/skip/deep", "c/y"):
        (tmp_path / folder).mkdir(parents=True)
    return str(tmp_path)


def walk_enumerated(path):
    return enumerate(os.walk(path))


def walk_with_a_bar(path):
    return enumerate(tqdm.tqdm(os.walk(path), disable=True))


def walk_filtered(path):
    return ((1, entry) for entry in os.walk(path) if entry)


def walk_zipped(path):
    return ((1, entry) for entry, _ in zip(os.walk(path), itertools.count()))


def walk_in_a_generator(path):
    for entry in os.walk(path):
        yield 0, entry


def walk_two(path):
    both = itertools.chain(os.walk(path + "/a"), os.walk(path + "/b"))
    return enumerate(both)


def walk_as_lists(path):
    return enumerate(map(list, os.walk(path)))


@pytest.mark.parametrize(
    "walk",
    [
        walk_enumerated,
        walk_with_a_bar,
        walk_filtered,
        walk_zipped,
        walk_in_a_generator,
        walk_two,
        walk_as_lists,
    ],
)
def test_folders_taken_out_of_a_walk(tmp_path, walk):
    def visited(path):
        out = []
        for _, entry in walk(path):
            folders = entry[1]
            folders[:] = [name for name in folders if name != "skip"]
            out.append(os.path.basename(entry[0]))
        return out

    def read(path):
        out = []
        for _, (folder, folders, files) in walk(path):
            out.append((os.path.basename(folder), sorted(folders), files))
        return sorted(out)

    path = tree(tmp_path)
    refused(visited, path, match="the folders that os.walk goes to next")
    same(read, lambda: (path,))


def consumed(iterators):
    out = []
    for values in iterators():
        out.append(next(values))
        out.append(sorted(values))
    return out


LISTS = [[3, 1, 2], [6, 5], [7]]


def grouped_pairs():
    pairs = [(1, 2), (1, 3), (2, 4)]
    groups = itertools.groupby(pairs, lambda pair: pair[0])
    return (map(lambda pair: pair[1], group) for _, group in groups)


@pytest.mark.parametrize(
    "iterators",
    [
        lambda: map(iter, LISTS),
        lambda: [iter(values) for values in LISTS],
        lambda: [map(str, values) for values in LISTS],
        lambda: [filter(None, values) for values in LISTS],
        lambda: [zip(values, "abc") for values in LISTS],
        lambda: [enumerate(values) for values in LISTS],
        lambda: [reversed(values) for values in LISTS],
        grouped_pairs,
    ],
)
def test_iterators_made_for_the_loop(iterators):
    same(consumed, lambda: (iterators,))


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="itertools cannot be sent")
def test_slices_of_lists_as_iterators():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        same(consumed, lambda: (lambda: [itertools.islice(v, 2) for v in LISTS],))


def test_an_iterator_that_is_shared():
    def first_two(iterators):
        out = []
        for values in iterators():
            out.append((next(values), next(values)))
        return out

    numbers = iter(range(99))
    refused(first_two, lambda: [numbers, numbers], match="changes an item")
    refused(first_two, lambda: [numbers], match="changes an item")
    refused(
        first_two, lambda: [map(str, numbers), map(str, numbers)], match="changes an"
    )


def test_files_that_are_open():
    def read(paths):
        out = []
        for file in [open(path) for path in paths]:  # noqa: SIM115
            out.append(file.read())
        return out

    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        same(read, lambda: ([__file__, __file__],))


def test_lists_need_no_copies(monkeypatch):
    """Items that only pass through ``enumerate`` and ``zip`` are not pickled
    one by one: nothing can change them on the way."""
    rows = [[i] for i in range(4)]
    plain = (
        enumerate(rows),
        zip(rows, itertools.repeat(rows)),
        tqdm.tqdm(rows, disable=True),
        iter(np.ones((2, 2))),
    )
    assert all(map(parallelize._only_lists, plain))
    assert not parallelize._only_lists(map(list, rows))
    assert not parallelize._only_lists(row for row in rows)


def test_functions_of_an_item_that_share_a_variable():
    def counter(count):
        def add():
            nonlocal count
            count += 1

        return add, lambda: count

    def counted(counters):
        out = []
        for add, read in counters():
            add()
            add()
            out.append(read())
        return out

    same(counted, lambda: (lambda: (counter(i) for i in range(4)),))
    same(counted, lambda: (lambda: [counter(i) for i in range(4)],))
    one = counter(0)
    refused(counted, lambda: [one, one], match="changes an item")


def test_functions_defined_before_the_loop_that_share_a_variable():
    def counted(n):
        count = 0

        def reset():
            nonlocal count
            count = 0

        def add():
            nonlocal count
            count += 1
            return count

        out = []
        for i in range(n):
            reset()
            add()
            out.append(add() + i)
        reset()
        return out

    refused(counted, 4, match="`count`")


def test_a_record_of_a_recarray_can_be_written():
    same(doubled_records(lambda n: records(n).view(np.recarray)))


# --------------------------------------------------------------------------
# 4. A pass runs where nothing was imported yet
# --------------------------------------------------------------------------


def run_script(tmp_path, text, *arguments):
    """What a script prints and writes to stderr, in a process of its own."""
    path = tmp_path / "script.py"
    path.write_text(text)
    done = subprocess.run(
        [sys.executable, str(path), *arguments],
        capture_output=True,
        encoding="utf-8",  # some write bytes, in this encoding or in none
        errors="backslashreplace",
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), *sys.path])},
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout, done.stderr


def same_script(tmp_path, text):
    """The script prints the same with its loop divided; returns that."""
    marked = "@cluster(parallel=True, cores=2)"
    assert marked in text
    plain = run_script(tmp_path, text.replace(marked, ""))
    assert run_script(tmp_path, text) == plain
    return plain


def test_a_module_that_draws_numbers_when_it_is_imported(tmp_path):
    (tmp_path / "draws_at_import.py").write_text(
        "import random\nimport numpy as np\n"
        "TOKEN = random.random(), np.random.rand()\n"
        "def value(i): return i\n"
    )
    out, _ = same_script(
        tmp_path,
        """
import random
import numpy as np
from clustrix import cluster
import draws_at_import

@cluster(parallel=True, cores=2)
def seeded(n):
    out = []
    for i in range(n):
        random.seed(i)
        np.random.seed(i)
        import draws_at_import
        out.append((draws_at_import.value(i), random.random(), np.random.rand()))
    return out

@cluster(parallel=True, cores=2)
def without_numbers(n):
    out = []
    for i in range(n):
        import draws_at_import
        out.append(draws_at_import.value(i))
    return out

if __name__ == "__main__":
    print(without_numbers(4), seeded(4))
""",
    )
    assert out.startswith("[0, 1, 2, 3]")


def test_a_draw_beside_an_import_is_still_seen(tmp_path):
    (tmp_path / "draws_at_import.py").write_text("import random\nrandom.random()\n")
    run_script(
        tmp_path,
        """
import random
from clustrix import LoopError, cluster

@cluster(parallel=True, cores=2)
def drawn(n):
    out = []
    for i in range(n):
        import draws_at_import
        out.append(random.random())
    return out

if __name__ == "__main__":
    try:
        drawn(4)
    except LoopError as error:
        assert "global generator" in str(error)
    else:
        raise SystemExit("not refused")
""",
    )


def test_a_module_that_keeps_the_stream(tmp_path):
    (tmp_path / "keeps_stdout.py").write_text(
        "import sys\n"
        "OUT = sys.stdout\n"
        "def say(text, file=sys.stdout):\n"
        "    print(text, file=file)\n"
        "    OUT.write(text + '\\n')\n"
        "print('imported')\n"
    )
    out, _ = same_script(
        tmp_path,
        """
from clustrix import cluster
import keeps_stdout

@cluster(parallel=True, cores=2)
def said(n):
    for i in range(n):
        keeps_stdout.say(f"pass {i}")
        print("and", i)

if __name__ == "__main__":
    said(3)
    said(3)
    print("end")
""",
    )
    assert out.count("pass 1") == 4 and out.count("imported") == 1


def test_bytes_and_encodings(tmp_path):
    out, _ = same_script(
        tmp_path,
        """
import sys
from clustrix import cluster

@cluster(parallel=True, cores=2)
def written(n):
    failed = []
    for i in range(n):
        print("text", i, end=" ")
        sys.stdout.flush()
        for byte in "h\\u00e9 \\u4f60\\n".encode():
            sys.stdout.buffer.write(bytes([byte]))
        try:
            print("\\udc80")
        except UnicodeEncodeError as error:
            failed.append(error.reason)
        failed.append((sys.stdout.encoding, sys.stdout.errors, sys.stdout.isatty()))
        failed.append((sys.stderr.encoding, sys.stderr.errors))
    return failed

if __name__ == "__main__":
    print(written(3))
""",
    )
    assert "h\u00e9 \u4f60" in out


LOGGING = """
import logging, sys
from clustrix import cluster

{before}

@cluster(parallel=True, cores=2)
def logged(n):
    for i in range(n):
        {body}

if __name__ == "__main__":
    logged(4)
    logging.getLogger("other").warning("after the loop")
"""


@pytest.mark.parametrize(
    "before, body",
    [
        # A handler added once, where there is none yet.
        (
            "log = logging.getLogger('mine')",
            """if not log.handlers:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
            log.addHandler(handler)
        log.warning("pass %d", i)""",
        ),
        # There is one.
        (
            "log = logging.getLogger('mine')\n"
            "log.addHandler(logging.StreamHandler(sys.stdout))\nlog.propagate = False",
            """if not any(isinstance(h, logging.StreamHandler) for h in log.handlers):
            log.addHandler(logging.StreamHandler(sys.stdout))
        log.warning("pass %d", i)""",
        ),
        (
            "log = logging.getLogger('mine')",
            """logging.basicConfig(level=logging.INFO, format="%(message)s")
        log.info("pass %d", i)""",
        ),
        (
            "log = logging.getLogger('mine')",
            """logging.basicConfig(
            level=logging.INFO, format="%(funcName)s %(lineno)d %(message)s",
            stream=sys.stdout)
        log.info("pass %d", i)""",
        ),
        ("log = None", """logging.info("no"); logging.warning("pass %d", i)"""),
        ("log = logging.getLogger('mine')", """log.warning("pass %d", i)"""),
        (
            # Clustrix itself says at this level what it does.
            "logging.getLogger('clustrix').setLevel('WARNING')\n"
            "logging.basicConfig(level=logging.DEBUG, stream=sys.stdout,"
            " format='%(filename)s %(funcName)s %(message)s')",
            """logging.getLogger("a.b").debug("pass %d", i)
        print(len(logging.getLogger().handlers))""",
        ),
    ],
)
def test_logging_as_in_an_ordinary_loop(tmp_path, before, body):
    out, error = same_script(tmp_path, LOGGING.format(before=before, body=body))
    assert "pass 3" in out + error


def test_a_traceback_that_a_pass_makes():
    def helper(x):
        return 1 / x

    def caught(n):
        out = []
        for i in range(n):
            try:
                helper(0 * i)
            except ZeroDivisionError:
                out.append(traceback.format_exc())
            frame = sys._getframe()
            out.append((frame.f_code.co_name, frame.f_lineno, frame.f_code.co_filename))
        return out

    found = same(caught)
    assert "return 1 / x" in found[1] and "in caught" in found[1]


def test_a_traceback_of_a_function_without_a_file():
    """As in a notebook cell, which the process of a piece cannot read."""
    source = (
        "def caught(n):\n"
        "    out = []\n"
        "    for i in range(n):\n"
        "        try:\n"
        "            1 / (i - i)\n"
        "        except ZeroDivisionError:\n"
        "            out.append(traceback.format_exc())\n"
        "    return out\n"
    )
    name = "<a cell of test_loops_of_review_j>"
    linecache.cache[name] = (len(source), None, source.splitlines(True), name)
    space = {"traceback": traceback, "__name__": __name__}
    exec(compile(source, name, "exec"), space)
    assert "1 / (i - i)" in same(space["caught"])[1]


# --------------------------------------------------------------------------
# 5. Loops that were refused and need not be
# --------------------------------------------------------------------------


def test_a_helper_that_reads_the_loop_variable():
    def doubled(n):
        def value():
            return 2 * i, [i]

        out = []
        for i in range(n):
            out.append(value())
        return out

    def moved(pairs):
        def both():
            nonlocal k
            k += 1
            return k, v, len(pairs)

        out = {}
        for k, v in pairs:
            first = both()
            v = -v
            out[k] = first, both(), (lambda: (k, v))()
        return out

    def initial(n):
        i = "before"
        read = lambda: i  # noqa: E731
        out = [read()]
        for i in range(n):
            out.append(read())
        return out

    same(doubled, lambda: (5,))
    same(moved, lambda: ([(1, 2), (5, 6), (9, 3)],))
    same(initial, lambda: (4,))


def test_a_helper_that_reads_what_a_pass_sets_later():
    def stale(n):
        def value():
            return j

        out = []
        j = -1
        for i in range(n):
            out.append(value())
            j = i
        return out

    def after(n):
        def value():
            return i

        out = []
        for i in range(n):
            out.append(i)
        return out, value()

    def kept(n):
        functions = [lambda: i]
        out = []
        for i in range(n):
            out.append(i)
        return out, functions[0]()

    for function in (stale, after, kept):
        refused(
            function, lambda: (4,), match="a function defined before the loop reads"
        )


def test_rows_of_the_collector_in_a_dict():
    def centered(n):
        table = np.arange(2.0 * n).reshape(n, 2)
        for row in ({"at": j, "of": [v]} for j, v in enumerate(table)):
            table[row["at"]] = row["of"][0] - row["of"][0].mean()
        return table

    def shifted(n):
        table = np.arange(2.0 * n).reshape(n, 2)
        for row in ({"at": j, "of": [v]} for j, v in enumerate(table)):
            table[(row["at"] + 1) % n] = row["of"][0] * 2
        return table

    same(centered, lambda: (5,))
    refused(shifted, 5, match="An earlier pass has changed this item")


def test_a_query_by_another_name():
    pd = pytest.importorskip("pandas")

    def chosen(n):
        df = pd.DataFrame({"x": range(n)})
        cap, text, query = 3, "x < @cap", df.query
        out = []
        for i in range(n):
            out.append(query(text, engine="python").x.tolist() + [i])
        return out

    same(chosen, lambda: (5,))


def test_a_cell_under_a_magic(tmp_path):
    pytest.importorskip("IPython")
    out, _ = run_script(
        tmp_path,
        '''
from IPython.core.interactiveshell import InteractiveShell

CELL = """%%time
from clustrix import cluster

@cluster(parallel=True, cores=2)
def squares(n):
    out = []
    for i in range(n):
        out.append(i ** 2)
    return out
print(squares(4))
"""

if __name__ == "__main__":
    shell = InteractiveShell.instance()
    for cell in (CELL, CELL.replace("** 2", "** 3"), "squares(3)"):
        result = shell.run_cell(cell, store_history=True)
        result.raise_error()
    print(result.result)
''',
    )
    assert "[0, 1, 4, 9]" in out and "[0, 1, 8, 27]" in out and "[0, 1, 8]" in out


# --------------------------------------------------------------------------
# 6. Found by tests/property/random_loops.py
# --------------------------------------------------------------------------


def test_a_dict_of_different_collectors():
    def kept(n):
        out = {"rows": [], "names": set(), "count": 0, "sums": np.zeros(2)}
        for i in range(n):
            row, part = [i], np.ones(2)
            out["rows"].append(row)
            out["names"].add(str(i))
            out["count"] += i
            out["sums"] += part
            row.append(-1)
            part *= 0
        return out

    same(kept, lambda: (4,))


def test_the_order_in_which_a_set_is_added_to_a_list():
    def added(n):
        out = []
        for i in range(n):
            found = {i, i + 1}
            out += found
            found.add(100)
            out += found
            out.extend(found)
        return out

    same(added, lambda: (6,))


def test_a_column_of_objects_keeps_an_array():
    pd = pytest.importorskip("pandas")

    def kept(n):
        frame = pd.DataFrame({"a": [None] * n}, dtype=object)
        out = []
        for i in range(n):
            value = np.array(i * 1.0)
            frame.at[i, "a"] = value
            out.append(value)
        return [one is other for one, other in zip(frame["a"], out)]

    def changed(n):
        frame = pd.DataFrame({"a": [None] * n}, dtype=object)
        for i in range(n):
            value = np.array(i * 1.0)
            frame.at[i, "a"] = value
            value += 1
        return frame

    same(kept, lambda: (4,))
    refused(changed, 4, match="the same pass changes afterwards")


def test_a_value_that_a_slice_does_not_take():
    def assigned(n):
        out, failed = [0] * n, []
        for i in range(n):
            try:
                out[i : i + 1] = np.array(1.0)
            except TypeError as error:
                failed.append(str(error))
        return out, failed

    same(assigned, lambda: (4,))


def test_an_array_added_to_a_tuple():
    def added(n):
        out = ()
        for i in range(n):
            out += np.ones((2, 1)) * i
        return out

    refused(added, 4, match="adds an array to a list or a tuple")


def test_an_array_added_to_a_list_that_is_also_appended_to():
    """``a_list += an_array`` makes an array: NumPy's addition."""

    def added(n):
        out = [[0.0, 0.0]]
        for i in range(n):
            out += np.ones((1, 2))
            out.append(i)
        return out

    refused(added, 4, match="use a list and extend")


def test_a_refusal_that_the_pass_catches():
    def caught(n):
        out = ()
        for i in range(n):
            try:
                out += np.ones(1)
            except Exception:
                pass
        return out

    refused(caught, 4, match="adds an array to a list or a tuple")


def test_what_a_failed_extend_leaves():
    def left(n):
        out = collections.defaultdict(list)
        for i in range(n):
            try:
                out[i].extend(i)
            except TypeError:
                pass
        return out

    same(left, lambda: (4,))


def test_a_variable_of_an_earlier_pass_under_a_try():
    def differences(xs):
        out = []
        for x in xs:
            if x == 3:
                previous = 0
            try:
                out.append(x - previous)
            except Exception:
                out.append(0)
            if x:
                previous = x
        return out

    def suppressed(xs):
        out = []
        for x in xs:
            if x == 3:
                previous = 0
            with contextlib.suppress(Exception):
                out.append(x - previous)
            if x:
                previous = x
        return out

    def own(xs):
        out = []
        for x in xs:
            try:
                half = 1 / x
            except ZeroDivisionError as error:
                half = str(error)
            with contextlib.suppress(AttributeError):
                out.append(half)
                half.missing  # noqa: B018
        return out

    refused(differences, [3, 5, 4], match="`previous` has no value in this pass")
    refused(suppressed, [3, 5, 4], match="`previous` has no value in this pass")
    same(own, lambda: ([0, 2, 4],))


def test_an_ordered_dict_keeps_what_it_is_given():
    def kept(n):
        out = collections.OrderedDict()
        for i in range(n):
            row = [i]
            out[i] = row
            row.append(-1)
        return out

    same(kept, lambda: (4,))


def test_a_generator_in_a_data_frame():
    def frame(n):
        data = pd.DataFrame({"draws": [np.random.default_rng(3)]})
        out = []
        for _ in range(n):
            out.append(data.draws.iloc[0].integers(0, 100))
        return out

    def series(n):
        data = pd.Series([random.Random(3)])
        return [data[0].random() for _ in range(n)]

    refused(frame, 4, match="draws random numbers from a generator in `data`")
    refused(series, 4, match="draws random numbers from a generator in `data`")


def test_memory_that_a_generator_fills_again():
    def chunks(n):
        chunk = bytearray(10)
        for i in range(n):
            chunk[:] = bytes([i]) * 10
            yield memoryview(chunk)[1:-2]

    def sums(n):
        return [(sum(part), part.shape) for part in chunks(n)]

    def kept(n):
        table = memoryview(np.arange(6.0).reshape(2, 3))
        out = []
        for i in range(n):
            part = memoryview(bytearray([i, 2]))
            part[1] = 9
            out.append((part, memoryview(b""), table, memoryview(b"ab")))
        return [(v.format, v.shape, v.readonly, v.tolist()) for p in out for v in p]

    same(kept, lambda: (5,))
    same(sums, lambda: (5,))


def test_the_stream_from_before_the_loop_is_the_one_of_the_passes(capsys):
    """``log`` is where the program prints, also while ``sys.stdout`` is not."""

    def kept(n):
        log = sys.stdout
        out = []
        for i in range(n):
            text = io.StringIO()
            with contextlib.redirect_stdout(text):
                print("hidden", i)
                print("shown", i, file=log)
                log.write("also\n")
            out.append((text.getvalue(), log is sys.stdout, log is sys.stderr))
        return out

    def swapped(n):
        before = sys.stdout
        out = []
        for i in range(n):
            sys.stdout = text = io.StringIO()
            try:
                print("hidden", i)
            finally:
                sys.stdout = before
            print("shown", i)
            out.append(text.getvalue())
        return out

    for loop in (kept, swapped):
        same(loop, lambda: (4,))
        printed = capsys.readouterr().out.splitlines()
        assert printed == printed[: len(printed) // 4] * 4
        assert sum(line.startswith("shown") for line in printed) == 16


def test_a_gradient_that_passes_add_to_is_a_change():
    torch = pytest.importorskip("torch")

    def of_a_tensor(n):
        weight = torch.ones(2, requires_grad=True)
        out = []
        for i in range(n):
            (weight * i).sum().backward()
            out.append(weight.grad.tolist())
        return out

    def of_a_model(model, n):
        out = []
        for i in range(n):
            model(torch.ones(1, 2) * i).sum().backward()
            out.append(model.weight.grad.tolist())
        return out

    def own(n):
        weight = torch.ones(2, requires_grad=True)
        out = []
        for i in range(n):
            (grad,) = torch.autograd.grad((weight * i).sum(), weight)
            out.append(grad.tolist())
        return out

    refused(of_a_tensor, 4, match="the loop changes `weight`")
    with pytest.warns(UserWarning, match="the loop changed `model`"):
        cluster(parallel=True, cores=2)(of_a_model)(torch.nn.Linear(2, 1), 4)
    same(own, lambda: (4,))


def test_a_pass_that_takes_an_item_of_the_loop():
    def pairs(lines):
        lines = iter(lines)
        out = []
        for name in lines:
            out.append((name, next(lines, None)))
        return out

    def numbered(lines):
        lines = iter(lines)
        return [(i, name, next(lines, None)) for i, name in enumerate(lines)]

    def zipped(lines):
        lines = iter(lines)
        return [(name, value) for name, value in zip(lines, lines)]

    refused(pairs, "abcd", match=r"`lines` too.*go over `zip\(lines, lines\)`")
    refused(numbered, "abcd", match="`lines` too")
    same(zipped, lambda: ("abcdef",))


def test_a_row_that_was_added_is_written_to():
    torch = pytest.importorskip("torch")

    def rows(make, n):
        out = []
        for i in range(n):
            table = make(i)
            out.extend(table)
            out[-1][0] = 6
            table += 5
        return [row.tolist() for row in out]

    def parts(n):
        out = []
        for i in range(n):
            one = [i]
            out += (one, [i])
            out[-2][0] = 6
            one.append(len(one) + one[0])
        return out

    def placed(n):
        out = [None] * n
        for i in range(n):
            table = np.array([[i, 1.5]])
            out[i : i + 1] = table
            out[i][0] = 6
            table += 5
        return [row.tolist() for row in out]

    def reshaped(n):
        out = [None] * n
        for i in range(n):
            out[i : i + 1] = [np.arange(4.0).reshape(2, 2)]
            out[i][0] = 6
        return [table.tolist() for table in out]

    refused(placed, 4, match="may change an object that the same pass has stored")
    same(reshaped, lambda: (4,))
    same(rows, lambda: (lambda i: np.array([[i, 1.5], [2, 3]]), 4))
    same(rows, lambda: (lambda i: torch.ones(2, 2) * i, 4))
    same(parts, lambda: (4,))


def test_one_number_of_a_column_of_a_tensor():
    torch = pytest.importorskip("torch")

    def columns(n):
        out = []
        for i in range(n):
            scores = torch.ones(1, 3) * i
            out.append(scores[:, 1])
            out.append(scores[:0, 1])
        return [column.tolist() for column in out]

    same(columns, lambda: (4,))


def test_what_a_generator_deep_in_something_is_called():
    def deep(n):
        held = {"r": [(random.Random(3), 1)]}
        return [held["r"][0][0].random() for _ in range(n)]

    refused(
        deep, 4, match=r"numbers from a generator in `held` \(a Random\), which was"
    )


def _adding(draw, start, add):
    """A loop that adds ``add`` to what ``start`` is, and reads the total in
    each pass with the function that ``draw`` makes."""
    space = {"collections": collections, "functools": functools, "np": np}
    space.update({"Held": Held, "__name__": __name__})
    reader, call = draw
    source = (
        f"def total(n):\n    out, kept = {start}, []\n    {reader}\n"
        f"    for i in range(n):\n        kept.append(repr({call}))\n"
        f"        {add}\n    return kept, out\n"
    )
    name = f"<total {reader} {add}>"
    linecache.cache[name] = (len(source), None, source.splitlines(True), name)
    exec(compile(source, name, "exec"), space)  # noqa: S102
    return space["total"]


class Held:
    def __init__(self, call):
        self.call = call

    def ask(self):
        return self.call()


READS = {
    "def": ("def full(): return out", "full()"),
    "lambda": ("full = lambda: out", "full()"),
    "nested": ("made = lambda: lambda: out", "made()()"),
    "default": ("def full(f=lambda: out): return f()", "full()"),
    "container": ("held = {'f': [lambda: out]}", "held['f'][0]()"),
    "partial": ("full = functools.partial(lambda a: out, 1)", "full()"),
    "method": ("ask = Held(lambda: out).ask", "ask()"),
}
TOTALS = {
    "count": ("0", "out += 1"),
    "product": ("1.5", "out *= 2"),
    "text": ("''", "out += 'x'"),
    "tuple": ("()", "out += (i,)"),
    "flag": ("False", "out |= i == 2"),
    "frozenset": ("frozenset()", "out |= {i}"),
    "list": ("[]", "out.append(i)"),
    "array": ("np.zeros(2)", "out += i"),
    "counter": ("collections.Counter()", "out['a'] += i"),
}


@pytest.mark.parametrize("kind", TOTALS)
@pytest.mark.parametrize("read", READS)
def test_a_total_that_a_function_reads(read, kind):
    """``if not full(): kept.append(i)``: each piece saw the total as it was
    before the loop."""
    loop = _adding(READS[read], *TOTALS[kind])
    refused(loop, 6, match="the loop collects into `out`, and also reaches it through")


def test_a_total_that_a_function_changes_or_may_read():
    def changed(n):
        total, out = 0, []

        def jump():
            nonlocal total
            total += 10
            return 1

        for _ in range(n):
            out.append(jump())
            total += 1
        return out, total

    def hidden(n):
        total, out = 0, []

        def read():
            try:
                return total + 1
            except Exception:
                return 0

        for _ in range(n):
            out.append(read())
            total += 1
        return out, total

    def not_read(n):
        total, out = 0, []

        def twice(x, more=False):
            return total if more else 2 * x

        for i in range(n):
            out.append(twice(i))
            total += i
        return out, total, twice(0, True)

    refused(changed, 4, match="also reaches it through `jump`")
    refused(hidden, 4, match="also reaches it through `read`")
    same(not_read, lambda: (4,))


def test_a_total_that_what_gives_the_items_reads():
    """All the items are listed before the first pass."""

    def until(n):
        found, out = 0, []

        def numbers():
            i = 0
            while found < 3 and i < n:
                yield i
                i += 1

        for i in numbers():
            out.append(i)
            found += 1
        return out

    def expression(n):
        found, out = 0, []
        open_ones = (i for i in range(n) if found < 3)
        for i in open_ones:
            out.append(i)
            found += 1
        return out

    def argument(xs):
        done, out = set(), []

        def left(known):
            for x in xs:
                if x not in known:
                    yield x

        todo = left(done)
        for x in todo:
            out.append(x)
            done.add(x)
        return out

    def grown(n):
        out = list(range(n))
        todo = iter(out)
        for i in todo:
            if i < n:
                out.append(i + n)
        return out

    def own(n):
        total = 0
        for i in (2 * j for j in range(n)):
            total += i
        return total

    def of_a_library(n):
        table = pd.DataFrame({"a": range(n), "b": 0.0})
        for i, row in table.iterrows():
            table.at[i, "b"] = 2 * row["a"]
        return table

    same(of_a_library, lambda: (4,))
    what = "through what the loop goes over"
    refused(until, 9, match=what)
    refused(expression, 9, match=what)
    refused(argument, [1, 1, 2], match=what)
    refused(grown, 3, match=what)
    same(own, lambda: (4,))


@pytest.mark.parametrize("where", ["a module", "the script"])
def test_a_global_total_that_a_function_reads(tmp_path, where):
    text = """
from clustrix import cluster, LoopError

count, seen = 0, []

def full():
    return count >= 3

def length():
    return len(seen)

@cluster(parallel=True, cores=2)
def counted(n):
    global count
    count = 0
    out = []
    for i in range(n):
        if not full():
            out.append(i)
        count += 1
    return out

@cluster(parallel=True, cores=2)
def listed(n):
    global seen
    seen = []
    out = []
    for i in range(n):
        out.append(length())
        seen.append(i)
    return out

@cluster(parallel=True, cores=2)
def added(n):
    global count
    count = 0
    for i in range(n):
        count += i
    return count, full()

def check():
    for loop, name in ((counted, "count"), (listed, "seen")):
        try:
            print("wrong", loop(6))
        except LoopError as error:
            assert f"collects into `{name}`, and also reaches it" in str(error), error
            print("refused")
    print(added(4), count)
"""
    (tmp_path / "totals.py").write_text(text)
    script = tmp_path / "script.py"
    script.write_text(
        "import totals; totals.check()" if where == "a module" else text + "\ncheck()"
    )
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert done.stdout.split("\n")[:3] == ["refused", "refused", "(6, True) 6"], (
        done.stdout + done.stderr
    )


def test_what_is_defined_in_a_pass_has_its_ordinary_name():
    def names(n):
        out = []
        for i in range(n):

            class Row:
                def read(self):
                    return (lambda v=i: v).__qualname__

            out.append((Row.__qualname__, Row().read(), (lambda: i).__qualname__))
        return out

    same(names, lambda: (3,))
