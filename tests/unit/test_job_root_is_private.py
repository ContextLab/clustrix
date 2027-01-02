"""The directory job directories are made in is this account's alone (S4).

``tools/`` and ``envs/`` were already refused when another user owns them or
can write to them. The job root -- ``remote_work_dir`` itself, where every
``job_*`` directory, its payload and its signing key are created -- was
created with a bare ``mkdir -p`` and used whoever owned it. 0.1's default
for it was ``/tmp/clustrix``: the first user on a login node to submit owned
it for everybody else.

Real SSH server (``tests/ssh_server.py``), real ``SchedulerManager``, real
shell and real directories; the refusal is the one the shell prints.
"""

import os
import stat
import sys

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager
from clustrix.executor_schedulers import (
    ENVIRONMENT_GENERATION_NAME,
    TOOLS_GENERATION_NAME,
    SchedulerManager,
)
from clustrix.utils import JOB_RESULT_KEY_NAME
from clustrix.work_root import WorkRootRefused

from tests.ssh_server import LocalSSHServer

if sys.platform == "win32":
    pytest.skip("the job root check is POSIX shell", allow_module_level=True)

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-private-job-root"


@pytest.fixture
def scheduler(tmp_path):
    root = tmp_path / "served"
    root.mkdir()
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
        manager = ConnectionManager(config)
        manager.setup_ssh_connection()
        try:
            yield SchedulerManager(config, manager)
        finally:
            manager.disconnect()


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _job_dirs(directory):
    return [p for p in directory.iterdir() if p.name.startswith("job_")]


def test_a_new_job_root_is_created_private(scheduler, tmp_path):
    work = tmp_path / "served" / "new-work"

    job_dir, key = scheduler._prepare_job_dir(str(work))

    assert _mode(work) == 0o700
    assert os.path.dirname(job_dir) == str(work.resolve())
    assert _mode(job_dir) == 0o700
    assert (work / os.path.basename(job_dir) / JOB_RESULT_KEY_NAME).read_text() == key


def test_an_existing_job_root_of_ones_own_is_made_private(scheduler, tmp_path):
    work = tmp_path / "served" / "work"
    work.mkdir()
    work.chmod(0o755)

    scheduler._prepare_job_dir(str(work))

    assert _mode(work) == 0o700


def _primary_group_is_private() -> bool:
    """What clustrix.work_root decides for this account, found independently.

    The account's primary group is its own -- trusted for group write on the
    job root -- when ``getent group`` succeeds and names a group called as
    the account with the same gid and no member listed. On GitHub's Ubuntu
    runners ``runner`` is such a group; on macOS there is no ``getent``.
    """
    import pwd
    import shutil
    import subprocess

    if shutil.which("getent") is None:
        return False
    found = subprocess.run(
        ["getent", "group", str(os.getgid())], capture_output=True, text=True
    )
    entry = found.stdout.strip().split(":")
    return (
        found.returncode == 0
        and len(entry) == 4
        and entry[0] == pwd.getpwuid(os.getuid()).pw_name
        and entry[2] == str(os.getgid())
        and entry[3] == ""
    )


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o1777])
def test_a_job_root_others_can_write_to_is_refused(scheduler, tmp_path, mode):
    if mode == 0o775 and _primary_group_is_private():
        pytest.skip(
            "group write here is this account's own private group, which is "
            "trusted; test_a_job_root_writable_only_by_ones_private_group_is_used "
            "covers that case"
        )
    work = tmp_path / "served" / "shared"
    work.mkdir()
    work.chmod(mode)

    with pytest.raises(RuntimeError) as refused:
        scheduler._prepare_job_dir(str(work))

    print(refused.value)
    assert "can be written to by other users" in str(refused.value)
    assert not _job_dirs(work), "a job directory was made anyway"
    assert _mode(work) == mode, "the refused root was changed"


