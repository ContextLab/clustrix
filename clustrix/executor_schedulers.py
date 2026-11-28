"""SLURM scheduler and plain-SSH job submission and monitoring.

This module handles job submission, monitoring, and status checking for SLURM
and for direct execution over SSH.

Clustrix ships no PBS/Torque or SGE submission. Neither has been verified
against a real scheduler of that kind, so neither is offered. Support for
them is tracked in issues #140 and #141.
"""

import os
import secrets
import shlex
import time
import tempfile
import pickle
import json
import logging
from typing import Dict, Any, Optional

from .utils import (
    DEFAULT_JOB_NAME,
    JOB_EXIT_NAME,
    JOB_FUNCTION_DATA_NAME,
    JOB_RESULT_KEY_NAME,
    JOB_SCRIPT_NAME,
    JOB_STDERR_NAME,
    JOB_STDOUT_NAME,
    create_job_script,
    process_tree_kill_command,
    refuse_uninstallable_imports,
    serializer_requirements,
    setup_two_venv_environment,
)
from .auto_stage import link_into_job_directory
from .executor_scheduler_status import SchedulerStatusManager

logger = logging.getLogger(__name__)


class SchedulerManager:
    """Submits jobs to SLURM and plain SSH hosts."""

    def _private_work_root(self, work_dir: str) -> str:
        """The physical path of ``work_dir``, once it is proven private (S4).

        Every ``job_*`` directory, its payload and its signing key are made
        in this directory, so it is held to the rule ``tools/`` and
        ``envs/`` are, and more: 0.1's default was ``/tmp/clustrix``, which
        whoever submitted first on a login node owned for everybody.

        The shell resolves it through every link (``cd -P``/``pwd -P``)
        and prints the result; every later step -- the job directory, SFTP,
        submission, retrieval -- uses that printed path, never the one
        configured, so a link retargeted after the check changes nothing.
        The resolved directory must be this account's and writable by no
        one else; it is made 0700 only then, so a directory another user
        owns is never chmodded. Each ancestor up to ``/`` must be owned by
        this account or root, and may be writable by group or others only
        with the sticky bit (``/tmp``): otherwise whoever can write it can
        rename the work root away and put their own in its place.
        """
        script = "\n".join(
            [
                f"_cx_dir={shlex.quote(work_dir)}",
                'mkdir -p -m 700 "$_cx_dir" || exit 1',
                '_cx_dir=$(cd -P "$_cx_dir" && pwd -P) || exit 1',
                "_cx_me=$(id -u)",
                '_cx_p="$_cx_dir"',
                "while :; do",
                "  _cx_owner=$(ls -ldn \"$_cx_p\" | awk '{print $3}')",
                '  _cx_mode=$(ls -ld "$_cx_p" | cut -c1-10)',
                '  if [ "$_cx_p" = "$_cx_dir" ]; then',
                '    if [ "$_cx_owner" != "$_cx_me" ]; then',
                '      echo "clustrix: the work directory $_cx_p is not this '
                "account's, so nothing in it can be trusted. Set "
                'remote_work_dir to a directory of your own." >&2; exit 1',
                "    fi",
                '    case "$_cx_mode" in ?????w????|????????w?)',
                '      echo "clustrix: the work directory $_cx_p can be '
                "written to by other users ($_cx_mode). Set remote_work_dir "
                'to a directory of your own." >&2; exit 1 ;;',
                "    esac",
                "  else",
                '    if [ "$_cx_owner" != "$_cx_me" ] && [ "$_cx_owner" != 0 ]; then',
                '      echo "clustrix: $_cx_p, above the work directory '
                "$_cx_dir, belongs to another account, which could replace "
                'it. Set remote_work_dir to a directory of your own." >&2; exit 1',
                "    fi",
                '    case "$_cx_mode" in ?????????t|?????????T) ;;',
                "      ?????w????|????????w?)",
                '      echo "clustrix: $_cx_p, above the work directory '
                "$_cx_dir, can be written to by other users ($_cx_mode) "
                "without the sticky bit, so it could be replaced. Set "
                'remote_work_dir to a directory of your own." >&2; exit 1 ;;',
                "    esac",
                "  fi",
                '  [ "$_cx_p" = / ] && break',
                '  _cx_p=$(dirname "$_cx_p")',
                "done",
                'chmod 700 "$_cx_dir" || exit 1',
                "printf '%s\\n' \"$_cx_dir\"",
            ]
        )
        out, _ = self.connection_manager.execute_remote_command(script, check=True)
        resolved = out.strip().splitlines()[-1] if out.strip() else ""
        if not resolved.startswith("/"):
            raise RuntimeError(
                f"The work directory {work_dir} could not be resolved on the "
                f"cluster (the check printed {out!r})."
            )
        return resolved

    def _prepare_job_dir(self, work_dir: str) -> tuple:
        """Create a job directory in ``work_dir`` and give it a signing key.

        Returns ``(remote_job_dir, key)``; ``remote_job_dir`` is in the
        physical work root (:meth:`_private_work_root`) and is the path
        every later step must use.

        The key lets the caller verify result.pkl before unpickling it, which
        matters because unpickling executes code (#121). It is written inside
        the job directory with 0600, and the directory itself is 0700, so on a
        shared filesystem another user can neither read the key nor forge a
        result that verifies against it.

        This bounds the trust to whoever can already read the job directory.
        It is not a defence against a wholly compromised remote host -- that
        host runs the function anyway -- but it does stop an unrelated user,
        a stale file, or a truncated transfer from being loaded as code.

        The key is written over SFTP rather than by a shell command. Writing it
        with `printf '%s' <key> > file` would put the key in the remote command
        line, and on a default Linux `/proc` any user on that login node can
        read another user's command line out of `ps` -- which would hand the
        secret to exactly the people the 0700 directory is meant to exclude.
        """
        root = self._private_work_root(work_dir)
        remote_job_dir = f"{root}/job_{int(time.time())}_{secrets.token_hex(4)}"
        # `mkdir -p` succeeds on a directory that already exists and is owned
        # by somebody else, and an unchecked `chmod` then fails silently. Job
        # directory names were fully predictable, so on a world-writable
        # remote_work_dir an attacker could pre-create the directory, receive
        # the signing key into it, and forge a result -- turning the defence
        # into a code-execution path on the *submitting* machine. Create it
        # exclusively, and refuse to continue if that fails.
        self.connection_manager.execute_remote_command(
            f"mkdir -m 700 {shlex.quote(remote_job_dir)}", check=True
        )
        key = secrets.token_hex(32)
        self.connection_manager.create_remote_file(
            f"{remote_job_dir}/{JOB_RESULT_KEY_NAME}", key, mode=0o600
        )
        return remote_job_dir, key

    def __init__(self, config, connection_manager):
        """Initialize scheduler manager.

        Args:
            config: ClusterConfig instance
            connection_manager: ConnectionManager instance for SSH operations
        """
        self.config = config
        self.connection_manager = connection_manager
        self.active_jobs: Dict[str, Any] = {}
        self.status_manager = SchedulerStatusManager(config, connection_manager)
        # The environment each set of requirements resolved to, for the life
        # of this manager. A loop divided into N jobs submits N payloads with
        # the same requirements; without this each submission re-verified
        # the same environment over SSH, which took longer than the jobs.
        self._environments: Dict[str, Dict[str, Any]] = {}

    def _stage_job_directory(self, func_data: Dict[str, Any]) -> tuple:
        """Create the remote job directory and upload the function data.

        Every scheduler needs exactly this, and each carried its own copy.

        Returns:
            (remote_job_dir, result_key)
        """
        work_dir = self.connection_manager.resolve_remote_path(
            self.config.remote_work_dir
        )
        remote_job_dir, result_key = self._prepare_job_dir(work_dir)

        with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
            pickle.dump(func_data, f, protocol=4)
            local_pickle_path = f.name
        try:
            self.connection_manager.upload_file(
                local_pickle_path, f"{remote_job_dir}/{JOB_FUNCTION_DATA_NAME}"
            )
        finally:
            os.unlink(local_pickle_path)

        return remote_job_dir, result_key

    def _job_requirements(self, func_data: Dict[str, Any]) -> Dict[str, str]:
        """The packages this job's execution environment is built from.

        By default the whole local environment, which cannot miss anything
        the function needs. With ``replicate_local_environment=False`` it is
        the set the function, its arguments and the project-local code
        shipped with it were found to import, closed over their dependencies
        -- a small environment that builds in seconds. That setting used to
        install nothing at all, so a function importing numpy could not run.

        Either way the serializers are pinned at the versions that wrote the
        payload (:func:`clustrix.utils.serializer_requirements`).
        """
        if getattr(self.config, "replicate_local_environment", True):
            return func_data["requirements"]
        return {
            **(func_data.get("required_packages") or {}),
            **serializer_requirements(),
        }

    def _setup_job_environment(self, remote_job_dir: str, func_data: Dict[str, Any]):
        """Build the Python environment the generated job script will activate.

        Shared by SLURM and SSH, which each used to carry their own copy of
        it (#120).

        The environment is always clustrix's own: a Python of this
        interpreter's minor version and this job's packages, built under
        ``remote_work_dir`` (``setup_two_venv_environment``). Nothing
        installed on the cluster is used in its place.

        Args:
            remote_job_dir: The job directory already staged on the cluster.
            func_data: The serialized function and its requirements.

        Returns the environment layout to generate the job script from. It
        is returned, not written onto ``self.config``: that is the shared,
        process-wide configuration, and two submissions on different threads
        (``async_submit``) each wrote their own layout there and could then
        generate a script from the other's.

        Raises:
            RuntimeError: when the environment could not be built, or when
                the job's own code imports a package the cluster could not
                install.
            TimeoutError: when the build outlasts ``venv_setup_timeout``;
                the build is stopped on the cluster first.
            ConnectionError: when the connection ends during the build.
        """
        requirements = self._job_requirements(func_data)
        environment_key = json.dumps(sorted(requirements.items()))
        venv_info = self._environments.get(environment_key)
        if venv_info is None:
            logger.info("Setting up the job's Python environment on the cluster")
            venv_info = setup_two_venv_environment(
                self.connection_manager.ssh_client,
                remote_job_dir,
                requirements,
                self.config,
            )
            self._environments[environment_key] = venv_info
        # Per job, not per environment: two jobs that share an environment
        # do not import the same things.
        refuse_uninstallable_imports(
            venv_info["skipped_packages"], func_data.get("imported_distributions", ())
        )
        return venv_info

    def submit_slurm_job(
        self, func_data: Dict[str, Any], job_config: Dict[str, Any]
    ) -> str:
        """Submit job via SLURM."""
        remote_job_dir, result_key = self._stage_job_directory(func_data)
        # Input files found for this call (clustrix.auto_stage) are linked
        # in at the relative paths the code names them by.
        link_into_job_directory(
            self.connection_manager, remote_job_dir, job_config.get("data_links", ())
        )
        venv_info = self._setup_job_environment(remote_job_dir, func_data)

        # Create job script
        script_content = create_job_script(
            cluster_type="slurm",
            job_config=job_config,
            remote_job_dir=remote_job_dir,
            config=self.config,
            venv_info=venv_info,
            job_name=func_data.get("func_info", {}).get("job_name") or DEFAULT_JOB_NAME,
        )

        # Upload and submit job script
        script_path = f"{remote_job_dir}/{JOB_SCRIPT_NAME}"
        self.connection_manager.create_remote_file(script_path, script_content)

        # Submit job
        # --parsable prints "<jobid>" or "<jobid>;<cluster>" and nothing else.
        # Taking the last word of the human-readable line meant that when
        # sbatch refused the job -- unknown partition, memory above the node
        # limit -- stdout was empty and this died on an IndexError that named
        # neither sbatch nor its reason.
        cmd = f"cd {shlex.quote(remote_job_dir)} && sbatch --parsable {JOB_SCRIPT_NAME}"
        stdout, stderr = self.connection_manager.execute_remote_command(cmd)
        job_id = stdout.strip().split(";")[0].strip()
        if not job_id.isdigit():
            raise RuntimeError(
                "sbatch did not accept the job. It said: "
                f"{(stderr.strip() or stdout.strip() or 'nothing')!r}. The job "
                f"script is at {remote_job_dir}/job.sh on the cluster."
            )

        # Store job info
        self.active_jobs[job_id] = {
            "remote_dir": remote_job_dir,
            "result_key": result_key,
            "status": "submitted",
            "submit_time": time.time(),
        }

        return job_id

    def submit_ssh_job(
        self, func_data: Dict[str, Any], job_config: Dict[str, Any]
    ) -> str:
        """Submit job via direct SSH using two-venv approach."""
        remote_job_dir, result_key = self._stage_job_directory(func_data)
        # Input files found for this call (clustrix.auto_stage) are linked
        # in at the relative paths the code names them by.
        link_into_job_directory(
            self.connection_manager, remote_job_dir, job_config.get("data_links", ())
        )
        venv_info = self._setup_job_environment(remote_job_dir, func_data)

        # Create execution script
        script_content = create_job_script(
            cluster_type="ssh",
            job_config=job_config,
            remote_job_dir=remote_job_dir,
            config=self.config,
            venv_info=venv_info,
        )

        script_path = f"{remote_job_dir}/{JOB_SCRIPT_NAME}"
        self.connection_manager.create_remote_file(script_path, script_content)

        # Run in the background, detached from this channel, and have the
        # wrapper record how the script ended. Two things depend on that
        # record. Completion: ``job.exit`` is written after everything else,
        # so its presence means result.pkl and its signature are whole --
        # polling for result.pkl alone raced the signature, which is written
        # a moment later. Failure: a job that is killed, or calls
        # ``sys.exit``, leaves no error report and may leave nothing on
        # stderr; without an exit status the only verdict available was
        # "still running", until job_wait_timeout a day later.
        quoted_dir = shlex.quote(remote_job_dir)
        #
        # The braces matter. `cd X && nohup ... &` backgrounds the whole
        # and-list in a subshell that still holds this channel's stdout and
        # stderr, so a real sshd kept the channel open -- and this call
        # blocked -- until the job had finished.
        cmd = (
            f"cd {quoted_dir} && {{ "
            f"nohup bash -c 'bash {JOB_SCRIPT_NAME} > {JOB_STDOUT_NAME} "
            f"2> {JOB_STDERR_NAME}; "
            f"echo $? > {JOB_EXIT_NAME}.tmp; mv {JOB_EXIT_NAME}.tmp {JOB_EXIT_NAME}' "
            "> /dev/null 2>&1 < /dev/null & echo $!; }"
        )
        stdout, stderr = self.connection_manager.execute_remote_command(cmd, check=True)
        pid = stdout.strip().splitlines()[-1] if stdout.strip() else ""
        if not pid.isdigit():
            raise RuntimeError(
                f"Could not start the job in {remote_job_dir}: the remote shell "
                f"did not report a process id (got {stdout!r}; stderr: "
                f"{stderr.strip()!r})."
            )

        # Named after the job directory, which is unique. A timestamp alone
        # gave two submissions in the same second the same id, and the second
        # silently replaced the first in active_jobs.
        job_id = "ssh_" + os.path.basename(remote_job_dir)[len("job_") :]

        self.active_jobs[job_id] = {
            "remote_dir": remote_job_dir,
            "result_key": result_key,
            "status": "running",
            "submit_time": time.time(),
            "pid": int(pid),
        }

        return job_id

    def check_job_status(self, job_id: str) -> str:
        """Check the current status of a job across multiple cluster schedulers."""
        return self.status_manager.check_job_status(job_id, self.active_jobs)

    def get_error_log(self, job_id: str) -> str:
        """Retrieve comprehensive error information from a failed job."""
        return self.status_manager.get_error_log(job_id, self.active_jobs)

    def extract_original_exception(self, job_id: str) -> Optional[Exception]:
        """Extract and reconstruct the original exception from a failed remote job."""
        return self.status_manager.extract_original_exception(job_id, self.active_jobs)

    def cancel_job(self, job_id: str):
        """Cancel a running job."""
        if self.config.cluster_type == "slurm":
            self.connection_manager.execute_remote_command(
                f"scancel {shlex.quote(str(job_id))}", check=True
            )
        elif self.config.cluster_type == "ssh":
            pid = (self.active_jobs.get(job_id) or {}).get("pid")
            if pid is None:
                raise ValueError(
                    f"Cannot cancel {job_id}: this executor did not start it, "
                    "so it does not know which remote process it is."
                )
            # The recorded pid is the wrapper shell; job.sh and the Python
            # running the function are under it.
            self.connection_manager.execute_remote_command(
                process_tree_kill_command(pid)
            )

        if job_id in self.active_jobs:
            del self.active_jobs[job_id]
