"""
SSH key automation utilities for Clustrix cluster authentication.

This module provides functions to automatically detect, generate, and deploy
SSH keys for seamless cluster authentication setup.
"""

import os
import re
import subprocess
import logging
import platform
from pathlib import Path
from typing import Optional, Tuple, List, Dict, Any
import paramiko
from clustrix.config import ClusterConfig
from clustrix.credential_release import CredentialTarget, hostless_secret_refusal
from clustrix.auth_fallbacks import setup_auth_with_fallback
from clustrix.ssh_security import (
    configure_host_key_policy,
    host_key_policy_name,
    openssh_strict_host_key_checking,
    user_known_hosts_path as _user_known_hosts_path,
)
from clustrix.credential_manager import write_text_securely

logger = logging.getLogger(__name__)


class SSHKeySetupError(Exception):
    """Base exception for SSH key setup failures."""

    pass


class SSHKeyGenerationError(SSHKeySetupError):
    """Failed to generate SSH key pair."""

    pass


class SSHKeyDeploymentError(SSHKeySetupError):
    """Failed to deploy public key to remote host."""

    pass


class SSHConnectionError(SSHKeySetupError):
    """Failed to establish SSH connection."""

    pass


#: A key this module generated itself. ``setup_ssh_keys`` names its keys
#: ``id_<type>_clustrix_<username>_<alias-or-host>`` (see the naming block in
#: that function), and the two bare ``id_<type>_clustrix`` names an earlier
#: version produced. Discovery used to list six exact filenames, none of which
#: could ever match a generated name -- so ``setup_ssh_keys`` could not verify
#: the key it had just deployed, and a second run did not notice the key
#: already existed. The pattern is deliberately narrow: it will not match
#: ``config``, ``known_hosts``, ``authorized_keys`` or a ``.pub`` file.
_CLUSTRIX_KEY_NAME = re.compile(r"^id_[A-Za-z0-9]+_clustrix(_.+)?$")

#: One line of a ``.pub`` file. Group 1 is ``<type> <base64>``: the part that
#: identifies the key, free of every shell metacharacter.
_PUBLIC_KEY_LINE = re.compile(r"^([A-Za-z0-9@.-]+ [A-Za-z0-9+/]+={0,3})( [^\n]*)?$")

#: Endings that pattern would otherwise accept. ``.pub`` is the public half;
#: the rest are copies somebody set aside, and a retired key must not be
#: offered to a host just because its name still starts the right way.
_NOT_A_PRIVATE_KEY_SUFFIXES = (".pub", ".bak", ".old", ".orig", ".backup", "~")

#: Private key names OpenSSH itself uses by default.
_STANDARD_KEY_NAMES = [
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
]


def find_ssh_keys() -> List[str]:
    """
    Find existing SSH private keys in ~/.ssh/ directory.

    Both the standard OpenSSH key names and the keys clustrix generates for
    itself are considered. Anything else in ``~/.ssh`` is ignored.

    Returns:
        List of paths to existing SSH private key files
    """
    ssh_dir = Path.home() / ".ssh"
    if not ssh_dir.exists():
        return []

    key_names = list(_STANDARD_KEY_NAMES)
    try:
        clustrix_names = sorted(
            entry.name
            for entry in ssh_dir.iterdir()
            if _CLUSTRIX_KEY_NAME.match(entry.name)
            and not entry.name.endswith(_NOT_A_PRIVATE_KEY_SUFFIXES)
        )
    except OSError:
        clustrix_names = []
    key_names.extend(name for name in clustrix_names if name not in key_names)

    existing_keys = []
    for key_name in key_names:
        key_path = ssh_dir / key_name
        if key_path.exists() and key_path.is_file():
            # Verify it's actually a private key by checking permissions and content
            try:
                # Check permissions only on Unix-like systems
                permission_ok = True
                if platform.system() != "Windows":
                    permission_ok = (key_path.stat().st_mode & 0o077) == 0

                if permission_ok:
                    with open(key_path, "r") as f:
                        content = f.read(100)  # Read first 100 chars
                        if "PRIVATE KEY" in content:
                            existing_keys.append(str(key_path))
            except (OSError, PermissionError):
                continue

    return existing_keys


def detect_working_ssh_key(
    hostname: str,
    username: str,
    port: int = 22,
    config: Optional[ClusterConfig] = None,
) -> Optional[str]:
    """Check if any existing SSH key already works for this host."""
    return detect_existing_ssh_key(hostname, username, port, config=config)