@pytest.mark.skipif(
    not _primary_group_is_private(),
    reason="this account's primary group is shared (or getent is absent), so "
    "group write on the job root is refused; the test above covers that",
)
def test_a_job_root_writable_only_by_ones_private_group_is_used(scheduler, tmp_path):
    work = tmp_path / "served" / "private-group"
    work.mkdir()
    work.chmod(0o775)

    job_dir = scheduler._prepare_job_dir(str(work))

    print(job_dir)
    assert _job_dirs(work), "no job directory was made"


def test_a_link_to_a_shared_job_root_is_judged_by_where_it_leads(scheduler, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o777)
    work = tmp_path / "served" / "linked"
    work.symlink_to(elsewhere)

    with pytest.raises(RuntimeError, match="can be written to by other users"):
        scheduler._prepare_job_dir(str(work))

    assert not _job_dirs(elsewhere)


def test_a_private_root_inside_a_directory_others_can_write_is_refused(
    scheduler, tmp_path
):
    """The root is 0700 and this account's, but its parent is 0777 without
    the sticky bit: whoever can write the parent can rename the root away
    and put their own in its place. Reached here through a link, as a work
    root on a shared filesystem often is."""
    shared = tmp_path / "shared-parent"
    shared.mkdir()
    shared.chmod(0o777)
    real_root = shared / "mine"
    real_root.mkdir(mode=0o700)
    work = tmp_path / "served" / "linked"
    work.symlink_to(real_root)

    with pytest.raises(RuntimeError) as refused:
        scheduler._prepare_job_dir(str(work))

    print(refused.value)
    assert "above the work directory" in str(refused.value)
    assert "without the sticky bit" in str(refused.value)
    assert not _job_dirs(real_root)


def test_a_sticky_shared_ancestor_such_as_tmp_is_accepted(scheduler, tmp_path):
    # Under the served root: the server's SFTP cannot reach outside it.
    shared = tmp_path / "served" / "sticky-parent"
    shared.mkdir()
    shared.chmod(0o1777)
    work = shared / "mine"

    job_dir, _ = scheduler._prepare_job_dir(str(work))

    assert _mode(work) == 0o700 and os.path.isdir(job_dir)


def test_every_later_step_uses_the_resolved_path(scheduler, tmp_path):
    """Retargeting the link after the check moves nothing that follows."""
    real_root = tmp_path / "served" / "real-root"
    real_root.mkdir(mode=0o700)
    work = tmp_path / "served" / "linked"
    work.symlink_to(real_root)

    job_dir, _ = scheduler._prepare_job_dir(str(work))

    assert job_dir.startswith(str(real_root.resolve()) + "/"), job_dir


def test_a_0775_subtree_under_a_home_only_its_owner_can_search_is_accepted(
    scheduler, tmp_path
):
    """tensor's layout: ``~`` is 0700 and umask 0002 left ``~/.clustrix``
    0775. No one else can reach it, so its group write is no risk. Each
    level clustrix makes is 0700, and the existing 0775 one is not touched."""
    home = tmp_path / "served" / "home"
    home.mkdir()
    home.chmod(0o700)
    dot = home / ".clustrix"
    dot.mkdir()
    dot.chmod(0o775)
    work = dot / "made" / "usecases"

    job_dir, _ = scheduler._prepare_job_dir(str(work))

    assert os.path.isdir(job_dir)
    assert _mode(dot) == 0o775, "an existing directory was changed"
    assert _mode(dot / "made") == 0o700, "a level clustrix made is not 0700"
    assert _mode(work) == 0o700


def _group_with_another_member():
    """A group of this account's that lists some other account as a member."""
    import grp
    import pwd

    me = pwd.getpwuid(os.getuid()).pw_name
    for gid in os.getgroups():
        try:
            members = grp.getgrgid(gid).gr_mem
        except KeyError:
            continue
        if any(member != me for member in members):
            return gid
    pytest.skip("this account is in no group that lists another member")


