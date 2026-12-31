"""The notebook configuration widget, driven the way a user drives it.

Nothing here is mocked. The widget is a real ``ModernClustrixWidget`` built
from real ipywidgets controls (which need no browser to construct), its
buttons are pressed by calling the handlers they are wired to, profiles live
in a real temporary ``~/.clustrix``, local jobs really run, and everything
that says "connected" connected to a real SSH server on loopback
(``tests/ssh_server.py``).

What is *not* here, because it already has a home:

* profile switching, the Load menu's discovery, persistence across a restart
  -- ``tests/unit/test_widget_profiles.py``
* every validation rule -- ``tests/unit/test_widget_validation.py``
* what Apply resets and what it leaves alone -- ``tests/unit/test_widget_apply.py``
* rename refusals -- ``tests/unit/test_widget_rename_never_destroys_a_profile.py``
* secrets and saved files -- ``tests/unit/test_widget_save_is_not_a_credential_store.py``
* an unknown host key -- ``tests/unit/test_widget_trusts_a_host_only_when_asked.py``
"""

import os
import pathlib
import platform
import shutil
import socket
import warnings
from dataclasses import asdict

import pytest

pytest.importorskip("ipywidgets")

import ipywidgets  # noqa: E402

import clustrix  # noqa: E402
from clustrix import cluster, configure, get_config  # noqa: E402
from clustrix.config import SUPPORTED_CLUSTER_TYPES, ClusterConfig  # noqa: E402
from clustrix.modern_notebook_widget import (  # noqa: E402
    FORM_CONTROLS,
    WIDGET_MANAGED_FIELDS,
    ModernClustrixWidget,
    ENVIRONMENT_LINE_REMOVED,
    ENVIRONMENT_MASK,
    PLAIN_ENVIRONMENT_LABEL,
    SECRET_ENVIRONMENT_LABEL,
    _environment_problems,
    _merge_environment_edit,
    create_modern_cluster_widget,
    configurator,
)
from clustrix.widget_style import STYLESHEET  # noqa: E402
from tests.ssh_server import LocalSSHServer  # noqa: E402
from tests.widget_console import applied, pill, press  # noqa: E402

#: Assembled from parts so no credential-shaped literal sits in the source
#: (scripts/check_for_secrets.py flags the shape, rightly).
PASSWORD = "-".join(["the", "right", "passphrase"])
TYPED_PASSWORD = "-".join(["typed", "this", "session"])

BUTTONS = {
    "add_profile_btn": "_on_add_profile",
    "revert_btn": "_on_revert_profile",
    "remove_profile_btn": "_on_remove_profile",
    "save_btn": "_on_save_config",
    "load_btn": "_on_load_config",
    "advanced_toggle": "_on_toggle_advanced",
    "auto_setup_ssh": "_on_auto_setup_ssh",
    "test_connect_btn": "_on_test_connect",
    "test_submit_btn": "_on_test_submit",
    "apply_btn": "_on_apply_config",
    "trust_host_btn": "_on_trust_host",
}


def _click(widget, key, capsys):
    """Press button ``key``; return what the console then showed."""
    handler = getattr(widget, BUTTONS[key])
    return press(lambda: handler(widget.widgets[key]), widget.widgets["output"], capsys)


def _in_layout(container):
    """Every widget reachable from ``container``, by identity."""
    found = {id(container)}
    for child in getattr(container, "children", ()):
        found |= _in_layout(child)
    return found


# --------------------------------------------------------------------------
# The form
# --------------------------------------------------------------------------


class TestTheForm:
    def test_every_named_control_is_on_the_page(self):
        """A control that is created but never laid out is a setting the user
        cannot reach, and nothing else would notice."""
        widget = ModernClustrixWidget()
        on_page = _in_layout(widget.get_widget())

        expected = set(FORM_CONTROLS) | set(BUTTONS)
        expected |= {"profile_dropdown", "profile_name", "config_filename"}
        expected |= {"refresh_keys", "status_pill", "applied_pill", "in_use"}
        expected |= {"output", "backend_hint", "profile_state"}
        expected |= {"remote_section", "hf_section", "advanced_section"}
        expected |= {"resources_row"}

        assert expected <= set(widget.widgets), expected - set(widget.widgets)
        missing = sorted(
            k for k in widget.widgets if id(widget.widgets[k]) not in on_page
        )
        assert missing == [], f"created but not in the layout: {missing}"

    def test_every_button_is_wired_to_its_handler(self):
        """Pressing the real button must reach the real handler. ``click()``
        is ipywidgets' own entry point for a press."""
        widget = ModernClustrixWidget()
        section = widget.widgets["advanced_section"]
        assert section.layout.display == "none"

        widget.widgets["advanced_toggle"].click()

        assert section.layout.display is None
        assert widget.widgets["advanced_toggle"].description == "Hide advanced settings"
        widget.widgets["advanced_toggle"].click()
        assert section.layout.display == "none"
        assert widget.widgets["advanced_toggle"].description == "Advanced settings"

        widget.widgets["apply_btn"].click()
        assert pill(widget) == "applied"
        assert applied(widget) == "in use"
        for key in BUTTONS:
            assert widget.widgets[key]._click_handlers.callbacks, f"{key} does nothing"

    def test_the_backend_selector_offers_exactly_the_supported_backends(self):
        widget = ModernClustrixWidget()
        selector = widget.widgets["cluster_type"]

        assert [value for _, value in selector.options] == list(SUPPORTED_CLUSTER_TYPES)
        # A (label, value) pair per backend: the value is what is configured.
        selector.label = "Hugging Face"
        assert selector.value == "huggingface"

    @pytest.mark.parametrize("backend", SUPPORTED_CLUSTER_TYPES)
    def test_choosing_a_backend_says_what_it_means(self, backend):
        widget = ModernClustrixWidget()
        hints = set()
        for other in SUPPORTED_CLUSTER_TYPES:
            widget.widgets["cluster_type"].value = other
            hints.add(widget.widgets["backend_hint"].value)

        widget.widgets["cluster_type"].value = backend

        assert widget.widgets["backend_hint"].value
        assert len(hints) == len(SUPPORTED_CLUSTER_TYPES), "two backends share a hint"

    def test_the_container_carries_its_own_stylesheet(self):
        """The CSS travels inside the widget, so it arrives wherever the
        widget is displayed -- not in whichever cell constructed it."""
        container = ModernClustrixWidget().get_widget()

        assert "clustrix-widget" in container._dom_classes
        first = container.children[0]
        assert isinstance(first, ipywidgets.HTML)
        assert first.value == STYLESHEET
        assert "<style>" in STYLESHEET and ".clustrix-widget" in STYLESHEET

    def test_get_widget_returns_the_same_single_container(self):
        widget = ModernClustrixWidget()

        assert widget.get_widget() is widget.get_widget()
        assert isinstance(create_modern_cluster_widget(), ipywidgets.VBox)

    def test_displaying_returns_nothing(self):
        """Returning the container made a cell ending in this call show the
        widget twice: once from display(), once as the cell's result."""
        assert configurator() is None

    def test_the_old_name_is_gone(self):
        assert not hasattr(clustrix, "show_widget")
        assert "show_widget" not in clustrix.__all__

    def test_displaying_the_widget_object_returns_nothing(self):
        assert ModernClustrixWidget().display() is None

    def test_an_unknown_status_state_is_refused(self):
        widget = ModernClustrixWidget()

        with pytest.raises(ValueError, match="Unknown status state"):
            widget.set_status("purple", "anything")

    def test_status_text_is_escaped(self):
        """Status text can carry a hostname or an error from elsewhere."""
        widget = ModernClustrixWidget()

        widget.set_status("error", "<script>alert(1)</script>")

        assert "<script>" not in widget.widgets["status_pill"].value
        assert pill(widget) == "&lt;script&gt;alert(1)&lt;/script&gt;"


# --------------------------------------------------------------------------
# Form <-> configuration
# --------------------------------------------------------------------------

#: One fully populated configuration per backend. Every field the widget
#: manages is set to something that is not its default, so a control that is
#: read but never written (or the reverse) changes the round trip.
EVERYTHING_SET = dict(
    default_cores=12,
    default_memory="48GB",
    default_time="03:30:00",
    cluster_host="login.example.edu",
    cluster_port=2222,
    username="researcher",
    password=TYPED_PASSWORD,
    key_file="~/.ssh/id_ed25519_hpc",
    password_env_var="HPC_PASSWORD",
    use_env_password=True,
    remote_work_dir="/scratch/researcher/clustrix",
    hf_namespace="contextlab",
    hf_resource_group_id="0123456789abcdef01234567",
    hf_flavor="t4-small",
    hf_token="typed-token",
    hf_allow_gpu_flavors=True,
    replicate_local_environment=False,
    default_partition="gpu-long",
    hf_job_timeout="45m",
    cleanup_on_success=False,
    plain_environment_variables=["MKL_NUM_THREADS=2", "MODE=fast run"],
    environment_variables={"OMP_NUM_THREADS": "4", "URL": "a=b=c"},
    module_loads=["python/3.11", "cuda/12.1"],
    cluster_packages=["numpy >= 2", {"package": "torch", "pip_args": ["-U"]}],
    pre_execution_commands=["source /etc/profile", "ulimit -n 4096"],
)


def _managed(config):
    return {name: getattr(config, name) for name in sorted(WIDGET_MANAGED_FIELDS)}


def _everything_set_for(backend):
    """``EVERYTHING_SET``, less the host for ``local``: a local configuration
    that names a host is refused, since the host would be ignored."""
    if backend == "local":
        return {**EVERYTHING_SET, "cluster_host": None}
    return EVERYTHING_SET


def test_a_local_form_keeps_the_host_on_screen_and_out_of_the_profile():
    """Glancing at ``local`` must not erase the host typed for ssh; saving
    a local profile must not carry it, or the profile could not be built."""
    widget = ModernClustrixWidget()
    widget._load_config_to_widgets(ClusterConfig(cluster_type="ssh", **EVERYTHING_SET))

    widget.widgets["cluster_type"].value = "local"

    assert widget.widgets["host"].value == EVERYTHING_SET["cluster_host"]
    saved = widget._get_config_from_widgets()
    assert (saved.cluster_type, saved.cluster_host) == ("local", None)
    assert saved.username == EVERYTHING_SET["username"]


