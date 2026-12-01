import contextlib
import functools
import logging
import os
import signal
import threading
import time
import weakref
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from .config import default_cores_were_given, get_config
from .executor import ClusterExecutor
from .executor_core import JobWaitTimeout
from .async_executor_simple import AsyncClusterExecutor
from . import auto_stage, job_records, parallelize
from .loop_workers import (
    NotLoadable,
    NotPicklable,
    TaskOutput,
    available_cpus,
    gpu_pool,
    in_worker,
    is_worker_count,
    shared_pool,
)
from .utils import (
    gpu_device_groups,
    local_gpu_devices,
    one_gpu_per_worker,
    remote_gpu_devices,
    serialize_function,
)

logger = logging.getLogger(__name__)

#: ``@cluster(data=[...])`` adds paths to the inputs staged for a call and
#: ``@cluster(no_data=[...])`` removes them; see ``clustrix.auto_stage``.
INPUT_DATA_OPTIONS = ("data", "no_data")

#: Cluster types that submit work over an API instead of SSH, and therefore
#: never have a ``cluster_host``.
HOSTLESS_CLUSTER_TYPES = frozenset({"huggingface"})

#: How many times one ``(where, because)`` reason may be spoken while
#: ``_warning_reaches_someone`` is unable to confirm that anybody heard it.
#: The gate answers "no" for a filter it refuses to run (see there), and a
#: reason it cannot confirm is therefore never marked delivered -- which
#: without a cap means one message per call, in exactly the tight local loop
#: the throttle exists to protect. Three is enough to be noticed in a scrolling
#: log and few enough not to become the noise it is warning about.
UNCONFIRMED_REPEAT_LIMIT = 3

#: Recorded against a reason whose message the gate could vouch for. Distinct
#: from any repeat count, which counts up from zero.
_HEARD = -1


class _CoreRequest(NamedTuple):
    """A worker count the caller asked for, and where they wrote it.

    ``reported`` records, per ``(where, because)`` pair this decorated
    function has complained about, how many times it has been said: ``_HEARD``
    once a listener was confirmed, otherwise the number of unconfirmed
    repeats so far. See ``_warn_cores_unused``.
    """

    value: int
    where: str
    reported: Dict[tuple, int]


