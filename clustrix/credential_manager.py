"""Flexible credential management with automatic .env file creation.

This module implements simplified credential management following the orchestrator pattern,
automatically creating and managing ~/.clustrix/.env with secure permissions and
multiple fallback sources.
"""

import os
import logging
from pathlib import Path
from typing import Dict, Mapping, Optional, List, Any
from abc import ABC, abstractmethod
from .config import (  # noqa: F401
    CONFIG_SOURCE_USER_CONFIG_DIR,
    config_dir_is_default,
    config_source_for_discovered_path,
    default_config_dir,
    get_config_dir,
    write_text_securely,
)

# ``dotenv_values`` rather than ``load_dotenv``: the latter copies the whole
# file into ``os.environ``, which is the process-wide export this module
# deliberately does not do. python-dotenv is a hard dependency, so there is
# one parser for the credential file and :func:`format_env_assignment` is
# written against it.
from dotenv import dotenv_values

logger = logging.getLogger(__name__)

#: The port assumed when a credential set names a host but no port. Applied
#: only to a set that already holds something real: it used to be the
#: default of the ``SSH_PORT`` lookup itself, so an unconfigured machine
#: produced ``{"port": "22"}`` and ``ensure_credential("ssh")`` could never
#: be ``None``. Every caller testing for "not configured" therefore never
#: saw it.
DEFAULT_SSH_PORT = "22"

#: Which environment variable names carry which credential field, per
#: provider. One table rather than one per source, because the two used to
#: disagree -- only the environment source honoured the ``HUGGINGFACE_*``
#: aliases -- and a credential that resolves from the shell but not from
#: ~/.clustrix/.env is indistinguishable from a missing credential.
PROVIDER_ENV_NAMES: Dict[str, Dict[str, tuple]] = {
    "ssh": {
        "host": ("SSH_HOST",),
        "username": ("SSH_USERNAME",),
        "password": ("SSH_PASSWORD",),
        "private_key_path": ("SSH_PRIVATE_KEY_PATH",),
        "port": ("SSH_PORT",),
    },
    "huggingface": {
        "token": ("HF_TOKEN", "HUGGINGFACE_TOKEN"),
        "username": ("HF_USERNAME", "HUGGINGFACE_USERNAME"),
    },
}

#: The field holding a host a credential file named without authority to
#: vouch for it (a ``.env`` outside ``~/.clustrix``): the secret may go to
#: no other host, and to this one only if rule 2 of
#: ``credential_release.stored_credential_is_for_config`` allows it.
ONLY_HOST = "only_host"

#: The fields of a credential set that a host it names authorises.
_SECRET_CREDENTIAL_FIELDS = ("password", "private_key_path", "token")


def resolve_provider_credentials(
    values: Mapping[str, Optional[str]], provider: str
) -> Optional[Dict[str, str]]:
    """Credentials for ``provider`` read out of the mapping ``values``.

    ``values`` is any name-to-value mapping -- ``os.environ``, or the parsed
    contents of a ``.env`` file. Nothing is written back to it: reading a
    credential is a read, and a lookup that also exports the file into
    ``os.environ`` changes what every later import in the process sees.

    Returns ``None`` when nothing for the provider is configured, so that
    "not configured" is distinguishable from "configured with defaults".
    """
    names = PROVIDER_ENV_NAMES.get(provider)
    if names is None:
        return None

    credentials = {}
    for field, candidates in names.items():
        for candidate in candidates:
            value = values.get(candidate)
            if value:
                credentials[field] = value
                break

    if not credentials:
        return None
    if provider == "ssh":
        credentials.setdefault("port", DEFAULT_SSH_PORT)
    return credentials


def parse_env_file(path: Path) -> Dict[str, str]:
    """Parse a ``.env`` file into a dictionary, touching nothing else.

    ``load_dotenv`` was used here, and it copies every key in the file into
    ``os.environ`` for the remaining life of the process. That leaked real
    AWS and HuggingFace credentials into the environment of every test that
    happened to run afterwards, and made one test pass in CI (no ``.env``
    present) while failing on any developer machine that had one -- an
    asymmetry CI cannot see.

    **Values are literal.** ``interpolate=False``: with interpolation on, a
    password containing ``${HOME}`` came back as the home directory, and a
    credential file is a list of secrets, not a shell script.
    """
    return {
        k: v for k, v in dotenv_values(path, interpolate=False).items() if v is not None
    }


