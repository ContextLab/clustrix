"""Whether a remote work directory is this account's alone (S4).

:meth:`clustrix.executor_connections.ConnectionManager.verified_work_root`
runs :func:`facts_script` on the host in one round trip. The script makes
the directory, resolves it through every link and prints raw facts about it
and each ancestor up to ``/``: ``ls -ldn``, the filesystem type, the POSIX
ACL (``getfacl``), the NFSv4 ACL (``nfs4_getfacl``), and who this account
is. :func:`parse_facts` reads them strictly and :func:`judge` decides here,
so the decision is a pure function of text a real host printed.

A directory is *writable by others* when someone who is neither this
account, nor root, nor an administrator root delegated to can create,
delete or rename entries in it. :func:`judge` holds the rules.
"""

import re
import shlex
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

#: NFSv4 permissions that let a principal add, remove or rename an entry of
#: a directory, or give itself that right: write (add file), append (add
#: subdirectory), delete-child, delete, write-ACL and write-owner.
NFS4_WRITE = frozenset("waDdCo")

_NFS4_TYPES = frozenset("ADUL")
_NFS4_FLAGS = frozenset("fdnisSFgOI")
_NFS4_PERMS = frozenset("rwaDdxtTnNcCoy")

_MODE = re.compile(r"^d[r-][w-][xsS-][r-][w-][xsS-][r-][w-][xtT-]([.+@]?)$")

#: What every refusal ends with.
_REMEDY = "Set remote_work_dir to a directory of your own."


class WorkRootRefused(RuntimeError):
    """The work directory, or an ancestor of it, could be replaced by another account."""


@dataclass(frozen=True)
class Account:
    uid: int
    gid: int
    name: str
    #: Every group id ``id -G`` printed, the primary included.
    groups: frozenset
    #: ``id -Gn`` as printed, lowercased: names may contain spaces, so
    #: membership is tested on the whole string (see :func:`_named_member`).
    group_names: str
    #: The primary group is the account's own: its name is the account's and
    #: ``getent group`` lists no member.
    private_group: bool


@dataclass(frozen=True)
class Directory:
    path: str
    mode: str
    acl_marker: str
    uid: int
    gid: int
    nfs: bool
    #: ``getfacl -pn`` output, when it ran and exited 0.
    posix_acl: Optional[str]
    #: ``nfs4_getfacl`` output, when it ran and exited 0.
    nfs4_acl: Optional[str]
    #: macOS ``ls -lden`` output, when it ran and exited 0.
    darwin_acl: Optional[str] = None


@dataclass(frozen=True)
class WorkRootFacts:
    root: str
    account: Account
    #: The work directory first, then each ancestor up to ``/``.
    directories: Tuple[Directory, ...]


