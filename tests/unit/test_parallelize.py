"""Splitting a loop must never change what a function returns.

Every function here is run twice -- directly, and through
``clustrix.parallelize`` with its loop cut into chunks -- and the two results
are compared. Nothing is mocked: the split functions are real compiled code,
and the process-pool tests ship them to real worker processes with
cloudpickle, the way a backend would.

The second half is the other side of the contract: loops whose iterations
are *not* independent must be refused, with a reason that names the line.
"""

import ast
import copy
import collections
import hashlib
import itertools
import math
import multiprocessing
import sys
import types
import warnings
from concurrent.futures import ProcessPoolExecutor

import cloudpickle
import pytest

import _hidden_rng_model as model
import _boost_target_model as boost_target
import _secret_holding_model as holder
import _too_big_to_send_model as too_big
from clustrix import parallelize

LEDGER = []


def in_process(body, env, chunks):
    """Run every chunk here, each on its own copy of the environment.

    The copy is what makes this an honest stand-in for separate jobs: a chunk
    that mutates shared state must not be able to pass it to the next one.
    It is made the way a backend makes it, by serializing the environment
    and the chunk together, in one pickle (``parallelize.run``).
    """
    return [
        body(*cloudpickle.loads(cloudpickle.dumps((env, chunk)))) for chunk in chunks
    ]


def _run_pickled(payload):
    from clustrix.loop_workers import take_mark

    body, env, chunk = cloudpickle.loads(payload)
    try:
        return ("returned", body(env, chunk), None)
    except Exception as error:
        return ("raised", error, take_mark(error))


def in_worker_processes(body, env, chunks):
    """Ship each chunk to a separate, freshly spawned Python process. As a
    real backend does (``loop_workers``, a job's error report), the mark an
    iteration's error has comes back beside it, and the earliest piece's
    error is raised once every piece has run."""
    from clustrix.loop_workers import remember_mark

    payloads = [cloudpickle.dumps((body, env, chunk)) for chunk in chunks]
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=2, mp_context=context) as pool:
        outcomes = list(pool.map(_run_pickled, payloads))
    for how, value, mark in outcomes:
        if how == "raised":
            if mark is not None:
                remember_mark(value, mark)
            raise value
    return [value for _, value, _ in outcomes]


def split_run(func, *args, jobs=3, backend=in_process, **kwargs):
    plan = parallelize.plan(func)
    assert plan.parallelizable, plan.explain()
    return parallelize.run(plan, func, args, kwargs, backend, jobs=jobs)


# -- functions whose loops are independent -----------------------------------


def squares(n):
    out = []
    for i in range(n):
        out.append(i * i)
    return out


def filtered_comprehension(xs, k):
    return [x * k for x in xs if x % 2]


def dict_comprehension(xs):
    table = {x: x**2 for x in xs}
    return table


def set_comprehension(words):
    return {w.lower() for w in words}


def float_sum(xs):
    total = 0.0
    for x in xs:
        total += math.sqrt(x) / 7
    return total


def several_accumulators(pairs):
    kept = {}
    count = 0
    names = []
    for i, (key, value) in enumerate(pairs):
        doubled = value * 2
        if doubled > 4:
            continue
        kept[i] = (key, doubled)
        names.append(key)
        count += 1
    return kept, count, names


def writes_into_a_grid(n):
    grid = [[0] * 3 for _ in range(n)]
    for i in range(n):
        for j in range(3):
            grid[i][j] = i * j
    return grid


def returns_before_the_loop(xs):
    if not xs:
        return "empty"
    out = []
    for x in xs:
        out.append(-x)
    return out


def non_commutative_concatenation(words):
    text = ""
    for word in words:
        text = text + word.upper()
    return text


def prepends(words):
    text = ""
    for word in words:
        text = word + text
    return text


def code_after_the_loop(xs, scale):
    values = []
    for x in xs:
        values.append(x * scale)
    best = max(values)
    return {"best": best, "n": len(values), "scale": scale}


def uses_helpers_and_closures(xs):
    offset = 10

    def shift(value):
        return value + offset

    out = []
    for x in xs:
        out.append(shift(x))
    return out


def reuses_a_name_as_a_temporary(xs):
    tmp = "set before the loop"
    out = [tmp]
    for x in xs:
        tmp = x * 3
        out.append(tmp)
    return out


def try_inside_the_body(xs):
    out, failures = [], []
    for x in xs:
        try:
            value = 10 // x
        except ZeroDivisionError as error:
            failures.append(str(error))
            continue
        out.append(value)
    return out, failures


def slice_assignment(n):
    flat = [0] * (2 * n)
    for i in range(n):
        flat[2 * i : 2 * i + 2] = [i, -i]
    return flat


def nested_accumulator(keys):
    buckets = {"even": [], "odd": []}
    for k in keys:
        buckets["even" if k % 2 == 0 else "odd"].append(k)
    return buckets


def method_with_keywords(rows):
    table = []
    for row in rows:
        table.insert(0, row)
    table.sort(key=len)
    return table


def keyword_and_default_arguments(xs, *, power=2, **extra):
    out = []
    for x in xs:
        out.append((x**power, sorted(extra)))
    return out


def seeds_its_own_generator(n):
    import random

    out = []
    for i in range(n):
        generator = random.Random(i)
        out.append(generator.random())
    return out


def seeds_the_global_generator_each_iteration(n):
    import random

    out = []
    for i in range(n):
        random.seed(i)
        out.append(random.random())
    return out


def imports_inside_and_calls_into_the_module(n):
    import math as m

    out = []
    for i in range(n):
        m.floor(i)
        out.append(m.sqrt(i))
    return out


INDEPENDENT = [
    (squares, (10,), {}),
    (squares, (0,), {}),
    (squares, (1,), {}),
    (filtered_comprehension, ([1, 2, 3, 4, 5], 3), {}),
    (dict_comprehension, ([3, 1, 2],), {}),
    (set_comprehension, (["A", "b", "B"],), {}),
    (float_sum, (list(range(1, 200)),), {}),
    (several_accumulators, ([("a", 1), ("b", 2), ("c", 5), ("d", 0)],), {}),
    (writes_into_a_grid, (5,), {}),
    (returns_before_the_loop, ([],), {}),
    (returns_before_the_loop, ([1, 2, 3],), {}),
    (non_commutative_concatenation, (["a", "b", "c", "d"],), {}),
    (prepends, (["a", "b", "c", "d"],), {}),
    (code_after_the_loop, ([4, 9, 2], 1.5), {}),
    (uses_helpers_and_closures, ([1, 2, 3],), {}),
    (reuses_a_name_as_a_temporary, ([1, 2, 3],), {}),
    (try_inside_the_body, ([1, 0, 5, 0, 2],), {}),
    (slice_assignment, (4,), {}),
    (nested_accumulator, (list(range(9)),), {}),
    (method_with_keywords, (["ccc", "a", "bb", "dddd"],), {}),
    (keyword_and_default_arguments, ([1, 2, 3],), {"power": 3, "tag": 1, "b": 2}),
    (seeds_its_own_generator, (6,), {}),
    (imports_inside_and_calls_into_the_module, (6,), {}),
]


@pytest.mark.parametrize(
    "func,args,kwargs", INDEPENDENT, ids=lambda value: getattr(value, "__name__", None)
)
@pytest.mark.parametrize("jobs", [1, 2, 3, 50])
def test_a_split_run_returns_exactly_what_a_direct_call_does(func, args, kwargs, jobs):
    expected = func(*copy.deepcopy(args), **copy.deepcopy(kwargs))

    got = split_run(func, *copy.deepcopy(args), jobs=jobs, **copy.deepcopy(kwargs))

    assert got == expected
    assert type(got) is type(expected)


def test_a_float_sum_is_bit_identical_not_merely_close():
    """Partial sums merged per chunk would reorder the additions. The log is
    replayed in iteration order instead, so not one bit differs."""
    values = [0.1 * i for i in range(1, 2000)]

    assert split_run(float_sum, values, jobs=7).hex() == float_sum(values).hex()


