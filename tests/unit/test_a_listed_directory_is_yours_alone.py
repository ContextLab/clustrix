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


@needs_macos_acls
@pytest.mark.parametrize(
    "entry",
    [
        "everyone allow add_file,file_inherit",
        "everyone allow add_file,directory_inherit",
        "everyone allow add_file,file_inherit,directory_inherit,only_inherit",
    ],
)
def test_an_inheritable_acl_grant_is_judged_like_any_other(tmp_path, entry):
    """``acl_to_text`` writes these rules as ``allow,file_inherit`` and so on;
    the reader once compared the whole field with ``allow`` and passed them."""
    directory = _directory(tmp_path, 0o755)
    _chmod_acl(directory, entry)
    listing = subprocess.run(
        ["ls", "-led", str(directory)], capture_output=True, text=True
    ).stdout
    print(listing)
    with pytest.raises(ValueError, match="access control list"):
        config_module.trust_config_dir(directory)


@needs_macos_acls
def test_an_inherited_acl_grant_is_refused(tmp_path):
    """A directory made inside one with an inheritable grant carries it as
    ``allow,inherited,...``: the directory's own ACL says nothing of it."""
    parent = tmp_path / "shared"
    parent.mkdir()
    _chmod_acl(parent, "everyone allow add_file,write,file_inherit,directory_inherit")
    child = parent / "lab-config"
    child.mkdir()
    (child / "config.yml").write_text(GOOD)
    listing = subprocess.run(["ls", "-led", str(child)], capture_output=True, text=True)
    print(listing.stdout)
    assert "inherited" in listing.stdout
    with pytest.raises(ValueError, match="access control list"):
        config_module.trust_config_dir(child)


def test_the_macos_acl_text_reader_reads_the_rule_tag_alone():
    head = "!#acl 1\n"
    who = "group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12"
    problem = config_module._darwin_acl_text_problem
    for rule in ("allow", "allow,inherited", "allow,file_inherit,only_inherit"):
        assert "lets group everyone write" in problem(f"{head}{who}:{rule}:write\n")
    assert problem(f"{head}{who}:deny,inherited,file_inherit:write\n") == ""
    assert problem(f"{head}{who}:allow,inherited:read,search\n") == ""
    assert "cannot be read" in problem(f"{head}{who}:audit:write\n")


# -- the trust list itself ----------------------------------------------------


def _list_then(tmp_path: Path) -> Path:
    directory = _directory(tmp_path, 0o755)
    config_module.trust_config_dir(directory)
    assert config_module.trusted_config_dirs() == [str(directory.resolve())]
    return directory


def _grants_nothing(directory: Path, said: str) -> None:
    print(said)
    assert "trusted_config_dirs.json was not read" in said
    assert config_module.trusted_config_dirs() == []
    settings = config_module.read_settings(
        directory / "config.yml", found=True, report=False
    )
    print(settings.origin)
    assert not settings.origin.trusted and settings.origin.anchor is None


def test_a_trust_list_in_a_clustrix_directory_others_can_write_grants_nothing(
    tmp_path,
):
    directory = _list_then(tmp_path)
    home = Path.home() / ".clustrix"
    home.chmod(0o777)
    try:
        with pytest.warns(UserWarning, match="not yours alone") as warned:
            config_module.trusted_config_dirs()
        said = " ".join(str(w.message) for w in warned)
        assert "run: chmod go-w ~/.clustrix" in said
        _grants_nothing(directory, said)
    finally:
        home.chmod(0o700)


def test_a_trust_list_others_can_write_grants_nothing(tmp_path):
    directory = _list_then(tmp_path)
    listed = config_module.trusted_config_dirs_path()
    listed.chmod(0o666)
    with pytest.warns(UserWarning, match="not yours alone") as warned:
        config_module.trusted_config_dirs()
    said = " ".join(str(w.message) for w in warned)
    assert "every user can write to it" in said and "chmod go-w" in said
    _grants_nothing(directory, said)


