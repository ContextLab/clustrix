"""Whether a job is given every local package, when nobody said.

ssh and slurm build an environment once and reuse it, and mirror. Every
HuggingFace job installs into an empty container, and does not.
"""

import json

import pytest
import yaml

import clustrix
from clustrix import ClusterConfig, configure, get_config
from clustrix.config import (
    load_config,
    mirrors_local_environment,
    replication_was_given,
    save_config,
)
from clustrix.job_records import _key_settings
from clustrix.modern_notebook_widget import ModernClustrixWidget
from clustrix.profile_manager import ProfileManager
from clustrix.utils import job_requirements, missing_module_note

BACKENDS = {"local": True, "ssh": True, "slurm": True, "huggingface": False}


@pytest.mark.parametrize("backend, mirrors", BACKENDS.items())
def test_the_default_depends_on_the_backend(backend, mirrors):
    config = ClusterConfig(cluster_type=backend)
    everything, imported = {"numpy": "2.0.0", "rich": "13.0"}, {"numpy": "2.0.0"}
    asked = job_requirements(
        config, {"requirements": everything, "required_packages": imported}
    )
    print(backend, asked)
    assert mirrors_local_environment(config) is mirrors
    assert ("rich" in asked) is mirrors and asked["numpy"] == "2.0.0"
    assert _key_settings(config)["replicate_local_environment"] is mirrors


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("said", [True, False])
def test_what_somebody_said_holds_on_every_backend(backend, said):
    config = ClusterConfig(cluster_type=backend, replicate_local_environment=said)
    assert mirrors_local_environment(config) is said
    configure(replicate_local_environment=said)
    configure(cluster_type=backend)
    assert mirrors_local_environment(get_config()) is said


def test_changing_the_backend_later_changes_the_default():
    configure(default_memory="2GB")
    for backend in ("huggingface", "slurm", "huggingface", "local"):
        configure(cluster_type=backend)
        assert mirrors_local_environment(get_config()) is BACKENDS[backend], backend


@pytest.mark.parametrize("suffix", ["yml", "json"])
@pytest.mark.parametrize("said", [None, True, False])
def test_a_saved_file_says_only_what_somebody_said(tmp_path, suffix, said):
    path = tmp_path / f"config.{suffix}"
    configure(cluster_type="huggingface")
    if said is not None:
        configure(replicate_local_environment=said)
    save_config(str(path))
    held = yaml.safe_load(path.read_text())
    print(held)
    assert held.get("replicate_local_environment") is said
    configure(replicate_local_environment=not said)
    load_config(str(path))
    live = get_config()
    assert replication_was_given(live.replicate_local_environment) is (said is not None)
    assert mirrors_local_environment(live) is bool(said)


def test_true_in_a_file_from_an_earlier_version_counts_as_said(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"cluster_type": "huggingface", "replicate_local_environment": True})
    )
    load_config(str(path))
    assert mirrors_local_environment(get_config()) is True


def test_the_checkbox_shows_what_the_backend_on_screen_does():
    form = ModernClustrixWidget()
    box, backend = form.widgets["clone_env"], form.widgets["cluster_type"]
    for name in ("huggingface", "slurm", "huggingface"):
        backend.value = name
        assert box.value is BACKENDS[name], name
        setting = form._get_config_from_widgets().replicate_local_environment
        assert not replication_was_given(setting)
    box.value = True
    for name in ("slurm", "huggingface"):
        backend.value = name
        assert box.value is True
        assert form._get_config_from_widgets().replicate_local_environment is True


def test_applying_and_reopening_keeps_it_unsaid():
    form = ModernClustrixWidget()
    form.widgets["cluster_type"].value = "huggingface"
    form.widgets["apply_btn"].click()
    live = get_config()
    assert live.cluster_type == "huggingface"
    assert not replication_was_given(live.replicate_local_environment)
    name = form.widgets["profile_dropdown"].value
    saved = ProfileManager(str(form.profile_manager.config_dir)).load_profile(name)
    assert not replication_was_given(saved.replicate_local_environment)
    again = ModernClustrixWidget()
    assert again.widgets["clone_env"].value is False


def test_a_tick_is_applied_and_saved():
    form = ModernClustrixWidget()
    form.widgets["cluster_type"].value = "huggingface"
    form.widgets["clone_env"].value = True
    form.widgets["apply_btn"].click()
    assert get_config().replicate_local_environment is True
    assert ModernClustrixWidget().widgets["clone_env"].value is True


def test_a_missing_module_says_both_ways_to_have_it():
    note = missing_module_note(
        "numpy.linalg", ClusterConfig(cluster_type="huggingface")
    )
    print(note)
    assert "clustrix.configure(cluster_packages=['numpy'])" in note
    assert "clustrix.configure(replicate_local_environment=True)" in note
    # Mirroring is no advice where it is already on.
    mirrored = missing_module_note("numpy", clustrix.ClusterConfig(cluster_type="ssh"))
    assert "replicate_local_environment" not in mirrored