@pytest.mark.parametrize(
    "func,args",
    [
        (squares, (23,)),
        (several_accumulators, ([("a", 1), ("b", 2), ("c", 5), ("d", 0)],)),
        (uses_helpers_and_closures, ([1, 2, 3, 4, 5],)),
        (code_after_the_loop, ([4, 9, 2, 7], 2)),
        (seeds_its_own_generator, (8,)),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_the_split_survives_real_worker_processes(func, args):
    """The chunks cross a process boundary, pickled, as a backend sends them."""
    expected = func(*copy.deepcopy(args))

    assert split_run(func, *args, jobs=4, backend=in_worker_processes) == expected


def test_chunks_cover_every_item_once_in_order():
    for total in range(0, 25):
        for jobs in range(1, 9):
            chunks = parallelize.chunk(list(range(total)), jobs)
            assert [x for c in chunks for x in c] == list(range(total))
            assert len(chunks) <= max(1, jobs)
            if total:
                sizes = [len(c) for c in chunks]
                assert max(sizes) - min(sizes) <= 1 and min(sizes) >= 1


def test_a_range_is_chunked_without_being_materialised():
    chunks = parallelize.chunk(range(10**12), 4)

    assert all(isinstance(c, range) for c in chunks)
    assert sum(len(c) for c in chunks) == 10**12


def test_an_exception_in_an_iteration_propagates_with_its_type():
    def divides(xs):
        out = []
        for x in xs:
            out.append(1 // x)
        return out

    with pytest.raises(ZeroDivisionError):
        split_run(divides, [1, 2, 0, 4], jobs=2)


def test_only_an_error_an_iteration_raised_is_taken_for_the_loop_s_own():
    """Only an error the generated body marked in an iteration may make
    ``run`` run the loop again in order; anything made outside the loop --
    a failed verification, a lost connection -- is raised as it is. The
    mark is kept beside the exception (``loop_workers.MARKS``), never on
    it: a pickle need not keep an exception's ``__dict__``. (This test set
    ``_clustrix_iteration`` on the exception, and asserted it survived a
    pickle; the attribute is gone.)"""
    from clustrix.loop_workers import remember_mark, take_mark

    raised_by_an_iteration = parallelize._raised_by_an_iteration

    marked = ValueError("from the loop")
    remember_mark(marked, (2, 5, "digest", ()))
    assert raised_by_an_iteration(marked)
    assert vars(marked) == {}, "nothing is set on the exception"

    # Another object, even an equal one rebuilt from a pickle, has none.
    assert not raised_by_an_iteration(cloudpickle.loads(cloudpickle.dumps(marked)))
    assert not raised_by_an_iteration(ConnectionError("lost"))
    try:
        raise RuntimeError("the job failed") from marked
    except RuntimeError as wrapper:
        assert not raised_by_an_iteration(wrapper)
    assert parallelize._iteration_mark(marked, take=True) == (2, 5, "digest", ())
    assert not raised_by_an_iteration(marked), "taken once"

    for bad in [(-1, 5, None, ()), "iteration 3", (2, 5, "d"), (2, 5, "d", [])]:
        error = ValueError("set by hand")
        remember_mark(error, bad)
        assert not raised_by_an_iteration(error), bad
        take_mark(error)


def test_an_error_made_outside_the_loop_is_raised_without_a_second_run():
    """A backend's own failure from a later piece -- here a connection that
    ended after the first piece came back -- passes through. Run again in
    order, ``squares`` would have returned its list instead."""

    def connection_lost_after_the_first_piece(body, env, chunks):
        in_process(body, env, chunks[:1])
        raise ConnectionResetError("the connection to the host ended")

    with pytest.raises(ConnectionResetError, match="connection to the host ended"):
        split_run(squares, 8, jobs=2, backend=connection_lost_after_the_first_piece)


def fails_for_one_parameter(settings):
    out = {}
    for setting in settings:
        if setting["alpha"] == 0.7:
            raise ValueError("diverged")
        out[setting["alpha"]] = setting["alpha"] * 2
    return out


def test_an_error_from_a_later_piece_is_raised_as_a_direct_call_raises_it():
    """Iteration 8 of 12 is in the second of three pieces, which starts
    without what iterations 1-4 changed: its error need not be one a direct
    call meets, so the loop runs again in order and its error is raised as a
    direct call raises it, with no note. (This asserted a note naming
    iteration 8; a later piece's error is no evidence of the direct call's.)"""
    settings = [{"alpha": a / 10} for a in range(12)]

    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(
            fails_for_one_parameter, settings, jobs=3, backend=in_worker_processes
        )

    assert getattr(raised.value, "__notes__", []) == []
    assert not hasattr(raised.value, "_clustrix_failed_item")


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_the_note_on_an_iterations_error_names_the_item_and_its_number():
    """A simulated user's sweep failed at one setting and the error did not
    say which. The pieces run in other processes, so what is recorded must
    come back with the exception. The setting is in the first piece, whose
    error is the direct call's."""
    settings = [{"alpha": a / 10} for a in range(12)]
    settings[2], settings[7] = settings[7], settings[2]

    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(
            fails_for_one_parameter, settings, jobs=3, backend=in_worker_processes
        )

    notes = "\n".join(getattr(raised.value, "__notes__", []))
    print(notes)
    # The number always; a dict only by its type: an item may hold anything,
    # and the note is printed and logged. The item is kept, unrendered.
    assert "Raised in iteration 3 of 12 (a dict of 1 item)" in notes
    assert "alpha" not in notes
    assert raised.value._clustrix_failed_item == {"alpha": 0.7}
    assert "catch the exception inside the loop body" in notes


class Point(collections.namedtuple("Point", "x y")):
    """A tuple subclass whose repr is its own: it is not rendered."""

    def __repr__(self):
        return f"Point(secret={self.x})"


class Opaque:
    def __eq__(self, other):
        return isinstance(other, Opaque)

    __hash__ = object.__hash__


def fails_for_one_value(values):
    out = []
    for value in values:
        if value == values[-1]:
            raise ValueError("diverged")
        out.append(value)
    return out


def fails_for_the_first_value(values):
    out = []
    for value in values:
        if value == values[0]:
            raise ValueError("diverged")
        out.append(value)
    return out


def fails_on_its_token(records):
    out = []
    for record in records:
        if record.endswith("7"):
            raise PermissionError("refused")
        out.append(len(record))
    return out


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
@pytest.mark.parametrize(
    "values, shown",
    [
        ([0.1 * i for i in range(7)] + [0.7], "(item 0.7)"),
        ([(i, None) for i in range(7)] + [(7, 2.5, True)], "(item (7, 2.5, True))"),
        ([(i, "x") for i in range(7)] + [(7, b"ok")], "(a tuple of 2 items)"),
        ([str(i) for i in range(7)] + ["short"], "(a str of 5 characters)"),
        ([str(i) for i in range(7)] + ["y" * 100], "(a str of 100 characters)"),
        ([b"%d" % i for i in range(7)] + [b"key"], "(a bytes of 3 bytes)"),
        ([[i] for i in range(7)] + [[7]], "(a list of 1 item)"),
        ([Point(i, i) for i in range(7)] + [Point(7, 7)], "(a Point of 2 items)"),
        ([object() for _ in range(7)] + [Opaque()], "(an Opaque)"),
    ],
    ids=[
        "float",
        "tuple-of-plain",
        "tuple-with-str",
        "short-str",
        "long-str",
        "bytes",
        "list",
        "namedtuple",
        "no-length",
    ],
)
def test_the_note_shows_an_item_only_when_it_is_a_number_bool_or_none(values, shown):
    # The item raises first, in the first piece: only that piece's error is
    # the direct call's, and carries the note. (This raised at the last
    # item, in the last piece, whose error now runs the loop in order.)
    values = values[-1:] + values[:-1]
    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(
            fails_for_the_first_value, values, jobs=3, backend=in_worker_processes
        )

    notes = "\n".join(raised.value.__notes__)
    print(notes)
    assert f"Raised in iteration 1 of 8 {shown}" in notes
    assert raised.value._clustrix_failed_item == values[0]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_a_token_held_by_an_item_does_not_reach_the_note():
    records = [f"token-{'s' * 90}-{i}" for i in range(9)]
    # The record that raises is in the first piece, whose error carries the
    # note; a later piece's runs the loop in order, with none.
    records[1], records[7] = records[7], records[1]

    with pytest.raises(PermissionError) as raised:
        split_run(fails_on_its_token, records, jobs=3, backend=in_worker_processes)

    notes = "\n".join(raised.value.__notes__)
    print(notes)
    assert "Raised in iteration 2 of 9 (a str of 98 characters)" in notes
    assert "token-" not in notes


def test_an_error_an_equal_item_in_a_later_piece_could_have_raised_runs_in_order():
    """Pieces of [5, 5] and [5, 5]: the first item of either may be the one
    that raised, and only the first piece's error is the direct call's. The
    loop runs in order, and raises as a direct call does, with no note.
    (This asserted a note naming iteration 1 "or a later one with the same
    item": the later one's error is no evidence of the direct call's.)"""
    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(
            fails_for_one_value, [5, 5, 5, 5], jobs=2, backend=in_worker_processes
        )

    assert getattr(raised.value, "__notes__", []) == []


def test_a_file_write_before_the_loop_is_named_without_its_arguments():
    """The call is logged; an argument may be a secret written as a literal."""

    def writes_a_secret(n):
        with open("hunter2-token.txt", "w") as fh:
            fh.write("sk-live-secret")
        out = []
        for i in range(n):
            out.append(i)
        return out

    plan = parallelize.plan(writes_a_secret)
    print(parallelize.explain(writes_a_secret))
    assert plan.pre_changes_files is not None
    line, call = plan.pre_changes_files
    assert call == "open()"
    assert "hunter2" not in parallelize.explain(writes_a_secret)

    def makes_a_directory(n):
        from pathlib import Path

        Path("secret-dir").mkdir()
        out = []
        for i in range(n):
            out.append(i)
        return out

    assert parallelize.plan(makes_a_directory).pre_changes_files[1] == "(...).mkdir()"


# -- what only real values can show ------------------------------------------
#
# Each of these loops *looks* independent: nothing in the source proves
# otherwise. The split is attempted, a run-time check catches the problem,
# and the original loop runs instead -- in order, once, on the real objects.


def run_with_fallback(func, *args, jobs=2, backend=in_process):
    plan = parallelize.plan(func)
    assert plan.parallelizable, plan.explain()
    reasons = []
    result = parallelize.run(
        plan, func, args, {}, backend, jobs, on_fallback=reasons.append
    )
    return result, reasons


# Changes its argument. Compiled from a string, so its source cannot be
# read: with source the change is found before anything runs (below), and
# these tests are about the check that runs behind that.
exec("def first_of(state, x):\n    return state.setdefault('first', x)\n")


def mutates_what_it_reads(xs, state):
    out = []
    for x in xs:
        out.append(first_of(state, x))  # noqa: F821 -- defined by the exec above
    return out


def mutates_what_it_reads_in_sight(xs, state):
    out = []
    for x in xs:
        out.append(state.setdefault("first", x))
    return out


def test_a_change_inside_an_expression_in_the_body_is_refused_from_source():
    """``out.append(state.setdefault(...))``, ``out.append(opt.step())``:
    the change is not a statement of its own, and an object whose pickle
    leaves its state out would be changed unseen in every piece."""
    plan = parallelize.plan(mutates_what_it_reads_in_sight)
    assert not plan.parallelizable
    assert "the loop changes state (a method called on it" in (
        parallelize.explain(mutates_what_it_reads_in_sight)
    )


def test_a_loop_that_mutates_shared_state_falls_back_to_the_true_answer():
    expected_state = {}
    expected = mutates_what_it_reads([1, 2, 3, 4], expected_state)

    state = {}
    result, reasons = run_with_fallback(mutates_what_it_reads, [1, 2, 3, 4], state)

    assert result == expected == [1, 1, 1, 1]
    assert (
        state == expected_state
    ), "the caller's object ends as a direct call leaves it"
    assert len(reasons) == 1 and "state" in reasons[0]


def remember(seen, value):
    """A helper that reads -- and so depends on -- what was collected so far."""
    return value + 10 * len(seen)


def collects_into_an_aliased_list(xs):
    out = []
    seen = out  # the same list under another name
    for x in xs:
        out.append(remember(seen, x))
    return out


def test_a_collector_reachable_through_another_name_is_caught_before_any_chunk():
    """The research prototype of this design returned [11, 22, 31, 42] here
    where a direct call gives [1, 12, 23, 34]: the helper sees the list grow
    in a sequential run and sees a stale copy in a split one."""
    chunks_run = []

    def counting_backend(body, env, chunks):
        chunks_run.append(len(chunks))
        return in_process(body, env, chunks)

    plan = parallelize.plan(collects_into_an_aliased_list)
    assert plan.parallelizable, plan.explain()
    reasons = []

    result = parallelize.run(
        plan,
        collects_into_an_aliased_list,
        ([1, 2, 3, 4],),
        {},
        counting_backend,
        2,
        on_fallback=reasons.append,
    )

    assert result == collects_into_an_aliased_list([1, 2, 3, 4]) == [1, 12, 23, 34]
    assert chunks_run == [], "refused before a single chunk was sent anywhere"
    assert "seen" in reasons[0] and "out" in reasons[0]


def collects_inside_a_container_that_is_read(xs):
    out = []
    box = {"results": out}
    for x in xs:
        out.append(x + len(box["results"]))
    return out


def test_an_alias_buried_in_a_container_is_found_too():
    result, reasons = run_with_fallback(
        collects_inside_a_container_that_is_read, [5, 5, 5]
    )

    assert result == collects_inside_a_container_that_is_read([5, 5, 5]) == [5, 6, 7]
    assert "box" in reasons[0]


# Changes the record it is handed. Compiled from a string, so its source
# cannot be read and only running it shows the change (review D5: a write
# in sight is refused before anything runs, below).
exec("def mark_seen(record):\n    record['seen'] = True\n")


def marks_each_item(records):
    done = []
    for record in records:
        mark_seen(record)  # noqa: F821 -- defined by the exec above
        done.append(record["id"])
    return done


def marks_each_item_in_sight(records):
    done = []
    for record in records:
        record["seen"] = True
        done.append(record["id"])
    return done


def mark_it_seen(record):
    record["seen"] = True


def marks_each_item_through_a_helper_in_sight(records):
    done = []
    for record in records:
        mark_it_seen(record)
        done.append(record["id"])
    return done


def copies_each_item_then_marks_it(records):
    done = []
    for record in records:
        record = dict(record)
        record["seen"] = True
        done.append(record)
    return done


def test_items_modified_in_place_are_modified_for_the_caller_too():
    """A worker would mark its own copies and the caller's would stay as
    they were. The chunk reports that its items changed. (Through a helper
    whose source cannot be read: review D5 moved a change in sight to
    before anything runs, the next test.)"""
    records = [{"id": i} for i in range(4)]

    result, reasons = run_with_fallback(marks_each_item, records)

    assert result == [0, 1, 2, 3]
    assert all(record.get("seen") for record in records)
    assert "items being looped over" in reasons[0]


def test_a_change_to_the_item_in_sight_is_refused_before_anything_runs():
    """D5: found after the pieces ran, everything they did ran twice.
    explain() says it, and a record rebound first is the iteration's own."""
    plan = parallelize.plan(marks_each_item_in_sight)
    print(plan.explain())
    assert not plan.parallelizable
    assert "the loop changes record, an item of what it runs over" in plan.explain()
    assert parallelize.plan(copies_each_item_then_marks_it).parallelizable
    # Through a project function whose source shows the change.
    helped = parallelize.plan(marks_each_item_through_a_helper_in_sight)
    print(helped.explain())
    assert not helped.parallelizable
    assert "passed to mark_it_seen, which changes it" in helped.explain()


def draw_with_source():
    import random

    return random.random()


# A helper whose source cannot be read -- compiled from a string, as in a
# notebook cell run with exec, or code inspect cannot find -- so only
# running it can show what it does.
exec("def draw():\n    import random\n    return random.random()\n")


def draws_through_a_helper(n):
    out = []
    for _ in range(n):
        out.append(draw())  # noqa: F821 -- defined by the exec above
    return out


def draws_through_a_helper_with_source(n):
    out = []
    for _ in range(n):
        out.append(draw_with_source())
    return out


def test_a_helper_that_uses_the_global_generator_is_refused_from_its_source():
    """Found by reading the helper, before anything runs: found only at run
    time, the loop ran twice (in pieces, then in order)."""
    how, explanation = outcome_of(draws_through_a_helper_with_source, 6)

    assert how == "refused"
    assert (
        "draw_with_source() calls random.random() (draw_with_source, line"
        in explanation
    )


def test_a_helper_that_uses_the_global_generator_is_caught_at_run_time():
    """The loop body never mentions ``random``, and the helper's source
    cannot be read; only running it shows that the shared generator moved.
    The chunks run in other processes, as they do under a real backend, so
    this process's generator is where a direct call would find it when the
    original loop takes over."""
    import random

    random.seed(1234)
    expected = draws_through_a_helper(6)

    random.seed(1234)
    result, reasons = run_with_fallback(
        draws_through_a_helper, 6, jobs=3, backend=in_worker_processes
    )

    assert result == expected
    assert "random number generator" in reasons[0]


# -- generators the body never names ----------------------------------------
#
# A simulated user found every one of these divided, each piece drawing the
# same numbers ("distinct replicates: 1 of 12"): the generator lived where
# neither the pickle of what the body names nor the global-state check
# looks. They run in spawned processes, which import this module afresh --
# as a worker does -- so each piece really does start from the seed.

HELPER_RNG = model.np.random.default_rng(42)


class Network:
    def __init__(self, seed):
        self.rng = model.np.random.default_rng(seed)

    def run(self, a):
        return a + self.rng.normal()


NET = Network(1)


def draws_from_a_module_generator(a):
    return a + HELPER_RNG.normal()


def draws_from_its_default(a, rng=HELPER_RNG):
    return a + rng.normal()


def uses_the_module_level_network(a):
    return NET.run(a)


def reset_hidden_generators():
    global HELPER_RNG, NET
    HELPER_RNG = model.np.random.default_rng(42)
    draws_from_its_default.__defaults__ = (HELPER_RNG,)
    NET = Network(1)
    model.reset()


def through_a_helpers_global(alphas):
    out = []
    for a in alphas:
        out.append(draws_from_a_module_generator(a))
    return out


def through_a_helpers_default(alphas):
    out = []
    for a in alphas:
        out.append(draws_from_its_default(a))
    return out


def through_a_module_level_object(alphas):
    out = []
    for a in alphas:
        out.append(uses_the_module_level_network(a))
    return out


def through_a_module_attribute_in_the_body(alphas):
    out = []
    for a in alphas:
        out.append(a + model.RNG.normal())
    return out


def through_a_project_module(alphas):
    out = []
    for a in alphas:
        out.append(model.noisy(a))
    return out


def through_a_module_imported_in_the_function(alphas):
    import _hidden_rng_model as lab

    out = []
    for a in alphas:
        out.append(lab.noisy(a))
    return out


def through_a_plain_random_instance(alphas):
    out = []
    for a in alphas:
        out.append(model.plain_noise(a))
    return out


def through_a_generator_made_on_first_use(alphas):
    out = []
    for a in alphas:
        out.append(model.lazily_seeded(a))
    return out


def through_spawn(alphas):
    out = []
    for a in alphas:
        out.append(model.spawned(a))
    return out


@pytest.mark.parametrize(
    "func, where",
    [
        (through_a_helpers_global, "draws_from_a_module_generator"),
        (through_a_helpers_default, "draws_from_its_default"),
        (through_a_module_level_object, "uses_the_module_level_network"),
        (through_a_module_attribute_in_the_body, "model"),
        (through_a_project_module, "model"),
        (through_a_module_imported_in_the_function, "lab"),
        (through_a_plain_random_instance, "model"),
        (through_a_generator_made_on_first_use, "model"),
        (through_spawn, "model"),
    ],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_a_generator_the_body_does_not_name_is_caught_at_run_time(func, where):
    alphas = [0.0] * 6
    reset_hidden_generators()
    expected = func(alphas)
    assert len(set(expected)) == len(alphas), "the test proves nothing"

    reset_hidden_generators()
    result, reasons = run_with_fallback(
        func, alphas, jobs=3, backend=in_worker_processes
    )
    print(reasons)

    assert result == expected
    assert len(reasons) == 1
    # Caught after the pieces ran, by the generator check; or (review C3)
    # before any ran, when a reused worker's module holds the function
    # with a generator in another state than the caller's.
    assert (
        f"a random number generator reachable from {where}" in reasons[0]
        or f".{where} holds other state there" in reasons[0]
    ), reasons


def only_looks_at_a_generator(alphas):
    out = []
    for a in alphas:
        out.append(model.only_looks(a) + float(model.np.mean([a, 1.0])))
    return out


def test_a_generator_that_is_reachable_but_not_drawn_from_leaves_the_split():
    reset_hidden_generators()
    how, result = outcome_of(only_looks_at_a_generator, [0.0, 1.0, 2.0, 3.0])

    assert (how, result) == ("split", [9.5, 11.0, 12.5, 14.0])


_TORCH_GENERATOR_MODULE = """
import torch

GENERATOR = torch.Generator().manual_seed(3)


def noisy(a):
    return a + float(torch.rand(1, generator=GENERATOR))


def through_a_module_level_torch_generator(alphas):
    out = []
    for a in alphas:
        out.append(noisy(a))
    return out
"""


def test_a_module_level_torch_generator_is_caught_at_run_time(tmp_path, monkeypatch):
    """``generator=`` passes the static check; the generator is still one
    object every piece would start from."""
    pytest.importorskip("torch")
    (tmp_path / "torch_generator_model.py").write_text(_TORCH_GENERATOR_MODULE)
    monkeypatch.syspath_prepend(str(tmp_path))
    # A module of this name imported by an earlier session in this process
    # (pytest.main run twice, as mutmut does) is from a directory since
    # deleted: its source cannot be read. Import this one.
    monkeypatch.delitem(sys.modules, "torch_generator_model", raising=False)
    import torch_generator_model

    func = torch_generator_model.through_a_module_level_torch_generator
    alphas = [0.0] * 6
    torch_generator_model.GENERATOR.manual_seed(3)
    expected = func(alphas)
    torch_generator_model.GENERATOR.manual_seed(3)
    result, reasons = run_with_fallback(
        func, alphas, jobs=3, backend=in_worker_processes
    )

    assert result == expected
    assert "a random number generator reachable from noisy" in reasons[0]


# -- what the functions the loop calls do to their arguments ----------------


def train_epoch(model, opt, X, y):
    opt.zero_grad()
    loss = ((model(X).squeeze(-1) - y) ** 2).mean()
    loss.backward()
    opt.step()
    return loss.item()


def fit(X, y, epochs=200):
    """A simulated ML researcher's epoch loop, as written. It was reported
    SPLIT with model and opt "read-only"; on ssh it failed to pickle, and
    locally it trained twice (in pieces, then in order)."""
    import torch

    torch.manual_seed(0)
    model = torch.nn.Linear(X.shape[1], 1)
    opt = torch.optim.Adam(model.parameters(), lr=1e-2)
    losses = [train_epoch(model, opt, X, y) for _ in range(epochs)]
    return model, losses[-1]


def record_in(seen, x):
    seen.append(x)
    return len(seen)


def record_through_another(seen, x):
    return record_in(seen, x)


def collects_through_a_helper(xs):
    seen = []
    out = []
    for x in xs:
        out.append(record_in(seen, x))
    return out


def collects_two_calls_down(xs):
    seen = []
    out = []
    for x in xs:
        out.append(record_through_another(seen=seen, x=x))
    return out


def fills_a_fresh_buffer_through_a_helper(xs):
    out = []
    for x in xs:
        buffer = []
        record_in(buffer, x)
        out.append(buffer)
    return out


def scaled(table, i):
    return table[i] * 2


def reads_through_a_helper(table):
    out = []
    for i in range(len(table)):
        out.append(scaled(table, i))
    return out


def test_an_epoch_loop_whose_helper_steps_the_optimizer_is_refused():
    how, explanation = outcome_of(fit, None, None)

    print(explanation)
    assert how == "refused"
    assert "opt is passed to train_epoch, which changes it (opt, line" in explanation


@pytest.mark.parametrize(
    "func, because",
    [
        (collects_through_a_helper, "seen is passed to record_in, which changes it"),
        (
            collects_two_calls_down,
            "seen is passed to record_through_another, which changes it",
        ),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_a_value_a_helper_changes_is_not_read_only(func, because):
    how, explanation = outcome_of(func, [1, 2, 3, 4])

    assert how == "refused"
    assert because in explanation


def test_a_helper_changing_what_the_iteration_made_or_only_reading_is_divided():
    xs = [1, 2, 3, 4]
    assert outcome_of(fills_a_fresh_buffer_through_a_helper, xs) == (
        "split",
        [[1], [2], [3], [4]],
    )
    assert outcome_of(reads_through_a_helper, xs) == ("split", [2, 4, 6, 8])


def seeds_numpy_in_a_project_module(alphas):
    out = []
    for a in alphas:
        out.append(model.reseeds_the_global_generator(a))
    return out


def test_a_project_module_function_that_seeds_numpy_is_refused_from_its_source():
    how, explanation = outcome_of(seeds_numpy_in_a_project_module, [0.0, 1.0])

    assert how == "refused"
    assert (
        "model.reseeds_the_global_generator() calls np.random.seed() "
        "(reseeds_the_global_generator, line" in explanation
    )


_FIRST_IMPORT_MODULE = """
def imports_numpy_in_the_loop(n):
    out = []
    for i in range(n):
        import numpy

        out.append(int(numpy.int64(i) * 2))
    return out


# Compiled from a string, so its source cannot be read: reading a helper's
# source refuses the loop before it runs, and this test is about the check
# that runs behind that one.
exec(
    "def seed_numpy():\\n"
    "    import numpy\\n"
    "    numpy.random.seed(0)\\n"
    "    return float(numpy.random.rand())\\n"
)


def seeds_numpy_through_a_helper(n):
    out = []
    for _ in range(n):
        out.append(seed_numpy())
    return out
"""

_FIRST_IMPORT_RUNNER = """
import json, sys
import cloudpickle
from clustrix import parallelize
import first_import

def in_process(body, env, chunks):
    return [
        body(*cloudpickle.loads(cloudpickle.dumps((env, chunk)))) for chunk in chunks
    ]

loaded_at_start = "numpy" in sys.modules
report = {"numpy_loaded_at_start": loaded_at_start}
for name in ("imports_numpy_in_the_loop", "seeds_numpy_through_a_helper"):
    func = getattr(first_import, name)
    plan = parallelize.plan(func)
    reasons = []
    result = parallelize.run(
        plan, func, (6,), {}, in_process, 3, on_fallback=reasons.append
    )
    report[name] = {"split": plan.parallelizable, "reasons": reasons,
                    "result": result}
print(json.dumps(report))
"""


def test_a_loop_that_first_imports_numpy_is_divided_and_a_seed_still_caught(
    tmp_path,
):
    """A loop whose iterations ``import torch`` (which imports NumPy) was
    refused on a real GPU host for "changing the global random number
    generator": NumPy was not loaded before the first chunk and was after,
    so the state looked moved when nothing had drawn from it. Run in a fresh
    interpreter, where NumPy really is imported for the first time inside
    the loop. The check must still see a helper that seeds NumPy's global
    generator, which the loop body never names."""
    import json
    import os
    import subprocess
    import sys

    (tmp_path / "first_import.py").write_text(_FIRST_IMPORT_MODULE)
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    finished = subprocess.run(
        [sys.executable, "-c", _FIRST_IMPORT_RUNNER],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), root])},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert finished.returncode == 0, finished.stderr
    report = json.loads(finished.stdout.strip().splitlines()[-1])
    print(json.dumps(report, indent=2))

    assert report["numpy_loaded_at_start"] is False, "the test proves nothing"
    imports = report["imports_numpy_in_the_loop"]
    assert imports["split"] and imports["reasons"] == []
    assert imports["result"] == [0, 2, 4, 6, 8, 10]
    seeds = report["seeds_numpy_through_a_helper"]
    assert seeds["split"]
    assert len(seeds["reasons"]) == 1
    assert "random number generator" in seeds["reasons"][0]


_FIRST_TORCH_IMPORT_MODULE = """
def imports_torch_in_the_loop(n):
    out = []
    for i in range(n):
        import torch

        out.append(int(torch.tensor(i) * 2))
    return out


# Compiled from a string, so its source cannot be read (see seed_numpy).
exec(
    "def seed_torch():\\n"
    "    import torch\\n"
    "    torch.manual_seed(0)\\n"
    "    return float(torch.rand(1))\\n"
)


def seeds_torch_through_a_helper(n):
    out = []
    for _ in range(n):
        out.append(seed_torch())
    return out
"""


def test_a_loop_that_first_imports_torch_is_divided_and_a_seed_still_caught(
    tmp_path,
):
    """The NumPy case above, for torch's own CPU generator, which the
    run-time check reads too. torch was not loaded before the first chunk
    and was after, so its state looked moved when nothing had drawn from
    it. Run in a fresh interpreter, where torch really is imported for the
    first time inside the loop; a helper that seeds torch's global generator
    must still be caught."""
    pytest.importorskip("torch")
    import json
    import os
    import subprocess
    import sys

    (tmp_path / "first_import.py").write_text(_FIRST_TORCH_IMPORT_MODULE)
    runner = (
        _FIRST_IMPORT_RUNNER.replace('"numpy" in sys.modules', '"torch" in sys.modules')
        .replace("numpy_loaded_at_start", "torch_loaded_at_start")
        .replace("imports_numpy_in_the_loop", "imports_torch_in_the_loop")
        .replace("seeds_numpy_through_a_helper", "seeds_torch_through_a_helper")
    )
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    path = [str(tmp_path), root] + os.environ.get("PYTHONPATH", "").split(os.pathsep)
    finished = subprocess.run(
        [sys.executable, "-c", runner],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in path if p)},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert finished.returncode == 0, finished.stderr
    report = json.loads(finished.stdout.strip().splitlines()[-1])
    print(json.dumps(report, indent=2))

    assert report["torch_loaded_at_start"] is False, "the test proves nothing"
    imports = report["imports_torch_in_the_loop"]
    assert imports["split"] and imports["reasons"] == []
    assert imports["result"] == [0, 2, 4, 6, 8, 10]
    seeds = report["seeds_torch_through_a_helper"]
    assert seeds["split"]
    assert len(seeds["reasons"]) == 1
    assert "random number generator" in seeds["reasons"][0]


def _pandas_free_loop(n):
    """A loop that uses neither NumPy nor torch."""
    import statistics

    out = {}
    for s in range(n):
        out[s] = statistics.mean([s, s + 1, s + 2])
    return out


def test_a_divided_loop_that_uses_no_torch_does_not_require_torch():
    """A pandas-only loop sent to SLURM as a divided loop asked the cluster
    for torch and its nine dependencies, even with
    ``replicate_local_environment=False``: the run-time RNG check generated
    into every chunk held ``import torch`` (and ``import numpy``), and
    dependency detection reads import statements from the code that travels
    (``utils._body_imports``). The build then outlasted venv_setup_timeout.
    The check's imports are optional and must not become the job's
    requirements; only the loop's own imports may."""
    from clustrix import utils

    split = parallelize.bind(parallelize.plan(_pandas_free_loop), _pandas_free_loop)
    imports = utils._body_imports(split.body)
    print("the chunk's code imports:", sorted(imports))
    assert "torch" not in imports
    assert "numpy" not in imports
    required = utils.serialize_function(split.body, ({}, [0, 1]), {})
    print("required on the cluster:", sorted(required["required_packages"]))
    assert "torch" not in required["required_packages"]
    assert "numpy" not in required["required_packages"]


def test_a_loop_that_imports_torch_itself_still_requires_it():
    from clustrix import utils

    def uses_torch(n):
        out = []
        for i in range(n):
            import torch

            out.append(int(torch.tensor(i)))
        return out

    split = parallelize.bind(parallelize.plan(uses_torch), uses_torch)
    assert "torch" in utils._body_imports(split.body)


_NO_TORCH_MODULE = """
def pure(n):
    out = []
    for i in range(n):
        out.append(i * 2)
    return out
"""

_NO_TORCH_RUNNER = """
import json, sys
import cloudpickle
from clustrix import parallelize
from no_torch import pure

def in_process(body, env, chunks):
    return [
        body(*cloudpickle.loads(cloudpickle.dumps((env, chunk)))) for chunk in chunks
    ]

plan = parallelize.plan(pure)
result = parallelize.run(plan, pure, (6,), {}, in_process, 3)
print(json.dumps({"split": plan.parallelizable, "result": result,
                  "torch_loaded": "torch" in sys.modules}))
"""


def test_a_divided_loop_that_uses_no_torch_never_imports_it(tmp_path):
    """Every local worker of a pure-Python divided loop imported torch for
    the RNG check (227 MB resident each, 2.7 GB for 12 workers). torch is
    read only when it is already loaded or the loop imports it."""
    pytest.importorskip("torch")
    import json
    import os
    import subprocess
    import sys

    (tmp_path / "no_torch.py").write_text(_NO_TORCH_MODULE)
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    finished = subprocess.run(
        [sys.executable, "-c", _NO_TORCH_RUNNER],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), root])},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert finished.returncode == 0, finished.stderr
    report = json.loads(finished.stdout.strip().splitlines()[-1])
    print(report)
    assert report["split"] and report["result"] == [0, 2, 4, 6, 8, 10]
    assert report["torch_loaded"] is False


