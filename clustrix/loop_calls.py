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
  moment whatever earlier iterations did: a process id, a clock, a fresh
  UUID, the working directory;
* **addresses** -- tells where an object is, or how many hold it: ``id()``,
  ``hash()`` (an object's own, unless its class says otherwise, and a
  string's under this process's seed), ``sys.getrefcount()``. A piece has
  copies, so ``id(x) in skip`` is false there for the very object;
* **logs** -- hands a record to the logging handlers of the process it
  runs in (``Logger.info``): in a worker those are not the caller's, and a
  record a direct call would have handed the caller's handlers is lost
  (measured: a module-level logger with a handler in the caller received
  nothing from a divided local loop);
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

An operator is a call too: ``a + b`` calls ``type(a).__add__`` (and
``type(b).__radd__``), ``a < b``, ``x in c``, ``c[k]``, ``c[k] = v``,
``a += b``, ``-a``, ``for _ in c``, ``with c:``, ``f"{a}"``, a truth test,
``o.attr`` and ``o.attr = v`` (a property or other descriptor of its
class, ``__getattr__``, ``__setattr__``), and the dunders the builtins
call (``len``, ``str``, ``sorted``/``min``/``max`` on the elements'
``__lt__``, ``sum`` on their ``__add__``). For an operand that resolves
before the loop, its class's method is classified: a builtin type's is
safe, a project class's is read, a library class's is looked up in the
table. For an operand whose type cannot be told (a loop variable, a
call's result), every project class the loop can reach -- in the globals
of the code read, the values before the loop, the classes constructed,
the items' types and the subclasses of each -- that defines the method
has it read, and a library class the items are instances of has it
looked up in the table.

``parallelize.run`` uses the report to decide whether each piece re-runs
the next piece's first iteration (the overlap witness): only when the loop
reaches nothing with effects, nothing that varies, nothing unknown and
nothing unresolved. The witness compares what an iteration wrote in two
processes; a value that varies would differ there by itself.
"""

import ast
import builtins
import dataclasses
import dis
import reprlib
import functools
import inspect
import json
import re
import textwrap
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Union,
)

#: How many calls deep the project's functions are read.
_DEPTH = 4

TIERS = ("safe", "stateful", "effects", "varies", "addresses", "logs")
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
    #: By prefix: the operator methods safe on what it makes; None is all.
    operators: Dict[str, Optional[FrozenSet[str]]]
    #: Iterables a loop may list first: name -> {"seeded", "immutable",
    #: "reads_at_start"}.
    listable: Dict[str, Dict[str, bool]]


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
        _operator_entries(data),
        {
            name: {
                "seeded": bool(entry.get("seeded")),
                "immutable": bool(entry.get("immutable")),
                "reads_at_start": bool(entry.get("reads_at_start")),
            }
            for name, entry in data["listable"].items()
            if name != "_about"
        },
    )


def _operator_entries(data: Dict[str, Any]) -> Dict[str, Optional[FrozenSet[str]]]:
    groups = {k: v for k, v in data["operator_groups"].items() if k != "_about"}
    entries: Dict[str, Optional[FrozenSet[str]]] = {}
    for prefix, listed in data["operators"].items():
        if prefix == "_about":
            continue
        if listed == "*":
            entries[prefix] = None
            continue
        if isinstance(listed, dict):
            listed = listed["groups"]
        unknown = [group for group in listed if group not in groups]
        if unknown:
            raise ValueError(f"library_calls.json: {prefix} names {unknown}")
        entries[prefix] = frozenset(
            operator for group in listed for operator in groups[group]
        )
    return entries


def listable_iterables() -> Dict[str, Dict[str, bool]]:
    """The library iterables a loop may list before its first iteration
    (``library_calls.json`` ``listable``), each with whether it draws from
    ``self.random_state`` ("seeded"), whether it is a class whose
    instances cannot change ("immutable") and whether it reads what it is
    given when the first item is asked for ("reads_at_start")."""
    return {name: dict(entry) for name, entry in _table().listable.items()}


def operator_is_listed(library: str, operator: str) -> bool:
    """Whether ``operator`` (``"__add__"``, ``".name"``) is safe on what
    ``library`` (by its longest listed prefix) makes or returns."""
    entries = _table().operators
    parts = library.split(".")
    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        if prefix in entries:
            allowed = entries[prefix]
            return (
                allowed is None
                or (operator[0] if operator[0] in ".=~" else operator) in allowed
            )
    return False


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


#: The name of a function that sets something of its module's or of the
#: process: ``np.setbufsize``, ``calendar.setfirstweekday``,
#: ``Sized.register``, ``matplotlib.style.use``, ``zoneinfo.reset_tzpath``.
#: The only evidence there is for one written in C.
_SETTER = re.compile(
    r"^(?!__)_?((un)?(register|set|reset|enable|disable|install|use|switch|activate"
    r"|deactivate|configure|interactive|seed)(_|$)|(set|reset)[a-z])"
)
_NOT_SETTERS = frozenset({"setdiff1d", "setxor1d"})


def sets_shared_state(called: Any, owner: Any = None) -> bool:
    """Whether a library's function sets something other calls read: by its
    name (``_SETTER``), or because its own code assigns a global, changes
    one, or hands out NumPy's global generator (``check_random_state``).

    ``owner`` is what it was looked up on. A method of an instance is judged
    by its code alone: ``model.set_params(...)`` sets the model's own state.
    The rule reads the function in hand, so it speaks of the version that is
    installed. What the function calls is not followed: at one to three
    calls deep, that finds private caches (``re._cache``) and no setter.
    """
    shared = owner is None or isinstance(owner, (type, types.ModuleType))
    if isinstance(called, types.MethodType) and owner is None:
        # ``calendar.setfirstweekday``: a method of an object the module
        # holds; one that stores into it changes it for everyone.
        if _stores_into_first(called.__func__):
            return True
    if shared and isinstance(owner, type):
        found = _mro_lookup(owner, getattr(called, "__name__", ""))[1]
        shared = not isinstance(found, types.FunctionType)
    name = getattr(called, "__name__", "")
    if shared and type(name) is str and _SETTER.match(name):
        if name not in _NOT_SETTERS:
            return True
    function = getattr(called, "__func__", called)
    for _ in range(20):
        if isinstance(function, types.FunctionType) and _changes_a_global(function):
            return True
        inner = getattr(function, "__wrapped__", None)
        if inner is None or inner is function:
            break
        function = inner
    return False


@functools.lru_cache(maxsize=4096)
def _changes_a_global(function: types.FunctionType) -> bool:
    from .parallelize import _global_changes

    pending = [function.__code__]
    while pending:
        code = pending.pop()
        before = None
        for step in dis.get_instructions(code):
            if step.opname in ("STORE_GLOBAL", "DELETE_GLOBAL"):
                return True
            if step.opname == "RETURN_VALUE" and before == "_rand":
                return True  # np.random.mtrand._rand, handed out
            before = step.argval
        pending.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    try:
        node = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    except (OSError, TypeError, SyntaxError, IndexError):
        return False  # no source (a frozen module): the bytecode was read
    return (
        isinstance(node, ast.FunctionDef)
        and _global_changes(node, function) is not None
    )


@functools.lru_cache(maxsize=1024)
def _stores_into_first(function: Any) -> bool:
    if not isinstance(function, types.FunctionType):
        return False
    code = function.__code__
    first = code.co_varnames[:1]
    held = None
    for step in dis.get_instructions(code):
        if step.opname == "STORE_ATTR" and held in [(name,) for name in first]:
            return True
        if "FAST" in step.opname and step.opname.startswith("LOAD"):
            named = step.argval
            held = (named[-1] if isinstance(named, tuple) else named,)
        elif step.opname != "STORE_ATTR":
            held = None
    return False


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


#: The stateful calls that only seed or set a process-wide generator. Made
#: before the loop, they need not keep it in order (see
#: :meth:`Calls.why_not_divided_after`).
RESEEDS = frozenset(
    {
        "random.seed",
        "random.setstate",
        "numpy.random.seed",
        "numpy.random.set_state",
        "numpy.random.mtrand.seed",
        "numpy.random.mtrand.set_state",
        "torch.manual_seed",
        "torch.seed",
    }
)


@dataclass
class Calls:
    """Each list holds ``"line N: name()"`` entries."""

    stateful: List[str] = field(default_factory=list)
    effects: List[str] = field(default_factory=list)
    varies: List[str] = field(default_factory=list)
    addresses: List[str] = field(default_factory=list)
    unknown: List[str] = field(default_factory=list)
    unresolved: List[str] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)
    #: The package to trust for an unknown entry whose text does not start
    #: with the call it names (an operator on a value of untold type).
    packages: Dict[str, str] = field(default_factory=dict, compare=False)
    #: The project classes whose code the calls run, and the items'.
    classes: FrozenSet[type] = field(default=frozenset(), compare=False)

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
        if self.addresses:
            return (
                f"{self.addresses[0]} tells which object it is handed, or how many "
                "references it has; a piece in another process has copies, for "
                "which the answer is another"
            )
        if self.unknown:
            entry = self.unknown[0]
            package = self.packages.get(entry) or entry.split(": ", 1)[-1].split(
                ".", 1
            )[0].rstrip("()")
            return (
                f"{entry} is not in clustrix's table of library calls, so what it "
                "changes or reaches cannot be told; if it changes nothing but its "
                "arguments and reaches nothing outside the process, say so with "
                f"@cluster(trust=[{package!r}])"
            )
        if self.logs:
            return (
                f"{self.logs[0]} hands a record to the handlers of the process "
                "it runs in; a piece runs in a worker process, which does not "
                "have this process's handlers, so the record would be lost. To "
                "divide the loop, bind the logger to a variable of the function "
                "before the loop (log = logging.getLogger(__name__)): its calls "
                "are then made here, in order, after the pieces have run"
            )
        return None

    def why_not_divided_after(self) -> Optional[str]:
        """For the calls of the code *before* the loop, which runs once,
        in the caller: why the loop must run in order, or None. A setting
        it changes there (``pd.set_option``, ``np.seterr``) is not the
        pieces': they run in other processes. Seeding a global generator
        (``RESEEDS``) is the exception: what a piece draws from one is
        caught (statically, or by the generators' states compared around
        each piece) whatever it was seeded with."""
        for entry in self.stateful:
            called = entry.rsplit(": ", 1)[-1].rstrip("()")
            if called not in RESEEDS:
                return (
                    f"{entry}, before the loop, changes state of the process "
                    "that the pieces would not have: they run in other "
                    "processes"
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
    #: For an operator: the methods of ``path``'s value's class it calls
    #: (``"__add__"``), ``".name"`` / ``"=name"`` / ``"~name"`` for getting,
    #: setting or deleting the attribute ``name`` through its class; ``""``
    #: for a plain read of a name, which calls nothing.
    operator: Tuple[str, ...] = ()
    #: An operator's operand as written, to name it in a reason.
    shown: str = field(default="", compare=False)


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


_BINARY = {
    ast.Add: "add",
    ast.Sub: "sub",
    ast.Mult: "mul",
    ast.MatMult: "matmul",
    ast.Div: "truediv",
    ast.FloorDiv: "floordiv",
    ast.Mod: "mod",
    ast.Pow: "pow",
    ast.LShift: "lshift",
    ast.RShift: "rshift",
    ast.BitOr: "or",
    ast.BitXor: "xor",
    ast.BitAnd: "and",
}
_UNARY = {
    ast.USub: ("__neg__",),
    ast.UAdd: ("__pos__",),
    ast.Invert: ("__invert__",),
    ast.Not: ("__bool__", "__len__"),
}
#: Each comparison: the left operand's method and the right one's.
_COMPARE = {
    ast.Eq: ("__eq__", "__eq__"),
    ast.NotEq: ("__ne__", "__eq__"),
    ast.Lt: ("__lt__", "__gt__"),
    ast.LtE: ("__le__", "__ge__"),
    ast.Gt: ("__gt__", "__lt__"),
    ast.GtE: ("__ge__", "__le__"),
}
_ITERATES = ("__iter__", "__getitem__", "__len__")
#: What iterating, hashing and comparing elements calls on the elements:
#: ``x in xs``, ``sorted(xs)``, a dict key. Their types cannot be told.
_ON_ELEMENTS = ("__next__", "__eq__", "__hash__")
_ORDERS = ("__lt__", "__gt__", "__le__", "__ge__")
#: Builtins that call a method of their first argument, and the methods
#: they call on the elements it holds.
_BUILTIN_DUNDERS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "len": (("__len__",), ()),
    "str": (("__str__", "__repr__", "__format__"), ()),
    "repr": (("__repr__",), ()),
    "format": (("__format__", "__str__"), ()),
    "print": (("__str__", "__repr__"), ()),
    "abs": (("__abs__",), ()),
    "hash": (("__hash__",), ()),
    "bool": (("__bool__", "__len__"), ()),
    "int": (("__int__", "__index__", "__trunc__"), ()),
    "float": (("__float__", "__index__"), ()),
    "complex": (("__complex__", "__float__", "__index__"), ()),
    "round": (("__round__",), ()),
    "divmod": (("__divmod__",), ()),
    "pow": (("__pow__",), ()),
    "bytes": (("__bytes__",) + _ITERATES, _ON_ELEMENTS),
    "iter": (_ITERATES, ()),
    "next": (("__next__",), ()),
    "reversed": (("__reversed__",) + _ITERATES, ()),
    "list": (_ITERATES, _ON_ELEMENTS),
    "tuple": (_ITERATES, _ON_ELEMENTS),
    "set": (_ITERATES, _ON_ELEMENTS),
    "frozenset": (_ITERATES, _ON_ELEMENTS),
    "dict": (_ITERATES + ("keys",), _ON_ELEMENTS),
    "enumerate": (_ITERATES, _ON_ELEMENTS),
    "zip": (_ITERATES, _ON_ELEMENTS),
    "map": ((), _ON_ELEMENTS),
    "filter": ((), _ON_ELEMENTS + ("__bool__", "__len__")),
    "any": (_ITERATES, _ON_ELEMENTS + ("__bool__", "__len__")),
    "all": (_ITERATES, _ON_ELEMENTS + ("__bool__", "__len__")),
    "sorted": (_ITERATES, _ON_ELEMENTS + _ORDERS),
    "min": (_ITERATES, _ON_ELEMENTS + _ORDERS),
    "max": (_ITERATES, _ON_ELEMENTS + _ORDERS),
    "sum": (_ITERATES, _ON_ELEMENTS + ("__add__", "__radd__")),
}
#: Methods of a list or dict the loop holds that compare its elements.
_METHODS_ON_ELEMENTS = {
    "sort": _ORDERS,
    "index": ("__eq__",),
    "count": ("__eq__",),
    "remove": ("__eq__",),
    "__contains__": ("__eq__",),
}


def _operand(node: ast.expr) -> Optional[_Path]:
    """The path of an operand whose class's method an operator calls, or
    None for a constant (a builtin type: its methods are safe)."""
    if isinstance(node, ast.Constant):
        return None
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
        # A display: a builtin container; what it holds is on its own.
        return None
    if isinstance(node, (ast.JoinedStr, ast.ListComp, ast.SetComp, ast.DictComp)):
        return None
    return _path(node)


def _operator_sites(stmt: ast.stmt) -> List[Site]:
    """Each operator in ``stmt`` as a call of its operand's class."""
    found: List[Site] = []
    called = {id(node.func) for node in ast.walk(stmt) if isinstance(node, ast.Call)}

    def on(node: ast.expr, line: int, *operator: str) -> None:
        path = _operand(node)
        if path is not None:
            shown = ast.unparse(node)
            if len(shown) > 40:
                shown = shown[:37] + "..."
            found.append(Site(line, path, (), operator, shown))

    def on_elements(line: int, *operator: str) -> None:
        found.append(Site(line, (("expr",),), (), operator))

    for node in ast.walk(stmt):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.BinOp):
            name = _BINARY[type(node.op)]
            on(node.left, line, f"__{name}__")
            on(node.right, line, f"__r{name}__")
        elif isinstance(node, ast.AugAssign):
            name = _BINARY[type(node.op)]
            target = node.target
            on(target, line, f"__i{name}__", f"__{name}__")
            on(node.value, line, f"__r{name}__")
            if isinstance(target, ast.Subscript):
                on(target.value, line, "__getitem__", "__setitem__")
            elif isinstance(target, ast.Attribute):
                on(target.value, line, f".{target.attr}", f"={target.attr}")
        elif isinstance(node, ast.UnaryOp):
            on(node.operand, line, *_UNARY[type(node.op)])
        elif isinstance(node, ast.Compare):
            left = node.left
            for op, right in zip(node.ops, node.comparators):
                if isinstance(op, (ast.In, ast.NotIn)):
                    on(right, line, "__contains__", *_ITERATES)
                    on_elements(line, *_ON_ELEMENTS)
                elif type(op) in _COMPARE:
                    mine, theirs = _COMPARE[type(op)]
                    on(left, line, mine)
                    on(right, line, theirs)
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        # Two containers compare their elements.
                        on_elements(line, "__eq__")
                left = right
        elif isinstance(node, ast.Subscript):
            operator = {
                ast.Load: ("__getitem__", "__class_getitem__", "__missing__"),
                ast.Store: ("__setitem__",),
                ast.Del: ("__delitem__",),
            }[type(node.ctx)]
            on(node.value, line, *operator)
            if not isinstance(node.slice, ast.Constant):
                on_elements(line, "__hash__", "__eq__", "__index__")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if id(node) not in called:
                # A read: "" calls nothing, but the value's class (and what
                # it holds) is a source of values of untold type.
                found.append(Site(line, (("name", node.id),), (), ("",)))
        elif isinstance(node, ast.Attribute):
            if isinstance(node.ctx, ast.Load):
                if id(node) not in called:
                    on(
                        node.value,
                        line,
                        "__getattribute__",
                        "__getattr__",
                        f".{node.attr}",
                    )
            elif isinstance(node.ctx, ast.Store):
                on(node.value, line, "__setattr__", f"={node.attr}")
            else:
                on(node.value, line, "__delattr__", f"~{node.attr}")
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            on(node.iter, getattr(node.iter, "lineno", line), *_ITERATES)
            on_elements(getattr(node.iter, "lineno", line), "__next__", "__iter__")
            if isinstance(node.target, (ast.Tuple, ast.List)):
                on_elements(getattr(node.iter, "lineno", line), *_ITERATES)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            entered = (
                ("__aenter__", "__aexit__")
                if isinstance(node, ast.AsyncWith)
                else ("__enter__", "__exit__")
            )
            for item in node.items:
                made = item.context_expr
                if isinstance(made, ast.Call):
                    # Made by the call on this line (``Image.open(p)``,
                    # ``open(p)``), so entered and left by the iteration
                    # that made it, and the call itself is classified as a
                    # call. What entering and leaving it run is still read
                    # when the call makes one of the project's classes
                    # (``with Rec(x):``, whose __enter__ may write a file);
                    # see ``_Reader.operator`` for the "made:" operators.
                    path = _operand(made.func)
                    if path is not None:
                        found.append(
                            Site(
                                line,
                                path,
                                (),
                                tuple(f"made:{name}" for name in entered),
                                ast.unparse(made)[:40],
                            )
                        )
                    continue
                on(made, line, *entered)
        elif isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            on(node.test, line, "__bool__", "__len__")
        elif isinstance(node, ast.BoolOp):
            for value in node.values:
                on(value, line, "__bool__", "__len__")
        elif isinstance(node, ast.FormattedValue):
            on(node.value, line, "__format__", "__str__", "__repr__")
        elif isinstance(node, (ast.Starred, ast.YieldFrom, ast.Await)):
            value = node.value
            on(value, line, *_ITERATES, "__await__")
            on_elements(line, "__next__")
        elif isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None:
                    on(key, line, "__hash__", "__eq__")
                else:
                    on_elements(line, "keys", "__getitem__")
        elif isinstance(node, ast.Set):
            for element in node.elts:
                on(element, line, "__hash__", "__eq__")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _BUILTIN_DUNDERS:
                itself, elements = _BUILTIN_DUNDERS[node.func.id]
                for arg in node.args:
                    if itself:
                        on(
                            arg.value if isinstance(arg, ast.Starred) else arg,
                            line,
                            *itself,
                        )
                if elements:
                    on_elements(line, *elements)
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _METHODS_ON_ELEMENTS
            ):
                on_elements(line, *_METHODS_ON_ELEMENTS[node.func.attr])
            if any(isinstance(arg, ast.Starred) for arg in node.args) or any(
                keyword.arg is None for keyword in node.keywords
            ):
                on_elements(line, *_ITERATES, "keys", "__next__")
    return found


