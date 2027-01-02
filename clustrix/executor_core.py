"""Core ClusterExecutor class that coordinates all execution types.

This module provides the main ClusterExecutor class that acts as a coordinator
for the job execution backends: ssh, slurm and huggingface. ``local`` is not
one of them: ``@cluster`` runs it on this machine (``clustrix.loop_workers``).
"""

import shlex
import threading
import time
import logging
from concurrent.futures import CancelledError
from typing import Any, Dict, Optional, Sequence, Set

import cloudpickle

from .config import validate_cluster_type
from .executor_connections import ConnectionManager
from .executor_schedulers import SchedulerManager
from .hf_jobs import HFJobsManager, UnreadableResultError
from .job_records import (
    CANCELLED,
    DELIVERED,
    FAILED,
    SUBMITTED,
    JobRecord,
    current_owner,
    is_generated_job_dir,
    owner_name,
    recorded_ids_problem,
)
from .progress import Progress
from .utils import (
    JOB_STDOUT_NAME,
    ResultTooLargeError,
    is_reserved_job_directory_name,
    loads_remote_payload,
    verify_signed_payload,
)

logger = logging.getLogger(__name__)


def terminal_safe(text: str) -> str:
    """``text`` with every non-printable character but newline and tab escaped.

    For text from the remote side shown in a terminal or log: an escape
    sequence in it would otherwise be acted on there.
    """
    return "".join(
        (
            ch
            if ch.isprintable() or ch in "\n\t"
            else ch.encode("unicode_escape").decode("ascii")
        )
        for ch in text
    )


#: The wait before the first status poll, and how fast later waits grow
#: towards ``ClusterConfig.job_poll_interval``, which is their ceiling.
FIRST_POLL_SECONDS = 1.0
POLL_BACKOFF = 1.5


class JobWaitTimeout(TimeoutError):
    """A job outlasted ``job_wait_timeout``: this client stopped waiting.

    The job is not cancelled for it, alone or as a piece of a divided loop:
    it may only be queued. Every other ``TimeoutError`` -- the environment
    build's ``venv_setup_timeout``, a socket, one the function raised -- is
    a failure, and a divided loop cancels its other pieces for it.
    """


#: Where a HuggingFace Job's result is held, in place of a remote directory.
IN_ITS_HF_FOLDER = "huggingface:"