class TestFormAndConfigurationAgree:
    def test_the_fixture_sets_every_managed_field_away_from_its_default(self):
        """Or the round trip below would pass on fields it never exercised."""
        assert set(EVERYTHING_SET) | {"cluster_type"} == set(WIDGET_MANAGED_FIELDS)
        defaults = ClusterConfig()
        unchanged = [k for k, v in EVERYTHING_SET.items() if getattr(defaults, k) == v]
        assert unchanged == []

    @pytest.mark.parametrize("backend", SUPPORTED_CLUSTER_TYPES)
    def test_a_configuration_round_trips_through_the_controls(self, backend):
        """Shown, then read back: nothing lost, whichever backend is chosen.

        Every backend keeps every field it can hold, on purpose: the form
        holds the selected *profile*, and glancing at another backend must
        not erase the host from the one being edited. A local configuration
        cannot hold a host
        (``test_a_local_form_keeps_the_host_on_screen_and_out_of_the_profile``).
        """
        config = ClusterConfig(cluster_type=backend, **_everything_set_for(backend))
        widget = ModernClustrixWidget()

        widget._load_config_to_widgets(config)

        assert widget.widgets["cluster_type"].value == backend
        assert _managed(widget._get_config_from_widgets()) == _managed(config)
        assert set(widget._config_data_from_widgets()) == set(WIDGET_MANAGED_FIELDS)

    @pytest.mark.parametrize("backend", SUPPORTED_CLUSTER_TYPES)
    def test_what_a_job_would_use_drops_the_other_backends_settings(self, backend):
        """The profile keeps everything; the configuration a test or a job
        starts from carries only what the chosen backend uses."""
        widget = ModernClustrixWidget()
        widget._load_config_to_widgets(
            ClusterConfig(cluster_type=backend, **_everything_set_for(backend))
        )

        used = widget._config_for_backend()

        uses_ssh = backend in ("ssh", "slurm")
        assert (used.cluster_host == "login.example.edu") is uses_ssh
        assert (used.password == TYPED_PASSWORD) is uses_ssh
        assert (used.key_file == "~/.ssh/id_ed25519_hpc") is uses_ssh
        assert (used.hf_token == "typed-token") is (backend == "huggingface")
        assert (used.hf_namespace == "contextlab") is (backend == "huggingface")
        assert (used.hf_job_timeout == "45m") is (backend == "huggingface")
        assert (used.default_partition == "gpu-long") is (backend == "slurm")
        assert used.cleanup_on_success is False
        # Settings every backend uses are never dropped.
        assert used.default_cores == 12
        assert used.module_loads == ["python/3.11", "cuda/12.1"]

    def test_showing_a_default_configuration_blanks_what_the_last_one_set(self):
        """Loading must reset a control the incoming configuration leaves
        unset, or one profile's values migrate into the next."""
        widget = ModernClustrixWidget()
        widget._load_config_to_widgets(
            ClusterConfig(cluster_type="slurm", **EVERYTHING_SET)
        )

        widget._load_config_to_widgets(ClusterConfig())

        shown = _managed(widget._get_config_from_widgets())
        expected = _managed(ClusterConfig())
        # A dropdown has to show something: an unset flavor is displayed as
        # the cheapest one, but read back as unset. Reading it back as
        # "cpu-basic" (what this test used to assert) made Apply write a
        # setting into a profile that never made it, so re-importing that
        # profile's file could not tell it apart from one edited by hand.
        assert expected["hf_flavor"] is None
        assert widget.widgets["hf_flavor"].value == "cpu-basic"
        assert shown == expected
        for key in (
            "host",
            "username",
            "password",
            "hf_token",
            "plain_env_vars",
            "env_vars",
            "modules",
            "partition",
            "hf_timeout",
        ):
            assert widget.widgets[key].value == "", key
        assert widget.widgets["cleanup"].value is True


class TestEnvironmentVariables:
    def test_one_per_line_and_only_the_first_equals_splits(self):
        variables, notes = _merge_environment_edit(
            "OMP_NUM_THREADS=4\n\n  PADDED = kept as typed \nURL=postgres://h/db?a=b\n"
            "EMPTY=\n_UNDERSCORE1=x",
            {},
        )

        assert notes == [] and _environment_problems(variables) == []
        assert variables == {
            "OMP_NUM_THREADS": "4",
            "PADDED": " kept as typed",
            "URL": "postgres://h/db?a=b",
            "EMPTY": "",
            "_UNDERSCORE1": "x",
        }

    @pytest.mark.parametrize(
        "line,named",
        [
            ("NO_EQUALS", "NO_EQUALS has no value"),
            ("=value", "name ''"),
            ("1STARTS_WITH_DIGIT=x", "name '1STARTS_WITH_DIGIT'"),
            ("HAS-DASH=x", "name 'HAS-DASH'"),
            ("HAS SPACE=x", "name 'HAS SPACE'"),
        ],
    )
    def test_a_line_that_is_not_key_equals_value_is_named(self, line, named):
        widget = ModernClustrixWidget()
        widget.widgets["env_vars"].value = f"GOOD=1\n{line}\nALSO=2"

        (problem,) = [text for key, text in widget._validation_problems()]

        assert named in problem
        assert widget._config_data_from_widgets()["environment_variables"] == {
            "GOOD": "1",
            "ALSO": "2",
        }, "a typo cost the valid lines"

    def test_a_malformed_line_is_reported_and_blocks_apply(self, capsys):
        widget = ModernClustrixWidget()
        widget.widgets["env_vars"].value = "GOOD=1\nexport BAD=2"
        before = dict(get_config().environment_variables)

        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "invalid"
        assert "Cannot apply this configuration" in told
        assert "'export BAD'" in told and "BAD=2" not in told
        assert "NAME=value" in told
        assert (
            get_config().environment_variables == before
        ), "an invalid form was applied anyway"

    def test_a_malformed_line_blocks_the_test_buttons_too(self, capsys):
        widget = ModernClustrixWidget()
        widget.widgets["env_vars"].value = "not a variable=1"

        told = _click(widget, "test_submit_btn", capsys)

        assert pill(widget) == "invalid"
        assert "Cannot run a job with this configuration" in told
        assert "Test job succeeded" not in told

    def test_fixing_the_line_unblocks_apply(self, capsys):
        widget = ModernClustrixWidget()
        widget.widgets["env_vars"].value = "export BAD=2"
        _click(widget, "apply_btn", capsys)

        widget.widgets["env_vars"].value = "GOOD=2\nPATH_EXTRA=/opt/bin"
        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "applied"
        assert "Applied." in told
        assert get_config().environment_variables == {
            "GOOD": "2",
            "PATH_EXTRA": "/opt/bin",
        }


