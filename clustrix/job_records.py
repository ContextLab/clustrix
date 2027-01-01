"""Call keys and job records: finding a run again after its caller is gone (#183).

Design (stage 1)
================

Today a call flows ``@cluster`` wrapper -> ``auto_stage.prepare`` (ssh/slurm)
-> ``decorator._execute_single`` -> ``ClusterExecutor.submit_job`` ->
``SchedulerManager.submit_slurm_job``/``submit_ssh_job``, which create a 0700
job directory, write a fresh per-job HMAC key into it and submit; then
``ClusterExecutor.wait_for_result`` polls, downloads ``result.pkl``, checks
its HMAC against the key held in memory and unpickles it, and
``cleanup_on_success`` removes the job directory. The key and the job id
lived only in memory, so a client that died -- a killed process, a suspended
laptop, a failed download -- left a finished result nobody could find or
verify, and the next identical call computed everything again.

**The call key** (:func:`call_key`) is an HMAC-SHA256, under a secret kept
on this machine, over a canonical digest of: the function (its code, defaults, closure, the globals and functions
it reaches, and each project module it reaches, whole), the arguments,
the content digests of the input files ``auto_stage`` staged and of every
path named in ``@cluster(inputs=[...])``, the target (backend, host, port,
user, ``remote_work_dir``), the resources that can change a result
(:data:`RESOURCE_FIELDS`), the environment (the requirements the job is
built from and the recipe's version) and the settings in
:data:`KEY_SETTINGS`.

The serialized payload itself is *not* hashed: cloudpickle output for the
same function differs between processes (measured: three runs of one script
gave three different function pickles, and a set argument pickled
differently too -- set iteration order follows ``hash(str)``, which is
salted per process). :func:`canonical_digest` instead walks the objects:
code objects by their bytecode, constants and names (not line numbers or
file names), sets by their sorted element digests, dicts in insertion
order, NumPy arrays by dtype, shape and bytes, functions by code plus the
digests of what they reference, installed modules by name, a project
module by its file's bytes and every attribute it holds now (cloudpickle
ships it so, whole), and any other object by
its ``__reduce_ex__`` state.

**The job record** is ``<config dir>/jobs/<key>.json`` (``~/.clustrix/jobs``
unless ``CLUSTRIX_CONFIG_DIR`` says otherwise), mode 0600, written with
``config.write_text_securely``. It is written *before* submission -- as soon
as the job directory and its HMAC key exist -- and updated with the
scheduler's job id once the job is submitted. It holds the backend, the
target, the job id, the remote job directory, the per-job HMAC key and the
state (``staged``, ``submitted``, ``delivered``, ``failed``, ``cancelled``).
It never leaves this machine and its content is never logged.

**On a call**, before anything is submitted:

* no record, or one whose state is ``delivered``, ``failed`` or
  ``cancelled``: submit as before. (Reusing a delivered result needs
  ``@cluster(reuse_results=True)``.)
* a ``submitted`` record: the job is adopted -- its directory, key and id
  are put back where the executor keeps a job it submitted -- and its
  status is asked. Completed: the result is downloaded and HMAC-verified
  with the recorded key, and returned without resubmitting. Still running:
  the call waits for it, as it would have. Failed, gone (no directory), or
  with no job id (the client died between the record and ``sbatch``):
  submitted again.

The record is marked ``delivered`` once the result has been verified and
loaded, and only then may ``cleanup_on_success`` remove the job directory:
a remote result is not deleted before it has been delivered.

**What the key cannot see:** anything the function reads at run time that no
argument names -- a path computed at run time, a database, the network, the
time, a cluster file named nowhere -- and the content of an input
``auto_stage`` used *in place* on the cluster (named by its path; uploaded
inputs are named by content). A run whose result was never delivered is
resumed on the strength of the key alone, so such a change is not noticed.
"""

import copyreg
import hashlib
import json
import logging
import math
import os
import re
import socket
import stat
import sys
import sysconfig
import time
import types
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from .config import (
    config_dir_is_default,
    get_config_dir,
    mirrors_local_environment,
    write_text_securely,
)

logger = logging.getLogger(__name__)

#: Bumped when anything that goes into a key changes meaning, so a record
#: written by an older clustrix is never mistaken for this call.
KEY_VERSION = 3

#: States a record moves through. Only ``submitted`` is resumed.
STAGED, SUBMITTED, DELIVERED, FAILED, CANCELLED = (
    "staged",
    "submitted",
    "delivered",
    "failed",
    "cancelled",
)

#: States in which a job is still some client's to wait for.
IN_FLIGHT = (STAGED, SUBMITTED)

#: Keys of the jobs this process submitted or took over and still waits
#: for, or may: released when a record reaches a final state, when a wait
#: times out, and when an interrupted call leaves a finished job for the
#: next call to collect.
_CLAIMED: set = set()


def current_owner() -> Dict[str, Any]:
    """This process, as a record names the client a job belongs to."""
    return {"host": socket.gethostname(), "pid": os.getpid()}


