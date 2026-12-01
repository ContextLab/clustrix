"""SLURM scheduler and plain-SSH job submission and monitoring.

This module handles job submission, monitoring, and status checking for SLURM
and for direct execution over SSH.

Clustrix ships no PBS/Torque or SGE submission. Neither has been verified
against a real scheduler of that kind, so neither is offered. Support for
them is tracked in issues #140 and #141.
"""

import os
import re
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
    JOB_SECRET_ENVIRONMENT_NAME,
    JOB_SCRIPT_NAME,
    JOB_STDERR_NAME,
    JOB_STDOUT_NAME,
    build_directories,
    job_wants_cpu_torch,
    create_job_script,
    process_tree_cancel_command,
    refuse_uninstallable_imports,
    secret_environment_file,
    serializer_requirements,
    setup_two_venv_environment,
)
from .auto_stage import link_into_job_directory
from .executor_scheduler_status import SchedulerStatusManager
from .job_records import JobRecord

logger = logging.getLogger(__name__)

#: In ``tools/``: a random id made once with it, so an environment can tell
#: whether it was built with this ``tools/`` (``_prove_build_directories``).
TOOLS_GENERATION_NAME = ".clustrix_generation"
#: In each environment: the ``tools/`` generation it is built with.
ENVIRONMENT_GENERATION_NAME = ".clustrix_tools_generation"


#: A job directory's name, as a path segment: ``job_<seconds>_<8 hex>``.
#: ``decorator`` looks for it in what a job returns, to say when a returned
#: path is inside a directory that is deleted once the job succeeds.
#: The whole of a one-line path (no control characters) through a job
#: directory. Used with ``fullmatch``: text that merely mentions a job
#: directory is not a path in one.
JOB_PATH_PATTERN = re.compile(
    r"[^\x00-\x1f\x7f]*/job_\d+_[0-9a-f]{8}(?:/[^\x00-\x1f\x7f]*)?"
)


def job_directory_name() -> str:
    """A new job directory's name, matched by ``JOB_PATH_PATTERN``."""
    return f"job_{int(time.time())}_{secrets.token_hex(4)}"