class TestPlainEnvironmentVariables:
    """The field beside the masked one: shown as typed, saved with the
    profile. ``OMP_NUM_THREADS=4`` used to read back as
    ``OMP_NUM_THREADS=\u2022\u2022\u2022\u2022`` because there was only the
    masked field to put it in. Setting ``value`` is what the browser does
    when the field is left."""

    TYPED = "OMP_NUM_THREADS=4\nMODE=fast run"
    LINES = ["OMP_NUM_THREADS=4", "MODE=fast run"]
    HIDDEN = "clustrix-sentinel-typed-into-the-other-variables-field"

    def _store_text(self, widget):
        """Every byte under the configuration directory, as text."""
        root = pathlib.Path(widget.profile_manager.config_dir)
        files = [path for path in root.rglob("*") if path.is_file()]
        assert files, "nothing was written at all"
        return "\n".join(path.read_text(errors="replace") for path in files)

    def test_the_two_fields_are_told_apart_by_label_and_by_a_line_of_help(self):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        shown = _in_layout(widget.get_widget())

        assert controls["plain_env_vars"].description == PLAIN_ENVIRONMENT_LABEL
        assert controls["env_vars"].description == SECRET_ENVIRONMENT_LABEL
        assert PLAIN_ENVIRONMENT_LABEL != SECRET_ENVIRONMENT_LABEL
        assert "secret" in SECRET_ENVIRONMENT_LABEL.lower()
        assert "secret" not in PLAIN_ENVIRONMENT_LABEL.lower()
        plain_help = controls["plain_env_hint"].value.lower()
        secret_help = controls["env_hint"].value.lower()
        assert "saved" in plain_help and "profile" in plain_help
        assert "shown" in plain_help and "nothing secret" in plain_help
        assert "never saved" in secret_help and "masked" in secret_help
        for key in ("plain_env_vars", "plain_env_hint", "env_vars", "env_hint"):
            assert id(controls[key]) in shown, f"{key} is not on screen"
        assert "cx-pair" in controls["environment_row"]._dom_classes
        assert ".cx-pair" in STYLESHEET and ".cx-stack" in STYLESHEET

    def test_what_is_typed_is_shown_back_exactly_and_never_masked(self):
        widget = ModernClustrixWidget()
        field = widget.widgets["plain_env_vars"]

        field.value = self.TYPED

        assert field.value == self.TYPED
        assert ENVIRONMENT_MASK[0] not in field.value
        data = widget._config_data_from_widgets()
        assert data["plain_environment_variables"] == self.LINES
        assert data["environment_variables"] == {}
        assert widget._environment == {}, "a plain value was held as a secret"
        assert widget._validation_problems() == []

    def test_apply_makes_them_live_and_they_reach_the_job_script(self, capsys):
        from clustrix.utils import environment_setup_lines

        widget = ModernClustrixWidget()
        widget.widgets["plain_env_vars"].value = self.TYPED

        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "applied", told
        assert get_config().plain_environment_variables == self.LINES
        assert get_config().environment_variables == {}
        script = environment_setup_lines(get_config())
        assert "export OMP_NUM_THREADS=4" in script
        assert "export MODE='fast run'" in script
        assert "never written to disk" not in told, "nothing was withheld"
        assert widget.widgets["plain_env_vars"].value == self.TYPED
        assert applied(widget) == "in use"

    def test_they_are_on_disk_and_come_back_in_a_new_session(self, capsys):
        from clustrix.profile_manager import ProfileManager

        widget = ModernClustrixWidget()
        name = widget.widgets["profile_dropdown"].value
        widget.widgets["plain_env_vars"].value = self.TYPED
        _click(widget, "apply_btn", capsys)

        assert "OMP_NUM_THREADS=4" in self._store_text(widget)
        next_session = ProfileManager(str(widget.profile_manager.config_dir))
        assert next_session.load_profile(name).plain_environment_variables == (
            self.LINES
        )
        reopened = ModernClustrixWidget(next_session)
        reopened.widgets["profile_dropdown"].value = name
        assert reopened.widgets["plain_env_vars"].value == self.TYPED

    def test_the_secret_field_beside_it_still_reaches_no_disk_and_no_state(
        self, capsys
    ):
        from clustrix.profile_manager import ProfileManager
        from clustrix.utils import job_environment_variables

        widget = ModernClustrixWidget()
        name = widget.widgets["profile_dropdown"].value
        widget.widgets["plain_env_vars"].value = self.TYPED
        widget.widgets["env_vars"].value = f"DB_PASSWORD={self.HIDDEN}"

        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "applied", told
        assert job_environment_variables(get_config()) == {
            "OMP_NUM_THREADS": "4",
            "MODE": "fast run",
            "DB_PASSWORD": self.HIDDEN,
        }
        assert widget.widgets["env_vars"].value == f"DB_PASSWORD={ENVIRONMENT_MASK}"
        assert "secret environment variables" in told, "said to be session-only"
        state = _every_state(widget)
        on_disk = self._store_text(widget)
        assert self.HIDDEN not in told + state + on_disk
        # The plain ones are in both, as promised under the field.
        assert "OMP_NUM_THREADS=4" in state and "OMP_NUM_THREADS=4" in on_disk
        reloaded = ProfileManager(str(widget.profile_manager.config_dir))
        assert reloaded.load_profile(name).environment_variables == {}
        assert reloaded.load_profile(name).plain_environment_variables == self.LINES

    def test_an_export_carries_the_plain_ones_and_an_import_shows_them(
        self, tmp_path, capsys
    ):
        target = tmp_path / "shared.yml"
        first = ModernClustrixWidget()
        name = first.widgets["profile_dropdown"].value
        first.widgets["plain_env_vars"].value = self.TYPED
        first.widgets["env_vars"].value = f"DB_PASSWORD={self.HIDDEN}"
        _click(first, "apply_btn", capsys)
        first.widgets["config_filename"].value = str(target)
        _click(first, "save_btn", capsys)
        assert pill(first) == "exported"

        exported = target.read_text()
        assert "OMP_NUM_THREADS=4" in exported and "MODE=fast run" in exported
        assert self.HIDDEN not in exported and "DB_PASSWORD" not in exported

        second = ModernClustrixWidget()
        second.widgets["config_filename"].value = str(target)
        _click(second, "load_btn", capsys)
        assert pill(second) == "imported"
        second.widgets["profile_dropdown"].value = name
        # The widget imports a file outside ~/.clustrix as untrusted, and an
        # untrusted source may not set a job's environment (BASH_ENV,
        # LD_PRELOAD, PYTHONPATH choose what runs), so the plain variables
        # are not carried. This asserted they were.
        assert second.widgets["plain_env_vars"].value == ""
        assert second.widgets["env_vars"].value == ""
        # Imported from the clustrix directory -- a source the user chose --
        # they are.
        chosen = pathlib.Path(os.environ["CLUSTRIX_CONFIG_DIR"]) / "shared.yml"
        chosen.write_text(exported, encoding="utf-8")
        third = ModernClustrixWidget()
        third.widgets["config_filename"].value = str(chosen)
        _click(third, "load_btn", capsys)
        third.widgets["profile_dropdown"].value = name
        assert third.widgets["plain_env_vars"].value == self.TYPED

    def test_an_edit_is_a_draft_until_applied_and_revert_discards_it(self, capsys):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        first = controls["profile_dropdown"].value
        other = next(
            name for name in widget.profile_manager.get_profile_names() if name != first
        )
        controls["plain_env_vars"].value = self.TYPED
        _click(widget, "apply_btn", capsys)
        assert controls["revert_btn"].disabled is True

        controls["plain_env_vars"].value = "OMP_NUM_THREADS=16"

        assert applied(widget) == "not applied"
        assert controls["revert_btn"].disabled is False
        assert "Edited" in controls["profile_state"].value
        assert get_config().plain_environment_variables == self.LINES
        assert (
            widget.profile_manager.load_profile(first).plain_environment_variables
            == self.LINES
        ), "an edit was written to the profile without Apply"
        # The draft survives a look at another profile, which shows its own.
        controls["profile_dropdown"].value = other
        assert controls["plain_env_vars"].value == ""
        controls["profile_dropdown"].value = first
        assert controls["plain_env_vars"].value == "OMP_NUM_THREADS=16"

        _click(widget, "revert_btn", capsys)

        assert controls["plain_env_vars"].value == self.TYPED
        assert applied(widget) == "in use"

    def test_duplicate_copies_the_plain_ones_and_not_the_secret_ones(self, capsys):
        widget = ModernClustrixWidget()
        original = widget.widgets["profile_dropdown"].value
        widget.widgets["plain_env_vars"].value = self.TYPED
        widget.widgets["env_vars"].value = f"DB_PASSWORD={self.HIDDEN}"

        told = _click(widget, "add_profile_btn", capsys)

        copy = widget.widgets["profile_dropdown"].value
        assert copy != original and pill(widget) == "profile created"
        assert widget.widgets["plain_env_vars"].value == self.TYPED
        assert widget.widgets["env_vars"].value == ""
        assert widget._environment == {}
        saved = widget.profile_manager.profiles[copy]
        assert saved.plain_environment_variables == self.LINES
        assert saved.environment_variables == {}
        assert "secret environment variables" in told and "not copied" in told
        assert self.HIDDEN not in told + _every_state(widget)

    def test_a_name_in_both_fields_is_said_and_neither_is_dropped(self, capsys):
        from clustrix.utils import job_environment_variables

        widget = ModernClustrixWidget()
        widget.widgets["plain_env_vars"].value = "REGION=eu-plain\nOMP_NUM_THREADS=4"
        assert pill(widget) == ""

        widget.widgets["env_vars"].value = f"REGION={self.HIDDEN}"

        # Said as soon as the second field is left...
        assert pill(widget) == "same name twice"
        assert widget.widgets["plain_env_vars"].value == (
            "REGION=eu-plain\nOMP_NUM_THREADS=4"
        )
        (note,) = widget._environment_overlap_notes()
        assert note.startswith("REGION: set in both")
        assert PLAIN_ENVIRONMENT_LABEL in note and SECRET_ENVIRONMENT_LABEL in note
        assert "The job gets the secret value" in note
        assert widget._validation_problems() == [], "it is not an error"

        # ...and again by Apply, which keeps both.
        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "applied", told
        assert note in " ".join(told.split())
        assert get_config().plain_environment_variables == [
            "REGION=eu-plain",
            "OMP_NUM_THREADS=4",
        ]
        assert get_config().environment_variables == {"REGION": self.HIDDEN}
        assert job_environment_variables(get_config())["REGION"] == self.HIDDEN
        assert self.HIDDEN not in told + _every_state(widget)

        # Once the secret one is gone there is nothing left to say.
        widget.widgets["env_vars"].value = ""
        assert widget._environment_overlap_notes() == [] and pill(widget) == ""

    def test_a_name_set_twice_in_the_plain_field_is_said(self):
        widget = ModernClustrixWidget()

        widget.widgets["plain_env_vars"].value = "A=1\nB=2\nA=3"

        assert pill(widget) == "same name twice"
        (note,) = widget._environment_overlap_notes()
        assert note.startswith("A: set more than once in " + PLAIN_ENVIRONMENT_LABEL)
        assert "last one" in note
        assert widget.widgets["plain_env_vars"].value == "A=1\nB=2\nA=3"

    @pytest.mark.parametrize(
        "line",
        ["NO_EQUALS", "=value", "1DIGIT=x", "HAS-DASH=x", "export BAD=2"],
    )
    def test_a_line_that_is_not_name_equals_value_is_refused_and_named(
        self, line, capsys
    ):
        widget = ModernClustrixWidget()
        field = widget.widgets["plain_env_vars"]
        field.value = f"GOOD=1\n{line}\nALSO=2"
        before = list(get_config().plain_environment_variables)

        ((key, problem),) = widget._validation_problems()
        told = _click(widget, "apply_btn", capsys)

        assert key == "plain_env_vars"
        assert repr(line) in problem and PLAIN_ENVIRONMENT_LABEL in problem
        assert "NAME=value" in problem
        assert pill(widget) == "invalid"
        assert "Cannot apply this configuration" in told
        assert repr(line) in " ".join(told.split())
        assert "cx-invalid" in field._dom_classes
        assert "cx-invalid" not in widget.widgets["env_vars"]._dom_classes
        assert get_config().plain_environment_variables == before
        # Nothing typed is taken away: the line is there to be corrected.
        assert field.value == f"GOOD=1\n{line}\nALSO=2"

        field.value = "GOOD=1\nALSO=2"
        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "applied", told
        assert get_config().plain_environment_variables == ["GOOD=1", "ALSO=2"]

    def test_a_bad_line_in_the_secret_field_is_still_not_echoed(self, capsys):
        """The plain field quotes a bad line; the secret one must not."""
        widget = ModernClustrixWidget()
        widget.widgets["plain_env_vars"].value = "also not a variable"
        widget.widgets["env_vars"].value = f"oops {self.HIDDEN}"

        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "invalid"
        assert "'also not a variable'" in " ".join(told.split())
        assert self.HIDDEN not in told + _every_state(widget)

    def test_a_configuration_set_in_code_opens_in_the_right_fields(self):
        configure(
            cluster_type="local",
            plain_environment_variables=["OMP_NUM_THREADS=4"],
            environment_variables={"DB_PASSWORD": self.HIDDEN},
        )

        widget = ModernClustrixWidget()

        assert widget.widgets["plain_env_vars"].value == "OMP_NUM_THREADS=4"
        assert widget.widgets["env_vars"].value == f"DB_PASSWORD={ENVIRONMENT_MASK}"
        assert applied(widget) == "in use"
        assert self.HIDDEN not in _every_state(widget)


