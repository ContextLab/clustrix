import collections
import hashlib
import hmac
import logging
import contextlib
import copyreg
import multiprocessing.context
import os
import posixpath
import re
import shlex
import socket
import threading
import time
import sys
import pickle
import pickletools
import inspect
import dis
import importlib
import importlib.util
import io
import json
import functools
import types
import itertools
import operator
import subprocess
from importlib import metadata as importlib_metadata
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
import dill  # type: ignore
import paramiko
import cloudpickle  # type: ignore

from .config import ClusterConfig, get_config, mirrors_local_environment

logger = logging.getLogger(__name__)


class EnvironmentBuildError(RuntimeError):
    """The job's Python environment could not be built on the cluster."""


class EnvironmentBuildTimeout(TimeoutError):
    """The environment build outlasted ``venv_setup_timeout`` and was stopped."""


class EnvironmentBuildConnectionLost(ConnectionError):
    """The connection ended while the environment was being built."""


class PayloadAuthenticationError(RuntimeError):
    """A file fetched from a job directory did not verify against its key.

    Distinct from every other RuntimeError in the collection paths because it
    must never be swallowed by a broad ``except Exception``: the whole point
    of the check is that the caller is told, loudly, that something it was
    about to unpickle is not what the job wrote.
    """


class ResultTooLargeError(RuntimeError):
    """A job's result is larger than ``max_result_bytes`` allows (#126).

    A result is read whole into memory to be verified and unpickled, so the
    bound is checked before the bytes are fetched where the size is known,
    and while they are read everywhere.
    """

    def __init__(
        self,
        what: str,
        size: Optional[int],
        limit: int,
        remote_dir: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.size = size
        self.limit = limit
        self.remote_dir = remote_dir
        self.key = key
        amount = "more than" if size is None else f"{size:,} bytes, more than"
        message = (
            f"{what} is {amount} max_result_bytes={limit:,} allows, so it was "
            "not read: a result is held whole in memory to be verified and "
            "unpickled. Return less (write large output to a file on the "
            "cluster and return its path), or raise the limit with "
            "configure(max_result_bytes=...)."
        )
        if remote_dir:
            message += f" The result is kept on the cluster in {remote_dir}."
        if key:
            message += (
                " To collect it without running the job again, raise the "
                f"limit and call clustrix.resume({key!r})."
            )
        super().__init__(message)

    def for_job(
        self, what: str, remote_dir: Optional[str], key: Optional[str]
    ) -> "ResultTooLargeError":
        """The same refusal, naming the job's directory and record key."""
        return ResultTooLargeError(what, self.size, self.limit, remote_dir, key)


def _resolve_local_class(dill_create_type: Callable) -> Callable:
    """Wrap dill's class constructor so it prefers a class this process has.

    See :func:`loads_remote_payload`.
    """

    def create_or_reuse(typeobj: Any, *args: Any) -> Any:
        if len(args) == 3 and isinstance(args[2], dict):
            module = sys.modules.get(str(args[2].get("__module__")))
            found: Any = module
            for part in str(args[2].get("__qualname__") or args[0]).split("."):
                found = getattr(found, part, None)
            if module is not None and isinstance(found, type):
                return found
        return dill_create_type(typeobj, *args)

    return create_or_reuse


class _LocalClassUnpickler(dill.Unpickler):
    """dill's unpickler, resolving by-value classes to the caller's own."""

    def find_class(self, module: str, name: str) -> Any:
        found = super().find_class(module, name)
        if (module, name) == ("dill._dill", "_create_type"):
            return _resolve_local_class(found)
        return found


def loads_remote_payload(payload: bytes) -> Any:
    """Deserialize a result or an error report written by a worker.

    The worker has none of the user's project on disk, so a class from the
    user's script or from a project-local module reaches it by value, and it
    comes back by value too: dill rebuilds it here as a brand-new class with
    the same name. A returned instance then failed ``isinstance`` against the
    class that defined it, and -- worse -- an exception raised remotely was
    not caught by ``except TheUsersError`` in the code that submitted it.
    (dill repairs this for the single top-level object when its class lives
    in ``__main__``, and for nothing else.)

    A class the worker sends by value that this process already has, under
    the same module and qualified name, *is* this process's class: it is
    where the worker's copy came from. Anything else is built as sent.

    Only ever call this on bytes that have passed ``verify_signed_payload``:
    unpickling executes code.
    """
    return _LocalClassUnpickler(io.BytesIO(payload)).load()


def verify_signed_payload(
    payload: bytes, tag: Optional[str], key: Optional[str], what: str
) -> None:
    """Refuse ``payload`` unless its HMAC matches the per-job key.

    The one implementation behind every check in clustrix. ``result.pkl`` and
    ``error.pkl`` are both deserialized with dill, and dill.loads executes
    code, so both have to clear the same bar -- a job that merely *fails* must
    not be a cheaper way onto the submitting machine than a job that succeeds.

    Args:
        payload: The exact bytes that would be handed to the deserializer.
        tag: The hex digest that came back with them, if any.
        key: The per-job signing key recorded at submission, if any.
        what: Human-readable identification used in the error messages.

    Raises:
        PayloadAuthenticationError: if the key is missing, the tag is missing,
            or the tag does not match. Every one of those is a refusal: an
            unverifiable payload is indistinguishable from a forged one.
    """
    if not key:
        raise PayloadAuthenticationError(
            f"No result-signing key is recorded for {what}, so what it "
            "produced cannot be authenticated. Refusing to deserialize it: "
            "loading a pickle executes code. Re-run the job from this "
            "process, which records a key at submission."
        )

    tag = (tag or "").strip()
    if not tag:
        raise PayloadAuthenticationError(
            f"{what} produced a payload with no signature. Refusing to "
            "deserialize it: loading a pickle executes code, and an unsigned "
            "payload cannot be told apart from a file someone else wrote "
            "into the job directory."
        )

    expected = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
    # Compared as bytes: the tag is whatever the remote file held, and
    # ``compare_digest`` raises TypeError on a str with a non-ASCII
    # character, so a forged tag escaped as the wrong exception (#126).
    if not hmac.compare_digest(tag.encode("utf-8", "replace"), expected.encode()):
        raise PayloadAuthenticationError(
            f"{what} payload failed its integrity check. Refusing to " "deserialize it."
        )


#: Characters a value may contain if it is going to be pasted into a generated
#: job script *without* quoting -- scheduler directives and ``module load``
#: lines, which stop meaning what they mean the moment quotes appear in them.
#: Anything outside this set is shell (or directive) syntax, so it is refused
#: rather than mangled.
_SHELL_SAFE_FRAGMENT = re.compile(r"[A-Za-z0-9._:/=+,@%-]+")

#: A POSIX shell variable name. ``export`` needs the name unquoted, so the
#: name itself can only be validated.
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: Names bash reserves: read-only (assigning one is an error the rest of the
#: script runs past), or ones that change how the job script itself is run
#: (``BASH_ENV``, ``IFS``, ``PS4``, the ``BASH_*`` family by prefix).
_RESERVED_SHELL_NAMES = frozenset(
    {
        "UID",
        "EUID",
        "PPID",
        "GROUPS",
        "SHELLOPTS",
        "BASHOPTS",
        "BASHPID",
        "IFS",
        "ENV",
        "PS4",
        # Set by the shell to the last argument of every command, so a
        # value exported under it never reaches the job.
        "_",
    }
)


def validate_shell_fragment(config_key: str, value: Any) -> str:
    """Refuse a config value that cannot be safely pasted in unquoted.

    Used only where quoting would break the feature: a ``module load`` line,
    a ``#SBATCH`` directive body, the name in ``export
    NAME=...``. Everywhere else the value is quoted with ``shlex.quote``
    instead, which needs no allowlist.

    Args:
        config_key: The configuration field being checked, named in the error
            so the user knows which setting to fix.
        value: The value itself.

    Returns:
        The value as a string, when it is safe.

    Raises:
        ValueError: naming ``config_key`` and the offending value.
    """
    text = str(value)
    # ``fullmatch``, not ``match``. ``$`` matches before a trailing newline, so
    # ``re.match`` accepted ``"/scratch/work\n"`` -- which splits the
    # ``#SBATCH --output=`` line it is pasted into, after which SLURM ignores
    # every directive below it and the job runs with the wrong resources.
    if not _SHELL_SAFE_FRAGMENT.fullmatch(text):
        raise ValueError(
            f"clustrix config {config_key}={text!r} cannot be used: it is "
            "written into a generated job script at a place that must stay "
            "unquoted (a scheduler directive or a module-load line), so a "
            "shell metacharacter there would run as a command. Allowed "
            "characters are letters, digits and . _ : / = + , @ % -"
        )
    return text


def validate_env_var_name(name: str) -> str:
    """Refuse an environment variable name that is not a shell identifier.

    ``export FOO=bar; touch /tmp/pwn=1`` is a valid dict key and an injection.
    The value beside it is quoted, but the name cannot be.
    """
    # ``fullmatch`` for the same reason as ``validate_shell_fragment``: with
    # ``match``, ``"FOO\n"`` passed and carried a newline into ``export``.
    if not _ENV_VAR_NAME.fullmatch(str(name)):
        raise ValueError(
            f"clustrix config environment_variables has an invalid name "
            f"{name!r}. A shell variable name must start with a letter or "
            "underscore and contain only letters, digits and underscores."
        )
    if str(name) in _RESERVED_SHELL_NAMES or str(name).startswith("BASH_"):
        raise ValueError(
            f"clustrix config environment_variables names {name!r}, which bash "
            "reserves: it is read-only, the shell overwrites it, or it changes "
            "how the job script itself runs. Choose another name."
        )
    return str(name)


def make_portable_function(source: str, name: str) -> Callable:
    """Build a function that can be shipped to a worker without clustrix.

    dill pickles a function belonging to an importable module BY REFERENCE --
    a few dozen bytes that merely name the module -- so the worker has to
    import that module to load it. That is fine for the user's own code, which
    lives in ``__main__``, but it is fatal for helper functions clustrix ships
    itself: a bare container has no clustrix, and the job dies with
    ``ModuleNotFoundError: No module named 'clustrix'`` before it runs a line.

    Compiling the source into a fresh namespace gives the function
    ``__module__ = None`` and no reference to anything importable, so dill
    serializes it by value and the worker needs nothing installed.

    Args:
        source: Source of a single top-level function.
        name: The function's name within that source.

    Returns:
        The compiled function, safe to serialize for a bare worker.
    """
    namespace: Dict[str, Any] = {}
    # bandit B102: source is clustrix's own constant (_TEST_JOB_SOURCE).
    exec(source, namespace)  # nosec B102
    return namespace[name]


#: The parts of clustrix that are the user's *data* rather than the machinery
#: running the job. A ``DataPackage`` is an argument: the function calls its
#: methods on the worker, where clustrix is not installed, so its class has
#: to be embedded like any class from the user's own project. Without this a
#: declared data package failed on every ssh and slurm job with
#: ``ModuleNotFoundError: No module named 'clustrix'``.
_CLUSTRIX_MODULES_SENT_WITH_JOBS = frozenset({"clustrix.staging"})


#: ``ModuleType``'s own ``__dict__`` slot. Reading it runs none of the
#: module's code, which an attribute lookup can: ``torch.classes.<name>`` is
#: a module whose ``__getattr__`` raises RuntimeError for ``__file__``.
_MODULE_DICT = vars(types.ModuleType)["__dict__"]


def _module_namespace(module: Any) -> Dict[str, Any]:
    """What ``module`` holds, read without running any of its code: a real
    module's ``__dict__``, or -- for whatever else ``sys.modules`` or a
    namespace holds in a module's place -- its attributes as far as a
    lookup that raises nothing gives them."""
    if issubclass(type(module), types.ModuleType):
        namespace = _MODULE_DICT.__get__(module)
        return namespace if isinstance(namespace, dict) else {}
    try:
        namespace = vars(module)
    except Exception:
        # Not a module, and it gives no plain ``__dict__`` (``vars`` ran its
        # own lookup and that raised): it holds nothing the walk can name,
        # so it is neither a project module nor a source of one.
        return {}
    return namespace if isinstance(namespace, dict) else {}


def _is_local_module(module: Any) -> bool:
    """True when `module` lives in the user's project rather than an install.

    Anything under the standard library or a site-packages directory is
    installed on the worker too, because the execution environment mirrors the
    local one. Anything else -- a sibling file, a package in the working tree --
    exists only on this machine and has to travel with the function.

    A PEP 420 namespace package has no ``__file__`` at all; its location is in
    ``__path__``. Reading only ``__file__`` classified every namespace package
    as installed, so ``nspkg`` was left out of the payload and its children
    were never even looked at -- the worker died on ``import nspkg``.
    """
    namespace = _module_namespace(module)
    name = namespace.get("__name__")
    if not isinstance(name, str):
        name = ""
    if name in _CLUSTRIX_MODULES_SENT_WITH_JOBS:
        return True
    path = namespace.get("__file__")
    if not isinstance(path, str):
        path = None
    if not path:
        try:
            entries = [e for e in namespace.get("__path__") or [] if isinstance(e, str)]
        except TypeError:
            entries = []  # a __path__ that is not a list of directories
        path = entries[0] if entries else None
    # __main__ is already serialized by value. clustrix is the machinery
    # running the job, not part of the user's function; embedding a checkout of
    # it would bloat every payload for nothing.
    if (
        not path
        or name == "__main__"
        or name == "clustrix"
        or name.startswith("clustrix.")
    ):
        return False
    # Asked of the same few files for every object a walk meets.
    resolved = _real_path(path) if os.path.isabs(path) else os.path.realpath(path)
    return not _is_installed_path(resolved)


_real_path = functools.lru_cache(maxsize=None)(os.path.realpath)


def _installed_roots() -> tuple:
    """Directories whose contents are installed rather than project-local."""
    import site
    import sysconfig

    roots = set()
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        path = sysconfig.get_paths().get(key)
        if path:
            roots.add(os.path.realpath(path) + os.sep)
    try:
        for path in site.getsitepackages():
            roots.add(os.path.realpath(path) + os.sep)
    except AttributeError:  # virtualenvs without getsitepackages
        pass
    user_site = getattr(site, "getusersitepackages", None)
    if user_site:
        roots.add(os.path.realpath(user_site()) + os.sep)
    return tuple(sorted(roots))


_INSTALLED_ROOTS = _installed_roots()

#: Code under a directory with one of these names was installed, not
#: written here, whatever directory the installation happens to be under
#: (a virtual environment inside the project, ``~/.local/lib``).
INSTALLED_CODE_DIRECTORIES = frozenset({"site-packages", "dist-packages"})


def _is_installed_path(resolved: str) -> bool:
    """True when the real path ``resolved`` belongs to an installed package.

    ``_INSTALLED_ROOTS`` are this interpreter's own directories. Another one
    can join ``sys.path`` at any time: davos installs what a notebook smuggles
    into an environment of its own.
    """
    return resolved.startswith(_INSTALLED_ROOTS) or not (
        INSTALLED_CODE_DIRECTORIES.isdisjoint(resolved.split(os.sep))
    )


#: Hard ceiling on the object graph walked when looking for project-local
#: modules. This is a memory backstop, not a work budget: the walk either
#: finishes or the submission is refused. A walk that stopped early and let
#: submission continue shipped a payload the worker could not load, announced
#: only by a log line the user never saw.
_MAX_WALK_NODES = 2_000_000

#: Values that can never carry a module reference, so never worth enqueueing.
_SCALAR_TYPES = (bool, int, float, complex, str, bytes, bytearray, type(None))

#: Builtin containers walked through rather than followed by type. Any other
#: container -- including a project-local subclass of one of these -- must have
#: its class embedded, or the worker cannot rebuild the instance.
_BUILTIN_CONTAINERS = (tuple, list, set, frozenset, dict)


class WalkTooLargeError(RuntimeError):
    """The argument graph was too large to check for project-local modules."""


def _is_scalar(value: Any) -> bool:
    return type(value) in _SCALAR_TYPES


_IS_SCALAR_TYPE = frozenset(_SCALAR_TYPES).__contains__


def _non_scalars(values: Iterable[Any]) -> Iterator[Any]:
    """The items of a builtin container that are not scalars, filtered in C.

    ``values`` is iterated twice, so it must be a container, not an
    iterator. A generator with ``if not _is_scalar(v)`` ran one Python frame
    per element: under a tracer such as coverage that is a traced call per
    element, and a million-element list took 3.6 times as long as a plain
    loop over it on GitHub's Windows runners. ``compress`` over ``map`` runs
    no Python code per element at all.
    """
    return itertools.compress(
        values, map(operator.not_, map(_IS_SCALAR_TYPE, map(type, values)))
    )


#: ``type``'s own slots for a class's namespace, MRO, name and module.
#: Reading a class's attributes through them runs no metaclass code, which
#: ``getattr(cls, ...)`` does (a metaclass ``__getattribute__``).
_TYPE_DICT = vars(type)["__dict__"]
_TYPE_MRO = vars(type)["__mro__"]
_TYPE_NAME = vars(type)["__name__"]
_TYPE_MODULE = vars(type)["__module__"]


def _class_namespace(cls: type) -> Mapping[str, Any]:
    """``vars(cls)``, read without running its metaclass's code."""
    return _TYPE_DICT.__get__(cls)


def _class_mro(cls: type) -> Tuple[type, ...]:
    """``cls.__mro__``, read without running its metaclass's code."""
    return _TYPE_MRO.__get__(cls)


def _class_module(cls: type) -> Optional[str]:
    """``cls.__module__``, read without running its metaclass's code, or
    None when the class keeps none that is a string."""
    try:
        name = _TYPE_MODULE.__get__(cls)
    except AttributeError:
        return None  # a heap type whose namespace holds no __module__
    return name if type(name) is str else None


_TYPE_QUALNAME = vars(type)["__qualname__"]


def _class_qualname(cls: type) -> str:
    """``cls.__qualname__``, read without running its metaclass's code."""
    name = _TYPE_QUALNAME.__get__(cls)
    return name if type(name) is str else "?"


def _stored_slot_name(slot: str, cls: type) -> str:
    """The name ``__slots__`` entry ``slot`` is stored under in ``cls``: a
    private one (``__x``) is mangled to ``_Cls__x``, as for any attribute."""
    if slot.startswith("__") and not slot.endswith("__"):
        stripped = _TYPE_NAME.__get__(cls).lstrip("_")
        if stripped:
            return f"_{stripped}{slot}"
    return slot


def _attribute_values(current: Any) -> List[Any]:
    """Values held on an instance, through ``__dict__`` and through ``__slots__``.

    An object's attributes are the commonest way a project-local class reaches
    the payload -- a config or wrapper object holding a project-local instance.
    Following only ``type(current)`` missed every one of them, and the worker
    failed on ``import`` of a package the user never passed directly.

    Both are read through the descriptors Python stores them with -- the
    ``__dict__`` slot of the first class that has one, each slot's member
    descriptor -- so no ``__getattribute__``, ``__getattr__`` or property of
    the user's runs. One that raised something other than AttributeError
    stopped the job from being sent; a property over a slot was read instead
    of the slot.
    """
    values: List[Any] = []
    kind = type(current)
    mro = _class_mro(kind)
    for klass in mro:
        descriptor = _class_namespace(klass).get("__dict__")
        if type(descriptor) is types.GetSetDescriptorType:
            instance_dict = descriptor.__get__(current, kind)
            if type(instance_dict) is dict:
                values.extend(instance_dict.values())
            break
    for klass in mro:
        namespace = _class_namespace(klass)
        slots: Any = namespace.get("__slots__")
        if type(slots) is str:
            slots = (slots,)
        if type(slots) not in (tuple, list, dict):
            continue  # none, or an iterator the class statement used up
        for slot in slots:
            if type(slot) is not str:
                continue
            member = namespace.get(_stored_slot_name(slot, klass))
            if type(member) is not types.MemberDescriptorType:
                continue
            try:
                values.append(member.__get__(current, kind))
            except AttributeError:
                pass  # a slot that was never assigned holds nothing
    return values


def _walk_referenced_modules(obj: Any) -> Dict[str, Any]:
    """The project-local modules `obj` reaches, by name.

    A function that calls `mypkg.helpers.clean` serializes that call by
    *reference* -- dill and cloudpickle both store importable objects as
    "import mypkg.helpers; get clean" -- and the worker, which has no mypkg,
    fails with ModuleNotFoundError. Naming those modules lets cloudpickle embed
    them instead. Parent packages come along because `mypkg.helpers` cannot be
    rebuilt without `mypkg`.

    Everything in a function's globals is followed, used or not: embedding a
    module that turns out not to be needed changes nothing, because only what
    the payload refers to is written into it.

    Raises:
        WalkTooLargeError: if the graph exceeds ``_MAX_WALK_NODES``. Truncating
            silently is what shipped unloadable payloads.
    """
    found: Dict[str, Any] = {}
    seen: set = set()
    queue = [obj]
    budget = _MAX_WALK_NODES

    while queue:
        current = queue.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))

        budget -= 1
        if budget < 0:
            raise WalkTooLargeError(
                f"Gave up checking the arguments for project-local code after "
                f"{_MAX_WALK_NODES} objects. clustrix cannot tell whether this "
                "payload needs modules that do not exist on the cluster, and "
                "will not submit a job that may fail on import. Pass the bulk "
                "of this data through a file on shared storage instead of as "
                "an argument."
            )

        # Only functions carry a real __globals__ dict. Reading the attribute
        # off a class yields the member descriptor from `types.FunctionType`,
        # which is not a mapping.
        # Every decision is made on ``type(current)``: ``isinstance`` and the
        # ``inspect.is*`` tests fall back to ``current.__class__``, which runs
        # the object's own ``__getattribute__``.
        kind = type(current)
        namespace = None
        if kind is types.FunctionType:
            namespace = current.__globals__
            # Names bound in an enclosing scope live in closure cells, not in
            # globals. `from mypkg.util import helper` inside a function makes
            # `helper` a cell, and a walk of globals alone never sees it.
            for cell in current.__closure__ or ():
                try:
                    queue.append(cell.cell_contents)
                except ValueError:
                    pass  # an empty cell in a recursive definition
        elif issubclass(kind, types.ModuleType):
            namespace = _module_namespace(current)
        elif issubclass(kind, type):
            namespace = dict(_class_namespace(current))

        module_name: Any = None
        if issubclass(kind, types.ModuleType):
            module_name = _module_namespace(current).get("__name__")
        elif kind is types.FunctionType:
            module_name = current.__module__
        elif issubclass(kind, type):
            module_name = _class_module(current)
        elif kind not in _BUILTIN_CONTAINERS:
            # An argument is usually an instance, not a class. Its class is
            # what has to travel, so follow the type. `isinstance` was wrong
            # here: a project-local class subclassing dict, list or tuple is a
            # container AND needs embedding, and testing isinstance skipped it.
            # For a local NamedTuple that failure was silent -- the instance
            # arrived as a plain tuple-alike with none of its methods.
            module_name = _class_module(kind)
            queue.append(kind)
            queue.extend(v for v in _attribute_values(current) if not _is_scalar(v))
            if issubclass(kind, functools.partial):
                # partial keeps its target in a slot of the C type, invisible
                # to both __dict__ and __mro__ __slots__.
                queue.append(current.func)
                queue.extend(v for v in current.args if not _is_scalar(v))
                queue.extend(
                    v for v in (current.keywords or {}).values() if not _is_scalar(v)
                )
            elif kind is types.MethodType:
                queue.append(current.__func__)
                queue.append(current.__self__)

        if type(module_name) is str and module_name:
            module = sys.modules.get(module_name)
            if module is not None:
                if _is_local_module(module):
                    # Register the whole chain: mypkg.helpers needs mypkg.
                    parts = module_name.split(".")
                    for depth in range(1, len(parts) + 1):
                        name = ".".join(parts[:depth])
                        parent = sys.modules.get(name)
                        if (
                            parent is not None
                            and name not in found
                            and _is_local_module(parent)
                        ):
                            found[name] = parent
                    if namespace is None:
                        namespace = _module_namespace(module)

        # Arguments arrive wrapped in the args tuple and kwargs dict, so the
        # instances that matter are one or more containers deep. Scalars are
        # never enqueued: a million-element list of ints would otherwise cost a
        # million entries in `seen`, on every submission, for nothing.
        # A subclass is read through its base type's own iteration, so an
        # ``__iter__`` of the user's does not run here.
        for base in (tuple, list, set, frozenset):
            if issubclass(kind, base):
                held = (
                    current if kind is base else list(vars(base)["__iter__"](current))
                )
                queue.extend(_non_scalars(held))
                break
        else:
            if issubclass(kind, dict):
                queue.extend(_non_scalars(list(dict.keys(current))))
                queue.extend(_non_scalars(list(dict.values(current))))

        if namespace:
            for value in list(namespace.values()):
                value_kind = type(value)
                if value_kind is types.FunctionType or issubclass(value_kind, type):
                    queue.append(value)
                elif issubclass(value_kind, types.ModuleType) and _is_local_module(
                    value
                ):
                    queue.append(value)

    return found


