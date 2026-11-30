"""What the calls a divided loop makes do, found before it is divided.

The loop's body, and each function of this project it calls (read from
source, at most ``_DEPTH`` calls deep), is searched for calls. Each is
resolved against what its names hold now -- the loop's own variables, a
function's globals and closure, the builtins -- and named the way
``library_calls.json`` names things: ``numpy.add``,
``logging.Logger.setLevel``, ``builtins.print``. A function or class of
this project is read in turn (a class through the ``__new__``,
``__init__``, ``__post_init__`` and metaclass ``__call__`` its line of
bases gives it; an object through its class's ``__call__``; ``self.m()``
and ``super().m()`` in a method through the class it was reached by);
anything else is looked up in the table, whose longest listed prefix of
the name decides:

* **safe** -- computes, or changes only the objects it is handed or called
  on, which the run-time checks read;
* **stateful** -- changes state of the process that no check reads:
  pyplot's current figure, a logger's level, NumPy's error settings;
* **effects** -- reaches outside the process: files, the network, other
  processes, databases. A method named in ``effect_methods`` (``write``,
  ``savefig``), or starting with one of ``effect_method_prefixes``
  (``to_``, ``read_``) and not listed in ``pure_methods``, counts as one
  whatever it is called on;
* **varies** -- returns something else in another process or at another
  moment whatever earlier iterations did: a process id, a clock, ``id()``,
  a fresh UUID, the working directory;
* **unknown** -- a library call the table does not list.

A name under ``constructors`` is safe to call (the class's constructor)
while its methods are decided by the prefixes: ``pathlib.Path(...)`` is
safe, ``pathlib.Path.write_text`` is not.

A call whose target cannot be told before the loop runs (a function a
variable of the loop holds, the result of another call) is **unresolved**,
unless it is a method whose name is in ``pure_methods`` -- names no common
type uses for anything but computing (``strip``, ``append``, ``sum``).

What a library call is handed may be called by it. ``callable_arguments``
names, by the longest listed prefix, which arguments a listed function may
call -- ``map``, ``sorted``'s ``key``, ``re.sub``'s replacement,
``textwrap.indent``'s predicate, ``"*"`` (any) for ``scipy.optimize``,
``jax`` and the rest; ``callable_method_arguments`` the same by method name
(``apply``, ``sort``), and ``callable_keywords`` (``key``, ``callback``)
for every library call. Each such argument must resolve before the loop
runs and is classified as a call; a loop variable or a computed value
there makes the call unresolved. Any other argument of a library call that
resolves to something callable is classified as a call too, except for the
calls in ``calls_nothing_it_is_handed`` (``isinstance``). A library
function the table does not list is unknown and refuses, whatever it is
handed. So the table must list every listed function that may call an
argument: one it leaves out is the way a loop-chosen callable gets past.

``parallelize.run`` uses the report to decide whether each piece re-runs
the next piece's first iteration (the overlap witness): only when the loop
reaches nothing with effects, nothing that varies, nothing unknown and
nothing unresolved. The witness compares what an iteration wrote in two
processes; a value that varies would differ there by itself.
"""

import ast
import builtins
import dataclasses
import functools
import inspect
import json
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Union,
)

#: How many calls deep the project's functions are read.
_DEPTH = 4

TIERS = ("safe", "stateful", "effects", "varies")
_MISSING = object()

_Key = Union[int, str]


class _Table(NamedTuple):
    tiers: Dict[str, str]
    constructors: FrozenSet[str]
    effect_methods: FrozenSet[str]
    effect_method_prefixes: Tuple[str, ...]
    pure_methods: FrozenSet[str]
    callable_arguments: Dict[str, Tuple[_Key, ...]]
    callable_method_arguments: Dict[str, Tuple[_Key, ...]]
    callable_keywords: Tuple[str, ...]
    calls_nothing_it_is_handed: FrozenSet[str]