class TestModulesAndCommands:
    @pytest.mark.parametrize(
        "typed",
        [
            "python/3.11 cuda/12.1",
            "  python/3.11    cuda/12.1  ",
            "python/3.11,cuda/12.1",
            "python/3.11, cuda/12.1",
        ],
    )
    def test_modules_are_split_on_spaces_or_commas(self, typed):
        widget = ModernClustrixWidget()

        widget.widgets["modules"].value = typed

        assert widget._get_config_from_widgets().module_loads == [
            "python/3.11",
            "cuda/12.1",
        ]

    def test_no_modules_is_an_empty_list(self):
        widget = ModernClustrixWidget()

        widget.widgets["modules"].value = "   "

        assert widget._get_config_from_widgets().module_loads == []

    def test_commands_are_one_per_line_with_blank_lines_dropped(self):
        widget = ModernClustrixWidget()

        widget.widgets["pre_exec_commands"].value = (
            "source /etc/profile\n\n   ulimit -n 4096   \n"
        )

        assert widget._get_config_from_widgets().pre_execution_commands == [
            "source /etc/profile",
            "ulimit -n 4096",
        ]

    def test_a_password_variable_name_also_switches_its_use_on(self):
        """Naming the variable did nothing unless clustrix was also told to
        look it up."""
        widget = ModernClustrixWidget()
        assert widget._get_config_from_widgets().use_env_password is False

        widget.widgets["local_env_var"].value = "HPC_PASSWORD"

        config = widget._get_config_from_widgets()
        assert config.password_env_var == "HPC_PASSWORD"
        assert config.use_env_password is True

    def test_a_blank_work_directory_means_the_default_not_the_empty_string(self):
        widget = ModernClustrixWidget()

        widget.widgets["home_dir"].value = "   "

        assert widget._get_config_from_widgets().remote_work_dir == (
            ClusterConfig().remote_work_dir
        )


# --------------------------------------------------------------------------
# Apply, and what @cluster then does
# --------------------------------------------------------------------------


@cluster(cores=1)
def _which_process():
    """Decorated at import, long before any widget exists or is applied."""
    return os.getpid()


class TestApply:
    def test_a_function_decorated_earlier_follows_what_is_applied(self, capsys):
        """The point of the widget: it changes what an existing ``@cluster``
        function does, without redecorating anything.

        Before Apply the live configuration names a host that cannot exist,
        and calling the function really tries to reach it. After applying a
        local profile the same function object runs in this process.
        """
        configure(
            cluster_type="ssh", cluster_host="no-such-host.invalid", username="nobody"
        )
        with pytest.raises(socket.gaierror):
            _which_process()

        widget = ModernClustrixWidget()
        assert "ssh on no-such-host.invalid" in widget.widgets["in_use"].value
        widget.widgets["profile_dropdown"].value = "Local (all CPUs)"
        told = _click(widget, "apply_btn", capsys)

        assert "Applied. New @cluster calls run on: local" in told
        assert clustrix.get_config().cluster_type == "local"
        assert clustrix.get_config().cluster_host is None
        assert clustrix.get_config().username is None
        assert _which_process() == os.getpid()
        assert "this machine" in widget.widgets["in_use"].value

    def test_switching_the_backend_to_local_resets_the_host_in_the_live_config(
        self, capsys
    ):
        """Same profile, backend changed on the form: the host stays on
        screen for when the user switches back, and leaves the live
        configuration, because a leftover host would send a local job to it."""
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["cluster_type"].value = "slurm"
        controls["host"].value = "hpc.example.edu"
        controls["port"].value = 2222
        controls["username"].value = "researcher"
        controls["ssh_key_file"].value = "~/.ssh/id_hpc"
        controls["home_dir"].value = "/scratch/researcher"
        _click(widget, "apply_btn", capsys)
        live = get_config()
        assert (live.cluster_type, live.cluster_host, live.cluster_port) == (
            "slurm",
            "hpc.example.edu",
            2222,
        )

        controls["cluster_type"].value = "local"
        told = _click(widget, "apply_btn", capsys)

        defaults = ClusterConfig()
        live = get_config()
        assert live.cluster_type == "local"
        assert live.cluster_host is None
        assert live.username is None
        assert live.key_file is None
        assert live.cluster_port == defaults.cluster_port
        assert live.remote_work_dir == defaults.remote_work_dir
        assert "hpc.example.edu" not in told
        assert controls["host"].value == "hpc.example.edu"
        assert _which_process() == os.getpid()

    def test_the_summary_reads_back_the_live_configuration(self, capsys):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["cluster_type"].value = "huggingface"
        controls["hf_namespace"].value = "contextlab"
        controls["hf_flavor"].value = "cpu-upgrade"
        controls["cpus"].value = "2"

        told = _click(widget, "apply_btn", capsys)

        assert "Applied. New @cluster calls run on: huggingface" in told
        assert "namespace  contextlab (cpu-upgrade)" in told
        # CPUs, memory and walltime are not read by that backend, so the
        # summary does not claim them.
        assert "per job" not in told
        assert "Hugging Face (contextlab)" in widget.widgets["in_use"].value

        controls["cluster_type"].value = "local"
        controls["ram"].value = "8GB"
        controls["time"].value = "00:20:00"
        told = _click(widget, "apply_btn", capsys)

        assert "per job    2 CPUs, 8GB, 00:20:00" in told
        assert "Saved to the profile 'Local (all CPUs)'." in told

    def test_every_action_button_is_disabled_while_an_action_runs(self, capsys):
        """The kernel is busy; a click then would queue silently behind it.
        Observed the way a front end would see it: through the trait."""
        widget = ModernClustrixWidget()
        seen = {}
        for key in widget.ACTION_BUTTONS:
            widget.widgets[key].observe(
                lambda change, key=key: seen.setdefault(key, []).append(change["new"]),
                names="disabled",
            )
        before = {key: widget.widgets[key].disabled for key in widget.ACTION_BUTTONS}

        _click(widget, "test_submit_btn", capsys)

        for key in ("apply_btn", "test_submit_btn", "save_btn", "add_profile_btn"):
            assert seen[key] == [True, False], f"{key}: {seen.get(key)}"
        after = {key: widget.widgets[key].disabled for key in widget.ACTION_BUTTONS}
        assert after == before

    def test_apply_restores_its_button(self, capsys):
        """The button is relabelled and disabled while it works; a handler
        that returned early must not leave it that way."""
        widget = ModernClustrixWidget()
        button = widget.widgets["apply_btn"]

        widget.widgets["cpus"].value = "0"
        _click(widget, "apply_btn", capsys)
        assert (button.description, button.disabled) == ("Apply", False)

        widget.widgets["cpus"].value = "2"
        _click(widget, "apply_btn", capsys)
        assert (button.description, button.disabled) == ("Apply", False)

    def test_each_action_replaces_the_console_instead_of_appending(self, capsys):
        widget = ModernClustrixWidget()
        _click(widget, "apply_btn", capsys)

        told = _click(widget, "test_submit_btn", capsys)

        assert "Applied." not in told
        assert "Test job succeeded" in told


