import copy
import os
import pathlib
import pytest
import tempfile
import shutil
from dataclasses import fields as dataclass_fields
import clustrix.config as config_module
import clustrix.credential_manager as credential_manager_module
import clustrix.decorator as decorator_module
from clustrix.config import CONFIG_DIR_ENV_VAR
from hypothesis import settings as hypothesis_settings

# Hypothesis profiles for the property tests (tests/unit/test_property_*.py,
# #126). Chosen with HYPOTHESIS_PROFILE; "dev" when it is unset.
#
# A test that runs real bash, SSH or HTTPS per example sets a smaller
# max_examples of its own; the profile governs the in-process ones.
#
# * "ci": what the workflows run. Derandomized, so a run tests the same
#   examples every time and a red run is a regression in the code, never a
#   new random draw on an unrelated pull request.
# * "dev": the default locally. Random, so repeated runs explore.
# * "explore": many more examples, for a deliberate hunt before a release.
#
# No deadline in any of them: several properties run real bash and real
# interpreters, whose start-up time says nothing about the code under test.
hypothesis_settings.register_profile(
    "ci", max_examples=100, derandomize=True, deadline=None, print_blob=True
)
hypothesis_settings.register_profile(
    "dev", max_examples=100, deadline=None, print_blob=True
)
hypothesis_settings.register_profile(
    "explore", max_examples=2000, deadline=None, print_blob=True
)
hypothesis_settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


def pytest_configure(config):
    """Declare the marker the private-cluster tests are skipped by."""
    # Registered here rather than in pyproject.toml because the suite that
    # uses it (tests/real_world) is routinely excluded from a run, and
    # --strict-markers needs the name declared in *every* run for
    # tests/unit/test_pytest_config.py to see it.
    config.addinivalue_line(
        "markers",
        "cluster_network: mark test as requiring network access to a private "
        "test cluster named by CLUSTRIX_TEST_*_HOST",
    )


@pytest.fixture(autouse=True)
def keep_the_coverage_tracer():
    """A test that changes this thread's trace function must put it back.

    One test set its own with ``sys.settrace`` and then cleared it with
    ``sys.settrace(None)``, which removed coverage's tracer: in a serial run
    nothing after that test was measured, and coverage read 77.9% where the
    same tests under pytest-xdist read 85.1% (#101). This fails the test
    that does it, and puts the tracer back so the rest of the run is still
    measured.
    """
    import sys

    tracer = sys.gettrace()
    yield
    if sys.gettrace() is not tracer:
        found = sys.gettrace()
        sys.settrace(tracer)
        pytest.fail(
            f"the test left trace function {found!r} where {tracer!r} was; "
            "save sys.gettrace() and restore it instead of sys.settrace(None)",
            pytrace=False,
        )


#: The prefix of a line the in-process test server (tests/ssh_server.py)
#: leaves in known_hosts: it listens on 127.0.0.1 at an ephemeral port.
LOOPBACK_KNOWN_HOSTS_PREFIX = "[127.0.0.1]:"


def loopback_known_hosts_lines(path):
    """How many lines of ``path`` begin with ``[127.0.0.1]:``; 0 if absent.

    Only the count leaves this function: no line is kept or shown.
    """
    try:
        with open(path, "rb") as handle:
            return sum(
                1
                for line in handle
                if line.startswith(LOOPBACK_KNOWN_HOSTS_PREFIX.encode())
            )
    except FileNotFoundError:
        return 0


@pytest.fixture(scope="session", autouse=True)
def the_real_known_hosts_gains_no_loopback_line():
    """Fail the run if it added a ``[127.0.0.1]:`` line to the real known_hosts.

    ``isolate_home`` redirects ``$HOME``, but only for the test function: a
    module- or session-scoped fixture is set up before it, in the real
    ``$HOME``. That is how the 60 junk lines got there -- the module-scoped
    ``ssh`` fixture in tests/unit/test_property_result_authentication.py
    connected with ``auto_add`` -- and the line-count is what caught it.

    Redirecting ``$HOME`` also only covers code that asks ``$HOME``.
    OpenSSH's own binaries find ``~`` through the passwd database,
    and so does ``os.path.expanduser`` when ``HOME`` is unset (a subprocess
    started with ``env={...}`` that leaves it out). Both reach the real file
    with ``$HOME`` redirected. So this looks at the passwd home, which every
    one of those reaches, not ``$HOME``.

    It counts lines rather than comparing contents so that nothing else of
    the user's file is read into the run. A count can also grow because some
    other process on the machine (a second test run, the user's own ``ssh``
    to a loopback port) wrote one meanwhile; the message says so.
    """
    try:
        import pwd

        home = pwd.getpwuid(os.getuid()).pw_dir
    except ImportError:
        # Windows has no passwd database. This runs at session start, before
        # isolate_home has moved USERPROFILE, so this is the real profile.
        home = os.path.expanduser("~")
    path = os.path.join(home, ".ssh", "known_hosts")
    before = loopback_known_hosts_lines(path)
    yield
    after = loopback_known_hosts_lines(path)
    if after > before:
        pytest.fail(
            f"{path} gained {after - before} '{LOOPBACK_KNOWN_HOSTS_PREFIX}' "
            f"line(s) during this run ({before} -> {after}). Something wrote "
            "the test server's host key to the real file rather than the "
            "isolated $HOME -- a module- or session-scoped fixture that "
            "connects with auto_add (it runs before isolate_home), an "
            "OpenSSH binary run without -o UserKnownHostsFile, or a "
            "subprocess whose env has no HOME. "
            "(Another process on this machine writing one meanwhile would "
            "also do it.)",
            pytrace=False,
        )


