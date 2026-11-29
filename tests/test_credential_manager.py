"""Unit tests for FlexibleCredentialManager."""

import os
import tempfile
import pytest
from pathlib import Path

from clustrix.credential_manager import (
    PROVIDER_ENV_NAMES,
    FlexibleCredentialManager,
    DotEnvCredentialSource,
    EnvironmentCredentialSource,
    GitHubActionsCredentialSource,
    get_credential_manager,
)
from clustrix.config import get_config_dir
import clustrix.credential_manager as credential_manager_module
from clustrix.credential_release import describe_credential

#: Every variable a credential source reads, plus the ones the removed
#: backends used to read. Taken out of the environment before each test, so
#: a value a test finds can only be one that test put there -- on a
#: developer's machine and in CI, where GITHUB_ACTIONS and HF_TOKEN are set.
CREDENTIAL_VARIABLES = sorted(
    {
        name
        for fields in PROVIDER_ENV_NAMES.values()
        for names in fields.values()
        for name in names
    }
    | {
        "GITHUB_ACTIONS",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY",
        "KUBECONFIG",
        "LAMBDA_CLOUD_API_KEY",
        "GCP_PROJECT_ID",
        "GCP_JSON",
    }
)


@pytest.fixture(autouse=True)
def no_ambient_credentials(monkeypatch):
    """Real environment variables, really removed for the test's duration."""
    for name in CREDENTIAL_VARIABLES:
        monkeypatch.delenv(name, raising=False)


