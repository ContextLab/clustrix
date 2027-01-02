"""The loops that two reviews of ``@cluster(parallel=True)`` found wrong.

Each is a loop somebody could write. Those that keep the rules must return
what the undecorated function returns; the others must raise ``LoopError``.
"""

import collections
import copy
import functools
import inspect
import itertools
import logging
import os
import pickle
import random
import subprocess
import sys
import textwrap
import time  # noqa: F401 - the name a local variable below also has
from random import gauss, seed as python_seed
from random import random as python_random

import cloudpickle
import numpy as np
import pandas as pd
import pytest
from numpy.random import rand, seed as numpy_seed

import clustrix.loop_workers
from clustrix import LoopError, cluster
from clustrix.config import configure
from clustrix.parallelize import _PIECE, PieceArguments, plan, run_here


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


def plain(value):
    """``value`` as something ``==`` compares."""
    if isinstance(value, (np.ndarray, pd.Series, pd.DataFrame)):
        return [type(value).__name__, np.asarray(value).tolist()]
    if isinstance(value, tuple):
        return tuple(plain(part) for part in value)
    return value


def same(function, arguments):
    """Both ways of calling ``function`` agree, for one piece and for two."""
    expected = plain(function(*arguments()))
    for cores in (1, 2):
        divided = cluster(parallel=True, cores=cores)(function)
        assert plain(divided(*arguments())) == expected, f"cores={cores}"
    return expected


def refused(function, *arguments, match):
    with pytest.raises(LoopError, match=match):
        cluster(parallel=True, cores=2)(function)(*arguments)


# --------------------------------------------------------------------------
# 1. What is written is what Python would have used at that moment
# --------------------------------------------------------------------------


def one_to_four():
    return ([1, 2, 3, 4],)


def total_then_normalised(xs):
    total = np.zeros(2)
    for x in xs:
        values = np.array([x, 2 * x], dtype=float)
        total += values
        values /= values.sum()
    return total


def random_walks(xs):
    steps = np.zeros((4, 3, 1))
    for i, x in enumerate(xs):
        state = np.zeros(1)
        for t in range(3):
            state += x
            steps[i, t] = state
    return steps


def row_buffer_cleared(xs):
    table = np.zeros((4, 2))
    for i, x in enumerate(xs):
        row = [x, x + 1]
        table[i] = row
        row[:] = [0, 0]
    return table


def nested_row_buffer(xs):
    table = np.zeros((4, 2, 1))
    for i, x in enumerate(xs):
        row = [[x], [x + 1]]
        table[i] = row
        row[0][0] = -1
    return table


def index_array_moves(xs):
    bins = np.zeros(6, dtype=int)
    for x in xs:
        index = np.array([x])
        bins[index] += 1
        index += 1
    return bins


def index_in_a_tuple_moves(xs):
    grid = np.zeros((6, 6), dtype=int)
    for x in xs:
        index = [x]
        grid[index, 0] = x
        index[0] = 0
    return grid


def batch_extended_then_cleared(xs):
    out = []
    batch = []
    for x in xs:
        batch = [x, x + 1]
        out.extend(batch)
        batch.clear()
    return out


def batches_by_key(xs):
    groups = {True: [], False: []}
    for x in xs:
        batch = [x]
        groups[x > 2].extend(batch)
        batch.append(99)
    return groups


def list_added_then_cleared(xs):
    out = []
    for x in xs:
        batch = [x]
        out += batch
        batch.clear()
    return out


def inner_list_added_then_cleared(xs):
    groups = collections.defaultdict(list)
    for x in xs:
        batch = [x]
        groups[x % 2] += batch
        batch.clear()
    return dict(groups)


def set_joined_then_cleared(xs):
    seen = set()
    for x in xs:
        found = {x, -x}
        seen |= found
        found.clear()
    return seen


def counters_added(xs):
    counts = collections.Counter()
    for x in xs:
        here = collections.Counter({x: 1})
        counts += here
        here[x] = 50
    return counts


def subtracted(xs):
    left = np.full(2, 100.0)
    for x in xs:
        step = np.full(2, float(x))
        left -= step
        step *= 0
    return left


def column_then_changed(xs):
    frame = pd.DataFrame({"a": [0.0, 0.0]})
    for x in xs:
        column = np.array([x, x], dtype=float)
        frame[f"c{x}"] = column
        column += 100
    return frame


def row_of_a_frame(xs):
    frame = pd.DataFrame(np.zeros((4, 2)))
    for i, x in enumerate(xs):
        row = [x, x + 0.5]
        frame.loc[i] = row
        row.clear()
    return frame


def two_dicts_from_a_pair(xs):
    low, high = {}, {}
    for x in xs:
        pair = [x, -x]
        low[x], high[x] = pair
        pair.reverse()
    return low, high


def symmetric(xs):
    table = np.zeros((5, 5))
    for x in xs:
        value = np.array(float(x))
        table[x, 0] = table[0, x] = value
        value += 1
    return table


def iterator_extended_then_read(xs):
    out, left = [], []
    for x in xs:
        pair = iter([x, x + 10])
        out.extend(pair)
        left.append(next(pair, "done"))
    return out, left


