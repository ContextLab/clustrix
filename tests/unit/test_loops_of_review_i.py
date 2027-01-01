"""The loops that the third pair of reviews found wrong, by mechanism."""

import collections
import dataclasses
import itertools
import os
import threading
import warnings

import numpy as np
import pandas as pd
import pytest
import tqdm

import clustrix.loop_workers
from clustrix import LoopError, cluster
from clustrix.config import configure
from clustrix.parallelize import plan, run_here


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
# A. An item is what the iterator yielded, when it yielded it
# --------------------------------------------------------------------------


class Reader:
    """Reads into one buffer, as file readers and some loaders do."""

    def __init__(self, n, wrap=lambda buffer, i: buffer):
        self.n, self.wrap = n, wrap

    def __iter__(self):
        buffer = np.zeros(3)
        for i in range(self.n):
            buffer[:] = i // 2  # the first two are equal
            yield self.wrap(buffer, i)


@dataclasses.dataclass
class Frame:
    data: np.ndarray
    place: int


def frame_of(buffer, i):
    return Frame(buffer, i)


def total(item):
    if isinstance(item, dict):
        item = list(item.values())
    if isinstance(item, Frame):
        item = [item.data, item.place]
    if isinstance(item, (list, tuple)):
        return sum(total(part) for part in item)
    return float(item.sum() if hasattr(item, "sum") else item)


def totals(items):
    return [total(item) for item in items]


WRAPS = {
    "itself": lambda buffer, i: buffer,
    "part": lambda buffer, i: buffer[: i % 3 + 1],
    "pair": lambda buffer, i: (i, buffer),
    "in a list": lambda buffer, i: [buffer, i],
    "in a dict": lambda buffer, i: {"data": buffer, "i": i},
    "deep": lambda buffer, i: (i, (i, {"data": [buffer]})),
    "in an object": frame_of,
}


@pytest.mark.parametrize("name", WRAPS)
def test_an_iterator_that_fills_one_buffer(name):
    wrap = WRAPS[name]
    made = outcome(totals, lambda: (Reader(5, wrap),))[0]
    assert len(set(made[1:])) > 1
    for source in (
        *(lambda: Reader(5, wrap), lambda: iter(Reader(5, wrap))),
        lambda: enumerate(Reader(5, wrap)),
        lambda: map(lambda item: item, Reader(5, wrap)),
        lambda: zip(Reader(5, wrap), range(5)),
        lambda: tqdm.tqdm(Reader(5, wrap), disable=True),
    ):
        same(totals, lambda: (source(),))


def reused_late(n):
    buffer = np.zeros(2)
    for i in range(n):
        yield np.full(2, i) if i < n - 2 else buffer
        buffer += 1


def grows(n):
    seen = []
    for i in range(n):
        seen.append(i)
        yield seen


def test_other_ways_to_reuse():
    same(totals, lambda: (reused_late(6),))
    same(totals, lambda: (grows(4),))


Group = collections.namedtuple("Group", "key members")


def first_letters(groups):
    found = []
    for group in groups:
        key, members = group[-2:] if isinstance(group, tuple) else group
        found.append((key, [str(m) for m in members]))
    return found


WORDS = ["apple", "avocado", "bean", "beet", "corn"]


@pytest.mark.parametrize(
    "wrap",
    [
        lambda groups: groups,
        lambda groups: tqdm.tqdm(groups, disable=True),
        lambda groups: map(list, groups),
        lambda groups: (Group(*pair) for pair in groups),
        lambda groups: ([key, members] for key, members in groups),
        lambda groups: ((0, (key, members))[1] for key, members in groups),
    ],
)
def test_groups_of_itertools_at_any_depth(wrap):
    def groups():
        return (wrap(itertools.groupby(WORDS, lambda word: word[0])),)

    found = same(first_letters, groups)
    assert found[1] == ["tuple", "a", ["list", "apple", "avocado"]]


def groups_in_a_dict(words):
    counts = []
    for item in ({"members": g} for _, g in itertools.groupby(words, len)):
        counts.append(len(list(item["members"])))
    return counts


def test_a_group_in_a_dict():
    assert same(groups_in_a_dict, lambda: (WORDS,)) == ["list", 1, 1, 3]


def states(pairs, state):
    return [state[p] * g for p, g in pairs]


class Parameter:
    def __init__(self, value):
        self.value = value


def test_an_item_that_is_a_key_elsewhere():
    """``optimizer.state[p]``: an item that is not changed stays the object."""

    def arguments():
        parameters = [Parameter(i) for i in range(4)]
        state = {p: p.value for p in parameters}
        return ((p, 2) for p in parameters), state

    for cores in (1, 3):
        divided = cluster(parallel=True, cores=cores)(states)
        assert divided(*arguments()) == [0, 2, 4, 6]


def scaled(pairs):
    return [float(table[0, 0] * row.sum()) for table, row in pairs]


def test_a_large_array_in_every_item_is_not_sent_with_every_item():
    """One that stays and one that changes, in a tuple that must be copied:
    once to each of two pieces, and once more in the last item, which has not
    changed."""
    table, sizes = np.ones((400, 400)), []

    def pairs(n):
        row = np.zeros(8)
        for i in range(n):
            row += 1
            yield table, row

    def measured(function, calls):
        calls = list(calls)
        sizes.append(sum(len(call.dumps((function, tuple(call)))) for call in calls))
        yield from run_here(function, calls)

    expected = scaled(pairs(20))
    assert plan(scaled).run((pairs(20),), {}, 2, measured) == expected
    assert sizes[0] < 3.2 * table.nbytes


