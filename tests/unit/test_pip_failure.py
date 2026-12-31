"""A HuggingFace job whose packages cannot be installed says which, and why.

``data/pip_failures`` holds what jobs' own bootstrap printed on 2026-12-31 in
the ``python:<version>-slim`` images a job runs in: genuine pip failures.
The jobs run here are the shipped program, run by this interpreter with a pip
that is told to use no index.
"""

import pickle
from pathlib import Path

import pytest

import clustrix
from clustrix.hf_jobs import (
    CLONE_ENVIRONMENT_LABEL,
    PACKAGES_LABEL,
    PIP_FAILED,
    PackageInstallError,
)
from clustrix.modern_notebook_widget import ModernClustrixWidget
from clustrix.pip_failure import pip_failure
from clustrix.utils import get_environment_requirements
from tests.unit.test_hf_job_delivery import hub, shout  # noqa: F401

LOGS = Path(__file__).parent / "data" / "pip_failures"
NO_COMPILER = "it has to be compiled, and the job's container has no C compiler"

GENUINE = {
    "netifaces_3.10": (["netifaces"], NO_COMPILER),
    "netifaces_pip25": (["netifaces"], NO_COMPILER),
    "netifaces_3.14": (["netifaces"], NO_COMPILER),
    "pycairo_3.10": (["pycairo==1.27.0"], NO_COMPILER),
    "pycairo_pip25": (["pycairo==1.29.0"], NO_COMPILER),
    "pycairo_3.14": (["pycairo"], NO_COMPILER),
    "missing_pip25": (
        ["no-such-package-zq9==1.2.3"],
        "the package index has nothing by that name for this Python",
    ),
    "version_pip25": (
        ["six==9.9"],
        "the package index does not have that version for this Python",
    ),
    "conflict_pip25": (
        ["six==1.16.0", "six==1.17.0"],
        "their requirements contradict each other",
    ),
}


def _log(name):
    return (LOGS / f"{name}.txt").read_text(encoding="utf-8")


def test_every_log_kept_is_read():
    assert {path.stem for path in LOGS.glob("*.txt")} == set(GENUINE)


@pytest.mark.parametrize("name", GENUINE)
def test_the_package_and_the_reason_are_read_from_a_genuine_failure(name):
    found = pip_failure(_log(name).splitlines())
    print(found)
    assert found == GENUINE[name]


@pytest.mark.parametrize("name", GENUINE)
def test_the_log_names_only_what_failed(name):
    """HuggingFace shows a job's log to its whole organization."""
    log = _log(name)
    assert "numpy" not in log, "installed in the same job, without trouble"
    assert "CalledProcessError" not in log and "'install'" not in log
    assert log.splitlines()[-1] == PIP_FAILED


def test_a_password_in_a_package_url_is_not_repeated():
    assert pip_failure(["Collecting git+https://me:secret@example.org/a.git"]) == (
        ["git+https://example.org/a.git"],
        "",
    )


@pytest.fixture
def no_index(hub, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    return hub


def _broken_package(folder, build):
    """A source package that builds with its own code, which does ``build``."""
    folder.mkdir()
    (folder / "pyproject.toml").write_text(
        '[project]\nname = "zq9-broken"\nversion = "1.0"\n'
        '[build-system]\nrequires = []\nbuild-backend = "backend"\n'
        'backend-path = ["."]\n'
    )
    (folder / "backend.py").write_text(
        "def build_wheel(*args, **kwargs):\n    " + build + "\n"
    )
    return str(folder)


def _failure():
    with pytest.raises(PackageInstallError) as failed:
        clustrix.cluster(shout)("abc")
    print(failed.value)
    return failed.value


def test_the_error_leads_with_the_package_and_then_says_what_to_change(
    no_index, tmp_path
):
    # What starting a missing compiler raises in the job's Linux container,
    # spelled out because Windows words it differently and names no file.
    package = _broken_package(
        tmp_path / "zq9",
        "raise FileNotFoundError(2, 'No such file or directory', '/no/such/gcc')",
    )
    clustrix.configure(
        cluster_packages=[package],
        replicate_local_environment=True,
        # Installed here already, and not to be looked for in an index.
        excluded_packages=list(get_environment_requirements()),
    )
    error = _failure()
    said = str(error)
    first = said.splitlines()[0]
    assert "zq9" in first.split(" could not be installed")[0]
    assert NO_COMPILER in first
    assert "replicate_local_environment=False" in said
    assert f"'{CLONE_ENVIRONMENT_LABEL}'" in said
    assert "cluster_packages" in said and f"'{PACKAGES_LABEL}'" in said
    assert "pip install" not in said and "cloudpickle" not in said
    assert "/no/such/gcc" not in said
    assert "/no/such/gcc" in error.error_log, "the log itself is still to be had"
    again = pickle.loads(pickle.dumps(error))
    assert (str(again), again.error_log) == (said, error.error_log)


def test_with_replication_off_it_is_not_told_to_turn_it_off(no_index, tmp_path):
    package = _broken_package(tmp_path / "zq9", "raise ValueError('not today')")
    clustrix.configure(cluster_packages=[package])
    said = str(_failure())
    assert "ValueError: not today" in said.splitlines()[0]
    assert "replicate_local_environment" not in said
    assert "excluded_packages" in said and "cluster_packages" in said


def test_the_labels_are_the_widgets_own():
    form = ModernClustrixWidget()
    assert form.widgets["clone_env"].description == CLONE_ENVIRONMENT_LABEL
    assert form.widgets["packages"].description == PACKAGES_LABEL
