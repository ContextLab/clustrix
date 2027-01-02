"""``environment_variables`` reach a real job without being written into job.sh.

Reported by a simulated lab admin: ``environment_variables={"SECRET_TOKEN":
...}`` appeared as ``export SECRET_TOKEN=...`` in ``job.sh`` on the cluster,
mode 0644. They now travel in a 0600 file the job sources and deletes before
anything the user wrote runs; ``plain_environment_variables`` stay inline.

The job directory is kept (``cleanup_on_success=False``) so what is left on
the cluster can be listed afterwards. Run as
``tests/real_world/test_local_sshd_slurm.py`` describes.
"""

import hashlib
import secrets
import shlex

import pytest

from clustrix import cluster, configure
from clustrix.utils import JOB_SECRET_ENVIRONMENT_NAME
from tests.real_world.test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    RESOURCES,
    USER,
    _remote,
    host_facts,
    pytestmark,
)

WORK_DIR = "~/clustrix-realworld-secret-env"


@pytest.mark.parametrize("backend", ["slurm", "ssh"])
def test_a_secret_reaches_the_job_and_no_file_on_the_cluster(host_facts, backend):
    if backend == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch.")
    secret = "clx-" + secrets.token_hex(12)
    configure(
        cluster_type=backend,
        cluster_host=HOST,
        cluster_port=PORT,
        username=USER,
        key_file=KEY,
        ssh_host_key_policy="auto_add",
        remote_work_dir=WORK_DIR,
        cleanup_on_success=False,
        replicate_local_environment=False,
        environment_variables={"CLX_SECRET_TOKEN": secret},
        plain_environment_variables=["CLX_PLAIN=visible"],
        pre_execution_commands=['echo "pre sees ${CLX_SECRET_TOKEN:+set}" >&2'],
        job_poll_interval=1,
        job_wait_timeout=300,
    )

    @cluster(**RESOURCES)
    def read_environment():
        import hashlib
        import os

        # A digest, not the value: the result file is on the cluster's disk
        # too, and the check below must find the secret nowhere.
        token = os.environ.get("CLX_SECRET_TOKEN", "").encode()
        return (
            hashlib.sha256(token).hexdigest(),
            os.environ.get("CLX_PLAIN"),
            os.getcwd(),
        )

    digest, plain, job_dir = read_environment()

    assert digest == hashlib.sha256(secret.encode()).hexdigest()
    assert plain == "visible"

    listing = _remote(f"ls -A {shlex.quote(job_dir)}")
    script = _remote(f"cat {shlex.quote(job_dir)}/job.sh")
    found = _remote(f"grep -rl {shlex.quote(secret)} {shlex.quote(job_dir)} || true")
    print("job directory:\n" + listing.stdout)
    print("job.sh:\n" + script.stdout)
    _remote(f"rm -rf {shlex.quote(job_dir)}")

    assert script.returncode == 0, script.stderr
    assert secret not in script.stdout
    assert "export CLX_PLAIN=visible" in script.stdout
    assert JOB_SECRET_ENVIRONMENT_NAME not in listing.stdout.split()
    assert found.stdout.strip() == "", "the secret is still on the cluster's disk"
