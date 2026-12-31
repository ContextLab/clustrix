"""The evidence scripts name no host and no account in what they print.

``scripts/evidence_redaction.py`` is loaded from its file, as the scripts load
it, and fed lines shaped exactly like the ones in
``docs/evidence/usecase-matrix.txt`` -- with made-up names.
"""

import importlib.util
import io
import os
import select
import socket
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "evidence_redaction.py"


#: The module, loaded once: each load would ask getfqdn() again, a
#: reverse-DNS query that takes ~30 s where it times out (macOS CI runners).
_LOADED = {}


@pytest.fixture
def redaction():
    if "module" not in _LOADED:
        spec = importlib.util.spec_from_file_location("evidence_redaction", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _LOADED["module"] = module
    module = _LOADED["module"]
    module.WRITTEN.clear()  # its only state: what install()'s streams kept
    return module


def _slurm(redaction):
    redact = redaction.Redactor()
    redact.target(
        "SLURM cluster",
        host="login.hpc.example.edu",
        username="u123abc",
        remote_work_dir="/shared-fs/scratch/u123abc/clustrix_usecases",
    )
    return redact


def test_the_cluster_its_nodes_and_this_machine_get_labels(redaction):
    redact = _slurm(redaction)
    here = socket.gethostname()
    redact.name("laptop-7.vpn.example.edu", "local")
    text = (
        f"caller: laptop-7.vpn.example.edu · {here}\n"
        "submitting to login.hpc.example.edu\n"
        "[('n01.hpc.example.edu', 1), ('gpu-a.hpc.example.edu', 2), "
        "('n01.hpc.example.edu', 3)]\n"
    )
    out = redact(text)
    print(out)
    assert out == (
        "caller: local · local\n"
        "submitting to SLURM cluster\n"
        "[('SLURM cluster host', 1), ('SLURM cluster host', 2), "
        "('SLURM cluster host', 3)]\n"
    )


def test_the_username_home_and_work_dir_are_replaced(redaction):
    redact = _slurm(redaction)
    out = redact(
        "remote_work_dir='/shared-fs/scratch/u123abc/clustrix_usecases',\n"
        "username='u123abc',\n"
        "python 3.12.16 at /shared-fs/scratch/u123abc/clustrix_usecases/envs/k/"
        "venv2_execution/bin/python\n"
        "python 3.12.16 at /home/u123abc/.clustrix/usecases/envs/k/bin/python\n"
        "/rc/home/u/u123abc/x and id_ed25519_clustrix_u123abc_test_gpu\n"
    )
    print(out)
    assert "u123abc" not in out and "shared-fs" not in out
    assert "remote_work_dir='<remote_work_dir>'," in out
    assert "username='<user>'," in out
    assert "at <remote_work_dir>/envs/k/venv2_execution/bin/python" in out
    assert "at ~/.clustrix/usecases/envs/k/bin/python" in out
    assert "~/x and id_ed25519_clustrix_<user>_test_gpu" in out


def test_an_unrelated_name_is_left_alone(redaction):
    redact = _slurm(redaction)
    text = "huggingface.co and j-org-6b0a1d pid=1 and example.org"
    assert redact(text) == text


def test_install_redacts_stdout_and_stderr(redaction, monkeypatch):
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    redaction.install(_slurm(redaction))
    print("worker: n07.hpc.example.edu as u123abc")
    print("Traceback: /home/u123abc/x.py", file=sys.stderr)
    assert out.getvalue() == "worker: SLURM cluster host as <user>\n"
    assert err.getvalue() == "Traceback: ~/x.py\n"


def test_this_machines_username_is_replaced_outside_the_home_too(redaction):
    import getpass

    me = getpass.getuser()
    out = redaction.Redactor()(f"at /private/tmp/x-Users-{me}-project/venv/bin/python")
    assert me not in out
    assert out == "at /private/tmp/x-Users-<user>-project/venv/bin/python"


def test_case_is_ignored(redaction):
    redact = _slurm(redaction)
    out = redact("LOGIN.HPC.EXAMPLE.EDU and N09.Hpc.Example.Edu as U123ABC")
    assert out == "SLURM cluster and SLURM cluster host as <user>"


def test_every_address_of_the_host_gets_its_label(redaction):
    redact = redaction.Redactor()
    addresses = redaction.addresses_of("localhost")
    print("localhost resolves to", addresses)
    assert "127.0.0.1" in addresses
    redact.target("ssh GPU host", host="localhost")
    assert redact("connect to 127.0.0.1 port 22") == "connect to ssh GPU host port 22"


def test_worker_hosts_get_neutral_names_by_comparison(redaction):
    """Nothing is learned from what a worker reports; equal stays equal."""
    names = redaction.neutral_hosts(["c042", "here", "c043", "c042"], "here")
    assert names == {
        "c042": "worker host 1",
        "here": "the caller",
        "c043": "worker host 2",
    }


def test_the_scripts_do_not_print_where_a_worker_ran(usecases):
    """The loop cases' answers are printed with neutral hosts."""
    rows = [("a", "c042", 7, "0"), ("b", "c043", 8, "1"), ("c", "c042", 7, "0")]
    neutral = usecases.WITH_NEUTRAL_HOSTS["gpu_loop"](rows)
    assert neutral == [
        ("a", "worker host 1", 7, "0"),
        ("b", "worker host 2", 8, "1"),
        ("c", "worker host 1", 7, "0"),
    ]
    totals, ran_in = usecases.WITH_NEUTRAL_HOSTS["loop_divided"](
        ([1, 2], [("c042", 1), ("c042", 2)])
    )
    assert totals == [1, 2] and ran_in == [("worker host 1", 1), ("worker host 1", 2)]


def test_the_nodelist_is_not_reported():
    """SLURM_JOB_NODELIST is a compressed list (n[01-04]) no rule could undo."""
    for script in ("collect_execution_evidence.py", "verify_cluster_usecases.py"):
        text = (SCRIPT.parent / script).read_text(encoding="utf-8")
        assert "SLURM_JOB_NODELIST" not in text, script


def test_a_job_error_is_summarised_from_its_fields(redaction):
    """Only the job id and outcome; never the message or the scheduler log."""
    from clustrix.executor_scheduler_status import JobFailedError

    error = JobFailedError(
        "42",
        "failed",
        " (exit code 1 on Node07)",
        "/scratch/x/job_42",
        "login.hpc.example.edu",
        "slurmstepd: error: *** JOB 42 ON Node07 CANCELLED ***\n"
        "srun: error: launch failed on node gpu-a\n",
    )
    print(str(error))
    assert redaction.error_summary(error) == "JobFailedError: job 42 failed"
    assert redaction.error_summary(ValueError("on node gpu-a")) == "ValueError"


def test_this_machines_domain_is_rewritten_and_checked(redaction):
    import socket

    fqdn = redaction._this_hosts_fqdn()
    redact = redaction.Redactor()
    domain = fqdn.split(".", 1)[1] if "." in fqdn else ""
    if "." not in domain:
        # Redactor.domain ignores a one-label domain such as macOS's mDNS
        # "local" (GitHub's macOS runners are "<name>.local"): rewriting that
        # word everywhere would mangle ordinary text, and it names no site.
        pytest.skip(f"this machine has no multi-label domain to check ({fqdn!r})")
    out = redact(f"sibling.{domain} and {domain}")
    print(out)
    assert domain.lower() not in out.lower()
    assert domain.lower() in redact.raw
    assert out == "local host and <domain>"
    # A cluster in the same domain names its siblings after itself.
    redact.target("SLURM cluster", host=f"login.{domain}")
    assert redact(f"n7.{domain}") == "SLURM cluster host"


def test_the_backstop_writes_a_clean_output(redaction, tmp_path, monkeypatch):
    redact = redaction.Redactor()
    redact.target("SLURM cluster", host="secret-host.example.edu")
    evidence = tmp_path / "evidence.txt"
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    redaction.install(redact)
    print("submitting to Secret-Host.example.edu")
    assert redaction.write_if_clean(redact, str(evidence)) == 0
    assert evidence.read_text() == "submitting to SLURM cluster\n"


@pytest.fixture
def usecases():
    """The real verification script, loaded as a module."""
    spec = importlib.util.spec_from_file_location(
        "verify_cluster_usecases", SCRIPT.parent / "verify_cluster_usecases.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _printing_to_a_buffer(module, monkeypatch):
    """Inside the test body: pytest re-points the streams between phases."""
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buffer)
    monkeypatch.setattr(sys, "stderr", buffer)
    sys.modules["evidence_redaction"].install(module.REDACT)
    return buffer


def test_an_unresolvable_host_is_not_printed(usecases, monkeypatch):
    module = usecases
    buffer = _printing_to_a_buffer(module, monkeypatch)
    monkeypatch.setenv("CLUSTRIX_TEST_SLURM_HOST", "secret-login.invalid")
    monkeypatch.setenv("CLUSTRIX_TEST_USERNAME", "u123abc")
    summary = module.run_target("slurm-1", ["provenance"])
    out = buffer.getvalue()
    sys.__stdout__.write(out)
    assert summary["status"] == "skipped"
    assert "does not resolve" in out
    assert "secret-login" not in out.lower()


def test_a_missing_key_file_is_named_only_by_its_variable(usecases, monkeypatch):
    module = usecases
    buffer = _printing_to_a_buffer(module, monkeypatch)
    monkeypatch.setenv("CLUSTRIX_TEST_SSH_HOST", "localhost")
    monkeypatch.setenv("CLUSTRIX_TEST_USERNAME", "u123abc")
    monkeypatch.setenv("CLUSTRIX_TEST_SSH_KEY", "/nonexistent/u123abc/private_key_x")
    summary = module.run_target("gpu-1", ["provenance"])
    out = buffer.getvalue()
    sys.__stdout__.write(out)
    assert summary["status"] == "skipped"
    assert "CLUSTRIX_TEST_SSH_KEY" in out
    assert "private_key_x" not in out and "u123abc" not in out
    assert "localhost" not in out


def test_a_remote_error_message_is_never_printed(usecases):
    module = usecases
    error = RuntimeError("x" * 495 + " on login.hpc.example.edu as u9")
    assert module._said(error) == "RuntimeError"


def test_a_short_name_is_redacted_with_any_domain_after_it(redaction):
    redact = redaction.Redactor()
    redact.target("ssh GPU host", host="gpuhost07.lab.example.edu")
    out = redact("gpuhost07.other.example.org, gpuhost07.lab and lab.example.edu")
    print(out)
    assert out == "ssh GPU host, ssh GPU host and <domain>"
    assert "lab.example.edu" in redact.raw


def test_any_name_in_a_known_domain_is_rewritten(redaction):
    """Leading labels, a sibling host, a leading dot: all consumed."""
    redact = redaction.Redactor()
    redact.target("SLURM cluster", host="login.hpc.example.edu")
    out = redact(
        "n7.rack2.hpc.example.edu, sibling.hpc.example.edu, "
        "*.hpc.example.edu and .hpc.example.edu; hpc.example.edu"
    )
    print(out)
    assert "hpc.example" not in out and "rack2" not in out and "sibling" not in out
    assert out == (
        "SLURM cluster host, SLURM cluster host, " "*<domain> and <domain>; <domain>"
    )
    assert "hpc.example.edu" in redact.leaks("see hpc.example.edu")


def test_a_leaking_output_is_never_written(redaction, tmp_path, monkeypatch):
    redact = redaction.Redactor()
    evidence = tmp_path / "evidence.txt"
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    redaction.install(redact)
    print("submitting to Leaky-Host.example.edu")
    redact.target("SLURM cluster", host="leaky-host.example.edu")
    assert redaction.write_if_clean(redact, str(evidence)) == 3
    assert not evidence.exists()


# -- the full error, kept outside the evidence --------------------------------


def _raised(message):
    """A real exception with a real traceback and a chained cause."""
    try:
        try:
            raise OSError("the cause, on login.hpc.example.edu")
        except OSError as cause:
            raise RuntimeError(message) from cause
    except RuntimeError as error:
        return error


@pytest.mark.skipif(
    not hasattr(os, "openpty"),
    reason="needs a real pseudo-terminal; Windows has no os.openpty",
)
def test_a_failure_is_recorded_in_full_privately_and_shown_redacted(
    redaction, tmp_path, monkeypatch
):
    """The evidence keeps only the type; the terminal and the 0600 log get the
    message, so a failed run can be debugged (it said only "RuntimeError")."""
    redact = _slurm(redaction)
    evidence = io.StringIO()
    monkeypatch.setattr(sys, "stdout", evidence)
    monkeypatch.setattr(sys, "stderr", evidence)
    redaction.install(redact)
    # A real pseudo-terminal: the message is shown only on a terminal.
    leader, follower = os.openpty()
    terminal = os.fdopen(follower, "w", encoding="utf-8")
    log = redaction.DebugLog("probe", str(tmp_path / "logs" / "run.log"))
    error = _raised(
        "the work directory /shared-fs/scratch/u123abc/clustrix_usecases on "
        "login.hpc.example.edu can be written to by other users"
    )
    print(f"  FAIL  {redaction.error_summary(error)}")
    log.report(error, "case provenance", redact, terminal=terminal)
    log.close()

    terminal.flush()
    shown = _drain(leader)
    terminal.close()
    private = log.path.read_text()
    written = "".join(redaction.WRITTEN)
    print(
        "terminal:",
        shown,
        "\nlog:",
        private,
        "\nevidence:",
        written,
        file=sys.__stdout__,
    )

    assert "RuntimeError" in written and "written to by other users" not in written
    assert "can be written to by other users" in shown
    assert "login.hpc.example.edu" not in shown and "u123abc" not in shown
    assert "SLURM cluster" in shown and "<remote_work_dir>" in shown
    assert "full detail:" in shown and "(#1)" in shown
    assert "login.hpc.example.edu can be written to by other users" in private
    assert "the cause, on login.hpc.example.edu" in private
    assert "Traceback (most recent call last)" in private
    assert oct(log.path.stat().st_mode & 0o777) == "0o600"
    assert oct(log.path.parent.stat().st_mode & 0o777) == "0o700"
    assert log.count == 1


def _drain(fd):
    """What a real terminal received. Read before its other side is closed:
    macOS discards unread output when it is."""
    chunks = []
    while select.select([fd], [], [], 0.5)[0]:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(fd)
    return b"".join(chunks).decode("utf-8").replace("\r\n", "\n")


def test_a_redirected_stream_gets_only_the_logs_path(redaction, tmp_path):
    """Piped (`2>&1 | tee evidence.txt`), stderr can land in a committed file,
    so the message is not written to it -- only where the log is."""
    redact = _slurm(redaction)
    piped = io.StringIO()
    log = redaction.DebugLog("probe", str(tmp_path / "run.log"))
    error = _raised("node p04 of login.hpc.example.edu was lost")
    log.report(error, "case provenance", redact, terminal=piped)
    log.close()
    print(piped.getvalue())
    assert "node p04" not in piped.getvalue()
    assert "is in the private log" in piped.getvalue()
    assert "node p04 of login.hpc.example.edu was lost" in log.path.read_text()


def test_a_message_that_cannot_be_encoded_is_still_logged(redaction, tmp_path):
    log = redaction.DebugLog("probe", str(tmp_path / "run.log"))
    log.report(_raised("bad \udcff byte"), "case x", _slurm(redaction), io.StringIO())
    log.close()
    assert "\\udcff" in log.path.read_text()


def test_the_debug_log_never_reuses_a_file_already_there(redaction, tmp_path):
    existing = tmp_path / "run.log"
    existing.write_text("someone else's\n")
    with pytest.raises(FileExistsError):
        redaction.DebugLog("probe", str(existing))
    assert existing.read_text() == "someone else's\n"


def test_the_default_debug_log_is_outside_the_repository(
    redaction, tmp_path, monkeypatch
):
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(tmp_path / "cfg"))
    log = redaction.DebugLog("verify_cluster_usecases")
    log.close()
    assert log.path.parent == tmp_path / "cfg" / "verify-logs"
    assert log.path.name.startswith("verify_cluster_usecases-")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_default_debug_log_makes_every_folder_private(
    redaction, tmp_path, monkeypatch
):
    """The configuration folder was made 0755, and clustrix then warned about
    it during the run whose log this is."""
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(tmp_path / "cfg"))
    before = os.umask(0o022)
    try:
        redaction.DebugLog("probe").close()
    finally:
        os.umask(before)
    for folder in (tmp_path / "cfg", tmp_path / "cfg" / "verify-logs"):
        assert folder.stat().st_mode & 0o777 == 0o700, folder


def test_every_failure_site_in_the_script_reports_in_full():
    """A FAIL line printed with _said alone would again say only the type."""
    text = (SCRIPT.parent / "verify_cluster_usecases.py").read_text(encoding="utf-8")
    assert 'print(f"  FAIL  {_said(' not in text
    assert "print(_said(e))" not in text
    assert text.count("_failed(e,") == 4


def test_a_reverse_dns_name_does_not_make_a_digit_this_machine(redaction):
    """``socket.getfqdn()`` can give the name a reverse lookup asks for
    (``1.0.0...ip6.arpa``, an address in reverse). Its first label was taken
    as this machine's short name, and every ``1`` was printed "local"."""
    reverse = "1." + "0." * 31 + "ip6.arpa"
    redact = redaction.Redactor()
    redact.name(reverse, "local")
    redact.name("17.2.0.10.in-addr.arpa", "local")
    assert redact(f"1 and 17 at {reverse}, 17.2.0.10.in-addr.arpa") == (
        "1 and 17 at local, local"
    )
