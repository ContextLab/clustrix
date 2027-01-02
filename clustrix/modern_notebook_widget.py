"""The notebook configuration widget: choose where ``@cluster`` runs.

What the widget does lives here; how it looks lives in ``widget_style``.
"""

import contextlib
import html
import io
import logging
import os
import re
import ssl
import warnings
from contextlib import contextmanager
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    TYPE_CHECKING,
)

if TYPE_CHECKING:
    import ipywidgets as widgets

try:
    import ipywidgets as widgets  # noqa: F811
    from IPython.display import display

    IPYTHON_AVAILABLE = True
except ImportError:
    IPYTHON_AVAILABLE = False
    widgets = None  # type: ignore

import json

import yaml

from dataclasses import asdict, replace
from pathlib import Path

from .config import (
    DEFAULT_CLUSTER_TYPE,
    ClusterConfig,
    SUPPORTED_CLUSTER_TYPES,
    config_document,
    UndecodableConfigError,
    display_location,
    read_settings,
    configure,
    default_cores_were_given,
    display_url,
    get_config,
    get_config_dir,
    mirrors_local_environment,
    replication_was_given,
    shown_key,
    split_config_kwargs,
    split_plain_environment_variable,
)
from .utils import MEMORY_PATTERN
from .profile_manager import (
    NOT_APPLIED_FROM_A_PROFILE,
    ProfileManager,
    _mkdir_private,
)
from .hf_jobs import DEFAULT_FLAVOR as HF_DEFAULT_FLAVOR
from .hf_jobs import (
    AUTO_RESOURCE_GROUP,
    CLONE_ENVIRONMENT_LABEL,
    PACKAGES_LABEL,
    RESOURCE_GROUP_FIELD_LABEL,
    HFJobsManager,
    SeveralResourceGroupsError,
    job_namespace,
)
from .ssh_security import HostKeyVerificationError, trust_offered_host_key
from .widget_controls import set_choice
from .widget_style import STYLESHEET

logger = logging.getLogger(__name__)

#: Profile holding whatever clustrix was already configured to do when the
#: widget opened, so the live state is visible instead of contradicted.
LIVE_PROFILE_NAME = "Current configuration"

#: Default profile bundle. Deliberately not clustrix.yml, which is the
#: library's own config file and a different format.
DEFAULT_PROFILE_STORE = "profiles.yml"

#: Every ClusterConfig field this widget can set, across all backends. Apply
#: resets exactly these and leaves the rest of the configuration untouched, so
#: settings with no control here survive. A test asserts this stays equal to
#: the union of what _config_data_from_widgets actually produces.
WIDGET_MANAGED_FIELDS = frozenset(
    {
        "cluster_type",
        "default_cores",
        "default_memory",
        "default_time",
        "default_partition",
        "cluster_host",
        "cluster_port",
        "username",
        "password",
        "key_file",
        "password_env_var",
        "use_env_password",
        "remote_work_dir",
        "hf_namespace",
        "hf_resource_group_id",
        "hf_flavor",
        "hf_job_timeout",
        "hf_token",
        "hf_allow_gpu_flavors",
        "replicate_local_environment",
        "cleanup_on_success",
        "plain_environment_variables",
        "environment_variables",
        "module_loads",
        "pre_execution_commands",
        "cluster_packages",
    }
)


#: Where a Hugging Face job runs when no namespace is set: HfApi.run_job
#: takes ``namespace=None`` as ``whoami()["name"]``.
# bandit B105: a UI label, not a password.
HF_TOKEN_ACCOUNT = "the token's own account"  # nosec B105


#: What an empty secret field says, and what it says once something has been
#: entered and moved out of it.
SECRET_PLACEHOLDERS = {
    # bandit B105: a UI placeholder, not a password.
    "password": "this session only, never saved",  # nosec B105
    # bandit B105: a UI placeholder, not a token.
    "hf_token": "blank: HF_TOKEN or `hf auth login`",  # nosec B105
}
# bandit B105: a UI label, not a password.
SECRET_HELD = "entered; kept in memory only"  # nosec B105


#: A shell-safe environment variable name.
ENVIRONMENT_VARIABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: The function the "Run test job" button runs on the cluster. Kept as
#: source, not as a def, because it has to survive being shipped to a worker
#: that has never heard of clustrix (see utils.make_portable_function).
_TEST_JOB_SOURCE = '''
def test_job():
    """Tiny, dependency-free proof that the whole path works.

    Reports where it ran, so the caller can see it was not here.
    """
    import platform
    import sys

    return {
        "answer": sum(range(101)),
        "host": platform.node(),
        "python": sys.version.split()[0],
    }
'''


#: One line per backend saying what choosing it means. Shown under the
#: selector, because the four names alone do not say where the code will run
#: or who pays for it.
BACKEND_DESCRIPTIONS = {
    "local": (
        "Runs on this machine. The loop of a function marked parallel=True is "
        "divided among worker processes, one for each of the CPUs asked for "
        "below (empty or -1: every CPU). NVIDIA GPUs are given to them in turn. "
        "Memory and time limits are not enforced here."
    ),
    "ssh": "Runs on one remote machine over SSH, with no scheduler.",
    "slurm": "Submits a batch job to a SLURM scheduler over SSH.",
    "huggingface": (
        "Runs in a HuggingFace Jobs container, billed to the namespace below."
    ),
}

#: How each backend is written on its tile: (name, the few words under it).
#: A backend added to SUPPORTED_CLUSTER_TYPES without an entry here still
#: gets a tile, labelled with its raw name.
BACKEND_TILES = {
    "local": ("Local", "This machine"),
    "ssh": ("SSH", "One remote host"),
    "slurm": ("SLURM", "Batch scheduler"),
    "huggingface": ("Hugging Face", "Cloud containers"),
}

#: Controls whose values make up the configuration on screen. Editing any of
#: them makes the form differ from what ``@cluster`` is using.
FORM_CONTROLS = (
    "cluster_type",
    "cpus",
    "ram",
    "time",
    "partition",
    "host",
    "port",
    "username",
    "ssh_key_file",
    "password",
    "local_env_var",
    "home_dir",
    "hf_namespace",
    "hf_resource_group",
    "hf_flavor",
    "hf_timeout",
    "hf_token",
    "hf_allow_gpu",
    "clone_env",
    "cleanup",
    "plain_env_vars",
    "env_vars",
    "modules",
    "packages",
    "pre_exec_commands",
)

#: Hardware the HuggingFace section offers, cheapest first. Not exhaustive and
#: not validated: a saved flavor that is not listed is added to the menu when
#: it is loaded (see widget_controls.set_choice).
HF_FLAVORS = (
    "cpu-basic",
    "cpu-upgrade",
    "cpu-performance",
    "cpu-xl",
    "t4-small",
    "t4-medium",
    "l4x1",
    "a10g-small",
    "a100-large",
    "h200",
)

STATUS_STATES = ("idle", "busy", "ok", "error")

#: Above this, a core count is a typo rather than a request.
MAX_PLAUSIBLE_CORES = 4096

#: ``default_cores`` as nobody set it: every CPU for a local loop, four for
#: each ssh or slurm job (``config._CoresNotGiven``). An empty CPUs field.
UNSET_CORES = ClusterConfig().default_cores

#: ``replicate_local_environment`` as nobody set it: the checkbox then shows
#: what the backend on screen does (``config.mirrors_local_environment``).
UNSET_REPLICATION = ClusterConfig().replicate_local_environment


def _cores_given(value: Any) -> bool:
    """Whether a ``default_cores`` value is one somebody chose.

    :func:`clustrix.config.default_cores_were_given` asks this of a
    configuration; the form also holds values that are not on one yet.
    """
    return type(value) is not type(UNSET_CORES)


def _comparable(data: Mapping[str, Any]) -> Dict[str, Any]:
    """``data`` as compared for "the same settings".

    The unset ``default_cores`` equals 4 under ``==``, but only a 4 that was
    written caps a local loop at four workers, so the two must not compare
    equal: Revert, the header pill and adopting the live configuration all
    ask this question. The unset ``replicate_local_environment`` equals
    ``True`` in the same way, and is not that on HuggingFace.
    """
    cores = data.get("default_cores")
    mirror = data.get("replicate_local_environment")
    return {
        **data,
        "default_cores": (_cores_given(cores), cores),
        "replicate_local_environment": (replication_was_given(mirror), mirror),
    }


def _is_walltime(text: str) -> bool:
    """True for ``MM``, ``MM:SS``, ``HH:MM:SS`` or ``D-HH[:MM[:SS]]``."""
    match = re.fullmatch(r"(?:(\d+)-)?(\d+)(?::(\d{1,2}))?(?::(\d{1,2}))?", text)
    if not match:
        return False
    return all(part is None or int(part) < 60 for part in match.groups()[2:])


#: The two environment-variable fields, by the names on their labels. Every
#: message about either says which one it means in these words.
PLAIN_ENVIRONMENT_LABEL = "Environment variables"
# bandit B105: a UI label, not a password.
SECRET_ENVIRONMENT_LABEL = "Secret environment variables"  # nosec B105

#: The line under each of the two fields: where its contents go.
PLAIN_ENVIRONMENT_HINT = (
    "<b>Saved</b> in the profile file and shown here as typed, so put "
    "nothing secret in it."
)
SECRET_ENVIRONMENT_HINT = (
    # bandit B105: a UI hint, not a password.
    "<b>Never saved.</b> Held in memory for this session and masked once you "  # nosec B105
    "leave the field. Delete a line to forget it."
)

#: What the secret environment-variable field shows in place of a value it
#: holds.
ENVIRONMENT_MASK = "\u2022\u2022\u2022\u2022"

#: Said when a line had to be dropped without being shown back.
ENVIRONMENT_LINE_REMOVED = (
    f"A line in {SECRET_ENVIRONMENT_LABEL} was not NAME=value. It was removed "
    "without being shown again, in case it was a secret: write it as "
    "NAME=value."
)


def _merge_environment_edit(
    text: str, held: Mapping[str, Optional[str]]
) -> Tuple[Dict[str, Optional[str]], List[str]]:
    """Fold what is now in the secret-variable field into what is held.

    The field never shows a value back: once a line is committed its value
    is kept in memory and the line reads ``NAME=\u2022\u2022\u2022\u2022`` (see
    ``ModernClustrixWidget._environment``). So the text that arrives here
    is a mix of masked lines and freshly typed ones, and each line means:

    ``NAME=<mask>``
        unchanged -- ``NAME`` keeps the value held for it. If nothing is
        held under that name but exactly one held name is missing from the
        text, the line is that variable renamed and takes its value.
    ``NAME=anything else``
        a new variable, or a new value for ``NAME``. ``NAME=`` is an empty
        value. A value that still has mask characters in it is a mask that
        was typed into, not a value: what was held stays.
    ``NAME``
        a name with no value yet; kept on screen and reported.
    anything else without ``=``
        removed, and said to have been: it cannot be told from a secret.

    A held name that no line mentions was deleted. Names are kept as typed,
    valid or not, so a mistyped one can be corrected in place;
    ``_environment_problems`` is what objects to them.

    Returns the new mapping, in the order of the lines (``None`` for a name
    without a value), and what the user has to be told.
    """
    merged: Dict[str, Optional[str]] = {}
    notes: List[str] = []
    orphans: List[str] = []
    for line in text.splitlines():
        entry = line.strip()
        if not entry:
            continue
        name, separator, value = entry.partition("=")
        name = name.strip()
        if not separator:
            if ENVIRONMENT_VARIABLE_NAME.match(entry):
                merged[entry] = None
            elif ENVIRONMENT_LINE_REMOVED not in notes:
                notes.append(ENVIRONMENT_LINE_REMOVED)
        elif value == ENVIRONMENT_MASK:
            if held.get(name) is None:
                orphans.append(name)
            merged[name] = held.get(name)
        elif ENVIRONMENT_MASK[0] in value:
            merged[name] = held.get(name)
            notes.append(
                f"{name}: the dots stand for a value that is held, not for "
                "text to edit. To change it, replace everything after the = "
                "with the new value. Nothing was changed."
            )
        else:
            merged[name] = value
    gone = [
        name for name, value in held.items() if value is not None and name not in merged
    ]
    if len(orphans) == 1 and len(gone) == 1:
        merged[orphans[0]] = held[gone[0]]
    return merged, notes


