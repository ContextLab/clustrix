"""What the calls a divided loop makes do, found before it is divided.

The loop's body, and each function of this project it calls (read from
source, at most ``_DEPTH`` calls deep), is searched for calls. Each is
resolved against what its names hold now -- the loop's own variables, a
function's globals and closure, the builtins -- and named the way
``library_calls.json`` names things: ``numpy.add``,
``logging.Logger.setLevel``, ``builtins.print``. A function or class of
this project is read in turn; anything else is looked up in the table,
whose longest listed prefix of the name decides:

* **safe** -- computes, or changes only the objects it is handed or called
  on, which the run-time checks read;
* **stateful** -- changes state of the process that no check reads:
  pyplot's current figure, a logger's level, NumPy's error settings;
* **effects** -- reaches outside the process: files, the network, other
  processes, databases. A method named in ``effect_methods`` (``write``,
  ``to_csv``, ``savefig``) counts as one whatever it is called on;
* **varies** -- returns something else in another process or at another
  moment whatever earlier iterations did: a process id, a clock, ``id()``,
  a fresh UUID;
* **unknown** -- a library call the table does not list.

A call whose target cannot be told before the loop runs (a function a
variable of the loop holds, the result of another call) is **unresolved**;
a method called on such a value is looked up by its name alone.

``parallelize.run`` uses the report to decide whether each piece re-runs
the next piece's first iteration (the overlap witness): only when the loop
reaches nothing with effects, nothing that varies, nothing unknown and
nothing unresolved. The witness compares what an iteration wrote in two
processes; a value that varies would differ there by itself.
"""

import ast
import builtins
import functools
import inspect
import json
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

#: How many calls deep the project's functions are read.
_DEPTH = 4

TIERS = ("safe", "stateful", "effects", "varies")
_MISSING = object()


@functools.lru_cache(maxsize=1)
def _table() -> Tuple[Dict[str, str], FrozenSet[str]]:
    data = json.loads(Path(__file__).with_name("library_calls.json").read_text())
    prefixes: Dict[str, str] = {}
    for tier in TIERS:
        for name in data[tier]:
            if prefixes.get(name, tier) != tier:
                raise ValueError(
                    f"library_calls.json lists {name} as {prefixes[name]} and {tier}"
                )
            prefixes[name] = tier
    return prefixes, frozenset(data["effect_methods"])


def tier_of(dotted: str) -> Optional[str]:
    """The tier of the longest listed prefix of ``dotted``, or None."""
    prefixes, _ = _table()
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        found = prefixes.get(".".join(parts[:end]))
        if found is not None:
            return found
    return None


def is_effect_method(name: str) -> bool:
    return name in _table()[1]


@dataclass
class Calls:
    """Each list holds ``"line N: name()"`` entries."""

    stateful: List[str] = field(default_factory=list)
    effects: List[str] = field(default_factory=list)
    varies: List[str] = field(default_factory=list)
    unknown: List[str] = field(default_factory=list)
    unresolved: List[str] = field(default_factory=list)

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
#: ("name", id), ("attr", name), ("item", constant key), or ("expr",) for
#: a root that is not a plain name (a call's result, a literal).
_Path = Tuple[Tuple[Any, ...], ...]


@dataclass(frozen=True)
class Site:
    line: int
    path: _Path


def _path(node: ast.expr) -> _Path:
    if isinstance(node, ast.Name):
        return (("name", node.id),)
    if isinstance(node, ast.Attribute):
        return _path(node.value) + (("attr", node.attr),)
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return _path(node.value) + (("item", node.slice.value),)
    return (("expr",),)


def sites(statements: List[ast.stmt]) -> Tuple[Site, ...]:
    """Every call in ``statements`` whose target is not a lambda written
    there (a lambda's own calls are among the statements' calls)."""
    found = []
    for stmt in statements:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call) and not isinstance(node.func, ast.Lambda):
                found.append(Site(node.lineno, _path(node.func)))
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


