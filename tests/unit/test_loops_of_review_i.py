"""The loops that the third pair of reviews found wrong, by mechanism."""

import array
import collections
import contextlib
import dataclasses
import functools
import itertools
import logging
import os
import random
import subprocess
import sys
import threading
import warnings

import numpy as np
import pandas as pd
import pytest
import tqdm

import clustrix.loop_workers
from clustrix import LoopError, cluster, parallelize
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
# C. What a pass logs, the caller's handlers show
# --------------------------------------------------------------------------

LOG = logging.getLogger("tests.review_i")


def helper_that_logs(i):
    LOG.info("in a helper: %d", i)


def logs_in_every_way(n):
    for i in range(n):
        values = [i]
        LOG.info("plain %s", values)
        values.append("changed later")
        LOG.debug("not shown")
        LOG.log(35, "a level of its own")
        LOG.info(*("starred %s", i))
        LOG.info("extra", extra={"run": i, "lock": threading.Lock()})
        logging.getLogger("tests.review_i.child").warning("child %d", i)
        logging.getLogger(f"made.in.pass{i}").error("new")
        logging.error("root %d", i)
        helper_that_logs(i)
        LOG.warning("with a stack", stack_info=True)
        try:
            [][i]
        except IndexError:
            LOG.exception("failed %d", i)
            LOG.warning("failed again", exc_info=True)
        print("printed", i)


class Formats(logging.Handler):
    """What a handler of the caller's makes of each record."""

    def __init__(self):
        super().__init__()
        self.seen = []
        self.setFormatter(
            logging.Formatter(
                "%(levelname)s %(name)s %(filename)s:%(lineno)d %(module)s "
                "%(funcName)s %(process)d %(threadName)s %(message)s"
            )
        )

    def emit(self, record):
        text = self.format(record)
        if "Traceback" in text:
            text = text.replace("~", "").replace("^", "")
            text = "\n".join(line.rstrip() for line in text.split("\n") if line.strip())
        elif record.stack_info:
            text = text.split("\n")[0]
        self.seen.append((text, getattr(record, "run", None)))


def test_every_way_of_logging(capsys):
    root, seen = logging.getLogger(), []
    LOG.setLevel(logging.INFO)
    for cores in (None, 1, 3):
        handler = Formats()
        root.addHandler(handler)
        try:
            if cores is None:
                logs_in_every_way(3)
            else:
                cluster(parallel=True, cores=cores)(logs_in_every_way)(3)
        finally:
            root.removeHandler(handler)
        seen.append((handler.seen, capsys.readouterr().out))
    assert len(seen[0][0]) == 3 * 11
    for divided in seen[1:]:
        for now, then in zip(divided[0], seen[0][0], strict=True):
            assert now == then
        assert divided == seen[0]


WITHOUT_HANDLERS = """
import logging, sys
from clustrix import cluster

def work(n):
    for i in range(n):
        logging.getLogger("lib").warning("last resort %d", i)
        logging.warning("configures %d", i)
        print("between", i, file=sys.stderr)
        logging.getLogger("lib").warning("now formatted %d", i)

if __name__ == "__main__":
    (cluster(parallel=True, cores=2)(work) if sys.argv[1:] else work)(3)
"""


def test_a_program_that_has_configured_no_logging(tmp_path):
    script = tmp_path / "script.py"
    script.write_text(WITHOUT_HANDLERS)
    shown = [
        subprocess.run(
            [sys.executable, str(script), *more], capture_output=True, text=True
        ).stderr
        for more in ([], ["divided"])
    ]
    assert "WARNING:root:configures 1\nbetween 1\n" in shown[0]
    assert shown[1] == shown[0]


def sets_a_level(n):
    for i in range(n):
        LOG.debug("before %d", i)
        logging.disable(logging.CRITICAL)
        LOG.error("disabled")
        logging.disable(logging.NOTSET)