def _environment_problems(held: Mapping[str, Optional[str]]) -> List[str]:
    """What is wrong with the variables held, in words that name no value."""
    problems = []
    for name, value in held.items():
        if not ENVIRONMENT_VARIABLE_NAME.match(name):
            problems.append(
                f"{SECRET_ENVIRONMENT_LABEL}: the name {name!r} is not "
                "NAME=value with a name made of letters, digits and "
                "underscores"
            )
        elif value is None:
            problems.append(
                f"{SECRET_ENVIRONMENT_LABEL}: {name} has no value: write "
                f"{name}=value"
            )
    return problems


def _plain_environment_lines(text: str) -> List[str]:
    """The entries typed into the plain-variable field, one per line."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _plain_environment_names(lines: Iterable[str]) -> List[str]:
    """The name each well-formed ``NAME=value`` line sets, in order."""
    names = []
    for line in lines:
        try:
            names.append(split_plain_environment_variable(line)[0])
        except ValueError:
            continue  # reported by _plain_environment_problems
    return names


def _plain_environment_problems(lines: Iterable[str]) -> List[str]:
    """What is wrong with the plain variables, quoting each bad line.

    The line is shown back: this field is saved and displayed as typed, so
    nothing in it is being kept out of sight.
    """
    problems = []
    for line in lines:
        try:
            split_plain_environment_variable(line)
        except ValueError:
            problems.append(
                f"{PLAIN_ENVIRONMENT_LABEL}: the line {line!r} is not "
                "NAME=value with a name made of letters, digits and "
                "underscores"
            )
    return problems


def _names_in_words(names: List[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _repeated_name_notes(plain: List[str], secret: Mapping[str, Any]) -> List[str]:
    """What the user should know about a name that is set more than once.

    Nothing here is an error -- the configuration accepts both -- but one of
    the two values is not the one the job gets, and that must not be a
    surprise.
    """
    notes = []
    repeated = sorted({name for name in plain if plain.count(name) > 1})
    if repeated:
        notes.append(
            f"{_names_in_words(repeated)}: set more than once in "
            f"{PLAIN_ENVIRONMENT_LABEL}. The job gets the last one."
        )
    shared = [name for name in dict.fromkeys(plain) if name in secret]
    if shared:
        notes.append(
            f"{_names_in_words(shared)}: set in both {PLAIN_ENVIRONMENT_LABEL} "
            f"and {SECRET_ENVIRONMENT_LABEL}. The job gets the secret value; "
            "the other is saved with the profile and used only when no secret "
            "one is held."
        )
    return notes


class ModernClustrixWidget:
    """Notebook form for choosing where ``@cluster`` runs.

    ``self.widgets`` maps a name to each control, so code and tests can read
    or set a field without walking the layout; ``get_widget()`` returns the
    one container that holds them all.

    Three states are kept apart, because confusing them is how a form like
    this misleads:

    * what ``@cluster`` is using -- the live configuration, named in the
      header and compared against by the *applied* pill;
    * what each profile holds on disk;
    * what is on screen, a **draft** of the selected profile. Editing never
      changes a profile; **Apply** does, and makes it live in the same step.
      A draft survives switching to another profile and back, for the life
      of the widget, and **Revert** throws it away.
    """

    def __init__(self, profile_manager: Optional[ProfileManager] = None):
        if not IPYTHON_AVAILABLE:
            raise ImportError(
                "IPython and ipywidgets are required for the widget interface"
            )

        self.profile_manager = profile_manager or ProfileManager()
        # Set while the widget is writing values into its own controls, so the
        # resulting change events are not mistaken for edits by the user.
        self._suspend_profile_capture = False
        # Unapplied edits, per profile name, as _config_data_from_widgets
        # produced them. Held in memory only.
        self._drafts: Dict[str, Dict[str, Any]] = {}
        #: What was typed into a secret field. It is moved here, and the
        #: field emptied, as soon as the browser reports it: Jupyter can save
        #: the form's state into the notebook file ("Save Widget State
        #: Automatically"), and a password left in the field would be saved
        #: with it, in plain text.
        self._secrets: Dict[str, str] = {key: "" for key in SECRET_PLACEHOLDERS}
        #: The secret environment variables, by name as typed, in the order
        #: typed; ``None`` for a name still waiting for its value. Held here
        #: for the same reason as ``_secrets`` -- ``DB_PASSWORD=...`` is a
        #: password -- while the field shows each name with its value
        #: masked. A name is not a secret and stays readable; a value never
        #: goes back into the field. The *plain* variables are not here:
        #: they live in their own field like any other text.
        self._environment: Dict[str, Optional[str]] = {}
        #: What the last edit of that field did that the user has to be
        #: told once: a line removed, a mask typed into.
        self._environment_notes: List[str] = []
        # Set while the masked text is being written into the field.
        self._writing_environment = False
        # What the form read as just after the selected profile was loaded.
        self._baseline: Dict[str, Any] = {}
        # The refused connection whose host key the user is being asked
        # about, and the button to press again once it is trusted.
        self._untrusted_host: Optional[HostKeyVerificationError] = None
        self._retry_after_trust: Optional[str] = None
        # The profile whose deletion is awaiting a second click.
        self._delete_armed_for: Optional[str] = None
        # The settings with no control that the last Apply took from its
        # profile, so the next Apply of another profile can take them back.
        self._carried_by_last_apply: Dict[str, Any] = {}
        # Whether the profile on screen set no flavor at all (neither
        # hf_flavor nor its older spelling hf_hardware) and nobody has chosen
        # one in the menu since; see _config_data_from_widgets.
        self._packages_with_options: List[Any] = []
        self._flavor_unset = True
        # Whether the profile on screen, or the user since, chose whether the
        # local packages are installed; if not, the backend decides.
        self._replication_given = False
        self.widgets: Dict[str, Any] = {}

        self._create_controls()
        self._container = self._create_layout()
        self._setup_observers()
        self._adopt_live_configuration()
        self._update_ui_for_cluster_type()
        self._refresh_state()

    # -- construction ----------------------------------------------------

    @staticmethod
    def _text(description: str, placeholder: str = "", mono: bool = False):
        control = widgets.Text(
            description=description,
            placeholder=placeholder,
            # Commit on blur or Enter rather than on every keystroke: each
            # commit re-evaluates the whole form.
            continuous_update=False,
        )
        control.add_class("cx-field")
        if mono:
            control.add_class("cx-mono")
        return control

    @staticmethod
    def _button(label: str, tooltip: str, primary: bool = False):
        button = widgets.Button(description=label, tooltip=tooltip)
        if primary:
            button.add_class("cx-primary")
        return button

    def _create_controls(self) -> None:
        """Create every control, named, with no layout decisions."""
        w = self.widgets

        # Profile
        w["profile_dropdown"] = widgets.Dropdown(
            description="Saved profile",
            options=self.profile_manager.get_profile_names(),
            value=self.profile_manager.active_profile,
        )
        w["profile_name"] = self._text("Rename to")
        w["profile_name"].value = self.profile_manager.active_profile or ""
        w["add_profile_btn"] = self._button(
            "Duplicate", "Save what is on screen as a new profile"
        )
        w["revert_btn"] = self._button(
            "Revert", "Discard the edits on screen and show the profile as saved"
        )
        w["remove_profile_btn"] = self._button("Delete", "Delete this profile")
        w["remove_profile_btn"].add_class("cx-danger")
        w["profile_state"] = widgets.HTML()
        w["profile_state"].add_class("cx-hint")
        # Typeable, so a file that does not exist yet can be saved to, and a
        # picker over the bundles that do exist, so loading one does not mean
        # remembering where it went.
        w["config_filename"] = widgets.Combobox(
            description="Profiles file (to move profiles between machines)",
            value=DEFAULT_PROFILE_STORE,
            options=self._discover_config_files(),
            placeholder=f"{DEFAULT_PROFILE_STORE}, or a path",
            ensure_option=False,
            continuous_update=False,
        )
        w["save_btn"] = self._button(
            "Export", "Write every saved profile to this file (no credentials)"
        )
        w["load_btn"] = self._button(
            "Import", "Replace every profile with the ones in this file"
        )

        # Backend and resources
        w["cluster_type"] = widgets.ToggleButtons(
            options=[
                (BACKEND_TILES.get(name, (name, ""))[0], name)
                for name in SUPPORTED_CLUSTER_TYPES
            ],
            value="local",
            tooltips=[
                BACKEND_TILES.get(name, (name, ""))[1]
                for name in SUPPORTED_CLUSTER_TYPES
            ],
        )
        w["cluster_type"].add_class("cx-backend")
        w["backend_hint"] = widgets.HTML()
        w["backend_hint"].add_class("cx-hint")
        # Text, not IntText: an IntText always holds a number, so an unset
        # default_cores opened as 4 and Apply made it a real 4. Empty means
        # unset; the placeholder says what that means for the backend.
        w["cpus"] = self._text("CPUs per job")
        w["ram"] = self._text("Memory per job", "e.g. 16GB")
        w["time"] = self._text("Time limit per job", "HH:MM:SS")
        w["partition"] = self._text("Partition", "the scheduler's default")

        # SSH connection (ssh and slurm)
        w["host"] = self._text("Host", "login.cluster.example.edu")
        w["port"] = widgets.IntText(description="Port", value=22)
        w["username"] = self._text("Username")
        w["ssh_key_file"] = self._text(
            "SSH key file", "blank: ssh-agent and default keys", mono=True
        )
        w["password"] = self._secret_field("password", "Password")
        w["password_forget"] = self._forget_button("password", "password")
        w["local_env_var"] = self._text(
            "…or the environment variable that holds the password",
            "MY_CLUSTER_PASSWORD",
            mono=True,
        )
        w["home_dir"] = self._text(
            "Directory on the host for job files",
            ClusterConfig().remote_work_dir,
            mono=True,
        )
        w["auto_setup_ssh"] = self._button(
            "Set up SSH key",
            "Generate a key and install it on the host, using the password "
            "above once",
        )
        w["refresh_keys"] = widgets.Checkbox(
            description="Replace a key that already works", value=False, indent=False
        )

        # HuggingFace Jobs
        w["hf_namespace"] = self._text("Namespace", "your username, or an organisation")
        w["hf_resource_group"] = self._text(
            RESOURCE_GROUP_FIELD_LABEL,
            f"optional: whose monthly limit applies, or {AUTO_RESOURCE_GROUP}",
        )
        w["hf_group_find"] = self._button(
            "Find my groups", "Look up this account's groups in the namespace above"
        )
        w["hf_group_choice"] = widgets.Dropdown(description="Your resource groups")
        w["hf_group_choice"].layout.display = "none"
        w["hf_flavor"] = widgets.Dropdown(
            description="Hardware", options=list(HF_FLAVORS), value=HF_FLAVORS[0]
        )
        w["hf_timeout"] = self._text("Time limit per job", "e.g. 30m, 2h")
        w["hf_token"] = self._secret_field(
            "hf_token", "Token (this session only, never saved)"
        )
        w["hf_token_forget"] = self._forget_button("hf_token", "token")
        w["hf_allow_gpu"] = widgets.Checkbox(
            description="Allow GPU hardware, which is billed per second",
            value=False,
            indent=False,
        )

        # Advanced
        w["clone_env"] = widgets.Checkbox(
            description=CLONE_ENVIRONMENT_LABEL,
            value=True,
            indent=False,
        )
        w["cleanup"] = widgets.Checkbox(
            description="Delete job files on the host after success",
            value=True,
            indent=False,
        )
        # Two fields, because one cannot be both readable and safe: what is
        # typed into the first is saved and shown, what is typed into the
        # second is neither.
        w["plain_env_vars"] = widgets.Textarea(
            description=PLAIN_ENVIRONMENT_LABEL,
            placeholder="NAME=value, one per line",
            rows=3,
            continuous_update=False,
        )
        w["plain_env_hint"] = widgets.HTML(PLAIN_ENVIRONMENT_HINT)
        w["env_vars"] = widgets.Textarea(
            description=SECRET_ENVIRONMENT_LABEL,
            placeholder="NAME=value, one per line; never saved",
            rows=3,
            # One report when the field is left: its values are moved out
            # and masked on that report, which must not happen mid-word.
            continuous_update=False,
        )
        w["env_vars"].observe(self._on_environment_edit, names="value")
        w["env_hint"] = widgets.HTML(SECRET_ENVIRONMENT_HINT)
        for key in ("plain_env_hint", "env_hint"):
            w[key].add_class("cx-hint")
        w["modules"] = self._text(
            "Modules to load", "space-separated, e.g. python/3.11 cuda", mono=True
        )
        w["packages"] = widgets.Textarea(
            description=PACKAGES_LABEL,
            placeholder="one per line, e.g. torch==2.15.0",
            rows=3,
            continuous_update=False,
        )
        w["pre_exec_commands"] = widgets.Textarea(
            description="Shell commands to run before the job",
            placeholder="one per line, e.g. source ~/setup.sh",
            rows=3,
            continuous_update=False,
        )

        # Actions and feedback
        w["advanced_toggle"] = self._button(
            "Advanced settings", "Show or hide environment and module settings"
        )
        w["test_connect_btn"] = self._button(
            "Test connection", "Connect and authenticate, without running a job"
        )
        w["test_submit_btn"] = self._button(
            "Run test job", "Run one tiny job end to end and show where it ran"
        )
        w["apply_btn"] = self._button(
            "Apply",
            "Save this profile and make @cluster use it from now on",
            primary=True,
        )
        w["trust_host_btn"] = self._button(
            "Trust this host",
            "Record the host key shown above in known_hosts, then try again",
        )
        w["trust_host_btn"].layout.display = "none"
        w["applied_pill"] = widgets.HTML()
        w["status_pill"] = widgets.HTML()
        w["in_use"] = widgets.HTML()
        w["output"] = widgets.Output()
        w["output"].add_class("cx-output")

        for key in (
            "profile_dropdown",
            "config_filename",
            "cpus",
            "port",
            "password",
            "hf_flavor",
            "hf_group_choice",
            "hf_token",
            "plain_env_vars",
            "env_vars",
            "packages",
            "pre_exec_commands",
        ):
            w[key].add_class("cx-field")
        for key in ("refresh_keys", "hf_allow_gpu", "clone_env", "cleanup"):
            w[key].add_class("cx-check")

    @staticmethod
    def _row(*cells: Tuple[Any, str]):
        """A wrapping row. Each cell is ``(control, flex)``.

        ``flex`` is a CSS ``grow shrink basis`` triple: the basis is the width
        below which the cell wraps to its own line, so the form reflows in a
        narrow panel instead of clipping.
        """
        for control, flex in cells:
            control.layout.flex = flex
        row = widgets.Box([control for control, _ in cells])
        row.add_class("cx-row")
        return row

    def _with_forget(self, key: str):
        """A secret field with its Forget button beside it."""
        self.widgets[key].layout.flex = "1 1 auto"
        box = widgets.Box([self.widgets[key], self.widgets[f"{key}_forget"]])
        box.add_class("cx-secret")
        return box

    def _with_hint(self, key: str, hint_key: str):
        """A field with its one line of explanation directly under it."""
        box = widgets.Box([self.widgets[key], self.widgets[hint_key]])
        box.add_class("cx-stack")
        return box

    @staticmethod
    def _group(*buttons: Any):
        """Buttons that stay together when the row around them wraps."""
        group = widgets.Box(list(buttons))
        group.add_class("cx-group")
        return group

    @staticmethod
    def _section(heading: str, *children: Any):
        title = widgets.HTML(f"<div class='cx-heading'>{html.escape(heading)}</div>")
        section = widgets.VBox([title, *children])
        section.add_class("cx-section")
        return section

    def _create_layout(self):
        """Arrange the controls. The only place that knows what goes where."""
        w = self.widgets
        fixed = "0 0 auto"

        brand = widgets.Box(
            [widgets.HTML("<span class='cx-title'>Clustrix</span>"), w["in_use"]]
        )
        brand.add_class("cx-brand")
        header = widgets.Box([brand, w["applied_pill"]])
        header.add_class("cx-header")

        profile = self._section(
            "Profile",
            self._row(
                (w["profile_dropdown"], "2 1 190px"),
                (w["profile_name"], "2 1 190px"),
                (
                    self._group(
                        w["add_profile_btn"], w["revert_btn"], w["remove_profile_btn"]
                    ),
                    fixed,
                ),
            ),
            w["profile_state"],
        )

        w["resources_row"] = self._row(
            (w["cpus"], "1 1 110px"),
            (w["ram"], "1 1 110px"),
            (w["time"], "1 1 110px"),
            (w["partition"], "1 1 110px"),
        )
        resources = self._section(
            "Where to run",
            self._row((w["cluster_type"], "1 1 100%")),
            w["backend_hint"],
            w["resources_row"],
        )

        w["remote_section"] = self._section(
            "SSH connection",
            self._row(
                (w["host"], "3 1 240px"),
                (w["port"], "0 1 80px"),
                (w["username"], "2 1 140px"),
            ),
            self._row(
                (self._with_forget("password"), "1 1 240px"),
                (w["local_env_var"], "1 1 240px"),
            ),
            self._row((w["ssh_key_file"], "1 1 240px")),
            self._row((w["auto_setup_ssh"], fixed), (w["refresh_keys"], "1 1 240px")),
            self._row((w["home_dir"], "1 1 240px")),
        )

        w["hf_section"] = self._section(
            "HuggingFace Jobs",
            self._row(
                (w["hf_namespace"], "2 1 200px"),
                (w["hf_flavor"], "1 1 140px"),
                (w["hf_timeout"], "1 1 140px"),
            ),
            self._row(
                (w["hf_resource_group"], "1 1 240px"),
                (w["hf_group_find"], fixed),
                (w["hf_group_choice"], "1 1 240px"),
            ),
            self._row((self._with_forget("hf_token"), "1 1 240px")),
            self._row((w["hf_allow_gpu"], "1 1 240px")),
        )

        w["environment_row"] = self._row(
            (self._with_hint("plain_env_vars", "plain_env_hint"), "1 1 240px"),
            (self._with_hint("env_vars", "env_hint"), "1 1 240px"),
        )
        w["environment_row"].add_class("cx-pair")
        w["advanced_section"] = self._section(
            "Advanced",
            self._row((w["clone_env"], "1 1 240px"), (w["cleanup"], "1 1 240px")),
            self._row((w["packages"], "1 1 240px")),
            self._row((w["modules"], "1 1 240px")),
            w["environment_row"],
            self._row((w["pre_exec_commands"], "1 1 240px")),
            self._row(
                (w["config_filename"], "1 1 240px"),
                (self._group(w["save_btn"], w["load_btn"]), fixed),
            ),
        )
        w["advanced_section"].layout.display = "none"

        action_row = widgets.Box(
            [
                w["advanced_toggle"],
                self._group(
                    w["test_connect_btn"], w["test_submit_btn"], w["apply_btn"]
                ),
            ]
        )
        action_row.add_class("cx-row")
        action_row.add_class("cx-actions")
        result_bar = widgets.Box(
            [widgets.HTML("<div class='cx-heading'>Result</div>"), w["status_pill"]]
        )
        result_bar.add_class("cx-result-bar")
        actions = widgets.VBox(
            [action_row, result_bar, w["output"], w["trust_host_btn"]]
        )
        actions.add_class("cx-section")
        w["trust_host_btn"].layout.margin = "10px 0 0 0"
        w["trust_host_btn"].layout.align_self = "flex-start"

        body = widgets.VBox(
            [
                profile,
                resources,
                w["remote_section"],
                w["hf_section"],
                w["advanced_section"],
                actions,
            ]
        )
        body.add_class("cx-body")

        # The stylesheet travels inside the widget, so it arrives wherever
        # the widget is displayed. It used to be emitted with display() from
        # the constructor, which put it in whichever cell happened to
        # *construct* the widget -- and nowhere at all when that cell's
        # output was cleared.
        container = widgets.VBox([widgets.HTML(STYLESHEET), header, body])
        container.add_class("clustrix-widget")
        return container

    def _setup_observers(self) -> None:
        w = self.widgets
        w["profile_dropdown"].observe(self._on_profile_change, names="value")
        w["profile_name"].observe(self._on_rename_profile, names="value")
        w["add_profile_btn"].on_click(self._on_add_profile)
        w["revert_btn"].on_click(self._on_revert_profile)
        w["remove_profile_btn"].on_click(self._on_remove_profile)
        w["save_btn"].on_click(self._on_save_config)
        w["load_btn"].on_click(self._on_load_config)
        w["cluster_type"].observe(self._on_cluster_type_change, names="value")
        w["advanced_toggle"].on_click(self._on_toggle_advanced)
        w["auto_setup_ssh"].on_click(self._on_auto_setup_ssh)
        w["test_connect_btn"].on_click(self._on_test_connect)
        w["test_submit_btn"].on_click(self._on_test_submit)
        w["apply_btn"].on_click(self._on_apply_config)
        w["trust_host_btn"].on_click(self._on_trust_host)
        w["hf_group_find"].on_click(self._on_find_groups)
        w["hf_group_choice"].observe(self._on_group_chosen, names="value")
        for key in FORM_CONTROLS:
            w[key].observe(self._on_field_edit, names="value")

    # -- display ---------------------------------------------------------

    def get_widget(self) -> "widgets.Widget":
        """The widget's single container, for ``display()``."""
        return self._container

    def display(self) -> None:
        """Display the widget in the notebook."""
        display(self._container)

    @staticmethod
    def _pill(state: str, text: str) -> str:
        if state not in STATUS_STATES:
            raise ValueError(
                f"Unknown status state {state!r}; expected one of {STATUS_STATES}"
            )
        return f"<span class='cx-pill cx-pill-{state}'>{html.escape(text)}</span>"

    def set_status(self, state: str, text: str) -> None:
        """Report the outcome of the last action, beside the console.

        This is *not* the header pill. That one answers a different question
        -- is what is on screen what ``@cluster`` is using? -- and a green
        "connected" up there read as "applied" when nothing had been.
        """
        self.widgets["status_pill"].value = self._pill(state, text)
        output = self.widgets["output"]
        for other in STATUS_STATES:
            output.remove_class(f"cx-state-{other}")
        output.add_class(f"cx-state-{state}")

    def _clear_result(self) -> None:
        """Forget the last action's outcome: the form it described has changed."""
        self.widgets["status_pill"].value = ""
        output = self.widgets["output"]
        output.clear_output()
        for other in STATUS_STATES:
            output.remove_class(f"cx-state-{other}")
        self._forget_untrusted_host()
        self.widgets["hf_group_choice"].layout.display = "none"

    def _forget_untrusted_host(self) -> None:
        self._untrusted_host = None
        self._retry_after_trust = None
        self.widgets["trust_host_btn"].layout.display = "none"

    def _show_configuration_in_use(self) -> None:
        """Say in the header what ``@cluster`` will do right now."""
        live = get_config()
        if live.cluster_type == "huggingface":
            where = f"Hugging Face ({job_namespace(live) or HF_TOKEN_ACCOUNT})"
        elif live.cluster_type in ("ssh", "slurm") and live.cluster_host:
            where = f"{live.cluster_type} on {live.cluster_host}"
        else:
            # ssh or slurm with no host runs on this machine, exactly as
            # `local` does (see decorator._choose_execution_mode), so say what
            # will happen rather than echo a backend name that will not.
            where = "this machine"
        self.widgets["in_use"].value = (
            "<span class='cx-in-use'>@cluster currently runs on "
            f"<b>{html.escape(where)}</b></span>"
        )

    def _form_matches_live_configuration(self) -> bool:
        """True when pressing Apply would change nothing ``@cluster`` does."""
        settings, _ = split_config_kwargs(
            self._config_data_for_backend(), reset_fields=WIDGET_MANAGED_FIELDS
        )
        live = _comparable(asdict(get_config()))
        return all(live[name] == value for name, value in _comparable(settings).items())

    def _is_edited(self) -> bool:
        """True when the form differs from the selected profile as saved."""
        return _comparable(self._config_data_from_widgets()) != _comparable(
            self._baseline
        )

    def _refresh_state(self) -> None:
        """Bring every indicator in line with the form, the profile and live."""
        w = self.widgets
        self._show_configuration_in_use()
        if self._form_matches_live_configuration():
            w["applied_pill"].value = self._pill("ok", "in use")
        else:
            w["applied_pill"].value = self._pill("idle", "not applied")

        edited = self._is_edited()
        w["revert_btn"].disabled = not edited
        w["profile_state"].value = (
            "Edited. <b>Apply</b> saves these changes to the profile and uses "
            "them; <b>Revert</b> discards them."
            if edited
            else ""
        )
        w["remove_profile_btn"].disabled = (
            len(self.profile_manager.get_profile_names()) <= 1
        )
        self._disarm_delete()

    def _split_user_at_host(self) -> None:
        """Accept ``alice@login.example.edu`` typed or pasted into Host."""
        w = self.widgets
        user, at, host = str(w["host"].value).strip().rpartition("@")
        if not at or not user or not host:
            return
        self._suspend_profile_capture = True
        try:
            w["host"].value = host
            w["username"].value = user
        finally:
            self._suspend_profile_capture = False

    def _on_field_edit(self, change) -> None:
        if self._suspend_profile_capture:
            return
        if change.get("owner") is self.widgets["host"]:
            self._split_user_at_host()
        if change.get("owner") is self.widgets["hf_flavor"]:
            # A flavor chosen in the menu is saved even when it is the one
            # an unset profile was showing.
            self._flavor_unset = False
        if change.get("owner") is self.widgets["clone_env"]:
            self._replication_given = True
        # Whatever the console says was about the form as it was.
        self._clear_result()
        self._mark_invalid(())
        owner = change.get("owner")
        if owner is self.widgets["env_vars"] and self._environment_notes:
            self._report("error", "check the variables", *self._environment_notes)
            self._mark_invalid(("env_vars",))
        elif owner in (self.widgets["env_vars"], self.widgets["plain_env_vars"]):
            overlap = self._environment_overlap_notes()
            if overlap:
                self._report("idle", "same name twice", *overlap)
        self._refresh_state()

    def _update_ui_for_cluster_type(self) -> None:
        """Show the controls the chosen backend reads, and say what it does."""
        w = self.widgets
        cluster_type = w["cluster_type"].value

        def show(key: str, visible: bool) -> None:
            w[key].layout.display = None if visible else "none"

        if not self._replication_given:
            self._show_replication(UNSET_REPLICATION)
        show("remote_section", cluster_type in ("ssh", "slurm"))
        show("hf_section", cluster_type == "huggingface")
        # HuggingFace Jobs takes its size from the hardware choice and its
        # limit from its own timeout; CPUs, memory and walltime are not read.
        show("resources_row", cluster_type != "huggingface")
        show("partition", cluster_type == "slurm")
        # Nothing to connect to, and a job "here" proves nothing.
        show("test_connect_btn", cluster_type != "local")
        w["cpus"].placeholder = (
            "all CPUs" if cluster_type == "local" else str(int(UNSET_CORES))
        )
        w["backend_hint"].value = html.escape(
            BACKEND_DESCRIPTIONS.get(cluster_type, "")
        )

    def _show_replication(self, value: Any) -> None:
        """Tick the local-packages box if a job of the backend on screen gets
        them, ``value`` being the setting."""
        shown = ClusterConfig(
            cluster_type=self.widgets["cluster_type"].value,
            replicate_local_environment=value,
        )
        previous = self._suspend_profile_capture
        self._suspend_profile_capture = True
        try:
            self.widgets["clone_env"].value = mirrors_local_environment(shown)
        finally:
            self._suspend_profile_capture = previous
        self._replication_given = replication_was_given(value)

    def _on_cluster_type_change(self, change) -> None:
        self._update_ui_for_cluster_type()

    def _on_toggle_advanced(self, button) -> None:
        section = self.widgets["advanced_section"]
        opening = section.layout.display == "none"
        section.layout.display = None if opening else "none"
        self.widgets["advanced_toggle"].description = (
            "Hide advanced settings" if opening else "Advanced settings"
        )

    #: Buttons that start something. While one runs they are all disabled:
    #: the kernel is busy, and a click then would queue silently behind it.
    ACTION_BUTTONS = (
        "apply_btn",
        "test_connect_btn",
        "test_submit_btn",
        "auto_setup_ssh",
        "save_btn",
        "load_btn",
        "add_profile_btn",
        "remove_profile_btn",
        "revert_btn",
        "trust_host_btn",
        "hf_group_find",
    )

    @contextmanager
    def _action(self, key: str, busy_label: str, busy_status: str) -> Iterator[None]:
        """Run the action behind button ``key``: clear, show progress, restore.

        The console is cleared first so the result on screen is always the
        result of the button just pressed.
        """
        w = self.widgets
        self._clear_result()
        button = w[key]
        original = button.description
        was_disabled = {name: w[name].disabled for name in self.ACTION_BUTTONS}
        for name in self.ACTION_BUTTONS:
            w[name].disabled = True
        button.description = busy_label
        self.set_status("busy", busy_status)
        try:
            with w["output"]:
                yield
        finally:
            button.description = original
            for name, disabled in was_disabled.items():
                w[name].disabled = disabled
            self._refresh_state()

    def _report(self, state: str, status: str, *lines: str) -> None:
        """Replace the console's contents with ``lines`` and say how it went."""
        self._clear_result()
        with self.widgets["output"]:
            print("\n".join(lines))
        self.set_status(state, status)

    def _adopt_live_configuration(self) -> None:
        """Open showing the configuration clustrix is actually using.

        A session that had already called ``configure(...)`` must not open on
        an unrelated profile: the form would contradict the library, and
        Apply would overwrite the real configuration with whatever happened
        to be on screen. A live configuration that differs from the shipped
        defaults becomes its own profile, visible in the dropdown next to
        the templates.
        """
        live = get_config()
        if _comparable(asdict(live)) != _comparable(asdict(ClusterConfig())):
            # Never overwrite a profile of this name left by an earlier
            # session: it may hold settings the live config does not. One
            # that holds exactly what this one would save is the same
            # profile, and is reused. Compared as saved, because a profile
            # comes back without the secrets the live configuration holds,
            # and comparing those made every opening add another profile.
            def as_saved(config: ClusterConfig) -> Dict[str, Any]:
                return _comparable(config_document(config))

            existing = self.profile_manager.get_profile_names()
            earlier = [
                n
                for n in existing
                if n == LIVE_PROFILE_NAME or n.startswith(f"{LIVE_PROFILE_NAME} (")
            ]
            name = next(
                (
                    n
                    for n in earlier
                    if as_saved(self.profile_manager.load_profile(n)) == as_saved(live)
                ),
                "",
            )
            if not name:
                name = LIVE_PROFILE_NAME
                suffix = 2
                while name in existing:
                    name = f"{LIVE_PROFILE_NAME} ({suffix})"
                    suffix += 1
            self._save_profile(name, live)
            self._show_profile(name)
        elif self.profile_manager.active_profile:
            self._show_profile(self.profile_manager.active_profile)

    # -- profiles ----------------------------------------------------------

    def _save_profile(self, name: str, config: ClusterConfig) -> None:
        """Save ``config`` as profile ``name``.

        ProfileManager warns, once, that secrets are not written to disk. In
        a notebook a warning lands as a red block above the form, away from
        where the user is looking, so that one warning is taken out of the
        stream here and said in the console instead -- by
        ``_session_only_note``, on every Apply rather than once. Any other
        warning is passed on untouched.
        """
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.profile_manager.save_profile(name, config)
        for warning in caught:
            if "Profiles are not a credential store" not in str(warning.message):
                warnings.warn_explicit(
                    warning.message,
                    warning.category,
                    warning.filename,
                    warning.lineno,
                )

    def _session_only_note(self) -> Optional[str]:
        """Name what Apply did *not* write to disk, if anything.

        Passwords, tokens and the secret environment variables are withheld
        from the profile store: clustrix cannot tell a setting from a
        credential in a variable's value, so it writes none of them. The
        plain environment variables are written, and are not named here.
        """
        held = [
            label
            for label, value in (
                ("the password", self.secret("password")),
                ("the token", self.secret("hf_token")),
                ("secret environment variables", self._environment),
            )
            if value
        ]
        if not held:
            return None
        return (
            "Kept for this session only, never written to disk: "
            + ", ".join(held)
            + "."
        )

    def _update_profile_dropdown(self) -> None:
        """Re-read the profile names; the active profile stays selected."""
        previous = self._suspend_profile_capture
        self._suspend_profile_capture = True
        try:
            self.widgets["profile_dropdown"].options = (
                self.profile_manager.get_profile_names()
            )
            self.widgets["profile_dropdown"].value = self.profile_manager.active_profile
            self.widgets["profile_name"].value = (
                self.profile_manager.active_profile or ""
            )
        finally:
            self._suspend_profile_capture = previous

    def _show_profile(self, name: str) -> None:
        """Put profile ``name`` on screen: as saved, then any draft over it."""
        config = self.profile_manager.set_active_profile(name)
        self._update_profile_dropdown()
        self._suspend_profile_capture = True
        try:
            self._load_config_to_widgets(config)
            self._baseline = self._config_data_from_widgets()
            draft = self._drafts.get(name)
            if draft is not None:
                self._load_data_to_widgets(draft)
            self._update_ui_for_cluster_type()
        finally:
            self._suspend_profile_capture = False
        self._mark_invalid(())
        self._refresh_state()

    def _keep_draft(self, name: Optional[str]) -> None:
        """Remember unapplied edits to ``name`` for when it is shown again."""
        if not name:
            return
        if self._is_edited():
            self._drafts[name] = self._config_data_from_widgets()
        else:
            self._drafts.pop(name, None)

    def _on_profile_change(self, change) -> None:
        if self._suspend_profile_capture:
            return
        # `change["old"]` is the profile being left; its edits are kept as a
        # draft, not written to it.
        self._keep_draft(change.get("old"))
        self._clear_result()
        if change["new"]:
            self._show_profile(change["new"])

    def _on_revert_profile(self, button) -> None:
        name = self.widgets["profile_dropdown"].value
        if not name:
            return
        self._drafts.pop(name, None)
        self._clear_result()
        self._show_profile(name)

    def _on_rename_profile(self, change) -> None:
        if self._suspend_profile_capture:
            return
        old_name = self.widgets["profile_dropdown"].value
        new_name = (change["new"] or "").strip()
        if not old_name:
            return
        if new_name == old_name:
            # Only whitespace differed; show the name as it is.
            self._update_profile_dropdown()
            return
        self._keep_draft(old_name)
        try:
            if not new_name:
                raise ValueError("A profile needs a name")
            self.profile_manager.rename_profile(old_name, new_name)
        except (ValueError, OSError) as e:
            self._show_profile(old_name)
            self._report("error", "not renamed", f"Could not rename '{old_name}': {e}")
            return
        if old_name in self._drafts:
            self._drafts[new_name] = self._drafts.pop(old_name)
        self._clear_result()
        self._show_profile(new_name)

    def _on_add_profile(self, button) -> None:
        current = self.widgets["profile_dropdown"].value
        if not current:
            return
        try:
            # What is on screen becomes the new profile; the one it was
            # copied from keeps what it had. A password, a token and the
            # secret environment variables are the exception: they were
            # entered for one profile, and a copy that quietly holds them
            # too would offer them to whatever host the copy is then pointed
            # at. The plain environment variables are settings like any
            # other and go with the copy.
            left_behind = [
                label
                for label, held in (
                    ("password", self.secret("password")),
                    ("token", self.secret("hf_token")),
                    ("secret environment variables", self._environment),
                )
                if held
            ]
            config = replace(
                self._get_config_from_widgets(),
                password=None,
                hf_token=None,
                environment_variables={},
            )
            new_name = self.profile_manager.clone_profile(current)
            self._save_profile(new_name, config)
        except (ValueError, TypeError, OSError) as e:
            self._report(
                "error", "not duplicated", f"Could not duplicate '{current}': {e}"
            )
            return
        self._drafts.pop(current, None)
        self._show_profile(new_name)
        self._report(
            "ok",
            "profile created",
            f"Created profile '{new_name}' from what was on screen.",
            "Give it a name of your own in 'Rename to'.",
            *(
                [
                    f"The {_names_in_words(left_behind)} entered for "
                    f"'{current}': not copied, and no longer held. Enter "
                    "again what is needed."
                ]
                if left_behind
                else []
            ),
        )

    def _disarm_delete(self) -> None:
        self._delete_armed_for = None
        button = self.widgets["remove_profile_btn"]
        button.description = "Delete"
        button.remove_class("cx-armed")

    def _on_remove_profile(self, button) -> None:
        """Delete the selected profile -- on the second click.

        There is no undo, and the button sits beside two harmless ones, so
        the first click only arms it. Anything else the user does disarms it.
        """
        current = self.widgets["profile_dropdown"].value
        if not current:
            return
        delete_button = self.widgets["remove_profile_btn"]
        if self._delete_armed_for != current:
            self._delete_armed_for = current
            delete_button.description = "Confirm delete"
            delete_button.add_class("cx-armed")
            return
        try:
            self.profile_manager.remove_profile(current)
        except (ValueError, OSError) as e:
            self._report("error", "not deleted", f"Could not delete '{current}': {e}")
            return
        self._drafts.pop(current, None)
        remaining = self.profile_manager.get_profile_names()
        self._show_profile(self.profile_manager.active_profile or remaining[0])
        self._report("ok", "profile deleted", f"Deleted profile '{current}'.")

    # -- profile files -----------------------------------------------------

    def _discover_config_files(self) -> List[str]:
        """Profile files the user could plausibly want, newest first.

        Looks where saves land (the clustrix config directory) and where a
        notebook is usually rooted (the working directory), so picking a file
        does not require remembering where it went.
        """
        found: List[str] = []
        seen = set()
        for directory, keep_full_path in (
            (get_config_dir(), False),
            (Path.cwd(), True),
        ):
            try:
                entries = [
                    path
                    for pattern in ("*.yml", "*.yaml", "*.json")
                    for path in directory.glob(pattern)
                ]
            except OSError:
                continue

            # A broken symlink has no st_mtime, and sorting outside the try
            # meant one in the working directory raised FileNotFoundError
            # before the widget could open.
            def _age(path: Path) -> float:
                try:
                    return -path.stat().st_mtime
                except OSError:
                    return 0.0

            for path in sorted(entries, key=_age):
                if not self._looks_like_a_profile_bundle(path):
                    continue
                label = str(path) if keep_full_path else path.name
                if label not in seen:
                    seen.add(label)
                    found.append(label)
        if DEFAULT_PROFILE_STORE not in seen:
            found.insert(0, DEFAULT_PROFILE_STORE)
        return found

    @staticmethod
    def _looks_like_a_profile_bundle(path: Path) -> bool:
        """True for files this widget could actually load.

        A working tree is full of YAML that has nothing to do with clustrix --
        .pre-commit-config.yaml, .readthedocs.yaml, coverage.json -- and
        offering them in a Load menu invites an error instead of a choice.
        Cheap to check: the files are small and there are few of them.
        """
        try:
            # is_file() first: a FIFO named *.yml passed the size check and
            # then blocked forever in open(), with no writer, so constructing
            # the widget never returned. It also rejects directories and
            # devices. 256KB is generous for a profile bundle -- the old 5MB
            # ceiling let a 1.7MB YAML cost eight seconds of startup.
            if not path.is_file() or path.stat().st_size > 256_000:
                return False
            data = read_settings(path, found=True, report=False).document
        except (OSError, UndecodableConfigError) as exc:
            # Not the same answer as the one below, and the difference is the
            # whole point. This file was never read, so "it is not a profile
            # bundle" is a guess: it may be exactly the profile store the user
            # is looking for, sitting behind a permission bit or a dead
            # automount. It still cannot be offered -- loading it would fail
            # too -- but the reason has to be audible, because the symptom is
            # a Load menu that is silently missing the entry the user wants.
            logger.warning(
                "Could not read %s, so it is not being offered in the profile "
                "list (%s). This is a failure to read the file, not evidence "
                "that it holds no profiles.",
                path,
                exc,
            )
            return False
        except (yaml.YAMLError, ValueError) as exc:
            # Read in full and it is not parseable, so it is genuinely not a
            # profile bundle. A real answer, and a quiet one: a working tree
            # is full of YAML that has nothing to do with clustrix.
            logger.debug("Not offering %s as a profile file: %s", path, exc)
            return False
        return isinstance(data, dict) and isinstance(data.get("profiles"), dict)

    def _refresh_config_files(self) -> None:
        """Re-scan, preserving whatever the user typed or chose."""
        chosen = self.widgets["config_filename"].value
        self.widgets["config_filename"].options = self._discover_config_files()
        self.widgets["config_filename"].value = chosen

    @staticmethod
    def _resolve_config_path(filename: str) -> str:
        """Anchor a bare config filename to the clustrix config directory.

        `save_to_file("clustrix.yml")` resolves against the current working
        directory, so the file lands wherever the notebook happened to be
        started -- for the test suite, that was the repository root. A path
        that names a directory, or an absolute one, is respected as written.
        """
        if not filename or not filename.strip():
            # Not clustrix.yml: that is the library's own configuration file,
            # in a different format.
            filename = DEFAULT_PROFILE_STORE
        filename = filename.strip()
        if os.path.isabs(filename) or os.sep in filename:
            return os.path.expanduser(filename)
        config_dir = get_config_dir()
        # 0700 at every level: mkdir(parents=True) leaves ~/.clustrix at the
        # umask default, and traversing it is enough to reach the profile
        # store inside it by name.
        _mkdir_private(config_dir)
        return str(config_dir / filename)

    def _on_save_config(self, button) -> None:
        """Export every saved profile to the named file."""
        with self._action("save_btn", "Exporting…", "exporting…"):
            try:
                filename = self._resolve_config_path(
                    self.widgets["config_filename"].value
                )
                self.profile_manager.save_to_file(filename)
            except (ValueError, OSError, yaml.YAMLError) as e:
                print(f"Could not export: {e}")
                self.set_status("error", "export failed")
                return
            self._refresh_config_files()
            count = len(self.profile_manager.get_profile_names())
            # A bare filename resolves under the clustrix config directory, so
            # the full path is the only way to tell where it went.
            print(f"Exported {count} profile(s) to {filename}")
            print("Passwords and tokens are never written to this file.")
            if self._is_edited() or self._drafts:
                print("Edits that have not been applied are not included.")
            self.set_status("ok", "exported")

    def _on_load_config(self, button) -> None:
        """Replace every profile with the ones in the named file."""
        with self._action("load_btn", "Importing…", "importing…"):
            try:
                filename = self._resolve_config_path(
                    self.widgets["config_filename"].value
                )
                # The picker is populated by globbing the working directory,
                # so a bundle that a cloned repository ships is *offered* by
                # the widget rather than named by the user: ``found=True``,
                # so it is classified as ``ProfileManager._restore``'s store
                # is, not as the user's explicit choice.
                self.profile_manager.load_from_file(filename, found=True)
            except (ValueError, OSError, yaml.YAMLError, json.JSONDecodeError) as e:
                print(f"Could not import: {e}")
                self.set_status("error", "import failed")
                return
            self._drafts.clear()
            names = self.profile_manager.get_profile_names()
            self._show_profile(self.profile_manager.active_profile or names[0])
            print(
                f"Imported {len(names)} profile(s) from "
                f"{display_location(filename)}:"
            )
            print("  " + ", ".join(names))
            self.set_status("ok", "imported")

    # -- apply and test ----------------------------------------------------

    def _mark_invalid(self, keys: Iterable[str]) -> None:
        """Outline exactly the controls named in ``keys`` as needing attention."""
        wanted = set(keys)
        for key in FORM_CONTROLS:
            control = self.widgets[key]
            if key in wanted:
                control.add_class("cx-invalid")
            else:
                control.remove_class("cx-invalid")

    def _refuse_if_invalid(self, verb: str) -> bool:
        """Say what is wrong with the form, and where; True when something is."""
        problems = self._validation_problems()
        self._mark_invalid(key for key, _ in problems)
        if not problems:
            return False
        print(f"Cannot {verb} this configuration. The outlined fields need fixing:")
        for _, problem in problems:
            print(f"  - {problem}")
        self.set_status("error", "invalid")
        return True

    def _on_apply_config(self, button) -> None:
        self._apply_form()

    def _apply_form(self) -> bool:
        """Save the form to its profile and make ``@cluster`` use it.

        What **Apply** does, and :meth:`apply`. True when it was applied.
        """
        with self._action("apply_btn", "Applying…", "applying…"):
            if self._refuse_if_invalid("apply"):
                return False
            name = self.widgets["profile_dropdown"].value
            try:
                if name:
                    self._save_profile(name, self._get_config_from_widgets())
                # Reset the fields this widget manages, then apply what is on
                # screen. Merging only the non-empty values left a previous
                # Apply's host in place after switching to a local profile;
                # replacing the configuration wholesale discarded settings
                # that have no control here. ``reset_fields`` does neither.
                settings, unrecognised = split_config_kwargs(
                    self._config_data_for_backend(),
                    reset_fields=WIDGET_MANAGED_FIELDS,
                )
                # What the profile sets that has no control here goes live
                # with it, where it differs from the default; a setting made
                # from code that the profile has no opinion on is left alone.
                defaults = asdict(ClusterConfig())
                carried: Dict[str, Any] = {}
                for field, value in self._settings_without_a_control().items():
                    if (
                        field not in NOT_APPLIED_FROM_A_PROFILE
                        and value != defaults[field]
                    ):
                        settings[field] = value
                        carried[field] = value
                # What an earlier Apply carried from *another* profile goes
                # back to its default, unless code has changed it since: it
                # was that profile's setting, not this one's.
                live = get_config()
                if live.hf_hardware is not None:
                    # Shown and applied as hf_flavor; left set, it would be
                    # a second flavor that the form does not show.
                    settings["hf_hardware"] = None
                for field, value in self._carried_by_last_apply.items():
                    if field not in carried and getattr(live, field) == value:
                        settings[field] = defaults[field]
                configure(**settings)
                self._carried_by_last_apply = carried
            except (ValueError, TypeError, OSError) as e:
                print(f"Not applied: {e}")
                self.set_status("error", "not applied")
                return False
            if name:
                self._drafts.pop(name, None)
                self._baseline = self._config_data_from_widgets()

            # Read back what @cluster will actually see, rather than echoing
            # the form: fields the chosen backend ignores were just reset.
            live = get_config()
            print(f"Applied. New @cluster calls run on: {live.cluster_type}")
            if live.cluster_host:
                print(f"  host       {live.username}@{live.cluster_host}")
            if live.cluster_type == "huggingface":
                print(
                    f"  namespace  {job_namespace(live) or HF_TOKEN_ACCOUNT} "
                    f"({live.hf_flavor or live.hf_hardware or HF_DEFAULT_FLAVOR})"
                )
            else:
                cpus = f"{live.default_cores} CPUs"
                if live.cluster_type == "local" and (
                    live.default_cores == -1 or not default_cores_were_given(live)
                ):
                    cpus = "all CPUs"
                print(
                    f"  per job    {cpus}, {live.default_memory}, "
                    f"{live.default_time}"
                )
            if name:
                print(f"Saved to the profile '{name}'.")
            note = self._session_only_note()
            if note:
                print(note)
            for overlap in self._environment_overlap_notes():
                print(overlap)
            if unrecognised:
                print(
                    "Ignored, not a clustrix setting: "
                    + ", ".join(shown_key(name) for name in unrecognised)
                )
            self.set_status("ok", "applied")
        return True

    # -- from code ---------------------------------------------------------

    def load_url(
        self,
        url: str,
        name: Optional[str] = None,
        *,
        sha256: Optional[str] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> str:
        """Fetch the configuration at an ``https://`` URL into a profile and
        show it in the form. Returns the profile's name.

        Through ``ProfileManager.import_profile``. Without ``sha256`` the
        profile is untrusted (``CONFIG_SOURCE_URL``): what only a trusted
        source may set is removed with a warning, and no credential is
        offered to the host it names. With ``sha256`` the fetched bytes must
        have that SHA-256 digest, and then the profile counts as chosen by
        the calling code -- the digest fixes its content, as if its text had
        been typed into ``configure(...)`` -- so nothing is removed. A local
        path works too. Nothing is applied; :meth:`apply`, or the Apply
        button, does that. Raises what the fetch or the configuration
        raises.
        """
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            loaded = self.profile_manager.import_profile(
                url, name, sha256=sha256, ssl_context=ssl_context
            )
        ignored: List[str] = []
        for warning in caught:
            warnings.warn_explicit(
                warning.message, warning.category, warning.filename, warning.lineno
            )
            named = re.match(r"Ignoring (.+?) from the ", str(warning.message))
            if named:
                ignored += named[1].split(", ")
        # A draft of an earlier load under this name is not what was fetched.
        self._drafts.pop(loaded, None)
        self._show_profile(loaded)
        lines = [f"Loaded profile '{loaded}' from {display_url(url)}"]
        if ignored:
            lines.append(
                "Left out, because only you may choose them: "
                + ", ".join(ignored)
                + ". Fill in the ones you need."
            )
        lines.append("Nothing is in use until you press Apply.")
        self._report("ok", "loaded", *lines)
        return loaded

    def show_url(
        self,
        url: str,
        *,
        sha256: Optional[str] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> bool:
        """:meth:`load_url` for a widget that has to open all the same: what
        goes wrong is said in the Result box, and ``False`` returned."""
        try:
            self.load_url(url, sha256=sha256, ssl_context=ssl_context)
        except Exception as e:  # noqa: BLE001 - reported to the user below
            # Broad as in _on_test_connect: the network, TLS, the document and
            # the settings in it each fail with a type of their own.
            self._report(
                "error",
                "not loaded",
                f"The settings at {display_url(str(url))} were not loaded: {e}",
                "The form shows the settings it would show without them. Check "
                "that the address starts with https:// and is that of the file "
                "itself, not of a web page about it (on GitHub, the 'Raw' "
                "address). Then run clustrix.configurator(...) again, or fill in "
                "the form.",
            )
            return False
        return True

    def apply(self) -> ClusterConfig:
        """Press **Apply** from code: validate the form, save it to its
        profile and make it the live configuration. Returns that
        configuration.

        Exactly what the button does, so a notebook can apply what it shows
        without anyone clicking. Raises ``RuntimeError`` when the form was
        not applied; the widget's Result box says why.
        """
        if not self._apply_form():
            raise RuntimeError(
                "The widget did not apply this configuration; its Result box "
                "says why."
            )
        return get_config()

    @staticmethod
    def _check_connection(config: ClusterConfig) -> List[str]:
        """Reach the configured backend for real; return what was found.

        Raises when the backend cannot be reached or does not accept the
        credentials. Each branch goes through the same object a job would --
        ``ClusterExecutor`` for SSH, ``HFJobsManager`` for HuggingFace -- so a
        pass here means the job's own connection will be made the same way,
        with the same host-key policy and the same credential gate.
        """
        if config.cluster_type == "local":
            return ["Nothing to connect to: local jobs run on this machine."]

        if config.cluster_type == "huggingface":
            from .hf_spending import huggingface_spending, spending_line

            manager = HFJobsManager(config)
            account = manager.api.whoami()
            name = account.get("name", "unknown")
            lines = [f"Authenticated to HuggingFace as {name}."]
            namespaces = {name} | {org.get("name") for org in account.get("orgs", [])}
            namespace = job_namespace(config)
            if not namespace:
                lines.append(f"No namespace set: jobs run under {name}'s account.")
            elif namespace not in namespaces:
                lines.append(
                    f"Note: {namespace!r} is not this account or one of "
                    "its organisations; jobs there may be refused."
                )
            group = manager.resource_group()
            if group:
                lines.append(f"Jobs are billed to resource group {group['name']}.")
                lines.append(spending_line(huggingface_spending(config)))
            return lines

        from .executor import ClusterExecutor

        # The connection layers narrate each credential source they try. In
        # a console meant to answer "did it connect?", three paragraphs of
        # that ahead of the answer bury it, so it is collected and dropped;
        # a failure is reported by the exception, which says more.
        with contextlib.redirect_stdout(io.StringIO()):
            with ClusterExecutor(config) as executor:
                executor.connect()
                run = executor.connection_manager.execute_remote_command
                hostname, _ = run("hostname", check=True)
                lines = [
                    f"Connected to {config.cluster_host} as {config.username} "
                    f"(remote hostname: {hostname.strip()})."
                ]
                if config.cluster_type == "slurm":
                    version, _ = run("sbatch --version", check=True)
                    lines.append(f"Scheduler found: {version.strip()}.")
        return lines

    def _explain_failure(
        self, error: Exception, what: str, status: str, retry: str
    ) -> None:
        """Print why a connection or job failed, and offer the way forward.

        A host this machine has never connected to is the one failure every
        new user meets, and the remedy is a decision rather than a fix: the
        fingerprint is shown and a button offers to trust exactly that key,
        then presses ``retry`` -- the button that was being pressed -- again.
        """
        if isinstance(error, SeveralResourceGroupsError):
            self._offer_groups(error.organization, error.groups)
            return
        if not isinstance(error, HostKeyVerificationError):
            print(f"{what}: {type(error).__name__}: {error}")
            self.set_status("error", status)
            return
        self._untrusted_host = error
        self._retry_after_trust = retry
        self.widgets["trust_host_btn"].layout.display = None
        print(f"This machine has not connected to {error.hostname} before.")
        print(f"The host identified itself with the key:\n  {error.fingerprint}")
        print(
            "If that matches the fingerprint your cluster publishes, press "
            "'Trust this host'.\nIf it does not, stop: something may be "
            "impersonating the host."
        )
        self.set_status("error", "unknown host")

    def _offer_groups(self, organization: str, groups: List[Dict[str, str]]) -> None:
        """Have the user pick one of the account's groups from a list."""
        choice = self.widgets["hf_group_choice"]
        choice.unobserve(self._on_group_chosen, names="value")
        choice.options = [("Choose one…", "")] + [
            (f"{group['name']} ({group['id']})", group["id"]) for group in groups
        ]
        choice.value = ""
        choice.observe(self._on_group_chosen, names="value")
        choice.layout.display = None
        print(
            f"This account has {len(groups)} resource groups in {organization}: "
            + ", ".join(group["name"] for group in groups)
            + f".\nChoose the one that pays in '{choice.description}' above."
        )
        self.set_status("error", "choose a group")

    def _on_group_chosen(self, change) -> None:
        if not change["new"]:
            return
        label = self.widgets["hf_group_choice"].label
        self.widgets["hf_resource_group"].value = change["new"]
        self._report(
            "idle", "not applied", f"Resource group {label} chosen. Apply uses it."
        )

    def _on_find_groups(self, button) -> None:
        """Look up the account's resource groups in the namespace on screen."""
        with self._action("hf_group_find", "Looking…", "looking…"):
            config = self._config_for_backend()
            organization = job_namespace(config)
            if not organization:
                print(
                    "Enter the organization in 'Namespace' first: a resource group "
                    "belongs to one."
                )
                self.set_status("error", "no namespace")
                return
            try:
                groups = HFJobsManager(config).groups_in(organization)
            except Exception as e:  # noqa: BLE001 - as in _on_test_connect
                self._explain_failure(
                    e, "Could not look up groups", "not found", "hf_group_find"
                )
                return
            if len(groups) > 1:
                self._offer_groups(organization, groups)
            elif groups:
                self._suspend_profile_capture = True
                try:
                    self.widgets["hf_resource_group"].value = groups[0]["id"]
                finally:
                    self._suspend_profile_capture = False
                print(
                    f"This account has one resource group in {organization}: "
                    f"{groups[0]['name']}. Its ID is filled in; Apply uses it."
                )
                self.set_status("ok", "found")
            else:
                print(
                    f"This account has no resource group in {organization}. Leave "
                    f"'{RESOURCE_GROUP_FIELD_LABEL}' empty, or ask an administrator "
                    "of the organization to add it to one."
                )
                self.set_status("idle", "no group")

    def _on_trust_host(self, button) -> None:
        """Record the host key the user was just shown, then try again."""
        error, retry = self._untrusted_host, self._retry_after_trust
        if error is None or retry is None:
            return
        try:
            known_hosts = trust_offered_host_key(error)
        except OSError as e:
            self._report("error", "not trusted", f"Could not record the host key: {e}")
            return
        handlers = {
            "test_connect_btn": self._on_test_connect,
            "test_submit_btn": self._on_test_submit,
            "auto_setup_ssh": self._on_auto_setup_ssh,
        }
        handlers[retry](None)
        with self.widgets["output"]:
            print(f"Recorded the key for {error.hostname} in {known_hosts}.")

    def _on_test_connect(self, button) -> None:
        """Connect and authenticate to the backend on screen, without a job."""
        with self._action("test_connect_btn", "Testing…", "testing…"):
            if self._refuse_if_invalid("test"):
                return
            config = self._config_for_backend()
            try:
                lines = self._check_connection(config)
            except Exception as e:  # noqa: BLE001 - reported to the user below
                # Broad on purpose: this button exists to report *whatever*
                # stops a connection -- DNS, a refused host key, a rejected
                # token -- and each of those raises a different type from a
                # different library.
                self._explain_failure(
                    e, "Connection failed", "not connected", "test_connect_btn"
                )
                return
            print("\n".join(lines))
            self.set_status("ok", "connected")

    def _on_test_submit(self, button) -> None:
        """Run one small real job on the backend on screen and show the result.

        The job goes through exactly the path a real ``@cluster`` call takes.
        Earlier versions printed "4 test jobs executed" without calling an
        executor at all; a test that cannot fail tells you nothing.
        """
        with self._action("test_submit_btn", "Running…", "running…"):
            if self._refuse_if_invalid("run a job with"):
                return
            config = self._config_for_backend()
            # The test function imports nothing but the standard library. This
            # configuration is this call's own, neither saved nor live.
            config.replicate_local_environment = False

            from .executor import ClusterExecutor
            from .utils import make_portable_function, serialize_function

            # Compiled from source rather than referenced, so the worker does
            # not need clustrix installed to load it.
            test_job = make_portable_function(_TEST_JOB_SOURCE, "test_job")
            try:
                if config.cluster_type == "local":
                    # `local` has no scheduler; running in this process is
                    # what a local @cluster call does.
                    result = test_job()
                else:
                    with ClusterExecutor(config) as executor:
                        job_id = executor.submit_job(
                            serialize_function(test_job, (), {}),
                            {
                                "cores": config.default_cores,
                                "memory": config.default_memory,
                                "time": config.default_time,
                                "partition": config.default_partition,
                            },
                        )
                        print(f"Submitted job {job_id}; waiting for the result…")
                        if config.cluster_type == "huggingface":
                            group = executor.hf_jobs_manager.resource_group()
                            if group:
                                print(f"Billed to resource group {group['name']}.")
                        result = executor.wait_for_result(job_id)
            except Exception as e:  # noqa: BLE001 - reported to the user below
                # Broad for the same reason as _on_test_connect.
                self._explain_failure(
                    e, "Test job failed", "job failed", "test_submit_btn"
                )
                return

            print(f"Test job succeeded on {config.cluster_type}.")
            print(f"  ran on    {result.get('host')}")
            print(f"  python    {result.get('python')}")
            print(f"  returned  {result.get('answer')}  (expected 5050)")
            self.set_status("ok", "job completed")

    def _secret_field(self, key: str, description: str) -> "widgets.Password":
        """A field whose content is held here and not in the form."""
        field = widgets.Password(
            description=description,
            placeholder=SECRET_PLACEHOLDERS[key],
            # One report when the field is left, not one per keystroke: the
            # field is emptied on that report, which must not happen mid-word.
            continuous_update=False,
        )

        def typed(change) -> None:
            if change["new"]:
                self._set_secret(key, change["new"])

        field.observe(typed, names="value")
        return field

    def _forget_button(self, key: str, what: str):
        """The button that drops a held secret; shown only while one is held.

        The field is always empty, so emptying it cannot mean "forget what
        I entered" -- and without this, nothing did.
        """
        button = self._button("Forget", f"Forget the {what} entered for this session")
        button.add_class("cx-forget")
        button.layout.display = "none"

        def forget(_button) -> None:
            self._set_secret(key, "")
            self._clear_result()
            self._mark_invalid(())
            self._refresh_state()

        button.on_click(forget)
        return button

    def secret(self, key: str) -> str:
        """The password or token entered for this session, or ``""``."""
        return self._secrets[key]

    def _set_secret(self, key: str, value: str) -> None:
        self._secrets[key] = value
        field = self.widgets.get(key)
        if field is None:  # still being built
            return
        field.placeholder = SECRET_HELD if value else SECRET_PLACEHOLDERS[key]
        self.widgets[f"{key}_forget"].layout.display = "" if value else "none"
        if field.value:
            field.value = ""

    def _on_environment_edit(self, change) -> None:
        """Move what was typed into the secret-variables field out of it."""
        if self._writing_environment:
            return
        self._environment, self._environment_notes = _merge_environment_edit(
            change["new"], self._environment
        )
        self._show_environment()

    def _show_environment(self) -> None:
        """Write the held secret variables into their field, names only.

        Not an edit: the observers that treat a change of the field as one
        are told to look away while it is written.
        """
        shown = "\n".join(
            name if value is None else f"{name}={ENVIRONMENT_MASK if value else ''}"
            for name, value in self._environment.items()
        )
        writing, capturing = self._writing_environment, self._suspend_profile_capture
        self._writing_environment = self._suspend_profile_capture = True
        try:
            self.widgets["env_vars"].value = shown
        finally:
            self._writing_environment = writing
            self._suspend_profile_capture = capturing

    def _environment_variables(self) -> Dict[str, str]:
        """The held secret variables a job can be given: a valid name and a
        value."""
        return {
            name: value
            for name, value in self._environment.items()
            if value is not None and ENVIRONMENT_VARIABLE_NAME.match(name)
        }

    def _plain_environment_variables(self) -> List[str]:
        """The plain variables as typed, one ``NAME=value`` per entry.

        Every line, well-formed or not: this is the draft, and a mistyped
        line has to survive a profile switch to be corrected. Validation is
        what refuses it, and ``ClusterConfig`` refuses it again.
        """
        return _plain_environment_lines(self.widgets["plain_env_vars"].value)

    def _environment_overlap_notes(self) -> List[str]:
        """What to say about a variable the two fields set between them."""
        return _repeated_name_notes(
            _plain_environment_names(self._plain_environment_variables()),
            self._environment_variables(),
        )

    def _on_auto_setup_ssh(self, button) -> None:
        """Generate an SSH key and install it on the host on screen."""
        with self._action("auto_setup_ssh", "Setting up…", "setting up key…"):
            if self._refuse_if_invalid("set up a key for"):
                return
            password = self.secret("password")
            if not password:
                self._mark_invalid(("password",))
                print(
                    "Enter the account password first: it is used once, to "
                    "install the new key on the host."
                )
                self.set_status("error", "password needed")
                return

            from .ssh_utils import setup_ssh_keys

            config = self._config_for_backend()
            try:
                # Connect first, the way a job would. Key setup reports an
                # unknown host as a line of text; this reports it as the
                # decision it is, with the fingerprint and the button.
                self._check_connection(config)
            except Exception as e:  # noqa: BLE001 - reported to the user below
                self._explain_failure(
                    e, "Could not reach the host", "not connected", "auto_setup_ssh"
                )
                return

            with contextlib.redirect_stdout(io.StringIO()):
                result = setup_ssh_keys(
                    config, password, force_refresh=self.widgets["refresh_keys"].value
                )
            if not result["success"]:
                print(f"SSH key setup failed: {result['error']}")
                self.set_status("error", "key not set up")
                return

            # The key now works, so use it: leaving the password in place
            # would keep authenticating with the thing the key replaces.
            self._suspend_profile_capture = True
            try:
                self.widgets["ssh_key_file"].value = result["key_path"]
                self._set_secret("password", "")
            finally:
                self._suspend_profile_capture = False
            if result["key_already_existed"]:
                print(f"A key that already works was found:\n  {result['key_path']}")
            else:
                print(f"Installed a new key on the host:\n  {result['key_path']}")
            print("The SSH key file field now points at it. Press Apply to use it.")
            self.set_status("ok", "key ready")

    # -- form <-> configuration --------------------------------------------

    def _validation_problems(self) -> List[Tuple[str, str]]:
        """Every problem with the form, as ``(control, what is wrong)``.

        Checked here, before anything is sent anywhere, because the
        alternative is a job that fails on the cluster minutes later with an
        error that names none of it.
        """
        w = self.widgets
        problems: List[Tuple[str, str]] = []
        cluster_type = w["cluster_type"].value

        if cluster_type != "huggingface":
            cores = self._cores_on_screen()
            # -1 is meaningful: "use every core on the node". Empty is too.
            if not _cores_given(cores):
                pass
            elif not isinstance(cores, int) or cores == 0 or cores < -1:
                problems.append(
                    ("cpus", f"CPUs must be positive (or -1 for all); got {cores}")
                )
            elif cores > MAX_PLAUSIBLE_CORES:
                problems.append(
                    ("cpus", f"{cores} CPUs is more than any single job can use")
                )

            memory = str(w["ram"].value).strip()
            matched = MEMORY_PATTERN.match(memory)
            if not memory:
                problems.append(("ram", "Memory is required"))
            elif not matched or float(matched.group(1)) <= 0:
                # A bare number is accepted: clustrix reads it as gigabytes
                # everywhere else (utils.normalize_memory), and refusing here
                # what the library accepts would make a valid profile
                # impossible to apply from the form.
                problems.append(
                    (
                        "ram",
                        f"Memory {memory!r} is not a size; expected something "
                        "like '16GB' or '512MB', above zero",
                    )
                )

            walltime = str(w["time"].value).strip()
            if not walltime:
                problems.append(("time", "A time limit is required"))
            elif not _is_walltime(walltime):
                problems.append(
                    (
                        "time",
                        f"Time limit {walltime!r} is not a duration; expected "
                        "HH:MM:SS (or D-HH:MM:SS) with minutes and seconds "
                        "below 60",
                    )
                )

        if cluster_type in ("ssh", "slurm"):
            backend = BACKEND_TILES[cluster_type][0]
            if not str(w["host"].value).strip():
                problems.append(("host", f"{backend} needs a host"))
            if not str(w["username"].value).strip():
                problems.append(("username", f"{backend} needs a username"))
            port = w["port"].value
            if not isinstance(port, int) or not 1 <= port <= 65535:
                problems.append(
                    ("port", f"Port must be between 1 and 65535; got {port}")
                )

        if cluster_type == "huggingface":
            # No namespace is not a problem: Hugging Face then runs the job
            # under the token's own account, as configure() allows.
            timeout = str(w["hf_timeout"].value).strip()
            if timeout and not re.fullmatch(r"\d+(\.\d+)?[smhd]?", timeout):
                problems.append(
                    (
                        "hf_timeout",
                        f"Time limit {timeout!r} is not a duration; expected "
                        "something like '30m', '2h' or '1d'",
                    )
                )

        # What an edit *did* to the field (``_environment_notes``) was said
        # when it happened and is not repeated here: the field is consistent
        # again, and refusing Apply over it would leave no way to proceed.
        for problem in _plain_environment_problems(self._plain_environment_variables()):
            problems.append(("plain_env_vars", problem))
        for problem in _environment_problems(self._environment):
            problems.append(("env_vars", problem))

        return problems

    def _validate_widget_values(self) -> List[str]:
        """Every problem with what is currently on screen, in words."""
        return [problem for _, problem in self._validation_problems()]

    #: Fields that only mean something for particular backends. A profile
    #: keeps all of them so nothing is lost while editing, but the applied
    #: configuration must not carry them into a backend that ignores them --
    #: _choose_execution_mode routes on cluster_host, so a leftover host would
    #: send a "local" job to a cluster.
    #:
    #: The line is drawn by asking *what the value names*. Every field here
    #: names **this cluster**: the compute (cluster_host, cluster_port,
    #: remote_work_dir, hf_namespace, hf_flavor), who the job runs as there
    #: (username), the secret that opens that particular door (password,
    #: key_file, hf_token), and what it is allowed to spend there
    #: (hf_allow_gpu_flavors -- GPU flavors bill by the second, so the
    #: permission has to fail safe the moment the target changes). Point the
    #: widget at another backend and every one of them describes somewhere
    #: the job is no longer going.
    #:
    #: ``password_env_var``/``use_env_password`` name a *channel*: which
    #: environment variable a password is read from. Switching backend says
    #: nothing about that variable, so clearing it destroys a setting the
    #: switch had no opinion about -- which is exactly what Apply on a
    #: ``local`` profile used to do. TestACredentialChannelIsNotABackendSetting
    #: holds that in place.
    #:
    #: Stated as a rule that can be applied to the next field: **does the
    #: value stop being correct when the target changes?** Not "where does it
    #: live" -- ``key_file`` is a path on the machine clustrix runs on
    #: exactly as ``password_env_var`` is a variable name on it, so locality
    #: separates nothing and this comment must not be read as claiming it
    #: does. What separates them is what each is *bound* to, and that is a
    #: convention worth naming rather than assuming: one key per host. An SSH
    #: key authenticates you to one particular host -- ``~/.ssh/config`` binds
    #: ``IdentityFile`` inside a ``Host`` stanza for that reason -- so the key
    #: that opens one cluster is the wrong key for the next, and carrying it
    #: over is carrying a credential that cannot work. ``password_env_var`` is
    #: per *install*, not per host: clustrix reads exactly one variable name,
    #: it is the only way to supply a password without writing it to disk, and
    #: it is the variable's *contents* that differ per target, not its name.
    #: Change the target and the key file is wrong; change the target and the
    #: variable name is still right.
    #:
    #: Two tempting distinctions do *not* work, and neither may be used to
    #: move this line again. "It holds no secret" separates nothing:
    #: ``_NOT_ACTUALLY_SECRET`` deliberately keeps ``password_env_var`` and
    #: ``use_env_password`` out of ``SECRET_FIELDS``, so ``save_to_file``
    #: writes both in plaintext -- and ``key_file``, which stays backend-only,
    #: is likewise a name rather than a credential and is likewise written.
    #: "It cannot be recovered from disk" separates nothing either: no member
    #: of this set is unrecoverable, because the reset only clears the
    #: *setting* and every control still shows its value afterwards.
    BACKEND_ONLY_FIELDS = {
        ("slurm",): ("default_partition",),
        ("ssh", "slurm"): (
            "cluster_host",
            "cluster_port",
            "username",
            "password",
            "key_file",
            "remote_work_dir",
        ),
        ("huggingface",): (
            "hf_namespace",
            "hf_resource_group_id",
            "hf_flavor",
            "hf_job_timeout",
            "hf_token",
            "hf_allow_gpu_flavors",
        ),
    }

    def _config_data_for_backend(self) -> Dict[str, Any]:
        """What is on screen, with fields the chosen backend does not use
        reset to their defaults.

        The field's *real* default, from ``ClusterConfig()`` -- not ``None``.
        ``cluster_port`` is typed ``int`` and ``remote_work_dir`` is typed
        ``str``; handing either a ``None`` reads as "cleared" while leaving a
        configuration that fails at the first connection or path join.
        """
        data = self._config_data_from_widgets()
        defaults = asdict(ClusterConfig())
        cluster_type = data["cluster_type"]
        for applies_to, field_names in self.BACKEND_ONLY_FIELDS.items():
            if cluster_type not in applies_to:
                for name in field_names:
                    data[name] = defaults[name]
        return data

    def _settings_without_a_control(self) -> Dict[str, Any]:
        """What the selected profile holds that the form cannot show.

        ``ClusterConfig`` has many more fields than there are controls. A
        profile that sets one -- a poll interval, a setup timeout -- must
        keep it through Apply and Duplicate, which rebuild the profile from
        the form.
        """
        name = self.widgets["profile_dropdown"].value
        if name not in self.profile_manager.get_profile_names():
            return {}
        saved = asdict(self.profile_manager.load_profile(name))
        return {
            field: value
            for field, value in saved.items()
            # hf_hardware is shown, and saved, as hf_flavor.
            if field not in WIDGET_MANAGED_FIELDS and field != "hf_hardware"
        }

    def _config_for_backend(self) -> ClusterConfig:
        """The configuration a test or a job started from this form uses.

        The settings in ``NOT_APPLIED_FROM_A_PROFILE`` (host-key checking,
        the HuggingFace image) are the live configuration's, never the
        profile's: a profile does not apply them, and nothing checks them at
        use. "Test connection", "Run test job" and key setup all start here.
        """
        live = get_config()
        return ClusterConfig(
            **{
                **self._settings_without_a_control(),
                **self._config_data_for_backend(),
                **{field: getattr(live, field) for field in NOT_APPLIED_FROM_A_PROFILE},
            }
        )

    def _get_config_from_widgets(self) -> ClusterConfig:
        """The profile as it would be saved: the form over what it cannot show."""
        return ClusterConfig(
            **{
                **self._settings_without_a_control(),
                **self._config_data_from_widgets(),
            }
        )

    def _cores_on_screen(self) -> Any:
        """The CPUs field as ``default_cores``: :data:`UNSET_CORES` when it is
        empty, the number typed, or the text itself for validation to name."""
        text = str(self.widgets["cpus"].value).strip()
        if not text:
            return UNSET_CORES
        try:
            return int(text)
        except ValueError:
            return text

    def _config_data_from_widgets(self) -> Dict[str, Any]:
        """The configuration currently shown, as the fields the widget set.

        Every managed field, every time -- not just the current backend's --
        so that a profile keeps its SSH settings while its Hugging Face ones
        are being looked at. ``_config_data_for_backend`` is what narrows
        this to the backend in use.

        Text is stripped: a host pasted with a trailing space is the same
        host, and the error for the unstripped one ("Name or service not
        known") does not say why.
        """
        w = self.widgets

        def text(key: str) -> str:
            return str(w[key].value).strip()

        cluster_type = w["cluster_type"].value
        return {
            "cluster_type": cluster_type,
            "default_cores": self._cores_on_screen(),
            "default_memory": text("ram"),
            "default_time": text("time"),
            "default_partition": text("partition") or None,
            # SSH. A local configuration cannot name a host -- it would be
            # ignored, and ClusterConfig refuses it -- so the host stays on
            # screen, for switching back, but not in a local profile.
            "cluster_host": (
                None if cluster_type == DEFAULT_CLUSTER_TYPE else text("host") or None
            ),
            "cluster_port": w["port"].value,
            "username": text("username") or None,
            "password": self.secret("password") or None,
            "key_file": text("ssh_key_file") or None,
            "password_env_var": text("local_env_var"),
            # Naming the variable only takes effect if clustrix is also told
            # to look it up.
            "use_env_password": bool(text("local_env_var")),
            "remote_work_dir": text("home_dir") or ClusterConfig().remote_work_dir,
            # HuggingFace
            "hf_namespace": text("hf_namespace") or None,
            "hf_resource_group_id": text("hf_resource_group") or None,
            # The menu shows its first entry for a profile that chose no
            # flavor; saving that entry would add a setting nobody made. Any
            # flavor the profile set, or the user picked, is saved as shown.
            "hf_flavor": None if self._flavor_unset else w["hf_flavor"].value,
            "hf_job_timeout": text("hf_timeout") or None,
            "hf_token": self.secret("hf_token") or None,
            "hf_allow_gpu_flavors": bool(w["hf_allow_gpu"].value),
            # Advanced
            "replicate_local_environment": (
                bool(w["clone_env"].value)
                if self._replication_given
                else UNSET_REPLICATION
            ),
            "cleanup_on_success": bool(w["cleanup"].value),
            "plain_environment_variables": self._plain_environment_variables(),
            # Malformed lines are reported by validation; the valid ones are
            # still recorded so a typo does not cost the rest.
            "environment_variables": self._environment_variables(),
            # A package with pip options of its own is a mapping, which one
            # line cannot say; the profile's are kept as they are.
            "cluster_packages": [
                line.strip()
                for line in w["packages"].value.splitlines()
                if line.strip()
            ]
            + self._packages_with_options,
            "module_loads": w["modules"].value.replace(",", " ").split(),
            "pre_execution_commands": [
                line.strip()
                for line in w["pre_exec_commands"].value.splitlines()
                if line.strip()
            ],
        }

    def _load_config_to_widgets(self, config: ClusterConfig) -> None:
        """Show ``config`` in the controls."""
        self._load_data_to_widgets(asdict(config))

    def _load_data_to_widgets(self, data: Mapping[str, Any]) -> None:
        """Show configuration ``data`` in the controls.

        The exact inverse of ``_config_data_from_widgets``, field for field,
        including resetting a control when ``data`` does not set its field:
        a control left holding the previous profile's value is how settings
        migrated between profiles. It takes a mapping rather than a
        ``ClusterConfig`` so that a draft -- which may hold a value the
        config class would refuse -- can be put back on screen as typed.
        """
        w = self.widgets
        defaults = ClusterConfig()

        # cluster_type is the one field with an enforced domain, so this menu
        # is authoritative; everything reaching here has passed
        # SUPPORTED_CLUSTER_TYPES already.
        w["cluster_type"].value = data["cluster_type"]

        def number(field: str, fallback: int) -> int:
            # `or` would turn a draft's 0 into the default; only a missing
            # value falls back.
            value = data.get(field)
            return fallback if value is None else value

        cores = data.get("default_cores")
        w["cpus"].value = (
            str(cores) if cores is not None and _cores_given(cores) else ""
        )
        w["ram"].value = str(data.get("default_memory") or defaults.default_memory)
        w["time"].value = str(data.get("default_time") or defaults.default_time)
        w["partition"].value = data.get("default_partition") or ""

        # SSH
        w["host"].value = data.get("cluster_host") or ""
        w["port"].value = number("cluster_port", defaults.cluster_port)
        w["username"].value = data.get("username") or ""
        self._set_secret("password", data.get("password") or "")
        # Empty, never a placeholder path: a key file that is set is tried
        # first, and a made-up one shadows the password.
        w["ssh_key_file"].value = data.get("key_file") or ""
        w["local_env_var"].value = data.get("password_env_var") or ""
        w["home_dir"].value = data.get("remote_work_dir") or ""

        # HuggingFace. set_choice, not assignment: hf_flavor is not
        # validated, so a saved value newer than this menu must widen it
        # rather than make the widget unopenable.
        w["hf_namespace"].value = data.get("hf_namespace") or ""
        w["hf_resource_group"].value = data.get("hf_resource_group_id") or ""
        # hf_hardware is the older spelling and is what a job uses when
        # hf_flavor is unset, so the menu shows it; Apply then writes it as
        # hf_flavor and clears hf_hardware.
        flavor = data.get("hf_flavor") or data.get("hf_hardware")
        set_choice(w["hf_flavor"], flavor or HF_FLAVORS[0])
        # After the menu is set: setting it counts as a choice otherwise.
        self._flavor_unset = not flavor
        w["hf_timeout"].value = data.get("hf_job_timeout") or ""
        self._set_secret("hf_token", data.get("hf_token") or "")
        w["hf_allow_gpu"].value = bool(data.get("hf_allow_gpu_flavors"))

        # Advanced
        self._show_replication(
            data.get("replicate_local_environment", UNSET_REPLICATION)
        )
        w["cleanup"].value = bool(data.get("cleanup_on_success", True))
        w["plain_env_vars"].value = "\n".join(
            data.get("plain_environment_variables") or []
        )
        self._environment = dict(data.get("environment_variables") or {})
        self._environment_notes = []
        self._show_environment()
        packages = data.get("cluster_packages") or []
        self._packages_with_options = [p for p in packages if not isinstance(p, str)]
        w["packages"].value = "\n".join(p for p in packages if isinstance(p, str))
        w["modules"].value = " ".join(data.get("module_loads") or [])
        w["pre_exec_commands"].value = "\n".join(
            data.get("pre_execution_commands") or []
        )


def create_modern_cluster_widget(
    profile_manager: Optional[ProfileManager] = None,
) -> "widgets.Widget":
    """Build the configuration widget and return its container, undisplayed."""
    return ModernClustrixWidget(profile_manager).get_widget()


def configurator(url: Optional[str] = None, sha256: Optional[str] = None) -> None:
    """Display the configuration widget.

    With ``url``, the ``https://`` address of a configuration file, the form
    opens showing that configuration, read by
    :meth:`ModernClustrixWidget.load_url` under all its rules: without
    ``sha256``, what only a trusted source may set is left out. Nothing is
    applied until **Apply** is pressed. A file that cannot be fetched or read
    is reported in the Result box, and the widget opens without it.

    Returns nothing, deliberately: it used to return the ipywidgets
    container, so a cell ending in this call showed the widget twice -- once
    from ``display()`` and once more as the cell's result. Construct
    :class:`ModernClustrixWidget` directly to keep a handle on the controls.
    """
    if not IPYTHON_AVAILABLE:
        print("The configuration widget needs IPython and ipywidgets:")
        print("  pip install 'clustrix[widget]'")
        return

    form = ModernClustrixWidget()
    if url is not None:
        form.show_url(url, sha256=sha256)
    form.display()
