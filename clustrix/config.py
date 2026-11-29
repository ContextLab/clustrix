import collections.abc as collections_abc
import contextlib
import contextvars
import hashlib
import hmac
import http.client
import json
import logging
import re
import secrets as _secrets
import socket
import stat
import ssl
import threading
import time
import unicodedata
import urllib.parse
import io
import warnings
import yaml
from dotenv import dotenv_values
import os
import shlex
from pathlib import Path
from typing import (
    Any,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    Union,
    get_args,
    get_origin,
)
from dataclasses import InitVar, dataclass, asdict, fields

logger = logging.getLogger(__name__)


#: Fields that are accepted, stored, and read by nothing (#161). They are
#: leftovers of the automatic-GPU machinery whose execution path was deleted;
#: removing them outright would break every saved configuration that carries
#: one, so they follow the #158 precedent instead -- accepted, stored, and
#: announced when set. The message says why each is dead, because "no effect"
#: without a reason reads as a bug in the caller.
DEAD_BUT_ACCEPTED_FIELDS: Dict[str, str] = {
    "max_gpu_parallel_jobs": (
        "the automatic GPU fan-out it bounded was deleted -- it fabricated "
        "results and never ran your function"
    ),
    "gpu_detection_enabled": (
        "GPU detection only fed the deleted automatic GPU fan-out"
    ),
    "gpu_memory_fraction": (
        "nothing divides GPU memory; the fan-out that used to was deleted"
    ),
    "auto_gpu_packages": "nothing auto-installs CUDA packages any more",
    "prefer_gpu_execution": (
        "backend choice is exactly what cluster_type says; nothing prefers"
    ),
    "cache_credentials": (
        "credentials are read from their sources on demand; there is no "
        "cache to switch off"
    ),
    "cuda_version_preference": (
        "the remote environment replicates yours; no CUDA pinning exists"
    ),
    "gpu_requirements": (
        "resource requests go through @cluster(...) keywords; this field is "
        "read by nothing"
    ),
    "credential_cache_ttl": "there is no credential cache to expire",
    "rapids_ecosystem": (
        "nothing installs or detects RAPIDS; the field was aspirational"
    ),
}


#: The backend when none is named: this machine.
DEFAULT_CLUSTER_TYPE = "local"

#: Choices for ``ClusterConfig.auto_stage_on_mismatch``.
AUTO_STAGE_ON_MISMATCH = ("error", "use_cluster")

_PLAIN_VARIABLE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)


def split_plain_environment_variable(
    line: Any, source: str = "plain_environment_variables"
) -> Tuple[str, str]:
    """``("NAME", "value")`` from one ``NAME=value`` entry, or a refusal.

    The name reaches ``export`` bare, so it must be a shell identifier; the
    value is quoted where it is used and may be anything, empty included.
    """
    match = _PLAIN_VARIABLE.fullmatch(line) if isinstance(line, str) else None
    if match is None:
        raise ValueError(
            f"{source} has an entry that is not NAME=value: {line!r}. The "
            "name must start with a letter or underscore and contain only "
            "letters, digits and underscores."
        )
    return match.group(1), match.group(2)


class _BackendNotNamed(str):
    """The default ``cluster_type``, told apart from one that was written.

    ``ClusterConfig(cluster_host="login.example.edu")`` and
    ``ClusterConfig(cluster_host=..., cluster_type="local")`` hold equal
    strings; only the second is somebody's decision. ``__post_init__``
    replaces this with a plain ``str``.
    """


class _CoresNotGiven(int):
    """The default ``default_cores``, told apart from one that was written.

    ``ClusterConfig()`` and ``ClusterConfig(default_cores=4)`` hold equal
    numbers; only the second is somebody's decision. Unlike
    ``_BackendNotNamed`` this is not replaced in ``__post_init__``: it stays
    on the configuration, as the number an ssh or slurm job asks for, until
    ``configure(default_cores=...)``, a file or a constructor argument puts
    a plain ``int`` in its place. :func:`default_cores_were_given` reads it.
    """


#: The number of cores an ssh or slurm job asks for when nobody said. 0.1
#: had the same default and wrote it into every file it saved.
_SHIPPED_DEFAULT_CORES = 4


def default_cores_were_given(config: "ClusterConfig") -> bool:
    """Whether ``config.default_cores`` is a number somebody chose.

    A value passed to ``ClusterConfig(...)`` or ``configure(...)`` or read
    from a configuration file is -- 4 included. Only the value nobody set is
    not, and it means different things by backend: four cores for each ssh
    or slurm job, and every CPU this process may use on this machine.
    """
    return type(config.default_cores) is not _CoresNotGiven


def _refuse_a_host_for_this_machine(source: str) -> None:
    raise ValueError(
        f"{source} names a cluster_host together with cluster_type="
        f"{DEFAULT_CLUSTER_TYPE!r}, which runs on this machine: the host "
        "would be ignored and the work would run here. Say which it is: "
        "cluster_type='ssh' for one remote machine, cluster_type='slurm' for "
        "a SLURM scheduler, or cluster_host=None to run on this machine."
    )


def _refuse_a_host_with_no_backend(source: str) -> None:
    raise ValueError(
        f"{source} names a cluster_host without a cluster_type, and the "
        f"default cluster_type is {DEFAULT_CLUSTER_TYPE!r}: the host would be "
        "ignored and the work would run on this machine. Say which it is: "
        "cluster_type='ssh' for one remote machine, cluster_type='slurm' for "
        "a SLURM scheduler. (Before 0.2.0 the default was 'slurm'.)"
    )


@dataclass
class ClusterConfig:
    """Configuration settings for cluster execution."""

    # Authentication
    username: Optional[str] = None
    password: Optional[str] = None
    key_file: Optional[str] = None

    # Cluster settings
    # One of SUPPORTED_CLUSTER_TYPES (defined below the class, since a
    # dataclass body cannot reference a name it also defines). Every place
    # that offers a choice of backend -- the CLI, the notebook widget --
    # must read that tuple rather than keeping its own copy: the CLI was
    # missing "huggingface" entirely, so a working backend could not be
    # selected from the command line at all.
    #
    # "local" is the default: with nothing configured, @cluster runs on this
    # machine, and the default says so. It used to be "slurm", which also
    # ran on this machine whenever no host was set. A host named *without*
    # a backend is refused (see _refuse_a_host_with_no_backend): the host
    # would be ignored, and the work would run on a laptop.
    cluster_type: str = _BackendNotNamed(DEFAULT_CLUSTER_TYPE)
    cluster_host: Optional[str] = None
    cluster_port: int = 22

    # HuggingFace Jobs settings. hf_hardware and hf_username are the older
    # widget-facing spellings; hf_jobs.py still reads them as fallbacks for
    # hf_flavor and hf_namespace, so they are kept. hf_sdk was a *Spaces*
    # concept (gradio/streamlit/static) and went with that backend.
    hf_hardware: Optional[str] = None
    hf_token: Optional[str] = None  # Required for authentication
    hf_username: Optional[str] = None
    # HuggingFace Jobs backend (cluster_type="huggingface"). The namespace is
    # usually an org rather than the personal account, which is often not on a
    # plan that can run jobs.
    hf_namespace: Optional[str] = None
    hf_flavor: Optional[str] = None  # defaults to cpu-basic
    hf_image: Optional[str] = None  # defaults to python:<local minor>-slim
    hf_job_timeout: Optional[str] = None  # e.g. "30m"
    # GPU flavors bill real money, so selecting one is an explicit act.
    hf_allow_gpu_flavors: bool = False

    # Data staging (clustrix/staging.py). A data package below
    # stage_inline_max_bytes rides inside the package object itself and needs
    # no remote store at all; above it, the contents go to a private
    # HuggingFace dataset repo -- hf_data_repo overrides where, and defaults
    # to "<hf_namespace>/clustrix-data".
    #
    # The two size bands above that are about not surprising anyone:
    # stage_warn_bytes logs before a slow transfer, and stage_max_bytes
    # refuses outright, because a silent multi-hour upload is indistinguishable
    # from a hang. Nothing staged is ever reclaimed automatically -- deletion
    # is always an explicit act by the user, so there is no TTL or size cap on
    # the store itself here by design.
    hf_data_repo: Optional[str] = None
    stage_inline_max_bytes: int = 1 * 1024 * 1024  # 1 MB
    stage_warn_bytes: int = 100 * 1024 * 1024  # 100 MB
    stage_max_bytes: int = 5 * 1024 * 1024 * 1024  # 5 GB

    # Resource defaults
    # Cores each ssh or slurm job asks for. On this machine it is the number
    # of worker processes a loop is divided among, and the value nobody set
    # means every CPU this process may use (see _CoresNotGiven).
    default_cores: int = _CoresNotGiven(_SHIPPED_DEFAULT_CORES)
    default_memory: str = "8GB"
    default_time: str = "01:00:00"
    default_partition: Optional[str] = None
    default_queue: Optional[str] = None

    # Paths
    # Home-relative, not /tmp: on SLURM/PBS/SGE the compute node has its own
    # /tmp, so an environment built on the login node is simply absent at run
    # time and the job dies with exit 127 before writing any diagnostics.
    remote_work_dir: str = "~/.clustrix/jobs"
    local_work_dir: Optional[str] = None  # If None, uses current working directory
    local_cache_dir: str = "~/.clustrix/cache"

    # Execution preferences
    auto_parallel: bool = True
    # NO EFFECT. Both were read only by the client-side GPU parallelization
    # path, which was deleted because it never called the decorated function:
    # it ran a hardcoded torch program per GPU and returned the traces of
    # random matrices as the user's result. They are kept so that existing
    # clustrix.yml files and configure(...) calls keep loading, and are listed
    # under "Settings that currently have no effect" in the configuration docs.
    # Parallelize across GPUs inside your own function instead.
    auto_gpu_parallel: bool = True
    max_parallel_jobs: int = 100
    max_gpu_parallel_jobs: int = 8
    job_poll_interval: int = 30
    # Seconds to keep polling a submitted job before giving up. Without a
    # bound, a job that never reaches a terminal state -- held by the
    # scheduler, stuck in a node-drain loop, a queue that never clears --
    # hangs the caller forever with no way out but Ctrl-C. 24 hours is
    # deliberately generous, because a real HPC queue wait legitimately runs
    # into hours; set it to None to restore the unbounded wait.
    job_wait_timeout: Optional[int] = 86400
    cleanup_on_success: bool = True
    # Find the local files a call names and stage them on the cluster
    # (clustrix.auto_stage; ssh and slurm). Off means a job sees only what
    # is already on the cluster or declared with data_package().
    auto_stage: bool = True
    # The most local input one call may copy to a cluster without being
    # asked. Above it the call stops and lists the sizes: the right answer
    # for a large dataset is to find it on the cluster, not to copy it.
    auto_stage_max_bytes: int = 1_000_000_000
    # The largest result (result.pkl, error.pkl, or the result block in a
    # HuggingFace Job's log) this side will read. A result is read whole
    # into memory to be verified and unpickled, so without a bound a job
    # that returned too much -- or a hostile host -- exhausted this
    # machine's memory. Raise it for a function that really returns more.
    max_result_bytes: int = 1_000_000_000
    # What to do when an input exists on the cluster at the same path and
    # is not the same data. "error" (default) stops the call and says what
    # differs. "use_cluster" warns, says what differs, and runs the job on
    # the cluster's copy as it is.
    auto_stage_on_mismatch: str = "error"
    prefer_local_parallel: bool = False
    async_submit: bool = False  # Use asynchronous job submission

    # Seconds paramiko waits to establish an SSH connection. The OS default
    # is minutes, which turns an unreachable host into a hang rather than an
    # error.
    ssh_connect_timeout: int = 30
    # Seconds for building a job's environment on the cluster. A first full
    # mirror of a 181-package environment with torch took 317 s on an idle
    # test cluster with a fast link (6.1 GB downloaded) and timed out at the
    # old 300 for every simulated user on a shared one. A build is done once
    # per package set and reused, so the first one is allowed half an hour.
    venv_setup_timeout: int = 1800

    # Enhanced Authentication Options
    use_env_password: bool = False  # Enable environment variable password
    password_env_var: str = ""  # Name of environment variable containing password
    cache_credentials: bool = True  # Cache credentials in memory
    credential_cache_ttl: int = 300  # Credential cache TTL in seconds (5 minutes)
    # Controls what clustrix does when a remote host's SSH key is not already
    # in your known_hosts files. "reject" (default, secure) refuses the
    # connection and tells you the exact ssh-keyscan command to add it.
    # "auto_add" opts into trusting unknown host keys automatically -- this
    # is insecure (vulnerable to machine-in-the-middle attacks) and must be
    # chosen deliberately; it is never the default. See clustrix.ssh_security.
    ssh_host_key_policy: str = "reject"

    # Advanced settings
    #
    # Two ways to set a variable for a job, kept apart on purpose.
    # ``plain_environment_variables`` is a list of ``NAME=value`` lines the
    # user has said are not secret: shown as typed, and saved in profiles
    # and configuration files like ``module_loads``.
    # ``environment_variables`` is for values that may be secret: never
    # written to disk unless asked (UNCLASSIFIABLE_FIELDS), masked in the
    # widget. A name in both takes the value in ``environment_variables``.
    plain_environment_variables: Optional[List[str]] = None
    environment_variables: Optional[Dict[str, str]] = None
    module_loads: Optional[list] = None
    pre_execution_commands: Optional[list] = None

    # Cluster-specific package and setup configuration
    # The execution environment mirrors the local one by default: every
    # distribution installed here is installed on the worker at the same
    # version. A function that runs locally then runs remotely
    # without anyone listing its dependencies by hand.
    replicate_local_environment: bool = True
    # Names to leave out of that mirror -- platform-specific wheels that cannot
    # install on the cluster, or anything simply not needed there.
    excluded_packages: Optional[list] = None
    cluster_packages: Optional[list] = None  # Additional packages to install in VENV2
    venv_post_install_commands: Optional[list] = (
        None  # Commands to run after package installation
    )

    # GPU Detection and Support Configuration
    gpu_detection_enabled: bool = True  # Read by nothing; warns when set
    auto_gpu_packages: bool = (
        True  # Read by nothing; warns when set (no GPU packages are added)
    )
    cuda_version_preference: Optional[str] = (
        None  # Preferred CUDA version (e.g., "11.8", "12.1")
    )
    gpu_memory_fraction: float = 0.9  # Fraction of GPU memory to use per job
    prefer_gpu_execution: bool = True  # Prefer GPU nodes when available
    gpu_requirements: Optional[Dict[str, Any]] = None  # Specific GPU requirements
    rapids_ecosystem: bool = (
        False  # Install RAPIDS ecosystem packages (cuDF, cuML, etc.)
    )

    # Runtime venv information (set during execution)

    #: Deprecated spelling of ``cluster_port``, accepted on input only. There
    #: used to be two port fields: the executor connected to ``cluster_port``
    #: while the auth helpers read ``ssh_port``, so a user who set one had the
    #: other half of clustrix dial 22. It is an ``InitVar`` rather than a
    #: field, so it is not stored, not saved, and cannot be read back: its
    #: value is used for ``cluster_port`` when the object is built.
    ssh_port: InitVar[Optional[int]] = None

    def __repr__(self) -> str:
        """Render the config with credentials masked.

        The dataclass-generated ``__repr__`` printed every field verbatim, so
        a password or API token landed in any traceback, log line or notebook
        cell that displayed a config. ``save_to_file`` already refused to
        write these in plaintext; showing them on screen instead was not much
        better. Masked rather than omitted, so it stays obvious that a value
        is set.
        """
        parts = []
        for field_def in fields(self):
            value = getattr(self, field_def.name)
            if field_def.name in SECRET_FIELDS and value is not None:
                value = "***"
            elif field_def.name in UNCLASSIFIABLE_FIELDS and isinstance(value, dict):
                # Every value, not the ones whose key name looks secret: the
                # names are the user's, so ``GITHUB_PAT`` and
                # ``SSH_PASSPHRASE`` are as likely as ``AWS_SECRET_ACCESS_KEY``
                # and neither is recognisable. The names stay visible, so the
                # repr still says what is configured.
                value = {k: "***" for k in value}
            parts.append(f"{field_def.name}={value!r}")
        return f"{type(self).__name__}({', '.join(parts)})"

    def __post_init__(self, ssh_port: Optional[int] = None):
        self.cluster_port = _resolve_deprecated_ssh_port(ssh_port, self.cluster_port)
        backend_named = type(self.cluster_type) is not _BackendNotNamed
        self.cluster_type = str(self.cluster_type)
        for name, empty in _EMPTY_WHEN_NONE.items():
            if getattr(self, name) is None:
                setattr(self, name, empty())

        self._warn_about_dead_fields()

        _validate_config_values({f.name: getattr(self, f.name) for f in fields(self)})
        # After the values are known to be values: a host that is not a
        # hostname is the first thing to say about it.
        if self.cluster_host and not backend_named:
            _refuse_a_host_with_no_backend("This configuration")
        if self.cluster_host and self.cluster_type == DEFAULT_CLUSTER_TYPE:
            _refuse_a_host_for_this_machine("This configuration")

        # Where this configuration came from. A ``ClusterConfig(...)`` call is
        # somebody's Python, so the default is the trusted end of the scale --
        # but only when nobody is currently reading a *file*. A config built
        # from parsed file content is not a config the user constructed in
        # Python however it is spelled, so every loader declares itself with
        # ``config_built_from_file`` and this picks the declaration up. See
        # ``CONFIG_SOURCE_*`` below.
        #
        # ``record_host=False`` because this is a *construction*, and what it
        # can establish is bounded by that. "Something untrusted is being read
        # nearby, so distrust this object" costs one refusal and is reversible
        # by building another object. "This hostname was named by a file, so
        # refuse it process-wide forever" is a far stronger claim with no way
        # back, and only the loader that opened the file can make it -- which
        # it does, explicitly. See ``_HOSTS_NAMED_BY_UNTRUSTED_SOURCES``.
        set_config_source(self, _source_being_read(), record_host=False)

    def _warn_about_dead_fields(self) -> None:
        """Announce every dead-but-accepted field set to a non-default value.

        Accepted and stored, so old configuration files keep loading; read by
        nothing, so setting one is a claim the run will not honour (#161).
        Defaults stay silent: an unset field is not a claim.
        """
        for name, why in DEAD_BUT_ACCEPTED_FIELDS.items():
            value = getattr(self, name)
            default = _DEAD_FIELD_DEFAULTS.get(name)
            if value == default:
                continue
            warnings.warn(
                f"ClusterConfig({name}={value!r}) has no effect: {why}. "
                f"The field is accepted so old configuration files keep "
                f"loading, and will be removed in a future release.",
                stacklevel=3,
            )

    def save_to_file(self, config_path: str, include_secrets: bool = False) -> None:
        """Save this configuration instance to a file.

        The file is created with 0600 permissions (owner read/write only)
        from the moment it exists -- the mode is set before any content is
        written, and re-applied even when overwriting a file that already
        exists with looser permissions, so there is never a window where a
        config file containing credentials is world- or group-readable.

        Secret-bearing fields (passwords, tokens, API keys, etc. -- see
        ``SECRET_FIELDS``) are omitted by default, since a saved config file
        is easy to accidentally commit, back up, or share. So is every
        mapping field -- ``environment_variables`` and ``gpu_requirements``
        -- whose keys and values are the user's, so nothing
        tells ``OMP_NUM_THREADS=4`` from ``GITHUB_PAT=<a token>``
        (see ``UNCLASSIFIABLE_FIELDS``). Pass ``include_secrets=True`` to
        write all of it anyway, e.g. for a config file you deliberately keep
        out of version control.

        **The source this configuration came from is written down too**, and
        only when it is an untrusted one. Route 12 was the widget's Save
        laundering a repository's configuration into ``~/.clustrix``; this
        method is the second writer of exactly the same file, and its
        precondition is only that the caller names the destination --
        ``clustrix config --config-file ~/.clustrix/config.yml`` inside a
        cloned repository, or ``get_config().save_to_file(...)``. What a save
        writes IS a credential decision one restart later, so the record is a
        property of the write path rather than of one button. The key is
        ``config_sources``, and a record read back from it can only lower
        the source a loader established, never raise it, which stops it
        becoming a laundering route in its own right.

        A destination directory that does not exist is created, 0700 at
        every level clustrix makes -- the same rule, and the same function,
        as the configuration directory itself.
        """
        save_config_document(
            Path(config_path).expanduser(),
            config_document(self, include_secrets=include_secrets),
        )

    @classmethod
    def load_from_file(cls, config_path: str) -> "ClusterConfig":
        """Load configuration from a file and return a new instance.

        ``explicit-file``, like :func:`~clustrix.config.load_config`: the caller named the
        path, and naming a path is the choice the automatic search does not
        have -- unless it is a standard location an untrusted source
        occupies (:func:`classify`). Declared rather than left
        to ``__post_init__``'s default, because the default is ``runtime``
        and this content came off a disk.
        """
        settings = read_settings(config_path, found=False)
        return cls.from_file_content(
            settings.document,
            settings.origin.source,
            origin=str(settings.origin.path),
        )

    @classmethod
    def from_file_content(
        cls,
        mapping: Mapping[str, Any],
        source: str,
        *,
        origin: Optional[str] = None,
        directory: Optional[Path] = None,
        label: Optional[str] = None,
        checked: bool = False,
    ) -> "ClusterConfig":
        """The only supported way to build a config out of parsed file bytes.

        **Provenance is an argument, not ambient context.** Every loader in
        the tree used to construct ``ClusterConfig(**parsed)`` and *remember*
        to wrap it in ``config_built_from_file()``; ``ProfileManager`` did
        not, so a profile store shipped by a repository came back stamped
        ``runtime`` -- the trusted end of the scale -- and the victim's
        ``SSH_PASSWORD`` reached the repository's host. Here the source is a
        required parameter: ``from_file_content(mapping)`` is a ``TypeError``
        and there is nothing to forget. Because it is an argument rather than
        a context variable, it also survives being handed to another thread,
        which a ``ContextVar`` declaration does not.

        The declaration is kept as well as the stamp, because they answer
        different questions: the stamp records where *this object* came from,
        and the declaration is what any other ``ClusterConfig`` built from
        this file's content gets -- including ones built by code this calls.

        A file may also carry clustrix's own earlier record of where it came
        from, under the ``config_sources`` key. That record is clustrix's
        bookkeeping rather than a declared field, so it is removed before
        validation -- leaving it in would reject every file either writer
        produced -- and it may only *lower* the source the caller established,
        never raise it.

        ``origin`` names the file in error messages and is cosmetic;
        ``source`` is the security-relevant one. ``directory`` is the one a
        warning tells the user to list with ``clustrix trust-config-dir``
        (default: the configuration directory).

        ``label`` is a source recorded *beside* the content rather than in
        it -- a profile store's ``profile_sources`` entry, already lowered by
        ``_restored_profile_source`` -- and ``checked`` that store's
        :data:`CHECKED_AT_READ_KEY`.

        **What is dropped** is decided once, by
        :func:`_source_whose_settings_are_dropped`: everything only a trusted
        source may set, when the location is untrusted, or when the record is
        untrusted and the file does not say this clustrix already dropped
        them at the untrusted read. So a file an older clustrix saved from a
        repository's configuration loses the repository's port, account and
        key, and one this clustrix saved keeps what the user set since.
        """
        where = origin or f"the {source} configuration"
        if not isinstance(mapping, collections_abc.Mapping):
            # An empty YAML file parses to ``None`` and a list to a list;
            # ``dict(None)`` answered "'NoneType' object is not iterable".
            raise ValueError(
                f"{where} does not contain a configuration: expected a "
                f"mapping of settings, found "
                f"{'nothing (the file is empty)' if mapping is None else type(mapping).__name__}."
            )
        # Work on a copy: the mapping belongs to the caller, and removing the
        # bookkeeping key from the caller's dict would make a second load of
        # the same content validate differently than the first.
        content = without_removed_saved_settings(mapping, where)
        if _written_by_0_1(mapping):
            _without_0_1_defaults(content, where)
        recorded = content.pop(CONFIG_SOURCES_KEY, None)
        checked_here = content.pop(CHECKED_AT_READ_KEY, None) is True
        effective = _lowest_source(source, label, recorded)
        own_record_is_untrusted = recorded is not None and (
            config_source_for_saved_entry(CONFIG_SOURCE_EXPLICIT_FILE, recorded)
            in UNTRUSTED_CONFIG_SOURCES
        )
        # The store's flag speaks for the store's record, not for a record the
        # entry carries itself; that one needs its own.
        checked = checked_here if own_record_is_untrusted else checked_here or checked
        _validate_config_mapping(content, where)
        if content.get("cluster_host") and (
            content.get("cluster_type") == DEFAULT_CLUSTER_TYPE
        ):
            # Here rather than only in ``__post_init__``, so the refusal
            # names the file.
            _refuse_a_host_for_this_machine(where)
        with config_built_from_file(effective):
            config = cls(**content)
        # The loader opened the file, so it -- unlike ``__post_init__``,
        # which infers -- may write the hostname into the process-wide
        # record. See ``set_config_source``.
        set_config_source(config, effective)
        dropped_for = _source_whose_settings_are_dropped(source, effective, checked)
        if dropped_for is not None:
            _drop_settings_an_untrusted_source_named(config, dropped_for, directory)
        if dropped_for is not None or (
            checked and effective in UNTRUSTED_CONFIG_SOURCES
        ):
            # What is left is the user's: it may be saved as checked.
            setattr(config, CHECKED_AT_READ_ATTR, True)
        return config