def test_rows_of_a_tensor_from_an_iterator():
    torch = pytest.importorskip("torch")
    table, sizes = torch.ones((500, 500)), []

    def rows(n):
        for i in range(n):
            yield table[i]
            table[i] += 1

    def measured(function, calls):
        calls = list(calls)
        sizes.append(sum(len(call.dumps((function, tuple(call)))) for call in calls))
        yield from run_here(function, calls)

    assert plan(totals).run((rows(20),), {}, 2, measured) == [500.0] * 20
    assert sizes[0] < 500_000  # all of the table twenty times is 20,000,000


def shares_the_list(n):
    out = []

    def pairs():
        for i in range(n):
            held = [out, i]
            yield held
            held.append(None)

    for held in pairs():
        out.append(len(held[0]))
    return out


def test_an_item_that_has_what_is_collected_into():
    refused(shares_the_list, 4, match="collects into `out`.*an item the loop goes over")


def prunes_numbered(folder):
    found = []
    for i, (_, folders, files) in enumerate(os.walk(folder)):
        del folders[:]
        found.append((i, files))
    return found


def sorts_folders(folder):
    found = []
    for _, folders, files in os.walk(folder):
        folders.sort(key=str, reverse=True)
        found.append(files)
    return found


@pytest.mark.parametrize("function", [prunes_numbered, sorts_folders])
def test_changing_the_folders_of_os_walk(function, tmp_path):
    for name in "ab":
        (tmp_path / name / "inner").mkdir(parents=True)
    refused(function, tmp_path, match="the folders that os.walk goes to next")


# --------------------------------------------------------------------------
# D. Exceptions and warnings, raised or collected
# --------------------------------------------------------------------------


class SiteError(Exception):
    """Formats its message, so that calling it again formats it twice."""

    def __init__(self, site, cause="none"):
        super().__init__(f"site {site} failed ({cause})")
        self.site = site


class SlotError(ValueError):
    __slots__ = ("code",)

    def __init__(self, code, *, where):
        super().__init__(where)
        self.code = code


@dataclasses.dataclass(frozen=True)
class DataError(Exception):
    at: int
    why: str = "bad"

    def __str__(self):
        return f"{self.why} at {self.at}"


class HasLock(Exception):
    def __init__(self, at):
        super().__init__("locked", at)
        self.at, self.lock = at, threading.Lock()


class NoisyWarning(UserWarning):
    def __init__(self, *, estimator, version):
        self.estimator, self.version = estimator, version

    def __str__(self):
        return f"{self.estimator} was made with version {self.version}"


def axis_error(i):
    try:
        np.sum(np.ones(3), axis=i + 5)
    except ValueError as error:
        return error


def file_error(i):
    try:
        open(f"/nowhere/{i}")
    except OSError as error:
        return error


def unicode_error(i):
    try:
        b"\xff".decode("ascii")
    except UnicodeDecodeError as error:
        return error


def chained(i):
    try:
        try:
            {}[i]
        except KeyError as first:
            raise SiteError(i) from first
    except SiteError as error:
        return error


ERRORS = {
    "formats": lambda i: SiteError(i, cause="x"),
    "slots": lambda i: SlotError(i, where="here"),
    "frozen": DataError,
    "numpy": axis_error,
    "file": file_error,
    "unicode": unicode_error,
    "lock": HasLock,
    "chained": chained,
    "warning": lambda i: NoisyWarning(estimator="SVC", version=i),
}


def described(error):
    if error is None:
        return None
    kept = {
        name: getattr(error, name, None)
        for name in ("site", "code", "at", "why", "axis", "ndim", "filename", "version")
    }
    return type(error), str(error), error.args, kept, described(error.__cause__)


def collects_errors(n, make):
    found = []
    for i in range(n):
        try:
            raise make(i)
        except Exception as error:
            found.append(error)
    return found


def raises(n, make):
    for i in range(n):
        if i == n - 1:
            raise make(i)


@pytest.mark.parametrize("name", ERRORS)
def test_an_error_arrives_as_it_was(name):
    make = ERRORS[name]
    plain_errors = [described(error) for error in collects_errors(3, make)]
    for cores in (1, 3):
        divided = cluster(parallel=True, cores=cores)
        found = divided(collects_errors)(3, make)
        assert [described(error) for error in found] == plain_errors
        with pytest.raises(type(make(2))) as raised:
            divided(raises)(3, make)
        assert described(raised.value) == plain_errors[2]
        for error in (*found, raised.value):
            notes = "".join(getattr(error, "__notes__", []))
            assert ("`lock` could not be sent" in notes) == (name == "lock")


def warns(n, make):
    for i in range(n):
        warnings.warn(make(i), stacklevel=1)


def test_a_warning_with_arguments_of_its_own(recwarn):
    make = ERRORS["warning"]
    for function in (warns, cluster(parallel=True, cores=2)(warns)):
        recwarn.clear()
        warnings.simplefilter("always")
        function(3, make)
        assert [described(w.message) for w in recwarn] == [
            described(make(i)) for i in range(3)
        ]


class Point:
    __slots__ = ("x", "__weight")

    def __init__(self, x):
        self.x, self.__weight = x, 2

    def value(self):
        return self.x * self.__weight


class Named(Point):
    def __init__(self, x):
        super().__init__(x)
        self.name = str(x)


def points(n, kind):
    found = []
    for i in range(n):
        found.append(kind(i))
    return [(p.value(), getattr(p, "name", None), hasattr(p, "y")) for p in found]


@pytest.mark.parametrize("kind", [Point, Named])
def test_an_object_with_slots(kind):
    same(points, lambda: (3, kind))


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
