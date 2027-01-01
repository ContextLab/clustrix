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

import array
import ast
import bisect
import builtins
import collections
import contextlib
import contextvars
import dis
import gc
import importlib.util
import functools
import inspect
import io
import itertools
import logging
import numbers
import os
import pickle
import re
import sys
import tokenize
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


_PIECE: Any = _load_piece_module()

#: Names in the generated code. They end in underscores so that a class does
#: not mangle them.
_LOOP = "__cx_loop__"
_ITEM = "__cx_item__"
_LOG = "__cx_log__"
_BODY = "__cx_body__"
#: What ``a[i], b[i] = v`` gives each, before it is written.
_VALUE = "__cx_value%d__"
_SCOPE = "__cx_scope__"
#: Stands in the caller's copy for :func:`_begin`, which is put into the
#: code's constants: the function's globals and locals stay as they were.
_BEGIN = "__cx_begin__"

_COLLECTING = frozenset({"append", "extend", "add"})
_INDEXERS = frozenset({"loc", "iloc", "at", "iat"})
_EVALUATES = frozenset({"query", "eval", "evaluate"})  # of pandas, numexpr
_SEES_EVERY_NAME = frozenset({"locals", "vars", "eval", "exec", "dir"})
_COMPREHENSIONS = {ast.ListComp: "list", ast.SetComp: "set", ast.DictComp: "dict"}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_OPERATORS = {
    ast.Add: "iadd",
    ast.Sub: "isub",
    ast.Mult: "imul",
    ast.MatMult: "imatmul",
    ast.Div: "itruediv",
    ast.FloorDiv: "ifloordiv",
    ast.Mod: "imod",
    ast.Pow: "ipow",
    ast.LShift: "ilshift",
    ast.RShift: "irshift",
    ast.BitOr: "ior",
    ast.BitXor: "ixor",
    ast.BitAnd: "iand",
}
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


def _source_of(func: Any) -> Tuple[ast.FunctionDef, int, List[str]]:
    """The ``def`` statement ``func`` was made from, with its line numbers, and
    the number of its first line and its lines."""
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
    found = None
    for lines, first in _source_lines(func):
        found = _definition_in(lines, first, func)
        if found is not None:
            return found, first, lines
    raise LoopError(
        f"{name}: the source found for it is not the code that is running; the "
        f"file has probably been edited since it was imported. Import it again."
    )


def _source_lines(func: Any) -> Iterator[Tuple[List[str], int]]:
    """The lines of ``func``, and the number of the first."""
    try:
        yield inspect.getsourcelines(func)
        return
    except (OSError, TypeError) as error:
        why = error
    # IPython runs the text under ``%%time`` without leaving it anywhere but
    # in the history.
    cells = []
    shell: Any = getattr(sys.modules.get("IPython"), "get_ipython", lambda: None)()
    for cell in reversed(shell.history_manager.input_hist_raw if shell else ()):
        magic, _, text = cell.partition("\n")
        if magic.startswith("%%"):
            cells.append(shell.transform_cell(text).splitlines(True))
    first = func.__code__.co_firstlineno
    for lines in cells:
        if len(lines) >= first:
            with contextlib.suppress(tokenize.TokenError, SyntaxError):
                yield inspect.getblock(lines[first - 1 :]), first
    if not cells:
        raise LoopError(
            f"{func.__name__}: Python has no source for it ({why}), and the loop "
            f"is found by reading the source. Define the function in a file or a "
            f"notebook cell."
        )


def _definition_in(
    lines: List[str], first: int, func: types.FunctionType
) -> Optional[ast.FunctionDef]:
    """The statement in ``lines`` that ``func`` was made from."""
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
    return None


def _class_of(func: types.FunctionType) -> Optional[str]:
    """The class a method was written in, which decides how ``__x`` is read."""
    parts = func.__qualname__.split(".")
    if len(parts) > 1 and parts[-2] != "<locals>":
        return parts[-2]
    return None


def _compiled(
    func: types.FunctionType, definition: ast.FunctionDef, more: Sequence[str] = ()
) -> types.CodeType:
    """The code of ``definition``, compiled in the scopes ``func`` was in.
    ``more``: names it also has from around it."""
    free = [name for name in func.__code__.co_freevars if name != "__class__"]
    free += more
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


class _Caught(ast.NodeTransformer):
    """Makes each handler in the body look whether what it caught says that a
    variable has no value: an earlier pass may have set it. And ``locals()``,
    ``vars()`` and ``dir()`` are as in an ordinary loop."""

    def __init__(self, have: Set[str]):
        #: Those of the three that are Python's own.
        self._own = {"locals", "vars", "dir"} - have
        self.looks = False

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        called = getattr(node.func, "id", None)
        if called not in self._own or node.args or node.keywords:
            return node
        self.looks = True
        names = ast.parse(f"{_LOG}.__self__.names", mode="eval").body
        made = ast.copy_location(ast.Call(names, [node], []), node)
        return ast.fix_missing_locations(made)

    def _as_it_is(self, node: Any) -> Any:
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _as_it_is
    visit_Lambda = _as_it_is

    @staticmethod
    def _look(at: ast.AST) -> ast.stmt:
        made = ast.parse(f"{_LOG}.__self__.caught()").body[0]
        for node in ast.walk(made):
            ast.copy_location(node, at)
        return made

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        self.generic_visit(node)
        node.body = [self._look(node), *node.body]
        return node

    def visit_With(self, node: ast.With) -> ast.AST:
        """``with suppress(...)``, or another that hides an exception."""
        self.generic_visit(node)
        handler = ast.ExceptHandler(None, None, [self._look(node), ast.Raise()])
        node.body = [ast.Try(node.body, [handler], [], [])]
        ast.copy_location(node.body[0], node)
        return ast.fix_missing_locations(node)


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

    def visited(self, statements: List[ast.stmt]) -> List[ast.stmt]:
        found: List[ast.stmt] = []
        for statement in statements:
            made = self.visit(statement)
            found += made if isinstance(made, list) else [made]
        return found

    def _inner_loop(self, node: Any) -> Any:
        self._inner_loops += 1
        node.body = self.visited(node.body)
        self._inner_loops -= 1
        node.orelse = self.visited(node.orelse)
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
        depth = 0
        while isinstance(node, ast.Subscript):
            node = node.value
            depth += 1
        if isinstance(node, ast.Attribute) and node.attr in _INDEXERS:
            node = node.value
        if isinstance(node, ast.Name) and node.id not in self.own | self.modules:
            return _Place(node.id, depth)
        return None

    def _site(
        self,
        original: ast.stmt,
        replayed: ast.stmt,
        how: str,
        values: List[ast.expr],
        place: "_Place",
    ) -> ast.stmt:
        """``values``: in the order Python computes them: the indices come
        first, but for ``=``."""
        self.collectors.setdefault(place.root, original)
        if how != "assign" and not place.depth:
            self.grown.add(place.root)
        ast.copy_location(replayed, original)
        text = f"line {original.lineno}: {_text(original)}"
        self.sites.append(_Site(replayed, text, how, place))
        call = _log_call(len(self.sites) - 1, values)
        return ast.fix_missing_locations(ast.copy_location(call, original))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.stmt:
        if node.value is None or self._collection(node.target) is None:
            return node
        plain = ast.Assign([node.target], node.value)
        return self.visit_Assign(ast.copy_location(plain, node))

    def visit_Assign(self, node: ast.Assign) -> Any:
        target = node.targets[0]
        if len(node.targets) > 1 or isinstance(target, (ast.Tuple, ast.List)):
            return self._in_steps(node)
        place = self._collection(target)
        if place is None:
            return node
        original = _copied(node)
        values: List[ast.expr] = []
        node.value = _hole(node.value, values)
        _fill_index(target, values)
        return self._site(original, node, "assign", values, place)

    def _in_steps(self, node: ast.Assign) -> Any:
        """``a[i], b[i] = v`` and ``a[i] = b[i] = v`` as Python does them: ``v``
        is computed and unpacked, and then each is written."""
        names: List[ast.expr] = []
        steps: List[Tuple[ast.expr, ast.expr]] = []

        def named(target: ast.expr) -> ast.expr:
            if isinstance(target, (ast.Tuple, ast.List)):
                return type(target)([named(part) for part in target.elts], ast.Store())
            if isinstance(target, ast.Starred):
                return ast.Starred(named(target.value), ast.Store())
            name = _VALUE % len(names)
            names.append(ast.Name(name, ast.Del()))
            steps.append((target, ast.Name(name, ast.Load())))
            return ast.Name(name, ast.Store())

        whole, *others = node.targets
        made: List[Any] = [ast.Assign([named(whole)], node.value)]
        if others:
            value = ast.Name(_VALUE % 0, ast.Store())
            steps = [
                (target, ast.Name(value.id, ast.Load())) for target in node.targets
            ]
            names = [ast.Name(value.id, ast.Del())]
            made = [ast.Assign([value], node.value)]
        if not any(self._collection(target) for target, _ in steps) and not (
            others and any(isinstance(t, (ast.Tuple, ast.List)) for t, _ in steps)
        ):
            return node
        text = f"line {node.lineno}: {_text(node)}"
        for target, source in steps:
            sites = len(self.sites)
            step = ast.copy_location(ast.Assign([target], source), node)
            written = self.visit_Assign(step)
            made += written if isinstance(written, list) else [written]
            for site in self.sites[sites:]:
                site.text = text
        made.append(ast.Delete(names))
        for statement in made:
            ast.fix_missing_locations(ast.copy_location(statement, node))
        return made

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
        node.value = _hole(node.value, values)
        how = _OPERATORS[type(node.op)]
        return self._site(original, node, how, values, place)

    def visit_Expr(self, node: ast.Expr) -> ast.stmt:
        call = node.value
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            return node
        method, base = call.func.attr, call.func.value
        plain = not any(isinstance(a, ast.Starred) for a in call.args)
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
            original = _copied(node)
            if isinstance(base, ast.Subscript):
                _fill_index(base, values)
            call.args = [_hole(call.args[0], values)]
            return self._site(original, node, method, values, place)
        return node


