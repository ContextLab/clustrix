"""Simplified asynchronous cluster executor using threading for non-blocking submission."""

import contextvars
import copy
import threading
import time
import logging
import weakref
from typing import Any, Dict, List, Optional, Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_for_futures
from concurrent.futures import TimeoutError as FutureTimeoutError

from .config import ClusterConfig
from .executor import ClusterExecutor
from .progress import Progress

logger = logging.getLogger(__name__)


class AsyncJobResult:
    """Represents the result of an asynchronously submitted job."""

    def __init__(
        self,
        future: Future,
        job_id: str,
        config: Optional[ClusterConfig] = None,
        progress: Optional[Dict[str, Any]] = None,
    ):
        self._future = future
        self.job_id = job_id
        # The configuration the job was submitted under, and what the worker
        # thread has learnt about the remote job (``_execute_job_sync``).
        self._config = config
        self._progress: Dict[str, Any] = progress if progress is not None else {}
        self._progress.setdefault("lock", threading.Lock())
        self._start_time = time.time()

    @property
    def key(self) -> Optional[str]:
        """The call key of the job's record (ssh/slurm), once it is submitted.

        What ``clustrix.status``, ``clustrix.cancel`` and ``clustrix.resume``
        (and ``clustrix status KEY`` / ``clustrix cancel KEY``) take.
        """
        return self._progress.get("key")

    @property
    def scheduler_job_id(self) -> Optional[str]:
        """The backend's id for the job (SLURM job id, ssh job id, HF job id).

        ``None`` until the job is submitted, and for a call run on this
        machine. ``job_id`` is this handle's own name (``async_...``),
        which ``get_active_jobs`` and ``wait_for_all`` are keyed by.
        """
        return self._progress.get("job_id")

    def status(self) -> str:
        """What the remote job is doing now, asked of the backend; never waits.

        ``queued``, ``running``, ``completed``, ``failed``, ``cancelled`` or
        ``unknown``. Where :meth:`get_status` reports this process's view --
        ``running`` from the moment of submission -- this asks the scheduler
        (ssh/slurm, through the job's record: ``clustrix.status``) or the
        HuggingFace API, so a job still in the queue reads ``queued``.
        Before the job reaches the backend it is ``queued``; a job run on
        this machine has no backend and reports :meth:`get_status`.
        """
        if self._future.done() or self._config is None or self._progress.get("cancel"):
            return self.get_status()
        if self._config.cluster_type == "local":
            return self.get_status()
        from .job_status import status_under

        key = self._progress.get("key")
        if key is not None:
            return status_under(key, self._config)["live"] or "unknown"
        remote_id = self._progress.get("job_id")
        if self._config.cluster_type == "huggingface" and remote_id:
            from .hf_jobs import HFJobsManager

            try:
                return HFJobsManager(self._config).get_job_status(remote_id)
            except Exception as error:  # noqa: BLE001 - a status is never fatal
                logger.info("Could not ask for %s's status: %s", remote_id, error)
                return "unknown"
        if remote_id:
            # Submitted, but no record to ask through (an untrusted
            # configuration directory, or a call that could not be keyed).
            return "unknown"
        return "queued"

    def is_complete(self) -> bool:
        """Check if the job has completed."""
        return self._future.done()

    def get_status(self) -> str:
        """Get current job status: running, completed, failed or cancelled."""
        # Asked first: ``Future.exception()`` on a cancelled future raises
        # CancelledError -- a BaseException -- so a job the caller had just
        # cancelled successfully blew up the next time its status was read.
        if self._future.cancelled() or self._progress.get("cancel"):
            return "cancelled"
        if self._future.done():
            if self._future.exception():
                return "failed"
            return "completed"
        return "running"

    def get_result(self, timeout: Optional[float] = None) -> Any:
        """
        Get job result, optionally with timeout.

        Args:
            timeout: Maximum time to wait in seconds

        Returns:
            Job result

        Raises:
            TimeoutError: If timeout exceeded. The job goes on.
            RuntimeError: If the job was cancelled.
            KeyboardInterrupt: Ctrl-C while waiting; the job is cancelled
                first (:meth:`cancel`), as a waiting call's jobs are.
            Exception: what the job raised, of its own type, as a call that
                waits re-raises it (for a remote job, with the remote
                traceback in its notes), with a note naming this job.
        """
        try:
            return self._future.result(timeout=timeout)
        except KeyboardInterrupt:
            if self.cancel():
                logger.warning("Interrupted: cancelled job %s", self._named())
            raise
        except FutureTimeoutError:
            # Convert concurrent.futures.TimeoutError to builtin TimeoutError
            raise TimeoutError(
                f"Job {self.job_id} did not complete within {timeout} seconds"
            )
        except CancelledError:
            # Not an Exception subclass, so the clause below never saw it
            # and it escaped to the caller as a bare BaseException.
            raise RuntimeError(f"Job {self.job_id} was cancelled") from None
        except Exception as error:
            # Its own type, as a waiting call raises it. It used to be
            # wrapped in RuntimeError, which an ``except ValueError`` around
            # the call never caught.
            note = f"(raised by async job {self._named()})"
            if hasattr(error, "add_note") and note not in getattr(
                error, "__notes__", ()
            ):
                error.add_note(note)  # Python 3.11+
            raise

    def _named(self) -> str:
        remote_id = self.scheduler_job_id
        return f"{self.job_id}, {remote_id}" if remote_id else self.job_id

    def cancel(self) -> bool:
        """Stop the job, on the cluster too; ``True`` when it was stopped.

        A job not yet started is never submitted. A submitted one is stopped
        as an interrupted call stops it (``scancel``, a kill of its process
        on an ssh host, or a HuggingFace cancel), its record says
        ``cancelled``, and :meth:`get_result` raises. A job that has already
        completed or failed is left alone and this returns ``False``. Asked
        while the job is still being submitted (building its environment,
        uploading), it returns ``True`` and the job is stopped as soon as
        the scheduler has given it an id. A call run on this machine cannot
        be stopped once it has started (``False``).
        """
        if self._future.cancel():
            logger.info(f"Cancelled job {self.job_id} before it was submitted")
            return True
        if self._future.done() or self._config is None:
            return False
        if self._config.cluster_type == "local":
            return False
        progress = self._progress
        with progress["lock"]:
            executor = progress.get("executor")
            remote_id = progress.get("job_id")
            progress["cancel"] = True
        if executor is None or remote_id is None:
            logger.info(
                "Job %s is still being submitted; it will be cancelled as soon "
                "as it has a job id.",
                self.job_id,
            )
            return True
        if _stop_remote(executor, remote_id):
            logger.info(f"Cancelled job {self.job_id} ({remote_id})")
            return True
        with progress["lock"]:
            progress["cancel"] = False
        return False

    def get_runtime(self) -> float:
        """Get current runtime in seconds."""
        return time.time() - self._start_time

    def wait(self, timeout: Optional[float] = None) -> Any:
        """Wait for completion and return result (alias for get_result)."""
        return self.get_result(timeout)


