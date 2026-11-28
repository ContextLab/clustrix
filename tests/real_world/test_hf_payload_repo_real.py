"""With no hf_namespace, a staged payload goes to the token's own account.

Hugging Face runs a job with ``namespace=None`` under ``whoami()["name"]``;
the payload repository must be there too, not at ``None/clustrix-payloads``.
Calls the real Hub (``whoami``); creates nothing. Requires ``HF_TOKEN``, as
``test_hf_jobs_submission_real.py`` does.
"""

import os

import pytest

pytest.importorskip("huggingface_hub")

from clustrix.config import ClusterConfig  # noqa: E402
from clustrix.hf_jobs import PAYLOAD_REPO_NAME, HFJobsManager  # noqa: E402

TOKEN = os.environ.get("HF_TOKEN")


@pytest.mark.skipif(not TOKEN, reason="No HuggingFace token: set HF_TOKEN.")
def test_without_a_namespace_the_payload_repo_is_the_tokens_account():
    manager = HFJobsManager(ClusterConfig(cluster_type="huggingface", hf_token=TOKEN))
    account = manager.api.whoami()["name"]
    repo = manager._payload_repo()
    print("whoami:", account, "payload repo:", repo)
    assert repo == f"{account}/{PAYLOAD_REPO_NAME}"