@dataclass(frozen=True)
class _Place:
    """What a collecting statement writes to: ``C``, ``C[k]``, ``C.at[k]``."""

    root: str
    depth: int = 0


@dataclass
class _Site:
    """A collecting statement."""

    #: With the logged values in place of the expressions that computed them.
    statement: ast.stmt
    text: str
    how: str  # assign, the name of the method, or iadd, ior, ...
    place: _Place

    def described(
        self,
        collectors: Dict[str, Any],
        followed: Set[str],
        grown: Set[str],
        several: bool,
    ) -> Optional[Tuple[str, str, str, int, tuple, bool, bool, bool]]:
        """The statement as ``loop_piece._Writes`` wants it."""
        root, depth = self.place.root, self.place.depth
        into = _described(collectors.get(root), depth + 1, root in grown)
        follow = root in followed and into[0] not in ("numbers", "number", "frame")
        level, keys = into, True
        for _ in range(depth - (self.how == "assign")):
            keys = keys and level[0] == "dict"
            level = _any_of(level[2]) or _PIECE._ANYTHING
        keeps = ("dict",) if self.how == "assign" else ("list", "set")
        stores = self.how in ("assign", "append", "add") and level[0] in keeps
        if stores and keys and not follow:
            return None
        takes_elements = level[0] == "list" and self.how in ("extend", "iadd")
        return self.text, self.how, root, depth, into, follow, several, takes_elements


def _changed_where_stored(sites: Sequence[_Site]) -> Set[str]:
    """The variables where one statement may change what another one stored:
    ``out[k] = record`` and ``out[k]["score"] = 1``."""
    found = set()
    for changes in sites:
        changed = changes.place.depth - (changes.how == "assign")
        for stores in sites:
            stored = stores.place.depth + (stores.how != "assign")
            if stores.place.root == changes.place.root and 1 <= stored <= changed:
                found.add(stores.place.root)
    return found


#: What holds its elements themselves, and the methods that say so.
_KEEPERS: Tuple[Any, ...] = (
    (list, "list", ("append", "extend", "__setitem__", "__iadd__")),
    (collections.deque, "list", ("append", "extend", "__setitem__", "__iadd__")),
    (set, "set", ("add", "__ior__")),
    (collections.Counter, "dict", ("__setitem__", "__iadd__")),
    (collections.OrderedDict, "dict", ("__setitem__", "__ior__")),
    (dict, "dict", ("__setitem__", "__ior__")),
)
_FACTORIES: Tuple[Any, ...] = (
    list,
    set,
    dict,
    tuple,
    int,
    float,
    complex,
    str,
    bytes,
    bytearray,
)
_FACTORIES += (collections.deque, collections.Counter, collections.OrderedDict)


def _described(value: Any, depth: int, grown: bool = True) -> tuple:
    """What a statement does to a value it writes to ``value`` depends on:
    ``(kind, size, what its elements are)``, for ``depth`` levels.

    The kinds: ``list``, ``set`` and ``dict`` hold what they are given;
    ``numbers`` (an array, a tensor) and ``number`` take its content;
    ``objects`` is an array of objects, ``frame`` from pandas, ``fixed`` a
    tuple or a string; of ``other`` nothing is known. The size is the length of
    a list that is not ``grown``, the shape of an array of objects, or whether
    a ``frame`` has columns and whether it has objects. If the values of a
    short dictionary differ in kind, each key has its own description.
    """
    kind = type(value)
    package = _PIECE._package(kind)
    if isinstance(value, (tuple, str, bytes, frozenset)):
        return "fixed", None, None
    if isinstance(
        value, (numbers.Number, getattr(sys.modules.get("numpy"), "generic", ()))
    ):
        return "number", None, None
    if isinstance(value, (array.array, bytearray, memoryview)) or (
        (package == "torch" and hasattr(value, "requires_grad"))
        or (package == "scipy" and hasattr(value, "nnz"))
    ):
        return "numbers", None, None
    if package == "pandas" and hasattr(value, "iloc"):
        table = hasattr(value, "columns")
        kinds = value.dtypes if table else [value.dtype]
        return "frame", (table, any(kind == object for kind in kinds)), None
    if hasattr(kind, "__array_finalize__"):
        if not value.dtype.hasobject:
            return "numbers", None, None
        return "objects", value.shape, _elements(value.flat, depth)
    for base, name, ways in _KEEPERS:
        if isinstance(value, base):
            if any(getattr(kind, way) is not getattr(base, way) for way in ways):
                break
            if name == "set":
                return name, None, None
            size = None if grown or name == "dict" else len(value)
            found = value.values() if name == "dict" else value
            factory = _PIECE.attribute_of(value, "default_factory")
            if base is collections.Counter:
                factory = int
            extra = [factory()] if factory and factory in _FACTORIES else []
            if factory is not None and not extra:
                return name, size, None  # made by a function of the user's
            inner: Any = _elements([*found, *extra] if depth else (), depth)
            few = name == "dict" and not extra and len(value) <= 100
            if (
                inner == _PIECE._ANYTHING
                and few
                and all(type(key) in _ATOMS for key in value)
            ):
                inner = {k: _described(v, depth - 1) for k, v in value.items()}
            return name, size, inner
    return _PIECE._ANYTHING


def _elements(found: Iterable[Any], depth: int) -> Optional[tuple]:
    """What all of ``found`` are; None if there are none."""
    described = None
    for value in found if depth > 0 else ():
        described = _merged(described, _described(value, depth - 1))
    return described


def _any_of(inner: Any) -> Optional[tuple]:
    """One description for all the elements."""
    if type(inner) is dict:
        return functools.reduce(_merged, inner.values(), None)
    return inner


