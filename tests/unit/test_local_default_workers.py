"""How many worker processes a divided local loop gets, and who decided.

Nobody: every CPU this process may use (``loop_workers.available_cpus``,
which reads ``SLURM_CPUS_PER_TASK`` first). ``@cluster(cores=N)``, or a
``default_cores`` set with ``configure()``, in a constructor or in a file --
4 included -- is the user's, and caps it. A job sent elsewhere keeps asking
for the ``default_cores`` it always asked for.

Real worker processes: each iteration reports the process it ran in, and the
number of distinct processes is the number of workers the loop was divided
among.
"""

import os
import time

import pytest
import yaml

from clustrix import cluster, configure
from clustrix.config import (
    ClusterConfig,
    default_cores_were_given,
    get_config,
    load_config,
)
from clustrix.loop_workers import available_cpus


def processes_used(n):
    out = []
    for i in range(n):
        time.sleep(0.02)
        out.append(os.getpid())
    return out


def distinct_workers(decorated) -> int:
    """Distinct processes a divided run used, the caller's own excluded."""
    seen = decorated(8 * available_cpus())
    assert os.getpid() not in seen, "the loop was not divided"
    return len(set(seen))


@pytest.fixture(autouse=True)
def on_this_machine():
    configure(cluster_type="local", cluster_host=None)


needs_cpus = pytest.mark.skipif(
    available_cpus() < 3, reason="Telling 2 workers from all needs 3 or more CPUs."
)


def test_the_default_nobody_set_is_not_a_choice():
    assert not default_cores_were_given(ClusterConfig())
    assert not default_cores_were_given(get_config())
    for given in (ClusterConfig(default_cores=4), ClusterConfig(default_cores=2)):
        assert default_cores_were_given(given)
    configure(default_cores=4)
    assert default_cores_were_given(get_config())


@needs_cpus
def test_a_loop_nobody_gave_a_count_uses_every_cpu():
    print("available_cpus:", available_cpus())
    assert distinct_workers(cluster(parallel=True)(processes_used)) == available_cpus()


@needs_cpus
def test_an_explicit_count_caps_it():
    assert distinct_workers(cluster(parallel=True, cores=2)(processes_used)) == 2


@needs_cpus
@pytest.mark.parametrize("given", [2, 4])
def test_a_default_cores_set_with_configure_caps_it(given):
    if available_cpus() <= given:
        pytest.skip(f"Needs more than {given} CPUs to tell {given} from all.")
    configure(default_cores=given)
    assert distinct_workers(cluster(parallel=True)(processes_used)) == given


@needs_cpus
def test_a_saved_default_cores_caps_it(tmp_path):
    """A file written by hand or by an earlier clustrix says 4: that is 4."""
    if available_cpus() <= 4:
        pytest.skip("Needs more than 4 CPUs to tell 4 from all.")
    path = tmp_path / "clustrix.yml"
    path.write_text(yaml.safe_dump({"cluster_type": "local", "default_cores": 4}))

    load_config(str(path))

    assert default_cores_were_given(get_config())
    assert distinct_workers(cluster(parallel=True)(processes_used)) == 4


#: What clustrix 0.1.1's ``save_config`` wrote for a configuration nobody
#: changed: ``yaml.dump(asdict(_config))``, every field at its default. It
#: was produced by running 0.1.1's own ``config.py`` (``git show
#: v0.1.1:clustrix/config.py``), not typed from memory. Only
#: ``cluster_type`` differs, set to ``local`` as a user must to run here.
SAVED_BY_0_1_1 = """\
api_key: null
cleanup_on_success: true
cluster_host: null
cluster_port: 22
cluster_type: local
conda_env_name: null
default_cores: 4
default_memory: 8GB
default_partition: null
default_queue: null
default_time: 01:00:00
environment_variables: {}
job_poll_interval: 30
key_file: null
local_cache_dir: ~/.clustrix/cache
local_parallel_threshold: 1000
max_parallel_jobs: 100
module_loads: []
password: null
pre_execution_commands: []
prefer_local_parallel: false
python_executable: python
remote_work_dir: /tmp/clustrix
username: null
"""


@needs_cpus
def test_a_file_saved_by_0_1_does_not_cap_a_local_loop_at_its_old_default(tmp_path):
    """0.1 wrote ``default_cores: 4`` into every file: a default, not a claim.

    The same rule as ``REMOVED_SAVED_SETTINGS``. What marks the file as
    0.1's is that it carries those removed settings, which 0.1.1's save
    wrote every time and nothing since writes; a file without them saying 4
    is somebody's 4 (``test_a_saved_default_cores_caps_it``).
    """
    if available_cpus() <= 4:
        pytest.skip("Needs more than 4 CPUs to tell 4 from all.")
    path = tmp_path / "clustrix.yml"
    path.write_text(SAVED_BY_0_1_1)

    load_config(str(path))

    assert not default_cores_were_given(get_config())
    assert get_config().default_cores == 4, "ssh/slurm jobs still ask for 4"
    assert distinct_workers(cluster(parallel=True)(processes_used)) == available_cpus()