#: What changes the warning filters, which ``catch_warnings()`` puts back
#: when its block ends.
_FILTER_CHANGES = frozenset({"simplefilter", "filterwarnings", "resetwarnings"})


def _restored_filter_changes(statements: List[ast.stmt]) -> Set[int]:
    """The calls in ``statements`` that change the warning filters inside a
    ``with warnings.catch_warnings():`` block: the block puts the filters
    back as it ends, so they change no state that outlives it (scikit-learn
    and pandas silence their own warnings this way inside one call)."""
    restored: Set[int] = set()
    for stmt in statements:
        for node in ast.walk(stmt):
            if not isinstance(node, ast.With):
                continue
            if not any(
                isinstance(item.context_expr, ast.Call)
                and _called_name(item.context_expr.func) == "catch_warnings"
                for item in node.items
            ):
                continue
            for inner in node.body:
                for call in ast.walk(inner):
                    if (
                        isinstance(call, ast.Call)
                        and _called_name(call.func) in _FILTER_CHANGES
                    ):
                        restored.add(id(call))
    return restored


def _called_name(func: ast.expr) -> Optional[str]:
    """The last part of a called name: ``catch_warnings`` of
    ``warnings.catch_warnings``."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def sites(statements: List[ast.stmt]) -> Tuple[Site, ...]:
    """Every call in ``statements`` whose target is not a lambda written
    there (a lambda's own calls are among the statements' calls), and every
    operator as a call of its operand's class (``operator``). A change to
    the warning filters that a ``catch_warnings()`` block around it undoes
    is not one (:func:`_restored_filter_changes`)."""
    found = []
    restored = _restored_filter_changes(statements)
    for stmt in statements:
        for node in ast.walk(stmt):
            if id(node) in restored:
                continue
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
    for stmt in statements:
        found.extend(_operator_sites(stmt))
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
    # Read through ``type``'s own slots: a metaclass ``__getattribute__``
    # of the user's does not run (``utils._class_module``).
    from .utils import _class_module, _class_qualname

    return f"{_class_module(kind)}.{_class_qualname(kind)}"


def _module_of(kind: type) -> Optional[str]:
    """``kind.__module__``, read without running its metaclass's code."""
    from .utils import _class_module

    return _class_module(kind)