def facts_script(work_dir: str, nonce: str) -> str:
    """Shell that makes ``work_dir`` and prints the facts :func:`parse_facts` reads.

    Every directory it creates is 0700 (``umask 077``; ``mkdir -m`` alone
    sets only the last one). Every line it prints starts with ``nonce``, so
    a login banner or a crafted file name cannot pass as a fact. A path
    with a control or line-separator character is refused here and, once
    resolved, on the host: a fact is one line.
    """
    if _has_control(work_dir):
        raise WorkRootRefused(
            f"clustrix: the work directory {work_dir!r} contains a control or "
            f"line-separator character, so it cannot be checked. {_REMEDY}"
        )
    t = '"$_cx_t"'
    lines = [
        "umask 077",
        f"_cx_t={shlex.quote(nonce)}",
        f"_cx_dir={shlex.quote(work_dir)}",
        'mkdir -p -m 700 "$_cx_dir" || exit 1',
        '_cx_dir=$(cd -P "$_cx_dir" && pwd -P) || exit 1',
        'case "$_cx_dir" in *[[:cntrl:]]*)',
        '  echo "clustrix: the work directory resolves to a path with a '
        "control or line-separator character, so it cannot be checked. "
        f'{_REMEDY}" >&2; exit 1 ;;',
        "esac",
        f"printf '%s root %s\\n' {t} \"$_cx_dir\"",
        f"printf '%s uid %s\\n' {t} \"$(id -u)\"",
        f"printf '%s gid %s\\n' {t} \"$(id -g)\"",
        f"printf '%s user %s\\n' {t} \"$(id -un)\"",
        f"printf '%s groups %s\\n' {t} \"$(id -G)\"",
        f"printf '%s groupnames %s\\n' {t} \"$(id -Gn)\"",
        f"printf '%s getent %s\\n' {t} " '"$(getent group "$(id -g)" 2>/dev/null)"',
        '_cx_p="$_cx_dir"',
        "while :; do",
        f"  printf '%s dir %s\\n' {t} \"$_cx_p\"",
        f'  printf \'%s ls %s\\n\' {t} "$(ls -ldn "$_cx_p")"',
        f"  printf '%s statfs %s\\n' {t} " '"$(stat -f -c %T "$_cx_p" 2>/dev/null)"',
        f"  printf '%s df %s\\n' {t} " '"$(df -PT "$_cx_p" 2>/dev/null | tail -n 1)"',
    ]
    for kind, command in (("posix", "getfacl -pn"), ("nfs4", "nfs4_getfacl")):
        tool = command.split()[0]
        lines += [
            f"  if command -v {tool} >/dev/null 2>&1; then",
            f"    printf '%s begin {kind}\\n' {t}",
            f'    {command} "$_cx_p" 2>/dev/null; _cx_s=$?',
            f"    printf '\\n%s end {kind} %s\\n' {t} \"$_cx_s\"",
            "  fi",
        ]
    lines += [
        # macOS shows "@" (extended attributes) in place of "+", so an ACL
        # may hide behind it; `ls -e` lists one there, one entry a line,
        # naming each principal (with -n they are UUIDs).
        '  if [ "$(uname)" = Darwin ]; then',
        f"    printf '%s begin darwin\\n' {t}",
        '    ls -lde "$_cx_p" 2>/dev/null; _cx_s=$?',
        f"    printf '\\n%s end darwin %s\\n' {t} \"$_cx_s\"",
        "  fi",
        '  [ "$_cx_p" = / ] && break',
        '  _cx_p=${_cx_p%/*}; [ -n "$_cx_p" ] || _cx_p=/',
        "done",
    ]
    return "\n".join(lines)


def _ancestors(root: str) -> List[str]:
    paths = [root]
    while paths[-1] != "/":
        parent = paths[-1].rsplit("/", 1)[0]
        paths.append(parent or "/")
    return paths


def _has_control(text: str) -> bool:
    """Whether ``text`` holds a C0/C1 control or a Unicode line separator."""
    return any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "  " for c in text)


def _unparseable(what: str) -> WorkRootRefused:
    return WorkRootRefused(
        f"clustrix: the check of the work directory printed {what}, which it "
        f"could not read, so the directory was not trusted. {_REMEDY}"
    )


def _integer(value: str, what: str) -> int:
    if not re.fullmatch(r"\d+", value):
        raise _unparseable(f"{what} {value!r}")
    return int(value)