class ClusterExecutor:
    """Handles execution of jobs on various cluster types.

    Use it as a context manager wherever the connection matters::

        with ClusterExecutor(config) as executor:
            job_id = executor.submit_job(func_data, job_config)
            result = executor.wait_for_result(job_id)

    On the way out -- including out of an exception -- the SSH transport and
    any SFTP channel are closed. ``__del__`` still calls ``disconnect()`` as a
    backstop, but a finaliser runs at an interpreter-defined time or not at
    all, so it is not a substitute for the ``with``.
    """

    def __init__(self, config, progress: Optional[Progress] = None):
        """Initialize the cluster executor.

        Args:
            config: ClusterConfig instance with execution settings
            progress: What tells the user how the call is going; without
                one, nothing is printed.
        """
        self.config = config
        self.progress = progress or Progress()

        # Initialize sub-managers
        self.connection_manager = ConnectionManager(config)
        self.scheduler_manager = SchedulerManager(config, self.connection_manager)
        self.scheduler_manager.progress = self.progress
        self.hf_jobs_manager = HFJobsManager(config)

        # Combined active jobs tracking
        self.active_jobs: Dict[str, Any] = {}
        # The job record of each job submitted or adopted with one (#183).
        self.records: Dict[str, JobRecord] = {}
        # Jobs whose delivery waits for ``deliver``: job id -> the remote
        # directory once the result is loaded, "" until then.
        self.held: Dict[str, str] = {}
        # Jobs whose directory outlives delivery (``keep_files``).
        self.kept: Set[str] = set()
        # Set by whoever cancelled this executor's job from another thread
        # (``AsyncJobResult.cancel``): the wait for it stops at its next
        # pause instead of polling on until the scheduler says it failed.
        self.stop_waiting = threading.Event()

        # Connection will be established on-demand

    def submit_job(
        self,
        func_data: Dict[str, Any],
        job_config: Dict[str, Any],
        record: Optional[JobRecord] = None,
    ) -> str:
        """
        Submit a job to the cluster.

        Args:
            func_data: Serialized function and data
            job_config: Job configuration parameters
            record: The call's job record (#183), written before the job is
                submitted and marked delivered once its result is loaded.
                ssh, slurm and HuggingFace Jobs.

        Returns:
            Job ID for tracking
        """
        # "local" is not a job backend: a @cluster call runs it on this
        # machine, its loop divided among worker processes, and never builds
        # an executor. Said before connect(), which has no host to reach.
        if self.config.cluster_type == "local":
            raise ValueError(
                "cluster_type 'local' is not submitted as a job: a @cluster "
                "call with it runs on this machine, dividing a loop among "
                "worker processes. ClusterExecutor runs ssh, slurm and "
                "huggingface jobs."
            )

        # HuggingFace Jobs talks to an HTTP API, not a host: there is nothing
        # to SSH into, and calling connect() here would fail on a config that
        # is perfectly valid for this backend.
        if self.config.cluster_type == "huggingface":
            job_id = self.hf_jobs_manager.submit_job(func_data, job_config, record)
            self._track_record(job_id, record)
            self.active_jobs[job_id] = {"manager": "huggingface", "job_id": job_id}
            self.progress.submitted(job_id, self.hf_jobs_manager.job_url(job_id))
            return job_id

        # Checked before connect(): a cluster type this executor cannot
        # dispatch used to fail *after* an SSH round trip to a host that was
        # never going to be used.
        validate_cluster_type(self.config.cluster_type)

        # Ensure connection is established for traditional cluster types
        self.connect()

        if self.config.cluster_type == "slurm":
            job_id = self.scheduler_manager.submit_slurm_job(
                func_data, job_config, record
            )
            self._track_record(job_id, record)
            self.active_jobs[job_id] = {"manager": "scheduler", "job_id": job_id}
            self.progress.submitted(job_id)
            return job_id
        elif self.config.cluster_type == "ssh":
            job_id = self.scheduler_manager.submit_ssh_job(
                func_data, job_config, record
            )
            self._track_record(job_id, record)
            self.active_jobs[job_id] = {"manager": "scheduler", "job_id": job_id}
            self.progress.submitted(job_id)
            return job_id
        else:
            raise ValueError(f"Unsupported cluster type: {self.config.cluster_type}")

    def _track_record(self, job_id: str, record: Optional[JobRecord]) -> None:
        if record is not None:
            self.records[job_id] = record

    def _recorded_dir_is_ours(self, remote_dir: Any) -> bool:
        """Whether a record's directory is one clustrix made in the work root.

        Its target was checked against this configuration when the record
        was loaded (``JobRecord.load``); its directory is checked here,
        where the verified work root is known. Connects if need be.
        """
        self.connect()
        work_root = self.connection_manager.verified_work_root(
            self.connection_manager.resolve_remote_path(self.config.remote_work_dir)
        )
        if is_generated_job_dir(remote_dir, work_root):
            return True
        logger.warning(
            "Ignoring a job record: %r is not a job directory clustrix made in %s.",
            remote_dir,
            work_root,
        )
        return False

    def recorded_job_status(self, record: JobRecord) -> str:
        """The scheduler's status of a recorded job; nothing is collected.

        Asked through the same status paths as a job this client submitted
        (``SchedulerManager.check_job_status``): ``queued``, ``running``,
        ``completed``, ``failed`` or ``unknown``. No result is downloaded or
        loaded, and the job is not kept: it is not this client's to wait for.

        Raises:
            ValueError: the record has no job id, or names a directory that
                is not a job directory clustrix made in the work root.
        """
        if self.config.cluster_type == "huggingface":
            return self.hf_jobs_manager.get_job_status(self._recorded_hf_id(record))
        job_id = self._recorded_job_id(record)
        self.scheduler_manager.active_jobs[job_id] = record.job_info()
        try:
            return self.scheduler_manager.check_job_status(job_id)
        finally:
            self.scheduler_manager.active_jobs.pop(job_id, None)

    def track_recorded(self, record: JobRecord) -> str:
        """Take on a recorded job so it can be cancelled; returns its job id.

        Nothing is waited for or collected. Raises as
        :meth:`recorded_job_status` does.
        """
        if self.config.cluster_type == "huggingface":
            return self._track_hf(record, record.data.get("hf_folder"))
        job_id = self._recorded_job_id(record)
        self.scheduler_manager.active_jobs[job_id] = record.job_info()
        self.active_jobs[job_id] = {"manager": "scheduler", "job_id": job_id}
        self.records[job_id] = record
        return job_id

    def _recorded_hf_id(self, record: JobRecord) -> str:
        """A recorded HuggingFace job's id, once the record can be trusted.

        As :meth:`_recorded_dir_is_ours` for ssh/slurm: the record names
        what is asked about, cancelled and deleted
        (``HFJobsManager.recorded_job_problem``).
        """
        job_id = record.data.get("job_id")
        if not job_id:
            raise ValueError("the record was never given a job id")
        problem = self.hf_jobs_manager.recorded_job_problem(
            job_id, record.data.get("hf_folder")
        )
        if problem is not None:
            raise ValueError(f"the job record {record.key[:12]} is refused: {problem}")
        return str(job_id)

    def _track_hf(self, record: JobRecord, folder: Optional[Dict[str, str]]) -> str:
        job_id = self._recorded_hf_id(record)
        self.hf_jobs_manager.track(job_id, record.data["result_key"], folder)
        self.active_jobs[job_id] = {"manager": "huggingface", "job_id": job_id}
        self.records[job_id] = record
        return job_id

    def _adopt_hf(self, record: JobRecord) -> Optional[str]:
        """:meth:`adopt` for HuggingFace Jobs: no directory, only the API.

        A delivered result is in the job's folder only when the call that
        collected it also asked for reuse (``keep_files``).
        """
        try:
            job_id = self._recorded_hf_id(record)
        except ValueError as refused:
            logger.warning("Ignoring a job record: %s.", refused)
            return None
        status = self.hf_jobs_manager.get_job_status(job_id)
        delivered = record.state == DELIVERED
        self._track_hf(record, record.data.get("hf_folder"))
        if status == "failed" and not self.hf_jobs_manager.has_result(
            job_id, returned=True
        ):
            logger.info(
                "The HuggingFace Job recorded for this call (%s) failed or was "
                "cancelled; submitting it again.",
                job_id,
            )
            self.hf_jobs_manager.discard(job_id)
            del self.active_jobs[job_id], self.records[job_id]
            record.save(state=FAILED)
            return None
        if status == "completed" and not self.hf_jobs_manager.has_result(job_id):
            logger.info(
                "The HuggingFace Job recorded for this call (%s) has no result "
                "to read%s; submitting it again.",
                job_id,
                ": it was deleted when it was delivered" if delivered else "",
            )
            del self.active_jobs[job_id], self.records[job_id]
            return None
        logger.info(
            "%s HuggingFace Job %s, recorded for this call (status %s) instead "
            "of submitting it again.",
            "Reusing the delivered result of" if delivered else "Resuming",
            job_id,
            status,
        )
        return job_id

    def _recorded_job_id(self, record: JobRecord) -> str:
        job_id = record.data.get("job_id")
        if not job_id:
            raise ValueError("the record was never given a job id")
        problem = recorded_ids_problem(record.data)
        if problem is not None:
            raise ValueError(f"the job record {record.key[:12]} is refused: {problem}")
        if not self._recorded_dir_is_ours(record.data.get("remote_dir")):
            raise ValueError("the record names a directory clustrix did not make")
        return job_id

    def adopt(self, record: JobRecord, reuse: bool = False) -> Optional[str]:
        """Take back a job an earlier client submitted, from its record.

        With ``reuse`` (``@cluster(reuse_results=True)``) a job whose result
        was already delivered is taken back too, and its result downloaded
        and verified again -- if its directory is still there, which it is
        only when that call also asked for reuse (``keep_files``).

        Returns the job id to wait on -- the job finished, or is still
        running -- or ``None`` when there is nothing to take back and the
        call has to be submitted again: the record never reached
        submission, the job directory is gone, or the job failed (#183:
        "failed or gone: submit again").

        The recorded HMAC key is put back exactly where submission puts a
        new one, so the result is verified before it is loaded by the same
        code that verifies a job this client submitted.
        """
        data = record.data
        wanted = (SUBMITTED, DELIVERED) if reuse else (SUBMITTED,)
        if record.state not in wanted or not data.get("job_id"):
            return None
        if data["job_id"] in self.active_jobs:
            # Already this call's: one job is never two pieces' result.
            return None
        if record.state == SUBMITTED and not record.claim():
            logger.info(
                "Another client took over the job recorded for this call (%s) "
                "first; submitting this call's own job.",
                data["job_id"],
            )
            return None
        if self.config.cluster_type == "huggingface":
            return self._adopt_hf(record)
        problem = recorded_ids_problem(data)
        if problem is not None:
            logger.warning(
                "Ignoring a job record: the job record %s is refused: %s.",
                record.key[:12],
                problem,
            )
            return None
        remote_dir = data["remote_dir"]
        if not self._recorded_dir_is_ours(remote_dir):
            return None
        stdout, _ = self.connection_manager.execute_remote_command(
            f"test -d {shlex.quote(remote_dir)} && echo here || echo gone"
        )
        if stdout.strip() != "here":
            logger.info(
                "The job recorded for this call (%s) is gone from the cluster; "
                "submitting it again.",
                data["job_id"],
            )
            return None
        job_id = data["job_id"]
        self.scheduler_manager.active_jobs[job_id] = record.job_info()
        status = self.scheduler_manager.check_job_status(job_id)
        if status == "failed":
            logger.info(
                "The job recorded for this call (%s) failed; submitting it again.",
                job_id,
            )
            del self.scheduler_manager.active_jobs[job_id]
            record.save(state=FAILED)
            return None
        logger.info(
            "%s job %s, recorded for this call (status %s) instead of "
            "submitting it again.",
            (
                "Reusing the delivered result of"
                if record.state == DELIVERED
                else "Resuming"
            ),
            job_id,
            status,
        )
        self.active_jobs[job_id] = {"manager": "scheduler", "job_id": job_id}
        self.records[job_id] = record
        return job_id

    def wait_for_result(self, job_id: str) -> Any:
        """
        Wait for job completion and return result.

        Args:
            job_id: Job identifier

        Returns:
            Function execution result
        """
        # Check if this is tracked in our combined active jobs
        if job_id in self.active_jobs:
            manager_type = self.active_jobs[job_id]["manager"]

            if manager_type == "huggingface":
                try:
                    result = self.hf_jobs_manager.wait_for_result(
                        job_id, self.progress.status
                    )
                except ResultTooLargeError as too_large:
                    # Its result stays where the job put it, and its record
                    # submitted: resume collects it under a larger limit.
                    record = self._leave_for_resume(job_id)
                    raise too_large.for_job(
                        f"HuggingFace Job {job_id}'s result",
                        None,
                        record.key if record else None,
                    ) from None
                except Exception as error:
                    self._record_hf_failure(job_id, error)
                    raise
                del self.active_jobs[job_id]
                if job_id in self.held:
                    self.held[job_id] = IN_ITS_HF_FOLDER
                else:
                    self._deliver(job_id, IN_ITS_HF_FOLDER)
                return result
            elif manager_type == "scheduler":
                # For scheduler jobs, delegate to wait_for_scheduler_result
                result = self._wait_for_scheduler_result(job_id)
                del self.active_jobs[job_id]
                return result

        # Fallback for jobs not in our tracking
        # This handles backward compatibility
        return self._wait_for_scheduler_result(job_id)

    def _leave_for_resume(self, job_id: str) -> Optional[JobRecord]:
        """Let go of a job whose result is still to be had, so that ``resume``
        or the identical call can take it back, in this process too."""
        record = self.records.get(job_id)
        if record is not None:
            record.release()
        return record

    def _record_hf_failure(self, job_id: str, error: Exception) -> None:
        """Record a HuggingFace Job as failed -- only if HuggingFace says so
        and it left no result, the job reported the exception its function
        raised, or what it reported can never be read.

        Anything else that stopped the wait (the network, a result over
        ``max_result_bytes``) leaves the record submitted, so the result can
        still be collected. Never over a cancellation.
        """
        final = isinstance(error, UnreadableResultError)
        if not final and not self.hf_jobs_manager.raised(job_id):
            try:
                status = self.hf_jobs_manager.get_job_status(job_id)
                if status == "failed" and self.hf_jobs_manager.has_result(
                    job_id, returned=True
                ):
                    self._leave_for_resume(job_id)
                    return
            except Exception as why:  # noqa: BLE001 - the wait's error matters more
                logger.info("Could not ask for %s's status: %s", job_id, why)
                self._leave_for_resume(job_id)
                return
            if status != "failed":
                self._leave_for_resume(job_id)
                return
        self.hf_jobs_manager.discard(job_id)
        record = self.records.pop(job_id, None)
        if record is None:
            return
        now = JobRecord.load(record.key, self.config)
        if now is None or now.state != CANCELLED:
            record.save(state=FAILED)

    def hold_delivery(self, job_id: str) -> None:
        """Keep ``job_id``'s record undelivered and its files until ``deliver``.

        For the pieces of a divided loop (#183): a piece whose result this
        process has loaded has still not reached the caller, who gets the
        whole loop or nothing. Marked delivered, it would be run again by
        the next call after an interruption; cleaned up, it could not be
        taken back.
        """
        self.held[job_id] = ""

    def keep_files(self, job_id: str) -> None:
        """Leave ``job_id``'s directory in place after delivery, for reuse."""
        self.kept.add(job_id)

    def deliver(self, job_ids: Sequence[str]) -> None:
        """The held results of ``job_ids`` have reached the caller."""
        for job_id in job_ids:
            remote_dir = self.held.pop(job_id, "")
            if remote_dir:
                self._deliver(job_id, remote_dir)

    def let_go(self, job_ids: Sequence[str]) -> None:
        """The held results of ``job_ids`` will not reach the caller, whose
        call ended early: the next identical call may take them back."""
        for job_id in job_ids:
            self.held.pop(job_id, None)
            record = self.records.pop(job_id, None)
            if record is not None:
                record.release()

    def _deliver(self, job_id: str, remote_dir: str) -> None:
        # Delivered from here on, so the record says so *before*
        # cleanup_on_success may delete the only copy (#183): a client that
        # dies in between finds a delivered record, not a submitted one
        # pointing at nothing.
        record = self.records.pop(job_id, None)
        if record is not None:
            record.save(state=DELIVERED)
        if self.config.cleanup_on_success and job_id not in self.kept:
            if remote_dir == IN_ITS_HF_FOLDER:
                self.hf_jobs_manager.discard(job_id)
                return
            self._warn_of_files_written(job_id, remote_dir)
            self.connection_manager.execute_remote_command(
                f"rm -rf {shlex.quote(remote_dir)}"
            )

    def _warn_of_files_written(self, job_id: str, remote_dir: str) -> None:
        """Name what a job wrote in the directory cleanup is about to remove.

        Files a job wrote beside its result -- checkpoints, plots -- used to
        go without a word. Best effort, and its own command: nothing it reads
        can stand between the caller and a result already verified. Links
        are staged inputs, as is a directory that holds only links; the names are the remote side's, so they are
        shown escaped (``repr``).
        """
        try:
            stdout, _ = self.connection_manager.execute_remote_command(
                f"cd {shlex.quote(remote_dir)} && for f in * .[!.]*; do "
                '[ -e "$f" ] && [ ! -L "$f" ] && { [ ! -d "$f" ] || '
                '[ -n "$(find "$f" ! -type d ! -type l | head -n 1)" ]; } && '
                'printf "%s\\n" "$f"; done',
                errors="backslashreplace",
            )
            written = sorted(
                name
                for name in stdout.splitlines()
                if name and not is_reserved_job_directory_name(name)
            )
        except Exception as error:  # noqa: BLE001 - only a courtesy
            logger.debug("Could not list %s: %s", remote_dir, error)
            return
        if written:
            shown = ", ".join(repr(name) for name in written[:10]) + (
                f" and {len(written) - 10} more" if len(written) > 10 else ""
            )
            logger.warning(
                "Job %s wrote %s in its directory %s, which is being "
                "removed (cleanup_on_success). Only the return value comes "
                "back. To keep such files, configure(cleanup_on_success="
                "False), or have the function write them to an absolute "
                "path outside its job directory.",
                job_id,
                shown,
                remote_dir,
            )

    #: How much of what a failed job printed is shown with its exception.
    PRINTED_TAIL_LINES = 20
    PRINTED_TAIL_BYTES = 16384

    def _printed_tail(self, job_id: str, remote_dir: str) -> Optional[str]:
        """The last lines a job printed, said with where the rest is.

        Its standard output is ``slurm-<job id>.out`` on SLURM and
        ``job.out`` on an ssh host, in the job directory, which a failed job
        keeps. Text only: nothing in it is loaded.
        """
        name = (
            f"slurm-{job_id}.out"
            if self.config.cluster_type == "slurm"
            else JOB_STDOUT_NAME
        )
        path = f"{remote_dir}/{name}"
        try:
            # Bounded in bytes on the far side: one huge line is still 16 kB.
            stdout, _ = self.connection_manager.execute_remote_command(
                f"tail -c {self.PRINTED_TAIL_BYTES} -- {shlex.quote(path)} "
                f"2>/dev/null | tail -n {self.PRINTED_TAIL_LINES}",
                errors="replace",
            )
        except Exception as error:  # noqa: BLE001 - the exception matters more
            logger.debug("Could not read %s: %s", path, error)
            return None
        if not stdout.strip():
            return None
        return (
            f"The last lines job {job_id} printed (all of it is in {path}):\n"
            + terminal_safe(stdout.rstrip())
        )

    def _verify_result_signature(
        self, job_id: str, remote_dir: str, payload: bytes
    ) -> None:
        """Check result.pkl against the key this job was given, before loading.

        Unpickling executes arbitrary code, so a result file is not something
        to open on trust (#121). At submission the job directory is created
        0700 with a random key inside it; the job tags its result with an
        HMAC over the exact bytes it wrote, and this refuses anything that
        does not match.

        This bounds the trust to whoever can already read the job directory.
        It is not a defence against a wholly compromised remote host, which
        runs the function anyway -- but it does stop an unrelated user on a
        shared filesystem, a stale file from an earlier run, or a truncated
        transfer from being handed to the unpickler.

        A job with no recorded key is refused rather than loaded with a
        warning. "No key" and "forged" look identical from here, and the
        warning branch meant anyone who could get the key forgotten -- an
        adopted job id, a cleared table -- got an unverified pickle loaded.
        """
        job_info = self.scheduler_manager.active_jobs.get(job_id) or {}
        key = job_info.get("result_key")

        tag = ""
        if key:
            try:
                stdout, _ = self.connection_manager.execute_remote_command(
                    f"cat {shlex.quote(f'{remote_dir}/result.pkl.hmac')} 2>/dev/null"
                )
            except Exception as e:  # pragma: no cover - defensive
                raise RuntimeError(
                    f"Could not read the signature for job {job_id}: {e}"
                ) from e
            tag = stdout or ""

        verify_signed_payload(payload, tag, key, f"Job {job_id}")

    def _refuse_if_delivered_elsewhere(self, job_id: str) -> None:
        """Say so plainly when another client collected this job.

        Its directory is removed once its result is delivered, which this
        wait would otherwise report as a failed job or a missing file.
        """
        record = self.records.get(job_id)
        if record is None:
            return
        now = JobRecord.load(record.key, self.config)
        if (
            now is None
            or now.state != DELIVERED
            or now.data.get("owner") == current_owner()
        ):
            return
        self.records.pop(job_id, None)
        self.scheduler_manager.active_jobs.pop(job_id, None)
        raise RuntimeError(
            f"Job {job_id} was collected by another client ({owner_name(now.data)}), "
            "which delivered its result and removed its directory, so it "
            "cannot be collected here as well. Call the function again to "
            "run it, or with @cluster(reuse_results=True) on both calls the "
            "directory is kept and either call reads the stored result."
        )

    def _wait_for_scheduler_result(self, job_id: str) -> Any:
        """Wait for scheduler job result (SLURM/SSH)."""
        job_info = self.scheduler_manager.active_jobs.get(job_id)
        if not job_info:
            raise ValueError(f"Unknown job ID: {job_id}")

        remote_dir = job_info["remote_dir"]

        # Poll for completion, under a deadline. An unbounded `while True`
        # here meant a job that never reached a terminal state -- held by the
        # scheduler, stuck behind a queue that never cleared -- hung the
        # caller with no way out but Ctrl-C, and no indication of why.
        timeout = getattr(self.config, "job_wait_timeout", None)
        deadline = None if timeout is None else time.monotonic() + timeout
        status = "unknown"
        # Polls start close together and spread out to job_poll_interval.
        # A fixed 30-second interval made a one-second job take thirty to
        # be noticed -- multiplied by every chunk of a divided loop -- while
        # a job that runs for hours does not need asking about every second.
        pause = min(FIRST_POLL_SECONDS, self.config.job_poll_interval)

        while True:
            status = self.scheduler_manager.check_job_status(job_id)
            self.progress.status(job_id, status)

            if status == "completed":
                # SSH-based job result collection
                what = f"Job {job_id}'s result.pkl"
                try:
                    payload = self.connection_manager.read_remote_file(
                        f"{remote_dir}/result.pkl",
                        self.config.max_result_bytes,
                        what,
                    )
                except FileNotFoundError:
                    self._refuse_if_delivered_elsewhere(job_id)
                    raise
                except ResultTooLargeError as too_large:
                    # Left as it is -- not delivered, the directory kept --
                    # so its record can collect it under a larger limit.
                    record = self.records.get(job_id)
                    if record is not None:
                        record.release()  # for resume, in this process too
                    raise too_large.for_job(
                        what, remote_dir, record.key if record else None
                    ) from None

                self._verify_result_signature(job_id, remote_dir, payload)
                # dill, not stdlib pickle, because the worker wrote
                # this with dill -- through a loader that hands back the
                # caller's own classes rather than fresh copies of them.
                result = loads_remote_payload(payload)

                del self.scheduler_manager.active_jobs[job_id]
                if job_id in self.held:
                    # A piece of a divided loop: its result reaches the
                    # caller only when every piece has (``deliver``).
                    self.held[job_id] = remote_dir
                else:
                    self._deliver(job_id, remote_dir)
                return result

            elif status == "failed":
                self._refuse_if_delivered_elsewhere(job_id)
                record = self.records.pop(job_id, None)
                if record is not None:
                    # Not over a cancellation: a job cancelled by another
                    # client (``clustrix cancel KEY``) reads failed here.
                    now = JobRecord.load(record.key, self.config)
                    if now is None or now.state != CANCELLED:
                        record.save(state=FAILED)
                # SSH-based error handling
                error_log = self.scheduler_manager.get_error_log(job_id)
                original_exception = self.scheduler_manager.extract_original_exception(
                    job_id
                )

                if original_exception:
                    printed = self._printed_tail(job_id, remote_dir)
                    if printed and hasattr(original_exception, "add_note"):
                        original_exception.add_note(printed)  # Python 3.11+
                    # Re-raise the original exception
                    raise original_exception
                else:
                    # Nothing to re-raise: the function did not raise, it
                    # was stopped. A short message; the whole log rides on
                    # the exception (a RuntimeError, as this always was).
                    raise self.scheduler_manager.status_manager.job_failure(
                        job_id, self.scheduler_manager.active_jobs, error_log
                    )

            if deadline is not None and time.monotonic() >= deadline:
                # The job is left alone deliberately: it may still be
                # queued, and cancelling someone's allocation because the
                # client got bored is not this function's decision. Its
                # record (#183) is left submitted, so the result can be
                # collected later with clustrix.resume.
                #
                # "unknown" has to read differently from every other status
                # here, or moving the unmeasurable case off "running" bought
                # nothing: the loop still polls to the deadline either way,
                # so the only place the distinction can reach the user is
                # this message. "Timed out with last status 'running'" says
                # the job was slow. It was not; clustrix could not see it,
                # and the two call for completely different next steps.
                if status == "unknown":
                    diagnosis = (
                        " That is not a synonym for 'still running': the last "
                        "poll could not measure the job at all, so this "
                        "timeout does not mean the job was slow -- it means "
                        "clustrix lost sight of it, and the job may well have "
                        "finished or failed already. Check the scheduler and "
                        "the job directory directly."
                    )
                else:
                    diagnosis = ""
                record = self.records.get(job_id)
                if record is not None:
                    # Given up on here, so an identical call or
                    # clustrix.resume in this process may collect it.
                    record.release()
                later = (
                    f" `clustrix status {record.key}` shows it; once it has "
                    f"finished, clustrix.resume({record.key!r}) or an "
                    "identical call collects its result, and `clustrix "
                    "cancel KEY` stops it."
                    if record is not None
                    else ""
                )
                raise JobWaitTimeout(
                    f"Job {job_id} did not finish within "
                    f"{timeout}s (config.job_wait_timeout). Its last known "
                    f"status was {status!r}.{diagnosis} The job has NOT been "
                    f"cancelled; its files are at {remote_dir} on the "
                    f"cluster.{later} Raise job_wait_timeout, or set it to "
                    f"None to wait indefinitely."
                )

            # Wait before next poll
            if self.stop_waiting.wait(pause):
                raise CancelledError(f"Job {job_id} was cancelled")
            pause = min(pause * POLL_BACKOFF, self.config.job_poll_interval)

    def get_job_status(self, job_id: str) -> str:
        """Get job status (alias for _check_job_status)."""
        # Check if this is a tracked job and delegate to appropriate manager
        if job_id in self.active_jobs:
            manager_type = self.active_jobs[job_id]["manager"]

            if manager_type == "huggingface":
                return self.hf_jobs_manager.get_job_status(job_id)
            elif manager_type == "scheduler":
                return self.scheduler_manager.check_job_status(job_id)

        # Fallback for untracked jobs
        return self.scheduler_manager.check_job_status(job_id)

    def get_result(self, job_id: str) -> Any:
        """Get result (alias for wait_for_result)."""
        return self.wait_for_result(job_id)

    def cancel_job(self, job_id: str):
        """Cancel a running job."""
        # Check if this is a tracked job and delegate to appropriate manager
        if job_id in self.active_jobs:
            manager_type = self.active_jobs[job_id]["manager"]

            if manager_type == "huggingface":
                if not self.hf_jobs_manager.cancel_job(job_id):
                    # Keep tracking it: an uncancelled job is still running
                    # and still billing, and forgetting it here would make it
                    # invisible.
                    raise RuntimeError(
                        f"Could not cancel HuggingFace Job {job_id}; it may "
                        "still be running. Check the Jobs page for your "
                        "namespace."
                    )
                del self.active_jobs[job_id]
                return
            if manager_type == "scheduler":
                self.scheduler_manager.cancel_job(job_id)
                del self.active_jobs[job_id]
                return

        # Fallback for untracked jobs
        self.scheduler_manager.cancel_job(job_id)

    def connect(self):
        """Establish connection to cluster (for manual connection)."""
        self.connection_manager.connect()

    def disconnect(self):
        """Disconnect from cluster."""
        self.connection_manager.disconnect()

    def execute(self, func, args: tuple, kwargs: dict) -> Any:
        """Run ``func(*args, **kwargs)`` as one job and return its result.

        The function goes through ``serialize_function``, as a ``@cluster``
        call's does. It used to be pickled here with a bare
        ``cloudpickle.dumps`` and no requirements, so a function from a
        project module was sent by reference and failed on the worker with
        ``ModuleNotFoundError``, and the job asked for a hardcoded 4 cores
        and 8GB whatever the configuration said.
        """
        from .utils import serialize_function

        job_config = {
            "cores": self.config.default_cores,
            "memory": self.config.default_memory,
            "time": self.config.default_time,
            "partition": self.config.default_partition,
        }
        job_id = self.submit_job(serialize_function(func, args, kwargs), job_config)
        return self.wait_for_result(job_id)

    def __enter__(self) -> "ClusterExecutor":
        """Enter a scope whose exit closes the cluster connection.

        Nothing is connected here. ``submit_job`` connects on demand, and the
        backend that has no host to dial (``huggingface``) must
        be usable under ``with`` too.
        """
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        """Close the connection, including when the body raised."""
        self.disconnect()

    def __del__(self):
        """Backstop for callers who did not use ``with``.

        ``__del__`` runs at an interpreter-defined time, or never, so this is
        not the teardown story -- ``with ClusterExecutor(config) as ex:`` is.
        It stays because a caller who forgets should still release the
        transport eventually rather than hold it until the process exits.

        The swallow is deliberate and is the one place it is right: a finaliser
        can run while modules are already being torn down, an exception raised
        from it is printed and discarded by the interpreter anyway, and there
        is no caller left to give a correct or incorrect answer to.
        """
        try:
            self.disconnect()
        # bandit B110: __del__ during interpreter shutdown.
        except Exception:  # pragma: no cover - interpreter shutdown only  # nosec B110
            pass

    # Backward compatibility properties and methods
    @property
    def ssh_client(self):
        """Access to SSH client for backward compatibility."""
        return self.connection_manager.ssh_client

    @ssh_client.setter
    def ssh_client(self, value):
        """Set SSH client for backward compatibility."""
        self.connection_manager.ssh_client = value

    @property
    def sftp_client(self):
        """Access to SFTP client for backward compatibility."""
        return self.connection_manager.sftp_client

    @sftp_client.setter
    def sftp_client(self, value):
        """Set SFTP client for backward compatibility."""
        self.connection_manager.sftp_client = value

    def _setup_ssh_connection(self):
        """Backward compatibility method."""
        return self.connection_manager.setup_ssh_connection()

    def _execute_remote_command(self, command: str) -> tuple:
        """Backward compatibility method."""
        return self.connection_manager.execute_remote_command(command)

    def _upload_file(self, local_path: str, remote_path: str):
        """Backward compatibility method."""
        return self.connection_manager.upload_file(local_path, remote_path)

    def _download_file(self, remote_path: str, local_path: str):
        """Backward compatibility method."""
        return self.connection_manager.download_file(remote_path, local_path)

    def _create_remote_file(self, remote_path: str, content: str):
        """Backward compatibility method."""
        return self.connection_manager.create_remote_file(remote_path, content)

    def _remote_file_exists(self, remote_path: str) -> bool:
        """Backward compatibility method."""
        return self.connection_manager.remote_file_exists(remote_path)

    def _check_job_status(self, job_id: str) -> str:
        """Backward compatibility method."""
        return self.get_job_status(job_id)

    def _execute_command(self, command: str) -> tuple:
        """Backward compatibility method."""
        return self.connection_manager.execute_remote_command(command)

    def _prepare_function_data(
        self, func, args: tuple, kwargs: dict, config: dict
    ) -> bytes:
        """Prepare function data for serialization."""
        func_data = {
            "func": func,
            "args": args,
            "kwargs": kwargs,
            "config": config,
        }

        return cloudpickle.dumps(func_data)

    def _get_error_log(self, job_id: str) -> str:
        """Backward compatibility method."""
        # Check manager type for this job
        if job_id in self.active_jobs:
            manager_type = self.active_jobs[job_id]["manager"]
            if manager_type == "scheduler":
                return self.scheduler_manager.get_error_log(job_id)

        # Fallback for untracked jobs
        return self.scheduler_manager.get_error_log(job_id)

    def _extract_original_exception(self, job_id: str) -> Optional[BaseException]:
        """Backward compatibility method."""
        # Check manager type for this job
        if job_id in self.active_jobs:
            manager_type = self.active_jobs[job_id]["manager"]
            if manager_type == "scheduler":
                return self.scheduler_manager.extract_original_exception(job_id)

        # Fallback for untracked jobs
        return self.scheduler_manager.extract_original_exception(job_id)

    def _submit_slurm_job(
        self, func_data: Dict[str, Any], job_config: Dict[str, Any]
    ) -> str:
        """Backward compatibility method."""
        return self.scheduler_manager.submit_slurm_job(func_data, job_config)

    def _check_slurm_status(self, job_id: str) -> str:
        """Backward compatibility method."""
        return self.scheduler_manager.status_manager._check_slurm_job_status_robust(
            job_id, self.scheduler_manager.active_jobs
        )