class TestTheTwoIndicators:
    """Two questions, two places.

    The header's pill says whether the form is what ``@cluster`` is using.
    The pill beside the console says how the last action went. One pill used
    to carry both, so a green "connected" sat on a form nobody had applied.
    """

    @pytest.fixture
    def in_use(self, capsys):
        """A widget whose form has just been applied."""
        widget = ModernClustrixWidget()
        _click(widget, "apply_btn", capsys)
        assert applied(widget) == "in use"
        assert pill(widget) == "applied"
        return widget

    def test_on_a_fresh_install_the_selected_template_is_not_what_is_in_use(self):
        """Nothing has been applied, and the template on screen differs from
        clustrix's defaults, so saying "in use" would be untrue. And no
        action has run, so there is no result to show."""
        widget = ModernClustrixWidget()

        assert widget.widgets["profile_dropdown"].value == "Local (all CPUs)"
        assert str(get_config().default_cores) != widget.widgets["cpus"].value
        assert applied(widget) == "not applied"
        assert pill(widget) == ""

    def test_a_widget_opened_on_a_configured_session_is_in_use(self):
        """It opens showing what clustrix is already doing."""
        configure(
            cluster_type="slurm",
            cluster_host="hpc.example.edu",
            username="researcher",
            default_cores=7,
        )

        widget = ModernClustrixWidget()

        assert widget.widgets["host"].value == "hpc.example.edu"
        assert widget.widgets["cpus"].value == "7"
        assert applied(widget) == "in use"
        assert "slurm on hpc.example.edu" in widget.widgets["in_use"].value

    def test_an_edit_makes_it_not_applied_and_apply_makes_it_in_use(
        self, in_use, capsys
    ):
        in_use.widgets["cpus"].value = "3"
        assert applied(in_use) == "not applied"

        _click(in_use, "apply_btn", capsys)
        assert applied(in_use) == "in use"
        assert get_config().default_cores == 3

    def test_an_edit_clears_the_last_result(self, in_use):
        """ "applied" described the form as it was. It does not describe this
        one, and neither does anything still printed in the console."""
        assert pill(in_use) == "applied"

        in_use.widgets["cpus"].value = "3"

        assert pill(in_use) == ""
        assert not any(
            name.startswith("cx-state-")
            for name in in_use.widgets["output"]._dom_classes
        )

    def test_a_successful_test_does_not_claim_the_form_is_applied(self, capsys):
        widget = ModernClustrixWidget()
        assert applied(widget) == "not applied"

        _click(widget, "test_submit_btn", capsys)

        assert pill(widget) == "job completed"
        assert applied(widget) == "not applied"

    def test_a_refused_action_does_not_change_whether_the_form_is_in_use(
        self, in_use, capsys
    ):
        in_use.widgets["cpus"].value = "0"

        _click(in_use, "apply_btn", capsys)

        assert pill(in_use) == "invalid"
        assert applied(in_use) == "not applied"

    def test_undoing_the_edit_by_hand_is_in_use_again(self, in_use):
        """It compares the form with the live configuration; it does not
        merely remember that something was touched."""
        original = in_use.widgets["ram"].value

        in_use.widgets["ram"].value = "128GB"
        assert applied(in_use) == "not applied"
        in_use.widgets["ram"].value = original
        assert applied(in_use) == "in use"

    @pytest.mark.parametrize(
        "control, value",
        [
            ("cluster_type", "huggingface"),
            ("time", "09:00:00"),
            ("clone_env", False),
            ("cleanup", False),
            ("plain_env_vars", "A=1"),
            ("env_vars", "A=1"),
            ("modules", "gcc"),
            ("pre_exec_commands", "true"),
            ("local_env_var", "PW"),
        ],
    )
    def test_every_kind_of_control_is_watched(self, control, value, in_use):
        in_use.widgets[control].value = value

        assert applied(in_use) == "not applied", f"editing {control} went unnoticed"
        assert in_use.widgets["revert_btn"].disabled is False

    def test_a_field_the_chosen_backend_ignores_does_not_count(self, in_use):
        """Typing a HuggingFace namespace, or a partition, while on ``local``
        changes nothing Apply would send to ``@cluster``, so the form is
        still what is in use -- though it *is* an unsaved edit to the profile."""
        assert in_use.widgets["cluster_type"].value == "local"

        in_use.widgets["hf_namespace"].value = "contextlab"
        in_use.widgets["host"].value = "unused.example.edu"
        in_use.widgets["partition"].value = "gpu"

        assert applied(in_use) == "in use"
        assert in_use.widgets["revert_btn"].disabled is False
        assert "Edited" in in_use.widgets["profile_state"].value

    def test_trailing_whitespace_is_not_an_edit(self, in_use):
        in_use.widgets["ram"].value = in_use.widgets["ram"].value + "  "

        assert applied(in_use) == "in use"
        assert in_use.widgets["revert_btn"].disabled is True

    def test_selecting_another_profile_is_not_applied_until_it_is(self, in_use, capsys):
        in_use.widgets["profile_dropdown"].value = "SLURM cluster"
        assert applied(in_use) == "not applied"
        assert pill(in_use) == ""
        # The template leaves the fields only the user can know blank.
        in_use.widgets["host"].value = "hpc.example.edu"
        in_use.widgets["username"].value = "researcher"
        assert applied(in_use) == "not applied"
        assert get_config().cluster_type == "local"

        _click(in_use, "apply_btn", capsys)
        assert applied(in_use) == "in use"
        assert get_config().cluster_type == "slurm"
        assert get_config().default_cores == 8

    def test_a_change_made_from_code_shows_up_when_the_form_is_next_touched(
        self, in_use
    ):
        """``configure()`` behind the widget's back makes the form stale."""
        configure(default_cores=31)
        in_use.widgets["modules"].value = "gcc"
        in_use.widgets["modules"].value = ""

        assert applied(in_use) == "not applied"


# --------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------


class TestProfileButtons:
    def test_duplicate_copies_what_is_on_screen_and_selects_the_copy(self, capsys):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SSH remote machine"
        saved_host = widget.profile_manager.load_profile(
            "SSH remote machine"
        ).cluster_host
        controls["host"].value = "typed-not-saved.example.edu"
        before = widget.profile_manager.get_profile_names()

        told = _click(widget, "add_profile_btn", capsys)

        names = widget.profile_manager.get_profile_names()
        (copy_name,) = set(names) - set(before)
        assert controls["profile_dropdown"].value == copy_name
        assert controls["profile_name"].value == copy_name
        assert pill(widget) == "profile created"
        assert copy_name in told and "Rename to" in told
        copied = widget.profile_manager.load_profile(copy_name)
        original = widget.profile_manager.load_profile("SSH remote machine")
        assert copied.cluster_host == "typed-not-saved.example.edu"
        # The edit went to the copy. The original keeps what was saved, and
        # is no longer carrying the edit as a draft either.
        assert original.cluster_host == saved_host != "typed-not-saved.example.edu"
        assert copied is not original
        assert controls["revert_btn"].disabled is True
        controls["profile_dropdown"].value = "SSH remote machine"
        assert controls["host"].value == (saved_host or "")

    def test_editing_the_copy_leaves_the_original_alone(self, capsys):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"
        original_host = controls["host"].value
        _click(widget, "add_profile_btn", capsys)

        controls["host"].value = "only-the-copy.example.edu"
        controls["profile_dropdown"].value = "SLURM cluster"

        assert controls["host"].value == original_host

    def test_duplicating_twice_gives_two_distinct_names(self, capsys):
        widget = ModernClustrixWidget()
        before = len(widget.profile_manager.get_profile_names())

        widget.widgets["profile_dropdown"].value = "Local (all CPUs)"
        _click(widget, "add_profile_btn", capsys)
        widget.widgets["profile_dropdown"].value = "Local (all CPUs)"
        _click(widget, "add_profile_btn", capsys)

        names = widget.profile_manager.get_profile_names()
        assert len(names) == len(set(names)) == before + 2

    def test_renaming_moves_the_profile_and_keeps_it_selected(self):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"
        position = list(controls["profile_dropdown"].options).index("SLURM cluster")

        controls["profile_name"].value = "Discovery"

        options = list(controls["profile_dropdown"].options)
        assert "SLURM cluster" not in options
        assert "Discovery" in options
        assert len(options) == len(set(options))
        assert controls["profile_dropdown"].value == "Discovery"
        assert widget.profile_manager.active_profile == "Discovery"
        assert widget.profile_manager.load_profile("Discovery").cluster_type == "slurm"
        assert position >= 0

    def test_the_name_box_follows_the_selected_profile(self):
        widget = ModernClustrixWidget()

        for name in widget.profile_manager.get_profile_names():
            widget.widgets["profile_dropdown"].value = name
            assert widget.widgets["profile_name"].value == name

        # ...and following it is not mistaken for a rename.
        assert set(widget.profile_manager.get_profile_names()) == set(
            widget.profile_manager.BUILTIN_PROFILES
        )

    def test_the_first_click_on_delete_only_arms_it(self, capsys):
        """There is no undo, and the button sits beside two harmless ones."""
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"
        button = controls["remove_profile_btn"]
        assert button.description == "Delete"

        _click(widget, "remove_profile_btn", capsys)

        assert "SLURM cluster" in widget.profile_manager.get_profile_names()
        assert button.description == "Confirm delete"
        assert "cx-armed" in button._dom_classes
        assert controls["profile_dropdown"].value == "SLURM cluster"

    def test_the_second_click_deletes_the_profile_and_shows_another(self, capsys):
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"

        _click(widget, "remove_profile_btn", capsys)
        told = _click(widget, "remove_profile_btn", capsys)

        names = widget.profile_manager.get_profile_names()
        assert "SLURM cluster" not in names
        assert pill(widget) == "profile deleted"
        assert "Deleted profile 'SLURM cluster'" in told
        assert controls["profile_dropdown"].value in names
        assert controls["profile_name"].value == controls["profile_dropdown"].value
        shown = widget.profile_manager.load_profile(controls["profile_dropdown"].value)
        assert controls["cluster_type"].value == shown.cluster_type
        button = controls["remove_profile_btn"]
        assert button.description == "Delete"
        assert "cx-armed" not in button._dom_classes

    @pytest.mark.parametrize("interruption", ["edit", "switch profile", "action"])
    def test_anything_else_the_user_does_disarms_delete(self, interruption, capsys):
        """Otherwise the confirming click could land minutes later, on a
        different profile from the one that was armed."""
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"
        before = widget.profile_manager.get_profile_names()
        _click(widget, "remove_profile_btn", capsys)

        if interruption == "edit":
            controls["cpus"].value = "9"
        elif interruption == "switch profile":
            controls["profile_dropdown"].value = "Local (all CPUs)"
        else:
            _click(widget, "test_submit_btn", capsys)

        button = controls["remove_profile_btn"]
        assert button.description == "Delete"
        assert "cx-armed" not in button._dom_classes
        _click(widget, "remove_profile_btn", capsys)
        assert widget.profile_manager.get_profile_names() == before
        assert button.description == "Confirm delete"

    def test_deleting_a_profile_discards_its_draft(self, capsys):
        """A profile recreated under the same name must not inherit edits
        that were made to the one that was deleted."""
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"
        controls["host"].value = "draft.example.edu"
        _click(widget, "remove_profile_btn", capsys)
        # The edit above was made before arming; arm again and confirm.
        _click(widget, "remove_profile_btn", capsys)
        assert "SLURM cluster" not in widget.profile_manager.get_profile_names()

        widget.profile_manager.save_profile(
            "SLURM cluster", ClusterConfig(cluster_type="slurm", cluster_host="new.edu")
        )
        widget._update_profile_dropdown()
        controls["profile_dropdown"].value = "SLURM cluster"

        assert controls["host"].value == "new.edu"

    def test_the_last_profile_cannot_be_deleted(self, capsys):
        widget = ModernClustrixWidget()
        button = widget.widgets["remove_profile_btn"]
        while len(widget.profile_manager.get_profile_names()) > 1:
            assert button.disabled is False
            _click(widget, "remove_profile_btn", capsys)
            _click(widget, "remove_profile_btn", capsys)
        (last,) = widget.profile_manager.get_profile_names()

        # The button says so...
        assert button.disabled is True
        # ...and the handler does not rely on the button saying so.
        _click(widget, "remove_profile_btn", capsys)
        told = _click(widget, "remove_profile_btn", capsys)

        assert widget.profile_manager.get_profile_names() == [last]
        assert pill(widget) == "not deleted"
        assert f"Could not delete '{last}'" in told
        assert widget.widgets["profile_dropdown"].value == last


