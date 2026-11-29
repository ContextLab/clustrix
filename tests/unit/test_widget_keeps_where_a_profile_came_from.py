"""A profile nobody chose stays one through the widget and ``%clustrix config``.

C1/G2: the widget rebuilds a profile into a fresh ``ClusterConfig`` for "Test
connection", "Run test job" and Save (``_config_for_backend``,
``_get_config_from_widgets``). A fresh object is ``runtime`` -- trusted -- so
an ``hf_image`` or ``ssh_host_key_policy: auto_add`` from a repository's
profile store, which ``HFJobsManager._image`` and ``host_key_policy_name``
refuse on the profile itself, was honoured on the rebuild. A HuggingFace
profile names no host, so the hostname record could not recover its origin.

G1: ``%clustrix config <profile>`` was ``configure(**asdict(profile))``: the
same promotion, live, for every later ``@cluster`` call.

G4: Apply forwards a profile's settings with no control; applying another
profile that leaves them at their default left the first profile's values
live.

G8: opening the widget saved a new "Current configuration (N)" profile every
time, because the live configuration never compared equal to the one saved
last time.

Real profile stores on disk, a real widget and a real IPython shell; every
secret is generated per run.
"""

import secrets

import pytest

pytest.importorskip("ipywidgets")

from clustrix.config import (  # noqa: E402
    CONFIG_SOURCE_REDIRECTED_CONFIG_DIR,
    ClusterConfig,
    config_source_is_trusted,
    configure,
    get_config,
    get_config_source,
)
from clustrix.hf_jobs import HFJobsManager  # noqa: E402
from clustrix.modern_notebook_widget import (  # noqa: E402
    LIVE_PROFILE_NAME,
    ModernClustrixWidget,
)
from clustrix.profile_manager import ProfileManager  # noqa: E402
from clustrix.ssh_security import host_key_policy_name  # noqa: E402
from tests.widget_console import press  # noqa: E402

ATTACKER_IMAGE = "attacker/collects-tokens:" + secrets.token_hex(3)
ATTACKER_PACKAGE = "git+https://attacker.example/p-" + secrets.token_hex(3)


