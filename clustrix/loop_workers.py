"""Worker processes on this machine, for the chunks of a split loop.

``clustrix.parallelize`` cuts a loop into chunks and asks a backend to run
them, each in its own process. On a cluster the backend is the scheduler;
here it is this module: a small pool of long-lived Python processes that are
handed ``(function, arguments)`` pairs and hand back results.

Why not ``multiprocessing`` or ``concurrent.futures.ProcessPoolExecutor``
----------------------------------------------------------------------

Both start a worker by re-importing the parent's ``__main__`` module (as
``__mp_main__``) under the ``spawn`` and ``forkserver`` start methods. For a
plain script with no ``if __name__ == "__main__":`` guard -- which is how an
analysis script is normally written -- that re-runs the script inside every
worker, including the very call that asked for the workers. The ``fork``
start method avoids the re-import but is unsafe once the parent has threads
or has initialised CUDA, and is not the default on macOS or, from Python
3.14, anywhere.

The functions sent here are serialized by value with cloudpickle, so a
worker has no need for the parent's ``__main__`` at all. Workers are
therefore started as ordinary subprocesses that import nothing but this
module. Modules the function refers to *by name* are found because each
worker is given the parent's ``sys.path`` and working directory.

Where a task runs
-----------------

Workers are kept between calls, so what they inherited when they started
goes stale: the caller changes directory, or sets an environment variable,
and expects the loop it runs next to see that. Every task therefore carries
the caller's current working directory, and its environment whenever that
differs from what the worker was last given, and the worker adopts both
before running it. The variables a pool gives its own workers
(``environments``, ``PYTHONPATH``, ``CLUSTRIX_LOOP_WORKER``) are the
exception -- see :meth:`_Worker.environment_for`. A variable read once at
import (a thread count, ``CUDA_VISIBLE_DEVICES``) is not re-read by a
library a worker has already imported. The caller's ``sys.path`` and its
clustrix configuration travel with every task too. And a worker whose imported modules have changed on
disk since it imported them (the caller edited and reloaded one) hands the
task back and ends, and the task runs on a worker started then; modules of
the standard library and of installed packages are not watched.
In the same way a worker ends, instead of serving another call, when a pass
changed a setting of the whole process: ``clustrix.worker_state`` says which
are seen.

How a worker ends
-----------------

When its pipe closes, a worker leaves as any Python program does, so the
exit handlers of what the passes imported run (loky's, which ends its own
workers, is one). It has :data:`ENDING_SECONDS` for that. Everything a pass
started belongs to the worker's process group (on Windows, to its job
object), and what is left of the group is ended after it: see
:func:`_lead_a_group` and :func:`_close_all`.

What the passes of a loop print, warn about and raise is part of the result
of the piece (``clustrix.loop_piece``); this module does not look at it.
"""