def validate_ssh_key(
    hostname: str,
    username: str,
    key_path: str,
    port: int = 22,
    config: Optional[ClusterConfig] = None,
) -> bool:
    """Verify that a specific SSH key enables passwordless authentication."""
    try:
        client = paramiko.SSHClient()
        configure_host_key_policy(client, config)

        # Try to connect with this specific key
        client.connect(
            hostname=hostname,
            username=username,
            port=port,
            key_filename=key_path,
            timeout=10,
            auth_timeout=10,
            banner_timeout=10,
            look_for_keys=False,  # Only use the specified key
            allow_agent=False,  # Don't use SSH agent
        )

        # If we get here, the connection worked
        client.close()
        logger.info(f"SSH key validation successful: {key_path}")
        return True

    except Exception as e:
        logger.debug(f"SSH key validation failed for {key_path}: {e}")
        return False


def detect_existing_ssh_key(
    hostname: str,
    username: str,
    port: int = 22,
    config: Optional[ClusterConfig] = None,
) -> Optional[str]:
    """
    Check if SSH keys already work for the given host.

    Args:
        hostname: Target hostname
        username: SSH username
        port: SSH port (default 22)
        config: Optional ClusterConfig, consulted for ssh_host_key_policy.
            Defaults to strict host key verification when omitted.

    Returns:
        Path to working SSH key, or None if no key works
    """
    ssh_keys = find_ssh_keys()

    for key_path in ssh_keys:
        try:
            # Test SSH connection with this key
            client = paramiko.SSHClient()
            configure_host_key_policy(client, config)

            # Try to connect with this key
            client.connect(
                hostname=hostname,
                username=username,
                port=port,
                key_filename=key_path,
                timeout=10,
                auth_timeout=10,
                banner_timeout=10,
                look_for_keys=False,  # Only use the specified key
                allow_agent=False,  # Don't use SSH agent
            )

            # If we get here, the connection worked
            client.close()
            logger.info(f"Found working SSH key: {key_path}")
            return key_path

        except Exception as e:
            logger.debug(f"SSH key {key_path} failed for {hostname}: {e}")
            continue

    return None


def generate_ssh_key_pair(
    key_name: str, key_type: str = "ed25519", key_dir: Optional[Path] = None
) -> Tuple[str, str]:
    """Generate new SSH key pair with proper permissions.

    ``key_dir`` defaults to ``~/.ssh``, resolved when the call is made rather
    than when this module is imported. It used to be a default *argument*,
    ``key_dir: Path = Path.home() / ".ssh"``, which Python evaluates exactly
    once at import and then reuses forever -- so any later change to ``$HOME``
    was ignored and the key landed in the home directory that happened to be
    in force when ``clustrix`` was first imported.

    That was latent only because the sole caller passes ``key_dir``
    explicitly. It is the same defect that wrote 1,191 junk entries into a
    developer's real ``~/.ssh/known_hosts``: a home-directory path frozen
    somewhere it could not follow a redirected ``$HOME``. The test suite
    redirects ``$HOME`` per test *after* import, so the frozen default
    pointed at the developer's real ``~/.ssh`` for the entire run.
    """
    if key_dir is None:
        key_dir = Path.home() / ".ssh"
    key_path = str(key_dir / key_name)
    return generate_ssh_key(key_path, key_type)


