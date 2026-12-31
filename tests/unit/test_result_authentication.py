"""Authentication of everything a job hands back before it is deserialized.

``result.pkl`` was verified against a per-job HMAC key before ``dill.loads``
and ``error.pkl`` was not, so "make the job fail" was a complete bypass: a
hostile or compromised cluster only had to exit non-zero and leave a pickle
whose ``__reduce__`` runs whatever it likes. That code then ran on the
*submitting* machine, and both call sites wrapped the load in
``except Exception: pass``, so a failed attempt was silent (#121, #126).

Nothing here is mocked. The "remote host" is a real directory of real files;
the payloads are really pickled, really signed and really tampered with; the
worker programs clustrix generates are really executed by a real interpreter,
and the proof of code execution is a real directory appearing on disk.
"""

import base64
import hashlib
import hmac
import os
import pickle
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import cloudpickle
import dill
import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor
from clustrix.executor_scheduler_status import SchedulerStatusManager
from clustrix.utils import (
    PayloadAuthenticationError,
    job_execution_lines,
    serialize_function,
    verify_signed_payload,
)

KEY = "0123456789abcdef" * 4
OTHER_KEY = "f" * 64


def _sign(payload: bytes, key: str = KEY) -> str:
    return hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------
# A stand-in for the compromised cluster's SSH/SFTP surface. It is a real
# transport over a real directory: nothing is faked except the network.
# --------------------------------------------------------------------------


