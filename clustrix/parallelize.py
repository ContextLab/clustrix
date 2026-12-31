"""Dividing the loop of a function marked ``@cluster(parallel=True)``.

The user says the passes of the loop are independent. This module finds the
loop, refuses what cannot be divided, and builds two functions from the
source:

* the **body**, ``__cx_body__(item, log, *inputs)``: one pass. Each statement
  that collects something (``out.append(v)``, ``total += v``) is replaced by a
  call of ``log`` with the values it needs.
* the **caller's copy**: the function as written, with the loop statement
  replaced by a loop over what the pieces logged, which runs the original
  collecting statements, in loop order, on the caller's own objects.

The pieces run ``clustrix.loop_piece.run_piece``, in worker processes or
cluster jobs; :class:`LoopPlan` is given a ``dispatch`` function that starts
them. The rules the user accepts, and what differs from an ordinary call, are
in ``docs/source/parallel_loops.rst``. A function that is not marked never
comes here.
"""

import ast
import builtins
import collections
import contextlib
import contextvars
import dis
import importlib.util
import inspect
import io
import itertools
import numbers
import re
import sys
import types
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Generator,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import __future__
import cloudpickle

from .loop_workers import add_note, rebuilt_error

#: Names in the generated code. They end in underscores so that a class does
#: not mangle them.
_LOOP = "__cx_loop__"
_ITEM = "__cx_item__"
_LOG = "__cx_log__"
_BODY = "__cx_body__"
_SCOPE = "__cx_scope__"
#: Stands in the caller's copy for :func:`_begin`, which is put into the
#: code's constants: the function's globals and locals stay as they were.
_BEGIN = "__cx_begin__"

_COLLECTING = frozenset({"append", "extend", "add"})
_LOGGING = frozenset({"debug", "info", "warning", "error", "critical"})
_INDEXERS = frozenset({"loc", "iloc", "at", "iat"})
_EVALUATES = frozenset({"query", "eval", "evaluate"})  # of pandas, numexpr
_SEES_EVERY_NAME = frozenset({"locals", "vars", "eval", "exec", "dir"})
_COMPREHENSIONS = {ast.ListComp: "list", ast.SetComp: "set", ast.DictComp: "dict"}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_ATOMS = (int, float, complex, str, bytes, type(None))
_FUTURE_FLAGS = 0
for _name in __future__.all_feature_names:
    _FUTURE_FLAGS |= getattr(__future__, _name).compiler_flag


def _file_of(function: Callable) -> str:
    """Where ``function`` is, as a message says it."""
    name = function.__code__.co_filename
    return "a notebook cell" if "ipykernel_" in name else name


class LoopError(ValueError):
    """The loop of a ``@cluster(parallel=True)`` function cannot be divided.

    The message names the line and says what to change.
    """


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------


class _Bound(ast.NodeVisitor):
    """The names statements give a value, nested functions left out."""

    def __init__(self, nodes: Iterable[ast.AST]):
        self.names: Set[str] = set()
        #: Names that ``x += v`` changes; in ``names`` too only if something
        #: else assigns them.
        self.augmented: Set[str] = set()
        for node in nodes:
            self.visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Store):
            self.names.add(node.id)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name):
            self.augmented.add(node.target.id)
        self.visit(node.value)

    def _definition(self, node: Any) -> None:
        self.names.add(node.name)

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _definition

    def visit_Lambda(self, node: ast.Lambda) -> None:
        pass

    def _comprehension(self, node: ast.AST) -> None:
        # Its own names are its own; ``:=`` binds in the function.
        for inner in ast.walk(node):
            if isinstance(inner, ast.NamedExpr):
                self.names.add(inner.target.id)

    visit_ListComp = visit_SetComp = visit_DictComp = _comprehension
    visit_GeneratorExp = _comprehension

    def _import(self, node: Any) -> None:
        for alias in node.names:
            self.names.add(alias.asname or alias.name.split(".")[0])

    visit_Import = visit_ImportFrom = _import

    def _named(self, node: Any) -> None:  # except ... as e, case [*rest]
        name = getattr(node, "rest", None) or getattr(node, "name", None)
        if name:
            self.names.add(name)
        self.generic_visit(node)

    visit_ExceptHandler = visit_MatchAs = visit_MatchStar = _named
    visit_MatchMapping = _named


