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
``tests/unit/test_hf_jobs.py``; the staged-payload download needs the Hub.

Requires ``HF_TOKEN`` (a token that may run jobs in the namespace) and
optionally ``CLUSTRIX_HF_NAMESPACE``. Each test costs one short
``cpu-basic`` job.
"""

import base64
import os

import pytest

from clustrix.config import ClusterConfig
from clustrix.hf_jobs import (
    MAX_PAYLOAD_BYTES,
    RESULT_BEGIN,
    RESULT_END,
    HFJobsManager,
    _job_payload,
)
from clustrix.utils import serialize_function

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


def test_an_ordinary_payload_carries_no_credentials():
    """Only staged jobs need a token; a normal job must never get one."""
    mgr = _manager()
    func_data = serialize_function(_length, (b"small",), {})

    job_id = mgr.submit_job(func_data, {})
    try:
        info = _inspect(mgr, job_id)
        environment = info.environment or {}
        secret_names = set(info.secrets or {})
        print(f"env keys {sorted(environment)}, secret names {sorted(secret_names)}")

        # Other members of an organization can read a job's environment, so
        # the function and its arguments travel as a secret.
        assert "CLUSTRIX_PAYLOAD" in secret_names
        assert "CLUSTRIX_PAYLOAD" not in environment
        assert "CLUSTRIX_PAYLOAD_REPO" not in environment
        assert "CLUSTRIX_HF_TOKEN" not in secret_names
        assert "CLUSTRIX_HMAC_KEY" in secret_names
        assert mgr.wait_for_result(job_id) == 5
    finally:
        mgr.cancel_job(job_id)


def _payload_of_encoded_size(size: int):
    """A call whose encoded payload is ``size`` bytes, give or take 100."""
    empty = len(base64.b64encode(_job_payload(serialize_function(_length, (b"",), {}))))
    return os.urandom((size - empty) * 3 // 4)


def test_the_largest_unstaged_payload_fits_in_a_secret():
    """Just under the staging limit, so it travels whole."""
    mgr = _manager()
    big = _payload_of_encoded_size(MAX_PAYLOAD_BYTES - 200)
    job_id = mgr.submit_job(serialize_function(_length, (big,), {}), {})
    try:
        assert "CLUSTRIX_PAYLOAD" in set(_inspect(mgr, job_id).secrets or {})
        assert mgr.wait_for_result(job_id) == len(big)
    finally:
        mgr.cancel_job(job_id)


def _private_answer():
    return "the-private-answer"


def test_the_log_does_not_show_the_result():
    """Other members of an organization can read a job's log."""
    mgr = _manager()
    job_id = mgr.submit_job(serialize_function(_private_answer, (), {}), {})
    try:
        assert mgr.wait_for_result(job_id) == "the-private-answer"
        lines = [
            line.strip()
            for line in mgr.api.fetch_job_logs(
                job_id=job_id, namespace=mgr._namespace()
            )
        ]
        block = lines[lines.index(RESULT_BEGIN) + 2 : lines.index(RESULT_END)]
        assert b"the-private-answer" not in base64.b64decode("".join(block))
    finally:
        mgr.cancel_job(job_id)


def test_oversized_payload_is_staged_rather_than_refused():
    """A payload over what a secret holds goes to a private dataset, encrypted
    -- its other readers must not see the function or its arguments -- instead
    of the caller being told to restructure."""
    mgr = _manager()
    big = b"x" * MAX_PAYLOAD_BYTES
    func_data = serialize_function(_length, (big,), {})

    job_id = mgr.submit_job(func_data, {})
    try:
        info = _inspect(mgr, job_id)
        environment = info.environment or {}
        secret_names = set(info.secrets or {})
        print(f"env keys {sorted(environment)}, secret names {sorted(secret_names)}")

        # The payload is named, not carried.
        assert "CLUSTRIX_PAYLOAD" not in environment
        assert environment["CLUSTRIX_PAYLOAD_REPO"].endswith("/clustrix-payloads")
        assert environment["CLUSTRIX_PAYLOAD_FILE"].startswith("payloads/")
        stored = mgr.api.hf_hub_download(
            repo_id=environment["CLUSTRIX_PAYLOAD_REPO"],
            filename=environment["CLUSTRIX_PAYLOAD_FILE"],
            repo_type="dataset",
        )
        with open(stored) as handle:
            assert b"x" * 100 not in base64.b64decode(handle.read())
        assert "huggingface_hub" in environment["CLUSTRIX_PACKAGES"]
        # The token travels as a secret, never as plain environment.
        assert "CLUSTRIX_HF_TOKEN" in secret_names
        assert TOKEN not in environment.values()
        assert mgr.wait_for_result(job_id) == len(big)
    finally:
        mgr.cancel_job(job_id)
