"""``clustrix.cli_credentials`` run in this process, against a real SSH server.

``tests/test_cli.py`` drives the ``credentials`` commands as a person would,
through a terminal in a subprocess, so none of what they ran was measured
here. These call the same functions directly: the SSH check makes a real
connection to the in-process server (``tests/ssh_server.py``) with a real
password or a real key, under the strict host-key policy the CLI always
uses, and the commands read and write a real ``.env`` in the test's own
config directory (``tests/conftest.py``).
"""

import os
from pathlib import Path

import pytest

from clustrix.cli_credentials import (
    _validate_ssh_credentials_real,
    _write_credentials_to_env_file,
    list_credentials_command,
    test_credentials_command as run_credentials_test,
)

from tests.ssh_server import LocalSSHServer, generate_keypair

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-cli-credentials-in-process"


def _record_host_key(server):
    known_hosts = Path(os.environ["HOME"]) / ".ssh" / "known_hosts"
    known_hosts.parent.mkdir(mode=0o700, exist_ok=True)
    known_hosts.write_text(
        "".join(
            f"[{server.host}]:{server.port} {key.get_name()} {key.get_base64()}\n"
            for key in server.host_keys()
        )
    )
    known_hosts.chmod(0o600)


@pytest.fixture
def key(tmp_path):
    return generate_keypair(tmp_path, "id_authorised")


@pytest.fixture
def server(tmp_path, key):
    root = tmp_path / "remote"
    root.mkdir()
    with LocalSSHServer(
        root=root, password=PASSWORD, authorized_keys=[f"{key}.pub"]
    ) as running:
        yield running


def _ssh(server, **secret):
    return {
        "SSH_HOST": server.host,
        "SSH_USERNAME": "tester",
        "SSH_PORT": str(server.port),
        **secret,
    }


@pytest.fixture
def env_file():
    path = Path(os.environ["CLUSTRIX_CONFIG_DIR"]) / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


class TestTheSshCheck:
    def test_the_right_password_is_valid(self, server):
        _record_host_key(server)

        assert _validate_ssh_credentials_real(_ssh(server, SSH_PASSWORD=PASSWORD))
        assert ("tester", "password") in [a[:2] for a in server.authentications]

    def test_a_wrong_password_is_not(self, server):
        _record_host_key(server)

        assert not _validate_ssh_credentials_real(_ssh(server, SSH_PASSWORD="nope"))

    def test_an_authorised_key_is_valid(self, server, key):
        _record_host_key(server)

        assert _validate_ssh_credentials_real(
            _ssh(server, SSH_PRIVATE_KEY_PATH=str(key))
        )

    def test_a_key_the_server_does_not_know_is_not(self, server, tmp_path):
        _record_host_key(server)
        stranger = generate_keypair(tmp_path, "id_stranger")

        assert not _validate_ssh_credentials_real(
            _ssh(server, SSH_PRIVATE_KEY_PATH=str(stranger))
        )

    def test_an_unknown_host_key_is_refused_even_with_the_right_password(self, server):
        """No ``known_hosts`` entry: the strict policy, never trust-on-use."""
        assert not _validate_ssh_credentials_real(_ssh(server, SSH_PASSWORD=PASSWORD))
        assert server.authentications == [], "a password went to an unverified host"

    def test_no_password_and_no_key_is_not_valid(self, server):
        _record_host_key(server)

        assert not _validate_ssh_credentials_real(_ssh(server))


class TestTheCommands:
    def test_a_saved_password_is_tested_and_never_listed(
        self, server, env_file, capsys
    ):
        _record_host_key(server)
        assert _write_credentials_to_env_file(
            env_file, _ssh(server, SSH_PASSWORD=PASSWORD)
        )

        assert run_credentials_test() is True
        list_credentials_command()

        shown = capsys.readouterr().out
        print(shown)
        assert "SSH credentials valid" in shown
        assert PASSWORD not in shown

    def test_a_saved_wrong_password_fails_the_run(self, server, env_file, capsys):
        _record_host_key(server)
        _write_credentials_to_env_file(env_file, _ssh(server, SSH_PASSWORD="nope"))

        assert run_credentials_test() is False
        assert "SSH credentials invalid or inaccessible" in capsys.readouterr().out

    def test_nothing_configured_is_not_a_pass(self, env_file, capsys):
        assert run_credentials_test() is False
        assert "No credentials are configured" in capsys.readouterr().out

    def test_reset_asks_and_replaces_saved_credentials_with_the_template(
        self, server, env_file
    ):
        """Through click itself (``CliRunner`` feeds the answer to the real
        prompt): No keeps the file, Yes replaces it with the template."""
        from click.testing import CliRunner

        from clustrix.cli import cli

        _write_credentials_to_env_file(env_file, _ssh(server, SSH_PASSWORD=PASSWORD))
        runner = CliRunner()

        kept = runner.invoke(cli, ["credentials", "reset"], input="n\n")
        assert "Reset cancelled." in kept.output, kept.output
        assert PASSWORD in env_file.read_text()

        reset = runner.invoke(cli, ["credentials", "reset"], input="y\n")
        print(reset.output)
        assert "Credential template recreated" in reset.output
        assert PASSWORD not in env_file.read_text()
        assert oct(env_file.stat().st_mode & 0o777) == "0o600"


class TestTheWizard:
    """``credentials setup`` through click (``CliRunner`` types the answers)."""

    def _setup(self, server, *answers):
        from click.testing import CliRunner

        from clustrix.cli import cli

        typed = ["y", server.host, "tester", *answers, "n"]
        result = CliRunner().invoke(
            cli, ["credentials", "setup"], input="\n".join(typed) + "\n"
        )
        print(result.output)
        return result

    def test_a_working_key_is_saved_and_tested(self, server, key, env_file):
        _record_host_key(server)

        result = self._setup(server, "private_key", str(server.port), str(key))

        assert "SSH connection validated successfully" in result.output
        assert "SSH credentials valid" in result.output
        from clustrix.credential_manager import parse_env_file

        saved = parse_env_file(env_file)
        assert saved["SSH_PRIVATE_KEY_PATH"] == str(key)
        assert saved["SSH_PORT"] == str(server.port)

    def test_a_password_that_does_not_work_is_not_saved(self, server, env_file):
        _record_host_key(server)

        result = self._setup(server, "password", str(server.port), "nope")

        assert "SSH connection validation failed" in result.output
        assert "No credentials configured" in result.output
        assert "nope" not in env_file.read_text()

    def test_a_key_path_that_does_not_exist_is_not_saved(
        self, server, env_file, tmp_path
    ):
        missing = tmp_path / "no-such-key"

        result = self._setup(server, "private_key", str(server.port), str(missing))

        assert f"Private key not found at {missing}" in result.output
        assert str(missing) not in env_file.read_text()
        assert server.authentications == []
