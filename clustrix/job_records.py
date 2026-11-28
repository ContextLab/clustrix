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
  ``@cluster(reuse_results=True)``, a later stage.)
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
import sys
import sysconfig
import time
import types
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .config import get_config_dir, write_text_securely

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


def canonical_digest(obj: Any) -> str:
    """A hex SHA-256 of ``obj`` that is the same in every process."""
    return _Digester().digest(obj).hex()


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
    h = hashlib.sha256()
    files = [root] if root.is_file() else sorted(p for p in root.rglob("*"))
    for item in files:
        relative = item.relative_to(root).as_posix() if item != root else ""
        h.update(f"{relative}\0{'d' if item.is_dir() else 'f'}\0".encode())
        if item.is_file():
            with item.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    h.update(block)
    return h.hexdigest()


def target_of(config) -> Dict[str, Any]:
    """Where a job runs: the backend and the account and directory on it."""
    return {
        "cluster_type": config.cluster_type,
        "cluster_host": config.cluster_host,
        "cluster_port": config.cluster_port,
        "username": config.username,
        "remote_work_dir": config.remote_work_dir,
    }


def call_key(
    func: Any,
    args: tuple,
    kwargs: dict,
    *,
    config,
    job_config: Dict[str, Any],
    requirements: Dict[str, str],
    staged_inputs: Iterable[Any] = (),
    inputs: Iterable[Any] = (),
) -> str:
    """The SHA-256 naming this call on this target with these resources.

    ``staged_inputs`` are ``auto_stage.StagedInput`` items; each is keyed by
    its local path, its remote path (content-addressed when uploaded) and
    its size -- not by how it got there, which differs between the first
    call ("uploaded") and the next ("already uploaded"). ``inputs`` are the
    paths named in ``@cluster(inputs=[...])``, keyed by content.
    """
    document = {
        "version": KEY_VERSION,
        "python": list(sys.version_info[:2]),
        "function": canonical_digest(func),
        "args": canonical_digest(args),
        "kwargs": canonical_digest(kwargs),
        "staged": sorted(
            [str(item.local), str(item.remote), int(item.size)]
            for item in staged_inputs
        ),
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


def records_dir() -> Path:
    return get_config_dir() / "jobs"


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
    def new(cls, key: str, config) -> "JobRecord":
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
            },
        )

    @classmethod
    def load(cls, key: str) -> Optional["JobRecord"]:
        path = record_path(key)
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            logger.warning("Ignoring unreadable job record %s: %s", path, error)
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

    def staged(self, remote_dir: str, result_key: str) -> None:
        """The job directory and its key exist; nothing is submitted yet."""
        self.save(remote_dir=remote_dir, result_key=result_key, state=STAGED)

    def submitted(self, job_id: str, pid: Optional[int] = None) -> None:
        self.save(job_id=job_id, pid=pid, state=SUBMITTED)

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
