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
import re
import shutil
import stat
import struct
import subprocess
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
        # The directory is named, with what is wrong and the fix.
        lab = re.escape("lab-config is not yours alone (every user can write to it)")
        with pytest.raises(ValueError, match=lab):
            config_module._read_anchored(origin.anchor, origin.path, origin.location)
        with pytest.raises(ValueError, match=lab):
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


# -- the file as well as its directory --------------------------------------


def test_a_file_others_can_write_in_a_listed_directory_is_not_read(tmp_path):
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    (directory / "config.yml").chmod(0o666)
    with pytest.raises(ValueError, match="not yours alone") as refused:
        config_module.read_settings(directory / "config.yml", found=True, report=False)
    print(refused.value)
    assert "every user can write to it" in str(refused.value)
    assert "chmod go-w" in str(refused.value)


def test_listing_reports_the_files_already_there_that_are_not_yours_alone(
    tmp_path,
):
    directory = _directory(tmp_path, 0o755)
    (directory / "config.yml").chmod(0o646)
    with pytest.warns(UserWarning, match="not yours alone") as warned:
        config_module.trust_config_dir(directory)
    said = " ".join(str(w.message) for w in warned)
    print(said)
    assert "config.yml" in said and "every user can write to it" in said


def test_the_fix_for_the_default_directory_names_it(tmp_path):
    """``~/.clustrix`` is held to the same rule, and the message says the
    exact command: ``chmod go-w ~/.clustrix``."""
    default = Path.home() / ".clustrix"
    default.mkdir(exist_ok=True)
    (default / "config.yml").write_text(GOOD)
    default.chmod(0o757)
    try:
        with pytest.raises(ValueError, match="not yours alone") as refused:
            config_module.read_settings(
                default / "config.yml", found=True, report=False
            )
        print(refused.value)
        assert "run: chmod go-w ~/.clustrix" in str(refused.value)
    finally:
        default.chmod(0o700)
    # A default umask (022) directory passes.
    default.chmod(0o755)
    settings = config_module.read_settings(
        default / "config.yml", found=True, report=False
    )
    assert settings.origin.trusted


def test_a_private_group_is_shared_with_no_other_account():
    """The exemption holds only for a group no other account has as its
    primary group (as ``pwd.getpwall`` lists them) and none is a member of."""
    import grp
    import pwd

    gid = os.getgid()
    sharing = [
        e.pw_name for e in pwd.getpwall() if e.pw_gid == gid and e.pw_uid != os.getuid()
    ]
    members = grp.getgrgid(gid).gr_mem
    print(f"gid {gid}: shared as primary by {sharing}, members {members}")
    if sharing or members:
        assert not config_module._is_private_group(gid)
    assert not config_module._is_private_group(gid + 1 if gid != 0 else 1)


# -- access control lists ---------------------------------------------------


needs_macos_acls = pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS extended ACLs (chmod +a)"
)


def _chmod_acl(path: Path, entry: str) -> None:
    subprocess.run(["chmod", "+a", entry, str(path)], check=True)


@needs_macos_acls
def test_a_directory_whose_acl_lets_everyone_add_files_is_not_listed(tmp_path):
    directory = _directory(tmp_path, 0o755)
    _chmod_acl(directory, "everyone allow add_file,write")
    with pytest.raises(ValueError, match="access control list") as refused:
        config_module.trust_config_dir(directory)
    print(refused.value)
    assert "chmod -N" in str(refused.value)


@needs_macos_acls
def test_an_acl_added_after_listing_stops_the_read(tmp_path):
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    origin = config_module.classify(directory / "config.yml", found=True)
    assert origin.anchor is not None
    _chmod_acl(directory, "group:staff allow add_subdirectory")
    with pytest.raises(ValueError, match="access control list"):
        config_module._read_anchored(origin.anchor, origin.path, origin.location)
    settings = config_module.read_settings(
        directory / "config.yml", found=True, report=False
    )
    assert not settings.origin.trusted and settings.origin.anchor is None


@needs_macos_acls
def test_an_acl_on_the_file_stops_the_read(tmp_path):
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    _chmod_acl(directory / "config.yml", "everyone allow write")
    with pytest.raises(ValueError, match="access control list"):
        config_module.read_settings(directory / "config.yml", found=True, report=False)