def _stop_remote(executor: ClusterExecutor, remote_id: str) -> bool:
    """Cancel a submitted job and end the wait for it; whether it was."""
    from .decorator import _cancel_abandoned

    if not _cancel_abandoned(executor, [remote_id]):
        return False
    executor.stop_waiting.set()
    return True


#: Every async executor, for the notice at exit (``_say_what_exit_waits_for``).
_EXECUTORS: "weakref.WeakSet[SimpleAsyncClusterExecutor]" = weakref.WeakSet()


def _outstanding() -> List[AsyncJobResult]:
    return [
        result
        for executor in list(_EXECUTORS)
        for result in executor._tracked().values()
        if not result.is_complete()
    ]


def _say_what_exit_waits_for() -> None:
    """Say which jobs Python waits for at exit; Ctrl-C or SIGTERM cancels them.

    The thread pool's threads are joined when the interpreter exits, so a
    script that ends with an ``async_submit=True`` job outstanding waited
    for it in silence, and Ctrl-C then left the job running on the cluster.
    This runs just before that join and does the waiting itself, so that
    Ctrl-C -- and SIGTERM, as for a waiting call
    (``decorator._sigterm_stops_the_call``) -- cancels the jobs. After
    SIGTERM the process still ends by that signal.
    """
    from .decorator import _sigterm_stops_the_call, _Terminated

    waiting = _outstanding()
    if not waiting:
        return
    _announce(waiting)
    with _sigterm_stops_the_call():
        try:
            wait_for_futures([result._future for result in waiting])
        except (KeyboardInterrupt, _Terminated):
            for result in waiting:
                if result.cancel():
                    logger.warning("Cancelled %s", result._named())
            # The pool's threads are joined next; a cancelled job's wait
            # ends at its next poll. After SIGTERM the signal is sent again
            # as the block ends, and the process ends by it.