def _merged(one: Any, other: Any) -> Optional[tuple]:
    one, other = _any_of(one), _any_of(other)
    if one is None or other is None or one == other:
        return other if one is None else one
    if one[:2] == other[:2]:
        return (*one[:2], _merged(one[2], other[2]))
    return _PIECE._ANYTHING


def _hole(node: ast.expr, values: List[ast.expr]) -> ast.expr:
    """What the replayed statement reads where ``node`` was: a logged value."""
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
    index: Any = target.slice
    parts = index.elts if isinstance(index, ast.Tuple) else [index]
    if any(isinstance(part, ast.Slice) for part in parts):
        # ``__cx_log__.__self__.index[a:b]`` is ``slice(a, b)``.
        writes = ast.Attribute(ast.Name(_LOG, ast.Load()), "__self__", ast.Load())
        index = ast.Subscript(ast.Attribute(writes, "index", ast.Load()), index)
        index.ctx = ast.Load()
    target.slice = _hole(index, values)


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
    #: What a statement makes longer or adds to as a whole.
    grown: Set[str] = field(default_factory=set)
    #: For a body that calls ``locals()``: the function's variables, in order,
    #: and those of them that are collected into.
    seen: Tuple[Tuple[str, ...], Tuple[str, ...]] = ((), ())
    #: The function's first line, and its source, for tracebacks.
    source: Tuple[int, List[str]] = (1, [])
    #: The loop variable, when it is a single name.
    target: Optional[str] = None

    def run(
        self,
        args: tuple,
        kwargs: dict,
        pieces: int,
        dispatch: "Dispatch",
        stage: Optional[Callable] = None,
    ) -> Any:
        """Call the function, its loop divided into at most ``pieces``.

        ``dispatch(function, argument_lists)`` starts one piece per argument
        list and yields what each returned, in order; closed early, it stops
        the others. ``stage(items, inputs)`` may replace values with what a
        piece elsewhere should be given (``auto_stage``).
        """
        run = _Run(self, pieces, dispatch, stage)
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
    definition, first, lines = _source_of(func)
    try:
        return _planned(func, definition, (first, lines))  # type: ignore[arg-type]
    except LoopError as error:
        raise LoopError(f"{func.__name__} ({_file_of(func)}): {error}") from None


def _planned(
    func: types.FunctionType,
    definition: ast.FunctionDef,
    source: Tuple[int, List[str]],
) -> LoopPlan:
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
        body = transformer.visited(body)
    _check_reads(loop, iterable, body, transformer)
    _check_writes(body, transformer)
    joint = _check_names(own, target, body, before, after, is_statement, loop)

    owner = _class_of(func)
    free = set(func.__code__.co_freevars)
    inputs, mentioned, in_texts = _inputs_of(
        body,
        own | set(transformer.collectors),
        local,
        free,
        owner,
        shared,
        func.__globals__,
        before,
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
    caught = _Caught(local | free | set(func.__globals__))
    body = [caught.visit(part) for part in body]
    seen: Tuple[Tuple[str, ...], Tuple[str, ...]] = ((), ())
    if caught.looks:
        code = func.__code__
        order = code.co_varnames + code.co_cellvars + code.co_freevars
        seen = order, tuple(n for n in transformer.collectors if n in order)
    template.body = [*unset, unpack, *body]
    if in_texts:  # a global variable is sent if the code names it
        template.body[:0] = ast.parse(f"lambda: ({', '.join(in_texts)},)").body
    if joint:
        template.body.insert(0, ast.Nonlocal(joint))
    for node in [template, *unset]:
        for inner in ast.walk(node) if node is not template else [node]:
            ast.copy_location(inner, loop)
    ast.fix_missing_locations(template)
    body_code = _compiled(func, template, joint)

    definition.body = [
        *_kept(joint),
        *before,
        *hoisted,
        *_replay(
            loop,
            statement,
            iterable,
            inputs,
            transformer,
            body_code,
            {*func.__code__.co_cellvars, *func.__code__.co_freevars},
        ),
        *after,
    ]
    caller_code = _compiled(func, definition)
    name = caller_code.co_name
    caller_code = _PIECE.renamed(
        caller_code, name, func.__qualname__, caller_code.co_filename
    )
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
        body=_with_cells(body_code, func.__globals__),
        caller=caller,
        inputs=tuple(inputs),
        mentioned=frozenset(mentioned),
        assigned=tuple(sorted(own)),
        sites=tuple(transformer.sites),
        builds=kind or None,
        grown=transformer.grown,
        source=source,
        target=target.id if isinstance(target, ast.Name) else None,
        seen=seen,
    )


def _imported_modules(definition: ast.FunctionDef) -> Set[str]:
    """The names that only the function's own import statements set."""
    found = set()
    for node in ast.walk(definition):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found |= {a.asname or a.name.split(".")[0] for a in node.names}
    return found - {
        node.id
        for node in ast.walk(definition)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }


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
) -> List[str]:
    """Refuse a name carried from pass to pass, or out of the loop. Returns the
    loop variables that functions defined before the loop read."""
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
        (node, name)
        for part in before
        for node in ast.walk(part)
        if isinstance(node, _FUNCTIONS)
        for name in _reads(node)
        if name.id in own
    ]
    # The loop variable is set before a pass does anything else. After the loop
    # it has no value, so the function may not be used there.
    always = _Bound([target]).names if is_statement else set()
    read_after = {name.id for part in after for name in _reads(part)}
    called: Dict[ast.AST, str] = {
        node.value: node.targets[0].id
        for part in before
        for node in ast.walk(part)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }
    joint = {
        name.id
        for node, name in earlier
        if name.id in always
        and getattr(node, "name", called.get(node)) not in {None, *read_after}
    }
    for _, name in earlier:
        if name.id in joint:
            continue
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
    return sorted(joint)


def _kept(names: List[str]) -> List[ast.stmt]:
    """What makes ``names`` variables of the caller's copy, which sets none."""
    if not names:
        return []
    return ast.parse(f"if False: {' = '.join(names)} = None").body


def _with_cells(
    code: types.CodeType, space: Dict[str, Any], like: Any = None
) -> types.FunctionType:
    """The body of a pass. ``like``: a function with the variables that the body
    shares with a function from before the loop."""
    found = {}
    if like is not None:
        found = dict(zip(like.__code__.co_freevars, like.__closure__))
    cells = tuple(found.get(name) or types.CellType() for name in code.co_freevars)
    return types.FunctionType(code, space, _BODY, None, cells)


