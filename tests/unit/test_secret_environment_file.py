"""How a job script treats the 0600 file carrying ``environment_variables``.

Found by an independent review of the change that moved them out of
``job.sh``: a failed export inside the sourced file did not stop the job (the
file's status was its last line's), the file stayed on disk when the script
exited before reaching the line that deletes it, a SLURM requeue ran the
script again without the values, and a read-only name such as ``UID`` was
accepted and then failed in the job. Each case runs the generated lines in a
real bash, against a real file.
"""

import subprocess
import sys

import pytest

from clustrix.config import ClusterConfig
from clustrix.utils import (
    JOB_SECRET_ENVIRONMENT_NAME,
    create_job_script,
    environment_setup_lines,
    secret_environment_file,
    secret_environment_trap_line,
    validate_env_var_name,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="runs the job script's lines in bash"
)

VENV = {
    "venv1_path": "/remote/envs/k/venv1_serialization",
    "venv2_path": "/remote/envs/k/venv2_execution",
}
JOB = {"cores": 1, "memory": "1GB", "time": "00:10:00"}


def _bash(script, cwd):
    completed = subprocess.run(
        ["bash", "-c", script], cwd=cwd, capture_output=True, text=True
    )
    print(f"$ bash -c ...\n{script}\n-> {completed.returncode}\n{completed.stderr}")
    return completed


def _job(tmp_path, before_load="", after_load="echo RAN"):
    config = ClusterConfig(
        environment_variables={"CLX_LOCKED": "x", "CLX_TOKEN": "t0ken"}
    )
    secret = tmp_path / JOB_SECRET_ENVIRONMENT_NAME
    secret.write_text(secret_environment_file(config))
    script = "\n".join(
        [
            secret_environment_trap_line(str(tmp_path)),
            """trap 'rm -f "$_clustrix_secret_env"' EXIT""",
            before_load,
            *environment_setup_lines(config, str(tmp_path)),
            after_load,
        ]
    )
    return secret, _bash(script, tmp_path)


def test_a_failed_export_stops_the_job_and_the_file_is_gone(tmp_path):
    """RED before the fix: the job ran, because ``.`` returned the status of
    the file's last line, which succeeded."""
    secret, ran = _job(tmp_path, before_load="readonly CLX_LOCKED=1")
    assert ran.returncode == 1
    assert "RAN" not in ran.stdout
    assert "setting environment_variables failed" in ran.stderr
    assert not secret.exists()


def test_the_file_is_deleted_when_the_script_exits_before_reading_it(tmp_path):
    """RED before the fix: a module load that failed first left the values on
    disk for the life of the job directory."""
    secret, ran = _job(tmp_path, before_load="exit 3")
    assert ran.returncode == 3
    assert not secret.exists()


def test_a_successful_load_sets_the_values_and_deletes_the_file(tmp_path):
    secret, ran = _job(tmp_path, after_load='echo "token=$CLX_TOKEN"')
    assert ran.returncode == 0, ran.stderr
    assert "token=t0ken" in ran.stdout
    assert not secret.exists()


def test_a_rerun_of_the_same_script_fails_saying_why(tmp_path):
    secret, first = _job(tmp_path)
    assert first.returncode == 0
    config = ClusterConfig(environment_variables={"CLX_TOKEN": "t0ken"})
    again = _bash(
        "\n".join(environment_setup_lines(config, str(tmp_path)) + ["echo RAN"]),
        tmp_path,
    )
    assert again.returncode == 1 and "RAN" not in again.stdout
    assert "requeued or restarted job cannot be given them again" in again.stderr


def test_slurm_is_asked_not_to_requeue_a_job_carrying_them():
    with_values = create_job_script(
        "slurm",
        dict(JOB),
        "/remote/job",
        ClusterConfig(environment_variables={"CLX_TOKEN": "t"}),
        venv_info=VENV,
    )
    without = create_job_script(
        "slurm", dict(JOB), "/remote/job", ClusterConfig(), venv_info=VENV
    )
    assert "#SBATCH --no-requeue" in with_values
    assert "#SBATCH --no-requeue" not in without


@pytest.mark.parametrize(
    "name",
    ["UID", "EUID", "PPID", "SHELLOPTS", "BASHOPTS", "BASH_ENV", "BASH_FUNC_x", "IFS"],
)
def test_a_name_bash_reserves_is_refused(name):
    """RED before the fix: accepted, then an error in the job (read-only) or
    a change to how the job script itself runs."""
    with pytest.raises(ValueError, match="bash reserves"):
        validate_env_var_name(name)


def test_ordinary_names_still_pass():
    for name in ("PATH", "OMP_NUM_THREADS", "BASHFUL", "_x1"):
        assert validate_env_var_name(name) == name
