"""Tests for enhanced features: dependency handling, uv support, and configuration enhancements."""

import pytest
import tempfile
import os
import sys

import dill

from clustrix.config import (
    ClusterConfig,
    get_config,
    configure,
    mirrors_local_environment,
)
from clustrix.utils import (
    get_environment_requirements,
    get_unreproducible_requirements,
    get_environment_info,
)


class TestEnhancedDependencyHandling:
    """Test enhanced dependency handling with pip list --format=freeze."""

    def test_get_environment_requirements_covers_the_whole_environment(self):
        """Dependency capture must account for every installed distribution.

        Real environment, real metadata. The previous version of this test fed
        a hand-written `pip list` transcript through a mocked subprocess, so it
        could not see that the command actually run on a machine with uv
        installed produces a different -- and much shorter -- answer.
        """
        from clustrix.utils import _distribution_records

        records = _distribution_records()
        assert records, "no distributions found in this interpreter"

        requirements = get_environment_requirements()
        unreproducible = get_unreproducible_requirements()

        for canonical, record in records.items():
            if canonical == "clustrix":
                continue
            name = record["name"]
            if record["reason"]:
                assert name in unreproducible
                assert name not in requirements
            else:
                assert requirements.get(name) == record["version"]

    def test_get_environment_requirements_conda_packages(self):
        """conda-installed distributions must be captured like any other."""
        requirements = get_environment_requirements()
        conda_installed = [
            name
            for name in ("mkl", "conda", "intel-openmp", "numpy")
            if name in requirements
        ]
        if not conda_installed:
            pytest.skip("no conda-managed packages installed in this environment")
        for name in conda_installed:
            assert requirements[name]

    def test_get_environment_info_is_the_freeze_listing_of_this_interpreter(self):
        """One ``name==version`` line per installed distribution, sorted.

        The version before last handed ``subprocess.run`` a ``Mock``; the last
        one really ran ``python -m pip list``. The listing has to agree with
        what this interpreter can import.
        """
        listing = get_environment_info().splitlines()

        assert f"dill=={dill.__version__}" in listing
        assert f"pytest=={pytest.__version__}" in listing
        assert listing == sorted(listing)

    def test_get_environment_info_needs_no_pip(self, monkeypatch):
        """In a virtualenv without pip (``uv venv`` makes them) the listing
        was empty: ``python -m pip list`` failed. It is read from
        ``importlib.metadata`` now, and starts no process: with
        ``sys.executable`` pointing nowhere -- which made the old version
        report nothing -- it is the same listing.
        """
        expected = get_environment_info()
        monkeypatch.setattr(sys, "executable", "/nonexistent/python")
        assert get_environment_info() == expected
        assert f"dill=={dill.__version__}" in expected.splitlines()


class TestConfigurationEnhancements:
    """Test enhanced configuration features."""

    def test_configuration_persistence_with_new_fields(self):
        """Test saving and loading configuration with new fields.

        Rewritten: this used to round-trip k8s_/cloud_/eks_ fields, which no
        longer exist on ClusterConfig. The property under test -- that a saved
        config reloads field for field -- is unchanged; only the fields it is
        stated over had to move to backends clustrix still has.
        """
        original_config = ClusterConfig(
            cluster_type="huggingface",
            hf_namespace="contextlab",
            hf_flavor="cpu-basic",
            venv_setup_timeout=600,
        )

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            config_file = f.name

        try:
            # Save configuration
            original_config.save_to_file(config_file)

            # Load configuration
            loaded_config = ClusterConfig.load_from_file(config_file)

            # Verify all fields are preserved
            assert loaded_config.cluster_type == "huggingface"
            assert loaded_config.hf_namespace == "contextlab"
            assert loaded_config.hf_flavor == "cpu-basic"

            assert loaded_config.venv_setup_timeout == 600

        finally:
            if os.path.exists(config_file):
                os.unlink(config_file)

    def test_configure_function_with_new_parameters(self):
        """Test configure function with new parameters.

        Rewritten: the parameters it named (k8s_namespace, k8s_image,
        cloud_provider) belonged to removed backends. Restated over the
        HuggingFace Jobs settings, which are the ones a user configures today.
        """
        configure(
            hf_namespace="contextlab",
            hf_flavor="cpu-basic",
        )

        config = get_config()
        assert config.hf_namespace == "contextlab"
        assert config.hf_flavor == "cpu-basic"

    def test_configure_rejects_a_setting_from_a_removed_backend(self):
        """configure() must not silently accept a field that no longer exists.

        The message has to name the backend and its tracking issue. It used
        to come back through difflib as "did you mean ...?" pointed at an
        unrelated field, which sent the reader after the wrong thing.
        """
        with pytest.raises(ValueError) as excinfo:
            configure(k8s_namespace="production")

        message = str(excinfo.value)
        assert "k8s_namespace" in message
        assert "Kubernetes" in message
        assert "removed" in message
        assert "#142" in message
        assert "did you mean" not in message


class TestBackwardCompatibility:
    """Test backward compatibility of enhanced features."""

    def test_existing_configuration_still_works(self):
        """Test that existing configurations continue to work."""
        # Old-style configuration should still work
        config = ClusterConfig(
            cluster_type="slurm",
            cluster_host="login.cluster.edu",
            username="user",
            remote_work_dir="/scratch/user",
        )

        assert config.cluster_type == "slurm"
        assert config.cluster_host == "login.cluster.edu"
        assert config.username == "user"
        assert config.remote_work_dir == "/scratch/user"

        # New fields should have defaults.
        assert mirrors_local_environment(config) is True