class LocalTransport:
    """`remote` paths are real paths in a real directory on this machine."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.commands: list = []

    def remote_file_exists(self, path) -> bool:
        return os.path.exists(path)

    def download_file(self, remote, local):
        shutil.copy(remote, local)

    def read_remote_file(self, remote, max_bytes, what):
        """The size bound is tested over real SFTP in test_result_size_is_bounded."""
        return Path(remote).read_bytes()

    def execute_remote_command(self, command, check=False):
        self.commands.append(command)
        # Mirrors `cat <file> 2>/dev/null`: the shell prints nothing and
        # succeeds when the file is absent.
        if command.startswith("cat "):
            # Parse the way a POSIX shell would. shlex.quote() quotes any
            # word containing a backslash, so on a Windows filesystem the
            # job directory arrives quoted; splitting on whitespace and
            # stripping quote characters mangles it.
            target = shlex.split(command)[1]
            try:
                return Path(target).read_text(), ""
            except OSError:
                return "", ""
        return "", ""

    def disconnect(self):
        """ClusterExecutor.__del__ calls this on teardown."""


class ProofOfExecution:
    """A payload whose reconstruction creates a directory on disk.

    ``os.makedirs`` rather than ``os.system``: the point is to prove that
    arbitrary callables run during unpickling, and a directory appearing is
    proof enough without spawning a shell inside the test suite.
    """

    def __init__(self, marker: Path):
        self.marker = str(marker)

    def __reduce__(self):
        return (os.makedirs, (self.marker,))


def _write_error_pkl(remote_dir: Path, payload_obj, key=None) -> bytes:
    blob = dill.dumps(payload_obj, protocol=4)
    (remote_dir / "error.pkl").write_bytes(blob)
    if key is not None:
        (remote_dir / "error.pkl.hmac").write_text(_sign(blob, key))
    return blob


# --------------------------------------------------------------------------
# V1 -- error.pkl must clear the same bar as result.pkl
# --------------------------------------------------------------------------


class TestErrorPayloadAuthentication:
    @pytest.fixture
    def remote(self, tmp_path):
        directory = tmp_path / "job_1"
        directory.mkdir()
        return directory

    def _manager(self, remote):
        return SchedulerStatusManager(ClusterConfig(), LocalTransport(remote))

    def _active(self, remote, key=KEY):
        info = {"remote_dir": str(remote)}
        if key is not None:
            info["result_key"] = key
        return {"job1": info}

    def test_unsigned_error_pkl_is_refused_and_never_executed(self, remote, tmp_path):
        """The exploit: fail the job, ship a pickle that runs code."""
        marker = tmp_path / "pwned_get_error_log"
        _write_error_pkl(
            remote,
            {"error": "boom", "traceback": "t", "exception": ProofOfExecution(marker)},
        )
        manager = self._manager(remote)

        with pytest.raises(PayloadAuthenticationError, match="no signature"):
            manager.get_error_log("job1", self._active(remote))

        assert not marker.exists(), "unsigned error.pkl was deserialized"

    def test_unsigned_error_pkl_is_refused_by_extract_original_exception(
        self, remote, tmp_path
    ):
        marker = tmp_path / "pwned_extract"
        _write_error_pkl(
            remote,
            {"error": "boom", "traceback": "t", "exception": ProofOfExecution(marker)},
        )
        manager = self._manager(remote)

        with pytest.raises(PayloadAuthenticationError, match="no signature"):
            manager.extract_original_exception("job1", self._active(remote))

        assert not marker.exists(), "unsigned error.pkl was deserialized"

    def test_refusal_is_not_swallowed_into_the_text_log_fallback(self, remote):
        """`except Exception: pass` here would hide the forgery entirely."""
        _write_error_pkl(remote, {"error": "boom", "traceback": "t"})
        (remote / "job.err").write_text("some ordinary stderr")
        manager = self._manager(remote)

        with pytest.raises(PayloadAuthenticationError):
            manager.get_error_log("job1", self._active(remote))

    def test_correctly_signed_error_pkl_is_accepted(self, remote):
        _write_error_pkl(
            remote,
            {
                "error": "boom",
                "traceback": "Traceback ...",
                "exception": ValueError("boom"),
            },
            key=KEY,
        )
        manager = self._manager(remote)

        log = manager.get_error_log("job1", self._active(remote))
        assert "boom" in log
        exc = manager.extract_original_exception("job1", self._active(remote))
        assert isinstance(exc, ValueError)

    def test_tampered_error_pkl_is_refused(self, remote, tmp_path):
        """Keep the tag, swap the bytes -- the attack the HMAC exists for."""
        _write_error_pkl(remote, {"error": "boom", "traceback": "t"}, key=KEY)
        marker = tmp_path / "pwned_tamper"
        (remote / "error.pkl").write_bytes(
            dill.dumps({"exception": ProofOfExecution(marker)}, protocol=4)
        )
        manager = self._manager(remote)

        with pytest.raises(PayloadAuthenticationError, match="integrity check"):
            manager.get_error_log("job1", self._active(remote))
        assert not marker.exists()

    def test_error_pkl_signed_with_another_jobs_key_is_refused(self, remote):
        _write_error_pkl(remote, {"error": "boom"}, key=OTHER_KEY)
        manager = self._manager(remote)

        with pytest.raises(PayloadAuthenticationError, match="integrity check"):
            manager.get_error_log("job1", self._active(remote))

    def test_error_pkl_with_no_recorded_key_is_refused(self, remote):
        """V3 on the error path: no key means no way to tell, so refuse."""
        _write_error_pkl(remote, {"error": "boom"}, key=KEY)
        manager = self._manager(remote)

        with pytest.raises(PayloadAuthenticationError, match="No result-signing key"):
            manager.get_error_log("job1", self._active(remote, key=None))

    def test_absent_error_pkl_falls_through_to_the_text_logs(self, remote):
        (remote / "job.err").write_text("plain stderr output")
        manager = self._manager(remote)

        assert "plain stderr" in manager.get_error_log("job1", self._active(remote))


# --------------------------------------------------------------------------
# V3 -- a missing key is a refusal, not a warning
# --------------------------------------------------------------------------


class TestVerificationFailsClosed:
    PAYLOAD = pickle.dumps({"answer": 42}, protocol=4)

    def _executor(self, tmp_path, key):
        remote = tmp_path / "job_1"
        remote.mkdir()
        (remote / "result.pkl.hmac").write_text(_sign(self.PAYLOAD))
        executor = ClusterExecutor(ClusterConfig(cluster_type="ssh"))
        executor.connection_manager = LocalTransport(remote)  # type: ignore[assignment]
        entry = {"remote_dir": str(remote)}
        if key is not None:
            entry["result_key"] = key
        executor.scheduler_manager.active_jobs["job-1"] = entry
        return executor, remote

    def test_no_key_recorded_is_refused(self, tmp_path):
        executor, remote = self._executor(tmp_path, key=None)

        with pytest.raises(PayloadAuthenticationError, match="No result-signing key"):
            executor._verify_result_signature("job-1", str(remote), self.PAYLOAD)

    def test_empty_key_string_is_refused(self, tmp_path):
        executor, remote = self._executor(tmp_path, key="")

        with pytest.raises(PayloadAuthenticationError, match="No result-signing key"):
            executor._verify_result_signature("job-1", str(remote), self.PAYLOAD)

    def test_untracked_job_is_refused(self, tmp_path):
        executor, remote = self._executor(tmp_path, key=KEY)
        executor.scheduler_manager.active_jobs.clear()

        with pytest.raises(PayloadAuthenticationError, match="No result-signing key"):
            executor._verify_result_signature("job-1", str(remote), self.PAYLOAD)

    def test_a_recorded_key_still_verifies(self, tmp_path):
        executor, remote = self._executor(tmp_path, key=KEY)
        executor._verify_result_signature("job-1", str(remote), self.PAYLOAD)


# --------------------------------------------------------------------------
# The worker half: the generated job body really does sign what it writes.
# These run the emitted bash for real, through two real virtualenvs.
# --------------------------------------------------------------------------


def _virtualenv(path: Path, *, with_this_environments_packages: bool) -> Path:
    """A real virtualenv; optionally one that can import what this one can."""
    import site
    import venv

    # Links, as ``python -m venv`` makes on POSIX: a copied interpreter does
    # not find a libpython kept beside it (a uv-managed CPython on macOS).
    venv.EnvBuilder(with_pip=False, symlinks=True).create(path)
    if with_this_environments_packages:
        made = subprocess.run(
            [
                str(path / "bin" / "python"),
                "-c",
                "import site; print(site.getsitepackages()[0])",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        (Path(made) / "this_environment.pth").write_text(
            "\n".join(site.getsitepackages()) + "\n"
        )
    return path


@pytest.fixture(scope="module")
def environments(tmp_path_factory):
    """The two environments a job runs through, as real virtualenvs."""
    if sys.platform == "win32":
        pytest.skip(
            "the job body is bash for a POSIX host (it runs <venv>/bin/python); "
            "Windows' bash is the WSL launcher, which has no distribution on a "
            "GitHub runner, and a Windows venv has Scripts\\python.exe"
        )
    root = tmp_path_factory.mktemp("envs")
    return (
        _virtualenv(root / "venv1_serialization", with_this_environments_packages=True),
        _virtualenv(root / "venv2_execution", with_this_environments_packages=True),
    )


def _job_body(venv1: Path, venv2: Path, directory: Path = Path("/e/job")) -> str:
    """What a job script runs: key capture, then the three stages."""
    venv_info = {"venv1_path": str(venv1), "venv2_path": str(venv2)}
    return "\n".join(job_execution_lines(str(directory), venv_info, []))


def _write_function_data(directory: Path, func, args=(), kwargs=None) -> None:
    data = serialize_function(func, args, kwargs or {})
    with open(directory / "function_data.pkl", "wb") as handle:
        pickle.dump(data, handle, protocol=4)


def _run_worker(directory: Path, venvs, key: str) -> subprocess.CompletedProcess:
    """Run the job body the way a job script does.

    The key is where the submitter leaves it, ``.clustrix_result_key`` in the
    job directory with mode 0600, and nowhere else: not in the environment.
    """
    key_file = directory / ".clustrix_result_key"
    key_file.write_text(key)
    key_file.chmod(0o600)
    env = {k: v for k, v in os.environ.items() if k != "CLUSTRIX_RESULT_KEY"}
    return subprocess.run(
        ["bash", "-c", _job_body(*venvs, directory=directory)],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
    )


def _boom():
    raise ValueError("the function raised")


def _read_the_key():
    """Stands in for a malicious dependency inside the job process."""
    return os.environ.get("CLUSTRIX_RESULT_KEY")


class TestGeneratedWorkerSignsWhatItWrites:
    def test_error_pkl_is_written_with_a_verifiable_signature(
        self, tmp_path, environments
    ):
        _write_function_data(tmp_path, _boom)
        result = _run_worker(tmp_path, environments, KEY)

        assert result.returncode != 0, result.stdout
        blob = (tmp_path / "error.pkl").read_bytes()
        tag = (tmp_path / "error.pkl.hmac").read_text()
        # No exception means the caller would accept it.
        verify_signed_payload(blob, tag, KEY, "worker")
        assert isinstance(dill.loads(blob)["exception"], ValueError)

    def test_result_pkl_is_written_with_a_verifiable_signature(
        self, tmp_path, environments
    ):
        _write_function_data(tmp_path, _read_the_key)
        result = _run_worker(tmp_path, environments, KEY)

        assert result.returncode == 0, result.stderr
        blob = (tmp_path / "result.pkl").read_bytes()
        verify_signed_payload(
            blob, (tmp_path / "result.pkl.hmac").read_text(), KEY, "worker"
        )

    def test_the_key_is_gone_from_the_environment_before_the_function_runs(
        self, tmp_path, environments
    ):
        """V5 on the SSH path: anything in the job could forge a result."""
        _write_function_data(tmp_path, _read_the_key)
        result = _run_worker(tmp_path, environments, KEY)

        assert result.returncode == 0, result.stderr
        blob = (tmp_path / "result.pkl").read_bytes()
        verify_signed_payload(
            blob, (tmp_path / "result.pkl.hmac").read_text(), KEY, "worker"
        )
        assert dill.loads(blob) is None, "the function could still read the key"

    def test_the_function_can_reach_the_key_by_no_route(self, tmp_path, environments):
        """R1: the function runs with no key in its environment, its globals
        or any file it can open -- and the result is still signed.

        Runs the whole job body the way a job script does: the key is in
        ``.clustrix_result_key`` in the job directory, as the submitter
        leaves it.
        """
        _write_function_data(
            tmp_path, _hunt_for_the_key, (hashlib.sha256(KEY.encode()).hexdigest(),)
        )
        result = _run_worker(tmp_path, environments, KEY)
        key_file = tmp_path / ".clustrix_result_key"

        assert result.returncode == 0, result.stdout + result.stderr
        blob = (tmp_path / "result.pkl").read_bytes()
        verify_signed_payload(
            blob, (tmp_path / "result.pkl.hmac").read_text(), KEY, "worker"
        )
        found = dill.loads(blob)
        print("routes the function found the key by:", found)
        assert found == [], f"the function could reach the key: {found}"
        assert not key_file.exists(), "the key file outlived the job"

    def test_a_failing_function_is_signed_without_holding_the_key(
        self, tmp_path, environments
    ):
        """error.pkl is signed by stage 3, after the function has exited."""
        _write_function_data(tmp_path, _boom)
        result = _run_worker(tmp_path, environments, KEY)

        assert result.returncode != 0, result.stdout
        blob = (tmp_path / "error.pkl").read_bytes()
        verify_signed_payload(
            blob, (tmp_path / "error.pkl.hmac").read_text(), KEY, "worker"
        )
        assert isinstance(dill.loads(blob)["exception"], ValueError)
        assert dill.loads(blob)["stage"] == "venv2_execute"

    def test_a_function_that_exits_leaves_its_status_and_nothing_signed(
        self, tmp_path, environments
    ):
        """A function that calls sys.exit writes no report; stage 3 must not
        invent one, and the script must end with the function's status."""
        _write_function_data(tmp_path, _exit_with_seven)
        result = _run_worker(tmp_path, environments, KEY)

        assert result.returncode == 7, result.stdout + result.stderr
        assert not (tmp_path / "result.pkl").exists()
        assert not (tmp_path / "error.pkl").exists()