def test_a_piece_leaves_logging_as_it_was(caplog):
    """Pieces may run in the calling process, and inside one another."""
    before = logging.root.handlers[:], LOG.level, logging.root.level
    with caplog.at_level("DEBUG", "tests.review_i"):
        plan(sets_a_level).run((2,), {}, 2, run_here)
    assert [r.getMessage() for r in caplog.records] == ["before 0", "before 1"]
    assert (logging.root.handlers[:], LOG.level, logging.root.level) == before


# --------------------------------------------------------------------------
# F, G, H. What a statement takes from a value is taken when it runs
# --------------------------------------------------------------------------


def missing_fields(rows):
    out = []
    for row in rows:
        try:
            out.extend(map(int, row))
        except TypeError:
            out.append("missing")
    return out


def adds_what_is_read(rows):
    out = []
    for row in rows:
        try:
            out += (int(text) for text in row)
        except ValueError as error:
            out.append(str(error))
    return out


def adds_by_key(rows):
    found = collections.defaultdict(list)
    for i, row in enumerate(rows):
        try:
            found[i % 2] += map(int, row)
        except (TypeError, ValueError):
            found["bad"].append(i)
    return dict(found)


def fills_an_array_of_numbers(rows):
    out = array.array("d")
    for row in rows:
        with contextlib.suppress(TypeError, ValueError):
            out.extend(float(text) for text in row)
    return list(out)


def replaces_slices(rows):
    out = [-1] * 9
    for i, row in enumerate(rows):
        try:
            out[i * 2 : i * 2 + 2] = map(int, row)
        except (TypeError, ValueError):
            out[i * 2] = "bad"
    return out


ROWS = [["1", "2"], ["3", None, "4"], [5, "x", 6], [7, 8]]


@pytest.mark.parametrize(
    "function",
    [
        *(missing_fields, adds_what_is_read, adds_by_key),
        *(fills_an_array_of_numbers, replaces_slices),
    ],
)
def test_an_iterator_that_fails_part_way(function):
    """What it gave before is added, and the loop's own ``except`` sees it."""
    rows = [r for r in ROWS if function is not missing_fields or "x" not in r]
    same(function, lambda: (rows,))


def raises_part_way(rows, out):
    for row in rows:
        out.extend(map(int, row))


def extends_by_a_number(rows, out):
    for row in rows:
        out.extend(len(row))


@pytest.mark.parametrize("function", [raises_part_way, extends_by_a_number])
def test_the_caller_has_what_was_added_before_the_error(function):
    assert outcome(function, lambda: (ROWS, [0]))[0][0] is TypeError
    same(function, lambda: (ROWS, [0]))


class RaisesTypeError:
    def __iter__(self):
        yield 1
        raise TypeError("of its own")


def unpacks(n):
    a, b = [0] * n, [0] * n
    for i in range(n):
        try:
            a[i], b[i] = RaisesTypeError()
        except TypeError as error:
            a[i] = str(error)
    return a, b


def unpacks_too_many(n):
    a, b = [0] * n, [0] * n
    for i in range(n):
        a[i], b[i] = itertools.count()
    return a, b


def unpacks_the_rest(n):
    a, b = [0] * n, [0] * n
    for i in range(n):
        a[i], *b[i] = range(i, i + 3)
    return a, b


def test_unpacking():
    same(unpacks)
    same(unpacks_the_rest)
    with pytest.raises(ValueError, match="too many values to unpack"):
        cluster(parallel=True, cores=2)(unpacks_too_many)(2)


def slice_made_first(n):
    out = [0] * n
    for i in range(n):
        row = [i * 10]
        where = slice(i, i + 1)
        out[where] = row
        row[0] = -1
    return out


def slice_from_an_iterator(n):
    out = [0] * n
    for i in range(n):
        where = slice(i, i + 1)
        out[where] = (x * 10 for x in [i])
    return out


def item_kept(n):
    out = [None] * n
    for i in range(n):
        row = [i]
        out[i] = row
        row.append(-1)
    return out


