"""What the environment build will run is not anyone else's to choose (S4, C2).

``tools/`` (uv, its cache, the downloaded CPython) and ``envs/`` (both
environments, their lock and ready marker) are at predictable paths under
``remote_work_dir`` -- which on a cluster is often a shared directory. The
build ran any executable already at ``tools/uv-<version>/uv`` without a
check, and reused anything in ``envs/`` that carried the ready marker. So
another user who could write there first chose the program that runs as you
-- with your job's payload and its signing key.

Every test runs the real generated build script with a real ``bash`` in a
temporary directory. None needs the network: each stops before a download,
and the planted ``uv`` is a real executable that records whether it ran.
"""

import os
import platform
import shutil
import stat
import subprocess
import sys

import pytest

from clustrix.utils import UV_ARCHIVES, UV_VERSION, environment_build_script

if sys.platform == "win32":
    pytest.skip("the build script is bash", allow_module_level=True)

HERE = f"{sys.version_info.major}.{sys.version_info.minor}"
REQUIREMENTS = {"six": "1.17.0"}

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


@pytest.fixture
def offline_path(tmp_path):
    """The system's tools without curl and wget, so a build that gets as far
    as downloading stops there (exit 75) instead of reaching the network."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for tool in ("bash", "chmod", "cut", "ls", "mkdir", "rm", "uname"):
        found = shutil.which(tool, path=SYSTEM_PATH)
        assert found, tool
        (directory / tool).symlink_to(found)
    return str(directory)


def _archive():
    return UV_ARCHIVES[(platform.system(), platform.machine())][0]


class Host:
    def __init__(self, root):
        self.home = root / "home"
        self.work = self.home / "clustrix-work"
        self.job = self.work / "job_1"
        self.job.mkdir(parents=True)
        self.marker = root / "planted-uv-ran"

    def plant_uv(self):
        """A uv at the predictable path that records it was run."""
        uv_dir = self.work / "tools" / f"uv-{UV_VERSION}"
        uv_dir.mkdir(parents=True)
        uv = uv_dir / "uv"
        uv.write_text(f"#!/bin/sh\ntouch {self.marker}\n")
        uv.chmod(0o755)
        return uv_dir

    def build(self, path=SYSTEM_PATH):
        script = self.job / "clustrix_env_setup.sh"
        script.write_text(environment_build_script(str(self.job), HERE, REQUIREMENTS))
        done = subprocess.run(
            ["bash", str(script)],
            env={"HOME": str(self.home), "PATH": path},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        print(f"build exited {done.returncode}:\n{done.stdout}")
        return done


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_a_uv_already_in_place_is_not_run_unverified(tmp_path):
    """The archive is checked on every run, and the binary comes from it."""
    host = Host(tmp_path)
    uv_dir = host.plant_uv()
    (uv_dir / _archive()).write_bytes(b"not the archive clustrix pins")

    done = host.build()

    assert done.returncode == 1
    assert "deleted and not used" in done.stdout
    assert not host.marker.exists(), "the planted uv was run"


@pytest.mark.parametrize("which", ["tools", "envs"])
def test_a_directory_others_can_write_to_is_refused(tmp_path, which):
    host = Host(tmp_path)
    host.plant_uv()
    shared = host.work / which
    shared.mkdir(exist_ok=True)
    shared.chmod(0o777)

    done = host.build()

    assert done.returncode == 1
    assert "can be written to by other users" in done.stdout
    assert str(shared) in done.stdout
    assert not host.marker.exists(), "the planted uv was run"


@pytest.mark.parametrize("which", ["tools", "envs"])
def test_a_link_is_judged_by_the_directory_it_leads_to(tmp_path, which):
    """A private directory behind a link would pass; a shared one must not."""
    host = Host(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o777)
    (host.work / which).symlink_to(elsewhere)

    done = host.build()

    assert done.returncode == 1
    assert "can be written to by other users" in done.stdout
    assert str(elsewhere.resolve()) in done.stdout


def test_a_link_to_a_private_directory_of_ones_own_is_used(tmp_path, offline_path):
    host = Host(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (host.work / "tools").symlink_to(elsewhere)

    done = host.build(path=offline_path)

    assert done.returncode == 75, "the build should stop at the download"
    assert (elsewhere / f"uv-{UV_VERSION}").is_dir()


def test_what_the_build_creates_is_private(tmp_path, offline_path):
    """umask 077 and mkdir -m 700: created 0700, not 0755."""
    host = Host(tmp_path)

    done = host.build(path=offline_path)

    assert done.returncode == 75, "the build should stop at the download"
    for directory in (
        host.work / "tools",
        host.work / "tools" / f"uv-{UV_VERSION}",
        host.work / "envs",
    ):
        assert _mode(directory) == 0o700, f"{directory}: {oct(_mode(directory))}"
    for created in (host.work / "envs").iterdir():
        assert _mode(created) & 0o077 == 0, f"{created}: {oct(_mode(created))}"


def test_a_directory_of_ones_own_that_was_too_open_is_closed(tmp_path, offline_path):
    """One this account owns and only it can write is used, and made 0700."""
    host = Host(tmp_path)
    (host.work / "tools").mkdir()
    (host.work / "tools").chmod(0o755)

    done = host.build(path=offline_path)

    assert done.returncode == 75
    assert _mode(host.work / "tools") == 0o700
