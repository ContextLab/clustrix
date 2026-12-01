"""Scheduler job status monitoring and error handling.

This module handles status checking and error retrieval for SLURM jobs and
for jobs run directly over SSH.
"""

import re
import shlex
import signal
import time

import logging
from typing import Dict, Any, List, Optional

from .loop_workers import remember_mark
from .utils import loads_remote_payload, verify_signed_payload

logger = logging.getLogger(__name__)


class RemoteTraceback(Exception):
    """The traceback of an exception raised on the worker, as text.

    A traceback object cannot cross to another process, so the worker ships
    its formatted text and the exception re-raised here carries it as
    ``__cause__``. Python then prints it above the local traceback, which is
    the only way the line of the user's function that actually failed reaches
    them: the local traceback ends inside clustrix.
    """

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text

    def __str__(self) -> str:
        return "\n" + self.text


#: How many lines of a failed job's log its error message quotes.
ERROR_LOG_TAIL_LINES = 8

#: The longest quoted log line. A progress bar is one line of any length.
ERROR_LOG_LINE_WIDTH = 300

#: A path in bash's kill report longer than this is shortened.
_LONG_PATH = 60

_ABSOLUTE_PATH = re.compile(r"/[^\s:]+")


def _shortened_path(match: "re.Match[str]") -> str:
    path = match.group(0)
    if len(path) <= _LONG_PATH:
        return path
    return ".../" + path.rstrip("/").rsplit("/", 1)[-1]


def condense_error_log(text: str) -> List[str]:
    """The lines of a job's error log worth showing: its end, minus the echo.

    When a process a shell script started is killed, bash reports it by
    printing the *command* -- and the command here is ``python -c "<the
    whole program clustrix generated>"``, eighty lines of it. That echo was
    most of what a user saw after an ``scancel`` or an out-of-memory kill.
    It says nothing the first line of it does not, so each one is folded
    into that line; what the job itself wrote is left alone.

    Returns at most :data:`ERROR_LOG_TAIL_LINES` lines, the last ones. A line
    longer than :data:`ERROR_LOG_LINE_WIDTH` is cut. A folded line is bash's
    report, ``<job script>: line N: <pid> Killed: 9   <python> -c "``, and
    its two paths are the job's own, which the message names anyway: each
    one longer than :data:`_LONG_PATH` is shortened to ``.../<last part>``,
    and only then is the line cut, before the note that the program was
    folded, never through it. (A deep job directory used to cut away the
    ``Killed`` and half the note, leaving ``-c "<the job program, 62 lin
    ...``.)
    """
    lines = text.rstrip().splitlines()
    # (log text, which may be cut; clustrix's note on it, which is not)
    kept: List[tuple] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.rstrip().endswith('-c "'):
            try:
                end = lines.index('"', index + 1)
            except ValueError:
                end = -1
            if end > 0:
                command = _ABSOLUTE_PATH.sub(
                    _shortened_path, line.rstrip()[: -len('-c "')]
                )
                kept.append(
                    (command, f'-c "<the job program, {end - index - 1} lines>"')
                )
                index = end + 1
                continue
        kept.append((line, ""))
        index += 1
    condensed = []
    for line, note in kept[-ERROR_LOG_TAIL_LINES:]:
        if len(line) > ERROR_LOG_LINE_WIDTH:
            line = line[:ERROR_LOG_LINE_WIDTH] + " ..." + (" " if note else "")
        condensed.append(line + note)
    return condensed


class JobFailedError(RuntimeError):
    """A remote job ended with no result and no exception of its own to raise.

    Cancelled, killed, out of time, ``sys.exit`` -- the endings where the
    function did not raise. (When it did, the caller gets that exception
    itself, not this.) The message is a few lines: what happened, where the
    job's files are, and the end of its log. Everything else is on the
    exception:

    Attributes:
        job_id: The job, as the scheduler or clustrix names it.
        outcome: ``"was cancelled"`` or ``"failed"``.
        host: The cluster the job ran on.
        reason: How it ended, as far as clustrix could find out; may be
            empty.
        remote_dir: The job's directory on the cluster. Its logs are there
            -- ``job.err``/``job.out``, or ``slurm-<id>.err``/``.out`` --
            and a failed job's directory is never cleaned up.
        error_log: The whole error log, unabridged.
    """

    def __init__(
        self,
        job_id: str,
        outcome: str,
        reason: str,
        remote_dir: Optional[str],
        host: Optional[str],
        error_log: str,
    ):
        self.job_id = job_id
        self.outcome = outcome
        self.reason = reason
        self.remote_dir = remote_dir
        self.host = host
        self.error_log = error_log

        message = [f"Job {job_id} {outcome}{reason}."]
        if remote_dir:
            where = f" on {host}" if host else ""
            message.append(f"Its files and logs are in {remote_dir}{where}.")
        total = len(error_log.rstrip().splitlines())
        tail = condense_error_log(error_log)
        if tail:
            message.append(
                "Its error log:"
                if len(tail) == total
                else f"The end of its error log ({total} lines, all of them "
                "in this exception's .error_log):"
            )
            message.extend(f"  {line}" for line in tail)
        super().__init__("\n".join(message))

    def __reduce__(self):
        # The default rebuilds an exception from ``args`` -- the message --
        # which this constructor does not accept, so an instance sent to
        # another process (a result queue, a worker pool) would fail to load.
        return (
            type(self),
            (
                self.job_id,
                self.outcome,
                self.reason,
                self.remote_dir,
                self.host,
                self.error_log,
            ),
        )