def _mro(kind: type) -> Tuple[type, ...]:
    """``kind.__mro__``, read without running its metaclass's code."""
    from .utils import _class_mro

    return _class_mro(kind)


def _own(kind: type) -> Mapping[str, Any]:
    """``vars(kind)``, read without running its metaclass's code."""
    from .utils import _class_namespace

    return _class_namespace(kind)


def _defining_class(owner: Any, method: Optional[str]) -> Optional[type]:
    """The class in whose ``__dict__`` ``owner``'s ``method`` is found --
    ``owner``'s own class's line of bases, or ``owner``'s when it is a
    class -- or None when the attribute is the object's own."""
    if method is None:
        return None
    if not isinstance(owner, type) and method in getattr(owner, "__dict__", {}):
        return None
    kind = owner if isinstance(owner, type) else type(owner)
    for cls in _mro(kind):
        if method in _own(cls):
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
    for base in _mro(kind):
        if name in _own(base):
            return base, _own(base)[name]
    return None, None


def _after(kind: type, defining: type, name: str) -> Tuple[Optional[type], Any]:
    """What ``super().name`` finds, in a method ``defining`` defines, on an
    object of class ``kind``."""
    mro = _mro(kind)
    start = mro.index(defining) + 1 if defining in mro else len(mro)
    for base in mro[start:]:
        if name in _own(base):
            return base, _own(base)[name]
    return None, None