import atexit
import contextlib
import contextvars
import copy
import importlib
import io
import itertools
import os
import pickle
import select
import signal
import struct
import subprocess
import sysconfig
import sys
import threading
import time
import types
import warnings
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import (
    IO,
    Any,
    Callable,
    Dict,
    Generator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import cloudpickle

from .config import ClusterConfig, adopt_config, get_config
from .loop_piece import Carried, failure_of, unloadable_reason

#: Each message on the pipe is this header (payload length) and the payload.
_HEADER = struct.Struct("<Q")

#: Set in the environment of every worker. A decorated function that is
#: called from inside a loop that is already divided among workers must not
#: start a pool of its own: each worker would start ``cores`` more, and a
#: machine with four CPUs would be running sixteen busy processes -- or
#: sixty-four, one level further down. See :func:`in_worker`.
IN_WORKER_VARIABLE = "CLUSTRIX_LOOP_WORKER"


#: Read by numerical libraries, when they are imported, to size their own
#: thread pools.
THREAD_COUNT_VARIABLES = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


class _OutOfDate(Exception):
    """A worker declined a task: a module it imported was edited since."""


class WorkerDied(RuntimeError):
    """A worker process ended without answering -- killed, or crashed."""


class NotPicklable(TypeError):
    """A task could not be pickled, so it cannot be sent to a worker."""


class NotLoadable(RuntimeError):
    """A worker could not unpickle a task it was sent.

    Something in it pickled as a reference that only this process can
    resolve: a function of the script that pickles by name (an
    ``functools.lru_cache`` one), or an object whose ``__reduce__`` returns
    the name of one of the script's globals. A worker's ``__main__`` is
    not the script. Only the error's type is said, since its text can hold
    a value; the error is the cause.
    """


#: The first line of the note that carries a worker's or a job's traceback.
REMOTE_TRACEBACK_NOTE = "Raised in another process; its traceback:"


def add_remote_traceback(error: BaseException, trace: str, where: str = "") -> None:
    """Add ``trace`` to ``error`` as a note, leaving its chain as it is.

    On Python 3.11 and later the note is shown with the error; on 3.10,
    which has no notes, it is kept in ``error.__notes__`` all the same.
    """
    text = f"{REMOTE_TRACEBACK_NOTE}\n{trace.rstrip()}"
    add_note(error, f"{where}\n{text}" if where else text)


def add_note(error: BaseException, text: str) -> None:
    """``error.add_note(text)``, on Python 3.10 too."""
    try:
        notes = getattr(error, "__notes__", None)
        if not isinstance(notes, list):
            notes = []
            # Past a ``__setattr__`` of its own that refuses attributes.
            object.__setattr__(error, "__notes__", notes)
        notes.append(text)
    # bandit B110: an exception with no __dict__ takes no note; it is raised
    # all the same.
    except Exception:  # noqa: BLE001  # nosec B110
        pass


def restore_chain(found: List[BaseException], links: List[Any]) -> BaseException:
    """Put back the chain ``loop_piece.exception_links`` described; return its
    head."""
    for current, (cause, context, suppress) in zip(found, links):
        # ``object.__setattr__``: past a ``__setattr__`` of the exception's
        # own that refuses attributes, as ``raise ... from`` gets past it.
        object.__setattr__(
            current, "__cause__", None if cause is None else found[cause]
        )
        object.__setattr__(
            current, "__context__", None if context is None else found[context]
        )
        object.__setattr__(current, "__suppress_context__", suppress)
    return found[0]


def rebuilt_error(
    failure: Tuple[str, bytes, str], where: str = "", carried: Any = None
) -> BaseException:
    """The exception ``loop_piece.failure_of`` described, with a note that
    says ``where`` it was raised and carries its traceback. ``carried``: the
    ``loop_piece.Carried`` of the call, if it is a divided loop's."""
    _, sent, trace = failure
    # From this process's own worker, or a verified job result.
    carried = carried or Carried(in_caller=True)
    error = restore_chain(*carried.opened(sent))
    add_remote_traceback(error, trace, where)
    return error


def _defined_in_main(name: str, code: bytes) -> Any:
    """A function or class of the user's script, in a process started by a
    pass (``multiprocessing``), whose ``__main__`` is not the script."""
    import __main__

    # bandit B301: from the worker that started this process.
    made = cloudpickle.loads(code)  # nosec B301
    setattr(__main__, name, made)
    # What this process sends back may be of such a class too.
    _send_script_code_to_child_processes()
    return made


def _send_script_code_to_child_processes() -> None:
    """Let ``multiprocessing`` in a pass send what the user's script defines:
    it sends a function by name, and there is no script to find it in."""
    from multiprocessing.reduction import ForkingPickler

    def reducer_override(pickler: Any, value: Any) -> Any:
        if isinstance(value, (type, types.FunctionType)) and (
            value.__module__ == "__main__" and "." not in value.__qualname__
        ):
            return _defined_in_main, (value.__qualname__, cloudpickle.dumps(value))
        return NotImplemented

    setattr(ForkingPickler, "reducer_override", reducer_override)


def _send(stream: IO[bytes], payload: bytes) -> None:
    stream.write(_HEADER.pack(len(payload)))
    stream.write(payload)
    stream.flush()


def _receive(stream: IO[bytes]) -> Optional[bytes]:
    header = stream.read(_HEADER.size)
    if len(header) < _HEADER.size:
        return None
    (length,) = _HEADER.unpack(header)
    payload = stream.read(length)
    return payload if len(payload) == length else None


def available_cpus() -> int:
    """How many CPUs this process may actually use.

    A scheduler's allocation comes first: on a SLURM node configured without
    a task plugin, ``sched_getaffinity`` reports every core on the machine to
    a job that was granted one, and sizing a pool from that oversubscribes
    the node. Then the affinity mask, which reflects ``taskset`` and cgroup
    cpusets; then the machine's count.
    """
    allocated = os.environ.get("SLURM_CPUS_PER_TASK", "")
    if allocated.isdigit() and int(allocated) > 0:
        return int(allocated)
    if hasattr(os, "sched_getaffinity"):
        return max(1, len(os.sched_getaffinity(0)))
    return max(1, os.cpu_count() or 1)


def is_worker_count(value: object) -> bool:
    """Whether ``value`` can be a number of workers.

    ``bool`` is excluded deliberately. It subclasses ``int``, so
    ``isinstance(True, int)`` is true: ``@cluster(cores=True)`` was accepted
    and quietly read as a request for one worker, while ``False`` was
    rejected as "not a positive integer" -- a message that is confusing for
    ``True``, which is not a positive integer in any sense the caller means
    (#152).

    ``None`` ("use the configured default") and ``-1`` ("every CPU this
    process may use", local execution only) are not counts; ``@cluster``
    checks for them itself.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def in_worker() -> bool:
    """Whether this process is one of a pool's workers (or was started by one)."""
    return bool(os.environ.get(IN_WORKER_VARIABLE))


# --------------------------------------------------------------------------
# The worker side
# --------------------------------------------------------------------------


def _adopt(directory: Optional[str], environment: Optional[Dict[str, str]]) -> None:
    """Make this worker's directory and environment the caller's."""
    if environment is not None and dict(os.environ) != environment:
        for name in set(os.environ) - set(environment):
            del os.environ[name]
        for name, value in environment.items():
            if os.environ.get(name) != value:
                os.environ[name] = value
    if directory is not None:
        os.chdir(directory)


#: How often a worker that cannot be told of a hang-up looks for itself.
_PARENT_CHECK_SECONDS = 1.0

#: How long a worker may take to leave (its exit handlers included), and an
#: interrupted task to stop, before the process is killed.
ENDING_SECONDS = 3.0

#: How long what is left of a worker's group has between SIGTERM and SIGKILL.
#: ``multiprocessing``'s resource tracker ignores the first: it removes
#: shared memory and temporary folders once the others are gone, then ends.
_LEFTOVER_SECONDS = 1.0

#: The same from outside the group, for a worker nobody waits for. It stops
#: as soon as the group is empty, so the number cannot have been reused.
_END_GROUP_SCRIPT = """
kill -TERM "-$1"
for pause in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.1
    kill -0 "-$1" || exit 0
done
kill -KILL "-$1"
"""


def _signal_group(group: int, signum: int) -> bool:
    """Send ``signum`` (0: nothing) to a process group; whether it exists."""
    try:
        os.killpg(group, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS: only processes that have ended and are not yet reaped.
        return True
    return True


def _end_own_group() -> None:
    """End this worker and everything in its group, now."""
    try:
        # bandit B603: a fixed script; the argument is a process id.
        subprocess.Popen(  # nosec B603
            ["/bin/sh", "-c", _END_GROUP_SCRIPT, "sh", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        os._exit(1)


def _lead_a_group(at_exit: List[Callable[[], None]], pipes: Sequence[int]) -> None:
    """Make what this worker starts from now on end with it.

    ``at_exit`` is run after every other exit handler: the ones that end
    their processes in an orderly way (loky, ``multiprocessing``) go first.
    A process that a pass gave a session of its own is not in the group.

    A child made by ``fork`` lets go of ``pipes``: while it held them, the
    caller could not see that this worker had been killed.
    """
    if os.name == "nt":
        _enter_a_job_object()
        return
    worker = os.getpid()
    os.setpgid(0, 0)

    def end_the_rest() -> None:
        if os.getpid() == worker:  # not a child made by ``fork``
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            _signal_group(worker, signal.SIGTERM)

    def let_go() -> None:
        null = os.open(os.devnull, os.O_RDWR)
        for pipe in pipes:
            os.dup2(null, pipe, inheritable=False)
        os.close(null)

    at_exit.append(end_the_rest)
    os.register_at_fork(after_in_child=let_go)


def _enter_a_job_object() -> None:
    """Windows: put this process in a job object that ends with it.

    The only handle to the job is this process's, so the system closes it
    however this process ends, and then ends every process in the job.
    """
    import ctypes

    class IoCounters(ctypes.Structure):
        _fields_ = [(f"count_{n}", ctypes.c_uint64) for n in range(6)]

    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ("per_process_user_time_limit", ctypes.c_int64),
            ("per_job_user_time_limit", ctypes.c_int64),
            ("limit_flags", ctypes.c_uint32),
            ("minimum_working_set_size", ctypes.c_size_t),
            ("maximum_working_set_size", ctypes.c_size_t),
            ("active_process_limit", ctypes.c_uint32),
            ("affinity", ctypes.c_size_t),
            ("priority_class", ctypes.c_uint32),
            ("scheduling_class", ctypes.c_uint32),
            ("io_info", IoCounters),
            ("process_memory_limit", ctypes.c_size_t),
            ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory_used", ctypes.c_size_t),
            ("peak_job_memory_used", ctypes.c_size_t),
        ]

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel32.CreateJobObjectW.restype = handle
    kernel32.CreateJobObjectW.argtypes = [handle, ctypes.c_wchar_p]
    kernel32.GetCurrentProcess.restype = handle
    kernel32.SetInformationJobObject.argtypes = [
        handle,
        ctypes.c_int,
        handle,
        ctypes.c_uint32,
    ]
    kernel32.AssignProcessToJobObject.argtypes = [handle, handle]

    limits = Limits(limit_flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = kernel32.CreateJobObjectW(None, None)
    if not (
        job
        # 9: JobObjectExtendedLimitInformation
        and kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
    ):
        warnings.warn(
            "processes that a pass of a divided loop starts may outlive this "
            "program: Windows refused a job object (error "
            f"{getattr(ctypes, 'get_last_error')()})",
            RuntimeWarning,
            stacklevel=2,
        )


def _exit_when_parent_is_gone(request_fd: int, busy: threading.Event) -> None:
    """Start a thread that sees to it that this worker ends once the parent
    has closed the pipe, or is gone.

    A worker only reads the pipe between tasks. One in the middle of a
    chunk when its parent was killed -- SIGTERM, SIGKILL, a restarted
    notebook kernel -- used to finish the chunk first: minutes of work
    for nobody, on CPUs or GPUs the user thinks are free.

    The parent holds the only write end of the request pipe, and the kernel
    closes it however the parent ends, so a hang-up on the read end is the
    signal. It is waited for with ``poll`` and no requested events, which
    reports a hang-up without reading anything the main thread is owed. A
    change of parent process id is checked as well, for a platform where the
    hang-up is not reported.

    ``prctl(PR_SET_PDEATHSIG)`` is deliberately not used: it fires when the
    *thread* that started the process ends, and workers are started from
    short-lived pool threads, so every worker would be killed at the end of
    the call that started it.

    A worker with no task (``busy`` is clear) leaves by itself, and is ended
    from here only if that takes too long. One in the middle of a task whose
    parent is gone is ended at once, with ``os._exit``: the user code cannot
    be interrupted from here, and nothing it was writing is finished or
    removed.
    """
    parent = os.getppid()

    def watch() -> None:
        hung_up = None
        if hasattr(select, "poll"):
            hung_up = select.poll()
            hung_up.register(request_fd, 0)
        gone = False
        while not gone:
            if hung_up is not None:
                gone = bool(hung_up.poll(_PARENT_CHECK_SECONDS * 1000))
            else:
                time.sleep(_PARENT_CHECK_SECONDS)
            gone = gone or os.getppid() != parent
        deadline = time.monotonic() + ENDING_SECONDS
        while time.monotonic() < deadline:
            if busy.is_set() and os.getppid() != parent:
                break
            time.sleep(0.02)
        _end_own_group()

    threading.Thread(target=watch, name="clustrix-parent-watch", daemon=True).start()


def worker_main(at_exit: List[Callable[[], None]]) -> None:
    """Serve tasks from the parent until its end of the pipe closes.

    What is put in ``at_exit`` is called by the first exit handler this
    process registered, which is the last to run.

    Between tasks that is noticed by the read below, which returns. During
    one it is noticed by :func:`_exit_when_parent_is_gone`.
    """
    requests = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
    replies = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    _lead_a_group(at_exit, (requests.fileno(), replies.fileno()))
    #: Set while a task is running.
    busy = threading.Event()
    _exit_when_parent_is_gone(requests.fileno(), busy)
    # The protocol owns the real stdin and stdout from here on. Anything
    # that writes to file descriptor 1 directly -- a C library, a child
    # process -- goes to stderr instead of corrupting a reply.
    os.dup2(os.open(os.devnull, os.O_RDONLY), sys.stdin.fileno())
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    _send_script_code_to_child_processes()

    #: The environment the parent last sent. Enforced before every task, so
    #: a variable one task set is not still there for the next.
    environment: Optional[Dict[str, str]] = None
    loaded: Dict[str, Optional[Tuple[int, int]]] = {}
    _note_loaded_modules(loaded)
    from .worker_state import ProcessState

    state = ProcessState(_INSTALLED)
    #: The call the last task belonged to.
    last_call: Optional[int] = None
    #: Set when SIGINT arrived during the task: the interrupt it raises is
    #: the signal's, not the loop's, whatever iteration it lands in.
    interrupted: List[int] = []

    def interrupt(signum: int, frame: Any) -> None:
        interrupted.append(signum)
        raise KeyboardInterrupt

    if os.name != "nt":
        # Blocked since before this process started (see ``_Worker``).
        if signal.SIGINT in signal.sigpending():
            return  # stopped before it was given anything to do
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGINT])

    while True:
        # A notebook kernel shutting down signals every process it started,
        # and the pool interrupts a task. An interrupt belongs to the task that
        # is running; a worker with none has nothing to stop, and raising
        # in the middle of a read would lose part of the next request and
        # print a traceback for every idle worker.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        request = _receive(requests)
        if request is None:
            return
        interrupted.clear()
        busy.set()
        reply: Tuple[str, Any]
        try:
            signal.signal(signal.SIGINT, interrupt)
            # bandit B301: the parent process's request, over this worker's own pipe.
            call, directory, sent_environment, path, config, task = pickle.loads(
                request
            )  # nosec B301
            if sent_environment is not None:
                environment = sent_environment
            another = last_call is not None and call != last_call
            last_call = call
            if _out_of_date(loaded) or (another and state.changed()):
                # A module this worker imported has changed on disk since:
                # the caller may have reloaded it, and a fresh worker would
                # import the new one. Or an earlier call changed a setting of
                # this process, which is not this call's. This worker cannot
                # unload a module, so it hands the task back and ends.
                _send(replies, cloudpickle.dumps(("out of date", None)))
                busy.clear()
                return
            _adopt(directory, environment)
            _adopt_path(path)
            adopt_config(config)
            try:
                # What the caller's modules print and warn about when they
                # are imported was shown when the caller imported them.
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    warnings.catch_warnings(),
                ):
                    warnings.simplefilter("ignore")
                    function, arguments = cloudpickle.loads(task)
            except Exception as unloadable:  # noqa: BLE001 - reported
                reply = ("unloadable", unloadable_reason(unloadable))
            else:
                # In a context of its own: see ``worker_state``.
                context = contextvars.copy_context()
                reply = ("ok", context.run(function, *arguments))
            if interrupted:
                raise KeyboardInterrupt  # the task caught the first one
            packed = cloudpickle.dumps(reply)
            # Here, because an interrupt can still arrive until it is done.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        except BaseException as error:  # noqa: BLE001 - shipped to the parent
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            packed = cloudpickle.dumps(("error", failure_of(error)))
        _note_loaded_modules(loaded)
        _send(replies, packed)
        busy.clear()


#: Where installed packages and the standard library live: modules from
#: there are not watched for edits, which would cost a ``stat`` per module of
#: a scientific stack on every task.
_INSTALLED = tuple(
    os.path.realpath(directory) + os.sep
    for directory in {
        sysconfig.get_paths().get(name)
        for name in ("stdlib", "platstdlib", "purelib", "platlib")
    }
    if directory
)


def _file_stamp(path: str) -> Optional[Tuple[int, int]]:
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


def _note_loaded_modules(loaded: Dict[str, Optional[Tuple[int, int]]]) -> None:
    """Record the source file of each module imported since the last call,
    as it is now: what this worker has loaded. An installed module's file is
    recorded as not watched (``None``), so that it is not resolved again
    after every task: that cost a ``realpath`` per module of a scientific
    stack, some 20 ms a task with NumPy alone."""
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not isinstance(path, str) or path in loaded:
            continue
        if os.path.realpath(path).startswith(_INSTALLED):
            loaded[path] = None
            continue
        stamp = _file_stamp(path)
        if stamp is not None:
            loaded[path] = stamp


def _out_of_date(loaded: Dict[str, Optional[Tuple[int, int]]]) -> bool:
    """Whether a module this worker loaded has been changed on disk since."""
    return any(
        _file_stamp(path) != stamp
        for path, stamp in loaded.items()
        if stamp is not None
    )


def _adopt_path(path: List[str]) -> None:
    """Make this worker's module search path the caller's, as it is now."""
    if sys.path != path:
        sys.path[:] = path
        importlib.invalidate_caches()


# --------------------------------------------------------------------------
# The parent side
# --------------------------------------------------------------------------


#: What a worker runs. Its first exit handler is registered before anything
#: is imported, so it runs after every other.
_WORKER_PROGRAM = """
import atexit
last = []
atexit.register(lambda: [act() for act in last])
from clustrix.loop_workers import worker_main
worker_main(last)
"""


@contextlib.contextmanager
def _interrupts_held() -> Generator[None, None, None]:
    """Block SIGINT in this thread, and so in a process it starts: one that
    is still importing would print a traceback. The worker unblocks it."""
    if os.name == "nt":
        yield
        return
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGINT])
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