def _own_nodes(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Every node in ``nodes``; of a nested function, only its definition."""
    pending = list(nodes)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            pending += ast.iter_child_nodes(node)


def _parameters(arguments: ast.arguments) -> Set[str]:
    every = arguments.posonlyargs + arguments.args + arguments.kwonlyargs
    every += [a for a in (arguments.vararg, arguments.kwarg) if a is not None]
    return {argument.arg for argument in every}


def _reads(
    node: ast.AST, later: bool = True, hidden: frozenset = frozenset()
) -> Iterator[ast.Name]:
    """The variables of the enclosing function that ``node`` reads.

    ``later``: also those a function defined in ``node`` reads when called.
    """
    if isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Store) and node.id not in hidden:
            yield node
        return
    if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
        if node.target.id not in hidden:
            yield node.target
    inner = hidden
    skipped: Sequence[ast.AST] = ()
    if isinstance(node, _FUNCTIONS):
        within: Any = node.body
        body = within if isinstance(within, list) else [within]
        if later:
            own = _parameters(node.args) | _Bound(body).names
            for statement in body:
                yield from _reads(statement, later, hidden | own)
        skipped = body
    elif isinstance(node, tuple(_COMPREHENSIONS) + (ast.GeneratorExp,)):
        first = node.generators[0].iter  # type: ignore[attr-defined]
        yield from _reads(first, later, hidden)
        inner = hidden | _Bound(g.target for g in node.generators).names  # type: ignore[attr-defined]
    for child in ast.iter_child_nodes(node):
        if child not in skipped:
            yield from _reads(child, later, inner)


class _Flow:
    """Reads of ``names`` before they have a value.

    With ``certain``, only reads that no path through the code gives a value
    first; otherwise every read that some path leaves without one.
    """

    def __init__(self, names: Set[str], certain: bool, loops_run: bool = False):
        self.names = names
        self.certain = certain
        #: Whether a loop is taken to run at least once.
        self.loops_run = certain or loops_run
        self.found: List[ast.Name] = []

    def _read(self, have: Set[str], *nodes: Optional[ast.AST]) -> None:
        for node in nodes:
            if node is None:
                continue
            given = have | {
                n.target.id for n in ast.walk(node) if isinstance(n, ast.NamedExpr)
            }
            for name in _reads(node, later=not self.certain):
                if name.id in self.names and name.id not in given:
                    self.found.append(name)
            have |= given

    def _merge(self, ends: List[Optional[Set[str]]]) -> Optional[Set[str]]:
        reached = [end for end in ends if end is not None]
        if not reached:
            return None
        if self.certain:
            return set().union(*reached)
        return reached[0].intersection(*reached[1:])

    def block(self, nodes: List[ast.stmt], have: Set[str]) -> Optional[Set[str]]:
        """What has a value after ``nodes``; None if they never end."""
        have = set(have)
        for node in nodes:
            after = self._statement(node, have)
            if after is None:
                return None
            have = after
        return have

    def _statement(self, node: Any, have: Set[str]) -> Optional[Set[str]]:
        bound = _Bound([node]).names
        if isinstance(node, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
            self._read(have, node)
            return None
        if isinstance(node, ast.If):
            self._read(have, node.test)
            return self._merge(
                [self.block(node.body, have), self.block(node.orelse, have)]
            )
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            if isinstance(node, ast.While):
                self._read(have, node.test)
                inside = have
            else:
                self._read(have, node.iter)
                inside = have | _Bound([node.target]).names
            if self.certain:
                inside = inside | bound
            self.block(node.body, inside)
            after = have | bound if self.loops_run else have
            self.block(node.orelse, after)
            return after
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._read(have, item.context_expr)
                if item.optional_vars is not None:
                    have |= _Bound([item.optional_vars]).names
            return self.block(node.body, have)
        if hasattr(node, "handlers"):  # try, try-star
            done = self.block(node.body, have)
            if done is not None:
                done = self.block(node.orelse, done)
            start = have | _Bound(node.body).names if self.certain else have
            ends = [done]
            for handler in node.handlers:
                self._read(start, handler.type)
                caught = start | ({handler.name} if handler.name else set())
                ends.append(self.block(handler.body, caught))
            end = self._merge(ends)
            last = self.block(node.finalbody, start if end is None else end)
            return None if end is None else last
        if isinstance(node, ast.Match):
            self._read(have, node.subject)
            ends = [have]
            for case in node.cases:
                matched = have | _Bound([case.pattern]).names
                self._read(matched, case.guard)
                ends.append(self.block(case.body, matched))
            return self._merge(ends)
        self._read(have, node)
        return have | bound


# --------------------------------------------------------------------------
# The function's source
# --------------------------------------------------------------------------


def _source_of(func: Any) -> ast.FunctionDef:
    """The ``def`` statement ``func`` was made from, with its line numbers."""
    name = getattr(func, "__name__", repr(func))
    if not isinstance(func, types.FunctionType) or name == "<lambda>":
        raise LoopError(
            f"@cluster(parallel=True) needs a function written with `def`; "
            f"{name} is not one."
        )
    if hasattr(func, "__wrapped__"):
        raise LoopError(
            f"{name}: another decorator is between @cluster(parallel=True) and "
            f"the function, and its effect on the loop cannot be known. Put "
            f"@cluster directly above `def`."
        )
    if (
        inspect.isgeneratorfunction(func)
        or inspect.iscoroutinefunction(func)
        or inspect.isasyncgenfunction(func)
    ):
        raise LoopError(
            f"{name} is a generator or an async function, whose loop cannot be "
            f"divided. Collect the values in a list and return it."
        )
    try:
        lines, first = inspect.getsourcelines(func)
    except (OSError, TypeError) as error:
        raise LoopError(
            f"{name}: Python has no source for it ({error}), and the loop is "
            f"found by reading the source. Define the function in a file or a "
            f"notebook cell."
        ) from None
    source = "".join(lines)
    # Under ``if 1:`` rather than dedented, which would change the text of a
    # string that goes over several lines.
    indented = source[:1].isspace()
    try:
        tree = ast.parse("if 1:\n" + source if indented else source)
    except SyntaxError:
        tree = ast.Module([], [])
    ast.increment_lineno(tree, first - 1 - indented)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func.__name__:
            node.decorator_list = []
            if _same_code(_compiled(func, node), func.__code__):
                return node
    raise LoopError(
        f"{name}: the source found for it is not the code that is running; the "
        f"file has probably been edited since it was imported. Import it again."
    )


def _class_of(func: types.FunctionType) -> Optional[str]:
    """The class a method was written in, which decides how ``__x`` is read."""
    parts = func.__qualname__.split(".")
    if len(parts) > 1 and parts[-2] != "<locals>":
        return parts[-2]
    return None


def _compiled(func: types.FunctionType, definition: ast.FunctionDef) -> types.CodeType:
    """The code of ``definition``, compiled in the scopes ``func`` was in."""
    free = [name for name in func.__code__.co_freevars if name != "__class__"]
    owner = _class_of(func)
    template = f"def {_SCOPE}({', '.join(free)}):\n"
    # A function that names itself, or its class, reads a global.
    for name in {definition.name, owner} - {None, *free}:
        template += f" global {name}\n"
    template += f" class {owner}:\n  pass" if owner else " pass"
    tree = ast.parse(template)
    scope: Any = tree.body[0]
    if owner:
        scope.body[-1].body = [definition]
    else:
        scope.body[-1] = definition
    ast.fix_missing_locations(tree)
    with warnings.catch_warnings():
        # The user has seen the warnings of this source already.
        warnings.simplefilter("ignore")
        code = compile(
            tree,
            func.__code__.co_filename,
            "exec",
            flags=func.__code__.co_flags & _FUTURE_FLAGS,
            dont_inherit=True,
        )
    pending = [code]
    while pending:
        current = pending.pop(0)
        if current.co_name == definition.name:
            return current
        pending += [c for c in current.co_consts if isinstance(c, types.CodeType)]
    raise AssertionError(f"{definition.name} was compiled and is not there")


def _operations(code: types.CodeType) -> List[Tuple[str, Any]]:
    """The operators and stores in ``code``, in order.

    Not all of its instructions: which one looks up ``np.zeros`` depends on
    the import statements of the whole file.
    """
    return [
        (found.opname, found.arg)
        for found in dis.get_instructions(code)
        if found.opname.startswith(
            ("BINARY_", "COMPARE_", "CONTAINS_", "IS_", "STORE_")
        )
        or found.opname.startswith(("UNARY_", "INPLACE_", "RETURN_"))
    ]


def _same_code(one: types.CodeType, other: types.CodeType) -> bool:
    names = other.co_names + other.co_varnames
    if any(name.startswith("@py") for name in names):
        return True  # pytest has rewritten the function's assert statements
    if (one.co_names, one.co_varnames, one.co_freevars, _operations(one)) != (
        other.co_names,
        other.co_varnames,
        other.co_freevars,
        _operations(other),
    ) or len(one.co_consts) != len(other.co_consts):
        return False
    for a, b in zip(one.co_consts, other.co_consts):
        if isinstance(a, types.CodeType) and isinstance(b, types.CodeType):
            if not _same_code(a, b):
                return False
        elif isinstance(a, str) and "<locals>" in a:
            continue  # Python 3.10 keeps the qualified name of a function
        elif type(a) is not type(b) or a != b:
            return False
    return True


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


def _copied(node: Any) -> Any:
    """A copy of a syntax node, by its syntax fields only.

    Not ``copy.deepcopy``: IPython's traceback display sets a ``parent`` on
    the nodes it reads, among them the ``Load`` and ``Store`` objects that
    ``ast.parse`` shares among all trees, and a deep copy follows it into a
    whole foreign module.
    """
    if isinstance(node, list):
        return [_copied(item) for item in node]
    if not isinstance(node, ast.AST):
        return node
    return type(node)(
        **{
            name: _copied(getattr(node, name))
            for name in (*node._fields, *node._attributes)
            if hasattr(node, name)
        }
    )


def _text(node: ast.AST) -> str:
    text = ast.unparse(node)
    return f"`{text}`" if len(text) <= 60 else f"`{text[:57]}...`"


def _comprehension_in(statement: ast.stmt) -> Optional[ast.expr]:
    """The comprehension that is a statement's value, or the first argument
    of the call that is."""
    value: Any = getattr(statement, "value", None)
    while isinstance(value, ast.Call) and value.args:
        function: ast.expr = value.func
        while isinstance(function, ast.Attribute):
            function = function.value
        if not isinstance(function, ast.Name):
            return None
        value = value.args[0]
    return value if type(value) in _COMPREHENSIONS else None


def _find_loop(body: List[ast.stmt]) -> Tuple[int, Any]:
    """``(position, loop)``: the first ``for`` statement at the top level;
    without one, the first comprehension."""
    for position, statement in enumerate(body):
        if isinstance(statement, ast.For):
            return position, statement
    for position, statement in enumerate(body):
        found = _comprehension_in(statement)
        if found is not None:
            return position, found
    raise LoopError(
        "there is no loop to divide. clustrix divides the first `for` "
        "statement at the top level of the function (not one inside `if`, "
        "`with`, `while` or a helper), or, without one, a list, dict or set "
        "comprehension that is the value of a statement. Move the loop there, "
        "or remove parallel=True."
    )


def _as_statements(loop: Any) -> List[ast.stmt]:
    """One pass of a comprehension, as statements that log its value."""
    values = [loop.key, loop.value] if isinstance(loop, ast.DictComp) else [loop.elt]
    inner: ast.stmt = _log_call(0, values)
    for position in range(len(loop.generators) - 1, -1, -1):
        part = loop.generators[position]
        for test in reversed(part.ifs):
            inner = ast.If(test, [inner], [])
        if position:
            inner = ast.For(part.target, part.iter, [inner], [], None)
    return [ast.fix_missing_locations(ast.copy_location(inner, loop))]


def _log_call(site: int, values: List[ast.expr]) -> ast.Expr:
    arguments: List[ast.expr] = [ast.Constant(site), *values]
    return ast.Expr(ast.Call(ast.Name(_LOG, ast.Load()), arguments, []))


class _Body(ast.NodeTransformer):
    """The loop's body as one pass: collecting statements log their values."""

    def __init__(self, own: Set[str], modules: Set[str]):
        self.own = own  # names a pass gives a value
        self.modules = modules
        #: The collecting statements, with the logged values in place of the
        #: expressions that computed them.
        self.sites: List[_Site] = []
        #: What is collected into -> the first statement that does.
        self.collectors: Dict[str, ast.stmt] = {}
        #: Those a statement makes longer or adds to as a whole.
        self.grown: Set[str] = set()
        self._inner_loops = 0

    # Not the loop's own statements.
    def _leave(self, node: Any) -> Any:
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _leave
    visit_Lambda = _leave

    def _refuse(self, node: ast.AST, why: str) -> None:
        raise LoopError(f"line {getattr(node, 'lineno', '?')}: {why}")

    def _inner_loop(self, node: Any) -> Any:
        self._inner_loops += 1
        node.body = [self.visit(s) for s in node.body]
        self._inner_loops -= 1
        node.orelse = [self.visit(s) for s in node.orelse]
        return node

    visit_For = visit_While = _inner_loop

    def visit_Continue(self, node: ast.Continue) -> ast.stmt:
        return node if self._inner_loops else ast.copy_location(ast.Return(None), node)

    def visit_Break(self, node: ast.Break) -> ast.stmt:
        if not self._inner_loops:
            self._refuse(
                node,
                "`break` ends the loop early, and the pieces of a divided loop "
                "run at the same time. Go over only the items that are needed, "
                "or let every pass run and choose from the results.",
            )
        return node

    def visit_Return(self, node: ast.Return) -> ast.stmt:
        self._refuse(
            node,
            "`return` inside the loop ends it early, and the pieces of a "
            "divided loop run at the same time. Collect the values and return "
            "after the loop.",
        )
        return node

    def visit_Global(self, node: ast.Global) -> ast.stmt:
        return ast.copy_location(ast.Pass(), node)

    def _dotted(self, node: ast.AST) -> Optional[str]:
        """The variable ``a.b.c`` starts from, if a pass does not set it."""
        while isinstance(node, ast.Attribute):
            node = node.value
        if isinstance(node, ast.Name) and node.id not in self.own:
            return node.id
        return None

    def _collection(self, node: ast.AST) -> Optional["_Place"]:
        """``C`` for ``C[k]``, ``C[k][j]`` and ``C.loc[k]``."""
        if not isinstance(node, ast.Subscript):
            return None
        sliced = any(isinstance(n, ast.Slice) for n in ast.walk(node.slice))
        depth = 0
        while isinstance(node, ast.Subscript):
            node = node.value
            depth += 1
        indexer = None
        if isinstance(node, ast.Attribute) and node.attr in _INDEXERS:
            indexer, node = node.attr, node.value
        if isinstance(node, ast.Name) and node.id not in self.own | self.modules:
            return _Place(node.id, depth, indexer, sliced)
        return None

    def _site(
        self,
        original: ast.stmt,
        replayed: ast.stmt,
        how: str,
        values: List[ast.expr],
        indices: int,
        places: List["_Place"],
        unpacked: bool = False,
    ) -> ast.stmt:
        """``indices``: how many of ``values`` say where to write. They are in
        the order Python computes them: those come first, but for ``=``."""
        for place in places:
            self.collectors.setdefault(place.root, original)
            if how in ("append", "items", "add") and not place.depth:
                self.grown.add(place.root)
        ast.copy_location(replayed, original)
        text = f"line {original.lineno}: {_text(original)}"
        others = len(values) - indices
        self.sites.append(_Site(replayed, text, how, places, others, indices, unpacked))
        call = _log_call(len(self.sites) - 1, values)
        return ast.fix_missing_locations(ast.copy_location(call, original))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.stmt:
        if node.value is None or self._collection(node.target) is None:
            return node
        plain = ast.Assign([node.target], node.value)
        return self.visit_Assign(ast.copy_location(plain, node))

    def visit_Assign(self, node: ast.Assign) -> ast.stmt:
        parts: List[ast.expr] = []
        unpacked = [isinstance(t, (ast.Tuple, ast.List)) for t in node.targets]
        for target, several in zip(node.targets, unpacked):
            parts += target.elts if several else [target]  # type: ignore[attr-defined]
        places = [self._collection(part) for part in parts]
        if not any(places):
            return node
        if not all(places) or len(set(unpacked)) > 1:
            self._refuse(
                node,
                f"{_text(node)} sets a variable and collects a value in one "
                f"statement. Compute the value first, then write it in a "
                f"statement of its own.",
            )
        original = _copied(node)
        values: List[ast.expr] = []
        node.value = _hole(node.value, values)
        before = len(values)
        for part in parts:
            _fill_index(part, values)
        found = [place for place in places if place is not None]
        indices = len(values) - before
        return self._site(original, node, "assign", values, indices, found, unpacked[0])

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.stmt:
        target = node.target
        if isinstance(target, ast.Name) and target.id not in self.own:
            place: Optional[_Place] = _Place(target.id)
        else:
            place = self._collection(target)
        if place is None:
            return node
        original = _copied(node)
        values: List[ast.expr] = []
        _fill_index(target, values)
        indices = len(values)
        node.value = _hole(node.value, values)
        return self._site(original, node, "add", values, indices, [place])

    def visit_Expr(self, node: ast.Expr) -> ast.stmt:
        call = node.value
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            return node
        method, base = call.func.attr, call.func.value
        plain = not any(isinstance(a, ast.Starred) for a in call.args)
        original = _copied(node)
        values: List[ast.expr] = []
        if (
            method in _COLLECTING
            and plain
            and len(call.args) == 1
            and not call.keywords
        ):
            place = self._collection(base)
            root = self._dotted(base)
            if place is None and root is not None and root not in self.modules:
                place = _Place(root)
            if place is None:
                return node
            if isinstance(base, ast.Attribute):
                self._refuse(
                    node,
                    f"{_text(node)} collects into an attribute of `{root}`, "
                    f"which each piece of the loop has its own copy of. "
                    f"Collect into a list made before the loop, and set the "
                    f"attribute after it.",
                )
            if isinstance(base, ast.Subscript):
                _fill_index(base, values)
            indices = len(values)
            call.args = [_hole(call.args[0], values)]
            how = "items" if method == "extend" else "append"
            return self._site(original, node, how, values, indices, [place])
        keywords = {keyword.arg for keyword in call.keywords}
        if (
            method in _LOGGING
            and self._dotted(base)
            and keywords.isdisjoint({None, "exc_info", "stack_info"})
        ):
            call.args = [
                (
                    ast.Starred(_hole(ast.List([a], ast.Load()), values), ast.Load())
                    if isinstance(a, ast.Starred)
                    else _hole(a, values)
                )
                for a in call.args
            ]
            for keyword in call.keywords:
                keyword.value = _hole(keyword.value, values)
            return self._site(original, node, "log", values, 0, [])
        return node


@dataclass(frozen=True)
class _Place:
    """What a collecting statement writes to: ``C``, ``C[k]``, ``C.at[k]``."""

    root: str
    depth: int = 0
    indexer: Optional[str] = None
    sliced: bool = False


@dataclass
class _Site:
    """A collecting statement."""

    #: With the logged values in place of the expressions that computed them.
    statement: ast.stmt
    text: str
    how: str  # append, items (extend), assign, add (+=), log
    places: List[_Place]
    #: How many values are written, and how many say where.
    values: int
    indices: int
    unpacked: bool  # a[i], b[i] = v

    def uses(self, collectors: Dict[str, Any]) -> Optional[Tuple[List[str], str]]:
        """How the statement uses its values, in the words of
        ``loop_piece._Writes``; None if it keeps every one."""
        if self.how == "log":
            return ["shown"] * self.values, self.text
        found = {_word(self.how, p, collectors.get(p.root)) for p in self.places}
        word = found.pop() if len(found) == 1 else "watch"
        if self.unpacked:
            word = f"unpack {word}"
        words, index = [word] * self.values, ["index"] * self.indices
        words = words + index if self.how == "assign" else index + words
        return None if set(words) <= {"keep"} else (words, self.text)


def _word(how: str, place: _Place, into: Any) -> str:
    """What becomes of a value that ``how`` writes to ``place`` of ``into``."""
    package = type(into).__module__.partition(".")[0]
    array = (package == "numpy" or hasattr(into, "__array_finalize__")) and not getattr(
        getattr(into, "dtype", None), "hasobject", True
    )
    array = array or (package == "torch" and hasattr(into, "requires_grad"))
    frame = package == "pandas" and hasattr(into, "iloc")
    listed = isinstance(into, (list, collections.deque))
    if how in ("append", "items"):
        if place.depth or listed or isinstance(into, set):
            return "keep" if how == "append" else "items"
        return "watch"
    if array or (frame and place.indexer not in ("at", "iat") and place.depth < 2):
        return "copy"
    if how == "assign":
        if place.depth == 1 and isinstance(into, dict):
            return "keep"
        if place.depth == 1 and listed:
            return "items" if place.sliced else "keep"
        return "watch"
    if place.depth:
        return "copy" if isinstance(into, collections.Counter) else "inner"
    if listed:
        return "items"
    if isinstance(into, (tuple, str, bytes)):
        return "keep"
    if isinstance(into, (set, dict)):
        return "inner"
    return "copy" if isinstance(into, numbers.Number) else "watch"


def _hole(node: ast.expr, values: List[ast.expr]) -> ast.expr:
    """What the replayed statement reads where ``node`` was: a logged value.
    A constant stays where it is."""
    if isinstance(node, ast.Constant):
        return node
    values.append(node)
    logged = ast.Subscript(ast.Name(_LOOP, ast.Load()), ast.Constant(1), ast.Load())
    hole = ast.Subscript(logged, ast.Constant(len(values) - 1), ast.Load())
    return ast.fix_missing_locations(ast.copy_location(hole, node))


def _fill_index(target: ast.AST, values: List[ast.expr]) -> None:
    """Replace the keys in ``C[k]``, ``C[k][j]``, ``C.loc[a:b, c]``."""
    if isinstance(target, ast.Attribute):
        _fill_index(target.value, values)
    if not isinstance(target, ast.Subscript):
        return
    _fill_index(target.value, values)

    def filled(index: Any) -> Any:
        if isinstance(index, ast.Slice):
            for part in ("lower", "upper", "step"):
                bound = getattr(index, part)
                if bound is not None:
                    setattr(index, part, _hole(bound, values))
            return index
        if isinstance(index, ast.Tuple) and not any(
            isinstance(part, ast.Starred) for part in index.elts
        ):
            index.elts = [filled(part) for part in index.elts]
            return index
        return _hole(index, values)

    target.slice = filled(target.slice)


# --------------------------------------------------------------------------
# The plan
# --------------------------------------------------------------------------


@dataclass
class LoopPlan:
    """The loop of one marked function, ready to be divided."""

    name: str
    line: int
    #: One pass: ``body(item, log, *inputs)``.
    body: types.FunctionType
    #: The function, with its loop replaced by the replay.
    caller: types.FunctionType
    #: The variables a pass is given, and those it sets.
    inputs: Tuple[str, ...]
    #: Those of the inputs that only a string in the body names.
    mentioned: FrozenSet[str]
    assigned: Tuple[str, ...]
    #: The collecting statements, and what a comprehension builds.
    sites: Tuple[_Site, ...]
    builds: Optional[str]
    #: The loop variable, when it is a single name.
    target: Optional[str] = None

    def run(
        self,
        args: tuple,
        kwargs: dict,
        pieces: int,
        dispatch: "Dispatch",
        stage: Optional[Callable] = None,
        pack: bool = True,
    ) -> Any:
        """Call the function, its loop divided into at most ``pieces``.

        ``dispatch(function, argument_lists)`` starts one piece per argument
        list and yields what each returned, in order; closed early, it stops
        the others. ``stage(items, inputs)`` may replace values with what a
        piece elsewhere should be given (``auto_stage``). ``pack``: a piece
        returns what it collected as bytes.
        """
        run = _Run(self, pieces, dispatch, stage, pack)
        token = _CURRENT.set(run)
        try:
            return self.caller(*args, **kwargs)
        except Exception as error:
            if run.writing:
                add_note(error, run.where_written())
            name = _PIECE.carried_name(error, self.caller, self.assigned)
            if name is not None:
                raise LoopError(
                    f"{self.name}: `{name}` is set inside the loop and read "
                    f"after it. A divided loop leaves no variables behind. "
                    f"Collect the value, or compute it after the loop."
                ) from error
            raise
        finally:
            _CURRENT.reset(token)
            run.close()


def plan(func: Callable) -> LoopPlan:
    """Find the loop of ``func`` and build what divides it, or raise
    :class:`LoopError`."""
    definition = _source_of(func)
    try:
        return _planned(func, definition)  # type: ignore[arg-type]
    except LoopError as error:
        raise LoopError(f"{func.__name__} ({_file_of(func)}): {error}") from None


def _planned(func: types.FunctionType, definition: ast.FunctionDef) -> LoopPlan:
    position, loop = _find_loop(definition.body)
    statement = definition.body[position]
    before, after = definition.body[:position], definition.body[position + 1 :]
    is_statement = isinstance(loop, ast.For)

    everything = _Bound(definition.body)
    parameters = _parameters(definition.args)
    shared: Set[str] = set()  # declared global
    outer: Set[str] = set()  # declared nonlocal
    for node in _own_nodes(definition.body):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            (shared if isinstance(node, ast.Global) else outer).update(node.names)

    local = (parameters | everything.names | everything.augmented) - shared
    modules = _imported_modules(definition) | {
        name
        for name, value in func.__globals__.items()
        if isinstance(value, types.ModuleType) and name not in local
    }

    if is_statement:
        target, iterable, body = loop.target, loop.iter, loop.body
        # A divided loop has no ``break``, so its ``else`` always runs.
        after = loop.orelse + after
    else:
        target, iterable = loop.generators[0].target, loop.generators[0].iter
        body = _as_statements(loop)
    for node in ast.walk(target):
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            raise LoopError(
                f"line {loop.lineno}: the loop variable is {_text(target)}. Use "
                f"a plain name."
            )
    for node in [n for part in body for n in ast.walk(part)] + list(ast.walk(loop)):
        if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith)) or getattr(
            node, "is_async", False
        ):
            raise LoopError(f"line {loop.lineno}: the loop uses `async`.")

    bound = _Bound([target, *body])
    own = bound.names
    escaping = (own | bound.augmented) & outer | own & shared
    for name in sorted(escaping | _set_outside(body, own)):
        raise LoopError(
            f"line {loop.lineno}: the loop sets `{name}`, a variable from "
            f"outside the function. Each piece of the loop has its own copy, "
            f"so the change would be lost. Collect the values in a variable of "
            f"the function and set `{name}` after the loop."
        )

    transformer = _Body(own, modules)
    hoisted = [n for n in _own_nodes(body) if isinstance(n, ast.Global)]
    first = (definition.args.posonlyargs + definition.args.args)[:1]
    body = [_Super(first).visit(_copied(part)) for part in body]
    if is_statement:
        _check_walk(iterable, target, body)
        body = [transformer.visit(part) for part in body]
    _check_reads(loop, iterable, body, transformer)
    _check_writes(body, transformer)
    _check_names(own, target, body, before, after, is_statement, loop)

    owner = _class_of(func)
    free = set(func.__code__.co_freevars)
    inputs, mentioned = _inputs_of(
        body,
        own | set(transformer.collectors),
        local,
        free,
        owner,
        shared,
        func.__globals__,
    )

    template: Any = ast.parse(
        f"def {_BODY}({', '.join([_ITEM, _LOG, *inputs])}): pass"
    ).body[0]
    unset = [
        ast.parse(f"if {name} is {_LOG}: del {name}").body[0]
        for name in inputs
        if name not in parameters or name in mentioned
    ]
    unpack = ast.Assign([target], ast.Name(_ITEM, ast.Load()))
    ast.fix_missing_locations(ast.copy_location(unpack, target))
    template.body = [*unset, unpack, *body]
    for node in [template, *unset]:
        for inner in ast.walk(node) if node is not template else [node]:
            ast.copy_location(inner, loop)
    ast.fix_missing_locations(template)
    body_code = _compiled(func, template)

    definition.body = [
        *before,
        *hoisted,
        *_replay(loop, statement, iterable, inputs, transformer),
        *after,
    ]
    caller_code = _compiled(func, definition)
    caller_code = caller_code.replace(
        co_consts=tuple(
            _begin if isinstance(c, str) and c == _BEGIN else c
            for c in caller_code.co_consts
        ),
    )
    cells = dict(zip(func.__code__.co_freevars, func.__closure__ or ()))
    caller = types.FunctionType(
        caller_code,
        func.__globals__,
        func.__name__,
        func.__defaults__,
        tuple(cells[name] for name in caller_code.co_freevars),
    )
    caller.__kwdefaults__ = func.__kwdefaults__
    caller.__qualname__ = func.__qualname__
    kind = "" if is_statement else _COMPREHENSIONS[type(loop)]
    return LoopPlan(
        name=func.__name__,
        line=loop.lineno,
        body=types.FunctionType(body_code, func.__globals__, _BODY),
        caller=caller,
        inputs=tuple(inputs),
        mentioned=frozenset(mentioned),
        assigned=tuple(sorted(own)),
        sites=tuple(transformer.sites),
        builds=kind or None,
        target=target.id if isinstance(target, ast.Name) else None,
    )


