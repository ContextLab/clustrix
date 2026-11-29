"""The overlap witness: piece k runs piece k+1's first item once more after
its own, and the caller compares what that iteration wrote with what it
wrote as the first of its own piece.

Each loop here counts somewhere no state digest reads (``_witness_model``).
Divided, every piece counted from zero, and before the witness the answer
came back ``[1, 2, 1, 2, ...]`` with nothing said. Now the witness sees
that iteration 3 gives 3 after iterations 1-2 and 1 on its own, and the
loop runs again in order. Real workers (``@cluster(cores=4)``), real
modules; each test prints the log.
"""

import logging
import sys
import time

import pytest

import _witness_model as model
from clustrix import cluster, parallelize
from clustrix.loop_workers import available_cpus

needs_two_cpus = pytest.mark.skipif(
    available_cpus() < 2, reason="a divided loop needs two CPUs to run in pieces"
)


@pytest.fixture(autouse=True)
def fresh_model():
    model.reset()
    yield
    model.reset()


def counts_through_a_cache(xs):
    out = []
    for x in xs:
        out.append(model.through_a_cache(x))
    return out


def counts_through_sys_modules(xs):
    out = []
    for x in xs:
        out.append(model.through_sys_modules(x))
    return out


def counts_through_a_frame(xs):
    out = []
    for x in xs:
        out.append(model.through_a_frame(x))
    return out


def counts_through_a_logger(xs):
    out = []
    for x in xs:
        out.append(model.through_a_logger(x))
    return out


def counts_through_a_context_variable(xs):
    out = []
    for x in xs:
        out.append(model.through_a_context_variable(x))
    return out


def counts_through_a_cached_property(xs):
    out = []
    for x in xs:
        out.append(model.through_a_cached_property(x))
    return out


def counts_through_a_cached_method(xs):
    out = []
    for x in xs:
        out.append(model.through_a_cached_method(x))
    return out


LOOPS = [
    counts_through_a_cache,
    counts_through_sys_modules,
    counts_through_a_frame,
    counts_through_a_logger,
    counts_through_a_context_variable,
    counts_through_a_cached_property,
    counts_through_a_cached_method,
]


@needs_two_cpus
@pytest.mark.parametrize("loop", LOOPS, ids=lambda f: f.__name__)
def test_a_count_no_digest_reads_is_not_lost_in_the_pieces(loop, caplog):
    xs = list(range(8))
    expected = loop(xs)
    model.reset()
    assert expected == list(range(2, 10)) or expected == list(range(1, 9)), expected

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(loop)(xs)
    print(caplog.text)

    assert result == expected
    # Run in order: refused from its source (``BOX.seen.append`` writes to
    # a global), or found out after the pieces ran.
    assert "not split" in caplog.text or "has no effect here" in caplog.text


def counts_through_a_cache_into_a_dict(xs):
    out = {}
    for x in xs:
        out[x] = model.through_a_cache(x)
    return sorted(out.items())


@needs_two_cpus
def test_the_witness_names_the_iteration_it_ran_again(caplog):
    xs = list(range(8))
    expected = counts_through_a_cache_into_a_dict(xs)
    model.reset()

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=4)(counts_through_a_cache_into_a_dict)(xs)
    print(caplog.text)

    assert result == expected
    assert (
        "iteration 3 gave a different result when run again after iterations "
        "1-2 in their process than it did as the first of its own piece"
    ) in caplog.text


def squares_printing(xs):
    out = []
    for x in xs:
        print(f"square of {x}")
        out.append(model.pure(x))
    return out


@needs_two_cpus
def test_a_loop_whose_iterations_are_independent_is_divided_and_prints_once(capfd):
    """The witness's iteration is silenced: what the loop prints is shown
    once, as a direct call shows it."""
    xs = list(range(8))
    result = cluster(cores=4)(squares_printing)(xs)
    out, _err = capfd.readouterr()
    print(out)

    assert result == [x * x for x in xs]
    assert out.splitlines() == [f"square of {x}" for x in xs]


def writes_a_line_each(path, xs):
    out = []
    for x in xs:
        with open(path, "a") as handle:
            handle.write(f"{x}\n")
        out.append(model.pure(x))
    return out


@needs_two_cpus
def test_a_loop_that_writes_a_file_is_not_run_again_by_the_witness(tmp_path):
    path = tmp_path / "lines.txt"
    xs = list(range(8))

    result = cluster(cores=4)(writes_a_line_each)(str(path), xs)

    assert result == [x * x for x in xs]
    assert sorted(path.read_text().split()) == [str(x) for x in xs], "each once"


def test_the_witness_table_leaves_out_pieces_that_cannot_be_told_apart():
    digest = repr
    chunks = [[1, 2], [3, 4], [1, 9], [5]]

    table = parallelize._witness_table(chunks, digest)

    # Pieces 0 and 2 both have length 2 and first item 1: neither is told
    # which next item is its own. Piece 1 is.
    assert table == [(2, "3", [1, 9][0])]


def slow_squares(xs):
    out = []
    for x in xs:
        time.sleep(0.05)
        out.append(model.pure(x))
    return out


@needs_two_cpus
def test_what_the_witness_costs_is_one_iteration_a_piece():
    """Each piece runs one iteration more than its own. With 4 pieces of 8
    iterations each, a call takes about 9/8 of what it took before."""
    if available_cpus() < 4:
        pytest.skip("needs four CPUs to time four pieces side by side")
    xs = list(range(32))
    divided = cluster(cores=4)(slow_squares)
    divided(xs)  # starts the workers
    started = time.perf_counter()
    result = divided(xs)
    seconds = time.perf_counter() - started
    print(f"divided: {seconds:.3f}s; one piece's iterations: {8 * 0.05:.3f}s")

    assert result == [x * x for x in xs]
    assert seconds < 8 * 0.05 * 2, "about 9 iterations a piece, not twice 8"
    assert seconds > 9 * 0.05, "the witness's iteration ran"


@needs_two_cpus
def test_a_loop_of_one_item_runs_here_and_leaves_what_it_changed_here():
    """One item is one piece, with no piece after it to witness. Sent to a
    worker, it set the worker's ``FRAMES`` through a frame, and the
    caller's stayed 0 (composed differential cases, ``frame_lookup`` with
    one item). A loop of one item gains nothing from a worker; it runs in
    the caller."""
    result = cluster(cores=4)(counts_through_a_frame)([0])

    assert result == [1]
    assert model.FRAMES == 1, "the caller's module, as a direct call leaves it"