def _is_functools_wrapper(value: Any) -> bool:
    return (
        getattr(value, "__wrapped__", None) is not None
        and _module_of(type(value)) == "functools"
    )


#: The methods ``dataclasses`` writes for a class.
_DATACLASS_WRITES = frozenset(
    {
        "__init__",
        "__repr__",
        "__eq__",
        "__lt__",
        "__le__",
        "__gt__",
        "__ge__",
        "__hash__",
        "__setattr__",
        "__delattr__",
        "__getstate__",
        "__setstate__",
        "__replace__",
    }
)


def _generated(func: types.FunctionType, owner: type, name: str) -> Optional[str]:
    """``"dataclass"`` or ``"namedtuple"`` when ``func`` is the method that
    module wrote for ``owner`` (no source; it only stores the fields)."""
    if func.__code__.co_filename in (dataclasses.__file__, reprlib.__file__):
        # The wrapper dataclasses puts around a __repr__ it writes, to stop
        # a recursive one: its own up to 3.12, ``reprlib.recursive_repr``'s
        # from 3.13.
        func = getattr(func, "__wrapped__", func)
    if func.__code__.co_filename != "<string>":
        return None
    if dataclasses.is_dataclass(owner) and name in _DATACLASS_WRITES:
        return "dataclass"
    if name == "__new__" and (func.__module__ or "").startswith("namedtuple_"):
        return "namedtuple"
    return None


