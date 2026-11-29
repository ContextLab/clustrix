"""Loops that a split used to answer differently from a direct call.

Each function here passed the static analysis and the run-time checks of
``clustrix.parallelize`` and came back with a different result, a different
exception, or a crash (pre-release review of 0.2.0: C3, C4, C7, L2-L7). A
fix may make the split exact or refuse it; either way the answer must be the
one a direct call gives, and that is what every test compares.

The chunks run in real worker processes -- ``loop_workers.WorkerPool``, the
pool ``@cluster`` uses locally -- so everything crosses a process boundary
pickled, as it does in use. Nothing is mocked.
"""

import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass

import pytest

from clustrix import parallelize
from clustrix.loop_workers import WorkerPool


@pytest.fixture(scope="module")
def pool():
    with WorkerPool(2) as workers:
        yield workers


def outcome(func, pool, *args, invoke=None):
    """``(how, result)``: "refused", "fallback" (split, then abandoned at run
    time, with the reason) or "split"; the result is the function's answer
    or the exception it raised."""
    plan = parallelize.plan(func)
    if not plan.parallelizable:
        return "refused", plan.explain()
    reasons = []

    def in_workers(body, env, chunks):
        return pool.map(body, [(env, chunk) for chunk in chunks])

    options = {} if invoke is None else {"invoke": invoke}
    try:
        result = parallelize.run(
            plan, func, args, {}, in_workers, 2, on_fallback=reasons.append, **options
        )
    except Exception as error:  # noqa: BLE001 - compared with the direct call
        result = error
    return ("fallback" if reasons else "split"), (result, reasons)


def direct(func, *args):
    try:
        return func(*args)
    except Exception as error:  # noqa: BLE001 - compared with the split
        return error


def same(expected, got):
    if isinstance(expected, Exception):
        return type(got) is type(expected) and got.args == expected.args
    return got == expected


# -- C3: a collected value changed after the write that collected it ---------


def extends_then_changes_the_row(n):
    out = []
    for i in range(n):
        row = [i]
        out.extend(row)
        row.append(99)
    return out


def appends_then_fills_the_row(n):
    out = []
    for i in range(n):
        row = []
        out.append(row)
        row.append(i)
    return out


@pytest.mark.parametrize(
    "func", [extends_then_changes_the_row, appends_then_fills_the_row]
)
def test_a_value_changed_after_it_was_collected_gives_the_direct_answer(func, pool):
    expected = direct(func, 6)

    how, (result, reasons) = outcome(func, pool, 6)

    print(func.__name__, how, result, reasons)
    assert same(expected, result)
    if func is extends_then_changes_the_row:
        # extend took the row's items when it ran; the log holds the row.
        assert how == "fallback"
        assert "after the write that collected it" in reasons[0]


# -- C4: the right-hand side of an assignment is evaluated first --------------


def pops_value_then_key(n):
    out = {}
    for i in range(n):
        row = [i, i + 10]
        out[row.pop()] = row.pop()
    return out


def test_an_item_assignment_evaluates_its_value_before_its_key(pool):
    expected = pops_value_then_key(4)
    assert expected == {0: 10, 1: 11, 2: 12, 3: 13}

    how, (result, reasons) = outcome(pops_value_then_key, pool, 4)

    print(how, result, reasons)
    assert how == "split"
    assert result == expected


# -- C7: a write that raises inside try --------------------------------------


def sets_list_items_under_a_handler(n):
    out = []
    for i in range(n):
        try:
            out[i] = i
        except IndexError:
            out.append(-i)
    return out


def adds_unhashable_rows_under_a_handler(rows):
    seen = set()
    for row in rows:
        try:
            seen.add(row)
        except TypeError:
            pass
    return seen


def totals_under_a_handler(values):
    total = 0
    for value in values:
        try:
            total += value
        except TypeError:
            pass
    return total


def keys_rows_under_a_handler(rows):
    table = {}
    bad = []
    for row in rows:
        try:
            table[row] = str(row)
        except TypeError:
            bad.append(row)
    return table, bad


def test_an_item_set_on_a_list_inside_try_is_not_postponed(pool):
    expected = sets_list_items_under_a_handler(4)
    assert expected == [0, -1, -2, -3]

    how, (result, reasons) = outcome(sets_list_items_under_a_handler, pool, 4)

    print(how, result, reasons)
    assert how == "fallback"
    assert result == expected
    assert "out is a list" in reasons[0]