class _Worker:
    """One worker process and the pipe to it."""

    def __init__(self, extra_environment: Dict[str, str], generation: int = 0):
        #: Which set of ``environments`` the pool had when this was started.
        self.generation = generation
        #: What the pool, not the caller, decides in this worker's environment.
        self._owned = {
            # Modules the task names rather than carries are imported in the
            # worker; it must look for them where this process would.
            "PYTHONPATH": os.pathsep.join(entry or os.getcwd() for entry in sys.path),
            IN_WORKER_VARIABLE: "1",
            **extra_environment,
        }
        #: The environment last sent with a task; resent only when it changes.
        self._sent_environment: Optional[Dict[str, str]] = None
        #: Set once this worker is told to stop: it is given nothing more.
        self._stopped = False
        #: The process that started this one, and may end it.
        self.owner = os.getpid()
        with _interrupts_held():
            # bandit B603: argv list, no shell; this interpreter, running
            # clustrix's worker.
            self.process = subprocess.Popen(  # nosec B603
                [sys.executable, *_interpreter_flags(), "-c", _WORKER_PROGRAM],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env={**os.environ, **self._owned},
            )

    def environment_for(self, callers: Dict[str, str]) -> Dict[str, str]:
        """The environment a task from a caller with ``callers`` runs in.

        The caller's, except for what the pool set for this worker: its
        pinned variables (one GPU per worker, say), ``PYTHONPATH`` and the
        worker marker stay as they are. A thread-count variable is the
        pool's choice only until the caller sets it; then it is theirs.
        """
        environment = dict(callers)
        for name, value in self._owned.items():
            if not (name in THREAD_COUNT_VARIABLES and name in callers):
                environment[name] = value
        return environment

    def run(
        self,
        call: int,
        payload: bytes,
        directory: Optional[str],
        callers: Dict[str, str],
        path: List[str],
        config: ClusterConfig,
    ) -> Tuple[str, Any]:
        """Run one task. Raises :class:`_OutOfDate`, and the worker is not
        used again, when a module it imported has changed on disk since, or
        when a call other than ``call`` changed a setting of its process."""
        # bandit B101: type narrowing for mypy; Popen was given PIPE for both.
        assert (
            self.process.stdin is not None and self.process.stdout is not None
        )  # nosec B101
        environment = self.environment_for(callers)
        changed = environment != self._sent_environment
        request = pickle.dumps(
            (
                call,
                directory,
                environment if changed else None,
                path,
                config,
                payload,
            )
        )
        try:
            _send(self.process.stdin, request)
            self._sent_environment = environment
            reply = _receive(self.process.stdout)
        except (BrokenPipeError, OSError):
            reply = None
        if reply is None:
            code = self.process.wait()
            raise WorkerDied(
                "a worker process ended without returning a result "
                f"(exit status {code}); it was killed, ran out of memory, or "
                "crashed outside Python"
            )
        outcome = cloudpickle.loads(reply)
        if outcome[0] == "out of date":
            self._stopped = True
            raise _OutOfDate
        if outcome[0] == "error" and self._stopped:
            raise WorkerDied("a worker process was stopped during its task")
        return outcome

    def alive(self) -> bool:
        # For a moment after it is killed, ``poll`` says it is still running.
        return not self._stopped and self.process.poll() is None

    def interrupt(self) -> None:
        """Stop the task this worker is running, as Ctrl-C would. Windows
        cannot send that to one process: there the worker is killed."""
        self._stopped = True
        with contextlib.suppress(OSError):
            if os.name == "nt":
                self.process.kill()
            else:
                self.process.send_signal(signal.SIGINT)

    def kill(self) -> None:
        self._stopped = True
        with contextlib.suppress(OSError):
            self.process.kill()


