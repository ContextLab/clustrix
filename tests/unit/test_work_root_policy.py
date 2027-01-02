"""The work-root decision, on what real hosts printed (S4).

``clustrix.work_root.judge`` is a pure function of the facts
``facts_script`` gathers. The ``ls``, ``getfacl``, ``nfs4_getfacl`` and
``getent`` text below was captured read-only on Dartmouth Discovery (DartFS,
an Isilon NFSv4 export) and on the tensor GPU hosts (XFS) for account
f002d6b; both were refused by the earlier check, falsely. It is real data,
framed the way ``facts_script`` frames it (``<nonce> <fact> <value>``), not a
stand-in for anything.

Where a fact was not captured it is said so beside it: the work directory
itself (made by clustrix, so 0700), ``/`` and Discovery's ``id -G``.
"""

import os
import subprocess

import pytest

from clustrix.executor_connections import warn_of_unread_acls
from clustrix.work_root import WorkRootRefused, facts_script, judge, parse_facts

NONCE = "0123456789abcdef"

# --- Discovery, captured -----------------------------------------------------
DISCOVERY_HOME_LS = "drwxrwx--x+ 29 404157 480987 /dartfs-hpc/rc/home/b/f002d6b"
DISCOVERY_HOME_GETFACL = "user::rwx\ngroup::rwx\nother::--x"
DISCOVERY_HOME_NFS4 = """\
A::OWNER@:rwaDdxtTnNcCoy
A::GROUP@:rxtncy
A::EVERYONE@:xtncy
A:g:rc-DartFSadmin@KIEWIT.DARTMOUTH.EDU:rwaDdxtTnNcCoy
A:g:rc-webserver@KIEWIT.DARTMOUTH.EDU:xcy"""
DISCOVERY_B_LS = "drwxrwx---+ 0 555758 /dartfs-hpc/rc/home/b"
DISCOVERY_MKHOME_NFS4 = """\
A:fd:GROUP@:rwaDdxtTnNcCoy
A:dg:Authenticated Users@KIEWIT.DARTMOUTH.EDU:rxtncy"""
DISCOVERY_RC_NFS4 = """\
A:g:Domain Users@KIEWIT.DARTMOUTH.EDU:rxtncy
A:fdg:rc-DartFSadmin@KIEWIT.DARTMOUTH.EDU:rwaDdxtTnNcCoy
A:dg:Authenticated Users@KIEWIT.DARTMOUTH.EDU:rxtncy"""
DISCOVERY_TOP_LS = "drwxr-xr-x. 0 0 /dartfs-hpc"


def _ls(mode, owner, group, path):
    """An ``ls -ldn`` line; ``facts_script`` reads only these four fields."""
    return f"{mode} 2 {owner} {group} 4096 Nov 28 12:00 {path}"


def _output(account, directories):
    """What ``facts_script`` prints: ``directories`` from the work dir up."""
    lines = [f"{NONCE} {key} {value}" for key, value in account.items()]
    for d in directories:
        lines.append(f"{NONCE} dir {d['path']}")
        lines.append(f"{NONCE} ls {d['ls']}")
        lines.append(f"{NONCE} statfs {d.get('statfs', '')}")
        lines.append(f"{NONCE} df {d.get('df', '')}")
        for kind in ("posix", "nfs4", "darwin"):
            if kind in d:
                text, status = d[kind]
                lines += [
                    f"{NONCE} begin {kind}",
                    text,
                    "",
                    f"{NONCE} end {kind} {status}",
                ]
    return "\n".join(lines) + "\n"


DISCOVERY_ACCOUNT = {
    "root": "/dartfs-hpc/rc/home/b/f002d6b/.clustrix",
    "uid": "404157",
    "gid": "480987",
    "user": "f002d6b",
    # Not captured: the account's supplementary groups. rc-users is its
    # primary group, which holds every RC user.
    "groups": "480987",
    "groupnames": "rc-users",
    # Not captured: getent's member list for rc-users. Empty here; the group
    # is not named f002d6b, so it is not private whatever getent lists.
    "getent": "",
    # Not captured: getent exits 2 when it prints nothing (no such group).
    "getentstatus": "2",
}

UNSUPPORTED = ("", 1)  # nfs4_getfacl: "Operation to request attribute not supported"


def _discovery(
    home_nfs4=DISCOVERY_HOME_NFS4,
    b_nfs4=DISCOVERY_MKHOME_NFS4,
    nfs=True,
    extra="",
    **acct,
):
    fs, df4 = ("nfs", "nfs4") if nfs else ("xfs", "xfs")
    home = "/dartfs-hpc/rc/home/b/f002d6b"
    dirs = [
        # Not captured: the work directory, as clustrix makes it.
        {
            "path": home + "/.clustrix",
            "ls": _ls("drwx------", 404157, 480987, home + "/.clustrix"),
            "statfs": fs,
            "df": f"x {df4} 1 1 1 1% /dartfs-hpc/rc/home/b",
            "posix": ("user::rwx\ngroup::---\nother::---", 0),
            "nfs4": ("A::OWNER@:rwaDxtTnNcCy\nA::GROUP@:tcy\nA::EVERYONE@:tcy", 0),
        },
        {
            "path": home,
            "ls": DISCOVERY_HOME_LS,
            "statfs": fs,
            "df": f"x {df4} 1 1 1 1% /dartfs-hpc/rc/home/b",
            "posix": (DISCOVERY_HOME_GETFACL, 0),
            "nfs4": (home_nfs4, 0),
        },
        {
            "path": "/dartfs-hpc/rc/home/b",
            "ls": DISCOVERY_B_LS.replace(" 0 555758", " 1 0 555758"),
            "statfs": fs,
            "df": f"x {df4} 1 1 1 1% /dartfs-hpc/rc/home",
            "nfs4": (b_nfs4, 0),
        },
        {
            "path": "/dartfs-hpc/rc/home",
            "ls": _ls("drwxrwx---+", 0, 555758, "/dartfs-hpc/rc/home"),
            "statfs": fs,
            "df": f"x {df4} 1 1 1 1% /dartfs-hpc/rc/home",
            "nfs4": (DISCOVERY_MKHOME_NFS4, 0),
        },
        {
            "path": "/dartfs-hpc/rc",
            "ls": _ls("drwxrwx---+", 0, 555758, "/dartfs-hpc/rc"),
            "statfs": fs,
            "df": f"x {df4} 1 1 1 1% /dartfs-hpc/rc",
            "nfs4": (DISCOVERY_RC_NFS4, 0),
        },
        {
            "path": "/dartfs-hpc",
            "ls": DISCOVERY_TOP_LS.replace(" 0 0", " 1 0 0"),
            "statfs": "xfs",
            "nfs4": UNSUPPORTED,
        },
        # Not captured: / on RHEL.
        {"path": "/", "ls": _ls("dr-xr-xr-x.", 0, 0, "/"), "statfs": "xfs"},
    ]
    return parse_facts(_output({**DISCOVERY_ACCOUNT, **acct}, dirs) + extra, NONCE)


