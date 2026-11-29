"""Tests for verifying a job's result before deserializing it.

Loading a pickle executes arbitrary code, so ``result.pkl`` -- a file fetched
from a remote host -- must not be opened on trust (#121). At submission the job
directory is created 0700 with a random key inside it; the job tags its result
with an HMAC over the exact bytes it wrote; the caller checks the tag first.

These drive the real verification method against real bytes, with the tag
read over a real SSH session: the in-process server in ``tests/ssh_server.py``
runs the ``cat`` of ``result.pkl.hmac`` in a real shell against a file on
disk, and records the command it was sent. The end-to-end behaviour is
exercised against a live cluster too -- see the commit for
``_verify_result_signature`` -- but that needs a cluster, and these do not.
"""

import hashlib
import hmac
import pickle

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor

KEY = "0123456789abcdef" * 4
PASSWORD = "pw"


@pytest.fixture
def host(tmp_path):
    # Imported here, not at module level: on Windows the import skips, and
    # only the tests that need a server should go with it.
    from tests.ssh_server import LocalSSHServer

    with LocalSSHServer(root=tmp_path, password=PASSWORD) as server:
        yield server


@pytest.fixture
def remote_dir(tmp_path):
    job_dir = tmp_path / "jobs" / "job_1"
    job_dir.mkdir(parents=True)
    return str(job_dir)


@pytest.fixture
def executor_for(host, remote_dir):
    """An executor connected to ``host`` whose job directory holds ``tag``.

    ``tag=None`` writes no signature file at all.
    """
    made = []

    def _executor(tag, *, key=KEY, track=True):
        if tag is not None:
            with open(f"{remote_dir}/result.pkl.hmac", "w") as f:
                f.write(tag)
        executor = ClusterExecutor(
            ClusterConfig(
                cluster_type="ssh",
                cluster_host=host.host,
                cluster_port=host.port,
                username="tester",
                password=PASSWORD,
                ssh_host_key_policy="auto_add",
            )
        )
        executor.connect()
        made.append(executor)
        if track:
            entry = {"remote_dir": remote_dir}
            if key is not None:
                entry["result_key"] = key
            executor.scheduler_manager.active_jobs["job-1"] = entry
        return executor

    yield _executor
    for executor in made:
        executor.disconnect()


def _sign(payload: bytes, key: str = KEY) -> str:
    return hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()


PAYLOAD = pickle.dumps({"answer": 42}, protocol=4)


