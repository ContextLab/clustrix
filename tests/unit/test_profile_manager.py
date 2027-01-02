"""ProfileManager on its own: the store the notebook widget keeps profiles in.

Moved here from tests/test_modern_widget.py, which is now about the widget.
Every test uses a real ProfileManager over a real temporary directory.
"""

import pytest
import tempfile
import os
from pathlib import Path

from clustrix.profile_manager import ProfileManager
from clustrix.config import ClusterConfig


class TestProfileManager:
    """Test profile management functionality."""

    def test_profile_manager_initialization(self):
        """A template ships for every backend, with local selected."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            names = pm.get_profile_names()
            assert set(names) == set(ProfileManager.BUILTIN_PROFILES)
            assert pm.active_profile == "Local (all CPUs)"

    def test_every_backend_has_a_starting_profile(self):
        """A dropdown with one entry is a text field with extra steps."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            offered = {pm.load_profile(n).cluster_type for n in pm.get_profile_names()}
            assert offered == {
                "local",
                "ssh",
                "slurm",
                "huggingface",
            }

    def test_gpu_template_does_not_pre_authorise_spending(self):
        """GPU flavors bill by the second; picking a profile must not opt in."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            gpu = pm.load_profile("HuggingFace Jobs (GPU)")
            assert gpu.hf_allow_gpu_flavors is False

    def test_reading_a_profile_does_not_select_it(self):
        """load_profile used to set active_profile, so merely inspecting
        profiles in a loop left the last one inspected marked active."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            for name in pm.get_profile_names():
                pm.load_profile(name)

            assert pm.active_profile == "Local (all CPUs)"

    def test_create_profile(self):
        """Test creating a new profile."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            config = ClusterConfig(
                cluster_type="slurm",
                default_cores=8,
                default_memory="32GB",
                default_time="02:00:00",
            )

            pm.create_profile("SLURM Cluster", config)

            assert "SLURM Cluster" in pm.get_profile_names()
            assert pm.active_profile == "SLURM Cluster"

            loaded_config = pm.get_active_profile()
            assert loaded_config.cluster_type == "slurm"
            assert loaded_config.default_cores == 8

    def test_clone_profile(self):
        """Test cloning an existing profile."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            # Clone the default profile
            before = len(pm.get_profile_names())
            new_name = pm.clone_profile("Local (all CPUs)")

            assert new_name == "Local (all CPUs) (copy)"
            assert len(pm.get_profile_names()) == before + 1
            assert pm.active_profile == new_name

    def test_remove_profile(self):
        """Test removing a profile."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            # Add another profile first
            config = ClusterConfig(cluster_type="ssh", default_cores=4)
            pm.create_profile("SSH Cluster", config)

            before = len(pm.get_profile_names())

            # Remove the original profile
            pm.remove_profile("Local (all CPUs)")

            assert "Local (all CPUs)" not in pm.get_profile_names()
            assert len(pm.get_profile_names()) == before - 1
            assert pm.active_profile == "SSH Cluster"

    def test_cannot_remove_last_profile(self):
        """Removing every template must still leave something selected."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            names = pm.get_profile_names()
            for name in names[:-1]:
                pm.remove_profile(name)

            assert len(pm.get_profile_names()) == 1
            with pytest.raises(
                ValueError, match="Cannot remove the last remaining profile"
            ):
                pm.remove_profile(pm.get_profile_names()[0])

    def test_save_and_load_file(self):
        """Test saving and loading profiles to/from file."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            # Add a custom profile
            config = ClusterConfig(
                cluster_type="slurm",
                default_cores=16,
                default_memory="64GB",
                cluster_host="cluster.university.edu",
                username="researcher",
            )
            pm.create_profile("University Cluster", config)

            # Save to file
            config_file = os.path.join(temp_dir, "test_config.yml")
            pm.save_to_file(config_file)

            assert os.path.exists(config_file)

            # Create new ProfileManager and load
            pm2 = ProfileManager(config_dir=temp_dir)
            pm2.load_from_file(config_file)

            assert len(pm2.get_profile_names()) == len(pm.get_profile_names())
            assert "University Cluster" in pm2.get_profile_names()
            assert pm2.active_profile == "University Cluster"

            loaded_config = pm2.get_active_profile()
            assert loaded_config.cluster_type == "slurm"
            assert loaded_config.default_cores == 16
            assert loaded_config.cluster_host == "cluster.university.edu"

    def test_exporting_a_profile_with_no_secret_warns_about_nothing(self, tmp_path):
        """An export writes one profile. The dropped-secrets notice compared
        it against every profile held, so each other profile's settings --
        cluster_type, default_cores, ... -- were reported as "not written to
        disk", which is false and buries a real warning."""
        import warnings

        pm = ProfileManager(config_dir=str(tmp_path))
        pm.create_profile("Mine", ClusterConfig(cluster_type="slurm"))
        export_file = tmp_path / "mine.yml"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            pm.export_profile("Mine", str(export_file))
        said = [str(w.message) for w in caught]
        print(said)
        assert not [m for m in said if "not a credential store" in m]
        assert "slurm" in export_file.read_text()

        # A real secret is still reported (once per manager, so on the save
        # that creating the profile triggers), and by its name alone.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            pm.create_profile(
                "Secret", ClusterConfig(cluster_type="ssh", password="pw")
            )
            pm.export_profile("Secret", str(tmp_path / "secret.yml"))
        said = [str(w.message) for w in caught if "credential store" in str(w.message)]
        print(said)
        assert len(said) == 1
        assert "credential store: password were not written" in said[0]
        assert "pw" not in (tmp_path / "secret.yml").read_text()

    def test_export_import_profile(self):
        """Test exporting and importing individual profiles."""
        with tempfile.TemporaryDirectory() as temp_dir:
            pm = ProfileManager(config_dir=temp_dir)

            # Create a custom profile
            config = ClusterConfig(
                cluster_type="slurm",
                default_cores=8,
                default_memory="32GB",
                default_time="04:00:00",
            )
            pm.create_profile("SLURM Cluster", config)

            # Export the profile
            export_file = os.path.join(temp_dir, "slurm_profile.yml")
            pm.export_profile("SLURM Cluster", export_file)

            assert os.path.exists(export_file)

            # Create new ProfileManager and import
            pm2 = ProfileManager(config_dir=temp_dir)
            imported_name = pm2.import_profile(export_file, "Imported SLURM")

            assert imported_name == "Imported SLURM"
            assert "Imported SLURM" in pm2.get_profile_names()

            imported_config = pm2.load_profile("Imported SLURM")
            assert imported_config.cluster_type == "slurm"
            assert imported_config.default_cores == 8
