"""A configuration directory is listed only while it is yours alone.

Every file in a listed directory is trusted as the user's own, so a
directory another user owns or can write to would make their files the
user's: ``trust_config_dir`` used to list any directory. It now refuses one
owned by someone else, writable by everyone, or writable by a group that is
not the account's private group -- the rule the job root uses -- and says
why. A directory listed while private that later becomes writable by others
no longer grants: the list drops it, and the read re-checks the directory
it opened.

Real directories, real modes, real ``read_settings``; ``$HOME`` is the empty
one ``tests/conftest.py`` gives every test.
"""

import os
import stat
import sys
from pathlib import Path

import pytest

from clustrix import config as config_module

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX ownership and modes"
)

GOOD = "cluster_type: ssh\ncluster_host: lab.example.edu\n"


def _directory(tmp_path: Path, mode: int) -> Path:
    directory = tmp_path / "lab-config"
    directory.mkdir()
    (directory / "config.yml").write_text(GOOD)
    directory.chmod(mode)
    return directory


def _listed_file() -> list:
    path = config_module.trusted_config_dirs_path()
    return path.read_text() if path.exists() else ""


def test_a_world_writable_directory_is_not_listed(tmp_path):
    directory = _directory(tmp_path, 0o777)
    with pytest.raises(ValueError, match="every user can write to it") as refused:
        config_module.trust_config_dir(directory)
    print(refused.value)
    assert "chmod go-w" in str(refused.value)
    assert str(directory.resolve()) not in _listed_file()


def test_a_group_writable_directory_is_listed_only_for_a_private_group(tmp_path):
    directory = _directory(tmp_path, 0o775)
    gid = directory.stat().st_gid
    private = config_module._is_private_group(gid)
    print(f"gid {gid} private: {private}")
    if private:
        assert config_module.trust_config_dir(directory) == directory.resolve()
    else:
        with pytest.raises(ValueError, match="not your private group"):
            config_module.trust_config_dir(directory)
        assert str(directory.resolve()) not in _listed_file()


def test_a_directory_another_user_owns_is_not_listed():
    """``/tmp`` (resolved) is root's: a real directory owned by another user
    that the test does not have to create."""
    tmp = Path(os.path.realpath("/tmp"))
    if tmp.stat().st_uid == os.getuid():
        pytest.skip("this account owns /tmp")
    with pytest.raises(ValueError, match="owned by another user"):
        config_module.trust_config_dir(tmp)


def test_a_private_directory_is_listed_and_trusted(tmp_path):
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    settings = config_module.read_settings(
        directory / "config.yml", found=True, report=False
    )
    assert settings.origin.trusted and settings.origin.anchor is not None


def test_a_listed_directory_made_writable_by_others_no_longer_grants(tmp_path):
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    directory.chmod(0o777)
    try:
        assert directory.resolve() not in [
            Path(p) for p in config_module.trusted_config_dirs()
        ]
        settings = config_module.read_settings(
            directory / "config.yml", found=True, report=False
        )
        assert not settings.origin.trusted, settings.origin
        assert settings.origin.anchor is None
        assert "cluster_host" not in settings.settings
    finally:
        directory.chmod(0o755)


def test_the_read_rechecks_the_opened_directory(tmp_path):
    """Judged while private, opened after it became writable by others: the
    descriptor the file is read through says so, and the read is refused."""
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    origin = config_module.classify(directory / "config.yml", found=True)
    assert origin.trusted and origin.anchor is not None
    directory.chmod(directory.stat().st_mode | stat.S_IWOTH)
    try:
        with pytest.raises(ValueError, match="no longer yours alone"):
            config_module._read_anchored(origin.anchor, origin.path, origin.location)
        with pytest.raises(ValueError, match="no longer yours alone"):
            config_module._read_then_recheck(
                origin.anchor, origin.path, origin.location
            )
    finally:
        directory.chmod(0o755)


def test_a_dotenv_is_judged_by_the_read_that_returned_its_secrets(tmp_path):
    """``DotEnvCredentialSource`` takes the file's trust from the Origin of
    the one read, not from a second classification: an untrusted ``.env``
    still restricts its secrets to the host it names (ONLY_HOST)."""
    from clustrix.credential_manager import ONLY_HOST, DotEnvCredentialSource

    env = tmp_path / "project" / ".env"
    env.parent.mkdir()
    env.write_text("SSH_HOST=lab.example.edu\nSSH_PASSWORD=pw-from-file\n")
    credentials = DotEnvCredentialSource(env).get_credentials("ssh")
    print(credentials)
    assert credentials is not None
    assert credentials.get(ONLY_HOST) == "lab.example.edu"
    assert "host" not in credentials
