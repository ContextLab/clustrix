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