class TestSignatureVerification:
    def test_correctly_signed_result_is_accepted(self, executor_for, remote_dir):
        executor = executor_for(_sign(PAYLOAD))
        # No exception means accepted.
        executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_tampered_payload_is_refused(self, executor_for, remote_dir):
        """The attack this exists to stop: swap the bytes, keep the tag."""
        executor = executor_for(_sign(PAYLOAD))
        evil = pickle.dumps({"answer": "owned"}, protocol=4)

        with pytest.raises(RuntimeError, match="integrity check"):
            executor._verify_result_signature("job-1", remote_dir, evil)

    def test_result_signed_with_another_jobs_key_is_refused(
        self, executor_for, remote_dir
    ):
        executor = executor_for(_sign(PAYLOAD, key="f" * 64))

        with pytest.raises(RuntimeError, match="integrity check"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_unsigned_result_is_refused(self, executor_for, remote_dir):
        """An absent signature must not be read as 'nothing to check'."""
        executor = executor_for(None)

        with pytest.raises(RuntimeError, match="no signature"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_empty_signature_file_is_refused(self, executor_for, remote_dir):
        executor = executor_for("")

        with pytest.raises(RuntimeError, match="no signature"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_whitespace_only_signature_is_refused(self, executor_for, remote_dir):
        executor = executor_for("   \n  ")

        with pytest.raises(RuntimeError, match="no signature"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_truncated_signature_is_refused(self, executor_for, remote_dir):
        executor = executor_for(_sign(PAYLOAD)[:32])

        with pytest.raises(RuntimeError, match="integrity check"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_signature_is_read_from_the_job_directory(
        self, executor_for, remote_dir, host
    ):
        executor = executor_for(_sign(PAYLOAD))
        executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

        assert host.commands == [f"cat {remote_dir}/result.pkl.hmac 2>/dev/null"]


class TestUntrackedJobs:
    """No key means no way to tell a real result from a forged one.

    This used to log a warning and load the pickle anyway, which made
    "arrange for the key to be forgotten" -- an adopted job id, a cleared
    table -- a complete bypass of the check. Verification fails closed.
    """

    def test_job_without_a_key_is_refused(self, executor_for, remote_dir):
        executor = executor_for(_sign(PAYLOAD), key=None)

        with pytest.raises(RuntimeError, match="No result-signing key"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_job_with_an_empty_key_is_refused(self, executor_for, remote_dir):
        executor = executor_for(_sign(PAYLOAD), key="")

        with pytest.raises(RuntimeError, match="No result-signing key"):
            executor._verify_result_signature("job-1", remote_dir, PAYLOAD)

    def test_completely_unknown_job_is_refused(self, executor_for, remote_dir):
        executor = executor_for(_sign(PAYLOAD), track=False)

        with pytest.raises(RuntimeError, match="No result-signing key"):
            executor._verify_result_signature("nope", remote_dir, PAYLOAD)


class TestJobScriptEmitsTheSignature:
    """The remote half has to actually write the tag, or nothing verifies."""

    def test_stage_three_writes_a_signature_file(self):
        from clustrix.utils import generate_two_venv_execution_commands

        script = "\n".join(generate_two_venv_execution_commands("/e/venv1", "/e/venv2"))
        assert "result.pkl.hmac" in script
        # Stage 3 is handed the key on descriptor 3 by the shell.
        assert 'exec 3<<<"$_clustrix_key"' in script
        assert "with open(3) as _keyf:" in script

    def test_signature_covers_the_bytes_actually_written(self):
        """Signing a re-serialization instead of the written bytes would give
        a tag that never matches what the caller downloads."""
        from clustrix.utils import generate_two_venv_execution_commands

        script = "\n".join(generate_two_venv_execution_commands("/e/venv1", "/e/venv2"))
        # Stage 3 used to rebuild the result and serialize it again, and this
        # asserted on that line. It now hands on the bytes stage 2 wrote
        # without loading them (the serialization environment has none of the
        # user's packages, so a numpy result could not be loaded there), and
        # the property this test is about is unchanged: one variable holds
        # the bytes, it is what gets written, and it is what gets signed.
        assert "_payload_bytes = f.read()" in script
        assert "_ser.dumps(result" not in script
        # The file read is the file that becomes result.pkl: it is renamed,
        # not written again (a copy kept the result on the cluster twice),
        # and only after its bytes were read for signing.
        read = script.index("with open('result_raw.pkl', 'rb') as f:")
        moved = script.index("os.replace('result_raw.pkl', 'result.pkl')")
        assert read < moved
        assert "open('result.pkl', 'wb')" not in script
        assert (
            "_hmac.new(_CLUSTRIX_KEY.encode(), _payload_bytes, _hashlib.sha256)"
            in script
        )

    def test_the_error_report_is_signed_too(self):
        """A job that fails must not be a cheaper way in than one that works."""
        from clustrix.utils import generate_two_venv_execution_commands

        script = "\n".join(generate_two_venv_execution_commands("/e/venv1", "/e/venv2"))
        assert "error.pkl.hmac" in script
        assert "_hmac.new(_CLUSTRIX_KEY.encode(), _blob, _hashlib.sha256)" in script

    def test_the_key_never_enters_an_environment(self):
        """Anything running in the job could otherwise forge a result (R1).

        The key used to be exported and popped by each stage, so the user's
        function ran in a process whose ``__main__`` held it. Now it is a
        shell variable that is never exported, and only stage 3 reads it.
        """
        from clustrix.utils import generate_two_venv_execution_commands

        script = "\n".join(generate_two_venv_execution_commands("/e/venv1", "/e/venv2"))
        assert "CLUSTRIX_RESULT_KEY" not in script
        assert "export _clustrix_key" not in script
        stage_two = script[script.index("VENV2 - Executing") : script.index("# Step 3")]
        assert "_CLUSTRIX_KEY" not in stage_two
        assert "_clustrix_key" not in stage_two

    def test_key_is_read_from_a_file_and_the_file_is_deleted(self):
        """job.sh is readable by others on some shared filesystems, and the
        file must be gone before anything the user wrote runs."""
        from clustrix.utils import result_key_capture_line

        line = result_key_capture_line("/scratch/job_1")
        assert "read -r _clustrix_key < /scratch/job_1/.clustrix_result_key" in line
        assert "rm -f /scratch/job_1/.clustrix_result_key || exit 1" in line
        assert "export" not in line
