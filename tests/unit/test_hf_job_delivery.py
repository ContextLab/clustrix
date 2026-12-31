"""What becomes of a HuggingFace job's result between the job and the caller.

``LocalJobs`` is ``HfApi`` with the Hub's side of a job done on this machine:
a job is the program clustrix ships, run by this interpreter with the folder
its bucket volume names, and a bucket is a directory. The same calls are made
on HuggingFace itself by ``tests/real_world/test_hf_jobs_submission_real.py``
and ``test_hf_job_records_real.py``.
"""

import os
import shutil
import subprocess
import sys

import pytest
from huggingface_hub import BucketFile, HfApi, JobInfo

import clustrix
from clustrix.config import ClusterConfig
from clustrix.executor import ClusterExecutor
from clustrix.hf_jobs import JOB_MOUNT, UnreadableResultError
from clustrix.job_records import JobRecord
from clustrix.utils import ResultTooLargeError, serialize_function
from tests.markers import requires_job_records

ACCOUNT = "someone"


class LocalJobs(HfApi):
    def __init__(self, root):
        super().__init__(token="example-token")
        self.root, self.jobs, self.problems = root, {}, {}
        self.packages = []

    def _fail_if_told(self, what):
        if self.problems.get(what):
            raise self.problems[what].pop(0)

    def whoami(self, *args, **kwargs):
        return {"name": ACCOUNT, "orgs": []}

    def create_bucket(self, bucket_id, **kwargs):
        (self.root / bucket_id).mkdir(parents=True, exist_ok=True)

    def list_bucket_tree(self, bucket_id, prefix=None, **kwargs):
        top = self.root / bucket_id
        return [
            BucketFile(
                type="file",
                path=path.relative_to(top).as_posix(),
                size=path.stat().st_size,
                xetHash="",
                mtime=None,
            )
            for path in sorted(top.rglob("*"))
            if path.is_file() and path.relative_to(top).as_posix().startswith(prefix)
        ]

    def batch_bucket_files(self, bucket_id, add=(), delete=(), **kwargs):
        for source, name in add:
            target = self.root / bucket_id / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target)
        for name in delete:
            (self.root / bucket_id / name).unlink()

    def download_bucket_files(self, bucket_id, files, **kwargs):
        self._fail_if_told("download")
        for name, target in files:
            shutil.copy(self.root / bucket_id / name, target)

    def run_job(self, *, command, secrets, volumes=None, **kwargs):
        self._fail_if_told("run_job")
        program = command[-1]
        self.packages.append(secrets["CLUSTRIX_PACKAGES"].splitlines())
        if volumes:
            (volume,) = volumes
            folder = self.root / volume.source / volume.path
            folder.mkdir(parents=True, exist_ok=True)
            assert program.count(JOB_MOUNT) == 1
            program = program.replace(JOB_MOUNT, folder.as_posix())
            if self.problems.get("folder"):
                folder.rmdir()
        done = subprocess.run(
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            env={**os.environ, **secrets},
        )
        job_id = f"{len(self.jobs):024x}"
        self.jobs[job_id] = done
        return self.inspect_job(job_id=job_id)

    def inspect_job(self, *, job_id, **kwargs):
        stage = "ERROR" if self.jobs[job_id].returncode else "COMPLETED"
        return JobInfo(
            id=job_id,
            createdAt="2026-12-31T00:00:00.000Z",
            owner={"id": "1", "name": ACCOUNT, "type": "user"},
            status={"stage": stage, "message": None},
            endpoint=self.endpoint,
        )

    def wait_for_job(self, job_id, **kwargs):
        return self.inspect_job(job_id=job_id)

    def fetch_job_logs(self, *, job_id, **kwargs):
        return iter(self.jobs[job_id].stdout.splitlines())

    def files(self):
        return sorted(p.name for p in self.root.rglob("*") if p.is_file())


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr("clustrix.hf_jobs.LOG_FETCH_DELAY_SECONDS", 0)
    api = LocalJobs(tmp_path / "hub")
    monkeypatch.setattr("clustrix.hf_jobs.HfApi", lambda *args, **kwargs: api)
    clustrix.configure(
        cluster_type="huggingface",
        cluster_host=None,
        hf_token="example-token",
        hf_namespace=None,
        replicate_local_environment=False,
        cluster_packages=[],
    )
    return api


