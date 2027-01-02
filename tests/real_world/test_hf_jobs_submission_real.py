"""What ``HFJobsManager.submit_job`` hands HuggingFace, checked on real jobs.

Moved from ``tests/unit/test_hf_jobs.py``, where both tests replaced
``HfApi.run_job`` (and, for the oversized case, the staging upload) with a
function that recorded its arguments. That checked a dict clustrix built,
not a job HuggingFace accepted. The environment and the secrets a job is
given are built inside ``submit_job`` and handed straight to ``run_job``, so
the only real place to observe them is the job itself: these submit a real
``cpu-basic`` job, read it back with ``HfApi.inspect_job``, and wait for its
result.

The container side -- the bootstrap reading ``CLUSTRIX_PAYLOAD`` and
reporting a signed result -- is run for real, without the network, by
``tests/unit/test_hf_jobs.py``; the job's bucket folder needs the Hub.

Requires ``HF_TOKEN`` (a token that may run jobs in the namespace) and
optionally ``CLUSTRIX_HF_NAMESPACE``. Each test costs one short
``cpu-basic`` job.
"""

import base64
import os
import re
import tempfile

import pytest

import clustrix
from clustrix.config import ClusterConfig
from clustrix.hf_jobs import MAX_PAYLOAD_BYTES, HFJobsManager, _job_payload
from clustrix.utils import ResultTooLargeError, serialize_function

TOKEN = os.environ.get("HF_TOKEN")
NAMESPACE = os.environ.get("CLUSTRIX_HF_NAMESPACE")

pytestmark = [
    pytest.mark.skipif(
        not TOKEN,
        reason=(
            "No HuggingFace token: set HF_TOKEN (and CLUSTRIX_HF_NAMESPACE "
            "for an organisation) to submit real HF Jobs."
        ),
    ),
    pytest.mark.timeout(1800),
]


def _manager() -> HFJobsManager:
    return HFJobsManager(
        ClusterConfig(
            cluster_type="huggingface",
            hf_token=TOKEN,
            hf_namespace=NAMESPACE,
            hf_flavor="cpu-basic",
            hf_job_timeout="20m",
        )
    )


def _length(data):
    return len(data)


def _inspect(mgr: HFJobsManager, job_id: str):
    return mgr.api.inspect_job(job_id=job_id, namespace=mgr._namespace())


def _bucket_files(mgr, job_id):
    return mgr._folder_files(mgr._jobs[job_id]["folder"])


def test_a_job_shows_no_code_and_is_given_no_token():
    """Other members of an organization can read a job's environment."""
    mgr = _manager()
    job_id = mgr.submit_job(serialize_function(_length, (b"small",), {}), {})
    try:
        info = _inspect(mgr, job_id)
        environment = info.environment or {}
        secret_names = set(info.secrets or {})
        print(f"env keys {sorted(environment)}, secret names {sorted(secret_names)}")
        assert not [name for name in environment if name.startswith("CLUSTRIX")]
        assert secret_names == {
            "CLUSTRIX_HMAC_KEY",
            "CLUSTRIX_PACKAGES",
            "CLUSTRIX_PAYLOAD",
        }
        assert mgr.wait_for_result(job_id) == 5
    finally:
        mgr.cancel_job(job_id)