@functools.lru_cache(maxsize=1)
def _table() -> _Table:
    data = json.loads(Path(__file__).with_name("library_calls.json").read_text())
    prefixes: Dict[str, str] = {}
    for tier in TIERS:
        for name in data[tier]:
            if prefixes.get(name, tier) != tier:
                raise ValueError(
                    f"library_calls.json lists {name} as {prefixes[name]} and {tier}"
                )
            prefixes[name] = tier
    pure = frozenset(data["pure_methods"])
    effects = frozenset(data["effect_methods"])
    if pure & effects:
        raise ValueError(
            f"library_calls.json lists {sorted(pure & effects)} as pure and effects"
        )
    return _Table(
        prefixes,
        frozenset(data["constructors"]),
        effects,
        tuple(data["effect_method_prefixes"]),
        pure,
        {k: tuple(v) for k, v in data["callable_arguments"].items()},
        {k: tuple(v) for k, v in data["callable_method_arguments"].items()},
        tuple(data["callable_keywords"]),
        frozenset(data["calls_nothing_it_is_handed"]),
    )


def tier_of(dotted: str, constructor: bool = False) -> Optional[str]:
    """The tier of the longest listed prefix of ``dotted``, or None. A
    class's constructor (``constructor``) listed under ``constructors`` is
    safe whatever its methods are."""
    table = _table()
    if constructor and dotted in table.constructors:
        return "safe"
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        found = table.tiers.get(".".join(parts[:end]))
        if found is not None:
            return found
    return None


def is_effect_method(name: str, by_prefix: bool = True) -> bool:
    """Whether a method named ``name`` reaches outside the process. The
    prefixes (``to_``, ``read_``) are for methods of objects, not module
    functions: ``pandas.to_numeric`` computes."""
    table = _table()
    if name in table.effect_methods:
        return True
    return (
        by_prefix
        and name.startswith(table.effect_method_prefixes)
        and name not in table.pure_methods
    )


def is_pure_method(name: str) -> bool:
    return name in _table().pure_methods


def callable_arguments(library: str, method: Optional[str]) -> Tuple[_Key, ...]:
    """Which arguments a call of ``library`` (a method named ``method``,
    when it is one of an object) may call: positions and keyword names, by
    the longest listed prefix of the name; ``"*"`` for any of them. The
    keywords in ``callable_keywords`` (``key``, ``callback``) count for
    every library call."""
    table = _table()
    found: Tuple[_Key, ...] = ()
    parts = library.split(".") if library else []
    for end in range(len(parts), 0, -1):
        listed = table.callable_arguments.get(".".join(parts[:end]))
        if listed is not None:
            found = listed
            break
    if method is not None:
        found += table.callable_method_arguments.get(method, ())
    return found + table.callable_keywords


def is_trusted(name: str, trust: Tuple[str, ...]) -> bool:
    """Whether ``name`` is in one of the packages ``trust`` names:
    ``"mylib"`` covers ``mylib.f`` and ``mylib.sub.g``, not ``mylibx.f``."""
    return any(name == package or name.startswith(package + ".") for package in trust)


def calls_nothing_it_is_handed(library: str) -> bool:
    return library in _table().calls_nothing_it_is_handed


@dataclass
class Calls:
    """Each list holds ``"line N: name()"`` entries."""

    stateful: List[str] = field(default_factory=list)
    effects: List[str] = field(default_factory=list)
    varies: List[str] = field(default_factory=list)
    unknown: List[str] = field(default_factory=list)
    unresolved: List[str] = field(default_factory=list)

    def why_not_divided(self) -> Optional[str]:
        """Why the loop must run in order, or None when it may be divided:
        a call that changes state of the process no check reads, or a
        library call the table does not list."""
        if self.stateful:
            return (
                f"{self.stateful[0]} changes state of the process that no check "
                "reads, so pieces in other processes would each start from their "
                "own and the caller's would not be changed"
            )
        if self.unknown:
            entry = self.unknown[0]
            package = entry.split(": ", 1)[-1].split(".", 1)[0].rstrip("()")
            return (
                f"{entry} is not in clustrix's table of library calls, so what it "
                "changes or reaches cannot be told; if it changes nothing but its "
                "arguments and reaches nothing outside the process, say so with "
                f"@cluster(trust=[{package!r}])"
            )
        return None

    def why_not_witnessed(self) -> Optional[str]:
        """Why re-running an iteration is not safe, or None when it is."""
        for kind, found in (
            ("has effects outside the process", self.effects),
            ("returns something else in each process or at each call", self.varies),
            ("is not in clustrix's table of library calls", self.unknown),
            ("cannot be resolved before the loop runs", self.unresolved),
        ):
            if found:
                return f"{found[0]} {kind}"
        return None