class TestExportingAndImportingAFile:
    def _applied_twice(self, capsys):
        """Two profiles edited and applied, so both are saved; Export writes
        saved profiles."""
        widget = ModernClustrixWidget()
        controls = widget.widgets
        controls["profile_dropdown"].value = "SLURM cluster"
        controls["host"].value = "hpc.example.edu"
        controls["username"].value = "researcher"
        controls["password"].value = "never-written"
        controls["partition"].value = "gpu-long"
        controls["modules"].value = "python/3.11 cuda"
        controls["pre_exec_commands"].value = "ulimit -n 4096"
        controls["time"].value = "06:00:00"
        _click(widget, "apply_btn", capsys)
        assert pill(widget) == "applied"
        controls["profile_dropdown"].value = "HuggingFace Jobs (CPU)"
        controls["hf_namespace"].value = "contextlab"
        controls["hf_timeout"].value = "45m"
        controls["hf_token"].value = "never-written-either"
        _click(widget, "apply_btn", capsys)
        assert pill(widget) == "applied"
        return widget

    @pytest.mark.parametrize("extension", ["yml", "yaml", "json"])
    def test_an_exported_file_imports_with_everything_but_the_secrets(
        self, extension, tmp_path, capsys
    ):
        target = tmp_path / f"shared.{extension}"
        first = self._applied_twice(capsys)
        first.widgets["config_filename"].value = str(target)
        told = _click(first, "save_btn", capsys)
        count = len(first.profile_manager.profiles)
        assert pill(first) == "exported"
        assert f"Exported {count} profile(s) to {target}" in told
        assert "not been applied" not in told

        second = ModernClustrixWidget()
        second.widgets["profile_dropdown"].value = "SLURM cluster"
        second.widgets["config_filename"].value = str(target)
        with warnings.catch_warnings(record=True) as said:
            warnings.simplefilter("always")
            told = _click(second, "load_btn", capsys)
        messages = [str(w.message) for w in said]

        assert pill(second) == "imported"
        assert "Imported" in told and "SLURM cluster" in told
        assert sorted(second.profile_manager.get_profile_names()) == sorted(
            first.profile_manager.get_profile_names()
        )
        # The selection travels with the file.
        assert second.widgets["profile_dropdown"].value == "HuggingFace Jobs (CPU)"
        # Not carried: the widget imports a file outside ~/.clustrix as
        # untrusted (it may be one the picker offered from a cloned
        # repository), and an untrusted source may not choose the
        # HuggingFace account (finding S1). This asserted "contextlab".
        assert second.widgets["hf_namespace"].value == ""
        assert second.widgets["hf_timeout"].value == "45m"
        assert second.secret("hf_token") == ""
        second.widgets["profile_dropdown"].value = "SLURM cluster"
        controls = second.widgets
        # Not carried either: a file outside every trusted directory may not
        # choose the host or the account. These asserted "hpc.example.edu"
        # and "researcher"; each is named in a warning with the remedy.
        assert controls["host"].value == ""
        assert controls["username"].value == ""
        for name in ("cluster_host", "username"):
            naming = [
                m
                for m in messages
                if m.startswith(f"Ignoring {name} from the redirected-config-dir")
            ]
            assert naming, (name, messages)
            assert f"clustrix trust-config-dir {tmp_path}" in naming[0]
        assert controls["partition"].value == "gpu-long"
        # Not carried either, for the same reason: module loads and
        # pre-execution commands run on the cluster, and an untrusted source
        # may not choose them. These asserted "python/3.11 cuda" and
        # "ulimit -n 4096".
        assert controls["modules"].value == ""
        assert controls["pre_exec_commands"].value == ""
        assert controls["time"].value == "06:00:00"
        assert controls["password"].value == ""
        # What was imported is what is saved: nothing on screen is a draft.
        assert controls["revert_btn"].disabled is True
        text = target.read_text(encoding="utf-8")
        assert "never-written" not in text

    def test_a_bare_filename_lands_in_the_clustrix_directory_not_the_cwd(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.chdir(tmp_path)
        widget = ModernClustrixWidget()
        widget.widgets["config_filename"].value = "team.yml"

        told = _click(widget, "save_btn", capsys)

        expected = pathlib.Path(os.environ["CLUSTRIX_CONFIG_DIR"]) / "team.yml"
        assert expected.exists()
        assert not (tmp_path / "team.yml").exists()
        assert str(expected) in told, "the user is not told where the file went"
        assert "team.yml" in widget.widgets["config_filename"].options
        assert widget.widgets["config_filename"].value == "team.yml"

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_an_empty_filename_means_the_profile_bundle_not_the_library_config(
        self, blank, tmp_path, monkeypatch, capsys
    ):
        """``clustrix.yml`` is the library's own configuration file, in a
        different format; a profile bundle written over it would be read by
        the next ``import clustrix`` as a broken configuration."""
        monkeypatch.chdir(tmp_path)
        widget = ModernClustrixWidget()
        widget.widgets["config_filename"].value = blank

        told = _click(widget, "save_btn", capsys)

        config_dir = pathlib.Path(os.environ["CLUSTRIX_CONFIG_DIR"])
        assert pill(widget) == "exported"
        assert str(config_dir / "profiles.yml") in told
        assert (config_dir / "profiles.yml").exists()
        assert not (config_dir / "clustrix.yml").exists()
        assert not (tmp_path / "clustrix.yml").exists()

    def test_exporting_somewhere_unwritable_says_so(self, tmp_path, capsys):
        blocker = tmp_path / "a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        widget = ModernClustrixWidget()
        widget.widgets["config_filename"].value = str(blocker / "profiles.yml")

        told = _click(widget, "save_btn", capsys)

        assert pill(widget) == "export failed"
        assert "Could not export" in told
        assert widget.widgets["save_btn"].description == "Export"
        assert widget.widgets["save_btn"].disabled is False


# --------------------------------------------------------------------------
# The two test buttons, locally
# --------------------------------------------------------------------------


class TestTheTestButtonsOnThisMachine:
    def test_the_local_test_job_really_runs_and_returns_5050(self, capsys):
        widget = ModernClustrixWidget()
        assert widget.widgets["cluster_type"].value == "local"

        told = _click(widget, "test_submit_btn", capsys)

        assert pill(widget) == "job completed"
        assert "Test job succeeded on local." in told
        assert "returned  5050  (expected 5050)" in told
        assert f"ran on    {platform.node()}" in told
        assert f"python    {platform.python_version()}" in told
        button = widget.widgets["test_submit_btn"]
        assert (button.description, button.disabled) == ("Run test job", False)

    def test_there_is_no_connection_to_test_on_this_machine(self):
        """The button used to answer "Nothing to connect to" with a green
        "connected". It is not offered for ``local`` at all now."""
        widget = ModernClustrixWidget()
        button = widget.widgets["test_connect_btn"]
        assert widget.widgets["cluster_type"].value == "local"
        assert button.layout.display == "none"

        widget.widgets["cluster_type"].value = "ssh"
        assert button.layout.display is None
        widget.widgets["cluster_type"].value = "local"
        assert button.layout.display == "none"
        assert widget.widgets["test_submit_btn"].layout.display != "none"

    def test_a_huggingface_token_that_is_not_one_is_not_reported_connected(
        self, monkeypatch, capsys
    ):
        """A real call to the Hub with a token it will not accept. Offline
        the call fails differently and the answer is the same: not connected."""
        monkeypatch.delenv("HF_TOKEN", raising=False)
        widget = ModernClustrixWidget()
        widget.widgets["cluster_type"].value = "huggingface"
        widget.widgets["hf_namespace"].value = "contextlab"
        widget.widgets["hf_token"].value = "hf_this-is-not-a-token"

        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "not connected"
        assert "Connection failed:" in told
        assert "Authenticated to HuggingFace" not in told


# --------------------------------------------------------------------------
# The same buttons against a real SSH server
# --------------------------------------------------------------------------


@pytest.fixture
def ssh_host(tmp_path):
    """A real SSH server on loopback that this user has connected to before.

    "Before" is a ``known_hosts`` entry in the isolated ``$HOME``: the form
    has no control for the host-key policy, so without one every connection
    stops at the host-key question -- which has its own module -- and none of
    the assertions below would be about passwords or jobs.
    """
    root = tmp_path / "served"
    root.mkdir()
    with LocalSSHServer(root=str(root), password=PASSWORD) as server:
        _known(server)
        yield server


def _known(server):
    """Record ``server``'s host key the way a first ``ssh`` to it would."""
    known_hosts = pathlib.Path.home() / ".ssh" / "known_hosts"
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(known_hosts, "a", encoding="utf-8") as handle:
        for key in server.host_keys():
            handle.write(
                f"[{server.host}]:{server.port} {key.get_name()} {key.get_base64()}\n"
            )
    known_hosts.chmod(0o600)


def _pointed_at(server, password=PASSWORD, backend="ssh"):
    widget = ModernClustrixWidget()
    controls = widget.widgets
    controls["cluster_type"].value = backend
    controls["host"].value = server.host
    controls["port"].value = server.port
    controls["username"].value = "tester"
    controls["password"].value = password
    controls["home_dir"].value = str(pathlib.Path(server.root) / "clustrix-work")
    # Not replicating this interpreter's packages keeps the remote job to
    # what it needs; the path through the executor is the same.
    controls["clone_env"].value = False
    return widget


def _a_port_nothing_listens_on():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class TestTestConnectionOverSSH:
    def test_it_connects_authenticates_and_reports_the_remote_hostname(
        self, ssh_host, capsys
    ):
        widget = _pointed_at(ssh_host)

        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "connected"
        assert (
            f"Connected to {ssh_host.host} as tester "
            f"(remote hostname: {platform.node()})." in told
        )
        assert ssh_host.authentications == [("tester", "password")]
        assert "hostname" in ssh_host.commands
        button = widget.widgets["test_connect_btn"]
        assert (button.description, button.disabled) == ("Test connection", False)

    def test_it_does_not_apply_anything(self, ssh_host, capsys):
        """Testing a connection is a question, not a decision."""
        before = asdict(get_config())
        widget = _pointed_at(ssh_host)

        _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "connected"
        assert asdict(get_config()) == before
        assert get_config().cluster_host is None

    def test_a_wrong_password_is_not_connected(self, ssh_host, capsys):
        widget = _pointed_at(ssh_host, password="the-wrong-password")

        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "not connected"
        assert "Connection failed: AuthenticationException" in told
        assert "Connected to" not in told
        assert ssh_host.authentications == []
        assert ssh_host.commands == []
        assert "the-wrong-password" not in told

    def test_a_port_nothing_listens_on_is_not_connected(self, ssh_host, capsys):
        widget = _pointed_at(ssh_host)
        closed = _a_port_nothing_listens_on()
        widget.widgets["port"].value = closed

        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "not connected"
        assert f"Unable to connect to port {closed}" in told
        assert ssh_host.authentications == []

    def test_slurm_on_a_host_with_no_scheduler_is_not_connected(self, tmp_path, capsys):
        """SSH works and ``sbatch`` does not exist there. Reporting that as
        connected would send the first real job to a host that cannot run it.

        The host is a second real server whose ``PATH`` holds ``hostname``
        and nothing else, so this does not depend on whether the machine
        running the tests happens to have SLURM installed.
        """
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "hostname").symlink_to(shutil.which("hostname"))
        root = tmp_path / "no-scheduler"
        root.mkdir()
        with LocalSSHServer(
            root=str(root), password=PASSWORD, env={"PATH": str(tools)}
        ) as bare_host:
            _known(bare_host)
            widget = _pointed_at(bare_host, backend="slurm")

            told = _click(widget, "test_connect_btn", capsys)

            assert bare_host.authentications == [("tester", "password")]
            assert "sbatch --version" in bare_host.commands
        assert pill(widget) == "not connected"
        assert "Connection failed" in told
        assert "Scheduler found" not in told

    @pytest.mark.skipif(
        shutil.which("sbatch") is None,
        reason="needs a real SLURM client on this machine to answer sbatch --version",
    )
    def test_slurm_on_a_host_with_a_scheduler_names_its_version(self, ssh_host, capsys):
        widget = _pointed_at(ssh_host, backend="slurm")

        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "connected", told
        assert "sbatch --version" in ssh_host.commands
        assert "Scheduler found: slurm" in told

    def test_a_failure_then_a_success_shows_only_the_success(self, ssh_host, capsys):
        widget = _pointed_at(ssh_host, password="the-wrong-password")
        _click(widget, "test_connect_btn", capsys)

        widget.widgets["password"].value = PASSWORD
        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "connected"
        assert "Connection failed" not in told


