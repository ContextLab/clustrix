"""An ssh or slurm job runs in an environment clustrix builds, from nothing.

Every test here runs the real generated build script with a real ``bash``.
The script really downloads the pinned uv from its GitHub release, uv really
downloads a CPython, and the packages really come from PyPI, so these tests
need the network: the ``network`` fixture fails them, naming the host it
could not reach, rather than skipping -- CI has the network, and this module
runs there. The "host" is a temporary directory
and a ``PATH`` holding the system directories only: no conda, no uv, and no
Python of the version asked for is given to the script.

One environment is built per module and shared by the assertions about it.
"""

import hashlib
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import threading
import time
from importlib import metadata

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager
from clustrix.utils import (
    UV_ARCHIVES,
    UV_VERSION,
    _ENV_READY_MARKER,
    _environment_key,
    _uv_archive_path,
    environment_build_script,
    fetch_uv_archive,
    imported_distributions,
    refuse_uninstallable_imports,
    setup_two_venv_environment,
)
from tests.ssh_server import LocalSSHServer

HERE = f"{sys.version_info.major}.{sys.version_info.minor}"

#: A pin that cannot be installed on the machine running the tests: wheels
#: for the other platform only, and no source distribution that builds here.
UNINSTALLABLE_HERE = (
    ("pyobjc-core", "11.0")
    if platform.system() == "Linux"
    else ("nvidia-cublas-cu12", "12.1.3.1")
)
UNINSTALLABLE_PIN = "==".join(UNINSTALLABLE_HERE)

REQUIREMENTS = {
    "dill": metadata.version("dill"),
    "cloudpickle": metadata.version("cloudpickle"),
    "six": "1.17.0",
    UNINSTALLABLE_HERE[0]: UNINSTALLABLE_HERE[1],
}

#: What a bare account's PATH holds. Nothing clustrix installed, no conda.
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

#: Every program the build script names, apart from the two downloaders.
SCRIPT_TOOLS = (
    "bash",
    "cat",
    "chmod",
    "ls",
    "cut",
    "grep",
    "gzip",
    "mkdir",
    "mv",
    "rm",
    "sed",
    "sha256sum",
    "shasum",
    "tar",
    "touch",
    "uname",
)