def test_the_largest_payload_that_travels_as_a_secret():
    mgr = _manager()
    empty = len(base64.b64encode(_job_payload(serialize_function(_length, (b"",), {}))))
    big = os.urandom((MAX_PAYLOAD_BYTES - 200 - empty) * 3 // 4)
    job_id = mgr.submit_job(serialize_function(_length, (big,), {}), {})
    try:
        assert "CLUSTRIX_PAYLOAD" in set(_inspect(mgr, job_id).secrets or {})
        assert mgr.wait_for_result(job_id) == len(big)
    finally:
        mgr.cancel_job(job_id)


def _same_and_more(data, size):
    print("printed by the function " * 10)
    return data + b"-" * size


def test_large_arguments_and_a_large_result():
    """Both through the job's folder, encrypted, and gone afterwards. A result
    this size was lost when it came back through the log."""
    mgr = _manager()
    big = b"plain-text-" * 200_000
    data = serialize_function(_same_and_more, (big, 60_000_000), {})
    job_id = mgr.submit_job(data, {})
    folder = mgr._jobs[job_id]["folder"]
    try:
        info = _inspect(mgr, job_id)
        assert "CLUSTRIX_PAYLOAD" not in set(info.secrets or {})
        assert mgr.wait_for_result(job_id) == big + b"-" * 60_000_000
        files = _bucket_files(mgr, job_id)
        print(files)
        assert set(files) == {"payload", "result"}
        with tempfile.TemporaryDirectory() as scratch:
            stored = os.path.join(scratch, "payload")
            mgr.api.download_bucket_files(
                folder["bucket_id"], files=[(f"{folder['folder']}/payload", stored)]
            )
            with open(stored, "rb") as handle:
                assert b"plain-text-" not in handle.read()
        mgr.discard(job_id)
        assert _bucket_files(mgr, job_id) == {}
    finally:
        mgr.cancel_job(job_id)


def test_without_a_folder_the_result_comes_through_the_log(monkeypatch):
    """What a token that may not make a bucket gets, encrypted all the same."""
    mgr = _manager()
    monkeypatch.setattr(mgr, "_new_folder", lambda: None)
    job_id = mgr.submit_job(serialize_function(_length, (b"small",), {}), {})
    try:
        assert mgr.wait_for_result(job_id) == 5
    finally:
        mgr.cancel_job(job_id)


def _pool_job(values):
    import multiprocessing

    def _unused():
        return None

    with multiprocessing.Pool(2) as pool:
        return pool.map(_triple, values)


def _triple(x):
    return x * 3


def _raises(message):
    raise LookupError(message)


def test_the_whole_way_through_the_decorator(tmp_path, monkeypatch):
    """A pool on the job's own code, a result over the limit collected later,
    and an exception that the next identical call does not repeat."""
    import clustrix

    clustrix.configure(
        cluster_type="huggingface",
        hf_token=TOKEN,
        hf_namespace=NAMESPACE,
        hf_flavor="cpu-basic",
        replicate_local_environment=False,
    )
    assert clustrix.cluster(_pool_job)([1, 2, 3]) == [3, 6, 9]

    clustrix.configure(max_result_bytes=1000)
    with pytest.raises(ResultTooLargeError) as refused:
        clustrix.cluster(_same_and_more)(b"", 5000)
    print(refused.value)
    clustrix.configure(max_result_bytes=1_000_000)
    (waiting,) = [e for e in clustrix.jobs() if e["state"] == "submitted"]
    assert clustrix.resume(waiting["key"]) == b"-" * 5000

    first = {e["job_id"] for e in clustrix.jobs()}
    for _ in range(2):
        with pytest.raises(LookupError, match="mine"):
            clustrix.cluster(_raises)("mine")
    failed = [e for e in clustrix.jobs() if e["job_id"] not in first]
    print(failed)
    assert [e["state"] for e in failed] == ["failed"]


def test_a_call_says_how_its_job_is_going(capsys):
    """The id and the link are HuggingFace's own, and so are the stages."""
    clustrix.configure(
        cluster_type="huggingface",
        cluster_host=None,
        hf_token=TOKEN,
        hf_namespace=NAMESPACE,
        hf_flavor="cpu-basic",
        hf_job_timeout="20m",
    )
    assert clustrix.cluster(_length)(b"small") == 5
    lines = [x for x in capsys.readouterr().err.splitlines() if "clustrix: " in x]
    assert lines[0] == "clustrix: sending _length() to HuggingFace Jobs..."
    assert re.fullmatch(
        r"clustrix: _length\(\) submitted as job ([0-9a-f]{24}): "
        r"https://huggingface\.co/jobs/[^/]+/\1",
        lines[1],
    ), lines
    assert lines[-1].startswith("clustrix: _length() finished after ")
    # A job that gets a machine at once may be running at the first look.
    assert "clustrix: running (packages are installed first)..." in lines
