"""With no hf_namespace, a job's folder is in the token's own account.

Hugging Face runs a job with ``namespace=None`` under ``whoami()["name"]``;
the job bucket must be there too, not at ``None/clustrix-jobs``.
Calls the real Hub (``whoami``); creates nothing. Requires ``HF_TOKEN``, as
``test_hf_jobs_submission_real.py`` does.
"""

import os

import pytest

pytest.importorskip("huggingface_hub")

from clustrix.config import ClusterConfig  # noqa: E402
from clustrix.hf_jobs import JOB_BUCKET_NAME, HFJobsManager  # noqa: E402

TOKEN = os.environ.get("HF_TOKEN")


@pytest.mark.skipif(not TOKEN, reason="No HuggingFace token: set HF_TOKEN.")
def test_without_a_namespace_the_job_bucket_is_the_tokens_account():
    manager = HFJobsManager(ClusterConfig(cluster_type="huggingface", hf_token=TOKEN))
    account = manager.api.whoami()["name"]
    repo = manager._job_bucket()
    print("whoami:", account, "job bucket:", repo)
    assert repo == f"{account}/{JOB_BUCKET_NAME}"