#: A call's target, as written: a list of steps from its root.
#: ("name", id), ("attr", name), ("item", constant key), ("super",) for
#: ``super()``, ("lambda",) for a lambda written there, ("const", value)
#: for a constant, or ("expr",) for any other root (a call's result).
_Path = Tuple[Tuple[Any, ...], ...]


@dataclass(frozen=True)
class Site:
    line: int
    path: _Path
    #: (position or keyword, path) for each argument; ``"*"`` and ``"**"``
    #: for one unpacked.
    arguments: Tuple[Tuple[_Key, _Path], ...] = ()


def _path(node: ast.expr) -> _Path:
    if isinstance(node, ast.Name):
        return (("name", node.id),)
    if isinstance(node, ast.Attribute):
        return _path(node.value) + (("attr", node.attr),)
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return _path(node.value) + (("item", node.slice.value),)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "super"
        and not node.args
        and not node.keywords
    ):
        return (("super",),)
    return (("expr",),)


def _argument(node: ast.expr) -> _Path:
    if isinstance(node, ast.Lambda):
        return (("lambda",),)
    if isinstance(node, ast.Constant):
        return (("const", node.value),)
    return _path(node)


def sites(statements: List[ast.stmt]) -> Tuple[Site, ...]:
    """Every call in ``statements`` whose target is not a lambda written
    there (a lambda's own calls are among the statements' calls)."""
    found = []
    for stmt in statements:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call) and not isinstance(node.func, ast.Lambda):
                arguments: List[Tuple[_Key, _Path]] = []
                for position, arg in enumerate(node.args):
                    if isinstance(arg, ast.Starred):
                        arguments.append(("*", _argument(arg.value)))
                    else:
                        arguments.append((position, _argument(arg)))
                for keyword in node.keywords:
                    arguments.append((keyword.arg or "**", _argument(keyword.value)))
                found.append(Site(node.lineno, _path(node.func), tuple(arguments)))
    return tuple(found)


def local_definitions(statements: List[ast.stmt]) -> Set[str]:
    """Names bound to a function or class defined in ``statements``: their
    calls are among the statements' own."""
    return {
        node.name
        for stmt in statements
        for node in ast.walk(stmt)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }


def local_imports(statements: List[ast.stmt]) -> Dict[str, Tuple[str, Optional[str]]]:
    """Names ``statements`` bind by ``import`` and in no other way, each as
    (module, attribute): ``import os`` is ``("os", None)``, ``from os import
    path as p`` is ``("os", "path")``. A name two imports bind differently
    is left out."""
    from .parallelize import _Stores

    imported: Dict[str, Tuple[str, Optional[str]]] = {}
    clashing: Set[str] = set()

    def bind(name: str, target: Tuple[str, Optional[str]]) -> None:
        if imported.setdefault(name, target) != target:
            clashing.add(name)

    class Bindings(_Stores):
        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                if alias.asname:
                    bind(alias.asname, (alias.name, None))
                else:
                    top = alias.name.split(".")[0]
                    bind(top, (top, None))

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            for alias in node.names:
                if node.level or not node.module or alias.name == "*":
                    self.names.add(alias.asname or alias.name)
                else:
                    bind(alias.asname or alias.name, (node.module, alias.name))

    visitor = Bindings()
    for stmt in statements:
        visitor.visit(stmt)
    return {
        name: target
        for name, target in imported.items()
        if name not in visitor.names and name not in clashing
    }


def _imported_value(target: Tuple[str, Optional[str]]) -> Tuple[bool, Any]:
    """What an import binds, from the modules this process has loaded:
    nothing is imported here, so a module not yet loaded is not found."""
    import sys

    module_name, attribute = target
    module = sys.modules.get(module_name)
    if module is None:
        return False, None
    if attribute is None:
        return True, module
    if hasattr(module, attribute):
        return True, getattr(module, attribute)
    submodule = sys.modules.get(f"{module_name}.{attribute}")
    return (submodule is not None), submodule


def _with_imports(
    lookup: Callable[[str], Tuple[bool, Any]],
    imports: Dict[str, Tuple[str, Optional[str]]],
) -> Callable[[str], Tuple[bool, Any]]:
    def resolve(name: str) -> Tuple[bool, Any]:
        if name in imports:
            return _imported_value(imports[name])
        return lookup(name)

    return resolve


