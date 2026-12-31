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