def format_env_assignment(key: str, value: str) -> str:
    """One ``KEY='value'`` line that :func:`parse_env_file` reads back exactly.

    An unquoted ``KEY=value`` is not a faithful way to write a secret: the
    parser stops at `` #``, strips surrounding whitespace and removes a
    matching pair of quotes, so ``pa ss #word`` was stored as ``pa ss``.
    Single quotes keep everything literal; inside them the parser undoes
    exactly two escapes, ``\\\\`` and ``\\'``, so those are the two applied.

    A line break cannot be represented on one line and is refused rather
    than written as something else.
    """
    if any(character in value for character in "\n\r\x00"):
        raise ValueError(
            f"{key} contains a line break or NUL, which a .env file cannot hold"
        )
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"{key}='{escaped}'"


class CredentialSource(ABC):
    """Abstract base class for credential sources."""

    @abstractmethod
    def is_available(self) -> bool:
        """Check if this credential source is available."""
        pass

    @abstractmethod
    def get_credentials(self, provider: str) -> Optional[Dict[str, str]]:
        """Get credentials for a specific provider."""
        pass

    @abstractmethod
    def list_available_providers(self) -> List[str]:
        """List all providers available from this source."""
        pass


class DotEnvCredentialSource(CredentialSource):
    """Credential source that reads from .env files."""

    def __init__(self, env_file_path: Path):
        self.env_file_path = env_file_path

    def is_available(self) -> bool:
        """Check if .env file exists and is readable."""
        return self.env_file_path.exists() and self.env_file_path.is_file()

    def get_credentials(self, provider: str) -> Optional[Dict[str, str]]:
        """Get credentials for a provider from .env file.

        The file is layered *under* the ambient environment, matching what
        ``load_dotenv`` did (it does not override an already-set variable),
        but resolved in a local dictionary so that nothing in the file
        becomes visible to the rest of the process.
        """
        if not self.is_available():
            return None

        in_file = parse_env_file(self.env_file_path)
        credentials = resolve_provider_credentials({**in_file, **os.environ}, provider)
        if credentials is None:
            return None
        # The host a credential names is the user authorising that host to
        # receive the secret (rule 1 of ``stored_credential_is_for_config``),
        # so it may come only from the file the secret came from. An
        # inherited ``SSH_HOST`` -- a repository's ``.envrc`` or ``Makefile``
        # -- used to override the file's and so pointed the file's password
        # at a host nobody wrote down; and a file's ``SSH_HOST`` does not
        # vouch for a secret an export overrode. The file's own values decide,
        # never the merged mapping: an exported ``SSH_HOST=''`` removed the
        # host from it and so skipped the restriction below.
        from_file = resolve_provider_credentials(in_file, provider) or {}
        credentials.pop("host", None)
        # Only a ``.env`` *file* in a trusted directory (``~/.clustrix``, a
        # listed one, never one below them) may name a host. A ``.env`` in an
        # unlisted directory ``$CLUSTRIX_CONFIG_DIR`` names sits where an
        # inherited variable --
        # a repository's ``.envrc`` -- chose, beside the config.yml that names
        # the host, so its ``SSH_HOST`` would be the file vouching for itself.
        # Its secrets still count, as secrets that name no host -- but the
        # host it names still *restricts* them (``ONLY_HOST``): dropping it
        # outright let them go to any host chosen in Python, including one
        # the file did not name. It may never vouch, only restrict.
        if (
            config_source_for_discovered_path(self.env_file_path)
            != CONFIG_SOURCE_USER_CONFIG_DIR
        ):
            if not set(credentials) - {"port"}:
                return None
            if from_file.get("host"):
                credentials[ONLY_HOST] = from_file["host"]
            return credentials
        secrets_from_file = all(
            credentials.get(name) == from_file.get(name)
            for name in _SECRET_CREDENTIAL_FIELDS
        )
        if from_file.get("host") and secrets_from_file:
            credentials["host"] = from_file["host"]
        return credentials if set(credentials) - {"port"} else None

    def list_available_providers(self) -> List[str]:
        """List providers that have credentials available in .env file."""
        available = []
        providers = [
            "ssh",
            "huggingface",
        ]

        for provider in providers:
            if self.get_credentials(provider):
                available.append(provider)

        return available


