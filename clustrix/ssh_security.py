"""Shared SSH host key verification policy for all paramiko connections.

Every site in clustrix that opens a ``paramiko.SSHClient`` connection must
decide what to do when it doesn't recognize the remote host's key. Historically
every call site used ``paramiko.AutoAddPolicy()``, which silently accepts and
trusts *any* host key on first connection -- this makes every SSH connection
clustrix makes vulnerable to a machine-in-the-middle attack, since there is no
verification against the user's ``known_hosts`` at all.

This module is the single place that decision is made. Every call site in
clustrix must call :func:`configure_host_key_policy` on its ``SSHClient``
instead of calling ``set_missing_host_key_policy`` directly.

Default behavior (``ssh_host_key_policy="reject"``, the ``ClusterConfig``
default): host keys are checked against the system and user
``known_hosts`` files, and an unrecognized host key raises
:class:`HostKeyVerificationError` with the exact ``ssh-keyscan`` command
needed to add it. Opting into the old, insecure "trust everything"
behavior requires setting ``ssh_host_key_policy="auto_add"`` on
``ClusterConfig`` explicitly -- it is never the default. Even then, the key
is *appended* to ``known_hosts`` by :class:`AppendUnknownHostKeyPolicy`
rather than persisted the way ``paramiko.AutoAddPolicy`` does it, which is
by rewriting the whole file (issue #157).
"""

import base64
import functools
import hashlib
import logging
import os
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

import paramiko
from paramiko.hostkeys import HostKeyEntry

from .config import config_source_is_trusted, get_config_source, write_text_securely

logger = logging.getLogger(__name__)

#: The only values accepted for ``ClusterConfig.ssh_host_key_policy``.
VALID_HOST_KEY_POLICIES = ("reject", "auto_add")

#: The policy that *weakens* verification. Asking for the strict one is
#: always allowed -- a claim of distrust costs nothing to believe -- but
#: asking for this one turns host key checking off for a host, persistently
#: and globally, and so is a security decision in exactly the sense a
#: credential release is. See :func:`host_key_policy_name`.
WEAKENING_HOST_KEY_POLICY = "auto_add"

#: How OpenSSH spells each of those policies in ``StrictHostKeyChecking``.
#: ``yes`` refuses a host whose key is not already in ``known_hosts``;
#: ``accept-new`` trusts it on first contact and records it, which is what
#: :class:`AppendUnknownHostKeyPolicy` does on the paramiko side.
OPENSSH_STRICT_HOST_KEY_CHECKING = {"reject": "yes", "auto_add": "accept-new"}


class HostKeyVerificationError(paramiko.SSHException):
    """Raised when a remote host's SSH key is not in the known_hosts files.

    Subclasses ``paramiko.SSHException`` so code that already catches that
    (or ``Exception``) continues to see connection failures as failures --
    it just gets a much more actionable message.

    ``hostname`` is the name the key would be filed under in ``known_hosts``
    (``[host]:port`` for a non-default port) and ``key`` is the key that was
    offered, so a caller that has shown the user the fingerprint can trust
    *that* key with :func:`trust_offered_host_key` instead of scanning the
    host a second time and trusting whatever answers then.
    """

    def __init__(self, message: str, hostname: str, key: paramiko.PKey):
        super().__init__(message)
        self.hostname = hostname
        self.key = key

    @property
    def fingerprint(self) -> str:
        return f"{self.key.get_name()} {_fingerprint(self.key)}"