def bounds_that_move(n):
    out = np.zeros(n)
    for i in range(n):
        start = np.array(i)
        out[start : start + 1] = i + 1
        where = slice(start, None)
        out[where] = i + 1
        start += 100
    return out


@pytest.mark.parametrize(
    "function",
    [slice_made_first, slice_from_an_iterator, item_kept, bounds_that_move],
)
def test_a_slice_is_one_by_its_value(function):
    same(function)


def same_or_copy(function, *arguments):
    """The ordinary result, or the error that says to write a copy."""
    expected = outcome(function, lambda: arguments)
    for cores in (1, 2):
        divided = cluster(parallel=True, cores=cores)(function)
        try:
            assert plain(divided(*arguments)) == expected[0]
        except LoopError as error:
            assert "Write a copy" in str(error)
            return "error"
    return "same"


def nested_in_a_frame(n):
    out = pd.Series([0.0] * n)
    for i in range(n):
        held = [i]
        out.at[i] = held
        held.append(99)
    return out


def nested_in_an_object_column(n, series=True):
    out = pd.Series([None] * n, dtype=object)
    for i in range(n):
        held = [i]
        out[i] = held
        held.append(99)
    return out


def nested_in_a_row(n):
    out = pd.DataFrame({"a": [None] * n, "b": [None] * n}, dtype=object)
    for i in range(n):
        held = [i]
        out.loc[i] = [held, None]
        held.append(99)
    return out


def nested_in_an_object_array(n):
    out = np.empty(n, dtype=object)
    for i in range(n):
        held = [i]
        out[i] = [held, None]
        held.append(99)
    return out


@pytest.mark.parametrize(
    "function",
    [
        *(nested_in_a_frame, nested_in_an_object_column),
        *(nested_in_a_row, nested_in_an_object_array),
    ],
)
def test_what_an_object_column_keeps_is_never_an_old_value(function):
    assert same_or_copy(function, 3) == "error"


def rows_of_a_frame(n):
    out = pd.DataFrame(np.zeros((n, 2)), columns=["a", "b"])
    for i in range(n):
        row = np.array([i, 2.0 * i])
        out.loc[i] = row
        row[:] = -1
        values = [i + 0.5, i + 1.5]
        out.iloc[i] = values
        values[0] = -1
    return out


def one_cell(n):
    out = pd.DataFrame({"a": np.zeros(n)})
    for i in range(n):
        value = np.array(float(i))
        out.at[i, "a"] = value
        value += 100
    return out


def test_numbers_written_to_a_frame_may_be_reused():
    same(rows_of_a_frame)
    same(one_cell)


def chained_targets(n):
    a, b, c = np.zeros(n), {}, [None] * n
    for i in range(n):
        value = np.array([i])
        last = a[i] = b[i] = c[i] = value[0] * 2
        a[i] += last
    return a, b, c


def chained_same_object(n):
    b, c = {}, [None] * n
    for i in range(n):
        b[i] = c[i] = [i]
    return [b[i] is c[i] for i in range(n)], b


def test_chained_targets():
    same(chained_targets)
    assert same(chained_same_object)[1] == ["list", True, True, True, True]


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


def only_through_a_partial(n):
    out = []
    push = functools.partial(out.append)
    for i in range(n):
        push(i)
    return out


def test_collecting_through_a_bound_method_alone():
    refused(only_through_a_bound_method, 4, match="changes `push` .a list.")
    refused(only_through_a_partial, 4, match="changes `push` .a list.")


def parts_of_one_iterator(n):
    source, out = iter(range(2 * n)), []
    for part in [itertools.islice(source, 2) for _ in range(n)]:
        out.append(list(part))
    return out


def test_items_that_read_one_iterator():
    """Before Python 3.14 an ``islice`` can be pickled, with its source."""
    refused(parts_of_one_iterator, 4, match="changes an item|cannot be sent")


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
    torch = pytest.importorskip("torch")
    for dtype in (torch.float32, torch.bfloat16):
        table = torch.arange(1.0, 9).reshape(4, 2).to(dtype)
        same(normalised, lambda: (table.clone(),))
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


