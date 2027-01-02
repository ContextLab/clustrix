"""Settings that are gone (a job's Python environment; a threshold nothing
read) say so.

``conda_env_name``, ``python_executable``, ``package_manager`` and
``use_two_venv`` each named something on the cluster to use, or a way to
build there. For ssh and slurm jobs clustrix now always builds the environment
itself, so none of them has anything left to choose. Naming one is refused
with the reason, wherever it is named; a configuration file saved before the
removal, which carries all four at their defaults, still loads.

Real files, the real loader, the real ``configure()``.
"""

import json

import pytest
import yaml

from clustrix import cluster
from clustrix.config import (
    REMOVED_SAVED_SETTINGS,
    ClusterConfig,
    configure,
    get_config,
    load_config,
)
from clustrix.profile_manager import ProfileManager

#: Each removed setting with a value somebody would really have set.
SET_BY_SOMEBODY = [
    ("conda_env_name", "analysis"),
    ("python_executable", "/opt/python/3.12/bin/python3"),
    ("package_manager", "uv"),
    ("package_manager", "conda"),
    ("use_two_venv", False),
]

#: The four as every configuration file saved before the removal carries them.
OLD_DEFAULTS = {
    "conda_env_name": None,
    "python_executable": "python",
    "package_manager": "pip",
    "use_two_venv": True,
}

ALWAYS_BUILDS = "clustrix always builds the environment itself"

#: ``local_parallel_threshold`` was read by nothing, and is removed by the
#: same mechanism; every file saved before the removal carries it at 1000.
#: ``venv_info`` likewise: a field nothing read, saved at ``None``.
NEVER_READ_DEFAULT = {"local_parallel_threshold": 1000, "venv_info": None}


def test_the_old_defaults_are_the_ones_recorded():
    assert {
        name: default for name, (_, default, _) in REMOVED_SAVED_SETTINGS.items()
    } == {**OLD_DEFAULTS, **NEVER_READ_DEFAULT}


def test_none_of_them_is_a_field_any_more():
    names = {field for field in ClusterConfig.__dataclass_fields__}
    assert names.isdisjoint(OLD_DEFAULTS)


@pytest.mark.parametrize("name, value", SET_BY_SOMEBODY)
def test_configure_refuses_it_and_says_why(name, value):
    before = get_config().cluster_type
    with pytest.raises(ValueError) as refused:
        configure(cluster_type="ssh", cluster_host="h.example.edu", **{name: value})
    message = str(refused.value)
    print(message)
    assert f"{name}={value!r}" in message
    assert "has been removed" in message
    assert ALWAYS_BUILDS in message
    assert "did you mean" not in message
    # Refused before anything was applied.
    assert get_config().cluster_type == before


@pytest.mark.parametrize("name, value", SET_BY_SOMEBODY)
def test_the_constructor_refuses_it(name, value):
    with pytest.raises(TypeError, match=name):
        ClusterConfig(**{name: value})


@pytest.mark.parametrize("name, value", SET_BY_SOMEBODY)
@pytest.mark.parametrize("suffix", [".yml", ".json"])
def test_a_configuration_file_that_sets_it_is_refused_naming_the_file(
    tmp_path, name, value, suffix
):
    path = tmp_path / f"clustrix{suffix}"
    content = {"cluster_type": "local", name: value}
    path.write_text(
        yaml.safe_dump(content) if suffix == ".yml" else json.dumps(content)
    )

    with pytest.raises(ValueError) as refused:
        load_config(str(path))
    message = str(refused.value)
    print(message)
    assert str(path) in message
    assert f"{name}={value!r}" in message
    assert ALWAYS_BUILDS in message


def test_a_file_saved_before_the_removal_still_loads(tmp_path):
    """Such a file carries all four at their defaults, which nobody chose."""
    path = tmp_path / "clustrix.yml"
    path.write_text(
        yaml.safe_dump(dict(OLD_DEFAULTS, cluster_type="local", default_cores=6))
    )

    load_config(str(path))

    live = get_config()
    assert live.default_cores == 6
    for name in OLD_DEFAULTS:
        assert not hasattr(live, name)


