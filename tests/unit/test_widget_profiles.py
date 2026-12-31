"""The widget's profile row, which used to look inert.

Every symptom below was reported as "the dropdown doesn't do anything", and
they share one cause: the widget only ever *read* profiles. Whatever was typed
lived nowhere but the controls themselves, so switching away discarded it and
switching back redisplayed the stored values -- indistinguishable from a
dropdown that ignores you.

These drive the real handlers on the real widgets.
"""

import os
import sys

import pytest

pytest.importorskip("ipywidgets")

from dataclasses import asdict  # noqa: E402

from clustrix.config import (  # noqa: E402
    ClusterConfig,
    configure,
    default_cores_were_given,
    trust_config_dir,
)
from clustrix.modern_notebook_widget import ModernClustrixWidget  # noqa: E402
from clustrix.profile_manager import ProfileManager  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_profile_store(tmp_path, monkeypatch):
    """Profiles persist to ~/.clustrix now, so tests must not read the
    developer's own store -- or write to it.

    Through ``HOME``, as for a user: a ProfileManager given no directory
    uses ``get_config_dir() / "profiles"``, which is ``~/.clustrix`` -- the
    trusted location, which ``CLUSTRIX_CONFIG_DIR`` would not be. This used
    to replace ``ProfileManager.__init__``, which tested a constructor
    clustrix does not ship.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLUSTRIX_CONFIG_DIR", raising=False)
    # get_config(), not `from clustrix.config import _config`. Binding the
    # singleton by name is the one thing that would make deferring the
    # standard-location search to first use unsafe: a by-name importer can
    # hold the object as it stood *before* the search ran. Nothing in the
    # package does it, and this fixture was the only place in the tests that
    # did, which made the claim in clustrix/config.py true only when scoped to
    # the package. Now it is true everywhere.
    from clustrix.config import get_config

    configure(**asdict(ClusterConfig()))


@pytest.fixture
def widget():
    w = ModernClustrixWidget()
    w.profile_manager.save_profile(
        "A", ClusterConfig(cluster_type="slurm", cluster_host="a.edu", username="u1")
    )
    w.profile_manager.save_profile(
        "B", ClusterConfig(cluster_type="ssh", cluster_host="b.edu", username="u2")
    )
    w._update_profile_dropdown()
    return w


class TestSwitchingProfiles:
    def test_selecting_a_profile_shows_that_profile(self, widget):
        widget.widgets["profile_dropdown"].value = "B"
        assert widget.widgets["cluster_type"].value == "ssh"
        assert widget.widgets["host"].value == "b.edu"

        widget.widgets["profile_dropdown"].value = "A"
        assert widget.widgets["cluster_type"].value == "slurm"
        assert widget.widgets["host"].value == "a.edu"

    def test_edits_survive_a_round_trip(self, widget):
        """The reported symptom: type something, switch away, come back, gone."""
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "edited.edu"
        widget.widgets["cpus"].value = "64"

        widget.widgets["profile_dropdown"].value = "B"
        widget.widgets["profile_dropdown"].value = "A"

        assert widget.widgets["host"].value == "edited.edu"
        assert widget.widgets["cpus"].value == "64"

    def test_edits_do_not_leak_into_the_other_profile(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "edited.edu"
        widget.widgets["profile_dropdown"].value = "B"

        assert widget.widgets["host"].value == "b.edu"

    def test_switching_updates_the_active_profile(self, widget):
        widget.widgets["profile_dropdown"].value = "B"
        assert widget.profile_manager.active_profile == "B"


def _on_disk(widget, name):
    """Profile ``name`` as a second process would read it right now."""
    return ProfileManager(str(widget.profile_manager.config_dir)).load_profile(name)


class TestEditingIsADraft:
    """Editing never writes to a profile; only Apply does.

    Every edit used to be written into the profile on the way out of it, so
    clicking a backend tile while looking at "Local (all CPUs)" and then
    choosing another profile turned that saved profile into a SLURM one.
    """

    def test_a_tile_click_and_a_profile_switch_leave_the_saved_profile_alone(
        self, widget
    ):
        widget.widgets["profile_dropdown"].value = "Local (all CPUs)"
        before = asdict(_on_disk(widget, "Local (all CPUs)"))

        widget.widgets["cluster_type"].value = "slurm"
        widget.widgets["host"].value = "oops.example.edu"
        widget.widgets["profile_dropdown"].value = "B"

        assert asdict(_on_disk(widget, "Local (all CPUs)")) == before
        in_memory = widget.profile_manager.load_profile("Local (all CPUs)")
        assert in_memory.cluster_type == "local"
        assert in_memory.cluster_host is None

    def test_the_draft_is_what_comes_back_not_the_saved_profile(self, widget):
        widget.widgets["profile_dropdown"].value = "Local (all CPUs)"
        widget.widgets["cluster_type"].value = "slurm"
        widget.widgets["host"].value = "draft.example.edu"

        widget.widgets["profile_dropdown"].value = "B"
        widget.widgets["profile_dropdown"].value = "Local (all CPUs)"

        assert widget.widgets["cluster_type"].value == "slurm"
        assert widget.widgets["host"].value == "draft.example.edu"
        assert widget.widgets["remote_section"].layout.display != "none"
        assert "Edited" in widget.widgets["profile_state"].value

    def test_a_draft_is_not_seen_by_a_second_widget(self, widget):
        """It lives in the widget, for the widget's life, and nowhere else."""
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "draft.example.edu"
        widget.widgets["profile_dropdown"].value = "B"

        other = ModernClustrixWidget()
        other.widgets["profile_dropdown"].value = "A"

        assert other.widgets["host"].value == "a.edu"

    def test_revert_is_only_offered_when_there_is_something_to_revert(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        revert = widget.widgets["revert_btn"]
        assert revert.disabled is True
        assert widget.widgets["profile_state"].value == ""

        widget.widgets["cpus"].value = "64"
        assert revert.disabled is False

        # A sets no core count, so its CPUs field is empty, and emptying it
        # again is the undo; a typed 4 would be a different setting.
        assert not default_cores_were_given(widget.profile_manager.load_profile("A"))
        widget.widgets["cpus"].value = ""
        assert revert.disabled is True, "undoing the edit by hand is not an edit"

    def test_revert_restores_the_profile_as_saved(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["cluster_type"].value = "huggingface"
        widget.widgets["host"].value = "edited.edu"
        widget.widgets["cpus"].value = "64"

        widget._on_revert_profile(widget.widgets["revert_btn"])

        assert widget.widgets["cluster_type"].value == "slurm"
        assert widget.widgets["host"].value == "a.edu"
        assert not default_cores_were_given(_on_disk(widget, "A"))
        assert widget.widgets["cpus"].value == "", "A sets no core count"
        assert widget.widgets["revert_btn"].disabled is True
        assert widget.widgets["profile_state"].value == ""

    def test_revert_also_forgets_a_draft_that_was_parked(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "edited.edu"
        widget.widgets["profile_dropdown"].value = "B"
        widget.widgets["profile_dropdown"].value = "A"
        assert widget.widgets["host"].value == "edited.edu"

        widget._on_revert_profile(widget.widgets["revert_btn"])
        widget.widgets["profile_dropdown"].value = "B"
        widget.widgets["profile_dropdown"].value = "A"

        assert widget.widgets["host"].value == "a.edu"

    def test_apply_is_what_saves_the_form_to_the_profile(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "applied.example.edu"
        widget.widgets["cpus"].value = "12"
        assert _on_disk(widget, "A").cluster_host == "a.edu"

        widget._on_apply_config(widget.widgets["apply_btn"])

        saved = _on_disk(widget, "A")
        assert saved.cluster_host == "applied.example.edu"
        assert saved.default_cores == 12
        assert widget.widgets["revert_btn"].disabled is True
        # And nothing else was written by the same press.
        assert _on_disk(widget, "B").cluster_host == "b.edu"

    def test_an_invalid_form_is_neither_applied_nor_saved(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = ""

        widget._on_apply_config(widget.widgets["apply_btn"])

        assert _on_disk(widget, "A").cluster_host == "a.edu"
        assert widget.widgets["revert_btn"].disabled is False

    def test_applying_one_profile_does_not_save_another_profiles_draft(self, widget):
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "draft-of-a.example.edu"
        widget.widgets["profile_dropdown"].value = "B"

        widget._on_apply_config(widget.widgets["apply_btn"])

        assert _on_disk(widget, "A").cluster_host == "a.edu"
        widget.widgets["profile_dropdown"].value = "A"
        assert widget.widgets["host"].value == "draft-of-a.example.edu"


class TestAddingAndRemoving:
    def test_add_clones_what_is_on_screen(self, widget):
        """Cloning the *stored* profile silently threw away every edit."""
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["cpus"].value = "99"
        widget.widgets["host"].value = "onscreen.edu"

        widget._on_add_profile(widget.widgets["add_profile_btn"])

        assert widget.widgets["cpus"].value == "99"
        assert widget.widgets["host"].value == "onscreen.edu"

    def test_add_leaves_the_original_as_it_was_saved(self, widget):
        """Duplicate saves what is on screen as the *new* profile.

        This used to assert that the original had absorbed the edit (99
        cores), because every edit was written into the profile being
        looked at. Editing no longer writes anywhere, so the original keeps
        what was saved and the copy alone carries the edit.
        """
        widget.widgets["profile_dropdown"].value = "A"
        saved = widget.profile_manager.load_profile("A").default_cores
        widget.widgets["cpus"].value = "99"
        before = widget.profile_manager.get_profile_names()

        widget._on_add_profile(widget.widgets["add_profile_btn"])

        names = widget.profile_manager.get_profile_names()
        (copy_name,) = set(names) - set(before)
        assert widget.profile_manager.load_profile(copy_name).default_cores == 99
        assert widget.profile_manager.load_profile("A").default_cores == saved != 99
        # ...and the original's unapplied edit went with the copy, not back
        # onto the original's form.
        widget.widgets["profile_dropdown"].value = "A"
        assert widget.widgets["cpus"].value == "", "A sets no core count"
        assert _on_disk(widget, "A").default_cores == saved
        assert _on_disk(widget, copy_name).default_cores == 99


class TestSaveAndLoad:
    def test_exporting_reports_where_the_file_went(self, widget, tmp_path):
        """A bare filename resolves under ~/.clustrix, so silence reads as
        'nothing happened'."""
        target = tmp_path / "profiles.yml"
        widget.widgets["config_filename"].value = str(target)

        widget._on_save_config(widget.widgets["save_btn"])

        assert target.exists() and target.stat().st_size > 0
        assert "exported" in widget.widgets["status_pill"].value

    def test_an_exported_file_reloads_into_a_fresh_widget(self, widget, tmp_path):
        # The user's own directory, listed as `clustrix trust-config-dir`
        # would list it. Not tmp_path itself: it contains $HOME, which may
        # not be listed.
        shared = tmp_path / "shared"
        shared.mkdir()
        if sys.platform == "win32":
            pytest.skip(
                "a listed directory is refused on Windows, "
                "where its permissions are not evaluated"
            )
        trust_config_dir(shared)
        target = shared / "profiles.yml"
        widget.widgets["config_filename"].value = str(target)
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "roundtrip.edu"
        # Export writes saved profiles, and Apply is what saves one.
        widget._on_apply_config(widget.widgets["apply_btn"])
        widget._on_save_config(widget.widgets["save_btn"])

        fresh = ModernClustrixWidget()
        fresh.widgets["config_filename"].value = str(target)
        fresh._on_load_config(fresh.widgets["load_btn"])

        assert {"A", "B"} <= set(fresh.profile_manager.get_profile_names())
        assert fresh.profile_manager.load_profile("A").cluster_host == "roundtrip.edu"
        assert "imported" in fresh.widgets["status_pill"].value

    def test_an_unapplied_edit_is_not_exported_and_the_user_is_told(
        self, widget, tmp_path, capsys
    ):
        """The file holds what is saved. Leaving the draft out silently would
        hand a colleague a profile the user believes they changed."""
        target = tmp_path / "profiles.yml"
        widget.widgets["config_filename"].value = str(target)
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "only-a-draft.edu"
        capsys.readouterr()

        widget._on_save_config(widget.widgets["save_btn"])

        told = capsys.readouterr().out
        text = target.read_text(encoding="utf-8")
        assert "only-a-draft.edu" not in text
        assert "a.edu" in text
        assert "Edits that have not been applied are not included." in told
        # The draft is still on screen afterwards.
        assert widget.widgets["host"].value == "only-a-draft.edu"

    def test_nothing_is_said_about_unapplied_edits_when_there_are_none(
        self, widget, tmp_path, capsys
    ):
        widget.widgets["config_filename"].value = str(tmp_path / "profiles.yml")
        capsys.readouterr()

        widget._on_save_config(widget.widgets["save_btn"])

        assert "not been applied" not in capsys.readouterr().out

    def test_importing_discards_drafts_of_the_profiles_it_replaced(
        self, widget, tmp_path
    ):
        """Import replaces every profile; a draft of a profile that no longer
        exists, laid over a new one of the same name, would be a third thing."""
        # The user's own directory, listed as `clustrix trust-config-dir`
        # would list it. Not tmp_path itself: it contains $HOME, which may
        # not be listed.
        shared = tmp_path / "shared"
        shared.mkdir()
        if sys.platform == "win32":
            pytest.skip(
                "a listed directory is refused on Windows, "
                "where its permissions are not evaluated"
            )
        trust_config_dir(shared)
        target = shared / "profiles.yml"
        widget.widgets["config_filename"].value = str(target)
        widget._on_save_config(widget.widgets["save_btn"])
        widget.widgets["profile_dropdown"].value = "A"
        widget.widgets["host"].value = "stale-draft.edu"
        widget.widgets["profile_dropdown"].value = "B"

        widget._on_load_config(widget.widgets["load_btn"])
        widget.widgets["profile_dropdown"].value = "A"

        assert widget.widgets["host"].value == "a.edu"

    def test_a_failed_import_says_so(self, widget, tmp_path):
        widget.widgets["config_filename"].value = str(tmp_path / "not-here.yml")
        widget._on_load_config(widget.widgets["load_btn"])
        assert "import failed" in widget.widgets["status_pill"].value


class TestTestJobButton:
    def test_it_works_for_the_default_cluster_type(self):
        """`local` is the default, and ClusterExecutor rejects it outright, so
        this button failed for every new user before they configured anything.
        """
        widget = ModernClustrixWidget()
        assert widget.widgets["cluster_type"].value == "local"

        widget._on_test_submit(widget.widgets["test_submit_btn"])

        assert "completed" in widget.widgets["status_pill"].value

    def test_every_offered_cluster_type_is_either_runnable_or_validated(self):
        """A type the button cannot handle must fail validation, not crash."""
        widget = ModernClustrixWidget()
        for _, cluster_type in widget.widgets["cluster_type"].options:
            widget.widgets["cluster_type"].value = cluster_type
            widget._update_ui_for_cluster_type()
            widget._on_test_submit(widget.widgets["test_submit_btn"])
            pill = widget.widgets["status_pill"].value
            assert any(
                word in pill for word in ("completed", "invalid", "failed")
            ), f"{cluster_type} left the pill saying {pill!r}"


class TestTheWidgetAgreesWithTheLibrary:
    """The widget used to only ever *write*, never read."""

    def test_it_opens_showing_the_live_configuration(self):
        """A session that already called configure() saw the widget contradict
        it, and Apply would then overwrite the real config with the defaults
        on screen."""
        import clustrix

        clustrix.configure(
            cluster_type="huggingface",
            hf_namespace="contextlab",
            hf_flavor="cpu-upgrade",
        )
        widget = ModernClustrixWidget()

        assert widget.widgets["cluster_type"].value == "huggingface"
        assert widget.widgets["hf_namespace"].value == "contextlab"
        assert widget.widgets["hf_flavor"].value == "cpu-upgrade"

    def test_the_live_configuration_appears_as_its_own_profile(self):
        """It must not silently overwrite one of the templates."""
        import clustrix

        clustrix.configure(cluster_type="slurm", cluster_host="live.example.edu")
        widget = ModernClustrixWidget()

        assert widget.widgets["profile_dropdown"].value == "Current configuration"
        assert "Local (all CPUs)" in widget.profile_manager.get_profile_names()

    def test_the_displayed_values_match_the_selected_profile(self):
        """Fresh widgets showed 16GB while the profile held 16.25GB."""
        widget = ModernClustrixWidget()
        name = widget.widgets["profile_dropdown"].value
        stored = widget.profile_manager.load_profile(name)

        assert widget.widgets["ram"].value == stored.default_memory
        # The default profile leaves default_cores unset, which the CPUs
        # field shows as empty, not as the 4 an unset value equals.
        assert not default_cores_were_given(stored)
        assert widget.widgets["cpus"].value == ""
        widget.widgets["profile_dropdown"].value = "SLURM cluster"
        stored = widget.profile_manager.load_profile("SLURM cluster")
        assert widget.widgets["cpus"].value == str(stored.default_cores) == "8"

    def test_apply_replaces_rather_than_merges(self):
        """Applying ssh then local left cluster_host pointing at the old host."""
        import clustrix

        widget = ModernClustrixWidget()
        widget.widgets["cluster_type"].value = "ssh"
        widget._update_ui_for_cluster_type()
        widget.widgets["host"].value = "login.example.edu"
        widget.widgets["username"].value = "alice"
        widget._on_apply_config(widget.widgets["apply_btn"])
        assert clustrix.get_config().cluster_host == "login.example.edu"

        widget.widgets["cluster_type"].value = "local"
        widget._update_ui_for_cluster_type()
        widget._on_apply_config(widget.widgets["apply_btn"])

        assert clustrix.get_config().cluster_type == "local"
        assert not clustrix.get_config().cluster_host
        assert not clustrix.get_config().username


class TestBackendSettingsSurviveSwitching:
    """Switching profiles used to overwrite each one with the previous screen."""

    def _widget_with(self, extra):
        widget = ModernClustrixWidget()
        for name, config in extra.items():
            widget.profile_manager.save_profile(name, config)
        widget._update_profile_dropdown()
        return widget

    def test_huggingface_and_ssh_settings_are_not_cross_contaminated(self):
        widget = self._widget_with(
            {
                "MyHF": ClusterConfig(
                    cluster_type="huggingface",
                    hf_namespace="contextlab",
                    hf_flavor="cpu-upgrade",
                ),
                "MySSH": ClusterConfig(
                    cluster_type="ssh",
                    cluster_host="gpu.example.edu",
                    username="researcher",
                ),
            }
        )
        dropdown = widget.widgets["profile_dropdown"]
        for name in ["MyHF", "MySSH", "MyHF", "MySSH"]:
            dropdown.value = name

        hf = widget.profile_manager.load_profile("MyHF")
        ssh = widget.profile_manager.load_profile("MySSH")
        assert (hf.hf_namespace, hf.hf_flavor) == ("contextlab", "cpu-upgrade")
        assert (ssh.cluster_host, ssh.username) == ("gpu.example.edu", "researcher")

    def test_the_remote_work_directory_survives(self):
        widget = self._widget_with(
            {
                "Scratch": ClusterConfig(
                    cluster_type="slurm",
                    cluster_host="a.edu",
                    remote_work_dir="/scratch/alice/clustrix",
                ),
                "Other": ClusterConfig(cluster_type="local"),
            }
        )
        dropdown = widget.widgets["profile_dropdown"]
        dropdown.value = "Scratch"
        dropdown.value = "Other"
        dropdown.value = "Scratch"

        assert widget.widgets["home_dir"].value == "/scratch/alice/clustrix"

    def test_a_password_reaches_the_configuration(self):
        """Test connect passed the password explicitly and succeeded, while the
        job itself authenticated from config.password and failed."""
        widget = ModernClustrixWidget()
        widget.widgets["cluster_type"].value = "slurm"
        widget._update_ui_for_cluster_type()
        widget.widgets["host"].value = "a.edu"
        widget.widgets["username"].value = "alice"
        widget.widgets["password"].value = "s3cret"

        assert widget._get_config_from_widgets().password == "s3cret"

    def test_unticking_clone_environment_has_an_effect(self):
        widget = ModernClustrixWidget()
        widget.widgets["clone_env"].value = False

        assert widget._get_config_from_widgets().replicate_local_environment is False


class TestProfilesSurviveARestart:
    def test_a_saved_profile_is_there_next_session(self, tmp_path):
        """Profiles were re-seeded from the built-ins on every kernel start."""
        from clustrix.profile_manager import ProfileManager as PM

        first = PM(config_dir=str(tmp_path / "store"))
        first.save_profile(
            "Mine", ClusterConfig(cluster_type="slurm", default_cores=64)
        )
        first.set_active_profile("Mine")

        second = PM(config_dir=str(tmp_path / "store"))
        assert second.active_profile == "Mine"
        assert second.load_profile("Mine").default_cores == 64


class TestTheConfigFilePicker:
    def test_it_offers_files_rather_than_requiring_a_guess(self, tmp_path):
        widget = ModernClustrixWidget()
        assert isinstance(widget.widgets["config_filename"].options, (list, tuple))
        assert widget.widgets["config_filename"].value == "profiles.yml"

    def test_it_does_not_offer_unrelated_yaml(self, tmp_path, monkeypatch):
        """A working tree is full of YAML that has nothing to do with clustrix."""
        (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
        (tmp_path / "profiles.yml").write_text(
            "active_profile: A\nprofiles:\n  A:\n    cluster_type: local\n"
        )
        monkeypatch.chdir(tmp_path)

        widget = ModernClustrixWidget()
        offered = " ".join(widget._discover_config_files())

        assert "pre-commit" not in offered


class TestApplyTouchesOnlyWhatItOwns:
    """Apply has been wrong in both directions."""

    UNMANAGED = {
        "cluster_packages": ["networkx"],
        "excluded_packages": ["appnope"],
        "venv_setup_timeout": 2400,  # not the default (1800), or this proves nothing
        "job_poll_interval": 5,
    }

    def _configured_widget(self):
        import clustrix

        clustrix.configure(cluster_type="local", **self.UNMANAGED)
        return ModernClustrixWidget()

    def test_settings_with_no_control_survive(self):
        """Replacing the config wholesale discarded everything the widget has
        no field for -- all of it only settable from code."""
        import clustrix

        widget = self._configured_widget()
        widget._on_apply_config(widget.widgets["apply_btn"])

        live = clustrix.get_config()
        for field, value in self.UNMANAGED.items():
            assert getattr(live, field) == value, field

    def test_fields_from_a_previous_apply_do_not_linger(self):
        """Merging non-None values left the old cluster_host behind."""
        import clustrix

        widget = self._configured_widget()
        widget.widgets["cluster_type"].value = "ssh"
        widget._update_ui_for_cluster_type()
        widget.widgets["host"].value = "login.example.edu"
        widget.widgets["username"].value = "alice"
        widget._on_apply_config(widget.widgets["apply_btn"])

        widget.widgets["cluster_type"].value = "local"
        widget._update_ui_for_cluster_type()
        widget._on_apply_config(widget.widgets["apply_btn"])

        assert not clustrix.get_config().cluster_host
        assert not clustrix.get_config().username

    def test_the_managed_list_matches_what_the_widget_actually_sets(self):
        """The two must not drift: a field collected but not listed would
        never be reset, and a field listed but not collected would be wiped."""
        from clustrix.modern_notebook_widget import WIDGET_MANAGED_FIELDS

        widget = ModernClustrixWidget()
        produced = set()
        for _, cluster_type in widget.widgets["cluster_type"].options:
            widget.widgets["cluster_type"].value = cluster_type
            widget._update_ui_for_cluster_type()
            produced |= set(widget._config_data_from_widgets())

        assert produced == set(WIDGET_MANAGED_FIELDS)

    def test_every_managed_field_is_a_real_config_field(self):
        from dataclasses import fields as dataclass_fields

        from clustrix.modern_notebook_widget import WIDGET_MANAGED_FIELDS

        known = {f.name for f in dataclass_fields(ClusterConfig)}
        assert set(WIDGET_MANAGED_FIELDS) <= known


class TestOpeningTheWidgetIsSafe:
    """Constructing the widget scans directories and touches the store."""

    def test_a_broken_symlink_in_the_working_directory(self, tmp_path, monkeypatch):
        """Sorting by mtime outside the try raised before the widget opened."""
        (tmp_path / "broken.yml").symlink_to(tmp_path / "nonexistent")
        monkeypatch.chdir(tmp_path)

        assert ModernClustrixWidget() is not None

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX-only")
    def test_a_fifo_named_like_a_config_file(self, tmp_path, monkeypatch):
        """The size check passed and open() then blocked forever, with no
        writer, so the constructor never returned."""
        os.mkfifo(tmp_path / "pipe.yml")
        monkeypatch.chdir(tmp_path)

        assert ModernClustrixWidget() is not None

    def test_it_does_not_overwrite_a_saved_current_configuration(self, tmp_path):
        """That profile holds settings the live config does not, and losing
        them to merely opening the widget is the worst kind of surprise.

        The marker used to be ``hf_token``. It cannot be any more:
        ``ProfileManager.save_to_file`` now drops credential-bearing fields
        on the way to disk, deliberately and with no opt-in, because
        ``_persist()`` fires from seven mutators and nobody asked for a
        password to be written out world-readable in plaintext. A token
        therefore no longer survives a restart *by design*, which is
        asserted directly below rather than left implicit here.
        ``hf_namespace`` was the marker after that, until an untrusted
        store -- and ``PM(config_dir=...)`` is one -- stopped being allowed
        to choose the HuggingFace account (finding S1). ``hf_job_timeout``
        is the same shape of setting without choosing anybody's account, so
        it still pins what this test is actually about: opening the widget
        must not clobber a saved profile.
        """
        import clustrix
        from clustrix.profile_manager import ProfileManager as PM

        store = str(tmp_path / "store")
        first = PM(config_dir=store)
        first.save_profile(
            "Current configuration",
            ClusterConfig(cluster_type="huggingface", hf_job_timeout="45m"),
        )

        clustrix.configure(cluster_type="local", default_cores=4)
        ModernClustrixWidget(profile_manager=PM(config_dir=store))

        reopened = PM(config_dir=store).load_profile("Current configuration")
        assert reopened.hf_job_timeout == "45m"
        assert reopened.cluster_type == "huggingface"

    def test_a_token_lives_for_the_session_but_never_reaches_disk(self, tmp_path):
        """The deliberate consequence of the rule above, pinned both ways.

        Dropping the secret would be a silent surprise if the token stopped
        working immediately, so this checks the trade is what was intended:
        usable for the whole session, absent from the file.
        """
        from clustrix.profile_manager import ProfileManager as PM

        store = tmp_path / "store"
        manager = PM(config_dir=str(store))
        manager.save_profile(
            "Current configuration",
            ClusterConfig(cluster_type="huggingface", hf_token="MYTOKEN"),
        )

        assert manager.load_profile("Current configuration").hf_token == "MYTOKEN"

        on_disk = (store / PM.STORE_FILENAME).read_text(encoding="utf-8")
        assert "MYTOKEN" not in on_disk
        assert (
            PM(config_dir=str(store)).load_profile("Current configuration").hf_token
            is None
        )


class TestTheStoreSurvivesBadInput:
    def test_a_corrupt_profile_costs_only_itself(self, tmp_path):
        """Clearing then repopulating meant one bad entry left a partial set
        with the templates gone and active_profile naming nothing.

        This used to assert the opposite extreme -- that one bad entry made
        the manager discard the whole store and show only the built-ins.
        That was the first half of a data-loss bug (the next save then wrote
        the built-ins over the store), so the assertion is corrected rather
        than kept: the readable profile loads, the unreadable one is named,
        and tests/unit/test_profile_store_is_never_overwritten_unread.py
        covers what happens to the file.
        """
        import warnings

        from clustrix.profile_manager import ProfileManager as PM

        store = tmp_path / "store"
        store.mkdir()
        (store / "profiles.yml").write_text(
            "active_profile: A\nprofiles:\n  A: {cluster_type: ssh}\n  B: {nope: 1}\n"
        )

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            manager = PM(config_dir=str(store))

        assert manager.get_profile_names() == ["A"]
        assert manager.active_profile in manager.get_profile_names()
        assert any(
            "B" in str(w.message) and "nope" in str(w.message) for w in caught
        ), "a profile that could not be read should be named"

    def test_active_profile_always_names_something_that_exists(self, tmp_path):
        from clustrix.profile_manager import ProfileManager as PM

        store = tmp_path / "store"
        store.mkdir()
        (store / "profiles.yml").write_text(
            "active_profile: Gone\nprofiles:\n  A: {cluster_type: ssh}\n"
        )

        manager = PM(config_dir=str(store))
        assert manager.get_active_profile() is not None

    def test_an_unwritable_config_directory_does_not_stop_the_widget(self, tmp_path):
        import warnings

        from clustrix.profile_manager import ProfileManager as PM

        blocked = tmp_path / "blocked"
        blocked.write_text("not a directory")

        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            manager = PM(config_dir=str(blocked / "profiles"))

        assert manager.get_profile_names()

    def test_a_cloned_profile_survives_a_restart(self, tmp_path):
        """The + button's output was held in memory only."""
        from clustrix.profile_manager import ProfileManager as PM

        store = str(tmp_path / "store")
        widget = ModernClustrixWidget(profile_manager=PM(config_dir=store))
        widget._on_add_profile(widget.widgets["add_profile_btn"])
        clone = widget.widgets["profile_dropdown"].value

        assert clone in PM(config_dir=store).get_profile_names()


class TestPasswordAuthenticationIsReachable:
    def test_no_placeholder_key_file_is_written(self):
        """`~/.ssh/id_rsa` was pre-filled as a real value, and the connection
        code tries key_file first, so a typed password was never used."""
        import clustrix

        widget = ModernClustrixWidget()
        widget.widgets["cluster_type"].value = "ssh"
        widget._update_ui_for_cluster_type()
        widget.widgets["host"].value = "a.edu"
        widget.widgets["username"].value = "alice"
        widget.widgets["password"].value = "s3cret"

        widget._on_apply_config(widget.widgets["apply_btn"])

        assert clustrix.get_config().key_file is None
        assert clustrix.get_config().password == "s3cret"


class TestGlancingAtAnotherBackend:
    def test_it_does_not_erase_the_profile_being_left(self, tmp_path):
        """Collection was gated on the current cluster type, so flipping the
        menu before switching profiles dropped the remote settings.

        The store is the clustrix configuration directory: a store anywhere
        else is an untrusted source, which may not set ``remote_work_dir``
        (``WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``), so this used
        to pass a ``tmp_path`` store and now names the trusted one.
        """
        from clustrix.config import get_config_dir
        from clustrix.profile_manager import ProfileManager as PM

        store = str(get_config_dir())

        manager = PM(config_dir=store)
        manager.save_profile(
            "myssh",
            ClusterConfig(
                cluster_type="ssh",
                cluster_host="h.edu",
                username="bob",
                remote_work_dir="/scratch/bob",
            ),
        )
        manager.save_profile("other", ClusterConfig(cluster_type="local"))
        widget = ModernClustrixWidget(profile_manager=manager)

        widget.widgets["profile_dropdown"].value = "myssh"
        widget.widgets["cluster_type"].value = "local"
        widget._update_ui_for_cluster_type()
        # Applied, not merely glanced at: only Apply writes to a profile now,
        # so without it this would hold whatever the form collected.
        widget._on_apply_config(widget.widgets["apply_btn"])
        widget.widgets["profile_dropdown"].value = "other"

        kept = PM(config_dir=store).load_profile("myssh")
        assert kept.cluster_type == "local"
        # The host is the one setting a local profile cannot hold: a local
        # configuration that names a host is refused.
        assert (kept.cluster_host, kept.username) == (None, "bob")
        assert kept.remote_work_dir == "/scratch/bob"

    def test_apply_does_not_send_a_local_job_to_a_cluster(self):
        """_choose_execution_mode routes on cluster_host, so a leftover host
        would make a 'local' configuration run remotely."""
        import clustrix

        widget = ModernClustrixWidget()
        widget.widgets["cluster_type"].value = "ssh"
        widget._update_ui_for_cluster_type()
        widget.widgets["host"].value = "login.example.edu"
        widget.widgets["username"].value = "alice"
        widget._on_apply_config(widget.widgets["apply_btn"])

        widget.widgets["cluster_type"].value = "local"
        widget._update_ui_for_cluster_type()
        widget._on_apply_config(widget.widgets["apply_btn"])

        assert not clustrix.get_config().cluster_host


def test_the_huggingface_templates_install_only_what_is_imported():
    """And no other built-in profile does."""
    built_in = ProfileManager.BUILTIN_PROFILES
    form = ModernClustrixWidget()
    for name in built_in:
        form.widgets["profile_dropdown"].value = name
        assert form.widgets["clone_env"].value is (not name.startswith("HuggingFace"))


def test_a_huggingface_profile_saved_before_keeps_what_it_had():
    name = "HuggingFace Jobs (CPU)"
    # Every earlier version wrote the setting into the file, as ``true``.
    ProfileManager().save_profile(
        name,
        ClusterConfig(cluster_type="huggingface", replicate_local_environment=True),
    )
    form = ModernClustrixWidget()
    form.widgets["profile_dropdown"].value = name
    assert form.widgets["clone_env"].value is True
