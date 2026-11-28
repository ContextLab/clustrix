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
