import collections.abc as collections_abc
import ctypes
import ctypes.util
import errno
import hashlib
import hmac
import http.client
import json
import logging
import platform
import re
import secrets as _secrets
import socket
import stat
import ssl
import struct
import sys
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
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
    Union,
    get_args,
    get_origin,
)
from dataclasses import MISSING, InitVar, dataclass, asdict, fields

# Here and not where they are used: a process forked while another thread is
# inside an ``import`` inherits that module's lock, held by a thread it does not
# have, and hangs at the same import. The search for a configuration file, which
# may run in any thread, therefore imports nothing.
try:
    import grp
    import pwd
except ImportError:  # Windows
    grp = pwd = None  # type: ignore[assignment]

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


class _ReplicationNotGiven(int):
    """The default ``replicate_local_environment``, told apart from ``True``.

    What :class:`_CoresNotGiven` is to ``default_cores``, and kept on the
    configuration in the same way: it means different things by backend, so
    which it means is decided when it is read, by
    :func:`mirrors_local_environment`, and changing ``cluster_type`` later
    changes it. (An ``int`` because ``bool`` cannot be subclassed.)
    """

    def __repr__(self) -> str:
        return "<not given>"


def replication_was_given(value: Any) -> bool:
    """Whether a ``replicate_local_environment`` value is one somebody chose."""
    return value is not None and type(value) is not _ReplicationNotGiven


def mirrors_local_environment(config: Any) -> bool:
    """Whether a job for ``config`` is given every package installed here.

    The one definition; whatever installs, describes or records a job's
    packages asks it. ``replicate_local_environment`` where somebody set it.
    Where nobody did: yes on ssh and slurm, whose environments are built once
    and reused, and no on HuggingFace, where every job installs its packages
    anew. A job that is not mirrored gets what its function was found to
    import, and ``cluster_packages``.
    """
    value = getattr(config, "replicate_local_environment", None)
    if replication_was_given(value):
        return bool(value)
    return getattr(config, "cluster_type", None) != "huggingface"


#: Defaults that only say nobody chose, and are never written to a file.
_NOT_GIVEN = (_CoresNotGiven, _ReplicationNotGiven)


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
    # A resource group of the hf_namespace organization to bill jobs to, so
    # that its monthly spending limit applies to them.
    hf_resource_group_id: Optional[str] = None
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
    # Print short messages while a remote call is sent, waits and runs
    # (clustrix.progress).
    show_progress: bool = True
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
    # Whether the execution environment mirrors the local one: every
    # distribution installed here is installed on the worker at the same
    # version, so a function that runs locally runs remotely without anyone
    # listing its dependencies by hand. Nobody having said, ssh and slurm
    # mirror and huggingface does not (see mirrors_local_environment).
    replicate_local_environment: bool = _ReplicationNotGiven(1)  # type: ignore
    # Names to leave out of that mirror -- platform-specific wheels that cannot
    # install on the cluster, or anything simply not needed there.
    excluded_packages: Optional[list] = None
    cluster_packages: Optional[list] = None  # Additional packages to install in VENV2
    # Where a mirrored torch/torchvision/torchaudio comes from on ssh and
    # slurm. "cpu": PyTorch's CPU-only index, with the CUDA-only packages a
    # Linux torch pulls in left out (several GB, unusable without a GPU).
    # "pypi": as pinned. "auto": "cpu" on an ssh host whose `nvidia-smi -L`
    # lists no GPU, else "pypi" -- a SLURM environment is built on the login
    # node, which tells nothing about the compute nodes.
    torch_index: str = "auto"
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

    def __new__(cls, *args: Any, **kwargs: Any) -> "ClusterConfig":
        if "auto_parallel" in kwargs:
            raise ValueError(AUTO_PARALLEL_REMOVED)
        return super().__new__(cls)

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

        Nothing about where the settings came from is written: a
        configuration holds nothing an untrusted source set (see
        ``read_settings()``), so there is nothing to record.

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

        Read by ``read_settings()`` as a path the caller named, like
        :func:`~clustrix.config.load_config`: what only a trusted source may
        set is removed when the file's location is not one (``classify()``).
        """
        settings = read_settings(config_path, found=False)
        return cls.from_file_content(
            settings.document, origin=str(settings.origin.path)
        )

    @classmethod
    def from_file_content(
        cls, mapping: Mapping[str, Any], *, origin: str
    ) -> "ClusterConfig":
        """Build a config out of a settings mapping ``read_settings()`` read.

        The mapping is already filtered: what an untrusted origin may not set
        was removed when it was read, so nothing here depends on where it came
        from. This applies what is about the *content* -- removed settings,
        an 0.1 file's written-out defaults, validation, and the refusal of a
        host with ``cluster_type: local`` -- with ``origin`` naming the file
        in every message.
        """
        where = origin
        if not isinstance(mapping, collections_abc.Mapping):
            # An empty YAML file parses to ``None`` and a list to a list;
            # ``dict(None)`` answered "'NoneType' object is not iterable".
            raise ValueError(
                f"{where} does not contain a configuration: expected a "
                f"mapping of settings, found "
                f"{'nothing (the file is empty)' if mapping is None else type(mapping).__name__}."
            )
        # Work on a copy: the mapping belongs to the caller.
        content = without_removed_saved_settings(mapping, where)
        if _written_by_0_1(mapping):
            _without_0_1_defaults(content, where)
        _validate_config_mapping(content, where)
        if content.get("cluster_host") and (
            content.get("cluster_type") == DEFAULT_CLUSTER_TYPE
        ):
            # Here rather than only in ``__post_init__``, so the refusal
            # names the file.
            _refuse_a_host_for_this_machine(where)
        return cls(**content)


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


def shown_key(key: Any) -> str:
    """A key read from a document, as it may be printed in a message.

    As written when it is a string of printable characters with something
    besides whitespace in it; otherwise its ``repr``. A key is the
    document's text, not clustrix's: an escape sequence in one would be
    acted on by the terminal, and a newline would start a line that reads
    as clustrix's own.
    """
    if isinstance(key, str) and key.strip() and key.isprintable():
        return key
    return repr(key)


def _removed_setting_reason(name: str) -> Optional[str]:
    """Explain a setting that a removed backend used to own, or return None."""
    if name == "auto_parallel":
        return AUTO_PARALLEL_REMOVED
    for key, what, issue in _REMOVED_SETTINGS:
        matches = name.startswith(key) if key.endswith("_") else name == key
        if matches:
            where = f" (see issue #{issue})" if issue else ""
            return f"{shown_key(name)} configured {what}, which has been removed{where}"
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
        "The loop of a function decorated with @cluster(parallel=True) is "
        "divided among worker processes, one per CPU this process may use "
        "unless cores or default_cores says how many.",
    ),
}


#: Why ``auto_parallel`` is refused where somebody writes it. A saved file may
#: hold it at either value and loads all the same: every file saved while it
#: was a setting does, ``true`` was the default, and ``false`` asked for what
#: now always happens. It is not in ``REMOVED_SAVED_SETTINGS``, whose names
#: also mark a file as written by 0.1 (:func:`_written_by_0_1`).
AUTO_PARALLEL_REMOVED = (
    "auto_parallel was removed in 0.2.0: clustrix no longer divides a loop "
    "unless the function is decorated with @cluster(parallel=True). Remove the "
    "setting."
)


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
# bandit B108: the 0.1 default, kept only to recognise and replace it.
_REMOTE_WORK_DIR_0_1_DEFAULT = "/tmp/clustrix"  # nosec B108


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
    if isinstance(kept.get("auto_parallel"), bool):
        del kept["auto_parallel"]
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
    unknown = sorted(set(mapping) - known, key=str)
    if unknown:
        import difflib

        hints = []
        for name in unknown:
            if not isinstance(name, str):
                hints.append(shown_key(name))
                continue
            # A setting a removed backend owned gets a real explanation. The
            # did-you-mean path below would otherwise match "k8s_namespace"
            # against some unrelated field and send the reader after it.
            removed = _removed_setting_reason(name)
            if removed:
                hints.append(removed)
                continue
            close = difflib.get_close_matches(name, known, n=1, cutoff=0.6)
            hints.append(
                shown_key(name) + (f" (did you mean {close[0]}?)" if close else "")
            )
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
        if bool in types and type(value) is _ReplicationNotGiven:
            acceptable = True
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

    if "torch_index" in values and values["torch_index"] not in TORCH_INDEX_CHOICES:
        raise ValueError(
            f"Invalid {label('torch_index')}={values['torch_index']!r}. Valid "
            "values are 'auto' (the CPU-only build on an ssh host without a "
            "GPU), 'cpu' (always the CPU-only build) and 'pypi' (as pinned)."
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
    # here rather than carried. ``normalize_hostname`` is the comparison
    # every credential check is built on, and it answers ``""`` for
    # anything that is not a non-empty string -- so a host it cannot
    # normalise cannot be matched against a credential. PyYAML parses
    # ``cluster_host: 0x7f000001`` as the *int* 2130706433; failing here
    # gives the user an error naming their own file instead of a refusal
    # much later.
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
    # A file can hold a list or a mapping here, and looking either up in a
    # dict raised TypeError instead of this refusal (#126).
    if isinstance(cluster_type, str) and cluster_type in REMOVED_CLUSTER_TYPES:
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

#: The values ``torch_index`` accepts.
TORCH_INDEX_CHOICES = ("auto", "cpu", "pypi")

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

    A ``default_cores`` or ``replicate_local_environment`` nobody set is left
    out as well: see
    :func:`without_what_nobody_gave`.
    """
    return {
        k: v
        for k, v in without_what_nobody_gave(config_data).items()
        if k in PERSISTABLE_KEYS
        and k not in SECRET_FIELDS
        and k not in UNCLASSIFIABLE_FIELDS
    }


def without_what_nobody_gave(config_data: Mapping[str, Any]) -> Dict[str, Any]:
    """``config_data`` less the settings that only say nobody chose.

    Written to a file they would be read back as somebody's choice: 4 cores
    limit this machine to four worker processes (:class:`_CoresNotGiven`),
    and ``True`` mirrors this environment into every HuggingFace job
    (:class:`_ReplicationNotGiven`).
    """
    return {k: v for k, v in config_data.items() if type(v) not in _NOT_GIVEN}