def owner_state(data: Dict[str, Any]) -> str:
    """Whether the client a recorded job belongs to may still collect it.

    * ``"gone"``: its process is not alive on this host -- or the record
      is from before owners were recorded, or names none that can be
      read. Only such a job is taken back by an identical call.
    * ``"this process"``: this process submitted or took it over and has
      not let it go.
    * ``"live"``: another process on this host, still running. (A pid
      that was reused reads as live too; the cost is a second job, never
      someone else's result or a cancelled job.)
    * ``"elsewhere"``: another host, where clustrix cannot look; only
      ``clustrix.resume(key)`` -- an explicit request -- takes such a job.
    """
    owner = data.get("owner")
    if not isinstance(owner, dict):
        return "gone"
    if owner.get("host") != socket.gethostname():
        return "elsewhere"
    pid = owner.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "gone"
    if pid == os.getpid():
        return "this process" if data.get("key") in _CLAIMED else "gone"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "live"
    return "live"


def owner_name(data: Dict[str, Any]) -> str:
    owner = data.get("owner") or {}
    return f"process {owner.get('pid')} on {owner.get('host')}"


#: The ``job_config`` entries that can change what a job computes: the
#: CPUs it is given (a thread pool's size, a reduction's order), the
#: hardware (a partition, an HF flavor) and the devices. ``memory``,
#: ``time`` and ``hf_timeout`` are left out: they decide whether a job
#: finishes, not what it returns, and a job that ran out of either has
#: failed, so the call is submitted again.
RESOURCE_FIELDS = (
    "cores",
    "partition",
    "gpus",
    "hf_flavor",
    "cuda_visible_devices",
)

#: The configuration settings in the key: each changes what the job runs
#: or the environment it runs in. The key is an HMAC (:func:`_keyed`), so
#: none of them -- ``environment_variables`` may hold secrets -- can be
#: recovered or guessed from it. ``tests/unit/test_job_records.py`` fails on a
#: ``ClusterConfig`` field that is in neither tuple.
KEY_SETTINGS = (
    "plain_environment_variables",
    "environment_variables",
    "module_loads",
    "pre_execution_commands",
    "hf_image",
    "replicate_local_environment",
    "excluded_packages",
    "cluster_packages",
    "venv_post_install_commands",
)

#: The settings left out of the key, and why: where the job runs is the
#: target (:func:`target_of`); credentials, timeouts, polling, staging
#: limits, cleanup and the widget's GPU preferences do not change what a
#: job computes; resources reach the key through ``job_config``
#: (:data:`RESOURCE_FIELDS`), which the ``default_*`` settings fill;
#: ``auto_stage`` through what it produces (``data_links``).
NOT_KEY_SETTINGS = (
    "username",
    "password",
    "key_file",
    "cluster_type",
    "cluster_host",
    "cluster_port",
    "hf_hardware",
    "hf_token",
    "hf_username",
    "hf_namespace",
    "hf_resource_group_id",
    "hf_flavor",
    "hf_job_timeout",
    "hf_allow_gpu_flavors",
    "hf_data_repo",
    "stage_inline_max_bytes",
    "stage_warn_bytes",
    "stage_max_bytes",
    "default_cores",
    "default_memory",
    "default_time",
    "default_partition",
    "default_queue",
    "remote_work_dir",
    "local_work_dir",
    "local_cache_dir",
    "auto_gpu_parallel",
    "max_parallel_jobs",
    "max_gpu_parallel_jobs",
    "job_poll_interval",
    "job_wait_timeout",
    "cleanup_on_success",
    "show_progress",
    "auto_stage",
    "auto_stage_max_bytes",
    "max_result_bytes",
    "auto_stage_on_mismatch",
    "prefer_local_parallel",
    "async_submit",
    "ssh_connect_timeout",
    "venv_setup_timeout",
    "use_env_password",
    "password_env_var",
    "cache_credentials",
    "credential_cache_ttl",
    "ssh_host_key_policy",
    "gpu_detection_enabled",
    "auto_gpu_packages",
    "cuda_version_preference",
    "gpu_memory_fraction",
    "prefer_gpu_execution",
    "gpu_requirements",
    "rapids_ecosystem",
)

#: Module attributes that say where a module came from, not what it holds.
_MODULE_BOOKKEEPING = frozenset(
    (
        "__builtins__",
        "__cached__",
        "__doc__",
        "__file__",
        "__loader__",
        "__name__",
        "__package__",
        "__path__",
        "__spec__",
    )
)

_INSTALLED_PREFIXES = tuple(
    {
        os.path.realpath(p)
        for p in (
            sysconfig.get_paths().get("stdlib"),
            sysconfig.get_paths().get("platstdlib"),
            sysconfig.get_paths().get("purelib"),
            sysconfig.get_paths().get("platlib"),
            sys.base_prefix,
        )
        if p
    }
)


def _is_installed(module: Optional[types.ModuleType]) -> bool:
    """Whether ``module`` is part of the interpreter or an installed package.

    A built-in module (no file) counts as installed; ``__main__`` and a
    project file do not.
    """
    if module is None:
        return False
    path = getattr(module, "__file__", None)
    if path is None:
        return module.__name__ != "__main__"
    return os.path.realpath(path).startswith(_INSTALLED_PREFIXES)


def _referenced_names(code: types.CodeType) -> List[str]:
    """Every global name ``code`` and the code nested in it may read."""
    names = list(code.co_names)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names.extend(_referenced_names(const))
    return names