# --------------------------------------------------------------------------
# Random generators, wherever they are
# --------------------------------------------------------------------------


class Agent:
    def __init__(self, rng):
        self.rng = rng

    def step(self):
        return float(self.rng.random())


class Policy:
    def __init__(self, rng):
        self.agents = {"first": [Agent(rng)]}


def drawn_by(draw, *held):
    def loop(n):
        out = []
        for _ in range(n):
            out.append(draw(*held))
        return out

    return loop


def frozen_distribution():
    stats = pytest.importorskip("scipy.stats")
    found = stats.norm(loc=1)
    found.random_state = np.random.default_rng(0)
    return drawn_by(lambda d: float(d.rvs()), found)


def multivariate():
    stats = pytest.importorskip("scipy.stats")
    found = stats.multivariate_normal([0, 0], seed=np.random.default_rng(0))
    return drawn_by(lambda d: float(d.rvs()[0]), found)


def sobol():
    stats = pytest.importorskip("scipy.stats")
    return drawn_by(lambda d: float(d.random(1)[0, 0]), stats.qmc.Sobol(1))


def held_deep():
    policy = Policy(random.Random(3))
    return drawn_by(lambda p: p.agents["first"][0].step(), policy)


@pytest.mark.parametrize("make", [frozen_distribution, multivariate, sobol, held_deep])
def test_a_generator_inside_an_object_is_refused_if_drawn_from(make):
    refused(make(), 4, match="draws random numbers from")


def steps(agents):
    out = []
    for agent in agents:
        out.append(agent.step())
    return out


def steps_of_new_agents(n, shared):
    rng = np.random.default_rng(0) if shared else None
    out = []
    for agent in [Agent(rng or np.random.default_rng(i)) for i in range(n)]:
        out.append(agent.step())
    return out


def steps_of_pairs(n, shared):
    out = []
    for i, rng in _pairs(n, shared):
        out.append(i + float(rng.random()))
    return out


def _pairs(n, shared):
    made = [(i, np.random.default_rng(i)) for i in range(n)]
    return [(i, made[0][1]) for i in range(n)] if shared else made


def test_items_that_share_a_generator():
    """And items the caller has, whose generators an ordinary loop moves on."""

    def shared():
        rng = np.random.default_rng(0)
        return [Agent(rng) for _ in range(4)]

    def own():
        return [Agent(np.random.default_rng(i)) for i in range(4)]

    for cores in (1, 4):
        divided = cluster(parallel=True, cores=cores)(steps)
        for made in (
            shared,
            own,
            lambda: iter(shared()),
            lambda: (a for a in shared()),
        ):
            with pytest.raises(LoopError, match="draws random numbers from"):
                divided(made())
    same(steps_of_new_agents, lambda: (4, False))
    same(steps_of_pairs, lambda: (2, False))
    refused(steps_of_pairs, 2, True, match="draws random numbers from")
    refused(steps_of_new_agents, 4, True, match="draws random numbers from")


def distribution_with_a_seed(stats, n):
    found = stats.norm(loc=1)
    out = []
    for i in range(n):
        out.append(float(found.rvs(random_state=i)) + found.cdf(i))
    return out


def seeds_through_another_module(n):
    out = []
    for i in range(n):
        np.random.mtrand.seed(i)
        out.append(float(np.random.normal() + np.random.normal()))
    return out


def takes_the_second_of_a_pair(n):
    """The second normal number is drawn without the bits changing."""
    np.random.seed(0)
    np.random.normal()
    out = []
    for _ in range(n):
        out.append(float(np.random.normal()))
    return out


def draws_from(draw, n):
    out = []
    for _ in range(n):
        out.append(draw())
    return out