def _imported_modules(definition: ast.FunctionDef) -> Set[str]:
    """The names the function's own import statements give to modules."""
    found = set()
    for node in ast.walk(definition):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found |= {a.asname or a.name.split(".")[0] for a in node.names}
    return found


def _set_outside(body: Iterable[ast.AST], have: Set[str]) -> Set[str]:
    """The names that functions defined in ``body`` set outside of it.
    ``have``: the names set in ``body`` and around it, within a pass."""
    found: Set[str] = set()
    for function in _own_nodes(body):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound = _Bound(function.body)
            sets = bound.names | bound.augmented
            for node in _own_nodes(function.body):
                if isinstance(node, ast.Global):
                    found |= sets & set(node.names)
                elif isinstance(node, ast.Nonlocal):
                    found |= sets & set(node.names) - have
            inner = have | _parameters(function.args) | bound.names
            found |= _set_outside(function.body, inner)
    return found


class _Super(ast.NodeTransformer):
    """``super()`` in the loop's body as ``super(__class__, self)``: the body
    is a function of its own, and is given both."""

    def __init__(self, first: List[ast.arg]):
        self._first = first

    def _nested(self, node: Any) -> Any:
        for name in _reads(node):
            if name.id in ("super", "__class__"):
                raise LoopError(
                    f"line {name.lineno}: `{name.id}` is used in a function "
                    f"defined inside the loop. Name the class instead."
                )
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _nested

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        named = isinstance(node.func, ast.Name) and node.func.id == "super"
        if named and not node.args and self._first:
            names = ("__class__", self._first[0].arg)
            node.args = [ast.Name(name, ast.Load()) for name in names]
            ast.fix_missing_locations(node)
        return node