def test_a_file_saved_now_does_not_carry_them(tmp_path):
    path = tmp_path / "saved.yml"
    ClusterConfig(cluster_type="local").save_to_file(str(path))
    saved = yaml.safe_load(path.read_text())
    assert set(saved).isdisjoint(OLD_DEFAULTS)


def test_configure_accepts_the_old_defaults_and_stores_nothing():
    configure(default_cores=3, **OLD_DEFAULTS)
    live = get_config()
    assert live.default_cores == 3
    for name in OLD_DEFAULTS:
        assert not hasattr(live, name)


def test_a_saved_profile_that_sets_one_is_not_loaded_and_the_reason_is_given(tmp_path):
    """A profile store is a file like any other, read by the same loader. A
    profile the loader refuses is left out and reported, as any other
    unusable profile is; the rest of the store still loads."""
    store = tmp_path / "profiles"
    manager = ProfileManager(config_dir=str(store))
    manager.create_profile("old", ClusterConfig(cluster_type="local"))
    saved = next(store.rglob("*.y*ml"))
    content = yaml.safe_load(saved.read_text())
    assert content["profiles"]["old"]["cluster_type"] == "local"
    content["profiles"]["old"]["conda_env_name"] = "analysis"
    saved.write_text(yaml.safe_dump(content))

    with pytest.warns(UserWarning) as reported:
        reopened = ProfileManager(config_dir=str(store))
    messages = [str(warning.message) for warning in reported]
    print(messages)
    assert any(
        "conda_env_name='analysis'" in message and ALWAYS_BUILDS in message
        for message in messages
    )
    assert "old" not in reopened.get_profile_names()
    assert "Local (all CPUs)" in reopened.get_profile_names()


def test_the_decorator_refuses_environment_and_says_why():
    with pytest.raises(ValueError) as refused:

        @cluster(cores=2, environment="analysis")
        def work(x):
            return x

    message = str(refused.value)
    print(message)
    assert "@cluster(environment='analysis')" in message
    assert "has been removed" in message
    assert ALWAYS_BUILDS in message


def test_the_decorator_records_no_environment():
    @cluster(cores=2)
    def work(x):
        return x

    assert "environment" not in work._cluster_config


def test_local_parallel_threshold_is_not_a_field_any_more():
    assert "local_parallel_threshold" not in ClusterConfig.__dataclass_fields__
    with pytest.raises(TypeError, match="local_parallel_threshold"):
        ClusterConfig(local_parallel_threshold=50)


def test_configure_refuses_a_threshold_somebody_set_and_says_what_holds_instead():
    with pytest.raises(ValueError) as refused:
        configure(local_parallel_threshold=50)
    message = str(refused.value)
    print(message)
    assert "local_parallel_threshold=50" in message
    assert "has been removed" in message
    assert "one per CPU this process may use" in message


def test_a_file_saved_with_the_threshold_at_its_default_still_loads(tmp_path):
    path = tmp_path / "clustrix.yml"
    path.write_text(
        yaml.safe_dump(dict(NEVER_READ_DEFAULT, cluster_type="local", default_cores=6))
    )

    load_config(str(path))

    assert get_config().default_cores == 6
    assert not hasattr(get_config(), "local_parallel_threshold")


def test_a_file_that_sets_the_threshold_is_refused_naming_the_file(tmp_path):
    path = tmp_path / "clustrix.yml"
    path.write_text(
        yaml.safe_dump({"cluster_type": "local", "local_parallel_threshold": 10})
    )

    with pytest.raises(ValueError) as refused:
        load_config(str(path))
    assert str(path) in str(refused.value)
    assert "local_parallel_threshold=10" in str(refused.value)
