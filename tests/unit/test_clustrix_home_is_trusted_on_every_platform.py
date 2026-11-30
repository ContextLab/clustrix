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
