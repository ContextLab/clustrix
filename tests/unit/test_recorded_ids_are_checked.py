"""A record's ssh/slurm job id and pid are checked before they are used.

They reach a command line -- ``scancel ID``, ``kill PID`` -- so a record
that says ``--user=me`` must not become ``scancel --user=me``, which
cancels every job the account has. And where a host has no ``/proc``, a
recorded pid cannot be shown to still be the job's own process, so it is
not killed. Nothing is mocked: the records are real files, the process is
real, and the commands run through the in-process SSH server
(``tests/ssh_server.py``), which on macOS runs them where there is no
``/proc``.
"""

import os
import subprocess
import sys
import time

import pytest

from clustrix import job_records
from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor

from tests.ssh_server import LocalSSHServer

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-recorded-ids-are-checked"

SLURM = dict(cluster_type="slurm", cluster_host="h", username="u")


def _record(config, job_id, pid=None, remote_dir="/remote/job_1_0123abcd"):
    key = job_records.canonical_digest(("tampered", job_id, pid, remote_dir))
    record = job_records.JobRecord.new(key, config)
    record.staged(remote_dir, "k" * 64)
    record.submitted(job_id, pid=pid)
    return record


@pytest.mark.parametrize(
    "backend, job_id, pid",
    [
        ("slurm", "--user=u", None),
        ("slurm", "123;rm -rf ~", None),
        ("ssh", "-1", 4242),
        ("ssh", "ssh_1_0123abcd", "--all"),
    ],
)
def test_a_tampered_job_id_or_pid_is_refused_before_connecting(backend, job_id, pid):
    """Refused by format, so the host ``h`` -- which does not exist -- is
    never connected to. Before the check, the id went to the host as is."""
    config = ClusterConfig(**{**SLURM, "cluster_type": backend})
    record = _record(config, job_id, pid)
    problem = job_records.recorded_ids_problem(record.data)
    print(problem)
    assert problem is not None
    with ClusterExecutor(config) as executor:
        assert executor.adopt(record) is None
        with pytest.raises(ValueError, match="is refused"):
            executor.track_recorded(record)
        with pytest.raises(ValueError, match="is refused"):
            executor.recorded_job_status(record)
        assert executor.connection_manager.ssh_client is None


def test_real_ids_are_accepted():
    for data in (
        {"backend": "slurm", "job_id": "1827"},
        {"backend": "slurm", "job_id": "1827_3"},
        {"backend": "ssh", "job_id": "ssh_1795926861_9efdde77", "pid": 31337},
    ):
        assert job_records.recorded_ids_problem(data) is None, data


@pytest.mark.skipif(
    os.path.isdir("/proc/self"), reason="needs a host without /proc (macOS)"
)
def test_without_proc_a_recorded_pid_is_not_killed(tmp_path):
    """The pid may by now be anyone's process: refuse, and say why.

    Before, with no ``/proc`` to check the pid's directory, the kill ran
    unchecked; here it would have ended this real ``sleep``.
    """
    root = tmp_path / "served"
    job_dir = root / "job_1_0123abcd"
    job_dir.mkdir(parents=True)
    sleeper = subprocess.Popen(["sleep", "300"], cwd=job_dir)
    try:
        with LocalSSHServer(root=str(root), password=PASSWORD) as server:
            config = ClusterConfig(
                cluster_type="ssh",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password=PASSWORD,
                ssh_host_key_policy="auto_add",
                remote_work_dir=server.root,
            )
            record = _record(
                config,
                "ssh_1_0123abcd",
                sleeper.pid,
                remote_dir=os.path.join(server.root, "job_1_0123abcd"),
            )
            with ClusterExecutor(config) as executor:
                job_id = executor.track_recorded(record)
                with pytest.raises(RuntimeError, match="has no /proc") as refused:
                    executor.scheduler_manager.cancel_job(job_id)
                print(refused.value)
                # Not cancelled, so still this executor's job.
                assert job_id in executor.scheduler_manager.active_jobs
        time.sleep(1)
        assert sleeper.poll() is None, "the recorded pid was killed unchecked"
    finally:
        sleeper.kill()
        sleeper.wait()


# -- the kill command, in every shell a host may run it in -----------------

#: sshd runs a command through the account's login shell. Ubuntu's
#: ``useradd`` gives an account ``/bin/sh``, which there is dash; macOS ships
#: ``/bin/dash`` too. Each shell found here runs the command for real.
SHELLS = [
    shell
    for shell in ("/bin/sh", "/bin/dash", "/bin/bash", "/bin/zsh")
    if os.path.exists(shell)
]


def _tree():
    """A shell with a child and a grandchild, as a build or job is."""
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "sh -c 'sleep 60; true' & sleep 60; true"],
        start_new_session=True,
    )
    deadline = time.monotonic() + 10
    while True:
        found = subprocess.run(
            ["pgrep", "-P", str(proc.pid)], capture_output=True, text=True
        ).stdout.split()
        if len(found) == 2:
            return proc
        assert time.monotonic() < deadline, "the tree never started"
        time.sleep(0.05)


def _alive(pid):
    """Running, not merely unreaped: where PID 1 does not reap (a container
    whose init is ``sleep``) a killed process stays a zombie, which
    ``kill -0`` still finds."""
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_kill_command_stops_the_whole_tree_in_any_shell(shell):
    """``kill -TERM -- PIDS`` is refused by dash's ``kill`` ("Illegal number:
    -"), so on a host whose login shell is dash nothing was signalled: a
    timed-out environment build ran on holding its lock, and a cancel said
    ``unsignalled``. It passed on macOS, whose ``/bin/sh`` is bash."""
    from clustrix.utils import process_tree_cancel_command, process_tree_kill_command

    for command, expected in (
        (process_tree_kill_command, ""),
        (process_tree_cancel_command, "killed\n"),
    ):
        proc = _tree()
        tree = [proc.pid] + [
            int(p)
            for p in subprocess.run(
                ["pgrep", "-g", str(proc.pid)], capture_output=True, text=True
            ).stdout.split()
            if int(p) != proc.pid
        ]
        try:
            ran = subprocess.run(
                [shell, "-c", command(proc.pid)], capture_output=True, text=True
            )
            print(shell, command.__name__, repr(ran.stdout), repr(ran.stderr))
            assert ran.stdout == expected
            proc.wait(timeout=10)
            deadline = time.monotonic() + 10
            while any(_alive(pid) for pid in tree[1:]):
                assert time.monotonic() < deadline, f"{shell}: survivors {tree}"
                time.sleep(0.05)
        finally:
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("pid", [0, -1, -4242])
def test_a_pid_that_is_not_positive_is_refused(pid):
    """``kill -TERM -4242`` signals process group 4242 and ``kill 0`` the
    caller's own group; with no ``--`` in the command a pid must be > 0."""
    from clustrix.utils import process_tree_cancel_command, process_tree_kill_command

    for command in (process_tree_kill_command, process_tree_cancel_command):
        with pytest.raises(ValueError):
            command(pid)