@needs_macos_acls
def test_an_acl_for_yourself_or_a_deny_is_not_an_exposure(tmp_path):
    directory = _directory(tmp_path, 0o755)
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    _chmod_acl(directory, f"user:{me} allow add_file,delete_child")
    _chmod_acl(directory, "everyone deny add_file")
    _chmod_acl(directory, "everyone allow list,search")
    config_module.trust_config_dir(directory)
    settings = config_module.read_settings(
        directory / "config.yml", found=True, report=False
    )
    assert settings.origin.trusted


def _setfacl() -> str:
    """``setfacl``'s path. On Linux CI it must be there (the workflows
    install the ``acl`` package): a skip there would hide that the kernel's
    real ACL bytes were never read. Elsewhere, skip."""
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux POSIX ACLs (setfacl)")
    found = shutil.which("setfacl")
    if found is None:
        if os.environ.get("CI") == "true":
            pytest.fail("setfacl is missing on Linux CI: install the acl package")
        pytest.skip("setfacl is not installed (package acl)")
    return found


def test_a_linux_posix_acl_granting_write_is_refused(tmp_path):
    setfacl = _setfacl()
    directory = _directory(tmp_path, 0o755)
    subprocess.run([setfacl, "-m", "u:nobody:rwx,m::r-x", str(directory)], check=True)
    with pytest.raises(ValueError, match="access control list") as refused:
        config_module.trust_config_dir(directory)
    print(refused.value)
    assert "setfacl -b" in str(refused.value)


def test_a_linux_posix_acl_added_after_listing_stops_the_read(tmp_path):
    setfacl = _setfacl()
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    origin = config_module.classify(directory / "config.yml", found=True)
    assert origin.anchor is not None
    # The mask keeps the mode's group bits r-x: only the ACL says "write".
    subprocess.run(
        [setfacl, "-m", "u:nobody:rwx,m::r-x", str(directory / "config.yml")],
        check=True,
    )
    with pytest.raises(ValueError, match="access control list"):
        config_module.read_settings(directory / "config.yml", found=True, report=False)


def test_a_linux_posix_acl_naming_only_yourself_is_not_an_exposure(tmp_path):
    setfacl = _setfacl()
    directory = _directory(tmp_path, 0o755)
    me = str(os.getuid())
    subprocess.run([setfacl, "-m", f"u:{me}:rwx,m::r-x", str(directory)], check=True)
    config_module.trust_config_dir(directory)
    settings = config_module.read_settings(
        directory / "config.yml", found=True, report=False
    )
    assert settings.origin.trusted


def _posix_acl(*entries) -> bytes:
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in entries)


def test_the_posix_acl_reader():
    """The bytes the kernel returns for ``system.posix_acl_access``."""
    me = os.getuid()
    owner_only = _posix_acl((0x01, 7, 0), (0x04, 5, 0), (0x10, 5, 0), (0x20, 5, 0))
    assert config_module._posix_acl_problem(owner_only) == ""
    named_me = _posix_acl((0x01, 7, 0), (0x02, 7, me), (0x20, 5, 0))
    assert config_module._posix_acl_problem(named_me) == ""
    for entry in ((0x02, 7, me + 1), (0x04, 7, 0), (0x08, 6, 4242), (0x20, 2, 0)):
        problem = config_module._posix_acl_problem(_posix_acl((0x01, 7, 0), entry))
        assert "lets others write" in problem, entry
    assert "cannot be read" in config_module._posix_acl_problem(b"\x02\x00\x00")


def _nfs4_ace(kind: int, mask: int, who: str) -> bytes:
    raw = who.encode()
    return struct.pack(">IIII", kind, 0, mask, len(raw)) + raw + b"\0" * (-len(raw) % 4)


def test_the_nfs4_acl_reader():
    """The XDR bytes the kernel returns for ``system.nfs4_acl``."""

    def acl(*aces):
        return struct.pack(">I", len(aces)) + b"".join(aces)

    assert config_module._nfs4_acl_problem(acl(_nfs4_ace(0, 0x6, "OWNER@"))) == ""
    assert config_module._nfs4_acl_problem(acl(_nfs4_ace(1, 0x6, "EVERYONE@"))) == ""
    assert config_module._nfs4_acl_problem(acl(_nfs4_ace(0, 0x1, "EVERYONE@"))) == ""
    for who, mask in (("EVERYONE@", 0x2), ("GROUP@", 0x40), ("eve@lab", 0x40000)):
        problem = config_module._nfs4_acl_problem(acl(_nfs4_ace(0, mask, who)))
        assert who in problem, (who, problem)
    truncated = acl(_nfs4_ace(0, 0x2, "EVERYONE@"))[:-6]
    assert "cannot be read" in config_module._nfs4_acl_problem(truncated)