class _Digester:
    """Canonical, process-independent digests of Python objects.

    ``seen`` maps ``id`` to the position an object was first met at, so a
    cycle (a recursive function, a self-referencing list) is named by that
    position instead of being walked for ever. An object met inside a set has
    a digest of the places it has there, for a set has no positions.
    """

    def __init__(self) -> None:
        self.seen: Dict[int, Union[int, bytes]] = {}
        self.keep: List[Any] = []  # keeps ids valid while digesting

    def digest(self, obj: Any) -> bytes:
        h = hashlib.sha256()
        for part in self._parts(obj):
            h.update(len(part).to_bytes(8, "big"))
            h.update(part)
        return h.digest()

    def _parts(self, obj: Any) -> Iterable[bytes]:
        kind = type(obj)
        yield f"{kind.__module__}.{kind.__qualname__}".encode()
        if obj is None or isinstance(obj, (bool, int, str, bytes, complex)):
            yield repr(obj).encode()
            return
        if isinstance(obj, float):
            yield (b"nan" if math.isnan(obj) else obj.hex().encode())
            return
        if isinstance(obj, types.ModuleType) and _is_installed(obj):
            # Imported by name on the cluster; its version is in the
            # environment part.
            yield obj.__name__.encode()
            return
        if isinstance(obj, types.CodeType):
            yield from self._code_parts(obj)
            return

        marker = self.seen.get(id(obj))
        if marker is not None:
            yield b"seen:" + (
                marker if isinstance(marker, bytes) else str(marker).encode()
            )
            return
        self.seen[id(obj)] = len(self.seen)
        self.keep.append(obj)

        if isinstance(obj, types.ModuleType):
            yield from self._module_parts(obj)
        elif isinstance(obj, (list, tuple)):
            yield from (self.digest(item) for item in obj)
        elif isinstance(obj, (set, frozenset)):
            # A set of classes has another order in every process. So one
            # item's digest does not depend on what the others have seen, and
            # what they share is told apart after them, in no order either.
            digests, known = [], len(self.seen)
            reached: Dict[int, List[bytes]] = {}
            for item in obj:
                digest = self.digest(item)
                digests.append(digest)
                while len(self.seen) > known:
                    which, place = self.seen.popitem()
                    if isinstance(place, int):
                        place = str(place - known).encode()
                    found = hashlib.sha256(digest + place).digest()
                    reached.setdefault(which, []).append(found)
            yield from sorted(digests)
            for which, places in reached.items():
                self.seen[which] = hashlib.sha256(b"".join(sorted(places))).digest()
            yield from sorted(
                hashlib.sha256(b"".join(sorted(places))).digest()
                for places in reached.values()
                if len(places) > 1
            )
        elif isinstance(obj, (dict, types.MappingProxyType)):
            # A mappingproxy (a dataclass field's ``metadata``) as the
            # mapping it shows; its type is already part of the digest.
            for k, v in obj.items():
                yield self.digest(k)
                yield self.digest(v)
        elif isinstance(obj, (types.FunctionType, types.LambdaType)):
            if _is_installed(sys.modules.get(obj.__module__)):
                # An installed library's function is imported by name on the
                # cluster, and its version is in the environment part.
                yield f"{obj.__module__}.{obj.__qualname__}".encode()
            else:
                yield from self._function_parts(obj)
        elif isinstance(obj, (staticmethod, classmethod)):
            yield self.digest(obj.__func__)
        elif isinstance(obj, property):
            yield from (self.digest(f) for f in (obj.fget, obj.fset, obj.fdel))
        elif isinstance(obj, types.MethodType):
            yield self.digest(obj.__func__)
            yield self.digest(obj.__self__)
        elif isinstance(obj, type):
            yield from self._class_parts(obj)
        elif kind.__module__ == "numpy" and kind.__name__ == "ndarray":
            yield str(obj.dtype).encode()
            yield repr(obj.shape).encode()
            if obj.dtype.hasobject:
                yield self.digest(obj.tolist())
            else:
                yield obj.tobytes(order="C")
        elif isinstance(obj, (types.BuiltinFunctionType, types.BuiltinMethodType)):
            yield f"{getattr(obj, '__module__', '')}.{obj.__qualname__}".encode()
            owner = getattr(obj, "__self__", None)
            if owner is not None and not isinstance(owner, types.ModuleType):
                yield self.digest(owner)
        else:
            # Whatever pickle would record for it: the reconstructor, its
            # arguments and its state, digested canonically.
            # A type registered with ``copyreg`` (``re.Pattern``: its
            # pattern and flags) is reduced as pickle reduces it.
            reducer = copyreg.dispatch_table.get(kind)
            reduced = reducer(obj) if reducer is not None else obj.__reduce_ex__(4)
            if isinstance(reduced, str):  # a global, named
                yield reduced.encode()
            else:
                yield from (self.digest(part) for part in reduced[:3])
                for extra in reduced[3:5]:
                    yield self.digest(list(extra) if extra is not None else None)

    def _code_parts(self, code: types.CodeType) -> Iterable[bytes]:
        yield code.co_code
        yield code.co_name.encode()
        yield getattr(code, "co_qualname", code.co_name).encode()
        yield repr(
            (
                code.co_argcount,
                code.co_posonlyargcount,
                code.co_kwonlyargcount,
                code.co_flags,
                code.co_names,
                code.co_varnames,
                code.co_freevars,
                code.co_cellvars,
            )
        ).encode()
        for const in code.co_consts:
            yield self.digest(const)

    def _function_parts(self, func: types.FunctionType) -> Iterable[bytes]:
        code = func.__code__
        yield self.digest(code)
        yield func.__qualname__.encode()
        yield self.digest(func.__defaults__)
        yield self.digest(func.__kwdefaults__)
        closure = func.__closure__ or ()
        for cell in closure:
            try:
                yield self.digest(cell.cell_contents)
            except ValueError:  # an empty cell
                yield b"empty-cell"
        globals_ = func.__globals__
        for name in sorted(set(_referenced_names(code))):
            if name in globals_:
                yield name.encode()
                yield self.digest(globals_[name])
            else:
                # ``import mod`` in the function body: a project module
                # loaded here is shipped with the job (``local_modules``).
                module = sys.modules.get(name)
                if isinstance(module, types.ModuleType) and not _is_installed(module):
                    yield b"imported:" + name.encode()
                    yield self.digest(module)

    def _module_parts(self, module: types.ModuleType) -> Iterable[bytes]:
        """A project module as it is shipped: by value, every attribute.

        cloudpickle embeds a project module whole -- its namespace as it is
        now, not its file -- so a value changed at run time
        (``mod.STATE = 2``) and a function in another project module it
        reaches are part of what runs. Its file's bytes are digested too.
        """
        yield module.__name__.encode()
        path = getattr(module, "__file__", None)
        if path:
            try:
                yield hashlib.sha256(Path(path).read_bytes()).digest()
            except OSError:
                yield b"no-file"
        for name, value in sorted(vars(module).items()):
            if name in _MODULE_BOOKKEEPING:
                continue
            yield name.encode()
            yield self.digest(value)

    def _class_parts(self, cls: type) -> Iterable[bytes]:
        yield f"{cls.__module__}.{cls.__qualname__}".encode()
        if not _is_installed(sys.modules.get(cls.__module__)):
            # A class this project defines travels by value: its body is
            # part of what runs.
            for name, value in vars(cls).items():
                if name in ("__dict__", "__weakref__", "__doc__"):
                    continue
                yield name.encode()
                yield self.digest(value)


