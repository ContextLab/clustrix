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
def local_backend():
    configure(cluster_type="local", cluster_host=None)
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