def _inputs_of(
    body: List[ast.stmt],
    not_inputs: Set[str],
    local: Set[str],
    free: Set[str],
    owner: Optional[str],
    shared: Set[str],
    outside: Dict[str, Any],
    before: List[ast.stmt],
) -> Tuple[List[str], Set[str], List[str]]:
    """The function's variables a pass is given.

    Those the body names; those named in a string in it, as pandas'
    ``df.query("a > @limit")`` does; and all of them if it calls ``locals``,
    ``eval`` or the like. The second value holds those the body itself does not
    name, and the third the module-level variables that only a string names.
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
            elif isinstance(node, ast.Call):
                # ``df.query(expr)``: which names it reads is not known.
                called = getattr(node.func, "attr", None)
                texts = node.args[:1] + [
                    k.value for k in node.keywords if k.arg in (None, "expr", "ex")
                ]
                if called in _EVALUATES and not all(
                    isinstance(text, ast.Constant) for text in texts
                ):
                    words |= local | free
    called_later = {
        node.attr
        for part in before
        for node in ast.walk(part)
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
    }
    if called_later & _EVALUATES:  # ``query = df.query``
        words |= local | free
    if named & {"eval", "exec", "globals"} or evaluates:
        marked = words
    if named & _SEES_EVERY_NAME:
        words |= local | free
    given = {n for n in named | words if is_variable(n)} - not_inputs
    in_texts = {n for n in marked - named - shared if not is_variable(n)} - not_inputs
    return sorted(given), given - named, sorted(in_texts & set(outside))


def _replay(
    loop: Any,
    statement: ast.stmt,
    iterable: ast.expr,
    inputs: List[str],
    found: _Body,
    code: types.CodeType,
    in_functions: Set[str],
) -> List[ast.stmt]:
    """The statements that stand where the loop stood. ``in_functions``: the
    variables that functions inside or around this one have too."""
    lines = [f"{_LOOP} = {_BEGIN!r}()"]
    if code.co_freevars:
        lines.append(f"{_LOOP}.share(lambda: ({', '.join(code.co_freevars)},))")
    for name in inputs:
        lines.append(f"try: {_LOOP}.give({name!r}, {name})\nexcept: pass")
    for name in found.collectors:
        lines.append(f"try: {_LOOP}.collectors[{name!r}] = {name}\nexcept: pass")
    read = [name for name in found.collectors if name in in_functions]
    if read:
        lines.append(f"{_LOOP}.watch(lambda: ({', '.join(read)},))")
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
    run = _CURRENT.get()
    run.iterable = [iterable]
    return run


def _is_done_with(item: Any) -> bool:
    """Whether nobody else has ``item``, or what is in it: an array or a data
    frame, by itself or in a tuple, that an iterator made for this pass."""
    for part in item if type(item) is tuple else (item,):
        kind = type(part)
        if kind in _ATOMS:
            continue
        if _PIECE._package(kind) not in ("numpy", "pandas"):
            return False
        if sys.getrefcount(part) > _DONE_WITH:
            return False
        if getattr(part, "base", None) is not None or getattr(part, "_is_view", False):
            return False
        if not all(map(_PIECE.is_constant, _PIECE.parts_of(part))):
            return False  # a list in a cell is in the whole table too
    return True


def _in_a_loop() -> int:
    part: Any
    for part in ([],):
        return sys.getrefcount(part)
    raise AssertionError


_DONE_WITH = _in_a_loop()


#: Where the types are from that have all their items before the loop begins.
#: (A ``DataLoader`` is from ``torch.utils.data.dataloader``.)
_IN_FULL = frozenset({"builtins", "collections", "numpy", "pandas", "torch"})


def _advance(iterator: Any) -> Any:
    """How far an iterator is, as something to compare."""
    return _PIECE._without_warnings(_PIECE._state_of, iterator)


def _as_yielded(
    iterable: Iterable[Any], carried: Any
) -> Tuple[List[Any], List[Tuple[int, Any]], List[Any]]:
    """What ``iterable`` yields, each item as it is when it is yielded.

    Returns the items; the place and the pickle of each that has changed
    since: the caller puts those in once it knows who else has the items; and
    the lists that tell ``os.walk`` where to go next.

    An ordinary loop is done with an item when it asks for the next, and an
    iterator may then fill the same buffer again. So each item is pickled
    before the next is asked for, and the pickle is sent if nobody has the
    item any more, or if it has changed at the end. An item that is still what
    it was is sent itself: it then stays the object it also is elsewhere in
    what the loop uses (``optimizer.state[p]``).
    """
    items: List[Any] = []
    captured: List[Tuple[int, Any]] = []
    folders: List[Any] = []
    capture = _Capture(carried)
    iterator = iter(iterable)
    walk = None
    for item in iterator:
        if captured and captured[-1][0] == len(items) - 1 and _is_done_with(items[-1]):
            items[-1] = captured.pop()[1]
        if not (
            type(item) in _ATOMS
            or (type(item) is tuple and all(type(part) in _ATOMS for part in item))
        ):
            captured.append((len(items), capture.of(item)))
        items.append(item)
        del item
        if len(items) == 1 or (walk is not None and walk.gi_frame is None):
            walk = _walk_under(iterator)
        if walk is not None:
            folders += _folders_to_walk(walk)
    changed = []
    for place, before in captured:
        if capture.of(items[place]) != before:
            changed.append((place, before))
            if before.generators:
                raise LoopError(
                    "an item the loop goes over has a random generator, and what "
                    "gives the items changes the item afterwards. Give each item a "
                    "copy of its own."
                )
            if before.reaches is not None:
                raise LoopError(_PIECE._reads_a_collector(before.reaches, _AN_ITEM))
    return items, changed, folders


class _Capture(_PIECE.Sender):  # type: ignore[misc, name-defined]
    """Pickles one item after the other, as ``loop_piece.Captured``."""

    def __init__(self, carried: Any):
        self._sink = io.BytesIO()
        super().__init__(self._sink, carried, self._keep)
        self._refs: Dict[int, Tuple[Tuple[str, int], Any]] = {}
        self._buffers: List[bytes] = []
        #: The bytes of the nth buffer of the item before. ``zip(repeat(model),
        #: xs)`` has the same ones in every item: they are kept once.
        self._before: Dict[int, bytes] = {}
        self._groups: Dict[int, Tuple[str, int, List[Any]]] = {}
        #: Functions without what they hold, by their code and globals.
        self._bare: Dict[Tuple[int, int], Any] = {}
        #: The name of a collector that the item has.
        self._reaches: Optional[str] = None

    def of(self, item: Any) -> Any:
        self._sink.seek(0)
        self._sink.truncate()
        self._refs, self._buffers, self._groups = {}, [], {}
        self._reaches, self._generators = None, False
        try:
            self.dump(item)
        except Exception as error:  # noqa: BLE001 - whatever pickling raises
            raise _not_sent(_AN_ITEM, item, error) from error
        finally:
            self.clear_memo()  # which holds the item
        refs = tuple(value for _, value in self._refs.values())
        made = _PIECE.Captured(self._sink.getvalue(), tuple(self._buffers), refs)
        made.reaches, made.generators = self._reaches, self._generators
        return made

    def persistent_id(self, value: Any) -> Any:
        if type(value) in _PIECE._PLAIN:
            return None
        kind = type(value)
        if kind is types.FunctionType:
            if id(value) in self._ids:
                return self._ids[id(value)][1]
            if _PIECE._sent_by_value(value):
                return None  # what it holds is taken now
        if kind in (types.FunctionType, _PIECE._Bare) or isinstance(value, type):
            # Once for all items, in the pickle that these become part of.
            ref = ("ref", len(self._refs))
            return self._refs.setdefault(id(value), (ref, value))[0]
        if type(value) is _PIECE._GROUP:
            if id(value) not in self._groups:
                number = len(self._groups)
                self._groups[id(value)] = "group", number, list(value)
            return self._groups[id(value)]
        if _PIECE._is_generator(value) and id(value) not in self._ids:
            self._generators = True
            return None
        pid = super().persistent_id(value)
        if pid is not None and pid[0] == "collector":
            self._reaches = pid[1]
        return pid

    def _reduced_function(self, value: Any) -> Any:
        if not _PIECE._sent_by_value(value):
            return NotImplemented
        key = id(value.__code__), id(value.__globals__)
        bare = self._bare.setdefault(key, _PIECE._Bare(value))
        return (
            _PIECE._dressed,
            (bare, value.__closure__),
            _PIECE._parts_of_function(value),
            None,
            None,
            _PIECE._with_parts,
        )

    def _keep(self, buffer: pickle.PickleBuffer) -> bool:
        """Whether the buffer is to be written into the pickle itself."""
        content = buffer.raw()
        if content.nbytes < 4096:
            return True
        number, now = len(self._buffers), bytes(content)
        before = self._before.get(number)
        self._before[number] = now if before != now else before  # type: ignore[assignment]
        self._buffers.append(self._before[number])
        return False


_WALKS = {
    found.__code__
    for module, name in (
        *((os, name) for name in ("walk", "_walk", "fwalk", "_fwalk")),
        (Path, "walk"),
    )
    if (found := getattr(module, name, None)) is not None
}


def _walk_under(iterator: Any) -> Any:
    """The running ``os.walk`` that ``iterator`` gets its items from, whatever
    it is wrapped in (``enumerate``, ``tqdm``, a generator), or None."""
    pending, seen = [iterator], {id(None)}
    while pending and len(seen) < 1000:
        value = pending.pop(0)
        if id(value) in seen or isinstance(value, (type, types.ModuleType)):
            continue
        seen.add(id(value))
        if type(value) is types.GeneratorType and value.gi_code in _WALKS:
            return value
        if isinstance(value, (Iterator, tuple, list, dict, types.FrameType)) or hasattr(
            type(value), "__iter__"
        ):
            pending += gc.get_referents(value)
    return None


def _folders_to_walk(walk: Any) -> List[Any]:
    """The list in what it has just yielded that says where it goes next."""
    while getattr(walk.gi_yieldfrom, "gi_frame", None) is not None:
        walk = walk.gi_yieldfrom
    if walk.gi_frame is None:
        return []
    names = walk.gi_frame.f_locals
    down = names.get("topdown", names.get("top_down", True))
    return [names[n] for n in ("dirs", "dirnames") if down and n in names]


_AN_ITEM = _PIECE._AN_ITEM
_THE_ITERATOR = "what the loop goes over, which gives every item before the first pass,"
#: An object, what to call it, and the places of the items that have it.
_Held = Tuple[Any, str, List[int]]


class _Graph:
    """What the items lead to, and how many references each object has from
    the others: one that has more is also held by the caller."""

    def __init__(self, source: List[Any], items: List[Any]):
        #: A group of a data frame views a copy that pandas made.
        self._grouped = type(source[0]).__module__.startswith("pandas.core.groupby")
        #: Each object once, and nothing else here keeps a reference to one.
        self.nodes: List[Any] = []
        self.parts: List[Sequence[int]] = []
        self._numbers: Dict[int, int] = {}
        self._inside: List[int] = []
        self._number(source.pop())
        self._inside[0] = 0  # no list has it
        self.roots = [
            (
                None
                if _PIECE.is_constant(item) or type(item) is _PIECE.Captured
                # The list of the items has one.
                else self._number(item)
            )
            for item in items
        ]
        #: The arrays that are views of another object.
        self._views: Set[int] = set()
        done = 0
        while done < len(self.nodes):
            if (
                hasattr(type(self.nodes[done]), "__array_interface__")
                and getattr(self.nodes[done], "base", None) is not None
            ):
                self._views.add(done)
            found = _PIECE.parts_of(self.nodes[done])
            numbers = [self._number(p) for p in found if not _PIECE.is_constant(p)]
            self.parts.append(numbers or ())
            del found
            done += 1

    def _number(self, value: Any) -> int:
        number = self._numbers.setdefault(id(value), len(self.nodes))
        if number == len(self.nodes):
            self.nodes.append(value)
            self._inside.append(0)
        self._inside[number] += 1
        return number

    def held(self, folders: List[Any]) -> List[_Held]:
        """What the caller, or another item, can reach as well."""
        steering = {id(folder) for folder in folders}
        outside = self._outside(steering)
        first, more = self._places(outside)
        reached = [n for n, place in enumerate(first) if place >= 0]
        several = set(more)
        several |= self._overlapping([n for n in reached if n not in outside])
        ends = outside | several
        if several:
            # What holds one of them, and not also what is in it.
            first, more = self._places(ends)
        return [
            (
                self.nodes[number],
                _WHERE_TO_GO if id(self.nodes[number]) in steering else _AN_ITEM,
                more.get(number, [first[number]]),
            )
            for number in sorted(ends)
            if first[number] >= 0
        ]

    def _places(self, ends: Set[int]) -> Tuple[List[int], Dict[int, List[int]]]:
        """The first item that leads to each object, or -1, by way of none of
        ``ends``; and all the items that lead to it, if there are several."""
        first = [-1] * len(self.nodes)
        more: Dict[int, List[int]] = {}
        for place, root in enumerate(self.roots):
            pending = [] if root is None else [root]
            while pending:
                number = pending.pop()
                if first[number] < 0:
                    first[number] = place
                elif first[number] == place:
                    continue
                else:
                    found = more.setdefault(number, [first[number]])
                    if found[-1] == place:
                        continue
                    found.append(place)
                if number not in ends and number not in self._views:
                    pending += self.parts[number]
        return first, more

    def _outside(self, known: Set[int]) -> Set[int]:
        """What the caller can reach."""
        found = [
            number
            for number, inside in enumerate(self._inside)
            if sys.getrefcount(self.nodes[number]) - inside > _ALONE
            or id(self.nodes[number]) in known
            or type(self.nodes[number]) not in _PIECE._BUILT_IN
            and _is_a_view_of_more(self.nodes[number], self._grouped)
        ]
        found += self._tensors()
        reached: Set[int] = set()
        while found:
            number = found.pop()
            if number not in reached:
                reached.add(number)
                found += self.parts[number]
        # A view of what the caller has is the caller's.
        for number in self._views:
            base = number
            while base not in reached and base in self._views and self.parts[base]:
                base = self.parts[base][0]
            if base in reached:
                reached.add(number)
        return reached

    def _tensors(self) -> List[int]:
        """The tensors of which the caller has the memory."""
        groups: Dict[int, List[int]] = {}
        for number in range(len(self.nodes)):
            if _PIECE._is_tensor(self.nodes[number]):
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    start = self.nodes[number].untyped_storage().data_ptr()
                    groups.setdefault(start, []).append(number)
        found: List[int] = []
        for members in groups.values():
            torch: Any = importlib.import_module("torch")
            storage = self.nodes[members[0]].untyped_storage()
            bases: Dict[int, List[Any]] = {}
            for number in members:
                base = [self.nodes[number]._base]
                if base[0] is not None:
                    bases.setdefault(id(base[0]), base)
            del base
            own = {id(self.nodes[n]) for n in members}
            count = getattr(torch._C, "_storage_Use_Count", lambda _: sys.maxsize)
            if count(storage._cdata) > len(own | set(bases)) + 1:
                found += members
                continue
            for key in bases:
                inside = self._inside[self._numbers[key]] + 1 if key in own else 0
                if sys.getrefcount(bases[key][0]) - inside > _base_alone():
                    found += members
                    break
        return found

    def _overlapping(self, numbers: List[int]) -> Set[int]:
        """The arrays and tensors that have memory in common."""
        extents = []
        for number in numbers:
            if type(self.nodes[number]) in _PIECE._BUILT_IN:
                continue
            extent = _PIECE._extent(self.nodes[number])
            if extent is not None:
                extents.append((*extent, number))
        extents.sort()
        found: Set[int] = set()
        group: List[int] = []
        start = end = 0
        for low, high, number in [*extents, (sys.maxsize, 0, -1)]:
            if group and low >= end:
                if len(group) > 1:
                    found |= self._marked(group, start, end)
                group = []
            if not group:
                start, end = low, high
            group.append(number)
            end = max(end, high)
        return found

    def _marked(self, group: List[int], start: int, end: int) -> Set[int]:
        """Those of ``group`` that have a byte in common with another: the
        columns of a table lie between each other, and have none."""
        np: Any = sys.modules.get("numpy")
        if np is None or end - start > 1 << 30:
            return set(group)
        owner = np.zeros(end - start, np.int32)
        found: Set[int] = set()
        for mark, number in enumerate(group, 1):
            address, shape, strides, size = _PIECE._layout(self.nodes[number])
            where = np.ndarray(
                (*shape, size),
                np.int32,
                owner,
                (address - start) * 4,
                [*(stride * 4 for stride in strides), 4],
            )
            others = np.unique(where)
            if others.any():
                found.add(number)
                found |= {group[other - 1] for other in others.tolist() if other}
            where[...] = mark
        return found


_WHERE_TO_GO = "the folders that os.walk goes to next"


def _alone() -> int:
    """What ``_Graph._outside`` counts of an object only the graph has."""
    nodes: List[Any] = [[]]
    number = 0
    return sys.getrefcount(nodes[number])


_ALONE = _alone()


def _base_alone() -> int:
    """The same of a tensor that only its views keep."""
    view = importlib.import_module("torch").ones(2)[:1]
    bases = {0: [view._base]}
    for key in bases:
        return sys.getrefcount(bases[key][0])
    raise AssertionError


def _is_a_view_of_more(value: Any, grouped: bool) -> bool:
    """Whether changing ``value`` changes memory that is not an object here:
    a mapped file, or what a Series shares with its data frame."""
    base = _PIECE.attribute_of(value, "base")
    if hasattr(type(value), "__array_interface__") and base is not None:
        return not hasattr(type(base), "__array_interface__")
    if _PIECE._package(type(value)) != "pandas" or grouped:
        return False
    return bool(getattr(value, "_is_view", False))  # before pandas 3


def _only_lists(iterator: Any) -> bool:
    """Whether the items come from lists, arrays and the like alone, by way of
    ``enumerate``, ``zip`` or ``tqdm``: no code of anyone changes them then."""
    pending = [iterator]
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind in _PIECE._ATOMS or kind in _PASS_ON_FROM or _is_array(value):
            continue
        if _PIECE._package(kind) == "tqdm" and hasattr(value, "iterable"):
            pending.append(value.iterable)
        elif kind in _PASS_ON:
            pending += gc.get_referents(value)
        else:
            return False
    return True


def _held_by_iterator(iterable: Any, wanted: Any) -> Any:
    """What has ``wanted``, of ``iterable`` and the iterators and generators
    that it takes its items from: one that goes over it, or one of
    ``_FRAMES``, a generator of the user's with a variable for it."""
    pending = [iterable]
    seen = set()
    while pending:
        value = pending.pop()
        if id(value) in seen or not isinstance(value, (Iterator, *_FRAMES)):
            continue
        seen.add(id(value))
        if isinstance(value, types.GeneratorType) and (
            value.gi_frame is None
            or _PIECE._installed(value.gi_frame.f_globals.get("__name__", ""))
        ):
            continue  # ``for i, row in df.iterrows(): df.at[i, "b"] = ...``
        for part in gc.get_referents(value):
            if part is wanted:
                return value
            pending.append(part)
    return None