class Unkeyable(Exception):
    """An object the call key cannot describe; the call runs without a record."""


def canonical_digest(obj: Any) -> str:
    """A hex SHA-256 of ``obj`` that is the same in every process.

    Raises:
        Unkeyable: when part of ``obj`` cannot be described canonically --
            its ``__reduce_ex__`` refuses, or it nests deeper than the
            recursion limit.
    """
    try:
        return _Digester().digest(obj).hex()
    except (TypeError, ValueError, AttributeError, RecursionError) as error:
        raise Unkeyable(f"{type(error).__name__}: {error}") from error


def path_digest(path: Any) -> str:
    """The SHA-256 of a file's bytes, or of a directory's names and files.

    Raises:
        FileNotFoundError: when ``path`` does not exist. A path named in
            ``@cluster(inputs=[...])`` that is missing is a caller error,
            not something to leave out of the key.
    """
    root = Path(path).expanduser()
    if not root.exists():
        raise FileNotFoundError(
            f"@cluster(inputs=[...]) names {str(path)!r}, which does not exist."
        )

    def frame(h: Any, part: bytes) -> None:
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)

    def file_digest(item: Path) -> bytes:
        inner = hashlib.sha256()
        with item.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                inner.update(block)
        return inner.digest()

    # Every name is length-framed and every file reduced to its own fixed
    # length digest first, so no two trees -- a name ending where file
    # bytes begin, say -- can feed the outer hash the same stream.
    h = hashlib.sha256()
    if root.is_file():
        frame(h, b"file")
        frame(h, file_digest(root))
        return h.hexdigest()
    frame(h, b"tree")
    frame(h, _TreeDigester(frame, file_digest, path).digest(root))
    return h.hexdigest()


#: Entries a directory named in ``inputs=[...]`` may hold, counting each
#: time a symlinked directory is walked again.
MAX_TREE_ENTRIES = 200_000
#: Seconds fingerprinting one such directory may take. The entry cap alone
#: let a slow filesystem (Windows CI took over five minutes) hold the call
#: before it was refused; past this the call runs without a key instead.
MAX_TREE_SECONDS = 10.0