def without_defaults(config_data: Mapping[str, Any]) -> Dict[str, Any]:
    """``config_data`` less every setting that holds its ``ClusterConfig`` default.

    What a file holds is read back as somebody's choice, so a default written
    into it stays that value even after the default changes. Only
    ``default_cores`` and ``replicate_local_environment`` are judged by who set
    them rather than by their value: a 4 somebody chose is kept, and the 4
    nobody chose is dropped (see
    :func:`without_what_nobody_gave`).
    """
    defaults = asdict(ClusterConfig())
    return {
        k: v
        for k, v in without_what_nobody_gave(config_data).items()
        if k in ("default_cores", "replicate_local_environment")
        or k not in defaults
        or v != defaults[k]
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
# Every configuration file is read by ``read_settings()``, which asks
# ``classify()`` where its bytes come from and gives the answer as one of
# these sources. From an untrusted one, every setting in
# :data:`SETTINGS_ONLY_A_TRUSTED_SOURCE` -- ``cluster_host`` included -- is
# removed, with a warning, before any configuration is built. So no
# configuration object ever holds a restricted value an untrusted source
# set, and none carries a record of where it came from.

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
#: shared machines need it; what it no longer does is choose the host or
#: any other setting only a trusted source may set, unless the directory
#: is listed with ``clustrix trust-config-dir``.
CONFIG_SOURCE_REDIRECTED_CONFIG_DIR = "redirected-config-dir"

#: A value an earlier development version wrote into a profile store's
#: ``profile_sources`` record, meaning "this store predates the record".
#: :func:`effective_trust` reads it as "needs adoption", and
#: :func:`store_document` writes it for a profile still withheld.
CONFIG_SOURCE_UNRECORDED_PROVENANCE = "unrecorded-provenance"

#: Fetched from an ``https://`` URL by :func:`load_config` or
#: ``ProfileManager.import_profile``. **Not trusted**, although the caller
#: named it, and that is the difference from ``explicit-file``: a path names
#: bytes the user holds, a URL names bytes whoever controls the server (the
#: repository, the account, the branch) may change between one run and the
#: next, unseen. So a URL configuration loses every setting only a trusted
#: source may set, the host included -- exactly as for a ``./clustrix.yml``
#: found in a cloned repository.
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
#: "whatever is not trusted", because the warnings name *which* untrusted
#: source a setting was removed from.
UNTRUSTED_CONFIG_SOURCES = frozenset(
    {
        CONFIG_SOURCE_WORKING_DIRECTORY,
        CONFIG_SOURCE_REDIRECTED_CONFIG_DIR,
        CONFIG_SOURCE_UNRECORDED_PROVENANCE,
        CONFIG_SOURCE_URL,
    }
)


def warn_about_configuration(message: str) -> None:
    """A ``UserWarning`` about where configuration came from, without a source line.

    ``warnings.warn`` prints the line of clustrix source that raised it --
    ``_load_default_config()`` -- under the message, on every CLI call. That
    line tells the reader nothing about their configuration, so these are
    raised with ``warn_explicit`` and line 0, which prints the message alone.
    Still a ``UserWarning``: filters and ``pytest.warns`` see it as before.
    """
    warnings.warn_explicit(message, UserWarning, filename="clustrix", lineno=0)


#: Top-level key an earlier development version wrote into a saved
#: configuration file, recording the source the configuration carried when
#: it was written. This clustrix writes none; ``read_settings()`` applies
#: one it finds (:func:`effective_trust`) and passes none on.
CONFIG_SOURCES_KEY = "config_sources"

#: Written by that version beside an untrusted ``config_sources`` (or a
#: profile store's ``profile_sources``) record, meaning it had already
#: dropped what an untrusted source may not set except the host. Read by
#: :func:`effective_trust`; never written.
CHECKED_AT_READ_KEY = "settings_checked_at_read"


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


#: Settings that choose whose HuggingFace account is used: the token a job or
#: data package is created with, the namespace jobs run in (``hf_username`` is
#: its older spelling), the resource group they are billed to, and the repo staged data is uploaded to. A file
#: nobody chose that sets them sends the user's jobs and data to whoever wrote
#: the file, so they are removed when an untrusted source is read. So is
#: ``hf_allow_gpu_flavors``, the opt-in to GPU flavors that bill by the
#: second, which only the person paying may give. The flavor itself
#: (``hf_flavor``, older spelling ``hf_hardware``) is kept: without the
#: opt-in a GPU flavor is refused by ``HFJobsManager._flavor`` with a
#: message naming it, so an untrusted flavor can choose only among CPU
#: flavors. ``hf_image`` (in
#: :data:`CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`) and
#: ``cluster_packages`` (in
#: :data:`CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`) are removed the
#: same way.
HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET = (
    "hf_token",
    "hf_username",
    "hf_namespace",
    "hf_resource_group_id",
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


#: Every setting ``read_settings()`` removes from an untrusted source.
SETTINGS_ONLY_A_TRUSTED_SOURCE = (
    "cluster_host",
    *(name for names, _ in _SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET for name in names),
    *CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET,
)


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


def _differs_from_default(value: Any, default: Any) -> bool:
    """Whether a file's ``value`` for a setting is a choice worth naming."""
    # Values here are plain (``_check_bounds``), so comparing cannot fail.
    if value in (None, "", [], {}):
        return False
    return bool(value != default) or type(value) is not type(default)


def _without_settings_only_a_trusted_source_may_set(
    mapping: Mapping[str, Any],
    source: str,
    directory: Optional[Path],
    report: bool = True,
) -> Dict[str, Any]:
    """``mapping`` without the settings :func:`_restricted_groups` names,
    each one that held a value other than its default warned about. For
    ``read_settings()``.

    Every one is removed; only a value the file actually chose is named. A
    store clustrix saved holds every field, defaults included, so warning
    about each removed default repeated a paragraph per field per profile
    about values that were never in question.
    """
    defaults = {
        field.name: field.default
        for field in fields(ClusterConfig)
        if field.default is not MISSING
    }
    kept = dict(mapping)
    for names, why in _restricted_groups():
        named = [
            name
            for name in names
            if name in kept
            and _differs_from_default(kept.pop(name), defaults.get(name, None))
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
        # internal ones included.
        # DECLARED_FIELD_NAMES is the existing derivation of "what a field is" --
        # a fourth spelling of ``{f.name for f in fields(ClusterConfig)}`` is how
        # these drift apart.
        if "auto_parallel" in kwargs:
            raise ValueError(AUTO_PARALLEL_REMOVED)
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
                    f"Unknown configuration parameter: {shown_key(key)} -- this is an "
                    f"internal attribute, not a setting, so this call is "
                    f"probably configure(**config.__dict__). Pass "
                    f"configure(**dataclasses.asdict(config)) instead: asdict() "
                    f"yields the declared fields and nothing else."
                )
            raise ValueError(f"Unknown configuration parameter: {shown_key(key)}")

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
        for key, value in kwargs.items():
            setattr(target, key, value)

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
    names. With ``sha256``, see ``read_settings()``: content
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
    search reads it (``classify()``), ``sha256=`` or not. A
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

    The document ``read_settings()`` returns for ``url``, which this is
    a name for.
    """
    return read_settings(
        url, found=False, sha256=sha256, ssl_context=ssl_context, allow_url=True
    ).document


def _load_config_locked(settings: "Settings") -> str:
    """Body of :func:`load_config`; callers must hold ``_DEFAULT_CONFIG_LOCK``.

    Makes what ``read_settings()`` read the live configuration and returns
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
class Anchor:
    """The trusted directory a file's location is judged by, by identity.

    ``root`` is ``~/.clustrix`` or a directory ``~/.clustrix`` lists;
    ``dev``/``ino`` the identity it must still have when the file is read --
    for a listed directory the identity that was listed, for ``~/.clustrix``
    the one it had when judged. ``subdirectory`` is ``"profiles"`` when the
    file is in the root's ``profiles/``, else ``None``. Nothing deeper has
    an anchor.
    """

    root: str
    dev: int
    ino: int
    subdirectory: Optional[str] = None


@dataclass(frozen=True)
class Origin:
    """Where configuration bytes come from, decided once by ``classify()``.

    ``location`` is what the caller handed over, for messages; ``path`` the
    file it resolves to (``None`` for a URL), which is the one path checked,
    read, hashed and opened; ``source`` a ``CONFIG_SOURCE_*`` value.
    ``anchor``: the trusted directory holding ``path`` when it is one
    (``read_settings()`` then reads the file beneath that directory, by
    identity). ``in_config_dir``: ``path`` is inside ``~/.clustrix``, the
    configuration directory or a listed one, where a profile store that
    predates :data:`STORE_FORMAT_KEY` needs records or adoption under any
    name.
    """

    location: str
    path: Optional[Path]
    source: str
    anchor: Optional[Anchor] = None
    in_config_dir: bool = False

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


#: The trusted roots as read once (:func:`_trusted_roots`): each root's
#: path and the identity it must have.
_Roots = List[Tuple[str, int, int]]


def _untrusted_by_location(
    path: Path,
    found: bool,
    search: bool,
    roots: _Roots,
    parent_trusted: Optional[bool] = None,
) -> Optional[str]:
    """The untrusted source ``path``'s location gives it, or ``None``.

    ``path`` is one spelling of the location; ``classify()`` asks about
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
    ``roots`` is the one reading of the trusted roots ``classify()``
    judges everything by. ``parent_trusted``, when given, is its judgment of
    ``path``'s directory (whether it has an anchor), which is then not made
    again: a directory compared twice can compare differently while it is
    being renamed, and the read is pinned to the first answer.
    """
    source: Optional[str] = None

    def add(more: str) -> None:
        nonlocal source
        source = more if source is None else stricter_source(source, more)

    try:
        if parent_trusted is None:
            parent_trusted = trusted_directory_anchor(path.parent, roots) is not None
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
                and trusted_directory_anchor(config_dir, roots) is None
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
    # The trusted roots are read once, and everything here is judged by that
    # one reading: whether the directory is trusted, the anchor the read is
    # pinned to, and whether the file is in a configuration directory. Read
    # twice, a rename in between could give a file an anchor and yet say it
    # is in no configuration directory, skipping the records an old store
    # there needs.
    #
    # Granting and restricting are judged asymmetrically. Trust in a
    # configuration directory is granted only by an anchor, which
    # read_settings checks again on the descriptor it reads through. The
    # restricting answers -- in a configuration directory, redirected -- are
    # taken broadly: from every directory listed, matched or not, by path and
    # by identity, read before and again after the judgment. A race can then
    # only add restriction, which is always safe.
    restricting = _restricting_directories()
    try:
        roots = _trusted_roots()
    except (OSError, ValueError):
        return Origin(shown, path, CONFIG_SOURCE_REDIRECTED_CONFIG_DIR)
    try:
        anchor = trusted_directory_anchor(path.parent, roots)
    except (OSError, ValueError):
        anchor = None
    answers = [
        answer
        for answer in (
            _untrusted_by_location(spelled, found, search, roots),
            _untrusted_by_location(path, found, search, roots, anchor is not None),
        )
        if answer is not None
    ]
    restricting += _restricting_directories()
    spellings = (spelled, path)
    # Only a file directly in a trusted root, or in the real profiles/
    # directly in one, has an anchor. Any other file in or beneath a
    # configuration directory -- deeper, or under a root that is no longer
    # the one listed -- is redirected-config-dir: never trusted, unanchored.
    # Nested listed roots are independent; a file is judged by its own
    # directory alone.
    beneath = any(
        _directly_in(spelling, directory) or _beneath(spelling, directory)
        for spelling in spellings
        for directory in restricting
    )
    if anchor is None and beneath:
        answers.append(CONFIG_SOURCE_REDIRECTED_CONFIG_DIR)
    # A file in a trusted directory is in a configuration directory.
    in_config_dir = anchor is not None or beneath
    if answers:
        strictest = answers[0]
        for answer in answers[1:]:
            strictest = stricter_source(strictest, answer)
        return Origin(shown, path, strictest, anchor, in_config_dir)
    return Origin(
        shown,
        path,
        CONFIG_SOURCE_USER_CONFIG_DIR if found else CONFIG_SOURCE_EXPLICIT_FILE,
        anchor,
        in_config_dir,
    )


#: A directory a file in which is restricted (:func:`_restricting_directories`):
#: its path, and the identity it was listed with, when one was.
_Restricting = Tuple[Path, Optional[Tuple[int, int]]]


def _restricting_directories() -> List[_Restricting]:
    """Every directory whose files the restricting answers count, read now:
    ``~/.clustrix`` (with its identity now), every entry the trusted list
    holds -- with the identity listed, *whether or not* the path still has
    it -- and :func:`get_config_dir`."""
    directories: List[_Restricting] = []
    try:
        default = default_config_dir()
        try:
            st = os.stat(default)
            directories.append((default, (st.st_dev, st.st_ino)))
        except OSError:
            directories.append((default, None))
    except (OSError, RuntimeError, KeyError):
        pass
    # Unverified on purpose: an entry here only makes a file less trusted,
    # so a list that grants nothing must still restrict.
    for entry in _listed_entries(verified=False):
        listed = _entry_path(entry)
        if listed is None:
            continue
        dev = entry.get("dev") if isinstance(entry, dict) else None
        ino = entry.get("ino") if isinstance(entry, dict) else None
        identity = (dev, ino) if isinstance(dev, int) and isinstance(ino, int) else None
        directories.append((Path(listed), identity))
    try:
        directories.append((get_config_dir(), None))
    except RuntimeError:
        pass
    return directories


def _spellings(path: Path) -> List[Path]:
    """``path`` as given (absolute) and resolved."""
    return [Path(os.path.abspath(path)), Path(os.path.realpath(path))]


def _folded(text: str) -> str:
    """``text`` as a case-insensitive, normalisation-insensitive filesystem
    may treat it: NFC, then casefolded."""
    return unicodedata.normalize("NFC", text).casefold()


def _is_directory(path: Path, directory: _Restricting) -> bool:
    """Whether the directory ``path`` is ``directory``: by either spelling of
    either path, casefolded and NFC-normalised (so a spelling the filesystem
    may treat as the same counts even where no identity can be compared), by
    identity with what is there now, or by the identity it was listed with.
    Yes when that cannot be told."""
    root, identity = directory
    try:
        mine = {_folded(str(spelling)) for spelling in _spellings(path)}
        if mine & {_folded(str(spelling)) for spelling in _spellings(root)}:
            return True
        if not path.exists():
            return False
        st = os.stat(path)
        if identity is not None and _same_identity(st, *identity):
            return True
        return root.exists() and os.path.samefile(path, root)
    except (OSError, ValueError):
        return True


def _directly_in(path: Path, directory: _Restricting) -> bool:
    """Whether the file ``path`` is directly in ``directory`` or in its
    ``profiles/``: the name compared casefolded, or the directory the same
    as ``directory``'s ``profiles`` (:func:`_is_directory`, so yes when that
    cannot be told)."""
    parent = path.parent
    if _is_directory(parent, directory):
        return True
    try:
        named = _folded(parent.name) == "profiles"
    except (TypeError, ValueError):
        return True
    if named and _is_directory(parent.parent, directory):
        return True
    root, _ = directory
    return _is_directory(parent, (root / "profiles", None))


def _beneath(path: Path, directory: _Restricting) -> bool:
    """Whether ``path`` is ``directory`` or anywhere beneath it
    (:func:`_is_directory` for each ancestor, so yes when that cannot be
    told)."""
    return any(_is_directory(ancestor, directory) for ancestor in (path, *path.parents))


#: The keys a profile bundle or store holds besides ``profiles``. The
#: profile-source record is named here so the reader needs nothing from
#: ``profile_manager`` (which imports it from here).
PROFILE_SOURCES_KEY = "profile_sources"

#: Written at the top of every profile store this clustrix saves. In a store
#: in a trusted directory that lacks it -- one an earlier development version
#: wrote -- a profile with no record of where it came from is withheld until
#: ``clustrix adopt-profiles``: nothing says who put it there.
STORE_FORMAT_KEY = "store_format"
STORE_FORMAT = 2

_BUNDLE_RECORD_KEYS = (
    "active_profile",
    STORE_FORMAT_KEY,
    PROFILE_SOURCES_KEY,
    CHECKED_AT_READ_KEY,
)

#: Keys of a settings mapping that are records about it, not settings.
_SETTINGS_RECORD_KEYS = (CONFIG_SOURCES_KEY, CHECKED_AT_READ_KEY)


@dataclass(frozen=True)
class Settings:
    """What ``read_settings()`` read, in its canonical form.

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
    :func:`effective_trust` and removed. ``had_records`` says the file
    held one, and ``current_format`` that it is a store this clustrix wrote
    (:data:`STORE_FORMAT_KEY`).

    ``held_back`` is the profiles *withheld* pending ``clustrix
    adopt-profiles`` (``Trust.needs_adoption``): each name with its entry
    exactly as written, records removed. They are **not** in
    :attr:`profiles` -- nothing is built from them, and nothing keeps them
    in memory. They exist for the two writers of a store: a save, which
    writes them back with their marker (:func:`store_document`), and
    :func:`clustrix.profile_manager.adopt_profile_store`, which confirms
    them.
    """

    origin: Origin
    shape: str
    settings: Optional[Dict[str, Any]] = None
    profiles: Tuple[Tuple[Any, Any], ...] = ()
    records: Optional[Dict[str, Any]] = None
    had_records: bool = False
    held_back: Tuple[Tuple[str, Dict[str, Any]], ...] = ()
    current_format: bool = False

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
    # bandit B506: both loaders are yaml.SafeLoader subclasses.
    loader = _NoAliasesLoader if no_aliases else _BoundedLoader
    return yaml.load(text, Loader=loader)  # nosec B506


#: What a record that says "an untrusted source, checked at that read"
#: removes: that version had dropped everything else and kept the host.
_HOST_SETTINGS = frozenset({"cluster_host"})


class Trust(NamedTuple):
    """:func:`effective_trust`'s answer about one settings mapping.

    ``dropped`` is the restricted settings removed for good (a record said an
    untrusted source set them; adopting does not bring them back).
    ``needs_adoption`` says nobody knows who wrote it, so until ``clustrix
    adopt-profiles`` confirms it *every* restricted setting is withheld too.
    ``said_by`` is the source the warnings name. Answers combine by union
    (:func:`_combined`), so there is no order of "levels" to get wrong:
    adding a record can only remove more.
    """

    dropped: FrozenSet[str] = frozenset()
    needs_adoption: bool = False
    said_by: Optional[str] = None

    def removes(self) -> FrozenSet[str]:
        """What is removed now: everything while adoption is pending."""
        if self.needs_adoption:
            return frozenset(SETTINGS_ONLY_A_TRUSTED_SOURCE)
        return self.dropped


def _combined(first: Trust, second: Trust) -> Trust:
    said_by = second.said_by if second.dropped - first.dropped else None
    return Trust(
        first.dropped | second.dropped,
        first.needs_adoption or second.needs_adoption,
        said_by or first.said_by or second.said_by,
    )


def _trust_of_record(record: Any, checked: bool) -> Trust:
    if record == CONFIG_SOURCE_UNRECORDED_PROVENANCE:
        return Trust(needs_adoption=True, said_by=CONFIG_SOURCE_UNRECORDED_PROVENANCE)
    if isinstance(record, str) and record in TRUSTED_CONFIG_SOURCES:
        return Trust()
    # Unrecognised fails closed, as the source nobody has thought of yet.
    said_by = (
        record
        if isinstance(record, str) and record in UNTRUSTED_CONFIG_SOURCES
        else CONFIG_SOURCE_REDIRECTED_CONFIG_DIR
    )
    dropped = _HOST_SETTINGS if checked else frozenset(SETTINGS_ONLY_A_TRUSTED_SOURCE)
    return Trust(dropped, False, said_by)


def effective_trust(
    entry: Any,
    store_record: Any,
    origin: "Origin",
    *,
    store_checked: bool = False,
    record_required: bool = False,
) -> Trust:
    """How far one settings mapping -- a file's, or one profile's -- is
    trusted. **The only reader of a provenance record**: every path that
    turns configuration bytes into settings consumes this answer.

    An untrusted ``origin`` decides alone (everything restricted goes):
    records it carries are its own words. From a trusted one the answer
    starts from the store's: ``store_record`` (the bundle's
    ``profile_sources`` entry, ``store_checked`` its
    ``settings_checked_at_read`` mark) -- or, with none, "needs adoption"
    where a record is required (``record_required``: a store in the
    configuration directory that predates :data:`STORE_FORMAT_KEY`) and
    trusted elsewhere. The entry's own ``config_sources`` (with its own
    mark) is then combined in. It is written inside the entry it vouches
    for, so it can only **lower** trust, never raise it: union of what each
    removes, "needs adoption" if either says so.
    """
    if not origin.trusted:
        return Trust(frozenset(SETTINGS_ONLY_A_TRUSTED_SOURCE), False, origin.source)
    if store_record is not None:
        answer = _trust_of_record(store_record, store_checked)
    elif record_required:
        answer = _trust_of_record(CONFIG_SOURCE_UNRECORDED_PROVENANCE, False)
    else:
        answer = Trust()
    own = entry.get(CONFIG_SOURCES_KEY) if isinstance(entry, dict) else None
    if own is not None:
        own_checked = entry.get(CHECKED_AT_READ_KEY) is True
        answer = _combined(answer, _trust_of_record(own, own_checked))
    return answer


def _named_trust(
    document: Dict[str, Any], name: Any, value: Any, origin: "Origin"
) -> Trust:
    """:func:`effective_trust` for one profile of the old ``{name: settings}``
    shape, whose record about it (if any) is a top-level ``config_sources``
    mapping."""
    record = document.get(CONFIG_SOURCES_KEY)
    store_record = record.get(name) if isinstance(record, dict) else record
    return effective_trust(value, store_record, origin)


def _store_record(document: Dict[str, Any], name: Any) -> Tuple[Any, bool]:
    """A bundle's record about profile ``name``, and its checked mark."""
    sources = document.get(PROFILE_SOURCES_KEY)
    marks = document.get(CHECKED_AT_READ_KEY)
    # A record that is not a mapping speaks for every entry, so a
    # one-character edit cannot erase the record of them all.
    record = sources.get(name) if isinstance(sources, dict) else sources
    return record, isinstance(marks, dict) and marks.get(name) is True


def store_document(
    active_profile: Any,
    profiles: Mapping[str, Any],
    withheld: Mapping[str, Any],
) -> Dict[str, Any]:
    """A profile store as this clustrix writes it: in its format, with each
    ``withheld`` entry (``Settings.held_back``) as written and still marked,
    so that writing the store confirms nothing."""
    document: Dict[str, Any] = {
        "active_profile": active_profile,
        STORE_FORMAT_KEY: STORE_FORMAT,
        "profiles": {**profiles, **withheld},
    }
    if withheld:
        document[PROFILE_SOURCES_KEY] = {
            name: CONFIG_SOURCE_UNRECORDED_PROVENANCE for name in withheld
        }
    return document


def _entry_settings(value: Any, trust: Trust, origin: "Origin", report: bool) -> Any:
    """One settings mapping as ``trust`` allows it: the one normalise step."""
    directory = origin.path.parent if origin.path is not None else None
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if k not in _SETTINGS_RECORD_KEYS}
    removes = trust.removes()
    said_by = trust.said_by or origin.source
    if removes >= frozenset(SETTINGS_ONLY_A_TRUSTED_SOURCE):
        # The one untrusted path, old names (``ssh_port``) translated first.
        return _settings_mapping(value, said_by, directory, True, report)
    mapping = _settings_mapping(value, origin.source, directory, False, report)
    if not removes or not isinstance(mapping, dict):
        return mapping
    kept = dict(mapping)
    for alias, name in DEPRECATED_SETTING_ALIASES.items():
        if name in removes:
            kept.pop(alias, None)
    gone = {name for name in removes if kept.pop(name, None) not in (None, "")}
    if report:
        for names, why in _restricted_groups():
            hit = [name for name in names if name in gone]
            _warn_settings_ignored(hit, why, said_by, directory)
    return kept


def _canonical(document: Any, origin: Origin, *, dotenv: bool, report: bool) -> Tuple[
    str,
    Optional[Dict[str, Any]],
    Tuple[Tuple[Any, Any], ...],
    Any,
    bool,
    Tuple[Tuple[str, Dict[str, Any]], ...],
    bool,
]:
    """``document`` in the canonical form :class:`Settings` holds: its
    shape, settings mapping, profile pairs, bundle records, whether it held
    a legacy provenance record, the entries withheld pending adoption and
    whether it is a store in this clustrix's format.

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
        return "dotenv", dict(document), (), None, False, (), False
    if document is None:
        return "empty", None, (), None, False, (), False
    if not isinstance(document, dict):
        # Only the type's name, which _check_bounds has limited to list,
        # str, int, float or bool: clustrix's word, not the document's.
        raise _UnrecognisedShape(type(document).__name__)
    untrusted = not origin.trusted

    had_records = any(key in document for key in _LEGACY_RECORD_KEYS)

    def profile_of(value: Any, trust: Trust) -> Any:
        # One profile with a mistyped setting is that profile's problem:
        # ``None``, which the profile reader reports; the others load.
        try:
            return _entry_settings(value, trust, origin, report)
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
        current = document.get(STORE_FORMAT_KEY) == STORE_FORMAT
        # By content and location, not by the source's label: a store that
        # predates the format, anywhere in a configuration directory and
        # under any name -- its backups included -- is still that store.
        record_required = origin.in_config_dir and not current
        built: List[Tuple[Any, Any]] = []
        held_back: List[Tuple[str, Dict[str, Any]]] = []
        for name, value in profiles.items():
            store_record, store_checked = _store_record(document, name)
            trust = effective_trust(
                value,
                store_record,
                origin,
                store_checked=store_checked,
                record_required=record_required,
            )
            if trust.needs_adoption and isinstance(value, dict):
                # As written, less only what a record removed for good:
                # adopting it confirms who wrote it, nothing more.
                try:
                    entry = _entry_settings(
                        value, trust._replace(needs_adoption=False), origin, False
                    )
                except _WronglyTyped:
                    entry = None
                if isinstance(entry, dict):
                    held_back.append((str(name), entry))
                else:
                    built.append((name, None))
            else:
                built.append((name, profile_of(value, trust)))
        return (
            "profiles",
            None,
            tuple(built),
            records,
            had_records,
            tuple(held_back),
            current,
        )
    if (
        document
        and not any(key in ACCEPTED_SETTING_NAMES for key in document)
        and all(isinstance(value, dict) for value in document.values())
    ):
        # The old notebook widget wrote its record beside the profiles, as
        # one more mapping: a record, not a profile, and applied to each.
        pairs = tuple(
            (name, profile_of(value, _named_trust(document, name, value, origin)))
            for name, value in document.items()
            if name not in _LEGACY_RECORD_KEYS
        )
        return "named", None, pairs, None, had_records, (), False
    # A flat file has no adoption: it is the user's to edit, and deleting its
    # ``config_sources`` line is the confirmation.
    settings = _entry_settings(
        document, effective_trust(document, None, origin), origin, report
    )
    return "settings", settings, (), None, had_records, (), False


#: Every key an earlier development version wrote to say where a setting
#: came from. None was in a release (0.1.x has no profile store and no
#: records); this clustrix writes none.
_LEGACY_RECORD_KEYS = (CONFIG_SOURCES_KEY, PROFILE_SOURCES_KEY, CHECKED_AT_READ_KEY)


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
        elif key in REMOVED_SAVED_SETTINGS or key == "auto_parallel":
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
    ``classify()``'s, decided once; the bytes are read once, from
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
        if origin.anchor is not None:
            # Its trust rests on the directory it was judged in: read it
            # from that directory, by identity, not from whatever the path
            # names by now.
            body = _read_anchored(origin.anchor, origin.path, origin.location)
        elif origin.trusted:
            # Trusted without an anchor: nowhere near a configuration
            # directory when judged, and checked again once opened.
            body = _read_unanchored(origin.path, origin.location)
        else:
            # Opened, not ``read_bytes``: a FIFO named like a configuration
            # file is read as its writer supplies it.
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


def _changed_while_read(location: str) -> ValueError:
    return ValueError(
        f"{location} was not read: the directory it was judged in was "
        "replaced while it was being opened or read. Nothing from it was used."
    )


def _refuse_unless_yours_alone(
    st: os.stat_result, fd: Optional[int], what: Any, location: str, home: bool
) -> None:
    """Raise when ``what`` -- the trusted directory a file is read from, or
    the file -- (``st`` and ``fd``, as opened) lets other users put or change
    files: ``~/.clustrix`` as much as a listed one, each by its tier
    (``home``, :func:`_not_yours_alone`)."""
    _raise_unless_yours_alone(*_not_yours_alone(st, fd, home), what, location)


def _refuse_unless_yours_alone_at(what: Any, location: str, home: bool) -> None:
    _raise_unless_yours_alone(*_not_yours_alone_at(what, home), what, location)


def _raise_unless_yours_alone(reason: str, kind: str, what: Any, location: str) -> None:
    if reason:
        raise ValueError(
            f"{_shown_path(location)} was not read: {_shown_path(what)} is not "
            f"yours alone ({reason}). Nothing from it was used. To fix it, "
            f"{_remedy(kind, what)}"
        )


def _same_identity(st: os.stat_result, dev: int, ino: int) -> bool:
    return (st.st_dev, st.st_ino) == (dev, ino)


def _read_anchored(anchor: Anchor, path: Path, location: str) -> bytes:
    """``path``'s bytes, read beneath ``anchor``'s directory.

    Where ``os.open`` takes ``dir_fd``: the root is opened and its identity
    compared with the anchor's, ``profiles/`` (when that is where the file
    is) opened beneath it without following a symlink, and the file opened
    beneath that without following one -- so the bytes are those of a file
    in the directory that was judged, whatever is renamed meanwhile.
    Elsewhere :func:`_read_then_recheck`. Raises ``ValueError`` when the
    directory is no longer the one judged, ``OSError`` as ``open`` does.
    """
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY"):
        return _read_then_recheck(anchor, path, location)
    directory = os.open(anchor.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        held = os.fstat(directory)
        if not _same_identity(held, anchor.dev, anchor.ino):
            raise _changed_while_read(location)
        home = _is_home_identity(held)
        _refuse_unless_yours_alone(held, directory, anchor.root, location, home)
        if anchor.subdirectory is not None:
            inner = os.open(
                anchor.subdirectory,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory,
            )
            os.close(directory)
            directory = inner
            _refuse_unless_yours_alone(
                os.fstat(directory),
                directory,
                Path(anchor.root) / anchor.subdirectory,
                location,
                home,
            )
        # A FIFO named like a configuration file is read as its writer
        # supplies it.
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        # The file as well: one another user can write is theirs to change.
        _refuse_unless_yours_alone(
            os.fstat(descriptor), descriptor, path, location, home
        )
    except BaseException:
        os.close(descriptor)
        raise
    return _read_descriptor(descriptor)


def _moved_into_a_config_dir(location: str) -> ValueError:
    return ValueError(
        f"{location} was not read: by the time it was opened it was in a "
        "configuration directory, where a file is trusted only when read "
        "through that directory. Nothing from it was used."
    )


def _read_unanchored(path: Path, location: str) -> bytes:
    """``path``'s bytes, for an origin trusted without an anchor: refused
    when, once opened, the file is in or beneath a configuration directory
    after all. Where ``os.open`` takes ``dir_fd``, the opened file is found
    in its directory's descriptor and that descriptor's identity, and each
    one above it (``..``), compared with every restricting directory's;
    elsewhere, the restricting checks are run on the path again."""
    # A FIFO named like a configuration file is read as its writer supplies it.
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(descriptor)
        if _opened_in_a_config_dir(path, opened):
            raise _moved_into_a_config_dir(location)
    except BaseException:
        os.close(descriptor)
        raise
    return _read_descriptor(descriptor)


def _opened_in_a_config_dir(path: Path, opened: os.stat_result) -> bool:
    """Whether the file opened from ``path`` (``opened``, its ``fstat``) is in
    or beneath a restricting directory now; yes when that cannot be told."""
    directories = _restricting_directories()
    if any(
        _directly_in(spelling, directory) or _beneath(spelling, directory)
        for spelling in _spellings(path)
        for directory in directories
    ):
        return True
    identities = set()
    for root, identity in directories:
        if identity is not None:
            identities.add(identity)
        try:
            st = os.stat(root)
            identities.add((st.st_dev, st.st_ino))
        except OSError:
            pass
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY"):
        try:
            return not _same_identity(os.stat(path), opened.st_dev, opened.st_ino)
        except OSError:
            return True
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return True
    try:
        held = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if not _same_identity(held, opened.st_dev, opened.st_ino):
            return True
        for _ in range(4096):
            here = os.fstat(directory)
            if (here.st_dev, here.st_ino) in identities:
                return True
            above = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = above
            up = os.fstat(directory)
            if _same_identity(up, here.st_dev, here.st_ino):
                return False
        return True
    except OSError:
        return True
    finally:
        os.close(directory)


def _read_descriptor(descriptor: int) -> bytes:
    """Everything ``descriptor`` holds, read to the end; it is closed."""
    chunks: List[bytes] = []
    try:
        while True:
            chunk = os.read(descriptor, 1 << 16)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        os.close(descriptor)


def _is_reparse_point(st: os.stat_result) -> bool:
    """A Windows junction, symlink or other reparse point (``lstat``)."""
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & flag)


def _redirected_directory(directory: Any, location: str) -> ValueError:
    return ValueError(
        f"{location} was not read: {_shown_path(directory)} is a junction or "
        "other reparse point, not a directory of its own. Nothing from it "
        "was used. Replace it with a real directory."
    )


def _refuse_a_redirected_directory(directory: Path, location: str) -> None:
    """Raise unless ``directory`` (not followed) is a real directory."""
    try:
        st = os.lstat(directory)
    except OSError:
        raise _changed_while_read(location) from None
    if _is_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
        raise _redirected_directory(directory, location)


def _read_then_recheck(anchor: Anchor, path: Path, location: str = "") -> bytes:
    """Where ``os.open`` takes no ``dir_fd`` (Windows): ``path`` read by
    name, then refused unless, after the read, the file at ``path`` is still
    the one read and the anchor's directory still has its identity. This
    narrows the window to the read itself; it does not close it as
    :func:`_read_anchored` does."""
    shown = location or str(path)
    directory = Path(anchor.root)
    if anchor.subdirectory is not None:
        directory = directory / anchor.subdirectory
    # O_NOFOLLOW does not cover a junction: each directory the read relies
    # on must be a real one, and profiles/ must be in the root itself.
    for each in (Path(anchor.root), directory):
        _refuse_a_redirected_directory(each, shown)
    real_root = Path(os.path.realpath(anchor.root))
    expected = real_root / anchor.subdirectory if anchor.subdirectory else real_root
    if os.path.normcase(os.path.realpath(directory)) != os.path.normcase(expected):
        raise _redirected_directory(directory, shown)
    # The root's identity is the anchor's, checked again after the read.
    home = _is_home_identity(os.stat(anchor.root))
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    try:
        opened = os.fstat(descriptor)
        _refuse_unless_yours_alone(opened, descriptor, path, shown, home)
    except BaseException:
        os.close(descriptor)
        raise
    body = _read_descriptor(descriptor)
    try:
        now = os.lstat(path)
        root = os.stat(anchor.root)
        here = os.lstat(directory)
        held = os.lstat(directory / path.name)
    except OSError:
        raise _changed_while_read(shown) from None
    if not (
        _same_identity(now, opened.st_dev, opened.st_ino)
        and _same_identity(held, opened.st_dev, opened.st_ino)
        and _same_identity(root, anchor.dev, anchor.ino)
        and stat.S_ISDIR(here.st_mode)
        and not _is_reparse_point(here)
        and not _is_reparse_point(os.lstat(anchor.root))
    ):
        raise _changed_while_read(shown)
    _refuse_unless_yours_alone_at(anchor.root, shown, home)
    _refuse_unless_yours_alone_at(directory, shown, home)
    return body


def _adopt_config_document(config_data: Any, file_source: str, origin: str) -> str:
    """Make parsed ``config_data`` the live config and return its source.

    The part of :func:`_load_config_locked` after the bytes are parsed, shared
    with a URL load. Callers must hold ``_DEFAULT_CONFIG_LOCK``.
    """
    global _config, _default_config_loaded

    if not isinstance(config_data, dict):
        raise ValueError(
            f"{origin} does not contain a configuration mapping "
            f"(parsed as {type(config_data).__name__})."
        )

    _config = ClusterConfig.from_file_content(config_data, origin=origin)
    # An explicit load replaces the configuration wholesale, so the search of
    # the standard locations has nothing left to contribute. Marking it done
    # stops a later get_config() from discarding what was just loaded.
    _default_config_loaded = True
    return file_source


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


def _listed_entries(verified: bool = True) -> List[Any]:
    """The list file's entries as written, or ``[]`` when it is unreadable
    or not a JSON array: an unreadable list trusts nothing.

    The list is read only when ``~/.clustrix`` and the list file are both
    yours alone (:func:`_trust_list_bytes`); otherwise nothing is listed,
    with a warning, once. ``verified=False`` is for restricting alone
    (:func:`_restricting_directories`), which reads the list as it is: an
    entry there can only make a file less trusted."""
    if not verified:
        try:
            return _parsed_list(trusted_config_dirs_path().read_bytes())
        except (OSError, RuntimeError):
            return []
    try:
        return _parsed_list(_trust_list_bytes())
    except _TrustListRefused as refused:
        path = trusted_config_dirs_path()
        if path not in _WARNED_TRUST_LIST:
            _WARNED_TRUST_LIST.add(path)
            warn_about_configuration(
                f"{refused}, so {path.name} was not read and no listed "
                "configuration directory is trusted. To fix it, "
                f"{refused.remedy}"
            )
        return []
    except (OSError, RuntimeError):
        return []


def _parsed_list(raw: Optional[bytes]) -> List[Any]:
    """The JSON array in ``raw``, or ``[]`` (absent, not UTF-8, not JSON,
    not an array)."""
    if raw is None:
        return []
    try:
        listed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    return listed if isinstance(listed, list) else []


class _TrustListRefused(Exception):
    """``~/.clustrix`` or the trust list is not yours alone; the message says
    which and why, ``remedy`` the fix."""

    def __init__(self, message: str, remedy: str) -> None:
        super().__init__(message)
        self.remedy = remedy


#: Whether this process has said the trust list was not read.
_WARNED_TRUST_LIST: set = set()


def _trust_list_bytes() -> Optional[bytes]:
    """The trust list's bytes, read through ``~/.clustrix``'s descriptor and
    opened beneath it without following a symlink, or ``None`` when it does
    not exist. Raises :class:`_TrustListRefused` when either is not yours
    alone (:func:`_not_yours_alone`) or the list is not a regular file.
    Where ``os.open`` takes no ``dir_fd`` (Windows) the file is read by
    name."""
    path = trusted_config_dirs_path()
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY"):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        reason, kind = _not_yours_alone(os.fstat(directory), directory, home=True)
        what: Any = path.parent
        descriptor = None
        if not reason:
            try:
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                    dir_fd=directory,
                )
            except FileNotFoundError:
                return None
            except OSError as error:
                # A symlink (ELOOP), or anything else that cannot be opened
                # as itself, grants nothing either.
                reason, kind = (
                    f"it cannot be opened as itself ({error.strerror})",
                    _MODE,
                )
            what = path
            if descriptor is not None:
                held = os.fstat(descriptor)
                if not stat.S_ISREG(held.st_mode):
                    reason, kind = "it is not a regular file", _MODE
                else:
                    reason, kind = _not_yours_alone(held, descriptor, home=True)
    finally:
        os.close(directory)
    if reason:
        if descriptor is not None:
            os.close(descriptor)
        raise _TrustListRefused(
            f"{_shown_path(what)} is not yours alone ({reason})", _remedy(kind, what)
        )
    if descriptor is None:
        return None
    return _read_descriptor(descriptor)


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
    again = (
        f"run: clustrix trust-config-dir {shlex.quote(path)}"
        if path.isprintable()
        else "rename it, then list it again"
    )
    warn_about_configuration(
        f"Ignoring {_shown_path(path)} in {trusted_config_dirs_path()}: {why}. "
        f"If it is still your configuration directory, {again}"
    )


def trusted_config_dirs() -> List[str]:
    """The directories ``~/.clustrix`` lists as trusted and that still are.

    Each entry records the directory's real path and its ``st_dev`` /
    ``st_ino``. It counts only while that path ``lstat()``s as a directory
    with the same identity: a directory listed inside a repository can be
    replaced by a ``git pull`` -- with another directory, a symlink, or a
    parent turned into one -- and the replacement is not what the user
    listed. (Identity decides it: a path that still reaches the listed
    directory, however it is spelled, reaches what was listed.) Such an
    entry, and one in the older format without an identity, is ignored with
    a warning saying how to list it again. Anything else that is not an
    absolute path is ignored silently. ``read_settings()`` checks the
    identity again on the descriptor it reads through.
    """
    return [path for path, _, _ in _trusted_config_dir_entries()]


def _trusted_config_dir_entries() -> List[Tuple[str, int, int]]:
    """:func:`trusted_config_dirs`, each with the identity that was listed."""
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
        # Identity, tier and permissions are all read from one descriptor.
        reason, kind, held = _judge_directory(path)
        if held is None or not _same_identity(held, dev, ino):
            _ignore_listed_entry(
                path,
                "it is no longer the directory that was listed (it was "
                "replaced, removed, or a part of it is now a symlink)",
            )
            continue
        if reason:
            _ignore_listed_entry(
                path,
                f"{reason}, which it was not when listed (to fix it, "
                f"{_remedy(kind, path)})",
            )
            continue
        valid.append((path, dev, ino))
    return valid


def _judge_directory(path: Any) -> Tuple[str, str, Optional[os.stat_result]]:
    """``path`` opened once as a directory, not following a symlink:
    ``(reason, kind, stat)`` from :func:`_not_yours_alone` on that
    descriptor, its tier (:func:`_is_home_identity`) read from the same
    ``fstat``. ``stat`` is ``None`` when it cannot be opened as a
    directory. Where ``os.open`` cannot open a directory (Windows), the
    ``lstat``, judged by :func:`_unowned_platform`."""
    if not hasattr(os, "O_DIRECTORY"):
        try:
            st = os.lstat(path)
        except OSError:
            return "", "", None
        if not stat.S_ISDIR(st.st_mode):
            return "", "", None
        return (*_not_yours_alone(st, None, _is_home_identity(st)), st)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return "", "", None
    try:
        held = os.fstat(fd)
        reason, kind = _not_yours_alone(held, fd, _is_home_identity(held))
        return reason, kind, held
    finally:
        os.close(fd)


def _is_private_group(gid: int) -> bool:
    """Whether ``gid`` is this account's private group: its primary group,
    named as the account is, with no member listed in the group entry and
    no other account (as ``pwd.getpwall`` enumerates them) having it as its
    primary group -- the rule the job root uses (``work_root._own_group``),
    hardened. Accounts a directory service (LDAP, AD) does not enumerate are
    not seen. Where it cannot be told, no."""
    if grp is None or pwd is None:
        return False
    uid = os.getuid()
    if gid != os.getgid():
        return False
    try:
        name = pwd.getpwuid(uid).pw_name
        group = grp.getgrgid(gid)
        sharing = [e for e in pwd.getpwall() if e.pw_gid == gid and e.pw_uid != uid]
    except (KeyError, OSError):
        return False
    return group.gr_name == name and not group.gr_mem and not sharing


#: The kinds of exposure :func:`_not_yours_alone` names, each with its fix.
#: ``_UNEVALUATED`` is not an exposure seen but one that could not be ruled
#: out (an ACL that cannot be read, a filesystem whose permissions are not
#: its mode bits); it refuses a listed directory only.
_OWNER, _MODE, _ACL, _UNEVALUATED = "owner", "mode", "acl", "unevaluated"

#: macOS ACL permissions that let a principal put, change or replace files,
#: or change who may (``acl_to_text`` spells ``add_file`` as ``write`` and
#: ``add_subdirectory`` as ``append``).
_DARWIN_ACL_WRITE = frozenset(
    {
        "write",
        "add_file",
        "append",
        "add_subdirectory",
        "delete_child",
        "writesecurity",
        "chown",
    }
)
_DARWIN_ACL_TYPE_EXTENDED = 0x00000100

#: NFSv4 access-mask bits with the same effect: WRITE_DATA/ADD_FILE,
#: APPEND_DATA/ADD_SUBDIRECTORY, DELETE_CHILD, WRITE_ACL, WRITE_OWNER.
_NFS4_WRITE_MASK = 0x2 | 0x4 | 0x40 | 0x40000 | 0x80000

_ACL_UNREADABLE = "its access control list cannot be read"


def _not_yours_alone(
    st: os.stat_result, fd: Optional[int] = None, home: bool = False
) -> Tuple[str, str]:
    """What lets other users put or change files through ``st`` (a
    directory's or file's ``stat``), as ``(reason, kind)``, or ``("", "")``.

    Threat model: no other unprivileged local account can put or change a
    file there, judged on the open descriptor. Not root, a file server's or
    container host's administrators, or anyone who can already write
    elsewhere in ``$HOME``.

    Both tiers refuse a directory or file owned by another user, writable by
    everyone, writable by a group that is not this account's private group,
    or -- given its open descriptor ``fd`` -- one an access control list
    entry clustrix can read lets anyone else write. A listed directory
    (``home`` false) is also refused when that cannot be ruled out
    (:func:`_descriptor_findings`: an ACL that cannot be read or is of a
    kind clustrix does not read, or a filesystem whose permissions are not
    its mode bits). ``~/.clustrix`` (``home``) is held to the standard
    ``~/.ssh`` is: those are accepted. On a platform without POSIX
    ownership (Windows) nothing is evaluated: ``~/.clustrix`` is accepted
    and a listed directory refused (:func:`_unowned_platform`)."""
    if not hasattr(os, "getuid"):
        return _unowned_platform(home)
    if st.st_uid != os.getuid():
        return f"it is owned by another user (uid {st.st_uid}), not by you", _OWNER
    if st.st_mode & stat.S_IWOTH:
        return "every user can write to it", _MODE
    if st.st_mode & stat.S_IWGRP and not _is_private_group(st.st_gid):
        return (
            f"its group (gid {st.st_gid}) can write to it, and that is not "
            "your private group",
            _MODE,
        )
    if fd is not None:
        grants, unevaluated = _descriptor_findings(fd, st)
        if grants:
            return grants[0], _ACL
        if unevaluated and not home:
            return unevaluated[0], _UNEVALUATED
    return "", ""


def _not_yours_alone_at(path: Any, home: bool) -> Tuple[str, str]:
    """:func:`_not_yours_alone` for ``path``, through a descriptor opened
    for the purpose (non-blocking, so a FIFO does not wait for a writer);
    one that cannot be opened or inspected is not yours alone either. On
    Windows, where a directory cannot be opened so, nothing is opened."""
    if not hasattr(os, "getuid"):
        return _unowned_platform(home)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as error:
        return f"it cannot be inspected ({error.strerror})", _MODE
    try:
        return _not_yours_alone(os.fstat(fd), fd, home)
    except OSError as error:
        return f"it cannot be inspected ({error.strerror})", _MODE
    finally:
        os.close(fd)


def _unowned_platform(home: bool) -> Tuple[str, str]:
    """A platform without POSIX ownership (Windows): nothing is evaluated.
    ``~/.clustrix`` is accepted, as ``~/.ssh`` is there; a listed directory
    is refused, since nothing says who else can write to it."""
    if home:
        return "", ""
    return "its permissions are not evaluated on Windows", _UNEVALUATED


def _is_home_identity(st: os.stat_result) -> bool:
    """Whether ``st`` (a held directory's ``fstat``) is ``~/.clustrix``
    itself, by ``st_dev``/``st_ino``: the tier held to the ``~/.ssh``
    standard."""
    try:
        default = os.stat(default_config_dir())
    except (OSError, RuntimeError, KeyError):
        return False
    return _same_identity(st, default.st_dev, default.st_ino)


#: What the readers found: ``(grants, unevaluated)``. A grant is an entry
#: that was read and lets someone else write (or an ACL that was returned
#: but cannot be parsed, which is suspect, not unevaluable); it refuses
#: both tiers. An unevaluated finding is something that kept a write from
#: being ruled out; it refuses a listed directory only.
_Findings = Tuple[List[str], List[str]]


def _descriptor_findings(fd: int, st: os.stat_result) -> _Findings:
    """Every finding for the open descriptor ``fd``: every reader runs, and
    each scans every entry, so neither an unreadable attribute nor an
    unreadable entry hides a grant.

    macOS: the extended ACL (``acl_get_fd_np``; an ``allow`` entry giving a
    principal other than this user one of :data:`_DARWIN_ACL_WRITE`), and
    the mount (``fstatfs``: a type other than APFS or HFS+, not
    ``MNT_LOCAL``, or ``MNT_IGNORE_OWNERSHIP`` is unevaluated). Linux:
    ``system.posix_acl_access`` and ``system.posix_acl_default`` (a write
    for a named user other than this one, the owning group, a named group or
    others -- the private group excuses nothing here), ``system.nfs4_acl``
    (an ``ALLOW`` entry with a write bit for anyone but ``OWNER@``, or
    ``GROUP@`` when the group is private), any other ``system.*`` attribute
    (unevaluated), and the filesystem's ``f_type``
    (:data:`_LINUX_EVALUATED_FILESYSTEMS`; anything else is unevaluated).
    Other platforms are not evaluated."""
    grants: List[str] = []
    unevaluated: List[str] = []
    if sys.platform == "darwin":
        found = _darwin_acl_findings(fd)
        grants += found[0]
        unevaluated += found[1] + _nonempty(_darwin_mount_problem(fd))
    elif sys.platform.startswith("linux"):
        found = _linux_acl_findings(fd, st)
        grants += found[0]
        unevaluated += found[1] + _nonempty(_linux_filesystem_problem(fd))
    return grants, unevaluated


def _nonempty(finding: str) -> List[str]:
    return [finding] if finding else []


def _darwin_libc() -> Any:
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    libc.acl_get_fd_np.restype = ctypes.c_void_p
    libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.acl_to_text.restype = ctypes.c_void_p
    libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
    libc.acl_free.restype = ctypes.c_int
    libc.acl_free.argtypes = [ctypes.c_void_p]
    return libc


def _darwin_acl_findings(fd: int) -> _Findings:
    """:data:`_Findings` of ``fd``'s extended ACL. One the API will not
    return is unevaluated; one it returned is parsed
    (:func:`_darwin_acl_text_findings`)."""
    try:
        libc = _darwin_libc()
    except (OSError, AttributeError) as error:
        return [], [f"{_ACL_UNREADABLE} ({error})"]
    acl = libc.acl_get_fd_np(fd, _DARWIN_ACL_TYPE_EXTENDED)
    if not acl:
        code = ctypes.get_errno()
        if code == errno.ENOENT:
            return [], []
        return [], [f"{_ACL_UNREADABLE} ({os.strerror(code)})"]
    try:
        size = ctypes.c_ssize_t()
        text = libc.acl_to_text(acl, ctypes.byref(size))
        if not text:
            return [], [f"{_ACL_UNREADABLE} ({os.strerror(ctypes.get_errno())})"]
        try:
            listing = ctypes.string_at(text, size.value).decode("utf-8", "replace")
        finally:
            libc.acl_free(text)
    finally:
        libc.acl_free(acl)
    return _darwin_acl_text_findings(listing)


def _darwin_acl_text_findings(listing: str) -> _Findings:
    """The grants in an ``acl_to_text`` listing (``!#acl 1`` then one
    ``user|group:uuid:name:id:rule:perms`` line per entry; ``rule`` is
    ``allow`` or ``deny``, then flags such as ``inherited``,
    ``file_inherit``). Every line is read. An ACL that was returned but
    whose text cannot be parsed -- the header, a short line, a rule tag
    other than ``allow``/``deny`` -- is a grant too: the ACL exists, and
    what it allows is unknown."""
    grants: List[str] = []
    lines = listing.splitlines()
    if not lines or not lines[0].startswith("!#acl"):
        return [f"its access control list could not be parsed ({listing[:40]!r})"], []
    for line in lines[1:]:
        fields = line.split(":")
        if len(fields) < 6:
            grants.append(
                f"its access control list has an entry {line!r} that could not be parsed"
            )
            continue
        kind, uuid, name, ident, rule, perms = fields[:6]
        tag = rule.split(",")[0]
        if tag == "deny":
            continue
        if tag != "allow":
            grants.append(
                f"its access control list has an entry with rule {rule!r}, which could not be parsed"
            )
            continue
        if not set(perms.split(",")) & _DARWIN_ACL_WRITE:
            continue
        if kind == "user" and ident == str(os.getuid()):
            continue
        grants.append(
            f"an access control list entry lets {kind} {name or uuid} "
            f"write to it ({perms})"
        )
    return grants, []


#: The ``system.*`` attributes clustrix reads. Each is probed with
#: ``getxattr`` whether or not ``listxattr`` names it; any other ``system.*``
#: attribute (``system.richacl``, ``system.cifs_acl``,
#: ``system.nfs4_acl_xdr``, ...) may carry permissions clustrix does not
#: evaluate.
_LINUX_ACL_READERS = frozenset(
    {"system.posix_acl_access", "system.posix_acl_default", "system.nfs4_acl"}
)

#: ``statfs`` ``f_type`` magic numbers (``linux/magic.h``) of the
#: filesystems whose permissions are their mode bits plus the attributes
#: above. A listed directory anywhere else is not evaluated.
_LINUX_EVALUATED_FILESYSTEMS = {
    0xEF53: "ext2/ext3/ext4",
    0x58465342: "xfs",
    0x9123683E: "btrfs",
    0x01021994: "tmpfs",
    0xF2F52010: "f2fs",
}

#: ``sys/mount.h``: ``MNT_LOCAL``, ``MNT_IGNORE_OWNERSHIP``; ``f_flags`` is
#: at byte 64 of ``struct statfs`` (64-bit inodes), ``f_fstypename`` at 72.
_MNT_LOCAL, _MNT_IGNORE_OWNERSHIP = 0x00001000, 0x00200000

#: macOS filesystems whose permissions are their mode bits plus the
#: extended ACL. A listed directory anywhere else is not evaluated.
_DARWIN_EVALUATED_FILESYSTEMS = frozenset({"apfs", "hfs"})


def _linux_acl_findings(fd: int, st: os.stat_result) -> _Findings:
    """:data:`_Findings` of the Linux ACL attributes on ``fd`` (see
    :func:`_descriptor_findings`)."""
    grants: List[str] = []
    unevaluated: List[str] = []
    try:
        names = set(os.listxattr(fd))  # type: ignore[attr-defined]
    except OSError as error:
        names = set()
        if error.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            unevaluated.append(f"{_ACL_UNREADABLE} ({error.strerror})")
    others = _unevaluated_acl_attributes(sorted(names))
    if others:
        unevaluated.append(
            f"it carries {', '.join(others)}, permissions clustrix does not " "evaluate"
        )
    for name in sorted(_LINUX_ACL_READERS):
        try:
            value = os.getxattr(fd, name)  # type: ignore[attr-defined]
        except OSError as error:
            if error.errno not in (errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP):
                unevaluated.append(f"{_ACL_UNREADABLE} ({error.strerror})")
            continue
        if name == "system.nfs4_acl":
            found = _nfs4_acl_findings(value, _is_private_group(st.st_gid))
        else:
            found = _posix_acl_findings(value)
        grants += found[0]
        unevaluated += found[1]
    return grants, unevaluated


def _unevaluated_acl_attributes(names: List[str]) -> List[str]:
    """The ``system.*`` attributes in ``names`` clustrix has no reader for."""
    return [n for n in names if n.startswith("system.") and n not in _LINUX_ACL_READERS]


def _statfs(fd: int, name: str) -> Any:
    """``fstatfs(fd)``'s raw ``struct statfs`` (a 4096-byte buffer), through
    the C library's function ``name``; raises ``OSError``."""
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    fstatfs = getattr(libc, name)
    fstatfs.argtypes = [ctypes.c_int, ctypes.c_void_p]
    fstatfs.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    if fstatfs(fd, buffer) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return buffer


def _linux_filesystem_problem(fd: int) -> str:
    """Why ``fd``'s filesystem (``fstatfs``'s ``f_type``, the first field,
    a C ``long``) is not one in :data:`_LINUX_EVALUATED_FILESYSTEMS`, or
    ``""``; one that cannot be identified is not either."""
    try:
        buffer = _statfs(fd, "fstatfs")
    except (OSError, AttributeError) as error:
        return f"it is on a filesystem that cannot be identified ({error})"
    magic = ctypes.c_ulong.from_buffer(buffer).value & 0xFFFFFFFF
    if magic in _LINUX_EVALUATED_FILESYSTEMS:
        return ""
    return (
        f"it is on a filesystem (type {magic:#x}) whose permissions are not "
        "only its mode bits and the ACLs clustrix reads"
    )


def _darwin_mount_problem(fd: int) -> str:
    """Why ``fd``'s mount (``fstatfs``) is not APFS or HFS+
    (:data:`_DARWIN_EVALUATED_FILESYSTEMS`), is not local, or ignores
    ownership (a removable or ``-owners off`` volume: every file appears to
    be yours), or ``""``."""
    name = "fstatfs" if platform.machine() == "arm64" else "fstatfs$INODE64"
    try:
        buffer = _statfs(fd, name)
    except (OSError, AttributeError) as error:
        return f"it is on a filesystem that cannot be identified ({error})"
    flags = int.from_bytes(buffer.raw[64:68], sys.byteorder)
    kind = buffer.raw[72:88].split(b"\0")[0].decode("ascii", "replace")
    if kind not in _DARWIN_EVALUATED_FILESYSTEMS:
        return (
            f"it is on a filesystem ({kind or 'unnamed'}) whose permissions are "
            "not only its mode bits and the ACL clustrix reads"
        )
    if not flags & _MNT_LOCAL:
        return f"it is on a filesystem ({kind}) that is not local"
    if flags & _MNT_IGNORE_OWNERSHIP:
        return f"it is on a volume ({kind}) that ignores ownership"
    return ""


_POSIX_ACL_USER_OBJ, _POSIX_ACL_USER, _POSIX_ACL_MASK = 0x01, 0x02, 0x10
_POSIX_ACL_WRITE = 0x02


def _posix_acl_findings(value: bytes) -> _Findings:
    """``system.posix_acl_access`` or ``_default`` (version 2: then ``<tag
    u16, perm u16, id u32>`` entries, little-endian): a write for anyone but
    the owner (``USER_OBJ``) or this account named, the mask aside, is a
    grant. Every complete entry is read; a bad length or version is
    unevaluated as well."""
    grants: List[str] = []
    unevaluated: List[str] = []
    if len(value) < 4 or (len(value) - 4) % 8:
        unevaluated.append(f"{_ACL_UNREADABLE} (malformed POSIX ACL)")
    elif struct.unpack("<I", value[:4])[0] != 2:
        unevaluated.append(f"{_ACL_UNREADABLE} (unknown POSIX ACL version)")
    for offset in range(4, len(value) - 7, 8):
        tag, perm, ident = struct.unpack("<HHI", value[offset : offset + 8])
        if not perm & _POSIX_ACL_WRITE or tag in (_POSIX_ACL_USER_OBJ, _POSIX_ACL_MASK):
            continue
        if tag == _POSIX_ACL_USER and ident == os.getuid():
            continue
        grants.append(
            f"a POSIX access control list entry (tag {tag:#x}, id {ident}) "
            "lets others write to it"
        )
    return grants, unevaluated


def _nfs4_acl_findings(value: bytes, private_group: bool = False) -> _Findings:
    """``system.nfs4_acl`` (XDR: a count, then ``type, flag, mask, who``
    entries, ``who`` a length-prefixed string padded to 4 bytes): an
    ``ALLOW`` (type 0) entry with a write bit (:data:`_NFS4_WRITE_MASK`)
    for anyone but ``OWNER@`` -- or ``GROUP@`` when the owning group is
    this account's private group (``private_group``), the rule the mode
    bits follow -- is a grant. Every entry up to a truncation is read; the
    truncation is unevaluated as well."""
    grants: List[str] = []
    try:
        (count,) = struct.unpack(">I", value[:4])
        offset = 4
        for _ in range(count):
            kind, _flag, mask, length = struct.unpack(
                ">IIII", value[offset : offset + 16]
            )
            offset += 16
            if len(value) < offset + length:
                raise struct.error("truncated")
            who = value[offset : offset + length].decode("utf-8", "replace")
            offset += (length + 3) // 4 * 4
            if who == "OWNER@" or (who == "GROUP@" and private_group):
                continue
            if kind == 0 and mask & _NFS4_WRITE_MASK:
                grants.append(
                    f"an NFSv4 access control list entry lets {who} write to it"
                )
    except struct.error:
        return grants, [f"{_ACL_UNREADABLE} (malformed NFSv4 ACL)"]
    return grants, []


def _shown_path(path: Any) -> str:
    """``path`` as it may be printed: escaped (``repr``) when it holds a
    character a terminal would act on rather than show."""
    text = os.fspath(path) if not isinstance(path, str) else path
    text = text if isinstance(text, str) else os.fsdecode(text)
    return text if text.isprintable() else repr(text)


def _remedy(kind: str, path: Any) -> str:
    """The command (or step) that fixes an exposure of ``kind`` on ``path``,
    which is spelled ``~/.clustrix`` for that one. No command is built from a
    path that is not printable: it is shown escaped, to be renamed."""
    if not os.fspath(path).isprintable():
        return (
            f"rename or remove {_shown_path(path)}: its name holds characters "
            "that cannot be shown safely, so no command is printed for it"
        )
    spelled = shlex.quote(os.fspath(path))
    try:
        if _same_directory(path, default_config_dir()):
            spelled = "~/.clustrix"
    except (OSError, RuntimeError, KeyError):
        pass
    if kind == _OWNER:
        return f"keep your configuration in a directory you own, not {spelled}"
    if kind == _UNEVALUATED:
        return "keep this configuration in ~/.clustrix"
    if kind == _ACL:
        command = "chmod -N" if sys.platform == "darwin" else "setfacl -b"
        return f"run: {command} {spelled}"
    return f"run: chmod go-w {spelled}"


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
    return trusted_directory_anchor(path) is not None


def _trusted_roots() -> List[Tuple[str, int, int]]:
    """``~/.clustrix`` (with its identity now, or ``-1, -1`` when it does
    not exist) and each listed directory (with the identity listed)."""
    try:
        default = default_config_dir()
    except (OSError, RuntimeError, KeyError):
        return _trusted_config_dir_entries()
    try:
        st = os.stat(default)
        identity = (st.st_dev, st.st_ino)
    except OSError:
        identity = (-1, -1)
    return [(str(default), *identity), *_trusted_config_dir_entries()]


def trusted_directory_anchor(
    path: Any, roots: Optional[_Roots] = None
) -> Optional[Anchor]:
    """The :class:`Anchor` that makes the directory ``path`` trusted
    (:func:`trusted_config_directory`), or ``None``. ``roots``: a reading of
    :func:`_trusted_roots` to judge by, read now when not given."""
    for root, dev, ino in _trusted_roots() if roots is None else roots:
        if _same_directory(path, root):
            return Anchor(root, dev, ino)
        profiles = _real_profiles_directory(root)
        if profiles is not None and _same_directory(path, profiles):
            return Anchor(root, dev, ino, profiles.name)
    return None


def _unlistable_characters(text: str) -> bool:
    """Whitespace around the path or any part of it, or a control, format or
    line-separator character anywhere in it."""
    return any(part != part.strip() for part in [text, *Path(text).parts]) or any(
        unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in text
    )


def _report_files_not_yours_alone(directory: Path, home: bool) -> None:
    """Warn about each regular file directly in ``directory`` or its real
    ``profiles/`` that is not yours alone, judged in ``directory``'s tier
    (``home``): a read refuses it until fixed."""
    places = [directory]
    profiles = _real_profiles_directory(directory)
    if profiles is not None:
        places.append(profiles)
    found = []
    for place in places:
        try:
            names = sorted(os.listdir(place))
        except OSError:
            continue
        for name in names:
            entry = place / name
            try:
                if not stat.S_ISREG(os.lstat(entry).st_mode):
                    continue
            except OSError:
                continue
            reason, kind = _not_yours_alone_at(entry, home)
            if reason:
                found.append(
                    f"{shown_key(name)} in {_shown_path(place)}: {reason}; to fix it, "
                    f"{_remedy(kind, entry)}"
                )
    if found:
        warn_about_configuration(
            f"{_shown_path(directory)} is listed, but these files in it are not yours alone "
            "and will not be read until fixed: " + "; ".join(found)
        )


def trust_config_dir(path: Any, *, remove: bool = False) -> Path:
    """Add ``path`` to (or with ``remove``, take it off) the trusted list.

    Writes only ``~/.clustrix/trusted_config_dirs.json`` (0600, in a
    directory created 0700 when absent), never anything in ``path``. Returns
    the resolved path recorded or removed. A removal matches an entry by the
    literal absolute path, the resolved path, or (when both exist) the same
    directory, and raises when nothing matches. Refuses a path with control or
    line-separator characters or surrounding whitespace, refuses to list
    ``/``, ``$HOME`` or any directory that contains ``$HOME``, and refuses a
    directory another user owns or can write to (:func:`_not_yours_alone`).
    """
    given = os.fspath(path)
    resolved = Path(os.path.realpath(given))
    for text in (given, str(resolved)):
        if _unlistable_characters(text):
            raise ValueError(
                f"{text!r} has whitespace around it or around a part of it, "
                "or a control or line-separator character"
            )
    held: Optional[os.stat_result] = None
    if not remove:
        if not resolved.is_dir():
            raise ValueError(f"{path} is not a directory")
        home = Path(os.path.realpath(Path.home()))
        if resolved == home or resolved in home.parents:
            raise ValueError(
                f"{resolved} is your home directory or contains it; list the "
                "configuration directory itself"
            )
        reason, kind, held = _judge_directory(resolved)
        if held is None:
            raise ValueError(f"{path} is not a directory")
        if reason:
            raise ValueError(
                f"{resolved} is not listed: {reason}. Every file in a "
                "listed directory is trusted as yours, so one that another "
                f"user can put there would be too. To fix it, "
                + (
                    f"{_remedy(kind, resolved)}; it cannot be listed."
                    if kind == _UNEVALUATED
                    else f"{_remedy(kind, resolved)}, then list it again."
                )
            )
        _report_files_not_yours_alone(resolved, _is_home_identity(held))
    # Every entry as written, in either format, so that --remove can take
    # off one that no longer counts; a rewrite keeps only current-format ones.
    # Rewritten only from a list that passes the check granting does: a list
    # someone else could write is never laundered into one written by you.
    try:
        raw = _trust_list_bytes()
    except _TrustListRefused as refused:
        raise ValueError(
            f"{trusted_config_dirs_path()} was not rewritten: {refused}; review "
            "or remove ~/.clustrix/trusted_config_dirs.json, then list your "
            "directories again"
        ) from None
    listed_now = [e for e in _parsed_list(raw) if _entry_path(e) is not None]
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
        # The identity judged above, not a second look at the path.
        st = held if held is not None else os.lstat(resolved)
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
    adopting one is announced, and ``read_settings()`` removes from it
    every setting only a trusted source may set, the host included.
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
        bundle = None
        try:
            # Read once: the shape test and the load see one parse, and the
            # source is the one the read was judged by.
            settings = read_settings(path, found=True, search=True)
            source = settings.origin.source
            bundle = _named_profiles(settings)
            if bundle is None:
                _load_config_locked(settings)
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
                "config <name> in a notebook, or ProfileManager().load_profile"
                "(<name>) followed by clustrix.configure(...).",
                path,
                count,
                ", ".join(names),
            )
            continue
        logger.info("Loaded clustrix configuration from %s (%s)", path, source)
        _report_files_not_read(path, candidates[index + 1 :])
        if nominal == CONFIG_SOURCE_WORKING_DIRECTORY and (
            source in UNTRUSTED_CONFIG_SOURCES
        ):
            warn_about_configuration(
                f"Using {path} because it is in the current working "
                f"directory. It may not set the host, username, port, "
                f"key_file, password settings, ssh_host_key_policy or "
                f"hf_image; set those with clustrix.configure(...) or in "
                f"{default_config_dir() / 'config.yml'} (configuration docs, "
                f"'Where settings come from')."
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


def adopt_config(config: ClusterConfig) -> None:
    """Make ``config`` the configuration of this process, whatever its files
    say. A worker of a divided loop is given its caller's this way, over the
    pipe between them: it is never written to disk."""
    global _config, _default_config_loaded
    with _DEFAULT_CONFIG_LOCK:
        _config = config
        _default_config_loaded = True
