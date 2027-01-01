"""The loops that the fourth pair of reviews found wrong, by cause."""

import array
import collections
import dataclasses
import functools
import itertools
import warnings

import numpy as np
import pandas as pd
import pytest

import clustrix.loop_workers
from clustrix import cluster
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
    from clustrix import parallelize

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