# Fields treated as secret-bearing when saving configuration to disk. Derived
# from field *names* rather than hand-listed, so a newly added credential
# field (a new cloud provider's API key, say) is covered automatically
# instead of silently leaking in plaintext until someone remembers to add it
# here. Same approach as scripts/verify_cluster_usecases.py's redaction.
#: Every backend ``ClusterExecutor`` can actually dispatch. This is the one
#: place the set is written down; the CLI's ``click.Choice`` and the
#: notebook widget's backend selector read it. Offering a type the executor
#: cannot run is worse than not offering it, and omitting one it can run
#: hides a feature.
SUPPORTED_CLUSTER_TYPES = (
    "local",
    "ssh",
    "slurm",
    "huggingface",
)

#: Backends clustrix used to carry code for and no longer implements, mapped
#: to the issue tracking their return. Every one of them was removed for the
#: same reason: it had never been run against real hardware, so nothing
#: justified the claim that it worked. Keeping the names here is what lets a
#: user with an older ``clustrix.yml`` get an answer instead of a guess --
#: without it, ``cluster_type: pbs`` and a stale ``k8s_namespace`` key both
#: come back through ``difflib`` pointed at some unrelated field.
REMOVED_CLUSTER_TYPES = {
    "pbs": 140,
    "sge": 141,
    "kubernetes": 142,
    "aws": 143,
    "gcp": 144,
    "azure": 145,
    "lambda_cloud": 146,
    "huggingface_spaces": None,
}

#: Settings that belonged to the removed backends, as (prefix or exact name)
#: -> (what it configured, tracking issue). Checked before the did-you-mean
#: path in :func:`load_config`.
_REMOVED_SETTINGS = (
    ("k8s_", "Kubernetes", 142),
    ("auto_provision_k8s", "Kubernetes", 142),
    ("aws_", "the AWS backend", 143),
    ("eks_cluster_name", "the AWS backend", 143),
    ("gcp_", "the GCP backend", 144),
    ("gke_cluster_name", "the GCP backend", 144),
    ("azure_", "the Azure backend", 145),
    ("aks_cluster_name", "the Azure backend", 145),
    ("lambda_", "the Lambda Cloud backend", 146),
    ("cloud_provider", "the cloud VM backends", None),
    ("cloud_region", "the cloud VM backends", None),
    ("cloud_auto_configure", "the cloud VM backends", None),
    ("cost_monitoring", "cloud cost monitoring", None),
    ("hf_sdk", "the HuggingFace Spaces SDK", None),
    # Not a backend's: a secret-bearing field that no code path ever read.
    ("api_key", "a key that no backend ever read", None),
)


def _removed_setting_reason(name: str) -> Optional[str]:
    """Explain a setting that a removed backend used to own, or return None."""
    for key, what, issue in _REMOVED_SETTINGS:
        matches = name.startswith(key) if key.endswith("_") else name == key
        if matches:
            where = f" (see issue #{issue})" if issue else ""
            return f"{name} configured {what}, which has been removed{where}"
    return None


#: What became of the settings that chose where a job's Python came from.
_ENVIRONMENT_IS_BUILT = (
    "For ssh and slurm jobs clustrix always builds the environment itself, "
    "under remote_work_dir: your Python version and your packages at your "
    "versions, using nothing installed on the cluster."
)

#: Settings that are gone and that saved files still carry, mapped to (what
#: each did, the value it had when nobody set it, what holds instead). Every
#: configuration file and profile saved before a removal carries the setting
#: at its default, so a default is not a claim and is dropped silently; any
#: other value is somebody's instruction and is refused.
#:
#: The first four chose where an ssh or slurm job's Python came from: the
#: choice is gone because clustrix builds the environment itself, every
#: time. ``local_parallel_threshold`` was read by nothing.
REMOVED_SAVED_SETTINGS: Dict[str, Tuple[str, Any, str]] = {
    "conda_env_name": (
        "named an existing conda environment to run jobs in",
        None,
        _ENVIRONMENT_IS_BUILT,
    ),
    "python_executable": (
        "named the interpreter on the cluster",
        "python",
        _ENVIRONMENT_IS_BUILT,
    ),
    "package_manager": (
        "chose the program that built the cluster environment",
        "pip",
        _ENVIRONMENT_IS_BUILT,
    ),
    "use_two_venv": (
        "switched the two-environment layout off",
        True,
        _ENVIRONMENT_IS_BUILT,
    ),
    "venv_info": (
        "was a field nothing read; the environment a job runs in is an "
        "argument of job_execution_lines, never configuration",
        None,
        _ENVIRONMENT_IS_BUILT,
    ),
    "local_parallel_threshold": (
        "was an iteration count that nothing read",
        1000,
        "On this machine a loop is divided among worker processes when "
        "timing it shows that is worth doing: one per CPU this process may "
        "use, unless cores or default_cores says how many.",
    ),
}


#: Removed settings that 0.1.1's ``save_config`` (``asdict`` of the whole
#: config) wrote into every file at ``None``. Left at ``None`` one says
#: nothing and is dropped; any value is still refused by
#: :func:`_removed_setting_reason`. Without this no file 0.1.1 saved loaded.
_SAVED_AT_NONE_BY_0_1 = ("api_key",)


def _written_by_0_1(mapping: Mapping[str, Any]) -> bool:
    """Whether ``mapping`` is what 0.1's save wrote: every field, defaults too.

    0.1.1's ``save_config`` wrote ``asdict`` of the configuration, so every
    file it saved carries the settings of ``REMOVED_SAVED_SETTINGS``; no
    save since writes them, because they are not fields. Their presence is
    the evidence, not the version: a file without them that says
    ``default_cores: 4`` cannot be told from somebody's 4, and is read as 4.
    """
    return any(name in mapping for name in REMOVED_SAVED_SETTINGS)


#: 0.1.1's ``remote_work_dir`` default: one directory in ``/tmp`` for every
#: user of a login node, owned by whoever submitted first.
_REMOTE_WORK_DIR_0_1_DEFAULT = "/tmp/clustrix"


def _without_0_1_defaults(content: Dict[str, Any], where: str) -> None:
    """Read the 0.1.1 defaults a 0.1 file carries as what they were: unset.

    Every 0.1.1 default was compared with today's; three differ in effect:

    * ``default_cores: 4`` -- the same number, but today a 4 somebody wrote
      caps a local loop. Kept as the default nobody set.
    * ``remote_work_dir: /tmp/clustrix`` -- dropped, so today's private
      ``~/.clustrix/jobs`` applies, with a warning: jobs and their results
      move, and the old directory was shared with every user of the host.
    * ``cluster_type: slurm`` with no ``cluster_host`` -- 0.1 ran such a
      call on this machine; today it raises "nowhere to send the job".
      Dropped, so the backend is today's default, ``local``. With a host it
      is somebody's slurm and is kept.

    ``api_key: null`` is handled with the removed settings; every other
    0.1.1 default equals today's.
    """
    cores = content.get("default_cores")
    # ``True == 1``; a bool is never a core count (see is_worker_count).
    if type(cores) is int and cores == _SHIPPED_DEFAULT_CORES:
        content["default_cores"] = _CoresNotGiven(_SHIPPED_DEFAULT_CORES)
    if content.get("remote_work_dir") == _REMOTE_WORK_DIR_0_1_DEFAULT:
        del content["remote_work_dir"]
        logger.warning(
            "%s was saved by clustrix 0.1 and carries its default "
            "remote_work_dir %s, a directory every user of a host shares. It "
            "has been ignored: jobs go to %s. To keep a work directory, set "
            "remote_work_dir to one of your own.",
            where,
            _REMOTE_WORK_DIR_0_1_DEFAULT,
            ClusterConfig.__dataclass_fields__["remote_work_dir"].default,
        )
    if content.get("cluster_type") == "slurm" and not content.get("cluster_host"):
        del content["cluster_type"]


def without_removed_saved_settings(
    mapping: Mapping[str, Any], origin: str = ""
) -> Dict[str, Any]:
    """``mapping`` less the settings of ``REMOVED_SAVED_SETTINGS``, or a refusal.

    Applied to everything that arrives as named settings -- a configuration
    file, a saved profile, ``configure(...)`` -- before the names are checked
    against the fields, so the answer is this one and not "unknown setting".

    Raises:
        ValueError: when one is set to anything but its old default.
    """
    kept = dict(mapping)
    for name in _SAVED_AT_NONE_BY_0_1:
        if name in kept and kept[name] is None:
            del kept[name]
    for name, (what, old_default, instead) in REMOVED_SAVED_SETTINGS.items():
        if name not in kept:
            continue
        value = kept.pop(name)
        if value == old_default or (old_default is None and value == ""):
            continue
        raise ValueError(
            f"{origin + ' sets ' if origin else ''}{name}={value!r}, which "
            f"{what} and has been removed. {instead} Remove the setting."
        )
    return kept


def _validate_config_mapping(mapping: Mapping[str, Any], origin: str) -> None:
    """Reject settings ``ClusterConfig`` does not have, naming the file.

    An unknown key used to surface as a bare
    "ClusterConfig.__init__() got an unexpected keyword argument
    'cleanup_remote_files'", which names the internals rather than the file
    the user wrote, and stops at the first offender.
    """
    known = ACCEPTED_SETTING_NAMES
    unknown = sorted(set(mapping) - known)
    if unknown:
        import difflib

        hints = []
        for name in unknown:
            # A setting a removed backend owned gets a real explanation. The
            # did-you-mean path below would otherwise match "k8s_namespace"
            # against some unrelated field and send the reader after it.
            removed = _removed_setting_reason(name)
            if removed:
                hints.append(removed)
                continue
            close = difflib.get_close_matches(name, known, n=1, cutoff=0.6)
            hints.append(f"{name}" + (f" (did you mean {close[0]}?)" if close else ""))
        raise ValueError(f"{origin} contains unknown setting(s): {'; '.join(hints)}")

    # Named by the file, so the refusal names the file: a bare message
    # would send the user hunting for the configure() call that did not
    # write it.
    _validate_config_values(mapping, origin)


#: Fields for which ``None`` means "empty". One table, applied by
#: ``__post_init__`` and by :func:`configure`: ``setattr`` does not re-run
#: ``__post_init__``, so ``configure(environment_variables=None)`` used to
#: leave a literal ``None`` where every reader calls ``.items()``.
_EMPTY_WHEN_NONE: Dict[str, Any] = {
    "environment_variables": dict,
    "plain_environment_variables": list,
    "module_loads": list,
    "pre_execution_commands": list,
    "cluster_packages": list,
    "excluded_packages": list,
    "venv_post_install_commands": list,
}

#: The one value ``ssh_port`` had when nobody set it. Every configuration
#: file saved before the field was removed carries it, so it is not a claim.
_SSH_PORT_OLD_DEFAULT = 22


def _resolve_deprecated_ssh_port(ssh_port: Any, cluster_port: Any) -> Any:
    """``cluster_port`` after the deprecated ``ssh_port`` has had its say.

    ``cluster_port`` is the port clustrix connects to and the only one it
    stores. ``ssh_port`` is still accepted so existing files and calls keep
    working: left at its old default it is ignored silently, otherwise it
    supplies ``cluster_port`` when that was not set, with a
    ``DeprecationWarning`` either way. Where the two disagree
    ``cluster_port`` wins, because that is the port jobs were already using.
    """
    if ssh_port is None or ssh_port == _SSH_PORT_OLD_DEFAULT:
        return cluster_port
    if cluster_port in (_SSH_PORT_OLD_DEFAULT, ssh_port):
        warnings.warn(
            f"ssh_port is deprecated; use cluster_port={ssh_port!r} instead. "
            f"It has been applied as cluster_port.",
            DeprecationWarning,
            stacklevel=4,
        )
        return ssh_port
    warnings.warn(
        f"ssh_port={ssh_port!r} is deprecated and was ignored, because "
        f"cluster_port={cluster_port!r} is also set and is the port clustrix "
        f"connects to. Remove ssh_port.",
        DeprecationWarning,
        stacklevel=4,
    )
    return cluster_port


def _runtime_types(field_type: object) -> Optional[Tuple[type, ...]]:
    """The Python types a field's annotation admits, or ``None`` for any.

    Only the container and scalar types worth refusing are answered for:
    ``int``, ``float``, ``bool``, ``list`` and ``dict``, with ``Optional``
    unwrapped. ``str`` fields are left alone on purpose -- YAML reads an
    unquoted ``default_memory: 8`` or ``cuda_version_preference: 11.8`` as a
    number, and refusing a file for that would be a new way to fail to load.
    """
    members = get_args(field_type) if get_origin(field_type) is Union else (field_type,)
    allowed: List[type] = []
    for member in members:
        concrete = get_origin(member) or member
        if concrete is float:
            allowed += [float, int]
        elif concrete in (int, bool, list, dict, type(None)):
            allowed.append(concrete)  # type: ignore[arg-type]
        else:
            return None
    return tuple(allowed)


def _type_names(types: Tuple[type, ...]) -> str:
    names = ["None" if t is type(None) else t.__name__ for t in types]
    return " or ".join(dict.fromkeys(names))


def _validate_config_values(values: Mapping[str, Any], origin: str = "") -> None:
    """Refuse a setting whose *value* clustrix could not act on.

    The one place values are checked. ``ClusterConfig.__post_init__`` calls it
    with every field, :func:`configure` with its keywords, and every file
    loader reaches it through :func:`_validate_config_mapping` -- so a value
    is refused identically however it arrives. They used to disagree:
    ``configure(ssh_host_key_policy="yolo")``, ``cluster_port="abc"`` and
    ``default_cores=-3`` were all accepted because ``setattr`` does not re-run
    ``__post_init__``, and a ``save_config`` afterwards wrote a file that no
    later process could load.

    Only the names present in ``values`` are checked. ``origin`` names the
    file a value came from and is empty for values passed in Python.
    """

    def label(name: str) -> str:
        return f"{origin}: {name}" if origin else name

    for name, value in values.items():
        types = _FIELD_RUNTIME_TYPES.get(name)
        if types is None:
            continue
        # ``bool`` is a subclass of ``int``; ``cluster_port: true`` is not 1.
        acceptable = isinstance(value, types) and (
            not isinstance(value, bool) or bool in types
        )
        if not acceptable:
            raise ValueError(
                f"{label(name)}={value!r} is not valid: expected "
                f"{_type_names(types)}, got {type(value).__name__}."
            )

    if "ssh_host_key_policy" in values:
        policy = values["ssh_host_key_policy"]
        if policy not in ("reject", "auto_add"):
            raise ValueError(
                f"Invalid {label('ssh_host_key_policy')}={policy!r}. "
                f"Valid values are 'reject' (default, secure) or 'auto_add' "
                f"(insecure, trusts unknown host keys automatically)."
            )

    if "cluster_port" in values and not 1 <= values["cluster_port"] <= 65535:
        raise ValueError(
            f"{label('cluster_port')}={values['cluster_port']!r} is not a TCP "
            f"port; it must be between 1 and 65535."
        )

    if "default_cores" in values:
        cores = values["default_cores"]
        if cores != -1 and cores < 1:
            raise ValueError(
                f"{label('default_cores')}={cores!r} is not valid: use a "
                f"positive number of cores, or -1 for every core available."
            )

    # Waits and limits measured in seconds or bytes: zero or less is never
    # what anyone means, and a negative poll interval is a busy loop.
    for name in (
        "job_poll_interval",
        "venv_setup_timeout",
        "auto_stage_max_bytes",
        "max_result_bytes",
    ):
        if name in values and values[name] is not None and values[name] <= 0:
            raise ValueError(
                f"{label(name)}={values[name]!r} is not valid: it must be "
                "greater than zero."
            )
    if values.get("job_wait_timeout") is not None and values["job_wait_timeout"] <= 0:
        raise ValueError(
            f"{label('job_wait_timeout')}={values['job_wait_timeout']!r} is not "
            "valid: use a number of seconds greater than zero, or None to "
            "wait indefinitely."
        )
    if "max_parallel_jobs" in values and values["max_parallel_jobs"] < 1:
        raise ValueError(
            f"{label('max_parallel_jobs')}={values['max_parallel_jobs']!r} is "
            "not valid: a divided loop needs at least one job."
        )

    for name, default in _RESOURCE_LIMIT_DEFAULTS.items():
        # The defaults are skipped, not trusted: ``_config = ClusterConfig()``
        # is built while this module is still being imported, before the
        # widget's parser can be, and the defaults are checked against it in
        # the tests instead.
        if name in values and values[name] != default:
            problem = resource_limit_problem(name, values[name])
            if problem:
                raise ValueError(
                    f"{label(name)}={values[name]!r} is not valid: {problem}."
                )

    if "cluster_type" in values:
        validate_cluster_type(values["cluster_type"], source=label("cluster_type"))

    if values.get("auto_stage_on_mismatch", "error") not in AUTO_STAGE_ON_MISMATCH:
        raise ValueError(
            f"{label('auto_stage_on_mismatch')}="
            f"{values['auto_stage_on_mismatch']!r} is not valid: use one of "
            f"{', '.join(repr(choice) for choice in AUTO_STAGE_ON_MISMATCH)}."
        )

    for line in values.get("plain_environment_variables") or ():
        split_plain_environment_variable(
            line, source=label("plain_environment_variables")
        )

    # A ``cluster_host`` that is truthy but not a usable hostname is rejected
    # here rather than carried. ``normalize_hostname`` is the one comparison
    # the provenance record and every credential check are built on, and it
    # answers ``""`` for anything that is not a non-empty string -- so a host
    # it cannot normalise is a host that cannot be recorded as tainted and
    # cannot be matched against a credential. ``set_config_source`` skipped
    # such a value silently, which let it slip past the record entirely:
    # PyYAML parses ``cluster_host: 0x7f000001`` as the *int* 2130706433, and
    # an int is exactly the kind of "truthy, unnormalisable" value that was
    # never written down and so was laundered to ``runtime`` by the next
    # rebuild. Failing closed here closes that off at the only point every
    # route passes through, and gives the user an error naming their own
    # file instead of a refusal much later.
    host = values.get("cluster_host")
    if host and not normalize_hostname(host):
        raise ValueError(
            f"{label('cluster_host')}={host!r} is not a usable hostname. "
            f"It must be a non-empty string; note that YAML parses an "
            f"unquoted 0x7f000001 or 1e5 as a number, so quote a hostname "
            f"that could be read as one."
        )


def resource_limit_problem(name: str, value: Any) -> Optional[str]:
    """What is wrong with ``default_memory`` or ``default_time``, if anything.

    The notebook widget's rule, not a second copy of it: the size is read by
    ``utils.MEMORY_PATTERN`` (a bare number is gigabytes, as everywhere
    else) and must be above zero, and the limit by the widget's
    ``_is_walltime``. Imported here rather than at the top because both
    modules import this one.
    """
    text = str(value).strip()
    if name == "default_memory":
        from .utils import MEMORY_PATTERN

        matched = MEMORY_PATTERN.match(text)
        if not matched or float(matched.group(1)) <= 0:
            return "expected a size such as '16GB' or '512MB', above zero"
        return None
    from .modern_notebook_widget import _is_walltime

    if not _is_walltime(text):
        return (
            "expected a duration such as '04:00:00' (HH:MM:SS, or D-HH:MM:SS) "
            "with minutes and seconds below 60"
        )
    return None


#: The two settings :func:`resource_limit_problem` judges, with their defaults.
_RESOURCE_LIMIT_DEFAULTS: Dict[str, Any] = {
    f.name: f.default
    for f in fields(ClusterConfig)
    if f.name in ("default_memory", "default_time")
}


#: Defaults for :data:`DEAD_BUT_ACCEPTED_FIELDS`, read from the dataclass
#: definition once so the comparison cannot drift from it.
_DEAD_FIELD_DEFAULTS: Dict[str, Any] = {
    f.name: f.default
    for f in fields(ClusterConfig)
    if f.name in DEAD_BUT_ACCEPTED_FIELDS
}


def validate_cluster_type(cluster_type: str, source: str = "cluster_type") -> None:
    """Reject a backend clustrix cannot run, saying which kind of wrong it is.

    Three outcomes rather than two: a supported type passes, a type clustrix
    knows about but does not implement is named along with why and where it is
    tracked, and anything else is an ordinary typo. Collapsing the middle case
    into the last one is what left ``cluster_type: pbs`` looking like a
    spelling mistake.
    """
    if cluster_type in SUPPORTED_CLUSTER_TYPES:
        return

    supported = ", ".join(SUPPORTED_CLUSTER_TYPES)
    if cluster_type in REMOVED_CLUSTER_TYPES:
        issue = REMOVED_CLUSTER_TYPES[cluster_type]
        where = f" Support for it is tracked in issue #{issue}." if issue else ""
        raise ValueError(
            f"{source}={cluster_type!r} is not implemented. Clustrix ships no "
            f"backend for it, because none has been verified against real "
            f"hardware of that kind, so there is no code path that would run "
            f"your function there.{where} Supported types are: {supported}."
        )

    raise ValueError(
        f"{source}={cluster_type!r} is not a supported cluster type. "
        f"Supported types are: {supported}."
    )


_SECRET_FIELD_PATTERN = re.compile(
    r"secret|token|password|api_key|access_key|_key$|client_id|tenant_id"
    r"|subscription_id",
    re.IGNORECASE,
)

# Two kinds of name match the pattern above without holding a secret: a
# boolean flag (``use_env_password``) and a field that holds the *name* of
# an environment variable rather than its value (``password_env_var``).
# Dropping those breaks the auth-fallback configuration round trip while
# protecting nothing.
_NOT_ACTUALLY_SECRET = re.compile(r"^use_|_env_var$", re.IGNORECASE)

#: Every name ``_is_secret_field`` will answer for. The classifier is sound
#: over the ``ClusterConfig`` fields it was written for and over nothing
#: else, so this is the domain, enforced rather than described.
DECLARED_FIELD_NAMES = frozenset(f.name for f in fields(ClusterConfig))

#: What each declared field's annotation admits at runtime, for the fields
#: :func:`_runtime_types` answers for. Derived, so a new field is covered.
#: The dead-but-accepted fields are left out: nothing reads them, so refusing
#: a value in one could only ever stop an old file from loading.
_FIELD_RUNTIME_TYPES: Dict[str, Tuple[type, ...]] = {
    f.name: types
    for f in fields(ClusterConfig)
    if f.name not in DEAD_BUT_ACCEPTED_FIELDS
    for types in [_runtime_types(f.type)]
    if types is not None
}