def _refused(facts, build_directory=False):
    with pytest.raises(WorkRootRefused) as refused:
        judge(facts, build_directory)
    message = str(refused.value)
    print(message)
    assert message.startswith("clustrix: ")
    assert message.endswith("Set remote_work_dir to a directory of your own.")
    return message


def test_discovery_is_accepted():
    assert judge(_discovery()) == []


def test_discovery_by_its_mode_bits_alone_is_refused():
    """What the earlier check did: the NFSv4 ACL is what makes it pass."""
    message = _refused(_discovery(nfs=False))
    assert "drwxrwx--x" in message and "group 480987" in message


def test_discovery_everyone_with_write_is_refused():
    acl = DISCOVERY_HOME_NFS4.replace("A::EVERYONE@:xtncy", "A::EVERYONE@:wxtncy")
    message = _refused(_discovery(home_nfs4=acl))
    assert "A::EVERYONE@:wxtncy" in message
    assert message.startswith(
        "clustrix: /dartfs-hpc/rc/home/b/f002d6b, above the work directory"
    )


def test_discovery_named_group_the_user_is_in_with_write_is_refused():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:rc-users@KIEWIT.DARTMOUTH.EDU:rwaxtncy"
    assert "a group you are in" in _refused(_discovery(home_nfs4=acl))


def test_discovery_named_group_is_matched_case_insensitively():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:RC-Users@KIEWIT.DARTMOUTH.EDU:axtncy"
    _refused(_discovery(home_nfs4=acl))


def test_discovery_named_group_with_a_space_counts_as_one_you_are_in():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:Domain Users@KIEWIT.DARTMOUTH.EDU:Dxtncy"
    _refused(_discovery(home_nfs4=acl, groupnames="rc-users domain users"))


def test_discovery_group_at_with_write_for_a_group_the_user_is_in_is_refused():
    """GROUP@ is the owning group, rc-users here, which holds every user."""
    acl = DISCOVERY_HOME_NFS4.replace("A::GROUP@:rxtncy", "A::GROUP@:rwxtncy")
    message = _refused(_discovery(home_nfs4=acl))
    assert "GROUP@" in message and "480987" in message


def test_discovery_root_delegated_group_is_refused_when_the_user_is_a_member():
    """``b`` is root's and its GROUP@ (rc-mkhome) may write: trusted only
    because the account is not in rc-mkhome."""
    _refused(_discovery(groups="480987 555758"))


def test_discovery_named_user_with_write_is_refused():
    acl = DISCOVERY_HOME_NFS4 + "\nA::f006f0v@KIEWIT.DARTMOUTH.EDU:rwaxtncy"
    assert "f006f0v" in _refused(_discovery(home_nfs4=acl))


def test_discovery_delete_and_write_acl_count_as_write():
    for perms in ("Dx", "dx", "Cx", "ox"):
        acl = DISCOVERY_HOME_NFS4.replace("A::EVERYONE@:xtncy", f"A::EVERYONE@:{perms}")
        _refused(_discovery(home_nfs4=acl))


def test_discovery_deny_and_inherit_only_aces_grant_nothing():
    acl = DISCOVERY_HOME_NFS4 + "\nD::EVERYONE@:rwaD\nA:fdi:EVERYONE@:rwaD"
    assert judge(_discovery(home_nfs4=acl)) == []


def test_discovery_an_unparseable_ace_is_refused():
    acl = DISCOVERY_HOME_NFS4 + "\nA::EVERYONE@:rwQ"
    assert "could not read" in _refused(_discovery(home_nfs4=acl))


# --- tensor, captured ----------------------------------------------------------
TENSOR_ACCOUNT = {
    "root": "/home/f002d6b/.clustrix/usecases",
    "uid": "1002",
    "gid": "1003",
    "user": "f002d6b",
    "groups": "1003",
    "groupnames": "f002d6b",
    "getent": "f002d6b:x:1003:",
    # Not captured: getent printed the group, so it exited 0.
    "getentstatus": "0",
}


def _tensor(
    home_mode="drwx------",
    work_mode="drwxrwxr-x.",
    clustrix_mode="drwxrwxr-x.",
    **acct,
):
    dirs = [
        {
            "path": "/home/f002d6b/.clustrix/usecases",
            "ls": _ls(work_mode, 1002, 1003, "/home/f002d6b/.clustrix/usecases"),
            "statfs": "xfs",
        },
        {
            "path": "/home/f002d6b/.clustrix",
            "ls": _ls(clustrix_mode, 1002, 1003, "/home/f002d6b/.clustrix"),
            "statfs": "xfs",
        },
        {
            "path": "/home/f002d6b",
            "ls": _ls(home_mode + ".", 1002, 1003, "/home/f002d6b"),
            "statfs": "xfs",
        },
        {"path": "/home", "ls": _ls("drwxr-xr-x.", 0, 0, "/home"), "statfs": "xfs"},
        {"path": "/", "ls": _ls("dr-xr-xr-x.", 0, 0, "/"), "statfs": "xfs"},
    ]
    return parse_facts(_output({**TENSOR_ACCOUNT, **acct}, dirs), NONCE)