@pytest.mark.parametrize(
    "func, args",
    [
        (adds_unhashable_rows_under_a_handler, ([1, [2], 3],)),
        (totals_under_a_handler, ([1, None, 2],)),
    ],
    ids=["set.add", "augmented"],
)
def test_a_write_that_raises_for_its_argument_inside_try_is_refused(func, args, pool):
    how, explanation = outcome(func, pool, *args)

    print(explanation)
    assert how == "refused"
    assert "inside try or with by something that can raise" in explanation


def test_a_dict_item_under_try_is_postponed_with_its_key_checked_in_place(pool):
    rows = [1, [2], 3, (4,), {5}]
    expected = keys_rows_under_a_handler(rows)

    how, (result, reasons) = outcome(keys_rows_under_a_handler, pool, rows)

    print(how, result, reasons)
    assert how == "split"
    assert result == expected


# -- L2: torch's process-wide generator ---------------------------------------


def draws_from_torch_in_the_loop(n):
    import torch

    torch.manual_seed(0)
    out = []
    for i in range(n):
        out.append(i + torch.rand(1).item())
    return out


def torch_draw_with_source():
    import torch

    return torch.rand(1).item()


# Compiled from a string, so its source cannot be read and only running it
# shows that it draws from torch's global generator.
exec("def torch_draw():\n    import torch\n    return torch.rand(1).item()\n")


def draws_from_torch_in_a_helper(n):
    out = []
    for i in range(n):
        out.append(i + torch_draw())  # noqa: F821 -- defined by the exec above
    return out


def draws_from_torch_in_a_helper_with_source(n):
    out = []
    for i in range(n):
        out.append(i + torch_draw_with_source())
    return out


def test_torch_s_global_generator_in_the_body_is_refused(pool):
    pytest.importorskip("torch")

    how, explanation = outcome(draws_from_torch_in_the_loop, pool, 4)

    print(explanation)
    assert how == "refused"
    assert "torch.rand() uses a random generator shared" in explanation


def test_torch_s_global_generator_in_a_helper_is_refused_from_its_source(pool):
    """Read from the helper's source before anything runs, with advice for
    torch: a torch.Generator passed as generator=, not NumPy's generator."""
    pytest.importorskip("torch")

    how, explanation = outcome(draws_from_torch_in_a_helper_with_source, pool, 4)

    print(explanation)
    assert how == "refused"
    assert "torch_draw_with_source() calls torch.rand()" in explanation
    assert "torch.Generator().manual_seed(seed + i)" in explanation
    assert "default_rng" not in explanation


def test_torch_s_global_generator_in_a_helper_is_caught_at_run_time(pool):
    torch = pytest.importorskip("torch")
    torch.manual_seed(1)
    expected = draws_from_torch_in_a_helper(4)
    torch.manual_seed(1)

    how, (result, reasons) = outcome(draws_from_torch_in_a_helper, pool, 4)

    print(how, result, reasons)
    assert how == "fallback"
    assert result == expected
    assert "random number generator" in reasons[0]


# -- L3: identity through __slots__ -------------------------------------------


@dataclass(slots=True)
class Slotted:
    rows: list


class Holder:
    __slots__ = ("rows", "__hidden")

    def __init__(self, rows):
        self.rows = rows
        self.__hidden = [rows]


def collects_through_slots(holder):
    out = []
    for i in range(len(holder.rows)):
        out.append(holder.rows[i])
    for row in holder.rows:
        row.append("after")
    return out, all(a is b for a, b in zip(out, holder.rows))


@pytest.mark.parametrize("kind", [Slotted, Holder], ids=["dataclass", "plain"])
def test_an_object_reached_through_a_slot_is_collected_as_itself(kind, pool):
    expected = collects_through_slots(kind([[i] for i in range(4)]))
    assert expected[1] is True

    how, (result, reasons) = outcome(
        collects_through_slots, pool, kind([[i] for i in range(4)])
    )

    print(how, result, reasons)
    assert how == "split"
    assert result == expected


def test_a_slotted_class_defined_in_main_is_collected_as_itself(tmp_path):
    """Pickled by value, such a class is rebuilt in the worker, which may
    keep in ``__dict__`` what the caller's class keeps in a slot."""
    script = tmp_path / "slotted_main.py"
    script.write_text(textwrap.dedent("""
        from clustrix import cluster


        class Holder:
            __slots__ = ("rows",)

            def __init__(self, rows):
                self.rows = rows


        def pick(holder):
            out = []
            for i in range(4):
                out.append(holder.rows[i])
            return [a is b for a, b in zip(out, holder.rows)]


        print("direct", pick(Holder([[i] for i in range(4)])))
        print("cluster", cluster(cores=2)(pick)(Holder([[i] for i in range(4)])))
        """))
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        [os.path.dirname(os.path.dirname(parallelize.__file__))]
        + ([environment["PYTHONPATH"]] if environment.get("PYTHONPATH") else [])
    )
    completed = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=environment,
        timeout=300,
    )
    print(completed.stdout, completed.stderr)
    assert completed.returncode == 0
    assert "direct [True, True, True, True]" in completed.stdout
    assert "cluster [True, True, True, True]" in completed.stdout