class EnvironmentCredentialSource(CredentialSource):
    """Credential source that reads from environment variables."""

    def is_available(self) -> bool:
        """Environment variables are always available."""
        return True

    def get_credentials(self, provider: str) -> Optional[Dict[str, str]]:
        """Get credentials from environment variables.

        Never a host: an inherited ``SSH_HOST`` is not the user naming who
        may receive the secret, so a credential from here names no host and
        is released only to a ``cluster_host`` the user chose. See
        :meth:`DotEnvCredentialSource.get_credentials`.
        """
        credentials = resolve_provider_credentials(os.environ, provider)
        if credentials is None:
            return None
        credentials.pop("host", None)
        return credentials if set(credentials) - {"port"} else None

    def list_available_providers(self) -> List[str]:
        """List providers that have credentials available in environment."""
        available = []
        providers = [
            "ssh",
            "huggingface",
        ]

        for provider in providers:
            if self.get_credentials(provider):
                available.append(provider)

        return available


class GitHubActionsCredentialSource(CredentialSource):
    """Credential source for GitHub Actions environment."""

    def is_available(self) -> bool:
        """Check if running in GitHub Actions."""
        return os.getenv("GITHUB_ACTIONS") == "true"

    def get_credentials(self, provider: str) -> Optional[Dict[str, str]]:
        """Get credentials from GitHub Actions secrets."""
        if not self.is_available():
            return None

        # GitHub Actions specific environment variable patterns
        if provider == "huggingface":
            token = os.getenv("HF_TOKEN")
            if token:
                username = os.getenv("HF_USERNAME")
                result = {"token": token}
                if username:
                    result["username"] = username
                return result

        return None

    def list_available_providers(self) -> List[str]:
        """List providers available in GitHub Actions."""
        if not self.is_available():
            return []

        available = []
        providers = ["huggingface"]

        for provider in providers:
            if self.get_credentials(provider):
                available.append(provider)

        return available


