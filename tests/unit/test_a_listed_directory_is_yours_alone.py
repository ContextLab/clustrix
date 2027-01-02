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

import contextlib
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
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
    """``/usr`` (resolved) is root's: a real directory owned by another user
    that the test does not have to create. Not ``/tmp``: on CI ``$HOME`` is
    under it, and listing a directory that contains ``$HOME`` is refused
    for that reason first."""
    other = Path(os.path.realpath("/usr"))
    home = Path(os.path.realpath(Path.home()))
    if os.getuid() == 0:
        pytest.skip("root owns /usr")
    assert other.stat().st_uid != os.getuid(), other
    assert other != home and other not in home.parents, (other, home)
    with pytest.raises(ValueError, match="owned by another user"):
        config_module.trust_config_dir(other)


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


HEAD = "!#acl 1\n"
EVERYONE = "group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12"


def test_the_macos_acl_text_reader_reads_the_rule_tag_alone():
    findings = config_module._darwin_acl_text_findings
    for rule in ("allow", "allow,inherited", "allow,file_inherit,only_inherit"):
        grants, unevaluated = findings(f"{HEAD}{EVERYONE}:{rule}:write\n")
        assert unevaluated == [] and "lets group everyone write" in grants[0]
    assert findings(f"{HEAD}{EVERYONE}:deny,inherited,file_inherit:write\n") == ([], [])
    assert findings(f"{HEAD}{EVERYONE}:allow,inherited:read,search\n") == ([], [])


def test_a_macos_acl_that_was_returned_but_cannot_be_parsed_refuses_both_tiers():
    """The ACL exists and what it allows is unknown: suspect, not
    unevaluable -- a grant, which ~/.clustrix refuses too."""
    findings = config_module._darwin_acl_text_findings
    for listing in (
        "no header\n",
        f"{HEAD}{EVERYONE}:audit:write\n",
        f"{HEAD}short:line\n",
    ):
        grants, unevaluated = findings(listing)
        print(listing, grants)
        assert grants and "could not be parsed" in grants[0] and unevaluated == []


def test_every_macos_acl_entry_is_read_past_one_that_cannot_be_parsed():
    grants, _ = config_module._darwin_acl_text_findings(
        f"{HEAD}short:line\n{EVERYONE}:allow:add_file\n"
    )
    print(grants)
    assert len(grants) == 2 and "lets group everyone write" in grants[1]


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
    findings = config_module._posix_acl_findings
    assert findings(owner_only) == ([], [])
    named_me = _posix_acl((0x01, 7, 0), (0x02, 7, me), (0x20, 5, 0))
    assert findings(named_me) == ([], [])
    for entry in ((0x02, 7, me + 1), (0x04, 7, 0), (0x08, 6, 4242), (0x20, 2, 0)):
        grants, unevaluated = findings(_posix_acl((0x01, 7, 0), entry))
        assert unevaluated == [] and "lets others write" in grants[0], entry
    grants, unevaluated = findings(b"\x02\x00\x00")
    assert grants == [] and "cannot be read" in unevaluated[0]


def test_a_malformed_posix_acl_does_not_hide_its_grants():
    """A trailing partial entry is unevaluated, and every complete entry
    before it is still read: the grant refuses ~/.clustrix as well."""
    value = _posix_acl((0x01, 7, 0), (0x20, 7, 0)) + b"\x00\x00"
    grants, unevaluated = config_module._posix_acl_findings(value)
    print(grants, unevaluated)
    assert "tag 0x20" in grants[0] and "malformed" in unevaluated[0]


def _nfs4_ace(kind: int, mask: int, who: str) -> bytes:
    raw = who.encode()
    return struct.pack(">IIII", kind, 0, mask, len(raw)) + raw + b"\0" * (-len(raw) % 4)


