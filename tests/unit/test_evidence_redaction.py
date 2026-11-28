"""The evidence scripts name no host and no account in what they print.

``scripts/evidence_redaction.py`` is loaded from its file, as the scripts load
it, and fed lines shaped exactly like the ones in
``docs/evidence/usecase-matrix.txt`` -- with made-up names.
"""

import importlib.util
import io
import socket
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "evidence_redaction.py"


@pytest.fixture
def redaction():
    spec = importlib.util.spec_from_file_location("evidence_redaction", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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
        "[('SLURM cluster node 1', 1), ('SLURM cluster node 2', 2), "
        "('SLURM cluster node 1', 3)]\n"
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
    assert out.getvalue() == "worker: SLURM cluster node 1 as <user>\n"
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
    assert out == "SLURM cluster and SLURM cluster node 1 as <user>"


def test_every_address_of_the_host_gets_its_label(redaction):
    redact = redaction.Redactor()
    addresses = redaction.addresses_of("localhost")
    print("localhost resolves to", addresses)
    assert "127.0.0.1" in addresses
    redact.target("ssh GPU host", host="localhost")
    assert redact("connect to 127.0.0.1 port 22") == "connect to ssh GPU host port 22"


def test_a_short_worker_name_is_learned_as_a_node(redaction):
    """A cluster without a multi-label domain: the node is registered by name."""
    redact = redaction.Redactor()
    redact.target("SLURM cluster", host="headnode")
    redact.node("c042", "SLURM cluster")
    assert redact("[('c042', 1), ('C042', 2)] on headnode") == (
        "[('SLURM cluster node 1', 1), ('SLURM cluster node 1', 2)] on SLURM cluster"
    )


def test_the_nodelist_is_not_reported():
    """SLURM_JOB_NODELIST is a compressed list (n[01-04]) no rule could undo."""
    for script in ("collect_execution_evidence.py", "verify_cluster_usecases.py"):
        text = (SCRIPT.parent / script).read_text(encoding="utf-8")
        assert "SLURM_JOB_NODELIST" not in text, script


def test_the_backstop_finds_a_name_printed_before_it_was_learned(
    redaction, tmp_path, capsys
):
    redact = redaction.Redactor()
    evidence = tmp_path / "evidence.txt"
    evidence.write_text("submitting to Secret-Host.example.edu\n", encoding="utf-8")
    redact.target("SLURM cluster", host="secret-host.example.edu")
    assert redaction.fail_on_leaks(redact, str(evidence)) == 3
    evidence.write_text(redact(evidence.read_text()), encoding="utf-8")
    assert redaction.fail_on_leaks(redact, str(evidence)) == 0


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


def test_an_error_is_redacted_before_it_is_cut(usecases):
    module = usecases
    module.REDACT.target("SLURM cluster", host="login.hpc.example.edu")
    error = RuntimeError("x" * 495 + " on login.hpc.example.edu")
    said = module._said(error)
    assert "login" not in said and "hpc" not in said
    assert module._abbrev(["y" * 100, "login.hpc.example.edu"]).count("login") == 0