def _body_imports(obj: Any) -> Set[str]:
    """Modules imported by ``import`` statements inside the code ``obj`` runs.

    ``import x`` written in a function body binds nothing in globals or in a
    closure, so the only trace of it is the import instruction in the code
    object. This follows the code that actually travels by value -- the
    function, what its body names, what those name -- and reads those
    instructions. Unlike ``_walk_referenced_modules`` it does not sweep up
    everything else defined in the same module: an import inside some other
    function of the user's script is not a dependency of this job.

    A project-local module that is referenced as a whole (``helpers.clean``)
    has all of its functions read, since any of them may be the one called.
    """
    imports: Set[str] = set()
    seen: Set[int] = set()
    arguments = {id(value) for value in obj} if isinstance(obj, tuple) else set()
    stack = [obj]
    while stack:
        current = stack.pop()
        if id(current) in seen or _is_scalar(current):
            continue
        seen.add(id(current))
        # Decided on ``type(current)``, as in ``_walk_referenced_modules``.
        kind = type(current)
        if issubclass(kind, (staticmethod, classmethod)):
            stack.append(current.__func__)
        elif issubclass(kind, property):
            stack.extend(f for f in (current.fget, current.fset, current.fdel) if f)
        elif issubclass(kind, functools.partial):
            stack.append(current.func)
        elif kind is types.MethodType:
            stack.append(current.__func__)
        elif kind is types.FunctionType:
            if not _travels_by_value(current):
                continue
            imports |= _imported_names(current.__code__)
            for name in _names_used(current.__code__):
                if name in current.__globals__:
                    stack.append(current.__globals__[name])
            for cell in current.__closure__ or ():
                try:
                    stack.append(cell.cell_contents)
                except ValueError:
                    pass  # an empty cell in a recursive definition
        elif issubclass(kind, type):
            if _travels_by_value(current):
                stack.extend(_class_namespace(current).values())
        elif issubclass(kind, types.ModuleType):
            if _is_local_module(current):
                held = _module_namespace(current)
                stack.extend(
                    value
                    for value in held.values()
                    if _defined_in(value, held.get("__name__"))
                )
        elif issubclass(kind, (tuple, list, set, frozenset)):
            # One level: the args tuple and what it holds. Arguments are
            # data, and walking a million-element list to look for import
            # statements would cost more than every other step combined. A
            # tuple among them is looked into as well: a piece of a divided
            # loop is handed the variables of its passes as one.
            if current is obj or kind is tuple and id(current) in arguments:
                for base in (tuple, list, set, frozenset):
                    if issubclass(kind, base):
                        stack.extend(vars(base)["__iter__"](current))
                        break
        elif issubclass(kind, dict):
            if current is obj:  # the keyword arguments
                stack.extend(dict.values(current))
        else:
            stack.append(kind)
    return imports


def _names_used(code: Any) -> Set[str]:
    """Global and attribute names a code object refers to, nested code included."""
    names = set(code.co_names)
    for const in code.co_consts:
        if inspect.iscode(const):
            names |= _names_used(const)
    return names


def _defined_in(value: Any, module_name: Any) -> bool:
    """Whether ``value`` is a function or class whose module is
    ``module_name``, read without running a metaclass's code."""
    kind = type(value)
    if kind is types.FunctionType:
        return bool(value.__module__ == module_name)
    if issubclass(kind, type):
        return _class_module(value) == module_name
    return False


def _travels_by_value(func: Any) -> bool:
    """Whether ``func`` is sent as code rather than as a name to import."""
    if issubclass(type(func), type):
        name = _class_module(func)
    else:
        name = getattr(func, "__module__", None)
    if type(name) is not str or not name or name == "__main__":
        return True
    module = sys.modules.get(name)
    return module is None or _is_local_module(module)


def _imported_names(code: Any) -> Set[str]:
    """Absolute module names imported anywhere in ``code``, nested code included."""
    names: Set[str] = set()
    for instruction in dis.get_instructions(code):
        if instruction.opname == "IMPORT_NAME" and instruction.argval:
            names.add(str(instruction.argval))
    for const in code.co_consts:
        if inspect.iscode(const):
            names |= _imported_names(const)
    return names


def _find_local_module(name: str) -> Any:
    """Import ``name`` if, and only if, it is a project-local module.

    A function that imports a sibling module inside its body has usually not
    run yet, so the module is not in ``sys.modules`` and there is no object to
    embed. It is located without being executed first; only a module that
    turns out to live in the user's project is imported, because importing is
    the one way to get the object cloudpickle needs. Nothing installed is
    imported here -- that would run arbitrary package initialisation at
    submit time for a job that may never reach that line.
    """
    try:
        spec = importlib.util.find_spec(name.split(".")[0])
    except (ImportError, ValueError):
        return None
    if spec is None:
        return None
    origin = spec.origin or next(iter(spec.submodule_search_locations or []), None)
    if not origin or origin in ("built-in", "frozen"):
        return None
    resolved = os.path.realpath(origin)
    if _is_installed_path(resolved):
        return None
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        logger.warning(
            "This function imports the project-local module %s, which could "
            "not be imported here (%s), so it cannot be sent with the job.",
            name,
            exc,
        )
        return None


def _referenced_local_modules(obj: Any) -> List[Any]:
    """Project-local modules `obj` reaches; see :func:`_walk_referenced_modules`."""
    return list(_walk_referenced_modules(obj).values())


#: cloudpickle's by-value registry is process-global, so registering around a
#: dump is a read-modify-write on shared state. AsyncClusterExecutor serializes
#: on a ThreadPoolExecutor, where two unsynchronized threads both snapshot the
#: registry before either registers, and the first to finish unregisters the
#: module out from under the second -- whose payload then silently reverts to
#: by-reference and fails on the cluster. One lock, and a refcount so
#: overlapping users share a single registration.
_BY_VALUE_LOCK = threading.RLock()
_BY_VALUE_REFCOUNTS: Dict[str, int] = {}


@contextlib.contextmanager
def _pickled_by_value(modules: List[Any]):
    """Have cloudpickle embed `modules` instead of importing them remotely.

    Modules the caller registered themselves are left exactly as found.
    """
    if not hasattr(cloudpickle, "list_registry_pickle_by_value"):
        # Guaranteed by the cloudpickle>=2.0 requirement. If it is missing we
        # cannot tell our registrations from the user's, and unregistering
        # theirs would silently change how *their* code serializes.
        raise RuntimeError(
            "cloudpickle is too old to embed project-local modules safely; "
            "clustrix requires cloudpickle>=2.0."
        )

    held = []
    with _BY_VALUE_LOCK:
        preexisting = {
            getattr(m, "__name__", m)
            for m in cloudpickle.list_registry_pickle_by_value()
        }
        for module in modules:
            name = getattr(module, "__name__", None)
            if not name:
                continue
            if name in preexisting and name not in _BY_VALUE_REFCOUNTS:
                continue  # the user registered this one; not ours to touch
            if _BY_VALUE_REFCOUNTS.get(name):
                _BY_VALUE_REFCOUNTS[name] += 1
                held.append(name)
                continue
            cloudpickle.register_pickle_by_value(module)
            _BY_VALUE_REFCOUNTS[name] = 1
            held.append(name)
    try:
        yield
    finally:
        with _BY_VALUE_LOCK:
            for name in held:
                remaining = _BY_VALUE_REFCOUNTS.get(name, 0) - 1
                if remaining > 0:
                    _BY_VALUE_REFCOUNTS[name] = remaining
                    continue
                _BY_VALUE_REFCOUNTS.pop(name, None)
                module = sys.modules.get(name)
                if module is not None:
                    cloudpickle.unregister_pickle_by_value(module)


def _unpicklable_location(
    obj: Any, description: str, seen: Optional[Set[int]] = None, depth: int = 0
) -> Optional[str]:
    """Name the object that cloudpickle cannot serialize, and say where it is.

    The old message asserted that the offender was "held at module level" and
    told the user to move it inside a function. When the offender was in a
    CLOSURE the user had already done exactly that, and the advice was
    nonsense. Worse, the message named every project-local module in the
    payload -- including the caller's own driver module -- so one unpicklable
    module-level object made every ``@cluster`` call in the project look
    broken. This walks to the actual culprit instead.

    Returns:
        A description of where the offending object lives, or None if nothing
        narrower than `description` could be pinned down.
    """
    if depth > 12:
        return None
    if seen is None:
        seen = set()
    if id(obj) in seen:
        return None
    seen.add(id(obj))

    children: List[Tuple[str, Any]] = []
    if inspect.isfunction(obj):
        where = f"{obj.__name__}() in module {obj.__module__}"
        for name, cell in zip(obj.__code__.co_freevars, obj.__closure__ or ()):
            try:
                children.append(
                    (f"closure variable {name!r} of {where}", cell.cell_contents)
                )
            except ValueError:
                pass
        for name in obj.__code__.co_names:
            if name in obj.__globals__:
                children.append(
                    (
                        f"module-level name {name!r} used by {where}",
                        obj.__globals__[name],
                    )
                )
    elif inspect.ismodule(obj):
        for name, value in list(vars(obj).items()):
            children.append((f"module-level name {name!r} in {obj.__name__}", value))
    elif inspect.isclass(obj):
        for name, value in list(vars(obj).items()):
            children.append((f"class attribute {obj.__name__}.{name}", value))
    elif isinstance(obj, dict):
        for key, value in list(obj.items()):
            children.append((f"{description} -> key {key!r}", value))
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for index, value in enumerate(obj):
            children.append((f"{description} -> item {index}", value))
    else:
        instance_dict = getattr(obj, "__dict__", None)
        if isinstance(instance_dict, dict):
            for name, value in list(instance_dict.items()):
                children.append(
                    (
                        f"attribute {name!r} of a {type(obj).__name__} in {description}",
                        value,
                    )
                )

    for child_description, child in children:
        if _is_scalar(child) or inspect.ismodule(child):
            continue
        try:
            cloudpickle.dumps(child, protocol=4)
        except Exception:
            narrower = _unpicklable_location(child, child_description, seen, depth + 1)
            if narrower:
                return narrower
            kind = f"{type(child).__module__}.{type(child).__name__}"
            return f"the {child_description}, which holds a {kind}"
    return None


def _refuse_unreproducible_packages(imports: Set[str]) -> None:
    """Refuse a payload that imports a package the cluster cannot install.

    ``imports`` is what the payload itself asks for when it is loaded
    (:func:`_payload_import_names`). A package that is only present in the
    same notebook or module as the function is not in it.

    An editable checkout or a private VCS install has a version, but pinning
    it would install some unrelated package of the same name -- or nothing at
    all. Shipping the job anyway means waiting for the scheduler only to get a
    ModuleNotFoundError, so say it here, naming the package.
    """
    config = get_config()
    # A package named in cluster_packages is installed from what is given there.
    supplied = [
        re.split(r"[^A-Za-z0-9._-]", str(spec).strip(), maxsplit=1)[0]
        for spec in config.cluster_packages or []
    ]
    owners = unreproducible_module_owners(
        [*supplied, *(config.excluded_packages or [])]
    )
    offenders = sorted({owners[name] for name in imports if name in owners})
    if not offenders:
        return
    listed = "; ".join(offenders)
    raise RuntimeError(
        "This function uses package(s) that cannot be installed on the "
        f"cluster: {listed}. clustrix mirrors your environment with "
        "`pip install name==version`, which for these would install something "
        "other than what you are running. Publish the package, vendor the code "
        "into your project directory so clustrix can send it by value, name where "
        "the cluster can install it from in `cluster_packages`, or list it in "
        "`excluded_packages` if the remote job genuinely does not need it."
    )


#: The callables cloudpickle and dill emit to mean "import this module on
#: load". Their argument is a module name, and it is the only place in a
#: payload where a module held as a value (``np`` in ``np.sum``) is named.
_MODULE_IMPORT_REDUCERS = frozenset({"subimport", "_import_module"})


class _ImportedGlobal(NamedTuple):
    """Stands for an object a pickle stores by reference, while scanning it."""

    attribute: str


def _payload_import_names(payload: bytes) -> Set[str]:
    """Top-level modules a pickle will import when it is loaded.

    Read off the pickle itself rather than inferred from the objects that
    went into it, so it is exactly what the worker will be asked for: every
    object stored by reference names its module in a ``GLOBAL`` or
    ``STACK_GLOBAL`` opcode, and a module stored as a value is the argument
    of one of ``_MODULE_IMPORT_REDUCERS``. Nothing is executed. A bytes
    value that is itself a whole pickle is read the same way.
    """
    names: Set[str] = set()
    memo: Dict[int, Any] = {}
    recent: List[Any] = []
    expect_module_name = False
    for opcode, arg, _ in pickletools.genops(payload):
        op = opcode.name
        pushed: Any = None
        if op in ("SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8", "UNICODE"):
            pushed = arg
        elif op in ("BINGET", "LONG_BINGET", "GET"):
            # Anything seen earlier in the stream is not written again; it is
            # fetched from the memo. That goes for a module-name string and,
            # just as much, for the import reducer itself, which is written
            # in full once and fetched for every module after the first.
            pushed = memo.get(int(str(arg)))
        elif op == "MEMOIZE":
            memo[len(memo)] = recent[-1] if recent else None
            continue
        elif op in ("BINPUT", "LONG_BINPUT", "PUT"):
            memo[int(str(arg))] = recent[-1] if recent else None
            continue
        elif op in ("MARK", "FRAME", "PROTO"):
            continue
        elif (
            op in ("SHORT_BINBYTES", "BINBYTES", "BINBYTES8")
            and isinstance(arg, bytes)
            and arg[:1] == b"\x80"
        ):
            # Bytes that only begin like a pickle hold no imports.
            try:
                names |= _payload_import_names(arg)
            except Exception:  # nosec B110
                pass
        elif op == "STACK_GLOBAL":
            module, attribute = (recent[-2:] + [None, None])[:2]
            if isinstance(module, str):
                names.add(module)
            pushed = _ImportedGlobal(str(attribute))
        elif op in ("GLOBAL", "INST"):
            module, _, attribute = str(arg).partition(" ")
            names.add(module)
            pushed = _ImportedGlobal(attribute)

        if isinstance(pushed, _ImportedGlobal):
            expect_module_name = pushed.attribute in _MODULE_IMPORT_REDUCERS
        elif isinstance(pushed, str) and expect_module_name:
            names.add(pushed)
            expect_module_name = False
        recent.append(pushed)
        del recent[:-4]
    return {name.split(".")[0] for name in names if name}


def _reduce_default_context(context: Any) -> str:
    """The name of ``multiprocessing``'s default context in its module.

    ``multiprocessing.Pool`` is a method of it, so a module that says ``from
    multiprocessing import Pool`` holds it. By value it took the caller's way
    of starting processes along: from a Mac every pool in a job was spawned,
    and a spawned process cannot load the job's code. By name it is the
    worker's own.
    """
    return "_default_context"


copyreg.pickle(
    type(multiprocessing.context._default_context),  # type: ignore[attr-defined]
    _reduce_default_context,
)


def _dumps_by_value(
    obj: Any,
    imports: Optional[Set[str]] = None,
    lazy_local_modules: Optional[Dict[str, Any]] = None,
) -> bytes:
    """Serialize `obj` so a fresh interpreter can rebuild it without imports.

    Tries the richest serializer first and degrades. Every fallback still
    produces bytes; if none can, the exception propagates rather than shipping
    a payload that will fail remotely with an unrelated error.

    Args:
        obj: What to serialize.
        imports: When given, receives the top-level name of every installed
            module the worker will have to import to use these bytes.
        lazy_local_modules: When given, receives the project-local modules
            that by-value code imports with a statement in a function body.
            Embedding cannot satisfy an ``import`` that runs on the worker,
            so the submitter sends these separately; see
            ``serialize_function``.
    """
    # Modules from the user's own project do not exist on the worker, so
    # anything reaching into them must be embedded rather than imported.
    # A failure to walk is not swallowed: not knowing what a payload needs is
    # not the same as knowing it needs nothing.
    payload = _encode_by_value(obj, _referenced_local_modules(obj))
    payload_imports = _payload_import_names(payload)
    _refuse_unreproducible_packages(payload_imports)

    for name in _body_imports(obj):
        module = sys.modules.get(name) or _find_local_module(name)
        if module is None or not _is_local_module(module):
            if imports is not None:
                imports.add(name.split(".")[0])
        elif lazy_local_modules is not None:
            parts = name.split(".")
            for depth in range(1, len(parts) + 1):
                link = ".".join(parts[:depth])
                loaded = sys.modules.get(link)
                if loaded is not None:
                    lazy_local_modules[link] = loaded
    if imports is not None:
        imports |= payload_imports
    return payload