def test_the_nfs4_acl_reader():
    """The XDR bytes the kernel returns for ``system.nfs4_acl``."""

    def acl(*aces):
        return struct.pack(">I", len(aces)) + b"".join(aces)

    findings = config_module._nfs4_acl_findings
    assert findings(acl(_nfs4_ace(0, 0x6, "OWNER@"))) == ([], [])
    assert findings(acl(_nfs4_ace(1, 0x6, "EVERYONE@"))) == ([], [])
    assert findings(acl(_nfs4_ace(0, 0x1, "EVERYONE@"))) == ([], [])
    for who, mask in (("EVERYONE@", 0x2), ("GROUP@", 0x40), ("eve@lab", 0x40000)):
        grants, _ = findings(acl(_nfs4_ace(0, mask, who)))
        assert who in grants[0], (who, grants)
    # GROUP@ follows the private-group rule, as the mode bits do; nobody
    # else is excused by it.
    group = acl(_nfs4_ace(0, 0x6, "GROUP@"))
    assert findings(group, private_group=True) == ([], [])
    assert "GROUP@" in findings(group, private_group=False)[0][0]
    everyone = acl(_nfs4_ace(0, 0x6, "EVERYONE@"))
    assert "EVERYONE@" in findings(everyone, private_group=True)[0][0]
    truncated = acl(_nfs4_ace(0, 0x2, "EVERYONE@"))[:-6]
    assert "cannot be read" in findings(truncated)[1][0]
    # A grant before the truncation is kept: it refuses both tiers.
    granted = acl(_nfs4_ace(0, 0x2, "eve@lab"), _nfs4_ace(0, 0x2, "EVERYONE@"))[:-6]
    grants, unevaluated = findings(granted)
    print(grants, unevaluated)
    assert "eve@lab" in grants[0] and "malformed" in unevaluated[0]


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


# -- two tiers: ~/.clustrix and a listed directory ---------------------------
#
# A listed directory is refused where clustrix cannot rule out that someone
# else can write (a filesystem whose permissions are not its mode bits, an
# ACL it cannot read); ~/.clustrix is held to the ~/.ssh standard and is
# not. Each case runs on a real filesystem of that kind. On CI the tools
# must be there (the workflows install them): these fail there rather than
# skip.


def _only_on(platform: bool, what: str) -> None:
    """Skip on another platform, on CI as anywhere: the test is not for it."""
    if not platform:
        pytest.skip(f"only on {what}")


def _require(condition: bool, what: str) -> None:
    """On the test's own platform: a missing tool fails on CI, where the
    workflows install it, and skips elsewhere."""
    if condition:
        return
    if os.environ.get("CI") == "true":
        pytest.fail(f"{what} is required on CI")
    pytest.skip(what)


def _run(*command: str) -> None:
    print("$", " ".join(command))
    subprocess.run(list(command), check=True)


@contextlib.contextmanager
def _linux_mount(kind: str, mountpoint: Path, scratch: Path):
    """A real ``vfat`` (loop image) or ``overlay`` filesystem mounted at
    ``mountpoint`` (created), owned by this account."""
    _only_on(sys.platform.startswith("linux"), "Linux")
    sudo_works = (
        shutil.which("sudo") is not None
        and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    )
    _require(sudo_works, "passwordless sudo, to mount a test filesystem")
    scratch.mkdir()
    mountpoint.mkdir(exist_ok=True)
    if kind == "vfat":
        _require(shutil.which("mkfs.vfat") is not None, "mkfs.vfat (dosfstools)")
        image = scratch / "fat.img"
        with open(image, "wb") as handle:
            handle.truncate(16 << 20)
        # mkfs.fat 4.2 has no -q.
        subprocess.run(["mkfs.vfat", str(image)], check=True, stdout=subprocess.DEVNULL)
        options = f"loop,uid={os.getuid()},gid={os.getgid()},umask=077"
        _run("sudo", "-n", "mount", "-o", options, str(image), str(mountpoint))
    else:
        layers = {n: scratch / n for n in ("lower", "upper", "work")}
        for layer in layers.values():
            layer.mkdir(mode=0o700)
        options = ",".join(f"{n}dir={d}" for n, d in layers.items())
        _run(
            "sudo",
            "-n",
            "mount",
            "-t",
            "overlay",
            "overlay",
            "-o",
            options,
            str(mountpoint),
        )
    try:
        # vfat's modes come from umask=077 (chmod there is EPERM); the
        # overlay's root is the upper layer, made 0700 above.
        print(oct(mountpoint.stat().st_mode), mountpoint.stat().st_uid)
        yield mountpoint
    finally:
        _run("sudo", "-n", "umount", str(mountpoint))


def _detach(device: str) -> None:
    """Eject a disk image by its device. macOS refuses while something of its
    own, such as Spotlight, has a file open on it, and an attempt that failed
    may still have unmounted it: what counts is whether the device is gone."""
    deadline = time.monotonic() + 60
    while True:
        done = subprocess.run(
            ["hdiutil", "detach", device], capture_output=True, text=True
        )
        print(f"$ hdiutil detach {device}:", done.returncode, done.stdout, done.stderr)
        if not Path(device).exists():
            return
        assert time.monotonic() < deadline, f"{device} could not be ejected"
        time.sleep(1)


