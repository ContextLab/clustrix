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
from clustrix.hf_jobs import (
    ERROR_BEGIN,
    ERROR_END,
    RESULT_BEGIN,
    RESULT_END,
    HFJobsManager,
    _sealed,
)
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
    # Two and a half of the 8 MB windows a read holds at once.
    payload = os.urandom(20 * 1024 * 1024 + 17)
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
    payload = _sealed(key, payload)
    encoded = base64.b64encode(payload).decode()
    tag = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
    return [
        RESULT_BEGIN,
        tag,
        *(encoded[i : i + width] for i in range(0, len(encoded), width)),
        RESULT_END,
    ]


@pytest.mark.parametrize("extra", [0, 1, 2])
def test_a_huggingface_result_within_the_limit_is_decoded(extra):
    """Exactly at the limit, whatever base64 pads the result's length with."""
    key = "k" * 64
    expected = [*range(1000), "x" * extra]
    payload = dill.dumps(expected)
    manager = HFJobsManager(ClusterConfig(max_result_bytes=len(payload)))

    lines, tail = manager._bounded_logs(["hello", *_block(payload, key)], "job-1")
    assert tail == ["hello"]

    assert manager._decode_between(lines, RESULT_BEGIN, RESULT_END, key) == expected


def test_a_small_huggingface_result_exactly_at_the_limit_is_read():
    """The tag, the markers and the encryption are not the result's size."""
    key = "k" * 64
    payload = dill.dumps("x" * 66)
    manager = HFJobsManager(ClusterConfig(max_result_bytes=len(payload)))
    lines, _ = manager._bounded_logs(_block(payload, key), "job-1")
    assert manager._read_blocks("job-1", lines, key)[0] == "x" * 66


def test_a_huggingface_result_over_the_limit_is_refused_before_decoding():
    key = "k" * 64
    payload = dill.dumps(b"x" * 10_000)
    manager = HFJobsManager(ClusterConfig(max_result_bytes=5_000))

    with pytest.raises(ResultTooLargeError, match="max_result_bytes=5,000"):
        manager._decode_between(_block(payload, key), RESULT_BEGIN, RESULT_END, key)


def test_a_huggingface_log_that_never_ends_is_refused_while_it_is_read():
    """The log is read line by line from the API; an endless block is stopped."""
    manager = HFJobsManager(ClusterConfig(max_result_bytes=3_000))
    produced = []

    def endless():
        yield RESULT_BEGIN
        while True:
            produced.append(1)
            yield "A" * 76

    with pytest.raises(ResultTooLargeError, match="job-2's log"):
        manager._bounded_logs(endless(), "job-2")

    # Four times the base64 size of a 3,000-byte result and the 28 bytes its
    # encryption adds, counted in memory, and 1 KB for the lines around it:
    # without them a small result exactly at the limit was refused.
    bound = 4 * (3_028 // 3 + 1) * 4 + 1024
    per_line = sys.getsizeof("A" * 76)
    assert len(produced) <= bound // per_line + 1, len(produced)


def test_printed_output_outside_the_blocks_is_not_held():
    """A function may print without limit; only the last lines are kept."""
    manager = HFJobsManager(ClusterConfig(max_result_bytes=3_000))
    printed = (f"line {i} " + "x" * 200 for i in range(100_000))

    kept, tail = manager._bounded_logs(printed, "job-3")

    assert kept == []
    assert len(tail) == 30 and tail[-1].startswith("line 99999 ")


def test_an_oversized_decoy_block_does_not_hide_the_verified_one():
    """Log lines are not authenticated: the function can print a block."""
    key = "k" * 64
    genuine = dill.dumps("the real result")
    manager = HFJobsManager(ClusterConfig(max_result_bytes=len(genuine) + 10))
    decoy = [RESULT_BEGIN, "0" * 64, "A" * 4000, RESULT_END]

    lines = decoy + _block(genuine, key)

    assert (
        manager._decode_between(lines, RESULT_BEGIN, RESULT_END, key)
        == "the real result"
    )


def _as_error_block(lines):
    swap = {RESULT_BEGIN: ERROR_BEGIN, RESULT_END: ERROR_END}
    return [swap.get(line, line) for line in lines]


def test_an_oversized_decoy_result_does_not_hide_the_genuine_error():
    """A function that printed a huge RESULT block and then raised: the
    caller is told what it raised, not that a result was too large."""
    key = "k" * 64
    raised = ValueError("the function's own error")
    report = dill.dumps({"exception": raised, "error": "ValueError", "traceback": ""})
    manager = HFJobsManager(ClusterConfig(max_result_bytes=len(report) + 10))
    decoy = [RESULT_BEGIN, "0" * 64, "A" * 8000, RESULT_END]

    _, exception, failure = manager._read_blocks(
        "job-4", decoy + _as_error_block(_block(report, key)), key
    )

    assert failure is None
    assert isinstance(exception, ValueError)
    assert str(exception) == "the function's own error"


def test_an_oversized_result_alone_is_reported_as_too_large():
    manager = HFJobsManager(ClusterConfig(max_result_bytes=1_000))
    decoy = [RESULT_BEGIN, "0" * 64, "A" * 8000, RESULT_END]

    _, exception, failure = manager._read_blocks("job-5", decoy, "k" * 64)

    assert exception is None
    assert isinstance(failure, ResultTooLargeError)


def test_one_enormous_log_line_is_refused_and_printed_lines_are_cut():
    manager = HFJobsManager(ClusterConfig(max_result_bytes=3_000))

    kept, tail = manager._bounded_logs(["y" * 5_000], "job-6")
    assert kept == [] and tail == ["y" * 2_000]

    with pytest.raises(ResultTooLargeError, match="A line of HuggingFace Job job-6"):
        manager._bounded_logs(["z" * 100_000], "job-6")