def returns_and_crashes():
    """The result is saved, and then the interpreter dies as it exits."""
    import atexit
    import os

    atexit.register(os._exit, 139)
    return "expensive"


def shout(word):
    return word.upper()


def _records():
    return [entry["state"] for entry in clustrix.jobs()]


class TestAResultIsNotLost:
    def test_when_the_download_failed_it_stays_in_the_bucket(self, hub):
        hub.problems["download"] = [ConnectionError("network")]
        with pytest.raises(ConnectionError):
            clustrix.cluster(returns_and_crashes)()
        assert hub.files() == ["result"]

    @requires_job_records
    def test_when_the_job_crashed_after_returning_and_the_download_failed(self, hub):
        hub.problems["download"] = [ConnectionError("network")]
        call = clustrix.cluster(returns_and_crashes)
        with pytest.raises(ConnectionError):
            call()
        assert list(hub.jobs.values())[0].returncode != 0, "HuggingFace says failed"
        assert hub.files() == ["result"] and _records() == ["submitted"]
        assert call() == "expensive"
        assert len(hub.jobs) == 1, "taken back, not run again"
        assert hub.files() == [] and _records() == ["delivered"]

    @requires_job_records
    def test_when_such_a_result_was_over_the_limit(self, hub):
        clustrix.configure(max_result_bytes=10)
        with pytest.raises(ResultTooLargeError):
            clustrix.cluster(returns_and_crashes)()
        clustrix.configure(max_result_bytes=10**6)
        (waiting,) = clustrix.jobs()
        assert clustrix.resume(waiting["key"]) == "expensive"

    def test_when_it_is_in_the_log_and_nobody_collected_it(self, hub):
        """The folder could not be written, and the client went away."""
        hub.problems["folder"] = True
        handle_config = clustrix.get_config()
        data = serialize_function(shout, ("abc",), {})
        executor = ClusterExecutor(handle_config)
        job_id = executor.hf_jobs_manager.submit_job(data, {})
        assert hub.files() == []
        assert executor.hf_jobs_manager.has_result(job_id)
        assert executor.hf_jobs_manager.has_result(job_id, returned=True)
        assert executor.hf_jobs_manager.wait_for_result(job_id) == "ABC"

    def test_a_job_with_nothing_to_read_has_no_result(self, hub):
        executor = ClusterExecutor(clustrix.get_config())
        job_id = executor.hf_jobs_manager.submit_job(
            serialize_function(shout, ("abc",), {}), {}
        )
        executor.hf_jobs_manager.discard(job_id)
        assert not executor.hf_jobs_manager.has_result(job_id)

    def test_while_the_rest_of_its_loop_is_still_running(self, hub):
        """A piece is delivered with the loop, not when it is read."""
        executor = ClusterExecutor(clustrix.get_config())
        manager = executor.hf_jobs_manager
        job_id = manager.submit_job(serialize_function(shout, ("abc",), {}), {})
        executor.active_jobs[job_id] = {"manager": "huggingface", "job_id": job_id}
        executor.hold_delivery(job_id)
        assert executor.wait_for_result(job_id) == "ABC"
        assert hub.files() == ["result"]
        executor.deliver([job_id])
        assert hub.files() == []


