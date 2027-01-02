"""The remote-store half of ``clustrix.staging`` where it needs no Hub.

``tests/unit/test_staging.py`` runs list, delete and the private-repo check
against the real HuggingFace Hub, and skips them without a token -- which in
CI is always. What these functions decide *before* a byte reaches the Hub
needs no token and no network, and is tested here for real:

* ``_require_private_repo`` refuses to go on when the repo cannot be reached,
  checked with a real ``HfApi`` aimed at a loopback port nothing listens on;
* ``list_data_packages`` and ``delete_data_package`` raise, saying how to
  supply a token, instead of contacting anything without one;
* which repo they address (``_hf_repo``).

Not covered here, because it needs the Hub: a public repo being refused, a
``repo_info`` failure, listing and deleting packages that exist.
"""

import socket
import uuid

import pytest

from clustrix.config import ClusterConfig
from clustrix.staging import (
    DATA_REPO_NAME,
    StagingError,
    _hf_repo,
    _require_private_repo,
    delete_data_package,
    list_data_packages,
)


@pytest.fixture
def no_token(monkeypatch, tmp_path):
    """No token in the environment and none in the HF CLI cache."""
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "empty-hf-home"))


def _closed_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class TestRequirePrivateRepo:
    def test_an_unreachable_store_is_refused_before_any_upload(self):
        from huggingface_hub import HfApi

        api = HfApi(endpoint=f"http://127.0.0.1:{_closed_port()}", token="hf_x")

        with pytest.raises(StagingError) as caught:
            _require_private_repo(api, "someone/clustrix-data")

        message = str(caught.value)
        print(message)
        assert "Could not create or reach the data repo someone/clustrix-data" in (
            message
        )
        assert "hf_data_repo" in message
        assert caught.value.__cause__ is not None


class TestNoTokenReachesNothing:
    def test_listing_without_a_token_says_how_to_supply_one(self, no_token):
        config = ClusterConfig(
            cluster_type="huggingface", hf_data_repo="someone/clustrix-data"
        )
        with pytest.raises(StagingError, match="No HuggingFace token") as caught:
            list_data_packages(config=config)
        assert "HF_TOKEN" in str(caught.value)

    def test_listing_with_no_repo_named_asks_for_a_token_first(self, no_token):
        """With neither hf_data_repo nor a namespace, the namespace comes from
        ``whoami`` -- which needs the token, so the token error is the one
        raised, not a wrapped "could not determine a namespace"."""
        with pytest.raises(StagingError, match="No HuggingFace token"):
            list_data_packages(config=ClusterConfig(cluster_type="huggingface"))

    def test_deleting_a_valid_id_without_a_token_deletes_nothing(self, no_token):
        config = ClusterConfig(cluster_type="huggingface", hf_namespace="someone")
        with pytest.raises(StagingError, match="No HuggingFace token"):
            delete_data_package(uuid.uuid4().hex, config=config)


class TestWhichRepo:
    def test_hf_data_repo_is_used_as_given(self):
        config = ClusterConfig(
            cluster_type="huggingface",
            hf_data_repo="lab/shared-data",
            hf_namespace="ignored",
        )
        assert _hf_repo(config) == "lab/shared-data"

    def test_otherwise_the_namespace_s_clustrix_data_repo(self):
        config = ClusterConfig(cluster_type="huggingface", hf_namespace="lab")
        assert _hf_repo(config) == f"lab/{DATA_REPO_NAME}"

    def test_the_username_stands_in_for_a_missing_namespace(self):
        config = ClusterConfig(cluster_type="huggingface", hf_username="someone")
        assert _hf_repo(config) == f"someone/{DATA_REPO_NAME}"