def test_a_0775_work_directory_whose_group_has_another_member_is_refused(
    scheduler, tmp_path
):
    """The reason comes first, and names the directory, the mode and the group."""
    gid = _group_with_another_member()
    home = tmp_path / "served" / "home"
    home.mkdir()
    home.chmod(0o755)
    work = home / "work"
    work.mkdir()
    os.chown(work, -1, gid)
    work.chmod(0o775)

    with pytest.raises(WorkRootRefused) as refused:
        scheduler._prepare_job_dir(str(work))

    message = str(refused.value)
    print(message)
    assert message.startswith(
        f"clustrix: the work directory {work.resolve()} can be written to by "
        f"other users (mode drwxrwxr-x: group {gid})."
    )
    assert "_cx_" not in message, "the remote script is quoted in the reason"
    assert _mode(work) == 0o775 and not _job_dirs(work)


def test_a_failing_remote_command_leads_with_what_it_printed(scheduler):
    with pytest.raises(RuntimeError) as failed:
        scheduler.connection_manager.execute_remote_command(
            "echo first >&2; echo 'the real reason' >&2; exit 3", check=True
        )
    message = str(failed.value)
    print(message)
    assert message.startswith(
        "Remote command failed (exit 3): first\nthe real reason\nThe command: "
    )


@pytest.mark.parametrize("which", ["tools", "envs"])
def test_a_build_directory_a_shared_group_can_write_is_moved_aside(
    scheduler, tmp_path, which, caplog
):
    """What is in ``tools/`` and ``envs/`` is run as it stands, so one a
    group can write is neither refused nor chmodded and reused: it is
    renamed away, with a WARNING, and a new one made 0700."""
    gid = _group_with_another_member()
    work = tmp_path / "served" / "work"
    scheduler._prepare_job_dir(str(work))
    shared = work / which
    shared.mkdir()
    (shared / "planted").write_text("not yours")
    os.chown(shared, -1, gid)
    shared.chmod(0o775)

    with caplog.at_level("WARNING", logger="clustrix.executor_connections"):
        made, replaced = scheduler.connection_manager.private_build_directory(
            str(shared)
        )

    print(caplog.text)
    assert made == str(shared.resolve()) and replaced
    assert _mode(shared) == 0o700 and list(shared.iterdir()) == []
    aside = [p for p in work.iterdir() if p.name.startswith(f"{which}.untrusted-")]
    assert len(aside) == 1, list(work.iterdir())
    assert (aside[0] / "planted").read_text() == "not yours"
    assert _mode(aside[0]) == 0o775, "the one moved aside was chmodded"
    assert f"was moved to {aside[0]}" in caplog.text
    assert f"(mode drwxrwxr-x: group {gid})" in caplog.text
    assert "It may be deleted." in caplog.text


def test_a_build_directory_reached_through_a_link_is_moved_aside(scheduler, tmp_path):
    """The build uses the path it was given, not where a link leads."""
    work = tmp_path / "served" / "work"
    scheduler._prepare_job_dir(str(work))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (work / "tools").symlink_to(elsewhere)

    made, replaced = scheduler.connection_manager.private_build_directory(
        str(work / "tools")
    )

    assert made == str((work / "tools").resolve()) and replaced
    assert not (work / "tools").is_symlink() and _mode(work / "tools") == 0o700
    aside = [p for p in work.iterdir() if p.name.startswith("tools.untrusted-")]
    assert len(aside) == 1 and aside[0].is_symlink()


def test_a_build_directory_under_a_shared_ancestor_is_refused_not_moved(
    scheduler, tmp_path
):
    """Renaming the directory away cannot fix what is above it."""
    work = tmp_path / "served" / "work"
    scheduler._prepare_job_dir(str(work))
    (work / "envs").mkdir(mode=0o700)
    work.chmod(0o777)
    try:
        with pytest.raises(WorkRootRefused) as refused:
            scheduler.connection_manager.private_build_directory(str(work / "envs"))
    finally:
        work.chmod(0o700)

    print(refused.value)
    assert not refused.value.only_the_directory
    assert sorted(p.name for p in work.iterdir() if "untrusted" in p.name) == []


def test_a_private_build_directory_is_used_and_reported_not_replaced(
    scheduler, tmp_path
):
    work = tmp_path / "served" / "work"
    scheduler._prepare_job_dir(str(work))
    (work / "tools").mkdir(mode=0o700)
    (work / "tools" / "kept").write_text("yours")

    made, replaced = scheduler.connection_manager.private_build_directory(
        str(work / "tools")
    )

    assert made == str((work / "tools").resolve()) and not replaced
    assert (work / "tools" / "kept").read_text() == "yours"
    assert [p for p in work.iterdir() if "untrusted" in p.name] == []