def generate_ssh_key(
    key_path: str,
    key_type: str = "ed25519",
    comment: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Generate an SSH key pair, without a passphrase, using ssh-keygen.

    The key is for unattended jobs, so it has no passphrase. There used to be
    a ``passphrase`` parameter that no caller set; it went to ssh-keygen as
    ``-N <passphrase>``, on the command line, where any local user can read
    it (``ps``, ``/proc/<pid>/cmdline``). It was removed rather than kept.

    Args:
        key_path: Path for the private key file
        key_type: Type of key to generate ('ed25519', 'rsa', 'ecdsa')
        comment: Comment for the key (defaults to user@hostname)

    Returns:
        Tuple of (private_key_path, public_key_path)

    Raises:
        SSHKeyGenerationError: If key generation fails
    """
    try:
        # Ensure ssh-keygen is available
        # bandit B603 B607: argv list, no shell; probes for ssh-keygen by name.
        subprocess.run(
            ["ssh-keygen", "--help"], capture_output=True, check=False
        )  # nosec B603 B607
    except FileNotFoundError:
        raise SSHKeyGenerationError(
            "ssh-keygen not found. Please install OpenSSH client."
        )

    # Prepare ssh-keygen command
    cmd = ["ssh-keygen", "-t", key_type, "-f", key_path, "-N", ""]

    if comment:
        cmd.extend(["-C", comment])

    # Create directory if it doesn't exist
    key_dir = Path(key_path).parent
    key_dir.mkdir(mode=0o700, exist_ok=True)

    try:
        # stdin is closed on purpose. When key_path already exists
        # ssh-keygen asks "Overwrite (y/n)?" and waits; its output is
        # captured here, so on a terminal that was a silent hang on a
        # question nobody could see. With no stdin it declines and exits
        # non-zero, and the key that was there is left alone.
        # bandit B603: argv list, no shell; ssh-keygen with arguments built above.
        subprocess.run(  # nosec B603
            cmd,
            capture_output=True,
            text=True,
            check=True,
            stdin=subprocess.DEVNULL,
        )
        logger.info(f"Generated SSH key pair: {key_path}")

        # Belt and braces, not a fix for a window: ssh-keygen creates
        # the private key itself with O_CREAT|O_EXCL at 0600 and the public
        # key at 0644, independently of umask (verified against OpenSSH
        # under umask 000 by tests/unit/test_credential_file_permissions.py
        # ::test_generated_private_key_is_never_world_readable). The key
        # therefore never exists wider than 0600, and nothing between
        # ssh-keygen and here widens it.
        os.chmod(key_path, 0o600)  # Private key: read/write for owner only
        os.chmod(f"{key_path}.pub", 0o644)  # Public key: readable by all

        return key_path, f"{key_path}.pub"

    except subprocess.CalledProcessError as e:
        # The refusal to overwrite goes to stdout, everything else to stderr.
        reason = (e.stderr or e.stdout or "").strip()
        raise SSHKeyGenerationError(f"Failed to generate SSH key: {reason}")


def add_host_key(hostname: str, port: int = 22) -> bool:
    """Scan ``hostname``'s host key and append it to ``known_hosts``.

    **Calling this is a decision, not a convenience.** It trusts whatever
    key the host presents, right now, with nothing to verify it against,
    and the result is persistent and global: the host counts as verified
    for every future connection this machine makes, clustrix's and the
    user's ``ssh`` alike. That is precisely the ``auto_add`` opt-out of
    ``ClusterConfig.ssh_host_key_policy``, which defaults to ``reject``.

    It stays exported because a user who calls it has chosen it. What was
    wrong was ``deploy_public_key`` calling it *unconditionally* "to avoid
    verification prompts": one deployment against a host named by a
    working-directory ``clustrix.yml`` silently marked that host verified
    forever, undoing on a later run the host key checking every paramiko
    path performs. It is now called only when the configured policy is
    ``auto_add``.

    Args:
        hostname: Target hostname
        port: SSH port (default 22)

    Returns:
        True if a key was scanned and appended, False otherwise.
    """
    try:
        cmd = ["ssh-keyscan"]
        if port != 22:
            cmd.extend(["-p", str(port)])
        cmd.append(hostname)

        # bandit B603: argv list, no shell; reached only under auto_add, a trusted-only setting.
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=10
        )  # nosec B603
        if result.returncode == 0 and result.stdout.strip():
            # Append to known_hosts file
            known_hosts_path = _user_known_hosts_path()
            known_hosts_path.parent.mkdir(mode=0o700, exist_ok=True)

            # Appended through the one sanctioned writer: if the file
            # does not exist yet it is created 0600 rather than at the
            # umask default. known_hosts holds no secret, so an existing
            # file keeps whatever mode and symlink the user gave it.
            write_text_securely(known_hosts_path, result.stdout, append=True)

            logger.info(f"Added host key for {hostname} to known_hosts")
            return True
        # Distinguishing these two matters: both used to return False and
        # log nothing above debug, so "the host offered no key" and "the
        # scan blew up" were the same answer to the caller (issue #123).
        logger.warning(
            "ssh-keyscan produced no host key for %s (exit %s): %s",
            hostname,
            result.returncode,
            result.stderr.strip() or "no output",
        )
    except Exception as e:
        logger.warning("Could not scan the host key of %s: %s", hostname, e)

    return False


def deploy_ssh_key(
    hostname: str,
    username: str,
    password: str,
    public_key_path: str,
    port: int = 22,
    config: Optional[ClusterConfig] = None,
) -> bool:
    """Deploy public key to remote authorized_keys using password auth."""
    return deploy_public_key(
        hostname, username, public_key_path, port, password, config=config
    )


#: What ``-F`` is pointed at when the user's own ``ssh_config`` may not
#: take part. ``/dev/null`` is an empty file that always exists, and naming
#: *any* file on the command line also makes OpenSSH skip the system-wide
#: ``/etc/ssh/ssh_config`` -- which is the other half of the same channel.
NO_SSH_CONFIG = "/dev/null"


def ssh_copy_id_command(
    public_key_path: str,
    username: str,
    hostname: str,
    port: int = 22,
    *,
    local_identities: bool,
    config: Optional[ClusterConfig] = None,
) -> List[str]:
    """The exact ``ssh-copy-id`` invocation :func:`deploy_public_key` runs.

    A function rather than a block inside the caller because this argv *is*
    the security decision at the OpenSSH boundary: every rule the paramiko
    call sites obey has to be re-expressed here, in OpenSSH's vocabulary,
    and a decision written inline is one nothing can point at.

    ``local_identities`` is :func:`~clustrix.credential_release
    .hostless_secret_refusal`'s answer, decided once by the caller for both
    halves of the deployment. When it is ``False`` three separate channels
    have to be shut, and closing two of them is worth nothing:

    * **The agent.** ``IdentityAgent=none``.
    * **The default identity files** (``~/.ssh/id_rsa`` and friends).
      ``IdentitiesOnly=yes`` alone does *not* do this -- ``ssh -G`` reports
      the defaults either way -- so the identity list is replaced with the
      key being deployed, which is the only one this operation is entitled
      to offer.
    * **The user's own** ``~/.ssh/config``. This one was missed, and it
      defeated the other two. OpenSSH resolves ``~`` from the passwd
      database rather than from ``$HOME``, so nothing in clustrix (or in a
      test) moves that file; an ``IdentityFile`` it supplies is loaded as
      *explicit*, which is precisely the category ``IdentitiesOnly=yes``
      exists to keep. Measured against a real server with otherwise
      identical flags: ``-F /dev/null`` gave ``rc=255, auths=[]``, and a
      ``Host * / IdentityFile`` stanza gave ``rc=0,
      [('victim', 'publickey')]``.

    So ``-F`` is not passed unconditionally, because a user's ``ssh_config``
    legitimately carries ``ProxyJump``, ``HostName``, ``Port`` and ``User``
    for the hosts they chose, and discarding those would break real
    deployments. It is passed on exactly the ``local_identities`` answer
    everything else here turns on: when the gate has refused to let ambient
    secrets reach this host, the ambient *configuration* may not supply one
    either. Nothing clustrix decided is lost with it -- the port, the
    account, the host key policy, the known_hosts file and the identity are
    all named explicitly on this command line, above ``ssh_config`` in
    OpenSSH's precedence.
    """
    cmd = ["ssh-copy-id", "-i", public_key_path]
    # The same host key policy every paramiko connection here obeys.
    # This used to be a hardcoded ``accept-new``: the one place clustrix
    # reaches for OpenSSH applied the deliberate opt-out to everybody.
    cmd.extend(
        [
            "-o",
            f"StrictHostKeyChecking={openssh_strict_host_key_checking(config)}",
        ]
    )
    # Point OpenSSH at the same known_hosts this module reads. It does
    # NOT resolve "~" from $HOME -- it reads the passwd database -- so
    # without this the Python half of clustrix loads one file while
    # ssh-copy-id appends to another. Anywhere the two differ (a
    # container, `sudo -u`, a login node with a relocated home) clustrix
    # verifies against a file it is not writing to. Verified with
    # `ssh -G`: with HOME set to a temporary directory it still reported
    # `userknownhostsfile /Users/<me>/.ssh/known_hosts`.
    cmd.extend(["-o", f"UserKnownHostsFile={_user_known_hosts_path()}"])
    if not local_identities:
        # ssh-copy-id pins identities only while it is *testing* which
        # keys are already installed; the invocation that actually logs
        # in and appends to authorized_keys runs plain ``ssh``, so
        # OpenSSH offers the default identity files and every key in the
        # agent -- to whatever host was named. Measured before this:
        # ``AUTH [('victim', 'publickey')]`` from an agent identity,
        # with the requested key installed, while the gate was refusing
        # the same host in the same call.
        #
        # ``-F`` first, and see this function's docstring: without it the
        # two options below are read out of a file the user's ssh_config
        # can add to, and an identity from there is "explicit" so
        # IdentitiesOnly keeps it.
        private_key_path = re.sub(r"\.pub$", "", public_key_path)
        cmd.extend(["-F", NO_SSH_CONFIG])
        cmd.extend(["-o", "IdentitiesOnly=yes"])
        cmd.extend(["-o", f"IdentityFile={private_key_path}"])
        cmd.extend(["-o", "IdentityAgent=none"])
    if port != 22:
        cmd.extend(["-p", str(port)])
    cmd.append(f"{username}@{hostname}")
    return cmd


def deploy_public_key(
    hostname: str,
    username: str,
    public_key_path: str,
    port: int = 22,
    password: Optional[str] = None,
    config: Optional[ClusterConfig] = None,
) -> bool:
    """
    Deploy public key to remote host's authorized_keys.

    Args:
        hostname: Target hostname
        username: SSH username
        public_key_path: Path to public key file
        port: SSH port (default 22)
        password: Password for initial authentication (if needed)
        config: Optional ClusterConfig, consulted for ssh_host_key_policy.
            Defaults to strict host key verification when omitted.

    Returns:
        True if deployment successful, False otherwise

    Raises:
        SSHKeyDeploymentError: If deployment fails
    """
    try:
        # Read public key content
        with open(public_key_path, "r") as f:
            public_key_content = f.read().strip()
    except IOError as e:
        raise SSHKeyDeploymentError(f"Cannot read public key file: {e}")

    # ``<type> <base64>`` is what identifies the key in authorized_keys, and
    # it is interpolated into a remote shell command below -- so it is
    # checked here against the only shape a public key can have.
    key_match = _PUBLIC_KEY_LINE.match(public_key_content)
    if key_match is None:
        raise SSHKeyDeploymentError(
            f"{public_key_path} is not an OpenSSH public key "
            "(expected '<type> <base64> [comment]' on one line)"
        )
    key_identity = key_match.group(1)

    # Whether OpenSSH and paramiko may offer the identities the user
    # already has -- ``~/.ssh/id_rsa``, ``~/.ssh/id_ed25519``, the running
    # ssh-agent. They are secrets that name no host, so the question is
    # rule 2 of the gate and is asked once, here, for both halves of this
    # function. Asking it twice is how the subprocess came to disagree with
    # the paramiko fallback three lines below it.
    local_identities = config is not None and (
        hostless_secret_refusal(
            CredentialTarget.for_config(config, hostname=hostname, username=username),
            config,
        )
        is None
    )

    # Trusting this host's key on first contact is the ``auto_add`` opt-out,
    # and it is persistent and global -- see ``add_host_key``. Under the
    # default ``reject`` policy the user is told the exact ``ssh-keyscan``
    # command to run deliberately (see ``RejectUnknownHostKeyPolicy``), and
    # clustrix does not run it for them.
    if host_key_policy_name(config) == "auto_add":
        add_host_key(hostname, port)

    # Try ssh-copy-id first (most reliable method)
    try:
        cmd = ssh_copy_id_command(
            public_key_path,
            username,
            hostname,
            port,
            local_identities=local_identities,
            config=config,
        )

        # No stdin and no controlling terminal. OpenSSH never reads a
        # password from stdin -- it opens /dev/tty -- so the password this
        # used to pipe in went nowhere, and from a terminal (``clustrix
        # ssh-setup``) the user who had just typed their password was shown
        # a second "user@host's password:" prompt whose answer clustrix
        # could not see, and which sat there until the timeout below. In a
        # session of its own ssh has nobody to ask: it succeeds with a key
        # that already works or fails at once, and the paramiko deployment
        # below is the one that uses the password.
        # bandit B603: argv list, no shell; one user@host destination (see ssh_copy_id_command).
        result = subprocess.run(  # nosec B603
            cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            timeout=30,
        )

        if result.returncode == 0:
            logger.info("Successfully deployed public key using ssh-copy-id")
            return True
        else:
            logger.debug(
                f"ssh-copy-id failed with return code {result.returncode}: {result.stderr}"
            )

    except (
        subprocess.CalledProcessError,
        FileNotFoundError,
        subprocess.TimeoutExpired,
    ) as e:
        logger.debug(f"ssh-copy-id failed: {e}, trying manual deployment")

    # Fallback: Manual deployment using paramiko
    try:
        client = paramiko.SSHClient()
        configure_host_key_policy(client, config)

        # Connect with password or existing key.
        #
        # Both branches used to leave ``look_for_keys`` and ``allow_agent``
        # at paramiko's defaults, and paramiko offers agent keys and
        # ``~/.ssh`` *before* it offers the password -- so even the branch
        # holding a credential presented the victim's whole key collection
        # first, to whatever host the caller named. Reached from
        # ``setup_ssh_keys`` the decision has already been taken above; this
        # function is public and ``deploy_ssh_key`` is another door into it,
        # so it is taken here as well rather than assumed.
        if password:
            # It has the credential it needs; the local identities add
            # nothing but the leak.
            client.connect(
                hostname=hostname,
                username=username,
                password=password,
                port=port,
                timeout=30,
                look_for_keys=False,
                allow_agent=False,
            )
        else:
            # "Try with existing keys" *is* paramiko's own search of
            # ``~/.ssh`` and the agent -- secrets that name no host, so the
            # same rule as everywhere else, and the same answer the
            # ssh-copy-id invocation above was built from.
            client.connect(
                hostname=hostname,
                username=username,
                port=port,
                timeout=30,
                look_for_keys=local_identities,
                allow_agent=local_identities,
            )

        # Create .ssh directory if it doesn't exist
        # bandit B601: a constant command.
        stdin, stdout, stderr = client.exec_command(  # nosec B601
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh"
        )
        stdout.channel.recv_exit_status()  # Wait for command to complete

        # Drop this key's own earlier line, so a redeploy replaces it rather
        # than stacking a second copy. Only that line: this used to be
        # ``grep -v 'Clustrix'``, and since every key clustrix generates says
        # "generated by Clustrix" in its comment, setting up a second
        # computer deleted the first computer's key from the cluster.
        cleanup_cmd = f"""
        if [ -f ~/.ssh/authorized_keys ]; then
            cp ~/.ssh/authorized_keys ~/.ssh/authorized_keys.backup
            grep -vF -- '{key_identity}' ~/.ssh/authorized_keys \\
                > ~/.ssh/authorized_keys.tmp || touch ~/.ssh/authorized_keys.tmp
            mv ~/.ssh/authorized_keys.tmp ~/.ssh/authorized_keys
            echo "Cleanup completed"
        else
            touch ~/.ssh/authorized_keys
            echo "Created new authorized_keys"
        fi
        """
        # bandit B601: key_identity matched _PUBLIC_KEY_LINE before it got here.
        stdin, stdout, stderr = client.exec_command(cleanup_cmd)  # nosec B601
        cleanup_status = stdout.channel.recv_exit_status()
        cleanup_output = stdout.read().decode().strip()

        if cleanup_status == 0:
            logger.info(f"Removed any earlier copy of this key: {cleanup_output}")
        else:
            logger.warning(
                "Failed to remove an earlier copy of this key, proceeding with append"
            )

        # Add new public key to authorized_keys
        escaped_key = public_key_content.replace("'", "'\"'\"'")
        cmd_str = f"echo '{escaped_key}' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
        # bandit B601: a validated public key, its single quotes escaped.
        stdin, stdout, stderr = client.exec_command(cmd_str)  # nosec B601
        exit_status = stdout.channel.recv_exit_status()

        client.close()

        if exit_status == 0:
            logger.info("Successfully deployed public key manually")
            return True
        else:
            error_msg = stderr.read().decode() if stderr else "Unknown error"
            raise SSHKeyDeploymentError(
                f"Failed to add key to authorized_keys: {error_msg}"
            )

    except Exception as e:
        raise SSHKeyDeploymentError(f"Failed to deploy public key: {e}")


#: The comment line that marks an ``ssh_config`` block as clustrix's own.
_SSH_CONFIG_MARKER = "# Clustrix auto-generated entry for "


def _ssh_config_host_line(lines: List[str], alias: str) -> Optional[int]:
    """Index of the ``Host`` line that names ``alias`` exactly, if any.

    ``Host`` takes a whitespace-separated list of patterns and the keyword is
    case-insensitive. Comparing whole patterns is the point: this used to be
    ``f"Host {alias}" in content``, so an entry for ``laptop`` meant an alias
    of ``lap`` was reported as already present and never written.
    """
    for index, line in enumerate(lines):
        fields = line.split("#", 1)[0].replace("=", " ", 1).split()
        if len(fields) > 1 and fields[0].lower() == "host" and alias in fields[1:]:
            return index
    return None


def update_ssh_config(
    hostname: str, username: str, key_file: str, alias: str, port: int = 22
) -> None:
    """
    Add clustrix's SSH config entry for a cluster, or bring it up to date.

    An entry clustrix wrote earlier for the same alias is replaced in place.
    An entry for that alias the user wrote themselves is left exactly as it
    is, with a warning: it is theirs, and ssh uses the first match anyway.

    Args:
        hostname: Target hostname
        username: SSH username
        key_file: Path to SSH private key
        alias: Alias name for the host
        port: SSH port (default 22)
    """
    ssh_config_path = Path.home() / ".ssh" / "config"

    # Create .ssh directory if it doesn't exist
    ssh_config_path.parent.mkdir(mode=0o700, exist_ok=True)

    entry_lines = [
        f"{_SSH_CONFIG_MARKER}{alias}",
        f"Host {alias}",
        f"    HostName {hostname}",
        f"    User {username}",
        f"    IdentityFile {key_file}",
        "    IdentitiesOnly yes",
    ]
    if port != 22:
        entry_lines.append(f"    Port {port}")

    if ssh_config_path.exists():
        lines = ssh_config_path.read_text(encoding="utf-8").splitlines()
        host_index = _ssh_config_host_line(lines, alias)
        if host_index is not None:
            marker_index = host_index - 1
            if marker_index < 0 or lines[marker_index] != entry_lines[0]:
                logger.warning(
                    f"{ssh_config_path} already has a 'Host {alias}' entry that "
                    "clustrix did not write; leaving it unchanged"
                )
                return
            # The block is the marker, the Host line and the indented
            # options under it -- the shape written below, and nothing past
            # it, so whatever the user put after the block stays theirs.
            end = host_index + 1
            while end < len(lines) and lines[end].strip() and lines[end][0].isspace():
                end += 1
            if lines[marker_index:end] == entry_lines:
                logger.info(f"SSH config entry for {alias} is already up to date")
                return
            lines[marker_index:end] = entry_lines
            # Replaced atomically, so an interrupted write cannot leave half
            # a config behind. The *resolved* path is what is replaced: a
            # ~/.ssh/config that is a symlink into a dotfiles repository
            # stays a symlink, and the file it points at is the one updated.
            write_text_securely(ssh_config_path.resolve(), "\n".join(lines) + "\n")
            logger.info(f"Updated SSH config entry for {alias}")
            return

    # Append new entry.
    #
    # This used to be open(..., "a") followed by os.chmod(..., 0o600): a
    # config this function *created* existed at the umask default (0644)
    # until the chmod landed, and the chmod itself silently rewrote the
    # mode of a file the user owns -- following a symlink into a dotfiles
    # repository and chmodding the target there. write_text_securely()
    # creates the file 0600 from the instant it exists and leaves an
    # existing one exactly as the user set it up. ~/.ssh/config holds no
    # secret; ssh only requires that it not be group- or world-writable.
    write_text_securely(
        ssh_config_path, "\n" + "\n".join(entry_lines) + "\n", append=True
    )
    logger.info(f"Added SSH config entry for {alias}")


def setup_ssh_keys(
    config: ClusterConfig,
    password: str,
    cluster_alias: Optional[str] = None,
    key_type: str = "ed25519",
    force_refresh: bool = False,
    auto_refresh_days: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Main entry point for SSH key automation.

    Args:
        config: ClusterConfig object for the target cluster
        password: Password for initial SSH connection
        cluster_alias: Optional alias for SSH config entry
        key_type: Type of key to generate ('ed25519', 'rsa')
        force_refresh: Force generation of new keys even if existing ones work
        auto_refresh_days: Auto-refresh keys older than this many days (not implemented yet)

    Returns:
        {
            "success": bool,
            "key_path": str,           # Path to private key
            "key_already_existed": bool,
            "key_deployed": bool,
            "connection_tested": bool,
            "error": Optional[str],
            "details": Dict[str, Any]
        }
    """
    # Initialize result dictionary with proper typing
    result: Dict[str, Any] = {
        "success": False,
        "key_path": "",
        "key_already_existed": False,
        "key_deployed": False,
        "connection_tested": False,
        "error": None,
        "details": {},
    }

    try:
        if not config.cluster_host:
            result["error"] = "cluster_host must be specified in config"
            return result

        if not config.username:
            result["error"] = "username must be specified in config"
            return result

        hostname = config.cluster_host
        username = config.username
        port = getattr(config, "cluster_port", 22)

        # Setting up key authentication *starts* by offering the host every
        # key already in ``~/.ssh`` (step 1, ``detect_existing_ssh_key``)
        # and then connecting with whatever else is lying around
        # (``deploy_public_key``'s manual path). Those are secrets that name
        # no host, so this is the same decision as route 13 and it is asked
        # in the same place. A ``./clustrix.yml`` naming ``cluster_host``
        # reaches here through ``clustrix ssh-setup``, the widget's "Set up
        # SSH key" button and ``setup_auth_with_fallback`` -- and offering
        # the victim's whole key collection to the host that file named is
        # the leak whether or not a password was released alongside it.
        try:
            target = CredentialTarget.for_config(config)
        except ValueError as exc:
            result["error"] = str(exc)
            return result
        refusal = hostless_secret_refusal(target, config)
        if refusal:
            result["error"] = f"not offering your SSH keys to {hostname!r}: {refusal}"
            return result

        # Step 1: Check if SSH keys already work (unless force_refresh)
        existing_key = None
        if not force_refresh:
            existing_key = detect_existing_ssh_key(
                hostname, username, port, config=config
            )
            if existing_key:
                logger.info(f"Found working SSH key for {hostname}: {existing_key}")
                result.update(
                    {
                        "success": True,
                        "key_path": existing_key,
                        "key_already_existed": True,
                        "key_deployed": False,
                        "connection_tested": True,
                        "details": {"message": "Using existing working SSH key"},
                    }
                )
                config.key_file = existing_key
                return result

        # Step 2: Generate new SSH key
        ssh_dir = Path.home() / ".ssh"

        # Use improved key naming convention from technical design
        if cluster_alias:
            key_name = f"id_{key_type}_clustrix_{username}_{cluster_alias}"
        else:
            clean_hostname = hostname.replace(".", "_").replace("-", "_")
            key_name = f"id_{key_type}_clustrix_{username}_{clean_hostname}"

        key_path = str(ssh_dir / key_name)
        result["key_path"] = key_path

        # Check if key already exists and handle force_refresh
        if Path(key_path).exists():
            if force_refresh:
                logger.info(f"Force refresh enabled, removing existing key: {key_path}")
                try:
                    Path(key_path).unlink()
                    Path(f"{key_path}.pub").unlink(missing_ok=True)
                except OSError as e:
                    result["error"] = f"Failed to remove existing key: {e}"
                    return result
            else:
                logger.info(f"SSH key already exists at {key_path}, using existing key")
                result["key_already_existed"] = True

        # Generate new key if it doesn't exist or was removed
        if not Path(key_path).exists():
            try:
                import time

                comment = f"{username}@{hostname} (generated by Clustrix on {time.strftime('%Y-%m-%d %H:%M:%S')})"
                private_key_path, public_key_path = generate_ssh_key(
                    key_path, key_type, comment
                )
                logger.info(f"Generated new SSH key: {private_key_path}")
                details = result.get("details", {})
                details["key_generated"] = True
                result["details"] = details
            except SSHKeyGenerationError as e:
                result["error"] = f"Failed to generate SSH key: {e}"
                return result

        # Step 3: Deploy public key
        try:
            public_key_path = f"{key_path}.pub"
            success = deploy_public_key(
                hostname, username, public_key_path, port, password, config=config
            )
            if success:
                result["key_deployed"] = True
                logger.info("Successfully deployed public key to remote host")
            else:
                result["error"] = "Failed to deploy public key to remote host"
                return result
        except SSHKeyDeploymentError as e:
            result["error"] = f"Failed to deploy public key: {e}"
            return result

        # Step 4: Update SSH config if alias provided
        if cluster_alias:
            try:
                update_ssh_config(hostname, username, key_path, cluster_alias, port)
                details = result.get("details", {})
                details["ssh_config_updated"] = True
                result["details"] = details
            except Exception as e:
                logger.warning(f"Failed to update SSH config: {e}")
                details = result.get("details", {})
                details["ssh_config_error"] = str(e)
                result["details"] = details

        # Step 5: Test the connection (with retry for key propagation)
        import time

        max_retries = 3
        retry_delay = 2

        for attempt in range(max_retries):
            test_key = detect_existing_ssh_key(hostname, username, port, config=config)
            if test_key == key_path:
                result["connection_tested"] = True
                logger.info("SSH key connection test successful")
                break
            elif attempt < max_retries - 1:
                logger.info(
                    f"Connection test attempt {attempt + 1} failed, retrying in {retry_delay}s..."
                )
                time.sleep(retry_delay)
            else:
                logger.warning(
                    "SSH key deployed successfully but connection test failed. "
                    "The key may need time to propagate or there may be server-side caching."
                )
                details = result.get("details", {})
                details["connection_test_warning"] = (
                    "Key deployed but connection test failed"
                )
                result["details"] = details

        # Update config and mark as successful
        config.key_file = key_path
        result["success"] = True
        details = result.get("details", {})
        details["message"] = "SSH key setup completed successfully"
        result["details"] = details

        logger.info(f"SSH key setup completed successfully for {hostname}")
        return result

    except Exception as e:
        result["error"] = f"Unexpected error during SSH key setup: {e}"
        logger.error(f"SSH key setup failed: {e}")
        return result


def get_ssh_key_info(key_path: str) -> Dict[str, Any]:
    """
    Get information about an SSH key.

    Args:
        key_path: Path to SSH private key

    Returns:
        Dictionary with key information (type, fingerprint, comment, etc.)
    """
    try:
        # Get key type and fingerprint
        # bandit B603 B607: argv list, no shell; ssh-keygen -l on a key path.
        result = subprocess.run(  # nosec B603 B607
            ["ssh-keygen", "-l", "-f", key_path],
            capture_output=True,
            text=True,
            check=True,
        )

        # Parse output: "2048 SHA256:... comment (RSA)"
        parts = result.stdout.strip().split()
        if len(parts) >= 3:
            bit_size = parts[0]
            fingerprint = parts[1]
            key_type = parts[-1].strip("()")
            comment = " ".join(parts[2:-1]) if len(parts) > 3 else ""

            return {
                "path": key_path,
                "type": key_type,
                "bit_size": bit_size,
                "fingerprint": fingerprint,
                "comment": comment,
                "exists": True,
            }

    except (subprocess.CalledProcessError, FileNotFoundError, IndexError):
        pass

    return {"path": key_path, "exists": False}


def list_ssh_keys() -> List[Dict[str, Any]]:
    """
    List all SSH keys with their information.

    Returns:
        List of dictionaries with SSH key information
    """
    ssh_keys = find_ssh_keys()
    return [get_ssh_key_info(key_path) for key_path in ssh_keys]


def setup_ssh_keys_with_fallback(
    config: ClusterConfig,
    password: Optional[str] = None,
    cluster_alias: Optional[str] = None,
    key_type: str = "ed25519",
    force_refresh: bool = False,
    auto_refresh_days: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Set up SSH keys with automatic password fallback for enhanced compatibility.

    This function attempts SSH key setup and automatically falls back to password
    authentication if needed, with environment-specific password retrieval.

    Args:
        config: ClusterConfig object for the target cluster
        password: Optional password for initial SSH connection
        cluster_alias: Optional alias for SSH config entry
        key_type: Type of key to generate ('ed25519', 'rsa')
        force_refresh: Force generation of new keys even if existing ones work
        auto_refresh_days: Auto-refresh keys older than this many days (not implemented yet)

    Returns:
        Same format as setup_ssh_keys() with additional fallback information
    """
    return setup_auth_with_fallback(
        config=config,
        setup_ssh_keys_func=setup_ssh_keys,
        password=password,
        cluster_alias=cluster_alias,
        key_type=key_type,
        force_refresh=force_refresh,
        auto_refresh_days=auto_refresh_days,
    )