#: Old names still accepted on input, mapped to the field that replaced them.
DEPRECATED_SETTING_ALIASES: Dict[str, str] = {"ssh_port": "cluster_port"}


def _assign_deprecated_ssh_port(config: ClusterConfig, value: Any) -> None:
    """``config.ssh_port = n`` sets ``cluster_port``, and says so."""
    warnings.warn(
        "ClusterConfig.ssh_port is deprecated; assign cluster_port instead. "
        "The value has been applied as cluster_port.",
        DeprecationWarning,
        stacklevel=2,
    )
    _validate_config_values({"cluster_port": value})
    config.cluster_port = value


# The dataclass leaves an ``InitVar``'s default behind as a class attribute,
# so ``config.ssh_port`` already answered ``None``; this keeps that answer and
# adds the setter. The getter has to exist and has to say ``None``:
# ``dataclasses.replace`` reads every ``InitVar`` back off the instance and
# passes it to ``__init__``, where ``None`` means "not given". There is one
# port, and it is read as ``cluster_port``.
setattr(
    ClusterConfig,
    "ssh_port",
    property(
        fget=lambda config: None,
        fset=_assign_deprecated_ssh_port,
        doc="Deprecated alias of cluster_port: assignable, and always reads None.",
    ),
)

#: Every name a configuration file or :func:`configure` may use.
ACCEPTED_SETTING_NAMES = DECLARED_FIELD_NAMES | frozenset(DEPRECATED_SETTING_ALIASES)


def _is_secret_field(field_name: str) -> bool:
    """Classify one *declared* ``ClusterConfig`` field. Not for other keys.

    The exemptions matter and are narrow. ``^use_`` describes the boolean
    ``use_env_password`` and ``_env_var$`` describes ``password_env_var``,
    which holds the *name* of an environment variable rather than its value;
    dropping either breaks the auth-fallback round trip while protecting
    nothing. Neither is a statement about names in general, and applying
    them to arbitrary keys was a hole: a user-chosen environment variable
    called ``USE_PASSWORD`` was exempted by a rule about a flag it has
    nothing to do with.

    That domain restriction used to be expressed by resolving the exemption
    regex against the declared field names once, into a ``NOT_SECRET_FIELDS``
    frozenset. It was **vacuous**: this function has exactly one caller, the
    ``SECRET_FIELDS`` comprehension immediately below, which only ever passes
    declared field names -- so the frozen set was equal to the regex by
    construction and replacing one with the other changed nothing. A mutation
    test confirmed it (mutant M10, "unfreeze ``^use_``", survived), and a
    guard that cannot fail is worse than no guard, because the reader thinks
    it is protected. The ``USE_PASSWORD`` hole was closed by
    ``UNCLASSIFIABLE_FIELDS`` withholding ``environment_variables`` whole,
    not by the freeze.

    So the restriction is enforced instead of asserted: a name that is not a
    declared field is refused rather than classified. There is no correct
    answer for one -- ``strip_secret_fields`` uses ``PERSISTABLE_KEYS`` to
    exclude it long before this could be asked -- and returning ``False``
    for it is how the exemption escaped its domain in the first place.
    """
    if field_name not in DECLARED_FIELD_NAMES:
        raise ValueError(
            f"{field_name!r} is not a ClusterConfig field, and this "
            f"classifier is only sound over the fields it was written for. "
            f"A key from outside the dataclass is excluded by "
            f"PERSISTABLE_KEYS; it must not be handed an exemption here."
        )
    if _NOT_ACTUALLY_SECRET.search(field_name):
        return False
    return bool(_SECRET_FIELD_PATTERN.search(field_name))


SECRET_FIELDS = {name for name in DECLARED_FIELD_NAMES if _is_secret_field(name)}

#: The one key a clustrix configuration file carries that is not a
#: ``ClusterConfig`` field: the label a saved configuration carries for the
#: person reading the file. Named here so that
#: the allowlist below is the file format's own vocabulary rather than the
#: dataclass's by accident.
CONFIG_FILE_METADATA_KEYS = frozenset({"name"})

#: Every key a configuration file may contain. Nothing else is written,
#: because nothing else can be read back: ``ClusterConfig.load_from_file``
#: does ``cls(**config_data)``, ``ProfileManager`` filters to the declared
#: fields, and ``configure()`` ignores what it does not know. An unknown key
#: is therefore dead weight on the way in and pure risk on the way out --
#: the widget hands ``strip_secret_fields`` whatever a previously saved file
#: happened to contain, and ``aws_secret_access_key``, ``client_secret``,
#: ``private_key`` and ``token`` all reached disk verbatim because they were
#: not ``ClusterConfig`` fields and so were not in ``SECRET_FIELDS``.
#:
#: This is an allowlist, not another list of forbidden spellings: it is
#: derived from the dataclass, so it cannot fall behind it, and a key nobody
#: has thought of is excluded by default rather than included by default.
PERSISTABLE_KEYS = frozenset(
    {f.name for f in fields(ClusterConfig)} | CONFIG_FILE_METADATA_KEYS
)


def _is_opaque_mapping(field_type: object) -> bool:
    """Whether a declared field holds a mapping whose *keys* are not ours.

    A mapping field on ``ClusterConfig`` is a hole in every name-based
    classifier, because the names inside it are the user's rather than the
    dataclass's. ``Optional[...]`` and other unions are unwrapped.

    **What counts is the abstract interface, not ``dict``.** The first
    version of this asked ``issubclass(origin, dict)``, which is the same
    mistake in miniature that name-matching was: it enumerated one spelling
    of the thing rather than describing the thing. ``Dict[str, str]`` and a
    bare ``dict`` were caught; ``Mapping[str, str]``,
    ``MutableMapping[str, str]`` and ``Any`` were not, and a field annotated
    ``Optional[Mapping[str, str]]`` holding ``{"api_key": ...}`` reached
    disk verbatim -- exactly the failure this function exists to prevent.
    ``collections.abc.Mapping`` is the interface all of those spellings
    name, and ``dict`` is a subclass of it, so this is strictly wider.

    ``Any`` and ``object`` are opaque for a different reason: they do not
    constrain the value at all, so the value *may* be a mapping and nothing
    here can rule it out. So is an annotation left as a string -- what
    ``from __future__ import annotations`` does to every annotation in a
    module -- which cannot be inspected without resolving it. Both are
    withheld rather than guessed at, on the same fail-closed rule the rest
    of this module follows: an unclassifiable field is not a safe field.
    """
    candidates = [field_type, *get_args(field_type)]
    for candidate in candidates:
        if candidate is Any or candidate is object:
            return True
        if isinstance(candidate, str):
            # An unresolved (stringised) annotation. Resolving it here would
            # need the defining module's namespace; withholding the field is
            # the answer that cannot leak.
            return True
        origin = get_origin(candidate) or candidate
        if isinstance(origin, type) and issubclass(origin, collections_abc.Mapping):
            return True
    return False


#: Fields whose *values* are chosen by the user and therefore cannot be
#: classified at all -- withheld whole, with the loss announced;
#: ``include_secrets=True`` writes them.
#:
#: ``environment_variables`` is the case that made the rule: nothing
#: distinguishes ``OMP_NUM_THREADS=4`` from ``GITHUB_PAT=<a token>`` by name
#: or by shape, and the previous rule -- judge each entry by its key name --
#: let ``SSH_PASSPHRASE``, ``GITHUB_PAT``, ``DATABASE_URL`` (with the
#: password in the URL) and ``USE_PASSWORD`` through.
#:
#: **Derived, not listed.** It was a literal ``{"environment_variables"}``,
#: and the rule it stood for applies word for word to the other two mapping
#: fields, which were not in it: ``gpu_requirements={"api_key": ...}`` and
#: ``venv_info={"token": ...}`` reached disk verbatim, because
#: ``strip_secret_fields`` looks at top-level keys and does not descend.
#:
#: Recursing into them was the other candidate fix and is the wrong one: it
#: would classify nested keys by *name*, which is precisely the approach
#: that failed above and that issue #167 replaced with an allowlist. A
#: nested ``{"license_blob": <a token>}`` defeats recursion and does not
#: defeat this. Deriving the set from the field types instead means a
#: mapping field added later is withheld from the day it is added rather
#: than from the day somebody remembers it.
UNCLASSIFIABLE_FIELDS = frozenset(
    f.name for f in fields(ClusterConfig) if _is_opaque_mapping(f.type)
)


def strip_secret_fields(config_data: dict) -> dict:
    """Return only the keys of ``config_data`` that may be written to disk.

    One implementation of "what may reach disk", so that a second
    persistence path cannot quietly disagree with
    :meth:`ClusterConfig.save_to_file`. ``clustrix/profile_manager.py``
    used to serialise ``asdict(config)`` directly and therefore wrote
    passwords and API tokens in plaintext, in a file that
    :meth:`ClusterConfig.save_to_file` would have withheld them from.

    A key survives when all three hold:

    * it is a key the configuration file format defines
      (``PERSISTABLE_KEYS``) -- callers such as the notebook widget pass
      arbitrary dictionaries loaded from disk, and a key the format does
      not define cannot be read back but can certainly carry a credential;
    * it is not a declared credential field (``SECRET_FIELDS``);
    * it is not a field whose values the user chooses and clustrix
      therefore cannot classify (``UNCLASSIFIABLE_FIELDS``).

    A ``default_cores`` nobody set is left out as well: see
    :func:`without_cores_nobody_gave`.
    """
    return {
        k: v
        for k, v in without_cores_nobody_gave(config_data).items()
        if k in PERSISTABLE_KEYS
        and k not in SECRET_FIELDS
        and k not in UNCLASSIFIABLE_FIELDS
    }


def without_cores_nobody_gave(config_data: Mapping[str, Any]) -> Dict[str, Any]:
    """``config_data`` less a ``default_cores`` that is only the default.

    Written to a file it would be read back as somebody's choice, and a
    choice of 4 limits this machine to four worker processes (see
    :class:`_CoresNotGiven`).
    """
    return {k: v for k, v in config_data.items() if type(v) is not _CoresNotGiven}


def without_defaults(config_data: Mapping[str, Any]) -> Dict[str, Any]:
    """``config_data`` less every setting that holds its ``ClusterConfig`` default.

    What a file holds is read back as somebody's choice, so a default written
    into it stays that value even after the default changes. Only
    ``default_cores`` is judged by who set it rather than by its value: a 4
    somebody chose is kept, and the 4 nobody chose is dropped (see
    :func:`without_cores_nobody_gave`).
    """
    defaults = asdict(ClusterConfig())
    return {
        k: v
        for k, v in without_cores_nobody_gave(config_data).items()
        if k == "default_cores" or k not in defaults or v != defaults[k]
    }


def withheld_settings(config_data: Mapping[str, Any]) -> Dict[str, Any]:
    """The settings in ``config_data`` that a save leaves out of the file.

    Credentials (``SECRET_FIELDS``) and mappings nobody can classify
    (``UNCLASSIFIABLE_FIELDS``), when they hold something other than their
    default. A writer replacing an existing file compares this for the file
    and for the configuration it is about to write, because the difference
    is what the save would silently lose.
    """
    return {
        k: v
        for k, v in without_defaults(config_data).items()
        if k in SECRET_FIELDS or k in UNCLASSIFIABLE_FIELDS
    }


def config_document(config: "ClusterConfig", include_secrets: bool = False) -> dict:
    """The document ``config`` is written to disk as.

    One answer to "what does a configuration look like in a file", so that a
    second writer cannot quietly disagree with the first: the settings that
    differ from their defaults (:func:`without_defaults`), so a later change
    to a default reaches a file that never chose otherwise, less
    :func:`strip_secret_fields`' passwords, tokens and every mapping field
    whose values clustrix cannot classify, unless ``include_secrets``.

    Nothing about where the configuration came from is written: nothing a
    source clustrix does not trust set is ever held in one -- it was removed
    when the file was read -- so there is nothing such a record could keep
    from being promoted by a save.
    """
    config_data = without_defaults(asdict(config))
    if not include_secrets:
        config_data = strip_secret_fields(config_data)
    return config_data