class _Reader:
    """Resolves and classifies call sites, reading project functions once."""

    def __init__(self) -> None:
        self.calls = Calls()
        self.read: Set[Any] = set()

    def add(self, tier: Optional[str], entry: str) -> None:
        bucket = {
            "stateful": self.calls.stateful,
            "effects": self.calls.effects,
            "varies": self.calls.varies,
            None: self.calls.unknown,
        }.get(tier)
        if bucket is not None and entry not in bucket:
            bucket.append(entry)

    def site(
        self,
        site: Site,
        lookup: Callable[[str], Tuple[bool, Any]],
        unknowable: Set[str],
        inline: Set[str],
        depth: int,
        imports: Optional[Dict[str, Tuple[str, Optional[str]]]] = None,
    ) -> None:
        path = site.path
        where = f"line {site.line}: "
        first = path[0]
        if first[0] == "name" and first[1] in inline:
            return
        method = path[-1][1] if path[-1][0] == "attr" else None
        shown = ".".join(str(step[1]) for step in path if len(step) > 1)
        if first[0] == "expr" or first[1] in unknowable:
            self.unresolved_or_method(where, shown, method, len(path))
            return
        found, value = lookup(first[1])
        if not found:
            self.calls.unresolved.append(f"{where}{shown}()")
            return
        dotted: Optional[str] = None
        module, attribute = (imports or {}).get(first[1], (None, None))
        if attribute is not None:
            # ``from os import getcwd``: named where it was imported from,
            # as the table names it, not ``posix.getcwd``.
            dotted = f"{module}.{attribute}"
        elif isinstance(value, types.ModuleType):
            dotted = value.__name__
        if dotted is not None:
            written = ".".join([dotted, *(str(step[1]) for step in path[1:])])
            if all(step[0] == "attr" for step in path[1:]) and written in _table()[0]:
                # Listed as written (``os.environ.get``): the table says what
                # it is, not the class of the object it reaches.
                if method is not None and is_effect_method(method):
                    self.add("effects", f"{where}{shown}()")
                else:
                    self.tier(written, where)
                return
        elif value is getattr(builtins, first[1], _MISSING):
            # ``open`` says it is ``_io.open``; the table names builtins so.
            dotted = f"builtins.{first[1]}"
        owner: Any = None
        for step in path[1:]:
            owner = value
            if step[0] == "attr":
                if isinstance(value, types.ModuleType):
                    if not hasattr(value, step[1]):
                        self.calls.unresolved.append(f"{where}{shown}()")
                        return
                    value = getattr(value, step[1])
                    dotted = f"{dotted}.{step[1]}" if dotted else None
                    continue
                try:
                    value = inspect.getattr_static(value, step[1])
                except AttributeError:
                    self.unresolved_or_method(where, shown, method, 2)
                    return
                dotted = None
                if isinstance(value, (staticmethod, classmethod)):
                    value = value.__func__
                elif isinstance(value, property):
                    self.unresolved_or_method(where, shown, method, 2)
                    return
            else:
                try:
                    if type(value) not in (dict, list, tuple):
                        raise LookupError
                    value = value[step[1]]
                except (LookupError, TypeError):
                    self.calls.unresolved.append(f"{where}{shown}()")
                    return
                dotted = None
        self.called_value(value, owner, method, dotted, where, shown, depth)

    def unresolved_or_method(
        self, where: str, shown: str, method: Optional[str], steps: int
    ) -> None:
        if method is not None and steps > 1:
            if is_effect_method(method):
                self.calls.effects.append(f"{where}{shown}()")
            return
        self.calls.unresolved.append(f"{where}{shown}()")

    def called_value(
        self,
        value: Any,
        owner: Any,
        method: Optional[str],
        dotted: Optional[str],
        where: str,
        shown: str,
        depth: int,
    ) -> None:
        entry = f"{where}{shown}()"
        if method is not None and is_effect_method(method):
            self.add("effects", entry)
            return
        if owner is not None and not isinstance(owner, types.ModuleType):
            defining = _defining_class(owner, method)
            if defining is not None:
                # A method of the object's class (``LOG.setLevel``), named
                # by the class that defines it.
                if _is_project(defining):
                    if isinstance(value, types.FunctionType):
                        self.function(value, entry, depth)
                    return
                self.tier(f"{_type_name(defining)}.{method}", where)
                return
        if isinstance(value, functools.partial):
            self.called_value(value.func, None, None, None, where, shown, depth)
            return
        if isinstance(value, types.MethodType):
            value = value.__func__
        wrapped = getattr(value, "__wrapped__", None)
        if wrapped is not None and type(value).__module__ == "functools":
            # A cache in front of a function (lru_cache): what it calls is
            # the function's; the cache is state the witness may show.
            self.called_value(wrapped, None, None, None, where, shown, depth)
            return
        if isinstance(value, types.FunctionType):
            if _is_project(value):
                self.function(value, entry, depth)
                return
            self.tier(dotted or f"{value.__module__}.{value.__qualname__}", where)
        elif isinstance(value, type):
            if not _is_project(value):
                self.tier(dotted or _type_name(value), where)
                return
            init = value.__dict__.get("__init__")
            if isinstance(init, types.FunctionType):
                self.function(init, entry, depth)
            for base in value.__mro__[1:]:
                if base is not object and not _is_project(base):
                    self.tier(_type_name(base), where)
        elif isinstance(value, (types.BuiltinFunctionType, types.BuiltinMethodType)):
            bound = getattr(value, "__self__", None)
            if bound is None or isinstance(bound, types.ModuleType):
                module = getattr(value, "__module__", None) or (
                    bound.__name__ if bound is not None else "builtins"
                )
                self.tier(dotted or f"{module}.{value.__name__}", where)
            else:
                self.tier(f"{_type_name(type(bound))}.{value.__name__}", where)
        elif callable(value):
            kind = type(value)
            if not _is_project(kind):
                self.tier(dotted or _type_name(kind), where)
                return
            call = getattr(kind, "__call__", None)
            if isinstance(call, types.FunctionType):
                self.function(call, entry, depth)
        else:
            self.calls.unresolved.append(entry)

    def tier(self, name: str, where: str) -> None:
        tier = tier_of(name)
        if tier != "safe":
            self.add(tier, f"{where}{name}()")

    def function(self, func: types.FunctionType, entry: str, depth: int) -> None:
        from .parallelize import _function_source, _parameter_names, _resolve, _stored

        if func.__code__ in self.read:
            return
        if depth <= 0:
            self.calls.unresolved.append(
                f"{entry} (not read: more than {_DEPTH} calls deep)"
            )
            return
        self.read.add(func.__code__)
        try:
            node = _function_source(func)
        except Exception:
            self.calls.unresolved.append(f"{entry} (its source is not available)")
            return
        unknowable = set(_parameter_names(node.args)) | _stored(node.body)
        declared = {
            name
            for stmt in ast.walk(node)
            if isinstance(stmt, ast.Global)
            for name in stmt.names
        }
        inline = local_definitions(node.body)
        imports = local_imports(node.body)
        for site in sites(node.body):
            self.site(
                site,
                _with_imports(functools.partial(_resolve, func), imports),
                unknowable - declared - inline - set(imports),
                inline,
                depth - 1,
                imports,
            )


def classify(
    loop_sites: Tuple[Site, ...],
    func: Callable,
    env: Dict[str, Any],
    loop_locals: Set[str],
    inline: Set[str],
    imports: Dict[str, Tuple[str, Optional[str]]],
) -> Calls:
    """What the loop's calls do: ``loop_sites`` are the body's, resolved
    against ``env`` (the function's variables before the loop) and then
    ``func``'s globals, closure and builtins; ``loop_locals`` are the names
    the body binds, which hold nothing yet, except ``imports``, the names
    it binds only by importing (``local_imports``), which are resolved
    from the modules already loaded."""
    from .parallelize import _resolve

    def lookup(name: str) -> Tuple[bool, Any]:
        if name in env:
            return True, env[name]
        return _resolve(func, name)

    reader = _Reader()
    resolve = _with_imports(lookup, imports)
    for site in loop_sites:
        reader.site(
            site, resolve, loop_locals - inline - set(imports), inline, _DEPTH, imports
        )
    return reader.calls
