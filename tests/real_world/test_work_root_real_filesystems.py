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


def _moved_aside(work, name):
    return _sh(f"cd {work} && ls -d {name}.untrusted-* 2>/dev/null || true").split()


@pytest.mark.parametrize("group", ["", "clxshared"])
def test_a_0775_envs_is_moved_aside_and_the_job_runs(base, group):
    """tensor01's envs/: 0775, the account's private group (``""``: clx's
    own), in a 0700 home -- and one a shared group can write. What is in
    envs/ is run as it stands, so neither is reused: each is renamed away
    and the job runs in a new, 0700 one, at the cost of one rebuild."""
    work = f"{base}/work"
    chgrp = f" && chgrp {group} {work}/envs" if group else ""
    _sh(
        f"mkdir -m 700 {base} {work} && mkdir {work}/envs && "
        f"touch {work}/envs/planted{chgrp} && chmod 775 {work}/envs"
    )
    print(_sh(f"ls -ldn {work}/envs; getent group $(stat -c %g {work}/envs)"))

    assert _run_a_job_in(work) == 42

    assert _sh(f"stat -c %a {work}/envs") == "700"
    aside = _moved_aside(work, "envs")
    assert len(aside) == 1, aside
    assert _sh(f"ls -A {work}/{aside[0]}") == "planted", "it was reused"
    assert _sh(f"stat -c %a {work}/{aside[0]}") == "775", "it was chmodded"


def test_a_build_directory_reached_through_a_link_is_moved_aside(base):
    """The check resolves the link; the build would use the unresolved path.
    The link is renamed away and a real directory made in its place."""
    work = f"{base}/work"
    _sh(
        f"mkdir -m 700 {base} {work} {base}/elsewhere && "
        f"ln -s {base}/elsewhere {work}/tools"
    )

    assert _run_a_job_in(work) == 42

    assert _sh(f"test -L {work}/tools || stat -c %a {work}/tools") == "700"
    assert len(_moved_aside(work, "tools")) == 1
    assert _sh(f"ls -A {base}/elsewhere") == "", "the build used the link"


def test_a_replaced_tools_moves_envs_aside_too(base):
    """Every environment was built with what was in tools/: when tools/ is
    replaced, envs/ is too, so each is rebuilt from the new uv and Python."""
    work = f"{base}/work"
    _sh(
        f"mkdir -m 700 {base} {work} {work}/envs && touch {work}/envs/planted "
        f"&& mkdir {work}/tools && chmod 775 {work}/tools"
    )

    assert _run_a_job_in(work) == 42

    assert len(_moved_aside(work, "tools")) == 1
    envs_aside = _moved_aside(work, "envs")
    assert len(envs_aside) == 1, envs_aside
    assert _sh(f"ls -A {work}/{envs_aside[0]}") == "planted"
    assert "planted" not in _sh(f"ls -A {work}/envs")