#: Where a generator keeps its variables.
_FRAMES = (types.GeneratorType, types.FrameType, types.CellType)


class _BySeveral:
    def __getitem__(self, index: int) -> Any:
        raise IndexError


def _is_array(value: Any) -> bool:
    return type(value) is getattr(sys.modules.get("numpy"), "ndarray", None)


_PASS_ON = frozenset(
    {
        *(enumerate, zip, reversed, itertools.repeat, itertools.chain),
        *(itertools.count, itertools.islice, itertools.product),
        *(itertools.combinations, itertools.permutations, itertools.zip_longest),
        *(type(iter(kind())) for kind in (list, tuple, dict, set, str, bytes)),
        *(type(iter({}.items())), type(iter({}.values())), type(iter(range(0)))),
        *(type(iter(range(1 << 70))), type(reversed([]))),
        type(iter(collections.deque())),
        type(iter(_BySeveral())),  # type: ignore[call-overload]
        tuple,  # of iterators
    }
)
_PASS_ON_FROM = frozenset(
    {list, dict, set, frozenset, str, bytes, range, collections.deque}
    | {type({}.items()), type({}.values()), type({}.keys()), type}
)


@dataclass
class _Run:
    """One call of a divided function."""

    plan: LoopPlan
    pieces: int
    dispatch: "Dispatch"
    stage: Optional[Callable]
    #: What the loop goes over.
    iterable: List[Any] = field(default_factory=list)
    items: Sequence[Any] = ()
    #: What else has the objects in the items; and the places of items that
    #: are pickled by themselves and have such an object, with whether that is
    #: an iterator: taking from one that is the pass's own is no change.
    held: List[_Held] = field(default_factory=list)
    whole: Dict[int, bool] = field(default_factory=dict)
    given: Dict[str, Any] = field(default_factory=dict)
    #: What is collected into, by name.
    collectors: Dict[str, Any] = field(default_factory=dict)
    #: What keeps its identity on the way to the pieces and back.
    carried: Any = field(default_factory=lambda: _carried())
    #: The values that are views of what is collected into: the last pass that
    #: has it, the view, a digest of what the pass is given, the name of what is
    #: collected into, and what to call the view.
    shared: List[Tuple[int, Any, Any, str, str]] = field(default_factory=list)
    #: The body, if it shares variables with a function from before the loop.
    sharing: Any = None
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

    def share(self, like: Callable) -> None:
        body = self.plan.body
        self.sharing = _with_cells(body.__code__, body.__globals__, like)

    def watch(self, like: Callable) -> None:
        """``like``: a function with the variables that are collected into and
        that another function reads."""
        code, cells = like.__code__, like.__closure__ or ()
        for name, cell in zip(code.co_freevars, cells):
            self.carried.collect_variable(name, cell)

    @property
    def shared_names(self) -> List[str]:
        """The collectors that are global variables."""
        code = self.plan.caller.__code__
        own = {*code.co_varnames, *code.co_cellvars, *code.co_freevars}
        return sorted(set(self.collectors) - own)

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
            for place, one in enumerate(items if self.held else ()):
                if one is not self.items[place]:
                    self.whole[place] = True
            for _, _, places in self.held:
                places[:] = [place for place in places if place not in self.whole]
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
        if any(_PIECE._as_array(into) is not None for into in self.collectors.values()):
            self._share_rows(items)
        self._share_views(items)
        plan = self.plan
        followed = _changed_where_stored(plan.sites)
        roots = [site.place.root for site in plan.sites]
        sites = tuple(
            site.described(
                self.collectors, followed, plan.grown, roots.count(site.place.root) > 1
            )
            for site in plan.sites
        )
        filters, logs = _caller_filters(), _caller_loggers()
        written = (
            plan.caller.__qualname__,
            plan.caller.__globals__.get("__name__"),
            plan.body.__code__.co_filename,
            *plan.source,
        )
        return [
            PieceArguments(
                (
                    self.sharing or self.plan.body,
                    written,
                    names,
                    inputs,
                    missing,
                    items[low:high],
                    [
                        (name, one)
                        for one, name, places in self.held
                        if (first := bisect.bisect_left(places, low)) < len(places)
                        and places[first] < high
                    ],
                    {p - low: how for p, how in self.whole.items() if low <= p < high},
                    self.plan.assigned,
                    sites or (None,),  # a comprehension
                    filters,
                    logs,
                    self.shared_names,
                    self.plan.seen,
                ),
                self.carried,
            )
            for low, high in self._edges()
        ]

    def _share_rows(self, items: Sequence[Any]) -> None:
        """Let ``for i, row in enumerate(X): X[i] = row / row.sum()`` have its
        rows, and remember what they held: see :meth:`_check_shared`."""
        for place, item in enumerate(items):
            for part in _leaves_of(item):
                found = self.carried.collected(part)
                if found and part is not self.collectors[found[1]]:
                    self.carried.ids[id(part)] = part, None  # sent as it is
                    held = part, _content(part), found[1], _AN_ITEM
                    self.shared.append((place, *held))

    def _share_views(self, items: Sequence[Any]) -> None:
        """The same for views of a data frame, a sparse matrix or the like, in
        the items or in what every pass is given. ``w = df["w"].to_numpy()`` is
        harmless while the loop writes to another column."""
        if not self.carried._stores:
            return
        for place, item in enumerate(items):
            self._note_views(place, item, _AN_ITEM)
        body = self.plan.body
        used = [(name, body.__globals__.get(name)) for name in body.__code__.co_names]
        for name, value in [*self.given.items(), *used]:
            self._note_views(len(items) - 1, value, f"`{name}`")
        self.shared.sort(key=lambda found: found[0])

    def _note_views(self, place: int, value: Any, route: str) -> None:
        for part in _leaves_of(value):
            name = self.carried.stored(part)
            if not name or part is self.collectors[name]:
                continue
            arrays = [known for known, *_ in self.carried._memory]
            if name in arrays and hasattr(type(part), "loc"):
                # A data frame around an array that is collected into.
                raise LoopError(_PIECE._reads_a_collector(name, route))
            self.shared.append((place, part, _content(part), name, route))

    def _check_shared(self, last: int) -> None:
        """Refuse the loop if a row that a pass up to ``last`` was given is not
        what an ordinary loop would find now, when that pass's turn comes."""
        while self.shared and self.shared[0][0] <= last:
            _, part, before, name, route = self.shared.pop(0)
            if _content(part) != before:
                raise LoopError(
                    f"{_PIECE._reads_a_collector(name, route)} "
                    "An earlier pass has changed "
                    f"{'this item' if route == _AN_ITEM else 'it'}."
                )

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

    def _step_through(
        self, iterable: Any
    ) -> Tuple[List[Any], List[Tuple[int, Any]], List[Any]]:
        """:func:`_as_yielded`. What gives the items may not read what is
        collected: in an ordinary loop it runs between the passes."""
        stand_ins = {name: _PIECE._Collector(name) for name in self.collectors}
        space = self.plan.caller.__globals__
        before = {name: space[name] for name in self.shared_names if name in space}
        cells = {
            name: (cell, cell.cell_contents)
            for name, cell in self.carried.variables.items()
            if name in self.collectors
        }
        try:
            for name, (cell, _) in cells.items():
                cell.cell_contents = stand_ins[name]
            space.update({name: stand_ins[name] for name in before})
            _PIECE._arm(stand_ins.values(), True)
            return _as_yielded(iterable, self.carried)
        except _PIECE._Refused:
            return [], [], []  # told below
        finally:
            _PIECE._arm(stand_ins.values(), False)
            for cell, value in cells.values():
                cell.cell_contents = value
            space.update(before)
            for name, stand_in in stand_ins.items():
                if object.__getattribute__(stand_in, "_state")["used"]:
                    raise LoopError(
                        _PIECE._reads_a_collector(name, _THE_ITERATOR)
                    ) from None

    def _list_items(self) -> None:
        for name, into in self.collectors.items():
            # ``total += v`` makes a new number: the old one is as it was.
            if not isinstance(into, (numbers.Number, *_ATOMS, tuple, frozenset)):
                depth = max(
                    site.place.depth - (site.how == "assign")
                    for site in self.plan.sites
                    if site.place.root == name
                )
                self.carried.collect(name, into, depth)
        iterable = self.iterable[0]
        kind = type(iterable)
        if kind is range:
            self.items = iterable
            return
        for name, into in self.collectors.items():
            by = _held_by_iterator(iterable, into)
            if isinstance(by, _FRAMES) or by is not None and name in self.plan.grown:
                raise LoopError(_PIECE._reads_a_collector(name, _THE_ITERATOR))
        # ``for line in lines: value = next(lines)``
        iterators = {n: v for n, v in self.given.items() if isinstance(v, Iterator)}
        before = {name: _advance(value) for name, value in iterators.items()}
        in_full = kind.__module__ in _IN_FULL or kind.__module__.startswith("pandas.")
        changed: List[Tuple[int, Any]] = []
        folders: List[Any] = []
        if in_full and not isinstance(iterable, Iterator) or _only_lists(iterable):
            self.items = list(iterable)
        else:
            self.items, changed, folders = self._step_through(iterable)
        for name, value in iterators.items():
            if _advance(value) != before[name]:
                raise LoopError(
                    f"the loop uses `{name}`, and what the loop goes over takes its "
                    f"items from `{name}` too. All of them are listed before the "
                    f"first pass, so a pass finds none left. To take two at a time, "
                    f"go over `zip({name}, {name})`."
                )
        if kind in (str, bytes) or _PIECE._ATOMS.issuperset(map(type, self.items)):
            return
        del iterable
        self.held = _Graph(self.iterable, self.items).held(folders)
        if not changed:
            return
        places = {place for place, _ in changed}
        for one, _, at in self.held:
            for place in places.intersection(at):
                found = self.whole.get(place, False) or isinstance(one, Iterator)
                self.whole[place] = found
        self.held = [
            (one, name, left)
            for one, name, at in self.held
            if (left := [place for place in at if place not in places])
        ]
        for place, before in changed:
            self.items[place] = before

    def _events(self) -> Iterator[Tuple[int, Any]]:
        self._list_items()
        if not len(self.items):
            return
        told: Set[str] = set()
        modules: Dict[str, Any] = {}
        outcomes = self.dispatch(_piece_runner(self.plan.name), self._argument_lists())
        self.outcomes = outcomes
        for (events, writes, failure), (first, _) in zip(outcomes, self._edges()):
            if failure is not None and failure[0] == "refused":
                raise LoopError(failure[1])
            events = self._loaded(events)
            self.first, self.writes, self.written = first, writes, 0
            by_pass = list(itertools.accumulate(writes)) if self.shared else []
            for kind, value in events:
                if type(kind) is int:
                    self.written += 1
                    if self.shared:
                        self._check_shared(
                            first + bisect.bisect_left(by_pass, self.written)
                        )
                    self.writing = True
                    yield kind, value
                    self.writing = False
                elif kind in ("stdout", "stderr"):
                    _write_to(getattr(sys, kind), value)
                elif kind == "reconfigure":
                    getattr(sys, value[0]).reconfigure(**value[1])
                elif kind == "warning":
                    self._warn(modules, *value or (None, "", 0, False, True, 0))
                elif kind == "log":
                    self._log(*value)
                elif kind == "configure":
                    logging.basicConfig(**value)
                elif kind == "lost":
                    if value not in told:
                        told.add(value)
                        warnings.warn_explicit(
                            f"{self.plan.name}: {value}",
                            UserWarning,
                            self.plan.body.__code__.co_filename,
                            self.plan.line,
                        )
            self._check_shared(first + len(writes) - 1)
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
        where = (
            f"In pass {first + position + 1} of {len(self.items)} of the loop at "
            f"line {self.plan.line} of {self.plan.name}."
        )
        return rebuilt_error((kind, sent, trace), where, self.carried)

    def _loaded(self, events: bytes) -> List[Tuple[Any, Any]]:
        try:
            # From this process's own worker, or the verified result of a job.
            return self.carried.opened(events)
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

    def _log(self, found: Dict[str, Any], handled: bool) -> None:
        """Give a pass's log record to the caller's handlers. ``handled``: a
        handler that the pass added has shown it."""
        here: Any = logging.makeLogRecord({})  # this process, thread and clock
        started = here.created * 1000 - here.relativeCreated
        found = {
            **found,
            **{name: getattr(here, name, None) for name in _WHO_LOGS},
            "relativeCreated": found["created"] * 1000 - started,
            "levelname": logging.getLevelName(found["levelno"]),
        }
        logger = logging.getLogger(found["name"])
        if not handled or logger.hasHandlers():
            logger.handle(logging.makeLogRecord(found))

    def _frame_outside(self, levels: int) -> Any:
        """The frame that an ordinary call has ``levels`` outside of it."""
        frame: Any = sys._getframe(1)
        while frame is not None and frame.f_code is not self.plan.caller.__code__:
            frame = frame.f_back
        package = __name__.partition(".")[0] + "."
        for _ in range(levels):
            frame = frame and frame.f_back
            while frame and frame.f_globals.get("__name__", "").startswith(package):
                frame = frame.f_back
        return frame

    def _warn(
        self,
        modules: Dict[str, Any],
        message: Optional[Warning],
        filename: str,
        line: int,
        own: bool,
        moved: bool,
        outside: int,
    ) -> None:
        """Issue a pass's warning as from the module that raised it, so the
        filters and the once-per-line rule apply as in an ordinary call. See
        ``loop_piece._captured``."""
        if moved:
            with warnings.catch_warnings():
                pass  # Python forgets what it has shown once
        if message is None:
            return
        frame = self._frame_outside(outside) if outside else None
        if frame is not None:
            filename, line = frame.f_code.co_filename, frame.f_lineno
            modules[filename] = frame.f_globals
        if own:
            warnings.showwarning(message, type(message), filename, line)
            return
        if filename not in modules:
            space = self.plan.caller.__globals__
            if filename != self.plan.caller.__code__.co_filename:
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
            type(message),
            filename,
            line,
            module=space.get("__name__"),
            registry=space.setdefault("__warningregistry__", {}),
        )


