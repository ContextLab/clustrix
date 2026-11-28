"""The generated job scripts, byte for byte.

A job script has one shape: scheduler directives, the user's module loads,
variables and pre-execution commands, then the three stages run through the
two environments clustrix built. The goldens beside this file pin it for
SLURM and for plain SSH, so a change to the generator shows up as a diff a
reviewer reads rather than as a job that fails on a cluster.

Regenerate a golden only after reading the diff and finding it to be exactly
the intended change.
"""

import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip(
        "asserts POSIX shell semantics: the scripts are checked with bash",
        allow_module_level=True,
    )

from clustrix.config import ClusterConfig
from clustrix.utils import create_job_script, job_execution_lines

GOLDEN_DIR = Path(__file__).parent / "data" / "job_scripts"

BASE_JOB = {"cores": 2, "memory": "4GB", "time": "01:00:00"}

#: The layout ``setup_two_venv_environment`` returns: two virtualenvs under
#: ``<remote_work_dir>/envs/<key>``, shared by every job with that key.
VENV_INFO = {
    "venv1_python": "/remote/job/venv1_serialization/bin/python",
    "venv1_path": "/remote/job/venv1_serialization",
    "venv2_python": "/remote/job/venv2_execution/bin/python",
    "venv2_path": "/remote/job/venv2_execution",
}

SCENARIOS = {
    "slurm_two_venv_plain": ("slurm", {}),
    "ssh_two_venv_plain": ("ssh", {}),
    "slurm_with_setup_lines": (
        "slurm",
        {
            "module_loads": ["python/3.11", "cuda/12.1"],
            "environment_variables": {"OMP_NUM_THREADS": "4"},
            "pre_execution_commands": ["echo hello"],
            "partition": "gpu",
        },
    ),
}


def make_config(**overrides):
    """A cluster config with the fields the script generators need."""
    config = ClusterConfig(
        cluster_type=overrides.pop("cluster_type", "slurm"),
        cluster_host="cluster.example.edu",
        username="researcher",
        remote_work_dir="/scratch/project",
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def generated(name):
    cluster_type, overrides = SCENARIOS[name]
    overrides = dict(overrides)
    job_config = dict(BASE_JOB)
    partition = overrides.pop("partition", None)
    if partition:
        job_config["partition"] = partition
    return create_job_script(
        cluster_type,
        job_config,
        "/remote/job",
        make_config(**overrides),
        venv_info=dict(VENV_INFO),
    )


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_the_generated_script_is_the_golden_byte_for_byte(name):
    golden = GOLDEN_DIR / f"{name}.sh"
    assert golden.exists(), f"missing golden {golden}"
    assert generated(name) == golden.read_text()


def test_every_golden_has_a_scenario():
    """A golden nothing generates pins nothing and reads as if it did."""
    assert sorted(path.stem for path in GOLDEN_DIR.glob("*.sh")) == sorted(SCENARIOS)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_golden_is_valid_bash(tmp_path, name):
    script = tmp_path / "job.sh"
    script.write_text((GOLDEN_DIR / f"{name}.sh").read_text())
    checked = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True
    )
    assert checked.returncode == 0, checked.stderr


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_no_script_names_anything_installed_on_the_host(name):
    """The function runs through clustrix's two environments and nothing
    else: no ``conda run``, no bare ``python3`` off the host's PATH."""
    text = generated(name)
    assert "conda" not in text
    launches = [line for line in text.splitlines() if line.endswith('-c "')]
    print(launches)
    assert launches == [
        'python -c "',
        '/remote/job/venv2_execution/bin/python -c "',
        'python -c "',
    ]
    activations = [line for line in text.splitlines() if "bin/activate" in line]
    assert activations == [
        ". /remote/job/venv1_serialization/bin/activate || exit 1",
        ". /remote/job/venv2_execution/bin/activate || exit 1",
        ". /remote/job/venv1_serialization/bin/activate || exit 1",
    ]


@pytest.mark.parametrize("cluster_type", ["slurm", "ssh"])
def test_a_script_cannot_be_written_before_an_environment_was_built(cluster_type):
    """Without ``venv_info`` there is no environment to run in, and a script
    that ran the function under the host's own ``python`` is not offered."""
    with pytest.raises(RuntimeError, match="No environment has been built"):
        create_job_script(cluster_type, dict(BASE_JOB), "/remote/job", make_config())
    with pytest.raises(RuntimeError, match="No environment has been built"):
        job_execution_lines("/remote/job", None, [])
