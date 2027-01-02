"""SSH connection management for cluster execution.

This module handles establishing and managing SSH connections to the cluster
types clustrix supports: ``ssh`` and ``slurm``. (``local`` needs no
connection and ``huggingface`` talks to an HTTP API.)
"""

import os
import logging
import secrets
import shlex
import threading
import time
from contextlib import contextmanager
from typing import (
    Callable,
    Iterable,
    Iterator,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
)

import paramiko

from clustrix.credential_release import CredentialTarget, release_credential
from clustrix.ssh_security import configure_host_key_policy
from clustrix.work_root import WorkRootRefused, facts_script, judge, parse_facts

logger = logging.getLogger(__name__)

#: The (path, host) pairs :func:`warn_of_unread_acls` has named already.
_UNREAD_ACLS_NAMED: Set[Tuple[str, Optional[str]]] = set()


def warn_of_unread_acls(paths: Iterable[str], host: Optional[str]) -> None:
    """Say, once a process for each path and host, that an ACL went unread.

    The check runs for the work directory, ``tools/`` and ``envs/`` of every
    job, and all of them share the ancestor whose ACL cannot be read.
    """
    for path in paths:
        if (path, host) in _UNREAD_ACLS_NAMED:
            continue
        _UNREAD_ACLS_NAMED.add((path, host))
        logger.warning(
            "%s on %s has an ACL that could not be read (no getfacl "
            "or nfs4_getfacl there), so whether another account can "
            "write to it was not checked.",
            path,
            host,
        )


#: Seconds a remote command or SFTP transfer may go without the host sending
#: anything before it is abandoned. Generous, because a command that hashes
#: input files (``clustrix.auto_stage``) prints nothing until it is done.
REMOTE_COMMAND_TIMEOUT = 300

#: Seconds between SSH keepalive messages on an idle connection, so that a
#: NAT or firewall in between does not silently drop it while a job runs.
KEEPALIVE_INTERVAL = 30

#: The most channels one connection holds open at once for commands and
#: transfers. OpenSSH refuses a channel past ``MaxSessions`` (10 by default)
#: on one connection, and twenty threads sharing one connection to a real
#: sshd got ten answers and ten ``ChannelException``s. Two below the default
#: leaves room for the long-lived ``sftp_client`` channel and an
#: ``auto_stage`` transfer, which are not counted here.
MAX_CHANNELS_PER_CONNECTION = 8

#: Seconds a refused channel open is tried again while none of this
#: connection's channels is open: the host may still be counting one whose
#: close it has not yet received. After that the refusal is its answer.
_REFUSED_OPEN_GRACE = 2.0

_Channel = TypeVar("_Channel", paramiko.Channel, paramiko.SFTPClient)


def _channel_open_was_refused(exc: BaseException, transport) -> bool:
    """Whether ``exc`` is the host refusing to open a channel.

    paramiko keeps one saved exception per transport, so when several
    threads' opens are refused at once one of them raises the
    ``ChannelException`` and the others only ``Unable to open channel.``
    on a transport that is still up.
    """
    if isinstance(exc, paramiko.ChannelException):
        return True
    return (
        type(exc) is paramiko.SSHException
        and str(exc) == "Unable to open channel."
        and transport is not None
        and transport.is_active()
    )


#: How much of a command an error message quotes. A probe naming thousands
#: of paths is megabytes long, and quoting it whole buried the reason.
_QUOTED_COMMAND_CHARS = 400