def iterator_into_two(xs):
    first, second = [], []
    for x in xs:
        pair = iter([x, x + 10])
        first.extend(pair)
        second.extend(pair)
    return first, second


def slice_from_an_iterator(xs):
    out = [0] * 8
    for i, x in enumerate(xs):
        pair = iter([x, -x])
        out[2 * i : 2 * i + 2] = pair
    return out


def views_of_a_dict(xs):
    out = []
    for x in xs:
        table = {"a": x, "b": -x}
        out.extend(table.values())
        table.clear()
    return out


def typed_and_double(xs):
    out = {}
    for x in xs:
        out[x]: int = x * 2
    return out


@pytest.mark.parametrize(
    "function",
    [
        total_then_normalised,
        random_walks,
        row_buffer_cleared,
        nested_row_buffer,
        index_array_moves,
        index_in_a_tuple_moves,
        batch_extended_then_cleared,
        batches_by_key,
        list_added_then_cleared,
        inner_list_added_then_cleared,
        set_joined_then_cleared,
        counters_added,
        subtracted,
        column_then_changed,
        row_of_a_frame,
        two_dicts_from_a_pair,
        symmetric,
        iterator_extended_then_read,
        iterator_into_two,
        slice_from_an_iterator,
        views_of_a_dict,
        typed_and_double,
    ],
)
def test_a_value_the_statement_uses_up_is_taken_at_that_moment(function):
    same(function, one_to_four)


marked_total = cluster(parallel=True, cores=2)(total_then_normalised)


def nested(xs):
    out = []
    for x in xs:
        out.append(marked_total([x, x + 1]).tolist())
    return out


def test_a_marked_function_called_in_a_pass():
    same(nested, one_to_four)


def kept_by_append(xs):
    out = []
    for x in xs:
        row = [x]
        out.append(row)
        row.append(-x)
    return out


def kept_by_a_dict(xs):
    out = {}
    for x in xs:
        row = [x]
        out[x] = row
        row.append(-x)
    return out


def kept_by_an_inner_list(xs):
    out = {0: [], 1: []}
    for x in xs:
        row = [x]
        out[x % 2].append(row)
        row.append(-x)
    return out


def kept_twice(xs):
    rows, table = [], {}
    for x in xs:
        row = np.array([x])
        rows.append(row)
        table[x] = row
        row *= 2
    return [int(r[0]) for r in rows], {k: int(v[0]) for k, v in table.items()}


def kept_in_an_added_list(xs):
    out = []
    for x in xs:
        row = [x]
        out += [row]
        row.append(-x)
    return out


@pytest.mark.parametrize(
    "function",
    [
        kept_by_append,
        kept_by_a_dict,
        kept_by_an_inner_list,
        kept_twice,
        kept_in_an_added_list,
    ],
)
def test_a_value_the_collector_keeps_shows_later_changes(function):
    same(function, one_to_four)


def into_an_array_in_a_dict(xs, changed):
    out = {"a": np.zeros((5, 1))}
    row = None
    for x in xs:
        row = np.array([x])
        out["a"][x] = row
        if changed:
            row += 1
    return out["a"]


class Table:
    """It copies what it is given, which nobody else can know."""

    def __init__(self):
        self.rows = {}

    def __setitem__(self, key, row):
        self.rows[key] = row.copy()


def into_a_table(xs, changed):
    out = Table()
    row = None
    for x in xs:
        row = np.array([x])
        out[x] = row
        if changed:
            row += 1
    return [int(row[0]) for row in out.rows.values()]


@pytest.mark.parametrize("changed", [False, True])
def test_an_array_in_a_dict_takes_the_content(changed):
    same(into_an_array_in_a_dict, lambda: ([1, 2, 3, 4], changed))


def test_a_place_of_unknown_type_is_an_error_only_if_the_value_changes():
    divided = cluster(parallel=True, cores=2)(into_a_table)
    assert divided([1, 2, 3, 4], False) == [1, 2, 3, 4]
    with pytest.raises(LoopError, match=r"line \d+: `out\[x\].*Write a copy"):
        divided([1, 2, 3, 4], True)


def order_of_index_and_value(xs):
    out = {k: 0 for k in range(5)}
    for x in xs:
        row = [10 * x, x]
        out[row.pop()] += row.pop()
    return out


def test_index_and_value_are_computed_in_python_s_order():
    same(order_of_index_and_value, one_to_four)


LOG = logging.getLogger("tests.review_h")


def logs_what_it_then_changes(xs):
    for x in xs:
        row = [x]
        LOG.info("before %s", row)
        row.append(-x)
        arguments = ("score %d", x)
        LOG.info(*arguments)


def test_a_log_message_shows_the_value_as_it_was(caplog):
    with caplog.at_level("INFO", logger="tests.review_h"):
        cluster(parallel=True, cores=2)(logs_what_it_then_changes)([1, 2, 3])
    assert [r.getMessage() for r in caplog.records] == [
        text for x in (1, 2, 3) for text in (f"before [{x}]", f"score {x}")
    ]