def _encode_by_value(obj: Any, local_modules: List[Any]) -> bytes:
    """The bytes for ``obj``, with ``local_modules`` embedded rather than named."""
    # A piece of a divided loop pickles its arguments itself.
    dumps = getattr(obj, "dumps", None) if isinstance(obj, tuple) else None
    if local_modules:
        # No silent degradation here. Falling back to a by-reference payload
        # would produce exactly the ModuleNotFoundError this branch exists to
        # prevent -- minutes later, on the cluster, naming a module the user
        # can plainly see on their own disk.
        try:
            with _pickled_by_value(local_modules):
                try:
                    return (dumps or cloudpickle.dumps)(obj, protocol=4)
                except Exception as exc:
                    where = _unpicklable_location(obj, "submitted payload")
                    raise RuntimeError(
                        "Cannot serialize this job: "
                        + (
                            f"{where} cannot be pickled ({exc})."
                            if where
                            else f"something it reaches cannot be pickled ({exc})."
                        )
                        + " Locks, open files, sockets and database handles cannot "
                        "cross to a worker. Create it where it is used instead of "
                        "capturing it, or install the package on the cluster so "
                        "the worker imports it rather than receiving a copy."
                    ) from exc
        except RuntimeError:
            raise
        except Exception as exc:
            names = ", ".join(
                sorted(getattr(m, "__name__", "?") for m in local_modules)
            )
            raise RuntimeError(
                f"Cannot send your local module(s) [{names}] to the cluster: {exc}."
            ) from exc

    # Richest serializer first, degrading to the next on failure. Each step
    # that fails says why: three silent `except Exception: pass` blocks meant
    # that when the whole cascade misbehaved there was nothing at all to read.
    strategies: Tuple[Tuple[str, Callable[[], bytes]], ...] = (
        ("dill(recurse=True)", lambda: dill.dumps(obj, protocol=4, recurse=True)),
        ("dill", lambda: dill.dumps(obj, protocol=4)),
        ("cloudpickle", lambda: cloudpickle.dumps(obj, protocol=4)),
    )
    if dumps is not None:
        strategies = (("its own", lambda: dumps(obj, protocol=4)),)
    failures = []
    for label, dump in strategies:
        try:
            return dump()
        except Exception as exc:
            logger.debug("Serializing by value with %s failed: %s", label, exc)
            failures.append(f"{label}: {exc}")

    # The last resort used to be `pickle.dumps(obj, protocol=4)`, which almost
    # always *succeeded* -- and that was the defect. stdlib pickle stores a
    # function or class by qualified name, so the bytes it produced looked
    # like a serialized job and then failed on the worker, in a fresh
    # interpreter with no __main__ to resolve the name against, as
    # "Can't get attribute" or AttributeError naming something the user never
    # wrote. Every __main__ function submitted to a cluster went out this way.
    # This function's own docstring already promised the exception propagates
    # rather than shipping a payload that will fail remotely with an unrelated
    # error; now it does.
    raise RuntimeError(
        "Cannot serialize this job by value. "
        + "; ".join(failures)
        + ". Nothing here can be sent to a worker by name -- a fresh "
        "interpreter has no __main__ to resolve it against -- so the "
        "submission is refused rather than failing later on the cluster."
    )


#: The name a job has when nothing better is known about it.
DEFAULT_JOB_NAME = "clustrix"

#: Files the submitting side writes into a job directory, by name. The
#: submission code uses these constants; the generated job script writes
#: the rest of ``RESERVED_JOB_DIRECTORY_NAMES``.
JOB_SCRIPT_NAME = "job.sh"
JOB_FUNCTION_DATA_NAME = "function_data.pkl"
JOB_RESULT_KEY_NAME = ".clustrix_result_key"
#: The 0600 file that carries ``environment_variables`` -- which may hold
#: secrets -- into a job. See :func:`secret_environment_load_line`.
# bandit B105: a file name, not a password.
JOB_SECRET_ENVIRONMENT_NAME = ".clustrix_environment"  # nosec B105
JOB_STDOUT_NAME = "job.out"
JOB_STDERR_NAME = "job.err"
JOB_EXIT_NAME = "job.exit"

#: Every name clustrix creates at the top of a job directory. A job's input
#: may not be linked there under one of them (``clustrix.auto_stage``): the
#: link would replace the file, or the file the link. Kept here, beside the
#: code that generates the job script, so the two change together;
#: ``tests/real_world/test_auto_stage_real.py`` lists a real job directory
#: against it.
RESERVED_JOB_DIRECTORY_NAMES = frozenset(
    {
        JOB_SCRIPT_NAME,
        JOB_FUNCTION_DATA_NAME,
        JOB_RESULT_KEY_NAME,
        JOB_SECRET_ENVIRONMENT_NAME,
        JOB_STDOUT_NAME,
        JOB_STDERR_NAME,
        JOB_EXIT_NAME,
        JOB_EXIT_NAME + ".tmp",
        "function_deserialized.pkl",
        "result_raw.pkl",
        "result.pkl",
        "result.pkl.hmac",
        "error.pkl",
        "error.pkl.hmac",
        "error_venv1_deserialize.pkl",
        "error_venv2_execute.pkl",
        "error_venv1_serialize.pkl",
        "clustrix_env_setup.sh",
        "clustrix_requirements.txt",
        "venv1_serialization",
        "venv2_execution",
        "clustrix-data-packages",  # where ``staging`` unpacks a data package
    }
)

#: ``slurm-<job id>.out`` and ``.err``, which the scheduler writes there.
RESERVED_JOB_DIRECTORY_PATTERN = re.compile(r"\Aslurm-.*\.(out|err)\Z")


def is_reserved_job_directory_name(name: str) -> bool:
    """Whether clustrix or the scheduler writes ``name`` in a job directory."""
    return name in RESERVED_JOB_DIRECTORY_NAMES or bool(
        RESERVED_JOB_DIRECTORY_PATTERN.match(name)
    )


#: Longest name given to a scheduler. SLURM accepts far more, but ``squeue``
#: shows eight characters by default and ``sacct`` ten; past a few dozen
#: nobody is reading it.
MAX_JOB_NAME_LENGTH = 48


def scheduler_job_name(func: Callable) -> str:
    """What ``squeue`` should call a job running ``func``.

    Every SLURM job used to be named ``clustrix``, so a queue of forty jobs
    from three analyses was forty identical rows. The name is the
    function's; a piece of the loop of ``simulate`` is ``simulate.loop``.

    Only letters, digits and ``_ . -`` survive, because the name is written
    into an ``#SBATCH`` line, and it is cut to
    :data:`MAX_JOB_NAME_LENGTH`. A function with no usable name gets
    :data:`DEFAULT_JOB_NAME`.
    """
    name = str(getattr(func, "__name__", "") or "")
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_.-")
    return cleaned[:MAX_JOB_NAME_LENGTH].rstrip("_.-") or DEFAULT_JOB_NAME


class PackedFunction:
    """A function serialized once, for :func:`serialize_function` to send with
    the arguments of several calls, as the pieces of a divided loop are."""

    def __init__(self, func: Callable) -> None:
        self.imports: Set[str] = set()
        self.lazy_local_modules: Dict[str, Any] = {}
        self.payload = _dumps_by_value(func, self.imports, self.lazy_local_modules)


def serialize_function(
    func: Callable,
    args: tuple,
    kwargs: dict,
    packed: Optional[PackedFunction] = None,
) -> Dict[str, Any]:
    """
    Serialize function and all its dependencies.

    Args:
        func: Function to serialize
        args: Function arguments
        kwargs: Function keyword arguments
        packed: ``PackedFunction(func)``, when the caller has made it already

    Returns:
        Dictionary containing serialized function and metadata
    """

    # Get current environment info
    requirements = get_environment_requirements()

    # Try to get function source code for better cross-Python compatibility
    func_source = None
    try:
        func_source = inspect.getsource(func)
    except (OSError, TypeError) as exc:
        # Narrowed from `except Exception`, matching the second getsource()
        # call below. A function built by exec(), typed at a REPL or defined
        # in a C extension genuinely has no retrievable source, and that is
        # not an error: dill and cloudpickle work from the code object, so the
        # payload is complete without it. Only dividing a marked loop needs
        # the text, and it already handles the absence.
        logger.debug(
            "No source available for %s (%s); serializing from the code "
            "object alone.",
            getattr(func, "__name__", func),
            exc,
        )

    # Serialize the function by VALUE, including everything it refers to.
    #
    # `dill.dumps(func)` alone captures closure cells but NOT `func.__globals__`,
    # so a function that calls a module-level helper or reads a module-level
    # constant serializes fine and then dies on the worker with
    # `NameError: name '_helper' is not defined`. `recurse=True` walks the
    # globals the body actually names and bundles them. It can fail on objects
    # that refuse deep traversal, so the plain form remains the fallback.
    packed = packed or PackedFunction(func)
    imports = set(packed.imports)
    lazy_local_modules = dict(packed.lazy_local_modules)

    # Arguments need the same treatment: stdlib pickle stores a class by
    # qualified name, so passing an instance of a class defined in the caller's
    # __main__ fails on the worker with "Can't get attribute 'Point'".
    args_bytes = _dumps_by_value(args, imports, lazy_local_modules)
    kwargs_bytes = _dumps_by_value(kwargs, imports, lazy_local_modules)

    # Project-local modules that the code imports with a statement inside a
    # function body. Embedding by value rewrites how *references* to a module
    # are stored; it cannot answer an `import` that executes on the worker.
    # These travel as their own payload, which the worker places in
    # sys.modules before it loads the function. A module reached both ways
    # exists twice on the worker -- once embedded, once importable -- and the
    # two copies do not share state.
    local_modules_bytes = (
        _dumps_by_value(lazy_local_modules, imports) if lazy_local_modules else None
    )

    # Get function metadata
    func_info = {
        "name": func.__name__,
        "job_name": scheduler_job_name(func),
        "module": func.__module__,
        "file": inspect.getfile(func) if hasattr(func, "__file__") else None,
        "source": None,
    }

    try:
        func_info["source"] = inspect.getsource(func)
    except (OSError, TypeError) as exc:
        # Narrowed from `except Exception`. These are what getsource() raises
        # for a function defined in a REPL, an exec() string or a C extension.
        # Leaving `source` as None is a correct answer for the caller: the
        # payload travels as bytecode and only dividing a marked loop needs
        # the text, and that step already handles its absence by shipping the
        # function as-is.
        logger.debug(
            "No source available for %s (%s); shipping without it.",
            getattr(func, "__name__", func),
            exc,
        )

    return {
        "function": packed.payload,
        "function_source": func_source,
        "args": args_bytes,
        "kwargs": kwargs_bytes,
        "local_modules": local_modules_bytes,
        "requirements": requirements,
        "required_packages": required_distributions(imports),
        "imported_distributions": imported_distributions(imports),
        "func_info": func_info,
        "python_version": sys.version,
        "working_directory": os.getcwd(),
    }


def deserialize_function(func_data: Union[bytes, Dict[str, Any]]) -> tuple:
    """
    Deserialize function data back to function, args, and kwargs.

    Args:
        func_data: Serialized function data (bytes or dict)

    Returns:
        Tuple of (function, args, kwargs)
    """
    if isinstance(func_data, bytes):
        # Simple pickle format
        # bandit B301: the caller's own payload; remote bytes use loads_remote_payload.
        return pickle.loads(func_data)  # nosec B301
    elif isinstance(func_data, dict):
        # Dictionary format from serialize_function
        # dill first, cloudpickle as the fallback. The fallback is expected to
        # fire routinely -- the two disagree about a handful of payloads and
        # either may be the one that can read this -- so a success here is not
        # worth saying anything about. A *double* failure is, and the reason
        # dill gave must survive it: the two reasons are usually different,
        # and dill's is often the informative one because it names the object
        # that could not be reconstructed. Rebinding ``func`` inside a bare
        # ``except Exception:`` threw that away and left the caller holding
        # cloudpickle's reason alone.
        #
        # This is the remote execution path: the failure happened in another
        # interpreter on another machine, and what propagates from here is the
        # whole of what the caller gets. ``raise ... from cloudpickle_error``
        # keeps cloudpickle's traceback as ``__cause__`` and dill's as that
        # exception's ``__context__``, so all three print.
        try:
            # bandit B301: the caller's own payload; remote bytes use loads_remote_payload.
            func = dill.loads(func_data["function"])  # nosec B301
        except Exception as dill_error:
            try:
                func = cloudpickle.loads(func_data["function"])
            except Exception as cloudpickle_error:
                raise RuntimeError(
                    "Could not deserialize the function payload. "
                    f"dill.loads failed with "
                    f"{type(dill_error).__name__}: {dill_error}; "
                    f"cloudpickle.loads then failed with "
                    f"{type(cloudpickle_error).__name__}: {cloudpickle_error}."
                ) from cloudpickle_error

        # dill, to match _dumps_by_value -- args may carry classes defined in
        # the caller's __main__, which stdlib pickle can only store by name.
        # bandit B301: the caller's own payload; remote bytes use loads_remote_payload.
        args = dill.loads(func_data["args"])  # nosec B301
        # bandit B301: the caller's own payload; remote bytes use loads_remote_payload.
        kwargs = dill.loads(func_data["kwargs"])  # nosec B301

        return func, args, kwargs
    else:
        raise ValueError("Invalid function data format")


#: Distributions that are never mirrored onto the worker. clustrix is the
#: machinery that runs the job, not part of the user's environment: the worker
#: gets its serialization dependencies explicitly, and a checkout of clustrix
#: pinned to a local editable path would fail to install anyway.
_NEVER_REPLICATED = frozenset({"clustrix"})

#: Packages the worker cannot run without, whatever the local environment says.
_ESSENTIAL_PACKAGES = ("cloudpickle", "dill")


def _canonical_package_name(name: str) -> str:
    """PEP 503 normalised form, so ``zope.interface`` and ``zope-interface`` match."""
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _source_checkout_path(dist: Any) -> Optional[str]:
    """Where this distribution's source tree is, if it is only a checkout.

    ``setup.py develop`` and older editable installs leave a bare ``.egg-info``
    inside the project directory and nothing in site-packages, so there is no
    ``direct_url.json`` to give the game away. A ``.dist-info`` in an unusual
    prefix is a perfectly ordinary install and is NOT this; the tell is the
    ``PKG-INFO`` that only egg-info metadata carries, combined with a location
    outside every installed root.
    """
    try:
        if dist.read_text("PKG-INFO") is None:
            return None
        location = os.path.realpath(str(dist.locate_file("")))
    except (OSError, KeyError, AttributeError, ValueError) as exc:
        # Narrowed from a bare `except Exception`, and no longer silent.
        # Returning None means "this is a normal installed package", which is
        # what decides that a plain `pip install name==version` will recreate
        # it on the worker. Saying that because the metadata could not be read
        # is "I could not tell" answered as "no" -- and the cost lands minutes
        # later on the cluster, as a ModuleNotFoundError for a package the
        # user can see on their own disk.
        logger.warning(
            "Could not determine whether %s is an editable/source checkout "
            "(%s); treating it as a normal installed package. If it is a "
            "checkout, the worker will not be able to install it.",
            getattr(dist, "_path", dist),
            exc,
        )
        return None
    if _is_installed_path(location.rstrip(os.sep) + os.sep):
        return None
    return location


def _unreproducible_reason(
    direct_url: Optional[Dict[str, Any]], source_checkout: Optional[str]
) -> Optional[str]:
    """Why this distribution cannot be reinstalled on another host, or None.

    A ``name @ file:///...work`` line is NOT such a case: conda records the
    build directory it compiled from, but the built artifact went into
    site-packages like any other wheel and ``name==version`` reinstalls it.
    Dropping those -- a third of a conda environment -- is what made
    ``import astropy`` fail on the worker.

    The genuinely unreproducible ones are those whose content lives somewhere
    the cluster cannot reach: an editable install pointing at a working tree on
    this laptop, a VCS checkout that may need credentials, or a bare
    ``.egg-info`` sitting in a source tree. Their version exists, but pinning
    it would install some unrelated package of the same name off an index.
    """
    if direct_url:
        url = direct_url.get("url") or "an unrecorded location"
        vcs_info = direct_url.get("vcs_info")
        if isinstance(vcs_info, dict):
            return f"installed from a {vcs_info.get('vcs', 'VCS')} checkout of {url}"
        dir_info = direct_url.get("dir_info")
        if isinstance(dir_info, dict) and dir_info.get("editable"):
            return f"installed in editable mode from {url}"
    if source_checkout is not None:
        return f"only present as a source checkout at {source_checkout}"
    return None


#: Scanning installed metadata costs a few hundred milliseconds, and a single
#: submission asks for it several times (once for the requirement set, once per
#: serialized payload to check for uninstallable packages). Keyed on sys.path,
#: because sys.path is what decides which distributions are visible: any change
#: that could change the answer changes the key.
_DISTRIBUTION_CACHE: (
    "collections.OrderedDict[Tuple[Tuple[str, int], ...], Dict[str, Dict[str, Any]]]"
) = collections.OrderedDict()
_DISTRIBUTION_CACHE_SIZE = 8


_PROVIDER_CACHE: (
    "collections.OrderedDict[Tuple[Tuple[str, int], ...], Mapping[str, List[str]]]"
) = collections.OrderedDict()


def _installed_state() -> Tuple[Tuple[str, int], ...]:
    """What the lists of installed packages are cached by.

    Every ``sys.path`` entry, and for a directory of installed packages when
    it last changed: ``%pip install`` adds a package to a running notebook
    without touching ``sys.path``.
    """
    state = []
    for entry in sys.path:
        changed = 0
        if _is_installed_path(os.path.realpath(entry) + os.sep):
            try:
                changed = os.stat(entry).st_mtime_ns
            except OSError:
                pass  # on sys.path and not there: it holds no packages
        state.append((entry, changed))
    return tuple(state)


def _import_providers() -> Mapping[str, List[str]]:
    """Top-level import name -> the distributions that provide it.

    What ``importlib.metadata.packages_distributions()`` answers from Python
    3.12 on, on every version. Python 3.10's reads ``top_level.txt`` alone,
    which NumPy, pandas, SciPy and scikit-learn do not ship, so a job there
    was sent without them.

    Reading every file list takes most of a second and is needed twice for
    every job submitted. It is cached exactly as
    :func:`_distribution_records` is, by :func:`_installed_state`, so the two
    agree about which environment they describe.
    """
    cache_key = _installed_state()
    cached = _PROVIDER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    providers: Dict[str, List[str]] = {}
    for dist in importlib_metadata.distributions():
        for name in _distribution_import_names(dist):
            providers.setdefault(name, []).append(dist.metadata["Name"])
    _PROVIDER_CACHE[cache_key] = providers
    while len(_PROVIDER_CACHE) > _DISTRIBUTION_CACHE_SIZE:
        _PROVIDER_CACHE.popitem(last=False)
    return providers