def test_tensor_is_accepted():
    assert judge(_tensor()) == []


def test_tensor_group_write_under_a_barrier_is_accepted_even_if_not_private():
    """``~`` is 0700: no one else reaches ``~/.clustrix``. The work directory
    itself must still be private, so it is 0700 here."""
    assert judge(_tensor(work_mode="drwx------.", getent="f002d6b:x:1003:alice")) == []


def test_a_non_private_group_with_an_extra_member_is_refused():
    message = _refused(_tensor(getent="f002d6b:x:1003:alice"))
    assert message.startswith(
        "clustrix: the work directory /home/f002d6b/.clustrix/usecases can be "
        "written to by other users"
    )
    assert "drwxrwxr-x" in message and "group 1003" in message


def test_a_group_not_named_for_the_user_is_refused():
    _refused(_tensor(getent="lab:x:1003:"))


def test_other_write_with_no_barrier_above_is_refused():
    facts = _tensor(
        home_mode="drwxr-xr-x", clustrix_mode="drwxrwxrwx.", work_mode="drwx------."
    )
    message = _refused(facts)
    assert message.startswith(
        "clustrix: /home/f002d6b/.clustrix, above the work directory "
        "/home/f002d6b/.clustrix/usecases, can be written to by other users "
        "(mode drwxrwxrwx: other users) without the sticky bit"
    )


def test_group_write_is_refused_when_the_home_does_not_bar_the_way():
    facts = _tensor(home_mode="drwxr-xr-x", work_mode="drwx------.", getent="")
    assert "/home/f002d6b/.clustrix, above the work directory" in _refused(facts)


def test_other_write_below_a_barrier_is_still_refused():
    """Only group write is excused below a barrier."""
    dirs = [
        {"path": "/b/w", "ls": _ls("drwx------", 1002, 1003, "/b/w")},
        {"path": "/b", "ls": _ls("drwxrwxrwx", 1002, 1003, "/b")},
        {"path": "/", "ls": _ls("drwx------", 0, 0, "/")},
    ]
    facts = parse_facts(_output({**TENSOR_ACCOUNT, "root": "/b/w"}, dirs), NONCE)
    _refused(facts)


def test_facts_missing_the_ancestors_are_refused():
    text = _output(TENSOR_ACCOUNT, [])
    with pytest.raises(WorkRootRefused, match="could not read"):
        parse_facts(text, NONCE)


def test_a_banner_before_the_facts_is_skipped_and_a_line_after_them_refused():
    text = "Welcome!\n" + _output(
        {**TENSOR_ACCOUNT, "root": "/"},
        [{"path": "/", "ls": _ls("drwxr-xr-x", 1002, 1003, "/")}],
    )
    assert parse_facts(text, NONCE).account.uid == 1002
    with pytest.raises(WorkRootRefused, match="an unexpected line"):
        parse_facts(text + "deadbeef uid 0\n", NONCE)


# --- tightened after review ----------------------------------------------------


@pytest.mark.parametrize(
    "who",
    [
        "Authenticated Users@KIEWIT.DARTMOUTH.EDU",
        "Domain Users@KIEWIT.DARTMOUTH.EDU",
        "everyone@KIEWIT.DARTMOUTH.EDU",
        "Users@X",
        "Domain Computers@X",
        "INTERACTIVE@X",
        "Network@X",
        "Anonymous Logon@X",
        "@KIEWIT.DARTMOUTH.EDU",
        "123456@KIEWIT.DARTMOUTH.EDU",
        "S-1-5-11@KIEWIT.DARTMOUTH.EDU",
    ],
)
def test_a_broad_or_unresolved_named_group_with_write_is_refused(who):
    """``id -Gn`` does not list well-known groups, so not seeing one there
    says nothing about membership."""
    acl = DISCOVERY_HOME_NFS4 + f"\nA:g:{who}:rwaxtncy"
    assert who in _refused(_discovery(home_nfs4=acl))


def test_a_special_principal_flagged_as_a_group_is_refused():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:EVERYONE@:rwaxtncy"
    assert "A:g:EVERYONE@" in _refused(_discovery(home_nfs4=acl))


def _plain(dirs, **acct):
    return parse_facts(_output({**TENSOR_ACCOUNT, **acct}, dirs), NONCE)