def parse_facts(text: str, nonce: str) -> WorkRootFacts:
    """The facts :func:`facts_script` printed, or :class:`WorkRootRefused`.

    Anything missing, repeated or malformed refuses: these bytes come from
    the remote host and would otherwise decide what is trusted.
    """
    single: Dict[str, str] = {}
    # (path, {fact: value}); an ACL whose tool failed is None.
    blocks: List[Tuple[str, Dict[str, Optional[str]]]] = []
    block_kind: Optional[str] = None
    block_lines: List[str] = []
    prefix = nonce + " "
    started = False
    # "\n" only: splitlines() also splits on \r, \x1c-\x1e, \x85 and
    # U+2028/9, which a path could hold, so a fact could be cut short.
    for line in text.split("\n"):
        if block_kind is not None:
            end = f"{prefix}end {block_kind} "
            if line.startswith(end):
                status = line[len(end) :]
                if not blocks or block_kind in blocks[-1][1]:
                    raise _unparseable(f"a stray {block_kind} ACL")
                blocks[-1][1][block_kind] = (
                    "\n".join(block_lines) if status == "0" else None
                )
                block_kind = None
            elif line.startswith(prefix):
                raise _unparseable(f"an unterminated {block_kind} ACL")
            else:
                block_lines.append(line)
            continue
        if not line.startswith(prefix):
            if started and line:
                raise _unparseable(f"an unexpected line {line!r}")
            continue  # a login banner before the facts: not a fact
        started = True
        key, _, value = line[len(prefix) :].partition(" ")
        if _has_control(value):
            raise _unparseable(f"a control character in {line!r}")
        if key == "begin" and value in ("posix", "nfs4", "darwin"):
            block_kind, block_lines = value, []
        elif key == "dir":
            blocks.append((value, {}))
        elif key in ("ls", "statfs", "df"):
            if not blocks or key in blocks[-1][1]:
                raise _unparseable(f"a stray {key} line")
            blocks[-1][1][key] = value
        elif key in ("root", "uid", "gid", "user", "groups", "groupnames", "getent"):
            if key in single:
                raise _unparseable(f"{key} twice")
            single[key] = value
        else:
            raise _unparseable(f"an unknown fact {key!r}")
    if block_kind is not None:
        raise _unparseable(f"an unterminated {block_kind} ACL")
    for key in ("root", "uid", "gid", "user", "groups", "groupnames", "getent"):
        if key not in single:
            raise _unparseable(f"no {key}")

    root = single["root"]
    if not root.startswith("/") or (root != "/" and root.endswith("/")):
        raise _unparseable(f"the work directory {root!r}")
    expected = _ancestors(root)
    if [path for path, _ in blocks] != expected:
        raise _unparseable(
            f"directories {[p for p, _ in blocks]!r} rather than {expected!r}"
        )

    uid = _integer(single["uid"], "a uid")
    gid = _integer(single["gid"], "a gid")
    name = single["user"]
    if not name or any(c.isspace() for c in name):
        raise _unparseable(f"the account name {name!r}")
    groups = frozenset(_integer(g, "a group id") for g in single["groups"].split())
    if gid not in groups:
        groups = groups | {gid}
    entry = single["getent"].split(":")
    private = (
        len(entry) == 4
        and entry[0] == name
        and entry[2] == str(gid)
        and entry[3].strip() == ""
    )
    account = Account(
        uid=uid,
        gid=gid,
        name=name,
        groups=groups,
        group_names=" ".join(single["groupnames"].lower().split()),
        private_group=private,
    )

    directories = []
    for path, facts in blocks:
        listing = facts.get("ls")
        if listing is None:
            raise _unparseable(f"no ls line for {path}")
        fields = listing.split()
        if len(fields) < 4:
            raise _unparseable(f"the ls line {listing!r}")
        match = _MODE.match(fields[0])
        if not match:
            raise _unparseable(f"the mode {fields[0]!r} of {path}")
        types = {(facts.get("statfs") or "").strip()}
        df = (facts.get("df") or "").split()
        if len(df) >= 2:
            types.add(df[1])
        directories.append(
            Directory(
                path=path,
                mode=fields[0][:10],
                acl_marker=match.group(1),
                uid=_integer(fields[2], f"the owner of {path}"),
                gid=_integer(fields[3], f"the group of {path}"),
                nfs=any(t.startswith("nfs") for t in types),
                posix_acl=facts.get("posix"),
                nfs4_acl=facts.get("nfs4"),
                darwin_acl=facts.get("darwin"),
            )
        )
    return WorkRootFacts(root=root, account=account, directories=tuple(directories))


@dataclass(frozen=True)
class _Ace:
    kind: str
    flags: str
    who: str
    perms: str


def _nfs4_aces(text: Optional[str]) -> Optional[List[_Ace]]:
    """The ACEs of ``nfs4_getfacl`` output; None when there are none to read."""
    if text is None:
        return None
    aces = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 4:
            raise _unparseable(f"the NFSv4 ACE {line!r}")
        ace = _Ace(parts[0], parts[1], ":".join(parts[2:-1]), parts[-1])
        if (
            ace.kind not in _NFS4_TYPES
            or not set(ace.flags) <= _NFS4_FLAGS
            or not ace.who
            or not set(ace.perms) <= _NFS4_PERMS
        ):
            raise _unparseable(f"the NFSv4 ACE {line!r}")
        aces.append(ace)
    return aces or None


@dataclass(frozen=True)
class _PosixEntry:
    tag: str
    qualifier: str
    perms: str
    text: str