def _distribution_records() -> Dict[str, Dict[str, Any]]:
    """Every distribution importable from this interpreter, keyed canonically.

    Read straight from installed metadata rather than from a freeze
    subprocess. ``pip list --format=freeze`` and ``uv pip freeze`` disagree
    about the same environment -- uv renders every conda-built distribution as
    ``name @ file:///...`` and every editable as ``-e file:///...``, pip
    renders both as ``name==version`` -- so which command happened to be on
    PATH changed both the requirement set and the environment cache key for a
    machine whose environment had not changed at all. The metadata is the same
    for both, so this is the same answer every time.

    One name can be found twice -- a site-packages ``.dist-info`` for an
    editable install plus the ``.egg-info`` in the source tree it points at.
    The unreproducible reading of a name wins, so an editable install cannot
    be laundered into a plain pin by whichever copy is enumerated last.
    Between two plain installs of one name, the first on ``sys.path`` wins,
    because that is the one ``import`` loads; the other is shadowed.

    Returns:
        Canonical name -> ``{"name", "version", "reason", "dist"}``, where
        ``reason`` is None for anything a plain ``pip install name==version``
        recreates.
    """
    cache_key = _installed_state()
    cached = _DISTRIBUTION_CACHE.get(cache_key)
    if cached is not None:
        return cached

    records: Dict[str, Dict[str, Any]] = {}
    for dist in importlib_metadata.distributions():
        try:
            name = dist.metadata["Name"]
            version = dist.version
        except (KeyError, AttributeError, OSError, ValueError) as exc:
            # Narrowed, and no longer silent. Skipping a distribution drops it
            # from the requirements sent to the worker, so the job dies there
            # on `import` instead -- naming a package that is plainly
            # installed here. Whatever is wrong with the metadata, the user
            # needs to hear about it on this side.
            logger.warning(
                "Skipping a distribution at %s: its metadata could not be "
                "read (%s). It will NOT be installed on the worker.",
                getattr(dist, "_path", dist),
                exc,
            )
            continue
        if not name or not version:
            continue
        direct_url: Optional[Dict[str, Any]] = None
        try:
            raw = dist.read_text("direct_url.json")
        except (OSError, ValueError) as exc:  # pragma: no cover - unreadable
            # No direct_url.json means "an ordinary index install", which is
            # what None encodes. An unreadable one means we do not know, and
            # the difference decides whether the worker gets a working pin.
            logger.warning(
                "Could not read direct_url.json for %s (%s); treating it as "
                "an ordinary index install.",
                name,
                exc,
            )
            raw = None
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                direct_url = parsed
        record = {
            "name": name,
            "version": version,
            "reason": _unreproducible_reason(direct_url, _source_checkout_path(dist)),
            "dist": dist,
        }
        canonical = _canonical_package_name(name)
        previous = records.get(canonical)
        # Otherwise the first copy wins: ``distributions()`` walks sys.path in
        # order, so the first is the one ``import`` loads. A later one is
        # shadowed -- Colab has numpy 2.x in /usr/local/... and Debian's
        # numpy 1.26.4 in /usr/lib/python3/dist-packages, and letting the last
        # copy win pinned 1.26.4, which uv then compiled from source for
        # Python 3.13.
        if previous is not None and (previous["reason"] or not record["reason"]):
            continue
        records[canonical] = record

    _DISTRIBUTION_CACHE[cache_key] = records
    while len(_DISTRIBUTION_CACHE) > _DISTRIBUTION_CACHE_SIZE:
        _DISTRIBUTION_CACHE.popitem(last=False)
    return records


def get_environment_requirements() -> Dict[str, str]:
    """Get current Python environment requirements.

    Returns a name -> version map of everything installed locally, so the
    remote execution environment can be rebuilt to match. Distributions that
    cannot be reinstalled elsewhere -- editable installs of a local working
    tree, VCS checkouts -- are not pinned here, because pinning their version
    would install some unrelated package of the same name off an index. They
    are reported by :func:`get_unreproducible_requirements` instead, and
    refused loudly at submit time if the job actually needs one.
    """
    requirements: Dict[str, str] = {}
    for canonical, record in _distribution_records().items():
        if canonical in _NEVER_REPLICATED:
            continue
        if record["reason"]:
            continue
        requirements[record["name"]] = record["version"]

    for pkg, version in serializer_requirements().items():
        requirements.setdefault(pkg, version)

    return requirements


def serializer_requirements() -> Dict[str, str]:
    """The versions of dill and cloudpickle this process is running.

    Every environment a job runs in is given exactly these, however little
    else it is given: the payload was written by them, and dill's format is
    not stable across versions. With ``replicate_local_environment=False``
    the serializers were otherwise not pinned at all, and the build installed
    whatever the index had that day.
    """
    pins: Dict[str, str] = {}
    for pkg in _ESSENTIAL_PACKAGES:
        try:
            pins[pkg] = importlib_metadata.version(pkg)
        except importlib_metadata.PackageNotFoundError:
            continue
    return pins


def missing_module_note(module: str, config: Any) -> str:
    """What to do about a module the job could not import.

    The environment holds what clustrix found imported in the function and
    the code shipped with it, or everything installed here; an import it
    cannot see -- ``importlib.import_module(name)``, a plugin loaded by
    string -- is not installed unless asked for.
    """
    top = module.split(".")[0]
    distributions = _import_providers().get(top) or []
    if distributions:
        requirement = distributions[0]
        found = f"; here it comes from the distribution {requirement!r}"
    else:
        requirement = top
        found = "; it is not installed on this machine either"
    note = (
        f"The job could not import {module!r}{found}. clustrix installs what it "
        f"sees imported, and a module imported by name at run time (importlib, "
        f"__import__, a plugin) is not seen. Name it in cluster_packages: "
        f"clustrix.configure(cluster_packages=[{requirement!r}])."
    )
    if distributions and not mirrors_local_environment(config):
        note += (
            " Or have every package of this machine installed: "
            "clustrix.configure(replicate_local_environment=True)."
        )
    return note


def job_requirements(config: Any, func_data: Dict[str, Any]) -> Dict[str, str]:
    """The packages a job's environment is built from, on every backend.

    The whole local environment where that is mirrored
    (:func:`clustrix.config.mirrors_local_environment`), which cannot miss
    anything the function needs. Otherwise it is the set the function, its arguments and the project-local code shipped with it
    were found to import, closed over their dependencies -- a small
    environment that builds in seconds. That used to install nothing at all,
    so a function importing numpy could not run.

    Either way the serializers are pinned at the versions that wrote the
    payload (:func:`serializer_requirements`).
    """
    if mirrors_local_environment(config):
        return func_data.get("requirements") or {}
    return {
        **(func_data.get("required_packages") or {}),
        **serializer_requirements(),
    }


def required_distributions(import_names: Set[str]) -> Dict[str, str]:
    """The installed distributions behind ``import_names``, with what they need.

    This is the answer to "what does this job actually use", as opposed to
    :func:`get_environment_requirements`, which is everything installed.
    Each import name is mapped to the distribution that provides it, and the
    set is closed over declared dependencies -- limited to the ones installed
    here, which is how a dependency behind an unmet platform marker drops out
    without evaluating it; a dependency of an optional extra is not followed.
    Versions are the local ones.

    Names with no distribution are the standard library or the user's own
    code, and are skipped. Distributions that cannot be reinstalled are
    skipped too; ``_refuse_unreproducible_packages`` has already refused the
    job if it reaches one.

    Imports made by name at run time (``importlib.import_module``, plugin
    entry points, pandas reaching for an optional engine) leave no trace in a
    code object and are not found. ``cluster_packages`` adds what this misses.
    """
    providers = _import_providers()
    records = _distribution_records()
    pending = [
        dist for name in import_names for dist in providers.get(name.split(".")[0], [])
    ]
    required: Dict[str, str] = {}
    seen: Set[str] = set()
    while pending:
        canonical = _canonical_package_name(pending.pop())
        if canonical in seen:
            continue
        seen.add(canonical)
        record = records.get(canonical)
        if record is None or record["reason"] or canonical in _NEVER_REPLICATED:
            continue
        required[record["name"]] = record["version"]
        for requirement in record["dist"].requires or []:
            spec, _, marker = requirement.partition(";")
            if re.search(r"\bextra\b", marker):
                # Needed only by an optional feature nobody asked for here
                # ("pytest; extra == 'tests'"). Following these pulls in the
                # test and documentation stack of everything.
                continue
            match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
            if match:
                pending.append(match.group(1))
    return required


def get_unreproducible_requirements() -> Dict[str, str]:
    """Installed distributions that no ``pip install`` on the cluster can recreate.

    Returns:
        Distribution name -> plain-English reason, for editable and VCS
        installs. clustrix itself is omitted: the worker never installs it.
    """
    unreproducible: Dict[str, str] = {}
    for canonical, record in _distribution_records().items():
        if canonical in _NEVER_REPLICATED:
            continue
        if record["reason"]:
            unreproducible[record["name"]] = record["reason"]
    return unreproducible


def _distribution_import_names(dist: Any) -> List[str]:
    """Top-level module names a distribution provides.

    An empty result is not a neutral answer.
    :func:`unreproducible_module_owners` uses this to *refuse* a submission
    that reaches into a package the worker cannot reinstall. A distribution
    whose metadata could not be read contributes no import names, the
    submission is allowed, and the job dies on the worker at ``import`` --
    minutes later, naming a module rather than the metadata that could not be
    read. So a failure here is a warning, not a debug line: it is the
    difference between a refusal now and a wrong answer later.
    """
    names: Set[str] = set()
    try:
        text = dist.read_text("top_level.txt")
    except Exception as exc:
        logger.warning(
            "Could not read top_level.txt for %s (%s); the modules it "
            "provides will be missing from the reproducibility check, so a "
            "job that imports them may be allowed to run and then fail on "
            "the worker.",
            dist,
            exc,
        )
        text = None
    if text:
        names.update(line.strip() for line in text.splitlines() if line.strip())
    if not names:
        try:
            files = dist.files or []
        except Exception as exc:
            logger.warning(
                "Could not list the files of %s (%s); the modules it provides "
                "will be missing from the reproducibility check, so a job "
                "that imports them may be allowed to run and then fail on the "
                "worker.",
                dist,
                exc,
            )
            files = []
        for entry in files:
            head, *below = str(entry).replace("\\", "/").split("/")
            # A file of its own is a module, compiled or not (``six.py``,
            # ``_cffi_backend.cpython-312-darwin.so``).
            names.add(head if below else inspect.getmodulename(head) or "")
    return sorted(n for n in names if n.isidentifier())