class TestNothingIsLeftBehind:
    BIG = "x" * 300_000

    def test_when_the_hardware_is_refused(self, hub):
        call = clustrix.cluster(hf_flavor="t4-small")(shout)
        with pytest.raises(ValueError, match="GPU flavor"):
            call(self.BIG)
        assert hub.files() == [] and not hub.jobs

    @pytest.mark.parametrize("stop", [KeyboardInterrupt(), RuntimeError("refused")])
    def test_when_the_submission_does_not_finish(self, hub, stop):
        hub.problems["run_job"] = [stop]
        manager = ClusterExecutor(clustrix.get_config()).hf_jobs_manager
        with pytest.raises(type(stop)):
            manager.submit_job(serialize_function(shout, (self.BIG,), {}), {})
        assert hub.files() == []


class TestAResultThatCanNeverBeRead:
    @requires_job_records
    def test_is_not_asked_for_again(self, hub):
        """Changed in the bucket: it fails once, and the next call runs."""
        call = clustrix.cluster(shout)
        real = hub.download_bucket_files

        def changed(bucket_id, files, **kwargs):
            real(bucket_id, files)
            with open(files[0][1], "ab") as handle:
                handle.write(b"more")

        hub.download_bucket_files = changed
        with pytest.raises(UnreadableResultError, match="integrity"):
            call("abc")
        hub.download_bucket_files = real
        assert _records() == ["failed"]
        assert call("abc") == "ABC"
        assert len(hub.jobs) == 2

    def test_one_from_an_earlier_version_says_so(self):
        import base64
        import hashlib
        import hmac

        import dill

        from clustrix.hf_jobs import RESULT_BEGIN, RESULT_END, HFJobsManager

        key = "k" * 64
        for value in (42, "x" * 500):
            raw = dill.dumps(value)
            lines = [
                RESULT_BEGIN,
                hmac.new(key.encode(), raw, hashlib.sha256).hexdigest(),
                base64.b64encode(raw).decode(),
                RESULT_END,
            ]
            with pytest.raises(UnreadableResultError, match="earlier version"):
                HFJobsManager(ClusterConfig())._decode_between(
                    lines, RESULT_BEGIN, RESULT_END, key
                )


def test_only_what_is_imported_is_installed_unless_told_to_mirror(hub):
    """The whole environment was installed into every job's empty container."""
    unset = clustrix.ClusterConfig().replicate_local_environment
    clustrix.configure(replicate_local_environment=unset)

    @clustrix.cluster()
    def six():
        import numpy

        return int(numpy.arange(4).sum())

    assert six() == 6
    clustrix.configure(replicate_local_environment=True)
    assert six() == 6
    few, all_of_them = [{p.split("==")[0] for p in asked} for asked in hub.packages]
    print(few, len(all_of_them))
    assert few == {"numpy", "dill", "cloudpickle"}
    assert few < all_of_them and "paramiko" in all_of_them


def test_a_module_the_job_did_not_have_says_how_to_add_it(hub, caplog):
    @clustrix.cluster()
    def by_name():
        import importlib

        return importlib.import_module("zq9_not_there").__name__

    with pytest.raises(ModuleNotFoundError) as caught:
        by_name()
    told = "\n".join([*getattr(caught.value, "__notes__", []), caplog.text])
    print(told)
    assert "clustrix.configure(cluster_packages=['zq9_not_there'])" in told


def test_the_widgets_test_job_installs_none_of_the_local_packages(hub):
    """Its function needs none, and one that will not install stopped it."""
    from clustrix.modern_notebook_widget import ModernClustrixWidget

    clustrix.configure(replicate_local_environment=True)
    form = ModernClustrixWidget()
    assert form.widgets["clone_env"].value is True
    before = clustrix.get_config().replicate_local_environment
    name = form.widgets["profile_dropdown"].value
    form.widgets["test_submit_btn"].click()
    print(form.widgets["status_pill"].value, hub.packages)
    assert "job completed" in form.widgets["status_pill"].value
    (packages,) = hub.packages
    assert {p.split("==")[0] for p in packages} == {"dill", "cloudpickle"}
    # Neither what is on screen, nor saved, nor live is changed for it.
    assert form.widgets["clone_env"].value is True
    assert form.profile_manager.load_profile(name).replicate_local_environment is True
    assert clustrix.get_config().replicate_local_environment is before is True