#: The descriptor ``collections.namedtuple`` makes for each field.
_TUPLE_FIELD = type(__import__("collections").namedtuple("_Field", "item").item)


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

    def __init__(
        self, trust: Tuple[str, ...] = (), item_types: FrozenSet[type] = frozenset()
    ) -> None:
        self.calls = Calls()
        self.read: Set[Any] = set()
        self.trust = trust
        #: Operators on a value whose type cannot be told: each method, and
        #: the first place it was found.
        self.untyped: Dict[str, str] = {}
        #: The operand as written at that place.
        self.untyped_shown: Dict[str, str] = {}
        #: Where the project classes such a value may be an instance of are
        #: looked for: namespaces (globals, the values before the loop) and
        #: classes met while reading.
        self.namespaces: List[Dict[str, Any]] = []
        self.classes: Set[type] = set()
        #: The items' classes: a library one's methods are looked up too.
        self.item_types = item_types
        #: Each library name a value may come from (a call, a value's class),
        #: and where it was first met.
        self.sources: Dict[str, str] = {}
        for kind in item_types:
            self.value_of_class(kind, "the items: ")
        self.done: Set[Tuple[type, str]] = set()
        #: Reading a class's ``__hash__``: the ``hash()`` it is made of goes
        #: to a dict or a set, which show no address, not to the loop.
        self.hashing = False

    def add(self, tier: Optional[str], entry: str) -> None:
        bucket = {
            "stateful": self.calls.stateful,
            "effects": self.calls.effects,
            "varies": self.calls.varies,
            "addresses": self.calls.addresses,
            "logs": self.calls.logs,
            "unresolved": self.calls.unresolved,
            None: self.calls.unknown,
        }.get(tier)
        if bucket is not None and entry not in bucket:
            bucket.append(entry)

    def unresolved(self, entry: str) -> None:
        self.add("unresolved", entry)

    def value_of_class(self, kind: type, where: str) -> None:
        """A value of ``kind`` reaches the loop: a library class's operators
        must be listed (see :meth:`untyped_operands`)."""
        if _module_of(kind) != "builtins" and not _is_project(kind):
            self.sources.setdefault(_type_name(kind), where)

    def tier(
        self,
        name: str,
        where: str,
        constructor: bool = False,
        called: Any = None,
        owner: Any = None,
    ) -> None:
        self.sources.setdefault(name, where)
        tier = tier_of(name, constructor)
        if self.hashing and name == "builtins.hash":
            return
        if tier == "safe" and called is not None:
            # A listed package is listed for what its functions compute; one
            # of them that sets something of the process is not covered.
            if sets_shared_state(called, owner):
                tier = "stateful"
        if tier is None and is_trusted(name, self.trust):
            # Not listed, and the caller vouches for its package.
            return
        if tier != "safe":
            self.add(tier, f"{where}{name}()")

    # -- a call site ---------------------------------------------------

    def site(self, site: Site, scope: _Scope, depth: int) -> None:
        if site.operator:
            self.operator(site, scope, depth)
            return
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
        if not isinstance(value, (types.ModuleType, type)) and not callable(value):
            self.value_of_class(type(value), where)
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

    # -- an operator ---------------------------------------------------

    def operator(self, site: Site, scope: _Scope, depth: int) -> None:
        """``a + b`` and the rest: a call of the operand's class's method.
        An operand that resolves is classified by its class; one whose type
        cannot be told is classified against every class it may be (see
        :meth:`untyped_operands`)."""
        where = f"line {site.line}: "
        path = site.path
        first = path[0]
        if first[0] == "name" and first[1] in scope.inline:
            # A function or class the body defines: its own code is read.
            return
        if site.operator and site.operator[0].startswith("made:"):
            # ``with C(...):``: a project class's __enter__/__exit__ are
            # read; what anything else makes (a library's ``open``, a
            # project function's return value) is classified as the call
            # it is, except a project function's result, whose type is
            # not known: its methods are looked for in every project class.
            methods = tuple(name[len("made:") :] for name in site.operator)
            found, value = (
                _peek(path, scope)
                if first[0] == "name" and first[1] not in scope.unknowable
                else (False, None)
            )
            if found and isinstance(value, type):
                if _is_project(value):
                    self.methods_of(value, methods, where, depth, True)
                return
            if found and not _is_project(value):
                return
            for name in methods:
                if name not in self.untyped:
                    self.untyped[name] = where
                    self.untyped_shown[name] = site.shown
            return
        typed = (
            first[0] == "name"
            and first[1] not in scope.unknowable
            and not (first[1] == scope.receiver and scope.cls is not None)
        )
        if typed:
            found, value = _peek(path, scope)
            if found:
                # What the value is, and what a container it is holds, may
                # be handed on as a value of untold type.
                self.value_of_class(type(value), where)
                for held in _types_inside(value):
                    self.value_of_class(held, where)
                kind = value if isinstance(value, type) else type(value)
                if isinstance(value, type):
                    # An operator on a class itself runs its metaclass's.
                    kind = type(value)
                self.methods_of(
                    kind, tuple(o for o in site.operator if o), where, depth, True
                )
                return
        if first[0] == "name" and first[1] == scope.receiver and scope.cls is not None:
            if len(path) == 1:
                self.methods_of(scope.cls, site.operator, where, depth, library=True)
                return
        for operator in site.operator:
            if operator and operator not in self.untyped:
                self.untyped[operator] = where
                self.untyped_shown[operator] = site.shown

    def methods_of(
        self,
        kind: type,
        operators: Tuple[str, ...],
        where: str,
        depth: int,
        library: bool,
    ) -> None:
        """Classify the methods ``operators`` calls on an instance of
        ``kind``: a builtin type's are safe, a project class's are read, a
        library class's are looked up in the table (when ``library``)."""
        if _is_project(kind):
            self.classes.add(kind)
        for operator in operators:
            if not operator or (kind, operator) in self.done:
                continue
            self.done.add((kind, operator))
            entry = f"{where}{_type_name(kind)}.{operator.lstrip('.=~')}()"
            if operator[0] in ".=~":
                self.descriptor(kind, operator, entry, where, depth, library)
                continue
            defining, attribute = _mro_lookup(kind, operator)
            if defining is None or _module_of(defining) == "builtins":
                continue
            if attribute is None:
                # ``__hash__ = None``: the operator raises TypeError.
                continue
            if _is_project(defining):
                self.attribute(attribute, kind, defining, operator, entry, where, depth)
            elif library:
                self.tier(f"{_type_name(defining)}.{operator}", where)

    def descriptor(
        self,
        kind: type,
        operator: str,
        entry: str,
        where: str,
        depth: int,
        library: bool,
    ) -> None:
        """``o.name``, ``o.name = v``, ``del o.name`` through ``kind``: a
        property's function, or another descriptor's ``__get__``/``__set__``/
        ``__delete__``. A function stored on the class is only looked up."""
        name = operator[1:]
        defining, attribute = _mro_lookup(kind, name)
        if defining is None or _module_of(defining) == "builtins":
            return
        if isinstance(attribute, property):
            function = {".": attribute.fget, "=": attribute.fset, "~": attribute.fdel}[
                operator[0]
            ]
            if function is None:
                return
            if _is_project(function):
                self.attribute(function, kind, defining, name, entry, where, depth)
            elif library:
                self.tier(f"{_type_name(defining)}.{name}", where)
            return
        if isinstance(
            attribute,
            (types.FunctionType, staticmethod, classmethod, types.BuiltinFunctionType),
        ) or not hasattr(type(attribute), "__get__"):
            return
        if operator[0] == "." and isinstance(attribute, _TUPLE_FIELD):
            # A namedtuple's field: reading it reads an item of the tuple.
            return
        method = {".": "__get__", "=": "__set__", "~": "__delete__"}[operator[0]]
        owner, function = _mro_lookup(type(attribute), method)
        if owner is None or _module_of(owner) == "builtins":
            return
        if _is_project(owner):
            self.attribute(
                function, type(attribute), owner, method, entry, where, depth
            )
        elif library:
            self.tier(f"{_type_name(defining)}.{name}", where)

    def untyped_operands(self, depth: int) -> None:
        """The operators on values whose type cannot be told, against every
        class such a value may be: each project class the code read can
        reach (and its subclasses), and the items' classes. Reading one
        method may find more; this runs until nothing new is found."""
        while True:
            before = (len(self.done), len(self.untyped), len(self.classes))
            candidates = set(self.classes)
            for namespace in self.namespaces:
                candidates |= _project_classes_in(namespace.values())
            candidates |= {kind for kind in self.item_types if _is_project(kind)}
            candidates = _with_subclasses(candidates)
            self.classes |= candidates
            operators = tuple(self.untyped)
            for kind in sorted(candidates, key=_type_name):
                for operator in operators:
                    self.methods_of(
                        kind, (operator,), self.untyped[operator], depth, library=False
                    )
            for kind in sorted(self.item_types, key=_type_name):
                if not _is_project(kind):
                    for operator in operators:
                        self.methods_of(
                            kind, (operator,), self.untyped[operator], depth, True
                        )
            if (len(self.done), len(self.untyped), len(self.classes)) == before:
                break
        # A value of untold type may be of any class a library the loop
        # reaches makes: each such library must list the operator.
        for name, met in sorted(self.sources.items()):
            if is_trusted(name, self.trust):
                continue
            for operator, where in self.untyped.items():
                if not operator_is_listed(name, operator):
                    shown = operator if operator[0] not in ".=~" else "an attribute"
                    operand = self.untyped_shown.get(operator)
                    # Where the library was met: a class found in what the
                    # loop reaches (sys.modules, a list) depends on what is
                    # there at the time, so say where it came from.
                    # ``where`` is the operator's site; ``met`` is where the
                    # library was found, often far from it.
                    entry = (
                        f"{where}{shown} on a value whose type cannot be told, "
                        f"which may be one {name}() makes ({name} was met at "
                        f"{met.rstrip(': ')})"
                        + (f"; the value is {operand}" if operand else "")
                    )
                    self.add(None, entry)
                    self.calls.packages.setdefault(entry, name.split(".")[0])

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
                        _own(defining)[method],
                        kind,
                        defining,
                        method,
                        entry,
                        where,
                        depth,
                    )
                    return None
                name = f"{_type_name(defining)}.{method}"
                self.tier(name, where, called=value, owner=owner)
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
            self.tier(name, where, called=value)
            return name
        if isinstance(value, type):
            return self.construct(value, dotted, entry, where, depth)
        if type(value).__name__ == "cython_function_or_method":
            # Its type is of a module Cython makes up (``_cython_3_2_9``),
            # which no package holds; the function names its own.
            name = dotted or f"{value.__module__}.{value.__name__}"
            self.tier(name, where, called=value)
            return name
        if isinstance(value, (types.BuiltinFunctionType, types.BuiltinMethodType)):
            bound = getattr(value, "__self__", None)
            if bound is None or isinstance(bound, types.ModuleType):
                module = getattr(value, "__module__", None) or (
                    bound.__name__ if bound is not None else "builtins"
                )
                name = dotted or f"{module}.{value.__name__}"
            else:
                name = f"{_type_name(type(bound))}.{value.__name__}"
            self.tier(name, where, called=value)
            return name
        if callable(value):
            kind = type(value)
            if not _is_project(kind):
                name = dotted or _type_name(kind)
                self.tier(name, where, called=value)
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
        self.classes.add(cls)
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
        for base in _mro(cls)[1:]:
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
            if generated == "dataclass" and name != "__init__":
                # __repr__, __eq__, __lt__, __hash__, a frozen one's
                # __setattr__: the same method of each field's value.
                self.untyped.setdefault(name, where)
                return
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
        self.namespaces.append(func.__globals__)
        if func.__closure__:
            self.namespaces.append(
                {
                    str(index): cell.cell_contents
                    for index, cell in enumerate(func.__closure__)
                    if _has_contents(cell)
                }
            )
        if cls is not None and _is_project(cls):
            self.classes.add(cls)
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
        hashing = self.hashing
        self.hashing = cls is not None and node.name == "__hash__"
        for site in sites(node.body):
            self.site(site, scope, depth - 1)
        self.hashing = hashing