def cluster(
    _func: Optional[Callable] = None,
    *,
    cores: Optional[int] = None,
    memory: Optional[str] = None,
    time: Optional[str] = None,
    partition: Optional[str] = None,
    gpus: Optional[int] = None,
    parallel: Optional[bool] = None,
    auto_gpu_parallel: Optional[bool] = None,
    async_submit: Optional[bool] = None,
    **kwargs,
):
    """
    Decorator to execute functions on a cluster.

    Args:
        cores: Number of CPU cores to request. Locally, the number of worker
            processes a loop is divided among; ``-1`` means every CPU this
            process may use, and has no meaning for a SLURM job. Locally,
            when neither this nor ``default_cores`` was given, a loop is
            divided among every CPU this process may use.
        memory: Memory to request (e.g., "8GB")
        time: Time limit (e.g., "01:00:00")
        partition: Cluster partition to use
        gpus: Number of GPUs each job needs. On SLURM it becomes
            ``--gres=gpu:N`` and the scheduler assigns the devices. On an
            ``ssh`` host and locally there is no scheduler, so every call
            first checks that the machine has that many -- of the devices
            ``CUDA_VISIBLE_DEVICES`` allows, if it is set -- and raises
            ``ValueError`` if not, whether or not a loop is divided. When
            one is, each piece is given its own of those devices through
            ``CUDA_VISIBLE_DEVICES`` and no more pieces run at once than
            there are devices for. On ``ssh`` a function that is not
            divided is given the first ``N``; locally it runs in this
            process and uses whatever it finds. For HuggingFace Jobs choose
            a GPU ``hf_flavor`` instead. What has been run on real GPUs is
            listed in ``docs/source/parallel_loops.rst``. Not given,
            locally, a divided loop's workers are
            each given one of the GPUs ``nvidia-smi`` lists (and
            ``CUDA_VISIBLE_DEVICES`` allows), in turn, sharing them when
            there are more workers than GPUs; with none, nothing is set.
        parallel: Whether to parallelize loops automatically
        auto_gpu_parallel: NO EFFECT. The client-side GPU path it selected
            never called the decorated function -- it ran a fixed torch
            program per GPU and returned the traces of random matrices as
            the result -- so it was deleted. Passing this warns.
            Parallelize across GPUs inside your own function instead.

        async_submit: Whether to submit jobs asynchronously (non-blocking)
        **kwargs: ``hf_flavor`` and ``hf_timeout`` override the HuggingFace
            hardware and time limit for this function. ``data=[...]`` adds
            paths to the input files staged on an ssh or slurm cluster for
            each call, and ``no_data=[...]`` keeps a path -- and everything
            under it -- from being staged (see ``clustrix.auto_stage``).
            ``inputs=[...]`` names files the function reads without an
            argument naming them; their content is part of the call key
            that lets a later identical ssh/slurm/huggingface call take back a job whose
            result was never delivered (``clustrix.job_records``).
            ``reuse_results=True`` also takes back an identical
            call's already *delivered* result -- its job directory is kept
            for that -- instead of running it again.
            ``trust=["mylib"]`` lets a loop that calls a library clustrix
            does not list be divided: you assert that its calls change
            nothing but their arguments and reach nothing outside the
            process (no file, network, process, global setting). A package
            name covers its submodules. Without it, such a loop runs in
            order and the log names the call.
            Any other keyword has no effect and is reported, except
            ``environment``, which is refused: it named an existing conda
            environment to run in, and that has been removed.

    Returns:
        Decorated function that executes on cluster
        If async_submit=True, returns AsyncJobResult for non-blocking execution

    Raises:
        ValueError: for ``environment=...``, and for a ``cores`` that is not
            a usable count.
    """

    # Refused rather than reported as having no effect. The caller asked for
    # the job to run in one particular environment, and running it in another
    # is not that with a warning attached -- and ``configure(conda_env_name=
    # ...)``, the other spelling of the same request, is refused too.
    if "environment" in kwargs:
        raise ValueError(
            f"@cluster(environment={kwargs['environment']!r}) named an "
            "existing conda environment to run in, and has been removed. For "
            "ssh and slurm jobs clustrix always builds the environment "
            "itself, under remote_work_dir: your Python version and your "
            "packages at your versions, using nothing installed on the "
            "cluster. Remove the keyword."
        )

    # A core count that is not a positive integer is a caller error, and it
    # used to be absorbed rather than reported: ``cores=0`` fell through
    # ``cores or config.default_cores`` and silently became the default, while
    # ``cores=-2`` reached ``ProcessPoolExecutor``, whose "max_workers must be
    # greater than 0" was swallowed by the sequential fallback -- so the job
    # ran on one core, and not even the cores warning fired (#152). ``True``
    # was a third silent absorption: ``bool`` subclasses ``int``, so it passed
    # the type check and became a request for one worker while ``False`` was
    # refused -- see ``is_worker_count``. ``-1`` is the one value that is not
    # a count and is still an answer: every CPU this process may use.
    every_cpu = type(cores) is int and cores == -1
    if cores is not None and not every_cpu and not is_worker_count(cores):
        detail = (
            "cores must be a positive integer, or -1 for every CPU available "
            "to this process."
        )
        if isinstance(cores, bool):
            detail = (
                "cores must be a positive integer, and a bool is not one -- "
                "whatever Python's type hierarchy says."
            )
        raise ValueError(
            f"@cluster(cores={cores!r}) is not a usable worker count: {detail}"
        )

    trusted = _validated_trust(kwargs.get("trust", ()))

    def decorator(func: Callable) -> Callable:

        # One record per decorated function of the (request, reason) pairs
        # already reported and how often, so a call in a loop does not repeat
        # itself. See ``_warn_cores_unused``.
        cores_reported: Dict[tuple, int] = {}

        @functools.wraps(func)
        def wrapper(*args, **func_kwargs):
            config = get_config()

            # Use provided parameters or fall back to config defaults
            job_config = {
                "cores": cores or config.default_cores,
                "memory": memory or config.default_memory,
                "time": time or config.default_time,
                "partition": partition or config.default_partition,
                "gpus": _validated_gpus(gpus),
            }

            # Per-job overrides the backends read off job_config. hf_jobs.py
            # already reads hf_flavor/hf_timeout, they were simply never put
            # there, so the documented @cluster(hf_flavor=...) was dropped.
            # Only the two a backend reads (hf_jobs.py). ``hf_token``,
            # ``hf_username``, ``hf_namespace`` and ``key_file`` used to be
            # listed here as well: they were copied into job_config, nothing
            # ever read them there, and the caller was told nothing. They
            # are configuration -- set them with configure() -- and passing
            # one here now gets the "no effect" warning below.
            passthrough_params = ["hf_flavor", "hf_timeout"]

            for param in passthrough_params:
                if param in kwargs:
                    job_config[param] = kwargs[param]

            # #183: files the function reads that no argument names. Their
            # content goes into the call key (``job_records.call_key``).
            if "inputs" in kwargs:
                job_config["inputs"] = [os.fspath(p) for p in kwargs["inputs"]]
            # #183: reuse an already delivered result of an identical call.
            # Never by default: the key cannot see what the function reads
            # that no argument and no ``inputs`` entry names.
            if kwargs.get("reuse_results"):
                job_config["reuse_results"] = True
            if trusted:
                job_config["trust"] = trusted

            # A silently ignored option is worse than a rejected one: the job
            # runs with settings the caller believes they changed.
            unknown_kwargs = sorted(
                set(kwargs)
                - set(passthrough_params)
                - set(INPUT_DATA_OPTIONS)
                - {"inputs", "reuse_results", "trust"}
            )
            if unknown_kwargs:
                logger.warning(
                    "@cluster received unrecognised option(s) %s; they have no "
                    "effect. Recognised extras: %s",
                    ", ".join(unknown_kwargs),
                    ", ".join(
                        sorted(
                            [
                                *passthrough_params,
                                *INPUT_DATA_OPTIONS,
                                "inputs",
                                "reuse_results",
                                "trust",
                            ]
                        )
                    ),
                )

            # #158: ``default_queue`` outlived its only consumers. ``queue``
            # was the PBS and SGE spelling of what SLURM calls a partition, and
            # both of those backends are gone, so nothing on the execution path
            # has read it since. ``@cluster(queue=...)`` is no longer a
            # parameter at all -- it now lands in ``**kwargs`` and is reported
            # by the warning above -- but a value left behind in a config file
            # or a saved widget profile still has to say that it does nothing.
            if job_config["gpus"] and config.cluster_type == "huggingface":
                logger.warning(
                    "@cluster(gpus=%d) has no effect on HuggingFace Jobs, "
                    "where the hardware is the flavor: pass hf_flavor=... "
                    "(and set hf_allow_gpu_flavors=True for one that is billed).",
                    job_config["gpus"],
                )

            stale_queue = getattr(config, "default_queue", None)
            if stale_queue:
                logger.warning(
                    "ClusterConfig.default_queue=%r has no effect: no backend "
                    "reads it. SLURM takes a partition, so set default_partition "
                    "or @cluster(partition=...) instead.",
                    stale_queue,
                )

            # Determine execution mode
            _refuse_a_backend_with_no_host(config)
            execution_mode = _choose_execution_mode(config, func, args, func_kwargs)
            _warn_about_backend_options(kwargs, config, execution_mode)

            # On this machine, a loop nobody gave a worker count is divided
            # among every CPU there is. A job elsewhere still asks for the
            # default_cores it always asked for.
            if (
                execution_mode == "local"
                and cores is None
                and not default_cores_were_given(config)
            ):
                job_config["cores"] = -1

            # "Every CPU available" is a statement about the machine the
            # caller is on. A scheduler has to be asked for a number, and
            # ``--cpus-per-task=-1`` is refused by sbatch with a message that
            # names neither clustrix nor the setting that produced it.
            if (
                execution_mode == "remote"
                and config.cluster_type == "slurm"
                and job_config["cores"] == -1
            ):
                raise ValueError(
                    "cores=-1 means every CPU available to this process, "
                    "which a SLURM job cannot be asked for: give "
                    "@cluster(cores=...) or default_cores the number of CPUs "
                    "each job needs."
                )

            # Check if function contains loops that can be parallelized
            should_parallelize = (
                parallel if parallel is not None else config.auto_parallel
            )

            use_async = (
                async_submit
                if async_submit is not None
                else getattr(config, "async_submit", False)
            )

            # #152: ``cores`` asks for N workers. With ``parallel=False`` a
            # local call runs the function exactly once, in this process,
            # where there is no second unit of work to give a second worker,
            # and the number used to be dropped in silence.
            requested = _requested_cores(cores, config, cores_reported)
            if execution_mode == "local" and not should_parallelize:
                _warn_cores_unused(
                    requested,
                    "the local backend runs the decorated function once, in "
                    "this process",
                )

            # ``auto_gpu_parallel`` no longer does anything. The path it
            # switched on returned the traces of random matrices instead of
            # calling the function at all (see the module docstring of
            # tests/unit/test_decorator_no_gpu_fabrication.py), so it was
            # deleted. The parameter is still accepted -- removing it would
            # break every existing @cluster(auto_gpu_parallel=...) call site --
            # but a silently ignored option is worse than a rejected one, so
            # say so when someone sets it deliberately.
            if auto_gpu_parallel is not None:
                logger.warning(
                    "@cluster(auto_gpu_parallel=%r) has no effect: automatic "
                    "GPU parallelization was removed because it never ran the "
                    "decorated function. Parallelize across GPUs inside your "
                    "function instead.",
                    auto_gpu_parallel,
                )

            # Where no scheduler stands between a GPU request and the
            # hardware, clustrix is the only thing that can say the request
            # cannot be met. Every route below goes through this one check,
            # divided loop or not.
            gpu_devices = _gpu_devices_for(job_config["gpus"], config, execution_mode)
            if (
                gpu_devices is not None
                and execution_mode != "local"
                and config.cluster_type == "ssh"
            ):
                # Nothing on a plain host limits a job to what it asked for:
                # without this a gpus=2 job saw all eight devices. A job is
                # given the first N; each piece of a divided loop is given
                # its own group instead (_run_split_remotely).
                job_config["cuda_visible_devices"] = gpu_device_groups(
                    gpu_devices, job_config["gpus"], 1
                )[0]

            if execution_mode == "local":
                if not should_parallelize:
                    call, call_args, call_kwargs = func, args, func_kwargs
                else:
                    # The same divided run whether the caller waits for it
                    # or not: async only moves it onto a thread.
                    call, call_args, call_kwargs = (
                        _run_split_locally,
                        (func, args, func_kwargs, job_config),
                        dict(
                            requested=requested,
                            gpu_devices=gpu_devices,
                            assign_gpus=gpus is None,
                        ),
                    )
                if use_async:
                    return _shared_async_executor(config).submit_job_async(
                        call, call_args, call_kwargs, job_config, run_here=True
                    )
                return call(*call_args, **call_kwargs)
            else:
                # Remote execution
                if use_async:
                    # Async execution
                    async_executor = _shared_async_executor(config)

                    if config.auto_stage and config.cluster_type in ("ssh", "slurm"):
                        unstaged = auto_stage.discover(
                            func,
                            args,
                            func_kwargs,
                            extra=kwargs.get("data", ()),
                            exclude=kwargs.get("no_data", ()),
                        )
                        if unstaged:
                            logger.warning(
                                "%s names local input (%s), and inputs are not "
                                "staged for async_submit=True: the job will "
                                "only find a path that already exists on the "
                                "cluster. Call it without async_submit, or put "
                                "the data there yourself.",
                                getattr(func, "__name__", repr(func)),
                                ", ".join(str(c.path) for c in unstaged),
                            )

                    return async_executor.submit_job_async(
                        func, args, func_kwargs, job_config
                    )
                else:
                    # Synchronous execution. The executor's connection is
                    # closed when the call ends, however it ends: one left
                    # to the garbage collector stayed open for as long as
                    # the traceback of a failed call was kept.
                    #
                    # The local files this call names are put where its jobs
                    # can read them, before anything is serialized: an
                    # argument may come back pointing at the cluster's copy.
                    data_plan = auto_stage.DataPlan()
                    try:
                        with (
                            ClusterExecutor(config) as executor,
                            _sigterm_stops_the_call(),
                        ):
                            if config.auto_stage and config.cluster_type in (
                                "ssh",
                                "slurm",
                            ):
                                executor.connect()
                                args, func_kwargs, data_plan = auto_stage.prepare(
                                    executor.connection_manager,
                                    config,
                                    func,
                                    args,
                                    func_kwargs,
                                    extra=kwargs.get("data", ()),
                                    exclude=kwargs.get("no_data", ()),
                                )
                                job_config["data_links"] = data_plan.links
                            return _run_remotely(
                                executor,
                                func,
                                args,
                                func_kwargs,
                                job_config,
                                should_parallelize,
                                gpu_devices,
                            )
                    except PermissionError as error:
                        note = auto_stage.staged_read_only(error, data_plan)
                        if note is None:
                            raise
                        # The same exception, saying why: errno and filename
                        # are kept for a caller that inspects them.
                        raise PermissionError(
                            error.errno,
                            f"{error.strerror} ({note})",
                            error.filename,
                        ) from error

        # Store cluster config for access outside execution
        cluster_config = {
            "cores": cores,
            "memory": memory,
            "time": time,
            "partition": partition,
            "gpus": gpus,
            "parallel": parallel,
            "auto_gpu_parallel": auto_gpu_parallel,
            "async_submit": async_submit,
        }
        cluster_config.update(kwargs)
        setattr(wrapper, "_cluster_config", cluster_config)

        return wrapper

    # Handle both @cluster and @cluster() usage
    if _func is None:
        # Called as @cluster() or @cluster(args...)
        return decorator
    else:
        # Called as @cluster (without parentheses)
        return decorator(_func)