class _TreeDigester:
    """A directory's digest, following symlinked directories (#183).

    The job reads through a symlinked directory, so it is followed
    (``Path.rglob`` did not, and an edit under one left the key unchanged).
    Only a directory that is one of its own ancestors -- a link back up the
    tree -- is not walked again: it is a cycle, framed with the relative
    name of the ancestor it leads to, so retargeting the link changes the
    digest. Two links to one directory side by side are each counted whole;
    a subtree with no cycle in it is digested once and reused by its
    ``(st_dev, st_ino)``, so a tree of links does not cost exponential time.
    Past :data:`MAX_TREE_ENTRIES` entries walked, or :data:`MAX_TREE_SECONDS`
    spent, :class:`Unkeyable`.
    """

    def __init__(self, frame: Any, file_digest: Any, named: Any) -> None:
        self.frame = frame
        self.file_digest = file_digest
        self.named = named
        self.ancestors: Dict[Tuple[int, int], str] = {}
        self.subtrees: Dict[Tuple[int, int], bytes] = {}
        self.files: Dict[Tuple[int, int], bytes] = {}
        self.walked = 0
        self.deadline = time.monotonic() + MAX_TREE_SECONDS

    def digest(self, root: Path) -> bytes:
        try:
            return self._directory(root, "")[0]
        except OSError as error:
            # A tree the operating system will not walk -- more symlinks in
            # one path than the kernel follows (ELOOP: 40 on Linux), an
            # unreadable directory -- cannot be fingerprinted either; the
            # call runs without a key rather than failing.
            raise Unkeyable(
                f"@cluster(inputs=[...]) names {str(self.named)!r}, which "
                f"could not be walked to fingerprint it ({error.strerror or error}"
                f" after {self.walked} entries). Name the files the function "
                "reads instead."
            ) from None

    def _directory(self, directory: Path, prefix: str) -> Tuple[bytes, bool]:
        """The directory's digest, and whether a cycle is under it."""
        info = directory.stat()
        identity = (info.st_dev, info.st_ino)
        if identity in self.ancestors:
            h = hashlib.sha256()
            self.frame(h, b"cycle")
            self.frame(h, self.ancestors[identity].encode("utf-8", "surrogateescape"))
            return h.digest(), True
        if identity in self.subtrees:
            return self.subtrees[identity], False
        self.ancestors[identity] = prefix
        h = hashlib.sha256()
        cyclic = False
        try:
            for child in sorted(directory.iterdir(), key=lambda c: c.name):
                self.walked += 1
                if self.walked > MAX_TREE_ENTRIES:
                    raise Unkeyable(
                        f"@cluster(inputs=[...]) names {str(self.named)!r}, which "
                        f"holds more than {MAX_TREE_ENTRIES} entries (counting "
                        "each way symlinked directories reach one): too large "
                        "or too linked to fingerprint. Name the files the "
                        "function reads instead."
                    )
                if time.monotonic() >= self.deadline:
                    raise Unkeyable(
                        f"@cluster(inputs=[...]) names {str(self.named)!r}, which "
                        f"took more than {MAX_TREE_SECONDS:g} s to fingerprint "
                        f"({self.walked} entries so far): too large or too "
                        "linked to fingerprint. Name the files the function "
                        "reads instead."
                    )
                name = f"{prefix}/{child.name}" if prefix else child.name
                self.frame(h, child.name.encode("utf-8", "surrogateescape"))
                if child.is_dir():
                    digest, below = self._directory(child, name)
                    cyclic = cyclic or below
                    self.frame(h, b"d")
                    self.frame(h, digest)
                elif child.is_file():
                    self.frame(h, b"f")
                    self.frame(h, self._file(child))
                else:  # a dangling link, a socket
                    self.frame(h, b"o")
        finally:
            del self.ancestors[identity]
        digest = h.digest()
        if not cyclic:
            self.subtrees[identity] = digest
        return digest, cyclic

    def _file(self, item: Path) -> bytes:
        info = item.stat()
        identity = (info.st_dev, info.st_ino)
        if identity not in self.files:
            self.files[identity] = self.file_digest(item)
        return self.files[identity]


#: A SLURM job id (an array task's is ``<job>_<task>``).
SLURM_JOB_ID = re.compile(r"[0-9]+(_[0-9]+)?")
#: The id ``SchedulerManager.submit_ssh_job`` gives a job: its directory's.
SSH_JOB_ID = re.compile(r"ssh_[0-9]+_[0-9a-f]{8}")
#: A process id.
PID = re.compile(r"[0-9]+")


def recorded_ids_problem(data: Dict[str, Any]) -> Optional[str]:
    """Why a ssh/slurm record's job id or pid cannot be trusted, if so.

    They are put on a command line -- ``scancel ID``, ``kill PID`` -- so
    a record saying ``--user=me`` must not become ``scancel --user=me``.
    """
    job_id = data.get("job_id")
    backend = data.get("backend")
    pattern = {"slurm": SLURM_JOB_ID, "ssh": SSH_JOB_ID}.get(str(backend))
    if pattern is None:
        return None
    if not isinstance(job_id, str) or not pattern.fullmatch(job_id):
        return f"{job_id!r} is not a {backend} job id"
    pid = data.get("pid")
    if backend == "ssh" and pid is not None:
        if isinstance(pid, bool) or not PID.fullmatch(str(pid)):
            return f"{pid!r} is not a process id"
    return None


def target_of(config) -> Dict[str, Any]:
    """Where a job runs: the backend and the account and directory on it.

    On HuggingFace Jobs the account is the namespace the job runs in and
    the user it is billed to (``hf_namespace``, ``hf_username``).
    """
    target = {
        "cluster_type": config.cluster_type,
        "cluster_host": config.cluster_host,
        "cluster_port": config.cluster_port,
        "username": config.username,
        "remote_work_dir": config.remote_work_dir,
    }
    if config.cluster_type == "huggingface":
        target["hf_namespace"] = getattr(config, "hf_namespace", None)
        target["hf_username"] = getattr(config, "hf_username", None)
        from .hf_jobs import resource_group_id  # it imports huggingface_hub

        # The group itself, never "auto": what that stands for can change.
        group = resource_group_id(config)
        if group:  # only then, so that earlier records keep their target
            target["hf_resource_group_id"] = group
    return target


