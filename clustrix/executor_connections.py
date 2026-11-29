"""SSH connection management for cluster execution.

This module handles establishing and managing SSH connections to the cluster
types clustrix supports: ``ssh`` and ``slurm``. (``local`` needs no
connection and ``huggingface`` talks to an HTTP API.)
"""

import os
import logging
import shlex
import threading
from typing import Callable, Optional

import paramiko

from clustrix.credential_release import CredentialTarget, release_credential
from clustrix.ssh_security import configure_host_key_policy

logger = logging.getLogger(__name__)

#: Seconds a remote command or SFTP transfer may go without the host sending
#: anything before it is abandoned. Generous, because a command that hashes
#: input files (``clustrix.auto_stage``) prints nothing until it is done.
REMOTE_COMMAND_TIMEOUT = 300

#: Seconds between SSH keepalive messages on an idle connection, so that a
#: NAT or firewall in between does not silently drop it while a job runs.
KEEPALIVE_INTERVAL = 30

#: How much of a command an error message quotes. A probe naming thousands
#: of paths is megabytes long, and quoting it whole buried the reason.
_QUOTED_COMMAND_CHARS = 400


def _shortened(command: str) -> str:
    if len(command) <= _QUOTED_COMMAND_CHARS:
        return command
    return command[:_QUOTED_COMMAND_CHARS] + f"... ({len(command)} characters in all)"


def is_home_relative(path: str) -> bool:
    """Whether ``path`` is ``~`` or starts with ``~/``.

    ``~otheruser/...`` is deliberately not included: see
    :meth:`ConnectionManager.resolve_remote_path`.
    """
    return path == "~" or path.startswith("~/")


def remote_home_directory(run: Callable[[str], str], path: str) -> str:
    """Ask the remote shell for the account's home directory.

    ``run`` executes one command on the host and returns its stdout;
    ``path`` is the path being resolved, named in the error. Shared by the
    execution path and ``clustrix.filesystem`` so that the two cannot ask,
    or read the answer, differently.
    """
    stdout = run("echo $HOME")
    # Take the LAST line: an interactive-style profile can print a
    # login banner ahead of the value, and prepending "*** Welcome ***"
    # to a path produces a directory nobody can explain.
    candidates = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    home = candidates[-1] if candidates else ""
    if not home.startswith("/"):
        raise RuntimeError(
            "Could not determine the remote home directory (got "
            f"{home!r}), so the remote path {path!r} cannot be "
            "resolved. Use an absolute path."
        )
    return home.rstrip("/")


#: Printed by the work-root check for a path carrying an ACL it could not
#: read; :meth:`ConnectionManager.verified_work_root` logs each one.
ACL_UNREAD_MARKER = "clustrix-acl-unread "


def _acl_check_lines(target: str, others_may_write: str) -> list:
    """Shell judging the ACL of the directory ``$_cx_p`` (``ls`` showed ``+``).

    Refused when the ACL grants write (or, NFSv4, append or delete-child) to
    anyone but this account or root -- unless ``others_may_write`` (the
    sticky bit on an ancestor) already allows it. ``getfacl`` (POSIX ACLs)
    first, then ``nfs4_getfacl``; with neither the path is printed after
    :data:`ACL_UNREAD_MARKER` and the check goes on.
    """
    refuse = (
        f'echo "clustrix: $_cx_p{target} has an ACL that lets another '
        "account write to it ($_cx_acl), so it could be replaced. Set "
        'remote_work_dir to a directory of your own." >&2; exit 1'
    )
    return [
        '  case "$_cx_perm" in *+)',
        f'    if [ "{others_may_write}" != yes ]; then',
        "      if command -v getfacl >/dev/null 2>&1; then",
        '        _cx_acl=$(getfacl -pn "$_cx_p" 2>/dev/null | awk -F: -v me="$_cx_me" '
        "'/^#/ || /^default:/ || NF < 3 {next} "
        '$1 == "mask" || $1 == "other" {next} '
        '$1 == "user" && ($2 == "" || $2 == me || $2 == "0") {next} '
        # What an entry grants after the mask: getfacl appends
        # "#effective:r-x" where the mask removes something.
        '{r = $3; e = index($0, "#effective:"); if (e) r = substr($0, e + 11)} '
        'r ~ /w/ {printf "%s ", $0}\')',
        f'        [ -n "$_cx_acl" ] && {{ {refuse}; }}',
        "      elif command -v nfs4_getfacl >/dev/null 2>&1; then",
        "        _cx_name=$(id -un)",
        '        _cx_acl=$(nfs4_getfacl "$_cx_p" 2>/dev/null | awk -F: '
        '-v me="$_cx_name" -v uid="$_cx_me" '
        '\'$1 != "A" || $2 ~ /i/ {next} '
        '{p = $3; sub(/@.*/, "", p)} '
        '$3 == "OWNER@" || p == me || p == uid || p == "root" || p == "0" {next} '
        '$4 ~ /[waD]/ {printf "%s ", $0}\')',
        f'        [ -n "$_cx_acl" ] && {{ {refuse}; }}',
        "      else",
        f"        printf '%s%s\\n' '{ACL_UNREAD_MARKER}' \"$_cx_p\"",
        "      fi",
        "    fi ;;",
        "  esac",
    ]