def classify_calls(
    loop_sites: Tuple[Site, ...],
    func: Callable,
    env: Dict[str, Any],
    loop_locals: Set[str],
    inline: Set[str],
    imports: Dict[str, Tuple[str, Optional[str]]],
    trust: Tuple[str, ...] = (),
    items: Any = (),
) -> Calls:
    """What the loop's calls do: ``loop_sites`` are the body's, resolved
    against ``env`` (the function's variables before the loop) and then
    ``func``'s globals, closure and builtins; ``loop_locals`` are the names
    the body binds, which hold nothing yet, except ``imports``, the names
    it binds only by importing (``local_imports``), which are resolved
    from the modules already loaded. A call the table does not list
    whose name is in a package ``trust`` names counts as safe. ``items``
    are what the loop goes over: their classes (and those of what each
    holds, one level down) are what an operator on the loop's variable may
    call."""
    from .parallelize import _resolve

    def lookup(name: str) -> Tuple[bool, Any]:
        if name in env:
            return True, env[name]
        return _resolve(func, name)

    reader = _Reader(trust, _types_held(items))
    reader.namespaces.append(env)
    reader.namespaces.append(getattr(func, "__globals__", {}))
    scope = _Scope(lookup, loop_locals, inline, imports)
    for site in loop_sites:
        reader.site(site, scope, _DEPTH)
    # Before every class an untold value *may* be of is added.
    reader.calls.classes = frozenset(reader.classes | reader.item_types)
    reader.untyped_operands(_DEPTH)
    return reader.calls