def _exit_with_seven():
    sys.exit(7)


def _hunt_for_the_key(key_digest):
    """Every route by which code inside the job could read the signing key.

    Given only the key's SHA-256, so that the function's own bytes (which
    are in the job directory) do not contain the key and count as a find.
    """
    import __main__
    import glob as _glob
    import hashlib as _hashlib
    import re as _re

    def holds_key(text):
        return any(
            _hashlib.sha256(token.encode()).hexdigest() == key_digest
            for token in _re.findall(r"[0-9a-f]{64}", str(text))
        )

    found = []
    for name, value in os.environ.items():
        if holds_key(value):
            found.append(f"environment variable {name}")
    for name, value in vars(__main__).items():
        if isinstance(value, (str, bytes)) and holds_key(value):
            found.append(f"__main__.{name}")
    for path in _glob.glob(".*") + _glob.glob("*"):
        try:
            with open(path, errors="replace") as handle:
                if holds_key(handle.read()):
                    found.append(f"file {path}")
        except OSError:
            pass
    return found


# --------------------------------------------------------------------------
# V2 -- an unsigned result is refused
#
# Two tests here covered the cloud VM worker: that it signed its result, and
# that CloudJobManager._execute_job_on_cloud_instance verified the signature
# before unpickling. Both went with clustrix/executor_cloud.py, which was
# removed along with the cloud VM backends (issues #143-#146) -- no cloud job
# had ever been shown to run end to end.
#
# Neither guarantee is lost for the backends that remain:
#   * the worker signs what it writes -- TestGeneratedWorkerSignsWhatItWrites
#     above, which runs the real emitted program out of job_execution_lines
#     (the shared SLURM/SSH body) in a subprocess; and
#     tests/unit/test_hf_jobs.py, which asserts the HF Jobs worker computes
#     the same HMAC.
#   * the caller verifies before deserializing -- TestVerificationFailsClosed
#     above, which drives ClusterExecutor._verify_result_signature, and
#     TestErrorPayloadAuthentication for the error.pkl half.
#
# What survives here is the property about verify_signed_payload itself.
# --------------------------------------------------------------------------