class SchedulerManager:
    """Submits jobs to SLURM and plain SSH hosts."""

    def _prepare_job_dir(self, work_dir: str) -> tuple:
        """Create a job directory in ``work_dir`` and give it a signing key.

        Returns ``(remote_job_dir, key)``; ``remote_job_dir`` is in the
        physical work root (``ConnectionManager.verified_work_root``) and is the path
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
        root = self.connection_manager.verified_work_root(work_dir)
        remote_job_dir = f"{root}/{job_directory_name()}"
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
        # environment_variables may be secrets, so they travel the way the
        # key does -- 0600, over SFTP -- and job.sh only sources and deletes
        # the file (utils.secret_environment_load_line).
        environment = secret_environment_file(self.config)
        if environment:
            self.connection_manager.create_remote_file(
                f"{remote_job_dir}/{JOB_SECRET_ENVIRONMENT_NAME}",
                environment,
                mode=0o600,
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

    def _prove_build_directories(self, tools: str, envs: str, environment: str) -> None:
        """Make ``tools/``, ``envs/`` and ``environment`` safe to build in.

        Each is proven private or moved aside and made anew
        (``ConnectionManager.private_build_directory``). Every environment
        is built with what is in ``tools/``, so:

        * a ``tools/`` being replaced has ``envs/`` moved aside first; and
        * ``tools/`` carries a random generation id
          (:data:`TOOLS_GENERATION_NAME`, made once, atomically) that each
          environment records (:data:`ENVIRONMENT_GENERATION_NAME`). An
          environment holding anything without this ``tools/``'s id -- one
          built before a ``tools/`` was replaced by a process that died
          before it could move ``envs/`` aside, or by a clustrix that wrote
          no id -- is moved aside and built again.
        """
        manager = self.connection_manager
        manager.private_build_directory(tools, dependents=(envs,))
        mine = f"{tools}/{TOOLS_GENERATION_NAME}"
        offered = f"{mine}.{secrets.token_hex(8)}"
        # ln fails if the id exists: it is made whole, once, and kept.
        out, _ = manager.execute_remote_command(
            f"umask 077; printf '%s\\n' {secrets.token_hex(16)} > {shlex.quote(offered)}"
            f" && {{ ln {shlex.quote(offered)} {shlex.quote(mine)} 2>/dev/null; "
            f"rm -f {shlex.quote(offered)}; cat {shlex.quote(mine)}; }}",
            check=True,
        )
        generation = out.strip()
        if not re.fullmatch(r"[0-9a-f]{32}", generation):
            raise RuntimeError(
                f"clustrix: {mine} holds {generation!r}, not an id clustrix "
                f"wrote. Remove {tools} and submit again."
            )
        manager.private_build_directory(envs)
        manager.private_build_directory(environment)
        recorded = f"{environment}/{ENVIRONMENT_GENERATION_NAME}"
        out, _ = manager.execute_remote_command(
            f'if [ "$(cat {shlex.quote(recorded)} 2>/dev/null)" = {generation} ]; '
            f'then echo same; elif [ -z "$(ls -A {shlex.quote(environment)})" ]; '
            "then echo empty; else echo other; fi",
            check=True,
        )
        if out.strip() == "same":
            return
        if out.strip() != "empty":
            manager.move_aside(
                environment,
                f"it was not built with {tools} as it is now "
                f"(generation {generation}).",
            )
            manager.private_build_directory(environment)
        staged = f"{recorded}.{secrets.token_hex(8)}"
        manager.execute_remote_command(
            f"umask 077; printf '%s\\n' {generation} > {shlex.quote(staged)} "
            f"&& mv -f {shlex.quote(staged)} {shlex.quote(recorded)}",
            check=True,
        )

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
            # tools/, envs/ and this environment by the work-root decision,
            # held stricter because what is in them is run: one anyone but
            # its owner could write is renamed away, never chmodded and
            # reused, and a new one made 0700. Every environment is built
            # with what is in tools/, so a replaced tools/ replaces envs/.
            cpu_torch = job_wants_cpu_torch(
                self.connection_manager.ssh_client, requirements, self.config
            )
            tools, envs, environment = build_directories(
                remote_job_dir, requirements, self.config, cpu_torch
            )
            self._prove_build_directories(tools, envs, environment)
            logger.info("Setting up the job's Python environment on the cluster")
            venv_info = setup_two_venv_environment(
                self.connection_manager.ssh_client,
                remote_job_dir,
                requirements,
                self.config,
                cpu_torch,
            )
            self._environments[environment_key] = venv_info
        # Per job, not per environment: two jobs that share an environment
        # do not import the same things.
        refuse_uninstallable_imports(
            venv_info["skipped_packages"], func_data.get("imported_distributions", ())
        )
        return venv_info

    def submit_slurm_job(
        self,
        func_data: Dict[str, Any],
        job_config: Dict[str, Any],
        record: Optional[JobRecord] = None,
    ) -> str:
        """Submit job via SLURM."""
        remote_job_dir, result_key = self._stage_job_directory(func_data)
        if record is not None:
            # Before anything is submitted (#183): a client that dies from
            # here on leaves a record that names the directory and its key.
            record.staged(remote_job_dir, result_key)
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

        if record is not None:
            record.submitted(job_id)

        # Store job info
        self.active_jobs[job_id] = {
            "remote_dir": remote_job_dir,
            "result_key": result_key,
            "status": "submitted",
            "submit_time": time.time(),
        }

        return job_id

    def submit_ssh_job(
        self,
        func_data: Dict[str, Any],
        job_config: Dict[str, Any],
        record: Optional[JobRecord] = None,
    ) -> str:
        """Submit job via direct SSH using two-venv approach."""
        remote_job_dir, result_key = self._stage_job_directory(func_data)
        if record is not None:
            # Before anything is submitted (#183): a client that dies from
            # here on leaves a record that names the directory and its key.
            record.staged(remote_job_dir, result_key)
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
        if record is not None:
            record.submitted(job_id, int(pid))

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

    def extract_original_exception(self, job_id: str) -> Optional[BaseException]:
        """Extract and reconstruct the original exception from a failed remote job."""
        return self.status_manager.extract_original_exception(job_id, self.active_jobs)

    def cancel_job(self, job_id: str):
        """Cancel a running job."""
        if self.config.cluster_type == "slurm":
            # "--": an id is never read as an option, whatever it says.
            self.connection_manager.execute_remote_command(
                f"scancel -- {shlex.quote(str(job_id))}", check=True
            )
        elif self.config.cluster_type == "ssh":
            pid = (self.active_jobs.get(job_id) or {}).get("pid")
            if pid is None:
                raise ValueError(
                    f"Cannot cancel {job_id}: this executor did not start it, "
                    "so it does not know which remote process it is."
                )
            # The recorded pid is the wrapper shell; job.sh and the Python
            # running the function are under it. It was started in the job
            # directory, and a pid whose working directory is anything else
            # is a recycled one and not killed. Without /proc that cannot be
            # checked, so nothing is killed: a recycled pid may be anyone's.
            directory = self.active_jobs[job_id]["remote_dir"]
            remote_dir = shlex.quote(directory)
            pid = int(pid)
            stdout, _ = self.connection_manager.execute_remote_command(
                "if [ ! -d /proc/self ]; then echo noproc; "
                f"elif [ ! -d /proc/{pid} ]; then echo gone; "
                f'elif [ "$(readlink /proc/{pid}/cwd)" = {remote_dir} ]; then '
                f"{process_tree_cancel_command(pid)}; "
                "else echo recycled; fi",
                check=True,
            )
            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            outcome = lines[-1] if lines else ""
            # Only an outcome that says the job is stopped counts; the job
            # stays this executor's otherwise.
            if outcome not in ("killed", "gone"):
                why = {
                    "noproc": f"{self.config.cluster_host} has no /proc, so "
                    f"clustrix cannot check that process {pid} is still job "
                    f"{job_id} and not a recycled pid belonging to something "
                    "else",
                    "recycled": f"process {pid} is no longer job {job_id} -- its "
                    "working directory is elsewhere, so the pid was reused -- "
                    "and it was left alone",
                    "unsignalled": f"process {pid} could not be signalled",
                }.get(outcome, f"the host answered {outcome!r}")
                raise RuntimeError(
                    f"Not cancelled: {why}. Stop it yourself if it is still "
                    f"running: its directory is {directory}."
                )

        if job_id in self.active_jobs:
            del self.active_jobs[job_id]