#: One async executor per process, not one per submission.
#:
#: Each SimpleAsyncClusterExecutor owns a four-worker ThreadPoolExecutor and
#: nothing ever called its shutdown(), so building one per @cluster call leaked
#: four threads every time an async job was submitted. The pool cannot be closed
#: at the end of the call -- the submitted work outlives it, which is the point
#: of async submission -- so the lifetime is the process instead, and one pool
#: is shared. Threads are reused across submissions rather than accumulating.
_ASYNC_EXECUTOR_LOCK = threading.Lock()
_ASYNC_EXECUTOR: Optional[Any] = None


def _shared_async_executor(config):
    """Return the process-wide async executor, creating it on first use.

    The thread pool is shared; the configuration is not frozen with it.
    ``load_config`` replaces the live configuration object, so the executor
    is handed the caller's current one every time -- built once and left
    alone, it decided every later job against whatever was live at the
    first async call. A job already submitted keeps the configuration it
    was submitted under (``submit_job_async`` reads it at submission).
    """
    global _ASYNC_EXECUTOR
    with _ASYNC_EXECUTOR_LOCK:
        if _ASYNC_EXECUTOR is None:
            _ASYNC_EXECUTOR = AsyncClusterExecutor(config)
        else:
            _ASYNC_EXECUTOR.config = config
        return _ASYNC_EXECUTOR


class _Terminated(SystemExit):
    """SIGTERM arrived while a call was waiting for jobs it had submitted."""