def unreproducible_module_owners(
    excluded: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Import name -> reason, for modules whose distribution cannot be reinstalled.

    Used to refuse a submission that reaches into such a package rather than
    letting the worker die on ``import``. Only the handful of unreproducible
    distributions are indexed, so this stays cheap. ``excluded`` names
    distributions to leave out.
    """
    left_out = {_canonical_package_name(str(name)) for name in excluded or []}
    owners: Dict[str, str] = {}
    for canonical, record in _distribution_records().items():
        if canonical in _NEVER_REPLICATED or canonical in left_out:
            continue
        reason = record["reason"]
        if not reason:
            continue
        label = f"{record['name']} ({reason})"
        for import_name in _distribution_import_names(record["dist"]):
            owners[import_name] = label
    return owners


def get_environment_info() -> str:
    """The installed distributions, one ``name==version`` line each, sorted.

    Read from ``importlib.metadata`` (:func:`_distribution_records`), the
    same walk the requirements sent to a worker come from. It used to run
    ``python -m pip list``, which in a virtualenv made without pip -- ``uv
    venv`` makes them so -- failed and reported no packages at all.
    """
    return "\n".join(
        sorted(
            f"{record['name']}=={record['version']}"
            for record in _distribution_records().values()
        )
    )


# Bump when the recipe below changes what actually lands in an environment.
# The key hashes the *inputs*; without this, a policy change (as when VENV2
# stopped installing nine hardcoded packages and started mirroring the local
# environment) leaves every existing environment matching its old key, so the
# cache serves a stale environment and the new packages are never installed.
ENVIRONMENT_RECIPE_VERSION = "4"


def _environment_key(
    python_version: str,
    requirements: Dict[str, str],
    config: Optional[ClusterConfig] = None,
    cpu_torch: bool = False,
) -> str:
    """A short, stable name for an environment with these exact contents.

    Two calls asking for the same Python version, the same requirements and the
    same install policy get the same key, so the environment is built once and
    reused. Any difference produces a different key, so environments are never
    silently shared between jobs that need different packages.

    ``cpu_torch`` (torch from :data:`TORCH_CPU_INDEX`) is part of it: a work
    directory on a shared filesystem may be used from a host with a GPU and
    from one without, and neither may reuse the other's torch.
    """
    excluded = sorted(
        str(name).lower() for name in (getattr(config, "excluded_packages", None) or [])
    )
    extra = sorted(
        str(spec) for spec in (getattr(config, "cluster_packages", None) or [])
    )
    # In the order given: these are commands, and they run in that order.
    post_install = [
        str(cmd) for cmd in (getattr(config, "venv_post_install_commands", None) or [])
    ]
    material = "|".join(
        [
            ENVIRONMENT_RECIPE_VERSION,
            python_version,
            ";".join(
                f"{name}=={version}" for name, version in sorted(requirements.items())
            ),
            f"replicate={mirrors_local_environment(config)}",
            "excluded=" + ",".join(excluded),
            "extra=" + ",".join(extra),
            "post=" + "\n".join(post_install),
        ]
        # Only when set, so every environment built before it keeps its key.
        + (["torch_index=cpu"] if cpu_torch else [])
    )
    digest = hashlib.sha256(material.encode()).hexdigest()[:12]
    return f"py{python_version.replace('.', '')}_{digest}"


#: Written into an environment's directory only after every step of its
#: build succeeded. Presence of the directory proves nothing: a build that
#: failed half way leaves one behind, and every later job with the same
#: requirements would otherwise "reuse" it.
_ENV_READY_MARKER = ".clustrix_ready"

#: Beside the marker: the pins that could not be installed on this host, one
#: ``name==version`` per line. Kept on disk so a job that reuses the
#: environment is told the same thing as the job that built it.
_ENV_SKIPPED_FILE = ".clustrix_skipped"

#: Lines the build script prints for the submitting side to read. Its own
#: words, never uv's: what uv prints is not parsed.
_ENV_REUSED_SENTINEL = "clustrix-environment-reused"
_ENV_SKIPPED_SENTINEL = "clustrix-skipped-package"
_ENV_UNRESOLVED_SENTINEL = "clustrix-dependencies-unresolved"
#: Printed when torch could not be installed from :data:`TORCH_CPU_INDEX`
#: and the build went on with the pins as mirrored.
_CPU_TORCH_FAILED_SENTINEL = "clustrix-cpu-torch-unavailable"
_UV_NEEDED_SENTINEL = "clustrix-uv-needed"
#: A step of the build, reported to the submitting side as it starts, so a
#: build of several minutes is not silent (``_run_environment_build`` logs
#: each one at INFO with the time taken so far).
_ENV_PHASE_SENTINEL = "clustrix-phase"

#: PyTorch's index of CPU-only wheels. PyPI's Linux torch wheel depends on
#: CUDA libraries of several GB; on a host with no NVIDIA GPU they are never
#: used, and downloading them made full-mirror builds outlast the timeout.
TORCH_CPU_INDEX = "https://download.pytorch.org/whl/cpu"

#: The distributions installed from :data:`TORCH_CPU_INDEX` on such a host.
_TORCH_FAMILY = ("torch", "torchvision", "torchaudio")

#: The build script's exit status when the host could not download uv. Any
#: other failure is a failed build; this one has a remedy on this side.
_UV_NEEDED_EXIT_STATUS = 75

#: The one uv release clustrix installs under ``<remote_work_dir>/tools`` and
#: builds every ssh and slurm environment with. A uv already on the host is
#: never looked for.
UV_VERSION = "0.13.10"

_UV_RELEASE_URL = f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}"

#: ``uname -s`` and ``uname -m`` of a host -> the release archive for it and
#: that archive's SHA-256, as published beside it in the release. An archive
#: is used only after its digest has been compared with this one, wherever
#: it was downloaded.
UV_ARCHIVES: Dict[Tuple[str, str], Tuple[str, str]] = {
    ("Linux", "x86_64"): (
        "uv-x86_64-unknown-linux-musl.tar.gz",
        "5597970380083a340b7983af05a84824b4db1c62b7059c796935b7fd6dc95fd2",
    ),
    ("Linux", "aarch64"): (
        "uv-aarch64-unknown-linux-musl.tar.gz",
        "68174084fe40b6300361c5b2038066120dc62c92920c22a0f31f6fc74b066b57",
    ),
    ("Darwin", "arm64"): (
        "uv-aarch64-apple-darwin.tar.gz",
        "e419bf07533bdbf48795fc793601c834dd79db57a8c49ce8e25cfe3a8639958d",
    ),
    ("Darwin", "x86_64"): (
        "uv-x86_64-apple-darwin.tar.gz",
        "153e03197588204c04fc4c81cc4bafbfa4280222a385e4ee36a87aeec0ae63b4",
    ),
}


def _write_remote_file(
    ssh_client, remote_path: str, content: Union[str, bytes]
) -> None:
    """Write ``content`` to ``remote_path`` over SFTP.

    Used for anything multi-line or binary. Shell heredocs cannot be composed
    into a ``cmd && cmd`` chain, and quoting a long payload into ``echo``
    invites the exact escaping bugs that are hardest to notice: the command
    succeeds and the file holds something subtly wrong.
    """
    data = content.encode() if isinstance(content, str) else content
    sftp = ssh_client.open_sftp()
    try:
        with sftp.open(remote_path, "wb") as handle:
            handle.write(data)
    finally:
        sftp.close()


def _module_load_prefix(config: Optional[ClusterConfig]) -> str:
    """``module load`` commands to run ahead of the environment build.

    Python does not come from a module -- clustrix installs its own -- but a
    package that is built from source on the host may need the compiler or
    library a module provides, and the job script, which does load the
    modules, then runs against an environment built without them. Only the
    module loads are replayed here: ``pre_execution_commands`` are the user's
    own per-job commands and are not safe to run twice.
    """
    return "".join(f"{line}; " for line in module_load_lines(config))


def _work_root(job_dir: str) -> str:
    """``remote_work_dir`` as resolved on the host, from one of its job directories."""
    return posixpath.dirname(job_dir.rstrip("/"))


def _tools_root(job_dir: str) -> str:
    """Where uv, its cache and the Python it downloads live.

    Under ``remote_work_dir``, beside the job directories: nothing clustrix
    builds an environment with is written anywhere else on the host.
    """
    return f"{_work_root(job_dir)}/tools"


def _virtualenv_cache_root(work_dir: str, env_key: str) -> str:
    """Where the shared virtualenv pair for ``env_key`` lives.

    Beside the job directories rather than inside one. Built inside the job
    directory, every submission created two virtualenvs and reinstalled the
    whole environment into them before any user code ran, and
    ``cleanup_on_success`` then deleted them.
    """
    return f"{_envs_root(work_dir)}/{env_key}"


def _envs_root(job_dir: str) -> str:
    """The directory every environment pair is built in."""
    return f"{_work_root(job_dir)}/envs"


def _environment_root(
    job_dir: str,
    requirements: Dict[str, str],
    config: ClusterConfig,
    cpu_torch: bool = False,
) -> str:
    """The environment pair this interpreter and ``requirements`` build."""
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return _virtualenv_cache_root(
        job_dir, _environment_key(python_version, requirements, config, cpu_torch)
    )


def job_wants_cpu_torch(
    ssh_client, requirements: Dict[str, str], config: ClusterConfig
) -> bool:
    """Whether this host's environment for ``requirements`` takes CPU torch.

    Part of the environment's key, so it is decided once per environment and
    handed to both :func:`build_directories` and
    :func:`setup_two_venv_environment`.
    """
    return _wants_cpu_torch(
        ssh_client, _mirrored_requirements(requirements, config), config
    )


def build_directories(
    job_dir: str,
    requirements: Dict[str, str],
    config: ClusterConfig,
    cpu_torch: bool = False,
) -> Tuple[str, str, str]:
    """``tools/``, ``envs/`` and the environment: what the build runs from.

    Outermost first. ``SchedulerManager`` has each proven private, or
    renamed away and made anew
    (``ConnectionManager.private_build_directory``), before the build runs,
    which leaves them 0700; the build script's own check
    (:func:`_private_directory_lines`) is then a backstop.
    """
    return (
        _tools_root(job_dir),
        _envs_root(job_dir),
        _environment_root(job_dir, requirements, config, cpu_torch),
    )


def _uv_archive_path(job_dir: str, archive: str) -> str:
    """Where the build script looks for a uv archive before downloading one."""
    return f"{_tools_root(job_dir)}/uv-{UV_VERSION}/{archive}"


def _mirrored_requirements(
    requirements: Dict[str, str], config: Optional[ClusterConfig]
) -> Dict[str, str]:
    """The packages to install in the execution environment.

    ``requirements`` less the serializers (which are installed on their own,
    first) and anything in ``excluded_packages``. Which set ``requirements``
    is -- the whole local environment, or only what the job was found to use
    -- is the submitter's choice; see :func:`job_requirements`.
    """
    excluded = {
        str(name).lower() for name in (getattr(config, "excluded_packages", None) or [])
    }
    return {
        k: v
        for k, v in requirements.items()
        if k not in _ESSENTIAL_PACKAGES and k.lower() not in excluded
    }


def _installed_requires(name: str) -> List[str]:
    """The ``Requires-Dist`` lines of the distribution ``name`` installed here."""
    record = _distribution_records().get(_canonical_package_name(name))
    return list((record["dist"].requires or []) if record else [])


def _is_cuda_only(name: str) -> bool:
    """A distribution that holds CUDA libraries or GPU kernels and nothing else.

    torch 2.15 on Linux requires ``nvidia-*``, ``cuda-toolkit``,
    ``cuda-bindings``, ``cuda-pathfinder`` and ``triton``.
    """
    canonical = _canonical_package_name(name)
    return canonical.startswith(("nvidia-", "cuda-")) or canonical in (
        "triton",
        "pytorch-triton",
    )


def _requirement_name(requirement: str) -> Optional[str]:
    """The distribution a ``Requires-Dist`` line names, unless it is an extra's."""
    spec, _, marker = requirement.partition(";")
    if re.search(r"\bextra\b", marker):
        return None
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
    return _canonical_package_name(match.group(1)) if match else None


def cuda_only_for_torch(
    pins: Dict[str, str], requires: Callable[[str], List[str]]
) -> Set[str]:
    """The pins in ``pins`` that are there only for a CUDA build of torch.

    A Linux torch from PyPI requires a dozen ``nvidia-*`` distributions and
    ``triton``; following its ``Requires-Dist`` (or mirroring a Linux
    environment) puts several GB of them into the set. The CPU-only torch
    needs none of them. They are dropped only if nothing else in ``pins``
    -- other than torch, torchvision, torchaudio and each other -- requires
    them, so a package that uses CUDA itself keeps what it needs.

    Args:
        pins: Distribution name -> version, as mirrored.
        requires: Name -> its ``Requires-Dist`` lines (the installed
            metadata: :func:`_installed_requires`).
    """
    candidates = {name for name in pins if _is_cuda_only(name)}
    family = {name for name in pins if _canonical_package_name(name) in _TORCH_FAMILY}
    while True:
        needed = {
            wanted
            for name in pins
            if name not in family and name not in candidates
            for wanted in map(_requirement_name, requires(name))
            if wanted
        }
        kept = {name for name in candidates if _canonical_package_name(name) in needed}
        if not kept:
            return candidates
        candidates -= kept


class _BuildPins(NamedTuple):
    """What an environment build installs into the execution environment."""

    #: Installed as one set (after ``torch`` when that comes from the CPU index).
    mirrored: Dict[str, str]
    #: torch, torchvision, torchaudio for :data:`TORCH_CPU_INDEX`; else empty.
    cpu_torch: Dict[str, str]
    #: The set as it would be without the CPU index: installed instead when
    #: the CPU index cannot provide torch.
    without_cpu_torch: Dict[str, str]


def _build_pins(
    requirements: Dict[str, str],
    config: Optional[ClusterConfig],
    cpu_torch: bool,
    requires: Callable[[str], List[str]] = _installed_requires,
) -> _BuildPins:
    """Split the job's packages into the sets the build script installs.

    With ``cpu_torch``, the torch family is pinned at its public version
    (``2.15.0+cu132`` locally is ``2.15.0`` -- ``2.15.0+cpu`` -- on the CPU
    index, which has no ``+cu132``; written verbatim it failed the whole
    build), and what only a CUDA torch needs is left out
    (:func:`cuda_only_for_torch`). The rest keeps ``torch==<public>``, which
    the CPU build satisfies, so a package that depends on torch (accelerate,
    timm) does not pull PyPI's CUDA build back in.
    """
    full = _mirrored_requirements(requirements, config)
    family = {
        name: version.split("+")[0]
        for name, version in full.items()
        if _canonical_package_name(name) in _TORCH_FAMILY
    }
    if not cpu_torch or not family:
        return _BuildPins(full, {}, full)
    dropped = cuda_only_for_torch(full, requires)
    mirrored = {
        name: family.get(name, version)
        for name, version in full.items()
        if name not in dropped
    }
    return _BuildPins(mirrored, family, full)


def _private_directory_lines(directory: str) -> List[str]:
    """Shell that creates ``directory`` for this account alone, or stops.

    ``tools/`` and ``envs/`` sit at predictable paths under
    ``remote_work_dir``, which on a cluster is often a shared directory
    other users can write to. Whatever is in them is run as the submitting
    user -- the uv binary, the downloaded Python, both environments -- so a
    directory another user created first, or can write into, would hand
    them the job, its payload and its signing key. It is created mode 0700;
    one that already exists is used only if the directory it resolves to --
    through any symbolic link -- is one this account owns and neither its
    group nor others can write to, and it is then made 0700 too.

    A link is judged by where it leads rather than refused: only someone who
    can write the parent can retarget it, and they could as well rename a
    real directory away, so refusing links would protect nothing more.

    This is not where whose write is trusted is decided: before the build,
    ``SchedulerManager`` has each of :func:`build_directories` proven
    private or renamed away and made anew, 0700, so this check refuses
    only a directory changed between the two.
    """
    return [
        f"_cx_dir={shlex.quote(directory)}",
        'mkdir -p -m 700 "$_cx_dir"',
        '_cx_dir=$(cd -P "$_cx_dir" && pwd)',
        '_cx_mode=$(ls -ld "$_cx_dir" | cut -c1-10)',
        'if [ ! -d "$_cx_dir" ] || [ ! -O "$_cx_dir" ]; then',
        '  echo "clustrix: $_cx_dir is not a directory this account owns, '
        "so nothing in it can be trusted to run as you. Remove it, or set "
        'remote_work_dir to a directory of your own." >&2',
        "  exit 1",
        "fi",
        'case "$_cx_mode" in',
        "  ?????w????|????????w?)",
        '    echo "clustrix: $_cx_dir can be written to by other users '
        "($_cx_mode), so anything in it could have been replaced. Remove it, "
        'or set remote_work_dir to a directory of your own." >&2',
        "    exit 1 ;;",
        "esac",
        'chmod 700 "$_cx_dir"',
    ]


def _uv_bootstrap_lines(tools_root: str) -> List[str]:
    """Shell that leaves ``$_cx_uv`` naming a verified uv under ``tools_root``.

    Nothing on the host is asked for a uv or a Python. The archive is
    downloaded with ``curl`` or ``wget``; where neither can reach the
    release, the script prints :data:`_UV_NEEDED_SENTINEL` with the archive's
    name and stops with :data:`_UV_NEEDED_EXIT_STATUS`, and the submitting
    side uploads the archive to the path this looks at first.

    The archive's SHA-256 is compared with :data:`UV_ARCHIVES` on **every**
    run, and the binary is unpacked from that verified archive every time.
    A uv already in place used to be run without any check, so whoever could
    put a file at that predictable path chose the program the build ran. An
    archive that differs is deleted and not used.

    The binary appears under its final name by a rename, so a second job
    never sees it half written.
    """
    uv_dir = f"{tools_root}/uv-{UV_VERSION}"
    cases = []
    for (system, machine), (archive, digest) in UV_ARCHIVES.items():
        cases.append(
            f'  "{system} {machine}") _cx_archive={archive}; _cx_sha={digest} ;;'
        )
    return [
        *_private_directory_lines(tools_root),
        # Everything uv writes -- its cache, the Python it downloads -- stays
        # under the work directory, and no configuration file on the host
        # can redirect it or name another Python.
        f"export UV_CACHE_DIR={shlex.quote(tools_root + '/uv-cache')}",
        f"export UV_PYTHON_INSTALL_DIR={shlex.quote(tools_root + '/python')}",
        "export UV_PYTHON_PREFERENCE=only-managed",
        "export UV_NO_CONFIG=1",
        f"_cx_uv_dir={shlex.quote(uv_dir)}",
        '_cx_uv="$_cx_uv_dir/uv"',
        '_cx_host="$(uname -s) $(uname -m)"',
        'case "$_cx_host" in',
        *cases,
        "*)",
        '  echo "clustrix: no uv build is pinned for this host ($_cx_host), '
        'so no environment can be built on it." >&2',
        "  exit 1 ;;",
        "esac",
        'mkdir -p -m 700 "$_cx_uv_dir"',
        # An archive already at this path was uploaded by the submitting
        # side, or kept by an earlier build. One this script downloads is
        # kept under a name of its own until it is verified, so that two
        # jobs bootstrapping at once never read each other's.
        '_cx_file="$_cx_uv_dir/$_cx_archive"',
        'if [ ! -f "$_cx_file" ]; then',
        '  _cx_file="$_cx_file.part.$$"',
        f'  _cx_url="{_UV_RELEASE_URL}/$_cx_archive"',
        "  if command -v curl >/dev/null 2>&1 && curl -fsSL --connect-timeout 20 "
        '-o "$_cx_file" "$_cx_url"; then',
        "    :",
        "  elif command -v wget >/dev/null 2>&1 && wget -q -T 20 "
        '-O "$_cx_file" "$_cx_url"; then',
        "    :",
        "  else",
        '    rm -f "$_cx_file"',
        f'    echo "{_UV_NEEDED_SENTINEL} $_cx_archive"',
        f"    exit {_UV_NEEDED_EXIT_STATUS}",
        "  fi",
        "fi",
        "if command -v sha256sum >/dev/null 2>&1; then",
        '  _cx_got=$(sha256sum "$_cx_file" | cut -d" " -f1)',
        "elif command -v shasum >/dev/null 2>&1; then",
        '  _cx_got=$(shasum -a 256 "$_cx_file" | cut -d" " -f1)',
        "else",
        '  echo "clustrix: this host has neither sha256sum nor shasum, so the '
        'uv archive cannot be verified and was not used." >&2',
        "  exit 1",
        "fi",
        'if [ "$_cx_got" != "$_cx_sha" ]; then',
        '  rm -f "$_cx_file"',
        '  echo "clustrix: $_cx_archive has SHA-256 $_cx_got, not the '
        '$_cx_sha clustrix expects. It was deleted and not used." >&2',
        "  exit 1",
        "fi",
        'mkdir -p "$_cx_uv_dir/unpack.$$"',
        'tar -xzf "$_cx_file" -C "$_cx_uv_dir/unpack.$$"',
        'mv -f "$_cx_uv_dir/unpack.$$"/*/uv "$_cx_uv"',
        # Kept, verified, for the next run to verify again.
        'if [ "$_cx_file" != "$_cx_uv_dir/$_cx_archive" ]; then '
        'mv -f "$_cx_file" "$_cx_uv_dir/$_cx_archive"; fi',
        'rm -rf "$_cx_uv_dir/unpack.$$"',
    ]


def environment_build_script(
    job_dir: str,
    python_version: str,
    requirements: Dict[str, str],
    config: Optional[ClusterConfig] = None,
    cpu_torch: bool = False,
) -> str:
    """The bash program that builds -- or reuses -- a job's two environments.

    It needs ``bash``, ``tar``, a SHA-256 tool and, unless the archive is
    uploaded, ``curl`` or ``wget``. It does not need a Python, a conda or a uv
    on the host and does not look for one: it installs the pinned uv under
    ``<remote_work_dir>/tools`` (:func:`_uv_bootstrap_lines`), has uv
    download a CPython of exactly ``python_version``, and builds
    ``venv1_serialization`` and ``venv2_execution`` from it under
    ``<remote_work_dir>/envs/<key>``.

    The build runs under an exclusive lock, so five jobs submitted together
    build the environment once and the other four wait for it instead of each
    writing into the same directory. The lock is taken by the downloaded
    Python (``flock`` on an inherited descriptor) and is released by the
    kernel if the build dies. A marker file is written last; its presence,
    not the directory's, is what says the environment is usable.

    The pinned packages are installed as one set. When that fails -- a pin
    with no build for this platform, such as a macOS-only package on a Linux
    host, makes the whole set unsatisfiable -- each pin is installed on its
    own without its dependencies, the ones that fail are recorded in
    :data:`_ENV_SKIPPED_FILE` and printed after
    :data:`_ENV_SKIPPED_SENTINEL`, and the rest are installed once more as a
    set so that dependencies this platform needs and the submitting one does
    not are added. Whether a skipped package matters to a job is decided by
    the submitter: :func:`refuse_uninstallable_imports`.

    Args:
        job_dir: A job directory under ``remote_work_dir``, as resolved on
            the host.
        python_version: ``"major.minor"`` of the submitting interpreter.
        requirements: Distribution name -> version to install.
        config: Cluster configuration.
        cpu_torch: Install the pinned ``torch``/``torchvision``/``torchaudio``
            from :data:`TORCH_CPU_INDEX` first (a host with no NVIDIA GPU;
            see :func:`setup_two_venv_environment`).

    Each step prints :data:`_ENV_PHASE_SENTINEL` and what it is about to do.
    A build stopped part way leaves no marker, so nothing of it is used: the
    next one recreates both environments, from uv's cache under ``tools/``,
    which keeps every package that finished downloading.
    """
    env_root = _virtualenv_cache_root(
        job_dir, _environment_key(python_version, requirements, config, cpu_torch)
    )
    venv1 = shlex.quote(f"{env_root}/venv1_serialization")
    venv2 = shlex.quote(f"{env_root}/venv2_execution")
    ready = shlex.quote(f"{env_root}/{_ENV_READY_MARKER}")
    skipped = shlex.quote(f"{env_root}/{_ENV_SKIPPED_FILE}")
    pins = shlex.quote(f"{env_root}/requirements.txt")
    version = shlex.quote(python_version)
    report_skipped = (
        f"if [ -s {skipped} ]; then sed 's/^/{_ENV_SKIPPED_SENTINEL} /' {skipped}; fi"
    )

    def install(venv: str, what: str) -> str:
        return f'"$_cx_uv" pip install --quiet --python {venv}/bin/python {what}'

    def pinned(package: str) -> str:
        found = requirements.get(package)
        return shlex.quote(f"{package}=={found}" if found else package)

    def step(text: str) -> str:
        return f"echo {shlex.quote(_ENV_PHASE_SENTINEL + ' ' + text)}"

    serializers = " ".join(pinned(pkg) for pkg in _ESSENTIAL_PACKAGES)
    planned = _build_pins(requirements, config, cpu_torch)
    mirrored, torch_pins = planned.mirrored, planned.cpu_torch
    lines = [
        "set -e",
        # Nothing the build writes -- uv, the Python, both environments, the
        # lock and the ready marker -- is readable or writable by anyone else.
        "umask 077",
        _module_load_prefix(config).strip(),
        *_private_directory_lines(posixpath.dirname(env_root)),
        f"mkdir -p {shlex.quote(env_root)}",
        step(f"checking uv {UV_VERSION}"),
        *_uv_bootstrap_lines(_tools_root(job_dir)),
        step(f"installing Python {python_version}"),
        # --no-bin: by default `uv python install` also links the
        # interpreter into ~/.local/bin, which is outside the work directory.
        f'"$_cx_uv" python install --quiet --no-bin {version}',
        f'_cx_python=$("$_cx_uv" python find {version})',
        step("waiting for the environment's lock"),
        f"exec 9>{shlex.quote(env_root + '/.lock')}",
        "\"$_cx_python\" -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'",
        f"if [ -f {ready} ]; then",
        f"  {report_skipped}",
        f"  echo {_ENV_REUSED_SENTINEL}",
        "  exit 0",
        "fi",
        # Never marked ready, so possibly half built: recreated, not resumed.
        # uv's cache keeps every package that finished downloading, so this
        # costs only linking. A package still downloading when a build was
        # stopped is left in the cache as a `.tmp*` directory nothing ever
        # reads again (1 GB after one 120 s attempt at a full mirror); `uv
        # cache prune` removes those. It waits while another uv (another
        # job's build) is using the cache, so it never removes a download in
        # progress; the wait is bounded where `timeout` exists, and a prune
        # that did not happen is no failure.
        f"if [ -d {venv2} ]; then",
        "  " + step("removing what an unfinished earlier build left behind"),
        "  if command -v timeout >/dev/null 2>&1; then "
        '_cx_bound="timeout 60"; else _cx_bound=; fi',
        '  $_cx_bound "$_cx_uv" cache prune --quiet </dev/null >/dev/null 2>&1 '
        "|| true",
        "fi",
        f"rm -rf {venv1} {venv2} {skipped}",
        step("creating the two environments and installing dill and cloudpickle"),
        f'"$_cx_uv" venv --quiet --python {version} {venv1}',
        # --seed: post-install commands and the user's own function may
        # reasonably expect `pip` to exist inside an activated venv.
        f'"$_cx_uv" venv --quiet --seed --python {version} {venv2}',
        # Both environments exchange dill bytes with the submitting process,
        # so both get the versions that process is running where they are
        # known.
        install(venv1, serializers),
        install(venv2, serializers),
    ]

    def pin_file(path: str, chosen: Dict[str, str]) -> List[str]:
        return [
            f"cat > {path} <<'CLUSTRIX_PINS'",
            *(f"{name}=={found}" for name, found in sorted(chosen.items())),
            "CLUSTRIX_PINS",
        ]

    # The set installed below; the CPU-index step may switch it.
    lines.append(f"_cx_pins={pins}")
    if torch_pins:
        torch_file = shlex.quote(f"{env_root}/torch-requirements.txt")
        without = shlex.quote(f"{env_root}/requirements-without-cpu-torch.txt")
        lines += [
            *pin_file(torch_file, torch_pins),
            *pin_file(without, planned.without_cpu_torch),
            step(
                "installing "
                + ", ".join(sorted(torch_pins))
                + f" from the CPU-only index {TORCH_CPU_INDEX}"
            ),
            # The extra index is preferred over the default one, so torch
            # comes from it; what it does not carry comes from PyPI. The pin
            # `torch==2.15.0` is satisfied by `2.15.0+cpu`, so the full set
            # installed next keeps it. If the index cannot provide it
            # (unreachable, no build for this platform), the build goes on
            # as it would have without it -- never stops for it.
            f"if ! {install(venv2, f'--extra-index-url {TORCH_CPU_INDEX} -r {torch_file}')}; then",
            f"  echo {_CPU_TORCH_FAILED_SENTINEL}",
            f"  _cx_pins={without}",
            "fi",
        ]

    if mirrored:
        lines += [
            *pin_file(pins, mirrored),
            step(f"installing {len(mirrored)} packages"),
            "if ! " + install(venv2, '-r "$_cx_pins"') + "; then",
            "  "
            + step(
                "the packages did not install as one set; installing each on its own"
            ),
            f"  : > {skipped}",
            "  while IFS= read -r _cx_pin; do",
            f"    {install(venv2, '--no-deps')} \"$_cx_pin\" "
            f'>/dev/null 2>&1 </dev/null || echo "$_cx_pin" >> {skipped}',
            '  done < "$_cx_pins"',
            f'  grep -vxFf {skipped} "$_cx_pins" > {pins}.kept || true',
            f"  {install(venv2, f'-r {pins}.kept')} || echo {_ENV_UNRESOLVED_SENTINEL}",
            "fi",
        ]

    for package_spec in getattr(config, "cluster_packages", None) or []:
        if isinstance(package_spec, str):
            lines.append(install(venv2, shlex.quote(package_spec)))
        elif isinstance(package_spec, dict) and package_spec.get("package"):
            what = shlex.quote(package_spec["package"])
            if package_spec.get("pip_args"):
                what += f" {package_spec['pip_args']}"
            lines.append(install(venv2, what))

    for cmd in getattr(config, "venv_post_install_commands", None) or []:
        lines.append(f"( . {venv2}/bin/activate && {cmd} )")

    lines += [f"touch {ready}", step("environment ready"), report_skipped]
    return "\n".join(line for line in lines if line) + "\n"


def fetch_uv_archive(archive: str) -> bytes:
    """Download one pinned uv archive on this machine and verify it.

    For a host that cannot reach the release itself. The bytes are returned
    only when their SHA-256 is the one in :data:`UV_ARCHIVES`.

    Raises:
        RuntimeError: when ``archive`` is not one clustrix pins, when it
            cannot be downloaded here either, or when its digest differs.
    """
    import urllib.error
    import urllib.request

    expected = {name: digest for name, digest in UV_ARCHIVES.values()}.get(archive)
    if expected is None:
        raise RuntimeError(
            f"The host asked for {archive!r}, which is not a uv archive "
            f"clustrix pins ({', '.join(name for name, _ in UV_ARCHIVES.values())})."
        )
    url = f"{_UV_RELEASE_URL}/{archive}"
    try:
        # bandit B310: https from a constant prefix; archive in UV_ARCHIVES; digest checked.
        with urllib.request.urlopen(url, timeout=60) as response:  # nosec B310
            data = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            f"The cluster could not download uv {UV_VERSION}, and neither "
            f"could this machine ({url}: {exc}). clustrix builds every ssh "
            "and slurm environment with it, so the job was not submitted."
        ) from exc
    found = hashlib.sha256(data).hexdigest()
    if found != expected:
        raise RuntimeError(
            f"{url} has SHA-256 {found}, not the {expected} clustrix expects. "
            "It was not uploaded."
        )
    return data


