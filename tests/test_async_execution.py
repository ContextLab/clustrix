"""``async_submit``: a handle now, the answer later.

Every job here really runs. The local ones run on the executor's own worker
threads and are held open with ``threading.Event`` objects the test controls,
so "still running", "finished" and "queued behind another job" are states the
test puts the job in rather than states it hopes to catch with a sleep. The
remote ones run over a real SSH connection to ``tests/ssh_server.py``.

The remote test this replaces patched ``clustrix.executor.ClusterExecutor``
-- a name the async executor does not look up -- and asserted the returned
object had a ``job_id`` attribute.
"""

import os
import sys
import threading
import time

import pytest

from clustrix import cluster, configure
from clustrix.async_executor_simple import AsyncJobResult, SimpleAsyncClusterExecutor
from clustrix.config import ClusterConfig
from clustrix.loop_workers import REMOTE_TRACEBACK_NOTE
from tests.ssh_server import LocalSSHServer

#: Long enough that a wait on it only ends this way when something is broken.
STUCK = 30


class TestAsyncExecution:
    """``@cluster(async_submit=True)`` on the local backend."""

    def test_the_call_returns_while_the_job_is_still_running(self):
        configure(cluster_type="local")
        started, release = threading.Event(), threading.Event()

        @cluster(async_submit=True)
        def held_open(x):
            started.set()
            assert release.wait(STUCK)
            return x * 2

        result = held_open(5)
        try:
            assert isinstance(result, AsyncJobResult)
            assert started.wait(STUCK), "the job never started"
            # The job is provably inside its body, and the caller has its
            # handle back: that is what asynchronous means.
            assert result.get_status() == "running"
            assert result.is_complete() is False
        finally:
            release.set()

        assert result.get_result(timeout=STUCK) == 10
        assert result.get_status() == "completed"
        assert result.is_complete() is True

    def test_the_job_runs_on_another_thread_of_this_process(self):
        configure(cluster_type="local")

        @cluster(async_submit=True)
        def who():
            import os
            import threading

            return os.getpid(), threading.get_ident()

        pid, thread = who().get_result(timeout=STUCK)

        assert pid == os.getpid()
        assert thread != threading.get_ident()

    def test_job_id_runtime_and_wait(self):
        configure(cluster_type="local")

        @cluster(async_submit=True)
        def quick_task(x):
            return x + 1

        first, second = quick_task(42), quick_task(1)

        assert first.job_id.startswith("async_")
        assert first.job_id != second.job_id
        earlier = first.get_runtime()
        time.sleep(0.05)
        assert first.get_runtime() >= earlier + 0.05
        # wait() is get_result() under another name.
        assert first.wait(timeout=STUCK) == 43
        assert second.wait(timeout=STUCK) == 2

    def test_a_timeout_does_not_lose_the_job(self):
        configure(cluster_type="local")
        release = threading.Event()

        @cluster(async_submit=True)
        def held_open():
            assert release.wait(STUCK)
            return "done"

        result = held_open()
        try:
            with pytest.raises(TimeoutError, match=result.job_id):
                result.get_result(timeout=0.05)
            assert result.get_status() == "running"
        finally:
            release.set()

        assert result.get_result(timeout=STUCK) == "done"

    def test_a_job_that_raised_reports_failed_and_carries_the_original(self):
        """``get_result`` raises what the job raised, of its own type.

        It used to wrap it in RuntimeError (the original as ``__cause__``),
        which an ``except ValueError`` around the call never caught, unlike
        the same call made without ``async_submit``. A note names the job.
        """
        configure(cluster_type="local")

        @cluster(async_submit=True)
        def failing_task():
            raise ValueError("Test error")

        result = failing_task()

        with pytest.raises(ValueError, match="Test error") as raised:
            result.get_result(timeout=STUCK)

        if sys.version_info >= (3, 11):
            assert f"(raised by async job {result.job_id})" in raised.value.__notes__
        # Asked twice, the note is not added twice.
        with pytest.raises(ValueError):
            result.get_result(timeout=STUCK)
        if sys.version_info >= (3, 11):
            assert len(raised.value.__notes__) == 1
        assert result.get_status() == "failed"

    def test_sync_and_async_give_the_same_answer(self):
        configure(cluster_type="local")

        def multiply_add(x, y):
            return x * y + 10

        sync_result = cluster(async_submit=False)(multiply_add)(3, 4)
        async_result = cluster(async_submit=True)(multiply_add)(3, 4)

        assert sync_result == 22
        assert async_result.get_result(timeout=STUCK) == 22

    def test_the_global_setting_applies_when_the_decorator_says_nothing(self):
        configure(cluster_type="local", async_submit=True)

        @cluster()
        def triple(x):
            return x * 3

        @cluster(async_submit=False)
        def triple_now(x):
            return x * 3

        handle = triple(7)

        assert isinstance(handle, AsyncJobResult)
        assert handle.get_result(timeout=STUCK) == 21
        # The decorator's own word beats the global one.
        assert triple_now(7) == 21

    def test_three_jobs_are_in_flight_at_the_same_time(self):
        """A barrier only releases when all three are inside the function."""
        configure(cluster_type="local")
        together = threading.Barrier(3)

        @cluster(async_submit=True)
        def meet(task_id):
            together.wait(timeout=STUCK)
            return f"task_{task_id}_done"

        handles = [meet(i) for i in range(3)]

        assert [h.get_result(timeout=STUCK) for h in handles] == [
            "task_0_done",
            "task_1_done",
            "task_2_done",
        ]
        assert all(h.get_status() == "completed" for h in handles)


