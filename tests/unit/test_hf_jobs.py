"""Tests for the HuggingFace Jobs backend.

These exercise the parts that do not need the network: the bootstrap program
the container runs, the integrity check applied to results, the cost guard on
GPU flavors, and the payload contract. No mocks or stand-ins -- everything
here runs the real functions against real bytes.

What ``submit_job`` hands HuggingFace (environment and secrets, carried or
staged payload) is checked on real jobs by
tests/real_world/test_hf_jobs_submission_real.py, which skips without a
token because it costs money.
"""

import base64
import hashlib
import hmac

import dill
import pytest

from clustrix.config import ClusterConfig
from clustrix.hf_jobs import (
    DEFAULT_FLAVOR,
    ERROR_BEGIN,
    ERROR_END,
    RESULT_BEGIN,
    RESULT_END,
    MAX_RESULT_BYTES,
    HFJobsManager,
    _MISSING,
    _bootstrap_source,
    _open_file,
    _opened,
    _seal_file,
    _sealed,
    is_gpu_flavor,
)

#: Every flavor HuggingFace actually offers, from huggingface_hub.JobHardware.
ALL_FLAVORS = [
    "cpu-basic",
    "cpu-upgrade",
    "cpu-performance",
    "cpu-xl",
    "t4-small",
    "t4-medium",
    "l4x1",
    "l4x4",
    "l40sx1",
    "l40sx4",
    "l40sx8",
    "a10g-small",
    "a10g-large",
    "a10g-largex2",
    "a10g-largex4",
    "a100-large",
    "a100x4",
    "a100x8",
    "h200",
    "h200x2",
    "h200x4",
    "h200x8",
    "rtx-pro-6000",
    "rtx-pro-6000x2",
    "rtx-pro-6000x4",
    "rtx-pro-6000x8",
]
GPU_FLAVORS = [f for f in ALL_FLAVORS if is_gpu_flavor(f)]


def _manager(**overrides) -> HFJobsManager:
    config = ClusterConfig(cluster_type="huggingface", **overrides)
    return HFJobsManager(config)


def _emit(obj, key: str, begin: str, end: str):
    """Reproduce exactly what the container bootstrap prints."""
    raw = _sealed(key, dill.dumps(obj))
    return [
        begin,
        hmac.new(key.encode(), raw, hashlib.sha256).hexdigest(),
        base64.b64encode(raw).decode(),
        end,
    ]


class TestBootstrap:
    """The program that runs inside the container."""

    def test_bootstrap_is_valid_python(self):
        compile(_bootstrap_source(), "<bootstrap>", "exec")

    def test_bootstrap_survives_shell_embedding(self):
        """It is passed as `python -c "..."` inside a double-quoted shell word.

        A double quote would end that word early and a backslash or an
        unescaped `$` would be mangled by the shell, so none may appear.
        """
        src = _bootstrap_source()
        assert '"' not in src, "double quote would terminate the shell argument"
        assert "\\" not in src, "backslash would be consumed by the shell"
        assert "$" not in src, "dollar sign would be expanded by the shell"

    def test_bootstrap_reads_the_documented_payload_keys(self):
        """The bootstrap must unpack what serialize_function() produces.

        The unpacking is done by the function runner, which the bootstrap
        carries base64-encoded and runs in a process of its own.
        """
        from clustrix.hf_jobs import _function_runner_source

        runner = _function_runner_source()
        for key in ("function", "args", "kwargs"):
            assert f"p['{key}']" in runner
        assert "p.get('local_modules')" in runner
        encoded = base64.b64encode(runner.encode()).decode()
        assert encoded in _bootstrap_source()

    def test_bootstrap_signs_everything_it_emits(self):
        src = _bootstrap_source()
        assert "hmac.new(k,b,hashlib.sha256).hexdigest()" in src
        # Both the success and failure paths go through the signing helper.
        assert src.count("emit(") == 3  # one definition, two calls