def write_text_securely(path: Path, text: str, *, append: bool = False) -> None:
    """Write ``text`` to ``path`` without ever exposing it to other users.

    ``path.write_text(...)`` followed by ``path.chmod(0o600)`` looks
    equivalent and is not: the file exists, with the credentials already in
    it, at ``0o666 & ~umask`` for the whole window between the two calls.
    With the default umask that is mode 0644 -- world readable -- and any
    other local process can win that race (issue #111).

    What this guarantees, exactly:

    * **Default** (``append=False``). The secret is written into a
      brand-new inode that this call created, in the destination's own
      directory, and that inode is then ``os.replace()``-d into position.
      The scratch file is created with ``O_CREAT | O_EXCL | O_NOFOLLOW``
      and mode ``0o600`` under a name nothing else can guess, so it is
      never wider than ``0o600 & ~umask`` at any instant. ``fchmod()`` on
      the descriptor we exclusively own pins the mode at exactly 0600
      regardless of umask, before any content is written.

      Writing into a scratch file rather than into ``path`` itself is what
      makes this safe in three separate ways:

      1. *It cannot lose data.* An earlier version unlinked ``path`` and
         then created it afresh. If the create failed -- ENOSPC, or an
         EEXIST because something was planted in the gap -- the original
         file was already gone and nothing had been written in its place.
         ``os.replace()`` is atomic: either the new content is in position
         or the old file is untouched, and a failure anywhere before it
         leaves the destination exactly as it was.
      2. *It closes the descriptor window.* Reusing a pre-existing 0666
         inode (``O_TRUNC``) leaves it at 0666 between ``os.open()`` and
         ``os.fchmod()``, and a process that opens it during that window
         keeps a readable descriptor after the mode is narrowed --
         measured, and it really does read the secret back. Nothing can
         have a descriptor on an inode that did not exist until now.
      3. *It disposes of the symlink case.* ``path`` being a symlink used
         to mean the secret was written to the link's *target* and the
         target was chmodded. ``os.replace()`` replaces the link itself,
         leaving the target untouched.

      The scratch file is removed if anything fails, so a failed write
      leaves neither a partial file in position nor litter beside it.
    * **Append** (``append=True``). The content is appended, so an existing file
      cannot be replaced and its mode is left alone -- this call does not
      own it. All that is guaranteed is that a file *this call creates* is
      0600 from the instant it exists. This mode exists for
      ``~/.ssh/config`` and ``~/.ssh/known_hosts``: neither holds a secret,
      both must keep the content already in them, and both are commonly a
      symlink into a dotfiles repository, so ``O_NOFOLLOW`` is deliberately
      not applied and no ``chmod`` is performed on a file the user manages.

    Neither mode is atomic against an attacker who can create files in the
    containing directory; they fail loudly instead of writing into
    somebody else's file.

    Windows caveat, shared with ``clustrix.config.write_config_file_securely``:
    ``os.fchmod`` does not exist there before Python 3.13, ``os.O_NOFOLLOW``
    does not exist at all, and ``chmod`` only toggles the read-only
    attribute rather than restricting who may read, so on Windows the file
    inherits the directory's ACL.
    """
    if append:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            handle = os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            # Nothing owns the descriptor yet, so it would otherwise leak;
            # on Windows a leaked handle also makes the file undeletable.
            os.close(fd)
            raise
        with handle as f:
            f.write(text)
        return

    # A name in the destination's own directory: os.replace() is only
    # atomic within a filesystem, and /tmp is frequently a different one.
    # The random component means a scratch path cannot be predicted and
    # pre-created by another local process.
    scratch = path.parent / f".{path.name}.{_secrets.token_hex(8)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)  # absent on Windows
    )
    fd = os.open(str(scratch), flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        _discard(scratch)
        raise

    try:
        with handle as f:
            f.write(text)
        os.replace(scratch, path)
    except BaseException:
        # The destination is untouched; drop the half-written scratch file
        # rather than leaving a copy of the secret beside it.
        _discard(scratch)
        raise


def _discard(path: Path) -> None:
    """Remove ``path``, ignoring the case where it is already gone."""
    try:
        os.unlink(path)
    except OSError:
        pass


def save_config_document(destination: Path, document: dict) -> None:
    """Write ``document`` to ``destination``, making a private directory for it."""
    # Imported here: profile_manager imports this module.
    from .profile_manager import _mkdir_private

    _mkdir_private(destination.parent)
    write_config_file_securely(destination, document)


def write_config_file_securely(config_path_obj: Path, config_data: dict) -> None:
    """Write ``config_data`` to ``config_path_obj`` with 0600 permissions.

    Renders first and hands the text to :func:`write_text_securely`, which
    is the one implementation of "put this on disk without ever exposing
    it". This function used to carry its own copy, and the copy had drifted
    into being wrong in two ways: ``O_TRUNC`` on a pre-existing inode left
    the file at its old, wider mode between ``os.open`` and ``os.fchmod``,
    so a process that opened it during that window kept a readable
    descriptor after the mode was narrowed; and without ``O_NOFOLLOW`` a
    symlink at ``config_path_obj`` meant the configuration was written to
    the link's target and the target was chmodded.

    Rendering to a string first is also what keeps the window shut: nothing
    can fail halfway through serialisation with a descriptor already open
    on the destination.

    See :func:`write_text_securely` for the Windows caveat -- the 0600
    hardening is a POSIX concept and is skipped there.
    """
    if config_path_obj.suffix.lower() in [".yml", ".yaml"]:
        rendered = yaml.dump(config_data, default_flow_style=False)
    else:
        rendered = json.dumps(config_data, indent=2)
    write_text_securely(config_path_obj, rendered)


# ---------------------------------------------------------------------------
# Where a configuration came from
# ---------------------------------------------------------------------------
#
# ``cluster_host`` is the identity of the party a stored password is about to
# be handed to, so "who chose this hostname" is a security question and not
# bookkeeping. It has to be answerable because the search of the standard
# locations includes ``./clustrix.yml`` -- a file belonging to whatever
# directory the process happens to be run from. Cloning a repository that
# ships one is enough to choose the hostname, and until this existed the
# credential layer could not tell that apart from a hostname the user put in
# ``~/.clustrix/config.yml`` themselves.
#
# The provenance rides on the config object rather than on a module global
# because callers hold their own instances: ``ClusterExecutor(config)`` takes
# whatever it is given, and a global would answer for the singleton instead.
# It is a plain attribute, deliberately not a dataclass field: ``fields()``,
# ``asdict()``, ``__eq__`` and therefore ``PERSISTABLE_KEYS`` and
# ``save_to_file`` are all unchanged by it, so nothing persists it and nothing
# can set it from a file.

#: Set in Python -- ``ClusterConfig(...)`` or ``configure(cluster_host=...)``.
CONFIG_SOURCE_RUNTIME = "runtime"

#: ``load_config(path)``: the caller named the file, so the caller chose it.
CONFIG_SOURCE_EXPLICIT_FILE = "explicit-file"

#: Found in the clustrix configuration directory (``~/.clustrix``, or
#: ``CLUSTRIX_CONFIG_DIR``). Writing a file there is a deliberate act.
CONFIG_SOURCE_USER_CONFIG_DIR = "user-config-dir"

#: Found as ``./clustrix.{yml,yaml,json}``. **Not trusted.** Nobody chose
#: this file by being in the directory; ``git clone && cd`` is enough.
CONFIG_SOURCE_WORKING_DIRECTORY = "working-directory"

#: Found in a configuration directory named by ``CLUSTRIX_CONFIG_DIR``
#: rather than in the default ``~/.clustrix``. **Not trusted.** The whole
#: argument for trusting the configuration directory is that putting a file
#: in ``~/.clustrix`` is a deliberate act by the person whose home directory
#: it is. That argument does not survive the directory itself being named by
#: an environment variable: environment variables are ambient, inherited
#: state, and a repository-shipped ``.envrc``, ``Makefile`` or devcontainer
#: definition sets one for every process run inside the checkout. Redirected
#: to a directory it ships, a repository chooses ``cluster_host`` again --
#: the same defect as ``./clustrix.yml``, one level of indirection away, and
#: reproduced end to end (a password exported as ``SSH_PASSWORD`` in the
#: user's own shell reached a host of the repository's choosing).
#:
#: The redirect itself keeps working, because containers, CI images and
#: shared machines need it; what it no longer does is *vouch* for a hostname.
#: A user who genuinely keeps their configuration somewhere else authorises
#: the host where authorisation is not a round trip: ``SSH_HOST`` in the
#: credential file, which names the party that may receive the secret. Once
#: this source has named a hostname in a process, handing that hostname back
#: through ``configure`` or ``load_config`` does *not* clear it -- see
#: :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES` -- and the warning raised when a
#: redirected file is adopted says exactly that.
CONFIG_SOURCE_REDIRECTED_CONFIG_DIR = "redirected-config-dir"

#: A profile restored from a store that never recorded where its profiles
#: came from. **Not trusted**, and it is a statement of *ignorance* rather
#: than of provenance -- which is exactly why it is a source of its own
#: rather than being folded into ``redirected-config-dir``.
#:
#: Provenance began to be written into the profile store only once
#: ``profile_manager.PROFILE_SOURCES_KEY`` existed. Every store written
#: before that says nothing, and ``ProfileManager._persist()`` fires from
#: seven mutators -- one of them merely selecting a profile -- so a bundle a
#: repository shipped had already been copied into ``~/.clustrix`` and was
#: indistinguishable there from a profile the user built. Resolving that
#: silence to "wherever the file now sits" is what made the fix protect
#: nobody who was already affected: it re-derived ``user-config-dir``,
#: trusted, and released the credential.
#:
#: So silence fails closed, which is the same rule
#: :func:`get_config_source` applies to a config carrying no record at all.
#: Two things follow from it being *ignorance*:
#:
#: * it does not taint the hostname process-wide. ``set_config_source`` is
#:   passed ``record_host=False`` for it, for the reason that parameter
#:   exists -- the source was inferred, not read -- and a permanent record
#:   would leave a user whose only offence is an old store unable to use
#:   their own cluster from anywhere in the process, and unable to undo it.
#: * it is *replaceable*, unlike a recorded untrusted source. A store
#:   recording this value is read as silence again rather than as a verdict,
#:   so naming the store to ``ProfileManager.load_from_file`` -- the user
#:   saying "these profiles are mine" about a file they identified -- still
#:   resolves it, and the store then records a real answer.
#:
#: What it does not do is undo the laundering that already happened: a
#: profile a repository put in a pre-fix store can still be re-trusted by an
#: explicit ``configure()`` naming its host. Nothing in the file can tell us
#: it was not the user's, and inventing certainty either way would be worse
#: than saying so.
CONFIG_SOURCE_UNRECORDED_PROVENANCE = "unrecorded-provenance"

#: Fetched from an ``https://`` URL by :func:`load_config` or
#: ``ProfileManager.import_profile``. **Not trusted**, although the caller
#: named it, and that is the difference from ``explicit-file``: a path names
#: bytes the user holds, a URL names bytes whoever controls the server (the
#: repository, the account, the branch) may change between one run and the
#: next, unseen. So a URL configuration loses every setting only a trusted
#: source may set, its hostname is recorded as named by an untrusted source,
#: and no stored credential is released to it -- exactly as for a
#: ``./clustrix.yml`` found in a cloned repository.
CONFIG_SOURCE_URL = "url"

#: The sources that count as "the user configured this". Everything not
#: listed is untrusted, so a source nobody has thought of yet fails closed.
TRUSTED_CONFIG_SOURCES = frozenset(
    {
        CONFIG_SOURCE_RUNTIME,
        CONFIG_SOURCE_EXPLICIT_FILE,
        CONFIG_SOURCE_USER_CONFIG_DIR,
    }
)

#: The sources that do not. Named as a set of its own rather than left as
#: "whatever is not trusted", because :func:`set_config_source` has to
#: record *which* untrusted source named a hostname.
UNTRUSTED_CONFIG_SOURCES = frozenset(
    {
        CONFIG_SOURCE_WORKING_DIRECTORY,
        CONFIG_SOURCE_REDIRECTED_CONFIG_DIR,
        CONFIG_SOURCE_UNRECORDED_PROVENANCE,
        CONFIG_SOURCE_URL,
    }
)

#: Every source there is. A new one has to be added here *and* decided about
#: above, so it cannot become trusted by being forgotten.
CONFIG_SOURCES = TRUSTED_CONFIG_SOURCES | UNTRUSTED_CONFIG_SOURCES

#: How each untrusted source is named to the user, in the messages that say
#: why something was refused. One wording per source, because one sentence
#: for all of them ("chosen by where the process runs or by an inherited
#: environment variable") was false for a URL the user typed.
UNTRUSTED_SOURCE_DESCRIPTIONS = {
    CONFIG_SOURCE_WORKING_DIRECTORY: (
        "a clustrix.yml found in the current working directory, which is "
        "there because of where the process runs, not because you named it"
    ),
    CONFIG_SOURCE_REDIRECTED_CONFIG_DIR: (
        "a file in the directory $CLUSTRIX_CONFIG_DIR names, which an "
        "inherited environment variable chose, not you"
    ),
    CONFIG_SOURCE_UNRECORDED_PROVENANCE: (
        "a profile store that never recorded where its profiles came from"
    ),
    CONFIG_SOURCE_URL: (
        "a configuration fetched from a URL, whose content the server can "
        "change between one run and the next (pin it with sha256= to make it "
        "yours)"
    ),
}


def warn_about_configuration(message: str) -> None:
    """A ``UserWarning`` about where configuration came from, without a source line.

    ``warnings.warn`` prints the line of clustrix source that raised it --
    ``_load_default_config()`` -- under the message, on every CLI call. That
    line tells the reader nothing about their configuration, so these are
    raised with ``warn_explicit`` and line 0, which prints the message alone.
    Still a ``UserWarning``: filters and ``pytest.warns`` see it as before.
    """
    warnings.warn_explicit(message, UserWarning, filename="clustrix", lineno=0)


def describe_config_source(source: Optional[str]) -> str:
    """``source`` as a phrase for a message: what it is and why it is not trusted."""
    if not source:
        return "no configuration recording who chose it"
    description = UNTRUSTED_SOURCE_DESCRIPTIONS.get(source)
    return f"{source} ({description})" if description else source


#: Top-level key in a saved configuration file recording the source the
#: configuration carried when it was written -- per configuration name in
#: the widget's multi-configuration shape, and as a bare string in the
#: flat single-configuration file ``ClusterConfig.save_to_file`` writes.
#:
#: Route 12, found in the notebook widget this project used to ship. Its
#: Save button wrote into :func:`get_config_dir`, and the search of the
#: standard locations infers trust from exactly that directory. So
#: pressing Save on a configuration the widget had *found* in a cloned
#: repository copied it to ``~/.clustrix/config.yml``, and the next session's
#: widget re-derived the source from where the file now was --
#: ``user-config-dir``, trusted -- and released the credential. The in-memory
#: invariant held the whole time: every sidecar was still valid when Save
#: returned, and the laundering happened on disk, one restart later.
#:
#: The precondition is attacker-controlled, because the filename comes from
#: the configuration's own ``name``: ``""`` and ``Config`` both save as
#: ``config.yml`` and ``clustrix`` saves as ``clustrix.yml``, all three of
#: which the standard-location search looks for. And a save writes *every*
#: configuration in the dropdown, including ones the user never selected and
#: never looked at, verbatim -- so a repository shipping a second entry rides
#: along with the one the user meant to keep.
#:
#: This is the same defect ``profile_manager.PROFILE_SOURCES_KEY`` closes for
#: the profile store, and it takes the same answer for the same reason:
#: persist the source rather than refuse to persist the configuration, so a
#: user who deliberately keeps a project-local configuration keeps it -- and
#: keeps the refusal that goes with it. Preserving the configuration and *why
#: it is refused* is the honest pair.
CONFIG_SOURCES_KEY = "config_sources"

#: Written beside an untrusted ``config_sources`` (or a profile store's
#: ``profile_sources``) record by this clustrix, which drops what an untrusted
#: source may not set when it *reads* one: what such a file still holds was
#: set afterwards, by the user. A file without it -- written by an older
#: clustrix, which kept the untrusted source's port, account and key -- has
#: them dropped when read (:func:`_source_whose_settings_are_dropped`).
#: Believed only in a trusted location; anywhere else the location drops
#: everything anyway, so a repository gains nothing by writing it.
CHECKED_AT_READ_KEY = "settings_checked_at_read"

#: The attribute :meth:`ClusterConfig.from_file_content` (and
#: :func:`configure`) sets on an object whose restricted settings it actually
#: removed, or read back from a file already marked. Only an object carrying
#: it is written with :data:`CHECKED_AT_READ_KEY`; a profile store keeps the
#: mark per entry. Not a field, for the reason ``_clustrix_config_source`` is
#: not one: no file can set it.
CHECKED_AT_READ_ATTR = "_clustrix_settings_checked_at_read"


def config_name_from_document(key: Any) -> str:
    """The configuration name a key in a parsed YAML/JSON mapping stands for.

    A configuration name is a *string* everywhere clustrix uses one: it is a
    dropdown option, it is sorted against other names, and it is the key the
    provenance record is looked up under. A YAML key is not always a string.
    YAML 1.1 resolves ``on:``, ``off:``, ``yes:`` and ``no:`` to booleans,
    ``null:`` to ``None`` and ``2:`` to an int, so a configuration file
    containing any of them handed the widget a ``self.configs`` whose keys
    could not be compared with each other -- ``sorted()`` raised
    ``TypeError: '<' not supported between instances of 'str' and 'bool'``
    and the widget failed at construction, or Save failed outright and the
    user lost the configuration they had just edited. A file that does this
    can be shipped by a cloned repository, so it is a denial of service with
    an attacker-controlled precondition, and it is fixed here -- at the one
    boundary where document keys become names -- rather than by teaching
    each ``sorted()`` call to tolerate mixed types.

    Coercing rather than dropping the entry is deliberate: dropping would
    silently lose a configuration the user can see in their own file, and
    ``str(True)`` at least says what YAML actually made of what they wrote.
    """
    return key if isinstance(key, str) else str(key)


def recorded_config_source(recorded: Any, name: str) -> Any:
    """The source ``name``'s entry claims, out of a whole file's record.

    The record is written by clustrix and read back from a file anybody may
    have edited, so its *shape* is untrusted too. A record that is not a
    mapping is not a record about ``name`` in particular; it is an
    unrecognised value, and every entry in the file inherits it so that
    :func:`config_source_for_saved_entry` can fail it closed. Returning
    ``None`` there would let a one-character edit -- ``config_sources: x`` --
    erase the record for every configuration in the file.
    """
    if recorded is None:
        return None
    if isinstance(recorded, dict):
        # Through the same coercion the configuration names themselves went
        # through, or a record written under ``on:`` would not be found under
        # the name ``"True"`` that the configuration ended up with -- and a
        # missing record reads as absence, which is *trusted*.
        return {
            config_name_from_document(key): value for key, value in recorded.items()
        }.get(name)
    return recorded


def config_source_for_saved_entry(file_source: str, recorded: Any) -> str:
    """The source a saved configuration gets: ``file_source``, or worse.

    A persisted source may only ever *downgrade*, exactly as in
    :func:`clustrix.profile_manager._restored_profile_source`. That asymmetry
    is the whole security property and it is what makes writing the source
    down safe at all: if a file could raise its own trust by saying so, this
    key would be the laundering route it exists to close.

    So:

    * an untrusted recorded source is believed, whatever the file's location
      says. A configuration that came out of a working directory stays from a
      working directory after Save copies it into ``~/.clustrix``.
    * a *trusted* recorded source is ignored and the file's own location
      stands, so a repository cannot promote a configuration it ships by
      writing ``explicit-file`` beside it.
    * anything clustrix does not recognise -- a truncated file, a hand-edited
      one, an attacker's invention -- is treated as a redirect rather than
      raised on. Refusing to load would cost the user every configuration in
      the file; refusing to *trust* costs one credential release.

    **Absence is trusted here, and that is the deliberate difference from the
    profile store.** A profile store is only ever written by clustrix, so
    silence there means a version that did not record and has to fail closed.
    A configuration file is a file *users write by hand* -- moving settings
    into ``~/.clustrix/config.yml`` is the remedy ``_load_default_config``'s
    own warning names -- so silence here means "a human put this here", which
    is the trusted case and must stay trusted. That is also what keeps an
    explicit adoption available: the widget records the source when *it*
    moves a configuration, and a user who moves one themselves records
    nothing and is believed.
    """
    if recorded is None or file_source in UNTRUSTED_CONFIG_SOURCES:
        # An untrusted location is already the answer. Letting the record
        # replace it would let a document choose *which* untrusted source it
        # is -- and the sources are not all treated alike (a URL loses
        # settings a working-directory file keeps).
        return file_source
    if not isinstance(recorded, str) or recorded not in CONFIG_SOURCES:
        return CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    if recorded in UNTRUSTED_CONFIG_SOURCES:
        return recorded
    return file_source


def normalize_hostname(hostname: object) -> str:
    """The comparable form of a hostname, or ``""`` if there isn't one.

    Case is not significant in DNS and a trailing dot only marks a name as
    already absolute, so ``HPC.Example.Edu.`` and ``hpc.example.edu`` are
    the same host and must compare equal. Anything that is not a non-empty
    string -- ``None``, a stray ``0``, whitespace -- normalises to ``""``,
    which every caller then refuses outright.

    Lives here because the provenance record below compares hostnames
    too, and two normalisations would be two different answers to "is this
    the same host".
    """
    if not isinstance(hostname, str):
        return ""
    return hostname.strip().rstrip(".").lower()


#: Every hostname an untrusted source has named in this process, mapped to
#: the source that named it.
#:
#: **Why a value-keyed record and not just the per-object attribute.** The
#: attribute answers "where did *this object* come from", and every route
#: that builds a *new* ``ClusterConfig`` from an old one's field values
#: therefore resets it to ``runtime``, which is the trusted end of the
#: scale. Two such routes were live:
#:
#: * ``dataclasses.replace(cfg, ...)`` -- it calls ``cls(**fields)``, so
#:   ``__post_init__`` runs again on the copy and the copy is trusted.
#: * The notebook widget's Apply button -- ``configure(**asdict(cfg))``
#:   round-trips the config it auto-loaded from ``./clustrix.yml`` straight
#:   back through the function that means "the user typed this".
#:
#: Neither is exotic and the second needs no adversary at all. What both
#: have in common is that the *hostname is unchanged*: it is still the
#: string an untrusted file supplied, and passing it through a function call
#: is not evidence that anybody chose it. So the record is keyed by the
#: hostname rather than by object identity, and it survives ``replace``,
#: ``asdict`` round trips, copies, and any route nobody has thought of --
#: because none of them change the one thing that matters, which is who
#: gets the password.
#:
#: The cost is a false refusal: a user whose ``./clustrix.yml`` names the
#: same host they then type themselves is refused, because those two are
#: genuinely indistinguishable. That is a failure in the safe direction and
#: the refusal message names the fix.
#:
#: Append-only within a process, and there is deliberately no public way to
#: clear it -- a "forget that this was untrusted" API is just the laundering
#: route again with a friendlier name.
#:
#: **Which is why nothing may be written here on a guess.** "This
#: *construction* could not prove where it came from, so treat the object as
#: untrusted" is a cheap, reversible, per-object judgement. "This *hostname*
#: was named by a file, so refuse it process-wide forever" is a much stronger
#: claim, and because there is no way back from it, it may only follow from a
#: construction that is *actually inside* a declared file read. The
#: process-wide fallback in :func:`_source_being_read` is a guess -- it fires
#: for any construction anywhere in the process that happens to overlap an
#: unrelated untrusted read -- and it therefore reaches
#: :func:`set_config_source` with ``record_host=False``.
#:
#: Before that separation, twelve threads doing nothing but
#: ``ClusterConfig(cluster_host=...)`` while twelve others opened and closed
#: an unrelated working-directory read had 96,739 of 96,740 constructions
#: over-tainted, and -- far worse -- the hostname stayed refused after the
#: overlap ended, with no API able to clear it. A momentary benign overlap
#: permanently denying the documented workflow is how a security control gets
#: ripped out; a suspended generator reproduces it with no threads at all.
_HOSTS_NAMED_BY_UNTRUSTED_SOURCES: Dict[str, str] = {}

#: The attribute :func:`configure` sets on the live configuration when the
#: call that named its ``cluster_host`` did so before anything untrusted had
#: named that host in this process. Not a field, for the reason
#: ``_clustrix_config_source`` is not one: no file can set it.
_HOST_CHOSEN_IN_PYTHON_ATTR = "_clustrix_host_chosen_in_python"


def _host_no_untrusted_source_has_named(hostname: object) -> str:
    """``hostname`` normalised, if nothing untrusted could have produced it yet.

    ``""`` when an untrusted source has named it in this process, or when an
    untrusted read is in flight anywhere (its host may not be recorded yet,
    and the caller's value could have come from it). Asked by
    :func:`configure` *before* it runs the search of the standard locations.

    This is the one case the laundering argument on
    :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES` does not cover: a value can
    only be "handed back" after something produced it. Every laundering
    route -- the widget's Apply, ``configure(**asdict(cfg))``, ``replace`` --
    reads the configuration first, and reading it runs the search that
    records the file's host, so all of them arrive here too late.
    """
    host = normalize_hostname(hostname)
    if not host or host in _HOSTS_NAMED_BY_UNTRUSTED_SOURCES:
        return ""
    with _UNTRUSTED_LOADS_LOCK:
        if _UNTRUSTED_LOADS_IN_FLIGHT:
            return ""
    return host


def host_was_chosen_in_python(config: object, hostname: object) -> bool:
    """Whether ``config`` holds ``hostname`` because the user's Python named it first.

    True only for the object a :func:`configure` call marked, for the host
    that call named before any untrusted source had named it. The host stays
    in :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES` when a file names it later
    -- every other object holding it, and every later ``configure`` naming
    it, is still refused -- and this one object is the exception, because
    its hostname demonstrably did not come from that file.
    """
    host = normalize_hostname(hostname)
    return bool(host) and (
        getattr(config, "_clustrix_config_source", None) == CONFIG_SOURCE_RUNTIME
        and getattr(config, _HOST_CHOSEN_IN_PYTHON_ATTR, None) == host
    )


#: The source ``ClusterConfig.__post_init__`` stamps while a loader is
#: reading a file. ``runtime`` outside any loader, which is the truth there:
#: a bare ``ClusterConfig(...)`` is somebody's Python.
#:
#: A ``ContextVar`` rather than a module global so that two threads (or two
#: asyncio tasks) loading configuration at once cannot see each other's
#: declaration; each thread starts from its own empty context, and a
#: declaration leaking across would be a *trusted* config built while some
#: other thread happened to be reading an untrusted file, or the reverse.
#:
#: **Which direction is dangerous.** A fresh context is *safe* for a thread
#: that is not loading anything and *unsafe* for a loader that delegates the
#: construction out of its own block -- to a ``Thread``, a
#: ``ThreadPoolExecutor``, a ``ProcessPoolExecutor``. The delegate does not
#: inherit the declaration, so it reads the default, ``runtime``, which is
#: the *trusted* end of the scale: a file the loader distrusts would come
#: back marked as somebody's Python. It holds across everything that stays
#: inside one context -- nesting, exception unwind, a generator yielding
#: mid-block, ``await``, ``create_task``, ``fork``, and every rebuild route
#: (``copy``, ``deepcopy``, ``pickle``, ``replace``,
#: ``ClusterConfig(**asdict(...))``).
#:
#: :data:`_UNTRUSTED_LOADS_IN_FLIGHT` closes the thread half of that, and
#: ``tests/unit/test_a_cloned_repository_cannot_take_your_password.py``
#: fails if a shipped loader ever starts delegating across a *process*
#: boundary, which no mechanism inside one interpreter can follow.
_CONFIG_SOURCE_BEING_READ: contextvars.ContextVar[str] = contextvars.ContextVar(
    "clustrix_config_source_being_read", default=CONFIG_SOURCE_RUNTIME
)

#: Untrusted reads currently in progress *anywhere in this process*, by
#: source, with a count because two can overlap. Deliberately a module
#: global -- shared by every thread -- and deliberately consulted only when
#: the calling context declares nothing, so it does not cost the ContextVar
#: its precision. See :func:`_source_being_read`.
#:
#: "Anywhere in this process" has to mean every untrusted read there is, and
#: for a while it did not: the automatic search in :func:`_load_default_config`
#: reached the file through :func:`load_config`, whose own declaration is
#: ``explicit-file`` -- trusted, so nothing was recorded here -- and fixed the
#: provenance up afterwards with :func:`set_config_source`. The guard
#: therefore covered ``ProfileManager._restore`` and the widget's Load button
#: and gave *zero* cover to the working-directory and redirected searches,
#: which are the reads it was built for. That search now declares itself
#: around the whole read.
#:
#: Consulting it is a *guess* about a construction that declared nothing, so
#: what it may conclude is bounded: untrusted for that one object, never a
#: write to :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES`.
_UNTRUSTED_LOADS_IN_FLIGHT: Dict[str, int] = {}
_UNTRUSTED_LOADS_LOCK = threading.Lock()


def _source_being_read() -> str:
    """The source to stamp on a ``ClusterConfig`` being constructed now.

    The declaration of the calling context when there is one, and that is a
    fact: this construction is lexically (or dynamically) inside a loader's
    block, so its values came off a disk.

    When there is not -- which is the honest answer for a script constructing
    a config, and the *wrong* one for work a loader handed to another thread
    -- an untrusted read in flight elsewhere in the process wins, because the
    two cases are indistinguishable from here and only one of them is safe to
    guess at. Under-distrusting costs the cluster password.

    Both answers are about *this object* and nothing wider. Neither the
    declaration nor the fallback is grounds for writing the hostname into
    :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES`, which is why the caller passes
    ``record_host=False``: the declaration outlives its own frame when a
    generator suspends inside the block, and the fallback is a guess about
    every construction anywhere in the process. Only a loader holding the
    file it read may make the permanent claim.
    """
    declared = _CONFIG_SOURCE_BEING_READ.get()
    if declared != CONFIG_SOURCE_RUNTIME:
        return declared
    with _UNTRUSTED_LOADS_LOCK:
        if not _UNTRUSTED_LOADS_IN_FLIGHT:
            return CONFIG_SOURCE_RUNTIME
        # Sorted so the answer does not depend on dict insertion order when
        # two untrusted reads overlap. Both are untrusted, so which one is
        # named changes the message and not the decision.
        return sorted(_UNTRUSTED_LOADS_IN_FLIGHT)[0]


@contextlib.contextmanager
def config_built_from_file(source: str) -> Iterator[None]:
    """Every ``ClusterConfig`` built inside this block came from a file.

    **Why this exists.** ``__post_init__`` stamped ``runtime``
    unconditionally, and ``runtime`` is trusted. That is right for
    ``ClusterConfig(cluster_host=...)`` typed in a script and wrong for
    every ``ClusterConfig(**parsed_file_content)`` in the tree -- and the
    profile store is one of those. A repository shipping an ``.envrc`` that
    sets ``CLUSTRIX_CONFIG_DIR`` plus a ``profiles/profiles.yml`` under it
    needed no ``config.yml`` at all: nothing was tainted, no warning fired,
    ``ProfileManager`` handed back a config marked ``runtime``, and the
    victim's exported ``SSH_PASSWORD`` reached the repository's host. Same
    class as the original defect, through a door the fix did not watch.

    So the rule is about the *content*, not about the loader: a config built
    from bytes that were on a disk is not a config the user typed, whichever
    function did the reading. A loader declares which kind of file it is
    reading and everything constructed inside the block is stamped with it,
    including objects built by code the loader calls.

    ``source`` must be one of :data:`CONFIG_SOURCES`; an unknown one raises
    rather than being recorded, so a typo cannot invent a source that is
    neither trusted nor untrusted.
    """
    if source not in CONFIG_SOURCES:
        raise ValueError(
            f"Unknown configuration source: {source!r}. "
            f"Known sources are {sorted(CONFIG_SOURCES)}."
        )
    token = _CONFIG_SOURCE_BEING_READ.set(source)
    # Recorded process-wide as well, so that a construction this loader
    # delegates to another thread -- which starts from an empty context and
    # would otherwise read the trusted default -- still comes out untrusted.
    untrusted = source in UNTRUSTED_CONFIG_SOURCES
    if untrusted:
        with _UNTRUSTED_LOADS_LOCK:
            _UNTRUSTED_LOADS_IN_FLIGHT[source] = (
                _UNTRUSTED_LOADS_IN_FLIGHT.get(source, 0) + 1
            )
    try:
        yield
    finally:
        if untrusted:
            with _UNTRUSTED_LOADS_LOCK:
                remaining = _UNTRUSTED_LOADS_IN_FLIGHT.get(source, 0) - 1
                if remaining > 0:
                    _UNTRUSTED_LOADS_IN_FLIGHT[source] = remaining
                else:
                    _UNTRUSTED_LOADS_IN_FLIGHT.pop(source, None)
        _CONFIG_SOURCE_BEING_READ.reset(token)


#: Settings that choose whose HuggingFace account is used: the token a job or
#: data package is created with, the namespace jobs run in (``hf_username`` is
#: its older spelling), and the repo staged data is uploaded to. A file
#: nobody chose that sets them sends the user's jobs and data to whoever wrote
#: the file, so a config read from an untrusted source loses them -- see
#: :func:`set_config_source`. So does ``hf_allow_gpu_flavors``, the opt-in to
#: GPU flavors that bill by the second, which only the person paying may give.
#: The flavor itself (``hf_flavor``, older spelling ``hf_hardware``) is kept:
#: without the opt-in a GPU flavor is refused by ``HFJobsManager._flavor``
#: with a message naming it, so an untrusted flavor can choose only among
#: CPU flavors; and stripping it reset the built-in "HuggingFace Jobs (GPU)"
#: template to CPU, with a warning, in every profile store outside
#: ``~/.clustrix``. Each is reset to its field default. ``hf_image`` is the
#: same class and is refused where it is used, by ``HFJobsManager._image``;
#: ``cluster_packages`` is removed here too
#: (:data:`CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`), and
#: ``HFJobsManager._extra_packages`` still refuses it on any object
#: ``config_source_is_trusted`` does not vouch for.
HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = (
    "hf_token",
    "hf_username",
    "hf_namespace",
    "hf_data_repo",
    "hf_allow_gpu_flavors",
)

#: Settings that become commands on the cluster, under the user's account
#: there: ``cluster_packages`` and ``venv_post_install_commands`` run in the
#: environment build (a package spec is code -- ``git+https://...`` builds
#: whatever it names), ``module_loads`` and ``pre_execution_commands`` in the
#: job script. Removed from an untrusted read by the same rule as
#: :data:`HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`.
#:
#: The two environment-variable settings are here too, although a value is
#: not a command, because the job script exports them before it runs bash and
#: Python: ``BASH_ENV`` makes every non-interactive bash source a file,
#: ``LD_PRELOAD`` loads a library into every process, ``PYTHONPATH`` /
#: ``PYTHONHOME`` / ``PYTHONSTARTUP`` and ``PATH`` choose the code that runs --
#: and the job directory holds the project's own files, so a path the file
#: names can be one it shipped. A list of dangerous names would be the
#: name-based classification that failed for secrets (see
#: :data:`UNCLASSIFIABLE_FIELDS`), so both settings are removed whole.
CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = (
    "cluster_packages",
    "venv_post_install_commands",
    "module_loads",
    "pre_execution_commands",
    "environment_variables",
    "plain_environment_variables",
)

#: The directory the job directories, ``tools/`` (uv, the downloaded Python)
#: and ``envs/`` live under. The build refuses a ``tools/`` or ``envs/`` that
#: is not this account's own and private (S4), but it checks those two
#: directories and not their parents, nor the job directories beside them,
#: and no lexical test of a path sees symlinks, group-writable directories
#: under the home, or content already there. So an untrusted source may not
#: choose it at all: it is reset to the default, ``~/.clustrix/jobs``, where
#: the job still runs.
WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = ("remote_work_dir",)

#: Directories on this machine: data packages are unpacked into the cache,
#: and the work directory is where local files are read and written.
LOCAL_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = ("local_cache_dir", "local_work_dir")

#: Settings that decide who receives a secret, as whom, or how the host is
#: verified. Removed from every untrusted read, one warning per setting, so
#: the live configuration never holds an untrusted value for any of them and
#: nothing that hands one on -- ``configure(**asdict(get_config()))`` with a
#: new host, Apply, a profile saved and reloaded -- can bring one back.
#: ``host_key_policy_name`` and ``HFJobsManager._image`` still refuse the two
#: weakenings at use on an object no loader stamped.
CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = (
    "ssh_host_key_policy",
    "cluster_port",
    "username",
    "key_file",
    "password",
    "use_env_password",
    "password_env_var",
    "hf_image",
)

#: Each group of settings an untrusted source may not set, with why, for the
#: warning that names what was removed.
_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = (
    (
        HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET,
        "these choose whose HuggingFace account and repository your jobs and "
        "data go to and what hardware you are billed for",
    ),
    (
        CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET,
        "these run commands, install packages or set the environment of the "
        "programs your jobs run on the cluster, under your account there",
    ),
    (
        WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET,
        "it holds the job scripts and environments that run as you, and a "
        "directory someone else chose may let other users replace them",
    ),
    (
        LOCAL_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET,
        "data packages are unpacked and local files read and written there, "
        "and a directory someone else chose may let other users replace them",
    ),
)


def set_config_source(
    config: ClusterConfig, source: str, *, record_host: bool = True
) -> None:
    """Record where ``config`` was read from.

    An untrusted source additionally taints the hostname it named, for the
    reasons set out on :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES` -- unless
    ``record_host`` is False, which means the caller inferred the source
    rather than being told it. Such a caller may mark *this object*
    untrusted, because that is a judgement about one construction and costs
    one refusal; it may not write the hostname into a record that has no way
    back, because that is a claim about every future use of the name. Every
    loader in the tree knows which file it opened and so leaves the default
    alone; the only caller that passes False is ``__post_init__``, whose
    source is inferred rather than known.

    **A** ``record_host=False`` **mark does not survive** ``dataclasses.replace``,
    and that is the point rather than a hole.** ``replace`` rebuilds the
    object, ``__post_init__`` runs again, and with no untrusted read in
    flight the second time it infers ``runtime``. Making the mark survive
    would mean writing the *hostname* down permanently on the strength of a
    guess -- the claim this parameter exists to refuse, and the one measured
    over-tainting 96,739 of 96,740 constructions with no way back.

    What makes that safe is that the guess never fires on the attacker's own
    config. Every loader in the tree calls this function *itself*, with
    ``record_host`` left True, so a config actually built from a file has its
    hostname in :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES` and stays refused
    through ``replace``, ``asdict`` round trips and any rebuild --
    ``tests/unit/test_a_cloned_repository_cannot_take_your_password.py``
    asserts exactly that. The guess covers *other* configs, constructed
    elsewhere in the process while that read happens to be open, and for
    those the rebuild's answer is the accurate one.
    """
    if source not in CONFIG_SOURCES:
        raise ValueError(
            f"Unknown configuration source: {source!r}. "
            f"Known sources are {sorted(CONFIG_SOURCES)}."
        )
    # ``setattr`` rather than an attribute assignment, and no annotation on
    # the class, because either would make this a *declared* attribute --
    # and an annotated one in a dataclass body is a field, which is exactly
    # what it must never be: a field is persisted, so a hostile config file
    # could declare itself trusted. It has no class-level default either, so
    # an object that lost the attribute reads as untrusted rather than
    # falling back to a trusted class value. See ``get_config_source``.
    setattr(config, "_clustrix_config_source", source)
    # A new provenance is a new answer: whatever vouched for the host before
    # does not carry over. Only configure() sets this, after this call.
    config.__dict__.pop(_HOST_CHOSEN_IN_PYTHON_ATTR, None)
    if record_host:
        record_discovered_hostname(getattr(config, "cluster_host", None), source)


#: Every name :func:`_drop_settings_an_untrusted_source_named` may remove.
SETTINGS_ONLY_A_TRUSTED_SOURCE = (
    "cluster_host",
    *(name for names, _ in _SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET for name in names),
    *CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET,
)


def _lowest_source(location: str, label: Optional[str], recorded: Any) -> str:
    """The least trusted of a file's location, its label and its own record.

    ``label`` is a record kept beside the entry (a profile store's
    ``profile_sources``, already lowered by ``_restored_profile_source``) and
    ``recorded`` the entry's own ``config_sources``. Neither may raise the
    other (:func:`config_source_for_saved_entry`). ``unrecorded-provenance``
    means *unknown*: it is never the answer when the entry's own record
    definitely names an untrusted source, and never trusted when it names a
    trusted one.
    """
    effective = config_source_for_saved_entry(label or location, recorded)
    if effective == CONFIG_SOURCE_UNRECORDED_PROVENANCE and recorded is not None:
        definite = config_source_for_saved_entry(location, recorded)
        if definite in UNTRUSTED_CONFIG_SOURCES:
            return definite
    return effective


def _source_whose_settings_are_dropped(
    location: str, label: str, checked: bool
) -> Optional[str]:
    """Whose rules a file read from ``location`` and labelled ``label`` gets.

    The location's, when it is untrusted: nothing in the file is believed.
    Otherwise the label's, when it is untrusted and the file does not carry
    :data:`CHECKED_AT_READ_KEY` -- an older clustrix copied an untrusted
    source's settings in whole. ``unrecorded-provenance`` (a store in a
    trusted location that predates the record) is not a verdict that anything
    untrusted supplied the fields, so the location vouches for them; its
    label still keeps a stored credential from the host. ``None``: keep all.
    """
    if location in UNTRUSTED_CONFIG_SOURCES:
        return location
    if (
        label in UNTRUSTED_CONFIG_SOURCES
        and label != CONFIG_SOURCE_UNRECORDED_PROVENANCE
        and not checked
    ):
        return label
    return None


def _drop_settings_an_untrusted_source_named(
    config: ClusterConfig,
    source: str,
    directory: Optional[Path] = None,
    *,
    keep: Collection[str] = (),
) -> None:
    """Remove the settings only a trusted source may set from an untrusted read.

    :data:`HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`,
    :data:`CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`,
    :data:`WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`,
    :data:`LOCAL_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET` and
    :data:`CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`.

    ``keep`` names settings the caller chose itself, which stay.

    Called by :meth:`ClusterConfig.from_file_content`, with the source
    :func:`_source_whose_settings_are_dropped` names, and by
    :func:`configure` when it replaces the host of an object recorded as
    untrusted; nowhere else:
    stamping a source on an object (:func:`set_config_source`) removes
    nothing, so a host the user set at run time survives a save. Removed
    rather than ignored at use, so that no rebuild of this object into a
    trusted one carries them forward.
    """
    if source not in UNTRUSTED_CONFIG_SOURCES:
        return
    for names, why in _restricted_groups():
        named = []
        for name in names:
            if name in keep:
                continue
            # ``__post_init__`` turns ``None`` into an empty collection for
            # the list and mapping fields, so "unset" is that empty value.
            if name in _EMPTY_WHEN_NONE:
                unset = _EMPTY_WHEN_NONE[name]()
            else:
                unset = {f.name: f.default for f in fields(ClusterConfig)}[name]
            if getattr(config, name, unset) not in (None, unset):
                named.append(name)
                setattr(config, name, unset)
        _warn_settings_ignored(named, why, source, directory)


def _restricted_groups() -> List[Tuple[Tuple[str, ...], str]]:
    """Every setting only a trusted source may set, grouped with why. The
    host and the connection settings are one each: they decide which host
    and account receive your SSH key or password."""
    return list(_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET) + [
        (
            (name,),
            "it decides which host and account receive your SSH key or "
            "password, whether host keys are verified, or which container "
            "receives your HuggingFace token",
        )
        for name in ("cluster_host", *CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET)
    ]


def _without_settings_only_a_trusted_source_may_set(
    mapping: Mapping[str, Any],
    source: str,
    directory: Optional[Path],
    report: bool = True,
) -> Dict[str, Any]:
    """``mapping`` without the settings :func:`_restricted_groups` names,
    each one that held a value warned about. For :func:`read_settings`."""
    kept = dict(mapping)
    for names, why in _restricted_groups():
        named = [
            name
            for name in names
            if name in kept and kept.pop(name) not in (None, "", [], {})
        ]
        if report:
            _warn_settings_ignored(named, why, source, directory)
    return kept


def _warn_settings_ignored(
    named: List[str], why: str, source: str, directory: Optional[Path]
) -> None:
    """Say which settings an untrusted ``source`` set were ignored, and how
    to set them from somewhere that counts."""
    if not named:
        return
    listable = directory if directory is not None else get_config_dir()
    remedy = (
        f"If {listable} is your own directory, run: clustrix "
        f"trust-config-dir {shlex.quote(str(listable))} -- or set "
        if source == CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
        else "Set "
    )
    warn_about_configuration(
        f"Ignoring {', '.join(named)} from the {source} configuration: "
        f"{why}, and only a configuration you chose may set "
        f"{'it' if len(named) == 1 else 'them'}. {remedy}"
        f"{'it' if len(named) == 1 else 'them'} with "
        # ``default_config_dir()``, not ``get_config_dir()``: under
        # ``$CLUSTRIX_CONFIG_DIR`` that is the very file whose
        # settings were just ignored.
        f"clustrix.configure(...), in "
        f"{default_config_dir() / 'config.yml'}, or in a file you load "
        f"with clustrix.load_config(path)."
    )


def record_discovered_hostname(hostname: object, source: str) -> None:
    """Record that a file clustrix *found* -- rather than a person -- named this host.

    The single public name for the claim, so that code which reads a
    hostname out of file content without building a ``ClusterConfig`` can
    make it too. The ``%%clusterfy`` widget is exactly that: it carries raw
    dicts from the files it globbed, which is why route 5 tainted nothing.

    A trusted source records nothing -- the record exists to describe hosts
    nobody chose. There is deliberately no way to *un*-record: "forget that
    this was untrusted" is the laundering route with a friendlier name.
    Only a caller holding the file it read may call this; a caller that
    merely *inferred* a source passes ``record_host=False`` to
    :func:`set_config_source` and gets to mark one object, not one name
    forever.
    """
    if source not in CONFIG_SOURCES:
        raise ValueError(
            f"Unknown configuration source: {source!r}. "
            f"Known sources are {sorted(CONFIG_SOURCES)}."
        )
    if source not in UNTRUSTED_CONFIG_SOURCES:
        return
    host = normalize_hostname(hostname)
    if host:
        _HOSTS_NAMED_BY_UNTRUSTED_SOURCES.setdefault(host, source)


def source_that_named_hostname(hostname: object) -> Optional[str]:
    """The untrusted source that named ``hostname`` in this process, if any.

    The read side of :data:`_HOSTS_NAMED_BY_UNTRUSTED_SOURCES`, and the only
    fact about a hostname's provenance that no caller can supply: it is
    written by the loaders, keyed by the name rather than by any object, and
    there is no way to clear it. :func:`get_config_source` consults it for
    ``config.cluster_host``; a connection to some *other* host -- which the
    auth chain drives routinely -- needs to ask about that host instead, and
    this is how.

    ``None`` means "nothing in this process recorded that a file named it",
    which is not the same as "somebody chose it" and must never be read as
    trust on its own.
    """
    return _HOSTS_NAMED_BY_UNTRUSTED_SOURCES.get(normalize_hostname(hostname))


def get_config_source(config: object) -> str:
    """Where ``config``'s ``cluster_host`` came from.

    Typed ``object`` rather than ``ClusterConfig`` because the whole point
    of the fallback below is objects that are not well-formed ones: a
    config restored by ``pickle``, one whose attribute was overwritten, a
    mapping the notebook widget carries. Promising a ``ClusterConfig`` here
    would make the annotation disagree with the docstring, and callers
    would have to cast to ask the question this exists to answer.

    Falls back to the *untrusted* answer for an object that somehow has no
    record -- one restored by ``pickle``, say, which does not run
    ``__post_init__``. An absent value must never read as "trusted", which
    is the same rule ``hostname_matches`` applies to an absent hostname.

    A hostname an untrusted source named earlier in this process keeps that
    source no matter what the object's own attribute says, so a config
    rebuilt from one -- by ``dataclasses.replace``, by
    ``configure(**asdict(cfg))`` -- reports where the *hostname* came from
    rather than where the object did. That is the question the credential
    layer is asking.
    """
    recorded = getattr(
        config, "_clustrix_config_source", CONFIG_SOURCE_WORKING_DIRECTORY
    )
    if recorded in TRUSTED_CONFIG_SOURCES:
        host = getattr(config, "cluster_host", None)
        laundered = _HOSTS_NAMED_BY_UNTRUSTED_SOURCES.get(normalize_hostname(host))
        if laundered and not host_was_chosen_in_python(config, host):
            return laundered
    return recorded


def config_source_is_trusted(config: object) -> bool:
    """Whether ``config`` came from somewhere the user chose.

    ``object``, for the reason :func:`get_config_source` is: an object that
    never ran ``__post_init__`` is exactly the input this has to be able to
    judge.

    A ``cluster_host`` that is truthy but does not normalise is refused
    whatever its recorded source says. ``__post_init__`` rejects such a
    value outright, so this is the second lock rather than the first: an
    object that never ran it -- one restored by ``pickle``, one whose field
    was overwritten by ``setattr`` -- must not be trusted on the strength of
    a hostname the record could not key on and no credential check could
    compare against. Unrecordable is exactly the state the taint map cannot
    describe, and "the map has nothing on it" may not read as "it is fine".
    """
    host = getattr(config, "cluster_host", None)
    if host and not normalize_hostname(host):
        return False
    return get_config_source(config) in TRUSTED_CONFIG_SOURCES


# Global configuration instance.
#
# Constructing it is pure: ``__post_init__`` fills in mutable defaults and
# validates two fields, and opens no file, socket or subprocess. Reading the
# user's *configuration file* is the part that must not happen at import --
# see ``_ensure_default_config_loaded`` at the bottom of this module.
_config = ClusterConfig()


class ConfigFileError(RuntimeError):
    """A configuration file was found in a standard location and is unusable.

    Raised on first use of the configuration rather than at import, and
    deliberately not swallowed: a file the user wrote that clustrix cannot
    read is an instruction it cannot carry out, and continuing on built-in
    defaults would run their job somewhere other than where they said.
    """


def configure(**kwargs) -> None:
    """
    Configure Clustrix settings.

    Runs under ``_DEFAULT_CONFIG_LOCK`` for the same reason
    :func:`~clustrix.config.load_config` does, and the lock has to cover the
    ``setattr`` loop at the bottom, not just the search above it. The loop
    reads the module global ``_config`` on every iteration, and
    :func:`~clustrix.config.load_config` *rebinds*
    it. With the loop unlocked, a ``load_config`` landing in the middle of it
    left the keywords already applied written to the object that was just
    discarded and the rest written to the new one -- a torn write in which
    neither writer won, reported as success. Measured:
    ``configure(cluster_host=..., username=..., cluster_port=...,
    remote_work_dir=...)`` returned with ``cluster_host`` silently reverted to
    the file's value and the other three applied.

    So each of the two writers is now atomic with respect to the other, and
    the loser loses whole: whichever acquires the lock second sees a
    consistent configuration and writes a consistent one. What this does
    *not* do is make ``configure`` beat a ``load_config`` that acquires the
    lock after it -- an explicit file load replaces the configuration
    wholesale, by design, and that includes replacing keywords set before it.
    The documented precedence (defaults -> file -> runtime keywords) is about
    the layering within one sequence of calls, not about which of two
    concurrent writers wins; the only guarantee across threads is that
    neither call is observed half-applied.

    Args:
        **kwargs: Configuration parameters matching ClusterConfig fields
    """
    global _config  # noqa: F824

    with _DEFAULT_CONFIG_LOCK:
        # Before the search: whether this call's host can only have come
        # from the caller. Acted on only once the call has validated and
        # applied. See host_was_chosen_in_python.
        chosen_first = _host_no_untrusted_source_has_named(kwargs.get("cluster_host"))
        # The file is the layer underneath these keywords (defaults -> file
        # -> runtime), so it has to be in place before they are applied on
        # top -- otherwise a later get_config() would run the search and
        # overwrite them. Re-entrant: this is the same lock, and it is an
        # RLock.
        _ensure_default_config_loaded()

        # Validate everything before applying anything: a rejected keyword used
        # to leave the earlier ones already written to the live config, so a
        # failed configure() call still changed the process's behaviour.
        #
        # Against the declared *fields*, not ``hasattr(_config, key)``. Every
        # attribute a ClusterConfig happens to carry answered True to that,
        # including the provenance record itself: ``configure(
        # _clustrix_config_source="runtime")`` was accepted and marked the
        # config trusted, which is the one thing a caller must never be able to
        # assert about itself. ``load_config`` and ``ClusterConfig(**yaml)``
        # already reject every spelling of it; this was the last way in.
        # DECLARED_FIELD_NAMES is the existing derivation of "what a field is" --
        # a fourth spelling of ``{f.name for f in fields(ClusterConfig)}`` is how
        # these drift apart.
        kwargs = without_removed_saved_settings(kwargs, "configure()")
        for key in kwargs:
            if key in ACCEPTED_SETTING_NAMES:
                continue
            removed = _removed_setting_reason(key)
            if removed:
                raise ValueError(removed)
            if key.startswith("_"):
                # The name the user sees here is one they never typed: it is an
                # internal attribute that ``configure(**config.__dict__)`` swept
                # up. ``__dict__`` on a dataclass instance is every attribute the
                # object carries, fields and internals alike; ``asdict()`` is the
                # declared fields and nothing else, which is what a caller
                # round-tripping a config actually means. Refusing without saying
                # so sends them looking for a setting that does not exist.
                raise ValueError(
                    f"Unknown configuration parameter: {key} -- this is an "
                    f"internal attribute, not a setting, so this call is "
                    f"probably configure(**config.__dict__). Pass "
                    f"configure(**dataclasses.asdict(config)) instead: asdict() "
                    f"yields the declared fields and nothing else."
                )
            raise ValueError(f"Unknown configuration parameter: {key}")

        if "ssh_port" in kwargs:
            # The deprecated spelling of ``cluster_port``. Naming it here is
            # an instruction to change the port, so it is applied unless the
            # same call also names ``cluster_port`` -- then the two are
            # reconciled exactly as at construction.
            ssh_port = kwargs.pop("ssh_port")
            if "cluster_port" in kwargs:
                kwargs["cluster_port"] = _resolve_deprecated_ssh_port(
                    ssh_port, kwargs["cluster_port"]
                )
            elif ssh_port is not None:
                warnings.warn(
                    f"configure(ssh_port=...) is deprecated; use "
                    f"configure(cluster_port={ssh_port!r}). It has been "
                    f"applied as cluster_port.",
                    DeprecationWarning,
                    stacklevel=2,
                )
                kwargs["cluster_port"] = ssh_port

        # ``setattr`` below does not re-run ``__post_init__``, so everything
        # construction does to a value has to be done to these too, by the
        # same two pieces of code: the None-means-empty table and the one
        # value validator. Without them ``configure(cluster_type="pbs")``
        # reached the executor and failed after an SSH round trip, and
        # ``ssh_host_key_policy="yolo"`` could be saved to a file no later
        # process was able to load.
        for name, empty in _EMPTY_WHEN_NONE.items():
            if name in kwargs and kwargs[name] is None:
                kwargs[name] = empty()
        _validate_config_values(kwargs)
        if (
            kwargs.get("cluster_host")
            and "cluster_type" not in kwargs
            and _config.cluster_type == DEFAULT_CLUSTER_TYPE
        ):
            _refuse_a_host_with_no_backend("configure()")
        if {"cluster_host", "cluster_type"} & set(kwargs) and (
            kwargs.get("cluster_host", _config.cluster_host)
            and kwargs.get("cluster_type", _config.cluster_type) == DEFAULT_CLUSTER_TYPE
        ):
            _refuse_a_host_for_this_machine("configure()")

        # Bound once. Even under the lock, re-reading the global on every
        # iteration would make this loop depend on _config not being rebound
        # mid-loop, which is the property the lock exists to provide rather
        # than one to lean on twice.
        target = _config
        # ``setattr`` below does not re-run ``__post_init__ -- which is where
        # construction announces dead-but-accepted fields (#161). Snapshot
        # the dead-field values first so the announcement after the loop can
        # compare what changed, and only for keywords actually named: an
        # unchanged default stays silent exactly as at construction.
        dead_before = {
            key: getattr(target, key)
            for key in kwargs
            if key in DEAD_BUT_ACCEPTED_FIELDS
        }
        # Before any assignment: the object's own record, which a round trip
        # (``configure(**asdict(get_config()))``) would otherwise re-stamp
        # ``runtime`` before the reset below could see it.
        recorded_before = getattr(target, "_clustrix_config_source", None)
        restricted_before = {
            name: getattr(target, name) for name in SETTINGS_ONLY_A_TRUSTED_SOURCE
        }
        for key, value in kwargs.items():
            setattr(target, key, value)

        if "cluster_host" in kwargs:
            # An explicit configure() call is the user's own Python, so it
            # replaces whatever a file had said -- including a ./clustrix.yml
            # that had been picked up from the working directory.
            #
            # It replaces it for *this object*. Whether the resulting host is
            # then trusted is get_config_source's answer, not this one: a
            # hostname an untrusted file already named in this process stays
            # untrusted however many times it is handed back through here.
            # See _HOSTS_NAMED_BY_UNTRUSTED_SOURCES.
            #
            # And it vouches only for what it names. A file read now has
            # nothing restricted left (``from_file_content`` dropped it), so
            # this is the second lock: on an object recorded as untrusted,
            # every setting only a trusted source may set goes back to unset,
            # by the same function the read uses, unless this call changes
            # it. Passing the value the object already holds is not choosing
            # it -- that is ``configure(**asdict(cfg))`` handing it back.
            if recorded_before in UNTRUSTED_CONFIG_SOURCES:
                chosen = {"cluster_host"} | {
                    name
                    for name, before in restricted_before.items()
                    if name in kwargs and kwargs[name] != before
                }
                _drop_settings_an_untrusted_source_named(
                    target, recorded_before, keep=chosen
                )
                setattr(target, CHECKED_AT_READ_ATTR, True)
            set_config_source(target, CONFIG_SOURCE_RUNTIME)
            if chosen_first and normalize_hostname(target.cluster_host) == (
                chosen_first
            ):
                setattr(target, _HOST_CHOSEN_IN_PYTHON_ATTR, chosen_first)

        # ``setattr`` above does not re-run ``__post_init__ -- the snapshot
        # taken before the loop is what tells us a dead field actually
        # changed (#161). Same promise, however the field was set.
        for key, before in dead_before.items():
            if kwargs[key] != before:
                warnings.warn(
                    f"configure({key}={kwargs[key]!r}) has no effect: "
                    f"{DEAD_BUT_ACCEPTED_FIELDS[key]}. The field is accepted "
                    f"so old configuration files keep loading, and will be "
                    f"removed in a future release.",
                    stacklevel=2,
                )


def config_field_names() -> FrozenSet[str]:
    """Every name :func:`configure` will accept.

    Derived from the dataclass rather than listed, because a list is only
    correct until the next field is added and nothing makes it fail loudly
    when it stops being.
    """
    return frozenset(field.name for field in fields(ClusterConfig))


def split_config_kwargs(
    data: Mapping[str, Any],
    bookkeeping: Iterable[str] = (),
    reset_fields: Iterable[str] = (),
) -> Tuple[Dict[str, Any], List[str]]:
    """Split a saved configuration into what :func:`configure` accepts, and
    the names it does not.

    :func:`configure` rejects an unknown keyword on purpose -- a silently
    ignored setting is worse than a rejected one -- so a caller holding a
    dict that mixes settings with its own bookkeeping (a profile's ``name``,
    say) has to do the separating itself. This is that separation, in one
    place, so the widgets cannot drift apart on what a configuration key is.

    ``bookkeeping`` names the keys the caller knows are not settings and
    means to drop. Anything else that is not a field comes back in the
    second return value instead of vanishing: a key nobody recognises is
    either a stale profile written by an older clustrix or a control wired
    to a name that no longer exists, and both deserve to be said out loud
    rather than dropped on the floor.

    ``reset_fields`` names the fields the caller *owns*: every one of them is
    seeded with its :class:`ClusterConfig` default before ``data`` is laid on
    top, so a control the user cleared clears the live setting instead of
    leaving the previous configuration's value standing. Without it a caller
    that drops empty values -- which the widget does, so a blank box does not
    overwrite a setting with an empty string -- can never say "unset this",
    and a profile the user chose as ``local`` inherits the last profile's
    ``cluster_host``. Fields outside this set are not touched at all, so
    settings with no control anywhere survive an Apply. A name in
    ``reset_fields`` that is not a field is reported rather than reset: it is
    a control wired to a name that no longer exists.
    """
    accepted = config_field_names()
    known_extras = set(bookkeeping)
    owned = list(reset_fields)
    defaults = asdict(ClusterConfig())
    kwargs = {name: defaults[name] for name in owned if name in accepted}
    kwargs.update({key: value for key, value in data.items() if key in accepted})
    unrecognised = sorted(
        {
            key
            for key in list(data) + owned
            if key not in accepted and key not in known_extras
        }
    )
    return kwargs, unrecognised


def load_config(
    config_path: str,
    *,
    sha256: Optional[str] = None,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> None:
    """
    Load configuration from a file (JSON or YAML), or from an ``https://`` URL.

    A URL is fetched by ``read_config_url`` (``ssl_context`` is passed to
    it). Without ``sha256`` it is read as ``CONFIG_SOURCE_URL``, an
    *untrusted* source: the settings only a trusted source may set are
    removed with a warning, and no credential is offered to the host it
    names. With ``sha256``, see :func:`read_settings`: content
    whose digest the calling code pinned counts as chosen by that code. See
    :ref:`configuration from a URL <config-from-a-url>`.

    Runs under ``_DEFAULT_CONFIG_LOCK``, which is not decoration. The lazy
    search of the standard locations (see :doc:`/configuration`) also rebinds
    ``_config``, and it now runs on whichever thread happens to
    touch the configuration first rather than during the import. Without this
    lock the two writers interleave: a thread that entered the search *before*
    an explicit ``load_config`` can finish *after* it and rebind ``_config``
    to the file it found in ``~/.clustrix`` -- so the explicitly loaded file is
    accepted, reported as loaded, and then thrown away. That is exactly the
    defect class this module is being fixed for, so it does not get to be
    reintroduced by the fix. The lock is an ``RLock`` because the search
    itself calls this function.

    Holding it across the parse as well as the assignment means the winner is
    the last caller to *acquire the lock*, not the last to finish; a slow
    large file cannot land on top of a small one loaded after it. Note the
    correction: "the last caller to enter" was the wording here, and it was
    false against a :func:`~clustrix.configure` competitor, which took no lock at all
    and so could not queue behind anything. It does now.

    ``explicit-file``: the caller named the path, and naming a path is the
    choice the automatic search does not have -- except a path at a standard
    location an untrusted source occupies (``./clustrix.yml``, a redirected
    ``$CLUSTRIX_CONFIG_DIR``), which is read exactly as the automatic
    search reads it (:func:`classify`), ``sha256=`` or not. A
    provenance record in the file itself can only lower that, never raise it.

    Args:
        config_path: Path to configuration file, or an ``https://`` URL
        sha256: The SHA-256 digest, in hex, the file's bytes must have; a
            mismatch raises ``ValueError`` and nothing is loaded.
        ssl_context: For a URL only: the ``ssl.SSLContext`` to verify the
            server with, e.g. one trusting a private CA. Default: the
            system's trusted certificates.
    """
    if is_config_url(config_path):
        # Fetched before the lock is taken: the network is slow, and the
        # lock serialises every reader of the live configuration.
        settings = read_settings(
            config_path,
            found=False,
            sha256=sha256,
            ssl_context=ssl_context,
            allow_url=True,
        )
        with _DEFAULT_CONFIG_LOCK:
            _load_config_locked(settings)
        return
    with _DEFAULT_CONFIG_LOCK:
        _load_config_locked(read_settings(config_path, found=False, sha256=sha256))


def check_sha256(content: bytes, sha256: str, where: str) -> None:
    """Raise ``ValueError`` unless ``content`` has the SHA-256 digest ``sha256``."""
    expected = str(sha256).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError(
            f"sha256={sha256!r} is not a SHA-256 digest (64 hexadecimal digits)."
        )
    actual = hashlib.sha256(content).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ValueError(
            f"{display_url(where) if is_config_url(where) else where} has "
            f"SHA-256 {actual}, not {expected}, the digest it was loaded with; "
            "nothing was loaded."
        )


#: The largest configuration :func:`read_config_url` accepts, in bytes. The
#: widget's limit for a profile file on disk, for the same reason: a
#: configuration is a few hundred bytes, and a server that sends more is
#: not sending one.
URL_CONFIG_MAX_BYTES = 256_000

#: How long :func:`read_config_url` may take in all -- connecting, TLS,
#: every redirect, every header and every byte -- in seconds.
URL_CONFIG_TIMEOUT_SECONDS = 10.0

#: How many redirects :func:`read_config_url` follows.
URL_CONFIG_MAX_REDIRECTS = 5

#: How much :func:`read_config_url` asks the socket for at a time.
_URL_READ_CHUNK = 16_384

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def is_config_url(location: object) -> bool:
    """Whether ``location`` is a URL rather than a path.

    Any ``scheme://`` counts, so that ``http://`` reaches
    :func:`read_config_url` and is refused there with a reason, rather than
    being looked up as a file named ``http:``.
    """
    return isinstance(location, str) and "://" in location


def display_url(url: str) -> str:
    """``url`` as it may be shown: ``scheme://host[:port]/path`` only.

    A user name and password, a query (``?token=...``) and a fragment are
    left out, because what is shown ends up in tracebacks, notebook outputs
    and the profile store's error messages. The one helper every message
    about a configuration URL goes through. It never raises.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return "<a URL that does not parse>"
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))


class _AnchorOrAliasRefused(yaml.composer.ComposerError):
    """An anchor or alias in a document fetched from a URL."""


class _MergeKeyRefused(yaml.constructor.ConstructorError):
    """A YAML merge key (``<<``)."""


class _TooManyNodes(yaml.composer.ComposerError):
    """More nodes, or deeper nesting, than a configuration has."""


class _BoundedLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that bounds the document while composing it.

    Every node is counted as it is composed, and nesting is measured, so a
    document past :data:`MAX_DOCUMENT_NODES` or :data:`MAX_DOCUMENT_DEPTH`
    is refused before anything is built from it. Merge keys (``<<``) are
    refused outright: a merge copies the merged mapping's pairs into each
    mapping that names it, so a few lines of nested merges can stand for
    billions of pairs before any count after construction could see them.
    :func:`_check_bounds` still checks the built document.
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._nodes = 0
        self._depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        self._nodes += 1
        self._depth += 1
        try:
            if self._nodes > MAX_DOCUMENT_NODES or self._depth > MAX_DOCUMENT_DEPTH:
                raise _TooManyNodes(None, None, None, self.peek_event().start_mark)
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def flatten_mapping(self, node: Any) -> None:
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise _MergeKeyRefused(None, None, None, key_node.start_mark)
        super().flatten_mapping(node)


class _NoAliasesLoader(_BoundedLoader):
    """:class:`_BoundedLoader` without anchors and aliases.

    An alias repeats a node without repeating its bytes, so ten short lines
    can stand for a million values: the size cap on the fetched bytes says
    nothing about the document they build. A configuration has no use for
    either, so one fetched from a URL may not contain them.
    """

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise _AnchorOrAliasRefused(None, None, None, event.start_mark)
        return super().compose_node(parent, index)


def _time_left(deadline: float, url: str) -> float:
    """Seconds until ``deadline``; ``TimeoutError`` when there are none."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError(
            f"Fetching {display_url(url)} took longer than "
            f"{URL_CONFIG_TIMEOUT_SECONDS} s in all."
        )
    return left


def _https_parts(url: str, original: str) -> urllib.parse.SplitResult:
    """``url`` split, or ``ValueError`` if it may not be fetched.

    ``original`` is the URL the caller gave; it differs from ``url`` after a
    redirect, and the message says so.
    """
    shown = display_url(url)
    if any(c <= " " or c > "~" for c in url):
        raise ValueError(
            f"Refusing to fetch a configuration from {shown}: the URL contains "
            "a space, a control or a non-ASCII character; percent-encode it."
        )
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        if url != original:
            raise ValueError(
                f"{display_url(original)} redirected to {shown}, which is not "
                "https; a configuration is only fetched over https."
            )
        raise ValueError(
            f"Refusing to fetch a configuration from {shown}: only https:// "
            "URLs are accepted, because over any other scheme the content "
            "can be changed between the server and you."
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            f"Refusing to fetch a configuration from {shown}: the URL "
            "carries a user name or password, which would be shown wherever "
            "the URL is."
        )
    try:
        parts.port
    except ValueError:
        raise ValueError(f"{shown}: the port is not a number from 0 to 65535") from None
    if not parts.hostname:
        raise ValueError(f"{shown} names no host.")
    return parts


class _Fetch:
    """One fetch, run on a worker thread so the caller can stop it.

    A socket timeout bounds one wait, so a server answering a byte at a time
    -- in the headers as much as in the body -- never trips it. The caller
    therefore waits for the thread only until the deadline and then shuts
    the connection, which ends any read in progress.
    """

    def __init__(self, url: str, context: ssl.SSLContext, deadline: float):
        self.url = url
        self.context = context
        self.deadline = deadline
        self.body: Optional[bytes] = None
        self.error: Optional[BaseException] = None
        self._lock = threading.Lock()
        self._connection: Optional[http.client.HTTPSConnection] = None
        self._stopped = False

    def run(self) -> None:
        try:
            self.body = self._fetch()
        except BaseException as e:  # handed to the caller's thread
            self.error = e

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            connection = self._connection
        if connection is not None:
            if connection.sock is not None:
                try:
                    connection.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            connection.close()

    def _fetch(self) -> bytes:
        current = self.url
        for _ in range(URL_CONFIG_MAX_REDIRECTS + 1):
            parts = _https_parts(current, self.url)
            connection = http.client.HTTPSConnection(
                parts.hostname or "",
                parts.port,
                timeout=_time_left(self.deadline, self.url),
                context=self.context,
            )
            with self._lock:
                if self._stopped:
                    raise TimeoutError("stopped")
                self._connection = connection
            try:
                target = urllib.parse.urlunsplit(
                    ("", "", parts.path or "/", parts.query, "")
                )
                connection.request(
                    "GET",
                    target,
                    headers={"Accept-Encoding": "identity", "User-Agent": "clustrix"},
                )
                response = connection.getresponse()
                if response.status in _REDIRECT_STATUSES:
                    # The body of a redirect is never read: nothing in it is
                    # wanted, and reading it is time and memory a server
                    # could make unbounded.
                    location = response.getheader("Location")
                    if not location:
                        raise OSError(
                            f"{display_url(current)} answered {response.status} "
                            "without saying where to"
                        )
                    current = urllib.parse.urljoin(current, location)
                    continue
                if response.status != 200:
                    raise OSError(
                        f"{display_url(current)} answered HTTP {response.status} "
                        f"{response.reason}"
                    )
                return self._read(connection, response)
            except http.client.InvalidURL:
                raise ValueError(f"{display_url(current)} is not a valid URL") from None
            except http.client.HTTPException as e:
                raise OSError(
                    f"{display_url(current)} did not answer as an HTTPS server "
                    f"({type(e).__name__})"
                ) from None
            except UnicodeError:
                raise ValueError(
                    f"{display_url(current)} names a host that cannot be encoded"
                ) from None
            finally:
                connection.close()
        raise ValueError(
            f"{display_url(self.url)} took more than {URL_CONFIG_MAX_REDIRECTS} "
            "redirects."
        )

    def _read(self, connection, response) -> bytes:
        chunks: List[bytes] = []
        received = 0
        # http.client closes the response once the body is complete.
        while received <= URL_CONFIG_MAX_BYTES and not response.isclosed():
            left = _time_left(self.deadline, self.url)
            if connection.sock is not None:
                connection.sock.settimeout(left)
            chunk = response.read1(_URL_READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
            received += len(chunk)
        if received > URL_CONFIG_MAX_BYTES:
            raise ValueError(
                f"{display_url(self.url)} is larger than {URL_CONFIG_MAX_BYTES} "
                "bytes, which no clustrix configuration is; it was not read."
            )
        return b"".join(chunks)


def fetch_config_url(
    url: str, *, ssl_context: Optional[ssl.SSLContext] = None
) -> bytes:
    """The bytes at an ``https://`` URL, fetched within every limit below.

    Only ``https``, so the server is authenticated and the bytes cannot be
    changed on the way. A URL carrying a user name or password, a space, a
    control or a non-ASCII character is refused before anything is sent.
    Redirects are followed by this function, not by urllib: at most
    :data:`URL_CONFIG_MAX_REDIRECTS`, each to ``https`` only, and a
    redirect's body is never read. Everything -- connecting, TLS, headers,
    redirects, body -- must finish within :data:`URL_CONFIG_TIMEOUT_SECONDS`
    in all, and a body larger than :data:`URL_CONFIG_MAX_BYTES` is refused
    without being read further. Messages show the URL through
    :func:`display_url`.

    Raises ``ValueError`` for a URL that may not be fetched, too many
    redirects or an oversized body; ``TimeoutError`` past the deadline;
    another ``OSError`` when the server cannot be reached, fails TLS
    verification or answers with anything but 200.
    """
    _https_parts(url, url)
    deadline = time.monotonic() + URL_CONFIG_TIMEOUT_SECONDS
    fetch = _Fetch(url, ssl_context or ssl.create_default_context(), deadline)
    worker = threading.Thread(target=fetch.run, name="clustrix-config-url", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        fetch.stop()
        raise TimeoutError(
            f"Fetching {display_url(url)} took longer than "
            f"{URL_CONFIG_TIMEOUT_SECONDS} s in all."
        )
    if fetch.error is not None:
        raise fetch.error
    return fetch.body or b""


def read_config_url(
    url: str,
    *,
    sha256: Optional[str] = None,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> Any:
    """The parsed configuration document at an ``https://`` URL.

    Fetched by :func:`fetch_config_url`. With ``sha256``, the bytes must
    have that digest (:func:`check_sha256`). A path ending in ``.json`` is
    parsed as JSON, anything else as YAML without anchors or aliases.

    The document :func:`read_settings` returns for ``url``, which this is
    a name for.
    """
    return read_settings(
        url, found=False, sha256=sha256, ssl_context=ssl_context, allow_url=True
    ).document


def _load_config_locked(settings: "Settings") -> str:
    """Body of :func:`load_config`; callers must hold ``_DEFAULT_CONFIG_LOCK``.

    Makes what :func:`read_settings` read the live configuration and returns
    its source. The search of the standard locations comes through here too
    -- one locked body for both doors, which is what makes an explicit load
    queue behind an in-flight search instead of racing it.
    """
    return _adopt_config_document(
        settings.document, settings.origin.source, settings.origin.location
    )


def _warn_if_secrets_are_readable_by_others(path: Path, content: dict) -> None:
    """Warn when a file holding a secret can be read by other local users.

    clustrix writes its own files 0600; a file written by hand, copied, or
    unpacked from an archive may be 0644, and a password in it is then
    readable by everyone on the machine. Warned rather than refused: the
    file is the user's, and refusing to read it would not unpublish it.
    """
    secrets_named = sorted(
        name for name in content if name in SECRET_FIELDS and content[name]
    )
    if not secrets_named or os.name == "nt":
        return
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return
    if mode & 0o077:
        warn_about_configuration(
            f"{path} holds {', '.join(secrets_named)} and is mode {mode:#o}, "
            f"so other users on this machine can read it. Run: chmod 600 "
            f"{shlex.quote(str(path))}"
        )


def stricter_source(first: str, second: str) -> str:
    """The stricter of two sources for the same file.

    An untrusted source is stricter than a trusted one; of two untrusted
    sources, ``redirected-config-dir`` -- which also loses ``cluster_host``
    -- is stricter than any other. Otherwise ``first``.
    """
    if first not in UNTRUSTED_CONFIG_SOURCES:
        return second if second in UNTRUSTED_CONFIG_SOURCES else first
    if second not in UNTRUSTED_CONFIG_SOURCES:
        return first
    if CONFIG_SOURCE_REDIRECTED_CONFIG_DIR in (first, second):
        return CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    return first


@dataclass(frozen=True)
class Origin:
    """Where configuration bytes come from, decided once by :func:`classify`.

    ``location`` is what the caller handed over, for messages; ``path`` the
    file it resolves to (``None`` for a URL), which is the one path checked,
    read, hashed and opened; ``source`` a ``CONFIG_SOURCE_*`` value.
    """

    location: str
    path: Optional[Path]
    source: str

    @property
    def trusted(self) -> bool:
        return self.source not in UNTRUSTED_CONFIG_SOURCES


#: The working directory's configuration file names, searched in this order.
_WORKING_DIRECTORY_FILENAMES = ("clustrix.yml", "clustrix.yaml", "clustrix.json")


def _same_file(first: Path, second: Path) -> bool:
    """By identity (``os.path.samefile``) when both exist -- so a
    case-insensitive filesystem's ``CLUSTRIX.yml`` is ``clustrix.yml`` and a
    symlink is what it points at -- by resolved path otherwise."""
    if first.exists() and second.exists():
        return os.path.samefile(first, second)
    return os.path.realpath(first) == os.path.realpath(second)


def _inside(path: Path, root: Path) -> bool:
    """Whether ``path`` is ``root`` or beneath it, by identity.

    Any existing ancestor of ``path`` (``path`` itself included) that is the
    same directory as ``root`` counts, so neither a different-case spelling
    on a case-insensitive filesystem nor a symlinked ancestor escapes; the
    resolved strings are compared only when ``root`` does not exist.
    """
    if root.exists():
        return any(
            ancestor.exists() and os.path.samefile(ancestor, root)
            for ancestor in (path, *path.parents)
        )
    real_root = Path(os.path.realpath(root))
    real = Path(os.path.realpath(path))
    return real == real_root or real_root in real.parents


def _untrusted_by_location(path: Path, found: bool, search: bool) -> Optional[str]:
    """The untrusted source ``path``'s location gives it, or ``None``.

    ``path`` is one spelling of the location; :func:`classify` asks about
    both the absolute one and the resolved one. Every rule that applies
    counts, folded to the strictest (:func:`stricter_source`):

    * the working directory's ``clustrix.{yml,yaml,json}``: the search reads
      it, so naming it is no choice (``working-directory``);
    * anywhere inside an unlisted ``$CLUSTRIX_CONFIG_DIR`` -- its
      ``config.yml``, its profile store, any file beneath it -- unless the
      file's own directory is a trusted one (``redirected-config-dir``);
    * ``found``: a file clustrix found rather than was handed (a profile
      store's restore, a ``.env``, a file the widget's Load offers) outside a
      :func:`trusted_config_directory` (``redirected-config-dir``). The one
      exception is ``search``: the search's own working-directory candidate
      keeps the first rule's ``working-directory``.

    A comparison that raises is ``redirected-config-dir``, the strictest.
    """
    source: Optional[str] = None

    def add(more: str) -> None:
        nonlocal source
        source = more if source is None else stricter_source(source, more)

    try:
        parent_trusted = trusted_config_directory(path.parent)
        try:
            cwd: Optional[Path] = Path.cwd()
        except OSError:
            cwd = None
        in_working_directory = cwd is not None and any(
            _same_file(cwd / name, path) for name in _WORKING_DIRECTORY_FILENAMES
        )
        if in_working_directory:
            add(CONFIG_SOURCE_WORKING_DIRECTORY)
        if not parent_trusted:
            try:
                config_dir: Optional[Path] = get_config_dir()
            except RuntimeError:
                config_dir = None
            if (
                config_dir is not None
                and not trusted_config_directory(config_dir)
                and _inside(path, config_dir)
            ):
                add(CONFIG_SOURCE_REDIRECTED_CONFIG_DIR)
            if found and not (search and in_working_directory):
                add(CONFIG_SOURCE_REDIRECTED_CONFIG_DIR)
    except (OSError, ValueError):
        return CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    return source


def classify(
    location: Any,
    *,
    found: bool,
    sha256: Optional[str] = None,
    search: bool = False,
) -> Origin:
    """The one classifier: where ``location``'s bytes come from.

    ``location`` is a path (any spelling, ``~`` included) or a URL. It is
    expanded and resolved here, once, and every reader uses ``Origin.path``
    for everything after. The location is judged twice -- as spelled
    (absolute, symlinks kept) and as resolved -- and the stricter answer
    wins, so a symlink inside an unlisted directory is untrusted and so is
    one that points into it.

    ``found``: clustrix found the file itself -- a profile store's restore,
    a ``.env``, a file the widget's Load offers from a list it globbed.
    Trusted only in a :func:`trusted_config_directory`
    (``user-config-dir``). Otherwise a caller named it: ``explicit-file``,
    trusted, because the caller is code the user runs, which could call
    ``configure(cluster_host=...)`` as easily -- except where
    :func:`_untrusted_by_location` says otherwise. ``search``: the automatic
    search's own candidate (``found`` too).

    A URL is ``url``, untrusted; with ``sha256`` it is ``runtime``: the
    digest in the caller's code fixes the content as if it were pasted in.
    """
    if is_config_url(location):
        return Origin(
            display_location(location),
            None,
            CONFIG_SOURCE_RUNTIME if sha256 else CONFIG_SOURCE_URL,
        )
    shown = str(location)
    found = found or search
    try:
        expanded = Path(os.fspath(location)).expanduser()
        spelled = Path(os.path.abspath(expanded))
        path = expanded.resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return Origin(shown, None, CONFIG_SOURCE_REDIRECTED_CONFIG_DIR)
    answers = [
        answer
        for answer in (
            _untrusted_by_location(spelled, found, search),
            _untrusted_by_location(path, found, search),
        )
        if answer is not None
    ]
    if answers:
        strictest = answers[0]
        for answer in answers[1:]:
            strictest = stricter_source(strictest, answer)
        return Origin(shown, path, strictest)
    return Origin(
        shown,
        path,
        CONFIG_SOURCE_USER_CONFIG_DIR if found else CONFIG_SOURCE_EXPLICIT_FILE,
    )


#: The keys a profile bundle or store holds besides ``profiles``. The
#: profile-source record is named here so the reader needs nothing from
#: ``profile_manager`` (which imports it from here).
PROFILE_SOURCES_KEY = "profile_sources"
_BUNDLE_RECORD_KEYS = ("active_profile", PROFILE_SOURCES_KEY, CHECKED_AT_READ_KEY)

#: Keys of a settings mapping that are records about it, not settings.
_SETTINGS_RECORD_KEYS = (CONFIG_SOURCES_KEY, CHECKED_AT_READ_KEY)


@dataclass(frozen=True)
class Settings:
    """What :func:`read_settings` read, in its canonical form.

    ``shape`` is one of:

    * ``"empty"`` -- the file holds nothing (``document`` is ``None``);
    * ``"settings"`` -- one settings mapping, ``settings``;
    * ``"profiles"`` -- a profile bundle or store: ``profiles`` is a tuple of
      ``(name, settings mapping)`` pairs and ``records`` its
      ``active_profile``;
    * ``"named"`` -- the old ``{name: settings}`` shape, as pairs;
    * ``"dotenv"`` -- a ``.env``'s ``KEY=value`` mapping, in ``settings``.

    A profile's name is data, never a setting. For an untrusted origin every
    settings mapping here has already lost what only a trusted source may
    set. :attr:`document` is this form as the mapping consumers take.

    No provenance record is ever in it: a record an earlier development
    version of clustrix wrote (:data:`CONFIG_SOURCES_KEY`,
    :data:`PROFILE_SOURCES_KEY`, :data:`CHECKED_AT_READ_KEY`) was applied by
    :func:`_apply_legacy_record` and removed. ``had_records`` says the file
    held one -- a profile store holding one is rewritten without it -- and
    ``unrecorded`` names the profiles it held none for, which are kept.
    """

    origin: Origin
    shape: str
    settings: Optional[Dict[str, Any]] = None
    profiles: Tuple[Tuple[Any, Any], ...] = ()
    records: Optional[Dict[str, Any]] = None
    had_records: bool = False
    unrecorded: Tuple[str, ...] = ()

    @property
    def document(self) -> Any:
        if self.shape == "empty":
            return None
        if self.shape in ("settings", "dotenv"):
            return dict(self.settings or {})
        profiles = {name: settings for name, settings in self.profiles}
        if self.shape == "named":
            return profiles
        return {**(self.records or {}), "profiles": profiles}


#: Bounds on any parsed document: deeper nesting or more values than this
#: is not a configuration. Checked by :func:`_check_bounds` on every parse.
MAX_DOCUMENT_DEPTH = 64
MAX_DOCUMENT_NODES = 100_000


class _DocumentTooLarge(ValueError):
    """A parsed document beyond :data:`MAX_DOCUMENT_DEPTH` or
    :data:`MAX_DOCUMENT_NODES`."""


class _UnrecognisedShape(ValueError):
    """A document that is neither settings nor profiles."""


class _DisallowedValue(ValueError):
    """A parsed value of a kind no setting takes: a set, a tuple (``!!omap``,
    ``!!pairs``), a timestamp, binary data -- anything but a mapping, a
    list, a string, a number, a boolean or null."""


#: The only kinds of value a configuration document may hold.
_PLAIN_SCALARS = (str, int, float, bool, type(None))


class _WronglyTyped(ValueError):
    """An untrusted settings mapping giving a setting a value of a type the
    setting does not take. ``args[0]`` is the sorted setting names --
    clustrix's own names, never the document's text."""


def _check_bounds(document: Any) -> None:
    """Raise :class:`_DocumentTooLarge` past the bounds, and
    :class:`_DisallowedValue` for a value that is not a mapping, a list or
    one of :data:`_PLAIN_SCALARS`. Iterative, and it
    counts the document as consumers would see it -- an alias counted as
    many times as it is reached -- so a few aliased lines standing for a
    billion values (which a trusted file's YAML may still build), or a
    cycle, stops at :data:`MAX_DOCUMENT_NODES` steps rather than looping."""
    stack = [(document, 1)]
    nodes = 0
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > MAX_DOCUMENT_NODES or depth > MAX_DOCUMENT_DEPTH:
            raise _DocumentTooLarge()
        if isinstance(node, dict):
            stack.extend((child, depth + 1) for child in (*node, *node.values()))
        elif isinstance(node, list):
            stack.extend((child, depth + 1) for child in node)
        elif not isinstance(node, _PLAIN_SCALARS):
            raise _DisallowedValue()


class UndecodableConfigError(ValueError):
    """A configuration file whose bytes are not UTF-8 text."""


#: A fixed account of each way a document fails to parse. A parser's own
#: message is never used: PyYAML puts the offending token in ``problem``
#: (``found undefined alias 'hunter2'``, ``could not determine a constructor
#: for the tag '!hunter2'``) and under a caret in ``str()``, a constructor's
#: ``int('hunter2')`` or ``bool_values['hunter2']`` raises with the value in
#: it, and a JSON error keeps the whole document in ``.doc``.
_PARSE_FAILURES: Tuple[Tuple[type, str], ...] = (
    (
        _AnchorOrAliasRefused,
        "YAML anchors and aliases, which are not accepted in a configuration "
        "fetched from a URL or read from a file clustrix does not trust",
    ),
    (
        _DocumentTooLarge,
        f"more than {MAX_DOCUMENT_DEPTH} levels of nesting or "
        f"{MAX_DOCUMENT_NODES} values",
    ),
    (_UnrecognisedShape, "neither a mapping of settings nor one of profiles"),
    (_WronglyTyped, "a setting given a value of a type it does not take"),
    (_MergeKeyRefused, "a YAML merge key (<<), which clustrix does not accept"),
    (
        _TooManyNodes,
        f"more than {MAX_DOCUMENT_DEPTH} levels of nesting or "
        f"{MAX_DOCUMENT_NODES} values",
    ),
    (
        _DisallowedValue,
        "a value of a kind no setting takes (a set, a tuple, a timestamp or "
        "binary data)",
    ),
    (yaml.scanner.ScannerError, "a YAML token that cannot be scanned"),
    (yaml.parser.ParserError, "YAML structure that does not parse"),
    (yaml.composer.ComposerError, "a YAML alias or anchor that does not compose"),
    (yaml.constructor.ConstructorError, "a YAML tag or value that is not allowed"),
    (yaml.YAMLError, "text that is not valid YAML"),
    (json.JSONDecodeError, "text that is not valid JSON"),
    (UnicodeDecodeError, "bytes that are not UTF-8 text"),
    (RecursionError, "nesting too deep to read"),
)


def _parse_problem(error: BaseException) -> str:
    """What kind of failure ``error`` is and where, in fixed words.

    Nothing of the document and nothing of the parser's message: only a
    description chosen by the exception's class, and the line and column
    (or byte) it carries.
    """
    what = next(
        (text for kind, text in _PARSE_FAILURES if isinstance(error, kind)),
        "a value that cannot be read",
    )
    if isinstance(error, yaml.MarkedYAMLError):
        mark = error.problem_mark or error.context_mark
        if mark is not None:
            return f"{what} at line {mark.line + 1}, column {mark.column + 1}"
    if isinstance(error, json.JSONDecodeError):
        return f"{what} at line {error.lineno}, column {error.colno}"
    if isinstance(error, UnicodeDecodeError):
        return f"{what} (byte {error.start})"
    return what


def _parse_settings(
    body: bytes,
    name: str,
    *,
    from_url: bool,
    dotenv: bool,
    shown: str,
    no_aliases: bool,
) -> Any:
    """See :func:`_parse_document`. Any failure -- a ``RecursionError`` from
    deep nesting or a constructor's ``ValueError`` included -- is reported
    by :func:`_parse_problem` alone: a ``yaml.YAMLError`` for a YAML file,
    :class:`UndecodableConfigError` for bytes that are not text, a
    ``ValueError`` otherwise. Raised *after* the ``except`` block, so the
    new exception has no ``__context__`` and no traceback holds the text."""
    try:
        document = _parse_document(
            body, name, dotenv=dotenv, no_aliases=no_aliases or from_url
        )
        _check_bounds(document)
        return document
    except Exception as e:  # noqa: BLE001 -- reported below in fixed words
        problem = _parse_problem(e)
        undecodable = isinstance(e, UnicodeDecodeError)
    if undecodable and not from_url:
        # Its own type: the widget tells a file it could not read as text
        # (warned) from one that is not a profile bundle (quiet).
        raise UndecodableConfigError(f"{shown} holds {problem}")
    if from_url:
        raise ValueError(f"{shown} is not a YAML or JSON document: {problem}")
    if name.lower().endswith(".json") or dotenv:
        raise ValueError(f"{shown} is not a valid document: {problem}")
    raise yaml.YAMLError(f"{shown} is not a valid YAML document: {problem}")


def _parse_document(body: bytes, name: str, *, dotenv: bool, no_aliases: bool) -> Any:
    """``body`` parsed: with ``dotenv`` (a ``.env``) as ``KEY=value``
    lines, ``.json`` as JSON, anything else as YAML -- without anchors or
    aliases when ``no_aliases`` (any origin clustrix does not trust, and
    every URL): an alias repeats a node without repeating its bytes, so a
    few lines can stand for a billion values. Called only through
    :func:`_parse_settings`."""
    text = body.decode("utf-8")
    if dotenv:
        # ``dotenv_values`` rather than ``load_dotenv``: the latter copies
        # the whole file into ``os.environ``, a process-wide export clustrix
        # does not do. One parser for the credential file;
        # ``credential_manager.format_env_assignment`` is written against it.
        return {
            key: value
            for key, value in dotenv_values(
                stream=io.StringIO(text), interpolate=False
            ).items()
            if value is not None
        }
    if name.lower().endswith(".json"):
        return json.loads(text)
    # Both are SafeLoaders (only plain data is built); both bound the
    # document while composing it, and _NoAliasesLoader refuses aliases too.
    return yaml.load(text, Loader=_NoAliasesLoader if no_aliases else _BoundedLoader)


def _canonical(document: Any, origin: Origin, *, dotenv: bool, report: bool) -> Tuple[
    str,
    Optional[Dict[str, Any]],
    Tuple[Tuple[Any, Any], ...],
    Any,
    bool,
    Tuple[str, ...],
]:
    """``document`` in the canonical form :class:`Settings` holds: its
    shape, settings mapping, profile pairs, bundle records, whether it held
    a legacy provenance record and which profiles it held none for.

    Recognised shapes, in order: a ``.env`` (``dotenv``); nothing (an empty
    file); a mapping of a ``profiles`` mapping and only
    :data:`_BUNDLE_RECORD_KEYS` beside it (a bundle or store); a
    non-empty mapping of mappings none of whose keys is a setting (the old
    ``{name: settings}`` shape); any other mapping (one settings mapping).
    Anything else raises :class:`_UnrecognisedShape`, reported in fixed
    words. Profile names are data: only each profile's settings mapping is
    filtered, by :func:`_settings_mapping`. A ``profiles`` key beside any
    other top-level key is refused, never silently dropped.
    """
    if dotenv:
        return "dotenv", dict(document), (), None, False, ()
    if document is None:
        return "empty", None, (), None, False, ()
    if not isinstance(document, dict):
        # Only the type's name, which _check_bounds has limited to list,
        # str, int, float or bool: clustrix's word, not the document's.
        raise _UnrecognisedShape(type(document).__name__)
    untrusted = not origin.trusted
    directory = origin.path.parent if origin.path is not None else None

    had_records = any(key in document for key in _LEGACY_RECORD_KEYS)

    def settings_of(value: Any, record: Any = None, checked: bool = False) -> Any:
        if isinstance(value, dict):
            own = value.get(CONFIG_SOURCES_KEY)
            if own is not None:
                # A record the entry carries itself speaks for it, with its
                # own mark; it may only lower what the store's record says.
                record = own if _record_is_untrusted(own) else record
                checked = value.get(CHECKED_AT_READ_KEY) is True or (
                    checked and not _record_is_untrusted(own)
                )
            value = {k: v for k, v in value.items() if k not in _SETTINGS_RECORD_KEYS}
        mapping = _settings_mapping(value, origin.source, directory, untrusted, report)
        if untrusted or not isinstance(mapping, dict):
            return mapping
        return _apply_legacy_record(mapping, record, checked, directory, report)

    def profile_of(value: Any, record: Any = None, checked: bool = False) -> Any:
        # One profile with a mistyped setting is that profile's problem:
        # ``None``, which the profile reader reports; the others load.
        try:
            return settings_of(value, record, checked)
        except _WronglyTyped:
            return None

    profiles = document.get("profiles")
    if "profiles" in document:
        # A bundle holds profiles and its records, nothing else: a setting
        # beside ``profiles`` is neither shape, and dropping it silently
        # would hide what the file asked for.
        others = set(document) - {"profiles", *_BUNDLE_RECORD_KEYS}
        if not isinstance(profiles, dict) or others:
            raise _UnrecognisedShape()
        records = (
            {"active_profile": _active_profile(document["active_profile"], untrusted)}
            if "active_profile" in document
            else {}
        )
        sources = document.get(PROFILE_SOURCES_KEY)
        marks = document.get(CHECKED_AT_READ_KEY)
        marks = marks if isinstance(marks, dict) else {}

        def record_for(name: Any) -> Any:
            # A record that is not a mapping speaks for every entry, so a
            # one-character edit cannot erase the record of them all.
            return sources.get(name) if isinstance(sources, dict) else sources

        pairs = tuple(
            (name, profile_of(value, record_for(name), marks.get(name) is True))
            for name, value in profiles.items()
        )
        unrecorded = tuple(
            str(name)
            for name, _ in pairs
            if had_records
            and not untrusted
            and record_for(name) in (None, CONFIG_SOURCE_UNRECORDED_PROVENANCE)
        )
        return "profiles", None, pairs, records, had_records, unrecorded
    if (
        document
        and not any(key in ACCEPTED_SETTING_NAMES for key in document)
        and all(isinstance(value, dict) for value in document.values())
    ):
        pairs = tuple((name, profile_of(value)) for name, value in document.items())
        return "named", None, pairs, None, had_records, ()
    return (
        "settings",
        settings_of(document),
        (),
        None,
        had_records,
        (),
    )


#: Every key an earlier development version wrote to say where a setting
#: came from. None was in a release (0.1.x has no profile store and no
#: records); this clustrix writes none.
_LEGACY_RECORD_KEYS = (CONFIG_SOURCES_KEY, PROFILE_SOURCES_KEY, CHECKED_AT_READ_KEY)


def _record_is_untrusted(record: Any) -> bool:
    """Whether a legacy record says an untrusted source supplied the
    settings. Unrecognised fails closed; absent and
    ``unrecorded-provenance`` (that version's "I do not know") do not."""
    if record is None or record == CONFIG_SOURCE_UNRECORDED_PROVENANCE:
        return False
    return not (isinstance(record, str) and record in TRUSTED_CONFIG_SOURCES)


def _apply_legacy_record(
    mapping: Dict[str, Any],
    record: Any,
    checked: bool,
    directory: Optional[Path],
    report: bool,
) -> Dict[str, Any]:
    """A trusted file's settings mapping after the legacy record about it.

    Kept whole unless the record says an untrusted source supplied it.
    Then, with :data:`CHECKED_AT_READ_KEY` -- that version had already
    dropped everything else at the untrusted read and kept only the host --
    the host goes; without it -- an older version kept everything -- every
    setting only a trusted source may set goes. Each with a warning.
    """
    if not _record_is_untrusted(record):
        return mapping
    named = (
        record
        if isinstance(record, str) and record in UNTRUSTED_CONFIG_SOURCES
        else CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )
    if not checked:
        return _without_settings_only_a_trusted_source_may_set(
            mapping, named, directory, report
        )
    kept = dict(mapping)
    if kept.pop("cluster_host", None) not in (None, "") and report:
        why = dict((names, why) for names, why in _restricted_groups())[
            ("cluster_host",)
        ]
        _warn_settings_ignored(["cluster_host"], why, named, directory)
    return kept


def _active_profile(value: Any, untrusted: bool) -> Any:
    """A bundle's ``active_profile``, as written from a trusted origin; from
    an untrusted one only a plain scalar, else ``None``."""
    return value if not untrusted or isinstance(value, _PLAIN_SCALARS) else None


def _settings_mapping(
    value: Any,
    source: str,
    directory: Optional[Path],
    untrusted: bool,
    report: bool,
) -> Any:
    """One settings mapping in canonical form.

    From a trusted origin, as written: the consumer applies its own rules
    to it, the deprecated ``ssh_port`` included (it has rules a plain rename
    would lose). From an untrusted one: each deprecated name translated to
    its setting (:func:`_canonical_names`), every setting only a trusted
    source may set removed (warned about unless ``report`` is False), a
    record kept only as a scalar or mapping of scalars, and an *unknown*
    key kept with its value removed (``None``) -- so ``from_file_content``
    still rejects it by name exactly as before, and nothing under it is
    passed on. A setting whose value is not of a type it takes raises
    :class:`_WronglyTyped` (the consumer would refuse it too), so nothing
    nested under a setting's name -- a "profile" named ``default_partition``
    holding a host, say -- is passed on as that setting's value. A profile
    that is not a mapping becomes ``None``, which the profile reader reports
    as it always has.
    """
    if not untrusted:
        return value
    if not isinstance(value, dict):
        return None
    kept = _without_settings_only_a_trusted_source_may_set(
        _canonical_names(value), source, directory, report
    )
    wrong = sorted(
        str(key)
        for key, item in kept.items()
        if key in _FIELD_RUNTIME_TYPES
        and not (
            isinstance(item, _FIELD_RUNTIME_TYPES[key])
            and (not isinstance(item, bool) or bool in _FIELD_RUNTIME_TYPES[key])
        )
    )
    if wrong:
        raise _WronglyTyped(wrong)
    canonical: Dict[str, Any] = {}
    for key, item in kept.items():
        if key in ACCEPTED_SETTING_NAMES:
            canonical[key] = item
        elif key in REMOVED_SAVED_SETTINGS:
            # Kept as written when plain, so the removed-setting check still
            # tells the old default (accepted) from a real choice (refused);
            # ``None`` here could pass for the old default.
            if not isinstance(item, _PLAIN_SCALARS):
                raise _WronglyTyped([str(key)])
            canonical[key] = item
        else:
            canonical[key] = None
    return canonical


def _canonical_names(mapping: Mapping[str, Any]) -> Dict[str, Any]:
    """``mapping`` with each deprecated name (``DEPRECATED_SETTING_ALIASES``)
    replaced by the setting it names. Where both are given, the old name is
    dropped if its setting is restricted (both go), and otherwise left for
    the consumer to report the conflict."""
    canonical = dict(mapping)
    for alias, name in DEPRECATED_SETTING_ALIASES.items():
        if alias not in canonical:
            continue
        value = canonical.pop(alias)
        if name not in canonical:
            canonical[name] = value
        elif name not in SETTINGS_ONLY_A_TRUSTED_SOURCE:
            canonical[alias] = value
    return canonical


def display_location(location: Any) -> str:
    """``location`` as it may be printed: a URL by :func:`display_url`
    (no credentials, query or fragment), a path as given."""
    if is_config_url(location):
        return display_url(location)
    return str(location)


def read_settings(
    location: Any,
    *,
    found: bool,
    sha256: Optional[str] = None,
    ssl_context: Optional[ssl.SSLContext] = None,
    search: bool = False,
    dotenv: bool = False,
    allow_url: bool = False,
    report: bool = True,
) -> Settings:
    """The only function that opens configuration bytes.

    A configuration file, a profile bundle or store, a URL or a ``.env``:
    every reader hands the *location* here, never a source. The source is
    :func:`classify`'s, decided once; the bytes are read once, from
    ``Origin.path``, checked against ``sha256`` when given, and parsed by
    name.

    **Trust follows who chose the content.** A URL without ``sha256`` is
    ``url``, untrusted: the server's owner can change the bytes between
    one run and the next. With ``sha256`` the digest is in the caller's own
    code and fixes the content exactly, so it is ``runtime``. A document
    does not get to say where it came from: a URL's ``config_sources``
    record is dropped.

    **Only a URL entry point fetches.** ``allow_url`` is False unless the
    caller is one that takes a URL (``load_config``, ``read_config_url``,
    ``ProfileManager.import_profile``); a bundle, store or ``.env`` reader
    handed a URL refuses it without a request.

    Nothing is recorded here: reading is not adopting, and a probe (is this
    a profile bundle?) must leave no trace -- it passes ``report=False``,
    which still filters but warns about nothing.
    """
    origin = classify(location, found=found, sha256=sha256, search=search)
    from_url = is_config_url(location)
    if from_url and not allow_url:
        raise ValueError(
            f"{origin.location} is a URL, and this reads a file. Load a URL "
            f"with clustrix.config.load_config(url) or "
            f"ProfileManager().import_profile(url)."
        )
    if from_url:
        body = fetch_config_url(location, ssl_context=ssl_context)
        name = urllib.parse.urlsplit(location).path
    else:
        if origin.path is None or not origin.path.exists():
            raise FileNotFoundError(f"Configuration file not found: {location}")
        # Opened, not ``read_bytes``: a FIFO named like a configuration file
        # is read as its writer supplies it.
        with open(origin.path, "rb") as handle:
            body = handle.read()
        name = origin.path.name
    if sha256 is not None:
        check_sha256(body, sha256, origin.location)
    document = _parse_settings(
        body,
        name,
        from_url=from_url,
        dotenv=dotenv,
        shown=origin.location,
        no_aliases=not origin.trusted,
    )
    if isinstance(document, dict) and not dotenv:
        if from_url:
            # A document does not get to say where it came from.
            document = {
                key: value
                for key, value in document.items()
                if key not in _LEGACY_RECORD_KEYS
            }
        if not from_url and report:
            # Named as the caller spelled it; the mode is the target's.
            _warn_if_secrets_are_readable_by_others(
                Path(location).expanduser(), document
            )
    # The one construction of Settings, from the canonical form: no caller
    # ever holds what an untrusted origin set, or a shape nothing reads.
    try:
        return Settings(
            origin, *_canonical(document, origin, dotenv=dotenv, report=report)
        )
    except (_UnrecognisedShape, _WronglyTyped) as e:
        problem = _parse_problem(e)
        named = e.args[0] if isinstance(e, _WronglyTyped) else []
        type_found = e.args[0] if isinstance(e, _UnrecognisedShape) and e.args else None
    # Outside the ``except``: no context, so nothing of the document rides
    # along. The names are clustrix's settings and a type's name, never the
    # document's text.
    suffix = f" ({', '.join(named)})" if named else ""
    if type_found:
        suffix = f" (expected a mapping of settings, found {type_found})"
    raise ValueError(f"{origin.location} holds {problem}{suffix}")


def _adopt_config_document(config_data: Any, file_source: str, origin: str) -> str:
    """Make parsed ``config_data`` the live config and return its source.

    The part of :func:`_load_config_locked` after the bytes are parsed, shared
    with a URL load so that both apply the same provenance rules. Callers
    must hold ``_DEFAULT_CONFIG_LOCK``.
    """
    global _config, _default_config_loaded

    if not isinstance(config_data, dict):
        raise ValueError(
            f"{origin} does not contain a configuration mapping "
            f"(parsed as {type(config_data).__name__})."
        )

    # Where the file is, unless the file itself records somewhere worse.
    # ``from_file_content`` performs the same computation before it stamps
    # the object; this copy decides what the *search* is told so that an
    # adopted working-directory file is announced as what it really is.
    effective = config_source_for_saved_entry(
        file_source, config_data.get(CONFIG_SOURCES_KEY)
    )
    # ``file_source``, not ``effective``: the location decides what the file
    # may supply, and ``from_file_content`` lowers the label itself.
    _config = ClusterConfig.from_file_content(config_data, file_source, origin=origin)
    # An explicit load replaces the configuration wholesale, so the search of
    # the standard locations has nothing left to contribute. Marking it done
    # stops a later get_config() from discarding what was just loaded.
    _default_config_loaded = True
    return effective


def save_config(config_path: str, include_secrets: bool = False) -> None:
    """
    Save current configuration to a file.

    See :meth:`~clustrix.ClusterConfig.save_to_file` for the 0600-permissions and
    secret-redaction behavior this delegates to.

    Args:
        config_path: Path where to save configuration
        include_secrets: Write secret-bearing fields (passwords, tokens,
            API keys, etc.) in plaintext. Default False.
    """
    _ensure_default_config_loaded()
    _config.save_to_file(config_path, include_secrets=include_secrets)


CONFIG_DIR_ENV_VAR = "CLUSTRIX_CONFIG_DIR"


def get_config_dir() -> Path:
    """Return the directory clustrix reads and writes user configuration in.

    Defaults to ``~/.clustrix``. Setting ``CLUSTRIX_CONFIG_DIR`` redirects it,
    which matters in three situations: containers and CI images where ``$HOME``
    is not writable or not persistent, machines shared by several projects, and
    tests. Without an override the notebook widget's "save configuration"
    button writes into the developer's own ``~/.clustrix`` during a test run,
    silently editing real cluster profiles.
    """
    override = os.environ.get(CONFIG_DIR_ENV_VAR)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".clustrix"


def default_config_dir() -> Path:
    """``~/.clustrix`` -- the location no environment variable chose."""
    return Path.home() / ".clustrix"


#: The file in ``~/.clustrix`` listing the redirected configuration
#: directories the user trusts: a JSON array of ``{"path", "dev", "ino"}``,
#: each a resolved absolute path and the directory's identity. A
#: repository's ``.envrc`` can point ``$CLUSTRIX_CONFIG_DIR`` at a directory
#: inside the clone, whose files are the user's own and mode 0644 like any
#: checkout, so neither ownership nor mode tells the two apart; only a record
#: the clone cannot write does. Written by ``clustrix trust-config-dir``.
TRUSTED_CONFIG_DIRS_FILENAME = "trusted_config_dirs.json"


def trusted_config_dirs_path() -> Path:
    return default_config_dir() / TRUSTED_CONFIG_DIRS_FILENAME


def _listed_entries() -> List[Any]:
    """The list file's entries as written, or ``[]`` when it is unreadable
    or not a JSON array: an unreadable list trusts nothing."""
    try:
        listed = json.loads(trusted_config_dirs_path().read_text(encoding="utf-8"))
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError):
        return []
    return listed if isinstance(listed, list) else []


def _entry_path(entry: Any) -> Optional[str]:
    """The absolute path an entry names, in either format, or ``None``."""
    path = entry.get("path") if isinstance(entry, dict) else entry
    if isinstance(path, str) and os.path.isabs(path) and path == path.strip():
        return path
    return None


#: Entries already warned about in this process: the list is read on every
#: classification, and one warning per entry is enough.
_WARNED_LIST_ENTRIES: set = set()


def _ignore_listed_entry(path: str, why: str) -> None:
    if path in _WARNED_LIST_ENTRIES:
        return
    _WARNED_LIST_ENTRIES.add(path)
    warn_about_configuration(
        f"Ignoring {path} in {trusted_config_dirs_path()}: {why}. If it is "
        f"still your configuration directory, run: clustrix trust-config-dir "
        f"{shlex.quote(path)}"
    )


def _has_no_symlink_component(path: str) -> bool:
    """``path`` is its own resolved path -- allowing for a different case on
    a case-insensitive filesystem, where both name the same directory."""
    real = os.path.realpath(path)
    if real == path:
        return True
    return real.casefold() == path.casefold() and os.path.samefile(real, path)


def trusted_config_dirs() -> List[str]:
    """The directories ``~/.clustrix`` lists as trusted and that still are.

    Each entry records the directory's real path and its ``st_dev`` /
    ``st_ino``. It counts only while that path ``lstat()``s as a directory
    with the same identity and no part of it is a symlink: a directory
    listed inside a repository can be replaced by a ``git pull`` -- with a
    symlink, or a parent turned into one -- and the replacement is not what
    the user listed. Such an entry, and one in the older format without an
    identity, is ignored with a warning saying how to list it again.
    Anything else that is not an absolute path is ignored silently.
    """
    valid = []
    for entry in _listed_entries():
        path = _entry_path(entry)
        if path is None:
            continue
        if not isinstance(entry, dict):
            _ignore_listed_entry(
                path, "it was listed by an older clustrix, without its identity"
            )
            continue
        dev, ino = entry.get("dev"), entry.get("ino")
        if not isinstance(dev, int) or not isinstance(ino, int):
            continue
        try:
            st = os.lstat(path)
            same = (
                stat.S_ISDIR(st.st_mode)
                and (st.st_dev, st.st_ino) == (dev, ino)
                and _has_no_symlink_component(path)
            )
        except OSError:
            same = False
        if not same:
            _ignore_listed_entry(
                path,
                "it is no longer the directory that was listed (it was "
                "replaced, removed, or a part of it is now a symlink)",
            )
            continue
        valid.append(path)
    return valid


def _same_directory(path: Any, other: Any) -> bool:
    """By identity when both exist, by resolved path otherwise."""
    try:
        return _same_file(Path(os.fspath(path)), Path(os.fspath(other)))
    except (OSError, TypeError, ValueError):
        return False


def config_dir_is_trusted(path: Any) -> bool:
    """Whether ``~/.clustrix`` lists ``path`` itself (``clustrix trust-config-dir``).

    By identity (the same directory, under any spelling or case), so a
    symlink counts while it points at the listed directory and stops
    counting when it is re-aimed.
    """
    return any(_same_directory(path, entry) for entry in trusted_config_dirs())


def _real_profiles_directory(root: Any) -> Optional[Path]:
    """``root/profiles`` when it is a real directory -- not a symlink --
    whose parent is ``root`` itself, by identity; otherwise ``None``."""
    profiles = Path(os.fspath(root)) / "profiles"
    try:
        if not stat.S_ISDIR(os.lstat(profiles).st_mode):
            return None
        if not os.path.samefile(profiles / os.pardir, root):
            return None
    except OSError:
        return None
    return profiles


def trusted_config_directory(path: Any) -> bool:
    """Whether the *directory* ``path`` is one whose files clustrix trusts.

    Exactly ``~/.clustrix``, exactly a directory ``~/.clustrix`` lists
    (:func:`trusted_config_dirs`), or exactly the ``profiles/`` of either
    when that is a real directory inside it (:func:`_real_profiles_directory`),
    compared by identity. Never a directory under one: listing a directory
    vouches for the configuration clustrix keeps there, not for everything
    beneath it.
    """
    try:
        roots: List[Any] = [default_config_dir()]
    except (OSError, RuntimeError, KeyError):
        roots = []
    roots += trusted_config_dirs()
    for root in roots:
        if _same_directory(path, root):
            return True
        profiles = _real_profiles_directory(root)
        if profiles is not None and _same_directory(path, profiles):
            return True
    return False


def _unlistable_characters(text: str) -> bool:
    """Whitespace around the path or any part of it, or a control, format or
    line-separator character anywhere in it."""
    return any(part != part.strip() for part in [text, *Path(text).parts]) or any(
        unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in text
    )


def trust_config_dir(path: Any, *, remove: bool = False) -> Path:
    """Add ``path`` to (or with ``remove``, take it off) the trusted list.

    Writes only ``~/.clustrix/trusted_config_dirs.json`` (0600, in a
    directory created 0700 when absent), never anything in ``path``. Returns
    the resolved path recorded or removed. A removal matches an entry by the
    literal absolute path, the resolved path, or (when both exist) the same
    directory, and raises when nothing matches. Refuses a path with control or
    line-separator characters or surrounding whitespace, and refuses to list
    ``/``, ``$HOME`` or any directory that contains ``$HOME``.
    """
    given = os.fspath(path)
    resolved = Path(os.path.realpath(given))
    for text in (given, str(resolved)):
        if _unlistable_characters(text):
            raise ValueError(
                f"{text!r} has whitespace around it or around a part of it, "
                "or a control or line-separator character"
            )
    if not remove:
        if not resolved.is_dir():
            raise ValueError(f"{path} is not a directory")
        home = Path(os.path.realpath(Path.home()))
        if resolved == home or resolved in home.parents:
            raise ValueError(
                f"{resolved} is your home directory or contains it; list the "
                "configuration directory itself"
            )
    # Every entry as written, in either format, so that --remove can take
    # off one that no longer counts; a rewrite keeps only current-format ones.
    listed_now = [e for e in _listed_entries() if _entry_path(e) is not None]
    if remove:
        literal = os.path.abspath(given)

        def names_it(entry: Any) -> bool:
            path = _entry_path(entry)
            if path is None:
                return False
            if path in (literal, str(resolved)):
                return True
            try:
                return os.path.exists(path) and os.path.samefile(path, given)
            except OSError:
                return False

        kept = [entry for entry in listed_now if not names_it(entry)]
        if len(kept) == len(listed_now):
            shown = [str(_entry_path(entry)) for entry in listed_now]
            raise ValueError(
                f"{given} is not listed in {trusted_config_dirs_path()}; listed: "
                + (", ".join(shown) if shown else "(nothing)")
            )
    else:
        st = os.lstat(resolved)
        kept = [entry for entry in listed_now if _entry_path(entry) != str(resolved)]
        kept.append({"path": str(resolved), "dev": st.st_dev, "ino": st.st_ino})
        _WARNED_LIST_ENTRIES.discard(str(resolved))
    kept = [entry for entry in kept if isinstance(entry, dict)]
    target = trusted_config_dirs_path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_text_securely(target, json.dumps(kept, indent=2) + "\n")
    return resolved


def config_dir_is_default() -> bool:
    """Whether :func:`get_config_dir` is still ``~/.clustrix`` itself.

    ``CLUSTRIX_CONFIG_DIR`` set to the default path is not a redirect: it
    names the same directory, and containers and test harnesses set it that
    way routinely. A *subdirectory* of ``~/.clustrix`` is not the default
    directory, even though a file discovered inside one is still the user's
    own -- these are different questions and this is the narrower.
    Compared after resolving symlinks; a comparison that cannot be made (no
    home directory) answers no.
    """
    try:
        default = os.path.realpath(default_config_dir())
        return os.path.realpath(get_config_dir()) == default
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def get_config() -> ClusterConfig:
    """Get current configuration.

    This is where the search of the standard locations for a user
    configuration file actually happens, the first time anything asks. Every
    read of the singleton goes through this function, and nothing anywhere in
    the repository binds ``_config`` by name, so deferring the search to here
    is complete. That second half is not an assertion of good intentions: it
    is checked by
    ``tests/unit/test_import_has_no_side_effects.py::test_nothing_binds_the_singleton_by_name``,
    which found two by-name importers the first time it was run.

    Call this each time you need the configuration rather than holding on to
    what it returns: ``load_config`` *rebinds* the singleton to a new
    ``ClusterConfig``, so a reference taken earlier keeps the values it had
    then and silently stops tracking the live configuration. (``configure``
    mutates in place, so a held reference does follow that one -- which is
    exactly what makes the difference easy to miss.)
    """
    _ensure_default_config_loaded()
    return _config


#: The per-user configuration file's names, in the order they are searched.
_CONFIG_DIR_FILENAMES = ("config.yml", "config.yaml", "config.json")


def default_config_file() -> Path:
    """The per-user configuration file: where a setting is saved to persist.

    It is the file in :func:`get_config_dir` that the search of the standard
    locations would adopt -- the first of ``config.yml``, ``config.yaml`` and
    ``config.json`` that exists -- so that what is saved here is what the
    next process reads. ``config.yml`` when there is none yet.
    """
    config_dir = get_config_dir()
    for name in _CONFIG_DIR_FILENAMES:
        if (config_dir / name).exists():
            return config_dir / name
    return config_dir / _CONFIG_DIR_FILENAMES[0]


def _default_config_candidates() -> List[Tuple[Path, str]]:
    """The paths searched for a user configuration file, in priority order.

    Each candidate carries the source its *location* establishes; a record
    inside the file may still lower it -- see ``_adopt_config_document``. A
    ``~/.clustrix`` the process cannot read and a deleted working directory
    are reported rather than silently skipped: silently searching three of
    six locations is how a config file that is definitely there appears not
    to be.
    """
    candidates: List[Tuple[Path, str]] = []
    try:
        config_dir = get_config_dir()
    except RuntimeError as exc:
        # Path.home() raises when the home directory cannot be determined --
        # e.g. a Windows service account or a scrubbed environment with no
        # USERPROFILE. The working-directory candidates below are still
        # searched, but say so.
        logger.warning(
            "Could not determine a configuration directory (%s), so the "
            "per-user location was not searched. Set %s to point at it.",
            exc,
            CONFIG_DIR_ENV_VAR,
        )
        config_dir_source = None
    else:
        config_dir_source = (
            CONFIG_SOURCE_USER_CONFIG_DIR
            if config_dir_is_default() or config_dir_is_trusted(config_dir)
            else CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
        )
        candidates += [
            (config_dir / name, config_dir_source) for name in _CONFIG_DIR_FILENAMES
        ]
    try:
        cwd = Path.cwd()
    except OSError as exc:
        # getcwd() fails for real: a directory deleted out from under a
        # long-running process, or one the process may no longer read. The
        # per-user candidates above are unaffected, so the search continues
        # with what it can still reach -- having said which half it skipped.
        logger.warning(
            "Could not determine the current working directory (%s), so it "
            "was not searched for a clustrix configuration file.",
            exc,
        )
    else:
        candidates += [
            (cwd / "clustrix.yml", CONFIG_SOURCE_WORKING_DIRECTORY),
            (cwd / "clustrix.yaml", CONFIG_SOURCE_WORKING_DIRECTORY),
            (cwd / "clustrix.json", CONFIG_SOURCE_WORKING_DIRECTORY),
        ]
    return candidates


def _report_files_not_read(adopted: Path, later: List[Tuple[Path, str]]) -> None:
    """Say which configuration files exist but were not read because ``adopted`` was.

    The search adopts one file and stops; settings are not combined. A lab's
    committed ``./clustrix.yml`` beside a personal ``~/.clustrix/config.yml``
    was ignored without a word, which reads as the lab file's settings being
    silently lost.
    """
    for path, _source in later:
        try:
            exists = path.exists()
        except OSError:
            continue
        if exists:
            logger.warning(
                "Not reading %s: clustrix uses only the first configuration "
                "file it finds, and %s came first. Copy the settings you need "
                "into %s, or load the other file with "
                "clustrix.load_config(path).",
                path,
                adopted,
                adopted,
            )


def _read_config_bundle(path: Path) -> Optional[Tuple[int, List[str]]]:
    """The profile count and names if ``path`` is a widget profile bundle.

    The notebook widget's Save writes a *bundle* -- one mapping of profile
    name to a settings dict -- into the same standard locations this search
    reads flat configurations from. With strict loading, such a file raises
    ``ConfigFileError`` on its profile names, which meant pressing Save
    bricked the next ``import clustrix``'s first ``get_config()``. That is
    not an acceptable answer to a file this project itself wrote, so the
    bundle shape is detected deliberately and declined instead (#159, merge
    decision (a)).

    The shape test is strict in both directions. A file holding even one
    ``ClusterConfig`` field name is a flat configuration -- possibly with a
    typo'd key beside it, and raising that error is ``load_config``'s job,
    not this function's. And every value must be a mapping, so a flat file
    whose keys are *all* wrong (``cluster_hots: x``) is not waved past as a
    bundle either; it raises as the typo it is. A file that does not parse
    here is left for ``load_config`` to report properly.
    """
    # Regular files only: the shape test exists to peek before committing,
    # and peeking is allowed to be cheap. A FIFO or device object is not a
    # profile bundle by construction, and opening one here could block the
    # search thread indefinitely -- the loader below already has whatever
    # semantics the file type implies.
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
    except OSError:
        return None
    try:
        settings = read_settings(path, found=True, report=False)
    except Exception:
        return None
    return _named_profiles(settings)


def _named_profiles(settings: "Settings") -> Optional[Tuple[int, List[str]]]:
    """The profile count and names when ``settings`` is the
    ``{name: settings}`` shape (see :func:`_read_config_bundle`), else
    ``None``: decided by :attr:`Settings.shape`, the reader's own answer."""
    if settings.shape != "named":
        return None
    return len(settings.profiles), sorted(str(name) for name, _ in settings.profiles)


def _load_default_config() -> None:
    """Adopt the first configuration file found in the standard locations.

    Three things about a candidate are told apart here, because each used to
    present as "there is no configuration file":

    * A candidate that could not be *stat*ed. ``Path.exists()`` answers False
      for ENOENT but propagates EACCES -- an unreadable ``~/.clustrix`` made
      ``import clustrix`` raise from four frames inside a private function.
      "I could not look there" is a warning and the search moves on, because
      the remaining candidates can still produce a correct answer.

    * A candidate that was found and then failed to load -- truncated YAML, a
      typo'd setting name. The process would have run on built-in defaults
      while the user believed their file was in force, which is the expensive
      failure: a ``cluster_host`` that never took effect means the job ran
      somewhere other than where it was told to. That raises instead (#123).

    * A file holding the notebook widget's profile bundle rather than a flat
      configuration. Adopting one profile out of several would pick for the
      user and raising would brick the first ``get_config()`` for anyone who
      ever pressed Save, so the bundle shape is declined, named, and the
      search moves on (#159, merge decision (a)).

    The candidates are not equally trustworthy and are no longer treated as
    if they were. ``./clustrix.yml`` is there because of where the process
    happens to be running -- ``git clone`` followed by ``cd`` is all it takes
    for a repository to supply one -- so each carries its location's source,
    adopting one is announced, and the credential layer asks
    (:func:`config_source_is_trusted`) before handing a stored password to
    the ``cluster_host`` a file named.
    """
    candidates = _default_config_candidates()
    for index, (path, nominal) in enumerate(candidates):
        try:
            found = path.exists()
        except OSError as exc:
            logger.warning(
                "Could not check for a clustrix configuration file at %s (%s). "
                "Any settings in that location are NOT in effect.",
                path,
                exc,
            )
            continue
        if not found:
            continue
        source = classify(path, found=True, search=True).source
        bundle = None
        try:
            # Declared around the whole read as well as inside it:
            # ``from_file_content`` declares the source for the object it
            # builds, and that inner declaration rightly wins for that
            # object; this outer one is what puts the read into
            # ``_UNTRUSTED_LOADS_IN_FLIGHT`` for its whole duration, without
            # which the thread guard gave the working-directory and
            # redirected searches -- the two reads it exists for -- no cover
            # at all. Read once: the shape test and the load see one parse.
            with config_built_from_file(source):
                settings = read_settings(path, found=True, search=True)
                bundle = _named_profiles(settings)
                if bundle is None:
                    effective = _load_config_locked(settings)
        except Exception as exc:
            raise ConfigFileError(
                f"The clustrix configuration file {path} was found but could "
                f"not be loaded: {exc}. Its settings are NOT in effect. Fix "
                f"the file, move it aside, or load a different one with "
                f"clustrix.config.load_config(path)."
            ) from exc
        if bundle is not None:
            count, names = bundle
            logger.warning(
                "The clustrix configuration file %s holds %d named profile(s) "
                "(%s), not a flat configuration, so none of them was adopted; "
                "its settings are NOT in effect. Load one with %%clustrix "
                "config <name> in a notebook, or ProfileManager().get_profile"
                "(<name>) followed by clustrix.configure(...).",
                path,
                count,
                ", ".join(names),
            )
            continue
        logger.info("Loaded clustrix configuration from %s (%s)", path, effective)
        _report_files_not_read(path, candidates[index + 1 :])
        if effective != source:
            warn_about_configuration(
                f"clustrix is treating the configuration file {path} as "
                f"{effective} rather than {source}, because the file "
                f"records having been copied there from somewhere nobody "
                f"chose. Stored credentials are NOT offered to a "
                f"cluster_host chosen this way. If these settings are "
                f"yours, remove the "
                f"'{CONFIG_SOURCES_KEY}' line from {path} -- a file you "
                f"wrote records nothing, and a file that records nothing "
                f"is yours -- and start a new process."
            )
        elif nominal == CONFIG_SOURCE_WORKING_DIRECTORY and (
            source in UNTRUSTED_CONFIG_SOURCES
        ):
            warn_about_configuration(
                f"Using {path} because it is in the current working "
                f"directory. It may not set the username, port, key_file, "
                f"password settings, ssh_host_key_policy or hf_image, and no "
                f"stored credential is offered to the cluster_host it names "
                f"unless SSH_HOST names that host beside the secret in "
                f"{default_config_dir() / '.env'} (configuration docs, 'Where "
                f"settings come from')."
            )
        elif nominal == CONFIG_SOURCE_REDIRECTED_CONFIG_DIR and (
            source in UNTRUSTED_CONFIG_SOURCES
        ):
            warn_about_configuration(
                f"Using {path} because ${CONFIG_DIR_ENV_VAR} points there. "
                f"{path.parent} is not listed as trusted, so it may not set "
                f"the host, username, port, key_file, password settings, "
                f"ssh_host_key_policy or hf_image. If it is your own "
                f"directory, run: clustrix trust-config-dir "
                f"{shlex.quote(str(path.parent))} (configuration docs, 'Where "
                f"settings come from')."
            )
        return


_default_config_loaded = False
_default_config_loading = False
_DEFAULT_CONFIG_LOCK = threading.RLock()


def _reset_default_config_lock_after_fork() -> None:
    """Make the lock and the in-progress flag mean something in a forked child.

    ``fork`` copies the memory of the calling thread only. If any *other*
    thread held ``_DEFAULT_CONFIG_LOCK`` at that instant -- which is precisely
    the window the lazy search opened, because the search now runs on whichever
    thread touches the configuration first and holds the lock for its whole
    duration -- then the child inherits a lock that is recorded as held by a
    thread that does not exist in the child and can never release it. The
    child's first ``get_config()`` blocks forever. It inherits
    ``_default_config_loading = True`` for the same reason, set by that same
    absent thread.

    This is not hypothetical: ``fork`` is a real start method (the default on
    Linux before Python 3.14), and a user's own ``multiprocessing`` pool or
    ``os.fork()`` in a process that has imported clustrix is enough. A child
    whose first act is to read the configuration would hang rather than fail.
    (clustrix's own loop workers are plain subprocesses and inherit nothing.)

    A forked child is single-threaded at this point, so nothing can be
    contending: replacing the lock outright is safe, and it is the only
    available repair -- an inherited held lock has no owner left to release it.
    ``_default_config_loaded`` is deliberately *not* touched. If the parent had
    finished, the child inherits both the flag and the loaded ``_config`` and
    is consistent; if it had not, the flag is already False and the child
    simply redoes the search itself.
    """
    global _DEFAULT_CONFIG_LOCK, _default_config_loading
    _DEFAULT_CONFIG_LOCK = threading.RLock()
    _default_config_loading = False


if hasattr(os, "register_at_fork"):  # not available on Windows
    os.register_at_fork(after_in_child=_reset_default_config_lock_after_fork)


def _ensure_default_config_loaded() -> None:
    """Search the standard locations once, on first use rather than on import.

    ``import clustrix`` used to read the user's home directory and the current
    working directory as a side effect of the import statement. Two things
    were wrong with that. It made importing a library do I/O nobody had asked
    for yet -- including picking up a ``./clustrix.yml`` belonging to whatever
    directory the process happened to start in -- and it put a whole class of
    failure (an unreadable ``~/.clustrix``) inside an import, where there is
    no caller in a position to handle it.

    The singleton itself stays eager: ``_config = ClusterConfig()`` allocates
    an object and touches nothing. Only the file read moved. That split is
    what makes this safe, because every read of the singleton goes through
    :func:`get_config`: nothing in the repository does
    ``from .config import _config``, so there is no route by which a caller
    can observe the pre-search object. A by-name importer would also be
    holding the wrong object after any :func:`load_config`, which *rebinds*
    the module attribute. The property is enforced by
    ``test_nothing_binds_the_singleton_by_name`` rather than asserted here --
    it was stated in this docstring before it was true, and a test fixture and
    a script were both binding it by name at the time.

    The lock makes concurrent first calls do the search exactly once, and two
    separate flags are needed to keep that correct:

    ``_default_config_loaded`` is the *published* answer, and it is set only
    after the search has finished. Setting it first -- to guard against
    re-entrancy -- is a race, and a measured one: a second thread takes the
    unlocked fast path at the top, sees the flag already true, and returns the
    singleton as it stood *before* the file was applied. Half the threads then
    hold a configuration with no ``cluster_host``.

    ``_default_config_loading`` is the re-entrancy guard instead. It is only
    ever read with the lock held, and the lock is held for the whole search,
    so the only thread that can observe it true is the one that set it.

    Neither flag sticks on failure: an unusable configuration file keeps
    failing rather than failing once and then quietly reporting built-in
    defaults ever after.
    """
    global _default_config_loaded, _default_config_loading
    if _default_config_loaded:
        return
    with _DEFAULT_CONFIG_LOCK:
        if _default_config_loaded or _default_config_loading:
            return
        _default_config_loading = True
        try:
            _load_default_config()
        finally:
            _default_config_loading = False
        _default_config_loaded = True