class TestCancellation:
    """What ``cancel()`` can and cannot do, shown rather than assumed.

    The old test called ``cancel()`` on a five-second job and asserted the
    return value was a ``bool`` -- true of both outcomes.
    """

    def test_a_job_already_running_cannot_be_cancelled_and_still_finishes(self):
        started, release = threading.Event(), threading.Event()

        def held_open():
            started.set()
            assert release.wait(STUCK)
            return "ran to the end"

        with SimpleAsyncClusterExecutor(ClusterConfig(cluster_type="local")) as pool:
            handle = pool.submit_job_async(held_open, (), {}, {})
            try:
                assert started.wait(STUCK)
                assert handle.cancel() is False
                assert handle.get_status() == "running"
            finally:
                release.set()
            assert handle.get_result(timeout=STUCK) == "ran to the end"
            # Cancelling something finished is also a no.
            assert handle.cancel() is False

    def test_a_job_still_queued_is_cancelled_and_says_so(self):
        """One worker, held busy, so the second job is provably queued."""
        started, release = threading.Event(), threading.Event()
        ran = []

        def held_open():
            started.set()
            assert release.wait(STUCK)
            return "first"

        def never_runs():
            ran.append("second")
            return "second"

        config = ClusterConfig(cluster_type="local")
        with SimpleAsyncClusterExecutor(config, max_workers=1) as pool:
            first = pool.submit_job_async(held_open, (), {}, {})
            assert started.wait(STUCK)
            second = pool.submit_job_async(never_runs, (), {}, {})
            try:
                assert second.cancel() is True
                assert second.is_complete() is True
                assert second.get_status() == "cancelled"
                with pytest.raises(RuntimeError, match="was cancelled"):
                    second.get_result(timeout=STUCK)
                assert pool.get_status_summary() == {
                    "running": 1,
                    "completed": 0,
                    "failed": 0,
                    "cancelled": 1,
                }
            finally:
                release.set()
            assert first.get_result(timeout=STUCK) == "first"

        assert ran == [], "a cancelled job ran anyway"


class TestTheExecutorItself:
    """``SimpleAsyncClusterExecutor``'s own bookkeeping, on real jobs."""

    def test_wait_for_all_returns_each_result_or_the_error_that_ended_it(self):
        def double(x):
            return x * 2

        def explode():
            raise KeyError("missing")

        config = ClusterConfig(cluster_type="local", cleanup_on_success=False)
        with SimpleAsyncClusterExecutor(config) as pool:
            good = pool.submit_job_async(double, (21,), {}, {})
            bad = pool.submit_job_async(explode, (), {}, {})

            results = pool.wait_for_all(timeout=STUCK)

            assert results[good.job_id] == 42
            # What the job raised, of its own type (get_result re-raises it).
            assert isinstance(results[bad.job_id], KeyError)
            assert "missing" in str(results[bad.job_id])
            assert pool.get_status_summary() == {
                "running": 0,
                "completed": 1,
                "failed": 1,
                "cancelled": 0,
            }
            assert set(pool.get_active_jobs()) == {good.job_id, bad.job_id}

    def test_finished_jobs_are_forgotten_when_cleanup_is_on(self):
        config = ClusterConfig(cluster_type="local", cleanup_on_success=True)
        with SimpleAsyncClusterExecutor(config) as pool:
            handle = pool.submit_job_async(lambda: "done", (), {}, {})
            assert handle.get_result(timeout=STUCK) == "done"

            assert pool.get_active_jobs() == {}

    def test_cancel_all_cancels_what_is_queued_and_counts_it(self):
        started, release = threading.Event(), threading.Event()

        def held_open():
            started.set()
            assert release.wait(STUCK)

        config = ClusterConfig(cluster_type="local")
        with SimpleAsyncClusterExecutor(config, max_workers=1) as pool:
            pool.submit_job_async(held_open, (), {}, {})
            assert started.wait(STUCK)
            queued = [pool.submit_job_async(held_open, (), {}, {}) for _ in range(3)]
            try:
                assert pool.cancel_all() == 3
                assert [h.get_status() for h in queued] == ["cancelled"] * 3
            finally:
                release.set()

    def test_leaving_the_with_block_stops_the_worker_threads(self):
        # Compared as sets of threads, not counts: an executor an earlier test
        # left behind is garbage-collected at some point, and its idle
        # threads then exit -- during this test, sometimes, which lowered
        # the count and failed it with nothing wrong here.
        before = set(threading.enumerate())
        with SimpleAsyncClusterExecutor(ClusterConfig(cluster_type="local")) as pool:
            handles = [pool.submit_job_async(lambda: 1, (), {}, {}) for _ in range(4)]
            assert [h.get_result(timeout=STUCK) for h in handles] == [1, 1, 1, 1]
            started_here = set(threading.enumerate()) - before
            assert started_here, "the jobs ran without worker threads"

        assert not [t for t in started_here if t.is_alive()]
        assert set(threading.enumerate()) - before == set()
        with pytest.raises(RuntimeError):
            pool.submit_job_async(lambda: 1, (), {}, {})