def _has_contents(cell: Any) -> bool:
    try:
        cell.cell_contents
    except ValueError:
        return False
    return True


#: How many values of a container are looked at for their classes.
_SAMPLED = 10000


def _types_held(values: Any) -> FrozenSet[type]:
    """The classes of ``values`` and of what each holds, one level down
    (a list's elements, a dict's keys and values)."""
    found: Set[type] = set()
    try:
        values = list(values)
    except TypeError:
        return frozenset()
    for value in values:
        found.add(type(value))
        found |= _types_inside(value)
    return frozenset(found)


def _types_inside(value: Any) -> Set[type]:
    if isinstance(value, dict):
        held = [*list(value.keys())[:_SAMPLED], *list(value.values())[:_SAMPLED]]
    elif isinstance(value, (list, tuple, set, frozenset)):
        held = list(value)[:_SAMPLED]
    else:
        return set()
    return {type(element) for element in held}


def _project_classes_in(values: Any) -> Set[type]:
    """The project classes among ``values``: a class, an instance's class,
    the classes a project module defines, and the classes of what a list,
    tuple, set or dict there holds."""
    from .utils import _is_local_module, _module_namespace

    found: Set[type] = set()
    for value in list(values):
        if issubclass(type(value), types.ModuleType):
            if _is_local_module(value):
                space = _module_namespace(value)
                found |= {
                    member
                    for member in space.values()
                    if isinstance(member, type)
                    and _module_of(member) == space.get("__name__")
                }
            continue
        if isinstance(value, type):
            if _is_project(value):
                found.add(value)
            continue
        if _is_project(type(value)) and not isinstance(
            value, (types.FunctionType, types.MethodType)
        ):
            found.add(type(value))
        found |= {kind for kind in _types_inside(value) if _is_project(kind)}
    return found


def _with_subclasses(classes: Set[type]) -> Set[type]:
    """``classes`` and every project class that derives from one."""
    found = set(classes)
    pending = list(classes)
    while pending:
        kind = pending.pop()
        try:
            # ``type``'s own method: no metaclass code runs.
            below: List[type] = type.__subclasses__(kind)
        except TypeError:
            continue
        for sub in below:
            if sub not in found and _is_project(sub):
                found.add(sub)
                pending.append(sub)
    return found