def process_tree_kill_command(pid: int) -> str:
    """Shell command that ends the process ``pid`` and everything under it.

    The whole tree, listed before anything is signalled: ``pid`` is a
    shell, and killing only that leaves what it started alive. Killing the
    leaves first is no better -- the shell would move on to its next command
    before its own turn came.
    """
    return f"{_process_tree_signal(pid)} 2>/dev/null; true"


def process_tree_cancel_command(pid: int) -> str:
    """:func:`process_tree_kill_command` that reports whether it worked.

    Prints ``killed`` only when ``kill`` signalled the tree or ``pid`` is
    no longer alive afterwards, and ``unsignalled`` otherwise.
    """
    return (
        f"if {_process_tree_signal(pid)} 2>/dev/null || "
        f"! kill -0 {int(pid)} 2>/dev/null; then echo killed; "
        "else echo unsignalled; fi"
    )


def _process_tree_signal(pid: int) -> str:
    """``kill -TERM`` of ``pid``'s tree, in any POSIX shell.

    No ``--`` before the pids: dash's ``kill`` refuses it ("Illegal number:
    -") and signals nothing, and dash is ``/bin/sh`` -- the login shell
    ``useradd`` gives an account -- on Debian and Ubuntu. What ``--`` guarded
    against is a pid read as an option: every pid here is a positive
    integer (``pgrep`` prints nothing else), and a non-positive one, which
    ``kill`` takes as a process group, is refused.
    """
    pid = int(pid)
    if pid <= 0:
        raise ValueError(f"not a process id: {pid}")
    return (
        '_clustrix_tree() { echo "$1"; for _c in $(pgrep -P "$1"); do '
        '_clustrix_tree "$_c"; done; }; '
        f"kill -TERM $(_clustrix_tree {pid})"
    )


#: Seconds without a new step before the build is reported as still running.
_BUILD_HEARTBEAT_SECONDS = 60


def _run_environment_build(
    ssh_client,
    script_path: str,
    deadline: float,
    timeout: float,
    building: str = "the job's environment",
    advice: str = "",
) -> Tuple[int, str]:
    """Run the build script on the host; its exit status and combined output.

    Each step the script announces (:data:`_ENV_PHASE_SENTINEL`) is logged
    at INFO with the time taken so far, and a build that has been on one
    step for :data:`_BUILD_HEARTBEAT_SECONDS` is reported as still running.

    Args:
        ssh_client: The connection to the host.
        script_path: The build script, already on the host.
        deadline: ``time.monotonic()`` value the build must finish by.
        timeout: The ``venv_setup_timeout`` that deadline came from.
        building: What is being built, for the log and the errors.
        advice: What to try after a timeout, for this build.

    Raises:
        EnvironmentBuildConnectionLost: (a ``ConnectionError``) when the
            connection ends before the script reports an exit status. That
            is not a failed build, and is not reported as one.
        EnvironmentBuildTimeout: (a ``TimeoutError``) at the deadline. The
            build is stopped on the host first, so it does not go on holding
            the environment's lock.
    """
    lost = (
        "The connection to the cluster ended while the job's Python "
        f"environment was being built ({script_path}), so it is not known "
        "whether the build would have succeeded. This is a failure of the "
        "connection, not of the build. Submit again; a build that finished "
        "is reused."
    )
    started = time.monotonic()
    try:
        # The shell prints its pid and then becomes the build, so the pid is
        # the build's and the build can be stopped by it.
        # bandit B601: the script path is shlex-quoted.
        stdin, stdout, stderr = ssh_client.exec_command(  # nosec B601
            f"echo $$; exec bash {shlex.quote(script_path)} 2>&1"
        )
    except (paramiko.SSHException, EOFError, OSError) as exc:
        raise EnvironmentBuildConnectionLost(lost) from exc
    channel = stdout.channel
    received = b""
    reported = 0  # complete lines of output already looked at for steps
    current = "starting"
    last_news = started

    def build_output() -> str:
        """What the build printed, without the pid line in front of it."""
        return received.decode(errors="replace").partition("\n")[2]

    def report_steps() -> None:
        nonlocal reported, current, last_news
        lines = build_output().split("\n")[:-1]  # the last may be partial
        for line in lines[reported:]:
            if line.startswith(_ENV_PHASE_SENTINEL + " "):
                current = line[len(_ENV_PHASE_SENTINEL) + 1 :].strip()
                last_news = time.monotonic()
                logger.info(
                    "Environment build (%.0fs): %s", last_news - started, current
                )
        reported = len(lines)

    while True:
        remaining = deadline - time.monotonic()
        data = None
        if remaining > 0:
            channel.settimeout(min(remaining, _BUILD_HEARTBEAT_SECONDS))
            try:
                data = channel.recv(65536)
            except socket.timeout:
                if deadline - time.monotonic() > 0:
                    now = time.monotonic()
                    if now - last_news >= _BUILD_HEARTBEAT_SECONDS:
                        logger.info(
                            "Environment build (%.0fs): still %s",
                            now - started,
                            current,
                        )
                        last_news = now
                    continue
        if data is None:
            pid = received.partition(b"\n")[0].strip()
            if pid.isdigit():
                try:
                    # bandit B601: process_tree_kill_command takes an int pid.
                    stopping = ssh_client.exec_command(  # nosec B601
                        process_tree_kill_command(int(pid)), timeout=30
                    )[1]
                    stopping.channel.recv_exit_status()
                except (paramiko.SSHException, EOFError, OSError) as exc:
                    logger.warning(
                        "The environment build on the cluster (process %s) "
                        "could not be stopped: %s",
                        pid.decode(),
                        exc,
                    )
            channel.close()
            last = (
                "\n".join(build_output().splitlines()[-5:]).replace(
                    _ENV_PHASE_SENTINEL + " ", "clustrix: "
                )
                or "(nothing yet)"
            )
            raise EnvironmentBuildTimeout(
                f"Building {building} on the cluster took longer than "
                f"venv_setup_timeout ({timeout}s), so the build was stopped "
                f"while {current} and the job was not submitted. Nothing of "
                "the unfinished build will be used: it was never marked "
                "ready, and the next attempt recreates it. Packages that "
                "finished downloading are kept in uv's cache under tools/ "
                "in remote_work_dir and are not downloaded again; one that "
                "was still downloading starts over, and the next build "
                f"removes its partial copy. {advice}"
                f"The build's last output:\n{last}"
            )
        if not data:
            break
        received += data
        report_steps()
    status = channel.recv_exit_status()
    if status == -1:
        raise EnvironmentBuildConnectionLost(
            lost + f" The build's output so far:\n{build_output()}"
        )
    return status, build_output()


def _sentinel_values(output: str, sentinel: str) -> List[str]:
    """What follows ``sentinel`` on each line of ``output`` that starts with it."""
    return [
        line[len(sentinel) :].strip()
        for line in output.splitlines()
        if line.startswith(sentinel + " ")
    ]


#: Printed by :func:`gpu_presence_probe` before ``nvidia-smi``'s status, or
#: ``absent`` when there is no ``nvidia-smi`` to run.
_GPU_PROBE_SENTINEL = "clustrix-gpu-probe"

#: Seconds ``nvidia-smi`` is given on the host, and the connection after it.
_GPU_PROBE_TIMEOUT = 20


def gpu_presence_probe(config: Optional[ClusterConfig]) -> str:
    """Shell that reports whether the host has an NVIDIA GPU.

    ``nvidia-smi -L`` after the configured ``module load`` commands (a
    host may have ``nvidia-smi`` only once a module is loaded), bounded by
    ``timeout`` where the host has it. Read by :func:`read_gpu_presence`.
    """
    smi = "nvidia-smi -L"
    return (
        f"{_module_load_prefix(config)}"
        "if command -v nvidia-smi >/dev/null 2>&1; then "
        "if command -v timeout >/dev/null 2>&1; then "
        f"timeout {_GPU_PROBE_TIMEOUT} {smi}; else {smi}; fi; "
        f'echo "{_GPU_PROBE_SENTINEL} $?"; '
        f'else echo "{_GPU_PROBE_SENTINEL} absent"; fi'
    )


def read_gpu_presence(output: str) -> Optional[bool]:
    """What :func:`gpu_presence_probe` printed: GPU, no GPU, or ``None``.

    ``None`` -- not known -- for anything but a clear answer: ``nvidia-smi``
    that failed, timed out, or printed nothing that ends the probe.
    """
    status = _sentinel_values(output, _GPU_PROBE_SENTINEL)
    if not status:
        return None
    if status[-1] == "absent":
        return False
    if status[-1] != "0":
        return None
    return any(line.startswith("GPU ") for line in output.splitlines())


def _wants_cpu_torch(
    ssh_client, mirrored: Dict[str, str], config: Optional[ClusterConfig]
) -> bool:
    """Whether torch should come from :data:`TORCH_CPU_INDEX` on this host.

    ``torch_index="cpu"`` says so for any backend; ``"pypi"`` never. With
    the default ``"auto"`` only an ``ssh`` host, where the environment is
    built on the machine the job runs on, and only when
    :func:`gpu_presence_probe` says it has no NVIDIA GPU
    (``CUDA_VISIBLE_DEVICES`` is not consulted: it hides GPUs that are
    there). A SLURM environment is built on the login node, which often has
    no GPU when the compute nodes do, so there it takes ``torch_index="cpu"``.
    A probe that fails or times out keeps torch as pinned.
    """
    if not any(_canonical_package_name(name) in _TORCH_FAMILY for name in mirrored):
        return False
    choice = getattr(config, "torch_index", "auto") or "auto"
    if choice != "auto":
        return choice == "cpu"
    if getattr(config, "cluster_type", None) != "ssh":
        return False
    host = getattr(config, "cluster_host", None) or "the host"
    try:
        # bandit B601: the module names in the probe are shlex-quoted.
        _, stdout, _ = ssh_client.exec_command(  # nosec B601
            gpu_presence_probe(config), timeout=_GPU_PROBE_TIMEOUT + 10
        )
        output = stdout.read().decode(errors="replace")
    except (socket.timeout, paramiko.SSHException, EOFError, OSError) as exc:
        output = ""
        logger.debug("The GPU probe on %s did not finish: %s", host, exc)
    present = read_gpu_presence(output)
    if present is None:
        logger.info(
            "Whether %s has an NVIDIA GPU could not be told (nvidia-smi failed "
            "or did not answer), so torch is installed as pinned. Set "
            "torch_index='cpu' for the CPU-only build.",
            host,
        )
        return False
    if present:
        return False
    logger.info(
        "%s has no NVIDIA GPU, so torch is installed from the CPU-only "
        "index (%s) rather than PyPI's CUDA build.",
        host,
        TORCH_CPU_INDEX,
    )
    return True


def _build_description(
    python_version: str, count: int, replicating: bool, config: Any
) -> Tuple[str, str]:
    """What an environment build installs, and what to try if it times out."""
    if replicating:
        building = (
            f"the job's Python {python_version} environment: {count} packages, "
            "the whole local environment (replicate_local_environment=True)"
        )
        advice = (
            "Raise venv_setup_timeout to let it finish (a later job reuses "
            "it), or set replicate_local_environment=False to install only "
            "what this job imports. "
        )
    else:
        building = (
            f"the job's Python {python_version} environment: {count} packages, "
            "the ones this job was found to import and their dependencies "
            "(replicate_local_environment=False)"
        )
        advice = (
            "Raise venv_setup_timeout to let it finish (a later job reuses "
            "it), or leave a large package the job does not need out with "
            "excluded_packages. "
        )
    return building, advice