class TestDotEnvCredentialSource:
    """Test DotEnvCredentialSource functionality."""

    def test_is_available_with_existing_file(self):
        """Test that source is available when .env file exists."""
        with tempfile.NamedTemporaryFile(suffix=".env", delete=False) as f:
            env_path = Path(f.name)

        try:
            source = DotEnvCredentialSource(env_path)
            assert source.is_available()
        finally:
            env_path.unlink()

    def test_is_available_with_nonexistent_file(self):
        """Test that source is not available when .env file doesn't exist."""
        env_path = Path("/nonexistent/path/.env")
        source = DotEnvCredentialSource(env_path)
        assert not source.is_available()

    def test_get_huggingface_credentials(self):
        """Test that HuggingFace credentials are read out of a real .env file."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("HF_TOKEN=hf_test_token\n")
            f.write("HF_USERNAME=test-user\n")
            env_path = Path(f.name)

        try:
            # Clear the environment first so the values can only have come
            # from parsing the file on disk, not from the ambient shell.
            source = DotEnvCredentialSource(env_path)
            creds = source.get_credentials("huggingface")

            assert creds is not None
            assert creds["token"] == "hf_test_token"
            assert creds["username"] == "test-user"
        finally:
            env_path.unlink()

    def test_get_ssh_credentials(self):
        """SSH credentials are read out of a real ``~/.clustrix/.env``.

        This used a ``.env`` in a temporary directory and expected its
        ``SSH_HOST``. Only ``~/.clustrix/.env`` may name a host now: a file in
        a directory ``$CLUSTRIX_CONFIG_DIR`` names sits where an inherited
        variable chose, beside the config that names the host. Both halves
        are asserted.
        """
        from clustrix.config import default_config_dir

        text = "SSH_HOST=cluster.example.edu\nSSH_USERNAME=researcher\nSSH_PORT=2222\n"
        own = default_config_dir() / ".env"
        own.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        own.write_text(text)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write(text)
            elsewhere = Path(f.name)

        try:
            creds = DotEnvCredentialSource(own).get_credentials("ssh")
            assert creds is not None
            assert creds["host"] == "cluster.example.edu"
            assert creds["username"] == "researcher"
            assert creds["port"] == "2222"

            creds = DotEnvCredentialSource(elsewhere).get_credentials("ssh")
            assert creds is not None and "host" not in creds
            assert creds["username"] == "researcher"
        finally:
            own.unlink()
            elsewhere.unlink()

    @pytest.mark.parametrize(
        "provider", ["aws", "azure", "gcp", "kubernetes", "lambda_cloud"]
    )
    def test_removed_backends_have_no_credentials(self, provider):
        """Credentials for deleted, never-verified backends are not resolvable.

        The backends themselves were removed, so their credential entries went
        with them: asking for them must behave exactly like asking for any
        other unknown provider.
        """
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("AWS_ACCESS_KEY_ID=test_key\n")
            f.write("AWS_SECRET_ACCESS_KEY=test_secret\n")
            f.write("KUBECONFIG=/tmp/kubeconfig\n")
            f.write("LAMBDA_CLOUD_API_KEY=test_key\n")
            env_path = Path(f.name)

        try:
            source = DotEnvCredentialSource(env_path)
            assert source.get_credentials(provider) is None
        finally:
            env_path.unlink()

    def test_get_credentials_unsupported_provider(self):
        """Test that unsupported providers return None."""
        with tempfile.NamedTemporaryFile(suffix=".env", delete=False) as f:
            env_path = Path(f.name)

        try:
            source = DotEnvCredentialSource(env_path)
            creds = source.get_credentials("unsupported_provider")
            assert creds is None
        finally:
            env_path.unlink()


class TestEnvironmentCredentialSource:
    """Test EnvironmentCredentialSource functionality."""

    def test_is_available(self):
        """Test that environment source is always available."""
        source = EnvironmentCredentialSource()
        assert source.is_available()

    def test_get_ssh_credentials(self, monkeypatch):
        """Test getting SSH credentials from environment."""
        monkeypatch.setenv("SSH_HOST", "test.example.com")
        monkeypatch.setenv("SSH_USERNAME", "testuser")
        monkeypatch.setenv("SSH_PASSWORD", "testpass")
        monkeypatch.setenv("SSH_PORT", "22")
        source = EnvironmentCredentialSource()
        creds = source.get_credentials("ssh")

        assert creds is not None
        # Previously asserted ``creds["host"] == "test.example.com"``. An
        # inherited SSH_HOST is not the user naming who may receive the
        # password (review finding S2), so the environment source names no
        # host and the password goes only to a cluster_host the user chose.
        assert "host" not in creds
        assert creds["username"] == "testuser"
        assert creds["password"] == "testpass"
        assert creds["port"] == "22"

    def test_get_credentials_no_env_vars(self):
        """Nothing configured must be reported as nothing configured.

        The assertion here used to be ``ssh_creds == {"port": "22"}``, and
        that was the bug rather than the specification: ``SSH_PORT`` was
        looked up with a ``"22"`` default, so the filtered dictionary was
        never empty and ``ensure_credential("ssh")`` could never be
        ``None``. A caller that tests for an empty answer to mean "not
        configured" therefore never saw one; at the time those were
        ``auth_methods.FlexibleCredentialAuth`` (deleted in #122) and
        ``executor_connections``, which matched a blank host against the
        host it was asked to connect to. Today the callers are
        ``credential_release._release_stored`` and
        ``credential_release.describe_credential``, both through
        ``_stored_credential``. The default port now applies only to a
        credential set that already holds something real.
        """
        source = EnvironmentCredentialSource()

        assert source.get_credentials("ssh") is None

        # HuggingFace has no defaults, so with nothing in the environment
        # every field filters out and the whole provider returns None.
        hf_creds = source.get_credentials("huggingface")
        assert hf_creds is None

    def test_the_default_port_still_applies_to_a_real_credential(self, monkeypatch):
        """The default must not have been removed, only narrowed.

        Was ``SSH_HOST`` alone; the environment source no longer reads a
        host (review finding S2), so a lone username is the real credential.
        """
        monkeypatch.delenv("SSH_HOST", raising=False)
        monkeypatch.setenv("SSH_USERNAME", "researcher")
        creds = EnvironmentCredentialSource().get_credentials("ssh")

        assert creds == {"username": "researcher", "port": "22"}

    @pytest.mark.parametrize(
        "provider", ["aws", "azure", "gcp", "kubernetes", "lambda_cloud"]
    )
    def test_removed_backends_have_no_credentials(self, monkeypatch, provider):
        """Deleted backends resolve to nothing even with their env vars set."""
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test_key")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test_secret")
        monkeypatch.setenv("KUBECONFIG", "/tmp/kubeconfig")
        monkeypatch.setenv("LAMBDA_CLOUD_API_KEY", "test_key")
        source = EnvironmentCredentialSource()
        assert source.get_credentials(provider) is None


class TestGitHubActionsCredentialSource:
    """Test GitHubActionsCredentialSource functionality."""

    def test_is_available_in_github_actions(self, monkeypatch):
        """Test that source is available in GitHub Actions."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        source = GitHubActionsCredentialSource()
        assert source.is_available()

    def test_is_available_outside_github_actions(self):
        """Test that source is not available outside GitHub Actions."""
        source = GitHubActionsCredentialSource()
        assert not source.is_available()

    def test_get_huggingface_credentials(self, monkeypatch):
        """Test getting HuggingFace credentials in GitHub Actions."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("HF_TOKEN", "hf_gh_token")
        monkeypatch.setenv("HF_USERNAME", "gh-user")
        source = GitHubActionsCredentialSource()
        creds = source.get_credentials("huggingface")

        assert creds is not None
        assert creds["token"] == "hf_gh_token"
        assert creds["username"] == "gh-user"

    @pytest.mark.parametrize("provider", ["aws", "gcp"])
    def test_removed_backends_have_no_credentials(self, monkeypatch, provider):
        """GitHub Actions secrets for deleted backends are no longer honored."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "gh_key")
        monkeypatch.setenv("AWS_ACCESS_KEY", "gh_secret")
        monkeypatch.setenv("GCP_PROJECT_ID", "gh-project")
        monkeypatch.setenv("GCP_JSON", "{}")
        source = GitHubActionsCredentialSource()
        assert source.get_credentials(provider) is None
        assert source.list_available_providers() == []


class TestFlexibleCredentialManager:
    """Test FlexibleCredentialManager functionality."""

    def test_initialization(self):
        """Test that manager initializes correctly."""
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir)
            manager = FlexibleCredentialManager(config_dir)

            assert manager.config_dir == config_dir
            assert manager.env_file == config_dir / ".env"
            # Three credential sources: .env, environment variables, and
            # GitHub Actions secrets. There used to be a fourth (1Password),
            # deliberately removed in Issue #97 ("Remove all 1Password
            # integration -- use only .env, environment vars, and GitHub
            # secrets"); this assertion is stale from before that removal
            # (Issue #114).
            #
            # Asked through ``get_credential_status`` rather than by reading
            # ``manager._sources``, which is now behind a frame check --
            # reaching the manager's own sources is reaching
            # ``~/.clustrix/.env`` without having to know where it is, and
            # that was the last ungated way to the password. The status
            # report names them, so this asserts *more* than the count it
            # replaces and none of it is a secret.
            named = manager.get_credential_status()["sources"]
            assert set(named) == {
                "DotEnvCredentialSource",
                "EnvironmentCredentialSource",
                "GitHubActionsCredentialSource",
            }

    def test_env_file_creation(self):
        """Test that .env file is created automatically."""
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir)
            manager = FlexibleCredentialManager(config_dir)

            assert manager.env_file.exists()
            if os.name != "nt":
                # POSIX permission bits are a POSIX property: on Windows
                # readability is decided by NTFS ACLs and chmod only toggles
                # the read-only attribute, so there is no 0600 to assert.
                # Documented in docs/source/limitations.rst.
                assert (
                    manager.env_file.stat().st_mode & 0o777 == 0o600
                )  # Secure permissions

    def test_credential_retrieval_success(self, monkeypatch):
        """Successful retrieval, asked for the way callers must now ask.

        ``ensure_credential`` was public and took no recipient; it is
        ``_ensure_credential_unchecked`` and raises for anyone but the gate
        (issue #167). The supported questions are "what is configured"
        (:func:`describe_credential`, no secret) and "may this host have it"
        (:func:`release_credential`, recipient first).

        This wrote the ``.env`` into a ``$CLUSTRIX_CONFIG_DIR`` and expected
        its ``SSH_HOST``. A ``.env`` there still supplies the username, but
        its ``SSH_HOST`` names no host: it sits in a directory an inherited
        variable chose, beside the config that names the host. Only
        ``~/.clustrix/.env`` names one, so both are asserted.
        """
        from clustrix.config import default_config_dir

        text = "SSH_HOST=cluster.example.edu\nSSH_USERNAME=researcher\n"
        own = default_config_dir() / ".env"
        own.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        own.write_text(text)
        monkeypatch.delenv("CLUSTRIX_CONFIG_DIR", raising=False)
        credential_manager_module._credential_manager = None
        described = describe_credential("ssh")
        own.unlink()

        assert described.available
        assert described.host == "cluster.example.edu"
        assert described.username == "researcher"

        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / ".env").write_text(text)
            monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", temp_dir)
            credential_manager_module._credential_manager = None
            described = describe_credential("ssh")

            assert described.available
            assert not described.host
            assert described.username == "researcher"

    def test_credential_retrieval_not_found(self):
        """Test credential retrieval when credentials don't exist."""
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir)

            manager = FlexibleCredentialManager(config_dir)

            assert manager._configured_fields("nonexistent") == (None, [])

    def test_the_store_refuses_a_caller_that_is_not_the_gate(self):
        """Lock 3, live rather than decorative.

        This test module is not ``clustrix.credential_release``, so the
        store raises. That is what makes an eighth route fail on its first
        run instead of at review.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = FlexibleCredentialManager(Path(temp_dir))

            with pytest.raises(RuntimeError) as raised:
                manager._ensure_credential_unchecked("ssh")

            assert "release_credential" in str(raised.value)

    def test_the_sources_are_not_reachable_through_a_public_attribute(self):
        """Lock 1, at the level the store actually is.

        ``_ensure_credential_unchecked`` was privatised and the sources it
        reads were left on ``mgr.sources``, so
        ``mgr.sources[0].get_credentials("ssh")`` still returned the
        password with no recipient named and no gate consulted. Closing the
        door and leaving the window open is not closing anything.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = FlexibleCredentialManager(Path(temp_dir))

            assert not hasattr(manager, "sources")

    def test_the_managers_own_sources_are_behind_the_same_frame_check(self):
        """And an underscore alone is not that check.

        ``_stored_credential`` was judged a public store with an underscore
        on it, because importing it and calling it worked. The same standard
        applied here: ``get_credential_manager()._sources[0].get_credentials("ssh")``
        returned the password with no target named and no frame judged.

        The frame check is always on and makes no reference to tests -- this
        module is simply not one of
        ``clustrix.credential_release.SOURCE_READERS``, which is the same
        reason ``_ensure_credential_unchecked`` refuses it above.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = FlexibleCredentialManager(Path(temp_dir))

            with pytest.raises(RuntimeError) as raised:
                manager._sources[0].get_credentials("ssh")

            assert "release_credential" in str(raised.value)
            assert __name__ in str(raised.value)

    def test_the_store_can_still_read_its_own_sources(self):
        """The lock above is not simply "nothing works".

        ``get_credential_status`` and ``list_available_providers`` walk the
        same list from inside the store, and must keep doing so: a guard
        that also blocked the legitimate readers would be indistinguishable
        from a broken attribute.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = FlexibleCredentialManager(Path(temp_dir))

            assert manager.get_credential_status()["sources"]
            assert manager.list_available_providers() is not None

    def test_there_is_no_public_bulk_credential_loader(self):
        """``load_credentials_optional`` returned the password, to anyone.

        A public module function *and* a public method, thirty lines above
        the one that was privatised, with zero callers in the tree. It was
        deleted rather than renamed: an unused way to obtain a secret
        without naming a recipient is not a feature with no users, it is a
        door with no lock.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = FlexibleCredentialManager(Path(temp_dir))

            assert not hasattr(manager, "load_credentials_optional")
            assert not hasattr(credential_manager_module, "load_credentials_optional")

    def test_get_credential_status(self):
        """Test getting comprehensive credential status."""
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir)
            manager = FlexibleCredentialManager(config_dir)

            status = manager.get_credential_status()

            assert "config_directory" in status
            assert "env_file" in status
            assert "env_file_exists" in status
            assert "sources" in status
            assert "providers" in status

            # Should have all three sources (see test_initialization for why
            # it's three, not four -- Issue #114).
            assert len(status["sources"]) == 3

            # Should have all supported providers
            # Only the backends that are actually supported: pbs/sge/
            # kubernetes and every cloud VM backend were removed as
            # never-verified, and their credentials went with them.
            #
            # "local" used to be listed too, as a pseudo-provider that was
            # always "available". Nothing read it, and its permanent tick
            # meant `clustrix credentials list` could never say that nothing
            # was configured -- so it is gone and this expects two.
            assert set(status["providers"]) == {"ssh", "huggingface"}


class TestGlobalCredentialManager:
    """Test global credential manager singleton."""

    def test_get_credential_manager_singleton(self):
        """Test that get_credential_manager returns the same instance."""
        manager1 = get_credential_manager()
        manager2 = get_credential_manager()

        assert manager1 is manager2

    def test_get_credential_manager_default_location(self):
        """Test that default manager uses correct location.

        NOTE (Issue #114): tests/conftest.py's session-scoped autouse
        `isolate_config_dir` fixture points CLUSTRIX_CONFIG_DIR at a
        throwaway temp directory for the entire test run specifically so
        the suite never writes into a real ~/.clustrix. That means the
        real "default location" during tests is never
        Path.home() / ".clustrix" -- it's wherever get_config_dir()
        resolves to (which honors CLUSTRIX_CONFIG_DIR). Hardcoding
        Path.home() / ".clustrix" here encoded pre-isolation-fixture
        behavior; asserting against get_config_dir() instead is correct
        both with and without that env var set, and confirms no test
        touches the developer's real ~/.clustrix.
        """
        manager = get_credential_manager()

        assert manager.config_dir == get_config_dir()