def _missing_module_note(module: str) -> str:
    """What to do about a module the job could not import.

    The environment holds what clustrix found imported in the function and
    the code shipped with it (or, by default, everything installed here); an
    import it cannot see -- ``importlib.import_module(name)``, a plugin
    loaded by string -- is not installed unless asked for.
    """
    from importlib.metadata import packages_distributions

    top = module.split(".")[0]
    distributions = packages_distributions().get(top) or []
    if distributions:
        requirement = distributions[0]
        found = f"; here it comes from the distribution {requirement!r}"
    else:
        requirement = top
        found = "; it is not installed on this machine either"
    return (
        f"The job could not import {module!r}{found}. clustrix installs what it "
        f"sees imported, and a module imported by name at run time (importlib, "
        f"__import__, a plugin) is not seen. Name it in cluster_packages: "
        f"clustrix.configure(cluster_packages=[{requirement!r}])."
    )


def describe_exit_status(status: str) -> str:
    """Say what a recorded exit status means, where it means something.

    Statuses above 128 are how a shell reports "killed by signal N", and
    ``137`` on its own tells nobody that the kernel's out-of-memory killer is
    the likeliest culprit.
    """
    if not status.isdigit():
        return f"exit status {status}"
    code = int(status)
    if code <= 128:
        return f"exit status {code}"
    number = code - 128
    try:
        name = signal.Signals(number).name
    except ValueError:
        name = f"signal {number}"
    text = f"exit status {code}: killed by {name}"
    if name == "SIGKILL":
        text += (
            ". Nothing in the job asks for that; when the function did not "
            "do it to itself, the usual cause is the kernel's out-of-memory "
            "killer or an administrator"
        )
    return text