class TestAnUnsignedResultIsRefused:
    def test_a_result_arriving_without_a_signature_is_refused(self):
        blob = dill.dumps({"answer": 42}, protocol=4)

        with pytest.raises(PayloadAuthenticationError, match="no signature"):
            verify_signed_payload(blob, "", KEY, "Job x")


# --------------------------------------------------------------------------
# V6 -- the serializer requirement is stated, not silently degraded
# --------------------------------------------------------------------------


class TestSerializerRequirementIsExplicit:
    def test_the_job_body_refuses_to_fall_back_to_stdlib_pickle(
        self, tmp_path, environments
    ):
        """Without dill or cloudpickle it used to reach pickle.loads(dill bytes)."""
        # A real serialization environment with neither serializer in it.
        bare = _virtualenv(
            tmp_path / "venv1_serialization", with_this_environments_packages=False
        )
        body = _job_body(bare, environments[1])
        assert "_argser = dill or cloudpickle or pickle" not in body

        job = tmp_path / "job"
        job.mkdir()
        _write_function_data(job, _read_the_key)
        result = _run_worker(job, (bare, environments[1]), KEY)

        assert result.returncode != 0
        assert "pip install dill" in result.stderr, result.stderr
        assert not (job / "result.pkl").exists()

    def test_two_venv_preamble_says_why_instead_of_using_pickle(self):
        script = _job_body(Path("/e/venv1"), Path("/e/venv2"))
        assert "_ser = pickle" not in script
        assert "pip install dill" in script


def test_signature_helper_refuses_every_unverifiable_case():
    payload = base64.b64encode(b"payload")
    verify_signed_payload(payload, _sign(payload), KEY, "x")

    for tag, key, match in (
        (_sign(payload), None, "No result-signing key"),
        (_sign(payload), "", "No result-signing key"),
        ("", KEY, "no signature"),
        ("   \n ", KEY, "no signature"),
        (_sign(payload)[:32], KEY, "integrity check"),
        (_sign(payload, OTHER_KEY), KEY, "integrity check"),
    ):
        with pytest.raises(PayloadAuthenticationError, match=match):
            verify_signed_payload(payload, tag, key, "x")