def _announce(waiting: List[AsyncJobResult]) -> None:
    lines = []
    for result in waiting:
        remote_id = result.scheduler_job_id
        if result._config is None:
            where = "running on this machine"
        elif remote_id is None:
            where = (
                f"{result._config.cluster_type} job still being submitted "
                "(`clustrix jobs` lists its key once it has a job id)"
            )
        else:
            where = f"{result._config.cluster_type} job {remote_id}"
        key = f", key {result.key}" if result.key else ""
        lines.append(f"  {result.job_id}: {where}{key}")
    logger.warning(
        "Python is exiting and first waits for %d async @cluster job(s) to "
        "finish:\n%s\nPress Ctrl-C (or send SIGTERM) to cancel them -- each is stopped on its "
        "cluster and recorded as cancelled -- and exit; a call running on "
        "this machine runs to its end. Killing this process instead leaves "
        "a cluster job running: `clustrix cancel KEY` stops it, and an "
        "identical call, or clustrix.resume(KEY), collects its result.",
        len(waiting),
        "\n".join(lines),
    )


# Run by threading's shutdown before it joins non-daemon threads -- the
# hook concurrent.futures itself uses to wait for its pools. Registered
# after concurrent.futures.thread is imported (above), so it runs first.
threading._register_atexit(_say_what_exit_waits_for)  # type: ignore[attr-defined]