class SchedulerStatusManager:
    """Manages job status monitoring and error handling for HPC schedulers."""

    def __init__(self, config, connection_manager):
        """Initialize scheduler status manager.

        Args:
            config: ClusterConfig instance
            connection_manager: ConnectionManager instance for SSH operations
        """
        self.config = config
        self.connection_manager = connection_manager

    def check_job_status(self, job_id: str, active_jobs: Dict[str, Any]) -> str:
        """
        Check the current status of a job across multiple cluster schedulers.

        This method implements cluster-specific job status checking with intelligent
        fallback mechanisms to handle various edge cases including completed jobs
        that have been removed from scheduler queues.

        **Multi-Scheduler Support:**

        - **SLURM**: Uses `squeue -j {job_id} -h -o %T` to check job status
        - **SSH**: File-based status detection (result.pkl vs error files)

        **Status Detection Logic:**

        1. **Active Jobs**: Query scheduler-specific commands for current status
        2. **Completed Jobs**: Many schedulers remove completed jobs from queues,
           requiring file-based detection using result.pkl existence
        3. **Failed Jobs**: Detected through scheduler status or error file presence
        4. **Unknown Status**: Graceful handling when commands fail

        **Return Values:**
        - `"completed"`: Job finished successfully (result.pkl exists)
        - `"failed"`: Job failed (scheduler reports failure or error files exist)
        - `"running"`: Job is currently executing
        - `"queued"`: Job is waiting in scheduler queue
        - `"unknown"`: Status cannot be determined

        Args:
            job_id: Unique job identifier (scheduler-specific format)
            active_jobs: Dictionary of active job information

        Returns:
            str: Current job status as a standardized string value

        Examples:
            >>> # SLURM job running
            >>> status = scheduler.check_job_status("12345", active_jobs)
            >>> print(status)  # "running"

            >>> # SSH job failed
            >>> status = scheduler.check_job_status("ssh_1234567890", active_jobs)
            >>> print(status)  # "failed"

        Note:
            This method is called repeatedly by `wait_for_result()` during job polling.
            The implementation handles scheduler-specific quirks and provides robust
            status detection even when jobs are removed from scheduler queues.
        """

        if self.config.cluster_type == "slurm":
            if self.connection_manager.ssh_client is None:
                # No live SSH connection: we cannot query the scheduler, so
                # we genuinely do not know the job's status. (Querying
                # anyway would just raise "SSH client not connected" inside
                # execute_remote_command and get swallowed a few frames
                # down -- reporting "unknown" here directly is the honest,
                # immediate version of that same outcome.)
                return "unknown"
            return self._check_slurm_job_status_robust(job_id, active_jobs)

        elif self.config.cluster_type == "ssh":
            if job_id not in active_jobs:
                return "completed"
            return self._check_ssh_job_status(job_id, active_jobs[job_id])

        return "unknown"

    def _probe_ssh_job(self, job_info: Dict[str, Any]) -> str:
        """Ask the remote host how a directly-run job stands, in one command.

        Answers ``exit <status>`` once the wrapper has recorded how job.sh
        ended, ``running`` while the wrapper process is alive, and ``gone``
        when it is neither: the process no longer exists and it never wrote
        an exit status, which is what a killed wrapper or a rebooted host
        leaves behind. The exit record is looked for again after the
        liveness test, because the wrapper writes it and then exits -- a
        single look can land between the two and report a finished job as
        gone.
        """
        quoted_dir = shlex.quote(job_info["remote_dir"])
        pid = int(job_info["pid"])
        stdout, _ = self.connection_manager.execute_remote_command(
            f"cd {quoted_dir} || exit 1; "
            'if [ -f job.exit ]; then echo "exit $(cat job.exit)"; '
            f"elif kill -0 {pid} 2>/dev/null; then echo running; "
            'elif sleep 1; [ -f job.exit ]; then echo "exit $(cat job.exit)"; '
            "else echo gone; fi",
            check=True,
        )
        return stdout.strip()

    def _status_from_exit_record(self, answer: str, job_info: Dict[str, Any]) -> str:
        """The verdict on a job whose ``job.exit`` record reads ``answer``.

        ``answer`` is ``exit <status>``. Shared by the ssh and SLURM backends,
        which both write that record last (the ssh wrapper; the SLURM
        script's ``EXIT`` trap), so its presence means result.pkl and its
        signature are whole.
        """
        status = answer[len("exit ") :].strip()
        if status != "0":
            job_info["exit_status"] = status
            return "failed"
        if self.connection_manager.remote_file_exists(
            f"{job_info['remote_dir']}/result.pkl"
        ):
            return "completed"
        # Exit status 0 and no result: the script was cut short in a way
        # that still reported success (a pre-execution command that called
        # `exit 0`, say). There is nothing to fetch, so it failed.
        job_info["exit_status"] = "0, but it wrote no result"
        return "failed"

    def _check_ssh_job_status(self, job_id: str, job_info: Dict[str, Any]) -> str:
        """Status of a job run directly over SSH, from its recorded exit status.

        This used to be inferred from files: ``result.pkl`` present meant
        completed, a non-empty ``job.err`` meant failed, anything else meant
        running. All three inferences were wrong somewhere. A function that
        printed one warning to stderr was reported failed while it was still
        running; a function that was killed, or called ``sys.exit``, wrote
        neither file and was reported running until ``job_wait_timeout``; and
        ``result.pkl`` exists a moment before its signature does, so a prompt
        poll fetched a result it then refused as unsigned.

        A job submitted before the exit status was recorded has no ``pid``
        here and cannot be measured this way; that is ``"unknown"``, not a
        guess.
        """
        if "pid" not in job_info:
            return "unknown"
        answer = self._probe_ssh_job(job_info)
        if answer == "running":
            return "running"
        if answer.startswith("exit "):
            return self._status_from_exit_record(answer, job_info)
        if answer == "gone":
            job_info["exit_status"] = "unrecorded: its process is gone"
            return "failed"
        logger.warning(
            "Job %s: the status probe answered %r, which is not an answer. "
            "Job status is unknown -- it is NOT known to be running.",
            job_id,
            answer,
        )
        return "unknown"

    def _check_slurm_job_status_robust(
        self, job_id: str, active_jobs: Dict[str, Any]
    ) -> str:
        """
        Robust SLURM job status checking with retry logic and proper error handling.

        This method addresses common issues with SLURM job status detection:
        - File system synchronization delays (NFS/Lustre)
        - Race conditions between job completion and file availability
        - Proper error handling with specific logging

        Returns:
            Job status: "completed", "failed", "running", "queued", or "unknown"
        """
        # First check if job is still in SLURM queue
        cmd = f"squeue -j {job_id} -h -o '%T %r'"  # Status and reason
        try:
            stdout, stderr = self.connection_manager.execute_remote_command(cmd)
            if stdout.strip():
                # Job is still in queue
                status_parts = stdout.strip().split()
                slurm_status = status_parts[0] if status_parts else ""
                reason = status_parts[1] if len(status_parts) > 1 else ""

                logger.debug(
                    f"SLURM job {job_id} status: {slurm_status}, reason: {reason}"
                )

                if slurm_status in ["COMPLETED"]:
                    return "completed"
                elif slurm_status in [
                    "FAILED",
                    "CANCELLED",
                    "TIMEOUT",
                    "NODE_FAIL",
                    "PREEMPTED",
                ]:
                    if job_id in active_jobs:
                        active_jobs[job_id]["scheduler_state"] = slurm_status
                    return "failed"
                elif slurm_status in ["RUNNING", "CONFIGURING", "COMPLETING"]:
                    return "running"
                elif slurm_status in ["PENDING", "RESIZING", "REQUEUED"]:
                    return "queued"
                else:
                    logger.warning(
                        f"Unknown SLURM status '{slurm_status}' for job {job_id}"
                    )
                    return "unknown"

        except Exception as e:
            logger.warning(f"Error checking SLURM queue status for job {job_id}: {e}")

        # Job not in the queue. That does NOT mean it finished: squeue does not
        # list a job for a short window right after sbatch accepts it, and it
        # stops listing a job the moment it finishes. Asking the accounting
        # database first distinguishes "not started yet" and "still running"
        # from "gone", which the file probe below cannot do -- it would poll
        # for about fifteen seconds, find no result.pkl, and report the job
        # unknown while it was in fact still queued.
        sacct_info = self._query_sacct(job_id)
        if sacct_info:
            state = sacct_info["state"]
            if state.startswith(("PENDING", "REQUEUED", "RESIZING", "SUSPENDED")):
                return "queued"
            if state.startswith(("RUNNING", "CONFIGURING", "COMPLETING")):
                return "running"
            if any(state.startswith(f) for f in self._TERMINAL_FAILURE_STATES):
                reason = self._get_scheduler_failure_reason(job_id)
                logger.info(f"Job {job_id} failed {reason or ''}".rstrip())
                if job_id in active_jobs:
                    active_jobs[job_id]["scheduler_state"] = state
                return "failed"
            # COMPLETED, or a state we do not recognise: fall through to the
            # file probe, which distinguishes a real result from a job that
            # exited zero without producing one.

        # Use robust file-based detection with retry logic
        if job_id not in active_jobs:
            logger.warning(f"Job {job_id} not found in active_jobs, assuming completed")
            return "completed"

        job_info = active_jobs[job_id]
        return self._check_job_completion_with_retry(job_id, job_info)

    #: Looks at ``job.exit`` before concluding the job wrote none: 1, 2, 4 and
    #: 8 seconds apart, for a shared filesystem that shows a file on the
    #: compute node some time before it shows it on the login node.
    _EXIT_RECORD_ATTEMPTS = 5

    def _check_job_completion_with_retry(
        self, job_id: str, job_info: Dict[str, Any]
    ) -> str:
        """Status of a SLURM job that has left the queue, from ``job.exit``.

        The job script's ``EXIT`` trap writes that record last, so it is the
        one thing that says the job is over and its result and signature are
        whole. This used to decide from ``result.pkl`` alone -- which exists
        a moment before its signature -- and failing that from the words
        "error", "failed", "exception" or "traceback" in ``slurm-*.out``,
        which is the user's own output: a function that printed "error bars
        computed" was reported failed. Neither is read now.

        Every look goes over the executor's own connection. Each used to
        build a ``ClusterFilesystem``, which opened and authenticated a new
        SSH connection on every status check.

        A job whose record never appears ended without its script finishing
        -- killed outright, or its node lost -- and the accounting database
        is asked why; with no answer there either the status is "unknown".
        """
        quoted_dir = shlex.quote(job_info["remote_dir"])
        # A directory that is not there is said at once rather than retried:
        # it was removed (cleanup_on_success after the result was delivered,
        # or by hand), and no wait brings it back. Retrying it took 15 s.
        probe = (
            f"cd {quoted_dir} 2>/dev/null || {{ echo gone; exit 0; }}; "
            'if [ -f job.exit ]; then echo "exit $(cat job.exit)"; '
            "else echo pending; fi"
        )
        delay = 1.0
        failure: Optional[Exception] = None
        for attempt in range(self._EXIT_RECORD_ATTEMPTS):
            if attempt:
                time.sleep(delay)
                delay *= 2
            try:
                stdout, _ = self.connection_manager.execute_remote_command(
                    probe, check=True
                )
            except Exception as exc:
                failure = exc
                logger.warning(
                    "Job %s: could not read its completion record in %s "
                    "(attempt %d of %d): %s",
                    job_id,
                    job_info["remote_dir"],
                    attempt + 1,
                    self._EXIT_RECORD_ATTEMPTS,
                    exc,
                )
                continue
            answer = stdout.strip()
            if answer == "gone":
                logger.warning(
                    "Job %s: its status is unknown, because its directory %s "
                    "is gone",
                    job_id,
                    job_info["remote_dir"],
                )
                return "unknown"
            if answer.startswith("exit "):
                try:
                    return self._status_from_exit_record(answer, job_info)
                except Exception as exc:
                    failure = exc
                    logger.warning(
                        "Job %s: could not check for its result: %s", job_id, exc
                    )
                    continue
            failure = None
            logger.debug(
                "Job %s has left the queue and has no completion record yet "
                "(attempt %d of %d)",
                job_id,
                attempt + 1,
                self._EXIT_RECORD_ATTEMPTS,
            )

        if failure is not None:
            logger.warning(
                "Job %s: its status is unknown, because its completion record "
                "could not be read: %s",
                job_id,
                failure,
            )
            return "unknown"

        # The script never finished. Only the scheduler still knows why --
        # typically the working directory was not visible from the compute
        # node, so the script died before it could set its trap -- and
        # reporting "unknown" instead of its verdict is what makes that
        # failure so expensive to diagnose.
        accounting = self._get_scheduler_failure_reason(job_id)
        if accounting:
            logger.error(f"Job {job_id} failed {accounting}")
            return "failed"
        logger.error(
            "Job %s has left the queue and wrote no completion record (%s/%s); "
            "its status is unknown.",
            job_id,
            job_info["remote_dir"],
            "job.exit",
        )
        return "unknown"

    # Scheduler states that mean the job is over and did not succeed.
    _TERMINAL_FAILURE_STATES = (
        "FAILED",
        "CANCELLED",
        "TIMEOUT",
        "OUT_OF_MEMORY",
        "NODE_FAIL",
        "PREEMPTED",
        "BOOT_FAIL",
        "DEADLINE",
    )

    def _query_sacct(self, job_id: str) -> Optional[Dict[str, str]]:
        """Ask SLURM's accounting database about a job.

        Returns a dict with ``state``, ``exit_code``, ``nodelist`` and
        ``workdir``, or None when the cluster is not SLURM, sacct is
        unavailable, or it has no record of the job.
        """
        if self.config.cluster_type != "slurm":
            return None

        # WorkDir is only useful for the exit-127 diagnostic and is not a
        # supported field on older SLURM, where asking for it makes the whole
        # query fail. Fall back to the fields every version has rather than
        # losing the state as well.
        field_sets = ("State,ExitCode,NodeList,WorkDir", "State,ExitCode,NodeList")
        line = ""
        for fields in field_sets:
            cmd = (
                f"sacct -j {job_id} --format={fields} "
                f"--parsable2 --noheader 2>/dev/null | head -1"
            )
            try:
                stdout, _ = self.connection_manager.execute_remote_command(cmd)
            except Exception as e:  # pragma: no cover - defensive
                logger.debug(f"Could not query sacct for job {job_id}: {e}")
                return None
            line = (stdout or "").strip()
            if line:
                break

        if not line:
            return None

        parts = line.split("|")
        return {
            "state": parts[0].strip() if parts else "",
            "exit_code": parts[1].strip() if len(parts) > 1 else "?",
            "nodelist": parts[2].strip() if len(parts) > 2 else "?",
            "workdir": parts[3].strip() if len(parts) > 3 else "?",
        }

    def _get_scheduler_failure_reason(self, job_id: str) -> Optional[str]:
        """Ask the scheduler's accounting database why a job produced nothing.

        Returns a human-readable explanation, or None if the scheduler has no
        record of a failure (or cannot be reached).
        """
        info = self._query_sacct(job_id)
        if not info:
            return None

        state = info["state"]
        if not any(state.startswith(s) for s in self._TERMINAL_FAILURE_STATES):
            return None

        detail = (
            f"according to sacct: state={state} "
            f"exit_code={info['exit_code']} node={info['nodelist']} "
            f"workdir={info['workdir']}"
        )
        if info["exit_code"].startswith("127"):
            detail += (
                ". Exit code 127 means the job script could not find a command it "
                "tried to run. The usual cause is that remote_work_dir points at "
                "storage the compute node cannot see -- /tmp is node-local on most "
                "clusters, so an environment built on the login node is absent at "
                "run time. Set remote_work_dir to a shared filesystem path."
            )
        return detail

    def failure_summary(self, job_id: str, active_jobs: Dict[str, Any]) -> str:
        """One clause saying how a failed job ended, or ``""`` if unknown.

        For the failures that leave no error report behind -- a job that was
        killed, cancelled, ran out of time or called ``sys.exit`` -- this is
        the whole of what clustrix knows, and it used to be dropped: the
        caller got "Job failed" above whatever happened to be on stderr.
        """
        job_info = active_jobs.get(job_id) or {}
        if "exit_status" in job_info:
            return (
                f" ({describe_exit_status(str(job_info['exit_status']))}, and it "
                "left no error report -- the function did not raise; it exited "
                "or was stopped)"
            )
        accounting = self._get_scheduler_failure_reason(job_id)
        if accounting:
            return f" ({accounting})"
        if job_info.get("scheduler_state"):
            return f" (SLURM state {job_info['scheduler_state']})"
        return ""

    def job_failure(
        self, job_id: str, active_jobs: Dict[str, Any], error_log: str
    ) -> JobFailedError:
        """The exception for a job that failed without raising one itself."""
        job_info = active_jobs.get(job_id) or {}
        state = str(job_info.get("scheduler_state") or "")
        return JobFailedError(
            job_id=job_id,
            outcome="was cancelled" if state.startswith("CANCELLED") else "failed",
            reason=self.failure_summary(job_id, active_jobs),
            remote_dir=job_info.get("remote_dir"),
            host=getattr(self.config, "cluster_host", None),
            error_log=error_log,
        )

    def _authenticated_error_payload(
        self, job_id: str, job_info: Dict[str, Any]
    ) -> Optional[bytes]:
        """Return the bytes of ``error.pkl``, or None if the job wrote none.

        ``result.pkl`` was verified before ``dill.loads`` and ``error.pkl``
        was not, which made failing the job a complete bypass of the check: a
        hostile or compromised cluster only had to exit non-zero and leave a
        pickle whose ``__reduce__`` calls ``os.system``, and it ran on the
        submitting machine. Both files are deserialized here, so both clear
        the same bar and are signed with the same per-job key.

        Raises:
            PayloadAuthenticationError: the payload exists but is unsigned,
                badly signed, or has no key to check against. Callers must
                let this out rather than falling back to text logs -- the
                whole point is that the user is told.
        """
        remote_dir = job_info["remote_dir"]
        error_pkl_path = f"{remote_dir}/error.pkl"
        if not self.connection_manager.remote_file_exists(error_pkl_path):
            return None

        payload = self.connection_manager.read_remote_file(
            error_pkl_path,
            self.config.max_result_bytes,
            f"Job {job_id}'s error.pkl",
        )

        key = job_info.get("result_key")
        tag = ""
        if key:
            quoted = shlex.quote(f"{remote_dir}/error.pkl.hmac")
            stdout, _ = self.connection_manager.execute_remote_command(
                f"cat {quoted} 2>/dev/null"
            )
            tag = stdout or ""

        verify_signed_payload(payload, tag, key, f"Job {job_id} error report")
        return payload

    def get_error_log(self, job_id: str, active_jobs: Dict[str, Any]) -> str:
        """
        Retrieve comprehensive error information from a failed job using multiple fallback mechanisms.

        This method implements a sophisticated error retrieval strategy that prioritizes
        structured error data (pickled exceptions) over raw log files, providing users
        with the most detailed and useful error information available.

        **Error Retrieval Strategy (in priority order):**

        1. **Pickled Error Data** (Highest Priority): Attempts to download and deserialize
           `error.pkl` containing structured exception information including:
           - Original exception objects
           - Error messages with full context
           - Complete stack traces

        2. **Text Log Files** (Fallback): Searches for various scheduler-specific log files:
           - job.err (standard error output)
           - slurm-*.out (SLURM output files)

        3. **No Error Found**: Returns appropriate message if no error information exists.

        **Structured Error Handling**: When error.pkl is found, the method handles multiple
        data formats gracefully:
        - Dictionary format: {'error': message, 'traceback': trace}
        - Direct exception objects
        - String representations

        Args:
            job_id: Unique identifier for the failed job
            active_jobs: Dictionary of active job information

        Returns:
            str: Comprehensive error information including error messages and tracebacks.
                 Returns detailed structured information when available, or raw log
                 content as fallback.

        Examples:
            >>> # Structured error (preferred)
            >>> error_log = status_manager.get_error_log("job_12345", active_jobs)
            >>> # Returns: "ValueError: Division by zero\n\nTraceback:\n  File..."

            >>> # Text log fallback
            >>> error_log = status_manager.get_error_log("job_67890", active_jobs)
            >>> # Returns: "Error from job.err: Process failed with exit code 1"

            >>> # No error info
            >>> error_log = status_manager.get_error_log("job_unknown", active_jobs)
            >>> # Returns: "No error log found"

        Note:
            This method is typically called automatically by `wait_for_result()` when
            a job status is detected as "failed". It provides the error information
            used for exception re-raising and user notification.
        """
        job_info = active_jobs.get(job_id)
        if not job_info:
            return "No job info available"

        remote_dir = job_info["remote_dir"]

        # First, try to get pickled error data. Authentication happens outside
        # the try: a failed check is not "error.pkl could not be read", it is
        # a refusal, and swallowing it into the text-log fallback would hide
        # exactly the forgery the check exists to catch.
        payload = self._authenticated_error_payload(job_id, job_info)
        if payload is not None:
            try:
                # dill: matches how the stages write it, and keeps
                # a custom exception class bound to the caller's own. Safe to
                # deserialize only because the bytes just verified against the
                # per-job key.
                error_data = loads_remote_payload(payload)

                # Handle different error data formats
                if isinstance(error_data, dict):
                    error_msg = error_data.get("error", str(error_data))
                    traceback_info = error_data.get("traceback", "")
                    return f"{error_msg}\n\nTraceback:\n{traceback_info}"
                else:
                    return str(error_data)
            except Exception:
                # Authenticated but unreadable -- a truncated transfer, or a
                # class this interpreter lacks. Fall through to the text logs.
                logger.warning(
                    "Job %s error.pkl verified but could not be deserialized; "
                    "falling back to text logs.",
                    job_id,
                )

        # Fallback to text error files
        error_files = ["job.err", "slurm-*.err", "slurm-*.out", "job.out"]

        unreadable = []
        for error_file in error_files:
            try:
                # remote_dir is quoted (it comes from config.remote_work_dir);
                # error_file stays outside the quotes because it is a glob.
                stdout, _ = self.connection_manager.execute_remote_command(
                    f"cat {shlex.quote(remote_dir)}/{error_file} 2>/dev/null"
                )
                if stdout.strip():
                    return stdout
            except Exception as exc:
                logger.warning(
                    "Job %s: could not read %s/%s (%s).",
                    job_id,
                    remote_dir,
                    error_file,
                    exc,
                )
                unreadable.append(f"{error_file} ({exc})")

        if unreadable:
            # "No error log found" is a statement about the cluster: there was
            # nothing to read. Saying it when the read itself failed reports
            # "I could not tell" as "no", and this string is what the user is
            # shown as the reason their job died.
            return (
                "Could not read the error log for job "
                f"{job_id}: {'; '.join(unreadable)}. The job may well have "
                "written one -- this is a failure to retrieve it, not "
                "evidence that it is absent."
            )
        return "No error log found"

    def extract_original_exception(
        self, job_id: str, active_jobs: Dict[str, Any]
    ) -> Optional[BaseException]:
        """The exception a failed job raised, with notes saying where it ran.

        The re-raised exception is the function's own, so ``except
        ValueError`` works; the traceback then pointed only at the caller's
        line, and nothing said which job, which directory or which log to
        look at. See :meth:`_unpickled_exception` for the reconstruction.
        """
        exception = self._unpickled_exception(job_id, active_jobs)
        if exception is not None and hasattr(exception, "add_note"):
            for note in self._notes_for_a_remote_exception(
                job_id, active_jobs.get(job_id) or {}, exception
            ):
                exception.add_note(note)
        return exception

    def _notes_for_a_remote_exception(
        self, job_id: str, job_info: Dict[str, Any], exception: BaseException
    ) -> List[str]:
        remote_dir = job_info.get("remote_dir")
        host = getattr(self.config, "cluster_host", None)
        notes = [f"Raised in clustrix job {job_id}" + (f" on {host}" if host else "")]
        if remote_dir:
            if getattr(self.config, "cluster_type", None) == "slurm":
                log = f"{remote_dir}/slurm-{job_id}.out (and .err)"
            else:
                log = f"{remote_dir}/job.err (and job.out)"
            notes[0] += f"; its directory is {remote_dir} and its log is {log}."
        else:
            notes[0] += "."
        if isinstance(exception, ModuleNotFoundError) and exception.name:
            notes.append(_missing_module_note(exception.name))
        return notes

    def _unpickled_exception(
        self, job_id: str, active_jobs: Dict[str, Any]
    ) -> Optional[BaseException]:
        """
        Extract and reconstruct the original exception from a failed remote job.

        This method enables proper exception propagation by retrieving and deserializing
        exception objects that were pickled during remote execution. This allows users
        to catch specific exception types (e.g., ValueError, KeyError) rather than
        generic RuntimeError wrappers.

        **Exception Reconstruction Process:**

        1. **Download Pickled Data**: Retrieves the error.pkl file from the remote job directory
        2. **Deserialize Exception**: Safely unpickles the exception data
        3. **Type Preservation**: Maintains original exception types and messages
        4. **Fallback Handling**: Creates RuntimeError for malformed exception data

        **Supported Exception Formats:**
        - **Direct Exception Objects**: Exception instances pickled directly
        - **Dictionary Format**: {'error': message, 'traceback': trace} structures
        - **Graceful Degradation**: Returns None if extraction fails

        Args:
            job_id: Unique identifier for the failed job
            active_jobs: Dictionary of active job information

        Returns:
            Optional[BaseException]: The original exception object if successfully extracted,
                               RuntimeError for recoverable data, or None if extraction
                               fails completely.

        Examples:
            >>> # Original ValueError preserved
            >>> exc = status_manager.extract_original_exception("job_123", active_jobs)
            >>> isinstance(exc, ValueError)  # True
            >>> str(exc)  # "Division by zero"

            >>> # Dictionary format converted
            >>> exc = status_manager.extract_original_exception("job_456", active_jobs)
            >>> isinstance(exc, RuntimeError)  # True (fallback)
            >>> str(exc)  # "Original error message"

            >>> # Extraction failed
            >>> exc = status_manager.extract_original_exception("job_789", active_jobs)
            >>> exc is None  # True

        Note:
            This method is called by `wait_for_result()` to enable proper exception
            re-raising. When successful, users can catch specific exception types
            instead of generic RuntimeError messages.

        See Also:
            get_error_log(): Retrieves error information for logging/display
            wait_for_result(): Main method that uses both error retrieval functions
        """
        job_info = active_jobs.get(job_id)
        if not job_info:
            return None

        # Authentication is outside the try for the same reason as in
        # get_error_log: a refusal must reach the user, not be turned into
        # "no exception could be extracted".
        payload = self._authenticated_error_payload(job_id, job_info)
        if payload is not None:
            try:
                # dill: matches how the stages write it, and keeps
                # a custom exception class bound to the caller's own. Safe to
                # deserialize only because the bytes just verified.
                error_data = loads_remote_payload(payload)

                # Return the exception object if it is one
                # BaseException: what the function raised may be a
                # ``class Stop(BaseException)`` or KeyboardInterrupt of its
                # own (stage 2 reports those too), raised here as itself.
                if isinstance(error_data, BaseException):
                    return error_data
                elif isinstance(error_data, dict):
                    # The remote stages ship the exception object itself under
                    # 'exception'. Prefer it: rebuilding from the message alone
                    # loses the type, so `except ValueError` would not fire.
                    original = error_data.get("exception")
                    # The iteration mark of a divided loop's piece, reported
                    # beside the exception (``loop_workers.MARKS``) and
                    # authenticated with it: recorded for the exception
                    # raised here, for ``parallelize.run`` to read.
                    mark = error_data.get("iteration_mark")
                    if isinstance(original, BaseException):
                        if error_data.get("traceback"):
                            original.__cause__ = RemoteTraceback(
                                str(error_data["traceback"])
                            )
                        if mark is not None:
                            remember_mark(original, mark)
                        return original
                    if "error" in error_data:
                        described = RuntimeError(error_data["error"])
                        if (
                            type(mark) is tuple
                            and len(mark) == 4
                            and type(mark[3]) is tuple
                        ):
                            # The loop's own error, which did not travel as
                            # itself: not to be raised as this stand-in.
                            remember_mark(
                                described,
                                mark[:3]
                                + (
                                    mark[3] + ("an error that could not be sent back",),
                                ),
                            )
                        return described

            except Exception:
                # Authenticated but unreadable; the caller falls back to the
                # text error log.
                logger.warning(
                    "Job %s error.pkl verified but could not be deserialized.",
                    job_id,
                )

        return None