@contextlib.contextmanager
def _disk_image(scratch: Path, filesystem: str, owners: str, mountpoint: Path):
    """A real ``hdiutil`` disk image of ``filesystem`` attached (never shown
    in the Finder) at ``mountpoint`` with ownership ``owners`` on or off."""
    _only_on(sys.platform == "darwin", "macOS")
    _require(shutil.which("hdiutil") is not None, "hdiutil")
    scratch.mkdir()
    mountpoint.mkdir(exist_ok=True)
    image = scratch / "volume.dmg"
    _run(
        "hdiutil",
        "create",
        "-quiet",
        "-size",
        "40m",
        "-fs",
        filesystem,
        "-volname",
        "CLX",
        str(image),
    )
    attached = subprocess.run(
        ["hdiutil", "attach", "-nobrowse", "-owners", owners]
        + ["-mountpoint", str(mountpoint), str(image)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    print(attached)
    # One line a device, the whole disk first: "/dev/disk4  GUID_partition_scheme".
    device = attached.split()[0]
    assert device.startswith("/dev/disk"), attached
    try:
        yield mountpoint
    finally:
        _detach(device)


def _refused_for_listing(directory: Path, said: str) -> None:
    (directory / "config.yml").write_text(GOOD)
    with pytest.raises(ValueError) as refused:
        config_module.trust_config_dir(directory)
    print(refused.value)
    assert said in str(refused.value)
    assert "keep this configuration in ~/.clustrix" in str(refused.value)
    assert "it cannot be listed" in str(refused.value)
    assert str(directory.resolve()) not in _listed_file()


def _trusted_as_home(home: Path) -> None:
    (home / "config.yml").write_text(GOOD)
    settings = config_module.read_settings(
        home / "config.yml", found=True, report=False
    )
    print(settings.origin)
    assert settings.origin.trusted and settings.origin.anchor is not None


@pytest.mark.parametrize("kind", ["vfat", "overlay"])
def test_a_listed_directory_on_a_linux_filesystem_not_evaluated_is_refused(
    tmp_path, kind
):
    with _linux_mount(kind, tmp_path / "mnt", tmp_path / "scratch") as mounted:
        directory = mounted / "lab-config"
        directory.mkdir(mode=0o755)
        _refused_for_listing(directory, "whose permissions are not only its mode bits")


@pytest.mark.parametrize("kind", ["vfat", "overlay"])
def test_clustrix_home_on_a_linux_filesystem_not_evaluated_is_trusted(tmp_path, kind):
    home = Path.home() / ".clustrix"
    with _linux_mount(kind, home, tmp_path / "scratch"):
        _trusted_as_home(home)


def test_a_linux_acl_grant_on_clustrix_home_is_refused():
    setfacl = _setfacl()
    home = Path.home() / ".clustrix"
    home.mkdir(mode=0o700, exist_ok=True)
    (home / "config.yml").write_text(GOOD)
    _run(setfacl, "-m", "u:nobody:rwx,m::r-x", str(home))
    with pytest.raises(ValueError, match="access control list") as refused:
        config_module.read_settings(home / "config.yml", found=True, report=False)
    print(refused.value)
    assert "setfacl -b ~/.clustrix" in str(refused.value)


def test_the_local_linux_filesystem_here_is_evaluated(tmp_path):
    """The real ``fstatfs`` and ``listxattr`` on the test's own directory
    (ext4 or tmpfs on CI): no grant, and nothing left unevaluated."""
    _only_on(sys.platform.startswith("linux"), "Linux")
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        print(os.listxattr(fd), config_module._linux_filesystem_problem(fd))
        assert config_module._descriptor_findings(fd, os.fstat(fd)) == ([], [])
    finally:
        os.close(fd)


def test_an_apfs_volume_that_honours_ownership_can_be_listed(tmp_path):
    with _disk_image(tmp_path / "scratch", "APFS", "on", tmp_path / "mnt") as mounted:
        directory = mounted / "lab-config"
        directory.mkdir(mode=0o755)
        (directory / "config.yml").write_text(GOOD)
        assert config_module.trust_config_dir(directory) == directory.resolve()
        settings = config_module.read_settings(
            directory / "config.yml", found=True, report=False
        )
        assert settings.origin.trusted


@pytest.mark.parametrize("filesystem", ["APFS", "MS-DOS FAT32"])
def test_a_listed_directory_on_a_volume_ignoring_ownership_is_refused(
    tmp_path, filesystem
):
    """``-owners off`` (``MNT_IGNORE_OWNERSHIP``): every file appears to be
    yours, whoever wrote it. FAT is refused first for its type, which is
    not on the allowlist (APFS, HFS+)."""
    with _disk_image(
        tmp_path / "scratch", filesystem, "off", tmp_path / "mnt"
    ) as mounted:
        directory = mounted / "lab-config"
        directory.mkdir(mode=0o755)
        said = (
            "volume (apfs) that ignores ownership"
            if filesystem == "APFS"
            else "filesystem (msdos) whose permissions are not only"
        )
        _refused_for_listing(directory, said)


@pytest.mark.parametrize("filesystem", ["APFS", "MS-DOS FAT32"])
def test_clustrix_home_on_a_volume_ignoring_ownership_is_trusted(tmp_path, filesystem):
    home = Path.home() / ".clustrix"
    with _disk_image(tmp_path / "scratch", filesystem, "off", home):
        # An APFS root is made 0755; FAT's is 0700 and takes no chmod.
        if stat.S_IMODE(home.stat().st_mode) & 0o022:
            home.chmod(0o700)
        _trusted_as_home(home)


@needs_macos_acls
def test_a_macos_acl_grant_on_clustrix_home_is_refused():
    home = Path.home() / ".clustrix"
    home.mkdir(mode=0o700, exist_ok=True)
    (home / "config.yml").write_text(GOOD)
    _chmod_acl(home, "everyone allow add_file")
    with pytest.raises(ValueError, match="access control list") as refused:
        config_module.read_settings(home / "config.yml", found=True, report=False)
    print(refused.value)
    assert "chmod -N ~/.clustrix" in str(refused.value)


def test_the_tier_is_the_held_directory_s_identity(tmp_path):
    """``~/.clustrix`` by ``st_dev``/``st_ino`` of the descriptor held, not by
    how its path is spelled: a symlink to it is home, a copy is not."""
    home = Path.home() / ".clustrix"
    home.mkdir(mode=0o700, exist_ok=True)
    spelled = tmp_path / "another-name"
    spelled.symlink_to(home)
    copy = tmp_path / "copy"
    copy.mkdir()
    for path, expected in ((home, True), (spelled, True), (copy, False)):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            assert config_module._is_home_identity(os.fstat(fd)) is expected, path
        finally:
            os.close(fd)


def test_a_listed_directory_is_judged_on_the_descriptor_it_was_identified_by(
    tmp_path,
):
    """Opened once, without following a symlink: a listed path that is
    now a symlink -- even to the very directory listed -- is dropped, and
    the identity the list records is that descriptor's."""
    directory = _list_then(tmp_path)
    listed = config_module._listed_entries()
    held = os.stat(directory)
    assert (listed[0]["dev"], listed[0]["ino"]) == (held.st_dev, held.st_ino)
    moved = tmp_path / "moved"
    directory.rename(moved)
    directory.symlink_to(moved)
    with pytest.warns(UserWarning, match="no longer the directory that was listed"):
        assert config_module.trusted_config_dirs() == []


def test_a_macos_filesystem_off_the_allowlist_is_not_evaluated(tmp_path):
    """Real ``fstatfs``: devfs (``/dev``) is local and honours ownership,
    and still refuses, by type. The test's own APFS directory passes."""
    _only_on(sys.platform == "darwin", "macOS")
    fd = os.open("/dev", os.O_RDONLY)
    try:
        problem = config_module._darwin_mount_problem(fd)
    finally:
        os.close(fd)
    print(problem)
    assert "filesystem (devfs) whose permissions are not only" in problem
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        assert config_module._darwin_mount_problem(fd) == ""
    finally:
        os.close(fd)


def test_an_hfs_volume_that_honours_ownership_can_be_listed(tmp_path):
    with _disk_image(tmp_path / "scratch", "HFS+", "on", tmp_path / "mnt") as mounted:
        directory = mounted / "lab-config"
        directory.mkdir(mode=0o755)
        (directory / "config.yml").write_text(GOOD)
        assert config_module.trust_config_dir(directory) == directory.resolve()