class TestAsyncOverSSH:
    """The same handle, with the job on the far side of a real connection."""

    @pytest.fixture
    def ssh_cluster(self, tmp_path, cluster_tools):
        remote = tmp_path / "remote"
        remote.mkdir()
        with LocalSSHServer(root=str(remote), password="s3cret") as server:
            configure(
                cluster_type="ssh",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password="s3cret",
                ssh_host_key_policy="auto_add",
                remote_work_dir=cluster_tools(remote / "jobs"),
                replicate_local_environment=False,
            )
            yield server

    def test_a_remote_job_resolves_to_what_the_remote_process_returned(
        self, ssh_cluster
    ):
        @cluster(cores=1, async_submit=True)
        def remote_task(data):
            import os
            import time

            time.sleep(2)
            return f"processed_{data}", os.getpid()

        submitted = time.monotonic()
        handle = remote_task("test_data")
        returned_after = time.monotonic() - submitted

        assert isinstance(handle, AsyncJobResult)
        assert returned_after < 2, "the call waited for the remote job"
        assert handle.get_status() == "running"

        value, remote_pid = handle.get_result(timeout=120)

        assert value == "processed_test_data"
        assert remote_pid != os.getpid()
        assert handle.get_status() == "completed"
        assert ("tester", "password") in ssh_cluster.authentications

    def test_a_remote_failure_reaches_the_handle(self, ssh_cluster):
        @cluster(cores=1, async_submit=True)
        def remote_failure():
            raise ValueError("raised on the far side")

        handle = remote_failure()

        # Of its own type, with the remote traceback as a note and its chain
        # the function's own (none here) -- as the call raises it without
        # async_submit.
        with pytest.raises(ValueError, match="raised on the far side") as raised:
            handle.get_result(timeout=120)

        notes = [
            note
            for note in getattr(raised.value, "__notes__", [])
            if note.startswith(REMOTE_TRACEBACK_NOTE)
        ]
        assert len(notes) == 1, raised.value.__notes__
        assert "ValueError: raised on the far side" in notes[0]
        assert raised.value.__cause__ is None
        assert handle.get_status() == "failed"