def test_the_code_before_the_loop_runs_once_even_when_the_split_is_abandoned():
    calls = []

    def expensive_setup():
        calls.append("setup")
        return {}

    def setup_then_mutate(xs):
        state = expensive_setup()
        out = []
        for x in xs:
            out.append(first_of(state, x))  # noqa: F821 -- exec-defined above
        return out

    result, reasons = run_with_fallback(setup_then_mutate, [7, 8, 9])

    assert result == [7, 7, 7]
    assert reasons and calls == ["setup"]


def test_no_fallback_is_reported_when_the_split_goes_through():
    result, reasons = run_with_fallback(squares, 9, jobs=4)

    assert result == squares(9) and reasons == []


def test_the_code_around_the_loop_goes_through_invoke_unless_it_is_cheap():
    """``invoke`` is how a backend runs ``pre`` and ``post`` as jobs."""

    def work_around(n):
        base = sum(k for k in range(n))
        out = []
        for i in range(n):
            out.append(base + i)
        return squares(len(out)) + out

    invoked = []

    def recording_invoke(function, *arguments):
        invoked.append(function.__name__)
        return function(*arguments)

    for func, expected_calls in (
        (work_around, ["__cx_pre", "__cx_post"]),
        (squares, []),
    ):
        invoked.clear()
        plan = parallelize.plan(func)
        got = parallelize.run(
            plan, func, (5,), {}, in_process, 2, invoke=recording_invoke
        )
        assert got == func(5)
        assert invoked == expected_calls


# -- loops that must be refused ----------------------------------------------


def running_total(xs):
    out, previous = [], 0
    for x in xs:
        previous = previous + x
        out.append(previous)
    return out


def stops_early(xs):
    out = []
    for x in xs:
        if x > 3:
            break
        out.append(x)
    return out


def reads_what_it_collects(xs):
    out = []
    for x in xs:
        out.append(x + len(out))
    return out


def writes_a_global(xs):
    for x in xs:
        LEDGER.append(x)
    return len(LEDGER)


def uses_the_last_value(xs):
    for x in xs:
        doubled = x * 2
    return doubled


def unseeded_global_random(n):
    import random

    out = []
    for _ in range(n):
        out.append(random.random())
    return out


def returns_from_the_loop(xs):
    for x in xs:
        if x < 0:
            return x
    return None


def conditional_carry(xs):
    out = []
    for x in xs:
        if x > 0:
            last_positive = x
        out.append(last_positive)
    return out


def loop_with_else(xs):
    out = []
    for x in xs:
        out.append(x)
    else:
        out.append("done")
    return out


def augmented_and_tested(xs):
    total = 0
    out = []
    for x in xs:
        total += x
        if total > 5:
            out.append(x)
    return out


def assigns_a_declared_global(xs):
    global LEDGER
    for x in xs:
        LEDGER = [x]
    return LEDGER


def yields(xs):
    for x in xs:
        yield x


REFUSED = [
    (running_total, "previous", "previous iteration"),
    (stops_early, "break", "break"),
    (reads_what_it_collects, "out", "also read"),
    (writes_a_global, "LEDGER", "not created in this function"),
    (uses_the_last_value, "doubled", "after it"),
    (unseeded_global_random, "random.random", "random generator"),
    (seeds_the_global_generator_each_iteration, "random.seed", "random generator"),
    (returns_from_the_loop, "returns", "returns"),
    (conditional_carry, "last_positive", "previous iteration"),
    (loop_with_else, "else", "else"),
    (augmented_and_tested, "total", "previous iteration"),
]


@pytest.mark.parametrize(
    "func,names,because", REFUSED, ids=lambda value: getattr(value, "__name__", None)
)
def test_a_dependent_loop_is_refused_and_the_reason_names_the_cause(
    func, names, because
):
    plan = parallelize.plan(func)

    assert not plan.parallelizable
    reasons = " | ".join(b.reason for loop in plan.loops for b in loop.blockers)
    assert names in reasons and because in reasons, reasons
    with pytest.raises(ValueError):
        parallelize.bind(plan, func)


def test_a_generator_is_not_analysed_at_all():
    plan = parallelize.plan(yields)

    assert not plan.parallelizable
    assert "generators" in plan.unavailable


def test_a_function_without_source_is_declined_not_crashed_on():
    namespace = {}
    exec("def made_up(xs):\n    return [x for x in xs]\n", namespace)

    plan = parallelize.plan(namespace["made_up"])

    assert not plan.parallelizable
    assert "source is not available" in plan.unavailable


def test_blockers_report_the_line_in_the_file_not_in_the_function():
    import inspect

    plan = parallelize.plan(stops_early)
    first_line = inspect.getsourcelines(stops_early)[1]

    (blocker,) = plan.loops[0].blockers
    assert blocker.line == first_line + 4  # the `break` statement itself


def test_explain_says_what_was_decided_in_words():
    split = parallelize.explain(several_accumulators)
    refused = parallelize.explain(running_total)

    assert "SPLIT" in split
    assert "collected in order: count, kept, names" in split
    assert "private to each iteration: doubled" in split
    assert "not split" in refused and "previous" in refused


def test_the_first_splittable_loop_is_chosen_and_the_rest_still_run():
    def two_loops(xs):
        firsts = []
        for x in xs:
            firsts.append(x + 1)
        seconds = []
        for y in firsts:
            seconds.append(y * 2)
        return seconds

    plan = parallelize.plan(two_loops)

    assert [loop.parallelizable for loop in plan.loops] == [True, True]
    assert plan.chosen is plan.loops[0]
    assert split_run(two_loops, [1, 2, 3]) == two_loops([1, 2, 3])


def test_a_later_loop_is_split_when_an_earlier_one_cannot_be():
    def carried_then_free(xs):
        running, previous = [], 0
        for x in xs:
            previous = previous + x
            running.append(previous)
        out = []
        for r in running:
            out.append(r * r)
        return out

    plan = parallelize.plan(carried_then_free)

    assert [loop.parallelizable for loop in plan.loops] == [False, True]
    assert split_run(carried_then_free, [1, 2, 3, 4]) == carried_then_free([1, 2, 3, 4])


def test_where_the_surrounding_code_may_run_is_decided_from_what_it_does():
    """Unpacking arguments can happen in the caller; real work is a job."""

    def trivial_around(xs):
        out = []
        for x in xs:
            out.append(x)
        return out

    def work_before(path):
        rows = open(path).read().split()
        out = []
        for row in rows:
            out.append(row)
        return out

    cheap, costly = parallelize.plan(trivial_around), parallelize.plan(work_before)

    assert cheap.pre_is_cheap and cheap.post_is_cheap
    assert not costly.pre_is_cheap and costly.post_is_cheap


def test_a_global_rebound_after_planning_is_seen_by_the_split():
    """The plan is compiled once; what the function reads is looked up per call."""
    namespace = {"FACTOR": 2}
    source = "def scaled(xs):\n    return [x * FACTOR for x in xs]\n"
    import linecache

    filename = "<scaled-for-test>"
    linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)
    exec(compile(source, filename, "exec"), namespace)
    scaled = namespace["scaled"]
    plan = parallelize.plan(scaled)
    assert plan.parallelizable, plan.explain()

    assert parallelize.run(plan, scaled, ([1, 2],), {}, in_process, 2) == [2, 4]
    namespace["FACTOR"] = 10
    assert parallelize.run(plan, scaled, ([1, 2],), {}, in_process, 2) == [10, 20]


# -- declining a split that is safe but not worth making ---------------------


def tally_into(xs, seen):
    """Mutates an argument through an accumulator: a direct call leaves
    ``seen`` extended, and so must any way of running this."""
    for x in xs:
        seen.append(x * 2)
    return len(seen)


def run_recording(func, *args, should_split, jobs=3):
    """Run through the engine and report everything the hooks were told."""
    told = {"chunks": 0, "asked": [], "unsplit": [], "fallback": []}

    def counting_backend(body, env, chunks):
        told["chunks"] += len(chunks)
        return in_process(body, env, chunks)

    def ask(count):
        told["asked"].append(count)
        return should_split

    result = parallelize.run(
        parallelize.plan(func),
        func,
        args,
        {},
        counting_backend,
        jobs,
        on_fallback=told["fallback"].append,
        should_split=ask,
        on_unsplit=lambda count, seconds: told["unsplit"].append((count, seconds)),
    )
    return result, told


def test_a_declined_split_runs_the_original_loop_on_the_real_objects():
    mine, reference = [0], [0]
    expected = tally_into([1, 2, 3, 4, 5], reference)

    result, told = run_recording(tally_into, [1, 2, 3, 4, 5], mine, should_split=False)

    assert result == expected
    assert mine == reference == [0, 2, 4, 6, 8, 10]
    assert told["asked"] == [5]
    assert told["chunks"] == 0, "the backend was used for a split nobody wanted"
    assert told["fallback"] == [], "declining is a choice, not a failed check"
    ((count, seconds),) = told["unsplit"]
    assert count == 5 and seconds > 0


def test_an_accepted_split_is_the_split_it_always_was():
    result, told = run_recording(squares, 9, should_split=True)

    assert result == squares(9)
    assert told["asked"] == [9] and told["chunks"] == 3
    assert told["unsplit"] == [] and told["fallback"] == []


def returns_before_its_loop(xs):
    if not xs:
        return "nothing to do"
    out = []
    for x in xs:
        out.append(x)
    return out


def test_nobody_is_asked_about_a_loop_that_has_nothing_to_run():
    result, told = run_recording(squares, 0, should_split=False)
    assert result == [] and told["asked"] == [] and told["unsplit"] == []

    result, told = run_recording(returns_before_its_loop, [], should_split=False)
    assert result == "nothing to do" and told["asked"] == []


def test_a_split_abandoned_for_aliasing_is_not_asked_about_either():
    """The aliasing check comes first: there is no split left to decline."""

    def collect(xs, out, seen):
        for x in xs:
            out.append(x + len(seen))
        return list(out)

    shared, reference = [1], [1]
    expected = collect([1, 2], reference, reference)

    result, told = run_recording(collect, [1, 2], shared, shared, should_split=False)

    assert result == expected == [1, 2, 4]
    assert told["asked"] == [] and len(told["fallback"]) == 1


# -- what may run in the caller ----------------------------------------------


def test_imports_and_empty_containers_before_a_loop_do_not_cost_a_job():
    def only_imports(xs):
        import os
        from math import sqrt

        out = []
        for x in xs:
            out.append(sqrt(x) + len(os.sep))
        return out

    def unpacked_containers(xs):
        finals, pids = {}, set()
        [first, second] = (0, [])
        for x in xs:
            finals[x] = x
            pids.add(x)
        return finals, pids, first, second

    def loads_first(xs):
        table = load_table()  # noqa: F821 - never run, only analysed
        out = []
        for x in xs:
            out.append(table[x])
        return out

    def imports_then_reads(path):
        import os

        rows = open(os.path.expanduser(path)).read().split()
        out = []
        for row in rows:
            out.append(row)
        return out

    def assigns_into_an_object(xs, holder):
        holder.started = True
        out = []
        for x in xs:
            out.append(x)
        return out

    cheap = {
        f.__name__: parallelize.plan(f).pre_is_cheap
        for f in (
            only_imports,
            unpacked_containers,
            loads_first,
            imports_then_reads,
            assigns_into_an_object,
        )
    }

    assert cheap == {
        "only_imports": True,
        "unpacked_containers": True,
        "loads_first": False,
        "imports_then_reads": False,
        "assigns_into_an_object": False,
    }
    assert split_run(only_imports, [1, 4, 9]) == only_imports([1, 4, 9])
    assert split_run(unpacked_containers, [3, 1]) == unpacked_containers([3, 1])


def test_an_import_that_fails_in_the_caller_is_retried_where_the_work_runs():
    """``pre`` runs in the caller when it only imports -- but the module may
    be installed on the cluster and not here. That must not become an
    ImportError the user would never have seen from a single remote job."""
    import sys
    import types

    def needs_a_remote_library(xs):
        import only_on_the_cluster

        out = []
        for x in xs:
            out.append(only_on_the_cluster.double(x))
        return out

    plan = parallelize.plan(needs_a_remote_library)
    assert plan.pre_is_cheap
    invoked = []

    def on_the_cluster(function, *arguments):
        invoked.append(function.__name__)
        library = types.ModuleType("only_on_the_cluster")
        library.double = lambda x: 2 * x
        sys.modules["only_on_the_cluster"] = library
        try:
            return function(*arguments)
        finally:
            del sys.modules["only_on_the_cluster"]

    def chunks_on_the_cluster(body, env, chunks):
        return [on_the_cluster(body, dict(env), chunk) for chunk in chunks]

    result = parallelize.run(
        plan,
        needs_a_remote_library,
        ([1, 2, 3],),
        {},
        chunks_on_the_cluster,
        2,
        invoke=on_the_cluster,
    )

    assert result == [2, 4, 6]
    assert invoked[0] == "__cx_pre", invoked

    # With nowhere else to run it, the ImportError is the user's to see.
    with pytest.raises(ImportError):
        parallelize.run(plan, needs_a_remote_library, ([1],), {}, in_process, 2)


# -- defects found while writing the documentation ----------------------------


def test_a_loop_variable_reused_by_a_later_loop_does_not_block_the_first():
    """``i`` after the first loop is not the value it left: the second loop
    assigns it before anything reads it."""

    def two_passes(xs, ys):
        firsts = []
        for i in xs:
            firsts.append(i * 2)
        seconds = []
        for i in ys:
            seconds.append(i + 1)
        return firsts, seconds

    plan = parallelize.plan(two_passes)

    assert plan.loops[0].parallelizable, plan.explain()
    assert split_run(two_passes, [1, 2, 3], [7, 8]) == two_passes([1, 2, 3], [7, 8])


def test_a_value_genuinely_used_after_the_loop_still_blocks_it():
    def reads_the_last(xs):
        for x in xs:
            last = x
        print(last)
        for x in xs:
            pass
        return last

    plan = parallelize.plan(reads_the_last)

    assert not plan.loops[0].parallelizable
    assert "last" in plan.loops[0].blockers[0].reason


def test_source_that_belongs_to_another_function_is_not_used():
    """A function compiled from a string keeps a file name and line number
    that ``inspect`` may resolve to unrelated text. ``plan`` must decline --
    not raise (``tokenize.TokenError`` escaped here), and not split one
    function by another's source."""
    namespace = {}
    code = compile(
        "def squares(different, names):\n    return [n for n in names]\n",
        __file__,  # a real file: inspect will happily read *this* module
        "exec",
    )
    exec(code, namespace)

    plan = parallelize.plan(namespace["squares"])

    assert not plan.parallelizable
    assert plan.unavailable and "source" in plan.unavailable


def test_explain_names_a_comprehension_s_variables_as_the_source_does():
    report = parallelize.explain(filtered_comprehension)

    assert "__cx_" not in report
    assert "for x in xs" in report


# -- found by an adversarial review: every one of these once returned a wrong
# -- answer, silently, or crashed -----------------------------------------------


def outcome_of(func, *args, jobs=3, **run_options):
    """``(how, result)``: how the engine dealt with ``func`` and what came back.

    ``how`` is "unavailable" (never analysed), "refused" (a blocker),
    "fallback" (split, then abandoned at run time) or "split".
    """
    plan = parallelize.plan(func)
    if plan.unavailable:
        return "unavailable", plan.unavailable
    if not plan.parallelizable:
        return "refused", plan.explain()
    reasons = []
    result = parallelize.run(
        plan,
        func,
        args,
        {},
        in_process,
        jobs,
        on_fallback=reasons.append,
        **run_options,
    )
    return ("fallback" if reasons else "split"), result


def collects_one_shared_row(n):
    row = []
    out = []
    for i in range(n):
        out.append(row)
    row.append(1)
    return out


def collects_its_items_then_marks_them(nodes):
    by_value = {}
    for node in nodes:
        by_value[node["v"]] = node
    for node in nodes:
        node["seen"] = True
    return by_value


def collects_its_items(xs):
    kept = []
    for x in xs:
        kept.append(x)
    return [a is b for a, b in zip(kept, xs)]


def collects_part_of_a_value(table, n):
    out = []
    for i in range(n):
        out.append(table["rows"][i % 2])
    table["rows"][0].append("changed afterwards")
    return out


def unpacks_with_a_star(pairs):
    out = []
    for first, *others in pairs:
        out.append((first, len(others)))
    return out


