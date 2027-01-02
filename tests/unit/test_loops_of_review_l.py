"""Loops that the check of the fixes of review K found to differ.

Each is run as it is and divided, and the two are compared; or it breaks a rule,
and has to be refused.
"""

import asyncio
import contextlib
import decimal
import functools
import inspect
import os
import random
import subprocess
import sys
import tempfile
import threading
import warnings

import numpy as np
import pandas as pd
import pytest

import clustrix.loop_workers
from clustrix import cluster
from clustrix.async_executor_simple import AsyncJobResult
from clustrix.config import configure, get_config
from tests.unit.loop_outcomes import refused, same


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    configure(cluster_type="local", cluster_host=None)
    for name in clustrix.loop_workers.THREAD_COUNT_VARIABLES:
        monkeypatch.setenv(name, "1")


@pytest.fixture(autouse=True, scope="module")
def no_workers_left():
    yield
    clustrix.loop_workers._close_shared_pool()


# --------------------------------------------------------------------------
# An open file is read through the caller's own handle
# --------------------------------------------------------------------------


def first_line(file):
    out = []
    for i in range(3):
        file.seek(0)
        out.append(file.readline())
        file.seek(0)
    return out


def rest_of(file):
    """From where the caller is in the file."""
    out = []
    for i in range(2):
        place = file.tell()
        out.append((i, file.read(1), file.readline(), file.readlines()))
        file.seek(place)
    return out


def in_both_ways(function, make):
    """What ``function`` gives of the file that ``make`` opens, and where the
    file is afterwards, in an ordinary call and in divided ones."""
    found = []
    for call in (
        function,
        cluster(parallel=True, cores=1)(function),
        cluster(parallel=True, cores=2)(function),
    ):
        with make() as file:
            place = file.tell()
            result = call(file)
            assert file.tell() == place
            size = os.fstat(file.fileno()).st_size
            found.append((result, file.readlines(), size))
    assert found[0] == found[1] == found[2]
    return found[0][0]


def test_a_name_that_is_another_file_s_by_now(tmp_path, monkeypatch):
    for folder, text in (("left", "red\n"), ("right", "blue\n")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "sample").write_text(text)

    def opened():
        monkeypatch.chdir(tmp_path / "left")
        file = open("sample")
        monkeypatch.chdir(tmp_path / "right")
        return file

    assert in_both_ways(first_line, opened) == ["red\n"] * 3


def test_a_file_that_was_replaced(tmp_path):
    path = tmp_path / "sample"

    def opened():
        path.write_text("old\n")
        file = open(path)
        (tmp_path / "other").write_text("new\n")
        os.replace(tmp_path / "other", path)
        return file

    if sys.platform != "win32":  # where an open file cannot be replaced
        assert in_both_ways(first_line, opened) == ["old\n"] * 3


def test_a_file_opened_by_its_descriptor(tmp_path):
    path = tmp_path / "sample"
    path.write_text("ok\nand\nmore\n")
    for function in (first_line, rest_of):
        in_both_ways(function, lambda: os.fdopen(os.open(path, os.O_RDONLY), "r"))


def test_a_temporary_file_and_what_is_not_written_yet():
    def written():
        file = tempfile.TemporaryFile("w+", encoding="utf-8", newline="\n")
        file.write("one\ntwo\nthree\n")
        file.seek(4)
        return file

    assert in_both_ways(rest_of, written)[0] == (0, "t", "wo\n", ["three\n"])


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "latin-1"])
@pytest.mark.parametrize("newline", [None, "", "\n", "\r", "\r\n"])
def test_what_ends_a_line_of_a_file(tmp_path, newline, encoding):
    path = tmp_path / "lines"
    for text in (
        "red\rblue\r",
        "red\nblue\n",
        "red\r\nblue\r\n",
        "r\u00e9d\rblue\nand\r\ngreen",
        "one line",
        "",
    ):
        path.write_bytes(text.encode(encoding))
        for lines_before in (0, 1):

            def opened():
                file = open(path, newline=newline, encoding=encoding)
                for _ in range(lines_before):
                    file.readline()
                return file

            in_both_ways(first_line, opened) if not lines_before else None
            in_both_ways(rest_of, opened)


def places_and_ends(file, n, second):
    out = []
    for i in range(n):
        file.seek(second)
        file.readline()
        out.append((file.tell(), file.newlines))
        file.seek(second)
    return out