@contextlib.contextmanager
def _sigterm_stops_the_call() -> Iterator[None]:
    """Make SIGTERM unwind a remote call, so the jobs it started are cancelled.

    Left alone, SIGTERM ends the process where it stands -- a batch
    system's time limit, ``kill``, a stopped notebook server -- and every
    job the call had submitted keeps running on the cluster with nobody to
    collect it. Inside this block the signal is raised as an exception in
    the main thread instead, exactly as Ctrl-C is, so the same handlers
    cancel the jobs. When the block has unwound the previous disposition is
    put back and the signal is sent again, so the process still ends *by
    SIGTERM* (status 143 to a shell), not by an exception.

    Only the default disposition is replaced. A handler the program
    installed is left in charge: if it raises (``sys.exit`` is the usual
    one), that exception cancels the jobs the same way; if it returns, the
    program has decided to carry on and so do its jobs. Signal handlers
    belong to the main thread, so a call made from any other thread is not
    covered, and neither is ``async_submit=True``, which does not wait --
    except while Python waits for its jobs at exit
    (``async_executor_simple._say_what_exit_waits_for`` uses this too).

    A second SIGTERM during the clean-up ends the process at once.
    **SIGKILL cannot be caught**: after ``kill -9``, or a crash of the
    interpreter, the jobs are still on the cluster: ``clustrix jobs`` lists
    their records, ``clustrix cancel KEY`` stops them, and an identical call
    or ``clustrix.resume(KEY)`` collects their results instead.
    """
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
    ):
        yield
        return
    received: List[int] = []

    def stop(signum: int, frame: Any) -> None:
        received.append(signum)
        signal.signal(signum, signal.SIG_DFL)
        raise _Terminated(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if received:
            logger.warning(
                "Terminated (SIGTERM): the jobs this call had started were "
                "cancelled."
            )
            os.kill(os.getpid(), signal.SIGTERM)


def _run_remotely(
    executor: ClusterExecutor,
    func: Callable,
    args: tuple,
    kwargs: dict,
    job_config: dict,
    should_parallelize: bool,
    gpu_devices: Optional[List[str]] = None,
) -> Any:
    """Run ``func`` on the cluster: its loop divided among jobs, or as one."""
    if should_parallelize:
        loop_plan = _plan_for(func)
        changes_files = (
            loop_plan.pre_changes_files if not loop_plan.pre_is_cheap else None
        )
        if loop_plan.parallelizable and changes_files is not None:
            # The code before the loop would be a job of its own, in its own
            # directory, and each piece another: a directory it makes there
            # is not where the pieces look (they raised FileNotFoundError).
            # Running them in one shared directory instead would lose the
            # inputs auto_stage links into each job's own directory.
            logger.warning(
                "%s runs as one job, its loop undivided: line %d, %s, changes "
                "files by a path relative to the working directory, and the "
                "code before a divided loop runs in a job directory of its "
                "own that the pieces do not share. Make the directory inside "
                "the loop (os.makedirs(..., exist_ok=True)) or use an "
                "absolute path to divide it.",
                getattr(func, "__name__", repr(func)),
                *changes_files,
            )
        elif loop_plan.parallelizable and not _runs_undivided(
            func, job_config.get("trust", ())
        ):
            result = _run_split_remotely(
                loop_plan,
                executor,
                func,
                args,
                kwargs,
                job_config,
                executor.config.max_parallel_jobs,
                gpu_devices,
            )
            _warn_of_deleted_paths(func, result, executor.config)
            return result
        if not loop_plan.parallelizable:
            logger.info(
                "%s runs as one job.\n%s",
                getattr(func, "__name__", repr(func)),
                loop_plan.explain(),
            )
    result = _execute_single(executor, func, args, kwargs, job_config)
    _warn_of_deleted_paths(func, result, executor.config)
    return result


_LONGEST_PATH = 4096  # PATH_MAX on Linux
_LONGEST_EXAMPLE = 200


def _paths_in_job_directories(result: Any, limit: int = 10_000) -> List[str]:
    """Strings and paths in ``result`` (through lists, tuples, sets and
    dicts) that are paths inside a job directory."""
    from .executor_schedulers import JOB_PATH_PATTERN

    found: List[str] = []
    stack = [result]
    seen = 0
    while stack and seen < limit:
        value = stack.pop()
        seen += 1
        if isinstance(value, os.PathLike):
            value = os.fspath(value)
        if isinstance(value, str):
            if len(value) <= _LONGEST_PATH and JOB_PATH_PATTERN.fullmatch(value):
                found.append(value)
        elif isinstance(value, dict):
            stack.extend(value.keys())
            stack.extend(value.values())
        elif isinstance(value, (list, tuple, set, frozenset)):
            stack.extend(value)
    return found


def _warn_of_deleted_paths(func: Callable, result: Any, config: Any) -> None:
    """Say so when a result names files in job directories that are deleted
    because the job succeeded: the paths come back, the files do not."""
    if not getattr(config, "cleanup_on_success", False):
        return
    paths = _paths_in_job_directories(result)
    if paths:
        example = repr(paths[0])
        if len(example) > _LONGEST_EXAMPLE:
            example = example[: _LONGEST_EXAMPLE - 3] + "..."
        logger.warning(
            "%s returned %d path(s) inside job directories, which are "
            "deleted when a job succeeds (cleanup_on_success=True), e.g. %s. "
            "Files a job writes are not brought back: write them under an "
            "absolute path of your own on the cluster, return their "
            "contents, or set cleanup_on_success=False.",
            getattr(func, "__name__", repr(func)),
            len(paths),
            example,
        )


def _execute_single(
    executor: ClusterExecutor,
    func: Callable,
    args: tuple,
    kwargs: dict,
    job_config: dict,
    func_data: Optional[dict] = None,
) -> Any:
    """Execute function once on cluster.

    ``func_data`` is ``serialize_function(func, args, kwargs)`` when the
    caller has made it already.

    The function the caller wrote is the function that gets serialized. Nothing
    is substituted for it, ever.

    This used to run the function through ``analyze_function_complexity`` and,
    when that reported "complex", swap in either a source-rewritten
    "flattened" replacement or ``create_simple_subprocess_fallback``. Both
    substitutions could silently return something that was not the user's
    answer -- the fallback ran a hardcoded script whose whole body was
    ``result = "Function execution completed"``, so clustrix handed that string
    back as the result of the user's job with no error anywhere. Worse, the
    complexity analyser reported ``is_complex: True`` from its except branch
    whenever ``inspect.getsource`` failed, so the substitution fired precisely
    for the functions (REPL, notebook, ``exec``-created) whose source no
    rewriter could ever read.

    Rewriting a function to preserve its meaning cannot be verified without
    running it, so no rewrite can be trusted here. It is also unnecessary:
    ``serialize_function`` pickles by value via ``dill(recurse=True)`` /
    cloudpickle, which round-trips nested functions, closures, module-level
    globals and source-less ``exec``-created functions correctly. See
    ``tests/unit/test_execute_single_no_fabrication.py``.

    The rewriting machinery named above has since been deleted outright
    (issues #89 and #90): neither generator ever emitted code that ran, and
    ``serialize_function`` already covers every case they were meant to
    rescue, so there was nothing left to keep.
    """
    job_id, _ = _submit_or_adopt(
        executor, func, args, kwargs, job_config, func_data=func_data
    )

    # Wait for completion and get result
    try:
        return executor.wait_for_result(job_id)
    except (KeyboardInterrupt, SystemExit):
        # The caller stopped waiting -- Ctrl-C, or SIGTERM (see
        # ``_sigterm_stops_the_call``). Nobody will collect this job's
        # result, so it is not left running. A job that *failed*, or one
        # that outlasted job_wait_timeout, is a different matter and is
        # not touched.
        _cancel_abandoned(executor, [job_id])
        raise


def _submit_or_adopt(
    executor: ClusterExecutor,
    func: Callable,
    args: tuple,
    kwargs: dict,
    job_config: dict,
    piece: Optional[Tuple[int, int]] = None,
    group: Optional[str] = None,
    func_data: Optional[dict] = None,
) -> Tuple[str, Optional[job_records.JobRecord]]:
    """Submit ``func(*args, **kwargs)``, or take back the job already running it.

    Returns the job id to wait on and the call's job record (``None`` when
    the call keeps none). Every job a call submits comes through here, a
    whole function or one piece of a divided loop, so each has its own key;
    a piece's record also names its loop's ``group`` key. ``func_data`` is
    ``serialize_function(func, args, kwargs)`` when the caller has made it
    already.
    """
    if func_data is None:
        func_data = serialize_function(func, args, kwargs)

    # #183: a call an earlier client submitted and never collected the
    # result of -- it was killed, the laptop slept, the download failed --
    # is taken back rather than run again. ssh, slurm and HuggingFace Jobs.
    record = None
    job_id = None
    if job_config.get("reuse_results"):
        job_records.records_refused()  # says once why nothing is reused here
    if _keeps_records(executor):
        try:
            key: Optional[str] = job_records.call_key(
                func,
                args,
                kwargs,
                config=executor.config,
                job_config=job_config,
                requirements=func_data["requirements"],
                inputs=job_config.get("inputs", ()),
                piece=piece,
            )
        except job_records.Unkeyable as error:
            # A record only saves work; it is never why a call cannot run.
            logger.warning(
                "This call keeps no job record, so it cannot be resumed if "
                "this process dies: %s",
                error,
            )
            key = None
        if key is not None:
            record = job_records.JobRecord.load(key, executor.config)
            reuse = bool(job_config.get("reuse_results"))
            if record is not None and _belongs_to_a_live_client(record):
                # Never taken over: the client that owns it delivers it and
                # removes its directory, and a Ctrl-C here would cancel it.
                # This call runs its own job, and keeps no record -- the
                # record is the other client's.
                logger.info(
                    "The job recorded for this call (%s) belongs to %s, which "
                    "is still waiting for it; submitting this call's own job, "
                    "without a record.",
                    record.data.get("job_id"),
                    job_records.owner_name(record.data),
                )
                record = key = None
            elif record is not None:
                job_id = executor.adopt(record, reuse=reuse)
            if job_id is None and key is not None:
                now = job_records.JobRecord.load(key, executor.config)
                if now is not None and _belongs_to_a_live_client(now):
                    record = None  # another client took it over first
                else:
                    record = job_records.JobRecord.new(
                        key, executor.config, piece=piece, group=group
                    )

    # Submit job
    if job_id is None:
        job_id = executor.submit_job(func_data, job_config, record)
    if job_config.get("reuse_results"):
        # The result has to be there for the next call to reuse.
        executor.keep_files(job_id)
    return job_id, record


def _keeps_records(executor: ClusterExecutor) -> bool:
    """Whether calls through ``executor`` keep job records (#183)."""
    return executor.config.cluster_type in (
        "ssh",
        "slurm",
        "huggingface",
    ) and job_records.records_are_trusted(executor.config)


def _belongs_to_a_live_client(record: job_records.JobRecord) -> bool:
    """Whether a recorded job is still another client's (or this one's)."""
    return (
        record.state in job_records.IN_FLIGHT
        and job_records.owner_state(record.data) != "gone"
    )


def resume(key: str) -> Any:
    """Collect the result of the job recorded under ``key`` (#183).

    ``key`` is a call key from :func:`clustrix.jobs`. The record must name
    the target the current configuration names. A finished job's result is
    downloaded and HMAC-verified with the recorded key; a running one is
    waited for, as the call that submitted it would have.

    Only on the machine that holds the record: the key that authenticates
    the result is kept in the record and nowhere else, so a result is never
    collected from what is on the cluster alone. A record copied from the
    submitting machine (mode 0600, same target) works.

    Raises:
        LookupError: no record for ``key`` that may be used with the
            current configuration on this machine; on Windows always
            (``job_records.records_refused_on``).
        ValueError: the record's result was already delivered, or the job
            was never submitted, failed or was cancelled.
        RuntimeError: the job failed or its directory is gone from the
            cluster: call the function again to run it.
    """
    refused = job_records.records_refused()
    if refused:
        raise LookupError(f"No job record {key}: {refused}.")
    config = get_config()
    record = job_records.JobRecord.load(key, config)
    if record is None:
        target = job_records.target_name(job_records.target_of(config))
        raise LookupError(
            f"No job record {key} on this machine for the current "
            f"configuration ({config.cluster_type} on {target}); "
            "clustrix.jobs() lists the records here. A result is collected "
            "only with the key that authenticates it, and that key is kept in "
            "the record on the machine that submitted the job and nowhere "
            "else (the job deletes its own copy when it starts), so nothing "
            "on the cluster lets another machine collect it. To collect it "
            "here, copy the record from that machine privately -- it holds "
            f"the key -- to {job_records.record_path(key)} with mode 0600, "
            "or call the function again."
        )
    if record.state != job_records.SUBMITTED:
        raise ValueError(
            f"Job record {key} is {record.state!r}; only a submitted job "
            "whose result was never delivered can be resumed."
        )
    owner = job_records.owner_state(record.data)
    if owner in ("live", "this process"):
        # A record from another machine is taken: copying it here was the
        # request. One whose client is alive here is not.
        raise RuntimeError(
            f"The job recorded under {key} belongs to "
            f"{'this process' if owner == 'this process' else job_records.owner_name(record.data)}, "
            "which is still waiting for it; it delivers the result. Resume "
            "it once that process has ended."
        )
    with ClusterExecutor(config) as executor, _sigterm_stops_the_call():
        job_id = executor.adopt(record)
        if job_id is None:
            raise RuntimeError(
                f"The job recorded under {key} cannot be taken back: it "
                "failed, or its directory is gone. Call the function again "
                "to run it."
            )
        return executor.wait_for_result(job_id)


def _cancel_abandoned(executor: ClusterExecutor, job_ids: Sequence[str]) -> List[str]:
    """Cancel jobs whose results nobody is going to collect.

    Returns the ids of the jobs it cancelled. A job that has already
    completed or failed is left alone: there is nothing to stop, and on an
    ssh host its pid may by now belong to some other process. A completed
    one keeps its record as submitted, so the next identical call takes its
    result back (#183); a cancelled one's record says cancelled, so the next
    call submits it again.
    """
    cancelled = []
    for job_id in job_ids:
        try:
            status = executor.get_job_status(job_id)
        except (
            Exception
        ) as error:  # noqa: BLE001 - not knowing is no reason to leave it
            logger.info(
                "Could not ask for job %s's status before cancelling it (%s); "
                "cancelling it anyway.",
                job_id,
                error,
            )
            status = "unknown"
        if status in ("completed", "failed"):
            record = executor.records.get(job_id)
            if record is not None:
                # Nobody here waits for it any more: the next identical
                # call in this process takes the finished job back.
                record.release()
            continue
        # Taken before the job is stopped, so a wait for it on another
        # thread, which sees it fail, does not record it as failed.
        record = executor.records.pop(job_id, None)
        try:
            executor.cancel_job(job_id)
        except Exception as error:  # noqa: BLE001 - best effort
            logger.warning("Could not cancel job %s: %s", job_id, error)
            if record is not None:
                executor.records[job_id] = record
            continue
        if record is not None:
            record.save(state=job_records.CANCELLED)
        cancelled.append(job_id)
    return cancelled


#: What is known about a function's loop is kept against its *code object*,
#: not the function. A function defined inside another is a new object on
#: every call of the outer one, so records kept against the function were
#: never found again: such a loop was "never measured" for ever.

#: One plan per function. Planning reads and parses the function's source,
#: which does not change between calls; what the function *reads* is looked
#: up afresh by ``parallelize.bind`` each time.
_PLANS: "weakref.WeakKeyDictionary[Any, parallelize.ParallelPlan]" = (
    weakref.WeakKeyDictionary()
)

#: Seconds one iteration of each function's loop took the last time it was
#: measured: in the workers when the loop was divided, here when it was not.
_SECONDS_PER_ITERATION: "weakref.WeakKeyDictionary[Any, float]" = (
    weakref.WeakKeyDictionary()
)

#: For a loop divided into jobs on a cluster: (seconds one iteration's work
#: took where it ran, seconds the last divided run spent on everything
#: else -- submitting, queueing, building or finding the environment,
#: starting interpreters, collecting results). A divided run is worth it
#: only when the work is larger than that.
_REMOTE_COST: "weakref.WeakKeyDictionary[Any, Tuple[float, float]]" = (
    weakref.WeakKeyDictionary()
)

#: A divided run on a cluster whose overhead was this many times its work,
#: and at least ``_OVERHEAD_WORTH_A_WARNING`` seconds, is reported.
_OVERHEAD_RATIO_WORTH_A_WARNING = 10
_OVERHEAD_WORTH_A_WARNING = 10.0

#: Functions whose loop passed the static analysis and then failed a check
#: that needs real values, with the reason. Dividing such a loop again would
#: run its chunks, discard them and run the loop a second time on every
#: call -- twice the work, and twice any side effect the loop has outside
#: its return value. Kept per ``trust``: a loop refused for an unlisted
#: call may be divided under a decorator that trusts its package.
_ABANDONED: "weakref.WeakKeyDictionary[Any, Dict[Tuple[str, ...], str]]" = (
    weakref.WeakKeyDictionary()
)


#: The GPUs an ssh account may use, by ``(host, port, username)``: asked
#: once per process, not once per call.
_REMOTE_GPU_DEVICES: Dict[tuple, List[str]] = {}


def _gpu_devices_for(gpus: int, config, execution_mode: str) -> Optional[List[str]]:
    """The devices a call that needs ``gpus`` may use, where clustrix must know.

    ``None`` when no GPU was asked for, and on SLURM and HuggingFace, where
    the scheduler or the flavor decides. Locally and on an ``ssh`` host
    nothing else stands
    between the request and the hardware, so the devices are counted here,
    before anything runs, and a call that asks for more than there are is
    refused: a function with no loop, ``cores=1``, ``parallel=False`` and
    ``async_submit=True`` used to run without a GPU and say nothing.

    On ``ssh`` this is one connection and one remote command, the first
    time a host is asked in this process; the answer is kept
    (``_REMOTE_GPU_DEVICES``). The devices are those
    ``CUDA_VISIBLE_DEVICES`` allows where it is set
    (:func:`clustrix.utils.usable_gpu_devices`).
    """
    if not gpus:
        return None
    if execution_mode == "local":
        devices, where = local_gpu_devices(), "this machine"
        visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    elif config.cluster_type == "ssh":
        account = (config.cluster_host, config.cluster_port, config.username)
        if account not in _REMOTE_GPU_DEVICES:
            with ClusterExecutor(config) as executor:
                executor.connect()
                _REMOTE_GPU_DEVICES[account] = remote_gpu_devices(
                    executor.connection_manager
                )
        devices, where, visible = (
            _REMOTE_GPU_DEVICES[account],
            config.cluster_host,
            None,
        )
    else:
        return None
    if len(devices) < gpus:
        allowed = (
            ""
            if visible is None
            else f" (CUDA_VISIBLE_DEVICES={visible!r} is set in this process)"
        )
        raise ValueError(
            f"gpus={gpus} was requested and {len(devices)} GPU(s) were found "
            f"on {where}{allowed}"
        )
    return devices


def _validated_gpus(gpus: Optional[int]) -> int:
    """``gpus`` as a count, refusing what no backend could act on."""
    if gpus is None:
        return 0
    if isinstance(gpus, bool) or not isinstance(gpus, int) or gpus < 0:
        raise ValueError(
            f"@cluster(gpus={gpus!r}): gpus is the number of GPUs each job "
            "needs, a whole number of 0 or more"
        )
    return gpus


def _plan_for(func: Callable) -> parallelize.ParallelPlan:
    """The split of ``func``'s loop into jobs, or the reasons there is none."""
    code = getattr(func, "__code__", None)
    if code is None:
        # A functools.partial, an instance with __call__: nothing to read.
        return parallelize.plan(func)
    plan = _PLANS.get(code)
    if plan is None:
        plan = _PLANS[code] = parallelize.plan(func)
    return plan


def _abandon(func: Callable, trust: Tuple[str, ...]) -> Callable[[str], None]:
    """What to do when a split of ``func`` is abandoned at run time."""

    def on_fallback(reason: str) -> None:
        if reason.startswith(parallelize._PER_CALL):
            # Of this call's values only (a generator it was handed): a
            # later call over other values may still be divided.
            logger.warning(
                "%s. The loop ran in order instead, so the result is the one "
                "a direct call gives; a call over other values may still be "
                "divided.",
                reason[len(parallelize._PER_CALL) :],
            )
            return
        _ABANDONED.setdefault(func.__code__, {})[trust] = reason
        logger.warning(
            "%s. The loop ran in order instead, so the result is the one a "
            "direct call gives. It will not be divided again in this "
            "session; pass parallel=False to say so in the code.",
            reason,
        )

    return on_fallback


def _runs_undivided(func: Callable, trust: Tuple[str, ...]) -> bool:
    """True, and says why once per call, for a loop abandoned earlier."""
    reason = _ABANDONED.get(func.__code__, {}).get(trust)
    if reason is None:
        return False
    logger.info("%s (found on an earlier call)", reason)
    return True


def _run_split_remotely(
    plan: parallelize.ParallelPlan,
    executor: ClusterExecutor,
    func: Callable,
    args: tuple,
    kwargs: dict,
    job_config: dict,
    max_jobs: int,
    gpu_devices: Optional[List[str]] = None,
) -> Any:
    """Run ``func`` on the cluster with its loop divided among jobs.

    Each chunk of the loop is one job with the resources the caller asked
    for, so ``@cluster(cores=4, memory="8GB")`` describes *a* job, not the
    total. The code around the loop runs as a job of its own unless it only
    unpacks arguments or returns what was collected.
    """
    name = getattr(func, "__name__", repr(func))

    # A scheduler assigns GPUs to jobs. A plain host has nobody to do that,
    # so each piece is told which devices are its own, and there are no more
    # pieces than there are devices for.
    device_groups: Optional[List[str]] = None
    if gpu_devices is not None and executor.config.cluster_type == "ssh":
        groups = gpu_device_groups(gpu_devices, job_config["gpus"], max(1, max_jobs))
        device_groups = groups
        max_jobs = len(groups)

    def shipped(function: Callable, arguments: tuple) -> dict:
        # A value that cannot be pickled -- or one that came back from the
        # job before the loop and cannot be pickled again -- must not fail
        # the call: the loop, or the whole function, runs another way.
        try:
            return serialize_function(function, arguments, {})
        except Exception as error:
            # The type only: a pickling error's text can name the value
            # it failed on. The error itself stays on as the cause.
            raise parallelize.CannotShip(
                f"what the loop needs cannot be sent to a job "
                f"({type(error).__name__})"
            ) from error

    def invoke(function: Callable, *arguments: Any) -> Any:
        return _execute_single(
            executor,
            function,
            arguments,
            {},
            job_config,
            func_data=shipped(function, arguments),
        )

    code = getattr(func, "__code__", None)
    started: List[float] = []
    #: Seconds each submission took. The first finds or builds the job's
    #: environment, once per session and set of requirements; what it took
    #: beyond the others is not a cost of dividing, and is left out.
    submitting: List[float] = []

    def should_split(total: int) -> bool:
        known = _REMOTE_COST.get(code) if code is not None else None
        # The same rule as the warning below: a run whose jobs cost little
        # in absolute terms stays divided whatever its ratio.
        if (
            known is None
            or known[1] < _OVERHEAD_WORTH_A_WARNING
            or _OVERHEAD_RATIO_WORTH_A_WARNING * known[0] * total >= known[1]
        ):
            return True
        logger.warning(
            "%s: its loop is too short to be worth dividing into jobs (about "
            "%.3fs of work in all, against about %.0fs a divided run of it "
            "spent submitting and starting jobs); it runs as one job. It is "
            "divided again once its work outgrows a tenth of that.",
            name,
            known[0] * total,
            known[1],
        )
        return False

    def on_unsplit(total: int, seconds: float) -> None:
        # The job's wall time, its own start-up included: at most the work.
        if code is not None and code in _REMOTE_COST:
            _REMOTE_COST[code] = (seconds / total, _REMOTE_COST[code][1])

    def on_divided(total: int, seconds: List[float]) -> None:
        if code is None or not started:
            return
        wall = time.perf_counter() - started[0]
        work = sum(seconds)
        overhead = max(0.0, wall - max(seconds, default=0.0))
        if len(submitting) > 1:
            others = sorted(submitting[1:])
            overhead = max(0.0, overhead - (submitting[0] - others[len(others) // 2]))
        _REMOTE_COST[code] = (work / total, overhead)
        if (
            overhead >= _OVERHEAD_WORTH_A_WARNING
            and overhead > _OVERHEAD_RATIO_WORTH_A_WARNING * work
        ):
            logger.warning(
                "%s: its loop ran as %d job(s) and took %.1fs, of which the "
                "iterations' own work was %.3fs; the rest was submitting, "
                "queueing and starting the jobs. The next call runs it as one "
                "job unless its work has grown to a tenth of that; "
                "parallel=False says so in the code, and a lower "
                "max_parallel_jobs makes fewer, larger jobs.",
                name,
                len(seconds),
                wall,
                work,
            )

    def map_chunks(body: Callable, env: dict, chunks: List[Sequence[Any]]) -> list:
        started[:] = [time.perf_counter()]
        submitting.clear()
        logger.info(
            "%s: running its loop as %d job(s) of up to %d iteration(s).",
            name,
            len(chunks),
            max(len(chunk) for chunk in chunks),
        )
        # Every piece is known to pickle before any is submitted: a piece
        # that cannot be sent makes the loop run another way, and jobs
        # already started for the others would have run their iterations as
        # well. What the loop reads (``env``) is in every payload, so the
        # payloads are not all held at once -- a large array would be in
        # memory once per piece. The first payload checks ``env`` and its
        # piece; each other piece is checked alone, and its payload is
        # built when it is submitted.
        payload = shipped(body, (env, chunks[0]))
        for later in chunks[1:]:
            shipped(body, (None, later))
        job_ids: List[str] = []
        results: list = []
        # Keyed with the records secret, so only where records are kept.
        group = (
            job_records.group_key(executor.config, body, env, chunks)
            if _keeps_records(executor)
            else None
        )
        try:
            for position in range(len(chunks)):
                if position:
                    payload = shipped(body, (env, chunks[position]))
                chunk_config = job_config
                if device_groups is not None:
                    chunk_config = {
                        **job_config,
                        "cuda_visible_devices": device_groups[position],
                    }
                # Each piece has its own key (#183): after an interruption
                # the next call takes back the pieces that finished or are
                # still running and submits only the rest.
                submitted = time.perf_counter()
                job_id, _ = _submit_or_adopt(
                    executor,
                    body,
                    (env, chunks[position]),
                    {},
                    chunk_config,
                    piece=(position, len(chunks)),
                    group=group,
                    func_data=payload,
                )
                submitting.append(time.perf_counter() - submitted)
                executor.hold_delivery(job_id)
                job_ids.append(job_id)
            for job_id in job_ids:
                results.append(executor.wait_for_result(job_id))
            executor.deliver(job_ids)
        except JobWaitTimeout:
            # A job outlasted job_wait_timeout. As for a single job, nothing
            # is cancelled for that (``ClusterExecutor.wait_for_result``):
            # it may only be queued, and every job of the loop is left to
            # finish; an identical call takes the results back (#183).
            raise
        except BaseException as error:
            # One chunk failed, a submission failed (the environment build's
            # venv_setup_timeout among them), the connection timed out, or
            # the caller interrupted. Every job whose result was not
            # collected is doing work nobody will use -- the one being
            # waited for included: after an interrupt it is still running,
            # and it used to be the one job left behind. Any TimeoutError
            # used to leave them all running.
            cancelled = _cancel_abandoned(executor, job_ids[len(results) :])
            if cancelled and isinstance(error, Exception):
                note = (
                    f"{name}: the loop's job(s) {', '.join(cancelled)}, still "
                    "queued or running, were cancelled for this. Pieces that "
                    "had finished keep their results for an identical call."
                )
                logger.warning("%s", note)
                if hasattr(error, "add_note"):
                    error.add_note(note)
            raise
        return results

    return parallelize.run(
        plan,
        func,
        args,
        kwargs,
        map_chunks,
        jobs=max(1, max_jobs),
        invoke=invoke,
        on_fallback=_abandon(func, job_config.get("trust", ())),
        should_split=should_split,
        on_unsplit=on_unsplit,
        on_divided=on_divided,
        trust=job_config.get("trust", ()),
    )


def _validated_trust(trust: Any) -> Tuple[str, ...]:
    """``@cluster(trust=...)`` as a tuple of package names, or ValueError.

    A string is refused rather than read as one name: ``trust="numpy"``
    would otherwise be taken letter by letter."""
    if isinstance(trust, str) or not isinstance(trust, (list, tuple, set, frozenset)):
        raise ValueError(
            f"@cluster(trust={trust!r}) must be a list of package names, "
            "such as trust=['mylib']"
        )
    for name in trust:
        if not isinstance(name, str) or not all(
            part.isidentifier() for part in name.split(".")
        ):
            raise ValueError(
                f"@cluster(trust=...) holds {name!r}, which is not a package "
                "name such as 'mylib' or 'mylib.sub'"
            )
    return tuple(sorted(trust))


def _refuse_a_backend_with_no_host(config) -> None:
    """Raise for a backend that needs a host when none is configured.

    ``configure(cluster_type="slurm")`` with no ``cluster_host`` -- or a
    0.1 file that left the host out -- used to run every call on this
    machine and report success: the opposite of what was asked, and the
    same mistake as a host given with ``cluster_type="local"``, which is
    refused.
    """
    if config.cluster_type in HOSTLESS_CLUSTER_TYPES or config.cluster_type == "local":
        return
    if not config.cluster_host:
        raise ValueError(
            f"cluster_type={config.cluster_type!r} is configured with no "
            "cluster_host, so there is nowhere to send the job. Set "
            "cluster_host (configure(cluster_host=...)), or "
            "configure(cluster_type='local') to run on this machine."
        )


def _where_a_call_runs(config, execution_mode: str) -> str:
    """The backend a call went to, as a phrase for a message."""
    if execution_mode == "local":
        return "this machine (cluster_type='local')"
    if config.cluster_type == "huggingface":
        return "HuggingFace Jobs (cluster_type='huggingface')"
    return f"{config.cluster_host} (cluster_type={config.cluster_type!r})"


def _warn_about_backend_options(kwargs: dict, config, execution_mode: str) -> None:
    """Say where a call ran when an option suggests it was meant elsewhere.

    ``@cluster(cluster_type=...)`` is reported with the other unrecognised
    options, but "no effect" did not say what to do instead or where the
    function went; and ``hf_flavor`` off HuggingFace was taken silently.
    """
    where = _where_a_call_runs(config, execution_mode)
    if "cluster_type" in kwargs:
        logger.warning(
            "@cluster(cluster_type=%r) does not choose a backend: the backend "
            "is set with clustrix.configure(cluster_type=...); this call ran "
            "on %s.",
            kwargs["cluster_type"],
            where,
        )
    for option in ("hf_flavor", "hf_timeout"):
        if option in kwargs and config.cluster_type != "huggingface":
            logger.warning(
                "@cluster(%s=%r) is ignored: it applies only to HuggingFace "
                "Jobs, and this call ran on %s.",
                option,
                kwargs[option],
                where,
            )


def _choose_execution_mode(config, func: Callable, args: tuple, kwargs: dict) -> str:
    """
    Choose between local and remote execution.

    Args:
        config: Cluster configuration
        func: Function to execute
        args: Function arguments
        kwargs: Function keyword arguments

    Returns:
        'local' or 'remote'
    """
    # Some backends reach their compute over an HTTP API rather than SSH, so
    # they legitimately have no cluster_host. Without this they fall into the
    # "no cluster configured" branch below and run on the caller's machine --
    # silently, while reporting success, which is the worst possible outcome
    # for someone who asked for remote execution.
    if config.cluster_type in HOSTLESS_CLUSTER_TYPES:
        return "remote"

    # If no cluster is configured, use local execution
    if not config.cluster_host:
        return "local"

    # Check if there's a preference for local parallel execution
    if hasattr(config, "prefer_local_parallel") and config.prefer_local_parallel:
        return "local"

    # Default to remote execution when cluster is available
    return "remote"


def _requested_cores(
    cores: Optional[int], config, reported: Dict[tuple, int]
) -> Optional[_CoreRequest]:
    """The worker count the caller asked for, and where they asked for it.

    Two places count as asking. ``@cluster(cores=N)`` is the obvious one. A
    ``default_cores`` the user set -- with ``configure()``, a constructor or
    a file -- is the other: someone who wrote ``configure(default_cores=8)``
    and got one core in silence has exactly the complaint #152 is about. The
    value nobody set is not an instruction, whatever number it holds
    (:func:`clustrix.config.default_cores_were_given`).
    """
    if cores is not None:
        return _CoreRequest(cores, f"@cluster(cores={cores})", reported)
    if default_cores_were_given(config):
        default = config.default_cores
        return _CoreRequest(default, f"configure(default_cores={default})", reported)
    return None


def _warning_reaches_someone() -> bool:
    """Whether a ``logger.warning`` issued right now would actually be emitted.

    ``isEnabledFor`` is only half the question. The other half is whether any
    handler will do anything with the record, and the standard library's own
    idiom for a quiet library makes the two answers disagree: with
    ``logging.getLogger("clustrix").addHandler(logging.NullHandler())`` and no
    handler configured above it, the level test passes, ``callHandlers`` finds
    the null handler, and *because it found one* it does not fall back to
    ``logging.lastResort``. Nothing is emitted. Spending the one-per-reason
    budget there rebuilds exactly the silence the budget was added to prevent
    (#152): zero warnings delivered, and then permanent silence once the caller
    wires up a handler that would have shown them.

    This walks the chain ``Logger.callHandlers`` walks and asks the same
    questions of it, so the two cannot disagree.

    **Filters are the one question this cannot answer, so it declines to
    guess.** ``Logger.handle`` runs this logger's own filters before
    ``callHandlers``, and ``Handler.handle`` runs each handler's filters before
    ``emit``; either can drop the record. A filter is arbitrary caller code
    that takes a ``LogRecord``, so the only way to learn its verdict is to
    build the record and run it -- and running it here would run it twice for
    every message that does get logged. That is not free: a filter that counts,
    rate-limits, de-duplicates or mutates the record would see double, and a
    rate-limiting filter would have its own budget spent by the very check that
    exists to protect a budget. So a filter that stands between this record and
    a handler makes the answer "no": the reason stays unreported and speaks
    again next time. That direction is deliberate. Being wrong towards *False*
    costs a repeated message; being wrong towards *True* spends the one message
    on a record nothing received, which is #152's silence rebuilt inside the
    fix for it (see ``_warn_cores_unused``). Only filters on this logger and on
    the handlers themselves count -- ``callHandlers`` never consults an
    ancestor logger's filters, so neither does this.
    """
    if not logger.isEnabledFor(logging.WARNING):
        return False

    if logger.filters:
        return False

    current: Optional[logging.Logger] = logger
    found_a_handler = False
    while current is not None:
        for handler in current.handlers:
            found_a_handler = True
            if (
                handler.level <= logging.WARNING
                and not handler.filters
                and not isinstance(handler, logging.NullHandler)
            ):
                return True
        if not current.propagate:
            break
        current = current.parent

    if found_a_handler:
        # Handlers exist, none of them will emit this, and their existence is
        # what stops ``lastResort`` from stepping in.
        return False

    last_resort = logging.lastResort
    return (
        last_resort is not None
        and last_resort.level <= logging.WARNING
        and not last_resort.filters
    )


def _warn_cores_unused(request: Optional[_CoreRequest], because: str) -> None:
    """Say out loud that a requested worker count is being discarded.

    ``@cluster(cores=8)`` reads as "use eight workers". On every local route
    that runs the function once there is nothing to hand a second worker, and
    the number used to be dropped in silence -- the shape of defect this
    project keeps finding (#152). The caller gets one message naming the
    single condition under which ``cores`` does change local behaviour.

    A request of 1 is not a request for a second worker, so nothing is said
    about it: one worker is what every one of these routes already provides.

    Each ``(where, because)`` pair is reported **once per decorated function**
    once a listener has been confirmed for it (and at most
    ``UNCONFIRMED_REPEAT_LIMIT`` times before that; see below).
    The point of the message is to tell the caller something they did not know;
    repeating it on every iteration of their loop is how a warning gets
    filtered out mentally, and the local path is exactly where a decorated
    function gets called in a tight loop. A different request -- a
    ``configure(default_cores=...)`` changed between calls, say -- is a
    different pair and speaks again, and every separately decorated function
    starts with its own empty record.

    The budget is spent at **delivery**, not at the attempt. Recording the key
    unconditionally meant that a first call made before the caller had turned
    warnings on burned the single message on a record nothing was listening
    for, and the fifty calls after ``logging.basicConfig()`` were then silent:
    zero warnings delivered, which is #152's silence rebuilt by the fix for it.
    ``_warning_reaches_someone`` asks the whole of that question -- see there
    for why the level test alone is only half of it.

    A reason the gate could not vouch for is spoken again -- but not forever.
    The gate answers "no" to any filter it declines to run, so a filter that
    in fact passes the record leaves the caller hearing the message while the
    budget stays unspent; the reason is then said again on the next call, and
    the next, which is the tight local loop this throttle exists to protect
    with the throttle switched off. So an unconfirmed reason is spoken
    ``UNCONFIRMED_REPEAT_LIMIT`` times and then left alone. The cap can only
    ever remove *repeats*: the first delivery is made before any counting can
    stop it, and a confirmed listener arriving later -- the filter removed,
    ``basicConfig`` called -- takes the ``_warning_reaches_someone`` branch,
    which the cap does not guard. The failure this fix exists to prevent is
    silence, and the cap cannot cause it.

    The number of keys is not bounded, and deliberately. A key is a pair of
    short strings, and a new one only appears when the caller changes what they
    asked for between calls; the pathological case is a loop that calls
    ``configure(default_cores=k)`` with a fresh ``k`` every iteration, which
    retains one small tuple per distinct ``k``. Capping that would mean either
    dropping keys -- and a dropped key speaks again, which is the repetition
    the throttle exists to stop -- or refusing to report a genuinely new
    request. Neither trade is worth a few hundred bytes.
    """
    if request is None or request.value <= 1:
        return
    key = (request.where, because)
    spoken = request.reported.get(key, 0)
    if spoken == _HEARD:
        return
    if _warning_reaches_someone():
        request.reported[key] = _HEARD
    elif spoken >= UNCONFIRMED_REPEAT_LIMIT:
        return
    else:
        request.reported[key] = spoken + 1
    logger.warning(
        "%s has no effect here: %s. Locally, cores is the number of worker "
        "processes a loop in the function is divided among; with no loop that "
        "can be divided, the function runs once, in this process. "
        "clustrix.explain(function) says why a loop was not divided.",
        request.where,
        because,
    )


#: Below this much measured work, a loop is not divided among workers:
#: handing chunks out and collecting them back would cost more than it saves.
#: The first call of a function divides its loop and measures it; later calls
#: divide only when the measurement says the loop is long enough, and an
#: undivided run is timed too.
MIN_SECONDS_WORTH_DIVIDING = 0.2


def _run_split_locally(
    func: Callable,
    args: tuple,
    kwargs: dict,
    job_config: dict,
    requested: Optional[_CoreRequest] = None,
    gpu_devices: Optional[List[str]] = None,
    assign_gpus: bool = False,
) -> Any:
    """Run ``func`` here with its loop divided among worker processes.

    ``cores`` is the number of workers (``-1``: every CPU this process may
    use). The code around the loop runs in this process, as it would have.

    ``gpu_devices`` are the devices a ``gpus=N`` request may use, ``N`` to
    a worker. ``assign_gpus`` -- no ``gpus`` was given -- gives each worker
    one of the GPUs this process may use, in turn, when there are any
    (:func:`clustrix.utils.one_gpu_per_worker`); the number of workers is
    still the number of CPUs.

    The first call of a function divides its loop and measures, in the
    workers, what an iteration costs. A later call whose loop that
    measurement says is too short to be worth dividing runs it in this
    process instead -- a small decorated function called thousands of times
    must not pay for a pool each time -- and is timed too, so a loop that
    has become expensive is divided again on the call after. Either way the
    result is what a direct call returns.

    What the iterations print is shown once the loop is done, in iteration
    order -- unless the split is then abandoned, in which case the loop is
    about to run again here and print it all itself.
    """
    name = getattr(func, "__name__", repr(func))
    plan = _plan_for(func)
    if not plan.parallelizable:
        _warn_cores_unused(requested, f"{name} has no loop that can be split")
        logger.info("%s runs unsplit.\n%s", name, plan.explain())
        return func(*args, **kwargs)

    if _runs_undivided(func, job_config.get("trust", ())):
        return func(*args, **kwargs)

    if in_worker():
        # This call is itself an iteration of a loop that is already divided
        # among workers. Dividing again would start ``cores`` processes in
        # each of them for the same CPUs.
        logger.info(
            "%s runs unsplit: it was called from a loop that is already "
            "divided among worker processes.",
            name,
        )
        return func(*args, **kwargs)

    cores = job_config.get("cores") or 1
    workers = available_cpus() if cores == -1 else min(cores, available_cpus())
    if workers < 2:
        _warn_cores_unused(requested, "only one CPU is available to this process")
        return func(*args, **kwargs)

    shared_devices = one_gpu_per_worker(
        local_gpu_devices() if assign_gpus else [], workers
    )
    if gpu_devices is not None:
        # One worker per group of devices, each started seeing only its own.
        groups = gpu_device_groups(gpu_devices, job_config["gpus"], workers)
        if len(groups) < 2:
            logger.info(
                "%s runs unsplit: there are GPUs for one piece at a time.", name
            )
            return func(*args, **kwargs)
        workers = len(groups)
        pool = gpu_pool(groups)
    elif shared_devices:
        logger.info(
            "%s: its loop is divided among %d worker processes, given "
            "CUDA_VISIBLE_DEVICES %s in turn; pass gpus=N to give each "
            "worker N devices of its own.",
            name,
            workers,
            ", ".join(shared_devices),
        )
        pool = gpu_pool(shared_devices)
    else:
        pool = shared_pool(workers)

    def should_split(total: int) -> bool:
        known = _SECONDS_PER_ITERATION.get(func.__code__)
        if known is None or known * total >= MIN_SECONDS_WORTH_DIVIDING:
            return True
        logger.info(
            "%s: its loop is too short to be worth dividing "
            "(about %.3fs in all); it runs in this process.",
            name,
            known * total,
        )
        return False

    def on_unsplit(total: int, seconds: float) -> None:
        _SECONDS_PER_ITERATION[func.__code__] = seconds / total
        if seconds >= MIN_SECONDS_WORTH_DIVIDING:
            # Decided from an earlier, shorter call (a smoke test with small
            # inputs, say): this one was worth dividing after all.
            logger.warning(
                "%s: its loop ran in this process, undivided, because an "
                "earlier call measured it as too short to be worth dividing; "
                "this call took %.1fs. The next call is divided.",
                name,
                seconds,
            )

    def map_chunks(body: Callable, env: dict, chunks: List[Sequence[Any]]) -> list:
        printed: List[TaskOutput] = []

        def show() -> None:
            for output in printed:
                output.replay(func.__code__.co_filename, func.__module__)

        try:
            results = pool.map(
                body,
                [(env, chunk) for chunk in chunks],
                emit=printed.append,
                limit=workers,
            )
        except NotPicklable as error:
            # Something the loop reads cannot leave this process (a lock, an
            # open file). A direct call works, so this one must too.
            raise parallelize.CannotShip(str(error)) from error
        except NotLoadable as error:
            # Something left this process as a name only it can resolve. It
            # runs here, where the name means what the caller meant.
            raise parallelize.CannotShip(
                f"{error}. Pieces that were loaded ran, so anything they do "
                "besides computing (writing a file, calling a service) "
                "happened in that attempt as well"
            ) from error
        except BaseException as error:
            # What the iterations up to the failing one printed is part of
            # what a direct call would have shown before raising -- if this
            # error is what the call raises. ``parallelize.run`` may instead
            # run the loop again in order here, which prints it all itself.
            failed.append((error, show))
            raise
        # The loop's own time, as each piece measured it around its ``for``:
        # not starting workers, shipping the arguments, or the checks each
        # piece makes before and after its iterations (a fingerprint of a
        # large value can take longer than the iterations themselves).
        _SECONDS_PER_ITERATION[func.__code__] = sum(
            result[3] for result in results
        ) / sum(len(chunk) for chunk in chunks)
        if not parallelize.will_be_abandoned(results):
            show()
        return results

    failed: List[Tuple[BaseException, Callable[[], None]]] = []
    try:
        return parallelize.run(
            plan,
            func,
            args,
            kwargs,
            map_chunks,
            jobs=workers,
            on_fallback=_abandon(func, job_config.get("trust", ())),
            should_split=should_split,
            on_unsplit=on_unsplit,
            trust=job_config.get("trust", ()),
        )
    except BaseException as error:
        if failed and failed[0][0] is error:
            failed[0][1]()
        raise