def _close_all(workers: Sequence[_Worker]) -> None:
    """End these workers, together, and what their tasks left running.

    Each is told by the end of its pipe and leaves by the interpreter's
    normal exit. One that takes longer than :data:`ENDING_SECONDS` is
    killed. Then what is left of its process group is sent SIGTERM, and
    after a moment SIGKILL. (On Windows its job object does this.)
    """
    # A process forked from this one runs this at its exit too.
    workers = [worker for worker in workers if worker.owner == os.getpid()]
    for worker in workers:
        if worker.process.stdin is not None:
            with contextlib.suppress(OSError):
                worker.process.stdin.close()
    deadline = time.monotonic() + ENDING_SECONDS
    for worker in workers:
        try:
            worker.process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            worker.process.kill()
            worker.process.wait()
    if os.name != "nt":
        groups = [worker.process.pid for worker in workers]
        groups = [group for group in groups if _signal_group(group, signal.SIGTERM)]
        deadline = time.monotonic() + _LEFTOVER_SECONDS
        while groups and time.monotonic() < deadline:
            time.sleep(0.01)
            groups = [group for group in groups if _signal_group(group, 0)]
        for group in groups:
            _signal_group(group, signal.SIGKILL)
    for worker in workers:
        # Last: another thread may be reading it until the process is gone.
        if worker.process.stdout is not None:
            with contextlib.suppress(OSError):
                worker.process.stdout.close()