def work_root_check_script(work_dir: str) -> str:
    """Shell that proves ``work_dir`` private and prints its physical path.

    See :meth:`ConnectionManager.verified_work_root`, the one caller.
    """
    lines = [
        f"_cx_dir={shlex.quote(work_dir)}",
        'mkdir -p -m 700 "$_cx_dir" || exit 1',
        '_cx_dir=$(cd -P "$_cx_dir" && pwd -P) || exit 1',
        "_cx_me=$(id -u)",
        '_cx_p="$_cx_dir"',
        "while :; do",
        # Fields by the shell, not awk: a minimal host may have no awk.
        '  set -f; set -- $(ls -ldn "$_cx_p"); set +f',
        "  _cx_perm=$1; _cx_owner=$3; _cx_mode=$1",
        '  if [ "$_cx_p" = "$_cx_dir" ]; then',
        '    if [ "$_cx_owner" != "$_cx_me" ]; then',
        '      echo "clustrix: the work directory $_cx_p is not this '
        "account's, so nothing in it can be trusted. Set "
        'remote_work_dir to a directory of your own." >&2; exit 1',
        "    fi",
        '    case "$_cx_mode" in ?????w????*|????????w?*)',
        '      echo "clustrix: the work directory $_cx_p can be '
        "written to by other users ($_cx_mode). Set remote_work_dir "
        'to a directory of your own." >&2; exit 1 ;;',
        "    esac",
        "    _cx_sticky=no",
        "  else",
        '    if [ "$_cx_owner" != "$_cx_me" ] && [ "$_cx_owner" != 0 ]; then',
        '      echo "clustrix: $_cx_p, above the work directory '
        "$_cx_dir, belongs to another account, which could replace "
        'it. Set remote_work_dir to a directory of your own." >&2; exit 1',
        "    fi",
        "    _cx_sticky=no",
        '    case "$_cx_mode" in ?????????[tT]*) _cx_sticky=yes ;;',
        "      ?????w????*|????????w?*)",
        '      echo "clustrix: $_cx_p, above the work directory '
        "$_cx_dir, can be written to by other users ($_cx_mode) "
        "without the sticky bit, so it could be replaced. Set "
        'remote_work_dir to a directory of your own." >&2; exit 1 ;;',
        "    esac",
        "  fi",
        *_acl_check_lines("", "$_cx_sticky"),
        '  [ "$_cx_p" = / ] && break',
        '  _cx_p=${_cx_p%/*}; [ -n "$_cx_p" ] || _cx_p=/',
        "done",
        'chmod 700 "$_cx_dir" || exit 1',
        "printf '%s\\n' \"$_cx_dir\"",
    ]
    return "\n".join(lines)


#: The most one read of a result asks for.
_READ_BYTES = 1024 * 1024