class Host:
    """A directory standing in for an account on a remote machine."""

    def __init__(self, root, path=SYSTEM_PATH):
        self.home = root / "home"
        self.work = root / "home" / "clustrix-work"
        self.job = self.work / "job_1"
        self.job.mkdir(parents=True)
        self.path = path

    def build(self, requirements, config=None):
        script = self.job / "clustrix_env_setup.sh"
        script.write_text(
            environment_build_script(str(self.job), HERE, requirements, config)
        )
        done = subprocess.run(
            ["bash", str(script)],
            env={"HOME": str(self.home), "PATH": self.path},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        print(f"build exited {done.returncode}:\n{done.stdout}")
        return done

    def env_root(self, requirements, config=None):
        return self.work / "envs" / _environment_key(HERE, requirements, config)

    def python(self, requirements, venv, program):
        interpreter = self.env_root(requirements) / venv / "bin" / "python"
        done = subprocess.run(
            [str(interpreter), "-c", program],
            env={"HOME": str(self.home), "PATH": self.path},
            capture_output=True,
            text=True,
        )
        print(f"{venv}: {program!r} -> {done.stdout!r} {done.stderr!r}")
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()


#: Where a build downloads from: uv and CPython from GitHub releases, the
#: packages from PyPI.
DOWNLOAD_HOSTS = ("github.com", "pypi.org", "files.pythonhosted.org")


@pytest.fixture(scope="module")
def network():
    """Fail, naming the host, when a build could not download anything.

    Not a skip: CI's runners have the network, so a missing connection there
    is a fault to see, and a skip would hide that this module tested
    nothing. Without this, an offline run failed deep inside a build log.
    With an HTTPS proxy set, the proxy is what must be reachable.
    """
    import socket
    from urllib.parse import urlsplit

    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        parts = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        targets = [(parts.hostname, parts.port or 80)]
    else:
        targets = [(host, 443) for host in DOWNLOAD_HOSTS]
    for host, port in targets:
        try:
            socket.create_connection((host, port), timeout=10).close()
        except OSError as error:
            pytest.fail(
                f"These tests build real environments and need the network: "
                f"cannot reach {host}:{port} ({error}).",
                pytrace=False,
            )


@pytest.fixture(scope="module")
def built(tmp_path_factory, network):
    """One environment, built once from an empty work directory."""
    host = Host(tmp_path_factory.mktemp("host"))
    host.first_build = host.build(REQUIREMENTS)
    return host


def test_the_build_succeeds_on_a_host_with_nothing_installed(built):
    assert built.first_build.returncode == 0
    assert (built.env_root(REQUIREMENTS) / _ENV_READY_MARKER).is_file()


@pytest.mark.parametrize("venv", ["venv1_serialization", "venv2_execution"])
def test_both_environments_run_this_interpreters_minor_version(built, venv):
    version = built.python(
        REQUIREMENTS, venv, "import sys; print('%d.%d' % sys.version_info[:2])"
    )
    assert version == HERE


@pytest.mark.parametrize("venv", ["venv1_serialization", "venv2_execution"])
def test_the_interpreter_is_one_clustrix_downloaded_into_the_work_directory(
    built, venv
):
    base = built.python(REQUIREMENTS, venv, "import sys; print(sys.base_prefix)")
    assert os.path.realpath(base).startswith(
        os.path.realpath(built.work / "tools" / "python") + os.sep
    )


@pytest.mark.parametrize("venv", ["venv1_serialization", "venv2_execution"])
def test_the_serializers_are_installed_at_this_machines_versions(built, venv):
    found = built.python(
        REQUIREMENTS,
        venv,
        "from importlib.metadata import version; "
        "print(version('dill'), version('cloudpickle'))",
    )
    assert found == f"{REQUIREMENTS['dill']} {REQUIREMENTS['cloudpickle']}"


def test_a_pinned_package_is_installed_at_the_pinned_version(built):
    found = built.python(
        REQUIREMENTS,
        "venv2_execution",
        "from importlib.metadata import version; print(version('six'))",
    )
    assert found == "1.17.0"


def test_the_serialization_environment_holds_no_user_package(built):
    found = built.python(
        REQUIREMENTS,
        "venv1_serialization",
        "import importlib.util; print(importlib.util.find_spec('six'))",
    )
    assert found == "None"


def test_a_package_that_cannot_be_installed_is_skipped_and_named(built):
    lines = built.first_build.stdout.splitlines()
    assert f"clustrix-skipped-package {UNINSTALLABLE_PIN}" in lines
    assert "clustrix-skipped-package six==1.17.0" not in lines
    recorded = (built.env_root(REQUIREMENTS) / ".clustrix_skipped").read_text()
    assert recorded.splitlines() == [UNINSTALLABLE_PIN]


def test_nothing_is_written_outside_the_work_directory(built):
    """The account's home holds the work directory and nothing else: no
    ``~/.cache/uv``, no ``~/.local/bin/python3.x``, no ``~/.local/share/uv``."""
    assert os.listdir(built.home) == [built.work.name]
    assert sorted(os.listdir(built.work)) == ["envs", "job_1", "tools"]
    assert (built.work / "tools" / f"uv-{UV_VERSION}" / "uv").is_file()


def test_a_second_build_reuses_the_environment_and_repeats_what_was_skipped(built):
    marker = built.env_root(REQUIREMENTS) / _ENV_READY_MARKER
    before = marker.stat().st_mtime_ns
    again = built.build(REQUIREMENTS)
    lines = again.stdout.splitlines()
    assert again.returncode == 0
    assert "clustrix-environment-reused" in lines
    assert f"clustrix-skipped-package {UNINSTALLABLE_PIN}" in lines
    assert marker.stat().st_mtime_ns == before


def test_excluding_the_package_installs_the_rest_as_one_set(built):
    """``excluded_packages`` takes the pin out, so nothing is left to skip."""
    config = ClusterConfig(excluded_packages=[UNINSTALLABLE_HERE[0]])
    done = built.build(REQUIREMENTS, config)
    assert done.returncode == 0
    assert "clustrix-skipped-package" not in done.stdout
    assert built.env_root(REQUIREMENTS, config) != built.env_root(REQUIREMENTS)


def test_a_post_install_command_that_fails_leaves_no_environment_to_reuse(built):
    """An environment is marked ready after everything that builds it, so a
    build that stopped part-way is rebuilt by the next job and not reused."""
    config = ClusterConfig(
        excluded_packages=[UNINSTALLABLE_HERE[0]],
        venv_post_install_commands=["echo post-install-ran", "exit 7"],
    )
    for _ in range(2):
        done = built.build(REQUIREMENTS, config)
        assert done.returncode == 7
        assert "post-install-ran" in done.stdout
        assert "clustrix-environment-reused" not in done.stdout
        assert not (built.env_root(REQUIREMENTS, config) / _ENV_READY_MARKER).exists()


def test_post_install_commands_run_in_the_execution_environment(built):
    config = ClusterConfig(
        excluded_packages=[UNINSTALLABLE_HERE[0]],
        venv_post_install_commands=['python -c "import sys; print(sys.prefix)"'],
    )
    done = built.build(REQUIREMENTS, config)
    assert done.returncode == 0
    assert str(built.env_root(REQUIREMENTS, config) / "venv2_execution") in done.stdout


# --------------------------------------------------------------------------
# A skipped package is refused only when the job's own code imports it
# --------------------------------------------------------------------------


def test_a_job_that_imports_a_skipped_package_is_refused_by_name():
    with pytest.raises(RuntimeError) as refused:
        refuse_uninstallable_imports(
            ["pyobjc-core==11.0", "appnope==0.1.4"], ["numpy", "pyobjc-core"]
        )
    print(refused.value)
    assert "pyobjc-core==11.0" in str(refused.value)
    assert "appnope" not in str(refused.value)


def test_a_job_that_does_not_import_a_skipped_package_is_let_through():
    refuse_uninstallable_imports(["appnope==0.1.4"], ["numpy", "dill"])
    refuse_uninstallable_imports([], ["numpy"])


def test_the_comparison_is_by_canonical_distribution_name():
    with pytest.raises(RuntimeError, match="Typing_Extensions==4.0"):
        refuse_uninstallable_imports(["Typing_Extensions==4.0"], ["typing-extensions"])


def test_imported_distributions_are_the_ones_named_not_what_they_depend_on():
    found = imported_distributions({"pytest", "os", "no_such_module_anywhere"})
    print(found)
    assert found == ["pytest"]
    assert "pluggy" not in found


# --------------------------------------------------------------------------
# The uv archive is verified wherever it came from
# --------------------------------------------------------------------------


def this_hosts_archive():
    machine = platform.machine()
    return UV_ARCHIVES[(platform.system(), machine)][0]


def test_an_archive_with_the_wrong_digest_is_deleted_and_not_used(tmp_path):
    host = Host(tmp_path)
    planted = host.work / "tools" / f"uv-{UV_VERSION}" / this_hosts_archive()
    assert str(planted) == _uv_archive_path(str(host.job), this_hosts_archive())
    planted.parent.mkdir(parents=True)
    planted.write_bytes(b"not the archive clustrix pins")

    done = host.build({"dill": REQUIREMENTS["dill"]})

    assert done.returncode == 1
    assert hashlib.sha256(b"not the archive clustrix pins").hexdigest() in done.stdout
    assert "deleted and not used" in done.stdout
    assert not planted.exists()
    assert not (planted.parent / "uv").exists()
    assert not (host.work / "envs").exists() or not any(
        path.name == _ENV_READY_MARKER for path in (host.work / "envs").rglob("*")
    )


def test_fetching_an_archive_clustrix_does_not_pin_is_refused():
    with pytest.raises(RuntimeError, match="not a uv archive clustrix pins"):
        fetch_uv_archive("uv-i686-pc-windows-msvc.zip")


@pytest.fixture
def path_without_a_downloader(tmp_path):
    """A PATH holding what the build script needs, but neither curl nor wget."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for tool in SCRIPT_TOOLS:
        found = shutil.which(tool, path=SYSTEM_PATH)
        if found:
            (directory / tool).symlink_to(found)
    assert shutil.which("curl", path=str(directory)) is None
    assert shutil.which("wget", path=str(directory)) is None
    return str(directory)


def test_a_host_that_cannot_download_uv_says_which_archive_it_needs(
    tmp_path, path_without_a_downloader
):
    host = Host(tmp_path, path=path_without_a_downloader)
    done = host.build({"dill": REQUIREMENTS["dill"]})
    assert done.returncode == 75
    assert f"clustrix-uv-needed {this_hosts_archive()}" in done.stdout.splitlines()


def test_the_submitting_machine_uploads_uv_to_a_host_that_cannot_download_it(
    tmp_path, path_without_a_downloader, network
):
    """Over real SSH and SFTP: the host has no curl and no wget, so this
    machine downloads the archive, checks it, uploads it, and the build is run
    again and finishes."""
    root = tmp_path / "account"
    job = root / "work" / "job_1"
    job.mkdir(parents=True)
    requirements = {
        "dill": REQUIREMENTS["dill"],
        "cloudpickle": REQUIREMENTS["cloudpickle"],
    }
    with LocalSSHServer(
        root=str(root), password="pw", env={"PATH": path_without_a_downloader}
    ) as server:
        config = ClusterConfig(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password="pw",
            # The server's key is made per run, so it can never be known.
            ssh_host_key_policy="auto_add",
            remote_work_dir=str(root / "work"),
        )
        connection = ConnectionManager(config)
        connection.setup_ssh_connection()
        try:
            layout = setup_two_venv_environment(
                connection.ssh_client, str(job), requirements, config
            )
        finally:
            connection.disconnect()

    print(layout)
    assert layout["environment_reused"] is False
    assert layout["skipped_packages"] == []
    assert layout["remote_python_version"] == HERE
    uploaded = root / "work" / "tools" / f"uv-{UV_VERSION}" / this_hosts_archive()
    assert (
        hashlib.sha256(uploaded.read_bytes()).hexdigest()
        == UV_ARCHIVES[(platform.system(), platform.machine())][1]
    )
    version = subprocess.run(
        [layout["venv2_python"], "-c", "import dill; print(dill.__version__)"],
        capture_output=True,
        text=True,
    )
    assert version.stdout.strip() == REQUIREMENTS["dill"], version.stderr
    assert sorted(os.listdir(root)) == ["work"]


# --------------------------------------------------------------------------
# A build that does not finish: failed, cut off, or out of time
# --------------------------------------------------------------------------

SERIALIZERS = {name: REQUIREMENTS[name] for name in ("dill", "cloudpickle")}


@pytest.fixture
def account(network, tmp_path, cluster_tools):
    """A real connection to a real SSH server, and a job directory on it.

    The uv and CPython downloads are the session's (``cluster_tools``); each
    test still runs its own real build.
    """
    work = pathlib.Path(cluster_tools(tmp_path / "account" / "work"))
    job = work / "job_1"
    job.mkdir()
    with LocalSSHServer(
        root=str(tmp_path / "account"), password="pw", env={"PATH": SYSTEM_PATH}
    ) as server:
        config = ClusterConfig(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password="pw",
            # The server's key is made per run, so it can never be known.
            ssh_host_key_policy="auto_add",
            remote_work_dir=str(work),
        )
        connection = ConnectionManager(config)
        connection.setup_ssh_connection()
        try:
            yield connection, config, job
        finally:
            connection.disconnect()


def _still_running(needle):
    """Process ids on this machine whose command line contains ``needle``."""
    found = subprocess.run(["pgrep", "-f", needle], capture_output=True, text=True)
    return found.stdout.split()


def _wait_until(predicate, seconds=60.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def test_a_build_that_fails_raises_with_the_end_of_what_it_printed(account):
    """A serializer pinned at a version PyPI does not have: uv really fails,
    and what it said is in the error."""
    connection, config, job = account
    requirements = dict(SERIALIZERS, dill="0.0.0.dev999")

    with pytest.raises(RuntimeError) as failed:
        setup_two_venv_environment(
            connection.ssh_client, str(job), requirements, config
        )

    message = str(failed.value)
    print(message)
    assert message.startswith("Failed to setup two-venv environment.")
    assert f"{job}/clustrix_env_setup.sh" in message
    assert "dill==0.0.0.dev999" in message.split("ended with:\n", 1)[1]
    env_root = job.parent / "envs" / _environment_key(HERE, requirements, config)
    assert not (env_root / _ENV_READY_MARKER).exists()


def test_a_connection_lost_during_the_build_is_not_reported_as_a_failed_build(
    account, tmp_path
):
    """The transport is really closed while the build script is really
    running. Nothing is known about how the build would have ended, and the
    error says that rather than "Failed to setup"."""
    connection, config, job = account
    started = tmp_path / "post-install-started"
    config.venv_post_install_commands = [f"touch {started}; sleep 30"]
    raised = []

    def build():
        try:
            setup_two_venv_environment(
                connection.ssh_client, str(job), dict(SERIALIZERS), config
            )
        except BaseException as error:
            raised.append(error)

    worker = threading.Thread(target=build)
    worker.start()
    try:
        assert _wait_until(started.exists), "the build never reached post-install"
        connection.ssh_client.get_transport().close()
    finally:
        worker.join(timeout=30)

    assert not worker.is_alive()
    (error,) = raised
    print(repr(error))
    assert isinstance(error, ConnectionError)
    assert "failure of the connection, not of the build" in str(error)
    assert "Failed to setup" not in str(error)


def test_a_build_that_outlasts_the_timeout_is_stopped_on_the_host(account, tmp_path):
    """``venv_setup_timeout`` is three seconds and a post-install command
    takes thirty. The submission raises naming the setting, and nothing of
    the build is left running on the host, where it would hold the
    environment's lock against the next job."""
    connection, config, job = account
    config.venv_setup_timeout = 3
    config.venv_post_install_commands = [
        f'python -c "import time; time.sleep(30)" {tmp_path}/post-install'
    ]
    began = time.monotonic()

    with pytest.raises(TimeoutError) as timed_out:
        setup_two_venv_environment(
            connection.ssh_client, str(job), dict(SERIALIZERS), config
        )

    took = time.monotonic() - began
    message = str(timed_out.value)
    print(f"after {took:.1f}s: {message}")
    assert took < 15
    assert "venv_setup_timeout (3s)" in message
    assert "the build was stopped" in message
    assert "The build's last output:" in message
    assert _wait_until(
        lambda: not _still_running(str(tmp_path)), seconds=10
    ), f"still running on the host: {_still_running(str(tmp_path))}"
    # The lock is free: the same environment builds for the next job.
    config.venv_setup_timeout = 300
    config.venv_post_install_commands = []
    layout = setup_two_venv_environment(
        connection.ssh_client, str(job), dict(SERIALIZERS), config
    )
    assert layout["environment_reused"] is False


def _time_out_after_three_seconds(config, tmp_path):
    config.venv_setup_timeout = 3
    config.venv_post_install_commands = [
        f'python -c "import time; time.sleep(30)" {tmp_path}/post-install'
    ]


@pytest.mark.parametrize("replicate", [True, False])
def test_a_timed_out_build_says_what_it_was_building_and_what_to_try(
    account, tmp_path, replicate
):
    """A simulated user with ``replicate_local_environment=False`` was told
    to set it to False, under a line saying "Replicating local environment",
    and the error carried a note blaming an iteration of a divided loop.
    The error names what was being built and which setting chose it,
    advises only what is not already in effect, and is marked as not raised
    by an iteration (``parallelize.NotFromAnIteration``)."""
    from clustrix import parallelize
    from clustrix.utils import EnvironmentBuildTimeout

    connection, config, job = account
    config.replicate_local_environment = replicate
    _time_out_after_three_seconds(config, tmp_path)

    with pytest.raises(TimeoutError) as timed_out:
        setup_two_venv_environment(
            connection.ssh_client, str(job), dict(SERIALIZERS), config
        )

    message = str(timed_out.value)
    print(message)
    assert isinstance(timed_out.value, EnvironmentBuildTimeout)
    assert isinstance(timed_out.value, parallelize.NotFromAnIteration)
    assert "Replicating" not in message
    assert f"replicate_local_environment={replicate}" in message
    if replicate:
        assert "set replicate_local_environment=False" in message
        assert "the whole local environment" in message
    else:
        assert "set replicate_local_environment=False" not in message
        assert "excluded_packages" in message
    assert "Nothing of the unfinished build will be used" in message
    assert "clustrix-phase" not in message  # the script's marker, not words
    _wait_until(lambda: not _still_running(str(tmp_path)), seconds=10)


def test_each_step_of_a_build_is_logged_at_info_as_it_starts(account, caplog):
    """A first build of several minutes printed nothing at all until it
    timed out. Each step is logged at INFO, with the time taken so far."""
    import logging

    connection, config, job = account
    config.venv_post_install_commands = []
    with caplog.at_level(logging.INFO, logger="clustrix.utils"):
        setup_two_venv_environment(
            connection.ssh_client, str(job), dict(SERIALIZERS), config
        )
    steps = [
        r.getMessage()
        for r in caplog.records
        if "Environment build (" in r.getMessage()
    ]
    print("\n".join(steps))
    assert any("Preparing the job's Python" in r.getMessage() for r in caplog.records)
    assert any(f"installing Python {HERE}" in step for step in steps)
    assert any("creating the two environments" in step for step in steps)
    assert steps[-1].endswith("environment ready")


def test_whether_torch_comes_from_the_cpu_index_is_part_of_the_environment_key():
    """A work directory on a shared filesystem may be reached from a host
    with a GPU and from one without; neither may reuse the other's torch."""
    pins = dict(SERIALIZERS, torch="2.15.0")
    config = ClusterConfig()
    assert _environment_key(HERE, pins, config) != _environment_key(
        HERE, pins, config, cpu_torch=True
    )
    assert _environment_key(HERE, pins, config) == _environment_key(
        HERE, pins, config, cpu_torch=False
    )


def test_the_build_after_a_stopped_one_clears_what_it_left_and_is_used(
    account, tmp_path, caplog
):
    """A stopped build leaves an environment with no ready marker, and uv
    leaves the packages it was downloading as ``.tmp*`` directories in its
    cache that nothing reads again (1 GB after one cut-off attempt at a full
    mirror, on the SLURM test container). The next build says it is clearing
    them, recreates the environment and marks it ready."""
    import logging

    connection, config, job = account
    # Long enough to get past creating the environments (the deadline
    # includes uploading the script), and stopped in the post-install sleep.
    config.venv_setup_timeout = 20
    config.venv_post_install_commands = [
        f'python -c "import time; time.sleep(60)" {tmp_path}/post-install'
    ]
    with pytest.raises(TimeoutError):
        setup_two_venv_environment(
            connection.ssh_client, str(job), dict(SERIALIZERS), config
        )
    env_root = job.parent / "envs" / _environment_key(HERE, dict(SERIALIZERS), config)
    assert (env_root / "venv2_execution").is_dir()
    assert not (env_root / _ENV_READY_MARKER).exists()
    _wait_until(lambda: not _still_running(str(tmp_path)), seconds=10)
    # What uv leaves when it is killed mid-download.
    orphan = job.parent / "tools" / "uv-cache" / ".tmpCutOff"
    orphan.mkdir(parents=True)
    (orphan / "partial.whl").write_bytes(b"\0" * 1024)

    # The same commands, so the same environment; they take 30 s this time.
    config.venv_setup_timeout = 300
    with caplog.at_level(logging.INFO, logger="clustrix.utils"):
        layout = setup_two_venv_environment(
            connection.ssh_client,
            str(job),
            dict(SERIALIZERS),
            config,
        )
    assert layout["environment_reused"] is False
    assert any(
        "removing what an unfinished earlier build left behind" in r.getMessage()
        for r in caplog.records
    )
    assert not orphan.exists()
    assert (env_root / _ENV_READY_MARKER).exists()


# --------------------------------------------------------------------------
# torch from the CPU-only index
# --------------------------------------------------------------------------


def _pypi_requires(name, _cache={}):
    """``Requires-Dist`` of the latest release of ``name``, as PyPI has it."""
    import json
    import urllib.request

    if name not in _cache:
        url = f"https://pypi.org/pypi/{name}/json"
        with urllib.request.urlopen(url, timeout=30) as response:
            _cache[name] = json.load(response)["info"]["requires_dist"] or []
    return _cache[name]


def _linux_closure(root):
    """``root`` and what it requires on Linux x86_64, CPython 3.12, from PyPI."""
    from packaging.requirements import Requirement

    linux = {
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "python_version": "3.12",
        "python_full_version": "3.12.14",
        "os_name": "posix",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "extra": "",
    }
    found, pending = set(), [root]
    while pending:
        name = pending.pop()
        if name in found:
            continue
        found.add(name)
        for line in _pypi_requires(name):
            requirement = Requirement(line)
            if requirement.marker is None or requirement.marker.evaluate(linux):
                pending.append(requirement.name.lower())
    return found


def test_what_only_a_cuda_torch_needs_is_dropped_and_another_users_cuda_kept(
    network,
):
    """From a Linux client, torch's own Requires-Dist (and a full mirror)
    hold the nvidia-*, cuda-* and triton distributions of PyPI's CUDA build:
    several GB, still downloaded after the CPU-only torch. Here the set is
    the real Linux closure of torch on PyPI, plus a package that uses CUDA
    itself (cuml-cu12 requires nvidia-nvjitlink-cu12), read from PyPI's
    real metadata."""
    from clustrix.utils import _build_pins, cuda_only_for_torch

    pins = {name: "1" for name in _linux_closure("torch")}
    pins.update(
        {"torch": "2.15.0+cu132", "cuml-cu12": "1", "nvidia-nvjitlink-cu12": "1"}
    )
    cuda = {n for n in pins if n.startswith(("nvidia-", "cuda-")) or n == "triton"} - {
        "nvidia-nvjitlink-cu12"
    }
    print("torch on Linux brings:", sorted(cuda))
    assert len(cuda) >= 5, "the test proves nothing"

    # Without the CUDA user, all of it goes.
    alone = {
        n: v for n, v in pins.items() if n not in ("cuml-cu12", "nvidia-nvjitlink-cu12")
    }
    assert cuda_only_for_torch(alone, _pypi_requires) == cuda

    # cuml-cu12 itself requires nvidia-nvjitlink-cu12, cuda-bindings (which
    # requires cuda-pathfinder) and cuda-toolkit: those stay.
    dropped = cuda_only_for_torch(pins, _pypi_requires)
    print("dropped:", sorted(dropped))
    kept_for_cuml = {
        "nvidia-nvjitlink-cu12",
        "cuda-bindings",
        "cuda-pathfinder",
        "cuda-toolkit",
    }
    assert dropped == cuda - kept_for_cuml
    assert {"sympy", "filelock", "networkx"} <= set(pins) - dropped

    planned = _build_pins(alone, ClusterConfig(), True, _pypi_requires)
    assert planned.cpu_torch == {"torch": "2.15.0"}
    assert planned.mirrored["torch"] == "2.15.0"
    assert not set(planned.mirrored) & cuda
    assert planned.without_cpu_torch["torch"] == "2.15.0+cu132"
    assert set(cuda) <= set(planned.without_cpu_torch)


def test_the_build_script_asks_the_cpu_index_by_public_version_and_cannot_stop_on_it():
    """``torch==2.15.0+cu132`` (a Linux client with torch from PyTorch's CUDA
    index) was written verbatim for the CPU index, which has no such build,
    and the unguarded install ended the whole build under ``set -e``."""
    script = environment_build_script(
        "/w/job_1",
        HERE,
        dict(SERIALIZERS, torch="2.15.0+cu132", numpy="2.3.3"),
        ClusterConfig(),
        cpu_torch=True,
    )
    torch_pins = script.split("torch-requirements.txt <<'CLUSTRIX_PINS'\n", 1)[1]
    assert torch_pins.split("\nCLUSTRIX_PINS", 1)[0] == "torch==2.15.0"
    install = next(line for line in script.splitlines() if "/whl/cpu -r" in line)
    print(install)
    assert install.startswith("if ! ")


def test_a_torch_the_cpu_index_cannot_provide_is_skipped_not_fatal(account, caplog):
    """The CPU index has no ``torch==0.0.1``: the build goes on with the pins
    as mirrored, where ``0.0.1+cu132`` cannot be installed either, so it is
    skipped and named, as it was before the CPU index was used -- and a job
    that does not import torch runs."""
    import logging

    connection, config, job = account
    config.torch_index = "cpu"
    requirements = dict(SERIALIZERS, torch="0.0.1+cu132", six="1.17.0")
    with caplog.at_level(logging.INFO, logger="clustrix.utils"):
        layout = setup_two_venv_environment(
            connection.ssh_client, str(job), requirements, config
        )
    print(layout["skipped_packages"])
    assert layout["skipped_packages"] == ["torch==0.0.1+cu132"]
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("CPU-only index" in r.getMessage() for r in warned)
    six = subprocess.run(
        [layout["venv2_python"], "-c", "import six; print(six.__version__)"],
        capture_output=True,
        text=True,
    )
    assert six.stdout.strip() == "1.17.0"


@pytest.mark.parametrize(
    "backend, choice, module_loads, expected",
    [
        ("ssh", "auto", None, True),  # no nvidia-smi on this host
        ("ssh", "pypi", None, False),
        ("slurm", "auto", None, False),  # built on a login node
        ("slurm", "cpu", None, True),
        # The module load fails on this host, so the probe gives no answer:
        # unknown, and torch is installed as pinned.
        ("ssh", "auto", ["cuda/12.4"], False),
    ],
)
def test_whether_torch_comes_from_the_cpu_index(
    account, backend, choice, module_loads, expected
):
    from clustrix.utils import _wants_cpu_torch

    connection, config, job = account
    config.cluster_type = backend
    config.torch_index = choice
    config.module_loads = module_loads
    assert (
        _wants_cpu_torch(connection.ssh_client, {"torch": "2.15.0"}, config) is expected
    )
    assert _wants_cpu_torch(connection.ssh_client, {"six": "1.17.0"}, config) is False


def test_the_gpu_probe_is_bounded_and_runs_after_the_module_loads():
    from clustrix.utils import gpu_presence_probe, read_gpu_presence

    probe = gpu_presence_probe(ClusterConfig(module_loads=["cuda/12.4"]))
    print(probe)
    assert probe.index("module load cuda/12.4") < probe.index("nvidia-smi -L")
    assert "timeout 20 nvidia-smi -L" in probe
    # What nvidia-smi -L prints on the eight-GPU ssh host.
    listing = "GPU 0: NVIDIA RTX A6000 (UUID: GPU-5b1c)\nclustrix-gpu-probe 0\n"
    assert read_gpu_presence(listing) is True
    assert read_gpu_presence("clustrix-gpu-probe absent\n") is False
    assert read_gpu_presence("clustrix-gpu-probe 124\n") is None  # timed out
    assert read_gpu_presence("") is None  # no answer at all