@pytest.mark.parametrize(
    "func,make_args",
    [
        (collects_one_shared_row, lambda: (5,)),
        (collects_its_items_then_marks_them, lambda: ([{"v": i} for i in range(5)],)),
        (collects_its_items, lambda: ([[1], [2], [3], [4], [5]],)),
        (collects_part_of_a_value, lambda: ({"rows": [["a"], ["b"]]}, 5)),
        (unpacks_with_a_star, lambda: ([(1, 2, 3), (4,), (5, 6)],)),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_an_object_that_existed_before_the_loop_is_collected_as_itself(func, make_args):
    """A copy would not see what the code after the loop does to the original."""
    expected = func(*make_args())

    how, result = outcome_of(func, *make_args())

    assert how == "split"
    assert result == expected


def keeps_functions_that_read_the_loop_variable(n):
    made = []
    for i in range(n):
        made.append(lambda: i)
    return [f() for f in made]


def reads_the_collector_through_the_items(n):
    out = []
    pairs = list(zip(range(n), [out] * n))
    for i, seen in pairs:
        out.append(len(seen))
    return out


def reads_part_of_the_collector(xs):
    box = {"seen": []}
    seen = box["seen"]
    out = []
    for x in xs:
        out.append(len(seen))
        box["seen"].append(x)
    return out


def reads_the_collector_from_far_inside(n):
    out = []
    data = [out] + [object() for _ in range(250_000)]
    result = []
    for i in range(n):
        result.append(len(data[0]))
        out.append(i)
    return result


def reads_the_collector_through_a_class(n):
    out = []

    class Context:
        seen = out

    context = Context()
    result = []
    for i in range(n):
        result.append(len(context.seen))
        out.append(i)
    return result


def reads_the_collector_through_an_object_array(n):
    import numpy as np

    out = []
    holder = np.empty(1, dtype=object)
    holder[0] = out
    result = []
    for i in range(n):
        result.append(len(holder[0]))
        out.append(i)
    return result


def reads_the_collector_through_a_bound_method(n):
    out = []
    size = out.__len__
    result = []
    for i in range(n):
        result.append(size())
        out.append(i)
    return result


def loops_over_a_generator_fed_by_the_loop():
    todo = [3]

    def pending():
        while todo:
            yield todo.pop()

    done = []
    for x in pending():
        done.append(x)
        todo.extend([x - 1] if x > 0 else [])
    return done


def collects_generators(n):
    out = []
    for i in range(n):
        out.extend(j for j in range(i))
    return out


@pytest.mark.parametrize(
    "func,args",
    [
        (keeps_functions_that_read_the_loop_variable, (5,)),
        (reads_the_collector_through_the_items, (5,)),
        (reads_part_of_the_collector, ([5, 6, 7, 8],)),
        (reads_the_collector_from_far_inside, (5,)),
        (reads_the_collector_through_a_class, (5,)),
        (reads_the_collector_through_an_object_array, (5,)),
        (reads_the_collector_through_a_bound_method, (5,)),
        (loops_over_a_generator_fed_by_the_loop, ()),
        (collects_generators, (5,)),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_what_only_real_values_reveal_ends_in_the_sequential_answer(func, args):
    expected = func(*args)

    how, result = outcome_of(func, *args)

    assert how == "fallback"
    assert result == expected


RESULTS_ARRAY = __import__("numpy").zeros(4)
QUEUE = __import__("collections").deque()


def seeds_only_sometimes(n):
    import random

    out = []
    for i in range(n):
        if i % 2 == 0:
            random.seed(i)
        out.append(random.random())
    return out


def leaves_the_generator_for_later(n):
    import random

    out = []
    for i in range(n):
        random.seed(i)
        out.append(random.random())
    return random.random()


def fills_a_global_array(n):
    for i in range(n):
        RESULTS_ARRAY[i] = i + 1
    return RESULTS_ARRAY.tolist()


def fills_a_global_queue(n):
    for i in range(n):
        QUEUE.append(i)
    return list(QUEUE)


def deletes_a_loop_variable_afterwards(n):
    out = []
    for i in range(n):
        doubled = i * 2
        out.append(doubled)
    del doubled
    return out


def loops_into_an_attribute(box, xs):
    out = []
    for box.last in xs:
        out.append(1)
    return box.last


def defines_a_reader_before_the_loop(xs):
    total = 0

    def report():
        return f"total={total}"

    for x in xs:
        total += x
    return report()


def rebinds_after_the_loop_what_a_lambda_reads(xs):
    scale = 1
    scaled = lambda value: value * scale  # noqa: E731
    out = []
    for x in xs:
        out.append(x)
    scale = 10
    return scaled(out[0])


@pytest.mark.parametrize(
    "func,because",
    [
        (seeds_only_sometimes, "random generator shared by the whole process"),
        (
            leaves_the_generator_for_later,
            "random generator shared by the whole process",
        ),
        (fills_a_global_array, "RESULTS_ARRAY is not created in this function"),
        (fills_a_global_queue, "QUEUE is not created in this function"),
        (
            deletes_a_loop_variable_afterwards,
            "doubled is assigned in the loop and used after",
        ),
        (loops_into_an_attribute, "box.last, which is not a plain variable"),
        (
            defines_a_reader_before_the_loop,
            "a function defined before the loop reads total",
        ),
        (
            rebinds_after_the_loop_what_a_lambda_reads,
            "a function defined before the loop reads scale",
        ),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_more_loops_that_are_refused_with_the_reason(func, because):
    how, explanation = outcome_of(func)

    assert how == "refused"
    assert because in explanation


CALLS = 0


def counts_its_calls_in_a_global(xs):
    global CALLS
    CALLS += 1
    out = []
    for x in xs:
        out.append(x * 2)
    return CALLS


def counts_in_the_enclosing_function(n):
    count = 0

    def bump():
        nonlocal count
        count += 1
        return count

    out = []
    for i in range(n):
        out.append(bump())
    return out, count


def doubled(function):
    import functools

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        return 2 * function(*args, **kwargs)

    return wrapper


@doubled
def summed_then_doubled(xs):
    out = []
    for x in xs:
        out.append(x)
    return sum(out)


class Scaler:
    def __init__(self):
        self.__scale = 3

    def score(self, x):
        return x + 1

    def with_a_private_name(self, xs):
        out = []
        for x in xs:
            out.append(x * self.__scale)
        return out


class ChildScaler(Scaler):
    def with_super(self, xs):
        out = []
        for x in xs:
            out.append(super().score(x))
        return out

    def plainly(self, xs):
        out = []
        for x in xs:
            out.append(self.score(x))
        return out


@pytest.mark.parametrize(
    "func,because",
    [
        (counts_its_calls_in_a_global, "declares CALLS global"),
        (counts_in_the_enclosing_function, "declares count nonlocal"),
        (summed_then_doubled, "wrapped by another decorator"),
        (Scaler.with_a_private_name, "not what the function runs"),
        (ChildScaler.with_super, "not what the function runs"),
        (
            __import__("functools").partial(collects_its_items, [1]),
            "not a Python function",
        ),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_functions_that_are_not_analysed_at_all(func, because):
    plan = parallelize.plan(func)

    assert not plan.parallelizable
    assert because in (plan.unavailable or ""), plan.explain()


def test_an_ordinary_method_is_still_split():
    how, result = outcome_of(ChildScaler.plainly, ChildScaler(), [1, 2, 3, 4])

    assert (how, result) == ("split", [2, 3, 4, 5])


def test_source_edited_after_import_is_not_what_gets_split(tmp_path, monkeypatch):
    """The split is compiled from the file; the function is what was loaded."""
    import importlib
    import linecache

    source = "def f(xs):\n    out = []\n    for x in xs:\n        out.append(x + 1)\n    return out\n"
    module_file = tmp_path / "edited_after_import.py"
    module_file.write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    # A module of this name imported by an earlier session in this process
    # (pytest.main run twice, as mutmut does) is from a directory since
    # deleted: its source cannot be read. Import this one.
    monkeypatch.delitem(sys.modules, "edited_after_import", raising=False)
    module = importlib.import_module("edited_after_import")
    assert parallelize.plan(module.f).parallelizable

    module_file.write_text(source.replace("x + 1", "x - 1"))
    linecache.checkcache(str(module_file))

    plan = parallelize.plan(module.f)
    assert not plan.parallelizable
    assert "not what the function runs" in plan.unavailable
    assert module.f([1, 2]) == [2, 3]


def test_explain_reads_through_cluster_but_through_nothing_else():
    from clustrix import cluster

    assert "SPLIT" in parallelize.explain(cluster(cores=2)(squares))
    assert "wrapped by another decorator" in parallelize.explain(
        cluster(cores=2)(summed_then_doubled)
    )


def writer_into(store):
    def collect(xs):
        for x in xs:
            store.append(x)
        return len(store)

    return collect


class CountsAppends:
    seen = []

    @classmethod
    def append(cls, value):
        cls.seen.append(value)

    @classmethod
    def __len__(cls):
        return len(cls.seen)


def test_a_plan_made_when_a_name_was_code_is_not_used_once_it_is_data():
    """Two closures of one source share a plan; what they close over differs."""
    plan = parallelize.plan(writer_into(CountsAppends))
    assert plan.parallelizable and plan.assumed_code == ("store",)

    store = []
    reasons = []
    count = parallelize.run(
        plan,
        writer_into(store),
        ([1, 2, 3, 4],),
        {},
        in_process,
        2,
        on_fallback=reasons.append,
    )

    assert (count, store) == (4, [1, 2, 3, 4])
    assert "store is not created in this function" in reasons[0]


def builds_paths_from_the_environment(names):
    import os

    base = os.environ["HOME"]
    out = []
    for name in names:
        out.append(os.path.join(base, name))
    return out


def reads_only_its_own_arguments(settings, names):
    prefix = settings["prefix"]
    out = []
    for name in names:
        out.append(prefix + name)
    return out


def test_a_fact_about_the_machine_is_not_looked_up_in_the_caller():
    """``os.environ`` here is not ``os.environ`` on the cluster."""
    assert not parallelize.plan(builds_paths_from_the_environment).pre_is_cheap
    assert parallelize.plan(reads_only_its_own_arguments).pre_is_cheap


def divides_into_the_callers_list(xs, out):
    for x in xs:
        out.append(10 // x)
    return out


def test_an_error_leaves_the_caller_what_a_direct_call_would_have():
    seen_directly = []
    with pytest.raises(ZeroDivisionError):
        divides_into_the_callers_list([1, 2, 5, 0, 5, 1], seen_directly)

    seen = []
    plan = parallelize.plan(divides_into_the_callers_list)
    with pytest.raises(ZeroDivisionError):
        parallelize.run(
            plan,
            divides_into_the_callers_list,
            ([1, 2, 5, 0, 5, 1], seen),
            {},
            in_process,
            3,
        )

    assert seen == seen_directly == [10, 5, 2]


def test_a_backend_that_cannot_copy_a_value_gets_the_loop_run_in_order():
    def cannot_ship(body, env, chunks):
        raise parallelize.CannotShip("settings holds a lock, which cannot be copied")

    plan = parallelize.plan(squares)
    reasons = []
    result = parallelize.run(
        plan, squares, (6,), {}, cannot_ship, 3, on_fallback=reasons.append
    )

    assert result == squares(6)
    assert "cannot be copied" in reasons[0]


def test_a_fallback_found_before_any_chunk_does_not_claim_side_effects_happened():
    _, early = run_with_fallback(reads_part_of_the_collector, [1, 2, 3])
    _, late = run_with_fallback(mutates_what_it_reads, [1, 2, 3, 4], {})

    assert "happened in that attempt" not in early[0]
    assert "happened in that attempt" in late[0]


# -- second adversarial review ---------------------------------------------------


def takes_items_out_of_turn(n):
    it = iter(range(n))
    out = []
    for i in it:
        out.append((i, next(it, None)))
    return out


# Compiled from a string, so its source cannot be read: read, it refuses
# the loop for changing ``state`` before the generator check is reached.
exec('def bump(state):\n    state["k"] += 1\n')


def runs_over_a_generator_that_reads_what_the_loop_changes(n):
    state = {"k": 0}

    def produce():
        for i in range(n):
            yield i + state["k"]

    out = []
    for x in produce():
        bump(state)  # noqa: F821 -- defined by the exec above
        out.append(x)
    return out


def runs_over_a_map(xs):
    out = []
    for x in map(abs, xs):
        out.append(x)
    return out


@pytest.mark.parametrize(
    "func,args,because",
    [
        (takes_items_out_of_turn, (10,), "can reach the iterator it runs over"),
        (
            runs_over_a_generator_that_reads_what_the_loop_changes,
            (10,),
            "runs over a generator, which produces its items as the loop goes",
        ),
        (runs_over_a_map, ([-1, 2, -3, 4],), "runs over a map"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_items_that_are_produced_as_the_loop_goes_are_not_listed_first(
    func, args, because
):
    """Listing them up front would run the producer before the first
    iteration: with different values, in a different order, or for ever."""
    expected = func(*args)
    plan = parallelize.plan(func)
    assert plan.parallelizable, plan.explain()
    reasons = []

    result = parallelize.run(
        plan, func, args, {}, in_process, 3, on_fallback=reasons.append
    )

    assert result == expected
    assert because in reasons[0]


def stops_half_way(n, out):
    def produce():
        for i in range(n):
            if i == 5:
                raise RuntimeError("no sixth item")
            yield i

    for x in produce():
        out.append(x)
    return out


def test_a_producer_that_fails_half_way_leaves_what_came_before_it():
    seen_directly, seen = [], []
    with pytest.raises(RuntimeError):
        stops_half_way(10, seen_directly)

    with pytest.raises(RuntimeError, match="no sixth item"):
        parallelize.run(
            parallelize.plan(stops_half_way),
            stops_half_way,
            (10, seen),
            {},
            in_process,
            3,
        )

    assert seen == seen_directly == [0, 1, 2, 3, 4]


class CountsItsLoops:
    def __init__(self, n):
        self.n, self.loops = n, 0

    def __iter__(self):
        self.loops += 1
        return iter(range(self.n))


def loops_once_over(source):
    out = []
    for i in source:
        out.append(i)
    return out, source.loops


def test_an_iterable_is_asked_for_its_items_once_as_the_loop_would():
    how, result = outcome_of(loops_once_over, CountsItsLoops(5))

    assert result == ([0, 1, 2, 3, 4], 1)
    assert how == "split"


def walks_plain_containers(xs, ys):
    out = []
    for position, (x, y) in enumerate(zip(xs, reversed(ys))):
        out.append((position, x, y))
    return out


def test_iterators_that_only_walk_containers_are_still_divided():
    how, result = outcome_of(walks_plain_containers, [1, 2, 3, 4], "abcd")

    assert how == "split"
    assert result == walks_plain_containers([1, 2, 3, 4], "abcd")


def counts_with_a_handler(n):
    counts = {}
    for i in range(n):
        k = i % 3
        try:
            counts[k] += 1
        except KeyError:
            counts[k] = 1
    return counts


def removes_what_may_be_absent(n):
    seen = {0, 1, 2}
    missing = []
    for i in range(n):
        try:
            seen.remove(i)
        except KeyError:
            missing.append(i)
    return seen, missing


def removes_under_suppress(n):
    import contextlib

    seen = {0, 1, 2}
    for i in range(n):
        with contextlib.suppress(KeyError):
            seen.remove(i)
    return seen


def assigns_a_frozen_attribute(n):
    import dataclasses

    @dataclasses.dataclass(frozen=True)
    class Frozen:
        x: int = 0

    frozen = Frozen()
    refused = []
    for i in range(n):
        try:
            frozen.x = i
        except Exception:
            refused.append(i)
    return refused


@pytest.mark.parametrize(
    "func",
    [
        counts_with_a_handler,
        removes_what_may_be_absent,
        removes_under_suppress,
        assigns_a_frozen_attribute,
    ],
    ids=lambda value: value.__name__,
)
def test_a_write_whose_failure_the_loop_handles_is_not_postponed(func):
    """Postponed, it would raise after the loop, outside the handler."""
    how, explanation = outcome_of(func, 6)

    assert how == "refused"
    assert "inside try or with by something that can raise" in explanation


def reads_and_collects_inside_with(paths):
    out = []
    for path in paths:
        with open(path) as handle:
            out.append(handle.read())
    return out


def test_collecting_inside_with_is_still_divided(tmp_path):
    paths = []
    for number in range(4):
        path = tmp_path / f"{number}.txt"
        path.write_text(f"file {number}")
        paths.append(str(path))

    how, result = outcome_of(reads_and_collects_inside_with, paths)

    assert how == "split"
    assert result == [f"file {number}" for number in range(4)]


def writes_a_file_per_item(directory, names):
    import os

    written = []
    for name in names:
        path = os.path.join(directory, name + ".txt")
        with open(path, "w") as fh:
            fh.write(name.upper())
        written.append(path)
    return written


def extends_a_buffer_it_rebinds_under_try(rows):
    out = []
    for row in rows:
        buffer = []
        try:
            buffer.extend(row)
        except TypeError:
            buffer.append("not iterable")
        out.append(buffer)
    return out


def test_a_name_the_iteration_binds_may_be_changed_inside_with(tmp_path):
    """``fh`` is bound by the iteration's own ``with``: it is private to the
    iteration and its writes happen at once. It used to be refused as "fh is
    changed inside try or with by something that can raise"."""
    names = ["a", "b", "c", "d"]
    how, result = outcome_of(writes_a_file_per_item, str(tmp_path), names)

    assert how == "split", result
    assert result == [str(tmp_path / f"{name}.txt") for name in names]
    assert [(tmp_path / f"{n}.txt").read_text() for n in names] == list("ABCD")


def test_a_name_rebound_in_each_iteration_may_be_changed_inside_try():
    rows = [[1], 2, [3, 4], None]
    expected = extends_a_buffer_it_rebinds_under_try(rows)

    how, result = outcome_of(extends_a_buffer_it_rebinds_under_try, rows)

    assert (how, result) == ("split", expected)


MISSING = object()
SETTINGS = {"calls": 0}


def marks_gaps_with_a_module_level_object(n):
    out = []
    for i in range(n):
        out.append(MISSING if i % 2 else i)
    return [value is MISSING for value in out]


def test_a_module_level_object_is_collected_as_itself():
    expected = marks_gaps_with_a_module_level_object(6)

    how, result = outcome_of(marks_gaps_with_a_module_level_object, 6)

    assert how == "split"
    assert result == expected == [False, True, False, True, False, True]


def changes_module_level_data_through_a_helper(n):
    out = []
    for i in range(n):
        bump_settings()  # noqa: F821 -- defined by the exec below
        out.append(SETTINGS["calls"])
    return out


# Changes a module global. Compiled from a string, so its source cannot be
# read: with source the change is refused before anything runs (below), and
# the test that uses this one is about the run-time check behind that.
exec("def bump_settings():\n    SETTINGS['calls'] += 1\n")


def bump_settings_in_sight():
    SETTINGS["calls"] += 1


def changes_module_level_data_in_sight(n):
    out = []
    for i in range(n):
        bump_settings_in_sight()
        out.append(SETTINGS["calls"])
    return out


def test_a_helper_whose_source_changes_a_module_global_is_refused():
    explanation = parallelize.explain(changes_module_level_data_in_sight)
    print(explanation)
    assert not parallelize.plan(changes_module_level_data_in_sight).parallelizable
    assert "bump_settings_in_sight() changes the module global SETTINGS" in (
        explanation
    )


def reads_module_level_data(n):
    out = []
    for i in range(n):
        out.append(SETTINGS["calls"] + i)
    return out


def test_module_level_data_the_body_names_is_watched_for_changes():
    """What the body names, and the globals of the helpers it calls."""
    SETTINGS["calls"] = 0
    how, result = outcome_of(reads_module_level_data, 4)
    assert (how, result) == ("split", [0, 1, 2, 3])

    plan = parallelize.plan(changes_module_level_data_through_a_helper)
    assert plan.parallelizable, plan.explain()
    reasons = []
    parallelize.run(
        plan,
        changes_module_level_data_through_a_helper,
        (4,),
        {},
        in_process,
        2,
        on_fallback=reasons.append,
    )
    assert "the loop changed SETTINGS" in reasons[0]


def counts_on_itself(n):
    out = []
    for i in range(n):
        counts_on_itself.count = getattr(counts_on_itself, "count", 0) + 1
        out.append(counts_on_itself.count)
    return out


def test_assigning_to_an_attribute_of_a_function_is_refused():
    how, explanation = outcome_of(counts_on_itself, 4)

    assert how == "refused"
    assert "counts_on_itself is not created in this function" in explanation


def removes_then_fails_later(n):
    remaining = [1, 2, 3]
    for i in range(n):
        remaining.remove(i + 1)
        if i == 8:
            raise KeyError("eight")
    return remaining


def test_the_error_a_postponed_write_would_have_raised_first_is_the_one_raised():
    """``remaining.remove(4)`` fails at the fourth iteration; the ninth
    raising something else in a worker must not get there first."""
    with pytest.raises(ValueError):
        removes_then_fails_later(12)

    plan = parallelize.plan(removes_then_fails_later)
    assert plan.parallelizable and plan.postpones_what_may_raise

    with pytest.raises(ValueError):
        parallelize.run(plan, removes_then_fails_later, (12,), {}, in_process, 3)


def _over(make):
    def loops_over(a, b):
        out = []
        for item in make(a, b):
            out.append(item)
        return out

    return loops_over


_WALKERS = {
    "zip": lambda a, b: zip(a, b),
    "enumerate": lambda a, b: enumerate(a),
    "reversed": lambda a, b: reversed(a),
    "itertools.chain": lambda a, b: itertools.chain(a, b),
    "itertools.islice": lambda a, b: itertools.islice(a, 1, None),
    "itertools.product": lambda a, b: itertools.product(a, b),
    "itertools.permutations": lambda a, b: itertools.permutations(a, 2),
    "itertools.combinations": lambda a, b: itertools.combinations(a, 2),
    "itertools.zip_longest": lambda a, b: itertools.zip_longest(a, b + [9]),
}


@pytest.mark.parametrize("walker", sorted(_WALKERS))
def test_every_iterator_that_only_walks_containers_is_divided(walker):
    """On Python 3.12 the itertools classes are heap types, so the class is
    among an iterator's referents; it has ``__next__`` and was taken for an
    unknown iterator ("it runs over a type"), so none of these was divided
    there although the docs say they are."""
    func = _over(_WALKERS[walker])
    a, b = [1, 2, 3, 4], [5, 6, 7, 8]
    expected = func(a, b)

    how, result = outcome_of(func, a, b)

    assert (how, result) == ("split", expected), result


def test_an_itertools_walker_over_a_generator_still_runs_in_order():
    def produce(a):
        yield from a

    func = _over(lambda a, b: itertools.chain(produce(a), b))
    how, result = outcome_of(func, [1, 2], [3])

    assert how == "fallback"
    assert result == [1, 2, 3]


_COMMON_METHODS = (
    "match search findall sub fullmatch merge join query drop filter take "
    "evaluate forward transform fit_transform embed encode_batch similarity "
    "compute run invoke lookup read_text exists is_file resolve with_suffix "
    "relative_to strftime isoformat total_seconds tolist dropna fillna rename "
    "pivot_table value_counts unique nunique to_dict astype sum"
).split()


@pytest.mark.parametrize("method", _COMMON_METHODS)
def test_a_method_whose_result_the_body_uses_does_not_refuse_the_loop(method, tmp_path):
    """A second review counted the loops the reading-method allowlist of
    6470b22 refused: regex, pandas, numpy, Path, datetime, model calls. A
    method whose result is used may only read its object; if it does change
    it, the run-time comparison of state around each piece sees it."""
    import importlib.util

    path = tmp_path / f"calls_{method}.py"
    path.write_text(
        "def f(obj, xs):\n"
        "    out = []\n"
        "    for x in xs:\n"
        f"        out.append(obj.{method}(x))\n"
        "    return out\n"
    )
    spec = importlib.util.spec_from_file_location(f"calls_{method}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    plan = parallelize.plan(module.f)

    assert plan.parallelizable, plan.explain()


def fails_for_the_third(values):
    out = []
    for value in values:
        if value(0) == 2:
            raise ValueError("diverged")
        out.append(value(0))
    return out


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_an_item_stdlib_pickle_cannot_digest_is_still_identified():
    """Two pieces of four: by position alone the third item of either may be
    the one that raised; only its digest says it was the first piece's, the
    one whose error is the direct call's. A lambda pickles with cloudpickle,
    as it was sent, not with pickle. (This raised in the second piece, whose
    error now runs the loop in order.)"""
    values = [(lambda i: lambda _: i)(i) for i in range(8)]

    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(fails_for_the_third, values, jobs=2, backend=in_worker_processes)

    notes = "\n".join(raised.value.__notes__)
    print(notes)
    assert "Raised in iteration 3 of 8 (a function)" in notes
    assert raised.value._clustrix_failed_item is values[2]


def fails_for_the_big_set(values):
    out = []
    for value in values:
        if len(value) == 60:
            raise ValueError("diverged")
        out.append(len(value))
    return out


def test_an_item_that_cannot_be_matched_runs_the_loop_in_order():
    """A set of strings pickles in its own process's order, so its digest
    from a worker matches nothing here. Two pieces agree by position, and
    the error may be the second's, which is no evidence of the direct
    call's: the loop runs in order and raises as a direct call does, with no
    note and no item kept. (This asserted a note naming "iteration 3 or 7".)"""
    values = [{f"s{j}-{i}" for j in range(40)} for i in range(8)]
    values[6] = {f"s{j}" for j in range(60)}

    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(fails_for_the_big_set, values, jobs=2, backend=in_worker_processes)

    assert getattr(raised.value, "__notes__", []) == []
    assert not hasattr(raised.value, "_clustrix_failed_item")


def fails_for_the_third_tensor(values):
    out = []
    for value in values:
        if int(value[0]) == 2:
            raise ValueError("diverged")
        out.append(float(value.sum()))
    return out


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_a_tensor_item_is_identified_by_its_contents_not_its_address():
    """torch pickles a tensor's storage through torch.save, whose bytes name
    the storage by where it lives: the worker's copy of the item never
    digested like the caller's, so the item that raised went unnamed. The
    same bytes made a module-level ``torch.Generator`` look as though its
    pickle lost its state whenever the heap moved under it (1 run in 12 of
    ``pytest -n 8``)."""
    torch = pytest.importorskip("torch")
    values = [torch.full((3,), float(i)) for i in range(8)]

    # The third item, in the first piece: only the digest tells it from the
    # second piece's third, and only the first piece's error has a note.
    with pytest.raises(ValueError, match="diverged") as raised:
        split_run(
            fails_for_the_third_tensor, values, jobs=2, backend=in_worker_processes
        )

    notes = "\n".join(raised.value.__notes__)
    print(notes)
    assert "Raised in iteration 3 of 8 (a Tensor of 3 items)" in notes
    assert raised.value._clustrix_failed_item is values[2]


def adds_one_in_place(a):
    import numpy as np

    np.add(a, 1, out=a)
    return float(a.sum())


def scales_with(base, xs):
    out = []
    for x in xs:
        out.append(adds_one_in_place(base) + x)
    return out


def test_an_array_written_through_out_is_named_as_changed():
    """``np.add(a, 1, out=a)`` was read as a change to the module ``np``."""
    explanation = parallelize.explain(scales_with)
    print(explanation)
    assert "base is passed to adds_one_in_place, which changes it (a, line" in (
        explanation
    )
    assert "module global np" not in explanation


def _squares(n):
    out = []
    for i in range(n):
        out.append(i * i)
    return out


def test_an_error_no_piece_marked_is_raised_as_it_is():
    """An error with no piece's mark was not raised by the loop's code in an
    iteration: the backend made it. It is raised as it is, with no note and
    no run in order. (This asserted the run in order, which for a failed
    verification or a host-key error meant a second job on the same host;
    before that, a note "Raised in an iteration" on it.)"""

    def failing(body, env, chunks):
        raise KeyError("b")

    plan = parallelize.plan(_squares)
    with pytest.raises(KeyError, match="b") as raised:
        parallelize.run(plan, _squares, (6,), {}, failing, 3)
    assert not getattr(raised.value, "__notes__", [])


def test_an_environment_build_failure_is_raised_as_is_and_not_retried_in_order():
    """A build that outlasted venv_setup_timeout came back with "Raised in an
    iteration of the loop ... pass parallel=False" attached, which read as
    its cause; and away from here the loop would then have been run again in
    order, through a second build. The backend's infrastructure errors are
    marked ``NotFromAnIteration`` and pass straight through."""
    from clustrix.utils import EnvironmentBuildTimeout

    ran_in_order = []

    def invoke(function, *arguments):
        ran_in_order.append(function)
        return function(*arguments)

    def build_times_out(body, env, chunks):
        raise EnvironmentBuildTimeout("took longer than venv_setup_timeout")

    plan = parallelize.plan(_squares)
    with pytest.raises(TimeoutError) as raised:
        parallelize.run(plan, _squares, (6,), {}, build_times_out, 3, invoke=invoke)
    print(getattr(raised.value, "__notes__", None), ran_in_order)
    assert not getattr(raised.value, "__notes__", None)
    assert not [f for f in ran_in_order if "rest" in getattr(f, "__name__", "")]


def lengths(rows):
    out = []
    for row in rows:
        out.append(len(row))
    return out


def test_a_piece_whose_items_are_too_many_objects_to_compare_is_not_sent():
    """A piece digests its items before and after its iterations, and past
    100000 objects the digest used to read "..." for the rest: a change
    there was the same before and after. Now the caller refuses such a
    piece before sending any, and says so."""
    rows = [[i] for i in range(200_002)]
    sent = []

    def backend(body, env, chunks):
        sent.append(len(chunks))
        return in_process(body, env, chunks)

    reasons = []
    plan = parallelize.plan(lengths)
    result = parallelize.run(
        plan, lengths, (rows,), {}, backend, 2, on_fallback=reasons.append
    )
    print(reasons)

    assert result == [1] * len(rows)
    assert not sent, "refused before any piece was sent"
    assert reasons == [
        "lengths: not split -- the items of a piece hold more than 100000 "
        "objects to compare, so a change to them could not be seen"
    ]


def test_items_under_the_limit_are_still_divided():
    rows = [[i] for i in range(1000)]

    how, result = outcome_of(lengths, rows, jobs=2)

    assert (how, result) == ("split", [1] * 1000)


def counts_in_the_model(xs):
    out = []
    for x in xs:
        out.append(_reachable_state_model_counts(x))
    return out


def _reachable_state_model_counts(x):
    import _reachable_state_model as state

    state.counter += 1
    return state.counter


def test_a_piece_left_state_by_an_earlier_one_in_its_process_is_caught_by_each_piece():
    """The caller's-state comparison (C) is reported only when no piece
    changed anything, because pieces run one after another in one process
    leave each later piece a state unlike the caller's. That deferral hides
    nothing: every piece that changes the state sees it in its own digest,
    before and after its items, and says so. Here all pieces share the
    module ``_reachable_state_model`` in one spawned worker process, as a
    local worker that is handed more than one piece does; the caller's own
    module is not touched, so the loop runs again from its state."""
    import _reachable_state_model as state

    state.reset()
    expected = counts_in_the_model(list(range(8)))
    state.reset()
    per_piece = []

    def backend(body, env, chunks):
        payloads = [cloudpickle.dumps((body, env, chunk)) for chunk in chunks]
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=1, mp_context=context) as pool:
            outcomes = list(pool.map(_run_pickled, payloads))
        assert all(how == "returned" for how, _, _ in outcomes), outcomes
        results = [value for _, value, _ in outcomes]
        per_piece.extend((list(changed), extra) for _, changed, _, _, extra in results)
        return results

    reasons = []
    plan = parallelize.plan(counts_in_the_model)
    try:
        result = parallelize.run(
            plan,
            counts_in_the_model,
            (list(range(8)),),
            {},
            backend,
            4,
            on_fallback=reasons.append,
        )
    finally:
        state.reset()
    print(reasons, per_piece)

    assert result == expected == list(range(1, 9))
    assert len(per_piece) == 4
    assert all(changed for changed, _ in per_piece), "every piece saw its own change"
    assert any(extra for _, extra in per_piece[1:]), "later pieces unlike the caller"
    assert len(reasons) == 1 and "the loop changed" in reasons[0]
    assert "_reachable_state_model" in reasons[0]


# -- a postponed call that changes what it is handed -------------------------
#
# A split logs a collector's discarded-result method call and makes it after
# the loop. Found by the tutorial-loop corpus (scripts/loop_corpus.py):
# ``rng.shuffle(deck)`` was postponed, so every iteration read its deck
# unshuffled and the divided run returned the decks in their first order.


def shuffles_a_copy_of_each_deck(decks):
    import random

    rng = random.Random(7)
    hands = []
    for deck in decks:
        deck = list(deck)
        rng.shuffle(deck)
        hands.append(deck[:3])
    return hands


def shuffles_one_deck_again_and_again(n_hands):
    import numpy as np

    rng = np.random.default_rng(5)
    deck = np.arange(52)
    hands = []
    for _ in range(n_hands):
        rng.shuffle(deck)
        hands.append(deck[:5].tolist())
    return hands


def test_a_call_that_may_change_a_value_the_iteration_reads_is_not_postponed():
    decks = [list(range(i, i + 10)) for i in range(10)]
    expected = shuffles_a_copy_of_each_deck(decks)

    how, result = outcome_of(shuffles_a_copy_of_each_deck, decks)
    print(how, result)

    assert (how, result) == ("fallback", expected)


def test_a_call_that_may_change_a_value_later_iterations_read_is_not_postponed():
    pytest.importorskip("numpy")
    expected = shuffles_one_deck_again_and_again(10)

    how, result = outcome_of(shuffles_one_deck_again_and_again, 10)
    print(how, result)

    assert (how, result) == ("fallback", expected)
    assert expected != [list(range(5))] * 10


def test_the_reason_names_the_collector_whose_call_is_not_postponed():
    """A generator is not on the list of collectors, whatever it is handed."""
    reasons = []
    decks = [list(range(i, i + 10)) for i in range(10)]
    plan = parallelize.plan(shuffles_a_copy_of_each_deck)
    parallelize.run(
        plan,
        shuffles_a_copy_of_each_deck,
        (decks,),
        {},
        in_process,
        3,
        on_fallback=reasons.append,
    )

    assert len(reasons) == 1
    assert "collects into rng, which is a random.Random" in reasons[0]


def shuffles_a_number_it_reads_again(seeds):
    import random

    rng = random.Random(3)
    out = []
    for seed in seeds:
        rng.seed(seed)
        out.append(seed * 2)
    return out


def test_a_generator_seeded_in_the_loop_runs_it_in_order():
    """Its state is not a container's: only exact collectors are written to
    after the loop (invariant P, clustrix/AGENTS.md)."""
    expected = shuffles_a_number_it_reads_again(list(range(9)))

    how, result = outcome_of(shuffles_a_number_it_reads_again, list(range(9)))

    assert (how, result) == ("fallback", expected)


def hands_a_number_it_reads_again(seeds):
    book = {"seeds": []}
    out = []
    for seed in seeds:
        book["seeds"].append(seed)
        out.append(seed * 2)
    return book, out


def test_a_postponed_call_handed_only_numbers_is_still_split():
    """What a listed collector's method is handed is read again, but an int
    cannot change: the loop is still split, and the call made after it."""
    expected = hands_a_number_it_reads_again(list(range(9)))

    how, result = outcome_of(hands_a_number_it_reads_again, list(range(9)))

    assert (how, result) == ("split", expected)


def appends_each_row_and_reads_it(rows):
    out = []
    sizes = []
    for r in rows:
        row = list(r)
        out.append(row)
        sizes.append(len(row))
    return out, sizes


def test_a_built_in_container_method_given_a_value_read_again_is_postponed():
    """``out.append(row)`` on a list leaves ``row`` as it was, so the read
    after it sees what it would have seen: still split."""
    rows = [range(k) for k in range(9)]
    expected = appends_each_row_and_reads_it(rows)

    how, result = outcome_of(appends_each_row_and_reads_it, rows)

    assert (how, result) == ("split", expected)


class _TakesItsArgument:
    """A collector whose ``append`` empties what it is given."""

    def __init__(self):
        self.kept = []

    def append(self, row):
        self.kept.append(list(row))
        row.clear()


def appends_to_a_collector_that_changes_its_argument(rows, out):
    sizes = []
    for r in rows:
        row = list(r)
        out.append(row)
        sizes.append(len(row))
    return sizes


def test_a_container_method_name_on_another_type_is_checked_before_dividing():
    rows = [range(k) for k in range(9)]
    direct = _TakesItsArgument()
    expected = appends_to_a_collector_that_changes_its_argument(rows, direct)
    assert expected == [0] * 9

    how, result = outcome_of(
        appends_to_a_collector_that_changes_its_argument, rows, _TakesItsArgument()
    )
    print(how, result)

    assert (how, result) == ("fallback", expected)


# -- a setting changed before the loop ---------------------------------------
#
# The code before the loop runs once, in the caller; the pieces run in other
# processes, which do not have what it set. Found by the corpus:
# ``pd.set_option("display.precision", 2)`` before the loop, and the workers
# formatted every Series with the default precision.


def prints_at_a_precision_it_sets(rows):
    import numpy as np

    np.set_printoptions(precision=2)
    shown = []
    for row in rows:
        shown.append(np.array2string(np.divide(row, 3.0)))
    return shown


def seeds_before_a_loop_that_draws_nothing(n):
    import numpy as np

    np.random.seed(0)
    data = np.random.rand(n)
    out = []
    for value in data:
        out.append(float(value) * 2)
    return out


def test_a_setting_made_before_the_loop_keeps_it_in_order():
    np = pytest.importorskip("numpy")
    saved = np.get_printoptions()
    reasons = []
    rows = [[k, k + 1] for k in range(8)]
    try:
        plan = parallelize.plan(prints_at_a_precision_it_sets)
        result = parallelize.run(
            plan,
            prints_at_a_precision_it_sets,
            (rows,),
            {},
            in_process,
            4,
            on_fallback=reasons.append,
        )
        explained = parallelize.explain(prints_at_a_precision_it_sets)
    finally:
        np.set_printoptions(**saved)
    print(reasons, explained)

    assert result[1] == "[0.33 0.67]"
    assert len(reasons) == 1 and "numpy.set_printoptions()" in reasons[0]
    assert "before the loop" in reasons[0]
    assert "numpy.set_printoptions()" in explained


def test_seeding_a_generator_before_the_loop_does_not_keep_it_in_order():
    pytest.importorskip("numpy")
    expected = seeds_before_a_loop_that_draws_nothing(8)

    how, result = outcome_of(seeds_before_a_loop_that_draws_nothing, 8)

    assert (how, result) == ("split", expected)


# -- a file opened for appending ---------------------------------------------
#
# Divided, every piece appends to the file at once, in the order the pieces
# ran. Found by the corpus: ``row.to_csv(LOG, mode="a")`` per run, and the
# divided run's CSV had its rows in another order.


def appends_a_line_per_item(path, items):
    sizes = []
    for item in items:
        with open(path, "a") as handle:
            handle.write(f"{item}\n")
        sizes.append(len(str(item)))
    return sizes


def appends_through_a_mode_keyword(path, items):
    for item in items:
        with open(path, mode="a+") as handle:
            handle.write(f"{item}\n")


def appends_through_a_path(path, items):
    for item in items:
        with path.open("a") as handle:
            handle.write(f"{item}\n")


def writes_a_file_of_its_own_per_item(directory, items):
    for item in items:
        with open(f"{directory}/{item}.txt", "w") as handle:
            handle.write(str(item))


@pytest.mark.parametrize(
    "func, line",
    [
        (appends_a_line_per_item, "open(...) opens a file for appending"),
        (appends_through_a_mode_keyword, "open(...) opens a file for appending"),
        (appends_through_a_path, "path.open(...) opens a file for appending"),
    ],
)
def test_a_loop_that_appends_to_a_file_runs_in_order(tmp_path, func, line):
    how, result = outcome_of(func, tmp_path / "log.txt", list(range(8)))
    print(how, result)

    assert how == "refused"
    assert line in result
    assert (tmp_path / "log.txt").exists() is False


def test_a_loop_that_writes_its_own_file_per_item_is_still_split(tmp_path):
    how, result = outcome_of(writes_a_file_of_its_own_per_item, tmp_path, range(8))

    assert how == "split", result
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{k}.txt" for k in range(8)]


def logs_each_item_with_its_own_logger(items):
    import logging

    logger = logging.getLogger("clustrix_test_logs_each_item")
    doubled = []
    for item in items:
        logger.info("item %s", item)
        doubled.append(item * 2)
    return doubled


def test_a_logger_handed_a_value_read_again_is_still_postponed():
    """A logger's ``info`` leaves its arguments as they were: the call is
    made after the loop, in order, and the loop is still split."""
    expected = logs_each_item_with_its_own_logger(list(range(9)))

    how, result = outcome_of(logs_each_item_with_its_own_logger, list(range(9)))

    assert (how, result) == ("split", expected)


def groups_rows_and_counts_them(words):
    import collections

    groups = collections.defaultdict(list)
    sizes = []
    for word in words:
        row = [word]
        groups[word[0]].append(row)
        sizes.append(len(row))
    return groups, sizes


def test_a_method_of_a_collectors_item_handed_a_list_read_again_runs_in_order():
    """``groups[k]`` could be anything, and its ``append`` anything: its
    type is not known before the loop runs, and ``row`` is a list, which a
    method could change. The loop runs in order, though here ``groups[k]``
    is a list (a false refusal, kept until the item's type is checked)."""
    words = ["ab", "ac", "bd"] * 3
    expected = groups_rows_and_counts_them(words)

    how, result = outcome_of(groups_rows_and_counts_them, words)
    print(how, result)

    assert (how, result) == ("fallback", expected)


# -- library iterables listed before dividing ---------------------------------
#
# ``listable`` in library_calls.json: a pandas groupby, Index or Series, a
# DataFrame's iterrows()/items(), scikit-learn's splitters. Found by the
# corpus: 22 loops over them ran in order as "produces its items as the
# loop goes".


def sums_each_group(n):
    import pandas as pd

    df = pd.DataFrame(
        {"k": [i % 4 for i in range(n)], "v": [i * 1.0 for i in range(n)]}
    )
    sums = []
    for key, group in df.groupby("k"):
        sums.append((key, float(group["v"].sum())))
    return sums


def sums_each_group_reading_the_frame(n):
    import pandas as pd

    df = pd.DataFrame(
        {"k": [i % 4 for i in range(n)], "v": [i * 1.0 for i in range(n)]}
    )
    sums = []
    for key, group in df.groupby("k"):
        sums.append((key, float(group["v"].sum()), len(df)))
    return sums


def scores_each_fold(X, splitter):
    out = []
    for train, test in splitter.split(X):
        out.append((test.tolist(), float(X[train].sum())))
    return out


def test_a_groupby_is_listed_and_the_loop_split():
    pytest.importorskip("pandas")
    expected = sums_each_group(16)

    how, result = outcome_of(sums_each_group, 16)

    assert (how, result) == ("split", expected)


def test_a_groupby_whose_frame_the_body_reaches_runs_in_order():
    pytest.importorskip("pandas")
    expected = sums_each_group_reading_the_frame(16)
    reasons = []
    plan = parallelize.plan(sums_each_group_reading_the_frame)
    result = parallelize.run(
        plan,
        sums_each_group_reading_the_frame,
        (16,),
        {},
        in_process,
        3,
        on_fallback=reasons.append,
    )
    print(reasons)

    assert result == expected
    assert len(reasons) == 1 and "the loop body can reach what" in reasons[0]


@pytest.mark.parametrize(
    "make, listed",
    [
        (lambda m: m.KFold(4), True),
        (lambda m: m.KFold(4, shuffle=True, random_state=2), True),
        (lambda m: m.KFold(4, shuffle=True), False),
        (
            lambda m: m.ShuffleSplit(
                4, random_state=__import__("numpy").random.RandomState(0)
            ),
            False,
        ),
        (lambda m: m.TimeSeriesSplit(3), True),
    ],
)
def test_a_splitter_is_listed_only_when_it_draws_from_a_fixed_seed(make, listed):
    np = pytest.importorskip("numpy")
    selection = pytest.importorskip("sklearn.model_selection")
    X = np.arange(32.0).reshape(16, 2)
    expected = scores_each_fold(X, make(selection))
    reasons = []
    plan = parallelize.plan(scores_each_fold)
    result = parallelize.run(
        plan,
        scores_each_fold,
        (X, make(selection)),
        {},
        in_process,
        3,
        on_fallback=reasons.append,
    )
    print(reasons)

    if listed:
        assert (result, reasons) == (expected, [])
    else:
        assert len(reasons) == 1 and "which is not an int" in reasons[0]


def test_a_splitter_subclass_from_elsewhere_is_not_listed():
    np = pytest.importorskip("numpy")
    selection = pytest.importorskip("sklearn.model_selection")

    class Folds(selection.KFold):
        def _iter_test_indices(self, X, y=None, groups=None):
            yield from super()._iter_test_indices(X, y, groups)

    X = np.arange(32.0).reshape(16, 2)
    reasons = []
    plan = parallelize.plan(scores_each_fold)
    parallelize.run(
        plan,
        scores_each_fold,
        (X, Folds(4)),
        {},
        in_process,
        3,
        on_fallback=reasons.append,
    )
    print(reasons)

    assert len(reasons) == 1 and "produces its items as the loop goes" in reasons[0]
    assert "is a test_parallelize" in reasons[0]


def derivative_of_each(n):
    import sympy

    x = sympy.Symbol("x")
    out = []
    for k in range(n):
        expression = x**k + k * x
        out.append(str(sympy.diff(expression, x)))
    return out


def test_a_loop_over_sympy_expressions_is_split():
    pytest.importorskip("sympy")
    expected = derivative_of_each(8)

    how, result = outcome_of(derivative_of_each, 8)

    assert (how, result) == ("split", expected)


# -- found by scripts/mutate_loop_helpers.py ----------------------------------
#
# Each test below failed on a mutant of the generated helpers that every
# other test passed: the check it names was not exercised.


def fallback_reasons(func, *args):
    reasons = []
    result = parallelize.run(
        parallelize.plan(func),
        func,
        args,
        {},
        in_process,
        3,
        on_fallback=reasons.append,
    )
    print(reasons)
    return result, reasons


def collects_closures(n):
    fns = []
    for i in range(n):
        fns.append(lambda: i)
    return [g() for g in fns]


def test_closures_made_in_the_loop_body_are_not_sent_back_as_copies():
    """Every closure shares the loop's one ``i``: all return the last."""
    expected = collects_closures(6)

    how, result = outcome_of(collects_closures, 6)

    assert expected == [5] * 6
    assert result == expected and how != "split"


def keeps_rows_of(data):
    rows = []
    for i in range(len(data)):
        rows.append(data[i])
    data[:] = 0
    return [r.tolist() for r in rows]


def test_views_of_a_handed_array_still_see_it_after_the_loop():
    np = pytest.importorskip("numpy")
    expected = keeps_rows_of(np.arange(12).reshape(4, 3))

    result, reasons = fallback_reasons(keeps_rows_of, np.arange(12).reshape(4, 3))

    assert expected == [[0, 0, 0]] * 4
    assert result == expected
    assert reasons and "a view of an array the loop was handed" in reasons[0]


def keeps_two_views(n):
    import numpy as np

    out = []
    for i in range(n):
        a = np.arange(4) * (i + 1)
        out.append(a[:2])
        out.append(a[1:3])
    out[0][1] = 99
    return [v.tolist() for v in out]


def test_two_collected_views_of_one_array_still_share_it():
    pytest.importorskip("numpy")
    expected = keeps_two_views(4)

    result, reasons = fallback_reasons(keeps_two_views, 4)

    assert expected[1][0] == 99
    assert result == expected
    assert reasons and "share memory" in reasons[0]


def keeps_a_view_of_its_own(n):
    import numpy as np

    out = []
    for i in range(n):
        a = np.arange(4) * i
        out.append(a[:2])
    return [v.tolist() for v in out]


def test_a_view_of_an_array_made_in_the_iteration_is_divided():
    pytest.importorskip("numpy")
    expected = keeps_a_view_of_its_own(6)

    how, result = outcome_of(keeps_a_view_of_its_own, 6)

    assert (how, result) == ("split", expected)


def appends_its_rows(rows):
    out = []
    for row in rows:
        out.append(row)
    return out


def test_handed_arrays_come_back_as_themselves():
    """Each row is a view of one array; the log names it by its place in
    the items, so the result holds the caller's rows, not copies."""
    np = pytest.importorskip("numpy")
    rows = list(np.arange(12).reshape(4, 3))

    how, result = outcome_of(appends_its_rows, rows)

    assert how == "split"
    assert all(a is b for a, b in zip(result, rows))


def zips_a_generator(n):
    out = []
    for a, b in zip((k * 2 for k in range(n)), range(n)):
        out.append(a + b)
    return out


def chains_a_generator_of_rows(n):
    out = []
    for x in itertools.chain.from_iterable([k, k] for k in range(n)):
        out.append(x * 2)
    return out


def test_a_generator_inside_a_zip_or_a_chain_is_named_and_refused():
    for func in (zips_a_generator, chains_a_generator_of_rows):
        expected = func(6)
        result, reasons = fallback_reasons(func, 6)
        assert result == expected
        assert len(reasons) == 1 and "it runs over a generator" in reasons[0]


def sums_a_series(s):
    out = []
    for v in s:
        out.append(float(v) * 2)
    return out


def sums_a_series_reading_it(s):
    out = []
    for v in s:
        out.append(float(v) + float(s.iloc[0]))
    return out


def test_a_series_is_listed_unless_the_body_reaches_it_or_it_is_a_subclass():
    pd = pytest.importorskip("pandas")

    class Own(pd.Series):
        pass

    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    result, reasons = fallback_reasons(sums_a_series, pd.Series(values))
    assert (result, reasons) == (sums_a_series(pd.Series(values)), [])

    result, reasons = fallback_reasons(sums_a_series_reading_it, pd.Series(values))
    assert result == sums_a_series_reading_it(pd.Series(values))
    assert len(reasons) == 1 and "the loop body can reach what" in reasons[0]

    result, reasons = fallback_reasons(sums_a_series, Own(values))
    assert result == sums_a_series(Own(values))
    assert len(reasons) == 1 and "(it is a " in reasons[0]


def sums_reading_the_first(values):
    out = []
    for v in values:
        out.append(str(v) + str(values[0]))
    return out


def test_a_pandas_extension_array_the_body_reaches_runs_in_order():
    pd = pytest.importorskip("pandas")
    values = pd.array(["a", "b", "c", "d"], dtype="string")

    result, reasons = fallback_reasons(sums_reading_the_first, values)

    assert result == sums_reading_the_first(values)
    assert len(reasons) == 1 and "the loop body can reach what" in reasons[0]


def names_each_record(df):
    out = []
    for row in df.itertuples():
        out.append((row.Index, row.a * 2))
    return out


def test_itertuples_is_listed_and_the_loop_divided():
    pd = pytest.importorskip("pandas")
    df = pd.DataFrame({"a": [1, 2, 3, 4, 5]})

    result, reasons = fallback_reasons(names_each_record, df)

    assert (result, reasons) == (names_each_record(df), [])


def scores_leave_one_out(X, splitter):
    out = []
    for train, test in splitter.split(X):
        out.append((test.tolist(), float(X[train].sum())))
    return out


def test_leave_one_out_reads_x_at_its_first_fold_so_the_body_may_reach_it():
    np = pytest.importorskip("numpy")
    selection = pytest.importorskip("sklearn.model_selection")
    X = np.arange(12.0).reshape(6, 2)

    result, reasons = fallback_reasons(scores_leave_one_out, X, selection.LeaveOneOut())

    assert (result, reasons) == (
        scores_leave_one_out(X, selection.LeaveOneOut()),
        [],
    )


# -- found by mutmut on parallelize.py -----------------------------------------
#
# Each test below failed on a mutant of ``parallelize`` that every other test
# passed.


def line_of(func, offset=0):
    """The line ``offset`` lines below ``func``'s ``def``."""
    import inspect

    return inspect.getsourcelines(func)[1] + offset


def keeps_a_starred_match(xs):
    out = []
    for x in xs:
        match x:
            case [first, *rest]:
                out.append(first)
    return out, rest


def keeps_a_mapping_rest(xs):
    out = []
    for x in xs:
        match x:
            case {"k": v, **others}:
                out.append(v)
    return out, others


def keeps_a_capture(xs):
    out = []
    for x in xs:
        match x:
            case [_, _] as pair:
                out.append(pair)
    return out, pair


def keeps_a_name_inside_a_capture(xs):
    out = []
    for x in xs:
        match x:
            case [*inner] as whole:
                out.append(whole)
    return out, inner


def keeps_a_name_inside_a_mapping(xs):
    out = []
    for x in xs:
        match x:
            case {"k": [*inner], **others}:
                out.append(others)
    return out, inner


def keeps_a_walrus_from_a_comprehension(xs):
    out = []
    for x in xs:
        out.append([last := v * 2 for v in range(x)])
    return out, last


def keeps_an_imported_package(xs):
    out = []
    for x in xs:
        import os.path

        out.append(os.path.join("a", str(x)))
    return out, os


@pytest.mark.parametrize(
    "func, name",
    [
        (keeps_a_starred_match, "rest"),
        (keeps_a_mapping_rest, "others"),
        (keeps_a_capture, "pair"),
        (keeps_a_name_inside_a_capture, "inner"),
        (keeps_a_name_inside_a_mapping, "inner"),
        (keeps_a_walrus_from_a_comprehension, "last"),
        (keeps_an_imported_package, "os"),
    ],
)
def test_a_name_a_pattern_walrus_or_import_binds_in_the_loop_is_seen(func, name):
    """``match`` captures, a walrus inside a comprehension and ``import a.b``
    bind a name in the loop's scope; read after the loop, it is the last
    iteration's."""
    plan = parallelize.plan(func)
    print(plan.explain())

    assert not plan.parallelizable
    assert any(
        blocker.reason.startswith(f"{name} is assigned in the loop and used after it")
        for blocker in plan.loops[0].blockers
    )


def pops_in_an_if(xs, seen):
    out = []
    for x in xs:
        if seen.pop():
            out.append(x)
    return out


def pops_in_a_while(xs, seen):
    out = []
    for x in xs:
        while seen.pop():
            out.append(x)
    return out


def pops_in_a_for(xs, seen):
    out = []
    for x in xs:
        for y in seen.pop():
            out.append(y)
    return out


def pops_in_a_match(xs, seen):
    out = []
    for x in xs:
        match seen.pop():
            case 1:
                out.append(x)
    return out


def pops_in_a_with(xs, seen):
    out = []
    for x in xs:
        with seen.pop():
            out.append(x)
    return out


@pytest.mark.parametrize(
    "func",
    [pops_in_an_if, pops_in_a_while, pops_in_a_for, pops_in_a_match, pops_in_a_with],
)
def test_a_change_in_a_compound_statement_s_own_expression_is_seen(func):
    """The test of an ``if``/``while``, a ``for``'s iterable, a ``match``'s
    subject, a ``with``'s items: each runs every iteration."""
    plan = parallelize.plan(func)
    print(plan.explain())

    assert not plan.parallelizable
    assert plan.loops[0].blockers[0].reason.startswith("the loop changes seen")


def reads_two_later_names_through_a_closure(xs):
    def report():
        # The lambda is read last (the walk is a stack): what it reads adds
        # to what the rest does.
        latest = lambda: total  # noqa: E731
        print(count)
        return latest()

    count = 0
    total = 0
    for x in xs:
        total += x
        count += 1
    return report()


def reads_a_later_name_from_a_method(xs):
    class Report:
        def value(self):
            return total

    total = 0
    for x in xs:
        total += x
    return Report().value()


@pytest.mark.parametrize(
    "func, names",
    [
        (reads_two_later_names_through_a_closure, ["count", "total"]),
        (reads_a_later_name_from_a_method, ["total"]),
    ],
)
def test_every_name_a_function_defined_before_the_loop_closes_over_is_found(
    func, names
):
    """Through a lambda inside it, after a statement that reads another,
    and through a method of a class."""
    plan = parallelize.plan(func)
    print(plan.explain())

    found = [
        blocker.reason.split(" reads ")[1].split(",")[0]
        for blocker in plan.loops[0].blockers
        if "a function defined before the loop reads" in blocker.reason
    ]
    assert found == names


def comprehension_variable_named_like_the_loop_s(xs):
    def three():
        return [i for i in range(3)]

    out = []
    for i in xs:
        out.append(i)
    return out, three()


def test_a_comprehension_s_own_variable_is_not_a_name_it_closes_over():
    assert split_run(comprehension_variable_named_like_the_loop_s, [4, 5, 6]) == (
        [4, 5, 6],
        [0, 1, 2],
    )


def returns_on_both_branches_after_the_loop(xs):
    total = 0
    for x in xs:
        total += x
    if total:
        return total
    else:
        return -1


def test_code_after_the_loop_that_returns_on_every_branch_is_analysed():
    assert split_run(returns_on_both_branches_after_the_loop, [1, 2, 3]) == 6
    assert split_run(returns_on_both_branches_after_the_loop, [0, 0]) == -1


def writes_into_slices_of_a_key(xs):
    d = {}
    for i in xs:
        d[i, 1:3] = i
        d[i, ::2] = -i
    return d


def writes_into_slices_of_an_array(n):
    import numpy as np

    grid = np.zeros((n, 6))
    for i in range(n):
        try:
            grid[i, 1:5:2] = i
        except ValueError:
            pass
    return grid


def test_a_write_through_a_tuple_of_slices_is_replayed_with_those_slices():
    import numpy as np

    if sys.version_info >= (3, 12):  # a slice can be a dict's key since then
        assert split_run(writes_into_slices_of_a_key, [1, 2, 3]) == (
            writes_into_slices_of_a_key([1, 2, 3])
        )
    assert np.array_equal(
        split_run(writes_into_slices_of_an_array, 5), writes_into_slices_of_an_array(5)
    )


def writes_by_absolute_paths_before_the_loop(xs):
    """Only planned, never called."""
    open("/dev/null", "w").close()
    open("~/clustrix-never-written", "a").close()
    out = []
    for x in xs:
        out.append(x)
    return out


def makes_a_relative_directory_before_the_loop(xs):
    from pathlib import Path

    Path("d" + str(len(xs))).mkdir()
    out = []
    for x in xs:
        out.append(x)
    return out


def test_a_write_by_an_absolute_or_home_path_before_the_loop_is_shared():
    assert (
        parallelize.plan(writes_by_absolute_paths_before_the_loop).pre_changes_files
        is None
    )


def two_loops_the_first_divided(xs, scale, shift):
    out = []
    for x in xs:
        y = x * scale + shift
        out.append(y)
    more = []
    for x in xs:
        more.append(x)
    return out, more


def calls_a_module_not_loaded(xs):
    out = []
    for x in xs:
        import mutmut_never_loaded_d41

        out.append(mutmut_never_loaded_d41.f(x))
    return out


def has_no_loop(x):
    return x + 1


def test_explain_says_exactly_what_was_decided():
    """Every line of the account, for: two loops (one chosen, read-only and
    private names, expensive code after it); a relative path written before
    the loop; a module not loaded; no loop at all."""
    first = line_of(two_loops_the_first_divided)
    assert parallelize.explain(two_loops_the_first_divided) == (
        "two_loops_the_first_divided:\n"
        f"  line {first + 2}: `for x in xs` -- SPLIT\n"
        "      collected in order: out\n"
        "      read-only (checked at run time): scale, shift\n"
        "      private to each iteration: x, y\n"
        f"  line {first + 6}: `for x in xs` -- could be split (an earlier loop was chosen)\n"
        "      collected in order: more\n"
        "      private to each iteration: x\n"
        "  code before the loop runs in the caller\n"
        "  code after the loop runs as its own job (on ssh and slurm; locally, "
        "in the caller)\n"
        "  its calls: nothing found that keeps the loop in order"
    )
    mkdir = line_of(makes_a_relative_directory_before_the_loop)
    assert parallelize.plan(makes_a_relative_directory_before_the_loop).explain() == (
        "makes_a_relative_directory_before_the_loop:\n"
        f"  line {mkdir + 5}: `for x in xs` -- SPLIT\n"
        "      collected in order: out\n"
        "      private to each iteration: x\n"
        "  code before the loop runs as its own job (on ssh and slurm; locally, "
        "in the caller)\n"
        "  code after the loop runs in the caller\n"
        "  on ssh and slurm the whole function runs as one job: "
        f"line {mkdir + 3}, (...).mkdir(), changes files by a path relative to "
        "the job's directory, which the pieces would not share"
    )
    unloaded = line_of(calls_a_module_not_loaded)
    assert parallelize.explain(calls_a_module_not_loaded).endswith(
        "  its calls: nothing found that keeps the loop in order; not told here: "
        f"line {unloaded + 5}: mutmut_never_loaded_d41.f()"
    )
    assert parallelize.explain(has_no_loop) == (
        "has_no_loop:\n  no loop at the top level of the function to split"
    )
    refused = line_of(keeps_a_starred_match, 2)
    assert parallelize.explain(keeps_a_starred_match) == (
        "keeps_a_starred_match:\n"
        f"  line {refused}: `for x in xs` -- not split\n"
        f"      line {refused}: rest is assigned in the loop and used after it, "
        "which depends on which iteration ran last"
    )


def test_explain_takes_a_function_another_decorator_wrapped():
    """``functools.wraps`` sets ``__wrapped__`` but no ``_cluster_config``."""
    import functools

    @functools.wraps(two_loops_the_first_divided)
    def wrapper(*args):
        return two_loops_the_first_divided(*args)

    assert parallelize.explain(wrapper).startswith(
        "two_loops_the_first_divided:\n  not analysed: it is wrapped by another "
        "decorator"
    )


@pytest.mark.parametrize(
    "name, instead",
    [
        (
            "torch.rand",
            "create one per iteration and pass it as generator=, e.g. "
            "g = torch.Generator().manual_seed(seed + i); torch.rand(3, generator=g)",
        ),
        (
            "numpy.random.rand",
            "create one per iteration instead, e.g. "
            "rng = np.random.default_rng(seed + i)",
        ),
    ],
)
def test_the_advice_for_a_shared_generator_names_the_right_library(name, instead):
    assert parallelize._shared_generator_advice(name) == (
        "uses a random generator shared by the whole process, so what it returns "
        "and what it leaves behind depend on the order of the iterations; " + instead
    )


def failure_marked(at, length, digest):
    from clustrix.loop_workers import remember_mark

    error = ValueError("boom")
    remember_mark(error, (at, length, digest, ()))
    return error


def digest_that_fails(item):
    raise TypeError("cannot digest")


@pytest.mark.parametrize(
    "mark, chunks, digest_of, said, kept",
    [
        # A position that is not a number, or past the first piece: not
        # placed there. (These were named "an iteration".)
        ((None, 3, "d"), [[1, 2, 3]], repr, None, None),
        ((3, 3, "d"), [[1, 2, 3], [4, 5, 6]], repr, None, None),
        # The first piece alone has that length: named, though the digest
        # disagrees. One of the second piece's length is the second's.
        ((1, 3, "no"), [[1, 2, 3], [4, 5]], repr, "iteration 2 of 5 (item 2)", 2),
        ((1, 2, "4"), [[1, 2, 3], [4, 5]], repr, None, None),
        # The first piece's item agrees by digest and the other's does not.
        ((1, 3, "2"), [[1, 2, 3], [4, 5, 6]], repr, "iteration 2 of 6 (item 2)", 2),
        # The other's does: its error, or an equal item's in either.
        ((1, 3, "5"), [[1, 2, 3], [4, 5, 6]], repr, None, None),
        ((0, 2, "5"), [[5, 5], [5, 5]], repr, None, None),
        # Pieces agree by position only: not placed. (These were named
        # "iteration 2 or 5 ..." and "1, 3 or 5 ... (which one could not be
        # told)": an error that may be a later piece's is no evidence.)
        ((1, 3, "d"), [[1, 2, 3], [4, 5, 6]], digest_that_fails, None, None),
        ((0, 2, None), [[1, 2], [3, 4], [5, 6]], repr, None, None),
    ],
)
def test_the_failed_iteration_is_named_only_as_far_as_it_can_be_told(
    mark, chunks, digest_of, said, kept
):
    error = failure_marked(*mark)
    # A mark ``run`` would not accept is never placed at all.
    found = parallelize._iteration_mark(error, take=True)
    where = (
        None
        if found is None
        else parallelize._first_piece_iteration(error, found, chunks, digest_of)
    )

    assert where == said
    assert getattr(error, "_clustrix_failed_item", None) == kept


def test_an_item_shown_as_written_is_at_most_the_limit_long():
    at_limit = 10 ** (parallelize._SHOWN_ITEM_LENGTH - 1)
    over = 10**parallelize._SHOWN_ITEM_LENGTH

    assert parallelize._shown_item(at_limit) == f"item {at_limit}"
    assert parallelize._shown_item(over) == "an int"


def _doubled(xs):
    acc = []
    for x in xs:
        acc.append(x * 2)
    return acc


def test_a_tree_another_library_annotated_is_divided_without_copying_its_notes():
    """IPython's traceback display (``executing``) sets ``.parent`` on every
    node of a module it reads, the ``Load()``/``Store()`` objects that
    ``ast.parse`` shares among all trees included. A ``deepcopy`` of any
    statement then copied that whole module: in a notebook, after one
    traceback, dividing a loop took a hundred times longer (CI, Python 3.10:
    4 s became 270 s)."""
    import ast

    import executing

    shared = ast.parse("x = y").body[0]
    try:
        executing.Source.for_filename(parallelize.__file__)
        assert "parent" in vars(shared.value.ctx), "executing no longer tags it"

        copies = {}
        clone = parallelize._clone(shared, copies)
        nodes = list(ast.walk(shared))
        assert len(copies) == len(
            nodes
        ), f"copying a {len(nodes)}-node statement copied {len(copies)} nodes"
        assert ast.dump(clone, include_attributes=True) == ast.dump(
            shared, include_attributes=True
        )
        for node in ast.walk(clone):
            assert not set(vars(node)) - {*node._fields, *node._attributes}, node

        assert split_run(_doubled, [1, 2, 3, 4], jobs=2) == [2, 4, 6, 8]
    finally:
        # The tags stay on objects every later parse shares; take them off.
        for node in (shared.value.ctx, shared.targets[0].ctx, ast.Del()):
            vars(node).pop("parent", None)


def stepped_by_a_big_table(values):
    out = []
    for value in values:
        out.append(too_big.step(value))
    return out


def _elsewhere(function, *arguments):
    # A backend's ``invoke`` that is not ``parallelize._here``: what a job
    # backend (ssh, slurm) hands ``run``, so the call is treated as one
    # whose pieces run on another host. It runs the loop in order here.
    return function(*arguments)


def test_a_job_whose_module_holds_another_value_gets_the_in_order_answer(
    monkeypatch,
):
    """Pieces run as jobs (``invoke`` not ``_here``) in fresh processes
    that import ``_too_big_to_send_model`` from its file: ``TABLE[1]`` is 1
    there and 5 here, and ``TABLE`` is too big to send. aa03f64 sent the
    job a digest of it to compare before running (under a key sent with
    it). Now a job is sent no digest of a global it is not sent: each
    piece reports digests of its own modules' globals, the caller finds
    ``TABLE`` differs, and runs the loop in order: a direct call's answer,
    found after the pieces ran."""
    changed = list(too_big.TABLE)
    changed[1] = 5
    monkeypatch.setattr(too_big, "TABLE", changed)
    plan = parallelize.plan(stepped_by_a_big_table)
    assert plan.parallelizable, plan.explain()
    divided = []
    reasons = []

    def backend(body, env, chunks):
        divided.append(len(chunks))
        return in_worker_processes(body, env, chunks)

    result = parallelize.run(
        plan,
        stepped_by_a_big_table,
        ([1, 2, 3, 4],),
        {},
        backend,
        jobs=2,
        invoke=_elsewhere,
        on_fallback=reasons.append,
    )

    assert divided == [2], "the pieces ran before the difference was found"
    assert result == stepped_by_a_big_table([1, 2, 3, 4]) == [5, 10, 15, 20]
    assert any(
        "TABLE" in reason and "after the loop had been run" in reason
        for reason in reasons
    ), reasons


def scaled_by_name(values, by, owner, name, tag):
    out = []
    for value in values:
        out.append(by(value, owner, name) + len(tag.SECRET) + holder.SCALE)
    return out


def scaled_by_class(values, other):
    out = []
    for value in values:
        out.append(holder.by_class(value, other))
    return out


def _caller_secret(monkeypatch):
    """A token the module holds in this process only: set here after the
    import, so a job's process that imports the file has none."""
    secret = "caller-" + "only-" + "hunter" + "2"
    monkeypatch.setattr(holder, "SECRET", secret)
    monkeypatch.setattr(holder.Settings, "SECRET", secret)
    monkeypatch.setattr(holder, "SCALE", 7)
    monkeypatch.setattr(holder.Settings, "SCALE", 7)
    monkeypatch.setattr(holder.Account, "SECRET", secret)
    monkeypatch.setattr(holder.Rebinder, "SECRET", secret)
    return secret


def _forms_of(secret):
    """The secret's bytes, its sha256/blake2b/sha1/md5 digests (raw and
    hex), and the digests clustrix makes of a value (``global_state``,
    lax and strict, and ``state``)."""
    namespace = {}
    module = ast.Module(body=list(parallelize._helper_statements()), type_ignores=[])
    exec(compile(module, "<clustrix helpers>", "exec"), namespace)
    data = secret.encode()
    forms = [data]
    for algorithm in ("sha256", "blake2b", "sha1", "md5"):
        digest = hashlib.new(algorithm, data)
        forms += [digest.digest(), digest.hexdigest().encode()]
    state = namespace[parallelize._P + "global_state"]
    made = [
        state(secret),
        state(secret, parallelize._STATE_LIMIT, False),
        namespace[parallelize._P + "state"](secret),
    ]
    forms += [d.encode() for d in made if d]
    return forms


def _away_recording(sent):
    """Pieces as jobs: each piece's payload pickled as a backend sends it
    (recorded), then run in a fresh process."""

    def backend(body, env, chunks):
        sent.extend(cloudpickle.dumps((body, env, chunk)) for chunk in chunks)
        return in_worker_processes(body, env, chunks)

    return backend


def test_a_secret_reached_only_by_a_computed_name_is_never_sent_to_a_job(
    monkeypatch,
):
    """``by_name`` reads an attribute of the ``Settings`` it is handed
    through ``getattr`` with a name computed at run time; the loop also
    reads ``holder.SCALE`` and ``tag.SECRET`` on a plain object. 636ff21 intersected the names the loop's code uses
    with the globals of the module it reached and sent ``holder.SECRET``
    by value. Now nothing reached that way is sent: the job's own
    ``Settings.SCALE`` (the file's 3) is compared after it ran, and the
    loop runs in order, so the answer is a direct call's."""
    secret = _caller_secret(monkeypatch)
    tag = holder.Tag(SECRET="ab")
    arguments = ([1, 2, 3, 4], holder.by_name, holder.Settings, "SCALE", tag)
    plan = parallelize.plan(scaled_by_name)
    assert plan.parallelizable, plan.explain()
    sent, reasons = [], []

    result = parallelize.run(
        plan,
        scaled_by_name,
        arguments,
        {},
        _away_recording(sent),
        jobs=2,
        invoke=_elsewhere,
        on_fallback=reasons.append,
    )

    assert len(sent) == 2, "the pieces ran as jobs"
    found = [form for form in _forms_of(secret) for data in sent if form in data]
    assert not found, found
    assert result == scaled_by_name(*arguments) == [16, 23, 30, 37]
    assert any("after the loop had been run" in r for r in reasons), reasons


def test_a_class_attribute_named_as_another_read_is_not_sent_to_a_job(
    monkeypatch,
):
    """``by_class`` reads ``Settings.SCALE`` exactly and ``other.SECRET``
    on another object. 636ff21 sent every attribute of a class it reached
    whose name the code used anywhere, ``Settings.SECRET`` among them.
    Now only ``Settings.SCALE`` is sent. (The module's other globals the
    caller changed, ``SCALE`` and ``SECRET``, differ in the job's process
    and are found after it ran, so the loop runs again in order: the
    answer is a direct call's either way.)"""
    secret = _caller_secret(monkeypatch)
    other = holder.Tag(SECRET="abc")
    plan = parallelize.plan(scaled_by_class)
    assert plan.parallelizable, plan.explain()
    sent, reasons = [], []

    result = parallelize.run(
        plan,
        scaled_by_class,
        ([1, 2, 3, 4], other),
        {},
        _away_recording(sent),
        jobs=2,
        invoke=_elsewhere,
        on_fallback=reasons.append,
    )

    assert len(sent) == 2, "the pieces ran as jobs"
    found = [form for form in _forms_of(secret) for data in sent if form in data]
    assert not found, found
    assert result == scaled_by_class([1, 2, 3, 4], other) == [10, 17, 24, 31]


def reads_the_token_before_the_loop(values):
    known = len(holder.SECRET)
    out = []
    for value in values:
        out.append(value * 2)
    return out, known


def reads_the_token_after_the_loop(values):
    out = []
    for value in values:
        out.append(value * 2)
    return out, len(holder.SECRET)


def labelled(values, account, rebinder, other):
    out = []
    for value in values:
        out.append(
            value
            + holder.Account.label(account)
            + holder.Rebinder.label(rebinder, other)
        )
    return out


def _run_as_jobs(function, arguments):
    plan = parallelize.plan(function)
    assert plan.parallelizable, plan.explain()
    sent, reasons = [], []
    result = parallelize.run(
        plan,
        function,
        arguments,
        {},
        _away_recording(sent),
        jobs=2,
        invoke=_elsewhere,
        on_fallback=reasons.append,
    )
    assert len(sent) == 2, "the pieces ran as jobs"
    return result, sent


@pytest.mark.parametrize(
    "function", [reads_the_token_before_the_loop, reads_the_token_after_the_loop]
)
def test_a_global_read_only_outside_the_loop_is_never_sent_to_a_job(
    monkeypatch, function
):
    """``holder.SECRET`` is read only by the code before the loop, or only
    after it, which runs in the caller. fdf73b8 read the exact reads of
    the whole function, so it sent ``holder.SECRET`` to every job. Now
    they are read from the loop as the job runs it."""
    secret = _caller_secret(monkeypatch)

    result, sent = _run_as_jobs(function, ([1, 2, 3],))

    found = [form for form in _forms_of(secret) for data in sent if form in data]
    assert not found, found
    assert result == function([1, 2, 3]) == ([2, 4, 6], len(secret))


def test_an_attribute_read_through_self_is_never_sent_to_a_job(monkeypatch):
    """``Account.label`` reads ``self.SECRET``, which the instance holds
    itself; ``Rebinder.label`` rebinds ``self`` before reading it. fdf73b8
    took ``self.SECRET`` for the class attribute and sent
    ``Account.SECRET`` and ``Rebinder.SECRET``. Now an attribute read
    through ``self`` is never attributed to a class; what differs is found
    after the job ran."""
    secret = _caller_secret(monkeypatch)
    arguments = (
        [1, 2, 3],
        holder.Account(),
        holder.Rebinder(),
        holder.Tag(SECRET="xy"),
    )

    result, sent = _run_as_jobs(labelled, arguments)

    found = [form for form in _forms_of(secret) for data in sent if form in data]
    assert not found, found
    assert result == labelled(*arguments) == [9, 10, 11]


def reads_through_a_branch(values, tag):
    out = []
    for value in values:
        out.append(value + len((tag or holder.Settings).SECRET))
    return out


def test_an_attribute_whose_owner_depends_on_a_branch_is_never_sent_to_a_job(
    monkeypatch,
):
    """``(tag or holder.Settings).SECRET``: a jump lands on the attribute
    load, so its owner is not certainly ``Settings``. 4233ddc read the
    bytecode in a line and took it for ``Settings.SECRET``, which it sent;
    with a truthy ``tag`` the loop never reads it."""
    secret = _caller_secret(monkeypatch)
    tag = holder.Tag(SECRET="ab")

    result, sent = _run_as_jobs(reads_through_a_branch, ([1, 2, 3], tag))

    found = [form for form in _forms_of(secret) for data in sent if form in data]
    assert not found, found
    assert result == reads_through_a_branch([1, 2, 3], tag) == [3, 4, 5]


def boosted_all(values, by):
    out = []
    for value in values:
        out.append(by(value))
    return out


def test_a_global_the_caller_added_after_import_is_found_after_the_job_ran(
    monkeypatch,
):
    """The helper imports ``_boost_target_model`` in its body and reads
    ``getattr(target, "BOOST", 1)``; the caller set ``BOOST = 10`` after
    importing it, and a job's process importing the file has none. 4233ddc
    compared only a global both sides had, so the pieces' 1 was the answer
    where a direct call gives 10. Now a global only one side has differs,
    and the loop runs in order."""
    monkeypatch.setattr(boost_target, "BOOST", 10, raising=False)
    plan = parallelize.plan(boosted_all)
    assert plan.parallelizable, plan.explain()
    reasons = []

    result = parallelize.run(
        plan,
        boosted_all,
        ([1, 2, 3, 4], holder.boosted),
        {},
        _away_recording([]),
        jobs=2,
        invoke=_elsewhere,
        on_fallback=reasons.append,
    )

    assert result == boosted_all([1, 2, 3, 4], holder.boosted) == [10, 20, 30, 40]
    assert any("BOOST" in reason for reason in reasons), reasons


# -- _exact_reads on code it is handed (found by hand mutants of bd00885) ---


def _exact(body, func=None, env=None):
    namespace = {}
    module = ast.Module(body=list(parallelize._helper_statements()), type_ignores=[])
    exec(compile(module, "<clustrix helpers>", "exec"), namespace)
    library = namespace[parallelize._P + "libraries"]()[0]
    return parallelize._exact_reads(body, func or body, env or {}, library)


def _reads_past_a_missing_attribute():
    # Never run: ``missing`` is not an attribute of ``Settings``.
    return holder.Settings.missing.SECRET


def test_an_attribute_chain_stops_at_an_attribute_it_cannot_resolve():
    """``holder.Settings.missing.SECRET``: ``missing`` is not found on
    ``Settings``, so what ``.SECRET`` is read from is unknown. A chain that
    went on reading on ``Settings`` took it for ``Settings.SECRET``.

    Nor is ``Settings`` read: it is not loaded as a value, and a load on it
    that cannot be resolved records nothing of the chain (review of the
    review-E commit, 1). This assertion was ``("Settings",) in reads``
    before that review changed the rule: a row then carried the class by
    value, with every attribute it holds. The job's own value stands in,
    compared after it ran."""
    reads = _exact(_reads_past_a_missing_attribute)
    print(sorted(reads))

    assert (holder.__name__, ("Settings",)) not in reads
    assert (holder.__name__, ("Settings", "SECRET")) not in reads
    assert not any(path[-1] == "SECRET" for _, path in reads), reads


def _reads_through_a_nested_class():
    return holder.Outer.Inner.SCALE


def test_a_chain_through_a_nested_class_records_nothing_it_cannot_resolve():
    """Review of the review-E commit (1): ``holder.Outer.Inner.SCALE``
    resolves ``Outer.Inner`` and stops at ``SCALE`` (``Inner`` is not at
    its module's top level), and the chain recorded ``("Outer", "Inner")``
    as read: the nested class, with its ``SECRET``, in a row sent to every
    job. A load on a class that cannot be resolved now records nothing."""
    reads = _exact(_reads_through_a_nested_class)
    print(sorted(reads))

    assert not any(path[0] == "Outer" for _, path in reads), reads
    assert not any(path[-1] in ("Inner", "SECRET") for _, path in reads), reads


def _reads_a_class_attribute():
    return holder.Settings.SCALE


def _reads_the_class_and_its_attribute():
    kind = holder.Settings
    return kind, holder.Settings.SCALE


def test_a_class_attribute_read_records_the_attribute_not_the_class():
    """B1 (review of 28c7d3a): ``holder.Settings.SCALE`` recorded
    ``("Settings",)`` as read too, so a row carried the whole class by value
    -- ``SECRET`` and every other attribute with it. Only the end of a chain
    is read; the class is read where it is loaded as a value itself."""
    reads = _exact(_reads_a_class_attribute)
    print(sorted(reads))
    assert (holder.__name__, ("Settings", "SCALE")) in reads
    assert (holder.__name__, ("Settings",)) not in reads, reads
    assert not any(path == ("holder",) for _, path in reads), reads

    both = _exact(_reads_the_class_and_its_attribute)
    print(sorted(both))
    assert (holder.__name__, ("Settings",)) in both, both
    assert (holder.__name__, ("Settings", "SCALE")) in both, both


def test_a_closure_value_the_split_reads_as_a_global_is_not_the_module_s():
    """The split binds a function's closure variables as globals of its
    own; a closure variable ``SECRET`` read there is the cell, not
    ``holder.SECRET``. Reading the name as a global sent the module's."""
    SECRET = "a cell, not the module's"

    def outer(values):
        return [SECRET for _ in values]

    namespace = {"SECRET": None}
    exec("def body():\n    return SECRET\n", namespace)
    body = types.FunctionType(namespace["body"].__code__, holder.__dict__)
    # ``outer`` as if defined in ``holder``: the split's globals are its.
    func = types.FunctionType(
        outer.__code__, holder.__dict__, "outer", None, outer.__closure__
    )

    reads = _exact(body, func)

    assert (holder.__name__, ("SECRET",)) not in reads, reads


def _nothing():
    return None


def test_a_default_is_followed_only_where_the_code_loads_its_parameter():
    """``never_loads_its_default`` has a default (``reads_scale``) its code
    never loads; ``loads_its_default`` loads it. Only the second reads
    ``SCALE``."""
    # Handed to the loop, as a helper is.
    unread = _exact(_nothing, env={"by": holder.never_loads_its_default})
    read = _exact(_nothing, env={"by": holder.loads_its_default})

    assert (holder.__name__, ("SCALE",)) not in unread, unread
    assert (holder.__name__, ("SCALE",)) in read, read


class _ProbeCategory(UserWarning):
    pass


class _OtherCategory(DeprecationWarning):
    pass


def _watch(filters):
    """``__cx_watch_warnings`` of the generated helpers, putting ``filters``
    (as a job is sent them) in place; returns (the filters in place, done)."""
    namespace = {}
    module = ast.Module(body=list(parallelize._helper_statements()), type_ignores=[])
    exec(compile(module, "<clustrix helpers>", "exec"), namespace)
    done = namespace[parallelize._P + "watch_warnings"]((filters, "default"))
    return list(warnings.filters), done


def test_a_filter_s_pattern_is_sent_as_its_text_and_flags_and_compiled_there():
    """Fourth review of the review-E commit: a filter's message or module
    pattern went to a job as the ``re.Pattern`` itself, which pickles as
    ``re._compile(pattern.pattern, flags)`` -- and ``.pattern`` may be a str
    subclass carrying attributes. A pattern is sent as an exact-str copy of
    its text and its flags, and compiled again where the piece runs."""
    import re
    import cloudpickle

    secret = "hunter" + "2"

    class Tokened(str):
        pass

    text = Tokened("odd .*")
    text.token = secret
    entry = ("ignore", re.compile(text, re.I), UserWarning, re.compile(text), 0)
    sent = parallelize._named_categories([entry])
    print(sent)
    assert sent is not None
    assert secret.encode() not in cloudpickle.dumps(sent)
    for field in (sent[0][1], sent[0][3]):
        assert field[0] == "clustrix-pattern" and type(field[1]) is str, field
    with warnings.catch_warnings():
        placed, done = _watch(sent)
        try:
            message, module = placed[0][1], placed[0][3]
            assert type(message) is re.Pattern and type(message.pattern) is str
            assert message.flags & re.I and message.match("ODD one")
            assert type(module.pattern) is str and module.match("odd x")
        finally:
            done()


def test_a_tuple_of_categories_is_sent_member_by_member_and_rebuilt_as_a_tuple():
    """B2 (review of 28c7d3a): a filter's category may be a tuple of
    classes; ``_named_categories`` sent it as it was, a class by value
    inside it. Each member is converted, recursively, and the piece
    rebuilds a tuple of stand-ins matched by name."""
    entry = ("error", None, (_ProbeCategory, (_OtherCategory,)), None, 0)
    sent = parallelize._named_categories([entry])
    assert sent is not None
    print(sent)
    tag, members = sent[0][2]
    assert tag == "clustrix-categories"
    assert [m[0] for m in members] == ["clustrix-category", "clustrix-categories"]
    with warnings.catch_warnings():
        placed, done = _watch(sent)
        try:
            category = placed[0][2]
            assert type(category) is tuple and type(category[1]) is tuple
            assert issubclass(_ProbeCategory, category)
            assert issubclass(_OtherCategory, category)
            assert not issubclass(UserWarning, category)
        finally:
            done()


def test_a_category_that_is_neither_a_class_nor_a_tuple_of_classes_refuses():
    """B2: anything else in a filter's category place (a string a caller
    wrote into ``warnings.filters``) is not sent as it is: the loop is not
    divided over a remote backend (``_named_categories`` returns None)."""
    for odd in ("UserWarning", (_ProbeCategory, "x"), 3):
        assert parallelize._named_categories([("ignore", None, odd, None, 0)]) is None


def test_a_filter_s_fields_must_be_of_exact_plain_types_and_builtin_means_builtin():
    """Review of the review-E commit (3): a class whose ``__module__`` says
    "builtins" is converted by name like any project class, not sent as
    itself; and a filter whose action, message, module or line is not of
    an exact plain type (a subclass of str or int can carry anything) is
    not sent at all (None: the loop is not divided over a remote backend)."""
    import re

    class Spoofed(UserWarning):
        TOKEN = "hunter" + "2"

    Spoofed.__module__ = "builtins"

    class Text(str):
        pass

    class Line(int):
        pass

    sent = parallelize._named_categories([("ignore", None, Spoofed, None, 0)])
    print(sent)
    assert sent is not None and sent[0][2][0] == "clustrix-category", sent
    assert sent[0][2][1] == "builtins." + Spoofed.__qualname__
    # A compiled pattern goes as its text and flags (the fourth review:
    # ``test_a_filter_s_pattern_is_sent_as_its_text_and_flags_and_compiled_there``).
    assert parallelize._named_categories(
        [("ignore", re.compile("x"), UserWarning, re.compile("m"), 3)]
    ) == [
        (
            "ignore",
            ("clustrix-pattern", "x", re.compile("x").flags),
            UserWarning,
            ("clustrix-pattern", "m", re.compile("m").flags),
            3,
        )
    ]
    for odd in (
        (Text("ignore"), None, UserWarning, None, 0),
        ("ignore", Text("x"), UserWarning, None, 0),
        ("ignore", None, UserWarning, 3.5, 0),
        ("ignore", None, UserWarning, None, Line(0)),
        ("ignore", None, UserWarning, None),
    ):
        assert parallelize._named_categories([odd]) is None, odd

    with warnings.catch_warnings():
        placed, done = _watch(sent)
        try:
            # Rebuilt by name over the nearest base ``builtins`` really holds.
            assert issubclass(placed[0][2], UserWarning)
            assert issubclass(Spoofed, placed[0][2])
            assert not issubclass(UserWarning, placed[0][2])
        finally:
            done()


def test_a_filter_s_validators_compare_by_exact_type_and_identity():
    """Third review of the review-E commit: membership is not a closed
    list. A str subclass whose ``__eq__`` says yes is "in" the warning
    actions, and a class whose metaclass's ``__eq__``/``__hash__`` match
    UserWarning's is "in" a frozenset of builtin categories -- each would
    have gone to a job with what it holds. An action must be an exact str,
    a category builtin by identity, a type exactly the type named."""
    secret = "hunter" + "2"

    class Agreeable(str):
        token = secret

        def __eq__(self, other):
            return True

        def __hash__(self):
            return hash("ignore")

    class LooksBuiltin(type):
        def __eq__(cls, other):
            return other is UserWarning or type.__eq__(cls, other)

        def __hash__(cls):
            return hash(UserWarning)

    class Sneaky(UserWarning, metaclass=LooksBuiltin):
        TOKEN = secret

    class Matches(type):
        def __eq__(cls, other):
            return True

        def __hash__(cls):
            return hash(str)

    class Text(metaclass=Matches):
        token = secret

    assert (
        parallelize._named_categories([(Agreeable("x"), None, UserWarning, None, 0)])
        is None
    )
    sent = parallelize._named_categories([("ignore", None, Sneaky, None, 0)])
    print(sent)
    assert sent is not None and sent[0][2] is not Sneaky, sent
    assert sent[0][2][0] == "clustrix-category", sent
    assert (
        parallelize._named_categories([("ignore", Text(), UserWarning, None, 0)])
        is None
    )
    assert not parallelize._atomic_setting(Text())
    assert not parallelize._sequence_setting([Text()])
    assert not parallelize._sequence_setting(Text())


def test_a_heap_warning_put_in_builtins_before_clustrix_is_imported_is_not_builtin(
    tmp_path,
):
    """Third review: the builtin categories were read from ``vars(builtins)``
    when clustrix was imported, so a class put there before then (here in
    place of ``ResourceWarning``) counted as the interpreter's own and went
    to a job as itself. They are now the interpreter's warning names, kept
    only where the class is a static (C) type."""
    script = tmp_path / "early.py"
    script.write_text(
        "import builtins\n"
        "class Planted(UserWarning):\n"
        "    TOKEN = 'hunter' + '2'\n"
        "Planted.__module__ = 'builtins'\n"
        "Planted.__qualname__ = 'ResourceWarning'\n"
        "builtins.ResourceWarning = Planted\n"
        "builtins.Planted = Planted\n"
        "from clustrix import parallelize\n"
        "assert not any(k is Planted for k in parallelize._BUILTIN_WARNINGS)\n"
        "assert any(k is UserWarning for k in parallelize._BUILTIN_WARNINGS)\n"
        "sent = parallelize._named_categories([('ignore', None, Planted, None, 0)])\n"
        "print(sent)\n"
        # Named as ResourceWarning it would match the real one in a job,
        # so (re-audit F2) it is not sent at all.
        "assert sent is None, sent\n"
        "print('ok')\n"
    )
    import os
    import subprocess
    from pathlib import Path

    repository = str(Path(parallelize.__file__).resolve().parents[1])
    done = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=dict(os.environ, PYTHONPATH=repository),
        timeout=120,
    )
    print(done.stdout, done.stderr)
    assert done.returncode == 0 and done.stdout.strip().endswith("ok")


def test_the_piece_rebuilds_only_what_carries_clustrix_s_tag():
    """B2: a builtin category tuple is converted like any other tuple and
    comes back a tuple of the same builtins: only the tag decides what is
    rebuilt."""
    entry = ("error", None, (UserWarning, DeprecationWarning), None, 0)
    sent = parallelize._named_categories([entry])
    assert sent is not None
    with warnings.catch_warnings():
        placed, done = _watch(sent)
        try:
            assert placed[0][2] == (UserWarning, DeprecationWarning)
        finally:
            done()


def test_every_setting_a_job_is_sent_is_on_a_closed_list():
    """Second review of the review-E commit: every value a remote job takes
    from the caller's settings is checked against a closed list -- exact
    keys, exact value types, a few values where there are few -- never a
    prefix or a heuristic. This process's own settings pass; each change
    off the list is refused (a reason: not divided over a remote backend),
    and locally the same settings are sent."""
    import decimal

    own = parallelize._library_settings()
    assert parallelize._unsendable_settings(own, False) is None, own
    fields = parallelize._decimal_fields(decimal.getcontext())
    errors = dict(parallelize._NUMPY_ERRORS)
    options = dict(parallelize._NUMPY_PRINT_OPTIONS)
    refused = {
        "an unknown setting": {"secrets": {"token": "x"}},
        "an unknown NumPy print option": {
            "numpy": (errors, dict(options, extra=1), "numpy")
        },
        "a NumPy error action off the list": {
            "numpy": (dict(errors, divide="exec"), options, "numpy")
        },
        "a NumPy module other than numpy": {"numpy": (errors, options, "os")},
        "a bool where NumPy wants an int": {
            "numpy": (errors, dict(options, precision=True), "numpy")
        },
        "a decimal rounding off the list": {
            "decimal": dict(fields, rounding="ROUND_SECRET")
        },
        "a decimal signal off the list": {"decimal": dict(fields, traps=("Os",))},
        "a decimal field off the list": {"decimal": dict(fields, extra=1)},
        "a recursion limit that is not an int": {"sys": ("1000", None)},
        "a pandas option off the list": {"pandas": {"styler.format.na_rep": "x"}},
        "a pandas value that is not plain": {"pandas": {"display.precision": [2]}},
        "figure.hooks": {"matplotlib": {"figure.hooks": ["m:f"]}},
        "a path rcParam": {"matplotlib": {"savefig.directory": "/x"}},
        "a locale category off the list": {"locale": {"LC_ALL": "C.UTF-8"}},
        "a torch dtype off the list": {"torch": "int64"},
    }
    for what, settings in refused.items():
        why = parallelize._unsendable_settings(settings, False)
        print(what, "->", why)
        assert why is not None, what
        assert parallelize._unsendable_settings(settings, True) is None, what


def test_a_locale_that_names_a_path_is_not_sent_to_a_job():
    """Fable audit of review E (4): a locale value was any exact str, and
    the C library reads a locale name holding "/" as a path to load. A job
    is sent only a locale name of letters, digits and ``_ . @ -``."""
    for name in ("en_US.UTF-8", "C.UTF-8", "de_DE@euro", "POSIX"):
        assert (
            parallelize._unsendable_settings({"locale": {"LC_TIME": name}}, False)
            is None
        )
    for name in ("/tmp/evil/path", "../x", "en US", ""):
        why = parallelize._unsendable_settings({"locale": {"LC_TIME": name}}, False)
        print(name, "->", why)
        assert why is not None, name


def test_numpy_s_call_and_log_error_actions_keep_the_loop_in_order():
    """Fable audit of review E (5): ``np.seterr(divide="call")`` sent to a
    piece without the function ``np.seterrcall`` set raised NameError on
    the first division there, where a direct call calls it. The function
    is not sent, so neither action is divided, here or remotely."""
    errors = dict(parallelize._NUMPY_ERRORS)
    options = dict(parallelize._NUMPY_PRINT_OPTIONS)
    for action in ("call", "log"):
        settings = {"numpy": (dict(errors, divide=action), options, "numpy")}
        for local in (True, False):
            why = parallelize._unsendable_settings(settings, local)
            print(action, local, "->", why)
            assert why is not None and "seterrcall" in why, (action, local)


def test_a_category_that_is_not_a_warning_is_not_sent_to_a_job():
    """Fable audit of review E (6): ``warnings.simplefilter("ignore", int)``
    is accepted by the warnings module; the class went to a job by name and
    the piece found no Warning base for it (StopIteration). A category must
    be a subclass of Warning, by identity along its MRO."""
    assert parallelize._named_categories([("ignore", None, int, None, 0)]) is None
    assert (
        parallelize._named_categories([("ignore", None, (UserWarning, int), None, 0)])
        is None
    )


def test_a_category_named_like_a_builtin_is_not_sent_to_a_job():
    """Re-audit of the review-E fixes (F2): a class of the caller's that
    sets ``__module__ = "builtins"`` and ``__qualname__ = "UserWarning"``
    went by that name, and the job's stand-in matched the real UserWarning
    there -- an "error" filter on it raised on every UserWarning in the job,
    which the caller's never did. A class named under ``builtins`` that is
    not the interpreter's own is not sent; neither is an object that only
    says its class is ``type``."""

    class NamedLikeABuiltin(UserWarning):
        pass

    NamedLikeABuiltin.__module__ = "builtins"
    NamedLikeABuiltin.__qualname__ = "UserWarning"
    assert (
        parallelize._named_categories([("error", None, NamedLikeABuiltin, None, 0)])
        is None
    )

    class Pretends:
        @property
        def __class__(self):
            return type

    assert parallelize._named_categories([("error", None, Pretends(), None, 0)]) is None


def test_numpy_s_error_settings_are_checked_before_they_are_read():
    """Re-audit of the review-E fixes (F5): the call/log check read
    ``settings["numpy"][0]`` before its shape was checked (``{}`` raised
    KeyError) and compared the action before checking it is a str."""

    class Never(str):
        def __eq__(self, other):
            raise AssertionError("compared before its type was checked")

        __hash__ = str.__hash__

    options = dict(parallelize._NUMPY_PRINT_OPTIONS)
    for odd in ({}, (), ({"divide": Never("call")}, options, "numpy")):
        why = parallelize._unsendable_settings({"numpy": odd}, False)
        print(odd, "->", why)
        assert why is not None


def test_a_locale_name_must_start_with_a_letter():
    """Re-audit (F6): "." and ".." passed the locale-name check."""
    for name in (".", "..", "-x", "_"):
        assert parallelize._unsendable_settings({"locale": {"LC_TIME": name}}, False)


def test_a_reason_of_one_call_is_logged_without_an_on_fallback(caplog):
    """Re-audit (F8): with no ``on_fallback`` a reason of this call's values
    only (a generator) was no longer told at all."""
    import logging

    plan = parallelize.plan(zips_a_generator)
    with caplog.at_level(logging.WARNING, logger="clustrix.parallelize"):
        result = parallelize.run(plan, zips_a_generator, (6,), {}, in_process, 3)
    assert result == zips_a_generator(6)
    assert "not split" in caplog.text and "\x00" not in caplog.text, caplog.text


def test_a_setting_of_a_subclass_of_a_plain_type_is_not_sent_to_a_job():
    """B3 (review of 28c7d3a): ``isinstance`` let a subclass of int or str
    (which can carry anything) through as a plain print option; exact types
    are required of every value and key, ``geterr``'s too."""

    class Sneaky(int):
        pass

    class Key(str):
        pass

    plain = parallelize._NUMPY_ERRORS
    options = dict(parallelize._NUMPY_PRINT_OPTIONS)
    assert (
        parallelize._unsendable_settings({"numpy": (plain, options, "numpy")}, False)
        is None
    )
    for errors, printed in (
        (plain, dict(options, precision=Sneaky(3))),
        (plain, {Key("precision"): 3}),
        (dict(plain, divide=Key("warn")), options),
        ({Key("divide"): "warn"}, options),
    ):
        why = parallelize._unsendable_settings(
            {"numpy": (errors, printed, "numpy")}, False
        )
        print(why)
        assert why is not None


_PIECE_KEYS = """
import sys
import cloudpickle
sys.path.insert(0, {tests!r})
from clustrix import job_records, parallelize


def step(i):
    return i * i


def squares(n):
    out = []
    for i in range(n):
        out.append(step(i))
    return out


def map_chunks(body, env, chunks):
    results = []
    for chunk in chunks:
        print("piece", job_records.canonical_digest((env, chunk)), flush=True)
        results.append(body(*cloudpickle.loads(cloudpickle.dumps((env, chunk)))))
    return results


def remote(function, *arguments):
    return function(*arguments)


plan = parallelize.plan(squares)
print(parallelize.run(plan, squares, (8,), {{}}, map_chunks, 4, invoke=remote))
"""


def test_a_job_s_piece_has_the_same_key_in_every_session(tmp_path):
    """Review E follow-up: E1 put the caller's pid in every piece's values,
    which a job's key (``job_records.call_key``) digests. Each session's
    pieces had keys of their own, so an interrupted divided loop never took
    back the pieces that had finished (``test_resume_jobs_real``). A piece
    sent to a job carries nothing that differs from one session to the
    next."""
    import os
    import subprocess
    from pathlib import Path

    script = tmp_path / "keys.py"
    script.write_text(_PIECE_KEYS.format(tests=str(Path(__file__).parent)))
    repository = str(Path(parallelize.__file__).resolve().parents[1])
    runs = []
    for _ in range(2):
        done = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            env=dict(os.environ, PYTHONPATH=repository),
            timeout=300,
        )
        print(done.stdout, done.stderr[-2000:])
        assert done.returncode == 0
        runs.append(
            [line for line in done.stdout.splitlines() if line.startswith("piece")]
        )
    assert runs[0] and runs[0] == runs[1], runs


@pytest.mark.parametrize(
    "record", ["not json", "{}x", "[[1]]", "7", '[["0", "item", 0]]']
)
def test_an_unreadable_record_of_an_error_s_arguments_is_a_reason(record):
    """The record says which of the error's arguments were the caller's own
    objects. One that cannot be read was dropped in silence, and the error
    raised held copies, which a direct call's does not; as a reason, it makes
    the loop run in order, as the mark's other unreadable reports do."""
    mark = (0, 3, "digest", (parallelize._KEPT_ARGS + record, "another reason"))
    settled, kept = parallelize._kept_arguments(mark)
    assert kept == []
    assert settled[:3] == mark[:3]
    assert sorted(settled[3]) == [
        "another reason",
        "the record of its error's arguments, unreadable",
    ]


def test_a_readable_record_of_an_error_s_arguments_is_not_a_reason():
    record = '[[0, "item", 1], [1, "env", "a"]]'
    settled, kept = parallelize._kept_arguments(
        (0, 3, "digest", (parallelize._KEPT_ARGS + record,))
    )
    assert settled == (0, 3, "digest", ())
    assert [tuple(entry) for entry in kept] == [(0, "item", 1), (1, "env", "a")]


def test_an_error_that_refuses_its_args_is_raised_as_it_is():
    """Its class's own ``args`` cannot be set: the user's error stands."""

    class Fixed(Exception):
        @property
        def args(self):
            return ([1],)

    error = Fixed()
    parallelize._restore_arguments(error, [(0, "item", 0)], [[1]], {})
    assert error.args == ([1],)


def test_reading_pandas_options_silences_no_thread_s_warnings():
    """``get_option`` warns for a deprecated option. The read ran under a
    process-wide "ignore" filter, which hid every other thread's warnings
    while it lasted; it now warns of nothing and touches no filter."""
    pandas = pytest.importorskip("pandas")
    deprecated = [
        key
        for key in pandas._config.config._deprecated_options
        if key in pandas._config.config._registered_options
    ]
    assert deprecated, "pandas has no deprecated option left to read"
    called = set()

    def watch(frame, event, argument):
        if event == "call":
            called.add(frame.f_code.co_name)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        sys.setprofile(watch)
        try:
            settings = parallelize._library_settings()
        finally:
            sys.setprofile(None)
    assert not called & {"simplefilter", "filterwarnings"}
    assert "pandas" not in settings.get("unreadable", {})
    with pandas.option_context("display.precision", 3):
        assert parallelize._library_settings()["pandas"]["display.precision"] == 3


def test_the_split_s_code_is_named_once_and_apart_for_each_function():
    """A plan is found by a function's code, and code objects that differ
    only in their file are equal: each function's parts keep its own name
    and file. For one function they are made once -- a small function called
    thousands of times spent most of clustrix's time remaking them."""
    plan = parallelize.plan(squares)
    elsewhere = types.FunctionType(
        squares.__code__.replace(co_filename="/elsewhere/other.py"), squares.__globals__
    )
    assert elsewhere.__code__ == squares.__code__

    def files(func):
        split = parallelize.bind(plan, func)
        here = parallelize._RUN_HERE[split.rest]
        assert here.co_name == split.rest.__code__.co_name == "squares"
        assert "clustrix split of" in split.rest.__code__.co_filename
        return here, split.rest.__code__

    first, again, other = files(squares), files(squares), files(elsewhere)
    assert first[0] is again[0] and first[1] is again[1]
    assert first[0].co_filename == __file__
    assert other[0].co_filename == "/elsewhere/other.py"


def test_a_library_class_an_item_names_does_not_import_a_module_that_holds_it(
    tmp_path, monkeypatch
):
    """An enum's ``_member_type_`` is ``object``. An ``object()`` item names
    that class, and it was sent as a reference to the enum's attribute: the
    piece imported the enum's module, which the loop has nothing to do with,
    ran its import's side effects, and was refused for any global of it that
    differed. (In the suite: test_loop_calls, seen by a worker before.)"""
    imported = tmp_path / "imported"
    (tmp_path / "holds_object.py").write_text(
        "import enum, multiprocessing\n"
        "class Shade(enum.Enum):\n"
        "    RED = 1\n"
        "if multiprocessing.parent_process() is not None:\n"
        f"    open({str(imported)!r}, 'a').write('x')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import holds_object

    monkeypatch.setitem(sys.modules, "holds_object", holds_object)
    monkeypatch.setattr(
        parallelize, "_SEEN_MODULES", parallelize._SEEN_MODULES | {"holds_object"}
    )
    assert holds_object.Shade.__dict__["_member_type_"] is object
    values = [Opaque()] + [object() for _ in range(7)]

    with pytest.raises(ValueError, match="diverged"):
        split_run(
            fails_for_the_first_value, values, jobs=3, backend=in_worker_processes
        )

    assert not imported.exists()