def _posix_entries(text: Optional[str]) -> Optional[List[_PosixEntry]]:
    """The access entries of ``getfacl -pn`` output, rights after the mask."""
    if text is None:
        return None
    entries = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("default:"):
            continue
        body, _, effective = line.partition("#effective:")
        parts = body.strip().split(":")
        if len(parts) != 3 or parts[0] not in ("user", "group", "mask", "other"):
            raise _unparseable(f"the ACL entry {line!r}")
        perms = effective.strip() or parts[2]
        if not re.fullmatch(r"[r-][w-][xX-]", perms):
            raise _unparseable(f"the ACL entry {line!r}")
        if parts[1] and not re.fullmatch(r"\d+", parts[1]):
            raise _unparseable(f"the ACL entry {line!r}")
        entries.append(_PosixEntry(parts[0], parts[1], perms, line))
    return entries


def _own_group(gid: int, account: Account) -> bool:
    """The account's private group: harmless however it is used."""
    return gid == account.gid and account.private_group


def _owning_group_trusted(directory: Directory, account: Account) -> bool:
    """Write held by ``directory``'s own group harms nobody.

    True for the account's private group; and on a directory root owns
    (uid 0) for a group other than gid 0 that the account is not in: root
    delegated that directory to it.
    """
    return _own_group(directory.gid, account) or (
        directory.uid == 0
        and directory.gid != 0
        and directory.gid not in account.groups
    )


#: Principals that hold every account, or every machine, whether or not
#: ``id -Gn`` lists them; write by one is never trusted.
BROAD_PRINCIPALS = frozenset(
    {
        "authenticated users",
        "domain users",
        "everyone",
        "users",
        "domain computers",
        "interactive",
        "network",
        "anonymous logon",
    }
)


def _broad_or_unresolved(name: str) -> bool:
    """A named group that cannot be judged by membership: refused.

    ``name`` is the principal before ``@``, lowercased. Empty, a well-known
    group, a bare number (unmapped id) or a SID (``s-1-...``).
    """
    return (
        not name
        or name in BROAD_PRINCIPALS
        or name.isdigit()
        or re.fullmatch(r"s-1(-\d+)+", name) is not None
    )


def _named_member(name: str, account: Account) -> bool:
    """Whether the account may be in the group named ``name`` (lowercased).

    Matched on the whole ``id -Gn`` string, so a name with a space matches
    rather than being missed: when unsure, a member, which is refused.
    """
    return f" {name} " in f" {account.group_names} "


@dataclass(frozen=True)
class _Writer:
    """Someone untrusted who can write a directory."""

    what: str
    #: Held through a group: a traversal barrier above makes it harmless.
    group: bool
    #: Granted by the mode bits rather than an ACL entry.
    by_mode: bool = False


def _nfs4_writers(
    directory: Directory, aces: List[_Ace], account: Account
) -> List[_Writer]:
    found = []
    me = {account.name.lower(), str(account.uid), "root", "0"}
    for ace in aces:
        # Deny ACEs only take rights away: ignoring them can refuse, never trust.
        if ace.kind != "A" or "i" in ace.flags or not NFS4_WRITE & set(ace.perms):
            continue
        text = f"{ace.kind}:{ace.flags}:{ace.who}:{ace.perms}"
        name = ace.who.split("@", 1)[0].lower()
        if ace.who == "OWNER@":
            continue
        if ace.who == "GROUP@":
            if not _owning_group_trusted(directory, account):
                found.append(_Writer(f"ACE {text} (group {directory.gid})", True))
        elif ace.who.endswith("@"):
            # EVERYONE@ and every other special principal, whatever its flags.
            found.append(_Writer(f"ACE {text}", False))
        elif "g" in ace.flags:
            if name == account.name.lower() and account.private_group:
                continue
            if _broad_or_unresolved(name):
                found.append(_Writer(f"ACE {text}, a group that holds anyone", False))
            elif _named_member(name, account):
                found.append(_Writer(f"ACE {text}, a group you are in", True))
        elif name not in me:
            found.append(_Writer(f"ACE {text}", False))
    return found


@dataclass(frozen=True)
class _DarwinEntry:
    who: str
    allow: bool
    perms: frozenset
    text: str