class TestResultIntegrity:
    """A result recovered from a log stream is not trusted on sight."""

    def test_valid_result_round_trips(self):
        mgr = _manager()
        key = "a" * 64
        payload = {"answer": 42, "items": [1, 2, 3]}
        lines = _emit(payload, key, RESULT_BEGIN, RESULT_END)

        assert mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, key) == payload

    def test_tampered_payload_is_refused(self):
        """Changing the bytes without the key must not deserialize."""
        mgr = _manager()
        key = "a" * 64
        lines = _emit({"answer": 42}, key, RESULT_BEGIN, RESULT_END)
        # Substitute an attacker-chosen object, leaving the original tag.
        lines[2] = base64.b64encode(dill.dumps({"answer": "owned"})).decode()

        with pytest.raises(RuntimeError, match="integrity check"):
            mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, key)

    def test_wrong_key_is_refused(self):
        """A result signed with a different job's key must not be accepted."""
        mgr = _manager()
        lines = _emit({"answer": 42}, "b" * 64, RESULT_BEGIN, RESULT_END)

        with pytest.raises(RuntimeError, match="integrity check"):
            mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, "a" * 64)

    def test_absent_block_reports_missing(self):
        mgr = _manager()
        assert (
            mgr._decode_between(["nothing here"], RESULT_BEGIN, RESULT_END, "k")
            is _MISSING
        )

    def test_marker_without_payload_reports_missing(self):
        """A truncated log must not raise something unrelated."""
        mgr = _manager()
        assert (
            mgr._decode_between([RESULT_BEGIN], RESULT_BEGIN, RESULT_END, "k")
            is _MISSING
        )

    def test_a_function_returning_none_is_not_mistaken_for_a_missing_result(self):
        """None is a perfectly good return value.

        Using None as the "no block found" signal made every function that
        returned None fail with "produced no clustrix result marker".
        """
        mgr = _manager()
        key = "d" * 64
        lines = _emit(None, key, RESULT_BEGIN, RESULT_END)

        decoded = mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, key)
        assert decoded is None
        assert decoded is not _MISSING

    def test_stray_end_marker_in_user_output_does_not_truncate_the_block(self):
        """A function may print anything, including our own marker text."""
        mgr = _manager()
        key = "e" * 64
        lines = ["some output", RESULT_END, "more output"]
        lines += _emit({"ok": True}, key, RESULT_BEGIN, RESULT_END)

        assert mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, key) == {"ok": True}

    def test_truncated_base64_is_reported_as_transport_not_as_an_attack(self):
        """A cut-off log is a re-run, not a forgery. The message must say so."""
        mgr = _manager()
        key = "f" * 64
        lines = _emit({"answer": 42}, key, RESULT_BEGIN, RESULT_END)
        lines[2] = lines[2][:-5]  # truncate the payload

        with pytest.raises(RuntimeError, match="truncated or interleaved"):
            mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, key)

    def test_non_ascii_tag_is_a_mismatch_not_a_crash(self):
        """The tag comes off a log stream and may be anything at all."""
        mgr = _manager()
        key = "a" * 64
        lines = _emit({"answer": 42}, key, RESULT_BEGIN, RESULT_END)
        lines[1] = "\u00e9" * 64

        with pytest.raises(RuntimeError, match="integrity check"):
            mgr._decode_between(lines, RESULT_BEGIN, RESULT_END, key)

    def test_error_block_uses_the_same_protection(self):
        mgr = _manager()
        key = "c" * 64
        err = {"error": "boom", "traceback": "Traceback ..."}
        lines = _emit(err, key, ERROR_BEGIN, ERROR_END)

        assert mgr._decode_between(lines, ERROR_BEGIN, ERROR_END, key) == err

    def test_result_of_a_job_this_manager_did_not_submit_is_refused(self):
        """Without the per-job key there is nothing to verify against."""
        mgr = _manager(hf_token="x", hf_namespace="someone")
        with pytest.raises(RuntimeError, match="not submitted by this manager"):
            mgr.wait_for_result("a-job-id-we-never-saw")


class TestCostGuards:
    """GPU flavors bill real money, so selecting one is an explicit act."""

    @pytest.mark.parametrize("flavor", GPU_FLAVORS)
    def test_gpu_flavors_are_refused_by_default(self, flavor):
        mgr = _manager(hf_flavor=flavor)
        with pytest.raises(ValueError, match="GPU flavor"):
            mgr._flavor({})

    @pytest.mark.parametrize("flavor", GPU_FLAVORS)
    def test_gpu_flavors_are_allowed_with_explicit_opt_in(self, flavor):
        mgr = _manager(hf_flavor=flavor, hf_allow_gpu_flavors=True)
        assert mgr._flavor({}) == flavor

    def test_gpu_flavor_via_job_config_is_also_guarded(self):
        """The per-call override must not bypass the guard."""
        mgr = _manager()
        with pytest.raises(ValueError, match="GPU flavor"):
            mgr._flavor({"hf_flavor": "h200x8"})

    def test_an_unknown_flavor_is_treated_as_a_gpu_flavor(self):
        """The gate must fail closed when HuggingFace adds new hardware.

        A denylist of GPU names would wave through anything it had not heard
        of, which is the wrong way round for something that bills per second.
        """
        mgr = _manager()
        with pytest.raises(ValueError, match="GPU flavor"):
            mgr._flavor({"hf_flavor": "some-future-accelerator-x16"})

    @pytest.mark.parametrize("flavor", [f for f in ALL_FLAVORS if not is_gpu_flavor(f)])
    def test_cpu_flavors_need_no_opt_in(self, flavor):
        assert _manager(hf_flavor=flavor)._flavor({}) == flavor

    def test_default_flavor_is_a_cpu_flavor(self):
        assert _manager()._flavor({}) == DEFAULT_FLAVOR
        assert not is_gpu_flavor(DEFAULT_FLAVOR)