@pytest.mark.parametrize("newline", [None, "", "\n", "\r", "\r\n"])
@pytest.mark.parametrize("data", [b"a\rb\r", b"a\nb\n", b"a\r\nb\r\n"])
def test_a_place_in_a_file_is_one_in_the_caller_s(tmp_path, data, newline):
    (tmp_path / "lines").write_bytes(data)
    with open(tmp_path / "lines", newline=newline) as file:
        divided = cluster(parallel=True, cores=2)(places_and_ends)(
            file, 2, len(data) // 2
        )
        assert divided == places_and_ends(file, 2, len(data) // 2)
        file.seek(divided[0][0])


def files_as_items_and_results(folder):
    out = []
    for file in [open(folder / "a"), open(folder / "b", newline="")]:
        file.readline()
        out.append((file.name, file.mode, file))
    return [(name, mode, file.read(), file.close()) for name, mode, file in out]


def test_files_as_items_and_results(tmp_path):
    (tmp_path / "a").write_bytes(b"one\r\ntwo\r\n")
    (tmp_path / "b").write_bytes(b"three\r\nfour\r\n")
    assert "four\\r\\n" in repr(same(files_as_items_and_results, lambda: (tmp_path,)))


def test_a_file_that_the_caller_is_going_through(tmp_path):
    path = tmp_path / "sample"
    path.write_text("one\ntwo\nthree\n")
    with open(path) as file:
        assert next(file) == "one\n"
        refused(first_line, file, match="cannot be")
        assert next(file) == "two\n"


def test_a_file_that_cannot_be_decoded_keeps_its_place(tmp_path):
    path = tmp_path / "sample"
    path.write_bytes(b"one\ntwo\n\xff\n")
    with open(path, encoding="ascii") as file:
        refused(first_line, file, match="cannot be")


# --------------------------------------------------------------------------
# Tensors whose rows are one row
# --------------------------------------------------------------------------


def layouts():
    torch = pytest.importorskip("torch")
    base = torch.arange(24)
    return [
        base[::3].expand(4, -1),
        base[::3].expand(4, -1).t(),
        base.reshape(4, 6)[:, ::2].unsqueeze(1).expand(4, 3, 3),
        base.reshape(4, 6).t()[::2].unsqueeze(-1).expand(3, 4, 2),
        base[::5].expand(1, -1),
        base[4:5].expand(3),
        base[::3][:0].expand(4, 0),
        torch.complex(base[::3].float(), base[1::3].float()).conj().expand(2, -1),
        base.double()[::3].expand(4, -1).requires_grad_(False),
    ]


def captured(tensors):
    out = []
    for i in range(2):
        out.append([(tuple(t.shape), t.tolist()) for t in tensors])
    return out


def yielded(tensors):
    out = []
    for tensor in (tensor for tensor in tensors):
        out.append((tensor.sum().item(), tensor.contiguous().view(-1).tolist()))
    return out


def collected(tensors):
    out = []
    for i in range(len(tensors)):
        out.append(tensors[i])
    return [(tuple(t.shape), t.tolist()) for t in out]


@pytest.mark.parametrize("function", [captured, yielded, collected])
def test_an_expanded_tensor_with_gaps(function):
    assert type(same(function, lambda: (layouts(),))) is list


def test_an_expanded_tensor_is_still_one_row():
    torch = pytest.importorskip("torch")

    def strides(tensor):
        return [(i, tensor.stride()) for i in range(2)]

    tensor = torch.arange(6)[::3].expand(4, -1)
    found = cluster(parallel=True, cores=1)(strides)(tensor)
    assert [stride[0] for _, stride in found] == [0, 0]


# --------------------------------------------------------------------------
# A function that is only marked ``@cluster()``
# --------------------------------------------------------------------------


def gen(x):
    yield x


async def agen(x):
    yield x


@pytest.mark.parametrize("function", [gen, agen])
def test_a_generator_function_checks_its_arguments_when_called(function):
    for given, named in (((), {}), ((1, 2), {}), ((1,), {"y": 2})):
        for call in (function, cluster()(function)):
            with pytest.raises(TypeError, match="argument"):
                call(*given, **named)


async def all_of(made):
    return [item async for item in made]


@pytest.mark.parametrize("by", ["the configuration", "the decorator"])
def test_a_generator_function_can_be_submitted(by):
    kept = get_config().async_submit
    jobs = []
    try:
        configure(async_submit=by == "the configuration")
        for function in (gen, agen):
            mark = cluster(async_submit=None if by == "the configuration" else True)
            jobs.append(mark(function)(2))
    finally:
        configure(async_submit=kept)
    assert [type(job) for job in jobs] == [AsyncJobResult] * 2
    assert list(jobs[0].get_result()) == [2]
    assert asyncio.run(all_of(jobs[1].get_result())) == [2]


def test_a_generator_function_gives_a_generator():
    assert inspect.isgenerator(cluster()(gen)(2))
    assert inspect.isasyncgen(cluster()(agen)(2))
    with contextlib.contextmanager(cluster()(gen))(3) as given:
        assert given == 3


# --------------------------------------------------------------------------
# What holds the functions of a global generator
# --------------------------------------------------------------------------

OPERATIONS = (random.seed, random.random)


def seeded_from_a_tuple(n):
    operations = (random.seed, random.random)
    out = []
    for i in range(n):
        operations[0](i)
        out.append(operations[1]())
    return out


def seeded_from_a_global_tuple(n):
    out = []
    for i in range(n):
        OPERATIONS[0](i)
        out.append(OPERATIONS[1]())
    return out


def seeded_from_a_dict(n):
    operations = {"s": np.random.seed, "r": np.random.random}
    out = []
    for i in range(n):
        operations["s"](i)
        out.append(operations["r"]())
    return out


def seeded_from_a_list_in_a_dict(n):
    operations = {"all": [np.random.seed, np.random.normal, random.seed, random.gauss]}
    out = []
    for i in range(n):
        seed, draw, seed_too, draw_too = operations["all"]
        seed(i)
        seed_too(i)
        out.append((draw(), draw_too(0, 1)))
    return out


@pytest.mark.parametrize(
    "function",
    [
        seeded_from_a_tuple,
        seeded_from_a_global_tuple,
        seeded_from_a_dict,
        seeded_from_a_list_in_a_dict,
    ],
)
def test_the_functions_of_a_global_generator_in_a_container(function):
    assert len(same(function)) == 5


def drawn_from_a_tuple(n):
    operations = (random.seed, random.random)
    out = []
    for i in range(n):
        out.append(operations[1]())
    return out


def drawn_from_a_dict(n):
    operations = {"s": np.random.seed, "r": np.random.random}
    out = []
    for i in range(n):
        out.append(operations["r"]())
    return out


@pytest.mark.parametrize("function", [drawn_from_a_tuple, drawn_from_a_dict])
def test_drawing_through_a_container_without_seeding(function):
    refused(function, 3, match="draws random numbers from the global generator")


# --------------------------------------------------------------------------
# What a statement writes
# --------------------------------------------------------------------------


def a_row_of_scalars(n):
    a = np.empty((n, 5), object)
    for i in range(n):
        v = [np.float64(i), i + 1, np.str_("x"), np.datetime64("2020"), 1.5]
        a[i, :] = v
        v.clear()
    return a.tolist()


def a_row_of_decimals(n):
    a = np.empty((n, 2), object)
    for i in range(n):
        v = [decimal.Decimal(i), np.bool_(i)]
        a[i] = v
        v[0] = 0
    return a.tolist()


@pytest.mark.parametrize("function", [a_row_of_scalars, a_row_of_decimals])
def test_a_row_of_an_object_array(function):
    assert len(same(function)) == 5


class View:
    """Cannot be added to a list, which then takes its elements."""

    def __init__(self, values):
        self.values = values

    def __iter__(self):
        return iter(self.values)

    def __radd__(self, left):
        return NotImplemented


class Adds(View):
    def __radd__(self, left):
        return [*left, "added", *self.values]


def extended(n, kind):
    out = []
    for i in range(n):
        a = [i]
        out += kind(a)
    return out


class Takes(View):
    """Each addition takes another of its values."""

    def __init__(self, values):
        self.values = iter([*values, "second"])

    def __radd__(self, left):
        return left + [next(self.values)]


@pytest.mark.parametrize("kind", [View, Adds, Takes, np.array, pd.Series])
def test_adding_to_a_list(kind):
    same(extended, lambda: (1 if kind is np.array or kind is pd.Series else 3, kind))


def extended_and_cleared(n):
    out = []
    for i in range(n):
        a = [i]
        out += View(a)
        a.clear()
    return out


def test_what_may_add_itself_is_not_changed_afterwards():
    """Only calling ``__radd__`` would tell whether the list takes the elements,
    and a call may have effects. So the loop is refused, as it was before."""
    assert extended_and_cleared(3) == [0, 1, 2]
    refused(extended_and_cleared, 3, match="changes\\s+afterwards")


class Counted:
    """Gives how many times it was gone through."""

    def __init__(self):
        self.count = 0

    def __iter__(self):
        self.count += 1
        return iter([self.count])


def put_in_slices(n):
    out = []
    for i in range(n):
        out[i:i] = Counted()
    return out


def put_numbers_in_slices(n):
    out = []
    for i in range(n):
        try:
            out[i:i] = object()
        except TypeError as error:
            out[i:i] = [str(error)]
    return out


@pytest.mark.parametrize("function", [put_in_slices, put_numbers_in_slices])
def test_a_slice_goes_through_the_value_once(function):
    assert len(same(function)) == 5


def writes_then_changes_then_fails():
    a = pd.DataFrame({"p": [0.0], "q": [0.0]})
    for i in range(1):
        v = {"p": i, "q": [i]}
        a.loc[i] = v
        del v["p"]
        raise ValueError("later")


def test_a_pass_that_changes_what_it_wrote_and_fails():
    """The write is made in the caller, where its own error would be another."""
    with pytest.raises(ValueError, match="inhomogeneous"):
        writes_then_changes_then_fails()
    refused(writes_then_changes_then_fails, match="changes afterwards")


@functools.lru_cache(4)
def score(x):
    return 2 * x


score.lock = threading.Lock()  # which stays here


def keyed_by_a_cached_function(n):
    d = {}
    for i in range(n):
        d[score] = score(i)
    return len(d), d.get(score, "missing")


def cached_functions(n):
    out = []
    for f in (score for i in range(n)):
        out.append((f, f(3)))
    return [(f is score, value) for f, value in out]


@pytest.mark.parametrize("function", [keyed_by_a_cached_function, cached_functions])
def test_a_cached_function_stays_the_caller_s(function):
    score.cache_clear()
    assert "missing" not in repr(same(function))


# --------------------------------------------------------------------------
# Warnings, and the output streams
# --------------------------------------------------------------------------


def warns_in_a_context(action):
    for i in range(4):
        with warnings.catch_warnings():
            warnings.simplefilter(action)
            warnings.warn("low power")


def warns_twice_in_a_context(action):
    for i in range(4):
        with warnings.catch_warnings():
            warnings.simplefilter(action)
            for _ in range(2):
                warnings.warn("low power")


@pytest.mark.parametrize("function", [warns_in_a_context, warns_twice_in_a_context])
@pytest.mark.parametrize("outer", ["default", "once", "always", "ignore", "module"])
@pytest.mark.parametrize("inner", ["default", "always", "ignore", "module"])
def test_a_filter_that_is_set_again(function, outer, inner):
    shown = []
    for call in (
        function,
        *(cluster(parallel=True, cores=c)(function) for c in (1, 2)),
    ):
        with warnings.catch_warnings(record=True) as messages:
            warnings.simplefilter(outer)
            call(inner)
        shown.append([str(m.message) for m in messages])
    assert shown[0] == shown[1] == shown[2]


STREAMS = """
import sys

@mark
def looked_at():
    out = []
    for i in range(3):
        for stream in (sys.stdout, sys.stderr):
            out.append((stream.name, stream.seekable(), stream.buffer.seekable()))
            for options in (
                {"encoding": "no-such-codec"},
                {"newline": "x"},
                {"encoding": 5},
                {"nothing": 5},
            ):
                try:
                    stream.reconfigure(**options)
                except (LookupError, ValueError, TypeError) as error:
                    out.append((i, str(error)))
            stream.reconfigure(errors="replace", line_buffering=True)
    return out

print(looked_at())
"""


@pytest.mark.parametrize("to_a_file", [True, False])
def test_the_streams_of_a_pass(tmp_path, to_a_file):
    shown = []
    for mark in (
        "def mark(function): return function\n",
        "from clustrix import cluster; mark = cluster(parallel=True, cores=2)\n",
    ):
        script = tmp_path / "script.py"
        script.write_text(mark + STREAMS)
        command = [sys.executable, "-u", str(script)]
        if to_a_file:
            with open(tmp_path / "out", "w") as out, open(tmp_path / "err", "w") as err:
                subprocess.run(command, stdout=out, stderr=err, check=True)
            shown.append((tmp_path / "out").read_text())
        else:
            done = subprocess.run(command, capture_output=True, text=True, check=True)
            shown.append(done.stdout)
    assert shown[1] == shown[0]
    assert "'<stdout>'" in shown[0] and "no-such-codec" in shown[0]


# --------------------------------------------------------------------------
# clustrix's own settings
# --------------------------------------------------------------------------


def memory_in_the_passes(start, go):
    start.set()
    assert go.wait(30)
    return [get_config().default_memory for i in range(3)]


def memory_set_before_the_loop():
    configure(default_memory="5GB")
    return [get_config().default_memory for i in range(3)]


def test_the_configuration_is_that_of_the_submission():
    kept = get_config().default_memory
    start, go = threading.Event(), threading.Event()
    try:
        configure(default_memory="2GB")
        marked = cluster(parallel=True, cores=2, async_submit=True)
        job = marked(memory_in_the_passes)(start, go)
        assert start.wait(30)
        configure(default_memory="3GB")
        go.set()
        assert job.get_result() == ["2GB"] * 3
        assert get_config().default_memory == "3GB"
        assert same(memory_set_before_the_loop, lambda: ())[1:] == ["5GB"] * 3
    finally:
        configure(default_memory=kept)