#: How many of stderr's last lines a failed command's error quotes.
_STDERR_LINES = 20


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
        # Slots taken against MAX_CHANNELS_PER_CONNECTION (a thread still
        # trying to open holds one), and channels actually open: only those
        # can close and free a session on the host. Notified on every change.
        self._channel_slots = threading.Condition()
        self._channels_open = 0
        self._channels_opened = 0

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

    @contextmanager
    def _channel(self, open_one: Callable[[], _Channel]) -> Iterator[_Channel]:
        """A channel from ``open_one()``, held open within the bound, then closed.

        Every per-call command and transfer opens its channel here, so one
        connection shared by many threads never asks the host for more than
        ``MAX_CHANNELS_PER_CONNECTION`` at once. A host that allows fewer
        (``MaxSessions`` below the default) refuses the open; it is tried
        again whenever another of this connection's channels closes, and
        raised once none is left to wait for. Only the *open* is retried:
        nothing has run on a channel that never opened.

        Waiting for a slot is bounded by ``REMOTE_COMMAND_TIMEOUT``, like
        every other wait here: slots held by commands that never finish must
        not hold the next caller for ever. The slot is released on every
        path out, the channel closed on every path after it opened.
        """
        deadline = time.monotonic() + REMOTE_COMMAND_TIMEOUT
        with self._channel_slots:
            while self._channels_open >= MAX_CHANNELS_PER_CONNECTION:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"All {self._channels_open} channels this process may "
                        f"open on its connection to {self.config.cluster_host} "
                        f"stayed busy for {REMOTE_COMMAND_TIMEOUT}s, so nothing "
                        "more was sent; the commands holding them have not "
                        "finished."
                    )
                self._channel_slots.wait(remaining)
            self._channels_open += 1
        try:
            channel = self._open_within_the_hosts_limit(open_one)
            with self._channel_slots:
                self._channels_opened += 1
            try:
                yield channel
            finally:
                try:
                    channel.close()
                finally:
                    with self._channel_slots:
                        self._channels_opened -= 1
                        self._channel_slots.notify_all()
        finally:
            with self._channel_slots:
                self._channels_open -= 1
                self._channel_slots.notify_all()

    def _open_within_the_hosts_limit(
        self, open_one: Callable[[], _Channel]
    ) -> _Channel:
        """``open_one()``, retried while the host refuses it for a channel of ours.

        Waiting is worth it only while one of this connection's channels is
        really open, since only its close frees a session; another thread
        that is itself being refused frees nothing. However long others stay
        open, the retries end ``REMOTE_COMMAND_TIMEOUT`` after the first
        attempt, a deadline nothing another thread does can move.
        """
        deadline = time.monotonic() + REMOTE_COMMAND_TIMEOUT
        alone_since: Optional[float] = None
        while True:
            try:
                return open_one()
            except paramiko.SSHException as exc:
                transport = self.ssh_client.get_transport() if self.ssh_client else None
                if not _channel_open_was_refused(exc, transport):
                    raise
                now = time.monotonic()
                if now >= deadline:
                    raise
                with self._channel_slots:
                    if self._channels_opened > 0:
                        alone_since = None
                        self._channel_slots.wait(timeout=min(1.0, deadline - now))
                        continue
                alone_since = now if alone_since is None else alone_since
                if now - alone_since >= _REFUSED_OPEN_GRACE:
                    raise
                time.sleep(0.1)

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

    def execute_remote_command(
        self, command: str, check: bool = False, errors: str = "strict"
    ) -> tuple:
        """Execute command on remote cluster.

        ``errors`` is how its output is decoded from UTF-8 (``bytes.decode``).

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
        transport = self.ssh_client.get_transport()
        if transport is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        # What SSHClient.exec_command does, with the open kept apart from the
        # exec: a refused open is retried (``_channel``), a refused or
        # interrupted exec is not, since the command may have run.
        with self._channel(
            lambda: transport.open_session(timeout=REMOTE_COMMAND_TIMEOUT)
        ) as channel:
            channel.settimeout(REMOTE_COMMAND_TIMEOUT)
            # bandit B601: the remote-command entry point; callers shlex.quote values.
            channel.exec_command(command)  # nosec B601
            try:
                out = channel.makefile("r").read().decode(errors=errors)
                err = channel.makefile_stderr("r").read().decode(errors=errors)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"{self.config.cluster_host} sent nothing for "
                    f"{REMOTE_COMMAND_TIMEOUT}s in reply to a remote command, so "
                    f"it was abandoned: {_shortened(command)}"
                ) from exc
            if check:
                # The output can end while the command runs on (it closed
                # its stdout and stderr); its exit status is waited for no
                # longer than its silence would be.
                if not channel.status_event.wait(REMOTE_COMMAND_TIMEOUT):
                    raise TimeoutError(
                        f"{self.config.cluster_host} sent no exit status for "
                        f"{REMOTE_COMMAND_TIMEOUT}s after the output of a "
                        f"remote command ended: {_shortened(command)}"
                    )
                status = channel.recv_exit_status()
                if status != 0:
                    # What went wrong first: the command can be kilobytes of
                    # shell, and quoted ahead of stderr it buried the reason.
                    reason = "\n".join(err.strip().splitlines()[-_STDERR_LINES:])
                    raise RuntimeError(
                        f"Remote command failed (exit {status}): "
                        f"{reason or '(nothing on stderr)'}\n"
                        f"The command: {_shortened(command)}"
                    )
        return out, err

    def verified_work_root(self, work_dir: str, build_directory: bool = False) -> str:
        """The physical path of ``work_dir``, once it is proven private (S4).

        Every ``job_*`` directory, its payload and signing key, and the
        ``auto_stage`` store are made in this directory, so everything that
        builds a path under ``remote_work_dir`` starts from what this
        returns. 0.1's default was ``/tmp/clustrix``, which whoever
        submitted first on a login node owned for everybody.

        One shell program (:func:`clustrix.work_root.facts_script`) makes
        the directory (every level it creates 0700), resolves it through
        every link (``cd -P``/``pwd -P``) and prints raw facts about it and
        each ancestor up to ``/``, in one round trip;
        :func:`clustrix.work_root.judge` decides here, by the rules its
        docstring states: whoever can write an ancestor could rename the
        work root away and put their own in its place. Every later step
        uses the physical path printed, so a link retargeted after the
        check changes nothing that follows. Only once it is accepted is the
        work directory made 0700 (a second command), so a directory another
        account owns is never chmodded; no ancestor is ever changed.

        A refusal raises :class:`clustrix.work_root.WorkRootRefused`, the
        reason first. Where ``ls`` shows an ACL (``+``) that neither
        ``getfacl`` nor ``nfs4_getfacl`` can read, a WARNING names the path
        and the check goes on. University home filesystems commonly carry
        ACLs, and refusing every such directory unread would stop the
        verified SLURM backend on them; the cost is that an unreadable ACL
        is trusted.

        ``build_directory=True`` is for ``tools/`` and ``envs/``, whose
        contents are executed: ``judge`` is stricter there (its docstring),
        and the directory must not resolve elsewhere, since the build uses
        the path it was given.
        """
        nonce = secrets.token_hex(8)
        wanted = self.resolve_remote_path(work_dir)
        out, _ = self.execute_remote_command(facts_script(wanted, nonce), check=True)
        facts = parse_facts(out, nonce)
        if build_directory and facts.root != wanted:
            raise WorkRootRefused(
                f"clustrix: {wanted} resolves to {facts.root}, and the "
                "environment build uses the path it was given, so it is not "
                "used through a link. Remove the link.",
                only_the_directory=True,
            )
        warn_of_unread_acls(judge(facts, build_directory), self.config.cluster_host)
        self.execute_remote_command(f"chmod 700 {shlex.quote(facts.root)}", check=True)
        return facts.root

    def private_build_directory(
        self, directory: str, dependents: Sequence[str] = ()
    ) -> Tuple[str, bool]:
        """``directory`` (``tools/``, ``envs/``, an environment), proven
        this account's alone, or a new one made in its place; and whether
        it was replaced.

        ``dependents`` were built with what is in ``directory``: when it is
        replaced, they are moved aside first, so a process that dies
        between the two renames leaves nothing built from the old one.

        What is in these is executed as it stands, so one that anyone but
        its owner could write to -- or that is a link, or that another
        account owns -- is neither refused nor made 0700 and reused: it is
        moved aside (:meth:`move_aside`) and a new one is made 0700 and
        checked again. Its parent is the work root, already proven
        private, so no one else can make or swap what is renamed. A
        problem above it still refuses, as does a new directory that fails
        the check.
        """
        try:
            return self.verified_work_root(directory, build_directory=True), False
        except WorkRootRefused as refused:
            if not refused.only_the_directory:
                raise
            for dependent in dependents:
                self.move_aside(
                    dependent, f"it was built with {directory}, which is replaced."
                )
            self.move_aside(directory, str(refused))
        return self.verified_work_root(directory, build_directory=True), True

    def move_aside(self, directory: str, reason: str) -> None:
        """Rename ``directory``, if it exists, to
        ``<name>.untrusted-<UTC time>-<random>``, with a WARNING giving
        ``reason`` and saying it may be deleted."""
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        aside = f"{directory}.untrusted-{stamp}-{secrets.token_hex(4)}"
        source, target = shlex.quote(directory), shlex.quote(aside)
        out, _ = self.execute_remote_command(
            f"if [ -e {source} ] || [ -L {source} ]; then "
            f"mv -- {source} {target} && echo moved; fi",
            check=True,
        )
        if out.strip() == "moved":
            logger.warning(
                "%s on %s was moved to %s and is not used: %s It may be "
                "deleted. A new one is being built in its place.",
                directory,
                self.config.cluster_host,
                aside,
                reason,
            )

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
        with self._channel(self._open_sftp) as sftp:
            sftp.put(local_path, remote_path)

    def download_file(self, remote_path: str, local_path: str):
        """Download file from remote cluster."""
        if self.ssh_client is None:
            raise RuntimeError(
                "SSH client not connected. Call setup_ssh_connection() first."
            )
        with self._channel(self._open_sftp) as sftp:
            sftp.get(remote_path, local_path)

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
        with self._channel(self._open_sftp) as sftp:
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
        with self._channel(self._open_sftp) as sftp:
            with sftp.open(remote_path, "w" if mode is None else "wx") as f:
                if mode is not None:
                    sftp.chmod(remote_path, mode)
                f.write(content)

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
        # The channel is closed whatever happens (``_channel``), and this
        # method is the reason that matters: a missing file is its
        # *expected* answer, and sftp.stat raises for it. While the close
        # sat inside the try, every "no, that file is not there" leaked an
        # SFTP channel for the life of the connection, and the exception
        # that caused it was swallowed -- so a submitter polling for a result
        # file ran out of channels with nothing in the log to say why. A
        # channel that failed to open says nothing about the file, so that
        # propagates.
        with self._channel(self._open_sftp) as sftp:
            try:
                sftp.stat(remote_path)
                return True
            except FileNotFoundError:
                # The one exception that *is* an answer. paramiko maps the
                # server's SFTP_NO_SUCH_FILE onto errno ENOENT, which Python
                # raises as FileNotFoundError; PermissionError and friends
                # are deliberately not caught here.
                return False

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