# --------------------------------------------------------------------------
# 2. One per process: sent by name
# --------------------------------------------------------------------------


def seeded_scipy(seeds):
    out = []
    for s in seeds:
        np.random.seed(s)
        out.append(float(NORMAL.rvs()))
        out.append(float(FROZEN.rvs()))
    return out


def unseeded_scipy(seeds):
    out = []
    for _ in seeds:
        out.append(float(NORMAL.rvs()))
    return out


def unseeded_frozen(seeds):
    out = []
    for _ in seeds:
        out.append(float(FROZEN.rvs()))
    return out


def unseeded_by_name(seeds):
    out = []
    for _ in seeds:
        out.append(python_random())
    return out


def seeded_by_name(seeds):
    out = []
    for s in seeds:
        python_seed(s)
        numpy_seed(s)
        out.append((python_random(), gauss(0, 1), random.random(), float(rand())))
    return out


def seeded_by_a_bound_method(seeds):
    start = np.random.seed
    draw = functools.partial(np.random.normal, 5)
    out = []
    for s in seeds:
        start(s)
        out.append(float(draw()))
    return out


def seeds_all(s):
    python_seed(s)
    numpy_seed(s)


def seeded_in_a_helper(seeds):
    out = []
    for s in seeds:
        seeds_all(s)
        out.append((python_random(), float(np.random.rand())))
    return out


from scipy.stats import norm as NORMAL  # noqa: E402

FROZEN = NORMAL(5, 2)


@pytest.mark.parametrize(
    "function",
    [seeded_scipy, seeded_by_name, seeded_by_a_bound_method, seeded_in_a_helper],
)
def test_seeding_reaches_the_generator_that_is_drawn_from(function, recwarn):
    same(function, one_to_four)
    assert not [w for w in recwarn if "is lost" in str(w.message)]


@pytest.mark.parametrize(
    "function", [unseeded_scipy, unseeded_frozen, unseeded_by_name]
)
def test_an_unseeded_draw_is_found_whatever_name_it_goes_by(function):
    refused(function, [1, 2, 3, 4], match="global generator")


def seeded_torch(seeds):
    import torch

    start = torch.manual_seed
    out = []
    for s in seeds:
        start(s)
        out.append(torch.rand(2).tolist())
    return out


def test_torch_s_seeding_function_under_another_name():
    pytest.importorskip("torch")
    same(seeded_torch, one_to_four)


def partial_of_a_generator(xs):
    rng = random.Random(31)
    draw = functools.partial(rng.randint, 0, 100)
    out = []
    for _ in xs:
        out.append(draw())
    return out


def method_of_a_generator(xs):
    draw = np.random.default_rng(3).normal
    out = []
    for _ in xs:
        out.append(float(draw()))
    return out


@pytest.mark.parametrize("function", [partial_of_a_generator, method_of_a_generator])
def test_a_generator_behind_a_partial_or_a_method(function):
    refused(function, [1, 2, 3, 4], match="Generator|Random")


def splits_with_a_generator(seeds):
    from sklearn.model_selection import ShuffleSplit

    splitter = ShuffleSplit(1, random_state=np.random.RandomState(0))
    out = []
    for _ in seeds:
        out.append([test.tolist() for _, test in splitter.split(np.zeros(20))])
    return out


def test_a_generator_inside_an_object_of_a_library():
    pytest.importorskip("sklearn")
    refused(splits_with_a_generator, [1, 2, 3, 4], match="RandomState")


HELPERS = """
import random
OWN = random.Random(31)
def draw():
    return OWN.randint(0, 999)
def seeded(s):
    random.seed(s)
    return random.random()
"""


def draws_from_a_helper(xs):
    out = []
    for _ in xs:
        out.append(review_h_helpers.draw())
    return out


def seeds_in_a_helper_module(xs):
    out = []
    for x in xs:
        out.append(review_h_helpers.seeded(x))
    return out


def test_generators_of_a_helper_module(tmp_path, monkeypatch):
    global review_h_helpers
    (tmp_path / "review_h_helpers.py").write_text(HELPERS)
    monkeypatch.syspath_prepend(tmp_path)
    import review_h_helpers

    same(seeds_in_a_helper_module, one_to_four)
    refused(draws_from_a_helper, [1, 2, 3, 4], match="Random")


def seeds_around_a_divided_loop(seeds):
    out = []
    for s in seeds:
        np.random.seed(s)
        total = marked_total([s, s + 1])
        out.append(float(total[0] + np.random.rand()))
    return out


def test_seeding_is_seen_after_a_divided_loop_inside_a_pass():
    same(seeds_around_a_divided_loop, one_to_four)


def test_a_piece_leaves_the_seeding_functions_as_they_were():
    """Also those a module has imported by name."""

    before = np.random.seed, random.seed, numpy_seed, python_seed
    plan(seeded_by_name).run(([1, 2],), {}, 2, run_here)
    assert all(
        now is then
        for now, then in zip(
            (np.random.seed, random.seed, numpy_seed, python_seed), before
        )
    )


