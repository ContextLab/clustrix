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

**The call key** (:func:`call_key`) is a SHA-256 over a canonical digest
of: the function (its code, defaults, closure and the globals and functions
it reaches), the arguments, the content digests of the input files
``auto_stage`` staged and of every path named in ``@cluster(inputs=[...])``,
the target (backend, host, port, user, ``remote_work_dir``), the resources
(cores, memory, time, partition, GPUs, HF flavor and timeout, assigned
devices) and the environment (the requirements the job is built from).

The serialized payload itself is *not* hashed: cloudpickle output for the
same function differs between processes (measured: three runs of one script
gave three different function pickles, and a set argument pickled
differently too -- set iteration order follows ``hash(str)``, which is
salted per process). :func:`canonical_digest` instead walks the objects:
code objects by their bytecode, constants and names (not line numbers or
file names), sets by their sorted element digests, dicts in insertion
order, NumPy arrays by dtype, shape and bytes, functions by code plus the
digests of what they reference, modules by name (and, for a module outside
the interpreter's installation, its file's bytes), and any other object by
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

import hashlib
import json
import logging
import math
import os
import re
import stat
import sys
import sysconfig
import time
import types
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .config import (
    config_dir_is_default,
    config_source_is_trusted,
    get_config_dir,
    write_text_securely,
)

logger = logging.getLogger(__name__)

#: Bumped when anything that goes into a key changes meaning, so a record
#: written by an older clustrix is never mistaken for this call.
KEY_VERSION = 1

#: States a record moves through. Only ``submitted`` is resumed.
STAGED, SUBMITTED, DELIVERED, FAILED, CANCELLED = (
    "staged",
    "submitted",
    "delivered",
    "failed",
    "cancelled",
)

#: The ``job_config`` entries that say what the job is given to run on.
RESOURCE_FIELDS = (
    "cores",
    "memory",
    "time",
    "partition",
    "gpus",
    "hf_flavor",
    "hf_timeout",
    "cuda_visible_devices",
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


def _module_digest(module: types.ModuleType) -> bytes:
    """A module by name; a project module's file by its bytes as well."""
    parts = [b"module", module.__name__.encode()]
    path = getattr(module, "__file__", None)
    if path and not _is_installed(module):
        try:
            parts.append(hashlib.sha256(Path(path).read_bytes()).digest())
        except OSError:
            pass
    return hashlib.sha256(b"\0".join(parts)).digest()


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
    position instead of being walked for ever.
    """

    def __init__(self) -> None:
        self.seen: Dict[int, int] = {}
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
        if isinstance(obj, types.ModuleType):
            yield _module_digest(obj)
            return
        if isinstance(obj, types.CodeType):
            yield from self._code_parts(obj)
            return

        marker = self.seen.get(id(obj))
        if marker is not None:
            yield f"seen:{marker}".encode()
            return
        self.seen[id(obj)] = len(self.seen)
        self.keep.append(obj)

        if isinstance(obj, (list, tuple)):
            yield from (self.digest(item) for item in obj)
        elif isinstance(obj, (set, frozenset)):
            yield from sorted(self.digest(item) for item in obj)
        elif isinstance(obj, dict):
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
            reduced = obj.__reduce_ex__(4)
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
    for name, kind, item in _tree_entries(root):
        frame(h, name.encode("utf-8", "surrogateescape"))
        frame(h, kind)
        if kind == b"f":
            frame(h, file_digest(item))
    return h.hexdigest()


def _tree_entries(root: Path) -> List[Tuple[str, bytes, Path]]:
    """Every entry under ``root`` as ``(relative name, kind, path)``, sorted.

    A symlinked directory is followed, as the job would read through it
    (``Path.rglob`` did not, so editing a file under one left the key
    unchanged). A directory met again -- a link back up the tree -- is
    named as a cycle (kind ``c``) instead of walked for ever. Kinds: ``f``
    file, ``d`` directory, ``o`` anything else (a dangling link, a socket).
    """
    entries: List[Tuple[str, bytes, Path]] = []
    seen = set()

    def walk(directory: Path, prefix: str) -> None:
        info = directory.stat()
        if (info.st_dev, info.st_ino) in seen:
            entries.append((prefix, b"c", directory))
            return
        seen.add((info.st_dev, info.st_ino))
        if prefix:
            entries.append((prefix, b"d", directory))
        for child in sorted(directory.iterdir(), key=lambda c: c.name):
            name = f"{prefix}/{child.name}" if prefix else child.name
            if child.is_dir():
                walk(child, name)
            elif child.is_file():
                entries.append((name, b"f", child))
            else:
                entries.append((name, b"o", child))

    walk(root, "")
    return sorted(entries, key=lambda entry: entry[0])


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
    """The SHA-256 naming this call on this target with these resources.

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
        "replicate_local_environment": bool(
            getattr(config, "replicate_local_environment", True)
        ),
    }
    encoded = json.dumps(document, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def group_key(config, body: Any, env: Any, chunks: Any) -> Optional[str]:
    """The key every piece of one divided loop shares, or ``None``.

    Over the loop's body, the environment it was handed and the chunks,
    on this target: the same loop called again has the same group key.
    ``None`` when they cannot be described canonically (:class:`Unkeyable`);
    the pieces then keep their own records but are not grouped.
    """
    try:
        return canonical_digest(
            (KEY_VERSION, "group", target_of(config), body, env, chunks)
        )
    except Unkeyable:
        return None


def records_dir() -> Path:
    return get_config_dir() / "jobs"


def records_are_trusted(config) -> bool:
    """Whether records may be written and read for ``config`` at all.

    Not in a configuration directory ``CLUSTRIX_CONFIG_DIR`` redirected
    elsewhere, and not for a configuration from an untrusted source: the
    same lines ``config_source_is_trusted`` draws for credentials, because
    a record carries one (the result's HMAC key).
    """
    return config_dir_is_default() and config_source_is_trusted(config)


def _read_private_json(path: Path) -> Any:
    """Parse ``path`` if it and its directory are this user's alone."""
    uid = os.getuid()
    folder = os.lstat(path.parent)
    if (
        not stat.S_ISDIR(folder.st_mode)
        or folder.st_uid != uid
        or folder.st_mode & 0o022
    ):
        raise PermissionError(
            f"{path.parent} must be a directory owned by you that nobody else "
            "can write to"
        )
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
            raise PermissionError(
                "it must be a regular file owned by you with mode 0600"
            )
        return json.loads(handle.read().decode())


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
        from .profile_manager import _mkdir_private

        _mkdir_private(records_dir())
        write_text_securely(record_path(self.key), json.dumps(self.data, indent=1))

    def staged(self, remote_dir: Optional[str], result_key: str, **extra: Any) -> None:
        """The job's key exists, and its directory (ssh/slurm; none on
        HuggingFace Jobs, whose ``extra`` names a staged payload); nothing
        is submitted yet."""
        self.save(remote_dir=remote_dir, result_key=result_key, state=STAGED, **extra)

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
    Nothing is listed from a redirected configuration directory.
    """
    if not config_dir_is_default() or not records_dir().is_dir():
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
