"""A re-raised remote exception says which job, directory and log it came from.

Reported by simulated users: a ``ValueError`` raised on the cluster came back
as itself (good) with a traceback naming only the caller's line, and nothing
said which job it was or where its files were. A module imported by name at
run time and missing on the cluster gave a bare ``ModuleNotFoundError``.

Real jobs on the test host, ``ssh`` and ``slurm``. Run as
``tests/real_world/test_local_sshd_slurm.py`` describes.
"""

import shlex

import pytest

from clustrix import cluster, configure
from clustrix.loop_workers import REMOTE_TRACEBACK_NOTE
from tests.real_world.test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    RESOURCES,
    USER,
    _remote,
    host_facts,
    pytestmark,
)

WORK_DIR = "~/clustrix-realworld-exception-notes"


def _configure(backend):
    configure(
        cluster_type=backend,
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir=WORK_DIR,
        replicate_local_environment=False,
        job_poll_interval=1,
        job_wait_timeout=300,
    )


@pytest.mark.parametrize("backend", ["slurm", "ssh"])
def test_the_exception_names_its_job_directory_and_log(host_facts, backend):
    if backend == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch.")
    _configure(backend)

    @cluster(**RESOURCES)
    def fails():
        raise ValueError("bad input 17")

    with pytest.raises(ValueError, match="bad input 17") as raised:
        fails()

    notes = getattr(raised.value, "__notes__", [])
    print("\n".join(notes))
    # The job's traceback (a note since review C5, which these assertions
    # predated: they counted 2), where it ran, then what it printed
    # (executor_core, #183).
    assert len(notes) == 3, notes
    assert notes[0].startswith(REMOTE_TRACEBACK_NOTE), notes
    assert "bad input 17" in notes[0], notes
    assert notes[2].startswith("The last lines job "), notes
    assert "bad input 17" in notes[2], notes
    note = notes[1]
    assert note.startswith("Raised in clustrix job ") and f" on {HOST}" in note
    job_dir = note.split("its directory is ")[1].split(" and its log is ")[0]
    log = note.split(" and its log is ")[1].split(" (and ")[0]
    if backend == "slurm":
        job_id = note.split("Raised in clustrix job ")[1].split(" on ")[0]
        assert log == f"{job_dir}/slurm-{job_id}.out"
    else:
        assert log == f"{job_dir}/job.err"
    # What the note names is really there.
    listing = _remote(f"ls -A {shlex.quote(job_dir)}")
    print(listing.stdout)
    assert listing.returncode == 0, listing.stderr
    assert log.rsplit("/", 1)[1] in listing.stdout.split()
    _remote(f"rm -rf {shlex.quote(job_dir)}")


def test_a_module_imported_by_name_names_cluster_packages(host_facts):
    _configure("ssh")

    @cluster(**RESOURCES)
    def imports_a_plugin():
        import importlib

        return importlib.import_module("clustrix_absent_plugin_pkg.sub")

    with pytest.raises(ModuleNotFoundError) as raised:
        imports_a_plugin()

    notes = getattr(raised.value, "__notes__", [])
    print("\n".join(notes))
    # The job's traceback (a note since review C5, which these assertions
    # predated: they counted 3), where it ran, what to do about the module,
    # then what it printed.
    assert len(notes) == 4, notes
    assert notes[0].startswith(REMOTE_TRACEBACK_NOTE), notes
    assert notes[1].startswith("Raised in clustrix job "), notes
    assert notes[3].startswith("The last lines job "), notes
    assert "'clustrix_absent_plugin_pkg'" in notes[2]
    assert (
        "clustrix.configure(cluster_packages=['clustrix_absent_plugin_pkg'])"
        in notes[2]
    )
    job_dir = notes[1].split("its directory is ")[1].split(" and its log is ")[0]
    _remote(f"rm -rf {shlex.quote(job_dir)}")
