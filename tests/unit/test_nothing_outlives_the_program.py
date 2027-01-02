"""What the passes of a divided loop start ends when the program does.

Each test runs a script in a process of its own. A pass writes the process
ids of what it started to a file; afterwards none of them may be running,
and a pipe that they all hold must reach its end.
"""

import contextlib
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import clustrix

PACKAGE_ROOT = str(Path(clustrix.__file__).resolve().parent.parent)

posix_only = pytest.mark.skipif(os.name == "nt", reason="uses POSIX signals")

HEADER = """
import os, signal, subprocess, sys, time
from pathlib import Path
from clustrix import cluster, configure

configure(cluster_type="local", cluster_host=None)
HERE = Path(sys.argv[1])
SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]
STUBBORN = [
    sys.executable,
    "-c",
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    "print('ready', flush=True); time.sleep(120)",
]

def note(*pids):
    for pid in (os.getpid(), *pids):
        (HERE / f"pid_{pid}").touch()

def slow(x):
    note()
    time.sleep(120)

def double(x):
    note()
    time.sleep(0.1)
    return 2 * x
"""


def running(pid):
    if os.name == "nt":
        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        return str(pid) in listed
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


class Program:
    """A script whose stdout and stderr are one pipe, read here."""

    def __init__(self, folder, body):
        self.folder = folder
        script = folder / "script.py"
        script.write_text(HEADER + textwrap.dedent(body))
        self.process = subprocess.Popen(
            [sys.executable, str(script), str(folder)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env={**os.environ, "PYTHONPATH": PACKAGE_ROOT, "HOME": str(folder)},
        )

    def noted(self):
        return [int(path.name[4:]) for path in self.folder.glob("pid_*")]

    def wait_for(self, *names):
        deadline = time.monotonic() + 60
        while not all((self.folder / name).exists() for name in names):
            assert time.monotonic() < deadline, f"never saw {names}"
            assert self.process.poll() is None, self.process.stdout.read()
            time.sleep(0.05)

    def finish(self, within, processes):
        """The output, once the pipe has ended; it must do so ``within``
        seconds of the program, and leave none of ``processes`` or more
        noted processes running."""
        self.process.wait(timeout=90)
        ended = time.monotonic()
        out, _ = self.process.communicate(timeout=60)
        took = time.monotonic() - ended
        noted = self.noted()
        while any(map(running, noted)) and time.monotonic() - ended < within:
            time.sleep(0.05)
        left = [pid for pid in noted if running(pid)]
        print(f"pipe ended {took:.2f}s after the program; {len(noted)} noted\n{out}")
        assert left == [], f"still running: {left}"
        assert len(noted) >= processes
        assert took < within
        return out

    def clean_up(self):
        self.process.kill()
        for pid in self.noted():
            if running(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        self.process.stdout.close()
        self.process.wait()


@pytest.fixture
def program(tmp_path):
    started = []

    def start(body):
        started.append(Program(tmp_path, body))
        return started[-1]

    yield start
    for each in started:
        each.clean_up()


def test_a_pass_that_used_loky_leaves_nothing(program):
    """loky's workers wait five minutes for more work, and hold the output
    of the program: ``python script.py 2>&1 | grep x`` hung for as long."""
    pytest.importorskip("joblib")
    out = program("""
        @cluster(parallel=True, cores=2)
        def f(n):
            from joblib import Parallel, delayed
            out = []
            for i in range(n):
                note()
                out.append(Parallel(n_jobs=2)(delayed(double)(j) for j in range(4)))
            return out

        print(f(2), flush=True)
        """).finish(within=3, processes=4)
    assert out == "[[0, 2, 4, 6], [0, 2, 4, 6]]\n"


@pytest.mark.parametrize("method", ["fork", "spawn"])
@pytest.mark.parametrize("kind", ["pool", "executor"])
def test_a_process_pool_left_open_in_a_pass(program, method, kind):
    if method == "fork" and not sys.platform.startswith("linux"):
        pytest.skip("fork is not safe here")
    make = {
        "pool": "context.Pool(2)",
        "executor": "ProcessPoolExecutor(2, mp_context=context)",
    }[kind]
    out = program(f"""
        KEPT = []

        @cluster(parallel=True, cores=2)
        def f(n):
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor
            out = []
            for i in range(n):
                context = multiprocessing.get_context("{method}")
                workers = {make}
                sys.kept = getattr(sys, "kept", []) + [workers]
                out.append(list(workers.map(double, range(4))))
            return out

        print(f(2), flush=True)
        """).finish(within=3, processes=4)
    assert out.endswith("[[0, 2, 4, 6], [0, 2, 4, 6]]\n")


def test_exit_handlers_of_a_pass_run(program, tmp_path):
    program("""
        @cluster(parallel=True, cores=2)
        def f(n):
            import atexit
            for i in range(n):
                note()
                atexit.register((HERE / f"left_{i}").touch)

        f(2)
        """).finish(within=3, processes=2)
    assert sorted(path.name for path in tmp_path.glob("left_*")) == ["left_0", "left_1"]


@posix_only
def test_a_worker_that_will_not_leave_is_killed(program):
    """An exit handler that never returns, and a child that ignores SIGTERM."""
    each = program("""
        @cluster(parallel=True, cores=2)
        def f(n):
            import atexit
            for i in range(n):
                child = subprocess.Popen(STUBBORN, stdout=subprocess.PIPE)
                child.stdout.readline()
                sys.kept = child
                note(child.pid)
                atexit.register(time.sleep, 120)

        f(2)
        (HERE / "done").touch()
        """)
    each.wait_for("done")
    done = time.monotonic()
    each.finish(within=3, processes=4)
    assert time.monotonic() - done < 8


@posix_only
def test_ctrl_c_lets_the_pass_clean_up(program, tmp_path):
    each = program("""
        @cluster(parallel=True, cores=2)
        def f(n):
            import atexit
            for i in range(n):
                atexit.register((HERE / f"left_{i}").touch)
                child = subprocess.Popen(SLEEPER)
                note(child.pid)
                try:
                    (HERE / f"started_{i}").touch()
                    time.sleep(120)
                finally:
                    (HERE / f"finally_{i}").touch()

        signal.signal(signal.SIGINT, signal.default_int_handler)
        f(2)
        """)
    each.wait_for("started_0", "started_1")
    began = time.monotonic()
    each.process.send_signal(signal.SIGINT)
    out = each.finish(within=3, processes=4)
    assert time.monotonic() - began < 6
    assert "KeyboardInterrupt" in out
    for name in ("finally_0", "finally_1", "left_0", "left_1"):
        assert (tmp_path / name).exists(), name


@posix_only
def test_a_pass_that_ignores_the_interrupt_is_killed(program):
    each = program("""
        @cluster(parallel=True, cores=2)
        def f(n):
            for i in range(n):
                note()
                (HERE / f"started_{i}").touch()
                while True:
                    try:
                        time.sleep(120)
                    except KeyboardInterrupt:
                        pass

        signal.signal(signal.SIGINT, signal.default_int_handler)
        f(2)
        """)
    each.wait_for("started_0", "started_1")
    began = time.monotonic()
    each.process.send_signal(signal.SIGINT)
    each.finish(within=3, processes=2)
    assert time.monotonic() - began < 10


@posix_only
@pytest.mark.parametrize("start", ["popen", "pool"])
def test_a_worker_killed_in_the_middle_of_a_pass(program, start):
    """Its children go with it, and the call ends at once: a forked child
    also held the pipe the answer was awaited on."""
    begin = {
        "popen": "child = subprocess.Popen(SLEEPER); note(child.pid)",
        "pool": "pool = multiprocessing.Pool(1); pool.apply_async(slow, (1,)); "
        "time.sleep(3)",
    }[start]
    out = program(f"""
        @cluster(parallel=True, cores=2)
        def f(n):
            import multiprocessing
            for i in range(n):
                {begin}
                note()
                os.kill(os.getpid(), signal.SIGKILL)

        try:
            f(2)
        except Exception as error:
            print("raised", type(error).__name__, flush=True)
        """).finish(within=3, processes=2)
    assert "raised" in out


@posix_only
@pytest.mark.parametrize("signal_name", ["SIGKILL", "SIGTERM"])
@pytest.mark.parametrize("busy", [True, False])
def test_the_program_is_killed(program, signal_name, busy):
    each = program(f"""
        @cluster(parallel=True, cores=2)
        def f(n):
            for i in range(n):
                child = subprocess.Popen(STUBBORN if {busy} else SLEEPER,
                                         stdout=subprocess.PIPE)
                sys.kept = child
                if {busy}:
                    child.stdout.readline()
                note(child.pid)
                (HERE / f"started_{{i}}").touch()
                time.sleep(120 if {busy} else 0)

        f(2)
        (HERE / "done").touch()
        time.sleep(120)
        """)
    each.wait_for("started_0", "started_1", *([] if busy else ["done"]))
    each.process.send_signal(getattr(signal, signal_name))
    each.finish(within=5, processes=4)


@posix_only
def test_a_process_forked_from_the_program_does_not_end_its_workers(program):
    out = program("""
        @cluster(parallel=True, cores=2)
        def f(n):
            out = []
            for i in range(n):
                note()
                out.append(os.getpid())
                time.sleep(0.5)
            return out

        first = f(2)
        child = os.fork()
        if child == 0:
            sys.exit(0)  # runs the exit handlers it inherited
        os.waitpid(child, 0)
        print("same workers", set(f(2)) == set(first), flush=True)
        """).finish(within=3, processes=2)
    assert "same workers True" in out