WITHOUT_CLUSTRIX = """
import sys
sys.modules["clustrix"] = None
import cloudpickle, numpy, random
Carried, sent = cloudpickle.load(sys.stdin.buffer)
carried = Carried(in_caller=False)
norm, draw, seed, out = carried.opened(sent)
seed(3)
assert norm.random_state is numpy.random.mtrand._rand
assert draw.__self__ is random._inst

print(numpy.random.rand(), file=out)
"""


def test_what_is_sent_by_name_is_found_where_clustrix_is_not_installed():
    """A cluster job has no clustrix."""
    arguments = PieceArguments((NORMAL, python_random, np.random.seed, sys.stdout))
    data = _PIECE.sent(tuple(arguments), arguments.carried)
    sent = cloudpickle.dumps((_PIECE.Carried, data))
    done = subprocess.run(
        [sys.executable, "-c", WITHOUT_CLUSTRIX], input=sent, capture_output=True
    )
    assert done.returncode == 0, done.stderr.decode()
    assert float(done.stdout) == np.random.RandomState(3).rand()


def singletons(xs, missing=NotImplemented, rest=...):
    out = []
    for _ in xs:
        out.append((missing is NotImplemented, rest is Ellipsis))
    return out


def test_singletons_stay_what_they_are():
    assert same(singletons, one_to_four) == [(True, True)] * 4


def prints_to(stream, xs):
    for x in xs:
        print("line", x, file=stream)


@pytest.mark.parametrize("name", ["stdout", "stderr"])
def test_a_standard_stream_held_in_a_variable(name, capsys, recwarn):
    cluster(parallel=True, cores=2)(prints_to)(getattr(sys, name), [1, 2, 3])
    shown = getattr(capsys.readouterr(), name[3:])
    assert shown == "line 1\nline 2\nline 3\n"
    assert not list(recwarn)


# --------------------------------------------------------------------------
# 3. A collector reached by another route
# --------------------------------------------------------------------------


def reads_an_alias(xs):
    out = []
    cached = out
    for _ in xs:
        out.append(len(cached))
    return out


def reads_in_a_closure(xs):
    out = []

    def count():
        return len(out)

    for _ in xs:
        out.append(count())
    return out


class Holder:
    def __init__(self, results):
        self.results = results


def reads_an_attribute(xs):
    out = []
    holder = Holder(out)
    for _ in xs:
        out.append(len(holder.results))
    return out


def reads_through_a_partial(xs):
    out = []
    count = functools.partial(len, out)
    for _ in xs:
        out.append(count())
    return out


def reads_a_view(xs):
    table = np.zeros((4, 2))
    left = table[:, 0]
    for x in xs:
        table[x - 1] = left.sum() + x
    return table


@pytest.mark.parametrize(
    "function, route",
    [
        (reads_an_alias, "`cached`"),
        (reads_in_a_closure, "`count`"),
        (reads_an_attribute, "`holder`"),
        (reads_through_a_partial, "`count`"),
        (reads_a_view, "`left`"),
    ],
)
def test_a_collector_reached_by_another_route_is_refused(function, route):
    refused(function, [1, 2, 3, 4], match=f"also reaches it through {route}")


class Study:
    def __init__(self):
        self.results = []
        self.scale = 3

    def compute(self, x):
        return x * self.scale

    def run(self, xs):
        results = self.results
        for x in xs:
            results.append(self.compute(x))
        return self.results

    def run_by_name(self, xs):
        for x in xs:
            self.results.append(x)


def passes_it_on(xs):
    out, seen = [], []

    def ignore(value):
        return value is None

    alias = out
    for x in xs:
        kept = alias
        out.append((x, ignore(kept), kept is not None, isinstance(3, int)))
    return out, seen


def in_an_array(xs):
    table = np.zeros((4, 2))
    owner = Holder(table)
    owner.gain = 2
    for x in xs:
        table[x - 1] = x * owner.gain
    return table


def test_a_method_that_collects_into_a_list_of_its_object():
    study = Study()
    marked = cluster(parallel=True, cores=2)(Study.run)
    assert marked(study, [1, 2, 3, 4]) == [3, 6, 9, 12]
    assert study.results == [3, 6, 9, 12]
    assert marked(study, [5]) == [3, 6, 9, 12, 15]
    with pytest.raises(LoopError, match="collects into an attribute of `self`"):
        cluster(parallel=True)(Study.run_by_name)


@pytest.mark.parametrize("function", [passes_it_on, in_an_array])
def test_a_collector_that_is_reached_and_not_used(function):
    same(function, one_to_four)


@cluster(parallel=True, cores=2)
def scaled_by(holder, xs, look):
    out = []
    for x in xs:
        out.append(x * holder.scale + (len(holder.results) if look else 0))
    return out


def divides_again_with_the_holder(xs, look):
    out = []
    holder = Holder(out)
    holder.scale = 2
    for x in xs:
        out.append(scaled_by(holder, [x, 1], look))
    return out


def test_an_object_with_a_collector_given_to_a_loop_inside_a_pass():
    same(divides_again_with_the_holder, lambda: ([1, 2, 3], False))
    refused(divides_again_with_the_holder, [1, 2, 3], True, match="collects into `out`")


