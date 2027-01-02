"""``@cluster(parallel=True)`` on this machine: real worker processes.

What comes back is what a direct call gives, in loop order; the mistakes the
documentation says clustrix notices raise the error it says they raise.
"""

import ast
import collections
import contextlib
import io
import itertools
import linecache
import logging
import os
import random
import signal
import subprocess
import sys
import textwrap
import time
import warnings

import cloudpickle
import numpy as np
import pandas as pd
import pytest

from clustrix import LoopError, cluster, loop_workers, parallelize
from clustrix.config import configure

pytestmark = pytest.mark.timeout(300)
log = logging.getLogger("tests.divided")
TABLE = {"n": 0}
GENERATOR = np.random.default_rng(0)


@pytest.fixture(scope="module", autouse=True)
def no_workers_are_left():
    yield
    loop_workers._close_shared_pool()


def outcome(function, *arguments, **keywords):
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        try:
            answer = function(*arguments, **keywords)
        except Exception as error:  # noqa: BLE001 - the outcome of the case
            answer = type(error), str(error)
    return repr(answer), printed.getvalue()


def on(cores, function):
    return cluster(parallel=True, cores=cores)(function)


def same_as_direct(function, make_arguments):
    direct = outcome(function, *make_arguments())
    for cores in (1, 4):
        assert outcome(on(cores, function), *make_arguments()) == direct
    return direct


# -- where the pieces run ------------------------------------------------------


def where(xs):
    out = []
    for x in xs:
        out.append((x, os.getpid()))
    return out


def where_in_company(xs, folder, company=2):
    """``where``, each pass waiting until ``company`` processes have taken one:
    on a busy machine the first worker can be through every pass before the
    others have started."""
    out = []
    for x in xs:
        (folder / str(os.getpid())).touch()
        deadline = time.monotonic() + 60
        while len(list(folder.iterdir())) < company and time.monotonic() < deadline:
            time.sleep(0.01)
        out.append((x, os.getpid()))
    return out


@pytest.mark.parametrize("cores", [1, 3])
def test_each_piece_is_a_run_of_items_in_a_process_of_its_own(cores, tmp_path):
    company = min(cores, os.cpu_count())
    rows = on(cores, where_in_company)(range(7), tmp_path, company)
    assert [x for x, _ in rows] == list(range(7))
    pids = [pid for _, pid in rows]
    # Never this process, one worker included: a loop means one thing.
    assert os.getpid() not in pids
    assert len(set(pids)) == company
    assert [pid for pid, _ in itertools.groupby(pids)] == list(dict.fromkeys(pids))


def inner(xs):
    out = []
    for x in xs:
        out.append((x, os.getpid()))
    return out


marked_inner = cluster(parallel=True, cores=4)(inner)


def calls_a_marked_function(xs):
    out = []
    for x in xs:
        out.append((os.getpid(), marked_inner([x, x + 1])))
    return out


def test_a_marked_function_called_in_a_pass_runs_where_the_pass_runs():
    for here, rows in on(2, calls_a_marked_function)([1, 5]):
        assert {pid for _, pid in rows} == {here} != {os.getpid()}


# -- output, warnings, log -----------------------------------------------------


def prints_and_collects(xs):
    out = []
    print("before")
    for x in xs:
        print("pass", x, end=";")
        if x % 3 == 0:
            print()
        out.append(x)
    print("after")
    return out


@pytest.mark.parametrize("length", range(1, 31))
def test_printed_text_is_in_loop_order(length):
    direct = outcome(prints_and_collects, range(length))
    assert outcome(on(4, prints_and_collects), range(length)) == direct


def warns(xs):
    for x in xs:
        warnings.warn(f"item {x}", RuntimeWarning)
        log.warning("logged %s", x)


def test_warnings_and_log_calls_come_back_in_order(caplog):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        on(3, warns)([1, 2, 3, 4])
    assert [str(w.message) for w in caught] == [f"item {x}" for x in (1, 2, 3, 4)]
    assert {w.category for w in caught} == {RuntimeWarning}
    assert [r.getMessage() for r in caplog.records if r.name == log.name] == [
        f"logged {x}" for x in (1, 2, 3, 4)
    ]


def test_a_warning_filter_that_raises_ends_the_pass_that_warned():
    def f(xs):
        for x in xs:
            print(x)
            warnings.warn(f"item {x}")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        answer, printed = outcome(on(2, f), [1, 2, 3])
    assert "UserWarning" in answer and "item 1" in answer
    assert printed == "1\n"