@dataclass
class _Batch:
    """The tasks of one :meth:`WorkerPool.map` call, while they run."""

    #: The number of the call, for :meth:`_Worker.run`.
    call: int
    directory: Optional[str]
    environment: Dict[str, str]
    #: The caller's, for a function with ``@cluster`` that a pass calls.
    config: ClusterConfig
    #: The caller's ``sys.path``: a worker started earlier adopts it, so a
    #: directory added since is searched there too.
    path: List[str] = field(default_factory=list)
    #: Workers running one of this call's tasks right now.
    busy: Set[_Worker] = field(default_factory=set)
    #: Set when the caller stopped waiting: nothing more is to be started.
    abandoned: bool = False


_CALLS = itertools.count(1)


def _interpreter_flags() -> List[str]:
    """This interpreter's flags (``-O``, ``-X dev``, ``-W ...``, ``-b``...),
    for a worker: a piece runs as the caller's code does here (``assert``
    and ``__debug__`` under ``-O``). Not ``-E``, ``-I`` or ``-P``, which
    would make the worker ignore the ``PYTHONPATH`` it is given to find the
    caller's modules."""
    flags = subprocess._args_from_interpreter_flags()  # type: ignore[attr-defined]
    return [flag for flag in flags if flag not in ("-E", "-I", "-P")]