def target_name(target: Dict[str, Any]) -> str:
    """A target's host, or for HuggingFace Jobs its namespace, for messages."""
    if target.get("cluster_type") == "huggingface":
        return f"namespace {target.get('hf_namespace') or '(the token owner)'}"
    return str(target.get("cluster_host"))


def call_key(
    func: Any,
    args: tuple,
    kwargs: dict,
    *,
    config,
    job_config: Dict[str, Any],
    requirements: Dict[str, str],
    inputs: Iterable[Any] = (),
    piece: Optional[Tuple[int, int]] = None,
) -> str:
    """The HMAC-SHA256 naming this call on this target with these resources.

    Keyed with this machine's records secret (:func:`_records_secret`), so
    a key names a call only on the machine that made it: anyone who can
    read a key or a record cannot test guesses at what went into it -- a
    command line, a module global, an environment variable.

    Raises:
        Unkeyable: as :func:`canonical_digest`, and when the records
            secret cannot be read or made.

    ``piece`` is ``(position, count)`` for one piece of a divided loop:
    two pieces whose chunks hold the same items are still two jobs.

    The input files ``auto_stage`` staged reach the key through
    ``job_config["data_links"]``: each names the remote copy, which for an
    uploaded input is its content-addressed place in the store. ``inputs``
    are the paths named in ``@cluster(inputs=[...])``, keyed by content.
    """
    document = {
        "version": KEY_VERSION,
        "piece": list(piece) if piece is not None else None,
        "python": list(sys.version_info[:2]),
        "function": canonical_digest(func),
        "args": canonical_digest(args),
        "kwargs": canonical_digest(kwargs),
        "inputs": [[str(p), path_digest(p)] for p in inputs],
        "data_links": sorted(list(pair) for pair in job_config.get("data_links", ())),
        "target": target_of(config),
        "resources": {
            name: job_config.get(name)
            for name in RESOURCE_FIELDS
            if job_config.get(name) is not None
        },
        "environment": sorted(requirements.items()),
        "environment_recipe": _environment_recipe_version(),
        "settings": _key_settings(config),
    }
    return _keyed(document)


def _keyed(document: Any) -> str:
    """The HMAC-SHA256 of ``document`` under this machine's records secret."""
    import hmac

    encoded = json.dumps(document, sort_keys=True, default=str).encode()
    if records_refused_on(os.name):
        raise Unkeyable(records_refused_on(os.name))
    try:
        secret = _records_secret()
    except OSError as error:
        raise Unkeyable(f"the records secret cannot be used: {error}") from error
    return hmac.new(secret, encoded, hashlib.sha256).hexdigest()


def _environment_recipe_version() -> str:
    from .utils import ENVIRONMENT_RECIPE_VERSION

    return ENVIRONMENT_RECIPE_VERSION


def _key_settings(config) -> Dict[str, Any]:
    """The :data:`KEY_SETTINGS` of ``config``, comparably spelled."""
    settings: Dict[str, Any] = {}
    for name in KEY_SETTINGS:
        value = getattr(config, name, None)
        if name == "environment_variables":
            value = sorted((value or {}).items())
        elif name == "excluded_packages":
            value = sorted(str(v).lower() for v in value or ())
        elif name == "cluster_packages":
            value = sorted(str(v) for v in value or ())
        elif name == "replicate_local_environment":
            value = mirrors_local_environment(config)
        elif isinstance(value, (list, tuple)):
            # In the order given: commands and lines run in that order.
            value = [str(v) for v in value]
        settings[name] = value
    return settings


def _records_secret() -> bytes:
    """This machine's 32-byte records secret, made once at mode 0600."""
    from .profile_manager import _mkdir_private

    _mkdir_private(records_dir())
    path = records_dir() / ".secret"
    if not path.exists():
        # Written whole under another name, then linked into place: a
        # process racing this one reads either no file or a whole secret,
        # and both end up with whichever was linked first.
        draft = records_dir() / f".secret.{os.getpid()}.{os.urandom(4).hex()}"
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(os.urandom(32).hex())
            os.link(draft, path)
        except FileExistsError:
            pass
        finally:
            draft.unlink()
    secret = _read_private_text(path).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", secret):
        raise PermissionError(f"{path} is not a records secret")
    return bytes.fromhex(secret)


def group_key(config, body: Any, env: Any, chunks: Any) -> Optional[str]:
    """The key every piece of one divided loop shares, or ``None``.

    Over the loop's body, the environment it was handed and the chunks,
    on this target: the same loop called again has the same group key.
    ``None`` when they cannot be described canonically (:class:`Unkeyable`);
    the pieces then keep their own records but are not grouped.
    """
    try:
        return _keyed(
            canonical_digest(
                (KEY_VERSION, "group", target_of(config), body, env, chunks)
            )
        )
    except Unkeyable:
        return None


