"""A job's function may run its own project's functions in a process pool.

The project's code travels by value, so no module of its name can be imported
on the worker, and ``multiprocessing`` pickles functions by name:
``PicklingError: Can't pickle <function read_file ...>: import of module
'matching' failed``. Run here through both worker programs that are shipped:
the HuggingFace bootstrap and the stage of the ssh/slurm job script that runs
the function. Neither can import the project: they start in ``/``.
"""

import os
import pathlib
import re
import subprocess
import sys

import dill
import pytest

from clustrix.utils import (
    generate_two_venv_execution_commands,
    serialize_function,
)
from tests.unit.test_hf_jobs import _decoded_result, _run_real_bootstrap

PROJECT = str(pathlib.Path(__file__).parent / "localproject")

pytestmark = pytest.mark.skipif(
    not hasattr(os, "fork"), reason="the workers these jobs run on are Linux"
)


@pytest.fixture
def poolmod():
    sys.path.insert(0, PROJECT)
    try:
        import poolmod as module

        yield module
    finally:
        sys.path.remove(PROJECT)
        sys.modules.pop("poolmod", None)


def _on_huggingface(data, tmp_path):
    return _decoded_result(_run_real_bootstrap(data))


def _on_a_cluster(data, tmp_path):
    """The function's stage of the generated job script, as the shell runs it."""
    script = generate_two_venv_execution_commands("/venv1", "/venv2")
    script = script if isinstance(script, str) else "\n".join(script)
    stage = re.search(r'/venv2/bin/python -c "(.*?)\n"\n', script, re.S)
    assert stage, script
    handoff = {
        "function_bytes": data["function"],
        "args_bytes": data["args"],
        "kwargs_bytes": data["kwargs"],
        "local_modules_bytes": data.get("local_modules"),
    }
    (tmp_path / "function_deserialized.pkl").write_bytes(dill.dumps(handoff))
    completed = subprocess.run(
        ["bash", "-c", f'"{sys.executable}" -c "{stage.group(1)}\n"'],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    print(completed.stdout[-2000:], completed.stderr[-3000:])
    assert (tmp_path / "result_raw.pkl").exists(), completed.stderr[-2000:]
    return dill.loads((tmp_path / "result_raw.pkl").read_bytes())


both_workers = pytest.mark.parametrize("run", [_on_huggingface, _on_a_cluster])


@both_workers
def test_the_module_is_a_global_of_the_function(run, poolmod, tmp_path):
    def job(values):
        return poolmod.main(values)

    data = serialize_function(job, ([1, 2, 3],), {})
    assert run(data, tmp_path) == [101, 102, 103]


@both_workers
def test_only_one_function_of_the_module_is_named(run, poolmod, tmp_path):
    main = poolmod.main

    def job(values):
        return main(values)

    data = serialize_function(job, ([1, 2, 3],), {})
    assert run(data, tmp_path) == [101, 102, 103]


@both_workers
def test_the_decorated_function_is_the_modules_own(run, poolmod, tmp_path):
    data = serialize_function(poolmod.main, ([1, 2, 3],), {})
    assert run(data, tmp_path) == [101, 102, 103]


@both_workers
def test_the_module_is_imported_in_the_body(run, poolmod, tmp_path):
    def job(values):
        import poolmod as inside

        return inside.main(values)

    data = serialize_function(job, ([1, 2, 3],), {})
    assert run(data, tmp_path) == [101, 102, 103]


@both_workers
def test_the_pools_function_is_an_argument(run, poolmod, tmp_path):
    def job(func, values):
        import multiprocessing

        with multiprocessing.get_context("fork").Pool(2) as pool:
            return pool.map(func, values)

    data = serialize_function(
        job, (poolmod.pairs.__globals__["set_offset"], [1, 2]), {}
    )
    assert run(data, tmp_path) == [None, None]


@both_workers
def test_instances_of_the_modules_classes_cross_both_ways(run, poolmod, tmp_path):
    data = serialize_function(poolmod.pairs, ([1, 2, 3],), {})
    assert run(data, tmp_path) == ([2, 4, 6], True)


@both_workers
def test_a_helper_defined_in_the_notebook(run, tmp_path):
    """``__main__`` on the worker is the worker's program, not the notebook."""
    notebook = {"__name__": "__main__"}
    exec(
        "import multiprocessing\n"
        "def square(x):\n"
        "    return x * x\n"
        "def job(values):\n"
        "    with multiprocessing.get_context('fork').Pool(2) as pool:\n"
        "        return pool.map(square, values)\n",
        notebook,
    )
    data = serialize_function(notebook["job"], ([1, 2, 3],), {})
    assert run(data, tmp_path) == [1, 4, 9]


@both_workers
def test_a_pool_that_does_not_fork_is_refused_and_does_not_hang(run, poolmod, tmp_path):
    """A spawned process starts empty, so it cannot have the project's code."""

    def job(values):
        import pickle

        try:
            return poolmod.main(values, "spawn")
        except pickle.PicklingError as exc:
            return str(exc)

    data = serialize_function(job, ([1, 2, 3],), {})
    message = run(data, tmp_path)
    assert "get_context('fork')" in message, message


@both_workers
def test_other_picklers_see_no_difference(run, poolmod, tmp_path):
    """joblib's workers are new interpreters that load cloudpickle by value;
    a module of the project's name in ``sys.modules`` would make it send the
    name instead."""

    def job():
        import sys as _sys

        import cloudpickle

        blob = cloudpickle.dumps(poolmod.paired)
        code = "import sys,cloudpickle;print(cloudpickle.loads(sys.stdin.buffer.read())(4).value)"
        import subprocess as _subprocess

        done = _subprocess.run(
            [_sys.executable, "-c", code], input=blob, capture_output=True
        )
        return done.stdout.decode().strip(), "poolmod" in _sys.modules

    data = serialize_function(job, (), {})
    assert run(data, tmp_path) == ("8", False)


def test_the_pool_is_the_workers_not_the_callers(poolmod, monkeypatch):
    """Submitted from a Mac, whose processes are spawned by default, and
    loaded by an interpreter whose default is another."""
    import multiprocessing.context as context

    monkeypatch.setattr(
        context._default_context, "_actual_context", context.SpawnContext()
    )
    data = serialize_function(poolmod.with_the_default_pool, ([1, 2, 3],), {})
    code = (
        "import sys,cloudpickle,multiprocessing\n"
        "multiprocessing.set_start_method('forkserver')\n"
        "f=cloudpickle.loads(sys.stdin.buffer.read())\n"
        "print(f.__globals__['Pool'].__self__.get_start_method())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], input=data["function"], capture_output=True
    )
    assert done.stdout.decode().strip() == "forkserver", done.stderr.decode()


def _notebook(source):
    namespace = {"__name__": "__main__"}
    exec("import multiprocessing\nfork = 'fork'\n" + source, namespace)
    return namespace


@both_workers
@pytest.mark.parametrize("name", ["f", "func", "a", "args", "p", "job"])
def test_the_name_of_the_notebooks_function_does_not_matter(run, name, tmp_path):
    """The worker's own program has variables of its own in ``__main__``."""
    notebook = _notebook(
        "def square(x):\n"
        "    return x * x\n"
        f"def {name}(values):\n"
        "    with multiprocessing.get_context(fork).Pool(1) as pool:\n"
        "        return pool.map(square, values)\n"
    )
    assert run(serialize_function(notebook[name], ([3],), {}), tmp_path) == [9]


@both_workers
@pytest.mark.parametrize("holder", ["key", "ordered", "namespace"])
def test_a_helper_is_found_wherever_it_is_held(run, holder, tmp_path):
    import argparse
    import collections

    notebook = _notebook(
        "def square(x):\n"
        "    return x * x\n"
        "def job(held):\n"
        "    square = next(iter(held)) if type(held) is dict else (\n"
        "        held['f'] if hasattr(held, 'keys') else held.f)\n"
        "    with multiprocessing.get_context(fork).Pool(1) as pool:\n"
        "        return pool.map(square, [2])\n"
    )
    square = notebook["square"]
    held = {
        "key": {square: 0},
        "ordered": collections.OrderedDict(f=square),
        "namespace": argparse.Namespace(f=square),
    }[holder]
    assert run(serialize_function(notebook["job"], (held,), {}), tmp_path) == [4]


@both_workers
def test_looking_for_the_jobs_code_does_not_touch_its_arguments(run, poolmod, tmp_path):
    def job(tally):
        import os

        return type(tally).looked.count(os.getpid())

    data = serialize_function(job, (poolmod.Tally(),), {})
    assert run(data, tmp_path) == 0


@both_workers
def test_an_installed_librarys_code_goes_to_a_spawned_process(run, tmp_path):
    """A static method is found under its class as a wrapper of itself."""
    import importlib.metadata

    def job(func):
        import multiprocessing

        with multiprocessing.get_context("spawn").Pool(1) as pool:
            return pool.map(func, ["A-B"])

    data = serialize_function(job, (importlib.metadata.Prepared.normalize,), {})
    assert run(data, tmp_path) == ["a_b"]


@both_workers
@pytest.mark.parametrize("method", ["spawn", "forkserver"])
def test_a_module_imported_in_the_body_is_refused_not_waited_for(
    run, method, poolmod, tmp_path
):
    def job(values, method):
        import multiprocessing
        import pickle

        import poolmod as inside

        with multiprocessing.get_context(method).Pool(1) as pool:
            try:
                return pool.map_async(inside.paired, values).get(20)
            except pickle.PicklingError as exc:
                return str(exc)

    message = run(serialize_function(job, ([1], method), {}), tmp_path)
    assert "get_context('fork')" in message, message


@both_workers
def test_a_worker_of_another_librarys_does_not_stop_a_forked_pool(
    run, poolmod, tmp_path
):
    """joblib keeps its workers, which are new interpreters, after a call."""
    pytest.importorskip("joblib")

    def job(values):
        import multiprocessing

        import joblib

        def through_joblib():
            # The job's own code, which joblib sends by value.
            tasks = (joblib.delayed(poolmod.paired_value)(v) for v in values)
            return joblib.Parallel(n_jobs=2)(tasks)

        first = through_joblib()
        after = poolmod.main(values)
        with multiprocessing.get_context("fork").Pool(2) as pool:
            before = pool.map(poolmod.paired_value, values)
            between = through_joblib()
            again = pool.map(poolmod.paired_value, values)
        return after, first == before == between == again == [2, 4, 6]

    data = serialize_function(job, ([1, 2, 3],), {})
    assert run(data, tmp_path) == ([101, 102, 103], True)


@both_workers
def test_a_spawned_process_that_has_ended_does_not_stop_a_forked_pool(
    run, poolmod, tmp_path
):
    """Nobody joined it, so ``multiprocessing`` still lists it."""

    def job(values):
        import multiprocessing.connection
        import time

        ended = multiprocessing.get_context("spawn").Process(target=time.time)
        ended.start()
        multiprocessing.connection.wait([ended.sentinel], timeout=60)
        with multiprocessing.get_context("fork").Pool(1) as pool:
            return pool.map(poolmod.paired_value, values)

    assert run(serialize_function(job, ([4],), {}), tmp_path) == [8]


def test_a_class_that_will_not_be_looked_at_does_not_stop_the_job():
    """Of a library's; one of the caller's own cannot be sent at all."""
    from clustrix.utils import shipped_code_in_pools_lines

    program = "\n".join(
        [
            "class Meta(type):",
            "    __hash__ = None",
            "    def __getattribute__(cls, name): raise RuntimeError('not ready')",
            "class Lazy(metaclass=Meta): pass",
            "def helper(): pass",
            "_shipped_modules = set()",
            "if True:",
            *shipped_code_in_pools_lines(),
            "import pickle, multiprocessing.reduction as r",
            "print(b'_clustrix_shipped' in bytes(r.ForkingPickler.dumps(helper)))",
        ]
    )
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True
    )
    assert done.stdout.strip() == "True", done.stderr