def _fingerprint(key: paramiko.PKey) -> str:
    """SHA256 fingerprint in the same format ``ssh-keygen -l`` prints."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


#: What a hostname may contain before clustrix connects to it or prints it
#: in a command: letters, digits, ``.``, ``-``, ``_`` and the ``:`` / ``%``
#: of an IPv6 address and zone. Nothing a shell treats specially, and a
#: leading ``-`` is refused separately, so a "hostname" cannot be an option.
_HOSTNAME_CHARACTERS = re.compile(r"[A-Za-z0-9._:%-]+")


def validate_hostname(hostname: object) -> str:
    """``hostname`` if it is a plain hostname or IP address; raise otherwise.

    Checked before every connection (:func:`configure_host_key_policy`
    installs it on the client), because the name is also printed into the
    shell commands the host-key messages offer, and a configuration file can
    choose it.
    """
    text = str(hostname or "")
    if not _HOSTNAME_CHARACTERS.fullmatch(text) or text.startswith("-"):
        raise ValueError(
            f"cluster_host {text!r} is not a hostname or IP address: only "
            f"letters, digits, '.', '-', '_', ':' and '%' are allowed, and it "
            f"may not start with '-'."
        )
    return text


def known_hosts_name(hostname: str, port: object = 22) -> str:
    """The name ``known_hosts`` files a host under: ``[host]:port`` off port 22."""
    port = int(str(port or 22))
    return hostname if port == 22 else f"[{hostname}]:{port}"


def pin_offered_key_command(name: str, key: paramiko.PKey) -> str:
    """A shell command appending exactly ``key`` for ``name`` to known_hosts.

    The line is built from the key clustrix was offered, not from a second
    scan of the host -- ``ssh-keyscan`` trusts whatever answers then, which
    need not be what the fingerprint shown described. Creates ``~/.ssh``
    0700 and the file 0600 first, so it works on an account that has never
    used ssh. Every word is quoted.
    """
    line = f"{name} {key.get_name()} {key.get_base64()}"
    known_hosts = shlex.quote(str(user_known_hosts_path()))
    known_dir = shlex.quote(str(user_known_hosts_path().parent))
    return (
        f"mkdir -p -m 700 {known_dir} && printf '%s\\n' {shlex.quote(line)} "
        f">> {known_hosts} && chmod 600 {known_hosts}"
    )


class HostKeyChangedError(paramiko.BadHostKeyException):
    """A host already in ``known_hosts`` offered a *different* key.

    paramiko's own ``BadHostKeyException`` says "does not match" and prints
    two base64 blobs, with no fingerprint a person can compare and nothing
    about what to do. A subclass, so code catching the paramiko exception
    still catches this. The connection that raised it is refused under
    either ``ssh_host_key_policy``; ``policy`` is the one in effect, because
    the advice differs: under ``auto_add`` removing the old entry and
    reconnecting would accept whatever key is offered next.
    """

    def __init__(self, hostname, got_key, expected_key, port=22, policy="reject"):
        super().__init__(hostname, got_key, expected_key)
        self.known_hosts_name = known_hosts_name(hostname, port)
        self.policy = policy

    def __str__(self) -> str:
        name = self.known_hosts_name
        quoted_file = shlex.quote(str(user_known_hosts_path()))
        auto_add = (
            "\nssh_host_key_policy is 'auto_add': do NOT just remove the old "
            "entry and reconnect, because the next connection would accept "
            "whatever key it is offered. Run both commands above, which pin "
            "the confirmed key, or set ssh_host_key_policy='reject' before "
            "reconnecting."
            if self.policy == WEAKENING_HOST_KEY_POLICY
            else ""
        )
        return (
            f"The SSH host key of {name} has CHANGED since it was recorded in "
            f"your known_hosts, so clustrix refused the connection. Either "
            f"the host was reinstalled or its keys were rotated, or someone "
            f"is intercepting the connection (machine-in-the-middle).\n"
            f"  Expected (known_hosts): {self.expected_key.get_name()} "
            f"{_fingerprint(self.expected_key)}\n"
            f"  Offered now:            {self.key.get_name()} "
            f"{_fingerprint(self.key)}\n"
            f"Do not accept it until the cluster's administrators have "
            f"confirmed that the offered fingerprint is the host's new key. "
            f"Once they have, replace the old entry with exactly the offered "
            f"key:\n"
            f"  ssh-keygen -R {shlex.quote(name)} -f {quoted_file}\n"
            f"  {pin_offered_key_command(name, self.key)}"
            f"{auto_add}"
        )


def _connect_explaining_a_changed_key(connect, policy, *args, **kwargs):
    """``SSHClient.connect``, refusing a malformed host, explaining a changed key.

    Installed on every client by :func:`configure_host_key_policy`, which
    every connection site already has to call -- the one place that reaches
    them all.
    """
    hostname = args[0] if args else kwargs.get("hostname")
    validate_hostname(hostname)
    try:
        return connect(*args, **kwargs)
    except paramiko.BadHostKeyException as exc:
        if isinstance(exc, HostKeyChangedError):
            raise
        port = args[1] if len(args) > 1 else kwargs.get("port", 22)
        raise HostKeyChangedError(
            hostname, exc.key, exc.expected_key, port, policy
        ) from exc


class RejectUnknownHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Reject any host key not already present in the client's known_hosts.

    This is paramiko's built-in ``RejectPolicy`` behavior, but with an
    actionable error message: which host, which key, and the exact command
    to run to add it deliberately.
    """

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        # The command pins the key clustrix was offered -- the one whose
        # fingerprint is shown -- rather than rescanning the host, which
        # would trust whatever answered the second time.
        add = pin_offered_key_command(hostname, key)

        raise HostKeyVerificationError(
            f"Host key verification failed for '{hostname}': this host is not "
            f"in your known_hosts file(s), so clustrix refused the connection "
            f"rather than risk a machine-in-the-middle attack.\n"
            f"  Offered key: {key.get_name()} {_fingerprint(key)}\n\n"
            f"To fix this:\n"
            f"  1. If the fingerprint above matches the one the host's "
            f"administrators publish, record exactly this key: the notebook "
            f"widget's 'Trust this host', "
            f"clustrix.ssh_security.trust_offered_host_key(error) on this "
            f"exception, or from a shell:\n"
            f"       {add}\n"
            f"     then retry.\n"
            f"  2. If you understand the risk and want clustrix to trust "
            f"unknown host keys automatically (NOT recommended -- this is "
            f"exactly the behavior that enables MITM attacks), set on "
            f"ClusterConfig:\n"
            f'       ssh_host_key_policy="auto_add"\n',
            hostname=hostname,
            key=key,
        )


class AppendUnknownHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Trust an unknown host key and *append* it to ``known_hosts``.

    Installed by ``ssh_host_key_policy="auto_add"`` in place of paramiko's
    own ``AutoAddPolicy``, which cannot be used here: its
    ``missing_host_key`` calls ``client.save_host_keys(filename)``, and
    that method reloads the file and then opens it ``"w"`` -- truncate --
    and re-emits every entry from paramiko's in-memory model. Accepting one
    key therefore rewrites the user's entire file. Three things follow, all
    of them measured rather than argued (issue #157):

    * **Content paramiko cannot round-trip is destroyed.** Comments, blank
      lines, one line naming several hosts, and any key type paramiko has
      no parser for (``sk-ssh-ed25519@openssh.com``, which OpenSSH itself
      reads) do not come back out. Nothing fails at the time.
    * **Concurrent writers interleave.** Twelve threads adding at once
      corrupted the file in 10 runs out of 10, leaving NUL runs and
      half-written base64 in the middle of unrelated entries.
    * **An interrupted rewrite truncates**, losing everything past the cut.

    Once one line is cut mid-base64, ``paramiko.HostKeys.load`` raises
    ``InvalidHostKey`` on it, so *every later* connection fails -- the
    user's own ``ssh`` included, to hosts that had nothing to do with
    clustrix.

    A new host key is one new line, so this appends that line and touches
    nothing else. It is what ``ssh-keyscan host >> ~/.ssh/known_hosts``
    does, and what the ``reject`` policy's own error message tells the user
    to run.

    **What this does not protect against.** A single ``O_APPEND`` write of
    one short line is atomic against other appenders on a local
    filesystem, which is why concurrent adds cannot interleave and a crash
    cannot leave half a line. It is *not* a lock, and it makes no claim
    about NFS, where ``O_APPEND`` is not honoured. It cannot defend the
    file against another tool that rewrites it wholesale -- ``ssh-keygen
    -R`` does exactly that -- it only guarantees clustrix is not one of
    them. And appending never removes anything, so a host whose key
    genuinely changed keeps its stale line; that is not a regression,
    because paramiko raises ``BadHostKeyException`` for a known host with a
    changed key without ever consulting this policy, and ``auto_add`` never
    had a say in it.
    """

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        # In-memory first, so the rest of *this* process recognises the host
        # even if the file write fails and raises.
        client.get_host_keys().add(hostname, key.get_name(), key)
        known_hosts = _append_known_host(hostname, key)
        logger.warning(
            "Trusted the unverified host key %s offered by %s and appended it "
            "to %s.",
            _fingerprint(key),
            hostname,
            known_hosts,
        )


def _append_known_host(hostname: str, key: paramiko.PKey) -> Path:
    """Append one ``known_hosts`` line for ``hostname``; return the file."""
    line = HostKeyEntry([hostname], key).to_line()
    if line is None:  # pragma: no cover - paramiko sets valid=True in __init__
        raise paramiko.SSHException(
            f"Cannot record the host key offered by '{hostname}': paramiko "
            f"produced no known_hosts line for a {key.get_name()} key."
        )
    known_hosts = user_known_hosts_path()
    # OpenSSH's own modes for a directory it creates before first contact.
    # write_text_securely creates the file itself at 0600.
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # append=True is the mode write_text_securely documents for exactly this
    # file: it appends with a single O_APPEND write, does not
    # follow-and-chmod (known_hosts is commonly a symlink into a dotfiles
    # repo), and leaves the mode of a file it did not create alone.
    write_text_securely(known_hosts, line, append=True)
    return known_hosts


def trust_offered_host_key(error: HostKeyVerificationError) -> Path:
    """Record the key a refused connection was offered; return the file.

    For a caller that caught :class:`HostKeyVerificationError`, showed the
    user ``error.fingerprint`` and was told to go ahead. It records exactly
    the key that was shown. Re-scanning the host instead would trust
    whatever answers the second time, which need not be what the user
    approved.

    Like ``ssh_host_key_policy="auto_add"`` this is persistent and global --
    the user's own ``ssh`` will accept the host afterwards -- so it must only
    ever follow an explicit decision by the person at the keyboard.
    """
    known_hosts = _append_known_host(error.hostname, error.key)
    logger.warning(
        "Trusted the host key %s offered by %s, at the user's request, and "
        "appended it to %s.",
        error.fingerprint,
        error.hostname,
        known_hosts,
    )
    return known_hosts


def user_known_hosts_path() -> Path:
    """The known_hosts file clustrix reads and writes.

    Derived from ``$HOME`` so a test, a container or a relocated home can
    redirect it. Every OpenSSH *subprocess* must be handed this path
    explicitly with ``-o UserKnownHostsFile=``: OpenSSH resolves ``~`` from
    the passwd database rather than the environment, so without that the
    Python side of clustrix verifies against one file while ssh appends to
    another.

    This is the single definition. ``ssh_utils`` imports it rather than
    recomputing the path, because two copies of a rule like this drift and
    the drift is invisible until the two disagree on a machine where the
    passwd home and ``$HOME`` differ.
    """
    return Path(os.path.expanduser("~")) / ".ssh" / "known_hosts"


def _load_known_hosts(client: paramiko.SSHClient) -> None:
    """Load system and user known_hosts files into the client.

    The second call looks redundant -- ``load_system_host_keys(None)`` already
    reads ``~/.ssh/known_hosts`` -- and it is not. The two land in different
    places inside paramiko:

    * ``load_system_host_keys`` fills ``_system_host_keys``, which is consulted
      when verifying and **never written back**.
    * ``load_host_keys`` fills ``_host_keys``, which is what
      ``client.get_host_keys()`` returns and what
      :class:`AppendUnknownHostKeyPolicy` adds to, so that a host accepted
      earlier in this process is recognised later in it.

    It also sets paramiko's ``_host_keys_filename``, which used to be the
    load-bearing part: ``paramiko.AutoAddPolicy`` persists a key only when
    that attribute is set, and it persists it by rewriting the whole file.
    Nothing calls ``save_host_keys`` any more (issue #157), so the attribute
    is now incidental -- but the call still is not redundant, because
    ``get_host_keys()`` would otherwise be empty. Covered by
    ``tests/unit/test_host_key_policy.py::test_user_known_hosts_file_is_actually_loaded``.
    """
    client.load_system_host_keys()
    user_known_hosts = user_known_hosts_path()
    if user_known_hosts.exists():
        client.load_host_keys(str(user_known_hosts))


def host_key_policy_name(config: Optional[object] = None) -> str:
    """The validated ``ssh_host_key_policy`` that applies to ``config``.

    Split out of :func:`configure_host_key_policy` because paramiko is not
    the only thing in clustrix that opens an SSH connection:
    ``ssh_utils.deploy_public_key`` shells out to ``ssh-copy-id``, and that
    subprocess used to hardcode ``StrictHostKeyChecking=accept-new`` --
    silently applying the deliberate opt-out to every user, including the
    default ``reject``. Two readings of the same setting drift, so there is
    one reading and both callers use it.

    **A weakening may only come from a source the user chose.**
    ``ssh_host_key_policy`` is an ordinary declared field, so a
    ``./clustrix.yml`` in a cloned repository sets it as easily as it sets
    ``cluster_host`` -- and setting it to ``auto_add`` is the whole of what
    an attacker needs. Measured before this check existed, with a
    working-directory file naming a host and ``ssh_host_key_policy:
    auto_add`` and **no credential of any kind**: the credential gate
    refused (``GATE REFUSES: True``) and ``deploy_public_key`` returned
    ``True`` anyway, with the server logging two ``('victim',
    'publickey')`` authentications -- an identity out of the user's
    ``~/.ssh/config`` (see :func:`clustrix.ssh_utils.deploy_public_key`)
    getting past a host key barrier this setting had removed.

    The damage does not end with the process. ``auto_add`` *persists*:
    that run wrote 8 entries into the user's global ``known_hosts``, and a
    second, entirely fresh interpreter -- no attacker file present, the
    default ``reject`` policy in force -- then found the attacker's host
    already trusted for all three host key algorithms. Nothing clears
    that.

    So this follows the rule the provenance record already uses: a claim of
    *distrust* is safe to believe from anybody, and a claim of *trust* is
    what an attacker would write. ``reject`` is honoured whatever said it;
    ``auto_add`` is honoured only from a configuration
    :func:`clustrix.config.config_source_is_trusted` vouches for, and is
    otherwise downgraded to ``reject`` with a warning naming the file. A
    mapping carries no provenance record at all -- it is a bag of values,
    not an object a loader stamped -- so it cannot license a weakening
    either; that is the same fail-closed reading
    :func:`clustrix.config.get_config_source` gives an object that lost its
    stamp.

    Args:
        config: A ``ClusterConfig``, a mapping carrying an
            ``"ssh_host_key_policy"`` key (the notebook widget hands its
            configuration over as a dict), or ``None``. ``None`` and a
            missing key both mean the secure default, ``"reject"``.

    Raises:
        ValueError: if the value is neither ``"reject"`` nor ``"auto_add"``.
    """
    if isinstance(config, Mapping):
        policy_name = config.get("ssh_host_key_policy") or "reject"
    else:
        policy_name = getattr(config, "ssh_host_key_policy", None) or "reject"
    if policy_name not in VALID_HOST_KEY_POLICIES:
        raise ValueError(
            f"Invalid ssh_host_key_policy={policy_name!r}. "
            f"Valid values are {VALID_HOST_KEY_POLICIES!r}."
        )
    if policy_name == WEAKENING_HOST_KEY_POLICY and not may_weaken_host_key_checking(
        config
    ):
        logger.warning(
            "Ignoring ssh_host_key_policy=%r for %r: turning host key "
            "verification off is a security decision, and this "
            "configuration did not come from anywhere you chose (its "
            "provenance is %r). Host keys will be verified. If this really "
            "is your own setting, move it into your clustrix configuration "
            "directory, pass it to configure(), or name the file with "
            "load_config(path).",
            policy_name,
            getattr(config, "cluster_host", None)
            or (config.get("cluster_host") if isinstance(config, Mapping) else None),
            (
                "none (a mapping carries no provenance)"
                if isinstance(config, Mapping)
                else get_config_source(config)
            ),
        )
        return "reject"
    return policy_name


def may_weaken_host_key_checking(config: Optional[object] = None) -> bool:
    """Whether ``config`` is entitled to turn host key verification off.

    Separate from :func:`host_key_policy_name` so that the question has a
    name and can be asked about, and so the answer is one expression rather
    than one per caller -- which is how ``ssh_host_key_policy`` came to be
    obeyed by ``add_host_key``, by the ``ssh-copy-id`` subprocess and by
    every paramiko connection without any of them asking who set it.

    A mapping is refused because it has no provenance to read, not because
    mappings are suspect: :func:`clustrix.config.config_source_is_trusted`
    reads an attribute a loader stamps on a ``ClusterConfig``, and a dict
    never went through one.
    """
    if config is None or isinstance(config, Mapping):
        return False
    return config_source_is_trusted(config)


def openssh_strict_host_key_checking(config: Optional[object] = None) -> str:
    """``StrictHostKeyChecking`` value for an OpenSSH subprocess.

    The one translation of :func:`host_key_policy_name` into OpenSSH's
    vocabulary, so a ``ssh``/``ssh-copy-id`` invocation cannot end up more
    permissive than the paramiko connections beside it.
    """
    return OPENSSH_STRICT_HOST_KEY_CHECKING[host_key_policy_name(config)]


def configure_host_key_policy(
    client: paramiko.SSHClient, config: Optional[object] = None
) -> None:
    """Set up host key loading and verification policy on ``client``.

    This is the single implementation every clustrix call site must use in
    place of ``client.set_missing_host_key_policy(paramiko.AutoAddPolicy())``.

    Args:
        client: The ``paramiko.SSHClient`` to configure. Must be configured
            before ``client.connect(...)`` is called.
        config: A ``ClusterConfig`` instance (or any object exposing a
            ``ssh_host_key_policy`` attribute), a mapping carrying an
            ``"ssh_host_key_policy"`` key (the notebook widget hands its
            configuration over as a dict), or ``None``. When ``None``, or
            when the key/attribute is absent, the secure default
            (``"reject"``) applies -- there is no code path that silently
            becomes insecure for lack of a config object.

    Raises:
        ValueError: if ``config.ssh_host_key_policy`` is set to something
            other than ``"reject"`` or ``"auto_add"``.
    """
    _load_known_hosts(client)

    policy_name = host_key_policy_name(config)

    # A host whose recorded key changed raises from inside ``connect``, not
    # through the missing-key policy, so the explanation -- and the hostname
    # check -- is attached here, the one call every connection site already
    # makes. Rewrapped on a second call so the policy it reports is current.
    connect = client.connect
    if isinstance(connect, functools.partial):
        connect = connect.args[0]
    client.connect = functools.partial(  # type: ignore[method-assign]
        _connect_explaining_a_changed_key, connect, policy_name
    )

    if policy_name == "auto_add":
        logger.warning(
            "ssh_host_key_policy='auto_add': unknown SSH host keys will be "
            "trusted automatically without verification. This is insecure "
            "and vulnerable to machine-in-the-middle attacks; use only for "
            "deliberate first contact with a host you already trust "
            "out-of-band."
        )
        # Not paramiko.AutoAddPolicy: that one persists the key it accepted
        # by rewriting the user's entire known_hosts, which loses content it
        # cannot round-trip and corrupts the file outright under a concurrent
        # writer or an interrupted write. AppendUnknownHostKeyPolicy adds the
        # one new line instead, and creates the file and its 0700 directory
        # itself if they do not exist yet -- so, unlike the paramiko policy,
        # it does not silently persist nothing on a machine that has never
        # had a ~/.ssh/known_hosts. See issue #157 and the class docstring.
        client.set_missing_host_key_policy(AppendUnknownHostKeyPolicy())
    else:
        client.set_missing_host_key_policy(RejectUnknownHostKeyPolicy())