#: macOS ACL rights that let a principal add, remove or rename an entry, or
#: give itself that right.
DARWIN_WRITE = frozenset(
    {
        "write",
        "append",
        "add_file",
        "add_subdirectory",
        "delete",
        "delete_child",
        "writesecurity",
        "chown",
    }
)

_DARWIN_ENTRY = re.compile(r"^\s*\d+: (\S.*?) (allow|deny) ([a-z_]+(?:,[a-z_]+)*)$")


def _darwin_entries(text: str) -> List[_DarwinEntry]:
    """The entries of macOS ``ls -lde`` output (after its ``ls`` line)."""
    entries = []
    for line in text.split("\n"):
        if not line.strip() or _MODE.match(line.split(" ", 1)[0]):
            continue
        match = _DARWIN_ENTRY.match(line)
        if not match:
            raise _unparseable(f"the ACL entry {line.strip()!r}")
        who, kind, perms = match.groups()
        entries.append(
            _DarwinEntry(
                who, kind == "allow", frozenset(perms.split(",")), line.strip()
            )
        )
    return entries


def _darwin_trusted(who: str, account: Account) -> bool:
    return who in (f"user:{account.name}", "user:root")


def _posix_acl_read(directory: Directory) -> Optional[List[_PosixEntry]]:
    """The POSIX ACL of a ``+`` directory, or None when it is not readable.

    Never on NFS: there ``getfacl`` shows a POSIX view synthesized from the
    NFSv4 ACL, which is not what is enforced. Output with no named or mask
    entry is no ACL at all (the ``+`` came from something else): unread.
    """
    if directory.nfs:
        return None
    entries = _posix_entries(directory.posix_acl)
    if entries is None or not any(e.qualifier or e.tag == "mask" for e in entries):
        return None
    return entries


def _mode_writers(
    directory: Directory, is_work_dir: bool, account: Account
) -> Tuple[List[_Writer], bool]:
    """Writers by the mode bits and any POSIX or macOS ACL; and whether the ACL went unread."""
    mode = directory.mode
    if not is_work_dir and mode[9] in "tT":
        # Sticky (/tmp): an entry can be removed only by its owner.
        return [], False
    found = []
    if mode[8] == "w":
        found.append(_Writer("other users", False, by_mode=True))
    if mode[5] == "w" and not _owning_group_trusted(directory, account):
        found.append(_Writer(f"group {directory.gid}", True, by_mode=True))
    if directory.acl_marker in ("+", "@") and directory.darwin_acl is not None:
        for darwin in _darwin_entries(directory.darwin_acl):
            if (
                darwin.allow
                and darwin.perms & DARWIN_WRITE
                and not _darwin_trusted(darwin.who, account)
            ):
                found.append(
                    _Writer(
                        f"ACL entry {darwin.text}",
                        darwin.who.startswith("group:")
                        and darwin.who[len("group:") :] != "everyone",
                    )
                )
        return found, False
    if directory.acl_marker != "+":
        return found, False
    entries = _posix_acl_read(directory)
    if entries is None:
        return found, True
    for entry in entries:
        if "w" not in entry.perms or entry.tag in ("mask", "other"):
            continue
        if entry.tag == "user":
            if entry.qualifier in ("", str(account.uid), "0"):
                continue
            found.append(_Writer(f"ACL entry {entry.text}", False))
        elif entry.qualifier == "":
            if not _owning_group_trusted(directory, account):
                found.append(_Writer(f"ACL entry {entry.text}", True))
        elif not _own_group(int(entry.qualifier), account):
            found.append(_Writer(f"ACL entry {entry.text}", True))
    return found, False


def _bars_traversal(
    directory: Directory, aces: Optional[List[_Ace]], account: Account
) -> bool:
    """No one but its owner can search ``directory``, by mode and by ACL."""
    if aces is not None:
        for ace in aces:
            if ace.kind != "A" or "i" in ace.flags or "x" not in ace.perms:
                continue
            if ace.who == "OWNER@":
                continue
            if "g" not in ace.flags and not ace.who.endswith("@"):
                name = ace.who.split("@", 1)[0].lower()
                if name in (account.name.lower(), str(account.uid)):
                    continue
            return False
        return True
    if directory.mode[6] in "xs" or directory.mode[9] in "xt":
        return False
    if directory.acl_marker not in ("+", "@"):
        return True
    if directory.darwin_acl is not None:
        return not any(
            d.allow and not _darwin_trusted(d.who, account)
            for d in _darwin_entries(directory.darwin_acl)
        )
    entries = _posix_acl_read(directory)
    if entries is None:
        return False  # an ACL that was not read may grant search
    for entry in entries:
        if entry.tag in ("mask", "other") or "x" not in entry.perms:
            continue
        if entry.tag == "user" and entry.qualifier in ("", str(directory.uid)):
            continue
        return False
    return True


