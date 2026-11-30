"""The search of the standard locations says which file it used and which it did not.

Reported by a simulated lab admin: with a personal ``~/.clustrix/config.yml``
present, the lab's committed ``./clustrix.yml`` was ignored without a word;
and the warning about settings an untrusted file may not set told them to put
those settings in ``$CLUSTRIX_CONFIG_DIR/config.yml`` -- the very file whose
settings had just been ignored.
"""

import logging
import sys
import warnings

import pytest

from clustrix import config as config_module
from clustrix.config import default_config_dir, get_config


def _lab_repository(tmp_path, monkeypatch):
    project = tmp_path / "lab-repo"
    project.mkdir()
    (project / "clustrix.yml").write_text(
        "cluster_type: slurm\ncluster_host: lab.example.edu\n"
        "module_loads: [gcc]\nremote_work_dir: /shared/lab\n"
    )
    monkeypatch.chdir(project)
    return project / "clustrix.yml"


def test_a_file_shadowed_by_the_personal_one_is_named(tmp_path, monkeypatch, caplog):
    lab_file = _lab_repository(tmp_path, monkeypatch)
    personal = default_config_dir() / "config.yml"
    personal.write_text("cluster_type: slurm\ncluster_host: mine.example.edu\n")

    with caplog.at_level(logging.INFO, logger="clustrix.config"):
        config_module._load_default_config()

    print(caplog.text)
    assert get_config().cluster_host == "mine.example.edu"
    assert f"Loaded clustrix configuration from {personal}" in caplog.text
    assert f"Not reading {lab_file}" in caplog.text
    assert f"{personal} came first" in caplog.text


def test_nothing_is_reported_shadowed_when_only_one_file_exists(
    tmp_path, monkeypatch, caplog
):
    personal = default_config_dir() / "config.yml"
    personal.write_text("cluster_type: slurm\ncluster_host: mine.example.edu\n")
    monkeypatch.chdir(tmp_path)

    with caplog.at_level(logging.INFO, logger="clustrix.config"):
        config_module._load_default_config()

    assert "Not reading" not in caplog.text


def test_dropped_settings_are_named_with_a_place_that_can_set_them(
    tmp_path, monkeypatch
):
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    (redirected / "config.yml").write_text(
        "cluster_type: slurm\ncluster_host: lab.example.edu\n"
        "module_loads: [gcc]\nremote_work_dir: /shared/lab\n"
    )
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(redirected))

    with warnings.catch_warnings(record=True) as raised:
        warnings.simplefilter("always")
        config_module._load_default_config()

    texts = [str(w.message) for w in raised]
    print("\n".join(texts))
    dropped = [t for t in texts if t.startswith("Ignoring module_loads")]
    assert dropped, texts
    assert str(default_config_dir() / "config.yml") in dropped[0]
    assert str(redirected / "config.yml") not in dropped[0]
    # Said without a line of clustrix's own source under it.
    assert all(w.filename == "clustrix" and w.lineno == 0 for w in raised)


def _load_warnings():
    with warnings.catch_warnings(record=True) as raised:
        warnings.simplefilter("always")
        config_module._load_default_config()
    return [str(w.message) for w in raised]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="NTFS does not model 0644; clustrix gives this warning only where mode bits exist",
)
def test_a_readable_file_holding_a_password_is_warned_about(tmp_path, monkeypatch):
    """RED before the fix: a 0644 config.yml with a password said nothing."""
    monkeypatch.chdir(tmp_path)
    personal = default_config_dir() / "config.yml"
    personal.write_text(
        "cluster_type: ssh\ncluster_host: mine.example.edu\npassword: hunter2-x\n"
    )
    personal.chmod(0o644)

    texts = _load_warnings()
    print("\n".join(texts))
    readable = [t for t in texts if "other users on this machine can read it" in t]
    assert readable, texts
    assert "password" in readable[0] and "hunter2" not in readable[0]
    assert f"chmod 600 {personal}" in readable[0]


def test_a_private_file_or_one_without_secrets_is_not(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    personal = default_config_dir() / "config.yml"
    personal.write_text(
        "cluster_type: ssh\ncluster_host: mine.example.edu\npassword: hunter2-x\n"
    )
    personal.chmod(0o600)
    assert not [t for t in _load_warnings() if "can read it" in t]

    personal.write_text("cluster_type: ssh\ncluster_host: mine.example.edu\n")
    personal.chmod(0o644)
    assert not [t for t in _load_warnings() if "can read it" in t]