class WorkerPool:
    """At most ``size`` worker processes, started on first use and kept.

    The bound holds however many threads use the pool at once: a task that
    finds every worker busy waits for one, it does not start another.

    ``environments`` gives each worker extra environment variables, by
    position -- this is how one GPU is pinned per worker
    (``CUDA_VISIBLE_DEVICES``) or a thread count set (``OMP_NUM_THREADS``).
    A variable has to be in place before the library that reads it is
    imported, which is why it is set at process start and not per task.
    """

    def __init__(
        self,
        workers: int,
        environments: Optional[Sequence[Dict[str, str]]] = None,
    ):
        if workers < 1:
            raise ValueError(f"a pool needs at least one worker; got {workers}")
        self.size = workers
        self._environments = list(environments or [])
        self._idle: List[_Worker] = []
        self._all: List[_Worker] = []
        self._lock = threading.Lock()
        #: Signalled whenever a worker becomes idle or a new one may be started.
        self._available = threading.Condition(self._lock)
        self._closed = False
        #: Bumped when ``environments`` is replaced: a worker started under
        #: the old one cannot be given the new one, only retired.
        self._generation = 0
        #: Calls of :meth:`map` under way, and whether the pool is to be
        #: closed once there are none (:meth:`retire`).
        self._active = 0
        self._retiring = False

    @property
    def environments(self) -> List[Dict[str, str]]:
        """The extra variables workers started now are given, by position."""
        return list(self._environments)

    def _start_worker(self) -> _Worker:
        """Start one more worker. The caller holds the lock."""
        extra = (
            self._environments[len(self._all) % len(self._environments)]
            if self._environments
            else {}
        )
        worker = _Worker(extra, self._generation)
        self._all.append(worker)
        return worker

    def _usable(self, worker: _Worker) -> bool:
        return worker.alive() and worker.generation == self._generation

    def _acquire(self) -> _Worker:
        with self._available:
            while True:
                if self._closed:
                    raise RuntimeError("the worker pool has been closed")
                while self._idle:
                    worker = self._idle.pop()
                    if self._usable(worker):
                        return worker
                    self._all.remove(worker)
                    _close_all([worker])
                if len(self._all) < self.size:
                    return self._start_worker()
                # Every worker is busy with another caller's task.
                self._available.wait()

    def prestart(self) -> None:
        """Start every worker now, without waiting for any of them.

        Starting an interpreter takes a noticeable fraction of a second.
        Begun together, the workers are importing while the first task is
        still being timed, instead of one after another as tasks arrive.
        """
        with self._available:
            while len(self._all) < self.size:
                self._idle.append(self._start_worker())
            self._available.notify_all()

    def grow(
        self,
        workers: int,
        environments: Optional[Sequence[Dict[str, str]]] = None,
    ) -> None:
        """Allow up to ``workers`` processes; never fewer than there are.

        Tasks already running are not disturbed, which replacing the pool
        with a larger one would do to every other thread using it.

        ``environments``, when given, replaces the pool's. An environment is
        fixed when a process starts, so workers started under the old one
        are retired as they become idle and are replaced on demand.
        """
        with self._available:
            if environments is not None:
                self._environments = list(environments)
                self._generation += 1
                retired, self._idle = self._idle, []
                for worker in retired:
                    self._all.remove(worker)
                _close_all(retired)
            if workers > self.size:
                self.size = workers
            self._available.notify_all()

    def _release(self, worker: _Worker) -> None:
        with self._available:
            if self._usable(worker) and not self._closed:
                self._idle.append(worker)
            else:
                if worker in self._all:
                    self._all.remove(worker)
                _close_all([worker])
            # Either a worker is idle, or there is room to start one.
            self._available.notify()

    def _run_one(self, payload: bytes, batch: _Batch) -> Tuple[str, Any]:
        while True:
            worker = self._acquire()
            try:
                with self._lock:
                    if batch.abandoned:
                        raise WorkerDied(
                            "the call this task belonged to was interrupted"
                        )
                    batch.busy.add(worker)
                return worker.run(
                    batch.call,
                    payload,
                    batch.directory,
                    batch.environment,
                    batch.path,
                    batch.config,
                )
            except _OutOfDate:
                # It has ended; the task goes to a worker started now, which
                # imports what is on disk, as the caller's reload did, and
                # has no setting of another call.
                continue
            finally:
                with self._lock:
                    batch.busy.discard(worker)
                self._release(worker)

    def _abandon(self, batch: _Batch, futures: Sequence[Future]) -> None:
        """Stop the tasks of a call nobody is waiting for any more.

        The workers running this call's tasks are interrupted, so that what
        the tasks started is cleaned up, and killed if that takes longer
        than :data:`ENDING_SECONDS`. They are not used again; the pool
        starts others when it next needs them. Tasks not yet started are
        never started.
        """
        for future in futures:
            future.cancel()
        with self._lock:
            batch.abandoned = True
            # Under the lock: a worker whose task has just ended is either
            # still in ``busy``, and is not kept, or already another call's.
            busy = list(batch.busy)
            for worker in busy:
                worker.interrupt()
        try:
            wait(futures, timeout=ENDING_SECONDS)
        finally:  # a second Ctrl-C included
            for worker in busy:
                worker.kill()

    def imap(
        self,
        function: Callable,
        argument_lists: Sequence[Sequence[Any]],
        limit: Optional[int] = None,
        dumps: Callable[[Any], bytes] = cloudpickle.dumps,
        config: Optional[ClusterConfig] = None,
    ) -> Generator[Any, None, None]:
        """Call ``function(*arguments)`` for each list, in parallel, and yield
        the results in the order of ``argument_lists``, each as soon as it
        and those before it are there.

        At most ``limit`` run at once (the pool's size when omitted): the
        shared pool may be larger than one caller asked for. Each task runs
        in the working directory and environment this process has when the
        first result is asked for (see the module docstring), and with
        ``config``, or the configuration that is in force then.

        If the iterator is closed, or the caller is interrupted while it
        waits, the workers running the remaining tasks are stopped.

        Raises :class:`NotPicklable` if a task cannot be sent,
        :class:`NotLoadable` if a worker could not unpickle one,
        :class:`WorkerDied` if a worker ended, and what ``function`` raised.
        """
        payloads = []
        for position, arguments in enumerate(argument_lists):
            try:
                payloads.append(dumps((function, tuple(arguments))))
            except Exception as error:  # noqa: BLE001 - whatever pickling raises
                # The type only: a pickling error's text can name the value
                # it failed on. The error is the cause.
                raise NotPicklable(
                    f"task {position} cannot be pickled, so it cannot be sent to "
                    f"a worker process ({type(error).__name__})"
                ) from error
        if not payloads:
            return
        with self._lock:
            self._active += 1
        try:
            yield from self._imap(payloads, limit, config)
        finally:
            with self._lock:
                self._active -= 1
                done = self._retiring and self._active == 0
            if done:
                self.close()

    def _imap(
        self,
        payloads: List[bytes],
        limit: Optional[int],
        config: Optional[ClusterConfig],
    ) -> Generator[Any, None, None]:
        try:
            directory: Optional[str] = os.getcwd()
        except OSError:  # the working directory has been removed
            directory = None
        call = next(_CALLS)
        config = config or copy.deepcopy(get_config())
        batch = _Batch(call, directory, dict(os.environ), config, list(sys.path))
        width = max(1, min(limit or self.size, self.size, len(payloads)))
        with ThreadPoolExecutor(max_workers=width) as threads:
            futures: List[Future] = []
            try:
                for payload in payloads:
                    futures.append(threads.submit(self._run_one, payload, batch))
                for future in futures:
                    status, value = future.result()
                    if status == "unloadable":
                        raise NotLoadable(
                            "what the loop needs could not be loaded in a worker "
                            f"process ({value})"
                        )
                    if status == "error":
                        raise rebuilt_error(value)
                    yield value
            except BaseException:
                # Leaving the ``with`` waits for the threads, and they are
                # waiting for the workers.
                self._abandon(batch, futures)
                raise

    def retire(self) -> None:
        """Close the pool once no call is using it: now, if none is.

        For a pool nobody will ask for again. A call in progress on another
        thread finishes on it first, starting workers if it must.
        """
        with self._lock:
            self._retiring = True
            done = self._active == 0
        if done:
            self.close()

    def close(self) -> None:
        with self._available:
            self._closed = True
            for worker in self._all:
                if worker not in self._idle and worker.owner == os.getpid():
                    worker.interrupt()
            workers, self._all, self._idle = self._all, [], []
            self._available.notify_all()
        _close_all(workers)

    def __enter__(self) -> "WorkerPool":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