def test_group_write_on_a_root_owned_directory_of_group_0_is_refused():
    """Root delegates through a group other than its own."""
    facts = _plain(
        [
            {"path": "/srv/w", "ls": _ls("drwx------", 1002, 1003, "/srv/w")},
            {"path": "/srv", "ls": _ls("drwxrwxr-x", 0, 0, "/srv")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/srv/w",
    )
    assert "/srv, above the work directory" in _refused(facts)


def test_group_write_on_a_root_owned_directory_delegated_to_another_group_passes():
    facts = _plain(
        [
            {"path": "/srv/w", "ls": _ls("drwx------", 1002, 1003, "/srv/w")},
            {"path": "/srv", "ls": _ls("drwxrwxr-x", 0, 555, "/srv")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/srv/w",
    )
    assert judge(facts) == []


def _darwin_facts(listing, mode="drwxr-xr-x@"):
    return _plain(
        [
            {"path": "/d/w", "ls": _ls("drwx------", 1002, 1003, "/d/w")},
            {
                "path": "/d",
                "ls": _ls(mode, 1002, 1003, "/d"),
                "statfs": "-c",
                "darwin": (f"{mode} 3 f002d6b staff 96 Nov 28 21:47 /d\n{listing}", 0),
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/d/w",
    )


@pytest.mark.parametrize("mode", ["drwxr-xr-x@", "drwxr-xr-x+"])
@pytest.mark.parametrize(
    "right",
    [
        "write",
        "add_file",
        "add_subdirectory",
        "delete",
        "delete_child",
        "writesecurity",
        "chown",
    ],
)
def test_a_macos_acl_granting_write_to_another_principal_is_refused(mode, right):
    facts = _darwin_facts(f" 0: user:alice allow list,{right},search", mode)
    assert "user:alice" in _refused(facts)


def test_a_macos_acl_naming_only_this_account_or_denying_is_accepted():
    facts = _darwin_facts(
        " 0: user:f002d6b allow list,add_file,delete_child\n"
        " 1: group:everyone deny delete"
    )
    assert judge(facts) == []


def test_an_unparseable_macos_acl_entry_is_refused():
    assert "could not read" in _refused(_darwin_facts(" 0: user:alice permit all"))


def test_on_nfs_getfacl_never_stands_in_for_the_nfs4_acl():
    """The POSIX view there is synthesized from the NFSv4 ACL, so the barrier
    it would show is not what the server enforces: unread, not a barrier."""
    facts = _plain(
        [
            {"path": "/h/c/w", "ls": _ls("drwx------", 1002, 1003, "/h/c/w")},
            {"path": "/h/c", "ls": _ls("drwxrwxr-x", 1002, 500, "/h/c")},
            {
                "path": "/h",
                "ls": _ls("drwx------+", 1002, 1003, "/h"),
                "statfs": "nfs",
                "posix": ("user::rwx\ngroup::---\nmask::---\nother::---", 0),
                "nfs4": UNSUPPORTED,
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/c/w",
    )
    assert "/h/c, above the work directory" in _refused(facts)


def test_on_nfs_an_unreadable_nfs4_acl_is_warned_about():
    facts = _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
            {
                "path": "/h",
                "ls": _ls("drwxr-xr-x+", 1002, 1003, "/h"),
                "statfs": "nfs",
                "posix": ("user::rwx\ngroup::r-x\nmask::r-x\nother::r-x", 0),
                "nfs4": UNSUPPORTED,
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )
    assert judge(facts) == ["/h"]


def test_a_posix_acl_with_no_named_or_mask_entry_is_unread():
    facts = _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
            {
                "path": "/h",
                "ls": _ls("drwxr-xr-x+", 1002, 1003, "/h"),
                "posix": ("user::rwx\ngroup::r-x\nother::r-x", 0),
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )
    assert judge(facts) == ["/h"]


@pytest.mark.parametrize("bad", ["\n", "\r", "\x1b", "\x85", " ", " "])
def test_a_work_dir_with_a_control_character_is_refused_before_sending(bad):
    with pytest.raises(WorkRootRefused, match="control or line-separator"):
        facts_script(f"/home/x/a{bad}b", NONCE)


@pytest.mark.parametrize("bad", ["\r", "\x1c", " "])
def test_a_fact_with_a_control_character_is_refused(bad):
    text = _output(
        {**TENSOR_ACCOUNT, "root": f"/a{bad}b"},
        [
            {"path": f"/a{bad}b", "ls": _ls("drwx------", 1002, 1003, f"/a{bad}b")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
    )
    with pytest.raises(WorkRootRefused, match="control character"):
        parse_facts(text, NONCE)


@pytest.mark.skipif(
    os.name == "nt",
    reason="runs the facts script under /bin/sh on a directory whose name holds "
    "a control character; Windows has neither",
)
def test_the_host_refuses_a_work_dir_that_resolves_to_a_control_character(tmp_path):
    """Real shell, real directories: a clean path that links to a bad one."""
    bad = tmp_path / "a\x01b"
    bad.mkdir()
    link = tmp_path / "clean"
    link.symlink_to(bad)

    done = subprocess.run(
        ["/bin/sh", "-c", facts_script(str(link), NONCE)],
        capture_output=True,
        text=True,
    )
    print(done.stdout, done.stderr)
    assert done.returncode == 1
    assert "control or line-separator character" in done.stderr
    assert f"{NONCE} root" not in done.stdout


# --- second review round -------------------------------------------------------


def _nfs_home(df, posix, home_mode="drwx------+"):
    """/h on NFS whose nfs4_getfacl failed; below it a group-writable /h/c."""
    return _plain(
        [
            {"path": "/h/c/w", "ls": _ls("drwx------", 1002, 1003, "/h/c/w")},
            {"path": "/h/c", "ls": _ls("drwxrwxr-x", 1002, 500, "/h/c")},
            {
                "path": "/h",
                "ls": _ls(home_mode, 1002, 1003, "/h"),
                "statfs": "nfs",
                "df": df,
                "posix": (posix, 0),
                "nfs4": UNSUPPORTED,
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/c/w",
    )


def test_on_nfs4_a_getfacl_entry_granting_write_still_refuses():
    """Unread for trust, but what getfacl does show is used to refuse."""
    facts = _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
            {
                "path": "/h",
                "ls": _ls("drwxr-xr-x+", 1002, 1003, "/h"),
                "statfs": "nfs",
                "df": "srv:/h nfs4 1 1 1 1% /h",
                "posix": (
                    "user::rwx\nuser:2001:rwx\ngroup::r-x\nmask::rwx\nother::r-x",
                    0,
                ),
                "nfs4": UNSUPPORTED,
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )
    assert "user:2001:rwx" in _refused(facts)


def test_on_nfs3_getfacl_is_no_barrier():
    """df says nfs, not nfs4. What getfacl shows there is the client's
    reading of the server's answer: it may refuse, never trust, so the 0700
    home with an ACL naming only this account is not a barrier. (The second
    review round accepted this; the third made it a refusal.)"""
    facts = _nfs_home(
        "srv:/h nfs 1 1 1 1% /h",
        "user::rwx\nuser:1002:rwx\ngroup::---\nmask::rwx\nother::---",
    )
    assert "/h/c, above the work directory" in _refused(facts)


def test_on_nfs3_a_getfacl_entry_granting_write_still_refuses():
    facts = _nfs_home(
        "srv:/h nfs 1 1 1 1% /h",
        "user::rwx\nuser:2001:rwx\ngroup::---\nmask::rwx\nother::---",
    )
    assert "user:2001:rwx" in _refused(facts)


@pytest.mark.parametrize(
    "statfs, df, expected",
    [
        ("nfs", "srv:/export nfs4 10 1 9 10% /h", "nfs4"),
        ("nfs", "srv:/export nfs 10 1 9 10% /h", "nfs3"),
        # A device name with spaces: the type is read from the right.
        ("nfs", "my server:/a b nfs4 10 1 9 10% /h", "nfs4"),
        ("xfs", "/dev/sda1 xfs 10 1 9 10% /", "xfs"),
        # stat and df disagree about NFS, or df cannot be read.
        ("xfs", "srv:/export nfs4 10 1 9 10% /h", "nfs?"),
        ("nfs", "/dev/sda1 xfs 10 1 9 10% /", "nfs?"),
        ("xfs", "a line df wrapped", "nfs?"),
        ("nfs", "", "nfs?"),
    ],
)
def test_the_filesystem_type(statfs, df, expected):
    facts = _plain(
        [{"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/"), "statfs": statfs, "df": df}],
        root="/",
    )
    assert facts.directories[0].fs == expected


def test_a_df_type_hidden_by_a_spaced_device_name_is_still_nfs4():
    """``split()[1]`` read ``server:/a`` here as the type: not NFS, so the
    synthesized getfacl view was trusted as a barrier."""
    facts = _nfs_home(
        "my server:/a b nfs4 10 1 9 10% /h",
        "user::rwx\nuser:1002:rwx\ngroup::---\nmask::rwx\nother::---",
    )
    assert facts.directories[2].fs == "nfs4"
    assert "/h/c, above the work directory" in _refused(facts)


@pytest.mark.parametrize(
    "who", ["f002d6b@OTHER.EDU", "OTHER\\f002d6b", "root@OTHER.EDU", "1002@X"]
)
def test_a_named_user_with_a_domain_is_not_this_account(who):
    """A domain the check cannot verify: maybe another account of that name."""
    acl = DISCOVERY_HOME_NFS4 + f"\nA::{who}:rwaxtncy"
    assert who in _refused(_discovery(home_nfs4=acl))


def test_a_private_group_named_with_a_domain_is_not_trusted():
    acl = TENSOR_NFS4 + "\nA:g:f002d6b@OTHER.EDU:rwaxtncy"
    assert "f002d6b@OTHER.EDU" in _refused(_tensor_nfs4(acl))


def test_a_private_group_named_bare_is_trusted():
    assert judge(_tensor_nfs4(TENSOR_NFS4 + "\nA:g:f002d6b:rwaxtncy")) == []


def test_a_domain_qualified_owner_does_not_make_a_barrier():
    """Only OWNER@ or this account, unqualified, may search a barrier."""
    home = {
        "ls": _ls("drwx------+", 1002, 1003, "/h"),
        "statfs": "nfs",
        "df": "srv:/h nfs4 10 1 9 10% /h",
        "nfs4": ("A::OWNER@:rwaDxtcy\nA::f002d6b@OTHER.EDU:x", 0),
    }
    assert "/h/c, above the work directory" in _refused(_below(home))


def test_on_nfs4_an_unread_acl_is_warned_about_whatever_ls_shows():
    """No ``+``, sticky or not: the NFSv4 ACL is what is enforced there."""
    for mode in ("drwxr-xr-x", "drwxrwxrwt"):
        facts = _plain(
            [
                {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
                {
                    "path": "/h",
                    "ls": _ls(mode, 0, 0, "/h"),
                    "statfs": "nfs",
                    "df": "srv:/h nfs4 10 1 9 10% /h",
                    "nfs4": UNSUPPORTED,
                },
                {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
            ],
            root="/h/w",
        )
        assert judge(facts) == ["/h"], mode


def test_an_unread_acl_is_said_once_for_each_path_and_host(caplog):
    """The check runs for the job root, ``tools/`` and ``envs/`` of every job,
    and each run repeated the same sentence about the same ancestor."""
    host = "once.example.edu"
    with caplog.at_level("WARNING", logger="clustrix.executor_connections"):
        for _ in range(3):
            warn_of_unread_acls(["/h", "/h/w"], host)
        warn_of_unread_acls(["/h"], "other." + host)
    said = [record.getMessage().split(" has an ACL")[0] for record in caplog.records]
    assert said == [f"/h on {host}", f"/h/w on {host}", f"/h on other.{host}"]


def test_on_nfs4_an_unread_acl_is_never_a_barrier():
    home = {
        "ls": _ls("drwx------", 1002, 1003, "/h"),
        "statfs": "nfs",
        "df": "srv:/h nfs4 10 1 9 10% /h",
        "nfs4": UNSUPPORTED,
    }
    assert "/h/c, above the work directory" in _refused(_below(home))


#: An NFSv4 home for the tensor account, for the private-group cases.
TENSOR_NFS4 = "A::OWNER@:rwaDxtTcCy\nA::GROUP@:tcy\nA::EVERYONE@:tcy"


def _tensor_nfs4(acl):
    return _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
            {
                "path": "/h",
                "ls": _ls("drwx------+", 1002, 1003, "/h"),
                "statfs": "nfs",
                "df": "srv:/h nfs4 10 1 9 10% /h",
                "nfs4": (acl, 0),
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )


def test_nfs_of_unknown_version_is_never_a_barrier_by_getfacl():
    facts = _nfs_home("", "user::rwx\nuser:1002:rwx\ngroup::---\nmask::rwx\nother::---")
    assert "/h/c, above the work directory" in _refused(facts)


def _sticky_darwin(listing):
    return _plain(
        [
            {"path": "/t/w", "ls": _ls("drwx------", 1002, 1003, "/t/w")},
            {
                "path": "/t",
                "ls": _ls("drwxrwxrwt@", 0, 0, "/t"),
                "darwin": (
                    f"drwxrwxrwt@ 3 root wheel 96 Nov 28 21:47 /t\n{listing}",
                    0,
                ),
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/t/w",
    )


@pytest.mark.parametrize("right", ["delete_child", "delete", "writesecurity", "chown"])
def test_a_sticky_ancestor_is_still_judged_by_its_macos_acl(right):
    assert "user:alice" in _refused(_sticky_darwin(f" 0: user:alice allow {right}"))


def test_a_sticky_ancestor_lets_others_add_entries():
    assert judge(_sticky_darwin(" 0: user:alice allow add_file,add_subdirectory")) == []


#: Captured with ``ls -lde`` on macOS 26 (Darwin 25.6.0), on a directory made
#: under one given ``chmod +a "group:everyone deny delete,directory_inherit"``
#: and then ``chmod +a "user:root allow add_file"``.
DARWIN_INHERITED = (
    " 0: user:root allow add_file\n"
    " 1: group:everyone inherited deny delete,directory_inherit"
)


def test_a_real_inherited_macos_entry_is_read():
    assert judge(_darwin_facts(DARWIN_INHERITED)) == []


def test_an_inherited_entry_for_this_account_is_trusted():
    """``inherited`` is a token, not part of the principal's name."""
    facts = _darwin_facts(" 0: user:f002d6b inherited allow add_file,delete_child")
    assert judge(facts) == []


def test_an_inherited_entry_for_another_account_is_refused():
    facts = _darwin_facts(" 0: user:alice inherited allow add_file")
    assert "user:alice inherited allow" in _refused(facts)


def _below(home):
    """``home`` above a group-writable directory above a private work dir."""
    return _plain(
        [
            {"path": "/h/c/w", "ls": _ls("drwx------", 1002, 1003, "/h/c/w")},
            {"path": "/h/c", "ls": _ls("drwxrwxr-x", 1002, 500, "/h/c")},
            {"path": "/h", **home},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/c/w",
    )


def test_an_at_marker_without_a_macos_listing_is_unread_and_no_barrier():
    home = {"ls": _ls("drwx------@", 1002, 1003, "/h")}
    assert "/h/c, above the work directory" in _refused(_below(home))
    alone = _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
            {"path": "/h", **home},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )
    assert judge(alone) == ["/h"]


def test_a_plus_marker_whose_macos_listing_has_no_entry_is_unread_and_no_barrier():
    home = {
        "ls": _ls("drwx------+", 1002, 1003, "/h"),
        "darwin": ("drwx------+ 3 f002d6b staff 96 Nov 28 21:47 /h", 0),
    }
    assert "/h/c, above the work directory" in _refused(_below(home))


@pytest.mark.parametrize(
    "who",
    [
        "KIEWIT\\Authenticated Users@KIEWIT.DARTMOUTH.EDU",
        "KIEWIT\\Domain Users",
        "nobody@X",
        "nogroup@X",
        "BATCH@X",
        "Dialup@X",
        "This Organization@X",
        "Authenticated_Users@X",
        "authenticated-users@X",
    ],
)
def test_broad_principals_are_refused_whatever_their_domain_spelling(who):
    acl = DISCOVERY_HOME_NFS4 + f"\nA:g:{who}:rwaxtncy"
    assert who in _refused(_discovery(home_nfs4=acl))


def test_membership_ignores_a_domain_prefix_on_the_principal():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:KIEWIT\\rc-users@KIEWIT.DARTMOUTH.EDU:axtncy"
    assert "a group you are in" in _refused(_discovery(home_nfs4=acl))


def test_membership_ignores_a_domain_suffix_in_id_gn():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:rc-users@KIEWIT.DARTMOUTH.EDU:axtncy"
    facts = _discovery(home_nfs4=acl, groupnames="rc-users@kiewit.dartmouth.edu")
    assert "a group you are in" in _refused(facts)


def _grp(status, who):
    return f"{NONCE} grp {status} {who}\n"


def test_where_getent_knows_some_acl_groups_an_unknown_one_is_refused():
    acl = DISCOVERY_HOME_NFS4 + "\nA:g:rc-ghost@KIEWIT.DARTMOUTH.EDU:rwaxtncy"
    extra = _grp(0, "rc-DartFSadmin@KIEWIT.DARTMOUTH.EDU") + _grp(
        2, "rc-ghost@KIEWIT.DARTMOUTH.EDU"
    )
    assert "getent does not know" in _refused(_discovery(home_nfs4=acl, extra=extra))


def test_where_getent_knows_the_writing_groups_discovery_is_accepted():
    extra = (
        _grp(0, "rc-DartFSadmin@KIEWIT.DARTMOUTH.EDU")
        + _grp(2, "rc-webserver@KIEWIT.DARTMOUTH.EDU")
        + _grp(2, "Authenticated Users@KIEWIT.DARTMOUTH.EDU")
    )
    assert judge(_discovery(extra=extra)) == []


def test_where_getent_knows_no_acl_group_the_membership_rule_stands():
    """As for AD groups on hosts whose getent does not enumerate them."""
    extra = _grp(2, "rc-DartFSadmin@KIEWIT.DARTMOUTH.EDU") + _grp(
        2, "rc-webserver@KIEWIT.DARTMOUTH.EDU"
    )
    assert judge(_discovery(extra=extra)) == []


# --- fourth review round -------------------------------------------------------


def _nfs3_home(mode="drwx------"):
    return {
        "ls": _ls(mode, 1002, 1003, "/h"),
        "statfs": "nfs",
        "df": "srv:/h nfs 10 1 9 10% /h",
    }


def test_on_nfs3_without_an_acl_marker_the_directory_is_unread():
    facts = _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w")},
            {"path": "/h", **_nfs3_home("drwxr-xr-x")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )
    assert judge(facts) == ["/h"]


def test_on_nfs3_without_an_acl_marker_a_0700_home_is_no_barrier():
    assert "/h/c, above the work directory" in _refused(_below(_nfs3_home()))


def test_a_named_user_differing_only_in_case_is_not_this_account():
    acl = TENSOR_NFS4 + "\nA::F002D6B:rwaxtncy"
    assert "F002D6B" in _refused(_tensor_nfs4(acl))


def test_a_private_group_differing_only_in_case_is_not_trusted():
    acl = TENSOR_NFS4 + "\nA:g:F002D6B:rwaxtncy"
    assert "F002D6B" in _refused(_tensor_nfs4(acl))


def test_a_named_user_differing_only_in_case_does_not_make_a_barrier():
    home = {
        "ls": _ls("drwx------+", 1002, 1003, "/h"),
        "statfs": "nfs",
        "df": "srv:/h nfs4 10 1 9 10% /h",
        "nfs4": ("A::OWNER@:rwaDxtcy\nA::F002D6B:x", 0),
    }
    assert "/h/c, above the work directory" in _refused(_below(home))


def test_this_account_named_exactly_is_trusted_and_makes_a_barrier():
    home = {
        "ls": _ls("drwx------+", 1002, 1003, "/h"),
        "statfs": "nfs",
        "df": "srv:/h nfs4 10 1 9 10% /h",
        "nfs4": ("A::OWNER@:rwaDxtcy\nA::f002d6b:rwaDx", 0),
    }
    assert judge(_below(home)) == []


# --- tools/ and envs/: what is in them is run ---------------------------------


def _build_refused(facts):
    with pytest.raises(WorkRootRefused) as refused:
        judge(facts, build_directory=True)
    print(refused.value)
    return refused.value


def test_a_private_group_build_directory_is_moved_aside_not_reused():
    """tensor01's envs/: 0775, its private group, in a 0700 home. Fine for
    the job root; on a build directory no group's write is trusted, and only
    the directory itself is at fault, so it may be renamed away."""
    facts = _tensor()
    assert judge(facts) == []
    refused = _build_refused(facts)
    assert str(refused).startswith(
        "clustrix: the work directory /home/f002d6b/.clustrix/usecases can be "
        "written to by other users (mode drwxrwxr-x: group 1003)."
    )
    assert refused.only_the_directory


def test_a_0700_build_directory_under_a_private_group_ancestor_is_accepted():
    """The ancestors (0775 ~/.clustrix, private group) are judged as usual."""
    assert judge(_tensor(work_mode="drwx------."), build_directory=True) == []


def test_a_build_directory_refused_for_an_ancestor_is_not_moved_aside():
    facts = _tensor(
        home_mode="drwxr-xr-x", clustrix_mode="drwxrwxrwx.", work_mode="drwx------."
    )
    assert not _build_refused(facts).only_the_directory


def test_a_build_directory_whose_acl_went_unread_is_refused_not_warned():
    """On NFS with no NFSv4 ACL read: the job root warns, a build directory
    refuses -- it is neither chmodded nor reused."""
    nfs = {"statfs": "nfs", "df": "srv:/h nfs4 1 1 1 1% /h", "nfs4": UNSUPPORTED}
    facts = _plain(
        [
            {"path": "/h/w", "ls": _ls("drwx------", 1002, 1003, "/h/w"), **nfs},
            {"path": "/h", "ls": _ls("drwx------", 1002, 1003, "/h"), **nfs},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
    )
    assert judge(facts) == ["/h", "/h/w"], "the job root only warns"
    refused = _build_refused(facts)
    assert str(refused).startswith(
        "clustrix: the work directory /h/w has an ACL that could not be read, "
        "and what is in it is run as it stands."
    )
    assert refused.only_the_directory


def test_a_build_directory_another_account_owns_may_be_moved_aside():
    facts = _tensor(work_mode="drwx------.")
    # The work directory, not its ancestors, belongs to another account.
    text = _output(
        TENSOR_ACCOUNT,
        [
            {
                "path": d.path,
                "ls": _ls(
                    d.mode + d.acl_marker,
                    1009 if d.path == facts.root else d.uid,
                    d.gid,
                    d.path,
                ),
                "statfs": "xfs",
            }
            for d in facts.directories
        ],
    )
    refused = _build_refused(parse_facts(text, NONCE))
    assert "is not this account's" in str(refused)
    assert refused.only_the_directory


def test_a_private_group_is_not_proven_when_getent_failed():
    """The member listing is printed but the lookup failed: nothing proven."""
    message = _refused(_tensor(getentstatus="2"))
    assert "drwxrwxr-x" in message and "group 1003" in message


def test_root_delegation_is_never_trusted_for_the_root_account():
    """A root-owned directory writable by a group root is not in harms no
    other account -- but it does root, whose directory it could replace."""
    facts = _plain(
        [
            {"path": "/srv/w", "ls": _ls("drwx------", 0, 0, "/srv/w")},
            {"path": "/srv", "ls": _ls("drwxrwxr-x", 0, 555, "/srv")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/srv/w",
        uid="0",
        gid="0",
        user="root",
        groups="0",
        groupnames="root",
        getent="root:x:0:",
    )
    message = _refused(facts)
    assert message.startswith(
        "clustrix: /srv, above the work directory /srv/w, can be written to by "
        "other users (mode drwxrwxr-x: group 555)"
    )


def test_a_root_owned_work_directory_is_never_root_delegated():
    """Delegation is for ancestors: as root, a 0775 work directory of a group
    root is not in was trusted as "root delegated it"."""
    facts = _plain(
        [
            {"path": "/srv/w", "ls": _ls("drwxrwxr-x", 0, 555, "/srv/w")},
            {"path": "/srv", "ls": _ls("drwxr-xr-x", 0, 0, "/srv")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/srv/w",
        uid="0",
        gid="0",
        user="root",
        groups="0",
        groupnames="root",
        getent="root:x:0:",
    )
    for build_directory in (False, True):
        with pytest.raises(WorkRootRefused) as refused:
            judge(facts, build_directory)
        assert str(refused.value).startswith(
            "clustrix: the work directory /srv/w can be written to by other "
            "users (mode drwxrwxr-x: group 555)."
        )


# --- NFSv4 named groups: delegation, only on an ancestor ----------------------
ADMIN_ACE = "A:g:rc-DartFSadmin@KIEWIT.DARTMOUTH.EDU:rwaDdxtTnNcCoy"
OWNER_ONLY = "A::OWNER@:rwaDdxtTnNcCoy"


def _nfs4_facts(work_acl, above_acl=OWNER_ONLY, above_owner=1002, **acct):
    nfs = {"statfs": "nfs", "df": "srv:/h nfs4 1 1 1 1% /h"}
    owner = acct.get("uid", "1002")
    return _plain(
        [
            {
                "path": "/h/w",
                "ls": _ls("drwx------", owner, 1003, "/h/w"),
                "nfs4": (work_acl, 0),
                **nfs,
            },
            {
                "path": "/h",
                "ls": _ls("drwxr-xr-x", above_owner, 1003, "/h"),
                "nfs4": (above_acl, 0),
                **nfs,
            },
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/h/w",
        **acct,
    )


def test_a_named_group_ace_on_the_work_directory_is_a_writer():
    """Discovery's admin ACE, if it were on the work directory itself: what
    is in it is run, so no delegation is assumed there."""
    message = _refused(_nfs4_facts(f"{OWNER_ONLY}\n{ADMIN_ACE}"))
    assert message.startswith(
        f"clustrix: the work directory /h/w can be written to by other users "
        f"(ACE {ADMIN_ACE})."
    )


@pytest.mark.parametrize("owner", [1002, 0])
def test_a_named_group_ace_on_an_ancestor_root_or_you_own_is_delegation(owner):
    """As on Discovery: rc-DartFSadmin on the home (this account's) and on
    /dartfs-hpc/rc (root's)."""
    facts = _nfs4_facts(OWNER_ONLY, f"{OWNER_ONLY}\n{ADMIN_ACE}", owner)
    assert judge(facts) == []
    assert judge(facts, build_directory=True) == []


def test_a_named_group_ace_is_never_delegation_for_root():
    facts = _nfs4_facts(
        OWNER_ONLY,
        f"{OWNER_ONLY}\n{ADMIN_ACE}",
        0,
        uid="0",
        gid="0",
        user="root",
        groups="0",
        groupnames="root",
        getent="root:x:0:",
    )
    assert "/h, above the work directory /h/w" in _refused(facts)


@pytest.mark.parametrize("ace", ["A:g:f002d6b:rwaDdxtTnNcCoy", "A::GROUP@:rwaDx"])
def test_the_private_group_is_trusted_on_the_job_root_not_a_build_directory(ace):
    facts = _nfs4_facts(f"{OWNER_ONLY}\n{ace}")
    assert judge(facts) == []
    assert _build_refused(facts).only_the_directory


def test_for_a_build_directory_the_private_group_is_trusted_on_no_ancestor():
    """tensor's 0775 ~/.clustrix and work root, private group, but a home
    others can search: the job root is accepted, a build directory below it
    is not -- and it is an ancestor at fault, so nothing may be moved aside.
    (With tensor's 0700 home the barrier excuses them: test above.)"""
    facts = _tensor(home_mode="drwxr-xr-x", work_mode="drwx------.")
    assert judge(facts) == []
    refused = _build_refused(facts)
    assert str(refused).startswith(
        "clustrix: /home/f002d6b/.clustrix, above the work directory "
        "/home/f002d6b/.clustrix/usecases, can be written to by other users "
        "(mode drwxrwxr-x: group 1003)"
    )
    assert not refused.only_the_directory


# --- group facts fail closed --------------------------------------------------


@pytest.mark.parametrize("missing", ["groups", "groupnames"])
def test_a_missing_group_list_refuses_rather_than_making_every_group_foreign(
    missing,
):
    """Root delegation and a named group's trust rest on the account not
    being in the group; with no list, every group would look foreign."""
    with pytest.raises(WorkRootRefused) as refused:
        _tensor(**{missing: ""})
    print(refused.value)
    assert "id -G / id -Gn printed none" in str(refused.value)


def test_the_facts_script_stops_when_id_cannot_list_the_groups(tmp_path):
    """The real script in a real sh, where ``id -Gn`` exits 1 as it does
    for a gid with no name: no facts, a reason on stderr."""
    failing_names = 'id() { [ "$1" = -Gn ] && return 1; command id "$@"; }\n'
    done = subprocess.run(
        ["sh", "-c", failing_names + facts_script(str(tmp_path / "w"), NONCE)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    print(done.stdout, done.stderr)
    assert done.returncode == 1
    assert f"{NONCE} groups" not in done.stdout
    assert "id -G or id -Gn failed" in done.stderr


def test_with_build_directory_root_delegation_still_applies_to_ancestors_only():
    facts = _plain(
        [
            {"path": "/srv/w", "ls": _ls("drwx------", 1002, 1003, "/srv/w")},
            {"path": "/srv", "ls": _ls("drwxrwxr-x", 0, 555, "/srv")},
            {"path": "/", "ls": _ls("drwxr-xr-x", 0, 0, "/")},
        ],
        root="/srv/w",
    )
    assert judge(facts, build_directory=True) == []


def test_with_build_directory_a_named_group_on_the_directory_is_a_writer():
    refused = _build_refused(_nfs4_facts(f"{OWNER_ONLY}\n{ADMIN_ACE}"))
    assert f"(ACE {ADMIN_ACE})" in str(refused)
    assert refused.only_the_directory