@pytest.fixture
def temp_dir():
    """Create a temporary directory for test files."""
    temp_dir = tempfile.mkdtemp()
    yield temp_dir
    shutil.rmtree(temp_dir)


@pytest.fixture(autouse=True)
def isolate_home():
    """Give every test its own ``$HOME``, so none can touch the real ~/.ssh.

    ``ssh_host_key_policy="auto_add"`` makes paramiko *write* the host key it
    just accepted into ``~/.ssh/known_hosts``. The in-process test server in
    ``tests/ssh_server.py`` generates a fresh key per run and binds a new
    ephemeral port per test, so every one of those writes is a new line that
    will never match anything again.

    Measured on a developer machine before this fixture existed: 1,191 of the
    1,223 entries in the real known_hosts were loopback junk from test runs,
    leaving 32 genuine ones. Two runs at once interleave their appends and
    corrupt the file, after which unrelated tests fail with ``InvalidHostKey``
    -- and so does the developer's own ssh.

    Individual test files had begun growing their own ``isolated_home``
    fixtures. One autouse fixture here covers every test that exists and
    every test anyone writes later, which is the only version of this that
    stays true.

    ``USERPROFILE`` is set alongside ``HOME`` because that is what
    ``Path.home()`` reads on Windows.
    """
    with tempfile.TemporaryDirectory(prefix="clustrix-test-home-") as tmp:
        ssh_dir = os.path.join(tmp, ".ssh")
        os.makedirs(ssh_dir, exist_ok=True)
        os.chmod(ssh_dir, 0o700)

        saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
        os.environ["HOME"] = tmp
        os.environ["USERPROFILE"] = tmp
        try:
            yield tmp
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


@pytest.fixture(autouse=True)
def isolate_config_dir(isolate_home):
    """Point clustrix's config directory at a throwaway for the whole run.

    Function-scoped, not session-scoped. A single directory shared by the
    whole run is enough to stop the suite writing into the developer's real
    ~/.clustrix, but it still lets tests leak to each other through it: a
    profiles.yml written by one test changed which profile the notebook
    widget considered active in a later one, so eleven widget tests passed
    alone and failed in a full run.

    Without this the suite writes into whoever is running it. Observed on a
    developer machine: an `integration_test` profile appended to the real
    ~/.clustrix/clustrix.yml, plus test.yml and test_all_configs.yml beside
    it, and a stray test_config.yml dropped into the repository root. Tests
    that chdir into a tmpdir do not help, because the save path is derived
    from the config directory rather than the working directory.

    It is ``$HOME/.clustrix`` inside the isolated home rather than a
    directory of its own, because that is where a real user's configuration
    directory is, and clustrix now tells the two apart: a config directory
    named by ``CLUSTRIX_CONFIG_DIR`` *somewhere else* is not trusted to
    choose which host receives a stored credential (see
    ``clustrix.config.CONFIG_SOURCE_REDIRECTED_CONFIG_DIR``). Pointing the
    variable at an unrelated tmpdir made every test run in a configuration
    no real user is in.
    """
    tmp = str(pathlib.Path(isolate_home) / ".clustrix")
    os.makedirs(tmp, mode=0o700, exist_ok=True)
    previous = os.environ.get(CONFIG_DIR_ENV_VAR)
    os.environ[CONFIG_DIR_ENV_VAR] = tmp
    try:
        yield tmp
    finally:
        if previous is None:
            os.environ.pop(CONFIG_DIR_ENV_VAR, None)
        else:
            os.environ[CONFIG_DIR_ENV_VAR] = previous