class ConnectionRefusedAt(paramiko.ssh_exception.NoValidConnectionsError):
    """Nothing accepted a TCP connection at ``host:port``.

    Still the ``NoValidConnectionsError`` (an ``OSError``) paramiko raised,
    so existing handlers catch it; the message says which address and what
    to check. A wrong ``cluster_port`` used to surface first as a warning
    about stored credentials.
    """

    def __init__(self, errors, message: str):
        super().__init__(errors)
        self.message = message

    def __str__(self) -> str:
        return self.message

    def __reduce__(self):
        return (self.__class__, (self.errors, self.message))


class ConnectionManager:
    """Manages SSH connections for cluster execution."""

    def __init__(self, config):
        """Initialize connection manager.

        Args:
            config: ClusterConfig instance with connection settings
        """
        self.config = config
        self.ssh_client: Optional[paramiko.SSHClient] = None
        # Opened on first read of the `sftp_client` property, not at connect
        # time -- see that property for why.
        self._sftp_client: Optional[paramiko.SFTPClient] = None
        # Guards the cached channel and the client it is opened against, so
        # that "is it cached yet?" and "open one" cannot be interleaved by a
        # second thread across the network round trip in between.
        self._sftp_lock = threading.Lock()
        self._remote_home = None  # cache for resolve_remote_path()

    @property
    def sftp_client(self) -> Optional[paramiko.SFTPClient]:
        """A long-lived SFTP channel, opened on first use.

        ``setup_ssh_connection`` used to call ``open_sftp()`` eagerly and hold
        the result for the life of the connection, while every operation in
        this class opened its own channel -- so the eager one cost a channel
        on every connection and was never read by shipped code. It is still
        part of the public surface (``ClusterExecutor.sftp_client`` exposes
        it, and tests use it to inspect the far end), so it is kept, but
        deferred: a connection that nobody asks for SFTP on now opens no
        channel at all.

        The per-call sites deliberately do *not* reuse this. ``SFTPClient``
        multiplexes requests over one channel keyed by request id and is not
        thread-safe; a channel per call is what makes two concurrent uploads
        on one connection safe, and sharing this one would trade a real
        correctness property for one saved channel.

        Returns ``None`` when there is no SSH connection, rather than opening
        one: reading an attribute must not dial out.

        The check and the assignment are held under ``_sftp_lock``. Without it
        this is a check-then-set around a network round trip: four threads
        reaching an unopened property together each saw ``None``, each called
        ``open_sftp()``, and three of the four channels were then dropped on
        the floor still open -- a leak of exactly the kind the rest of this
        class exists to prevent. The lock only serialises *opening* the
        convenience channel; it does not make ``SFTPClient`` shareable, which
        is why the per-call sites above still open their own.
        """
        with self._sftp_lock:
            if self._sftp_client is None and self.ssh_client is not None:
                self._sftp_client = self.ssh_client.open_sftp()
            return self._sftp_client

    @sftp_client.setter
    def sftp_client(self, value: Optional[paramiko.SFTPClient]) -> None:
        with self._sftp_lock:
            self._sftp_client = value

    def __enter__(self) -> "ConnectionManager":
        """Connect, and guarantee the transport is closed on the way out.

        ``disconnect()`` previously ran only from ``ClusterExecutor.__del__``,
        which the interpreter may call late or not at all.
        """
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.disconnect()

    def setup_ssh_connection(self):
        """Setup SSH connection to cluster.

        Anything cached against the *previous* transport is released first.
        This method is what the "SSH client not connected" errors tell a caller
        to run, so it has to be usable as a reconnect -- and while it used to
        reassign ``sftp_client`` unconditionally, making the cache lazy turned
        that into a stale-cache bug: the second call left the property bound to
        a channel on the old, dead transport, so a manager that reported itself
        connected handed out a channel that answered "Socket is closed".
        ``disconnect()`` clears the channel, the cached remote home and the old
        transport, and closes each of them rather than dropping it.
        """
        if not self.config.cluster_host:
            raise ValueError("cluster_host must be specified for SSH-based clusters")

        self.disconnect()

        # Held locally until it has connected: a client whose connect failed
        # has no transport, and left in ``self.ssh_client`` it made the next
        # command fail with an AttributeError from inside paramiko instead of
        # "not connected".
        client = paramiko.SSHClient()
        configure_host_key_policy(client, self.config)

        # Connect using provided credentials
        connect_kwargs = {
            "hostname": self.config.cluster_host,
            "port": self.config.cluster_port,
        }

        # Always include username if available
        if self.config.username:
            connect_kwargs["username"] = self.config.username
        else:
            connect_kwargs["username"] = os.getenv("USER")

        # Paramiko searches ``~/.ssh`` and the ssh-agent by itself unless
        # told not to, and this used to leave both at their defaults: the
        # gate's refusal was logged and ``connect()`` then authenticated
        # with the victim's own key anyway. That is route 13, and it is
        # strictly stronger than route 10 because the hostile file need name
        # nothing but ``cluster_host``. Off until the gate says otherwise.
        connect_kwargs["look_for_keys"] = False
        connect_kwargs["allow_agent"] = False

        # Ask the one gate -- for every credential, including this config's
        # own ``key_file`` and ``password``.
        #
        # A stored credential belongs to one host, and applying it to
        # whatever ``config.cluster_host`` says was an exfiltration path
        # rather than a convenience: the search of the standard
        # configuration locations includes ``./clustrix.yml``, so a cloned
        # repository can name the host that receives the user's cluster
        # password. ``key_file`` is an ordinary field of that same file, so
        # testing it *before* the gate -- which is what this did -- offered
        # the victim's private key to the same chosen host with no decision
        # taken at all. Naming ``config-field`` first keeps the precedence
        # this path has always had, and puts the branch behind the rule.
        credential_refusal = None
        try:
            target = CredentialTarget.for_config(self.config)
        except ValueError as exc:
            logger.warning("No credential can be released: %s", exc)
        else:
            release = release_credential(
                target,
                provider="ssh",
                config=self.config,
                sources=("config-field", "stored-credential", "environment"),
            )
            connect_kwargs["look_for_keys"] = release.local_identities
            connect_kwargs["allow_agent"] = release.local_identities
            if release.refusal is not None:
                # Said once the host has answered: before a connection is
                # refused it is noise, and it used to be the first line a
                # wrong cluster_port produced.
                credential_refusal = release.refusal
            elif release.password:
                connect_kwargs["password"] = release.password
                logger.info("Using SSH password from %s", release.method)
            elif release.key_path:
                # ``private_key_path`` is the name
                # ``resolve_provider_credentials`` actually emits (it is
                # the field name for ``SSH_PRIVATE_KEY_PATH``). This
                # tested for ``key_file``, which nothing has ever
                # produced, so a user whose .env named a key rather than
                # a password silently fell through to the agent and the
                # default key files.
                connect_kwargs["key_filename"] = release.key_path
                logger.info("Using SSH key from %s", release.method)

        # Bounded. With no timeout a host that silently drops packets -- a
        # firewalled login node, a VPN that is not up -- held the caller for
        # the kernel's own TCP timeout, two minutes or more, with nothing to
        # say what it was waiting for. ``ssh_connect_timeout`` is the wait
        # for the TCP connection, the SSH banner and authentication, each.
        connect_timeout = self.config.ssh_connect_timeout
        connect_kwargs["timeout"] = connect_timeout
        connect_kwargs["banner_timeout"] = connect_timeout
        connect_kwargs["auth_timeout"] = connect_timeout

        def explain_credential_refusal():
            if credential_refusal is not None:
                logger.warning(
                    "Not using a stored SSH credential for %s: %s.",
                    self.config.cluster_host,
                    credential_refusal,
                )

        try:
            client.connect(**connect_kwargs)
        except paramiko.ssh_exception.NoValidConnectionsError as exc:
            client.close()
            raise ConnectionRefusedAt(
                exc.errors,
                f"Connection refused on {self.config.cluster_host}:"
                f"{self.config.cluster_port}: nothing accepted an SSH connection "
                f"there. Check cluster_host and cluster_port (the port is "
                f"usually 22). ({exc})",
            ) from exc
        except BaseException as exc:
            client.close()
            if not isinstance(exc, TimeoutError):
                explain_credential_refusal()
                raise
            # The bare exception says "timed out" and nothing else.
            raise TimeoutError(
                f"No answer from {self.config.cluster_host} port "
                f"{self.config.cluster_port} within {connect_timeout}s. "
                "The host is unreachable from here (wrong address, a firewall, "
                "or a VPN that is not connected) or too busy to accept the "
                "connection."
            ) from exc
        explain_credential_refusal()
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(KEEPALIVE_INTERVAL)
        self.ssh_client = client

    def is_connected(self) -> bool:
        """Whether the held client's transport is still up.

        A client whose session the host dropped is still an object, so
        ``ssh_client is not None`` said nothing about whether it works.
        """
        transport = self.ssh_client.get_transport() if self.ssh_client else None
        return transport is not None and transport.is_active()

    def _open_sftp(self) -> paramiko.SFTPClient:
        """An SFTP channel whose reads give up after ``REMOTE_COMMAND_TIMEOUT``.

        Without it a transfer to a host that stopped answering blocked as
        long as a remote command did: forever.
        """
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        sftp = self.ssh_client.open_sftp()
        channel = sftp.get_channel()
        if channel is not None:
            channel.settimeout(REMOTE_COMMAND_TIMEOUT)
        return sftp

    def execute_remote_command(self, command: str, check: bool = False) -> tuple:
        """Execute command on remote cluster.

        ``check`` raises when the command exits non-zero. It is off by default
        because most callers here inspect the output themselves and tolerate
        failure, but anything whose failure would be *unsafe* rather than
        merely unhelpful must opt in -- a `chmod 700` that quietly does nothing
        leaves a secret readable.
        """
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        # Bounded. With no timeout a host that stopped answering -- a dropped
        # VPN, a login node that hung, a NAT that forgot the connection --
        # held the read forever: every job status poll goes through here, so
        # job_wait_timeout never fired and the call never returned.
        stdin, stdout, stderr = self.ssh_client.exec_command(
            command, timeout=REMOTE_COMMAND_TIMEOUT
        )
        try:
            out = stdout.read().decode()
            err = stderr.read().decode()
        except TimeoutError as exc:
            stdout.channel.close()
            raise TimeoutError(
                f"{self.config.cluster_host} sent nothing for "
                f"{REMOTE_COMMAND_TIMEOUT}s in reply to a remote command, so "
                f"it was abandoned: {_shortened(command)}"
            ) from exc
        if check:
            status = stdout.channel.recv_exit_status()
            if status != 0:
                raise RuntimeError(
                    f"Remote command failed (exit {status}): "
                    f"{_shortened(command)}\n{err.strip()}"
                )
        return out, err

    def verified_work_root(self, work_dir: str) -> str:
        """The physical path of ``work_dir``, once it is proven private (S4).

        Every ``job_*`` directory, its payload and signing key, and the
        ``auto_stage`` store are made in this directory, so everything that
        builds a path under ``remote_work_dir`` starts from what this
        returns. 0.1's default was ``/tmp/clustrix``, which whoever
        submitted first on a login node owned for everybody.

        One shell program (:func:`work_root_check_script`) resolves it
        through every link (``cd -P``/``pwd -P``) and prints the result, so
        a link retargeted after the check changes nothing that follows. The
        resolved directory must be this account's and writable by no one
        else; it is made 0700 only then, so a directory another account
        owns is never chmodded. Each ancestor up to ``/`` must be owned by
        this account or root, and may be writable by group or others only
        with the sticky bit (``/tmp``): otherwise whoever can write it can
        rename the work root away and put their own in its place.

        A directory whose ``ls`` mode carries ``+`` has an ACL, which the
        mode bits do not show. It is read with ``getfacl`` or
        ``nfs4_getfacl`` and refused if it lets another account write
        (NFSv4: write, append or delete-child). Where neither tool exists
        the ACL is not read: a WARNING names the path and the check goes
        on. University home filesystems commonly carry ACLs, and refusing
        every such directory unread would stop the verified SLURM backend
        on them; the cost is that an unreadable ACL is trusted.
        """
        out, _ = self.execute_remote_command(
            work_root_check_script(self.resolve_remote_path(work_dir)), check=True
        )
        lines = [line for line in out.splitlines() if line.strip()]
        for line in lines:
            if line.startswith(ACL_UNREAD_MARKER):
                logger.warning(
                    "%s on %s has an ACL that could not be read (no getfacl "
                    "or nfs4_getfacl there), so whether another account can "
                    "write to it was not checked.",
                    line[len(ACL_UNREAD_MARKER) :],
                    self.config.cluster_host,
                )
        resolved = lines[-1] if lines else ""
        if not resolved.startswith("/") or resolved.startswith(ACL_UNREAD_MARKER):
            raise RuntimeError(
                f"The work directory {work_dir} could not be resolved on the "
                f"cluster (the check printed {out!r})."
            )
        return resolved

    def resolve_remote_path(self, path: str) -> str:
        """Expand a leading ``~/`` against the remote account's home directory.

        Shell commands expand ``~`` themselves, but SFTP does not: it treats
        ``~/.clustrix/jobs`` as a *relative* directory literally named ``~``.
        A work directory that is created correctly by ``mkdir -p`` and then
        uploaded into the wrong place is a confusing failure, so every path
        derived from ``remote_work_dir`` goes through here first.

        Only ``~`` and ``~/...`` are expanded. ``~otheruser/...`` refers to a
        different account's home and cannot be derived from ``$HOME``;
        rewriting it by string concatenation would silently produce
        ``/home/alicebob/...``, so it is left alone for the shell to resolve.

        The remote home directory is resolved once and cached per connection.
        """
        if not is_home_relative(path):
            return path

        if self._remote_home is None:
            self._remote_home = remote_home_directory(
                lambda command: self.execute_remote_command(command)[0], path
            )

        return self._remote_home + path[1:]

    def upload_file(self, local_path: str, remote_path: str):
        """Upload file to remote cluster."""
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        sftp = self._open_sftp()
        try:
            sftp.put(local_path, remote_path)
        finally:
            sftp.close()

    def download_file(self, remote_path: str, local_path: str):
        """Download file from remote cluster."""
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        sftp = self._open_sftp()
        try:
            sftp.get(remote_path, local_path)
        finally:
            sftp.close()

    def read_remote_file(self, remote_path: str, max_bytes: int, what: str) -> bytes:
        """The bytes of ``remote_path``, refused above ``max_bytes`` (#126).

        Checked twice: against the size SFTP reports before anything is
        transferred, and against what has arrived while it is read, because
        a file can grow between the two (or a server can misreport it).
        Nothing is written to local disk.

        Raises:
            ResultTooLargeError: naming ``what``, the size and the limit.
        """
        from .utils import ResultTooLargeError

        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        sftp = self._open_sftp()
        try:
            size = sftp.stat(remote_path).st_size
            if size is not None and size > max_bytes:
                raise ResultTooLargeError(what, size, max_bytes)
            chunks = []
            received = 0
            with sftp.open(remote_path, "rb") as handle:
                # Plain reads of at most _READ_BYTES, counted as they
                # arrive: nothing is requested ahead of what is read, so
                # what is held is what has been counted. A file that grew
                # after the stat, or reports no size (a device says 0), is
                # stopped one byte past the limit.
                while True:
                    chunk = handle.read(min(_READ_BYTES, max_bytes + 1 - received))
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > max_bytes:
                        raise ResultTooLargeError(what, None, max_bytes)
                    chunks.append(chunk)
            return b"".join(chunks)
        finally:
            sftp.close()

    def create_remote_file(
        self, remote_path: str, content: str, mode: Optional[int] = None
    ):
        """Create file with content on remote cluster.

        With ``mode`` (the secret files: the result key and the environment
        file), what keeps the content from other users is, in order:

        * the job directory is ``mkdir -m 700`` (``_prepare_job_dir``), so no
          other account can open anything inside it at any mode;
        * the file is created exclusively (SFTP ``"wx"``, ``O_EXCL``): a file
          or symlink already at the path is an error, not something written
          through;
        * ``chmod`` to ``mode`` happens before any byte is written.

        SFTP's open as paramiko exposes it takes no permissions, so the file
        does exist, *empty*, at the server's umask until the ``chmod``. It
        holds nothing then; the content is written only afterwards.
        """
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        sftp = self._open_sftp()
        try:
            with sftp.open(remote_path, "w" if mode is None else "wx") as f:
                if mode is not None:
                    sftp.chmod(remote_path, mode)
                f.write(content)
        finally:
            sftp.close()

    def remote_file_exists(self, remote_path: str) -> bool:
        """Check if file exists on remote cluster.

        ``False`` means one thing only: the server answered, and said there is
        no such file. Everything else raises.

        This method is the cautionary example for the whole class. Its old
        body answered ``False`` for *any* exception, so "the transport is
        dead", "you may not read that directory" and "I could not open a
        channel" were all reported as "the file is not there" -- and the
        polling loops in ``executor_scheduler_status`` read that as "the job
        has not finished yet", so a broken connection presented as a job that
        ran forever. Swallowing also hid the channel leak below.
        """
        # Raise rather than answer ``False``: with no connection there is no
        # evidence about the file at all, and the callers here poll in a loop
        # on the answer.
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        # Opened outside the try: a channel that failed to open is not one to
        # close, and failing to open one says nothing about the file, so it
        # propagates.
        sftp = self._open_sftp()
        # The close has to be in a finally, and this method is the reason:
        # a missing file is its *expected* answer, not an error, and
        # sftp.stat raises for it. With the close inside the try, every
        # "no, that file is not there" leaked an SFTP channel for the life
        # of the connection, and the exception that caused it was swallowed
        # -- so a submitter polling for a result file ran out of channels
        # with nothing in the log to say why.
        try:
            sftp.stat(remote_path)
            return True
        except FileNotFoundError:
            # The one exception that *is* an answer. paramiko maps the
            # server's SFTP_NO_SUCH_FILE onto errno ENOENT, which Python
            # raises as FileNotFoundError; PermissionError and friends are
            # deliberately not caught here.
            return False
        finally:
            sftp.close()

    def connect(self):
        """Connect to the cluster, or reconnect when the held session is dead.

        A connection the host dropped used to be kept, because only its
        absence was checked, so ``connect()`` never replaced it and every
        later command failed. ``setup_ssh_connection`` releases the dead one.
        """
        if self.config.cluster_type in ["slurm", "ssh"]:
            if not self.is_connected():
                self.setup_ssh_connection()

    def disconnect(self):
        """Release every OS resource this manager holds.

        The attributes are cleared *before* anything is closed, and the
        transport close sits in a ``finally``: a previous version closed the
        SFTP channel first and left ``ssh_client`` set, so an SFTP channel
        that refused to close leaked the whole transport, and a retry
        re-closed a half-closed object.
        """
        # A later connect() may use a different username, and a home directory
        # cached from the previous account would be silently wrong.
        self._remote_home = None
        # Under the lock, and clearing the client with it: a thread part-way
        # through the lazy property must not open a channel against a
        # transport this call is about to close, and then cache it where
        # nothing will ever close it.
        with self._sftp_lock:
            sftp, self._sftp_client = self._sftp_client, None
            ssh, self.ssh_client = self.ssh_client, None
        try:
            if sftp is not None:
                sftp.close()
        except Exception:
            # Log and continue: closing the transport below reclaims this
            # channel's descriptor anyway, so the caller's answer -- "this
            # connection is now closed" -- stays true. Raising here would
            # skip the transport close and make the leak worse.
            logger.warning("Closing the SFTP channel failed", exc_info=True)
        finally:
            if ssh is not None:
                ssh.close()