class FlexibleCredentialManager:
    """Main credential manager with automatic .env file creation and multiple sources."""

    #: Where the sources actually live. Name-mangled rather than merely
    #: underscored because the readable name is a *property* with a frame
    #: check on it, and a check whose storage sits beside it under an
    #: equally guessable name is decoration.
    __sources: List[CredentialSource]

    @property
    def _sources(self) -> List[CredentialSource]:
        """The configured credential sources. Store-internal.

        A secret-bearing surface in its own right: every element answers
        ``get_credentials(provider)`` with the password in it, and these
        particular elements are the ones pointing at ``~/.clustrix/.env``,
        so reaching them is reaching the file without having to know where
        it is. ``get_credential_manager()._sources[0].get_credentials("ssh")``
        returned the password with no recipient named and no frame judged --
        which is the same door ``_stored_credential`` was, and an underscore
        was already found to be an insufficient lock for that one.

        So the same lock: :func:`clustrix.credential_release.assert_called_from`,
        which admits only :data:`~clustrix.credential_release.SOURCE_READERS`
        of this module. It is always on and makes no reference to tests.
        Constructing a :class:`DotEnvCredentialSource` over a path of your
        own is untouched and is not a bypass -- a caller that already holds
        the path can read the file with ``open``. What this guards is the
        *manager's* list.
        """
        from .credential_release import SOURCE_READERS, STORE_MODULE, assert_called_from

        assert_called_from(STORE_MODULE, SOURCE_READERS)
        return self.__sources

    def __init__(self, config_dir: Optional[Path] = None):
        """Initialize credential manager with automatic setup."""
        self.config_dir = config_dir or get_config_dir()
        self.env_file = self.config_dir / ".env"

        # The credential sources, in priority order. **Private**, because a
        # source is a store: ``mgr.sources[0].get_credentials("ssh")``
        # returned the password with no recipient named and no gate
        # consulted, which is the whole defect
        # ``_ensure_credential_unchecked`` was privatised to close. Making
        # the *method* private while leaving the objects it reads reachable
        # through a public attribute closed the door and left the window
        # open.
        self.__sources = [
            DotEnvCredentialSource(self.env_file),
            EnvironmentCredentialSource(),
            GitHubActionsCredentialSource(),
        ]
        # Under a redirect, ``~/.clustrix/.env`` is still the user's own and
        # the only file whose ``SSH_HOST`` vouches for a host, so it is read
        # first: that is where a refusal sends the user.
        if config_dir is None and not config_dir_is_default():
            self.__sources.insert(
                0, DotEnvCredentialSource(default_config_dir() / ".env")
            )

        # Ensure setup is complete
        self._ensure_setup()

    def _ensure_setup(self):
        """Ensure .clustrix directory and .env file exist with proper setup."""
        try:
            # Create directory with secure permissions (owner only)
            self.config_dir.mkdir(mode=0o700, exist_ok=True)

            # Create .env template if missing
            if not self.env_file.exists():
                self._create_env_template()
                logger.info(f"Created credential template: {self.env_file}")
                logger.info("Edit this file to add your credentials")

        except Exception as e:
            logger.warning(f"Failed to set up credential files: {e}")

    def _create_env_template(self):
        """Create .env file with comprehensive template."""
        template = self._generate_env_template()

        try:
            # Write template with secure permissions
            # Explicit UTF-8: the template contains non-ASCII characters,
            # and the default locale encoding on Windows (cp1252) cannot
            # encode them -- which left a zero-byte .env behind.
            write_text_securely(self.env_file, template)

        except Exception as e:
            logger.warning(f"Failed to create .env template: {e}")

    def _generate_env_template(self) -> str:
        """Generate comprehensive .env template with all supported providers."""
        return """# Clustrix Credential Configuration
# Created automatically - uncomment and add your credentials below
# File permissions: 600 (owner read/write only)
#
# Precedence: a variable set in your environment overrides the same name in
# this file; this file supplies everything the environment does not set;
# GitHub Actions secrets are consulted last.
#
# Values are read literally -- nothing is expanded, so ${HOME} stays ${HOME}.
# Put a value in single quotes if it contains spaces, '#' or quotes, writing
# \\' for a single quote and \\\\ for a backslash inside it.

# ============================================================================
# SSH Cluster Credentials (for ssh and slurm clusters)
# ============================================================================
# SSH_HOST=your-cluster.university.edu
# SSH_USERNAME=your_username
# SSH_PASSWORD=your_password
# SSH_PRIVATE_KEY_PATH=/path/to/your/private/key
# SSH_PORT=22

# ============================================================================
# HuggingFace Credentials (for HuggingFace Jobs execution)
# ============================================================================
# HF_TOKEN=hf_your_token_here
# HF_USERNAME=your-huggingface-username

# ============================================================================
# Additional Notes
# ============================================================================
# 1. Uncomment (remove #) and fill in the credentials you need
# 2. Keep unused credentials commented out for security
# 3. Never commit this file to version control
# 4. Use 'clustrix credentials test' to validate your setup
# 5. Use 'clustrix credentials edit' to safely edit this file
"""

    def _ensure_credential_unchecked(self, provider: str) -> Optional[Dict[str, str]]:
        """The stored credential for ``provider``, secrets and all.

        **Unchecked** is the whole name: this returns the bytes with no idea
        who is about to receive them. Deciding that is
        :func:`clustrix.credential_release.release_credential`, whose first
        positional parameter is the recipient, and this raises for anybody
        else -- see :func:`clustrix.credential_release.assert_called_from`.

        The guard is always on. It makes no reference to tests and behaves
        identically whether or not pytest is running, so it is a fact about
        which module may obtain a secret rather than production code knowing
        it is under test. It costs one frame lookup on a path that already
        reads a file off disk, and it means an eighth route written the old
        way raises on its first run rather than at review.

        This used to be ``ensure_credential``, public, with a module-level
        convenience function beside it. Both were how a caller obtained the
        cluster password without saying who for.
        """
        from .credential_release import (
            GATE_MODULE,
            STORE_CALLERS,
            assert_called_from,
        )

        assert_called_from(GATE_MODULE, STORE_CALLERS)

        logger.debug(f"Looking up {provider} credentials...")

        for source in self._sources:
            source_name = source.__class__.__name__

            try:
                if not source.is_available():
                    logger.debug(f"  • {source_name}: Not available")
                    continue

                logger.debug(f"  • {source_name}: Checking...")
                credentials = source.get_credentials(provider)

                if credentials:
                    logger.info(
                        f"  ✅ {provider} credentials loaded from {source_name}"
                    )
                    return credentials
                else:
                    logger.debug(f"  • {source_name}: No {provider} credentials found")

            except Exception as e:
                logger.debug(f"  • {source_name}: Error - {e}")

        logger.warning(f"  ❌ No {provider} credentials found in any source")

        # Provide helpful guidance
        if provider in ["ssh", "huggingface"]:
            logger.info(f"  💡 Add {provider} credentials to: {self.env_file}")
            logger.info("  💡 Or use: clustrix credentials setup")

        return None

    def get_missing_providers(self, required: List[str]) -> List[str]:
        """Identify which required providers are missing credentials.

        Args:
            required: List of required provider names

        Returns:
            List of missing provider names
        """
        missing = []

        for provider in required:
            if not self._configured_fields(provider)[1]:
                missing.append(provider)

        return missing

    def _configured_fields(self, provider: str) -> tuple:
        """``(source name, field names)`` for ``provider``; no values.

        "Is something configured, and where did it come from" never needed
        the secret, so the status paths ask this instead of the gate. Field
        *names* only -- ``["host", "username", "password"]`` says a password
        is configured without being one.
        """
        for source in self._sources:
            try:
                if not source.is_available():
                    continue
                credentials = source.get_credentials(provider)
                if credentials:
                    return source.__class__.__name__, sorted(credentials)
            except Exception as e:
                # Log and continue: this loop only attributes credentials to
                # a source, so a source that blows up mid-attribution leaves
                # "no credentials" -- which later checks report properly.
                # Saying which source blew up is the difference between a
                # diagnosable status report and a shrug.
                logger.warning(
                    "Credential source %s failed while attributing %s "
                    "credentials (%s).",
                    source.__class__.__name__,
                    provider,
                    e,
                )
                continue
        return None, []

    def list_available_providers(self) -> Dict[str, str]:
        """List all providers with available credentials and their sources.

        Returns:
            Dictionary mapping provider names to their credential source
        """
        available = {}

        for provider in ["ssh", "huggingface"]:
            for source in self._sources:
                try:
                    if source.is_available() and source.get_credentials(provider):
                        available[provider] = source.__class__.__name__
                        break
                except Exception as e:
                    # Log and continue: the remaining sources can still supply
                    # a correct listing, and one broken source is not a reason
                    # to refuse the whole report. But a source that *raised*
                    # was reported identically to one that simply had no
                    # credentials, so a broken keychain looked like an empty
                    # one -- which is the wrong thing to go and fix.
                    logger.warning(
                        "Credential source %s failed while listing %s "
                        "credentials (%s); it is not represented in this "
                        "listing.",
                        source.__class__.__name__,
                        provider,
                        e,
                    )
                    continue

        return available

    def get_credential_status(self) -> Dict[str, Any]:
        """Get comprehensive status of all credential sources and providers.

        Returns:
            Status dictionary with source availability and provider credentials
        """
        status: Dict[str, Any] = {
            "config_directory": str(self.config_dir),
            "env_file": str(self.env_file),
            "env_file_exists": self.env_file.exists(),
            "sources": {},
            "providers": {},
        }

        # Check each source
        for source in self._sources:
            source_name = source.__class__.__name__
            try:
                source_status: Dict[str, Any] = {
                    "available": source.is_available(),
                    "providers": source.list_available_providers(),
                }
                status["sources"][source_name] = source_status
            except Exception as e:
                error_status: Dict[str, Any] = {
                    "available": False,
                    "error": str(e),
                    "providers": [],
                }
                status["sources"][source_name] = error_status

        # Check each provider. Field *names* and the source that answered --
        # never a value, because this is printed by a status command.
        providers = [
            "ssh",
            "huggingface",
        ]
        for provider in providers:
            source_name, field_names = self._configured_fields(provider)
            provider_status: Dict[str, Any] = {
                "available": bool(field_names),
                "source": source_name if field_names else None,
                "fields": field_names,
            }
            status["providers"][provider] = provider_status

        return status


# Global credential manager instance
_credential_manager: Optional[FlexibleCredentialManager] = None


def get_credential_manager() -> FlexibleCredentialManager:
    """Get the global flexible credential manager instance."""
    global _credential_manager
    if _credential_manager is None:
        _credential_manager = FlexibleCredentialManager()
    return _credential_manager


# Convenience functions for common credential operations
def get_missing_providers(required: List[str]) -> List[str]:
    """Identify which required providers are missing credentials."""
    manager = get_credential_manager()
    return manager.get_missing_providers(required)


def list_available_providers() -> Dict[str, str]:
    """List all providers with available credentials."""
    manager = get_credential_manager()
    return manager.list_available_providers()


def get_credential_status() -> Dict[str, Any]:
    """Get comprehensive credential system status."""
    manager = get_credential_manager()
    return manager.get_credential_status()