_WHO_LOGS = ("process", "processName", "thread", "threadName", "taskName")


def _write_to(stream: Any, value: Any) -> None:
    if isinstance(value, bytes):
        stream.flush()  # the text before it
        stream.buffer.write(value)
        stream.buffer.flush()
    else:
        stream.write(value)


def _caller_loggers() -> Tuple[Dict[str, tuple], int]:
    """What ``loop_piece._logs_to`` is told of each logger, and the level that
    ``logging.disable`` was given."""
    root = logging.getLogger()
    found = {"": root, **root.manager.loggerDict}
    loggers = {}
    for name, one in found.items():
        if isinstance(one, logging.Logger):
            handlers = tuple(map(_described_handler, one.handlers))
            filters = len(one.filters)
            said = one.level, one.propagate, one.disabled, filters, handlers
            if said != (0, True, False, 0, ()):
                loggers[name] = said
    return loggers, root.manager.disable


def _described_handler(handler: Any) -> Tuple[Tuple[str, str], Optional[str], Any, int]:
    """The class of ``logging`` that a handler's is, or is derived from, and
    the handler's name, level and number of filters."""
    level = _PIECE.attribute_of(handler, "level", 0)
    filters = len(_PIECE.attribute_of(handler, "filters", ()))
    for kind in type(handler).__mro__:
        if kind.__module__ in ("logging", "logging.handlers"):
            described = kind.__module__[len("logging") :], kind.__name__
            return described, handler.name, level, filters
    return ("", "Handler"), None, level, filters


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