def _check_walk(iterable: ast.expr, target: ast.expr, body: List[ast.stmt]) -> None:
    """Refuse ``dirs[:] = ...`` in a loop over ``os.walk``."""
    if (
        not isinstance(iterable, ast.Call)
        or ast.unparse(iterable.func).split(".")[-1] != "walk"
        or not isinstance(target, ast.Tuple)
        or len(target.elts) != 3
        or not isinstance(target.elts[1], ast.Name)
    ):
        return
    folders = target.elts[1].id
    for node in (n for part in body for n in ast.walk(part)):
        changed = isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load)
        changed = changed or (
            isinstance(node, ast.Attribute)
            and node.attr in ("remove", "clear", "pop", "sort", "append", "extend")
        )
        if changed and ast.unparse(node.value) == folders:  # type: ignore[attr-defined]
            raise LoopError(
                f"line {node.lineno}: the loop changes `{folders}` to tell "  # type: ignore[attr-defined]
                f"os.walk where to go. The folders are listed before the first "
                f"pass, so this has no effect. List the folders in a function "
                f"of your own, and go over its result."
            )


def _check_reads(
    loop: Any, iterable: ast.expr, body: List[ast.stmt], found: _Body
) -> None:
    """Refuse a loop that reads what it collects."""
    for part in body:
        for name in _reads(part):
            if name.id not in found.collectors:
                continue
            write = found.collectors[name.id]
            what = (
                f"line {name.lineno}: the loop reads `{name.id}` and also "
                f"collects into it ({_text(write)}, line {write.lineno}). A pass "
                f"cannot see what other passes collected."
            )
            if name.id in found.grown:
                what += (
                    " Read it after the loop, or compute what is needed from "
                    "the loop variable."
                )
            else:
                what += (
                    f" Write the results to a new array or list, and leave "
                    f"`{name.id}` as it was."
                )
            raise LoopError(what)
    for name in _reads(iterable):
        if name.id in found.grown:
            raise LoopError(
                f"line {loop.lineno}: the loop goes over `{name.id}` and adds "
                f"to it. The items are listed before the first pass, so the "
                f"added ones would be missed."
            )


