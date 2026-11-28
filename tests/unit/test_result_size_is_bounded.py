"""A result too large to hold is refused, not read into memory (#126 §1).

A result is read whole to be verified and unpickled. ``result.pkl`` used to
be downloaded and read with no bound, so a job that returned too much -- or
a hostile host serving an endless file -- exhausted the submitting machine's
memory. ``max_result_bytes`` bounds it: checked against the size the host
reports before anything is transferred, and against what has arrived while
it is read.

SSH: the in-process server (``tests/ssh_server.py``), real SFTP, real files;
the endless file is a real link to ``/dev/zero``, which reports size 0 and
never ends. HuggingFace: the real log decoder and log collector, fed lines
shaped exactly as the bootstrap prints them.
"""

import base64
import hashlib
import hmac
import os
import sys

import dill
import pytest

from clustrix.config import ClusterConfig, configure
from clustrix.executor_connections import ConnectionManager
from clustrix.hf_jobs import RESULT_BEGIN, RESULT_END, HFJobsManager
from clustrix.utils import ResultTooLargeError

from tests.ssh_server import LocalSSHServer

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-bounded-results"


@pytest.fixture
def connection(tmp_path):
    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=PASSWORD) as server:
        manager = ConnectionManager(
            ClusterConfig(
                cluster_type="ssh",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password=PASSWORD,
                ssh_host_key_policy="auto_add",
                remote_work_dir=server.root,
            )
        )
        manager.setup_ssh_connection()
        try:
            yield manager, root
        finally:
            manager.disconnect()


def test_a_result_within_the_limit_is_read_exactly(connection):
    manager, root = connection
    payload = os.urandom(3 * 1024 * 1024 + 17)
    (root / "result.pkl").write_bytes(payload)

    read = manager.read_remote_file(str(root / "result.pkl"), len(payload), "it")

    assert read == payload


def test_a_result_the_host_says_is_too_large_is_refused_before_reading(connection):
    manager, root = connection
    (root / "result.pkl").write_bytes(b"x" * 1001)

    with pytest.raises(ResultTooLargeError) as refused:
        manager.read_remote_file(str(root / "result.pkl"), 1000, "Job j's result.pkl")

    message = str(refused.value)
    print(message)
    assert "Job j's result.pkl is 1,001 bytes" in message
    assert "max_result_bytes=1,000" in message
    assert refused.value.size == 1001


@pytest.mark.skipif(sys.platform == "win32", reason="/dev/zero is POSIX")
def test_an_endless_file_is_refused_while_it_is_read(connection):
    """It reports size 0, so only the bound on what arrives can stop it."""
    manager, root = connection
    (root / "result.pkl").symlink_to("/dev/zero")

    with pytest.raises(ResultTooLargeError) as refused:
        manager.read_remote_file(str(root / "result.pkl"), 4 * 1024 * 1024, "it")

    print(refused.value)
    assert refused.value.size is None
    assert "max_result_bytes=4,194,304" in str(refused.value)


def test_the_limit_is_a_setting_and_must_be_positive():
    assert ClusterConfig().max_result_bytes == 1_000_000_000
    with pytest.raises(ValueError, match="max_result_bytes"):
        configure(max_result_bytes=0)


def _block(payload: bytes, key: str, width: int = 76):
    encoded = base64.b64encode(payload).decode()
    tag = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
    return [
        RESULT_BEGIN,
        tag,
        *(encoded[i : i + width] for i in range(0, len(encoded), width)),
        RESULT_END,
    ]


def test_a_huggingface_result_within_the_limit_is_decoded():
    key = "k" * 64
    payload = dill.dumps(list(range(1000)))
    manager = HFJobsManager(ClusterConfig(max_result_bytes=len(payload)))

    lines = manager._bounded_logs(["hello", *_block(payload, key)], "job-1")

    assert manager._decode_between(lines, RESULT_BEGIN, RESULT_END, key) == list(
        range(1000)
    )


def test_a_huggingface_result_over_the_limit_is_refused_before_decoding():
    key = "k" * 64
    payload = dill.dumps(b"x" * 10_000)
    manager = HFJobsManager(ClusterConfig(max_result_bytes=5_000))

    with pytest.raises(ResultTooLargeError, match="max_result_bytes=5,000"):
        manager._decode_between(_block(payload, key), RESULT_BEGIN, RESULT_END, key)


def test_a_huggingface_log_that_never_ends_is_refused_while_it_is_read():
    """The log is read line by line from the API; an endless one is stopped."""
    manager = HFJobsManager(ClusterConfig(max_result_bytes=3_000))
    produced = []

    def endless():
        while True:
            produced.append(1)
            yield "A" * 100

    with pytest.raises(ResultTooLargeError, match="job-2's log"):
        manager._bounded_logs(endless(), "job-2")

    # 2 x the encoded size of a 3,000-byte result is 8,008 characters.
    assert len(produced) == 81, len(produced)