def test_seeding_and_drawing_are_seen():
    stats = pytest.importorskip("scipy.stats")
    same(distribution_with_a_seed, lambda: (stats, 4))
    same(seeds_through_another_module)
    refused(takes_the_second_of_a_pair, 1, match="global generator")
    for draw in (random.random, lambda: random.gauss(0, 1), np.random.rand):
        refused(draws_from, draw, 2, match="global generator")
        state = random.getstate()
        random.gauss(0, 1)  # the next only takes the second of a pair
        refused(draws_from, lambda: random.gauss(0, 1), 1, match="global generator")
        random.setstate(state)


def seeds_torch(torch, n):
    out = []
    for i in range(n):
        torch.random.manual_seed(i)
        out.append(float(torch.randn(1, generator=None)))
    return out


def fills_rows(rows):
    out = []
    for i, row in enumerate(rows):
        row += i
        out.append(float(row.sum()))
    return out


def fills_rows_of_a_copy(table):
    out = []
    for i, row in enumerate(table.clone()):
        row += i
        out.append(float(row.sum()))
    for row, k in zip(table.clone(), range(9)):
        out.append(float(row.sum()) + k)
    return out


def test_torch_seeds_and_disposable_tensors():
    torch = pytest.importorskip("torch")
    table = torch.ones((4, 3))
    same(seeds_torch, lambda: (torch, 4))
    same(fills_rows_of_a_copy, lambda: (table,))
    held = table.clone()
    other = held[:]
    refused(fills_rows, table, match="an item the loop goes over")
    with pytest.raises(LoopError, match="an item the loop goes over"):
        cluster(parallel=True, cores=1)(fills_rows)(iter(held))
    del held
    assert other.sum() == 12
    refused(draws_from, functools.partial(torch.rand, 2), 2, match="global generator")


# --------------------------------------------------------------------------
# The smaller findings
# --------------------------------------------------------------------------


@functools.lru_cache(maxsize=32)
def fibonacci(n):
    return n if n < 2 else fibonacci(n - 1) + fibonacci(n - 2)


def uses_a_cache(n, function):
    out = []
    for i in range(n):
        out.append(function(i + 10))
    return out


CACHED_IN_A_SCRIPT = """
import functools, warnings
from clustrix import cluster

@functools.lru_cache(maxsize=4)
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)

class Model:
    @functools.lru_cache
    def twice(self, x):
        return 2 * x

@cluster(parallel=True, cores=2)
def work(n, model):
    return [(fib(i), fib.cache_parameters()["maxsize"], model.twice(i)) for i in range(n)]

if __name__ == "__main__":
    warnings.simplefilter("error")
    print(work(5, Model()))
"""


def run_script(tmp_path, text):
    script = tmp_path / "script.py"
    script.write_text(text)
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_functions_with_a_cache(tmp_path):
    @functools.cache
    def squared(x):
        return x * x

    same(uses_a_cache, lambda: (4, fibonacci))
    same(uses_a_cache, lambda: (4, squared))
    expected = [(f, 4, 2 * i) for i, f in enumerate([0, 1, 1, 2, 3])]
    assert run_script(tmp_path, CACHED_IN_A_SCRIPT) == f"{expected}\n"


NESTED_POOL = """
import multiprocessing
from clustrix import cluster

class Fit:
    def __init__(self, x):
        self.x = x

def fit(x):
    return Fit(x)

@cluster(parallel=True, cores=2)
def work(n):
    out = []
    for i in range(n):
        with multiprocessing.get_context("spawn").Pool(1) as pool:
            out.extend(pool.map(fit, [i, i + 10]))
    return out

if __name__ == "__main__":
    found = work(2)
    print([f.x for f in found], all(type(f) is Fit for f in found))
"""


def test_a_pool_in_a_pass_that_returns_objects_of_the_script(tmp_path):
    assert run_script(tmp_path, NESTED_POOL) == "[0, 10, 1, 11] True\n"


def updates_a_bar(n):
    bar = tqdm.tqdm(total=n, file=sys.stderr)
    out = []
    for i in range(n):
        out.append(i)
        bar.update()
    return out


def test_a_progress_bar_made_before_the_loop():
    refused(updates_a_bar, 3, match="progress bar made before the loop.*tqdm.xs.")