def _check_writes(body: List[ast.stmt], found: _Body) -> None:
    """Refuse a change to something from before the loop that would be lost."""
    pending: List[ast.AST] = list(body)
    while pending:
        node = pending.pop(0)
        if isinstance(node, _FUNCTIONS + (ast.ClassDef,)):
            continue
        pending[:0] = ast.iter_child_nodes(node)
        if isinstance(node, (ast.Attribute, ast.Subscript)) and not isinstance(
            node.ctx, ast.Load
        ):
            root: ast.AST = node
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if (
                isinstance(root, ast.Name)
                and root.id not in found.own
                and root.id not in found.modules
            ):
                raise LoopError(
                    f"line {node.lineno}: the loop changes {_text(node)}, and "
                    f"`{root.id}` was made before the loop. Each piece of the "
                    f"loop has its own copy, so the change would be lost. "
                    f"Collect the values in a list, a dict or an array, and "
                    f"make the change after the loop."
                )


def _check_names(
    own: Set[str],
    target: ast.expr,
    body: List[ast.stmt],
    before: List[ast.stmt],
    after: List[ast.stmt],
    is_statement: bool,
    loop: Any,
) -> None:
    """Refuse a name carried from pass to pass, or out of the loop."""
    if is_statement:
        flow = _Flow(own, certain=True)
        flow.block(body, _Bound([target]).names)
        for name in flow.found:
            raise LoopError(
                f"line {name.lineno}: `{name.id}` is read before this pass "
                f"gives it a value, so it is carried from one pass to the "
                f"next. Give it a value in each pass first. To add up a total, "
                f"write `{name.id} += ...` and read it after the loop."
            )
    else:
        # A comprehension's names are its own; ``:=`` sets the function's.
        own = _Bound([loop]).names
    flow = _Flow(own, certain=False, loops_run=True)
    flow.block(after, set())
    earlier = [
        name
        for part in before
        for node in ast.walk(part)
        if isinstance(node, _FUNCTIONS)
        for name in _reads(node)
        if name.id in own
    ]
    for name in earlier:
        raise LoopError(
            f"line {name.lineno}: a function defined before the loop reads "
            f"`{name.id}`, which the loop sets. A pass has variables of its "
            f"own, which that function does not see. Give it `{name.id}` as an "
            f"argument, or define it inside the loop."
        )
    for name in flow.found:
        raise LoopError(
            f"line {name.lineno}: `{name.id}` is set inside the loop and read "
            f"outside it. A divided loop leaves no variables behind. Collect "
            f"the value (`last.append({name.id})`), or compute it after the loop."
        )


