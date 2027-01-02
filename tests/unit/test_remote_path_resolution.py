"""Tests for expanding ``~`` in remote paths.

Shell commands expand ``~`` themselves; SFTP does not. A work directory
created correctly by ``mkdir -p ~/.clustrix/jobs`` and then uploaded into a
*relative* directory literally named ``~`` is the kind of failure that wastes
an afternoon, so the expansion is done explicitly and tested here.

Every case runs the shipped ``ConnectionManager`` against the in-process SSH
server in ``tests/ssh_server.py``: a real handshake, and ``echo $HOME`` run by
a real shell whose ``HOME`` is the one the case needs -- including the
awkward ones. The server records every command it was sent, which is how the
"did not ask the host" and "asked once" cases are checked.
"""

import pytest

from clustrix.config import ClusterConfig
from clustrix.executor_connections import ConnectionManager, remote_home_directory

PASSWORD = "pw"


@pytest.fixture
def connect(tmp_path):
    """Connect a manager to a fresh server whose account has ``home``."""
    # Imported here, not at module level: on Windows the import skips, and
    # only the tests that need a server should go with it.
    from tests.ssh_server import LocalSSHServer

    opened = []

    def _connect(home):
        server = LocalSSHServer(
            root=tmp_path, password=PASSWORD, env={"HOME": home}
        ).__enter__()
        manager = ConnectionManager(
            ClusterConfig(
                cluster_type="slurm",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password=PASSWORD,
                ssh_host_key_policy="auto_add",
            )
        )
        manager.connect()
        opened.append((manager, server))
        return manager, server

    yield _connect
    for manager, server in opened:
        manager.disconnect()
        server.close()


class TestTildeExpansion:
    def test_expands_home_relative_path(self, connect):
        mgr, _ = connect("/remote/home/testuser")
        assert (
            mgr.resolve_remote_path("~/.clustrix/jobs")
            == "/remote/home/testuser/.clustrix/jobs"
        )

    def test_expands_bare_tilde(self, connect):
        mgr, _ = connect("/home/alice")
        assert mgr.resolve_remote_path("~") == "/home/alice"

    def test_absolute_paths_pass_through_untouched(self, connect):
        mgr, server = connect("/home/alice")
        assert mgr.resolve_remote_path("/scratch/project") == "/scratch/project"
        assert server.commands == [], "should not ask the remote host at all"

    def test_relative_paths_pass_through_untouched(self, connect):
        mgr, server = connect("/home/alice")
        assert mgr.resolve_remote_path("work/jobs") == "work/jobs"
        assert server.commands == []

    def test_other_users_home_is_left_for_the_shell(self, connect):
        """``~bob/foo`` cannot be derived from ``$HOME``.

        Concatenating it produced ``/home/alicebob/foo`` -- a silently wrong
        path with no error anywhere.
        """
        mgr, server = connect("/home/alice")
        assert mgr.resolve_remote_path("~bob/foo") == "~bob/foo"
        assert server.commands == []

    def test_trailing_slash_on_home_does_not_double_up(self, connect):
        mgr, _ = connect("/home/alice/")
        assert mgr.resolve_remote_path("~/jobs") == "/home/alice/jobs"

    def test_login_banner_before_the_path_is_ignored(self, connect):
        """Profiles that print a banner must not corrupt the path.

        bash sources ~/.bashrc for ssh exec channels, so ``echo $HOME`` can
        come back with a MOTD ahead of the value. The in-process server runs
        no rc files, so the profile's output is put ahead of the command on
        the same real channel -- the bytes the client reads are what such a
        profile produces.
        """
        mgr, server = connect("/home/alice")

        def with_profile(command):
            profile = "echo '*** Welcome to discovery ***'; "
            profile += "echo 'Use Open OnDemand instead'; "
            return mgr.execute_remote_command(profile + command)[0]

        assert remote_home_directory(with_profile, "~/jobs") == "/home/alice"
        assert server.commands[-1].endswith("echo $HOME")

    def test_unusable_home_raises_instead_of_guessing(self, connect):
        mgr, _ = connect("")
        with pytest.raises(RuntimeError, match="absolute path"):
            mgr.resolve_remote_path("~/jobs")

    def test_non_absolute_home_raises(self, connect):
        mgr, _ = connect("not-a-path")
        with pytest.raises(RuntimeError, match="absolute path"):
            mgr.resolve_remote_path("~/jobs")

    def test_home_is_resolved_once_and_cached(self, connect):
        mgr, server = connect("/home/alice")
        mgr.resolve_remote_path("~/a")
        mgr.resolve_remote_path("~/b")
        mgr.resolve_remote_path("~/c")
        assert server.commands == ["echo $HOME"]

    def test_disconnect_clears_the_cache(self, connect):
        """A later connect() may be a different account entirely."""
        mgr, alice_host = connect("/home/alice")
        assert mgr.resolve_remote_path("~") == "/home/alice"

        mgr.disconnect()
        _, bob_host = connect("/home/bob")
        mgr.config.cluster_port = bob_host.port
        mgr.connect()
        assert mgr.resolve_remote_path("~") == "/home/bob"
        assert bob_host.commands[-1] == "echo $HOME"


class TestDefaultWorkDir:
    def test_default_is_home_relative_not_tmp(self):
        """``/tmp`` is node-local on SLURM, PBS and SGE.

        An environment built on the login node is simply absent on the compute
        node, and the job dies at exit 127 before it can write any diagnostic.
        """
        config = ClusterConfig()
        assert config.remote_work_dir.startswith("~/")
        assert "/tmp" not in config.remote_work_dir