class TestRunTestJobOverSSH:
    @pytest.mark.slow
    def test_the_job_runs_on_the_host_and_its_result_comes_back(self, ssh_host, capsys):
        """End to end through ``ClusterExecutor``: upload, environment setup,
        remote execution, signed result download. Slow because the remote
        side builds real virtual environments."""
        widget = _pointed_at(ssh_host)

        told = _click(widget, "test_submit_btn", capsys)

        assert pill(widget) == "job completed", told
        assert "Submitted job ssh_" in told
        assert "Test job succeeded on ssh." in told
        assert "returned  5050  (expected 5050)" in told
        assert f"ran on    {platform.node()}" in told
        assert ssh_host.authentications[0] == ("tester", "password")
        # It ran there: the work directory the form named exists on the host.
        assert (pathlib.Path(ssh_host.root) / "clustrix-work").is_dir()
        # And running a test job applied nothing.
        assert get_config().cluster_host is None

    def test_a_wrong_password_fails_the_job_and_says_why(self, ssh_host, capsys):
        widget = _pointed_at(ssh_host, password="the-wrong-password")

        told = _click(widget, "test_submit_btn", capsys)

        assert pill(widget) == "job failed"
        assert "Test job failed: AuthenticationException" in told
        assert "Test job succeeded" not in told
        assert ssh_host.authentications == []
        assert not (pathlib.Path(ssh_host.root) / "clustrix-work").exists()
        button = widget.widgets["test_submit_btn"]
        assert (button.description, button.disabled) == ("Run test job", False)

    def test_a_port_nothing_listens_on_fails_the_job(self, ssh_host, capsys):
        widget = _pointed_at(ssh_host)
        closed = _a_port_nothing_listens_on()
        widget.widgets["port"].value = closed

        told = _click(widget, "test_submit_btn", capsys)

        assert pill(widget) == "job failed"
        assert f"Unable to connect to port {closed}" in told


class TestSetUpSSHKey:
    def test_it_installs_a_key_that_then_authenticates_without_the_password(
        self, ssh_host, capsys
    ):
        widget = _pointed_at(ssh_host)
        controls = widget.widgets
        assert controls["ssh_key_file"].value == ""

        told = _click(widget, "auto_setup_ssh", capsys)

        assert pill(widget) == "key ready", told
        key_path = pathlib.Path(controls["ssh_key_file"].value)
        assert f"Installed a new key on the host:\n  {key_path}" in told
        assert "Press Apply to use it" in told
        # A real private key, inside the (isolated) home, private.
        assert key_path.is_file()
        assert pathlib.Path.home() / ".ssh" in key_path.parents
        assert key_path.stat().st_mode & 0o077 == 0
        public = pathlib.Path(str(key_path) + ".pub").read_text().split()[1]
        # Really installed on the host.
        authorized = pathlib.Path(ssh_host.root) / ".ssh" / "authorized_keys"
        assert public in authorized.read_text()
        # The password it replaces is gone from the form.
        assert controls["password"].value == ""

        ssh_host.authentications.clear()
        told = _click(widget, "test_connect_btn", capsys)

        assert pill(widget) == "connected", told
        assert ssh_host.authentications == [("tester", "publickey")]

    def test_it_asks_for_the_password_instead_of_connecting_without_one(
        self, ssh_host, capsys
    ):
        widget = _pointed_at(ssh_host, password="")

        told = _click(widget, "auto_setup_ssh", capsys)

        assert pill(widget) == "password needed"
        assert "Enter the account password first" in told
        assert "cx-invalid" in widget.widgets["password"]._dom_classes
        assert widget.widgets["ssh_key_file"].value == ""
        assert ssh_host.authentications == []

    def test_a_wrong_password_sets_up_nothing(self, ssh_host, capsys):
        """It connects first, the way a job would, so a wrong password is the
        connection's own failure rather than a line from the key installer."""
        widget = _pointed_at(ssh_host, password="the-wrong-password")

        told = _click(widget, "auto_setup_ssh", capsys)

        assert pill(widget) == "not connected"
        assert "Could not reach the host: AuthenticationException" in told
        assert widget.widgets["ssh_key_file"].value == ""
        assert not (pathlib.Path(ssh_host.root) / ".ssh" / "authorized_keys").exists()
        assert list((pathlib.Path.home() / ".ssh").glob("id_*")) == []
        # The password is kept so the user can correct it.
        assert widget.secret("password") == "the-wrong-password"
        button = widget.widgets["auto_setup_ssh"]
        assert (button.description, button.disabled) == ("Set up SSH key", False)

    def test_an_incomplete_form_is_refused_before_anything_is_generated(self, capsys):
        widget = ModernClustrixWidget()
        widget.widgets["cluster_type"].value = "ssh"
        widget.widgets["password"].value = PASSWORD

        told = _click(widget, "auto_setup_ssh", capsys)

        assert pill(widget) == "invalid"
        assert "Cannot set up a key for this configuration" in told
        assert "SSH needs a host" in told
        assert "cx-invalid" in widget.widgets["host"]._dom_classes
        assert list((pathlib.Path.home() / ".ssh").glob("id_*")) == []

    def test_a_key_that_already_works_is_reused_unless_replacement_is_ticked(
        self, ssh_host, capsys
    ):
        widget = _pointed_at(ssh_host)
        controls = widget.widgets
        _click(widget, "auto_setup_ssh", capsys)
        first_key = controls["ssh_key_file"].value
        first_public = pathlib.Path(first_key + ".pub").read_text()

        controls["password"].value = PASSWORD
        told = _click(widget, "auto_setup_ssh", capsys)

        assert pill(widget) == "key ready"
        assert f"A key that already works was found:\n  {first_key}" in told
        assert pathlib.Path(first_key + ".pub").read_text() == first_public

        controls["password"].value = PASSWORD
        controls["refresh_keys"].value = True
        told = _click(widget, "auto_setup_ssh", capsys)

        assert pill(widget) == "key ready", told
        assert "Installed a new key on the host" in told
        replaced = pathlib.Path(controls["ssh_key_file"].value + ".pub").read_text()
        assert replaced != first_public
        ssh_host.authentications.clear()
        _click(widget, "test_connect_btn", capsys)
        assert ssh_host.authentications == [("tester", "publickey")]


class TestSecretsAreNotLeftInTheForm:
    """Jupyter can save a form's state into the notebook file. Whatever is
    in a field at that moment is written there in plain text, so a password
    or token is moved out of its field as soon as it arrives."""

    @pytest.mark.parametrize("key", ["password", "hf_token"])
    def test_a_typed_secret_is_held_in_memory_and_the_field_emptied(self, key):
        from clustrix.modern_notebook_widget import SECRET_HELD, SECRET_PLACEHOLDERS

        widget = ModernClustrixWidget()
        field = widget.widgets[key]
        assert field.placeholder == SECRET_PLACEHOLDERS[key]

        field.value = "typed-by-the-user"

        assert field.value == ""
        assert field.get_state()["value"] == ""
        assert widget.secret(key) == "typed-by-the-user"
        assert field.placeholder == SECRET_HELD
        assert widget._config_data_from_widgets()[key] == "typed-by-the-user"

    def test_typing_again_replaces_what_was_held(self):
        widget = ModernClustrixWidget()
        widget.widgets["password"].value = "first"
        widget.widgets["password"].value = "second"

        assert widget.secret("password") == "second"

    def test_nothing_secret_is_in_the_state_jupyter_would_save(self):
        widget = ModernClustrixWidget()
        widget.widgets["password"].value = "typed-by-the-user"
        widget.widgets["hf_token"].value = "hf_typed-by-the-user"

        saved = repr([control.get_state() for control in widget.widgets.values()])

        assert "typed-by-the-user" not in saved