def old_value_of_a_total(xs):
    total = 0.5
    start = total
    for x in xs:
        total += x + start
    return total


def test_the_value_a_total_had_before_the_loop_may_be_read():
    same(old_value_of_a_total, one_to_four)


USES = {
    "attribute": lambda c: c.append,
    "missing attribute": lambda c: hasattr(c, "nothing"),
    "set attribute": lambda c: setattr(c, "x", 1),
    "len": len,
    "bool": lambda c: 1 if c else 0,
    "not": lambda c: not c,
    "list": list,
    "iter": iter,
    "sorted": sorted,
    "for": lambda c: [v for v in c],
    "item": lambda c: c[0],
    "slice": lambda c: c[-3:],
    "set item": lambda c: c.__setitem__(0, 1),
    "in": lambda c: 3 in c,
    "equal": lambda c: c == [],
    "equal, reversed": lambda c: [] == c,
    "less": lambda c: c < [1],
    "hash": hash,
    "in a set": lambda c: {c},
    "add": lambda c: c + [1],
    "add, reversed": lambda c: [1] + c,
    "times": lambda c: 2 * c,
    "negative": lambda c: -c,
    "str": str,
    "repr": repr,
    "format": lambda c: f"{c}",
    "percent": lambda c: "%s" % (c,),
    "print": print,
    "copy": copy.copy,
    "deepcopy": copy.deepcopy,
    "pickle": pickle.dumps,
    "pickle inside": lambda c: pickle.dumps([c]),
    "float": float,
    "max": max,
    "np.sum": np.sum,
    "np.mean": np.mean,
    "np.asarray": np.asarray,
    "np.array of it": lambda c: np.array([c, c]),
    "np.concatenate": lambda c: np.concatenate([np.ones(2), c]),
    "np.isnan": np.isnan,
    "array plus": lambda c: np.ones(2) + c,
    "into an array": lambda c: np.ones(2).__setitem__(0, c),
    "pd.Series": pd.Series,
    "pd.DataFrame": pd.DataFrame,
    "pd.concat": lambda c: pd.concat([pd.Series([1]), c]),
}


def uses_and_hides_it(xs, use):
    out = []
    alias = out
    for x in xs:
        try:
            use(alias)
        except Exception:
            pass
        out.append(x)
    return out


def uses_it(xs, use):
    out = []
    alias = out
    for x in xs:
        use(alias)
        out.append(x)
    return out


def test_every_use_of_a_collector_is_seen():
    """Also when the loop hides the error: numpy would otherwise make an
    array of one object, and ``c == []`` would be False."""
    missed = {}
    for function in (uses_it, uses_and_hides_it):
        divided = cluster(parallel=True, cores=1)(function)
        for name, use in USES.items():
            try:
                missed[function.__name__, name] = divided([1, 2], use)
            except LoopError as error:
                if "reaches it through `alias`" not in str(error):
                    missed[function.__name__, name] = str(error)
    assert not missed


TORCH_USES = {
    "tensor": lambda torch, c: torch.tensor(c),
    "as_tensor": lambda torch, c: torch.as_tensor(c),
    "stack": lambda torch, c: torch.stack(c),
    "cat": lambda torch, c: torch.cat(c),
    "plus": lambda torch, c: torch.ones(2) + c,
}


@pytest.mark.parametrize("name", TORCH_USES)
def test_torch_uses_of_a_collector_are_seen(name):
    torch = pytest.importorskip("torch")
    use = functools.partial(TORCH_USES[name], torch)
    refused(uses_and_hides_it, [1, 2], use, match="reaches it through `alias`")


def default_argument(xs):
    out = []

    def count(values=out):
        return len(values)

    for _ in xs:
        out.append(count())
    return out


def collects_the_object_that_holds_it(xs):
    out = []
    holder = Holder(out)
    for _ in xs:
        out.append(holder)
    return out


@pytest.mark.parametrize(
    "function, route",
    [
        (default_argument, "`count`"),
        (collects_the_object_that_holds_it, ""),
    ],
)
def test_other_routes_to_a_collector(function, route):
    refused(function, [1, 2], match=f"also reaches it through {route}")


def two_columns_of_one_table(xs):
    table = np.arange(8.0).reshape(4, 2)
    source, out = table[:, 0], table[:, 1]
    for x in xs:
        out[x - 1] = source[x - 1] * 2
    return table


def test_two_parts_of_one_array_that_do_not_overlap():
    same(two_columns_of_one_table, one_to_four)


# --------------------------------------------------------------------------
# 4. What is looped over
# --------------------------------------------------------------------------


def groups(text):
    out = []
    for key, group in itertools.groupby(text):
        out.append((key, len(list(group))))
    return out


def numbered_groups(text):
    out = []
    for i, (key, group) in enumerate(itertools.groupby(text)):
        out.append((i, key, "".join(group)))
    return out


def groups_in_a_comprehension(text):
    return [(key, list(group)) for key, group in itertools.groupby(text)]


