"""The work-root check against a real sshd on Linux, on real directories (S4).

tensor's layout was refused although no one else could touch it: a 0700
home, under it ``~/.clustrix`` left 0775 by umask 0002, group the account's
own private group. Here ``clx`` (private group ``clx``, no other member)
gets the same layout; and a 0775 work directory whose group,
``clxshared``, also holds ``clxpeer`` must still be refused.
``scripts/setup_local_slurm.sh`` makes both accounts and the group.

Run as ``tests/real_world/test_local_sshd_slurm.py`` describes.
"""

import shlex
import uuid

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager
from clustrix.work_root import WorkRootRefused
from tests.real_world.test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    USER,
    _remote,
    host_facts,
    pytestmark,
)


def _connected():
    config = ClusterConfig(
        cluster_type="ssh",
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
    )
    return ConnectionManager(config)  # connects on entering ``with``


def _sh(command: str) -> str:
    done = _remote(command)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def base(host_facts):
    """A fresh directory under the test account's home, removed afterwards."""
    path = f"/home/{USER}/clustrix-work-root-{uuid.uuid4().hex[:8]}"
    yield path
    _sh(f"chmod -R u+rwx {shlex.quote(path)} 2>/dev/null; rm -rf {shlex.quote(path)}")


def test_a_0775_private_group_subtree_under_a_0700_home_is_accepted(base):
    home = f"{base}/home"
    work = f"{home}/.clustrix/usecases"
    group = _sh("id -gn")
    print("private group:", _sh(f"getent group {shlex.quote(group)}"))
    _sh(
        f"mkdir -m 700 {base} {home} && mkdir -m 775 {home}/.clustrix {work} "
        f"&& chmod 775 {home}/.clustrix {work} && ls -ldn {home} {home}/.clustrix {work}"
    )

    with _connected() as manager:
        root = manager.verified_work_root(work)

    assert root == work
    modes = _sh(f"stat -c '%a %n' {home}/.clustrix {work}")
    print(modes)
    assert modes.splitlines() == [f"775 {home}/.clustrix", f"700 {work}"]


def test_every_level_the_check_creates_is_0700(base):
    _sh(f"mkdir -m 700 {base}")
    with _connected() as manager:
        manager.verified_work_root(f"{base}/a/b/c")
    assert _sh(f"stat -c %a {base}/a {base}/a/b {base}/a/b/c").split() == ["700"] * 3


def test_a_0775_work_directory_whose_group_has_another_member_is_refused(base):
    members = _sh("getent group clxshared")
    assert members.split(":")[3].split(",") != [USER], (
        f"clxshared must hold another account ({members!r}): rerun "
        "scripts/setup_local_slurm.sh"
    )
    work = f"{base}/work"
    _sh(
        f"mkdir -m 755 {base} && mkdir {work} && chgrp clxshared {work} "
        f"&& chmod 775 {work}"
    )
    gid = _sh(f"stat -c %g {work}")

    with _connected() as manager:
        with pytest.raises(WorkRootRefused) as refused:
            manager.verified_work_root(work)

    message = str(refused.value)
    print(message)
    assert message.startswith(
        f"clustrix: the work directory {work} can be written to by other "
        f"users (mode drwxrwxr-x: group {gid})."
    )
    assert _sh(f"stat -c %a {work}") == "775", "the refused directory was changed"


def _run_a_job_in(work):
    """A real ``@cluster`` call on the ssh backend with ``remote_work_dir=work``."""
    from clustrix import cluster, configure

    configure(
        cluster_type="ssh",
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir=work,
        replicate_local_environment=False,
        job_poll_interval=1,
        job_wait_timeout=600,
    )

    @cluster(cores=1)
    def answer():
        return 6 * 7

    return answer()


def test_a_0775_private_group_envs_under_a_0700_home_lets_a_job_run(base):
    """tensor01: ``envs/`` 0775, group the account's private group, in a
    0700 home. The environment build's own check refused it."""
    work = f"{base}/work"
    _sh(f"mkdir -m 700 {base} {work} && mkdir {work}/envs && chmod 775 {work}/envs")
    print(_sh(f"ls -ldn {work}/envs; getent group $(stat -c %g {work}/envs)"))

    assert _run_a_job_in(work) == 42
    assert _sh(f"stat -c %a {work}/envs") == "700"


def test_a_0775_envs_whose_group_has_another_member_is_refused(base):
    work = f"{base}/work"
    _sh(
        f"mkdir -m 700 {base} {work} && mkdir {work}/envs "
        f"&& chgrp clxshared {work}/envs && chmod 775 {work}/envs"
    )
    gid = _sh(f"stat -c %g {work}/envs")

    with pytest.raises(WorkRootRefused) as refused:
        _run_a_job_in(work)

    message = str(refused.value)
    print(message)
    assert message.startswith(
        f"clustrix: the work directory {work}/envs can be written to by other "
        f"users (mode drwxrwxr-x: group {gid})."
    )
    assert _sh(f"ls -A {work}/envs") == "", "the build ran anyway"


def test_a_build_directory_reached_through_a_link_is_refused(base):
    """The check resolves the link; the build would use the unresolved path.
    Rather than build in a path other than the one judged, refuse."""
    work = f"{base}/work"
    _sh(
        f"mkdir -m 700 {base} {work} {base}/elsewhere && ln -s {base}/elsewhere {work}/tools"
    )

    with pytest.raises(WorkRootRefused) as refused:
        _run_a_job_in(work)

    message = str(refused.value)
    print(message)
    assert message.startswith(
        f"clustrix: {work}/tools resolves to {base}/elsewhere, and the "
        "environment build uses the path it was given"
    )
    assert _sh(f"ls -A {base}/elsewhere") == "", "the build ran anyway"
