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
from clustrix.executor_schedulers import SchedulerManager
from clustrix.utils import JOB_RESULT_KEY_NAME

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


def test_a_new_job_root_is_created_private(scheduler, tmp_path):
    work = tmp_path / "served" / "new-work"

    key = scheduler._prepare_job_dir(f"{work}/job_1")

    assert _mode(work) == 0o700
    assert _mode(work / "job_1") == 0o700
    assert (work / "job_1" / JOB_RESULT_KEY_NAME).read_text() == key


def test_an_existing_job_root_of_ones_own_is_made_private(scheduler, tmp_path):
    work = tmp_path / "served" / "work"
    work.mkdir()
    work.chmod(0o755)

    scheduler._prepare_job_dir(f"{work}/job_1")

    assert _mode(work) == 0o700


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o1777])
def test_a_job_root_others_can_write_to_is_refused(scheduler, tmp_path, mode):
    work = tmp_path / "served" / "shared"
    work.mkdir()
    work.chmod(mode)

    with pytest.raises(RuntimeError) as refused:
        scheduler._prepare_job_dir(f"{work}/job_1")

    print(refused.value)
    assert "can be written to by other users" in str(refused.value)
    assert not (work / "job_1").exists(), "the job directory was made anyway"
    assert _mode(work) == mode, "the refused root was changed"


def test_a_link_to_a_shared_job_root_is_judged_by_where_it_leads(scheduler, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o777)
    work = tmp_path / "served" / "linked"
    work.symlink_to(elsewhere)

    with pytest.raises(RuntimeError, match="can be written to by other users"):
        scheduler._prepare_job_dir(f"{work}/job_1")

    assert not (elsewhere / "job_1").exists()
