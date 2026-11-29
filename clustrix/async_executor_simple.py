"""Simplified asynchronous cluster executor using threading for non-blocking submission."""

import copy
import threading
import time
import logging
from typing import Any, Dict, Optional, Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError

from .config import ClusterConfig
from .executor import ClusterExecutor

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
        self._start_time = time.time()

    @property
    def key(self) -> Optional[str]:
        """The call key of the job's record (ssh/slurm), once it is submitted."""
        return self._progress.get("key")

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
        if self._future.done() or self._config is None:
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
        if self._future.cancelled():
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
            TimeoutError: If timeout exceeded
            RuntimeError: If job failed or was cancelled. For a failure the
                exception the job raised is ``__cause__``.
        """
        try:
            return self._future.result(timeout=timeout)
        except FutureTimeoutError:
            # Convert concurrent.futures.TimeoutError to builtin TimeoutError
            raise TimeoutError(
                f"Job {self.job_id} did not complete within {timeout} seconds"
            )
        except CancelledError:
            # Not an Exception subclass, so the clause below never saw it
            # and it escaped to the caller as a bare BaseException.
            raise RuntimeError(f"Job {self.job_id} was cancelled") from None
        except Exception as e:
            # Handle other exceptions from the job execution
            raise RuntimeError(f"Job {self.job_id} failed: {e}") from e

    def cancel(self) -> bool:
        """Cancel the job if still running."""
        if not self._future.done():
            cancelled = self._future.cancel()
            if cancelled:
                logger.info(f"Cancelled job {self.job_id}")
            return cancelled
        return False

    def get_runtime(self) -> float:
        """Get current runtime in seconds."""
        return time.time() - self._start_time

    def wait(self, timeout: Optional[float] = None) -> Any:
        """Wait for completion and return result (alias for get_result)."""
        return self.get_result(timeout)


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

    def submit_job_async(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        job_config: dict,
        run_here: bool = False,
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
        progress: Dict[str, Any] = {}
        future = self._thread_pool.submit(
            self._execute_job_sync,
            func,
            args,
            kwargs,
            job_config,
            job_id,
            run_here,
            config,
            progress,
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
                executor = ClusterExecutor(config)

                # Import here to avoid circular imports
                from .decorator import _submit_or_adopt

                # Submitted -- or taken back -- with a job record, as a
                # waiting call is (#183): ``AsyncJobResult.status`` asks
                # through it, and a lost process can be resumed.
                actual_job_id, record = _submit_or_adopt(
                    executor, func, args, kwargs, job_config
                )
                if progress is not None:
                    progress["job_id"] = actual_job_id
                    progress["key"] = record.key if record is not None else None
                logger.debug(f"Job {job_id} submitted to cluster as {actual_job_id}")

                # Wait for completion and get result
                result = executor.wait_for_result(actual_job_id)

                logger.info(f"Job {job_id} completed successfully")
                return result

        except Exception as e:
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
