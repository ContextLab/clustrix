"""The loops that the third pair of reviews found wrong, by mechanism."""

import collections

import numpy as np
import pandas as pd
import pytest

import clustrix.loop_workers
from clustrix import LoopError, cluster
from clustrix.config import configure


@pytest.fixture(autouse=True)
def local_backend():
    configure(cluster_type="local", cluster_host=None)
    yield
    clustrix.loop_workers._close_shared_pool()


def plain(value):
    """``value`` as something ``==`` compares; NaN equals NaN."""
    if isinstance(value, (pd.Series, pd.DataFrame)):
        return [type(value).__name__, plain(np.asarray(value))]
    if isinstance(value, np.ndarray) or type(value).__module__ == "torch":
        return [type(value).__name__, plain(value.tolist())]
    if isinstance(value, (list, tuple, collections.deque)):
        return [type(value).__name__, *map(plain, value)]
    if isinstance(value, dict):
        return [type(value).__name__, *map(plain, value.items())]
    return "nan" if isinstance(value, float) and value != value else value


def outcome(function, arguments):
    """What a call did: its result or error, and its arguments afterwards."""
    given = arguments()
    try:
        result = plain(function(*given))
    except Exception as error:  # noqa: BLE001 - compared
        result = type(error), str(error)
    lists = [plain(a) for a in given if isinstance(a, (list, dict, np.ndarray))]
    return result, lists


def same(function, arguments=lambda: (4,)):
    """All ways of calling ``function`` agree; returns what it returns."""
    expected = outcome(function, arguments)
    for cores in (1, 2, 4):
        divided = cluster(parallel=True, cores=cores)(function)
        assert outcome(divided, arguments) == expected, f"cores={cores}"
    return expected[0]


def refused(function, *arguments, match):
    for cores in (1, 2):
        with pytest.raises(LoopError, match=match):
            cluster(parallel=True, cores=cores)(function)(*arguments)


# --------------------------------------------------------------------------
# B. An object that is found by identity stays that object
# --------------------------------------------------------------------------

MISSING = object()
MY_NAN = float("nan")


class Marker:
    """A marker with a name, as libraries write them."""

    def __repr__(self):
        return "<no value>"


ABSENT = Marker()


def counted(values):
    counts = collections.Counter()
    for value in values:
        counts[value] += 1
    return sorted(counts.values())


def not_missing(values):
    kept = []
    for i, value in enumerate(values):
        if value in (None, np.nan, ""):
            continue
        kept.append((i, value))
    return kept


def distinct(values):
    seen = set()
    for value in values:
        seen.add(value)
    return len(seen)


def by_value(values):
    places = collections.defaultdict(list)
    for i, value in enumerate(values):
        places[value].append(i)
    return sorted(places.values())


def looked_up(values, names):
    return [names.get(value, "?") for value in values]


WITH_MISSING = ["a", np.nan, "b", np.nan, "a", np.nan]


@pytest.mark.parametrize("dtype", ["object", None])
@pytest.mark.parametrize("function", [counted, not_missing, distinct, by_value])
def test_missing_values_of_a_text_column(function, dtype):
    same(function, lambda: (pd.Series(WITH_MISSING, dtype=dtype),))


def test_missing_values_in_other_places():
    same(counted, lambda: (WITH_MISSING,))
    same(counted, lambda: (np.array(WITH_MISSING, dtype=object),))
    same(distinct, lambda: (iter([(1, MY_NAN), (1, MY_NAN), (2, np.nan)]),))
    names = lambda: (WITH_MISSING, {np.nan: "missing", "a": "A"})  # noqa: E731
    assert same(looked_up, names)[2] == "missing"


def test_two_nans_are_two_objects():
    other = float("nan")
    assert same(counted, lambda: ([MY_NAN, other, MY_NAN, np.nan],)) == [
        "list",
        *[1, 1, 2],
    ]


def marks(n, marker):
    found = []
    for i in range(n):
        found.append(marker if i % 2 else i)
    return [value is marker for value in found]


@pytest.mark.parametrize("marker", [MISSING, ABSENT, np.nan, MY_NAN])
def test_a_marker_comes_back_as_itself(marker):
    assert same(marks, lambda: (4, marker)) == ["list", False, True, False, True]


def made_in_a_pass(n):
    pairs = []
    for _ in range(n):
        marker, number = object(), float("nan")
        pairs.append((marker, marker, number, number))
    flat = [value for pair in pairs for value in pair]
    return [a is b and c is d for a, b, c, d in pairs], len(set(map(id, flat)))


def test_markers_made_in_a_pass():
    assert same(made_in_a_pass) == ["tuple", ["list", *[True] * 4], 8]