def _is_project(value: Any) -> bool:
    from .utils import _travels_by_value

    return _travels_by_value(value)


def _type_name(kind: type) -> str:
    return f"{kind.__module__}.{kind.__qualname__}"


def _defining_class(owner: Any, method: Optional[str]) -> Optional[type]:
    """The class in whose ``__dict__`` ``owner``'s ``method`` is found --
    ``owner``'s own class's line of bases, or ``owner``'s when it is a
    class -- or None when the attribute is the object's own."""
    if method is None:
        return None
    if not isinstance(owner, type) and method in getattr(owner, "__dict__", {}):
        return None
    kind = owner if isinstance(owner, type) else type(owner)
    for cls in kind.__mro__:
        if method in cls.__dict__:
            return cls
    return None


class _Scope:
    """What the names of one body hold: the loop's, or a project function's."""

    def __init__(
        self,
        lookup: Callable[[str], Tuple[bool, Any]],
        unknowable: Set[str],
        inline: Set[str],
        imports: Dict[str, Tuple[str, Optional[str]]],
        cls: Optional[type] = None,
        defining: Optional[type] = None,
        receiver: Optional[str] = None,
    ) -> None:
        self.lookup = _with_imports(lookup, imports)
        self.unknowable = unknowable - inline - set(imports)
        self.inline = inline
        self.imports = imports
        #: For a method: the class it was reached through, the class that
        #: defines it, and its first parameter (``self``, ``cls``), whose
        #: attributes are looked up on ``cls``.
        self.cls = cls
        self.defining = defining
        self.receiver = receiver


def _mro_lookup(kind: type, name: str) -> Tuple[Optional[type], Any]:
    """The class along ``kind``'s line of bases that defines ``name``, and
    what it stores there (a staticmethod is not unwrapped)."""
    for base in kind.__mro__:
        if name in base.__dict__:
            return base, base.__dict__[name]
    return None, None


def _after(kind: type, defining: type, name: str) -> Tuple[Optional[type], Any]:
    """What ``super().name`` finds, in a method ``defining`` defines, on an
    object of class ``kind``."""
    mro = kind.__mro__
    start = mro.index(defining) + 1 if defining in mro else len(mro)
    for base in mro[start:]:
        if name in base.__dict__:
            return base, base.__dict__[name]
    return None, None


def _is_functools_wrapper(value: Any) -> bool:
    return (
        getattr(value, "__wrapped__", None) is not None
        and type(value).__module__ == "functools"
    )


def _generated(func: types.FunctionType, owner: type, name: str) -> Optional[str]:
    """``"dataclass"`` or ``"namedtuple"`` when ``func`` is the method that
    module wrote for ``owner`` (no source; it only stores the fields)."""
    if func.__code__.co_filename != "<string>":
        return None
    if name == "__init__" and dataclasses.is_dataclass(owner):
        return "dataclass"
    if name == "__new__" and (func.__module__ or "").startswith("namedtuple_"):
        return "namedtuple"
    return None


def _plain_attribute(value: Any) -> bool:
    """What ``getattr_static`` found is what a call reaches, not a
    descriptor that computes something else on access."""
    if isinstance(value, (property, functools.cached_property)):
        return False
    if isinstance(value, (staticmethod, classmethod)) or callable(value):
        # A function, a method descriptor (C or Cython), a class, a cache.
        return True
    return not hasattr(type(value), "__get__")


def _imports_a_loaded_module(value: Any, site: Site) -> bool:
    import importlib
    import sys

    if value is not importlib.import_module or len(site.arguments) != 1:
        return False
    key, path = site.arguments[0]
    return (
        key in (0, "name")
        and path[0][0] == "const"
        and isinstance(path[0][1], str)
        and sys.modules.get(path[0][1]) is not None
    )


def _peek(path: _Path, scope: "_Scope") -> Tuple[bool, Any]:
    """What ``path`` holds, recording nothing."""
    found, value = scope.lookup(path[0][1])
    if not found:
        return False, None
    for step in path[1:]:
        try:
            if step[0] == "attr":
                if isinstance(value, types.ModuleType):
                    value = getattr(value, step[1])
                else:
                    value = inspect.getattr_static(value, step[1])
                    if not _plain_attribute(value):
                        return False, None
            elif type(value) in (dict, list, tuple):
                value = value[step[1]]
            else:
                return False, None
        except (AttributeError, LookupError, TypeError):
            return False, None
    return True, value


