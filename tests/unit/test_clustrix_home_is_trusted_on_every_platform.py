"""``~/.clustrix`` is trusted on every platform, Windows included.

The two tiers (``config._not_yours_alone``): ``~/.clustrix`` is held to the
standard ``~/.ssh`` is, and a listed directory is trusted only where
clustrix can judge who else may write to it. Windows has no POSIX
ownership, and ``os.open`` cannot open a directory there, so nothing is
evaluated: ``~/.clustrix`` is accepted, and a listed directory is refused
with the advice to keep that configuration in ``~/.clustrix``. Before this
held, every read of ``~/.clustrix`` on Windows failed with "it cannot be
inspected (Permission denied)".

This module has no platform skip: on Windows CI it is the check that
``~/.clustrix`` still works there. ``$HOME`` and ``USERPROFILE`` are the
empty ones ``tests/conftest.py`` gives every test.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from clustrix import config as config_module

GOOD = "cluster_type: ssh\ncluster_host: lab.example.edu\n"


def _clustrix_home() -> Path:
    home = Path.home() / ".clustrix"
    home.mkdir(mode=0o700, exist_ok=True)
    return home


def test_a_configuration_in_clustrix_home_is_read_as_trusted():
    home = _clustrix_home()
    (home / "config.yml").write_text(GOOD)
    settings = config_module.read_settings(
        home / "config.yml", found=True, report=False
    )
    print(settings.origin)
    assert settings.origin.trusted and settings.origin.anchor is not None
    assert settings.document["cluster_host"] == "lab.example.edu"


def test_a_profile_in_clustrix_home_is_read_as_trusted():
    home = _clustrix_home()
    profiles = home / "profiles"
    profiles.mkdir(mode=0o700, exist_ok=True)
    (profiles / "lab.yml").write_text(GOOD)
    settings = config_module.read_settings(
        profiles / "lab.yml", found=True, report=False
    )
    print(settings.origin)
    assert settings.origin.trusted and settings.origin.anchor is not None


def _anchor(root: Path, subdirectory=None):
    st = os.stat(root)
    return config_module.Anchor(str(root), st.st_dev, st.st_ino, subdirectory)


def test_the_read_without_dir_fd_refuses_a_profiles_directory_elsewhere(tmp_path):
    """``_read_then_recheck`` is the read where ``os.open`` takes no
    ``dir_fd`` (Windows). A ``profiles/`` that resolves outside the root (a
    symlink here; a junction on Windows, below) is refused; a real one
    is read."""
    home = _clustrix_home()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "lab.yml").write_bytes(GOOD.encode())
    (home / "profiles").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="junction or other reparse point") as no:
        config_module._read_then_recheck(
            _anchor(home, "profiles"), home / "profiles" / "lab.yml"
        )
    print(no.value)
    (home / "profiles").unlink()
    (home / "profiles").mkdir(mode=0o700)
    (home / "profiles" / "lab.yml").write_bytes(GOOD.encode())
    body = config_module._read_then_recheck(
        _anchor(home, "profiles"), home / "profiles" / "lab.yml"
    )
    assert body == GOOD.encode()


@pytest.mark.skipif(sys.platform != "win32", reason="only on Windows")
def test_a_junction_at_profiles_is_refused_on_windows(tmp_path):
    """``mklink /J`` needs no administrator. O_NOFOLLOW does not cover a
    junction, so it is refused by its reparse-point attribute."""
    home = _clustrix_home()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "lab.yml").write_bytes(GOOD.encode())
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(home / "profiles"), str(elsewhere)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    with pytest.raises(ValueError, match="junction or other reparse point") as no:
        config_module.read_settings(
            home / "profiles" / "lab.yml", found=True, report=False
        )
    print(no.value)


@pytest.mark.skipif(sys.platform != "win32", reason="only on Windows")
def test_a_listed_directory_is_not_evaluated_on_windows(tmp_path):
    directory = tmp_path / "lab-config"
    directory.mkdir()
    (directory / "config.yml").write_text(GOOD)
    with pytest.raises(ValueError) as refused:
        config_module.trust_config_dir(directory)
    print(refused.value)
    assert "not evaluated on Windows" in str(refused.value)
    assert "keep this configuration in ~/.clustrix" in str(refused.value)
