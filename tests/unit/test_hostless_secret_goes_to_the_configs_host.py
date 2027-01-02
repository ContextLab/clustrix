"""A secret that names no host goes to the configuration's own host, and nowhere else.

Rule 2 of ``clustrix.credential_release``. A configuration holds nothing an
untrusted source set -- ``config.read_settings`` removes the host and every
other restricted setting from such a source -- so a configuration's
``cluster_host`` is the user's, whichever file the rest of it came from. The
gate therefore compares the host being connected to with
``config.cluster_host`` and nothing else.

Real files, the real credential store (``~/.clustrix/.env`` under the
per-test ``$HOME`` ``tests/conftest.py`` provides) and the real gate; nothing
is mocked.
"""

import os

import pytest

from clustrix.config import ClusterConfig, default_config_dir
from clustrix.credential_release import CredentialTarget, release_credential
from clustrix.profile_manager import ProfileManager

STORED_VALUE = "hostless-sentinel"
MINE = "mine.example.invalid"
OTHER = "other.example.invalid"


@pytest.fixture
def hostless_password(monkeypatch):
    """``~/.clustrix/.env`` holding ``SSH_PASSWORD`` and no ``SSH_HOST``."""
    for name in list(os.environ):
        if name.startswith(("SSH_", "CLUSTRIX_PASSWORD", "CLUSTER_PASSWORD")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("CLUSTRIX_DEFAULT_PASSWORD", raising=False)
    directory = default_config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    env = directory / ".env"
    env.write_text(f"SSH_PASSWORD={STORED_VALUE}\n", encoding="utf-8")
    env.chmod(0o600)
    return env


@pytest.fixture
def profile_from_the_project(tmp_path, monkeypatch):
    """A profile out of a bundle the widget would offer from the project
    directory -- an untrusted source -- then given a host in Python."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "profiles:\n"
        "  shipped:\n"
        "    cluster_type: ssh\n"
        f"    cluster_host: {OTHER}\n"
        "    max_parallel_jobs: 3\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    manager = ProfileManager(config_dir=str(tmp_path / "profiles"))
    with pytest.warns(UserWarning, match="cluster_host"):
        manager.load_from_file("clustrix.yml", found=True)
    profile = manager.profiles["shipped"]
    print("loaded:", profile)
    # The file's host is gone; what it could set is kept.
    assert profile.cluster_host is None
    assert profile.max_parallel_jobs == 3
    profile.cluster_host = MINE
    return profile


def test_released_to_the_configs_own_host_whatever_file_it_came_from(
    hostless_password, profile_from_the_project
):
    config = profile_from_the_project
    release = release_credential(CredentialTarget.for_config(config), config=config)
    print("release:", release.method, release.refusal)
    assert release.refusal is None
    assert release.method == "stored-credential"
    assert release.password == STORED_VALUE
    assert release.local_identities is True


def test_refused_for_any_other_host(hostless_password, profile_from_the_project):
    config = profile_from_the_project
    target = CredentialTarget.for_config(config, hostname=OTHER)
    release = release_credential(target, config=config)
    print("refusal:", release.refusal)
    assert release.password is None
    assert release.local_identities is False
    assert f"{OTHER!r} is not the configuration's cluster_host ({MINE!r})" in (
        release.refusal
    )
    # Only remedies that work: SSH_HOST beside the secret, or the host as the
    # configuration's own.
    assert f"SSH_HOST={OTHER!r}" in release.refusal
    assert str(default_config_dir() / ".env") in release.refusal
    assert "clustrix.configure(cluster_host=...)" in release.refusal
    assert "adopt_profile_store" not in release.refusal


def test_refused_without_a_configuration_to_compare_with(hostless_password):
    target = CredentialTarget.for_config(
        ClusterConfig(cluster_type="ssh", cluster_host=MINE)
    )
    release = release_credential(target, config=None)
    print("refusal:", release.refusal)
    assert release.password is None
    assert "no configuration naming the host" in release.refusal


def test_the_config_field_key_file_follows_the_same_rule(profile_from_the_project):
    config = profile_from_the_project
    config.key_file = "~/.ssh/id_test_only"
    mine = release_credential(
        CredentialTarget.for_config(config), config=config, sources=("config-field",)
    )
    print("mine:", mine.method, mine.key_path, mine.refusal)
    assert mine.key_path == os.path.expanduser("~/.ssh/id_test_only")

    other = release_credential(
        CredentialTarget.for_config(config, hostname=OTHER),
        config=config,
        sources=("config-field",),
    )
    print("other:", other.refusal)
    assert other.key_path is None
    assert "config.key_file was not offered" in other.refusal