def records_dir() -> Path:
    return get_config_dir() / "jobs"


#: Why job records are not kept on Windows, said wherever they are asked for.
NO_RECORDS_ON_WINDOWS = (
    "job records are not kept on Windows: clustrix cannot verify a file there "
    "is yours alone"
)

_refusal_logged = False


def records_refused_on(os_name: str) -> str:
    """Why no job record is kept on a platform named ``os_name``, or ``""``.

    ``os_name`` is an ``os.name`` value. A record holds the key that
    authenticates a job's result, so whoever can plant or swap one can have
    a forged result unpickled. On POSIX a record is used only if it and its
    directory are this user's alone (:func:`_read_private_text`). On
    Windows (``"nt"``) access is decided by ACLs, which ``st_mode`` and
    ``st_uid`` do not show and clustrix does not read, so that cannot be
    verified and no record is written or read there: a call still runs
    and returns its result, but cannot be resumed, reused, or looked up by
    key.
    """
    return NO_RECORDS_ON_WINDOWS if os_name == "nt" else ""


def records_refused() -> str:
    """:func:`records_refused_on` this platform, logged the first time.

    Called where a user asks for records (``reuse_results``,
    :func:`clustrix.resume`, :func:`clustrix.jobs`, ``status``, ``cancel``).
    """
    global _refusal_logged
    reason = records_refused_on(os.name)
    if reason and not _refusal_logged:
        _refusal_logged = True
        logger.warning(reason)
    return reason


def records_are_trusted(config) -> bool:
    """Whether records may be written and read for ``config`` at all.

    Not on a platform that keeps none (:func:`records_refused_on`), and
    not in a configuration directory ``CLUSTRIX_CONFIG_DIR`` redirected
    elsewhere, because a record carries a credential (the result's HMAC
    key). Where ``config`` came from needs no check: an untrusted source
    cannot set its host or anything else that aims a job, because
    ``config.read_settings`` removed those when it was read.
    """
    return not records_refused_on(os.name) and config_dir_is_default()


def _read_private_json(path: Path) -> Any:
    """Parse ``path`` if it and its directory are this user's alone."""
    return json.loads(_read_private_text(path))


def _not_private(info: os.stat_result, is_dir: bool) -> str:
    """What is wrong with a records directory or file ``info``, or ``""``.

    A directory owned by this user that nobody else can write to; a
    regular file owned by this user with no group or other permissions (a
    symlink is neither, as ``os.lstat`` reports it).
    """
    kind, right_kind, too_wide, mode = (
        (
            "a directory",
            stat.S_ISDIR(info.st_mode),
            0o022,
            "that nobody else can write to",
        )
        if is_dir
        else ("a regular file", stat.S_ISREG(info.st_mode), 0o077, "with mode 0600")
    )
    if right_kind and info.st_uid == os.getuid() and not info.st_mode & too_wide:
        return ""
    return f"must be {kind} owned by you {mode}"


def _read_private_text(path: Path) -> str:
    """``path``'s text if it and its directory are this user's alone."""
    problem = _not_private(os.lstat(path.parent), True)
    if problem:
        raise PermissionError(f"{path.parent} {problem}")
    seen = os.lstat(path)
    problem = _not_private(seen, False)
    if problem:
        raise PermissionError(f"it {problem}")
    return _read_if_unchanged(path, seen)