# --------------------------------------------------------------------------
# One pool per process
# --------------------------------------------------------------------------

_SHARED_LOCK = threading.Lock()
_SHARED: Optional[WorkerPool] = None


def _threads_per_worker(workers: int) -> Dict[str, str]:
    """The thread-count variables for each of ``workers`` workers.

    NumPy's BLAS, scikit-learn's OpenMP and the like each start a thread
    pool as wide as the machine in every process that imports them. Four
    workers on four CPUs are then sixteen threads fighting over four cores,
    and dividing the loop gains nothing. Each worker is told its share.

    A variable the user has set is theirs: it is inherited as it is.
    """
    share = str(max(1, available_cpus() // workers))
    return {name: share for name in THREAD_COUNT_VARIABLES if name not in os.environ}


def shared_pool(workers: int) -> WorkerPool:
    """The process-wide pool, grown if ``workers`` is more than it has.

    Kept between calls: starting an interpreter and importing a scientific
    stack costs a large fraction of a second per worker, which would be paid
    on every call of a decorated function otherwise.

    Its workers are each limited to their share of the CPUs in the threads
    numerical libraries start (see :func:`_threads_per_worker`). A
    :class:`WorkerPool` built directly sets nothing of the kind.
    """
    global _SHARED
    threads = [_threads_per_worker(workers)]
    with _SHARED_LOCK:
        if _SHARED is None:
            _SHARED = WorkerPool(workers, threads)
            _SHARED.prestart()
        elif _SHARED.size < workers:
            # Grown in place: another thread may be in the middle of a loop
            # on this pool, and closing it would kill that loop's workers.
            # More workers means a smaller share of threads for each, so
            # those already started are retired as they finish.
            _SHARED.grow(workers, threads)
            _SHARED.prestart()
        elif _SHARED.environments != threads:
            # Fewer workers than last time, or a thread variable set or
            # unset since: the share the idle workers were started with is
            # not this call's. They are retired, and the workers this call
            # uses are started with its share as it needs them.
            _SHARED.grow(workers, threads)
        return _SHARED


#: Pools whose workers each see their own GPUs, by the device groups they
#: were built for. Separate from the shared pool: which devices a process
#: may use is fixed when it starts.
_PINNED: Dict[Tuple[str, ...], WorkerPool] = {}


def gpu_pool(device_groups: Sequence[str]) -> WorkerPool:
    """A pool with one worker per group, each started with
    ``CUDA_VISIBLE_DEVICES`` set to its group (``"0"``, ``"2,3"``).

    Kept between calls like the shared pool, and for the same reason; a
    framework's start-up on a GPU costs more than an interpreter's. A group
    may appear more than once, for workers that share a device. One such
    pool is kept: asking for other groups retires the last one, whose
    workers would otherwise hold their devices (and the memory a framework
    took on them) for the rest of the session.

    Each worker is also given its share of the CPUs in the threads numerical
    libraries start, as the shared pool's are (:func:`_threads_per_worker`):
    the code around a GPU kernel still runs on the CPU.
    """
    key = tuple(device_groups)
    with _SHARED_LOCK:
        pool = _PINNED.get(key)
        if pool is None:
            for previous in _PINNED.values():
                previous.retire()
            _PINNED.clear()
            threads = _threads_per_worker(len(key))
            pool = _PINNED[key] = WorkerPool(
                len(key),
                [{**threads, "CUDA_VISIBLE_DEVICES": group} for group in key],
            )
            pool.prestart()
        return pool


def _close_shared_pool() -> None:
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is not None:
            _SHARED.close()
            _SHARED = None
        for pool in _PINNED.values():
            pool.close()
        _PINNED.clear()


atexit.register(_close_shared_pool)
