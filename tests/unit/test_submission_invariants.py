"""What a *submission* emits, pinned at the seam that actually ships.

Calling ``create_job_script`` with a config arranged by hand leaves the three
functions a real job goes through -- ``SchedulerManager.
_setup_job_environment``, ``submit_slurm_job`` and ``submit_ssh_job`` -- with
no test at all. These tests drive a real submission instead and assert on the
job script that was really uploaded:

* **VENV2's interpreter is never VENV1's.** VENV1 is clustrix's own
  serialization machinery; a function that runs there runs without the
  caller's packages.
* **The script runs through the environment that was built**, not through a
  path computed some other way.
* **A submission writes nothing** onto the configuration, which is a
  process-wide singleton and outlives the job. It used to write the
  environment it built (``venv_info``) there, and two submissions on
  different threads could then write a script from each other's.
* **A job whose own code imports a package the cluster could not install is
  refused**, by name, and one that does not is submitted.

Substrate, stated plainly, so that a pass here is not read as more than it is.
The SSH server is real (``tests/ssh_server.py``): a real socket, a real
handshake, a real SFTP subsystem, and a real shell running real commands
against real files. The shipped ``ConnectionManager`` and ``SchedulerManager``
run unmodified. The environment is really built: the account's ``PATH`` holds
the system directories only, the build script downloads uv and a CPython, and
the packages come from PyPI -- so this module needs the network. One command
on the host is a fixture, because this machine has no SLURM controller:
``sbatch``, a script on ``PATH`` that prints what sbatch prints. So these
prove what clustrix emits, not that SLURM behaves as the fixture does.

One account serves the whole module, so the environments are built once.
"""

import os
import pathlib
import platform
import stat
import sys
from dataclasses import asdict
from importlib import metadata

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor
from clustrix.utils import serialize_function

from tests.ssh_server import LocalSSHServer

#: The account password the fixture SSH server accepts. Spelled with a
#: leading "test-" because ``scripts/check_for_secrets.py`` reads
#: ``PASSWORD = "<8+ characters>"`` as an assigned credential unless the
#: value is visibly a stand-in, and the remedy for that is always to fix
#: the literal rather than to widen the scanner.
PASSWORD = "test-submission-invariants"

#: PATH for the "cluster" account. Deliberately not ``os.environ["PATH"]``:
#: nothing the developer has installed -- a conda, a uv, a Python of the
#: right version -- is offered to the build.
SAFE_PATH_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

SBATCH = """\
#!/bin/sh
# What real sbatch prints, checked against SLURM 23.11: the bare job id under
# --parsable, which is how clustrix calls it, and the sentence otherwise.
case " $* " in
  *" --parsable "*) echo "4242" ;;
  *) echo "Submitted batch job 4242" ;;
esac
"""

HERE = f"{sys.version_info.major}.{sys.version_info.minor}"

SERIALIZERS = {
    "dill": metadata.version("dill"),
    "cloudpickle": metadata.version("cloudpickle"),
}

#: A pin that cannot be installed on the machine running the tests.
UNINSTALLABLE_HERE = (
    ("pyobjc-core", "11.0")
    if platform.system() == "Linux"
    else ("nvidia-cublas-cu12", "12.1.3.1")
)

BACKENDS = ["slurm", "ssh"]