def _leaves_of(item: Any, depth: int = 4) -> List[Any]:
    """``item``, or what is in it if it is a tuple, a list or a dict."""
    kind = type(item)
    if kind in _ATOMS:
        return []
    if kind not in (tuple, list, dict) or not depth:
        return [item]
    parts = item.values() if kind is dict else item
    return [leaf for part in parts for leaf in _leaves_of(part, depth - 1)]


def _content(row: Any) -> Any:
    """The numbers in an array or tensor, and not in what it is a view of."""
    if _PIECE._is_tensor(row):
        row = _PIECE._as_array(row.detach().cpu())
    return _PIECE._state_of(row)


def _carried() -> Any:
    return _PIECE.Carried(in_caller=True)


def _piece_runner(name: str) -> Callable:
    """``run_piece``, named for the queue of a scheduler."""
    run = _PIECE.run_piece
    return types.FunctionType(run.__code__, run.__globals__, f"{name}.loop")


class _Pickled:
    """An object that has been pickled already."""

    def __init__(self, data: bytes):
        self._data = data

    def __reduce__(self) -> Tuple[Any, ...]:
        return pickle.loads, (self._data,)


#: (name, protocol) -> what :func:`_piece_runner` makes for it.
_RUNNERS: Dict[Tuple[str, int], _Pickled] = {}