# -- L4: NumPy views ----------------------------------------------------------


def collects_rows_of(data):
    rows = []
    for i in range(len(data)):
        rows.append(data[i])
    return rows


def collects_overlapping_views(n):
    import numpy as np

    out = []
    for i in range(n):
        base = np.arange(4.0) + i
        out.append((base[:3], base[1:]))
    out[0][0][2] = -1.0
    return [(a.tolist(), b.tolist()) for a, b in out]


def test_views_of_an_array_handed_in_stay_views(pool):
    np = pytest.importorskip("numpy")
    data_direct = np.arange(12.0).reshape(4, 3)
    expected = collects_rows_of(data_direct)
    data_direct[:] = -1

    data = np.arange(12.0).reshape(4, 3)
    how, (result, reasons) = outcome(collects_rows_of, pool, data)
    data[:] = -1

    print(how, reasons)
    assert how == "fallback"
    assert [r.tolist() for r in result] == [r.tolist() for r in expected]
    assert all(np.shares_memory(r, data) for r in result)


def test_collected_arrays_that_share_memory_still_share_it(pool):
    pytest.importorskip("numpy")
    expected = collects_overlapping_views(3)

    how, (result, reasons) = outcome(collects_overlapping_views, pool, 3)

    print(how, result, reasons)
    assert how == "fallback"
    assert result == expected


def collects_new_arrays(n):
    import numpy as np

    out = []
    for i in range(n):
        out.append(np.arange(6.0).reshape(2, 3) * i)
    return [a.tolist() for a in out]


def test_arrays_made_in_the_loop_are_still_divided(pool):
    pytest.importorskip("numpy")

    how, (result, reasons) = outcome(collects_new_arrays, pool, 4)

    assert how == "split", reasons
    assert result == collects_new_arrays(4)


# -- L5: an iterable whose own Python code produces the items ----------------

SEEN = []


class GrowsWithSeen:
    def __init__(self, n):
        self.n = n

    def __iter__(self):
        for _ in range(self.n):
            yield len(SEEN)


class OldStyle:
    def __init__(self, n):
        self.n = n

    def __getitem__(self, index):
        if index >= self.n:
            raise IndexError(index)
        return len(SEEN)


def loops_over(source, out):
    for x in source:
        out.append(x)
    return list(out)


@pytest.mark.parametrize("kind", [GrowsWithSeen, OldStyle], ids=["iter", "getitem"])
def test_items_produced_by_the_iterable_s_own_code_are_not_listed_first(kind, pool):
    SEEN.clear()
    expected = loops_over(kind(5), SEEN)
    assert expected == [0, 1, 2, 3, 4]
    SEEN.clear()

    how, (result, reasons) = outcome(loops_over, pool, kind(5), SEEN)

    print(how, result, reasons)
    assert how == "fallback"
    assert result == expected


# -- L6: away from here, the error a postponed write raises first -------------


def removes_then_divides(n):
    pool_of = list(range(n))
    for x in range(n):
        pool_of.remove(x if x != 2 else 99)
        if x == 5:
            1 / 0
    return pool_of


def test_a_postponed_write_s_error_comes_first_where_the_work_runs(pool):
    expected = direct(removes_then_divides, 8)
    assert isinstance(expected, ValueError)

    def elsewhere(function, *arguments):
        # The code around the loop runs in another process, as a job does.
        return pool.map(function, [arguments])[0]

    how, (result, reasons) = outcome(removes_then_divides, pool, 8, invoke=elsewhere)

    print(how, repr(result), reasons)
    assert same(expected, result)


# -- L7: a name the code after the loop deletes or augments -------------------


def deletes_what_it_read(xs):
    big = list(range(100))
    out = []
    for x in xs:
        out.append(big[x])
    del big
    return out


def augments_what_it_read(xs):
    scale = 2
    out = []
    for x in xs:
        out.append(x * scale)
    scale += 1
    return out, scale


@pytest.mark.parametrize("func", [deletes_what_it_read, augments_what_it_read])
def test_a_name_deleted_or_augmented_after_the_loop_is_bound_there(func, pool):
    expected = func(list(range(6)))

    how, (result, reasons) = outcome(func, pool, list(range(6)))

    print(how, result, reasons)
    assert how == "split"
    assert result == expected