def test_a_marker_imported_from_a_module(tmp_path, monkeypatch):
    """``lookup`` is imported where the piece runs; ``MISSING`` must be that
    module's too."""
    (tmp_path / "helpm_i.py").write_text(
        "MISSING = object()\n"
        "class Nothing: pass\n"
        "NOTHING = Nothing()\n"
        "def lookup(k): return {1: MISSING, 2: NOTHING}.get(k, k)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import helpm_i
    from helpm_i import MISSING, NOTHING, lookup

    def known(keys, missing, nothing):
        found = []
        for key in keys:
            value = lookup(key)
            if value is missing:
                continue
            found.append("nothing" if value is nothing else value)
        return found

    same(known, lambda: ([0, 1, 2, 3], MISSING, NOTHING))
    assert marks(2, helpm_i.MISSING) == [False, True]


class Empty:
    pass


def fills_in(n, empty):
    made = []
    for i in range(n):
        setattr(empty, "value", i)
        made.append(empty)
    return made


def test_an_object_that_gets_attributes_is_not_a_marker():
    with pytest.warns(UserWarning, match="the loop changed `empty`"):
        found = cluster(parallel=True, cores=1)(fills_in)(2, Empty())
    assert [value.value for value in found] == [1, 1]


# --------------------------------------------------------------------------
# E. What is derived from a collector
# --------------------------------------------------------------------------


def through(make):
    """A loop that writes to an array and reads it through ``make(array)``."""

    def loop(n):
        out = np.zeros(n)
        reach = make(out)
        for i in range(n):
            out[i] = reach() + 1
        return out

    return loop


class Holding:
    def __init__(self, value):
        self.value = value


def in_an_attribute(n):
    out = np.zeros(n)
    held = Holding(out[:])
    for i in range(n):
        out[i] = held.value.sum() + 1
    return out


def in_a_list(n):
    out = np.zeros(n)
    held = [out[:2], out[2:]]
    for i in range(n):
        out[i] = held[0].sum() + held[1].sum() + 1
    return out


def in_a_closure(n):
    out = np.zeros(n)
    view = out.reshape(2, -1)

    def total():
        return view.sum()

    for i in range(n):
        out[i] = total() + 1
    return out


def in_a_memoryview(n):
    out = np.zeros(n)
    view = memoryview(out)
    for i in range(n):
        out[i] = sum(view) + 1
    return out


def bound_method(n):
    out = np.zeros(n)
    total = out.sum
    for i in range(n):
        out[i] = total() + 1
    return out


def keys_of_a_dict(n):
    out = {}
    keys = out.keys()
    for i in range(n):
        out[i] = len(keys)
    return out


def bound_append(n):
    out = []
    push = out.append
    for i in range(n):
        out.append(i)
        push(-i)
    return out


@pytest.mark.parametrize(
    "function",
    [
        *(in_an_attribute, in_a_list, in_a_closure, in_a_memoryview),
        *(bound_method, keys_of_a_dict, bound_append),
    ],
)
def test_what_is_derived_from_a_collector(function):
    refused(function, 4, match="collects into `out`, and also reaches it")


def only_through_a_bound_method(n):
    out = []
    push = out.append
    for i in range(n):
        push(i)
    return out


def test_collecting_through_a_bound_method_alone():
    refused(only_through_a_bound_method, 4, match="changes `push` .a list.")


def tensor_view(torch, n):
    out = torch.zeros(n)
    view = out[1:]
    for i in range(n):
        out[i] = view.sum() + 1
    return out


def array_of_a_tensor(torch, n):
    out = torch.zeros(n)
    view = out.numpy()
    for i in range(n):
        out[i] = float(view.sum()) + 1
    return out


def tensor_of_an_array(torch, n):
    out = np.zeros(n)
    held = {"view": torch.from_numpy(out)}
    for i in range(n):
        out[i] = float(held["view"].sum()) + 1
    return out


@pytest.mark.parametrize(
    "function", [tensor_view, array_of_a_tensor, tensor_of_an_array]
)
def test_tensors_and_arrays_that_share_memory(function):
    torch = pytest.importorskip("torch")
    refused(function, torch, 4, match="collects into `out`, and also reaches it")


def normalised(table):
    for i, row in enumerate(table):
        table[i] = row / row.sum()
    return table


def reversed_rows(table):
    for i, row in enumerate(table[::-1]):
        table[i] = row + 1
    return table


def test_rows_of_the_array_that_is_written():
    """Right as long as every pass reads its own row before it is written."""
    same(normalised, lambda: (np.arange(1.0, 9).reshape(4, 2),))
    for cores in (1, 2):
        with pytest.raises(LoopError, match="An earlier pass has changed this item"):
            cluster(parallel=True, cores=cores)(reversed_rows)(np.zeros((4, 1)))


class _Collector:
    """A name of clustrix's own, which is no reason to refuse it."""

    def __init__(self, gain):
        self.gain = gain


def uses_a_class_of_that_name(n, collector):
    return [collector.gain * i for i in range(n)]


def test_a_class_of_the_user_with_the_name_of_the_stand_in():
    same(uses_a_class_of_that_name, lambda: (4, _Collector(2)))


def updates_attributes(frame, n):
    out = []
    for i in range(n):
        frame.attrs.update(run=i)
        out.append(len(frame))
    return out


def test_a_frame_with_a_column_named_called():
    frame = pd.DataFrame({"called": [1, 2], "x": [3, 4]})
    refused(updates_attributes, frame, 4, match="the loop changes `frame`")