def _inputs_of(
    body: List[ast.stmt],
    not_inputs: Set[str],
    local: Set[str],
    free: Set[str],
    owner: Optional[str],
    shared: Set[str],
    outside: Dict[str, Any],
) -> Tuple[List[str], Set[str]]:
    """The function's variables a pass is given.

    Those the body names; those named in a string in it, as pandas'
    ``df.query("a > @limit")`` does; and all of them if it calls ``locals``,
    ``eval`` or the like. A module-level variable reaches a piece only if the
    body names it, so one that a string names is given in the same way. The
    second value holds those the body itself does not name.
    """

    def is_variable(name: str) -> bool:
        mangled = name
        if owner and name.startswith("__") and not name.endswith("__"):
            mangled = f"_{owner.lstrip('_')}{name}"
        return name in local or mangled in free

    named: Set[str] = set()
    words: Set[str] = set()
    marked: Set[str] = set()
    evaluates = False
    for part in body:
        named |= {name.id for name in _reads(part)}
        for node in ast.walk(part):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                words |= set(re.findall(r"\b[^\W\d]\w*", node.value))
                marked |= set(re.findall(r"@([^\W\d]\w*)", node.value))
            elif isinstance(node, ast.Attribute):
                evaluates = evaluates or node.attr in ("eval", "evaluate")
            elif isinstance(node, ast.Call) and node.args:
                # ``df.query(expr)``: which names it reads is not known.
                called = getattr(node.func, "attr", None)
                if called in _EVALUATES and not isinstance(node.args[0], ast.Constant):
                    words |= local | free
    if named & {"eval", "exec"} or evaluates:
        marked = words
    if named & _SEES_EVERY_NAME:
        words |= local | free
    given = {n for n in named | words if is_variable(n)} | {
        n for n in marked - named - shared if not is_variable(n) and n in outside
    }
    given -= not_inputs
    return sorted(given), given - named


def _replay(
    loop: Any,
    statement: ast.stmt,
    iterable: ast.expr,
    inputs: List[str],
    found: _Body,
) -> List[ast.stmt]:
    """The statements that stand where the loop stood."""
    lines = [f"{_LOOP} = {_BEGIN!r}()"]
    for name in inputs:
        lines.append(f"try: {_LOOP}.give({name!r}, {name})\nexcept: pass")
    for name in found.collectors:
        lines.append(f"try: {_LOOP}.collectors[{name!r}] = {name}\nexcept: pass")
    if isinstance(loop, ast.For):
        lines.append(
            f"for {_LOOP} in {_LOOP}.events():\n"
            f" if {_LOOP}[0] == -1: raise {_LOOP}[1]\n"
            f"del {_LOOP}"
        )
    else:
        lines.append(f"{_LOOP} = {_LOOP}.built({_COMPREHENSIONS[type(loop)]!r})")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # "'str' object is not callable"
        made: List[Any] = ast.parse("\n".join(lines)).body
    for node in made:
        for inner in ast.walk(node):
            ast.copy_location(inner, loop)
    made[0].value.args = [iterable]
    if isinstance(loop, ast.For):
        branch = made[-2].body[0]
        for number, site in enumerate(found.sites):
            test: Any = ast.parse(f"{_LOOP}[0] == {number}", mode="eval").body
            arm = ast.If(test, [site.statement], [])
            ast.copy_location(arm, site.statement)
            branch.orelse = [arm]
            branch = arm
        return [ast.fix_missing_locations(node) for node in made]

    class Built(ast.NodeTransformer):
        def generic_visit(self, node: ast.AST) -> ast.AST:
            if node is loop:
                return ast.copy_location(ast.Name(_LOOP, ast.Load()), loop)
            return super().generic_visit(node)

    made.append(Built().visit(statement))
    if not isinstance(statement, ast.Return):
        made.append(ast.copy_location(ast.parse(f"del {_LOOP}").body[0], loop))
    return [ast.fix_missing_locations(node) for node in made]


# --------------------------------------------------------------------------
# One call
# --------------------------------------------------------------------------

_CURRENT: "contextvars.ContextVar[_Run]" = contextvars.ContextVar("clustrix_loop")


def _begin(iterable: Any) -> "_Run":
    """What the caller's copy calls where its loop begins."""
    unheld = sys.getrefcount(iterable) <= _UNHELD
    run = _CURRENT.get()
    if isinstance(iterable, range):
        run.items = iterable
    elif isinstance(iterable, Iterator):
        with run.placed():
            run.items = _listed(iterable)
        run.held = _held_elsewhere(run.items, iterable, unheld)
    else:
        run.items = list(iterable)
        run.held = _held_elsewhere(run.items, iterable, unheld)
    return run


def _listed(iterator: Iterator) -> List[Any]:
    """What ``iterator`` yields, each item as it is when it is yielded.

    The groups of ``itertools.groupby`` are empty once the next one is asked
    for, so they are read on the way. An iterator that fills one buffer again
    and again yields the same object each time, and is refused.
    """
    items: List[Any] = []
    states: Dict[int, Any] = {}
    for item in iterator:
        kind = type(item)
        if kind in _ATOMS:
            items.append(item)
            continue
        if kind is _GROUP:
            item = iter(list(item))
        elif kind is tuple and _holds_a_group(item):
            item = _with_groups_read(item)
        for part in item if kind is tuple else (item,):
            if type(part) in _ATOMS or states.get(id(part)) == "same":
                continue
            before = states.get(id(part))
            if before is None and items:
                states[id(part)] = before = "once"
            else:
                now = _PIECE._state_of(part)
                if before not in (None, "once", now):
                    raise LoopError(
                        f"what the loop goes over yields the same "
                        f"{type(part).__name__} again with other content. The "
                        f"items are listed before the first pass, so every "
                        f"pass would see the last content. Yield a copy each "
                        f"time."
                    )
                # A large object that is only repeated is not looked at again.
                states[id(part)] = "same" if before == now else now
        items.append(item)
    return items


_GROUP = type(next(itertools.groupby("a"))[1])


def _holds_a_group(item: tuple) -> bool:
    return any(
        type(part) is _GROUP or type(part) is tuple and _holds_a_group(part)
        for part in item
    )


def _with_groups_read(item: tuple) -> tuple:
    return tuple(
        (
            iter(list(part))
            if type(part) is _GROUP
            else _with_groups_read(part) if type(part) is tuple else part
        )
        for part in item
    )


def _references(value: Any) -> int:
    return sys.getrefcount(value)


#: What ``sys.getrefcount`` says of an argument nobody else holds.
_UNHELD = _references([])


#: Which item, and which part of it if it is a tuple, or None for all of it.
_HeldPlace = Tuple[int, Optional[int]]


def _held_elsewhere(items: list, iterable: Any, unheld: bool) -> List[_HeldPlace]:
    """The items, or parts of one, that the caller can reach after the loop.

    A pass may change an object that was made for it alone (a group of
    ``df.groupby``); a change to one the caller holds would be lost.
    """
    fresh: List[Any] = [[]]
    alone = sys.getrefcount(fresh[0])
    container = isinstance(iterable, (list, tuple, set, dict))
    # A temporary container's own reference to each item does not count.
    outside = alone + (unheld and container)
    grouped = type(iterable).__module__.startswith("pandas.core.groupby")
    views: Dict[int, List[Any]] = {}  # id of an array -> it, and its views
    held: List[_HeldPlace] = []
    for position in range(len(items)):
        kind = type(items[position])
        if issubclass(kind, _ATOMS):
            continue
        if kind is tuple:
            row = items[position]
            if all(isinstance(value, _ATOMS) for value in row):
                continue
            for i in range(len(row)):
                if not isinstance(row[i], _ATOMS) and (
                    sys.getrefcount(row[i]) > alone
                    or _is_view(row[i], (position, i), views, grouped)
                ):
                    held.append((position, i))
            del row
            # ``enumerate`` and ``zip`` keep the tuple they made last.
            if container and sys.getrefcount(items[position]) > outside:
                held.append((position, None))
        elif sys.getrefcount(items[position]) > outside or _is_view(
            items[position], (position, None), views, grouped
        ):
            held.append((position, None))
    # An array that only the items are views of was made for the loop.
    for owner, seen, places in views.values():
        others = sys.getrefcount(owner) - _VIEWED - seen
        if unheld and type(iterable).__name__ == "ndarray":
            others -= _UNHELD if iterable is owner else iterable.base is owner
        if others > 0:
            held += places
    return held