def setup_two_venv_environment(
    ssh_client,
    work_dir: str,
    requirements: Dict[str, str],
    config: Optional[ClusterConfig] = None,
    cpu_torch: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build the two environments a job runs through, on the remote host.

    1. VENV1 holds clustrix's own serializers and moves the job's bytes.
    2. VENV2 holds the caller's packages and runs the function.

    Both are built by :func:`environment_build_script` from a CPython of this
    interpreter's minor version that clustrix downloads, so what the host has
    installed -- a Python, a conda, a uv -- is neither needed nor used.

    When the host cannot download uv, this machine downloads the archive the
    host named, verifies it and uploads it, and the build is run again.

    Args:
        ssh_client: SSH client connection
        work_dir: The job directory on the host
        requirements: Package requirements
        config: Cluster configuration

    Returns:
        The layout the job script is generated from, and
        ``skipped_packages``: the pins (``name==version``) that could not be
        installed on the host.
    """
    if config is None:
        config = get_config()

    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    # From here: the GPU probe counts against venv_setup_timeout too.
    timeout = config.venv_setup_timeout
    deadline = time.monotonic() + timeout
    if cpu_torch is None:
        cpu_torch = _wants_cpu_torch(
            ssh_client, _mirrored_requirements(requirements, config), config
        )
    mirrored = _build_pins(requirements, config, cpu_torch).mirrored
    env_root = _environment_root(work_dir, requirements, config, cpu_torch)
    script_path = f"{work_dir}/clustrix_env_setup.sh"
    _write_remote_file(
        ssh_client,
        script_path,
        environment_build_script(
            work_dir, python_version, requirements, config, cpu_torch
        ),
    )

    replicating = mirrors_local_environment(config)
    building, advice = _build_description(
        python_version, len(mirrored), replicating, config
    )
    logger.info(
        "Preparing %s on %s. A first build downloads everything and can take "
        "minutes; later jobs with the same packages reuse it.",
        building,
        getattr(config, "cluster_host", None) or "the cluster",
    )
    status, output = _run_environment_build(
        ssh_client, script_path, deadline, timeout, building, advice
    )
    if status == _UV_NEEDED_EXIT_STATUS:
        wanted = _sentinel_values(output, _UV_NEEDED_SENTINEL)
        if wanted:
            archive = wanted[-1]
            logger.info(
                "The cluster could not download uv; downloading %s here and "
                "uploading it.",
                archive,
            )
            target = _uv_archive_path(work_dir, archive)
            # Under another name until it is whole: the build script takes
            # a file at `target` to be the complete archive.
            _write_remote_file(
                ssh_client, target + ".upload", fetch_uv_archive(archive)
            )
            # bandit B601: both paths are shlex-quoted.
            stdin, stdout, stderr = ssh_client.exec_command(  # nosec B601
                f"mv -f {shlex.quote(target + '.upload')} {shlex.quote(target)}"
            )
            stdout.channel.recv_exit_status()
            status, output = _run_environment_build(
                ssh_client, script_path, deadline, timeout, building, advice
            )
    if status != 0:
        raise EnvironmentBuildError(
            "Failed to setup two-venv environment. The build script "
            f"({script_path}) ended with:\n" + "\n".join(output.splitlines()[-25:])
        )

    reused = _ENV_REUSED_SENTINEL in output.splitlines()
    skipped = _sentinel_values(output, _ENV_SKIPPED_SENTINEL)
    for pin in skipped:
        logger.warning(
            "%s is installed here but could not be installed on the cluster; "
            "the job's environment is built without it.",
            pin,
        )
    if _CPU_TORCH_FAILED_SENTINEL in output.splitlines():
        logger.warning(
            "torch could not be installed from the CPU-only index (%s), so the "
            "environment was built with the packages as mirrored; a pin with "
            "a local label such as +cu132 is then skipped, each named in a "
            "warning of its own.",
            TORCH_CPU_INDEX,
        )
    if _ENV_UNRESOLVED_SENTINEL in output.splitlines():
        logger.warning(
            "The cluster could not resolve the dependencies of your pinned "
            "packages as one set, so each package was installed at your "
            "version without the dependencies only its platform needs."
        )
    logger.info(
        "%s environments at %s", "Reusing existing" if reused else "Built", env_root
    )
    return {
        "remote_python_version": python_version,
        "venv1_python": f"{env_root}/venv1_serialization/bin/python",
        "venv1_path": f"{env_root}/venv1_serialization",
        "venv2_python": f"{env_root}/venv2_execution/bin/python",
        "venv2_path": f"{env_root}/venv2_execution",
        "environment_reused": reused,
        "skipped_packages": skipped,
    }


def imported_distributions(import_names: Set[str]) -> List[str]:
    """Canonical names of the installed distributions ``import_names`` come from.

    Only the distributions the job's own code imports, not what they depend
    on: :func:`required_distributions` is the closure. Names with no
    distribution are the standard library or the user's own code.
    """
    providers = _import_providers()
    return sorted(
        {
            _canonical_package_name(dist)
            for name in import_names
            for dist in providers.get(name.split(".")[0], [])
        }
    )


def refuse_uninstallable_imports(
    skipped: Sequence[str], imported: Sequence[str]
) -> None:
    """Refuse a job whose own code imports a package the cluster could not install.

    A pin that cannot be installed on the worker's platform is left out of
    the environment, which is right for a package only this machine's
    platform needs and wrong for one the function imports: that job would
    fail on the worker with ``ModuleNotFoundError``.

    Args:
        skipped: ``name==version`` pins the build left out.
        imported: Canonical distribution names the job's code imports, from
            :func:`imported_distributions`.

    Raises:
        RuntimeError: naming every skipped package the job imports.
    """
    wanted = set(imported)
    missing = sorted(
        pin for pin in skipped if _canonical_package_name(pin.split("==")[0]) in wanted
    )
    if missing:
        raise EnvironmentBuildError(
            f"This job imports {', '.join(missing)}, which could not be "
            "installed on the cluster. The job was not submitted. Use a "
            "version that can be installed there, or remove the import from "
            "the code that runs remotely."
        )


def result_key_capture_line(remote_job_dir: str) -> str:
    """Shell line taking the per-job result-signing key off the disk.

    The key arrives as a 0600 file in the job directory rather than in
    job.sh, which is world-readable on some shared filesystems. This line
    reads it into a shell variable that is *not exported* and deletes the
    file, before anything the user wrote runs: the user's function, every
    package it imports, the module loads and the pre-execution commands all
    run without the key in their environment or on disk. Whatever can read
    the key can forge a result that the submitting machine then unpickles,
    so the only program that is handed it is the stage-3 signer, after the
    function has exited (:func:`generate_two_venv_execution_commands`).

    ``read`` is a shell builtin, so the key never appears in a process's
    argument list. Failing to delete the file stops the job: carrying on
    would leave the key where the function can read it.

    The path is quoted: it is an ordinary shell word, and it comes from
    ``config.remote_work_dir``, so an unquoted ``$(...)`` in that setting ran
    as a command inside the very line meant to protect the key.
    """
    key_file = shlex.quote(f"{remote_job_dir}/{JOB_RESULT_KEY_NAME}")
    return (
        f"_clustrix_key=; if [ -e {key_file} ]; then "
        f"IFS= read -r _clustrix_key < {key_file}; "
        f"rm -f {key_file} || exit 1; fi"
    )


#: Where the two module systems in use install the script that defines the
#: ``module`` shell function. Environment Modules first, then Lmod.
_MODULE_INIT_SCRIPTS = (
    "/etc/profile.d/modules.sh",
    "/usr/share/modules/init/bash",
    "/etc/profile.d/lmod.sh",
    "/etc/profile.d/z00_lmod.sh",
    "/usr/share/lmod/lmod/init/bash",
)


def module_load_lines(config) -> list:
    """Shell lines that load ``config.module_loads``, or stop saying why not.

    ``module`` is a shell function that login shells get from a profile
    script. clustrix reaches the cluster over an SSH exec channel, which is
    not a login shell, and a batch job submitted from there inherits that
    same bare environment -- so ``module load`` was "command not found" in
    the job, the script carried on regardless, and the function ran with
    whatever Python happened to be on PATH. The first line defines the
    function when the shell does not have it; each load then stops the
    script if it fails, because everything after it assumes the module.

    Entries stay unquoted: the module name is ``module``'s bare argument, so
    quoting would change what is loaded. They are validated against a strict
    allowlist instead, and a metacharacter is refused by name.
    """
    names = []
    for module in getattr(config, "module_loads", None) or []:
        if not str(module).strip():
            # The widget's textarea yields blank lines; `module load ` is not
            # an error worth refusing a job over.
            continue
        names.append(validate_shell_fragment("module_loads", str(module).strip()))
    if not names:
        return []
    lines = [
        "if ! type module >/dev/null 2>&1; then for _clustrix_m in "
        + " ".join(_MODULE_INIT_SCRIPTS)
        + '; do if [ -r "$_clustrix_m" ]; then . "$_clustrix_m"; break; fi; '
        "done; fi"
    ]
    for name in names:
        lines.append(
            f"module load {name} || {{ echo 'clustrix: module load {name} "
            "failed, so the job was not run. Check module_loads.' >&2; exit 1; }"
        )
    return lines


def quoted_env_value(name: str, value: object) -> str:
    """``value`` quoted for ``export NAME=``; a NUL in it is refused.

    No environment can hold a NUL byte, and ``shlex.quote`` passes one
    through, so the shell that read the line stopped with a syntax error
    ("unexpected EOF while looking for matching ``'``") instead of the job
    starting. The value is not shown: it may be a secret.
    """
    text = str(value)
    if "\0" in text:
        raise ValueError(
            f"clustrix config environment variable {name!r} has a NUL "
            "character in its value, which no environment can hold. Remove it."
        )
    return shlex.quote(text)


def job_environment_variables(config) -> Dict[str, str]:
    """Every variable a job is given, from both settings that name them.

    ``plain_environment_variables`` first, then ``environment_variables``,
    so a name in both takes the value from the latter: the one the user
    kept out of sight is the one they meant to win.
    """
    from .config import split_plain_environment_variable

    variables: Dict[str, str] = dict(
        split_plain_environment_variable(line)
        for line in getattr(config, "plain_environment_variables", None) or ()
    )
    variables.update(getattr(config, "environment_variables", None) or {})
    return variables


def secret_environment_file(config) -> str:
    """The contents of the file that carries ``environment_variables`` to a job.

    ``""`` when there are none. One ``export NAME='value' || return 1``
    line each, the name validated and the value quoted exactly as an inline
    export was; ``return`` ends the sourcing at the first failure with a
    non-zero status, which :func:`secret_environment_load_line` stops on.
    Written by the submitting side over SFTP with mode 0600, never into
    ``job.sh``: the job script is 0644 and the values may be secrets.
    """
    return "".join(
        f"export {validate_env_var_name(name)}={quoted_env_value(name, value)}"
        " || return 1\n"
        for name, value in (
            getattr(config, "environment_variables", None) or {}
        ).items()
    )


def secret_environment_load_line(remote_job_dir: str) -> str:
    """Shell line that sets ``environment_variables`` from their 0600 file.

    Sources the file, then deletes it before anything the user wrote runs,
    so the values are in the job's environment and nowhere on disk -- the
    same treatment as the result key (:func:`result_key_capture_line`).
    The file is deleted whether or not sourcing succeeded; then a failed
    export stops the job, as does a missing file -- including on a rerun
    of the same script (a SLURM requeue, which the job script also asks
    SLURM not to do), since the values were deleted after the first start.
    The script's EXIT trap deletes the file as well, for a shell that dies
    mid-way (:func:`secret_environment_trap_line`).
    """
    path = shlex.quote(secret_environment_path(remote_job_dir))
    return (
        f"if [ ! -f {path} ]; then echo 'clustrix: the file carrying "
        f"environment_variables is not in the job directory (it is deleted "
        f"once read, so a requeued or restarted job cannot be given them "
        f"again: resubmit), so the job was not run.' >&2; exit 1; fi; "
        f". {path}; _clustrix_env_rc=$?; rm -f {path} || exit 1; "
        f'if [ "$_clustrix_env_rc" -ne 0 ]; then echo \'clustrix: setting '
        f"environment_variables failed (see the error above), so the job was "
        f"not run.' >&2; exit 1; fi"
    )


def secret_environment_path(remote_job_dir: str) -> str:
    """Where a job's ``environment_variables`` file is written."""
    return f"{remote_job_dir}/{JOB_SECRET_ENVIRONMENT_NAME}"


def secret_environment_trap_line(remote_job_dir: str) -> str:
    """Name the environment file for the script's EXIT trap to delete.

    The trap itself is the generator's (SLURM's writes the exit record
    too); it runs ``rm -f "$_clustrix_secret_env"``. A variable rather than
    the path inside the trap's single-quoted body, which a path containing a
    quote would break out of.
    """
    path = shlex.quote(secret_environment_path(remote_job_dir))
    return f"_clustrix_secret_env={path}"


def environment_setup_lines(config, remote_job_dir: Optional[str] = None) -> list:
    """The module-load / export / pre-execution lines every generator emits.

    Four script generators each carried their own copy, so a fix to one
    missed the rest. This is also the single place
    where the quote-or-validate decision for these three settings lives:

    * ``module_loads`` entries stay unquoted: ``module`` is a shell function
      and the module name is its bare argument, so quoting would change what
      is loaded. They are validated against a strict allowlist instead, and a
      metacharacter is refused by name.
    * ``environment_variables`` and ``plain_environment_variables`` names
      cannot be quoted -- ``export NAME=``
      needs the bare name -- so they are validated as shell identifiers. The
      values beside them are quoted, which also makes a value containing a
      space work for the first time.
    * ``pre_execution_commands`` are shell commands by definition; quoting or
      restricting them would delete the feature, so they pass through. A user
      who writes a command there is asking for it to run.

    ``environment_variables`` are not written here at all: their values may
    be secrets, and ``job.sh`` is world-readable. They travel in a 0600 file
    (:func:`secret_environment_file`) that one line here sources and
    deletes, which is why ``remote_job_dir`` is required when there are any.
    ``plain_environment_variables`` are declared not secret and stay inline;
    a name in both takes the mapping's value, as before.
    """
    lines: list = module_load_lines(config)
    secret = getattr(config, "environment_variables", None) or {}
    for var, value in job_environment_variables(config).items():
        if var not in secret:
            lines.append(
                f"export {validate_env_var_name(var)}={quoted_env_value(var, value)}"
            )
    if secret:
        secret_environment_file(config)  # a bad name is refused by name first
        if not remote_job_dir:
            raise ValueError(
                "environment_variables are delivered in a file in the job "
                "directory, so environment_setup_lines needs remote_job_dir."
            )
        lines.append(secret_environment_load_line(remote_job_dir))
    for cmd in getattr(config, "pre_execution_commands", None) or []:
        lines.append(cmd)
    return lines


def generate_two_venv_execution_commands(venv1_path: str, venv2_path: str) -> list:
    """
    Generate the standardized two-venv execution commands.

    This centralizes the two-venv logic to eliminate code duplication across
    different cluster types (SLURM, SSH).

    The three stages hand objects to each other through files on disk. Those
    handoffs use dill (falling back to cloudpickle, then stdlib pickle) rather
    than pickle directly: the function being executed is almost always defined
    in the caller's ``__main__``, and stdlib pickle serializes such functions by
    qualified name, which cannot be resolved in a fresh remote interpreter. Both
    venvs get dill and cloudpickle installed by ``setup_two_venv_environment``.

    Args:
        venv1_path: The serialization virtualenv (VENV1).
        venv2_path: The execution virtualenv (VENV2).

    Returns:
        List of command strings for two-venv execution
    """
    # Every use below is an ordinary shell word, so quoting is the right
    # treatment: `source <dir>/...` and `<dir>/.../python -c "` both keep
    # working with the directory quoted, and a `$(...)` in remote_work_dir
    # stops being a command. Two of these sites also *open* a double-quoted
    # `python -c "` string, where an unquoted `"` broke straight out into the
    # shell.
    quoted_venv1 = shlex.quote(venv1_path)
    quoted_venv2 = shlex.quote(venv2_path)

    # Stage 3 always runs, because it is the only program that holds the
    # signing key and so the only one that can sign an error.pkl. It is told
    # how the earlier stages ended, and after one failed it signs the report
    # that stage left (if any) and does nothing else: running on as though
    # it had succeeded replaced the real ending with its own -- a function
    # that called sys.exit(), or was killed, left it to report
    # "result_raw.pkl not found" as though that were the error. The script
    # ends with the failed stage's own exit status.
    record_status = "_clustrix_status=$?"
    end_with_first_failure = (
        "_clustrix_rc=$?; exec 3<&-; "
        '[ "$_clustrix_status" -eq 0 ] || exit "$_clustrix_status"; '
        'exit "$_clustrix_rc"'
    )

    def _serializer_preamble() -> list:
        """Lines binding ``_ser`` to dill, or failing with a reason.

        Falling back to stdlib pickle here was not a degradation, it was a
        different bug: every payload these stages exchange is written by dill,
        and pickle cannot read dill's bytes. The job then died somewhere in
        the unpickler naming neither the missing package nor the real cause.
        """
        return [
            "import pickle",
            "try:",
            "    import dill as _ser",
            "except ImportError:",
            "    try:",
            "        import cloudpickle as _ser",
            "    except ImportError:",
            "        raise RuntimeError(",
            "            'clustrix needs dill (or at least cloudpickle) in this '",
            "            'environment: the function, its arguments and its result '",
            "            'are exchanged as dill bytes, which stdlib pickle cannot '",
            "            'read. Install it on the cluster (pip install dill) and '",
            "            're-submit.')",
        ]

    def _exception_links_lines() -> list:
        """``loop_piece.exception_links`` as lines for a ``python -c "..."``.

        Its docstring is dropped and the rest unparsed, so the code holds
        nothing the shell would read inside double quotes.
        """
        import ast
        import inspect

        from .loop_piece import exception_links

        tree = ast.parse(inspect.getsource(exception_links))
        function = tree.body[0]
        # bandit B101: invariant: our own source; not a check on input.
        assert isinstance(function, ast.FunctionDef)  # nosec B101
        function.body = function.body[1:]  # the docstring
        function.name = "_exception_links"
        source = ast.unparse(function)
        if any(character in source for character in '"`$\\'):
            raise RuntimeError(
                "exception_links cannot be put inside a shell double-quoted string"
            )
        return ["    " + line for line in source.splitlines()]

    def _error_handler(
        stage: str, message: str, signed: bool = False, user_code: bool = False
    ) -> list:
        """Lines recording a stage failure without masking an earlier one.

        Each stage writes its own ``error_<stage>.pkl`` unconditionally, but
        only claims the shared ``error.pkl`` if no earlier stage already did.
        Without this, a stage-1 failure is overwritten by the cascade it
        causes, and the caller is shown the symptom instead of the cause.

        ``error.pkl`` is signed exactly like ``result.pkl``: the caller
        deserializes it with dill, so an unsigned one would make "make the
        job fail" a way to hand the submitting machine arbitrary code. Only
        stage 3 holds the key (``signed``); an earlier stage's report is
        signed by stage 3 once that stage has exited.

        ``user_code``: the stage runs the user's function, and every
        exception it raises is reported -- a ``class Stop(BaseException)``,
        KeyboardInterrupt -- as a direct call would raise it; such a stage
        then ends with status 1. ``sys.exit()`` is not reported: it ends the
        job with the function's status, as it ends a direct call's process.
        SIGTERM, which cancels a job, raises nothing and reports nothing.
        """
        caught = "BaseException" if user_code else "Exception"
        return (
            [f"except {caught} as e:"]
            + (
                [
                    "    if isinstance(e, SystemExit):",
                    "        raise",
                ]
                if user_code
                else []
            )
            + [
                f"    print('{message}', str(e))",
                "    traceback.print_exc()",
                "    import os as _os",
                "    _payload = {"
                "'error': str(e), "
                "'traceback': traceback.format_exc(), "
                f"'stage': '{stage}'"
                "}",
            ]
            + [
                # Ship the exception OBJECT too, so the caller can catch the type
                # the function actually raised instead of a generic RuntimeError.
                # _ser (dill) handles exception classes defined in the caller's
                # __main__; an exception that refuses to serialize at all must not
                # take the error report down with it.
            ]
            + (
                # How the exception's chain links (``__cause__``,
                # ``__context__``, the members of a group): pickle drops
                # those links, and the caller puts them back.
                _exception_links_lines()
                + [
                    "    _payload['exception_chain'] = _exception_links(e)",
                    "    try:",
                    "        _ser.dumps(_payload['exception_chain'], protocol=4)",
                    "    except Exception:",
                    "        _payload['exception_chain'] = None",
                ]
                if user_code
                else []
            )
            + [
                "    try:",
                "        _blob = _ser.dumps(dict(_payload, exception=e), protocol=4)",
                "    except Exception:",
                "        _payload.pop('exception_chain', None)",
                "        _blob = pickle.dumps(_payload, protocol=4)",
                f"    with open('error_{stage}.pkl', 'wb') as f:",
                "        f.write(_blob)",
                "    if not _os.path.exists('error.pkl'):",
                "        with open('error.pkl', 'wb') as f:",
                "            f.write(_blob)",
            ]
            + (
                payload_signing_lines("_blob", "error.pkl", indent="        ")
                if signed
                else []
            )
            + (
                [
                    "    if not isinstance(e, Exception):",
                    "        sys.exit(1)",
                ]
                if user_code
                else []
            )
            + [
                "    raise",
            ]
        )

    return (
        [
            "# Two-venv approach for cross-version compatibility",
            "# VENV1: Serialization/deserialization with compatible Python",
            "# VENV2: Function execution with proper environment",
            "",
            "# Step 1: Use VENV1 to deserialize function data",
            f". {quoted_venv1}/bin/activate || exit 1",
            'python -c "',
        ]
        + _serializer_preamble()
        + [
            "import sys",
            "import traceback",
            "",
            "print('VENV1 - Reading function data')",
            "print('Python version:', sys.version)",
            "",
            "try:",
            "    with open('function_data.pkl', 'rb') as f:",
            "        data = pickle.load(f)",
            "    ",
            "    # The function, its arguments and (in stage 3) its result are",
            "    # handed on as bytes and never rebuilt here. This environment",
            "    # holds clustrix's serializers and nothing else, so rebuilding",
            "    # them needed every package they touch: a numpy array as an",
            "    # argument or a return value died in this stage on",
            "    # ModuleNotFoundError. Re-serializing the rebuilt function also",
            "    # dropped every project-local module the caller had embedded by",
            "    # value. VENV2 is the one place the user's objects exist.",
            "    _handoff = {}",
            "    for _name in ('function', 'args', 'kwargs'):",
            "        if not isinstance(data.get(_name), bytes):",
            "            raise ValueError('function_data.pkl has no serialized ' + _name)",
            "        _handoff[_name + '_bytes'] = data[_name]",
            "    _handoff['local_modules_bytes'] = data.get('local_modules')",
            "    with open('function_deserialized.pkl', 'wb') as f:",
            "        _ser.dump(_handoff, f, protocol=4)",
            "    ",
            "    print('VENV1 - Function data prepared for VENV2 using', _ser.__name__)",
            "    ",
        ]
        + _error_handler("venv1_deserialize", "VENV1 - Error during deserialization:")
        + [
            '"',
            record_status,
            "",
            "# Step 2: Use VENV2 to execute the function",
            "deactivate",
            'if [ "$_clustrix_status" -eq 0 ]; then',
            f". {quoted_venv2}/bin/activate || exit 1",
            f'{quoted_venv2}/bin/python -c "',
        ]
        + _serializer_preamble()
        + [
            "import sys",
            "import traceback",
            "",
            "print('VENV2 - Executing function')",
            "print('Python version:', sys.version)",
            "",
            "# A SIGINT the job receives (scancel --signal=INT, an administrator)",
            "# is not the user's error: a function that swallowed it still fails.",
            "_interrupted = []",
            "",
            "try:",
            "    import os",
            "    if not os.path.exists('function_deserialized.pkl'):",
            "        raise FileNotFoundError('function_deserialized.pkl not found - VENV1 deserialization may have failed')",
            "    with open('function_deserialized.pkl', 'rb') as f:",
            "        exec_data = _ser.load(f)",
            "    ",
        ]
        + local_module_registration_lines("exec_data.get('local_modules_bytes')")
        + [
            "    # The caller's own bytes: dill first, cloudpickle when dill",
            "    # cannot, which is the order the caller's serializer uses. When",
            "    # neither can, both reasons are reported -- they usually differ,",
            "    # and dill's tends to name the object it could not rebuild.",
            "    try:",
            "        func = _ser.loads(exec_data['function_bytes'])",
            "    except Exception as _first:",
            "        try:",
            "            import cloudpickle",
            "            func = cloudpickle.loads(exec_data['function_bytes'])",
            "        except Exception as _second:",
            "            raise RuntimeError(",
            "                'Could not deserialize the function on the worker. '",
            "                + _ser.__name__ + ' said ' + type(_first).__name__ + ': ' + str(_first)",
            "                + '; cloudpickle said ' + type(_second).__name__ + ': ' + str(_second)",
            "            ) from _second",
            "    args = _ser.loads(exec_data['args_bytes'])",
            "    kwargs = _ser.loads(exec_data['kwargs_bytes'])",
        ]
        + shipped_code_in_pools_lines()
        + [
            "    ",
            "    # Execute the function",
            "    import signal as _signal",
            "    def _on_sigint(_signum, _frame):",
            "        _interrupted.append(_signum)",
            "        raise KeyboardInterrupt",
            "    if _signal.getsignal(_signal.SIGINT) is not _signal.SIG_IGN:",
            "        _signal.signal(_signal.SIGINT, _on_sigint)",
            "    result = func(*args, **kwargs)",
            "    if _interrupted:",
            "        raise KeyboardInterrupt",
            "    print('Function execution completed successfully')",
            "    ",
            "    # Save result for VENV1 to serialize",
            "    with open('result_raw.pkl', 'wb') as f:",
            "        _ser.dump(result, f, protocol=4)",
            "    ",
        ]
        + _error_handler(
            "venv2_execute", "VENV2 - Error during execution:", user_code=True
        )
        + [
            '"',
            record_status,
            "deactivate",
            "fi",
            "",
            "# Step 3: Use VENV1 to sign the result, or the earlier stage's",
            "# error report. The key reaches this program, and no other, on",
            "# descriptor 3, after the function's process has exited.",
            f". {quoted_venv1}/bin/activate || exit 1",
            'export CLUSTRIX_STAGE_STATUS="$_clustrix_status"',
            'exec 3<<<"$_clustrix_key"',
            'python -c "',
        ]
        + _serializer_preamble()
        + [
            "import os",
            "import sys",
            "import traceback",
            "try:",
            "    with open(3) as _keyf:",
            "        _CLUSTRIX_KEY = _keyf.read().strip()",
            "except OSError:",
            "    _CLUSTRIX_KEY = ''",
            "_status = int(os.environ.pop('CLUSTRIX_STAGE_STATUS', '1') or 1)",
            "",
            "if _status != 0:",
            "    # An earlier stage failed. Sign the report it left, and end",
            "    # with its status; there is no result to sign.",
            "    if os.path.exists('error.pkl'):",
            "        with open('error.pkl', 'rb') as f:",
            "            _blob = f.read()",
        ]
        + payload_signing_lines("_blob", "error.pkl", indent="        ")
        + [
            "    sys.exit(_status)",
            "",
            "print('VENV1 - Signing result')",
            "",
            "try:",
            "    if not os.path.exists('result_raw.pkl'):",
            "        raise FileNotFoundError('result_raw.pkl not found - VENV2 execution may have failed')",
            "    # Bytes in, the same bytes out: see stage 1 for why the result",
            "    # is not rebuilt in this environment.",
            "    with open('result_raw.pkl', 'rb') as f:",
            "        _payload_bytes = f.read()",
            "    # Moved, not copied: a copy kept the result on the cluster twice.",
            "    os.replace('result_raw.pkl', 'result.pkl')",
            "    ",
            "    # Tag the result so the caller can tell it apart from anything",
            "    # else that may have been written into this directory. Loading a",
            "    # pickle executes code, so the caller must not do it on trust.",
        ]
        + payload_signing_lines("_payload_bytes", "result.pkl")
        + [
            "    ",
            "    print('Result serialized successfully')",
            "    ",
        ]
        + _error_handler(
            "venv1_serialize",
            "VENV1 - Error during result serialization:",
            signed=True,
        )
        + [
            '"',
            end_with_first_failure,
            "",
        ]
    )


MEMORY_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGTP]?)(i?)B?\s*$", re.I)


def normalize_memory(value: Any, target: str) -> str:
    """Render a memory size in the form a given scheduler accepts.

    Clustrix's own configuration uses human sizes like ``"16GB"``, which is
    not what SLURM's ``--mem`` accepts: it takes a bare number with an
    optional ``K|M|G|T`` suffix, so ``16GB`` is rejected.

    Args:
        value: A size such as ``"16GB"``, ``"512Mi"``, ``16`` (GB assumed).
        target: ``"slurm"``.

    Returns:
        The size spelled the way ``target`` expects it.
    """
    text = str(value).strip()
    match = MEMORY_PATTERN.match(text)
    if not match:
        # Not a shape we recognise. Passing it through unchanged is better
        # than guessing: the scheduler's own error names the real problem.
        logger.warning(
            "Could not parse memory value %r; passing it to %s unchanged.",
            value,
            target,
        )
        return text

    amount, unit = match.group(1), match.group(2).upper()
    if not unit:
        unit = "G"  # a bare number has always meant gigabytes here

    # SLURM takes integers. "1.5GB" would reach it as --mem=1.5G, which it
    # rejects, so round up to the next whole unit rather than emit something
    # that cannot be submitted. Rounding *up* because a job asking for 1.5G
    # and given 1G would be killed.
    if "." in amount:
        import math

        whole = math.ceil(float(amount))
        logger.info(
            "Rounding memory %s%s up to %d%s: schedulers take whole units.",
            amount,
            unit,
            whole,
            unit,
        )
        amount = str(whole)

    if target == "slurm":
        return f"{amount}{unit}"
    return text