JOB = {"cores": 2, "memory": "4GB"}


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    """A running SSH server whose account has a fixture ``sbatch``."""
    root = tmp_path_factory.mktemp("cluster")
    (root / "bin").mkdir()
    sbatch = root / "bin" / "sbatch"
    sbatch.write_text(SBATCH)
    sbatch.chmod(sbatch.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    path = os.pathsep.join((str(root / "bin"),) + SAFE_PATH_DIRS)
    with LocalSSHServer(
        root=str(root), password=PASSWORD, env={"PATH": path}
    ) as server:
        yield server


def _config(server, cluster_type):
    return ClusterConfig(
        cluster_type=cluster_type,
        cluster_host=server.host,
        cluster_port=server.port,
        username="tester",
        password=PASSWORD,
        ssh_host_key_policy="auto_add",
        remote_work_dir=str(pathlib.Path(server.root) / "work"),
    )


def _payload(requirements=None, imported=()):
    """A real serialized function, exactly as ``submit_job`` would carry it."""

    def add(left, right):
        return left + right

    data = serialize_function(add, (2, 3), {})
    # The full local environment would have every submission installing a
    # few hundred packages; what the code under test branches on is the set
    # it is handed, so the set is kept to what each test is about.
    data["requirements"] = dict(SERIALIZERS, **(requirements or {}))
    data["imported_distributions"] = list(imported)
    return data


def submit_all(server, cluster_type, payloads):
    """Really submit each payload.

    Returns the uploaded scripts, the config, and the environment layout
    the submissions resolved to (one: every payload here shares one set of
    requirements per call).
    """
    config = _config(server, cluster_type)
    executor = ClusterExecutor(config)
    scripts = []
    try:
        executor.connect()
        submitter = (
            executor.scheduler_manager.submit_slurm_job
            if cluster_type == "slurm"
            else executor.scheduler_manager.submit_ssh_job
        )
        for payload in payloads:
            job_id = submitter(payload, dict(JOB))
            job_dir = executor.scheduler_manager.active_jobs[job_id]["remote_dir"]
            scripts.append((pathlib.Path(job_dir) / "job.sh").read_text())
    finally:
        executor.disconnect()
    (info,) = executor.scheduler_manager._environments.values()
    return scripts, config, info


def submit(server, cluster_type, **payload):
    scripts, config, info = submit_all(server, cluster_type, [_payload(**payload)])
    return scripts[0], config, info


def stage_lines(script):
    """``(activation lines, interpreter launch lines)``, in script order."""
    lines = script.splitlines()
    return (
        [line for line in lines if "/bin/activate" in line],
        [line for line in lines if line.endswith('-c "')],
    )


@pytest.mark.parametrize("cluster_type", BACKENDS)
def test_venv2_never_runs_in_venv1(cluster, cluster_type):
    """Stages one and three launch a bare ``python`` and the ``. .../bin/
    activate`` above decides which one that is; stage two names VENV2's
    interpreter outright. A VENV2 block that activated or launched VENV1
    would run the user's function in clustrix's serialization environment."""
    script, config, info = submit(cluster, cluster_type)
    print(script)
    activations, launches = stage_lines(script)

    assert activations == [
        f". {info['venv1_path']}/bin/activate || exit 1",
        f". {info['venv2_path']}/bin/activate || exit 1",
        f". {info['venv1_path']}/bin/activate || exit 1",
    ]
    assert launches == ['python -c "', f'{info["venv2_python"]} -c "', 'python -c "']
    assert info["venv1_path"] != info["venv2_path"]
    assert "venv1_serialization" not in launches[1]
    assert "conda" not in script


@pytest.mark.parametrize("cluster_type", BACKENDS)
def test_the_script_runs_through_the_environment_that_was_built(cluster, cluster_type):
    """The paths in the script are interpreters that exist on the host, under
    the work directory, at this interpreter's minor version."""
    script, config, info = submit(cluster, cluster_type)
    work = pathlib.Path(config.remote_work_dir)

    assert info["remote_python_version"] == HERE
    for name in ("venv1_python", "venv2_python"):
        interpreter = pathlib.Path(info[name])
        assert interpreter.is_file(), f"{name} was never built: {interpreter}"
        assert work / "envs" in interpreter.parents
    assert f'{info["venv2_python"]} -c "' in script.splitlines()


@pytest.mark.parametrize("cluster_type", BACKENDS)
def test_a_submission_writes_nothing_onto_the_configuration(cluster, cluster_type):
    """R6: the environment is handed to the script generator, not parked on
    the shared configuration where a concurrent submission could read it."""
    before = asdict(_config(cluster, cluster_type))
    _, config, info = submit(cluster, cluster_type)
    after = asdict(config)

    assert info["venv2_python"]
    # There is no field to park it on any more (``venv_info`` is removed);
    # the configuration is unchanged by the submission either way.
    assert "venv_info" not in after
    assert after == before


def test_jobs_with_the_same_requirements_build_the_environment_once(cluster):
    """A loop divided into N jobs submits N payloads with one set of
    requirements; the build script runs for the first and not again."""
    before = sum("clustrix_env_setup.sh" in command for command in cluster.commands)
    scripts, _, _ = submit_all(cluster, "ssh", [_payload(), _payload(), _payload()])
    after = sum("clustrix_env_setup.sh" in command for command in cluster.commands)

    assert after - before == 1
    assert len({stage_lines(script)[1][1] for script in scripts}) == 1


@pytest.mark.parametrize("cluster_type", BACKENDS)
def test_a_job_that_imports_a_package_the_cluster_could_not_install_is_refused(
    cluster, cluster_type
):
    name, version = UNINSTALLABLE_HERE
    with pytest.raises(RuntimeError) as refused:
        submit(
            cluster,
            cluster_type,
            requirements={name: version, "six": "1.17.0"},
            imported=[name],
        )
    print(refused.value)
    assert f"{name}=={version}" in str(refused.value)
    assert "was not submitted" in str(refused.value)


@pytest.mark.parametrize("cluster_type", BACKENDS)
def test_a_job_that_does_not_import_it_is_submitted_and_told_what_was_skipped(
    cluster, cluster_type, caplog
):
    name, version = UNINSTALLABLE_HERE
    with caplog.at_level("WARNING", logger="clustrix.utils"):
        script, config, info = submit(
            cluster,
            cluster_type,
            requirements={name: version, "six": "1.17.0"},
            imported=["six"],
        )
    assert info["skipped_packages"] == [f"{name}=={version}"]
    assert any(
        f"{name}=={version}" in record.getMessage() for record in caplog.records
    ), caplog.text
    assert stage_lines(script)[1][1] == f'{info["venv2_python"]} -c "'