def _is_view(
    value: Any, place: _HeldPlace, views: Dict[int, List[Any]], grouped: bool
) -> bool:
    """Whether changing ``value`` changes something the caller has. For a view
    of an array that is not known yet: it is added to ``views``. ``grouped``:
    it is a group of a data frame, which views a copy pandas made."""
    base = getattr(value, "base", None)
    if hasattr(value, "__array_interface__") and base is not None:
        if not hasattr(base, "__array_interface__") or base.base is not None:
            return True
        entry = views.setdefault(id(base), [base, 0, []])
        entry[1] += 1
        entry[2].append(place)
        return False
    # A method of a tensor; before pandas 3, a property of a data frame.
    view = not grouped and getattr(value, "_is_view", False)
    return bool(view() if callable(view) else view)


def _viewed() -> int:
    """What ``_held_elsewhere`` counts of an array nothing refers to."""
    views = {0: [[], 0, []]}
    for owner, _, _ in views.values():
        return sys.getrefcount(owner)
    raise AssertionError


_VIEWED = _viewed()


@dataclass
class _Run:
    """One call of a divided function."""

    plan: LoopPlan
    pieces: int
    dispatch: "Dispatch"
    stage: Optional[Callable]
    pack: bool
    items: Sequence[Any] = ()
    held: List[_HeldPlace] = field(default_factory=list)
    given: Dict[str, Any] = field(default_factory=dict)
    #: What is collected into, by name.
    collectors: Dict[str, Any] = field(default_factory=dict)
    outcomes: Optional[Generator[Any, None, None]] = None
    #: Whether the caller's copy is carrying out a write; how many writes it
    #: has been given of the piece that starts at ``first``, and how many
    #: writes each of that piece's passes made.
    writing: bool = False
    written: int = 0
    first: int = 0
    writes: Sequence[int] = ()

    def give(self, name: str, value: Any) -> None:
        self.given[name] = value

    def close(self) -> None:
        """Stop the pieces nobody will read."""
        if self.outcomes is not None:
            self.outcomes.close()

    def where_written(self) -> str:
        """The note for an exception that a write raised."""
        place, left = self.first, self.written
        for count in self.writes:
            if left <= count:
                break
            place, left = place + 1, left - count
        return (
            f"In pass {place + 1} of {len(self.items)} of the loop at line "
            f"{self.plan.line} of {self.plan.name}, when what the pass collected "
            f"was written. That is done after the passes of a piece have run, "
            f"outside any `try` in the loop."
        )

    def _argument_lists(self) -> List["PieceArguments"]:
        items, given = self.items, self.given
        if self.stage is not None:
            items, given = self.stage(items, given)
        # A word in a string may only happen to be a variable's name: one that
        # cannot be sent is left out, and is an error only if a pass uses it.
        given = {
            name: value
            for name, value in given.items()
            if name not in self.plan.mentioned or _can_be_sent(value)
        }
        names = self.plan.inputs
        inputs = tuple(given.get(name) for name in names)
        missing = [i for i, name in enumerate(names) if name not in given]
        stands_for: Dict[int, Tuple[Any, Any]] = {}
        for name, into in self.collectors.items():
            if isinstance(into, (numbers.Number, *_ATOMS, tuple, frozenset)):
                continue  # `total += v` makes a new one: the old one is as it was
            for one in (into, *given.values()):
                if one is into or _share_memory(one, into):
                    stands_for.setdefault(id(one), (one, _PIECE._Collector(name)))
        stand_ins = [stand_in for _, stand_in in stands_for.values()]
        sites = tuple(site.uses(self.collectors) for site in self.plan.sites)
        filters = _caller_filters()
        return [
            PieceArguments(
                (
                    stand_ins,
                    self.plan.body,
                    names,
                    inputs,
                    missing,
                    items[low:high],
                    [(at - low, part) for at, part in self.held if low <= at < high],
                    self.plan.assigned,
                    sites or (None,),  # a comprehension
                    filters,
                    self.pack,
                ),
                stands_for,
            )
            for low, high in self._edges()
        ]

    def events(self) -> Iterator[Tuple[int, Any]]:
        """``(site, values)`` in loop order; ``(-1, error)`` last if a pass
        raised. Text and warnings are shown on the way."""
        with self.placed():
            yield from self._events()

    @contextlib.contextmanager
    def placed(self) -> Iterator[None]:
        """Say which loop a ``LoopError`` is about."""
        try:
            yield
        except LoopError as error:
            plan = self.plan
            raise LoopError(
                f"{plan.name} ({_file_of(plan.body)}), the loop at line "
                f"{plan.line}: {error}"
            ) from error.__cause__

    def _events(self) -> Iterator[Tuple[int, Any]]:
        if not len(self.items):
            return
        told: Set[str] = set()
        modules: Dict[str, Any] = {}
        outcomes = self.dispatch(_piece_runner(self.plan.name), self._argument_lists())
        self.outcomes = outcomes
        for (events, writes, failure), (first, _) in zip(outcomes, self._edges()):
            if failure is not None and failure[0] == "refused":
                raise LoopError(failure[1])
            if isinstance(events, bytes):
                events = self._loaded(events)
            self.first, self.writes, self.written = first, writes, 0
            for kind, value in events:
                if type(kind) is int:
                    self.written += 1
                    self.writing = True
                    yield kind, value
                    self.writing = False
                elif kind == "stdout":
                    sys.stdout.write(value)
                elif kind == "stderr":
                    sys.stderr.write(value)
                elif kind == "warning":
                    self._warn(modules, *value)
                elif kind == "lost":
                    if value not in told:
                        told.add(value)
                        warnings.warn_explicit(
                            f"{self.plan.name}: {value}",
                            UserWarning,
                            self.plan.body.__code__.co_filename,
                            self.plan.line,
                        )
            if failure is not None:
                yield -1, self._error(first, *failure)
                return

    def _edges(self) -> List[Tuple[int, int]]:
        """Where each piece's items start and end."""
        total = len(self.items)
        count = min(self.pieces, total)
        edges = [total * i // count for i in range(count + 1)]
        return list(zip(edges, edges[1:]))

    def _error(
        self, first: int, kind: str, sent: bytes, trace: str, position: int
    ) -> BaseException:
        """A pass's exception, with a note of which pass and where."""
        name, file = self.plan.name, self.plan.body.__code__.co_filename
        # cloudpickle leaves out the file name of a function sent by value.
        trace = re.sub(
            r'File "[^"\n]*", line (\d+), in __cx_body__',
            lambda found: f'File "{file}", line {found[1]}, in {name}',
            trace,
        )
        where = (
            f"In pass {first + position + 1} of {len(self.items)} of the loop at "
            f"line {self.plan.line} of {name}."
        )
        return rebuilt_error((kind, sent, trace), where)

    def _loaded(self, events: bytes) -> List[Tuple[Any, Any]]:
        try:
            # bandit B301: from this process's own worker, over its own pipe.
            return cloudpickle.loads(events)  # nosec B301
        except Exception as error:  # noqa: BLE001 - whatever a class's own code raises
            raise LoopError(
                f"something the loop collected was sent back "
                f"and could not be rebuilt ({type(error).__name__}: {error}). "
                f"Collect plain values from it instead."
            ) from error

    def built(self, kind: str) -> Any:
        """What a comprehension makes."""
        result: Any = {"list": list, "set": set, "dict": dict}[kind]()
        for site, values in self.events():
            if site == -1:
                raise values
            if kind == "dict":
                result[values[0]] = values[1]
            else:
                (result.append if kind == "list" else result.add)(values[0])
        return result

    def _warn(
        self,
        modules: Dict[str, Any],
        message: str,
        category: type,
        filename: str,
        line: int,
    ) -> None:
        """Issue a pass's warning as from the module that raised it, so the
        filters and the once-per-line rule apply as in an ordinary call."""
        own = self.plan.caller.__code__.co_filename
        if filename == "<dynamic-code>":  # cloudpickle's name for sent code
            filename = own
        if filename not in modules:
            space = self.plan.caller.__globals__
            if filename != own:
                space = next(
                    (
                        vars(module)
                        for module in list(sys.modules.values())
                        if getattr(module, "__file__", None) == filename
                    ),
                    {"__name__": filename},
                )
            modules[filename] = space
        space = modules[filename]
        warnings.warn_explicit(
            message,
            category,
            filename,
            line,
            module=space.get("__name__"),
            registry=space.setdefault("__warningregistry__", {}),
        )


def _caller_filters() -> Tuple[tuple, str]:
    """The warning filters in force, as plain text and numbers.

    A category that is not Python's own is given by its name: the class
    itself would take its attributes along, and need its module where the
    piece runs.
    """

    def text(value: str) -> str:
        return str.__str__(value)  # not a subclass, with what it carries

    def pattern(found: Any) -> Any:
        if not found:
            return None
        if isinstance(found, str):
            return text(found), 0
        return text(found.pattern), found.flags

    def named(category: Any) -> Any:
        name = category.__name__
        if getattr(builtins, name, None) is category:
            return category
        return text(category.__module__), text(category.__qualname__)

    filters = tuple(
        (text(action), pattern(message), named(category), pattern(module), int(line))
        for action, message, category, module, line in warnings.filters
        if isinstance(action, str)
    )
    default = warnings.defaultaction  # type: ignore[attr-defined]
    return filters, text(default) if isinstance(default, str) else "default"


def _load_piece_module() -> types.ModuleType:
    """``loop_piece`` under a name no process can import, so that cloudpickle
    and dill send its functions by value."""
    path = Path(__file__).with_name("loop_piece.py")
    spec = importlib.util.spec_from_file_location("__clustrix_piece__", path)
    # bandit B101: type narrowing; the file is part of the package.
    assert spec is not None and spec.loader is not None  # nosec B101
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PIECE = _load_piece_module()


def _piece_runner(name: str) -> Callable:
    """``run_piece``, named for the queue of a scheduler."""
    run = _PIECE.run_piece
    return types.FunctionType(run.__code__, run.__globals__, f"{name}.loop")


def _share_memory(one: Any, other: Any) -> bool:
    if not (type(one).__name__ == type(other).__name__ == "ndarray"):
        return False
    import numpy

    try:
        return numpy.shares_memory(one, other, max_work=10_000)
    except numpy.exceptions.TooHardError:
        return False


def _one_in_a_process() -> Dict[int, Tuple[str, ...]]:
    """What a piece must be given its own process's one of, by identity: the
    global random generators, the functions that seed them, and the standard
    streams."""
    found: Dict[int, Tuple[str, ...]] = {}
    for name in ("stdin", "stdout", "stderr"):
        for stream in (getattr(sys, name), getattr(sys, f"__{name}__")):
            found[id(stream)] = ("stream", name)
    for name, generator in _PIECE._global_generators().items():
        found[id(generator)] = ("generator", name)
    for package, (holder, _, seeders, _) in _PIECE._GENERATORS.items():
        module = sys.modules.get(holder)
        for name in seeders if module is not None else ():
            found[id(getattr(module, name))] = ("seeder", package, name)
    found.pop(id(None), None)
    return found


class _Sending(cloudpickle.Pickler):
    """Pickles what a piece is given."""

    def __init__(self, sink: io.BytesIO, protocol: int):
        super().__init__(sink, protocol=protocol)
        self._one = _one_in_a_process()

    def reducer_override(self, value: Any) -> Any:
        if id(value) in self._one:
            return _PIECE.by_name, self._one[id(value)]
        if _PIECE._is_collector(value):  # of a loop around this one
            state = object.__getattribute__(value, "_state")
            return type(value), (state["name"],)
        return super().reducer_override(value)


class _SendingApart(_Sending):
    """Pickles a stand-in (``loop_piece._Collector``) in place of everything
    the loop collects into.

    A pickle writes an object once and refers to it by its number after that,
    and the pickler's memo says which number an object has. The arguments of a
    piece begin with the stand-ins; when they are written, each object they
    stand for is given the number of its stand-in.
    """

    def __init__(self, sink: io.BytesIO, protocol: int, arguments: "PieceArguments"):
        super().__init__(sink, protocol)
        self._stands_for = arguments.stands_for
        self._after = arguments[1]
        self._written = False

    def persistent_id(self, value: Any) -> Optional[str]:
        if value is self._after and not self._written:
            self._written = True
            memo = self.memo.copy()  # type: ignore[has-type]
            for one, stand_in in self._stands_for.values():
                # In its place, not beside it: the next number is the length.
                memo[id(one)] = memo.pop(id(stand_in))[0], one
            self.memo = memo
        elif id(value) in self._stands_for and not self._written:
            return "collector"  # why_not_sent, which loads nothing
        return None


class PieceArguments(tuple):
    """The arguments of one piece, and how to pickle them."""

    #: id -> (an object the loop collects into, its stand-in)
    stands_for: Dict[int, Tuple[Any, Any]]

    def __new__(
        cls, values: Iterable[Any] = (), stands_for: Optional[Dict] = None
    ) -> Any:
        made = super().__new__(cls, values)
        made.stands_for = stands_for or {}
        return made

    def __reduce__(self) -> Tuple[Any, ...]:
        return tuple, (list(self),)  # clustrix may not be there where it runs

    def dumps(self, value: Any, protocol: int = 5) -> bytes:
        sink = io.BytesIO()
        if self.stands_for:
            _SendingApart(sink, protocol, self).dump(value)
        else:
            _Sending(sink, protocol).dump(value)
        return sink.getvalue()

    def why_not_sent(self, error: BaseException) -> LoopError:
        """The error for a piece that could not be pickled."""
        _, body, names, inputs, _, items = self[:6]
        values = [(f"`{name}`", value) for name, value in zip(names, inputs)]
        values += [("an item the loop goes over", item) for item in items]
        values += [
            (f"the global `{name}`", body.__globals__[name])
            for name in body.__code__.co_names
            if name in body.__globals__
        ]
        for name, value in values:
            try:
                self.dumps(value)
            except Exception as reason:  # noqa: BLE001 - any failure is the answer
                return LoopError(
                    f"the loop uses {name} (a {type(value).__name__}), which "
                    f"cannot be sent to where a piece runs "
                    f"({type(reason).__name__}: {reason}). Files open for "
                    f"writing, locks and connections cannot be copied: open or "
                    f"make them inside the loop."
                )
        return LoopError(
            f"what the loop needs cannot be sent to where a piece runs "
            f"({type(error).__name__}: {error})"
        )


#: Starts one piece per element of the list, and yields ``(events, writes,
#: failure)`` of each in order.
Dispatch = Callable[[Callable, List[PieceArguments]], Generator[Any, None, None]]


def _can_be_sent(value: Any) -> bool:
    try:
        PieceArguments().dumps(value)
    except Exception:  # noqa: BLE001 - whatever pickling raises
        return False
    return True


def run_here(
    function: Callable, calls: List[PieceArguments]
) -> Generator[Any, None, None]:
    """Dispatch for a marked function called inside a piece of another loop:
    in this process, on copies, one piece after the other."""
    for arguments in calls:
        try:
            sent = arguments.dumps((function, arguments))
        except Exception as error:  # noqa: BLE001 - whatever pickling raises
            raise arguments.why_not_sent(error) from error
        # bandit B301: bytes this process has just written itself.
        function, given = cloudpickle.loads(sent)  # nosec B301
        events, writes, failure, _ = function(*given)
        yield events, writes, failure


def explain(func: Callable) -> str:
    """What ``@cluster(parallel=True)`` does with the loop of ``func``.

    Accepts the function as written or as ``@cluster`` returns it. Says which
    loop is divided, which statements collect its results and which variables
    each pass is given, or why the loop cannot be divided.
    """
    if hasattr(func, "_cluster_config"):
        func = func.__wrapped__  # type: ignore[attr-defined]
    try:
        found = plan(func)
    except LoopError as error:
        return f"The loop cannot be divided. {error}"
    lines = [f"{found.name}: the loop at line {found.line} can be divided."]
    if found.sites or found.builds:
        lines.append("Brought back, in loop order:")
        lines += [f"  {site.text}" for site in found.sites]
        if found.builds:
            lines.append(f"  line {found.line}: the {found.builds} it builds")
    else:
        lines.append("Brought back: nothing but what is printed.")
    given = ", ".join(found.inputs) or "nothing but the item"
    lines.append(f"Each pass is given a copy of: {given}")
    lines.append(
        "Whether the passes are independent is for you to know: with "
        "parallel=True you say that they are."
    )
    return "\n".join(lines)