def resolve_job_resources(
    job_config: Dict[str, Any], config: ClusterConfig
) -> Dict[str, Any]:
    """Fill in resource keys the caller left out, from the configured defaults.

    The scheduler script generators index job_config["cores"], ["memory"] and
    ["time"] directly, so a caller that omits one gets a bare
    ``KeyError: 'time'`` -- which is what the GPU-detection probe hit, and
    what got swallowed into "Could not detect remote GPU count". The defaults
    exist for exactly this; use them.
    """
    resolved = dict(job_config)
    resolved.setdefault("cores", config.default_cores)
    resolved.setdefault("memory", config.default_memory)
    resolved.setdefault("time", config.default_time)
    return resolved


def create_job_script(
    cluster_type: str,
    job_config: Dict[str, Any],
    remote_job_dir: str,
    config: ClusterConfig,
    job_name: str = DEFAULT_JOB_NAME,
    venv_info: Optional[Dict[str, Any]] = None,
) -> str:
    """Create job submission script for different cluster types.

    ``venv_info`` is the environment the job runs in -- see
    :func:`job_execution_lines`. ``job_name`` is what the scheduler lists
    the job as -- see :func:`scheduler_job_name`. The ``ssh`` backend has no
    scheduler and no use for it.
    """

    job_config = resolve_job_resources(job_config, config)

    if cluster_type == "slurm":
        return _create_slurm_script(
            job_config, remote_job_dir, config, venv_info, job_name
        )
    elif cluster_type == "ssh":
        return _create_ssh_script(job_config, remote_job_dir, config, venv_info)
    else:
        raise ValueError(f"Unsupported cluster type: {cluster_type}")


def local_module_registration_lines(source: str) -> list:
    """Worker lines that make lazily imported project modules importable.

    ``serialize_function`` sends, as a payload of its own, the project-local
    modules that the job's code imports from inside a function body. They are
    placed in ``sys.modules`` before the function is loaded, so the ``import``
    finds them when it runs. ``setdefault``, so a module the worker really
    has is never shadowed.

    Args:
        source: Python expression yielding the payload bytes, or ``None``.
            ``_ser``, the worker's serializer module, must be in scope.
    """
    return [
        f"    _local_modules = {source}",
        "    _shipped_modules = set()",
        "    if _local_modules:",
        "        import sys as _sys",
        "        for _name, _module in _ser.loads(_local_modules).items():",
        "            if _sys.modules.setdefault(_name, _module) is _module:",
        "                _shipped_modules.add(_name)",
    ]


def shipped_code_in_pools_lines() -> list:
    """Worker lines that let ``multiprocessing`` send the job's own code.

    ``multiprocessing`` pickles functions and classes by name, and code that
    travelled by value has none on the worker: its module is not importable
    there, and ``__main__`` is the worker's program rather than the caller's.
    So once the job is loaded, each function and class that no other process
    could import is numbered, and ``multiprocessing``'s pickler writes the
    number. A forked process has the same list, so it finds the very same
    object -- which is what makes a global set by a pool's ``initializer``
    visible to its tasks, as it would be with an importable module. A copy
    pickled by value would have globals of its own.

    They are found in the garbage collector's list of live objects. A search
    of the job's arguments would have to look inside objects of the caller's,
    whose attributes may be computed, and would miss containers it did not
    know.

    Only ``multiprocessing``'s pickler is told. Giving the modules names in
    ``sys.modules`` instead would make joblib's cloudpickle send names to new
    interpreters that cannot import them.

    A process that was spawned, or forked from a fork server, starts without
    the list. That is refused with a ``PicklingError`` where the task is
    sent; a pool whose worker cannot load its task would wait forever. The
    pickler is not told which process it writes to, so one such process of
    ``multiprocessing``'s own is enough to refuse.

    Follows :func:`local_module_registration_lines`, whose
    ``_shipped_modules`` it reads.
    """
    return [
        "    def _number_shipped_code(shipped_modules):",
        "        import copyreg, gc, multiprocessing.reduction, pickle, sys, types",
        "        code, numbers = [], {}",
        "        def importable(name, qualname, o):",
        "            if type(name) is not str or name == '__main__' or name in shipped_modules:",
        "                return False",
        "            found = sys.modules.get(name)",
        "            for part in qualname.split('.'):",
        "                named = issubclass(type(found), (types.ModuleType, type))",
        "                found = vars(found).get(part) if named else None",
        "                if type(found) is staticmethod:",
        "                    found = found.__func__",
        "            return found is o",
        "        def look_at(o):",
        "            if type(o) is types.FunctionType:",
        "                name = o.__module__",
        "            elif issubclass(type(o), type) and type(o) not in copyreg.dispatch_table:",
        "                # Only a class made by a class statement says its module here.",
        "                name = vars(o).get('__module__')",
        "                if name is None:",
        "                    return",
        "            else:",
        "                return",
        "            if not importable(name, o.__qualname__, o):",
        "                numbers[id(o)] = len(code)",
        "                code.append(o)",
        "        for o in gc.get_objects():",
        "            try:",
        "                look_at(o)",
        "            except Exception:",
        "                pass  # a library's class that will not be looked at",
        "        def shipped_code(number):",
        "            return code[number]",
        "        shipped_code.__module__ = '_clustrix_shipped'",
        "        shipped_code.__qualname__ = 'shipped_code'",
        "        module = types.ModuleType('_clustrix_shipped')",
        "        module.shipped_code = shipped_code",
        "        sys.modules['_clustrix_shipped'] = module",
        "        def reducer_override(pickler, o):",
        "            number = numbers.get(id(o))",
        "            if number is None:",
        "                return NotImplemented",
        "            import multiprocessing.context, multiprocessing.process",
        "            spawning = multiprocessing.context.get_spawning_popen()",
        "            started = [c._popen for c in list(multiprocessing.process._children)]",
        "            for popen in [spawning] + started:",
        "                if (",
        "                    type(popen).__module__.startswith('multiprocessing.')",
        "                    and popen.method != 'fork'",
        "                    and (popen is spawning or popen.poll() is None)",
        "                ):",
        "                    raise pickle.PicklingError(",
        "                        repr(o) + ' was sent with the job, and a process started by '",
        "                        + popen.method + ' cannot load it. Use '",
        "                        + 'multiprocessing.get_context(' + repr('fork') + ').'",
        "                    )",
        "            return shipped_code, (number,)",
        "        multiprocessing.reduction.ForkingPickler.reducer_override = reducer_override",
        "    _number_shipped_code(_shipped_modules)",
    ]


def payload_signing_lines(payload_var: str, target: str, indent: str = "    ") -> list:
    """Python lines writing ``<target>.hmac`` beside a payload the caller reads.

    The single place any remote stage tags a file. ``result.pkl`` had one and
    ``error.pkl`` had none, which made "make the job fail" a complete bypass
    of the check: both files end up in ``dill.loads`` on the submitting
    machine, so both must be signed with the per-job key.

    Args:
        payload_var: Name of the Python variable holding the exact bytes that
            were written -- the tag has to cover those, not a re-serialization.
        target: File name that was written, e.g. ``result.pkl``.
        indent: Leading whitespace for the emitted lines.
    """
    return [
        f"{indent}import hashlib as _hashlib",
        f"{indent}import hmac as _hmac",
        f"{indent}if _CLUSTRIX_KEY:",
        f"{indent}    _tag = _hmac.new(_CLUSTRIX_KEY.encode(), {payload_var}, "
        "_hashlib.sha256).hexdigest()",
        f"{indent}    with open('{target}.hmac', 'w') as _sigf:",
        f"{indent}        _sigf.write(_tag)",
    ]


def job_execution_lines(
    remote_job_dir: str,
    venv_info: Optional[Dict[str, Any]],
    setup_lines: Sequence[str],
) -> list:
    """The lines that actually run the user's function in a job script.

    Shared by every scheduler, rather than living inside one generator: the
    now-removed PBS and SGE generators each carried a divergent copy, and
    both therefore missed the two-venv path, the result signing and every
    fix made to the SLURM one.

    The function runs through the two environments clustrix built for it,
    which ``venv_info`` names (:func:`setup_two_venv_environment`). There is
    no other way to run one: a script written without them would run the
    function under whatever ``python`` the host's PATH resolves to. It is
    an argument rather than a field of the configuration because the
    configuration is shared: two submissions on different threads each
    wrote their own environment onto it and could generate a script from
    the other's.

    The signing key is taken off the disk first (:func:`result_key_capture_line`),
    so ``setup_lines`` -- the module loads, variables and pre-execution
    commands from :func:`environment_setup_lines` -- already run without it.

    Args:
        remote_job_dir: Remote working directory for this job.
        venv_info: The layout ``setup_two_venv_environment`` returned.
        setup_lines: The job's environment setup lines.

    Raises:
        RuntimeError: when ``venv_info`` is not given.
    """
    if not venv_info:
        raise RuntimeError(
            "No environment has been built for this job, so there is nothing "
            "to run it in: clustrix runs an ssh or slurm job only through the "
            "environments setup_two_venv_environment() builds on the cluster."
        )
    # `cd` takes an ordinary shell word, so the job directory is quoted. It
    # comes after the setup lines: a pre-execution command may change
    # directory, and the stages find their files relative to this one.
    change_to_job_dir = f"cd {shlex.quote(remote_job_dir)}"
    return [
        result_key_capture_line(remote_job_dir),
        *setup_lines,
        change_to_job_dir,
        *generate_two_venv_execution_commands(
            venv_info["venv1_path"], venv_info["venv2_path"]
        ),
    ]


def _create_slurm_script(
    job_config: Dict[str, Any],
    remote_job_dir: str,
    config: ClusterConfig,
    venv_info: Optional[Dict[str, Any]],
    job_name: str,
) -> str:
    """Create SLURM job script."""

    # #SBATCH lines are read by SLURM itself, not by a shell, so a quoted
    # value would land in the partition name or the output path verbatim.
    # They are validated instead, and anything carrying shell syntax is
    # refused by config key -- `--partition=gpu --wrap='touch /tmp/pwn'` was
    # otherwise a working command injection into the submitted job.
    job_dir = validate_shell_fragment("remote_work_dir", remote_job_dir)
    script_lines = [
        "#!/bin/bash",
        f"#SBATCH --job-name={validate_shell_fragment('job name', job_name)}",
        f"#SBATCH --output={job_dir}/slurm-%j.out",
        f"#SBATCH --error={job_dir}/slurm-%j.err",
        f"#SBATCH --cpus-per-task={validate_shell_fragment('cores', job_config['cores'])}",
        f"#SBATCH --mem="
        f"{validate_shell_fragment('memory', normalize_memory(job_config['memory'], 'slurm'))}",
        f"#SBATCH --time={validate_shell_fragment('time', job_config['time'])}",
    ]

    if job_config.get("partition"):
        partition = validate_shell_fragment("partition", job_config["partition"])
        script_lines.append(f"#SBATCH --partition={partition}")

    if job_config.get("gpus"):
        # --gres rather than --gpus: every SLURM that schedules GPUs at all
        # understands it. The scheduler picks the devices and sets
        # CUDA_VISIBLE_DEVICES in the job.
        script_lines.append(f"#SBATCH --gres=gpu:{int(job_config['gpus'])}")

    # The completion record, written last however the script ends -- the
    # same record the ssh backend's wrapper writes, read the same way
    # (``SchedulerStatusManager``). Once squeue stops listing a job, its
    # presence is what says the job is over and result.pkl and its signature
    # are whole: result.pkl alone exists a moment before its signature, and
    # the words "error" or "traceback" in slurm-*.out are the user's output.
    if getattr(config, "environment_variables", None):
        # The values are deleted once read, so a rerun of this script could
        # not be given them; it would fail at the start. Ask SLURM not to.
        script_lines.append("#SBATCH --no-requeue")

    exit_record = shlex.quote(f"{remote_job_dir}/{JOB_EXIT_NAME}")
    script_lines.append(secret_environment_trap_line(remote_job_dir))
    script_lines.append(
        f"_clustrix_exit_record={exit_record}; trap '_clustrix_end=$?; "
        'rm -f "$_clustrix_secret_env"; '
        'echo "$_clustrix_end" > "$_clustrix_exit_record.tmp" && '
        'mv -f "$_clustrix_exit_record.tmp" "$_clustrix_exit_record"\' EXIT'
    )

    script_lines.extend(
        job_execution_lines(
            remote_job_dir, venv_info, environment_setup_lines(config, remote_job_dir)
        )
    )

    return "\n".join(script_lines)


def _create_ssh_script(
    job_config: Dict[str, Any],
    remote_job_dir: str,
    config: ClusterConfig,
    venv_info: Optional[Dict[str, Any]],
) -> str:
    """Create simple execution script for SSH."""

    # Start with base script structure. `cd` takes a shell word, so the
    # directory is quoted here rather than validated.
    script_lines = [
        "#!/bin/bash",
        f"cd {shlex.quote(remote_job_dir)}",
        "",
    ]

    if job_config.get("cuda_visible_devices") is not None:
        # There is no scheduler to hand out devices on a plain host, so the
        # caller did: each job of a divided loop sees only its own.
        devices = validate_shell_fragment(
            "cuda_visible_devices", job_config["cuda_visible_devices"]
        )
        script_lines.append(f"export CUDA_VISIBLE_DEVICES={devices}")
        script_lines.append("")

    # Before anything that can fail: the EXIT trap deletes the environment
    # file however the script ends (secret_environment_load_line).
    script_lines.append(secret_environment_trap_line(remote_job_dir))
    script_lines.append("""trap 'rm -f "$_clustrix_secret_env"' EXIT""")

    script_lines.extend(
        job_execution_lines(
            remote_job_dir, venv_info, environment_setup_lines(config, remote_job_dir)
        )
    )

    return "\n".join(script_lines)


def gpu_device_groups(devices: Sequence[str], per_job: int, at_most: int) -> List[str]:
    """``CUDA_VISIBLE_DEVICES`` values for jobs that each get ``per_job`` of
    ``devices``, for at most ``at_most`` jobs at a time.

    ``devices`` are the ids the caller may use, as ``CUDA_VISIBLE_DEVICES``
    spells them -- indices or GPU UUIDs -- and they are handed out as they
    are: ``gpu_device_groups(["0", "1", "2", "3"], 1, 8)`` is ``["0", "1",
    "2", "3"]``, four jobs at once however many were allowed;
    ``gpu_device_groups(["4", "5", "6", "7"], 2, 8)`` is ``["4,5", "6,7"]``.
    Fewer devices than one job needs is an error, not an empty list: the
    caller asked for something this machine cannot give.
    """
    if per_job < 1 or at_most < 1:
        raise ValueError("per_job and at_most must be at least 1")
    if len(devices) < per_job:
        raise ValueError(
            f"gpus={per_job} was requested and {len(devices)} GPU(s) were found"
        )
    count = min(at_most, len(devices) // per_job)
    return [
        ",".join(devices[index * per_job : (index + 1) * per_job])
        for index in range(count)
    ]


def one_gpu_per_worker(devices: Sequence[str], workers: int) -> List[str]:
    """``CUDA_VISIBLE_DEVICES`` for each of ``workers`` local workers that
    were not asked for GPUs: one of ``devices`` each, in turn.

    ``one_gpu_per_worker(["0", "1"], 4)`` is ``["0", "1", "0", "1"]``: the
    number of workers is the number of CPUs, so with more workers than GPUs
    the devices are shared, each by as few workers as possible. No devices
    is no assignment.
    """
    if not devices:
        return []
    return [devices[index % len(devices)] for index in range(workers)]


#: ``nvidia-smi`` arguments that list every GPU the driver shows, as
#: ``<index>, <uuid>``. Run here by :func:`local_gpu_devices` and on an ssh
#: host by :func:`remote_gpu_devices`.
GPU_LISTING_ARGUMENTS = ("--query-gpu=index,uuid", "--format=csv,noheader")

#: Printed before the listing by the remote probe, followed by the login
#: environment's ``CUDA_VISIBLE_DEVICES`` when it has one.
_VISIBLE_DEVICES_MARK = "CLUSTRIX-CUDA-VISIBLE-DEVICES"


def usable_gpu_devices(listing: str, visible: Optional[str]) -> List[str]:
    """The device ids a process may use, as it should name them.

    ``listing`` is what ``nvidia-smi`` printed for ``GPU_LISTING_ARGUMENTS``
    (empty when there is no ``nvidia-smi``) and ``visible`` the process's
    ``CUDA_VISIBLE_DEVICES``, ``None`` when it is not set.

    Not set: every listed device, by index. Set -- by a scheduler, a
    container, or the user -- it is the whole answer to "which devices are
    mine", so *that* list is returned, in its order and its spelling
    (indices or ``GPU-...`` UUIDs), and never a device outside it. An entry
    is kept only if the driver lists such a device, and reading stops at
    the first that it does not, which is what CUDA does with the variable.
    An empty value means no devices.
    """
    listed = []
    for line in listing.splitlines():
        index, _, uuid = (part.strip() for part in line.partition(","))
        if index.isdigit():
            listed.append((index, uuid))
    if visible is None:
        return [index for index, _ in listed]
    usable: List[str] = []
    for entry in (part.strip() for part in visible.split(",")):
        known = bool(entry) and any(
            entry == index or (not entry.isdigit() and uuid.startswith(entry))
            for index, uuid in listed
        )
        if not known or entry in usable:
            break
        usable.append(entry)
    return usable


#: What ``nvidia-smi`` listed the first time it was asked in this process,
#: and ``""`` once it was found not to be installed. A divided local loop
#: asks on every call, and a machine's GPUs do not come and go while a
#: Python process runs; a failure that may pass (a timeout, a driver error)
#: is not kept.
_GPU_LISTING: List[str] = []


def local_gpu_devices() -> List[str]:
    """The GPUs this process may use; none without ``nvidia-smi``.

    See :func:`usable_gpu_devices` for how ``CUDA_VISIBLE_DEVICES`` counts;
    it is read on every call, and only the listing is kept
    (``_GPU_LISTING``).
    """
    if not _GPU_LISTING:
        try:
            # bandit B603 B607: argv list, no shell; nvidia-smi with constant arguments.
            listing = subprocess.run(  # nosec B603 B607
                ["nvidia-smi", *GPU_LISTING_ARGUMENTS],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError:
            _GPU_LISTING.append("")
            return []
        except (OSError, subprocess.TimeoutExpired):
            return []
        if listing.returncode != 0:
            return []
        _GPU_LISTING.append(listing.stdout)
    return usable_gpu_devices(_GPU_LISTING[0], os.environ.get("CUDA_VISIBLE_DEVICES"))


#: The listing, preceded by the shell's ``CUDA_VISIBLE_DEVICES`` if it has one.
GPU_PROBE_COMMAND = (
    f"echo {_VISIBLE_DEVICES_MARK} ${{CUDA_VISIBLE_DEVICES+set}} "
    '"$CUDA_VISIBLE_DEVICES"; '
    + " ".join(("nvidia-smi", *GPU_LISTING_ARGUMENTS))
    + " 2>/dev/null; true"
)


def read_gpu_probe(output: str) -> Tuple[str, Optional[str]]:
    """What ``GPU_PROBE_COMMAND`` printed, as ``(listing, visible)`` for
    :func:`usable_gpu_devices`; ``visible`` is ``None`` when the variable
    was not set there."""
    visible: Optional[str] = None
    listing = []
    for line in output.splitlines():
        words = line.split(None, 2)
        if words and words[0] == _VISIBLE_DEVICES_MARK:
            if len(words) > 1 and words[1] == "set":
                visible = words[2] if len(words) > 2 else ""
        else:
            listing.append(line)
    return "\n".join(listing), visible


def remote_gpu_devices(connection) -> List[str]:
    """The GPUs a job started on an ssh host may use; one remote command.

    The command runs in the same kind of shell a job is started from, so a
    ``CUDA_VISIBLE_DEVICES`` exported by the account's login environment is
    the one the job would inherit, and it is honoured the same way.
    """
    output, _ = connection.execute_remote_command(GPU_PROBE_COMMAND)
    return usable_gpu_devices(*read_gpu_probe(output))