def writes_in_many_ways(n, write):
    for i in range(n):
        write(f"held {i}\n")
        sys.stdout.buffer.write(f"bytes é {i}\n".encode())
        sys.stdout.buffer.flush()
        if sys.stdout.isatty() or not sys.stdout.encoding or not sys.stdout.errors:
            print("no")
        print(type(sys.stdout.fileno()).__name__)


def test_standard_output_in_a_pass(capfd):
    seen = []
    for function in (writes_in_many_ways, cluster(parallel=True)(writes_in_many_ways)):
        function(3, sys.stdout.write)
        sys.stdout.flush()
        seen.append(sorted(capfd.readouterr().out.split("\n")))
    assert seen[0] == seen[1]
    assert "bytes é 2" in seen[1]


def reuses_an_imported_name(n):
    from statistics import mean

    middle = mean([1, 3])
    mean = []  # noqa: F811
    for i in range(n):
        mean.append(i * middle)
    return mean


def queries(frame, expression, n):
    limit, out = 1, []
    for i in range(n):
        out.append(len(frame.query(expr=expression)) + i)
    return out, limit


def evaluates(frame, expression, n):
    factor, out = 3, []
    for i in range(n):
        out.append(float(frame.eval(expr=expression).sum()) + i)
    return out, factor


def test_names_that_only_look_otherwise():
    same(reuses_an_imported_name)
    frame = pd.DataFrame({"a": [0, 1, 2, 3]})
    same(queries, lambda: (frame, "a > @limit", 3))
    same(evaluates, lambda: (frame, "a * @factor", 3))


def counted_calls(x):
    return x + 1


counted_calls.called = 0


def calls_it(n, function):
    return [function(i) for i in range(n)]


def test_a_function_with_an_attribute_of_its_own():
    same(calls_it, lambda: (3, counted_calls))


class Panel:
    """Changes when it is pickled, as a matplotlib ``Axes`` does."""

    def __init__(self):
        self.lines, self.drawn = [], 0

    def plot(self, line):
        self.lines.append(line)

    def __getstate__(self):
        self.drawn += 1
        return dict(self.__dict__)


def plots_of_panels(n, pairs):
    panels = [Panel() for _ in range(n)]
    out = []
    for item in iter([(i, p) for i, p in enumerate(panels)] if pairs else panels):
        panel = item[1] if pairs else item
        panel.plot(1)
        out.append(len(panel.lines))
    return out, [len(panel.lines) for panel in panels]


@pytest.mark.parametrize("pairs", [False, True])
def test_an_item_that_changes_as_it_is_sent_is_still_watched(pairs):
    for cores in (1, 2):
        with pytest.warns(UserWarning, match="changed an item the loop goes over"):
            run = cluster(parallel=True, cores=cores)(plots_of_panels)(4, pairs)
        assert run == ([1, 1, 1, 1], [0, 0, 0, 0])


def writes_into_rows_changed_later(n):
    rows = [np.zeros(2) for _ in range(n)]

    def reader():
        for i, row in enumerate(rows):
            row[0] = i
            yield row
            row[1] = 5

    for row in reader():
        row *= 2
    return rows


def test_an_array_its_iterator_changes_later_is_still_watched():
    refused(writes_into_rows_changed_later, 4, match="changes an item the loop goes")


def draws_through_a_method(n, draw):
    out = []
    for i in range(n):
        out.append(float(draw()) + i)
    return out


def test_what_older_releases_of_numpy_and_pandas_are_made_of():
    """A Cython function's class has no name for its module (NumPy 2.2), and
    a pandas 2 block has slots and is pickled by its C base."""
    frame = pd.DataFrame({"a": range(5), "b": list("vwxyz")})
    for value in (frame, np.random.default_rng(0), np.random.default_rng(0).normal):
        for careful in (False, True):
            carried = parallelize._carried()
            assert parallelize._PIECE.sent(value, carried, careful)
    refused(draws_through_a_method, 4, np.random.default_rng(0).normal, match="draws")