@pytest.mark.parametrize(
    "function", [groups, numbered_groups, groups_in_a_comprehension]
)
def test_groupby(function):
    same(function, lambda: ("aabbbc",))


def one_buffer(n):
    buffer = np.zeros(2)
    for i in range(n):
        buffer += i
        yield buffer


def sums(blocks):
    out = []
    for block in blocks:
        out.append(float(block.sum()))
    return out


def numbered_sums(blocks):
    out = []
    for i, block in enumerate(blocks):
        out.append(i + float(block.sum()))
    return out


@pytest.mark.parametrize("function", [sums, numbered_sums])
def test_an_iterator_that_reuses_its_buffer(function):
    same(function, lambda: (one_buffer(4),))


def test_the_same_object_repeated_is_not_a_reused_buffer():
    table = np.ones(3)
    same(sums, lambda: (itertools.repeat(table, 4),))
    same(numbered_sums, lambda: ([table] * 4,))


def clears_columns(table):
    for column in table.T:
        column.fill(-1)
    return table


def clears_reversed(table):
    for row in table[::-1]:
        row.fill(-1)
    return table


@pytest.mark.parametrize("function", [clears_columns, clears_reversed])
def test_a_view_of_the_caller_s_array_is_checked_like_the_array(function):
    refused(function, np.arange(6.0).reshape(2, 3), match="an item the loop goes over")


def changes_the_second_of_a_pair(table):
    for _, row in zip(table.copy(), table):
        row += 1


def test_the_part_of_a_pair_that_the_caller_has_is_checked():
    refused(changes_the_second_of_a_pair, np.ones((3, 2)), match="an item the loop")


def fills_a_copy(table):
    out = []
    for i, row in enumerate(table.copy()):
        row *= i
        out.append(float(row.sum()))
    return out


def fills_a_zipped_copy(table):
    out = []
    for row, k in zip(table.copy(), range(9)):
        row *= k
        out.append(float(row.sum()))
    return out


def changes_columns_in_place(frame):
    for _, column in frame.items():
        column.iloc[0] = -1.0
    return frame


def test_a_column_that_is_a_view_of_the_frame_is_checked():
    """From pandas 3 on it is a copy, and an ordinary loop loses the change."""

    def frame():
        return pd.DataFrame(np.ones((3, 2)), columns=["a", "b"])

    direct = changes_columns_in_place(frame())
    if direct.equals(frame()):
        divided = cluster(parallel=True, cores=2)(changes_columns_in_place)
        assert divided(frame()).equals(direct)
    else:
        refused(changes_columns_in_place, frame(), match="an item the loop goes over")


def centred(table):
    out = []
    for row, mean in zip(table.copy(), table[::-1]):
        row -= mean
        out.append(float(row[0]))
    return out


def fills_split_parts(table):
    out = []
    for part in np.array_split(table.copy(), 2):
        part += 1
        out.append(float(part.sum()))
    return out


def fills_made_rows(n):
    out = []
    for row in np.arange(2 * n).reshape(n, 2):
        row += 1
        out.append(int(row.sum()))
    return out


@pytest.mark.parametrize(
    "function", [fills_a_copy, fills_a_zipped_copy, centred, fills_split_parts]
)
def test_a_pass_may_change_its_part_of_a_copy(function):
    same(function, lambda: (np.arange(8.0).reshape(4, 2),))


def test_a_pass_may_change_its_part_of_a_new_array():
    same(fills_made_rows, lambda: (4,))


def prunes(folder):
    out = []
    for _, folders, files in os.walk(folder):
        folders[:] = [f for f in folders if f != ".git"]
        out.append(files)
    return out


def prunes_by_removing(folder):
    out = []
    for _, folders, files in os.walk(folder):
        if ".git" in folders:
            folders.remove(".git")
        out.append(files)
    return out


@pytest.mark.parametrize("function", [prunes, prunes_by_removing])
def test_pruning_os_walk_is_refused(function, tmp_path):
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    refused(function, tmp_path, match="changes the folders that os.walk goes to next")


def lists_folders(folder):
    out = []
    for _, folders, files in os.walk(folder):
        out.append((sorted(folders), sorted(files)))
    return sorted(out)