class SimpleAsyncClusterExecutor:
    """
    Simplified asynchronous cluster executor using threading.

    This version uses a thread pool to submit jobs asynchronously without
    the complexity of meta-jobs. Jobs are submitted in background threads
    and return AsyncJobResult objects immediately.
    """

    def __init__(self, config: ClusterConfig, max_workers: int = 4):
        self.config = config
        self.max_workers = max_workers
        self._thread_pool = ThreadPoolExecutor(max_workers=max_workers)
        self._active_jobs: Dict[str, AsyncJobResult] = {}
        self._job_counter = 0
        self._lock = threading.Lock()
        _EXECUTORS.add(self)

    def submit_job_async(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        job_config: dict,
        run_here: bool = False,
        messages: Optional[Progress] = None,
    ) -> AsyncJobResult:
        """
        Submit a job asynchronously.

        Args:
            func: Function to execute
            args: Function arguments
            kwargs: Function keyword arguments
            job_config: Job configuration
            run_here: Call ``func`` on this machine, whatever the
                configuration this executor was built with says. ``@cluster``
                passes it for a call it has already decided runs here.
            messages: What tells the user how the job is going; without
                one, nothing is printed.

        Returns:
            AsyncJobResult that can be used to check status and get results
        """
        with self._lock:
            self._job_counter += 1
            job_id = f"async_{int(time.time())}_{self._job_counter}"

        # The configuration is read now, not when a worker thread picks the
        # job up, and it is a copy: ``self.config`` may be replaced meanwhile
        # (the shared executor follows ``load_config``), and ``configure()``
        # changes the live object in place, so holding the object itself
        # left a queued job to run wherever was configured when a worker
        # reached it. A deep copy keeps the instance's own attributes,
        # including the record of where its host came from.
        config = copy.deepcopy(self.config)
        progress: Dict[str, Any] = {"lock": threading.Lock()}
        # Run in a copy of the caller's context: the ``decimal`` context
        # and NumPy's error state are per thread (context variables), and a
        # direct call computes under the caller's.
        future = self._thread_pool.submit(
            contextvars.copy_context().run,
            self._execute_job_sync,
            func,
            args,
            kwargs,
            job_config,
            job_id,
            run_here,
            config,
            progress,
            messages,
        )

        # Create result object
        result = AsyncJobResult(future, job_id, None if run_here else config, progress)

        # Track the job. With cleanup_on_success, which is the default, a
        # job that ran is forgotten as soon as it finishes: this executor is
        # shared by the whole process, and a handle kept here keeps its
        # result alive for as long as the process runs. The caller's own
        # handle is what the result is collected through. A cancelled job
        # holds no result and stays countable until get_active_jobs().
        with self._lock:
            self._active_jobs[job_id] = result
        if config.cleanup_on_success:
            future.add_done_callback(
                lambda done: None if done.cancelled() else self._forget(job_id)
            )

        logger.info(f"Submitted async job {job_id}")
        return result

    def _execute_job_sync(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        job_config: dict,
        job_id: str,
        run_here: bool = False,
        config: Optional[ClusterConfig] = None,
        progress: Optional[Dict[str, Any]] = None,
        messages: Optional[Progress] = None,
    ) -> Any:
        """
        Execute a job synchronously in a background thread.

        This method runs in a separate thread and uses either local execution
        or the regular ClusterExecutor based on ``config``, the configuration
        the job was submitted under (``self.config`` when not given).
        """
        if config is None:
            config = self.config
        try:
            logger.debug(f"Starting execution of job {job_id} in thread")

            # Here only when asked for, or configured. "No cluster_host" is
            # not "local": a HuggingFace configuration has none, and was run
            # on this machine; an ssh or slurm one without a host is refused
            # by ClusterExecutor rather than quietly run here.
            if run_here or config.cluster_type == "local":
                # Local execution in background thread
                logger.debug(f"Executing job {job_id} locally in background thread")
                result = func(*args, **kwargs)
                logger.info(f"Local job {job_id} completed successfully")
                return result
            else:
                # Remote execution via cluster
                executor = ClusterExecutor(config, messages)

                # Import here to avoid circular imports
                from .decorator import _submit_or_adopt

                # Submitted -- or taken back -- with a job record, as a
                # waiting call is (#183): ``AsyncJobResult.status`` asks
                # through it, and a lost process can be resumed.
                actual_job_id, record = _submit_or_adopt(
                    executor, func, args, kwargs, job_config
                )
                cancel_now = False
                if progress is not None:
                    # Under the lock ``AsyncJobResult.cancel`` takes: a
                    # cancel asked for during submission is carried out here.
                    with progress["lock"]:
                        progress["job_id"] = actual_job_id
                        progress["key"] = record.key if record is not None else None
                        progress["executor"] = executor
                        cancel_now = bool(progress.get("cancel"))
                logger.debug(f"Job {job_id} submitted to cluster as {actual_job_id}")
                if cancel_now and _stop_remote(executor, actual_job_id):
                    raise CancelledError(f"Job {job_id} was cancelled")

                # Wait for completion and get result
                result = executor.wait_for_result(actual_job_id)
                executor.progress.finished()

                logger.info(f"Job {job_id} completed successfully")
                return result

        except Exception as e:
            if progress is not None and progress.get("cancel"):
                # Stopped by AsyncJobResult.cancel: the wait saw it end.
                raise CancelledError(f"Job {job_id} was cancelled") from e
            logger.error(f"Job {job_id} failed: {e}")
            raise
        finally:
            # Clean up executor resources
            if "executor" in locals():
                executor.disconnect()

    def _forget(self, job_id: str) -> None:
        with self._lock:
            self._active_jobs.pop(job_id, None)

    def _tracked(self) -> Dict[str, AsyncJobResult]:
        """A copy to iterate: jobs finishing on worker threads remove
        themselves from the original."""
        with self._lock:
            return dict(self._active_jobs)

    def get_active_jobs(self) -> Dict[str, AsyncJobResult]:
        """Get dictionary of active job IDs and their results."""
        if self.config.cleanup_on_success:
            for job_id, result in self._tracked().items():
                if result.is_complete():
                    self._forget(job_id)
        return self._tracked()

    def wait_for_all(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        """
        Wait for all active jobs to complete.

        Args:
            timeout: Maximum time to wait in seconds

        Returns:
            Dictionary mapping job IDs to results
        """
        results = {}
        start_time = time.time()

        for job_id, result in self._tracked().items():
            remaining_timeout = None
            if timeout:
                elapsed = time.time() - start_time
                remaining_timeout = max(0, timeout - elapsed)

            try:
                results[job_id] = result.get_result(remaining_timeout)
            except Exception as e:
                results[job_id] = e

        return results

    def cancel_all(self) -> int:
        """Cancel all active jobs."""
        cancelled_count = 0
        for result in self._tracked().values():
            if result.cancel():
                cancelled_count += 1

        return cancelled_count

    def get_status_summary(self) -> Dict[str, int]:
        """Get summary of job statuses."""
        summary = {"running": 0, "completed": 0, "failed": 0, "cancelled": 0}

        for result in self._tracked().values():
            status = result.get_status()
            if status in summary:
                summary[status] += 1

        return summary

    def shutdown(self, wait: bool = True):
        """Shutdown the async executor."""
        logger.info("Shutting down async executor")
        self._thread_pool.shutdown(wait=wait)

    # Context-manager support. Every instance owns a ThreadPoolExecutor, and
    # nothing called shutdown() -- clustrix/decorator.py built a fresh one on
    # every async submission and dropped it, so a long-running session
    # accumulated four worker threads per call. `with` makes the lifetime
    # explicit for callers who can bound it; the decorator, which cannot
    # (the work outlives the call), reuses one shared instance instead.
    def __enter__(self) -> "SimpleAsyncClusterExecutor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.shutdown()


# Backward compatibility alias
AsyncClusterExecutor = SimpleAsyncClusterExecutor
