"""What ``@cluster`` does around a call, from the 0.2.0 pre-release review.

- L8: an iteration that raises in a divided local loop, whose loop is then
  run again in order, printed the workers' output and then its own.
- G3: a backend that needs a host, configured without one, ran the call on
  this machine.
- R7: a failed remote call left its SSH connection open for as long as its
  traceback was kept.
- A job of a divided loop that outlasted ``job_wait_timeout`` had every
  other job of the loop cancelled, which a single job never has.

Nothing is mocked. The local loop runs in real worker processes; the SSH
host is the real in-process server of ``tests/ssh_server.py``; the timeout
is the real ``ClusterExecutor`` wait loop over a scheduler whose one
overridden answer is the situation under test, as in
``test_job_wait_timeout.py``.
"""

import gc
import sys

import paramiko
import pytest

from clustrix import cluster, configure
from clustrix import decorator as decorator_module
from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor
from clustrix.executor_schedulers import SchedulerManager
from clustrix.loop_workers import available_cpus
from tests.ssh_server import LocalSSHServer

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the worker pool's tests are POSIX-only"
)


@pytest.fixture(autouse=True)
def nothing_measured_yet():
    decorator_module._SECONDS_PER_ITERATION.clear()
    decorator_module._ABANDONED.clear()


# -- L8 -----------------------------------------------------------------------


def prints_then_fails(values, out):
    for value in values:
        print(f"iteration {value}")
        if value == 6:
            raise ValueError("six")
        out.append(value)
    return out


@pytest.mark.skipif(available_cpus() < 2, reason="needs two CPUs for workers")
def test_a_loop_rerun_after_an_error_prints_each_line_once(capsys):
    with pytest.raises(ValueError, match="six"):
        prints_then_fails(list(range(8)), [])
    expected = capsys.readouterr().out

    out = []
    with pytest.raises(ValueError, match="six"):
        cluster(cores=2)(prints_then_fails)(list(range(8)), out)
    printed = capsys.readouterr().out

    print(printed)
    assert printed == expected == "".join(f"iteration {v}\n" for v in range(7))
    assert out == [0, 1, 2, 3, 4, 5]


def divides_then_fails(values):
    out = []
    for value in values:
        print(f"iteration {value}")
        if value == 6:
            raise ValueError("six")
        out.append(value)
    return out


@pytest.mark.skipif(available_cpus() < 2, reason="needs two CPUs for workers")
def test_an_error_raised_from_the_workers_still_shows_what_they_printed(capsys):
    """Not rerun (nothing of the caller's is collected into): the workers'
    output is the only output there is."""
    with pytest.raises(ValueError, match="six"):
        cluster(cores=2)(divides_then_fails)(list(range(8)))

    printed = capsys.readouterr().out
    assert "iteration 0\n" in printed and "iteration 6\n" in printed
    assert printed.count("iteration 0\n") == 1


# -- G3 -----------------------------------------------------------------------


def where_it_ran():
    import os

    return os.getpid()


@pytest.mark.parametrize("backend", ["slurm", "ssh"])
def test_a_backend_that_needs_a_host_is_refused_without_one(backend):
    configure(cluster_type=backend, cluster_host=None)

    with pytest.raises(ValueError, match="no cluster_host") as refused:
        cluster(where_it_ran)()

    assert f"cluster_type={backend!r}" in str(refused.value)


# -- R7 -----------------------------------------------------------------------

PASSWORD = "s3cret"


def open_transports():
    """Client connections still open. The in-process server keeps its own
    side of each connection (``server_mode``) until it notices the client
    went away, a moment later; counting that side made this test fail on
    some runs and pass on others although the client had closed."""
    gc.collect()
    return [
        obj
        for obj in gc.get_objects()
        if isinstance(obj, paramiko.Transport)
        and not obj.server_mode
        and obj.is_active()
    ]


def reads(path):
    with open(path) as handle:
        return handle.read()


def test_a_remote_call_that_fails_closes_its_connection(tmp_path):
    data = tmp_path / "input.txt"
    data.write_text("x" * 1000)
    before = open_transports()
    with LocalSSHServer(root=str(tmp_path / "remote"), password=PASSWORD) as server:
        configure(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password=PASSWORD,
            ssh_host_key_policy="auto_add",
            remote_work_dir=str(tmp_path / "remote" / "work"),
            auto_stage_max_bytes=10,
        )
        try:
            cluster(parallel=False)(reads)(str(data))
        except Exception as error:  # noqa: BLE001 - held on purpose
            # The traceback is still alive here, and with it the frame that
            # made the executor: its connection must be closed regardless.
            held = error
            still_open = [t for t in open_transports() if t not in before]
        else:
            pytest.fail("the call was expected to be refused for its size")

    print(type(held).__name__, held)
    assert still_open == []


# -- job_wait_timeout in a divided loop --------------------------------------


class QueuedForever(SchedulerManager):
    """A scheduler whose jobs never leave the queue. Submitting records the
    job instead of contacting a host, and cancelling records the request."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cancelled = []

    def submit_slurm_job(self, func_data, job_config, record=None):
        job_id = f"job_{len(self.active_jobs) + 1}"
        self.active_jobs[job_id] = {"remote_dir": f"/scratch/jobs/{job_id}"}
        return job_id

    def check_job_status(self, job_id):
        return "running"

    def cancel_job(self, job_id):
        self.cancelled.append(job_id)


def squares(values):
    out = []
    for value in values:
        out.append(value * value)
    return out


def test_a_job_that_outlasts_the_wait_leaves_the_loop_s_jobs_alone(tmp_path):
    plan = decorator_module._plan_for(squares)
    assert plan.parallelizable and plan.pre_is_cheap and plan.post_is_cheap
    with LocalSSHServer(root=str(tmp_path), password=PASSWORD) as server:
        config = ClusterConfig(
            cluster_type="slurm",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password=PASSWORD,
            ssh_host_key_policy="auto_add",
            job_poll_interval=1,
            job_wait_timeout=2,
        )
        with ClusterExecutor(config) as executor:
            executor.scheduler_manager = QueuedForever(
                config, executor.connection_manager
            )
            with pytest.raises(TimeoutError, match="job_wait_timeout"):
                decorator_module._run_split_remotely(
                    plan, executor, squares, (list(range(6)),), {}, {"cores": 1}, 3
                )

    assert sorted(executor.active_jobs) == ["job_1", "job_2", "job_3"]
    assert executor.scheduler_manager.cancelled == []
