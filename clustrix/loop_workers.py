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
library a worker has already imported. The caller's ``sys.path`` travels
with every task too. And a worker whose imported modules have changed on
disk since it imported them (the caller edited and reloaded one) hands the
task back and ends, and the task runs on a worker started then; modules of
the standard library and of installed packages are not watched.

Output
------

Whatever a task prints is captured in the worker and returned with its
result, and :meth:`WorkerPool.map` replays it in task order once the tasks
are done. Printing from a loop body therefore still appears where the user
is looking -- a notebook cell included -- and in the order a sequential run
would have produced it, though not until the chunk it belongs to finishes.

Standard output and standard error are captured separately and each is
replayed on the caller's stream of the same name. The order *between* the
two within one task is not kept: a task's standard output is replayed
first, then its standard error, then its warnings. Warnings are recorded in
the worker and issued again in the caller with ``warnings.warn_explicit``,
so the caller's filters -- ``catch_warnings(record=True)``, ``-W error`` --
apply to them. In the worker a task runs under the caller's filters and
``defaultaction`` exactly as they are: a warning the caller ignores is
ignored there, one it makes an error raises there, and one shown once (the
"default" action) is shown once per task, then once in the caller.
"""

import atexit
import contextlib
import importlib
import io
import os
import pickle
import re
import select
import signal
import struct
import subprocess
import sysconfig
import sys
import threading
import time
import traceback
import warnings
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import IO, Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, cast

import cloudpickle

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


#: The attribute of ``sys`` holding the marks of the exceptions iterations
#: raised: ``{id(error): (error, mark)}``. The generated loop body records
#: one (``parallelize.__cx_mark``); only an error with a mark is run again
#: in order. The mark is kept beside the exception, never on it: a pickle
#: that drops the exception's ``__dict__`` (a ``__reduce__`` returning
#: ``(cls, args)``), or a class that refuses ``setattr``, would lose it, and
#: an exception object the loop raises twice would carry a stale one. A
#: worker sends it with the exception, a job in its signed error report,
#: and the caller records it here again (:func:`remember_mark`). Defined
#: where nothing of clustrix is imported, as the generated code needs only
#: ``sys``.
MARKS = "_clustrix_marks"

#: How the error a piece raises while its values are loaded, before any of
#: it runs, begins when an object a module's global holds in the caller
#: cannot be found as that module's object there (``parallelize``'s
#: ``__cx_unpack``). Its text names only modules and attributes, never a
#: value, so it is passed on; the loop then runs in order.
UNLOADABLE = "clustrix could not load a piece where it runs: "


def remember_mark(error: BaseException, mark: Any) -> None:
    """Record ``mark`` as the iteration mark of ``error`` in this process."""
    sys.__dict__.setdefault(MARKS, {})[id(error)] = (error, mark)


def take_mark(error: BaseException) -> Any:
    """The iteration mark recorded for ``error``, removed; None if none."""
    entry = sys.__dict__.get(MARKS, {}).pop(id(error), None)
    if entry is None or entry[0] is not error:
        return None
    return entry[1]


def peek_mark(error: BaseException) -> Any:
    """The iteration mark recorded for ``error``, left in place."""
    entry = sys.__dict__.get(MARKS, {}).get(id(error))
    if entry is None or entry[0] is not error:
        return None
    return entry[1]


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


#: Dedupes re-issued warnings the way a module's ``__warningregistry__``
#: does for warnings raised in this process: under the default filter a
#: warning from one line is shown once, not once per chunk nor per call.
_WARNING_REGISTRY: Dict[Any, Any] = {}
#: The warning filters each registry clustrix issues warnings into was last
#: kept under, by the registry's id. A registry is emptied only when they
#: change: the interpreter's own filter version also moves when code
#: (clustrix's included) puts back the filters it had, which emptied it
#: and made a warning shown once per call.
#: Each entry holds its registry, so that while it is here no other dict
#: can be at its address.
_REGISTRY_FILTERS: Dict[int, Any] = {}


def keep_registry(registry: Dict[Any, Any]) -> None:
    """Before a warning goes into ``registry``: empty it if the warning
    filters differ from those it was last kept under, else mark it current,
    so the interpreter does not empty it for a version change that changed
    no filter. A registry seen for the first time is left to the
    interpreter."""
    now = (list(warnings.filters), warnings.defaultaction)  # type: ignore[attr-defined]
    entry = _REGISTRY_FILTERS.get(id(registry))
    known = entry[1] if entry is not None and entry[0] is registry else None
    _REGISTRY_FILTERS[id(registry)] = (registry, now)
    if known is None:
        return
    if known != now:
        registry.clear()
        return
    version = getattr(warnings, "_filters_version", None)
    if version is not None:
        registry["version"] = version


@dataclass
class TaskOutput:
    """What one task wrote and warned about, to be shown where it was called."""

    stdout: str = ""
    stderr: str = ""
    #: ``(message, category, filename, lineno)``, in the order first raised.
    warnings: List[Tuple[str, type, str, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.stdout or self.stderr or self.warnings)

    def replay(
        self, filename: Optional[str] = None, module: Optional[str] = None
    ) -> None:
        """Write to this process's streams and issue the warnings here.

        A warning raised from the loop's own code has the file name
        cloudpickle gives shipped code, ``<dynamic-code>``, or the one the
        split is compiled under, ``<clustrix split of f>``: it is issued as
        from ``filename`` and ``module``, the function's, so the filters
        that match its module (``default::DeprecationWarning:__main__``)
        match it as in a direct call."""
        if self.stdout:
            sys.stdout.write(self.stdout)
        if self.stderr:
            sys.stderr.write(self.stderr)
        for message, category, raised_in, lineno in self.warnings:
            where: Dict[str, Any] = {}
            registry = _WARNING_REGISTRY
            if filename is not None and (
                raised_in == "<dynamic-code>"
                or raised_in.startswith("<clustrix split of ")
            ):
                raised_in = filename
                where["module"] = module
                # The module's own registry, as a direct call's warning
                # from there goes into.
                space = getattr(sys.modules.get(module or ""), "__dict__", None)
                if isinstance(space, dict):
                    registry = space.setdefault("__warningregistry__", {})
            keep_registry(registry)
            warnings.warn_explicit(
                message,
                category,
                raised_in,
                lineno,
                registry=registry,
                **where,
            )


#: The first line of the note that carries a worker's or a job's traceback.
REMOTE_TRACEBACK_NOTE = "Raised in another process; its traceback:"


def add_remote_traceback(error: BaseException, trace: str) -> None:
    """Add ``trace`` to ``error`` as a note, leaving its chain as it is.

    On Python 3.11 and later the note is shown with the error; on 3.10,
    which has no notes, it is kept in ``error.__notes__`` all the same.
    """
    text = f"{REMOTE_TRACEBACK_NOTE}\n{trace.rstrip()}"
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


def exception_links(error):  # type: ignore[no-untyped-def]
    """``error`` and every exception its chain reaches, and how they link.

    Returns ``(found, links)``: ``found[0]`` is ``error``; ``links[i]`` is
    ``(index of found[i].__cause__, index of its __context__, its
    __suppress_context__)``, an index None where there is no exception.
    The members of an exception group are followed too. Pickle does not
    keep ``__cause__``, ``__context__`` or ``__suppress_context__``; sent
    with ``found`` in one pickle, these rebuild the chain as it was
    (:func:`restore_chain`). Its source is also run in a remote job's
    stage 2 (``utils.exception_links_lines``), so it imports only builtins.
    """
    import builtins

    groups = getattr(builtins, "BaseExceptionGroup", None)
    found = []
    index = {}
    pending = [error]
    while pending:
        current = pending.pop(0)
        if id(current) in index:
            continue
        index[id(current)] = len(found)
        found.append(current)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
        if groups is not None and isinstance(current, groups):
            pending.extend(current.exceptions)
    links = []
    for current in found:
        cause = current.__cause__
        context = current.__context__
        links.append(
            (
                None if cause is None else index[id(cause)],
                None if context is None else index[id(context)],
                bool(current.__suppress_context__),
            )
        )
    return found, links


def restore_chain(found: List[BaseException], links: List[Any]) -> BaseException:
    """Put back the chain :func:`exception_links` described; return its head."""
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


def timed_call(function: Callable, *arguments: Any) -> Tuple[float, Any]:
    """Run ``function`` and report how long it took, measured where it ran.

    Timing a task from the parent would include starting the worker and
    shipping the arguments, which says nothing about the work itself.
    """
    started = time.perf_counter()
    result = function(*arguments)
    return time.perf_counter() - started, result


# --------------------------------------------------------------------------
# The worker side
# --------------------------------------------------------------------------


def _survives_pickling(value: Any) -> bool:
    """Whether ``value`` can be sent *and* rebuilt on the other side."""
    try:
        cloudpickle.loads(cloudpickle.dumps(value))
        return True
    except Exception:  # noqa: BLE001 - any failure means it cannot travel
        return False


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


def _output(
    out: io.StringIO, err: io.StringIO, caught: List[warnings.WarningMessage]
) -> TaskOutput:
    # Every one the filters let through, in order: under "always" a direct
    # call shows each, and under "default" the worker's registry already
    # showed each once.
    recorded: List[Tuple[str, type, str, int]] = []
    for warning in caught:
        category = warning.category
        if not _survives_pickling(category):
            category = UserWarning
        recorded.append(
            (str(warning.message), category, warning.filename, warning.lineno)
        )
    return TaskOutput(out.getvalue(), err.getvalue(), recorded)


#: How often a worker that cannot be told of a hang-up looks for itself.
_PARENT_CHECK_SECONDS = 1.0


def _exit_when_parent_is_gone(request_fd: int) -> None:
    """Start a thread that ends this worker as soon as its parent is gone.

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

    The exit is ``os._exit``: the task is in the middle of user code that
    cannot be interrupted from here. Nothing it was writing is finished or
    removed, and processes it started itself are not stopped.
    """
    parent = os.getppid()

    def watch() -> None:
        hung_up = None
        if hasattr(select, "poll"):
            hung_up = select.poll()
            hung_up.register(request_fd, 0)
        while True:
            if hung_up is not None:
                gone = bool(hung_up.poll(_PARENT_CHECK_SECONDS * 1000))
            else:
                time.sleep(_PARENT_CHECK_SECONDS)
                gone = False
            if gone or os.getppid() != parent:
                os._exit(1)

    threading.Thread(target=watch, name="clustrix-parent-watch", daemon=True).start()


def worker_main() -> None:
    """Serve tasks from the parent until its end of the pipe closes.

    Between tasks that is noticed by the read below, which returns. During
    one it is noticed by :func:`_exit_when_parent_is_gone`.
    """
    requests = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
    _exit_when_parent_is_gone(requests.fileno())
    replies = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    # The protocol owns the real stdin and stdout from here on. Anything
    # that writes to file descriptor 1 directly -- a C library, a child
    # process -- goes to stderr instead of corrupting a reply.
    os.dup2(os.open(os.devnull, os.O_RDONLY), sys.stdin.fileno())
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

    #: The environment the parent last sent. Enforced before every task, so
    #: a variable one task set is not still there for the next.
    environment: Optional[Dict[str, str]] = None
    loaded: Dict[str, Optional[Tuple[int, int]]] = {}
    _note_loaded_modules(loaded)
    #: Set when SIGINT arrived during the task: the interrupt it raises is
    #: the signal's, not the loop's, whatever iteration it lands in.
    interrupted: List[int] = []

    def interrupt(signum: int, frame: Any) -> None:
        interrupted.append(signum)
        raise KeyboardInterrupt

    while True:
        # Ctrl-C in a terminal, and a notebook kernel shutting down, signal
        # every process of the group. An interrupt belongs to the task that
        # is running; a worker with none has nothing to stop, and raising
        # in the middle of a read would lose part of the next request and
        # print a traceback for every idle worker.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        request = _receive(requests)
        if request is None:
            return
        out, err = io.StringIO(), io.StringIO()
        caught: List[warnings.WarningMessage] = []
        default_action = warnings.defaultaction  # type: ignore[attr-defined]

        def record(
            message: Any,
            category: Any,
            filename: str,
            lineno: int,
            file: Any = None,
            line: Any = None,
        ) -> None:
            # Called for each warning the filters let through: recorded for
            # the caller to issue under its own filters.
            caught.append(
                warnings.WarningMessage(message, category, filename, lineno, file, line)
            )

        interrupted.clear()
        retire = False
        sys.__dict__.pop(MARKS, None)
        try:
            signal.signal(signal.SIGINT, interrupt)
            with (
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
                warnings.catch_warnings(),
            ):
                # What unpickling the task warns is recorded, whatever the
                # filters are; the task's own run under the caller's.
                warnings.simplefilter("always")
                warnings.showwarning = record
                # bandit B301: the parent process's request, over this worker's own pipe.
                directory, sent_environment, path, task = pickle.loads(
                    request
                )  # nosec B301
                task_filters, task = task
                if sent_environment is not None:
                    environment = sent_environment
                if _out_of_date(loaded):
                    # A module this worker imported has changed on disk
                    # since: the caller may have reloaded it, and a fresh
                    # worker would import the new one. This one cannot
                    # unload the old, so it hands the task back and ends.
                    _send(replies, cloudpickle.dumps(("out of date", None, None)))
                    return
                _adopt(directory, environment)
                _adopt_path(path)
                outcome: Tuple[str, Any]
                try:
                    function, arguments = cloudpickle.loads(task)
                    filters = cloudpickle.loads(task_filters)
                except Exception as unloadable:  # noqa: BLE001 - reported
                    # Not the task's outcome: nothing of it has run. The
                    # parent decides where it runs instead.
                    outcome = ("unloadable", _unloadable_reason(unloadable))
                    # Loading may have put some of the caller's module
                    # values in this process's modules before it failed:
                    # a worker in that state is not kept for another call.
                    retire = isinstance(unloadable, RuntimeError) and str(
                        unloadable
                    ).startswith(UNLOADABLE)
                    if retire:
                        outcome = ("retired unloadable", outcome[1])
                else:
                    # The caller's filters and defaultaction as they are (a
                    # compiled pattern keeps its case): a warning the caller
                    # makes an error raises in the iteration that warns, one
                    # it ignores is ignored. resetwarnings() tells the
                    # warnings machinery the filters changed, so what an
                    # earlier task left in the registries is not consulted.
                    sent_filters, sent_default = filters
                    warnings.resetwarnings()
                    # (A list at run time; typeshed says Sequence.)
                    cast(List[Any], warnings.filters)[:] = sent_filters
                    warnings.defaultaction = sent_default  # type: ignore[attr-defined]
                    outcome = ("ok", function(*arguments))
                    if interrupted:
                        # The task caught the interrupt (the overlap witness
                        # records whatever its iteration raises): the signal
                        # still stops the call.
                        raise KeyboardInterrupt
            sys.__dict__.pop(MARKS, None)
            reply = cloudpickle.dumps((*outcome, _output(out, err, caught)))
        except BaseException as error:  # noqa: BLE001 - shipped to the parent
            # BaseException on purpose: SystemExit and KeyboardInterrupt
            # raised by the task are the task's outcome, to be re-raised
            # where the user called it, not a reason to drop the connection.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            # A signal is not the loop's error, whatever iteration it landed
            # in: sent without a mark, the caller raises it as it is and
            # runs nothing again.
            mark = None if interrupted else take_mark(error)
            sys.__dict__.pop(MARKS, None)
            reply = _failure_reply(
                error, traceback.format_exc(), _output(out, err, caught), mark
            )
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        # catch_warnings() puts the filters back, not the defaultaction.
        warnings.defaultaction = default_action  # type: ignore[attr-defined]
        _note_loaded_modules(loaded)
        _send(replies, reply)
        if retire:
            return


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


def _failure_reply(
    error: BaseException, trace: str, output: TaskOutput, mark: Any = None
) -> bytes:
    """The reply for a task that raised (or whose result would not pickle).

    An exception whose ``__init__`` takes more than the message pickles
    here and then fails to *un*pickle in the parent -- pickle rebuilds it
    by calling its class with ``args`` -- which would report a ``TypeError``
    about a missing argument in place of the real failure. So the round
    trip is tried here. An exception that does not survive it is sent in
    parts (class, ``args``, attributes) and put together in the parent
    without calling ``__init__``, so it still arrives as its own type. Only
    if the parts cannot travel either is it described in words. The
    traceback that says where it came from goes with all three, and so
    does the iteration mark the loop recorded for it (:data:`MARKS`).
    """
    found, links = exception_links(error)
    if _survives_pickling(found):
        # The whole chain in one pickle, so an exception that is both one's
        # context and a group's member arrives as one object.
        return cloudpickle.dumps(("error", ((found, links), trace, mark), output))
    parts = (type(error), error.args, dict(vars(error)))
    if _survives_pickling(parts):
        return cloudpickle.dumps(("error in parts", (parts, trace, mark), output))
    described = RuntimeError(f"{type(error).__name__}: {error}")
    if type(mark) is tuple and len(mark) == 4 and type(mark[3]) is tuple:
        # The loop's own error, which cannot be raised in the parent as
        # itself: the parent must not raise this stand-in for it, so its
        # mark gains a reason, and the loop runs again in order.
        mark = mark[:3] + (mark[3] + ("an error that could not be sent back",),)
    return cloudpickle.dumps(("error", (described, trace, mark), output))


#: "Can't get attribute 'name' on <module ...>": what pickle says when a
#: worker's module has no object of the name the task refers to.
_MISSING_ATTRIBUTE = re.compile(r"Can't get attribute '([A-Za-z_][\w.<>]*)'")


def _unloadable_reason(error: BaseException) -> str:
    """Why a task could not be unpickled, for :class:`NotLoadable`: the
    error's type, and the name that could not be found when pickle said
    which (a function of the script that pickles by name). Never the rest
    of the error's text, which can hold a value -- unless it is clustrix's
    own (:data:`UNLOADABLE`), which names no value."""
    if type(error) is RuntimeError and str(error).startswith(UNLOADABLE):
        return str(error)[len(UNLOADABLE) :]
    said = f"{type(error).__name__} was raised while unpickling it"
    name = getattr(error, "name", None)
    if not isinstance(name, str) or not name.isidentifier():
        found = _MISSING_ATTRIBUTE.search(str(error)) if error.args else None
        name = found.group(1) if found else None
    if name:
        said += f": nothing named {name} could be found there"
    return said


def _rebuilt(kind: type, arguments: tuple, attributes: Dict[str, Any]) -> BaseException:
    """An exception from its parts, without calling its ``__init__``."""
    error: BaseException = BaseException.__new__(kind)
    error.args = arguments
    vars(error).update(attributes)
    return error


# --------------------------------------------------------------------------
# The parent side
# --------------------------------------------------------------------------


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
        # bandit B603: argv list, no shell; this interpreter, running clustrix's worker.
        self.process = subprocess.Popen(  # nosec B603
            [
                sys.executable,
                *_interpreter_flags(),
                "-c",
                "from clustrix.loop_workers import worker_main; worker_main()",
            ],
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
        payload: Tuple[bytes, bytes],
        directory: Optional[str],
        callers: Dict[str, str],
        path: List[str],
    ) -> Tuple[str, Any, TaskOutput]:
        """Run one task. Raises :class:`_OutOfDate`, and the process ends,
        when a module the worker imported has changed on disk since."""
        # bandit B101: type narrowing for mypy; Popen was given PIPE for both.
        assert (
            self.process.stdin is not None and self.process.stdout is not None
        )  # nosec B101
        environment = self.environment_for(callers)
        changed = environment != self._sent_environment
        request = pickle.dumps(
            (directory, environment if changed else None, path, payload)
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
            self.process.wait()
            raise _OutOfDate
        if outcome[0] == "retired unloadable":
            # The worker ends after this reply (``worker_main``): it may hold
            # some of the caller's module values from the failed load.
            self.process.wait()
            _, reason, output = outcome
            return "unloadable", reason, output
        return outcome

    def alive(self) -> bool:
        return self.process.poll() is None

    def kill(self) -> None:
        with contextlib.suppress(OSError):
            self.process.kill()

    def close(self) -> None:
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


@dataclass
class _Batch:
    """The tasks of one :meth:`WorkerPool.map` call, while they run."""

    directory: Optional[str]
    environment: Dict[str, str]
    #: The caller's ``sys.path``: a worker started earlier adopts it, so a
    #: directory added since is searched there too.
    path: List[str] = field(default_factory=list)
    #: The caller's warning filters and ``defaultaction``, pickled: a task
    #: runs under them, and the warnings they let through are issued again
    #: in the caller.
    filters: bytes = b""
    #: Workers running one of this call's tasks right now.
    busy: Set[_Worker] = field(default_factory=set)
    #: Set when the caller stopped waiting: nothing more is to be started.
    abandoned: bool = False


def _caller_filters() -> bytes:
    """This thread's warning filters for a worker (``_Batch.filters``).

    Every filter as it is, and ``defaultaction``: what a warning does in
    an iteration -- raise, be ignored, be shown once -- is what the
    caller's filters make it do. Filters that cannot be pickled (a
    category class holding a lock) raise :class:`NotPicklable`, and the
    loop runs in order.
    """
    sent = (list(warnings.filters), warnings.defaultaction)  # type: ignore[attr-defined]
    try:
        return cloudpickle.dumps(sent)
    except Exception as error:  # noqa: BLE001 - whatever pickling raises
        raise NotPicklable(
            "a warning filter cannot be pickled, so it cannot be sent to a "
            f"worker process ({type(error).__name__})"
        ) from error


def _what_cannot_be_pickled(function: Callable, arguments: Sequence[Any]) -> str:
    """Name the part of a task that pickling fails on."""
    if not _survives_pickling(function):
        return f"the function {getattr(function, '__name__', function)!r}"
    for position, argument in enumerate(arguments):
        if _survives_pickling(argument):
            continue
        if isinstance(argument, dict):
            for key, value in argument.items():
                if not _survives_pickling(value):
                    return f"{key!r} (a {type(value).__name__})"
        return f"argument {position} (a {type(argument).__name__})"
    return "the task"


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
                    worker.close()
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
                    worker.close()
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
                worker.close()
            # Either a worker is idle, or there is room to start one.
            self._available.notify()

    def _run_one(self, payload: bytes, batch: _Batch) -> Tuple[str, Any, TaskOutput]:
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
                    (batch.filters, payload),
                    batch.directory,
                    batch.environment,
                    batch.path,
                )
            except _OutOfDate:
                # It has ended; the task goes to a worker started now, which
                # imports what is on disk, as the caller's reload did.
                continue
            finally:
                with self._lock:
                    batch.busy.discard(worker)
                self._release(worker)

    def _abandon(self, batch: _Batch, futures: Sequence[Future]) -> None:
        """Stop the tasks of a call nobody is waiting for any more.

        A task cannot be interrupted from outside, so the workers running
        this call's tasks are killed; the pool starts others when it next
        needs them. Tasks not yet started are never started.
        """
        for future in futures:
            future.cancel()
        with self._lock:
            batch.abandoned = True
            busy = list(batch.busy)
        for worker in busy:
            worker.kill()

    def map(
        self,
        function: Callable,
        argument_lists: Sequence[Sequence[Any]],
        emit: Optional[Callable[[TaskOutput], object]] = None,
        limit: Optional[int] = None,
    ) -> List[Any]:
        """Call ``function(*arguments)`` for each list, in parallel.

        At most ``limit`` run at once (the pool's size when omitted): the
        shared pool may be larger than one caller asked for.

        Each task runs in the working directory and environment this
        process has when ``map`` is called (see the module docstring).

        Results come back in the order of ``argument_lists``. What each task
        printed and warned about is passed to ``emit`` as a
        :class:`TaskOutput`, in that same order (:meth:`TaskOutput.replay`,
        which shows it here, if not given). If a task raised, the exception
        of the *earliest* such task is re-raised here once every task has
        finished -- the one a sequential run would have hit.

        If this call is itself interrupted -- ``KeyboardInterrupt`` in the
        waiting thread -- it does not wait for the tasks: the workers
        running them are killed and the interrupt is raised at once.

        Raises :class:`NotPicklable` if a task cannot be sent at all, and
        :class:`NotLoadable` if a worker could not unpickle one (unless an
        earlier task raised first). Tasks that did load have run by then.
        """
        payloads = []
        for arguments in argument_lists:
            try:
                payloads.append(cloudpickle.dumps((function, tuple(arguments))))
            except Exception as error:  # noqa: BLE001 - whatever pickling raises
                # The part by its name and type, the error by its type: a
                # pickling error's text can name the value it failed on,
                # and this message is logged. The error is the cause.
                raise NotPicklable(
                    f"{_what_cannot_be_pickled(function, arguments)} cannot be "
                    "pickled, so it cannot be sent to a worker process "
                    f"({type(error).__name__})"
                ) from error
        if not payloads:
            return []
        filters = _caller_filters()
        with self._lock:
            self._active += 1
        try:
            return self._map(payloads, emit, limit, filters)
        finally:
            with self._lock:
                self._active -= 1
                done = self._retiring and self._active == 0
            if done:
                self.close()

    def _map(
        self,
        payloads: List[bytes],
        emit: Optional[Callable[[TaskOutput], object]],
        limit: Optional[int],
        filters: bytes,
    ) -> List[Any]:
        try:
            directory: Optional[str] = os.getcwd()
        except OSError:  # the working directory has been removed
            directory = None
        batch = _Batch(directory, dict(os.environ), list(sys.path), filters)
        width = max(1, min(limit or self.size, self.size, len(payloads)))
        with ThreadPoolExecutor(max_workers=width) as threads:
            futures: List[Future] = []
            outcomes: List[Tuple[str, Any, TaskOutput]] = []
            try:
                for payload in payloads:
                    futures.append(threads.submit(self._run_one, payload, batch))
                for future in futures:
                    try:
                        outcomes.append(future.result())
                    except WorkerDied as died:
                        outcomes.append(("died", died, TaskOutput()))
            except BaseException:
                # Leaving the ``with`` waits for the threads, and they are
                # waiting for the workers.
                self._abandon(batch, futures)
                raise

        results = []
        for status, value, output in outcomes:
            if output:
                (emit or TaskOutput.replay)(output)
            if status == "ok":
                results.append(value)
            elif status == "died":
                raise value
            elif status == "unloadable":
                raise NotLoadable(
                    "what the loop needs could not be loaded in a worker "
                    f"process ({value})"
                )
            else:
                raised, trace, mark = value
                if status == "error in parts":
                    raised = _rebuilt(*raised)
                elif type(raised) is tuple:
                    raised = restore_chain(*raised)
                if mark is not None:
                    remember_mark(raised, mark)
                add_remote_traceback(raised, trace)
                # Not ``raise ... from``: the chain is the iteration's own.
                raise raised
        return results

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
            workers, self._all, self._idle = self._all, [], []
            self._available.notify_all()
        for worker in workers:
            worker.close()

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