def test_a_trust_list_that_is_a_symlink_grants_nothing(tmp_path):
    """The list is opened beneath ``~/.clustrix`` with ``O_NOFOLLOW``: a
    symlink, wherever it points, is not the list."""
    directory = _list_then(tmp_path)
    listed = config_module.trusted_config_dirs_path()
    elsewhere = tmp_path / "list-copy.json"
    elsewhere.write_bytes(listed.read_bytes())
    elsewhere.chmod(0o600)
    listed.unlink()
    listed.symlink_to(elsewhere)
    with pytest.warns(UserWarning, match="not yours alone") as warned:
        config_module.trusted_config_dirs()
    _grants_nothing(directory, " ".join(str(w.message) for w in warned))


def test_an_unread_trust_list_still_restricts(tmp_path):
    """Restricting reads the list as it is: a file in a listed directory is
    not trusted as an ordinary named file because the list was not read."""
    directory = _list_then(tmp_path)
    config_module.trusted_config_dirs_path().chmod(0o666)
    with pytest.warns(UserWarning):
        origin = config_module.classify(directory / "config.yml", found=False)
    print(origin)
    assert origin.source == "redirected-config-dir" and not origin.trusted


def test_a_trust_list_others_can_write_is_not_rewritten(tmp_path):
    """Rewriting the list re-signed whatever was in it as yours: an entry
    another user added would have been kept, written by you."""
    _list_then(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    other.chmod(0o700)
    listed = config_module.trusted_config_dirs_path()
    listed.chmod(0o666)
    before = listed.read_bytes()
    for remove in (False, True):
        with pytest.raises(ValueError, match="was not rewritten") as refused:
            config_module.trust_config_dir(other, remove=remove)
        print(refused.value)
        assert (
            "review or remove ~/.clustrix/trusted_config_dirs.json, then list "
            "your directories again" in str(refused.value)
        )
        assert listed.read_bytes() == before
    assert stat.S_IMODE(listed.stat().st_mode) == 0o666


# -- what is printed from a name ------------------------------------------------


def test_no_command_is_printed_for_a_name_a_terminal_would_act_on(tmp_path):
    directory = _directory(tmp_path, 0o755)
    hostile = directory / "evil\x1b[2J\nrun: rm -rf ~.yml"
    hostile.write_text(GOOD)
    hostile.chmod(0o666)
    with pytest.warns(UserWarning, match="not yours alone") as warned:
        config_module.trust_config_dir(directory)
    said = " ".join(str(w.message) for w in warned)
    print(said)
    assert "\x1b" not in said and "\n" not in said
    assert "rename or remove" in said
    assert "chmod go-w" not in said
    remedy = config_module._remedy("mode", hostile)
    assert remedy.startswith("rename or remove ") and "\x1b" not in remedy
    assert repr(str(hostile)) in remedy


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


# -- Linux: attributes and filesystems clustrix does not evaluate -------------


def test_an_acl_attribute_clustrix_does_not_read_is_named():
    names = [
        "user.comment",
        "security.selinux",
        "system.posix_acl_access",
        "system.posix_acl_default",
        "system.nfs4_acl",
        "system.richacl",
        "system.cifs_acl",
        "system.nfs4_acl_xdr",
    ]
    assert config_module._unevaluated_acl_attributes(names) == [
        "system.richacl",
        "system.cifs_acl",
        "system.nfs4_acl_xdr",
    ]


#: Lines in /proc/self/mountinfo's format (proc(5)): an Ubuntu host's root
#: and /var/lib/docker, a container overlay on it and one whose upper layer
#: is on NFS, and mounts whose permissions are not their mode bits.
MOUNTINFO = (
    "29 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,discard,errors=remount-ro\n"
    "31 29 8:2 / /var/lib/docker rw,relatime shared:5 - xfs /dev/sda2 rw,attr2,inode64\n"
    "33 29 0:27 / /tmp rw,nosuid,nodev shared:9 - tmpfs tmpfs rw,size=8G,inode64\n"
    "1100 29 0:62 / /srv/app rw,relatime - overlay overlay "
    "rw,lowerdir=/var/lib/docker/overlay2/l/A:/var/lib/docker/overlay2/l/B,"
    "upperdir=/var/lib/docker/overlay2/abc/diff,"
    "workdir=/var/lib/docker/overlay2/abc/work\n"
    "40 29 0:45 / /home/lab\\040share rw shared:20 - nfs4 srv:/home "
    "rw,vers=4.2,sec=sys\n"
    "1101 29 0:63 / /srv/nfs-app rw - overlay overlay "
    "rw,lowerdir=/l,upperdir=/home/lab\\040share/upper,workdir=/home/lab\\040share/w\n"
    "41 29 0:46 / /mnt/smb rw - cifs //srv/data rw,vers=3.1.1\n"
    "42 29 0:47 / /tank rw - zfs tank rw,xattr,nfs4acl\n"
    "43 29 0:48 / /pool rw - zfs pool rw,xattr,posixacl\n"
    "44 29 0:49 / /gpfs rw - gpfs gpfs0 rw\n"
    "45 29 0:50 / /mnt/remote rw,nosuid - fuse.sshfs lab:/ rw,user_id=1000\n"
    "46 29 0:51 / /mnt/odd rw - ntfs3 /dev/sdb1 rw\n"
)


def test_mountinfo_is_read_as_proc5_describes_it():
    mounts = config_module._parse_mountinfo(MOUNTINFO)
    print(mounts)
    assert mounts[0] == (
        "8:1",
        "/",
        "ext4",
        ["rw", "discard", "errors=remount-ro"],
    )
    assert mounts[4][:3] == ("0:45", "/home/lab share", "nfs4")
    assert "upperdir=/home/lab share/upper" in mounts[5][3]


def test_only_allowlisted_filesystems_are_evaluated():
    """An allowlist: ext2/3/4, xfs, btrfs, tmpfs, f2fs, ZFS without NFSv4
    ACLs, and overlay on one of those. Everything else refuses."""
    mounts = config_module._parse_mountinfo(MOUNTINFO)
    judged = {m[1]: config_module._evaluated_filesystem(m, mounts) for m in mounts}
    print(judged)
    assert judged == {
        "/": True,
        "/var/lib/docker": True,
        "/tmp": True,
        "/srv/app": True,
        "/home/lab share": False,
        "/srv/nfs-app": False,
        "/mnt/smb": False,
        "/tank": False,
        "/pool": True,
        "/gpfs": False,
        "/mnt/remote": False,
        "/mnt/odd": False,
    }
    # An overlay whose upper layer cannot be found (a container's own view:
    # the upper path is on the host) is not judged safe.
    alone = [("0:62", "/", "overlay", ["rw", "upperdir=/var/lib/docker/x/diff"])]
    assert not config_module._evaluated_filesystem(alone[0], alone)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS fstatfs")
def test_the_macos_filesystem_is_read_from_the_descriptor(tmp_path):
    """Real ``fstatfs``: the test's own APFS directory passes, and devfs
    (``/dev``), which is not on the allowlist, is refused."""
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        assert config_module._darwin_filesystem_problem(fd) == ""
    finally:
        os.close(fd)
    fd = os.open("/dev", os.O_RDONLY)
    try:
        problem = config_module._darwin_filesystem_problem(fd)
    finally:
        os.close(fd)
    print(problem)
    assert "devfs filesystem" in problem


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux mountinfo")
def test_a_file_on_a_local_linux_filesystem_is_judged_by_its_attributes(tmp_path):
    """The real ``/proc/self/mountinfo`` and ``listxattr``: the test's own
    file is found on its filesystem and nothing unevaluated is on it."""
    path = tmp_path / "config.yml"
    path.write_text(GOOD)
    fd = os.open(path, os.O_RDONLY)
    try:
        print(os.listxattr(fd))
        assert config_module._linux_filesystem_problem(fd) == ""
        assert config_module._linux_acl_problem(fd) == ""
    finally:
        os.close(fd)