class TestImageSelection:
    """dill embeds CPython bytecode, so the container Python must match."""

    def test_default_image_tracks_the_local_interpreter(self):
        import sys

        expected = f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"
        assert _manager()._image() == expected

    def test_explicit_image_is_respected(self):
        assert _manager(hf_image="python:3.11-slim")._image() == "python:3.11-slim"


class TestPayload:
    # What submit_job hands run_job (the payload carried or staged, and
    # which secrets go with it) is checked on real jobs in
    # tests/real_world/test_hf_jobs_submission_real.py. It is built inside
    # submit_job and passed straight to the HuggingFace API, so there is
    # nothing to observe without one.

    def test_namespace_falls_back_to_username(self):
        assert _manager(hf_username="someone")._namespace() == "someone"

    def test_namespace_prefers_the_explicit_setting(self):
        mgr = _manager(hf_username="a-user", hf_namespace="an-org")
        assert mgr._namespace() == "an-org"


class TestAuthenticationErrors:
    def test_missing_token_says_what_to_set(self, monkeypatch, tmp_path):
        """With no token anywhere, the error must name every way to supply one.

        Isolated from the developer's own credentials: HF_TOKEN is cleared and
        HOME is redirected, or this passes or fails depending on whether
        whoever runs it happens to be logged in to HuggingFace.
        """
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))

        with pytest.raises(RuntimeError) as excinfo:
            _ = _manager().api

        message = str(excinfo.value)
        assert "hf_token" in message
        assert "HF_TOKEN" in message
        assert "hf auth login" in message

    def test_environment_variable_is_honoured(self, monkeypatch, tmp_path):
        """The error names HF_TOKEN, so following that advice must work.

        It previously read only the config field, so exporting HF_TOKEN --
        exactly what the message told you to do -- still failed.
        """
        monkeypatch.setenv("HF_TOKEN", "hf_from_the_environment")
        monkeypatch.setenv("HOME", str(tmp_path))

        assert _manager().api is not None

    def test_cli_login_token_is_honoured(self, monkeypatch, tmp_path):
        """`hf auth login` writes here; clustrix should not ask again."""
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("HF_HOME", raising=False)
        # expanduser("~") reads HOME on POSIX and USERPROFILE on Windows, so a
        # test that sets only HOME silently reads the real user's token there.
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        cache = tmp_path / ".cache" / "huggingface"
        cache.mkdir(parents=True)
        (cache / "token").write_text("hf_from_the_cli\n")

        assert _manager().api is not None

    def test_hf_home_relocates_the_token(self, monkeypatch, tmp_path):
        """HF_HOME moves the whole directory; the token moves with it."""
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path / "empty"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "empty"))
        elsewhere = tmp_path / "scratch" / "hf"
        elsewhere.mkdir(parents=True)
        (elsewhere / "token").write_text("hf_from_hf_home\n")
        monkeypatch.setenv("HF_HOME", str(elsewhere))

        assert _manager().api is not None

    @pytest.mark.parametrize(
        "variable, value, token_file",
        [
            ("HF_TOKEN_PATH", "{0}/secrets/hf.txt", "secrets/hf.txt"),
            ("HF_TOKEN_PATH", "~/hf.txt", "hf.txt"),
            ("HF_HOME", "~/hf", "hf/token"),
            ("XDG_CACHE_HOME", "{0}/cache", "cache/huggingface/token"),
        ],
    )
    def test_the_token_is_where_huggingface_hub_looks(
        self, monkeypatch, tmp_path, variable, value, token_file
    ):
        """clustrix read ``HF_HOME`` alone, unexpanded: a token that
        ``huggingface_hub`` found was "No HuggingFace token configured"."""
        for name in ("HF_TOKEN", "HF_TOKEN_PATH", "HF_HOME", "XDG_CACHE_HOME"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv(variable, value.format(tmp_path))
        (tmp_path / token_file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / token_file).write_text("hf_placeholder\n")

        assert _manager().api.token == "hf_placeholder"

    def test_config_field_wins_over_the_environment(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HF_TOKEN", "hf_from_the_environment")
        monkeypatch.setenv("HOME", str(tmp_path))

        manager = _manager(hf_token="hf_from_the_config")
        assert manager.api.token == "hf_from_the_config"


class TestAFunctionRaisingIsNotAJobFailure:
    """A raised exception is an ordinary outcome, not a broken job.

    The container reported the exception faithfully and then re-raised, so the
    process exited non-zero, Hugging Face marked the job ERROR, and the account
    owner got a "status changed to ERROR" email -- for a Python function doing
    exactly what it was written to do. Only a failure to *report* is a job
    failure.

    These run the real bootstrap in a subprocess. The pip step is satisfied
    from the local environment, so no network is needed.
    """

    @staticmethod
    def _run_bootstrap(func, args):
        import base64
        import os
        import subprocess
        import sys

        import dill

        from clustrix.hf_jobs import _bootstrap_source

        payload = dill.dumps(
            {
                "function": dill.dumps(func, recurse=True),
                "args": dill.dumps(args),
                "kwargs": dill.dumps({}),
            },
            protocol=4,
        )
        env = dict(
            os.environ,
            CLUSTRIX_PAYLOAD=base64.b64encode(payload).decode(),
            CLUSTRIX_HMAC_KEY="0" * 64,
            CLUSTRIX_PACKAGES="",
        )
        return subprocess.run(
            [sys.executable, "-c", _bootstrap_source()],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_the_container_exits_cleanly_when_the_function_raises(self):
        def explode(x):
            raise ValueError(f"boom {x}")

        result = self._run_bootstrap(explode, (7,))
        assert result.returncode == 0, result.stderr[-500:]

    def test_the_error_is_still_reported(self):
        """Exiting cleanly must not mean exiting quietly."""
        from clustrix.hf_jobs import ERROR_BEGIN, ERROR_END

        def explode(x):
            raise ValueError(f"boom {x}")

        result = self._run_bootstrap(explode, (7,))
        assert ERROR_BEGIN in result.stdout and ERROR_END in result.stdout

    def test_the_traceback_stays_in_the_job_log(self):
        """Whoever opens the job page should still see what went wrong."""

        def explode(x):
            raise ValueError(f"boom {x}")

        result = self._run_bootstrap(explode, (7,))
        assert "ValueError: boom 7" in result.stdout + result.stderr

    def test_a_successful_function_still_emits_a_result(self):
        from clustrix.hf_jobs import RESULT_BEGIN

        def double(x):
            return x * 2

        result = self._run_bootstrap(double, (21,))
        assert result.returncode == 0
        assert RESULT_BEGIN in result.stdout


#: The key the bootstrap runs below are given, and the manager decodes with.
BOOTSTRAP_KEY = "0" * 64


def _run_real_bootstrap(func_data, extra_env=None, cwd="/", folder=None):
    """Run the shipped bootstrap on the payload ``submit_job`` would send.

    ``folder`` stands where the job's bucket folder is mounted; without one
    the job prints its result.

    ``cwd`` is ``/`` so nothing in this checkout is importable from the
    working directory. The pip step is satisfied from the local environment.
    """
    import os
    import subprocess
    import sys

    from clustrix.hf_jobs import _job_payload

    env = dict(
        os.environ,
        CLUSTRIX_PAYLOAD=base64.b64encode(_job_payload(func_data)).decode(),
        CLUSTRIX_HMAC_KEY=BOOTSTRAP_KEY,
        CLUSTRIX_PACKAGES="",
    )
    env.update(extra_env or {})
    mount = [str(folder)] if folder else []
    return subprocess.run(
        [sys.executable, "-c", _bootstrap_source(*mount)],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
    )


def _decoded_result(completed):
    """What the caller would accept from that run's log, verified."""
    lines = completed.stdout.splitlines()
    result = _manager()._decode_between(lines, RESULT_BEGIN, RESULT_END, BOOTSTRAP_KEY)
    assert result is not _MISSING, completed.stdout[-2000:] + completed.stderr[-2000:]
    return result


def _hunt_for_the_hf_key(key_digest):
    """Every route by which the function could read the bootstrap's key.

    Given only the key's SHA-256, so its own bytes do not count as a find.
    On Linux this includes the parent process's ``/proc`` entries, where an
    environment variable that was ``pop``-ped is still in the original
    environment block.
    """
    import __main__
    import gc
    import hashlib as _hashlib
    import os as _os
    import re as _re

    def holds_key(text):
        return any(
            _hashlib.sha256(token.encode()).hexdigest() == key_digest
            for token in _re.findall(r"[0-9a-f]{64}", str(text))
        )

    found = []
    for name, value in _os.environ.items():
        if holds_key(value):
            found.append(f"environment variable {name}")
    for name, value in vars(__main__).items():
        if isinstance(value, (str, bytes)) and holds_key(value):
            found.append(f"__main__.{name}")
    for obj in gc.get_objects():
        if isinstance(obj, dict):
            for value in list(obj.values()):
                if isinstance(value, bytes) and len(value) == 64 and holds_key(value):
                    found.append("a bytes object in this process")
    for entry in ("environ", "cmdline"):
        try:
            with open(f"/proc/{_os.getppid()}/{entry}", "rb") as handle:
                if holds_key(handle.read().replace(b"\0", b" ").decode("latin-1")):
                    found.append(f"/proc/<parent>/{entry}")
        except OSError:
            pass
    return sorted(set(found))


class TestTheFunctionCannotReachTheKey:
    """R1 on HuggingFace: the function used to run in the bootstrap's own
    process, whose global ``k`` was the key, so it could sign a forged
    result that the caller would then unpickle."""

    def test_no_route_to_the_key_and_the_result_is_still_signed(self):
        from clustrix.utils import serialize_function

        digest = hashlib.sha256(BOOTSTRAP_KEY.encode()).hexdigest()
        completed = _run_real_bootstrap(
            serialize_function(_hunt_for_the_hf_key, (digest,), {})
        )
        assert completed.returncode == 0, completed.stderr[-2000:]
        found = _decoded_result(completed)
        print("routes the function found the key by:", found)
        assert found == [], f"the function could reach the key: {found}"

    def test_a_function_that_raises_is_still_reported_and_signed(self):
        from clustrix.utils import serialize_function

        def explode():
            raise KeyError("signed anyway")

        completed = _run_real_bootstrap(serialize_function(explode, (), {}))
        assert completed.returncode == 0, completed.stderr[-2000:]
        error = _manager()._decode_between(
            completed.stdout.splitlines(), ERROR_BEGIN, ERROR_END, BOOTSTRAP_KEY
        )
        assert isinstance(error["exception"], KeyError)

    def test_a_function_that_exits_is_reported_not_lost(self):
        """A function that calls sys.exit used to take the bootstrap with it,
        leaving no block at all; now the process that holds the key says how
        the function's process ended."""
        from clustrix.utils import serialize_function

        def leave():
            import sys as _sys

            _sys.exit(3)

        completed = _run_real_bootstrap(serialize_function(leave, (), {}))
        error = _manager()._decode_between(
            completed.stdout.splitlines(), ERROR_BEGIN, ERROR_END, BOOTSTRAP_KEY
        )
        assert error is not _MISSING, completed.stdout + completed.stderr
        assert "status 3" in error["error"]
        assert completed.returncode == 3


class TestTheLogDoesNotShowTheResult:
    """Every member of an organization can read its jobs' logs, and the
    result was printed there as base64 of a pickle."""

    def test_neither_a_result_nor_an_error_can_be_read_without_the_key(self):
        from clustrix.utils import serialize_function

        def answer():
            return "the-private-answer"

        def refuse():
            raise ValueError("the-private-answer")

        for function, begin, end in (
            (answer, RESULT_BEGIN, RESULT_END),
            (refuse, ERROR_BEGIN, ERROR_END),
        ):
            completed = _run_real_bootstrap(serialize_function(function, (), {}))
            lines = completed.stdout.splitlines()
            block = lines[lines.index(begin) + 2 : lines.index(end)]
            raw = base64.b64decode("".join(block))
            assert b"the-private-answer" not in raw
            assert b"the-private-answer" in _opened(BOOTSTRAP_KEY, raw)
            with pytest.raises(Exception):
                dill.loads(raw)

    def test_the_same_bytes_never_seal_alike(self):
        """Equal results of two calls must not be recognizable as equal."""
        assert _sealed("a" * 64, b"same") != _sealed("a" * 64, b"same")
        assert _opened("a" * 64, _sealed("a" * 64, b"same")) == b"same"


class TestPackages:
    def test_one_written_with_spaces_is_installed_not_dropped(self, tmp_path):
        """``numpy >= 2`` was left out without a word. Run through the shipped
        program, with pip replaced on the path of the interpreter it starts."""
        import json

        from clustrix.utils import serialize_function

        manager = _manager(replicate_local_environment=False)
        packages = manager._extra_packages(
            {"cluster_packages": ["numpy >= 2", {"package": "a ; python_version>'3'"}]}
        )
        assert packages[-2:] == ["numpy >= 2", "a ; python_version>'3'"]
        (tmp_path / "pip.py").write_text(
            "import json, sys\n"
            f"json.dump(sys.argv[1:], open({str(tmp_path / 'asked')!r}, 'w'))\n"
        )
        _run_real_bootstrap(
            serialize_function(len, ("abc",), {}),
            extra_env={
                "CLUSTRIX_PACKAGES": "\n".join(packages),
                "PYTHONPATH": str(tmp_path),
            },
        )
        asked = json.loads((tmp_path / "asked").read_text())
        assert asked[-2:] == ["numpy >= 2", "a ; python_version>'3'"]
        assert "" not in asked

    @pytest.mark.parametrize(
        "cell",
        [
            "import numpy as np\ndef total(n):\n    return int(np.arange(n).sum())",
            "def total(n):\n    import numpy\n    return int(numpy.arange(n).sum())",
        ],
    )
    def test_with_replication_off_what_a_notebook_function_imports_is_installed(
        self, cell
    ):
        """Only the serializers were, so numpy was missing in the container."""
        import importlib.metadata

        from IPython.core.interactiveshell import InteractiveShell
        from traitlets.config import Config

        from clustrix.utils import job_requirements, serialize_function

        # No history: its open SQLite file cannot be deleted on Windows.
        quiet = Config()
        quiet.HistoryManager.enabled = False
        shell = InteractiveShell(config=quiet)
        assert shell.run_cell(cell).success
        payload = serialize_function(shell.user_ns["total"], (4,), {})
        manager = _manager()  # HuggingFace, and nobody said to mirror
        packages = manager._extra_packages(
            {}, job_requirements(manager.config, payload)
        )
        print(packages)
        assert f"numpy=={importlib.metadata.version('numpy')}" in packages
        assert {p.split("==")[0] for p in packages} == {"numpy", "dill", "cloudpickle"}
        assert _decoded_result(_run_real_bootstrap(payload)) == 6
        leaner = _manager(excluded_packages=["NumPy", "dill"])
        packages = leaner._extra_packages({}, job_requirements(leaner.config, payload))
        assert {p.split("==")[0] for p in packages} == {"dill", "cloudpickle"}


class TestTheJobsFolder:
    """Results and large arguments go through the job's own bucket folder."""

    @pytest.fixture(autouse=True)
    def _small_pieces(self, monkeypatch):
        monkeypatch.setattr("clustrix.hf_jobs._PIECE", 1000)

    @pytest.mark.parametrize("size", [0, 1, 700, 999, 1000, 1001, 25_000])
    def test_what_is_sealed_opens(self, tmp_path, size):
        import os

        data = os.urandom(size)
        _seal_file("k" * 64, "result", data, str(tmp_path / "file"))
        sealed = (tmp_path / "file").read_bytes()
        assert _open_file("k" * 64, "result", str(tmp_path / "file")) == data
        assert size < 50 or data[:50] not in sealed

    @pytest.mark.parametrize(
        "change",
        [
            lambda b, step: b[:step],  # a whole piece missing from the end
            lambda b, step: b[step:],  # and from the start
            lambda b, step: b[step : 2 * step] + b[:step] + b[2 * step :],
            lambda b, step: b + b[-step:],
            lambda b, step: b[:-1],
            lambda b, step: b"",
            lambda b, step: b[:100] + bytes([b[100] ^ 1]) + b[101:],
        ],
    )
    def test_a_changed_file_is_refused(self, tmp_path, change):
        from cryptography.exceptions import InvalidTag

        from clustrix.hf_jobs import _SEAL_OVERHEAD

        path = tmp_path / "file"
        _seal_file("k" * 64, "result", b"x" * 3000, str(path))
        path.write_bytes(change(path.read_bytes(), 1000 + _SEAL_OVERHEAD))
        with pytest.raises(InvalidTag):
            _open_file("k" * 64, "result", str(path))

    @pytest.mark.parametrize("key, name", [("j" * 64, "result"), ("k" * 64, "error")])
    def test_another_jobs_file_or_another_file_is_refused(self, tmp_path, key, name):
        from cryptography.exceptions import InvalidTag

        _seal_file("k" * 64, "result", b"x", str(tmp_path / "file"))
        with pytest.raises(InvalidTag):
            _open_file(key, name, str(tmp_path / "file"))

    def test_a_result_of_any_size_is_written_there_and_not_printed(self, tmp_path):
        from clustrix.utils import serialize_function

        def make(count):
            print("printed by the function")
            return b"x" * count

        completed = _run_real_bootstrap(
            serialize_function(make, (MAX_RESULT_BYTES + 5,), {}), folder=tmp_path
        )
        assert completed.returncode == 0, completed.stderr[-2000:]
        assert [p.name for p in tmp_path.iterdir()] == ["result"]
        data = _open_file(BOOTSTRAP_KEY, "result", str(tmp_path / "result"))
        assert len(dill.loads(data)) == MAX_RESULT_BYTES + 5
        assert completed.stdout.strip() == "printed by the function"

    def test_an_exception_is_written_there(self, tmp_path):
        from clustrix.utils import serialize_function

        def refuse():
            raise KeyError("the-private-answer")

        _run_real_bootstrap(serialize_function(refuse, (), {}), folder=tmp_path)
        data = _open_file(BOOTSTRAP_KEY, "error", str(tmp_path / "error"))
        assert isinstance(dill.loads(data)["exception"], KeyError)

    def test_arguments_too_large_for_a_secret_are_read_from_it(self, tmp_path):
        from clustrix.hf_jobs import _job_payload
        from clustrix.utils import serialize_function

        payload = _job_payload(serialize_function(len, (b"x" * 300_000,), {}))
        _seal_file(BOOTSTRAP_KEY, "payload", payload, str(tmp_path / "payload"))
        completed = _run_real_bootstrap(
            serialize_function(len, (b"",), {}),
            extra_env={"CLUSTRIX_PAYLOAD": ""},
            folder=tmp_path,
        )
        assert completed.returncode == 0, completed.stderr[-2000:]
        data = _open_file(BOOTSTRAP_KEY, "result", str(tmp_path / "result"))
        assert dill.loads(data) == 300_000

    def test_a_folder_that_cannot_be_written_leaves_the_log(self, tmp_path):
        import os

        from clustrix.utils import serialize_function

        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("needs a directory its owner cannot write to")
        tmp_path.chmod(0o500)
        try:
            completed = _run_real_bootstrap(
                serialize_function(len, ("abc",), {}), folder=tmp_path
            )
        finally:
            tmp_path.chmod(0o700)
        assert _decoded_result(completed) == 3


class TestAResultTheLogCannotHold:
    """HuggingFace keeps no log at all for a job that wrote too much of it:
    an 11 MB result came back as "produced no clustrix result marker" from a
    job marked COMPLETED."""

    @staticmethod
    def _run(size):
        from clustrix.utils import serialize_function

        def make(count):
            return b"x" * count

        return _run_real_bootstrap(serialize_function(make, (size,), {}))

    def test_it_is_reported_with_its_size_and_what_to_do(self):
        completed = self._run(MAX_RESULT_BYTES + 1)
        error = _manager()._decode_between(
            completed.stdout.splitlines(), ERROR_BEGIN, ERROR_END, BOOTSTRAP_KEY
        )
        print(error["error"])
        assert "8.0 MB" in error["error"]
        assert "write it" in error["error"]
        assert len(completed.stdout) < 10_000

    def test_so_is_an_exception(self):
        from clustrix.utils import serialize_function

        def refuse(count):
            error = ValueError("the message")
            error.details = b"x" * count
            raise error

        completed = _run_real_bootstrap(
            serialize_function(refuse, (MAX_RESULT_BYTES + 1,), {})
        )
        error = _manager()._decode_between(
            completed.stdout.splitlines(), ERROR_BEGIN, ERROR_END, BOOTSTRAP_KEY
        )
        assert "an exception too large to return" in error["error"]
        assert "ValueError: the message" in completed.stderr
        assert len(completed.stdout) < 10_000

    def test_output_left_without_a_newline_does_not_hide_the_result(self):
        from clustrix.utils import serialize_function

        def job():
            print("no newline", end="")
            return 7

        assert (
            _decoded_result(_run_real_bootstrap(serialize_function(job, (), {}))) == 7
        )

    def test_one_below_the_limit_is_returned(self):
        size = MAX_RESULT_BYTES - 1000
        assert len(_decoded_result(self._run(size))) == size


def _imports_a_local_module_in_the_body(x):
    from lazypkg.deep import nine_times

    return nine_times(x)


class TestLocalModulesTravelToHuggingFace:
    """C8: ``serialize_function`` sends the project modules a function
    imports inside its body as a payload of its own; the HF backend dropped
    it, so such a function failed with ModuleNotFoundError there only."""

    def test_a_lazily_imported_project_module_is_importable_in_the_job(self):
        import pathlib
        import sys

        from clustrix.utils import serialize_function

        project = str(pathlib.Path(__file__).parent / "localproject")
        sys.path.insert(0, project)
        try:
            data = serialize_function(_imports_a_local_module_in_the_body, (2,), {})
        finally:
            sys.path.remove(project)
        assert data["local_modules"], "nothing to ship: the test is not testing"

        completed = _run_real_bootstrap(data)
        assert "No module named 'lazypkg'" not in completed.stderr, completed.stderr
        assert _decoded_result(completed) == 18


class _JobsAPI:
    """A real HTTP server answering the Jobs API's cancel and delete calls.

    ``cancel_status`` is what the next cancel gets; every request is
    recorded. The client is a real ``HfApi`` pointed at it, so the request,
    the status handling and the exception are huggingface_hub's own.
    """

    def __init__(self):
        import http.server
        import threading

        self.cancel_status = 503
        self.requests = []
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                api.requests.append(("POST", self.path))
                status = api.cancel_status if self.path.endswith("/cancel") else 200
                body = b"{}"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def jobs_api():
    api = _JobsAPI()
    try:
        yield api
    finally:
        api.close()


def _serve(status, body):
    """A real HTTP server answering every request with ``body`` as JSON, or
    with an empty log for a request for one."""
    import http.server
    import json
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            is_log = "/logs" in self.path
            # A token that is no good is refused here too.
            is_known = self.path == "/api/whoami-v2" and status != 401
            answer = {"name": "me", "type": "user"} if is_known else body
            sent = b"" if is_log else json.dumps(answer).encode()
            self.send_response(200 if is_log or is_known else status)
            kind = "text/event-stream" if is_log else "application/json"
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(sent)))
            self.end_headers()
            self.wfile.write(sent)

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class TestAFailureSaysWhatToDo:
    """The client is a real ``HfApi``; only the address it calls is local."""

    @pytest.mark.parametrize(
        "status, said, advice",
        [
            # huggingface_hub's words: the token is refused when it is asked
            # whose it is, before anything is submitted.
            (401, "Invalid user token", "expired or revoked"),
            (402, "the balance is too low", "an-org, which has no credit"),
            (403, "Forbidden", "may not start jobs in an-org"),
        ],
    )
    def test_a_refused_submission(self, status, said, advice):
        from huggingface_hub import HfApi
        from huggingface_hub.errors import HfHubHTTPError

        from clustrix.utils import serialize_function

        server = _serve(status, {"error": said})
        try:
            manager = _manager(hf_namespace="an-org", hf_token="example-token")
            url = f"http://127.0.0.1:{server.server_address[1]}"
            manager._api = HfApi(endpoint=url, token="example-token")
            with pytest.raises(HfHubHTTPError) as refused:
                manager.submit_job(serialize_function(len, ("abc",), {}), {})
        finally:
            server.shutdown()
            server.server_close()
        print(refused.value)
        assert said in str(refused.value)
        assert advice in str(refused.value)

    def test_a_job_huggingface_stopped(self, monkeypatch):
        """Its own reason is passed on, with the settings that change it."""
        from huggingface_hub import HfApi

        monkeypatch.setattr("clustrix.hf_jobs.LOG_FETCH_DELAY_SECONDS", 0)
        job = {
            "id": "6b0ba8256c5d61fff18ea793",
            "createdAt": "2026-12-31T00:00:00.000Z",
            "owner": {"id": "1", "name": "an-org", "type": "org"},
            "status": {"stage": "ERROR", "message": "the reason it gives"},
        }
        server = _serve(200, job)
        try:
            manager = _manager(hf_namespace="an-org")
            url = f"http://127.0.0.1:{server.server_address[1]}"
            manager._api = HfApi(endpoint=url, token="example-token")
            manager.track(job["id"], "k" * 64)
            with pytest.raises(RuntimeError) as stopped:
                manager.wait_for_result(job["id"])
        finally:
            server.shutdown()
            server.server_close()
        print(stopped.value)
        assert "ERROR: the reason it gives" in str(stopped.value)
        assert "hf_timeout" in str(stopped.value)

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGKILL"), reason="POSIX")
    def test_a_function_killed_for_memory(self):
        from clustrix.utils import serialize_function

        def killed():
            import os
            import signal

            os.kill(os.getpid(), signal.SIGKILL)

        completed = _run_real_bootstrap(serialize_function(killed, (), {}))
        error = _manager()._decode_between(
            completed.stdout.splitlines(), ERROR_BEGIN, ERROR_END, BOOTSTRAP_KEY
        )
        assert "out of memory" in error["error"], error


class TestAFailedCancelKeepsTheJob:
    """R8: a job whose cancel failed was dropped from the manager, so it
    could be neither cancelled again nor have its result verified, while it
    may still be running and billing."""

    def _tracked_manager(self, jobs_api):
        from huggingface_hub import HfApi

        manager = _manager(hf_namespace="tester")
        manager._api = HfApi(endpoint=jobs_api.url, token="fake-token")
        manager._jobs["job-1"] = {"hmac_key": "k" * 64, "folder": None}
        return manager

    def test_a_refused_cancel_keeps_the_job_and_its_key(self, jobs_api):
        manager = self._tracked_manager(jobs_api)

        assert manager.cancel_job("job-1") is False

        print(jobs_api.requests)
        assert ("POST", "/api/jobs/tester/job-1/cancel") in jobs_api.requests
        assert manager._jobs["job-1"]["hmac_key"] == "k" * 64

    def test_the_cancel_can_be_retried_and_then_forgets_the_job(self, jobs_api):
        manager = self._tracked_manager(jobs_api)
        assert manager.cancel_job("job-1") is False

        jobs_api.cancel_status = 200
        assert manager.cancel_job("job-1") is True
        assert "job-1" not in manager._jobs


def test_every_stage_huggingface_hub_defines_has_a_status():
    """Read off the installed ``huggingface_hub``, not a list copied here.

    ``SCHEDULING`` was missing, and a real job just submitted reported
    ``unknown`` (seen on a ``cpu-basic`` job in ``contextlab``).
    """
    from huggingface_hub._jobs_api import JobStage

    from clustrix.hf_jobs import stage_status

    mapped = {stage.value: stage_status(str(stage.value).upper()) for stage in JobStage}
    print(mapped)
    assert "unknown" not in mapped.values()
    assert mapped["SCHEDULING"] == "queued" and mapped["RUNNING"] == "running"
    assert mapped["COMPLETED"] == "completed" and mapped["CANCELED"] == "failed"