def test_os_walk_without_pruning(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.txt").touch()
    same(lists_folders, lambda: (tmp_path,))


def marks(table):
    out = []
    for x in range(3):
        table.attrs.update(label=x)
        out.append(x)
    return out


def test_a_frame_s_attributes_are_part_of_it():
    refused(marks, pd.DataFrame({"a": [1]}), match="changes `table`")


# --------------------------------------------------------------------------
# 5. Exceptions
# --------------------------------------------------------------------------


class SampleError(ValueError):
    def __init__(self, sample):
        super().__init__(f"bad sample {sample}")
        self.sample = sample


class MissingFile(OSError):
    def __init__(self, number, name):
        super().__init__(number, "gone", name)


def raises_its_own(xs):
    out = []
    for x in xs:
        if x == 3:
            raise SampleError(x) from KeyError(x)
        out.append(x)
    return out


def raises_an_os_error(xs):
    for x in xs:
        if x == 3:
            raise MissingFile(2, "data.csv")


def test_an_exception_is_not_made_twice():
    with pytest.raises(SampleError) as caught:
        cluster(parallel=True, cores=2)(raises_its_own)([1, 2, 3, 4])
    assert str(caught.value) == "bad sample 3"
    assert caught.value.sample == 3
    assert repr(caught.value.__cause__) == "KeyError(3)"
    assert caught.value.__notes__[0].startswith("In pass 3 of 4")
    with pytest.raises(MissingFile) as caught:
        cluster(parallel=True, cores=2)(raises_an_os_error)([1, 2, 3, 4])
    assert (caught.value.errno, caught.value.filename) == (2, "data.csv")


def writes_past_the_end(xs):
    table = [0, 0, 0]
    for x in xs:
        print(x)
        table[x] = x
    return table


def counts_with_a_handler(words):
    counts = {}
    for word in words:
        try:
            counts[word] += 1
        except KeyError:
            counts[word] = 1
    return counts


@pytest.mark.parametrize("cores", [1, 2])
def test_a_write_that_fails_says_which_pass_and_that_it_was_the_write(cores):
    with pytest.raises(IndexError) as caught:
        cluster(parallel=True, cores=cores)(writes_past_the_end)([1, 2, 3, 4])
    (note,) = caught.value.__notes__
    assert note.startswith("In pass 3 of 4 of the loop")
    assert "outside any `try`" in note
    with pytest.raises(KeyError) as caught:
        cluster(parallel=True, cores=cores)(counts_with_a_handler)(["a", "b"])
    assert "In pass 1 of 2" in caught.value.__notes__[0]


# --------------------------------------------------------------------------
# 6. Functions and classes of the script
# --------------------------------------------------------------------------

SCRIPT = """
import concurrent.futures, multiprocessing, pickle, sys
from clustrix import cluster


class Result:
    def __init__(self, value):
        self.value = value


def double(x):
    return Result(2 * x.value)


@cluster(parallel=True, cores=2)
def saved(folder, n):
    names = []
    for i in range(n):
        name = f"{folder}/{i}.pkl"
        with open(name, "wb") as handle:
            pickle.dump(Result(i), handle)
        with open(name, "rb") as handle:
            assert type(pickle.load(handle)) is Result
        names.append(name)
    return names


@cluster(parallel=True, cores=2)
def in_processes(n, method):
    out = []
    for i in range(n):
        context = multiprocessing.get_context(method)
        with concurrent.futures.ProcessPoolExecutor(2, mp_context=context) as pool:
            out.append([r.value for r in pool.map(double, [Result(i), Result(9)])])
    return out


if __name__ == "__main__":
    print([pickle.load(open(name, "rb")).value for name in saved(sys.argv[1], 3)])
    print(in_processes(2, "spawn"))
"""


def run_script(tmp_path, source, *arguments):
    script = tmp_path / "script.py"
    script.write_text(textwrap.dedent(source))
    package = os.path.dirname(os.path.dirname(clustrix.loop_workers.__file__))
    done = subprocess.run(
        [sys.executable, str(script), *arguments],
        env={**os.environ, "PYTHONPATH": package},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_class_of_the_script_can_be_pickled_in_a_pass(tmp_path):
    shown = run_script(tmp_path, SCRIPT, str(tmp_path))
    assert shown.splitlines() == ["[0, 1, 2]", "[[0, 18], [2, 18]]"]


RESUMABLE = """
import threading
from clustrix import job_records, parallelize

def key():
    return job_records.canonical_digest(parallelize._piece_runner("f"))

first = key()
LOCK = threading.Lock()
print(first == key())
"""


def test_a_piece_s_job_does_not_depend_on_the_rest_of_the_script(tmp_path):
    """An identical call takes back the finished pieces by this key."""
    assert run_script(tmp_path, RESUMABLE).strip() == "True"


NETWORK = """
import sys, torch
from clustrix import cluster


class Net(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.layer = torch.nn.Linear(1, 1)


@cluster(parallel=True, cores=2)
def train(folder):
    names = []
    for i in range(2):
        torch.manual_seed(i)
        torch.save(Net(), f"{folder}/{i}.pt")
        names.append(f"{folder}/{i}.pt")
    return names


if __name__ == "__main__":
    for name in train(sys.argv[1]):
        print(type(torch.load(name, weights_only=False)) is Net)
"""


def test_a_model_of_the_script_can_be_saved_in_a_pass(tmp_path):
    pytest.importorskip("torch")
    assert run_script(tmp_path, NETWORK, str(tmp_path)).split() == ["True", "True"]


def cross_validates(alphas):
    from sklearn.linear_model import Ridge
    from sklearn.model_selection import cross_val_score

    table = np.arange(24.0).reshape(12, 2)
    out = []
    for alpha in alphas:
        scores = cross_val_score(Ridge(alpha), table, table[:, 0], cv=3, n_jobs=2)
        out.append([round(float(s), 6) for s in scores])
    return out


def test_scikit_learn_with_processes_of_its_own_in_a_pass():
    pytest.importorskip("sklearn")
    same(cross_validates, lambda: ([0.1, 1.0],))


# --------------------------------------------------------------------------
# 7. Loops that keep the rules are divided
# --------------------------------------------------------------------------


def factorial_table(n):
    if n <= 1:
        return [1]
    out = []
    for i in range(1, n):
        out.append(i * factorial_table(1)[0])
    return out


class Base:
    def scale(self, x):
        return x * 2


class Simulation(Base):
    STEP = 0.5

    def times(self, xs):
        out = []
        for x in xs:
            out.append(x * Simulation.STEP)
        return out

    def scaled(self, xs):
        out = []
        for x in xs:
            out.append(super().scale(x))
        return out

    def made(self, xs):
        return [type(Simulation()).__name__ + str(x) for x in xs]


def stats_is_a_local(xs):
    time = {}
    os = []
    for x in xs:
        time[x] = x**2
        os.append(x)
    return time, os


def visits(xs):
    out = []
    for x in xs:
        n = 0

        def visit(depth):
            nonlocal n
            n += 1
            if depth:
                visit(depth - 1)

        visit(x)
        out.append(n)
    return out


def helper_with_a_name_of_its_own(xs):
    def add(values):
        x = 0
        for value in values:
            x += value
        return x

    out = []
    for x in xs:
        out.append(add([x, 1]))
    return out


def name_used_again(xs):
    out = []
    for x in xs:
        y = x + 1
        out.append(y)
    for y in out:
        pass
    n = 0
    while n < 2:
        x = n
        n += 1
    return out, y, x


def else_always_runs(xs):
    out = []
    for x in xs:
        out.append(x)
    else:
        out.append("done")
    return out


def query_in_a_variable(xs):
    frame = pd.DataFrame({"a": [1, 2, 3, 4]})
    limit = 2
    expression = "a > @limit"
    out = []
    for x in xs:
        out.append(int(frame.query(expression).a.sum()) + x)
    return out


def evaluated_from_a_variable(xs, limit=3):
    frame = pd.DataFrame({"a": [1, 2, 3, 4]})
    expression = "a * @limit"
    out = []
    for x in xs:
        out.append(int(frame.eval(expression).sum()) + x)
    return out


@pytest.mark.parametrize(
    "function",
    [
        Simulation().times,
        Simulation().scaled,
        Simulation().made,
    ],
)
def test_methods_that_name_their_class(function):
    marked = cluster(parallel=True, cores=2)(function.__func__)
    assert marked(function.__self__, [1, 2, 3]) == function([1, 2, 3])


@pytest.mark.parametrize(
    "function",
    [
        stats_is_a_local,
        visits,
        helper_with_a_name_of_its_own,
        name_used_again,
        else_always_runs,
        query_in_a_variable,
        evaluated_from_a_variable,
    ],
)
def test_a_loop_that_keeps_the_rules_is_divided(function):
    same(function, one_to_four)


def test_a_function_that_calls_itself():
    assert cluster(parallel=True, cores=2)(factorial_table)(5) == [1, 2, 3, 4]


def changes_a_count_outside(xs):
    count = 0
    out = []
    for x in xs:

        def visit():
            nonlocal count
            count += 1

        visit()
        out.append(x)
    return out, count


COUNT = 0


def changes_a_global_count(xs):
    for x in xs:

        def visit():
            global COUNT
            COUNT += 1

        visit()


def helper_reads_the_loop_variable(xs):
    def doubled():
        return x * 2

    out = []
    for x in xs:
        out.append(doubled())
    return out


@pytest.mark.parametrize(
    "function, why",
    [
        (changes_a_count_outside, "the loop sets `count`"),
        (changes_a_global_count, "the loop sets `COUNT`"),
    ],
)
def test_a_function_that_reaches_out_of_the_pass_is_refused(function, why):
    with pytest.raises(LoopError, match=why):
        cluster(parallel=True)(function)


def test_a_helper_reads_the_loop_variable():
    assert same(helper_reads_the_loop_variable, one_to_four) == [2, 4, 6, 8]


def maybe_set_again(xs, ys):
    out = []
    for x in xs:
        out.append(x)
    for x in ys:
        pass
    return out, x


def test_a_name_the_later_loop_did_not_set():
    divided = cluster(parallel=True, cores=2)(maybe_set_again)
    assert divided([1, 2], [7]) == ([1, 2], 7)
    with pytest.raises(LoopError, match="`x` is set inside the loop"):
        divided([1, 2], [])


# --------------------------------------------------------------------------
# 9. Functions without the mark
# --------------------------------------------------------------------------


async def waits(x):
    return x + 1


def test_an_async_function_is_still_one():
    import asyncio

    decorated = cluster(waits)
    assert inspect.iscoroutinefunction(decorated)
    assert asyncio.run(decorated(1)) == 2


def depth(n):
    return 0 if n == 0 else 1 + deeper(n - 1)


deeper = cluster(depth)


def test_a_decorated_call_costs_one_frame():
    limit = sys.getrecursionlimit()
    here = len(inspect.stack())
    assert deeper((limit - here) // 2 - 30) == (limit - here) // 2 - 30