def test_moving_aside_a_directory_that_does_not_exist_does_nothing(
    scheduler, tmp_path, caplog
):
    work = tmp_path / "served" / "work"
    scheduler._prepare_job_dir(str(work))

    with caplog.at_level("WARNING", logger="clustrix.executor_connections"):
        scheduler.connection_manager.move_aside(str(work / "envs"), "a reason")

    assert sorted(p.name for p in work.iterdir() if "envs" in p.name) == []
    assert "was moved" not in caplog.text


# --- tools/ generations: no environment outlives the tools/ it was built with


def _build_dirs(scheduler, tmp_path):
    work = tmp_path / "served" / "work"
    scheduler._prepare_job_dir(str(work))
    work = work.resolve()
    return work, work / "tools", work / "envs", work / "envs" / "key"


def _prove(scheduler, tools, envs, environment):
    scheduler._prove_build_directories(str(tools), str(envs), str(environment))


def _generation(directory, name):
    return (directory / name).read_text().strip()


def test_an_environment_records_the_tools_generation_and_is_kept(scheduler, tmp_path):
    work, tools, envs, environment = _build_dirs(scheduler, tmp_path)
    _prove(scheduler, tools, envs, environment)
    made = _generation(tools, TOOLS_GENERATION_NAME)
    assert len(made) == 32
    assert _generation(environment, ENVIRONMENT_GENERATION_NAME) == made
    (environment / "venv2_execution").mkdir()

    _prove(scheduler, tools, envs, environment)

    assert _generation(tools, TOOLS_GENERATION_NAME) == made, "made only once"
    assert (environment / "venv2_execution").is_dir(), "a matching one was reused"
    assert [p for p in envs.iterdir() if "untrusted" in p.name] == []


@pytest.mark.parametrize("recorded", ["0" * 32, None])
def test_an_environment_from_another_tools_generation_is_moved_aside(
    scheduler, tmp_path, recorded, caplog
):
    """``tools/`` was replaced and the process died before ``envs/`` was
    moved aside (another id), or a clustrix that wrote no id built it."""
    work, tools, envs, environment = _build_dirs(scheduler, tmp_path)
    _prove(scheduler, tools, envs, environment)
    made = _generation(tools, TOOLS_GENERATION_NAME)
    (environment / "venv2_execution").mkdir()
    record = environment / ENVIRONMENT_GENERATION_NAME
    if recorded is None:
        record.unlink()
    else:
        record.write_text(recorded + "\n")

    with caplog.at_level("WARNING", logger="clustrix.executor_connections"):
        _prove(scheduler, tools, envs, environment)

    print(caplog.text)
    aside = [p for p in envs.iterdir() if p.name.startswith("key.untrusted-")]
    assert len(aside) == 1 and (aside[0] / "venv2_execution").is_dir()
    assert sorted(p.name for p in environment.iterdir()) == [
        ENVIRONMENT_GENERATION_NAME
    ]
    assert _generation(environment, ENVIRONMENT_GENERATION_NAME) == made
    assert "was not built with" in caplog.text


def test_a_replaced_tools_moves_envs_aside_first(scheduler, tmp_path):
    gid = _group_with_another_member()
    work, tools, envs, environment = _build_dirs(scheduler, tmp_path)
    envs.mkdir(mode=0o700)
    (envs / "planted").write_text("built with the old tools")
    tools.mkdir()
    os.chown(tools, -1, gid)
    tools.chmod(0o775)

    _prove(scheduler, tools, envs, environment)

    names = sorted(p.name for p in work.iterdir())
    print(names)
    assert len([n for n in names if n.startswith("tools.untrusted-")]) == 1
    old_envs = [n for n in names if n.startswith("envs.untrusted-")]
    assert len(old_envs) == 1
    assert (work / old_envs[0] / "planted").exists()
    assert not (envs / "planted").exists()
