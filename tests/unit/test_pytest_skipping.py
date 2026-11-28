"""The private-cluster skip in ``tests/real_world/conftest.py``, run for real.

``pytest_collection_modifyitems`` there skips three kinds of test unless one
of the ``CLUSTRIX_TEST_*_HOST`` hosts resolves: a test marked
``cluster_network``, and a test whose name contains ``gpu_cluster`` or
``slurm_cluster``. Each case below runs a real pytest session, in a fresh
interpreter (``can_reach_configured_cluster`` is cached per process), over a
generated test file whose ``conftest.py`` loads exactly that hook and the
marker registration from ``tests/conftest.py`` -- and reads the outcomes and
the skip reasons pytest reports.

``tests/unit/test_realworld_isolation.py`` covers the other half of the same
hook (the ``real_world`` marker it applies); this file covers the skip.
"""

import pathlib
import re

import pytest

from tests.real_world.credential_manager import HOST_ENV_VARS

pytest_plugins = ["pytester"]

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

CONFTEST = """
from tests.conftest import pytest_configure  # registers cluster_network
from tests.real_world.conftest import pytest_collection_modifyitems
"""

TESTS = """
import pytest

@pytest.mark.cluster_network
def test_marked_for_the_cluster_network():
    pass

def test_needs_gpu_cluster():
    pass

def test_needs_slurm_cluster():
    pass

def test_needs_the_GPU_Cluster_in_capitals():
    pass

def test_regular():
    pass
"""

CLUSTER_TESTS = (
    "test_marked_for_the_cluster_network",
    "test_needs_gpu_cluster",
    "test_needs_slurm_cluster",
    "test_needs_the_GPU_Cluster_in_capitals",
)


@pytest.fixture
def session(pytester, monkeypatch):
    """Run the generated suite with only the given host variables set."""
    # --strict-markers, as in the real suite: an unregistered cluster_network
    # would be a collection error rather than a skip.
    pytester.makeini(
        "[pytest]\n"
        "addopts = --strict-markers\n"
        "markers =\n"
        "    real_world: as in pyproject.toml\n"
    )
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(test_cluster_skip=TESTS)
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))

    def run(**hosts):
        for names in HOST_ENV_VARS.values():
            for name in names:
                monkeypatch.delenv(name, raising=False)
        for name, value in hosts.items():
            monkeypatch.setenv(name, value)
        result = pytester.runpytest_subprocess("-rs", "-p", "no:cacheprovider")
        print(result.stdout.str())
        return result

    return run


def test_no_host_configured_skips_every_cluster_test_and_says_what_to_set(session):
    result = session()

    result.assert_outcomes(passed=1, skipped=len(CLUSTER_TESTS))
    reasons = {}
    for count, reason in re.findall(
        r"^SKIPPED \[(\d+)\] [^:]+(?::\d+)?: (.*)$", result.stdout.str(), re.M
    ):
        reasons[reason] = reasons.get(reason, 0) + int(count)
    assert sum(reasons.values()) == len(CLUSTER_TESTS), reasons
    for reason in reasons:
        assert reason.startswith("No reachable private test cluster"), reason
        for names in HOST_ENV_VARS.values():
            assert names[0] in reason, reason


def test_a_resolvable_host_lets_every_cluster_test_run(session):
    result = session(CLUSTRIX_TEST_SSH_HOST="localhost")

    result.assert_outcomes(passed=1 + len(CLUSTER_TESTS))


def test_an_unresolvable_host_still_skips_them(session):
    # .invalid is reserved by RFC 2606 and never resolves.
    result = session(CLUSTRIX_TEST_SLURM_HOST="clustrix-no-such-host.invalid")

    result.assert_outcomes(passed=1, skipped=len(CLUSTER_TESTS))