# -- failures --------------------------------------------------------------------


class Stop(BaseException):
    pass


class NoUsefulReduce(Exception):
    def __init__(self, code, text):
        super().__init__(f"{code}: {text}")
        self.code = code


def divides(xs, into):
    for x in xs:
        print("trying", x)
        into.append(6 // x)


def test_the_first_failing_pass_is_raised_after_the_passes_before_it():
    for cores in (1, 4):
        into, printed = [], io.StringIO()
        with contextlib.redirect_stdout(printed):
            with pytest.raises(ZeroDivisionError) as error:
                on(cores, divides)([1, 2, 0, 3, 0], into)
        assert into == [6, 3]
        assert printed.getvalue() == "trying 1\ntrying 2\ntrying 0\n"
        notes = "".join(getattr(error.value, "__notes__", []))
        shown = notes + str(error.value.__cause__)
        assert "divides" in shown or "__cx_body__" in shown


@pytest.mark.parametrize("kind, arguments", [(NoUsefulReduce, (3, "no")), (Stop, "s")])
def test_an_exception_of_any_class_arrives_as_itself(kind, arguments):
    def f(xs):
        for x in xs:
            if x == 2:
                raise kind(*arguments)
            print(x)

    with pytest.raises(kind) as raised:
        on(2, f)([1, 2, 3])
    assert raised.value.args == kind(*arguments).args
    assert vars(raised.value).get("code") == vars(kind(*arguments)).get("code")


def test_the_cause_of_an_exception_comes_with_it():
    def f(xs):
        for x in xs:
            try:
                {}[x]
            except KeyError as error:
                raise ValueError(f"no {x}") from error

    with pytest.raises(ValueError, match="no 1") as raised:
        on(2, f)([1, 2])
    assert isinstance(raised.value.__cause__, KeyError)


def writes_past_the_end(n):
    out = [0] * 3
    for i in range(n):
        print("pass", i)
        out[i] = i
    return out


def overflows():
    a = np.zeros(8, dtype=np.int8)
    for i in range(8):
        print(i)
        a[i] = i * 50
    return a.tolist()


def test_a_write_that_fails_shows_nothing_of_later_passes():
    answer, printed = same_as_direct(writes_past_the_end, lambda: (6,))
    assert "IndexError" in answer and printed.endswith("pass 3\n")
    same_as_direct(overflows, lambda: ())


def pairs(rows):
    out = []
    for i, (a, b) in enumerate(rows):
        out.append(a + b)
    return out


def test_an_item_that_does_not_unpack_fails_at_its_own_pass():
    same_as_direct(pairs, lambda: ([(1, 2), (3, 4), (5,)],))
    same_as_direct(pairs, lambda: ([(1, 2), (3, "x"), (5,)],))


# -- values arrive as they are -----------------------------------------------------


def sums_big_endian(blocks):
    return [int(np.frombuffer(b, dtype=">i2")[0]) for b in blocks]


def big_endian_out(n):
    blocks = []
    for i in range(n):
        blocks.append(np.array([i], dtype=">i2"))
    return b"".join(b.tobytes() for b in blocks)


def groups_with_a_factory(n):
    made = []

    def factory():
        made.append(len(made))
        return [f"group {len(made)}"]

    table = collections.defaultdict(factory)
    for i in range(n):
        table[i % 3].append(i)
    return dict(table), made


def test_byte_order_and_a_real_defaultdict():
    same_as_direct(
        sums_big_endian, lambda: ([np.array([i], dtype=">i2") for i in range(6)],)
    )
    same_as_direct(big_endian_out, lambda: (6,))
    same_as_direct(groups_with_a_factory, lambda: (7,))


# -- the mistakes clustrix notices ----------------------------------------------


def refused(function, *arguments):
    """The message, which must be the same one with one worker and with three."""
    messages = []
    for cores in (1, 3):
        with pytest.raises(LoopError) as error:
            on(cores, function)(*arguments)
        messages.append(str(error.value))
    assert messages[0] == messages[1]
    assert function.__name__ in messages[0]
    print(messages[0])
    return messages[0]


def keeps_the_last_good(xs):
    out = []
    for x in xs:
        with contextlib.suppress(ValueError):
            value = float(x)
        out.append(value)
    return out


def test_a_value_kept_from_an_earlier_pass():
    assert "`value` has no value in this pass" in refused(
        keeps_the_last_good, ["1", "x", "3", "y", "z", "4"]
    )
    # Every item sets it: nothing is carried.
    assert on(3, keeps_the_last_good)(["1", "2", "3"]) == [1.0, 2.0, 3.0]


def draws(module):
    def numpy_global(xs):
        return [np.random.rand() * x for x in xs]

    def python_global(xs):
        out = []
        for x in xs:
            out.append(random.random() * x)
        return out

    return {"numpy": numpy_global, "random": python_global}[module]


@pytest.mark.parametrize("module", ["numpy", "random"])
def test_a_global_generator_nobody_seeded(module):
    message = refused(draws(module), [1, 2, 3, 4])
    assert "global generator" in message and module in message
    assert "Seed inside the loop" in message


def seeded_in_the_pass(seeds):
    out = []
    for seed in seeds:
        np.random.seed(seed)
        random.seed(seed)
        out.append((np.random.rand(), random.random()))
    return out


def own_generator(seeds):
    return [
        np.random.default_rng(s).normal() + random.Random(s).random() for s in seeds
    ]


def test_a_generator_seeded_or_made_in_the_pass_is_accepted():
    state = random.getstate(), np.random.get_state()
    try:
        same_as_direct(seeded_in_the_pass, lambda: ([3, 1, 4, 1, 5],))
        same_as_direct(own_generator, lambda: ([3, 1, 4, 1, 5],))
    finally:
        random.setstate(state[0])
        np.random.set_state(state[1])


def test_a_worker_is_used_again_after_a_refusal():
    refused(draws("numpy"), [1, 2, 3])
    same_as_direct(seeded_in_the_pass, lambda: ([3, 1, 4],))


def shares_a_generator(xs, rng):
    out = []
    for x in xs:
        out.append(rng.normal() * x)
    return out


def shares_the_module_s_generator(xs):
    out = []
    for x in xs:
        out.append(GENERATOR.normal() * x)
    return out


def test_a_generator_made_before_the_loop():
    for rng in (np.random.default_rng(0), np.random.RandomState(0)):
        message = refused(shares_a_generator, [1, 2, 3], rng)
        assert f"`rng` (a {type(rng).__name__})" in message
    assert "`GENERATOR`" in refused(shares_the_module_s_generator, [1, 2, 3])


def scales_rows_in_place(a):
    out = []
    for row in a:
        row /= row.sum()
        out.append(row.max())
    return out


def scales_an_input(xs, a):
    out = []
    for x in xs:
        view = a[x]
        view *= 2
        out.append(view.sum())
    return out


def appends_to_an_input_through_a_name(xs, seen):
    out = []
    for x in xs:
        alias = seen
        alias.append(x)
        out.append(x)
    return out


def counts_in_a_module_dict(xs):
    out = []
    for x in xs:
        table = TABLE
        table["n"] = table["n"] + 1
        out.append(x)
    return out


def adds_a_column(frames):
    out = []
    for frame in frames:
        frame["b"] = frame["a"] * 2
        out.append(frame["b"].sum())
    return out


def test_an_array_frame_or_container_the_loop_changes():
    a = np.arange(1.0, 7.0).reshape(3, 2)
    assert "ndarray" in refused(scales_rows_in_place, a)
    assert "`a` (a ndarray)" in refused(scales_an_input, [0, 1, 2], a)
    assert np.array_equal(a, np.arange(1.0, 7.0).reshape(3, 2))
    seen = []
    assert "`seen` (a list)" in refused(appends_to_an_input_through_a_name, [1], seen)
    assert seen == []
    assert "`TABLE` (a dict)" in refused(counts_in_a_module_dict, [1, 2])
    assert TABLE == {"n": 0}


def test_changing_what_only_the_loop_holds_is_allowed():
    def f(frame):
        out = []
        for _, group in frame.groupby("k"):
            group["b"] = group["a"] * 2
            out.append(int(group["b"].sum()))
        return out

    same_as_direct(f, lambda: (pd.DataFrame({"k": [0, 1, 0, 1], "a": range(4)}),))
    kept = [pd.DataFrame({"a": [1, 2]}) for _ in range(3)]
    assert "DataFrame" in refused(adds_a_column, kept)


class Model:
    def __init__(self):
        self.fits = 0

    def fit(self, x):
        self.fits += 1
        self.best = x
        return self


def refits(xs, model):
    out = []
    for x in xs:
        out.append(model.fit(x).best)
    return out


def test_another_object_the_loop_changes_is_a_warning_that_says_what_is_lost():
    model = Model()
    with pytest.warns(UserWarning) as caught:
        assert on(2, refits)([4, 5, 6], model) == [4, 5, 6]
    told = [str(w.message) for w in caught if "the loop changed" in str(w.message)]
    assert len(told) == 1  # once a call, not once a piece
    assert "`model` (a Model)" in told[0]
    assert "lost" in told[0] and "inside the loop" in told[0]
    assert model.fits == 0


def test_a_tensor_that_is_part_of_a_graph():
    torch = pytest.importorskip("torch")

    def losses(xs):
        w = torch.ones(2, requires_grad=True)
        out = []
        for x in xs:
            out.append((w * x).sum())
        return torch.stack(out)

    def numbers(xs):
        w = torch.ones(2, requires_grad=True)
        out = []
        for x in xs:
            loss = (w * x).sum()
            out.append((loss.item(), loss.detach()))
        return out

    message = refused(losses, [1.0, 2.0])
    assert "autograd graph" in message and "detach()" in message
    same_as_direct(numbers, lambda: ([1.0, 2.0],))


def test_torch_s_global_generator():
    torch = pytest.importorskip("torch")

    def unseeded(xs):
        return [torch.rand(1).item() * x for x in xs]

    def seeded(xs):
        out = []
        for x in xs:
            torch.manual_seed(x)
            out.append(torch.rand(2).tolist())
        return out

    assert "`torch`" in refused(unseeded, [1, 2])
    same_as_direct(seeded, lambda: ([1, 2, 3],))


def test_what_cannot_be_pickled_is_named(tmp_path):
    def reads(xs, handle):
        return [handle.name + str(x) for x in xs]

    def collects(xs):
        out = []
        for x in xs:
            out.append(i for i in range(x))
        return out

    with open(tmp_path / "f", "w") as handle:
        message = str(pytest.raises(LoopError, on(2, reads), [1, 2], handle).value)
    assert "`handle` (a TextIOWrapper)" in message and "inside the loop" in message
    message = refused(collects, [1, 2])
    assert "generator" in message and "cannot be pickled" in message


# -- the ways of calling ----------------------------------------------------------


def test_an_asynchronous_local_call_is_divided_too():
    configure(cluster_type="local")
    future = cluster(parallel=True, cores=2, async_submit=True)(where)([1, 2, 3])
    rows = future.get_result()
    assert [x for x, _ in rows] == [1, 2, 3]
    assert os.getpid() not in {pid for _, pid in rows}


def test_two_calls_at_once_do_not_mix_their_results():
    from concurrent.futures import ThreadPoolExecutor

    call = on(3, where)
    with ThreadPoolExecutor(4) as threads:
        answers = list(threads.map(call, [range(n, n + 6) for n in range(4)]))
    for n, rows in enumerate(answers):
        assert [x for x, _ in rows] == list(range(n, n + 6))


def test_a_call_from_the_caller_s_iterable_or_a_recursive_call():
    def f(depth):
        out = []
        for x in range(depth):
            out.append(x)
        return out + (call(depth - 1) if depth > 1 else [])

    call = on(2, f)
    assert call(3) == [0, 1, 2, 0, 1, 0]


def burns(n):
    out = []
    for i in range(n):
        total = 0
        for k in range(6_000_000):
            total += k % (i + 2)
        out.append(total)
    return out


@pytest.mark.skipif((os.cpu_count() or 1) < 4, reason="needs four CPUs")
def test_a_cpu_bound_loop_is_faster_with_more_workers():
    on(4, where)(range(4))  # the workers are running
    # Five tries: on a busy machine the workers may get no more of the CPUs than
    # one process does, and a single comparison then says nothing about them.
    for _ in range(5):
        started = time.perf_counter()
        direct = burns(4)
        alone = time.perf_counter() - started
        started = time.perf_counter()
        assert on(4, burns)(4) == direct
        together = time.perf_counter() - started
        print(f"direct {alone:.2f}s, four workers {together:.2f}s")
        if together < alone * 0.75:
            return
    pytest.fail("four workers were never a quarter faster than one process")


def test_cores_minus_one_and_more_cores_than_cpus(tmp_path):
    cpus = loop_workers.available_cpus()
    for cores in (-1, cpus * 3):
        folder = tmp_path / str(cores)
        folder.mkdir()
        if cpus == 1:
            (folder / "nobody").touch()
        loop = on(cores, where_in_company)
        pids = {pid for _, pid in loop(range(cpus * 2), folder)}
        assert 1 < len(pids) <= cpus or cpus == 1


class Scaler:
    factor = 3

    @cluster(parallel=True, cores=2)
    def scaled(self, xs, *more, add=1, **named):
        out = []
        for x in [*xs, *more]:
            out.append((x * self.factor + add, sorted(named)))
        return out


def test_a_method_and_every_kind_of_argument():
    assert Scaler().scaled([1], 2, b=0, a=0) == [(4, ["a", "b"]), (7, ["a", "b"])]
    assert Scaler().scaled([1], add=5) == [(8, [])]


def reads_its_surroundings(xs):
    out = []
    for x in xs:
        out.append((os.getcwd(), os.environ.get("CX_SEEN"), SETTING["value"]))
    return out


SETTING = {"value": 1}


def test_a_pass_sees_the_directory_environment_and_globals_of_this_call(
    tmp_path, monkeypatch
):
    call = on(2, reads_its_surroundings)
    first = call([1, 2])
    assert {value for _, _, value in first} == {1}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CX_SEEN", "yes")
    monkeypatch.setitem(SETTING, "value", 2)
    assert call([1, 2]) == [(os.getcwd(), "yes", 2)] * 2


@pytest.mark.skipif(os.name == "nt", reason="sends SIGINT to a process group")
def test_ctrl_c_ends_the_call_and_its_workers(tmp_path):
    script = tmp_path / "driver.py"
    script.write_text(textwrap.dedent("""
        import os, sys, time
        from clustrix import cluster

        MARKS = sys.argv[1]  # a worker has an argv of its own

        @cluster(parallel=True, cores=2)
        def f(n):
            for i in range(n):
                open(f"{MARKS}/{i}_{os.getpid()}", "w").close()
                time.sleep(20)

        try:
            f(4)
        except KeyboardInterrupt:
            print("interrupted", flush=True)
        """))
    marks = tmp_path / "marks"
    marks.mkdir()
    driver = subprocess.Popen(
        [sys.executable, str(script), str(marks)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 60
        while len(os.listdir(marks)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        started = time.monotonic()
        os.killpg(driver.pid, signal.SIGINT)
        printed, _ = driver.communicate(timeout=15)
        print(f"ended {time.monotonic() - started:.2f}s after Ctrl-C")
        assert printed == "interrupted\n"
        assert len(os.listdir(marks)) == 2
        workers = [name.split("_")[1] for name in os.listdir(marks)]
        shown = ["ps", "-o", "stat=", "-p", ",".join(workers)]
        while time.monotonic() - started < 20:
            left = subprocess.run(shown, capture_output=True, text=True).stdout
            if not left.replace("Z", "").strip():
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"workers are still running: {left}")
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(driver.pid, signal.SIGKILL)


class Token(str):
    """Text that carries more than itself."""


class Quiet(UserWarning):
    extra = "carried by the class"


class Quieter(Quiet):
    pass


def warns_of_a_class_of_its_own(xs):
    for x in xs:
        warnings.warn("own", Quieter)
        warnings.warn("other", UserWarning)


def test_the_caller_s_filters_hold_in_a_pass_and_only_names_are_sent():
    action = Token("ignore")
    action.extra = "carried by the text"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warnings.filters.insert(0, (action, None, Quiet, None, 0))
        sent = cloudpickle.dumps(parallelize._caller_filters())
        on(2, warns_of_a_class_of_its_own)([1, 2, 3])
    assert [str(w.message) for w in caught] == ["other"] * 3
    assert b"carried by" not in sent and b"Quiet" in sent


def diverges(xs):
    out = []
    for x in xs:
        if x == 70:
            raise ValueError("diverged")
        out.append(x)
    return out


def test_the_error_names_the_pass_and_the_file_but_not_the_item():
    """Someone running a sweep has to know which setting failed."""
    with pytest.raises(ValueError, match="diverged") as raised:
        on(3, diverges)([10 * i for i in range(12)])
    note = "\n".join(raised.value.__notes__)
    line = diverges.__code__.co_firstlineno + 2
    assert f"pass 8 of 12 of the loop at line {line}" in note
    assert f'File "{__file__}", line {line + 2}, in diverges' in note
    assert "70" not in note.split("traceback:")[0]


def test_what_carries_the_pieces_is_run_to_its_end():
    """It reports what the jobs cost, and removes their files, after the last."""
    finished = []

    def carry(function, argument_lists):
        yield from parallelize.run_here(function, argument_lists)
        finished.append(True)

    assert parallelize.plan(diverges).run(([1, 2, 3],), {}, 2, carry) == [1, 2, 3]
    assert finished == [True]


def set_on_one_branch_and_read_on_the_same(xs):
    out = []
    for x in xs:
        if x % 2:
            half = x // 2
        if x % 2:
            out.append(half)
    return out


def test_a_name_that_only_some_passes_set_is_not_refused():
    """Whether it has a value when it is read depends on the items."""
    assert on(2, set_on_one_branch_and_read_on_the_same)(range(7)) == [0, 1, 2]


def test_a_local_division_is_logged_at_info(caplog):
    with caplog.at_level("INFO", logger="clustrix.decorator"):
        on(3, diverges)([1, 2, 3, 4])
    assert "diverges: running its loop as 3 pieces" in caplog.text


def test_a_message_says_notebook_cell_and_not_its_temporary_file():
    source = "def f(xs):\n    for x in xs:\n        break\n"
    name = "/tmp/ipykernel_12/345.py"
    linecache.cache[name] = (len(source), None, source.splitlines(True), name)
    space = {}
    exec(compile(source, name, "exec"), space)
    with pytest.raises(LoopError, match=r"f \(a notebook cell\): line 3"):
        cluster(parallel=True)(space["f"])


def test_planning_does_not_copy_a_tree_another_tool_linked_to():
    """IPython's traceback display sets ``parent`` on every node it reads.

    ``ast.parse`` shares its ``Load`` and ``Store`` objects among all trees
    (before Python 3.13 or so), so a copy of one statement would follow the
    link and copy a whole foreign module.
    """

    class Heavy:
        def __deepcopy__(self, memo):
            raise AssertionError("copied what another tool attached to a node")

    tree = ast.parse("a = b")
    nodes = [tree.body[0].value.ctx, tree.body[0].targets[0].ctx]
    for node in nodes:
        node.parent = Heavy()
    try:
        assert on(2, diverges)([1, 2, 3]) == diverges([1, 2, 3])
    finally:
        for node in nodes:
            del node.parent


def a_name_set_and_read_in_one_case(xs):
    out = []
    for x in xs:
        match x % 2:
            case 0:
                half = x // 2
                out.append(half)
            case _:
                out.append(-x)
    return out


def unreachable_code_after_continue(xs):
    out = []
    for x in xs:
        if x:
            out.append(x)
            continue
            print(x)
        out.append(-1)
    return out


def a_helper_with_a_total_of_its_own(xs):
    total = 0
    for x in xs:

        def triangle(n):
            total = 0
            for i in range(n):
                total += i
            return total

        total += triangle(x)
    return total


@pytest.mark.parametrize(
    "function",
    [
        a_name_set_and_read_in_one_case,
        unreachable_code_after_continue,
        a_helper_with_a_total_of_its_own,
    ],
)
def test_names_are_followed_through_these_statements(function):
    assert on(2, function)([0, 1, 2, 3, 4]) == function([0, 1, 2, 3, 4])


def a_name_that_may_have_no_value(xs, scaled):
    if scaled:
        scale = 2
    out = []
    for x in xs:
        out.append(x * scale)
    return out


def test_a_name_with_no_value_before_the_loop_has_none_in_a_pass():
    assert on(2, a_name_that_may_have_no_value)([1, 2, 3], True) == [2, 4, 6]
    with pytest.raises(NameError, match="scale"):
        on(2, a_name_that_may_have_no_value)([1, 2, 3], False)


def only_warns(xs):
    for x in xs:
        warnings.warn("careful", UserWarning)


def catches_its_warning(xs):
    out = []
    for x in xs:
        try:
            warnings.warn("careful", UserWarning)
            out.append("warned")
        except UserWarning:
            out.append("raised")
    return out


def test_the_caller_s_default_action_holds_in_a_pass(monkeypatch):
    with warnings.catch_warnings():
        warnings.resetwarnings()
        monkeypatch.setattr(warnings, "defaultaction", "error")
        assert on(2, catches_its_warning)([1, 2]) == ["raised"] * 2


def test_explain_says_when_a_loop_collects_nothing():
    assert "nothing but what is printed" in parallelize.explain(only_warns)