def _read_if_unchanged(path: Path, seen: os.stat_result) -> str:
    """``path``'s text, if what is opened is still the file ``seen`` was.

    Opened without following a symlink, then checked again on the open
    descriptor and compared by ``(st_dev, st_ino)`` with ``seen``, the
    ``os.lstat`` the checks were made on: a file swapped into place
    between the two is refused, not read.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        problem = _not_private(info, False)
        if problem:
            raise PermissionError(f"it {problem}")
        if (info.st_dev, info.st_ino) != (seen.st_dev, seen.st_ino):
            raise PermissionError("it was replaced while it was being opened")
        return handle.read().decode()


#: What ``SchedulerManager._prepare_job_dir`` names a job directory.
_JOB_DIR_NAME = re.compile(r"job_[0-9]+_[0-9a-f]{8}")


def is_generated_job_dir(remote_dir: Any, work_root: str) -> bool:
    """Whether ``remote_dir`` is a job directory clustrix makes, in ``work_root``."""
    if not isinstance(remote_dir, str):
        return False
    parent, _, name = remote_dir.rpartition("/")
    return parent == work_root.rstrip("/") and bool(_JOB_DIR_NAME.fullmatch(name))


def record_path(key: str) -> Path:
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError(f"{key!r} is not a call key")
    return records_dir() / f"{key}.json"


class JobRecord:
    """One call's record on disk, rewritten whole at every change of state."""

    def __init__(self, key: str, data: Dict[str, Any]):
        self.key = key
        self.data = data

    @classmethod
    def new(
        cls,
        key: str,
        config,
        piece: Optional[Tuple[int, int]] = None,
        group: Optional[str] = None,
    ) -> "JobRecord":
        """A record not yet on disk.

        ``piece`` and ``group`` are set for one piece of a divided loop:
        its ``(position, count)`` and the key every piece of that loop
        shares (:func:`group_key`), by which ``clustrix.status`` reports
        the loop as a whole.
        """
        return cls(
            key,
            {
                "key": key,
                "backend": config.cluster_type,
                "target": target_of(config),
                "job_id": None,
                "remote_dir": None,
                "result_key": None,
                "pid": None,
                "state": None,
                "created": time.time(),
                "submitted_at": None,
                "piece": list(piece) if piece is not None else None,
                "group": group,
                "owner": None,
            },
        )

    @classmethod
    def load(cls, key: str, config) -> Optional["JobRecord"]:
        """The record of ``key`` for ``config``'s target, if one can be trusted.

        A record hands over an HMAC key and the directory a result is read
        from, so loading one is a trust decision, made here once:

        * only from the user's own configuration directory, for a
          configuration from a trusted source (:func:`records_are_trusted`);
        * the jobs directory owned by this user and writable by nobody else;
        * the file opened without following a symlink, and then a regular
          file owned by this user with no group or other permissions;
        * a JSON object whose ``key`` is the key asked for and whose target
          is this configuration's target.

        Anything else is reported and ignored -- the call then runs as if
        there were no record -- rather than raised: a record is an
        optimisation, never a reason a call cannot run.
        """
        if not records_are_trusted(config):
            return None
        path = record_path(key)
        try:
            data = _read_private_json(path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            logger.warning("Ignoring job record %s: %s", path, error)
            return None
        if not isinstance(data, dict) or data.get("key") != key:
            logger.warning("Ignoring job record %s: it names another call", path)
            return None
        if data.get("target") != target_of(config) or data.get("backend") != getattr(
            config, "cluster_type", None
        ):
            logger.warning("Ignoring job record %s: it names another target", path)
            return None
        return cls(key, data)

    @property
    def state(self) -> Optional[str]:
        return self.data.get("state")

    def save(self, **changes: Any) -> None:
        self.data.update(changes, updated=time.time())
        if self.state not in IN_FLIGHT:
            _CLAIMED.discard(self.key)
        from .profile_manager import _mkdir_private

        _mkdir_private(records_dir())
        write_text_securely(record_path(self.key), json.dumps(self.data, indent=1))

    def staged(self, remote_dir: Optional[str], result_key: str, **extra: Any) -> None:
        """The job's key exists, and its directory (ssh/slurm; none on
        HuggingFace Jobs, whose ``extra`` names a staged payload); nothing
        is submitted yet."""
        _CLAIMED.add(self.key)
        self.save(
            remote_dir=remote_dir,
            result_key=result_key,
            state=STAGED,
            owner=current_owner(),
            **extra,
        )

    def claim(self) -> bool:
        """Make this process the job's owner; whether it still is after.

        Read back after writing, so of two processes taking over one job
        from a client that is gone, the one whose write was overwritten
        sees so and submits its own job instead. (Two writes and two reads
        interleaved within the same moment can still both succeed; a job
        whose directory the other then removes is reported as delivered
        elsewhere, not as a failure.)
        """
        _CLAIMED.add(self.key)
        self.save(owner=current_owner())
        try:
            now = _read_private_json(record_path(self.key))
        except (OSError, ValueError):
            now = None
        if not isinstance(now, dict) or now.get("owner") != current_owner():
            _CLAIMED.discard(self.key)
            return False
        return True

    def release(self) -> None:
        """This process no longer waits for the job; another call may."""
        _CLAIMED.discard(self.key)

    def submitted(self, job_id: str, pid: Optional[int] = None) -> None:
        self.save(job_id=job_id, pid=pid, state=SUBMITTED, submitted_at=time.time())

    def job_info(self) -> Dict[str, Any]:
        """What ``SchedulerManager.active_jobs`` holds for a job it submitted."""
        info = {
            "remote_dir": self.data["remote_dir"],
            "result_key": self.data["result_key"],
            "status": "submitted",
            "submit_time": self.data.get("updated") or self.data.get("created"),
        }
        if self.data.get("pid") is not None:
            info["pid"] = int(self.data["pid"])
        return info

    def __repr__(self) -> str:  # never the HMAC key
        return (
            f"JobRecord(key={self.key[:12]}..., backend={self.data.get('backend')}, "
            f"job_id={self.data.get('job_id')}, state={self.state})"
        )


def list_records() -> List[Dict[str, Any]]:
    """The job records on this machine, newest first, without their HMAC keys.

    Only records that pass the checks :meth:`JobRecord.load` makes on the
    file are listed; the target a record names is not checked here --
    :func:`clustrix.resume` checks it against the configuration in force.
    Nothing is listed from a redirected configuration directory, nor on a
    platform that keeps no records (:func:`records_refused`).
    """
    if records_refused() or not config_dir_is_default() or not records_dir().is_dir():
        return []
    listed = []
    for path in records_dir().glob("*.json"):
        try:
            data = _read_private_json(path)
        except (OSError, ValueError) as error:
            logger.warning("Ignoring job record %s: %s", path, error)
            continue
        if not isinstance(data, dict) or data.get("key") != path.stem:
            continue
        listed.append({k: v for k, v in data.items() if k != "result_key"})
    return sorted(listed, key=lambda d: d.get("updated") or 0, reverse=True)