def test_a_file_saved_by_0_1_does_not_send_jobs_to_its_shared_tmp_directory(
    tmp_path, caplog
):
    """0.1's ``remote_work_dir`` default was ``/tmp/clustrix``, shared by all."""
    path = tmp_path / "clustrix.yml"
    path.write_text(SAVED_BY_0_1_1.replace("cluster_type: local", "cluster_type: ssh"))

    with caplog.at_level("WARNING", logger="clustrix.config"):
        load_config(str(path))

    assert get_config().remote_work_dir == "~/.clustrix/jobs"
    assert any(
        "/tmp/clustrix" in r.getMessage() and "ignored" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_a_0_1_file_with_a_work_directory_somebody_chose_keeps_it(tmp_path):
    path = tmp_path / "clustrix.yml"
    path.write_text(SAVED_BY_0_1_1.replace("/tmp/clustrix", "/scratch/me/clustrix"))

    load_config(str(path))

    assert get_config().remote_work_dir == "/scratch/me/clustrix"


def test_a_file_saved_by_0_1_untouched_runs_here_as_it_did_in_0_1(tmp_path):
    """0.1.1's default ``cluster_type: slurm`` with no host ran on this machine.

    Read as a choice it now raises "nowhere to send the job".
    """
    path = tmp_path / "clustrix.yml"
    path.write_text(
        SAVED_BY_0_1_1.replace("cluster_type: local", "cluster_type: slurm")
    )

    load_config(str(path))

    assert get_config().cluster_type == "local"
    assert cluster()(lambda: 6 * 7)() == 42


def test_a_0_1_file_naming_a_slurm_host_keeps_slurm(tmp_path):
    path = tmp_path / "clustrix.yml"
    path.write_text(
        SAVED_BY_0_1_1.replace("cluster_type: local", "cluster_type: slurm").replace(
            "cluster_host: null", "cluster_host: hpc.example.edu"
        )
    )

    load_config(str(path))

    assert get_config().cluster_type == "slurm"
    assert get_config().cluster_host == "hpc.example.edu"


@needs_cpus
def test_a_file_saved_by_0_1_with_another_count_caps_it(tmp_path):
    """A 0.1 file whose ``default_cores`` is not 4 was edited: that is a choice."""
    path = tmp_path / "clustrix.yml"
    path.write_text(SAVED_BY_0_1_1.replace("default_cores: 4", "default_cores: 2"))

    load_config(str(path))

    assert default_cores_were_given(get_config())
    assert distinct_workers(cluster(parallel=True)(processes_used)) == 2


@needs_cpus
def test_saving_a_default_nobody_set_keeps_it_unset(tmp_path):
    path = tmp_path / "saved.yml"
    ClusterConfig(cluster_type="local").save_to_file(str(path))
    saved = yaml.safe_load(path.read_text())
    print(saved)
    assert "default_cores" not in saved

    load_config(str(path))

    assert not default_cores_were_given(get_config())
    assert distinct_workers(cluster(parallel=True)(processes_used)) == available_cpus()


def test_saving_a_default_somebody_set_keeps_it(tmp_path):
    path = tmp_path / "saved.yml"
    ClusterConfig(cluster_type="local", default_cores=4).save_to_file(str(path))
    assert yaml.safe_load(path.read_text())["default_cores"] == 4


def test_the_scheduler_allocation_is_every_cpu(monkeypatch):
    """Inside a SLURM job granted two CPUs, "every CPU" is two."""
    monkeypatch.setenv("SLURM_CPUS_PER_TASK", "2")
    assert available_cpus() == 2
    assert distinct_workers(cluster(parallel=True)(processes_used)) == 2


def test_a_job_elsewhere_still_asks_for_the_shipped_default():
    """The unset default is four cores for each ssh or slurm job."""
    assert (
        ClusterConfig(cluster_type="slurm", cluster_host="h.example.edu").default_cores
        == 4
    )


def squares_and_where(n):
    out = []
    for i in range(n):
        time.sleep(0.02)
        out.append((i * i, os.getpid()))
    return out


def test_async_is_the_same_divided_run_as_a_direct_call():
    """``async_submit=True`` used to run the function once, on a thread."""
    if available_cpus() < 2:
        pytest.skip("With one CPU the loop is not divided.")
    n = 4 * available_cpus()

    direct = cluster(parallel=True)(squares_and_where)(n)
    handle = cluster(parallel=True, async_submit=True)(squares_and_where)(n)
    later = handle.get_result(timeout=120)

    assert [value for value, _ in later] == [value for value, _ in direct]
    assert [value for value, _ in later] == [i * i for i in range(n)]
    pieces = {pid for _, pid in later}
    print("processes:", len(pieces))
    assert os.getpid() not in pieces
    assert len(pieces) > 1