@pytest.fixture(autouse=True)
def no_token_of_the_developer_s(request):
    """Take the HuggingFace token of whoever runs the suite out of the
    environment. clustrix finds one there, so the tests of "nothing is
    configured" reported a token -- and sent it to HuggingFace to check it.
    A test marked ``real_world`` keeps it: those are the ones that use it."""
    names = ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HUGGING_FACE_HUB_TOKEN")
    if request.node.get_closest_marker("real_world"):
        names = ()
    saved = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


@pytest.fixture(autouse=True)
def reset_config():
    """Restore the global configuration singleton after every test.

    This used to reset eight hand-listed fields. Everything else a test set
    -- remote_work_dir, module_loads, environment_variables,
    ssh_host_key_policy -- leaked into every test that ran afterwards, and
    ClusterConfig has over a hundred fields. The notebook widget reads the
    live config to populate itself, so it inherited whatever the previous
    test happened to leave behind: eleven widget tests passed on their own
    and failed in a full run, purely on ordering.

    Snapshotting every field by name means a newly added field is covered
    automatically, rather than silently joining the set of things that leak.
    The same object is restored in place, so anything holding a reference to
    the singleton sees the restored values.
    """
    config_object = config_module._config
    before = {
        field_def.name: copy.deepcopy(getattr(config_object, field_def.name))
        for field_def in dataclass_fields(config_object)
    }
    yield
    # Two things have to be undone, because there are two ways to change the
    # configuration: mutating the singleton's fields, and rebinding the module
    # attribute to a different ClusterConfig entirely (monkeypatch.setattr on
    # clustrix.config._config, or load_config() building a fresh one). Restoring
    # only the fields left the module pointing at the test's object; restoring
    # only the binding left a mutated object in place.
    config_module._config = config_object
    for name, value in before.items():
        setattr(config_object, name, value)

    # Lazily-created module singletons cache the config directory at the moment
    # they are first constructed. With a per-test config directory, one built
    # during an earlier test hands a stale path to every test after it. Any new
    # singleton of this shape belongs in this list.
    credential_manager_module._credential_manager = None
    # The decorator caches one async executor per process so that async
    # submissions reuse a thread pool instead of building one per call.
    # Across tests that cache is shared state like any other: leaving it
    # set means a later test gets the executor an earlier one created,
    # including one built from a patched class.
    decorator_module._ASYNC_EXECUTOR = None


@pytest.fixture(scope="session")
def cluster_tools(tmp_path_factory):
    """Give a remote work directory the tools an earlier job left on a host.

    An ssh or slurm job runs in an environment clustrix builds under
    ``remote_work_dir``: it downloads uv into ``<remote_work_dir>/tools``,
    and uv downloads a CPython there. That bootstrap is the subject of
    ``tests/unit/test_isolated_environment.py``, which runs it from an empty
    directory. A test whose subject is something else -- a job's result, an
    exception, a cancelled job -- would otherwise repeat two downloads for
    every work directory it makes.

    So the bootstrap really runs once per session, with the real build
    script and a ``PATH`` of system directories only, and the returned
    function links that ``tools`` directory into a work directory: the state
    of a host that has run a clustrix job before. Each test still builds its
    own environment with the real uv; only the downloads are shared.

    Returns:
        ``provision(work_dir) -> str``: create ``work_dir``, link the tools
        into it, and return it as the string ``remote_work_dir`` takes.
    """
    import subprocess
    import sys
    from importlib import metadata

    from clustrix.utils import environment_build_script

    seed = tmp_path_factory.mktemp("cluster-tools")
    job = seed / "work" / "job_seed"
    job.mkdir(parents=True)
    script = job / "clustrix_env_setup.sh"
    script.write_text(
        environment_build_script(
            str(job),
            f"{sys.version_info.major}.{sys.version_info.minor}",
            {name: metadata.version(name) for name in ("dill", "cloudpickle")},
        )
    )
    built = subprocess.run(
        ["bash", str(script)],
        env={"HOME": str(seed), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert built.returncode == 0, (
        "the environment bootstrap failed, so no test that runs a job over "
        f"SSH can run:\n{built.stdout}"
    )
    tools = seed / "work" / "tools"

    def provision(work_dir) -> str:
        work = pathlib.Path(work_dir)
        work.mkdir(parents=True, exist_ok=True)
        # tools/ itself a real 0700 directory: one reached through a link
        # is moved aside and rebuilt (ConnectionManager.private_build_directory).
        # What is in it links to the shared downloads.
        (work / "tools").mkdir(mode=0o700)
        for entry in tools.iterdir():
            (work / "tools" / entry.name).symlink_to(entry)
        return str(work)

    return provision