class _Reader:
    """Resolves and classifies call sites, reading project functions once.

    It fails closed: a target that is neither read nor found in the table
    is reported unresolved."""

    def __init__(self, trust: Tuple[str, ...] = ()) -> None:
        self.calls = Calls()
        self.read: Set[Any] = set()
        self.trust = trust

    def add(self, tier: Optional[str], entry: str) -> None:
        bucket = {
            "stateful": self.calls.stateful,
            "effects": self.calls.effects,
            "varies": self.calls.varies,
            "unresolved": self.calls.unresolved,
            None: self.calls.unknown,
        }.get(tier)
        if bucket is not None and entry not in bucket:
            bucket.append(entry)

    def unresolved(self, entry: str) -> None:
        self.add("unresolved", entry)

    def tier(self, name: str, where: str, constructor: bool = False) -> None:
        tier = tier_of(name, constructor)
        if tier is None and is_trusted(name, self.trust):
            # Not listed, and the caller vouches for its package.
            return
        if tier != "safe":
            self.add(tier, f"{where}{name}()")

    # -- a call site ---------------------------------------------------

    def site(self, site: Site, scope: _Scope, depth: int) -> None:
        path = site.path
        where = f"line {site.line}: "
        first = path[0]
        method = path[-1][1] if path[-1][0] == "attr" else None
        shown = ".".join(str(step[1]) for step in path if len(step) > 1)
        if first[0] == "super":
            shown = ".".join(["super()", *shown.split(".")]) if shown else "super()"
        entry = f"{where}{shown}()"
        if first[0] == "name" and first[1] in scope.inline:
            # Defined there: its calls are among the body's own sites.
            return
        if method is not None and is_effect_method(method, by_prefix=False):
            self.add("effects", entry)
            return
        if first[0] == "super":
            self.super_call(site, scope, method, entry, where, depth)
            return
        if (
            first[0] == "name"
            and first[1] == scope.receiver
            and scope.cls is not None
            and len(path) == 2
            and method is not None
        ):
            found_on, attribute = _mro_lookup(scope.cls, method)
            if found_on is None or isinstance(attribute, property):
                # An attribute of the object itself, or a property's value.
                self.unresolved(entry)
            else:
                self.attribute(
                    attribute, scope.cls, found_on, method, entry, where, depth
                )
            return
        if first[0] == "expr" or first[1] in scope.unknowable:
            self.on_unknown_value(site, scope, method, entry, depth)
            return
        found, value = scope.lookup(first[1])
        if not found:
            self.unresolved(entry)
            return
        dotted: Optional[str] = None
        module, attribute_name = scope.imports.get(first[1], (None, None))
        if attribute_name is not None:
            # ``from os import getcwd``: named where it was imported from,
            # as the table names it, not ``posix.getcwd``.
            dotted = f"{module}.{attribute_name}"
        elif isinstance(value, types.ModuleType):
            dotted = value.__name__
        elif value is getattr(builtins, first[1], _MISSING):
            # ``open`` says it is ``_io.open``; the table names builtins so.
            dotted = f"builtins.{first[1]}"
        if dotted is not None and all(step[0] == "attr" for step in path[1:]):
            written = ".".join([dotted, *(str(step[1]) for step in path[1:])])
            if written in _table().tiers:
                # Listed as written (``os.environ.get``): the table says what
                # it is, not the class of the object it reaches.
                self.tier(written, where)
                self.arguments(site, scope, depth, written, None)
                return
        owner: Any = None
        for step in path[1:]:
            owner = value
            if step[0] == "attr":
                if isinstance(value, types.ModuleType):
                    if not hasattr(value, step[1]):
                        self.unresolved(entry)
                        return
                    value = getattr(value, step[1])
                    if isinstance(value, types.ModuleType):
                        # ``model.np`` is numpy, named as numpy names itself.
                        dotted = value.__name__
                    else:
                        dotted = f"{dotted}.{step[1]}" if dotted else None
                    continue
                try:
                    value = inspect.getattr_static(value, step[1])
                except AttributeError:
                    self.unresolved(entry)
                    return
                dotted = None
                if not _plain_attribute(value):
                    # A property, a cached property, a descriptor: what the
                    # call reaches is computed on access. A method called
                    # on such a value (``W.grad.sum()``) is one on a value
                    # of unknown type.
                    if step is path[-1]:
                        self.unresolved(entry)
                    else:
                        self.on_unknown_value(site, scope, method, entry, depth)
                    return
            else:
                try:
                    if type(value) not in (dict, list, tuple):
                        raise LookupError
                    value = value[step[1]]
                except (LookupError, TypeError):
                    self.unresolved(entry)
                    return
                dotted = None
        on_an_object = owner is not None and not isinstance(owner, types.ModuleType)
        if on_an_object and method is not None and is_effect_method(method):
            self.add("effects", entry)
            return
        if _imports_a_loaded_module(value, site):
            # importlib.import_module("name") of a module already loaded
            # only looks it up in sys.modules, as ``import name`` does.
            return
        name = self.called_value(value, owner, method, dotted, entry, where, depth)
        self.arguments(site, scope, depth, name, method if on_an_object else None)

    def on_unknown_value(
        self,
        site: Site,
        scope: _Scope,
        method: Optional[str],
        entry: str,
        depth: int,
    ) -> None:
        """A call whose target cannot be told before the loop runs. Only a
        method whose name no common type uses for anything but computing
        (``pure_methods``) passes; anything else is unresolved."""
        if method is not None and len(site.path) > 1 and is_effect_method(method):
            self.add("effects", entry)
            return
        if method is None or len(site.path) < 2 or not is_pure_method(method):
            self.unresolved(entry)
            return
        self.arguments(site, scope, depth, "", method)

    def super_call(
        self,
        site: Site,
        scope: _Scope,
        method: Optional[str],
        entry: str,
        where: str,
        depth: int,
    ) -> None:
        if (
            method is None
            or len(site.path) != 2
            or scope.cls is None
            or scope.defining is None
        ):
            self.unresolved(entry)
            return
        owner, attribute = _after(scope.cls, scope.defining, method)
        if owner is object and method in ("__init__", "__new__", "__init_subclass__"):
            return
        if owner is None or isinstance(attribute, property):
            self.unresolved(entry)
            return
        self.attribute(attribute, scope.cls, owner, method, entry, where, depth)

    # -- what a target is ----------------------------------------------

    def called_value(
        self,
        value: Any,
        owner: Any,
        method: Optional[str],
        dotted: Optional[str],
        entry: str,
        where: str,
        depth: int,
    ) -> Optional[str]:
        """Classify calling ``value``. Returns the library name it was
        looked up by, or None when it was read (the project's) or refused."""
        if owner is not None and not isinstance(owner, types.ModuleType):
            defining = _defining_class(owner, method)
            if defining is not None and method is not None:
                # A method of the object's class (``LOG.setLevel``), named
                # by the class that defines it.
                kind = owner if isinstance(owner, type) else type(owner)
                if _is_project(defining):
                    self.attribute(
                        defining.__dict__[method],
                        kind,
                        defining,
                        method,
                        entry,
                        where,
                        depth,
                    )
                    return None
                name = f"{_type_name(defining)}.{method}"
                self.tier(name, where)
                return name
        if isinstance(value, functools.partial):
            self.called_value(value.func, None, None, None, entry, where, depth)
            for stored in (*value.args, *value.keywords.values()):
                if callable(stored):
                    self.called_value(stored, None, None, None, entry, where, depth)
            return None
        if isinstance(value, types.MethodType):
            value = value.__func__
        if _is_functools_wrapper(value):
            # A cache in front of a function (lru_cache): what it calls is
            # the function's; the cache is state the witness may show.
            return self.called_value(
                value.__wrapped__, None, None, None, entry, where, depth
            )
        if isinstance(value, types.FunctionType):
            if _is_project(value):
                self.function(value, entry, depth)
                return None
            name = dotted or f"{value.__module__}.{value.__qualname__}"
            self.tier(name, where)
            return name
        if isinstance(value, type):
            return self.construct(value, dotted, entry, where, depth)
        if isinstance(value, (types.BuiltinFunctionType, types.BuiltinMethodType)):
            bound = getattr(value, "__self__", None)
            if bound is None or isinstance(bound, types.ModuleType):
                module = getattr(value, "__module__", None) or (
                    bound.__name__ if bound is not None else "builtins"
                )
                name = dotted or f"{module}.{value.__name__}"
            else:
                name = f"{_type_name(type(bound))}.{value.__name__}"
            self.tier(name, where)
            return name
        if callable(value):
            kind = type(value)
            if not _is_project(kind):
                name = dotted or _type_name(kind)
                self.tier(name, where)
                return name
            defining, call = _mro_lookup(kind, "__call__")
            if defining is None:
                self.unresolved(entry)
            elif _is_project(defining):
                self.attribute(call, kind, defining, "__call__", entry, where, depth)
            else:
                self.tier(f"{_type_name(defining)}.__call__", where)
            return None
        self.unresolved(entry)
        return None

    def construct(
        self, cls: type, dotted: Optional[str], entry: str, where: str, depth: int
    ) -> Optional[str]:
        """Calling a class runs its metaclass's ``__call__``, then
        ``__new__``, ``__init__`` and a dataclass's ``__post_init__``, each
        the one found along the line of bases."""
        meta = type(cls)
        if meta is not type:
            defining, call = _mro_lookup(meta, "__call__")
            if defining is not None and defining is not type:
                if _is_project(defining):
                    self.attribute(
                        call, meta, defining, "__call__", entry, where, depth
                    )
                else:
                    self.tier(f"{_type_name(defining)}.__call__", where)
        if not _is_project(cls):
            name = dotted or _type_name(cls)
            self.tier(name, where, constructor=True)
            return name
        special = ["__new__", "__init__"]
        if dataclasses.is_dataclass(cls):
            special.append("__post_init__")
        for name in special:
            defining, attribute = _mro_lookup(cls, name)
            if defining is None or defining is object:
                continue
            if _is_project(defining):
                self.attribute(attribute, cls, defining, name, entry, where, depth)
            else:
                self.tier(f"{_type_name(defining)}.{name}", where)
        for base in cls.__mro__[1:]:
            if base is not object and not _is_project(base):
                self.tier(_type_name(base), where)
        return None

    def attribute(
        self,
        attribute: Any,
        cls: type,
        defining: type,
        name: str,
        entry: str,
        where: str,
        depth: int,
    ) -> None:
        """Calling what ``defining`` stores under ``name``, reached through
        an object of class ``cls`` (or through ``cls`` itself)."""
        if isinstance(attribute, (staticmethod, classmethod)):
            attribute = attribute.__func__
        while _is_functools_wrapper(attribute):
            attribute = attribute.__wrapped__
        if isinstance(attribute, types.FunctionType):
            generated = _generated(attribute, defining, name)
            if generated == "dataclass":
                for spec in dataclasses.fields(defining):
                    factory = spec.default_factory
                    if factory is not dataclasses.MISSING:
                        self.called_value(
                            factory, None, None, None, entry, where, depth
                        )
                return
            if generated == "namedtuple":
                return
            if _is_project(attribute):
                self.function(attribute, entry, depth, cls, defining)
            else:
                self.tier(f"{attribute.__module__}.{attribute.__qualname__}", where)
            return
        if isinstance(attribute, functools.partial) or (
            callable(attribute) and _is_project(type(attribute))
        ):
            self.called_value(attribute, None, None, None, entry, where, depth)
            return
        if not _is_project(defining) and callable(attribute):
            self.tier(f"{_type_name(defining)}.{name}", where)
            return
        self.unresolved(entry)

    # -- what a call is handed -----------------------------------------

    def arguments(
        self,
        site: Site,
        scope: _Scope,
        depth: int,
        library: Optional[str],
        method: Optional[str],
    ) -> None:
        """A library call may call what it is handed: ``map(f, xs)``,
        ``sorted(xs, key=f)``, ``df.apply(f)``. An argument the table says
        is called must be classifiable; any other argument that resolves
        to something callable is classified as a call too. ``library`` is
        None for a project function (its body is read instead) and ``""``
        for a method of a value the loop makes."""
        if library is None:
            return
        where = f"line {site.line}: "
        given = dict(site.arguments)
        unpacked = "*" in given or "**" in given
        if library == "operator.methodcaller":
            named = given.get(0)
            if not named or named[0][0] != "const" or not isinstance(named[0][1], str):
                self.unresolved(f"{where}operator.methodcaller()")
            elif is_effect_method(named[0][1]):
                self.add("effects", f"{where}{named[0][1]}()")
            elif not is_pure_method(named[0][1]):
                self.unresolved(f"{where}{named[0][1]}()")
            return
        if library and calls_nothing_it_is_handed(library):
            return
        called = callable_arguments(library, method)
        if (
            library == "builtins.iter"
            and sum(isinstance(key, int) for key in given) == 2
        ):
            # iter(f, sentinel) calls f until it returns the sentinel.
            called += (0,)
        if "*" in called:
            # It may call any of them: each must be told before the loop.
            for _key, path in site.arguments:
                self.argument(site.line, path, scope, depth, required=True)
            return
        for key in called:
            if key in given:
                self.argument(site.line, given[key], scope, depth, required=True)
            elif unpacked:
                self.unresolved(f"{where}{library or method}() (arguments unpacked)")
        for key, path in site.arguments:
            if key not in called:
                self.argument(site.line, path, scope, depth, required=False)

    def argument(
        self, line: int, path: _Path, scope: _Scope, depth: int, required: bool
    ) -> None:
        kind = path[0][0]
        if kind in ("lambda", "const"):
            # A lambda's calls are among the body's own sites.
            return
        shown = ".".join(str(step[1]) for step in path if len(step) > 1) or "argument"
        missing = f"line {line}: {shown} (a callable it is handed)"
        if kind in ("expr", "super") or path[0][1] in scope.unknowable:
            if required:
                self.unresolved(missing)
            return
        if path[0][1] in scope.inline:
            return
        found, value = _peek(path, scope)
        if not found:
            if required:
                self.unresolved(missing)
            return
        if callable(value):
            self.site(Site(line, path), scope, depth)

    # -- a project function --------------------------------------------

    def function(
        self,
        func: types.FunctionType,
        entry: str,
        depth: int,
        cls: Optional[type] = None,
        defining: Optional[type] = None,
    ) -> None:
        from .parallelize import _function_source, _parameter_names, _resolve, _stored

        key = (func.__code__, cls)
        if key in self.read:
            return
        if depth <= 0:
            self.unresolved(f"{entry} (not read: more than {_DEPTH} calls deep)")
            return
        self.read.add(key)
        try:
            node = _function_source(func, in_its_class=cls is not None)
        except Exception:
            self.unresolved(f"{entry} (its source is not available)")
            return
        unknowable = set(_parameter_names(node.args)) | _stored(node.body)
        declared = {
            name
            for stmt in ast.walk(node)
            if isinstance(stmt, ast.Global)
            for name in stmt.names
        }
        positional = [*node.args.posonlyargs, *node.args.args]
        receiver = positional[0].arg if cls is not None and positional else None
        scope = _Scope(
            functools.partial(_resolve, func),
            unknowable - declared,
            local_definitions(node.body),
            local_imports(node.body),
            cls,
            defining,
            receiver,
        )
        for site in sites(node.body):
            self.site(site, scope, depth - 1)


def classify(
    loop_sites: Tuple[Site, ...],
    func: Callable,
    env: Dict[str, Any],
    loop_locals: Set[str],
    inline: Set[str],
    imports: Dict[str, Tuple[str, Optional[str]]],
    trust: Tuple[str, ...] = (),
) -> Calls:
    """What the loop's calls do: ``loop_sites`` are the body's, resolved
    against ``env`` (the function's variables before the loop) and then
    ``func``'s globals, closure and builtins; ``loop_locals`` are the names
    the body binds, which hold nothing yet, except ``imports``, the names
    it binds only by importing (``local_imports``), which are resolved
    from the modules already loaded. A call the table does not list
    whose name is in a package ``trust`` names counts as safe."""
    from .parallelize import _resolve

    def lookup(name: str) -> Tuple[bool, Any]:
        if name in env:
            return True, env[name]
        return _resolve(func, name)

    reader = _Reader(trust)
    scope = _Scope(lookup, loop_locals, inline, imports)
    for site in loop_sites:
        reader.site(site, scope, _DEPTH)
    return reader.calls