def judge(facts: WorkRootFacts) -> List[str]:
    """Raise :class:`WorkRootRefused` unless the work root is this account's alone.

    Returns the paths whose ACL could not be read (they are trusted, and the
    caller warns). The rules, for the work directory and each ancestor:

    * The work directory is this account's; each ancestor is this
      account's or root's.
    * No one untrusted can write it. Group write is trusted when the group
      is the account's private group (its primary group, named as the
      account, with no member listed by ``getent``), or, on a directory
      whose owner is uid 0, when the group is not gid 0 and the account is
      not in it (root delegated it). Other write is trusted only on an
      ancestor with the sticky bit, which is then not judged by its ACL.
    * A POSIX ACL (``+``, not on NFS) is read with ``getfacl`` and judged
      the same way: a named user other than this account or root refuses,
      a named group unless it is the private group. Output with no named
      or mask entry counts as unread.
    * A macOS ACL (``+`` or ``@``, read with ``ls -le``): an allow entry
      granting any of :data:`DARWIN_WRITE` refuses unless it names this
      account or root.
    * On NFS, the NFSv4 ACL decides instead of the mode bits; ``getfacl``
      is never used there. An Allow ACE (not inherit-only) granting any of
      :data:`NFS4_WRITE` refuses unless it is OWNER@, GROUP@ judged as the
      owning group above, a named group (``g``) the account is not in and
      that is not in :data:`BROAD_PRINCIPALS`, unmapped or a SID, or this
      account or root named. EVERYONE@ and every other ``...@`` principal
      always refuse.
    * Traversal barrier: below an ancestor that only its owner can search
      (mode and a read ACL), group write on the ancestors in between harms
      no one and is not refused. Other write still is, and the work
      directory is judged whatever is above it: what is in it is run. A
      directory whose ACL went unread is never a barrier.
    """
    account = facts.account
    unread: List[str] = []
    problems: List[str] = []
    barrier: Optional[str] = None
    for directory in reversed(facts.directories):
        is_work_dir = directory.path == facts.root
        where = (
            f"the work directory {directory.path}"
            if is_work_dir
            else f"{directory.path}, above the work directory {facts.root},"
        )
        if is_work_dir and directory.uid != account.uid:
            problems.append(
                f"{where} is not this account's, so nothing in it can be trusted."
            )
            continue
        if not is_work_dir and directory.uid not in (account.uid, 0):
            problems.append(
                f"{where} belongs to another account, which could replace it."
            )
            continue
        aces = _nfs4_aces(directory.nfs4_acl) if directory.nfs else None
        if aces is not None:
            writers = _nfs4_writers(directory, aces, account)
        else:
            writers, acl_unread = _mode_writers(directory, is_work_dir, account)
            if acl_unread:
                unread.append(directory.path)
        if barrier is not None and not is_work_dir:
            writers = [w for w in writers if not w.group]
        if writers:
            by_mode = [w.what for w in writers if w.by_mode]
            how = "; ".join(
                ([f"mode {directory.mode}: {' and '.join(by_mode)}"] if by_mode else [])
                + [w.what for w in writers if not w.by_mode]
            )
            if is_work_dir:
                problems.append(f"{where} can be written to by other users ({how}).")
            else:
                sticky = " without the sticky bit" if by_mode else ""
                problems.append(
                    f"{where} can be written to by other users ({how}){sticky}, "
                    "so it could be replaced."
                )
            continue
        if barrier is None and not is_work_dir:
            if _bars_traversal(directory, aces, account):
                barrier = directory.path
    if problems:
        # The deepest first: the directory the user named, or nearest it.
        raise WorkRootRefused(
            "clustrix: " + " Also: ".join(reversed(problems)) + f" {_REMEDY}"
        )
    return unread