class TestTheSharedExecutorFollowsTheConfiguration:
    """One async executor serves the whole process; the configuration does not.

    ``load_config`` replaces the live configuration object. The shared
    executor was built with whichever object was live at the first async
    call, and kept it: a job submitted after loading a file for an ``ssh``
    host was decided against the old, local configuration and ran in this
    process instead -- a right-looking answer computed in the wrong place.
    """

    def test_a_job_submitted_after_load_config_runs_where_the_file_says(
        self, tmp_path, cluster_tools, monkeypatch
    ):
        import yaml

        from clustrix.config import get_config, load_config

        configure(cluster_type="local")

        @cluster(async_submit=True)
        def where_am_i():
            import os

            return os.getpid()

        # The first async call builds the shared executor, under "local".
        assert where_am_i().get_result(timeout=STUCK) == os.getpid()

        remote = tmp_path / "remote"
        remote.mkdir()
        with LocalSSHServer(root=str(remote), password="s3cret") as server:
            monkeypatch.setenv("CLUSTRIX_ASYNC_TEST_PASSWORD", "s3cret")
            config_file = tmp_path / "ssh.yml"
            config_file.write_text(
                yaml.safe_dump(
                    {
                        "cluster_type": "ssh",
                        "cluster_host": server.host,
                        "cluster_port": server.port,
                        "username": "tester",
                        "use_env_password": True,
                        "password_env_var": "CLUSTRIX_ASYNC_TEST_PASSWORD",
                        "ssh_host_key_policy": "auto_add",
                        "remote_work_dir": cluster_tools(remote / "jobs"),
                        "replicate_local_environment": False,
                    }
                )
            )
            load_config(str(config_file))
            assert get_config().cluster_type == "ssh"

            handle = where_am_i()
            job_pid = handle.get_result(timeout=120)

            assert (
                "tester",
                "password",
            ) in server.authentications, (
                "the job never connected to the host the loaded file names"
            )
        assert job_pid != os.getpid(), "the job ran in this process"

    def test_a_queued_job_keeps_the_configuration_it_was_submitted_under(self):
        """Following the configuration must not move a job already submitted.

        The second job is decided under "local" and is still queued when the
        executor is handed an ``ssh`` configuration for a port nothing
        listens on. It must still run here, as it was submitted.
        """
        started, release = threading.Event(), threading.Event()

        def held_open():
            started.set()
            assert release.wait(STUCK)
            return "first"

        def where_am_i():
            return os.getpid()

        with SimpleAsyncClusterExecutor(
            ClusterConfig(cluster_type="local"), max_workers=1
        ) as pool:
            first = pool.submit_job_async(held_open, (), {}, {})
            assert started.wait(STUCK)
            queued = pool.submit_job_async(where_am_i, (), {}, {})
            assert queued.get_status() == "running"

            pool.config = ClusterConfig(
                cluster_type="ssh", cluster_host="127.0.0.1", cluster_port=1
            )
            release.set()

            assert first.get_result(timeout=STUCK) == "first"
            assert queued.get_result(timeout=STUCK) == os.getpid()


class TestWhatASubmissionKeeps:
    """C5, C9, L10: the configuration a queued job runs under, where a
    HuggingFace job runs, and what the executor holds on to afterwards."""

    def test_a_queued_job_is_not_moved_by_a_change_made_in_place(self):
        """C5. ``configure()`` changes the live configuration object in
        place, and a queued job held that very object, so it ran under
        whatever was configured when a worker reached it."""
        started, release = threading.Event(), threading.Event()

        def held_open():
            started.set()
            assert release.wait(STUCK)
            return "first"

        def where_am_i():
            return os.getpid()

        config = ClusterConfig(cluster_type="local")
        with SimpleAsyncClusterExecutor(config, max_workers=1) as pool:
            first = pool.submit_job_async(held_open, (), {}, {})
            assert started.wait(STUCK)
            queued = pool.submit_job_async(where_am_i, (), {}, {})

            # What configure(cluster_type="ssh", ...) does to the live object.
            config.cluster_type = "ssh"
            config.cluster_host = "127.0.0.1"
            config.cluster_port = 1
            release.set()

            assert first.get_result(timeout=STUCK) == "first"
            assert queued.get_result(timeout=STUCK) == os.getpid()

    def test_a_huggingface_job_is_not_run_here(self, monkeypatch, tmp_path):
        """C9. A HuggingFace configuration has no ``cluster_host``, and "no
        host" was read as "run it here", so the function ran on this machine
        and its answer came back as if from HuggingFace. With no token
        anywhere the job is refused before anything is sent."""
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("HF_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        # A file, not an Event: the function is serialized for the remote
        # route, and a lock cannot be.
        ran_here = tmp_path / "ran-here"

        def must_not_run_here():
            ran_here.touch()
            return "ran on this machine"

        with SimpleAsyncClusterExecutor(
            ClusterConfig(cluster_type="huggingface")
        ) as pool:
            handle = pool.submit_job_async(must_not_run_here, (), {}, {})
            with pytest.raises(RuntimeError) as raised:
                handle.get_result(timeout=STUCK)

        print(raised.value)
        assert not ran_here.exists()
        assert "HF_TOKEN" in str(raised.value)

    def test_finished_jobs_are_not_held_by_the_executor(self):
        """L10. The process-wide executor kept every handle -- and with it
        every result -- for the life of the process, unless someone happened
        to call get_active_jobs()."""
        import gc
        import weakref

        class Big:
            pass

        made = []

        def produce():
            value = Big()
            made.append(weakref.ref(value))
            return value

        config = ClusterConfig(cluster_type="local", cleanup_on_success=True)
        with SimpleAsyncClusterExecutor(config) as pool:
            handles = [pool.submit_job_async(produce, (), {}, {}) for _ in range(3)]
            for handle in handles:
                assert isinstance(handle.get_result(timeout=STUCK), Big)
            del handle, handles
            gc.collect()

            assert pool._active_jobs == {}
            assert [ref() for ref in made] == [None, None, None]
