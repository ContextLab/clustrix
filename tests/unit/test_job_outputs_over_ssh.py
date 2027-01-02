"""What clustrix says about a job's own files and output, read over real SSH.

``ClusterExecutor._deliver`` names the files a job wrote before
``cleanup_on_success`` removes its directory, and ``_printed_tail`` attaches
the end of a failed job's output to its exception. Both read what the remote
side wrote -- file names, printed text -- so both must survive anything in
it: names that are not UTF-8, escape sequences, one enormous line. Here those
are real files in a real directory, read through the in-process SSH server
(``tests/ssh_server.py``) by the shipped commands.
"""

import logging
import os
import sys

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor, terminal_safe

from tests.ssh_server import LocalSSHServer

if sys.platform == "win32":
    pytest.skip("the listing and tail are POSIX shell", allow_module_level=True)

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-job-outputs-over-ssh"

ESCAPE = "\x1b]0;pwned\x07\x1b[31m"


@pytest.fixture
def executor(tmp_path):
    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=PASSWORD) as server:
        config = ClusterConfig(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password=PASSWORD,
            ssh_host_key_policy="auto_add",
            remote_work_dir=server.root,
        )
        executor = ClusterExecutor(config)
        executor.connect()
        try:
            yield executor, root
        finally:
            executor.disconnect()


def test_files_a_job_wrote_are_named_escaped_and_the_directory_still_goes(
    executor, caplog
):
    """Names are the remote side's: shown escaped, never acted on.

    A name that is not UTF-8 -- which this Mac's filesystem refuses to
    create -- is in ``tests/real_world/test_resume_jobs_real.py``, on Linux.
    """
    executor, root = executor
    job = root / "job_1_0123abcd"
    job.mkdir()
    (job / "result.pkl").write_bytes(b"clustrix's own")
    (job / "checkpoint.pt").write_bytes(b"weights")
    (job / f"red{ESCAPE}").write_text("x")
    os.symlink(job / "checkpoint.pt", job / "staged-input")

    with caplog.at_level(logging.WARNING, logger="clustrix"):
        executor._deliver("ssh_1", str(job))

    assert not job.exists(), "the directory was not removed"
    (warning,) = [r.getMessage() for r in caplog.records]
    print(warning)
    assert "'checkpoint.pt'" in warning
    assert "red\\x1b]0;pwned\\x07" in warning
    assert "\x1b" not in warning and "\x07" not in warning
    assert "result.pkl" not in warning and "staged-input" not in warning


def _output(root, name, text: bytes):
    job = root / name
    job.mkdir()
    (job / "job.out").write_bytes(text)
    return job


def test_the_printed_tail_is_bounded_in_bytes(executor):
    executor, root = executor
    job = _output(root, "job_3_0123abcd", b"start\n" + b"y" * 2_000_000 + b"\nend\n")
    tail = executor._printed_tail("ssh_3", str(job))
    print(len(tail))
    assert tail.endswith("end")
    assert len(tail) < executor.PRINTED_TAIL_BYTES + 500
    assert "start" not in tail


def test_the_printed_tail_is_escaped_and_decoded_leniently(executor):
    executor, root = executor
    printed = f"epoch 1\tloss 0.5\n{ESCAPE}title\n".encode() + b"bytes \xff\xfe\n"
    job = _output(root, "job_4_0123abcd", printed)
    tail = executor._printed_tail("ssh_4", str(job))
    print(tail)
    assert "epoch 1\tloss 0.5\n" in tail
    assert "\x1b" not in tail and "\x07" not in tail
    assert "\\x1b]0;pwned\\x07" in tail
    assert "bytes ��" in tail


def test_terminal_safe_keeps_newlines_and_tabs_only():
    assert terminal_safe("a\tb\nc") == "a\tb\nc"
    assert terminal_safe("\x1b[2J\r\x00") == "\\x1b[2J\\r\\x00"
    assert terminal_safe("naïve ✓") == "naïve ✓"