def _every_state(widget) -> str:
    """Everything Jupyter would write for this form: the state of every
    control in it, the console included, as "Save Widget State" takes it."""
    import json

    import ipywidgets

    states = []

    def walk(control):
        states.append(json.dumps(control.get_state(), default=str))
        for child in getattr(control, "children", ()):
            walk(child)

    walk(widget.get_widget())
    for control in widget.widgets.values():
        if isinstance(control, ipywidgets.Widget):
            states.append(json.dumps(control.get_state(), default=str))
    return "\n".join(states)


class TestEnvironmentVariableValuesAreNotLeftInTheForm:
    """#176 M1. ``DB_PASSWORD=...`` typed into "Environment variables" sat
    in the field's ``value`` trait, which "Save Widget State" writes into
    the notebook -- the exposure the password field was changed to avoid.
    Setting ``value`` here is what the browser does when the field is left."""

    TYPED = "clustrix-sentinel-typed-into-the-variables-field"

    def _typed(self, text):
        widget = ModernClustrixWidget()
        widget.widgets["env_vars"].value = text
        return widget, widget.widgets["env_vars"]

    def _held(self, widget):
        return widget._config_data_from_widgets()["environment_variables"]

    def test_a_committed_value_is_held_and_only_the_name_is_shown(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}\nOMP_NUM_THREADS=4")

        assert field.value == (
            f"DB_PASSWORD={ENVIRONMENT_MASK}\nOMP_NUM_THREADS={ENVIRONMENT_MASK}"
        )
        assert self._held(widget) == {
            "DB_PASSWORD": self.TYPED,
            "OMP_NUM_THREADS": "4",
        }
        assert self.TYPED not in _every_state(widget)

    def test_an_unchanged_masked_line_keeps_its_value(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}")

        field.value = field.value + "\n"  # left again, nothing retyped

        assert self._held(widget) == {"DB_PASSWORD": self.TYPED}

    def test_adding_a_line_keeps_the_others(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}")

        field.value = field.value + "\nREGION=eu-west-1"

        assert self._held(widget) == {
            "DB_PASSWORD": self.TYPED,
            "REGION": "eu-west-1",
        }
        assert field.value.splitlines() == [
            f"DB_PASSWORD={ENVIRONMENT_MASK}",
            f"REGION={ENVIRONMENT_MASK}",
        ]

    def test_deleting_a_line_drops_that_variable(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}\nREGION=eu-west-1")

        field.value = f"REGION={ENVIRONMENT_MASK}"

        assert self._held(widget) == {"REGION": "eu-west-1"}
        field.value = ""
        assert self._held(widget) == {} and widget._environment == {}

    def test_retyping_a_line_replaces_that_variable_s_value(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}\nREGION=eu-west-1")

        field.value = f"DB_PASSWORD=a-new-one\nREGION={ENVIRONMENT_MASK}"

        assert self._held(widget) == {
            "DB_PASSWORD": "a-new-one",
            "REGION": "eu-west-1",
        }
        assert "a-new-one" not in _every_state(widget)

    def test_renaming_a_masked_line_keeps_the_value_under_the_new_name(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}\nREGION=eu-west-1")

        field.value = f"DATABASE_PASSWORD={ENVIRONMENT_MASK}\nREGION={ENVIRONMENT_MASK}"

        assert self._held(widget) == {
            "DATABASE_PASSWORD": self.TYPED,
            "REGION": "eu-west-1",
        }

    def test_a_masked_name_that_cannot_be_matched_to_a_value_is_reported(self, capsys):
        """Two renamed at once: which value is whose cannot be known."""
        widget, field = self._typed("A=1\nB=2")

        field.value = f"C={ENVIRONMENT_MASK}\nD={ENVIRONMENT_MASK}"

        assert self._held(widget) == {}
        assert field.value == "C\nD"
        told = _click(widget, "apply_btn", capsys)
        assert "C has no value: write C=value" in told and pill(widget) == "invalid"

    def test_typing_into_the_mask_changes_nothing_and_says_so(self):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}")

        field.value = f"DB_PASSWORD={ENVIRONMENT_MASK}x"

        assert self._held(widget) == {"DB_PASSWORD": self.TYPED}
        assert field.value == f"DB_PASSWORD={ENVIRONMENT_MASK}"
        assert pill(widget) == "check the variables"
        (said,) = widget._environment_notes
        assert "DB_PASSWORD" in said and "Nothing was changed" in said
        # ... and the next clean edit clears the complaint.
        field.value = f"DB_PASSWORD={ENVIRONMENT_MASK}\nB=2"
        assert widget._environment_notes == [] and pill(widget) != "check the variables"

    def test_an_empty_value_is_a_value_and_has_nothing_to_mask(self):
        widget, field = self._typed("EMPTY=")

        assert field.value == "EMPTY=" and self._held(widget) == {"EMPTY": ""}

    def test_a_line_that_is_not_a_variable_is_not_shown_back(self):
        """It may be a secret pasted on its own; it is removed, and the
        form says a line was removed without repeating it."""
        widget, field = self._typed(f"GOOD=1\n{self.TYPED} pasted alone")

        assert field.value == f"GOOD={ENVIRONMENT_MASK}"
        assert widget._environment_notes == [ENVIRONMENT_LINE_REMOVED]
        assert self.TYPED not in _every_state(widget)
        assert pill(widget) == "check the variables"
        assert "cx-invalid" in field._dom_classes
        # Said once. The field is consistent again, so nothing is refused.
        assert widget._validation_problems() == []

    def test_a_value_under_a_bad_name_is_masked_too(self, capsys):
        widget, field = self._typed(f"export TOKEN={self.TYPED}")

        told = _click(widget, "apply_btn", capsys)

        assert field.value == f"export TOKEN={ENVIRONMENT_MASK}"
        assert "'export TOKEN'" in told
        assert self.TYPED not in told + _every_state(widget)
        # Correcting the name in place keeps the value.
        field.value = f"TOKEN={ENVIRONMENT_MASK}"
        assert self._held(widget) == {"TOKEN": self.TYPED}

    def test_values_survive_a_switch_of_profile_and_back_still_masked(self):
        widget = ModernClustrixWidget()
        first = widget.widgets["profile_dropdown"].value
        other = next(
            name for name in widget.profile_manager.get_profile_names() if name != first
        )
        widget.widgets["env_vars"].value = f"DB_PASSWORD={self.TYPED}"

        widget.widgets["profile_dropdown"].value = other
        assert widget.widgets["env_vars"].value == ""
        widget.widgets["profile_dropdown"].value = first

        assert widget.widgets["env_vars"].value == f"DB_PASSWORD={ENVIRONMENT_MASK}"
        assert self._held(widget) == {"DB_PASSWORD": self.TYPED}
        assert self.TYPED not in _every_state(widget)

    def test_applied_values_reach_the_configuration_and_nothing_else(self, capsys):
        widget, field = self._typed(f"DB_PASSWORD={self.TYPED}")

        told = _click(widget, "apply_btn", capsys)

        assert pill(widget) == "applied"
        assert get_config().environment_variables == {"DB_PASSWORD": self.TYPED}
        assert "environment variables" in told, "said to be session-only"
        assert self.TYPED not in told + _every_state(widget)
        assert field.value == f"DB_PASSWORD={ENVIRONMENT_MASK}"

    def test_no_typed_secret_of_any_kind_is_in_any_control_s_state(self, capsys):
        widget = ModernClustrixWidget()
        widget.widgets["password"].value = "pw-" + self.TYPED
        widget.widgets["hf_token"].value = "hf-" + self.TYPED
        widget.widgets["env_vars"].value = (
            f"A=env-{self.TYPED}\nnot a line {self.TYPED}"
        )
        _click(widget, "apply_btn", capsys)
        widget.widgets["env_vars"].value = f"A={ENVIRONMENT_MASK}\nB=again-{self.TYPED}"
        _click(widget, "add_profile_btn", capsys)

        assert self.TYPED not in _every_state(widget)


class TestAHeldSecretCanBeDropped:
    """#176 M2. The field is always empty, so emptying it forgot nothing,
    and Duplicate copied the held password into the new profile."""

    @pytest.mark.parametrize("key", ["password", "hf_token"])
    def test_forget_is_offered_only_while_something_is_held_and_drops_it(self, key):
        from clustrix.modern_notebook_widget import SECRET_PLACEHOLDERS

        widget = ModernClustrixWidget()
        button = widget.widgets[f"{key}_forget"]
        assert button.layout.display == "none"

        widget.widgets[key].value = "typed-by-the-user"
        assert button.layout.display == ""

        button.click()

        assert widget.secret(key) == ""
        assert widget._config_data_from_widgets()[key] is None
        assert widget.widgets[key].placeholder == SECRET_PLACEHOLDERS[key]
        assert button.layout.display == "none"

    def test_the_forget_buttons_are_in_the_layout_beside_their_fields(self):
        widget = ModernClustrixWidget()
        shown = _in_layout(widget.get_widget())

        for key in ("password", "hf_token"):
            assert id(widget.widgets[f"{key}_forget"]) in shown
            assert "cx-forget" in widget.widgets[f"{key}_forget"]._dom_classes

    def test_duplicate_does_not_carry_a_held_password_or_token(self, capsys):
        widget = ModernClustrixWidget()
        original = widget.widgets["profile_dropdown"].value
        # ssh, because a local profile holds no host to copy.
        widget.widgets["cluster_type"].value = "ssh"
        widget.widgets["password"].value = "typed-password"
        widget.widgets["hf_token"].value = "typed-token"
        widget.widgets["host"].value = "login.example.edu"

        told = _click(widget, "add_profile_btn", capsys)

        copy = widget.widgets["profile_dropdown"].value
        assert copy != original
        assert widget.widgets["host"].value == "login.example.edu", "the rest is copied"
        assert widget.secret("password") == "" and widget.secret("hf_token") == ""
        saved = widget.profile_manager.profiles[copy]
        assert saved.password is None and saved.hf_token is None
        assert "password and token" in told and "not copied" in told
        assert "typed-password" not in told and "typed-token" not in told

    def test_duplicate_says_nothing_about_secrets_when_none_was_held(self, capsys):
        widget = ModernClustrixWidget()

        told = _click(widget, "add_profile_btn", capsys)

        assert "not copied" not in told