class PieceArguments(tuple):
    """The arguments of one piece, and how to pickle them."""

    carried: Any

    def __new__(cls, values: Iterable[Any] = (), carried: Any = None) -> Any:
        made = super().__new__(cls, values)
        made.carried = carried or _carried()
        return made

    def __reduce__(self) -> Tuple[Any, ...]:
        return tuple, (list(self),)  # clustrix may not be there where it runs

    @property
    def for_key(self) -> tuple:
        """What tells this piece from others, for ``job_records.call_key``: all
        but the loggers, which are those of whatever was imported by then and
        say only where messages go."""
        names = list(inspect.signature(_PIECE._run).parameters)[-len(self) :]
        return tuple(one for name, one in zip(names, self) if name != "logs")

    def dumps(self, value: Any, protocol: int = 5) -> bytes:
        """The call ``value``, ``(function, arguments)`` or only the arguments:
        these are one pickle inside the other, for ``loop_piece.run_piece``."""
        if value is self:
            return cloudpickle.dumps(
                (_PIECE.sent(tuple(self), self.carried), _PIECE.streams_like()),
                protocol,
            )
        function, arguments = value
        data = _PIECE.sent(tuple(arguments), self.carried)
        given = data, _PIECE.streams_like()
        # The function is the same for every piece of every loop of that name.
        runner = _RUNNERS.get((function.__name__, protocol))
        if runner is None:
            runner = _Pickled(cloudpickle.dumps(function, protocol))
            _RUNNERS[function.__name__, protocol] = runner
        return cloudpickle.dumps((runner, given), protocol)

    def why_not_sent(self, error: BaseException) -> LoopError:
        """The error for a piece that could not be pickled."""
        body, _, names, inputs, _, items = self[:6]
        values = [(f"`{name}`", value) for name, value in zip(names, inputs)]
        values += [("an item the loop goes over", item) for item in items]
        values += [
            (f"the global `{name}`", body.__globals__[name])
            for name in body.__code__.co_names
            if name in body.__globals__
        ]
        for name, value in values:
            try:
                _PIECE.sent(value, self.carried)
            except Exception as reason:  # noqa: BLE001 - any failure is the answer
                return _not_sent(name, value, reason)
        return LoopError(
            f"what the loop needs cannot be sent to where a piece runs "
            f"({type(error).__name__}: {error})"
        )


def _not_sent(name: str, value: Any, reason: BaseException) -> LoopError:
    if _PIECE._package(type(value)) == "tqdm":
        return LoopError(
            f"the loop uses {name}, a progress bar made before the loop, which "
            f"the pieces of the loop cannot share. Put it around what the loop "
            f"goes over, `for x in tqdm(xs)`, or make it in every pass."
        )
    if isinstance(reason, _PIECE._Refused):
        return LoopError(f"the loop uses {name} (a {type(value).__name__}): {reason}")
    return LoopError(
        f"the loop uses {name} (a {type(value).__name__}), which cannot be sent "
        f"to where a piece runs ({type(reason).__name__}: {reason}). Files open "
        f"for writing, locks and connections cannot be copied: open or make "
        f"them inside the loop."
    )


#: Starts one piece per element of the list, and yields ``(events, writes,
#: failure)`` of each in order.
Dispatch = Callable[[Callable, List[PieceArguments]], Generator[Any, None, None]]


def _can_be_sent(value: Any) -> bool:
    try:
        _PIECE.sent(value, _carried())
    except Exception:  # noqa: BLE001 - whatever pickling raises
        return False
    return True


def run_here(
    function: Callable, calls: List[PieceArguments]
) -> Generator[Any, None, None]:
    """Dispatch for a marked function called inside a piece of another loop:
    in this process, on copies, one piece after the other.

    Only what the loop uses is copied. A copy of ``function``, read where it is
    from, would put copies of their methods into the classes of ``loop_piece``."""
    for arguments in calls:
        try:
            data = _PIECE.sent(tuple(arguments), arguments.carried)
        except Exception as error:  # noqa: BLE001 - whatever pickling raises
            raise arguments.why_not_sent(error) from error
        events, writes, failure, _ = function(data, _PIECE.streams_like())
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