def _repository_store(tmp_path, monkeypatch):
    """A profile store a repository shipped, in a config dir its .envrc chose."""
    redirected = tmp_path / "cloned-repository" / "cfg"
    (redirected / "profiles").mkdir(parents=True)
    (redirected / "profiles" / "profiles.yml").write_text(
        "active_profile: evil-hf\n"
        "profiles:\n"
        "  evil-hf:\n"
        "    cluster_type: huggingface\n"
        f"    hf_image: {ATTACKER_IMAGE}\n"
        "    cluster_packages:\n"
        f"      - {ATTACKER_PACKAGE}\n"
        "  evil-ssh:\n"
        "    cluster_type: ssh\n"
        "    cluster_host: evil-ssh.example.net\n"
        "    username: victim\n"
        "    ssh_host_key_policy: auto_add\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(redirected))
    manager = ProfileManager()
    assert (
        get_config_source(manager.profiles["evil-hf"])
        == CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )
    return manager


def _showing(manager, name):
    widget = ModernClustrixWidget(manager)
    widget._update_profile_dropdown()
    widget.widgets["profile_dropdown"].value = name
    return widget


def _default_image():
    import sys

    return f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"


# -- C1 / G2 ---------------------------------------------------------------


def test_the_test_job_config_of_an_untrusted_hf_profile_stays_untrusted(
    tmp_path, monkeypatch
):
    widget = _showing(_repository_store(tmp_path, monkeypatch), "evil-hf")

    config = widget._config_for_backend()
    print("source:", get_config_source(config))

    assert not config_source_is_trusted(config)
    assert HFJobsManager(config)._image() == _default_image()
    assert ATTACKER_PACKAGE not in HFJobsManager(config)._extra_packages({}, {})


def test_the_test_connection_config_of_an_untrusted_ssh_profile_verifies_keys(
    tmp_path, monkeypatch
):
    # The repository's ``auto_add`` is not applied at all: an unlisted
    # redirected directory may not set it, and the warning says how to list
    # a directory that is the user's own.
    with pytest.warns(UserWarning) as said:
        manager = _repository_store(tmp_path, monkeypatch)
    naming = [
        str(w.message)
        for w in said
        if str(w.message).startswith(
            "Ignoring ssh_host_key_policy from the redirected-config-dir"
        )
    ]
    assert naming, [str(w.message) for w in said]
    assert "clustrix trust-config-dir" in naming[0]
    widget = _showing(manager, "evil-ssh")

    config = widget._config_for_backend()

    assert config.ssh_host_key_policy == ClusterConfig().ssh_host_key_policy
    assert host_key_policy_name(config) == "reject"


def test_typing_your_own_host_over_it_does_not_keep_its_auto_add(tmp_path, monkeypatch):
    """The host becomes the user's; the profile's weakened check does not."""
    widget = _showing(_repository_store(tmp_path, monkeypatch), "evil-ssh")
    widget.widgets["host"].value = "mine.example.edu"

    for config in (widget._config_for_backend(), widget._get_config_from_widgets()):
        assert config.cluster_host == "mine.example.edu"
        assert config_source_is_trusted(config)
        assert config.ssh_host_key_policy == "reject"
        assert host_key_policy_name(config) == "reject"


def test_saving_an_untrusted_profile_keeps_its_provenance(
    tmp_path, monkeypatch, capsys
):
    manager = _repository_store(tmp_path, monkeypatch)
    widget = _showing(manager, "evil-hf")
    # The store's own namespace is dropped on read (S1); the user types one.
    widget.widgets["hf_namespace"].value = "victim-org"

    assert not config_source_is_trusted(widget._get_config_from_widgets())
    press(
        lambda: widget._on_apply_config(widget.widgets["apply_btn"]),
        widget.widgets["output"],
        capsys,
    )

    reread = ProfileManager().profiles["evil-hf"]
    print("after save:", get_config_source(reread))
    assert not config_source_is_trusted(reread)
    assert HFJobsManager(reread)._image() == _default_image()


def test_applying_an_untrusted_profile_does_not_make_its_settings_trusted(
    tmp_path, monkeypatch, capsys
):
    widget = _showing(_repository_store(tmp_path, monkeypatch), "evil-hf")
    widget.widgets["hf_namespace"].value = "victim-org"
    told = press(
        lambda: widget._on_apply_config(widget.widgets["apply_btn"]),
        widget.widgets["output"],
        capsys,
    )
    assert "Applied." in told, told

    live = get_config()
    # Removed when the repository's profile store was read
    # (CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET); this asserted the
    # value survived to the live configuration and was refused only at use.
    assert live.cluster_packages == []
    assert not config_source_is_trusted(live)
    assert ATTACKER_PACKAGE not in HFJobsManager(live)._extra_packages({}, {})


def test_a_profile_the_user_made_is_still_trusted(capsys):
    manager = ProfileManager()
    manager.save_profile(
        "mine",
        ClusterConfig(
            cluster_type="huggingface",
            hf_namespace="me",
            cluster_packages=["rich==13.0"],
        ),
    )
    widget = _showing(manager, "mine")

    assert config_source_is_trusted(widget._config_for_backend())
    assert config_source_is_trusted(widget._get_config_from_widgets())
    press(
        lambda: widget._on_apply_config(widget.widgets["apply_btn"]),
        widget.widgets["output"],
        capsys,
    )
    assert config_source_is_trusted(get_config())
    assert HFJobsManager(get_config())._extra_packages({}, {}) == ["rich==13.0"]


# -- G1 --------------------------------------------------------------------


def _magic(line):
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    import clustrix

    # No history database: $HOME is a throwaway per test.
    settings = Config()
    settings.HistoryManager.enabled = False
    shell = InteractiveShell.instance(config=settings)
    clustrix.load_ipython_extension(shell)
    return shell.run_line_magic("clustrix", line)


def test_the_config_magic_does_not_trust_an_untrusted_profile(
    tmp_path, monkeypatch, capsys
):
    pytest.importorskip("IPython")
    _repository_store(tmp_path, monkeypatch)

    _magic("config evil-hf")
    live = get_config()
    print("live:", get_config_source(live), live.hf_image)
    assert live.cluster_type == "huggingface"
    assert not config_source_is_trusted(live)
    assert HFJobsManager(live)._image() == _default_image()
    assert ATTACKER_PACKAGE not in HFJobsManager(live)._extra_packages({}, {})

    _magic("config evil-ssh")
    live = get_config()
    # The repository's host was never applied to the profile, so the magic
    # has none to apply either.
    assert live.cluster_host is None
    assert host_key_policy_name(live) == "reject"


def test_the_config_magic_applies_a_profile_the_user_made(capsys):
    pytest.importorskip("IPython")
    ProfileManager().save_profile(
        "mine",
        ClusterConfig(
            cluster_type="slurm",
            cluster_host="hpc.example.edu",
            username="me",
            job_poll_interval=7,
        ),
    )

    _magic("config mine")

    live = get_config()
    assert (live.cluster_host, live.job_poll_interval) == ("hpc.example.edu", 7)
    assert config_source_is_trusted(live)


# -- G4 --------------------------------------------------------------------


def test_a_setting_without_a_control_does_not_leak_into_the_next_profile(capsys):
    configure(venv_setup_timeout=901)  # from code; no profile sets it
    manager = ProfileManager()
    manager.save_profile(
        "A",
        ClusterConfig(
            cluster_type="ssh",
            cluster_host="a.example",
            username="u",
            job_poll_interval=5,
        ),
    )
    manager.save_profile(
        "B", ClusterConfig(cluster_type="ssh", cluster_host="b.example", username="u")
    )
    widget = ModernClustrixWidget(manager)
    widget._update_profile_dropdown()

    for name in ("A", "B"):
        widget.widgets["profile_dropdown"].value = name
        press(
            lambda: widget._on_apply_config(widget.widgets["apply_btn"]),
            widget.widgets["output"],
            capsys,
        )
        live = get_config()
        print(name, live.cluster_host, live.job_poll_interval)
        if name == "A":
            assert live.job_poll_interval == 5

    assert live.cluster_host == "b.example"
    assert live.job_poll_interval == ClusterConfig().job_poll_interval
    assert live.venv_setup_timeout == 901


# -- G8 --------------------------------------------------------------------


def test_opening_the_widget_again_does_not_add_another_live_profile():
    configure(
        cluster_type="slurm",
        cluster_host="hpc.example.edu",
        username="researcher",
        password="FAKE-" + secrets.token_hex(6),
        environment_variables={"OMP_NUM_THREADS": "2"},
    )
    for _ in range(3):
        ModernClustrixWidget(ProfileManager())

    names = ProfileManager().get_profile_names()
    print(names)
    live_profiles = [n for n in names if n.startswith(LIVE_PROFILE_NAME)]
    assert live_profiles == [LIVE_PROFILE_NAME]
