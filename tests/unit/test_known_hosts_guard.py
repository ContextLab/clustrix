"""The counter behind tests/conftest.py's real-known_hosts guard.

The guard fails a run that added a ``[127.0.0.1]:`` line to the passwd
home's known_hosts. It can only be as right as its count, so the count is
checked here against real files: the loopback lines the test server leaves,
and none of the lines a real user's file holds.
"""

import os

from tests.conftest import loopback_known_hosts_lines


def test_only_loopback_lines_with_a_port_are_counted(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        "[127.0.0.1]:52191 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA\n"
        "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB\n"
        "[127.0.0.1]:53012 ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAB\n"
        "127.0.0.1 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIC\n"
        "[localhost]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAID\n"
        "|1|aGFzaGVk|c2FsdA== ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE\n"
    )
    assert loopback_known_hosts_lines(known_hosts) == 2


def test_an_appended_line_is_seen(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB\n")
    before = loopback_known_hosts_lines(known_hosts)
    with open(known_hosts, "a") as handle:
        handle.write("[127.0.0.1]:60001 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIF\n")
    assert (before, loopback_known_hosts_lines(known_hosts)) == (0, 1)


def test_a_missing_file_counts_as_none(tmp_path):
    assert not os.path.exists(tmp_path / "known_hosts")
    assert loopback_known_hosts_lines(tmp_path / "known_hosts") == 0
