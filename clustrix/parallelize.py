"""Automatic loop parallelisation: split one loop of a function into jobs.

Given an ordinary function such as::

    def sweep(configs, data):
        scores = []
        for config in configs:
            model = fit(config, data)
            scores.append(evaluate(model, data))
        return max(scores)

this module works out, from the function's source, whether the iterations of
its loop can run independently, and if so rewrites the function into three
pieces that together compute exactly what the original would have:

``pre``
    everything before the loop, run once. It returns the values the rest of
    the function needs (the *environment*) and the items to iterate over.
``body``
    the loop body, run over one *chunk* of the items. Chunks are what get
    farmed out: to worker processes, to SSH jobs, to a SLURM array.
``post``
    everything after the loop, run once on the merged outcome.

The rule that makes this sound
------------------------------

Iterations are independent when nothing one iteration does can be seen by
another. The analysis therefore sorts every name the loop body touches into
one of three kinds, and refuses the loop if a name fits none of them:

*iteration-local*
    assigned in the body before it is read there, and not used after the
    loop. Each iteration has its own.
*read-only*
    defined before the loop and only read in it.
*accumulator*
    defined before the loop and only ever **written** in it, through
    statements whose effect can be recorded and replayed: ``acc.append(x)``
    (any method call whose result is discarded), ``acc[k] = v``,
    ``acc.attr = v``, ``acc += v`` and ``acc = acc + v``. The body does not
    perform these; it logs them. ``post`` replays the log in the original
    iteration order on the real object. Because the replay is sequential and
    in order, the result is identical to a sequential run for *any* type --
    no assumption that an operation is associative, and no reordering of
    floating-point sums.

Anything else -- a value carried from one iteration to the next, ``break``,
``return`` inside the loop, a name read after the loop that the loop
assigned, a change to something the function did not create, any direct use
of the process-wide random generators -- is a *blocker*, reported with its
line and reason by :meth:`ParallelPlan.explain`, and the function runs
unsplit.

Split, the three pieces are three functions, and the loop runs in other
processes. Some functions only mean what they do as one piece, and are not
analysed at all: one that declares a name ``global`` or ``nonlocal``, one
wrapped by another decorator (the wrapper's code would be skipped), one
whose compiled code is not what its source compiles to on its own (the file
was edited after import; it uses ``super()`` or a class-private name). A
function defined before the loop that reads a variable assigned in or after
the loop is a blocker for the same reason: it would go on seeing the value
from before.

What cannot be proved from source
---------------------------------

Static analysis of Python can show that a loop is unsafe to split; it can
never show that one is safe, because it cannot see what a called function
does. So the static rule is only the first gate. These checks, which need
real values, run behind it:

* **Aliasing.** After ``pre``, everything the body reads -- the values, the
  items, and the iterable itself before it is listed -- is searched for any
  object reachable from what the loop collects into. ``seen = out`` followed
  by ``out.append(f(seen, x))`` passes the static rule and is caught here,
  before a single chunk is sent anywhere. The search goes through
  containers, attributes, closures, classes and object arrays; if there is
  more to search than it will visit, that counts as found.
* **Mutation.** The body fingerprints every value it reads, and the items it
  was given, before and after its chunk. A difference means an iteration
  changed something its neighbours share.
* **Hidden randomness.** The state of the process-wide generators of
  ``random``, NumPy and torch (its CPU generator) is compared around each
  chunk, which catches a helper that draws from them.
* **Late changes.** A write is logged with its values, not copies of them,
  so each logged record is fingerprinted when it is made and again when the
  chunk ends. ``out.extend(row)`` followed by ``row.append(99)`` changes the
  record in between, and the loop runs in order.
* **Identity.** The log does not copy an object that existed before the
  loop: it names it by where it lives (a variable or item, then indexes and
  attributes), and ``post`` puts the original back. So ``out.append(row)``
  collects ``row`` itself, and what the code after the loop does to ``row``
  shows in ``out`` as it would have. A function created in the loop body
  that closes over the loop's variables and is kept is refused here too:
  all such functions share one variable in a sequential run.

When a check fails the split is abandoned and the original loop runs once,
in order, on the environment ``pre`` already produced -- ``pre`` itself is
never run twice -- so the answer is the sequential one either way. If an
iteration raises and the caller could see what the loop had collected by
then (it collects into an argument), the loop is likewise run in order
where the caller's objects are, so they are left as a direct call would
have left them; and if a postponed write could itself have raised first,
the loop is run in order where the work runs, so the error is the one a
direct call raises.

What no check can see: state that lives outside the values the loop was
handed. A callee that updates a module-level cache, a library's internal
counter, a file, a database or a GPU's random state passes all of the above;
so does process-wide configuration set before the loop other than by a
call ``library_calls.json`` lists as stateful (an environment variable
assigned in the function, a setting changed by an unlisted library), which
a worker process does not have; so does an object whose
pickle leaves its state out, since pickling is how a change is noticed.
Identity is kept for objects found through lists, tuples, dict values and
attributes (``__slots__`` included), not for the elements of a set or the
keys of a dict; a NumPy view of an array the loop was handed, or of another
collected array, makes the loop run in order, because pickling a view
copies it. Side
effects of that kind still happen once per iteration, but in an unspecified
order across chunks. That is the residual assumption of splitting a loop,
and it is the user's to accept.

The generated functions reference nothing from clustrix, so a worker that
does not have clustrix installed can run them.
"""

import __future__
import ast
import builtins
import copy
import dis
import functools
import inspect
import json
import logging
import operator
import os
import re
import sys
import textwrap
import time
import tokenize
import types
import weakref
import warnings
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from . import loop_calls
from .loop_workers import MARKS as _MARKS, UNLOADABLE as _UNLOADABLE
from .loop_workers import peek_mark, take_mark

logger = logging.getLogger(__name__)

#: Prefix of every name this module introduces into generated code.
_P = "__cx_"

_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
#: ``try``/``except*`` is its own node type, and only from Python 3.11.
_TRY_STATEMENTS: Tuple[type, ...] = tuple(
    node for node in (ast.Try, getattr(ast, "TryStar", None)) if node is not None
)

#: Module-level functions that draw from a hidden, process-wide generator.
_GLOBAL_RNG_MODULES = ("random", "np.random", "numpy.random")
#: Attributes of those modules that do *not* use the hidden generator.
_RNG_CONSTRUCTORS = frozenset(
    {
        "Random",
        "SystemRandom",
        "default_rng",
        "Generator",
        "RandomState",
        "SeedSequence",
        "PCG64",
        "Philox",
        "MT19937",
        "SFC64",
        "BitGenerator",
    }
)

#: torch's functions that draw from, or reseed, its process-wide CPU
#: generator unless given a ``generator=`` of their own.
_TORCH_RNG_MODULES = ("torch", "torch.random")
_TORCH_RNG_CALLS = frozenset(
    {
        "rand",
        "randn",
        "randint",
        "randperm",
        "rand_like",
        "randn_like",
        "randint_like",
        "normal",
        "bernoulli",
        "multinomial",
        "poisson",
        "manual_seed",
        "seed",
        "set_rng_state",
    }
)

#: Functions that read the call stack or memory by address, by module. In
#: a piece the frames above an iteration are clustrix's, not the caller's,
#: and an address names an object of the caller's process: a body (or code
#: it reaches) that calls one runs in order. ``stacklevel=`` (a warning's,
#: a log record's) reads a frame above too.
_FRAME_READERS = {
    "sys": ("_getframe", "_current_frames"),
    "inspect": (
        "currentframe",
        "stack",
        "getouterframes",
        "getframeinfo",
        "trace",
        "getinnerframes",
    ),
    "traceback": (
        "extract_stack",
        "format_stack",
        "print_stack",
        "walk_stack",
    ),
    "ctypes": (
        "cast",
        "string_at",
        "wstring_at",
        "memmove",
        "memset",
        "from_address",
        "py_object",
    ),
}

#: Builtins that build an iterable from their arguments without doing work
#: that belongs on the cluster. Used to decide whether ``pre`` may run where
#: the caller is rather than as a job of its own.
_CHEAP_BUILTINS = frozenset(
    {
        "range",
        "len",
        "enumerate",
        "zip",
        "list",
        "tuple",
        "dict",
        "set",
        "sorted",
        "reversed",
        "sum",
        "min",
        "max",
        "abs",
        "int",
        "float",
        "str",
        "bool",
        "round",
    }
)
_CHEAP_METHODS = frozenset({"items", "keys", "values"})

#: How two things that are not variables are named when a chunk reports that
#: it changed them.
_ITEMS = "the items being looped over"
#: The key of a piece's ``env`` that holds the caller's state digests.
_HERE = f"{_P}here"
#: The key of a piece's ``env`` that holds, for the overlap witness, each
#: piece's first item keyed by the piece before it: ``[(length, digest of
#: its first item, the next piece's first item)]``.
_WITNESS = f"{_P}witness"
#: The variables ``pre`` had, held while the call runs.
_ALIVE = f"{_P}alive"
#: What each value the loop logs must be for its write to be made later.
_WANTED = f"{_P}wanted"
#: The caller's process settings that no getter of ``_library_settings`` reads.
_PROBED = f"{_P}probed"
#: The key of a piece's ``env`` that holds the caller's warning filters and
#: ``defaultaction``, which the piece's iterations run under.
_WARNINGS = f"{_P}warnings"
#: The key of a piece's ``env`` that holds the library settings the caller's
#: process has (:func:`_library_settings`), which the piece runs under.
_SETTINGS = f"{_P}settings"
#: The key of a piece's ``env`` that holds the globals the body's code names
#: (:func:`_body_globals`): sent as part of ``env``, so that an object one
#: holds is the module's object where the piece runs (``__cx_packing``),
#: not the copy the body's own pickle carries.
_GLOBALS = f"{_P}globals"
#: The key ``__cx_unpack`` adds to a piece's ``env``: the objects it loaded
#: as references, which the overlap witness's copy of an item keeps.
_REFS = f"{_P}refs"
#: The key ``__cx_unpack`` adds to a piece's ``env``: the globals of modules
#: the piece did not have loaded, compared if it imports them (``__cx_late``).
_PENDING = f"{_P}pending"
#: The key of the dict a piece's packed ``env`` is unpickled as: False until
#: its items, pickled with it, have filled it (``__cx_packing``).
_SLOT = f"{_P}slot"
#: The key of a piece's ``env`` that holds the caller's process id: a piece
#: running in another process uses its own copy of the witness's item.
_CALLER_PID = f"{_P}caller_pid"
#: The key of a piece's ``env`` naming the project modules whose globals
#: its table holds (``covered``); a piece reports the globals of any other
#: project module it has, for the caller to compare after it ran.
_COVERED = f"{_P}covered"
#: The project modules a piece of any call of this process was sent the
#: globals of, or reported having (``__cx_uncovered``): a reused worker may
#: have them, so each later call's table holds their globals, compared
#: before a piece runs.
_SEEN_MODULES: Set[str] = set()
#: How the reason an errored piece gives with ``__cx_uncovered``'s report
#: begins (``__cx_uncovered_reason``); ``run`` compares and replaces it.
_UNCOVERED = "\x00clustrix uncovered globals "
#: The prefix of what ``__cx_mark`` adds to an errored piece's reasons: which
#: of the error's top-level ``args`` were (by identity) one of the piece's
#: items or a value it was handed, as JSON ``[[index, "item"|"env", key]]``.
#: Not a reason: ``run`` takes it out (``_kept_arguments``).
_KEPT_ARGS = "\x00clustrix kept arguments "
#: The prefix of a reason that is about the object one call's loop runs over
#: (a generator), not the function: ``run`` says it without ``on_fallback``,
#: so a later call over a list is still divided.
_PER_CALL = "\x00clustrix this call "
#: How the reason a job gives with the digests of the state its loop
#: reaches begins (``__cx_unlike`` when it was sent no digest of the
#: caller's); ``run`` compares them with the caller's and replaces it.
_THEIR_STATES = "\x00clustrix piece states "
_RNG = "the global random number generator"
_STALE = (
    "a value it collected, after the write that collected it (a split "
    "makes the write after the loop, so it would see the later value)"
)
#: A logged call handed a value that can change and that the loop reads
#: again (``rng.shuffle(deck)``): the mark ``__cx_note_handed`` leaves.
_HANDED_MARK = f"{_P}handed"
_HANDED = (
    "a method a split makes after the loop (as rng.shuffle(deck) would be) "
    "was handed a value that can change and that the loop reads again; if "
    "the method changes it, those reads would not see the change. That was "
    "found after the loop had been run in pieces, so anything it does "
    "besides computing (writing a file, calling a service) happened in that "
    "attempt as well"
)

#: What a name the function does not define may be when the loop calls a
#: method on it or assigns through it: code. ``np.save(...)`` and
#: ``logger.info(...)`` are calls *into* something. Anything else is data
#: the function did not create, and a worker's change to it would be lost.
_CODE_TYPES = (
    types.ModuleType,
    types.FunctionType,
    types.BuiltinFunctionType,
    type,
    logging.Logger,
    logging.LoggerAdapter,
)

#: How many objects a run-time search will visit before it gives up and the
#: loop runs in order.
_WALK_LIMIT = 5_000_000
#: How many objects the state digest (``__cx_state``) reads in one value;
#: a value holding more is not divided over (it is never digested in part).
_STATE_LIMIT = 100_000
#: The names of a divided loop's generated functions that run as jobs (the
#: code before the loop, a piece, the code after it, the loop run in
#: order): a job's stage 2 reports a ``sys.exit`` from one of them for the
#: caller to raise, as a direct call exits (``utils._error_handler``); an
#: undivided function's stays a job failure. Told by the function's
#: ``__name__``, which survives shipping; its code's file name does not
#: (cloudpickle renames it), and its code's name is the user's function's.
SPLIT_FUNCTIONS = tuple(f"{_P}{part}" for part in ("pre", "body", "post", "rest"))
#: The largest pickle of a project module's global a piece is sent by value,
#: to put in its process's module where that holds another value. A bigger
#: one is sent as its digest only, and a piece whose module differs is not
#: run (the loop runs in order).
_SHIP_LIMIT = 1_000_000
#: How many objects a global of a project module the loop does not reach as
#: an object may hold and still be compared with a piece's: every call
#: digests every such global (``__cx_module_globals``).
_LAX_LIMIT = 10_000
#: The largest pickle of such a global a piece is sent by value: each piece
#: carries the table, and every project module's globals are in it. A
#: bigger one is sent as its digest; a piece whose module holds another
#: value keeps its own (it is read only by a name computed at run time).
_LAX_SHIP_LIMIT = 100_000


class CannotShip(Exception):
    """A value the split needs cannot be copied to another process.

    Raised by a ``map_chunks`` backend; :func:`run` then runs the loop in
    order where the values are.
    """


class NotFromAnIteration(Exception):
    """Mixed into an error a backend raises before any iteration could run.

    An environment that could not be built, a connection that ended: no
    iteration raised it, so :func:`run` does not add its note about
    iterations that depend on earlier ones (that note once followed an
    environment-build timeout and read as its cause). ``run`` passes it
    through as it passes through every error that does not carry an
    iteration's mark (:func:`_raised_by_an_iteration`).
    """


@dataclass(frozen=True)
class Blocker:
    """One reason a loop cannot be split, and where."""

    line: int
    reason: str


@dataclass
class LoopAnalysis:
    """What the analysis concluded about one candidate loop."""

    line: int
    header: str
    accumulators: List[str] = field(default_factory=list)
    read_only: List[str] = field(default_factory=list)
    iteration_local: List[str] = field(default_factory=list)
    blockers: List[Blocker] = field(default_factory=list)

    @property
    def parallelizable(self) -> bool:
        return not self.blockers


@dataclass
class ParallelPlan:
    """The outcome of analysing a function: a split, or the reasons for none."""

    func_name: str
    loops: List[LoopAnalysis] = field(default_factory=list)
    #: Why no loop was even considered (no source, a generator, ...).
    unavailable: Optional[str] = None
    chosen: Optional[LoopAnalysis] = None
    code: Optional[types.CodeType] = None
    #: The code of each generated part under the user's function's name, and
    #: the same under its file (``_named_parts``), by that name and file: a
    #: plan is shared by functions whose code is equal, which says nothing of
    #: the file. Made once, not at every call.
    named: Dict[
        Tuple[str, str, str], Dict[str, Tuple[types.CodeType, types.CodeType]]
    ] = field(default_factory=dict, repr=False, compare=False)
    #: True when ``pre`` only unpacks arguments, so it can run in the caller.
    pre_is_cheap: bool = False
    #: True when ``post`` only replays and returns, so it can run in the caller.
    post_is_cheap: bool = False
    body_names: Tuple[str, ...] = ()
    post_names: Tuple[str, ...] = ()
    #: Names from outside the function that the loop calls methods on, which
    #: were code when the plan was made. Checked again on every run: the
    #: plan may be reused for another closure of the same source.
    assumed_code: Tuple[str, ...] = ()
    #: True when a write the split postpones could itself raise
    #: (``xs.remove(v)``, ``counts[k] += 1``). If an iteration then fails,
    #: only running in order can say which error comes first.
    postpones_what_may_raise: bool = False
    #: ``(collector, kind)`` for each postponed write that cannot raise only
    #: when the collector is a list or deque ("sequence") or a dict
    #: ("mapping"): ``out[i] = v`` on a list raises IndexError.
    conditional_writes: Tuple[Tuple[str, str], ...] = ()
    #: The parts that run the user's statements, as ``_here`` runs them.
    code_here: Optional[types.CodeType] = None
    #: Every write to a collector, in the order of the log's numbers.
    collector_writes: Tuple["_Write", ...] = ()
    #: The same, for the writes inside ``try`` or ``with``. A collector of
    #: another type there means the split is not made at all.
    guarded_writes: Tuple[Tuple[str, str], ...] = ()
    #: (line, call) of the first thing the code before the loop does to
    #: files by a relative path (``os.makedirs("results")``). On ssh and
    #: slurm that code is a job of its own, in its own directory, so the
    #: pieces would not see it: such a function runs as one job there.
    pre_changes_files: Optional[Tuple[int, str]] = None
    #: The calls the loop's body makes (``loop_calls.sites``), the names it
    #: binds (which hold nothing before it runs) and the functions and
    #: classes it defines, and the names it binds only by importing: what ``run`` classifies against the loop's
    #: variables to decide whether the overlap witness may run.
    call_sites: Tuple[Any, ...] = ()
    loop_locals: FrozenSet[str] = frozenset()
    loop_definitions: FrozenSet[str] = frozenset()
    loop_imports: Tuple[Tuple[str, Tuple[str, Optional[str]]], ...] = ()
    #: The calls the code before the loop makes, and the names it binds by
    #: importing: a setting it changes is the caller's, not the pieces'.
    before_call_sites: Tuple[Any, ...] = ()
    before_imports: Tuple[Tuple[str, Tuple[str, Optional[str]]], ...] = ()

    @property
    def parallelizable(self) -> bool:
        return self.chosen is not None

    def explain(self) -> str:
        """A plain-text account of the decision, for the person who asked."""
        lines = [f"{self.func_name}:"]
        if self.unavailable:
            lines.append(f"  not analysed: {self.unavailable}")
            return _as_written("\n".join(lines))
        if not self.loops:
            lines.append("  no loop at the top level of the function to split")
            return _as_written("\n".join(lines))
        for loop in self.loops:
            verdict = "SPLIT" if loop is self.chosen else "not split"
            if loop.parallelizable and loop is not self.chosen:
                verdict = "could be split (an earlier loop was chosen)"
            lines.append(f"  line {loop.line}: `{loop.header}` -- {verdict}")
            for blocker in loop.blockers:
                lines.append(f"      line {blocker.line}: {blocker.reason}")
            if loop.parallelizable:
                if loop.accumulators:
                    lines.append(
                        "      collected in order: " + ", ".join(loop.accumulators)
                    )
                if loop.read_only:
                    lines.append(
                        "      read-only (checked at run time): "
                        + ", ".join(loop.read_only)
                    )
                if loop.iteration_local:
                    lines.append(
                        "      private to each iteration: "
                        + ", ".join(loop.iteration_local)
                    )
        if self.chosen is not None:
            remote = "as its own job (on ssh and slurm; locally, in the caller)"
            where_pre = "in the caller" if self.pre_is_cheap else remote
            where_post = "in the caller" if self.post_is_cheap else remote
            if not _references_are_counted():
                lines.append(
                    "  runs in order if it collects anything but plain values: on "
                    "this Python (3.14 or later, or without the GIL) clustrix "
                    "cannot tell whether something else holds an object"
                )
            lines.append(f"  code before the loop runs {where_pre}")
            lines.append(f"  code after the loop runs {where_post}")
            if self.pre_changes_files is not None and not self.pre_is_cheap:
                line, call = self.pre_changes_files
                lines.append(
                    f"  on ssh and slurm the whole function runs as one job: "
                    f"line {line}, {call}, changes files by a path relative "
                    "to the job's directory, which the pieces would not share"
                )
        return _as_written("\n".join(lines))


# --------------------------------------------------------------------------
# Name bookkeeping
# --------------------------------------------------------------------------


class _Stores(ast.NodeVisitor):
    """Names bound in the *current* function scope by some statements."""

    def __init__(self) -> None:
        self.names: Set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names.add(node.id)

    def _definition(self, node: Any) -> None:
        # The name is bound here; the body is another scope.
        self.names.add(node.name)

    visit_FunctionDef = _definition
    visit_AsyncFunctionDef = _definition
    visit_ClassDef = _definition

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return

    def _comprehension(self, node: ast.AST) -> None:
        # Comprehension targets are private to it; a walrus inside one is not.
        for sub in ast.walk(node):
            if isinstance(sub, ast.NamedExpr):
                self.names.add(sub.target.id)

    visit_ListComp = _comprehension
    visit_SetComp = _comprehension
    visit_DictComp = _comprehension
    visit_GeneratorExp = _comprehension

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.names.add((alias.asname or alias.name).split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self.names.add(alias.asname or alias.name)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self.names.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self.names.add(node.rest)
        self.generic_visit(node)


def _stored(nodes: Sequence[ast.AST]) -> Set[str]:
    visitor = _Stores()
    for node in nodes:
        visitor.visit(node)
    return visitor.names


def _loaded(nodes: Sequence[ast.AST]) -> Set[str]:
    """Every name read anywhere under ``nodes``, nested scopes included."""
    return {
        sub.id
        for node in nodes
        for sub in ast.walk(node)
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
    }


def _bound_on_entry(nodes: Sequence[ast.AST]) -> Set[str]:
    """Names ``nodes`` need bound before they run: those read, and those
    deleted or augmented in place (``del big``, ``scale += 1``), which fail
    with UnboundLocalError on a name the function has not bound."""
    needed = _loaded(nodes)
    for node in nodes:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Del):
                needed.add(sub.id)
            elif isinstance(sub, ast.AugAssign) and isinstance(sub.target, ast.Name):
                needed.add(sub.target.id)
    return needed


def _occurrences(nodes: Sequence[ast.AST], name: str) -> int:
    return sum(
        1
        for node in nodes
        for sub in ast.walk(node)
        if isinstance(sub, ast.Name) and sub.id == name
    )


def _statements(body: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Every statement in ``body`` at any control-flow depth, this scope only."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, _NESTED_SCOPES):
            continue
        for name in ("body", "orelse", "finalbody"):
            yield from _statements(getattr(stmt, name, []) or [])
        for handler in getattr(stmt, "handlers", []) or []:
            yield from _statements(handler.body)
        for case in getattr(stmt, "cases", []) or []:
            yield from _statements(case.body)


def _in_scope(node: ast.AST):
    """Walk ``node`` without entering nested function, lambda or class bodies."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if isinstance(child, _NESTED_SCOPES):
                continue
            stack.append(child)


class _ReadBeforeAssigned:
    """Find names a block may read before it has assigned them.

    A name the loop body assigns is private to an iteration only if every
    read of it follows an assignment *in the same iteration*. Otherwise the
    read sees the previous iteration's value, which is a dependency between
    iterations. The check is conservative: where control flow makes the
    answer uncertain it reports the name.

    ``block`` and ``stmt`` return the names definitely assigned afterwards,
    or ``None`` when control cannot continue past that point (``continue``,
    ``break``, ``return``, ``raise``) -- such a path contributes nothing to
    what is known after an ``if`` or a ``try``.
    """

    def __init__(self, tracked: Set[str]):
        self.tracked = tracked
        self.violations: Dict[str, int] = {}

    def _read(self, node: ast.AST, assigned: Set[str]) -> None:
        if isinstance(node, _COMPREHENSIONS):
            # A comprehension's own variables are its own: ``[p[0] for p in
            # ps]`` does not read the function's ``p``. Its first iterable
            # is evaluated outside it; a walrus target in it binds in the
            # function, and is a store, not a read.
            first = node.generators[0]
            self._read(first.iter, assigned)
            inside = assigned | _stored([g.target for g in node.generators])
            for generator in node.generators:
                if generator is not first:
                    self._read(generator.iter, inside)
                for condition in generator.ifs:
                    self._read(condition, inside)
            for part in ("elt", "key", "value"):
                if hasattr(node, part):
                    self._read(getattr(node, part), inside)
            return
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id in self.tracked
            and node.id not in assigned
        ):
            self.violations.setdefault(node.id, getattr(node, "lineno", 0))
        for child in ast.iter_child_nodes(node):
            self._read(child, assigned)

    def _bind(self, target: ast.AST, assigned: Set[str]) -> Set[str]:
        # Index and attribute expressions inside a target are reads.
        for sub in ast.walk(target):
            if isinstance(sub, (ast.Subscript, ast.Attribute)):
                self._read(sub, assigned)
        return assigned | _stored([target])

    @staticmethod
    def _join(paths: Sequence[Optional[Set[str]]]) -> Optional[Set[str]]:
        """What is assigned on *every* path that carries on."""
        live = [path for path in paths if path is not None]
        return set.intersection(*live) if live else None

    def block(
        self, stmts: Sequence[ast.stmt], assigned: Set[str]
    ) -> Optional[Set[str]]:
        current: Optional[Set[str]] = assigned
        for stmt in stmts:
            if current is None:
                # Unreachable code is still checked, against the last state
                # that was known, so nothing in it goes unexamined.
                self.stmt(stmt, set(assigned))
                continue
            current = self.stmt(stmt, current)
        return current

    def stmt(self, node: ast.stmt, assigned: Set[str]) -> Optional[Set[str]]:
        if isinstance(node, (ast.Continue, ast.Break)):
            return None
        if isinstance(node, (ast.Return, ast.Raise)):
            for child in ast.iter_child_nodes(node):
                self._read(child, assigned)
            return None
        if isinstance(node, ast.Assign):
            self._read(node.value, assigned)
            for target in node.targets:
                assigned = self._bind(target, assigned)
            return assigned
        if isinstance(node, ast.AugAssign):
            self._read(node.target, assigned)
            for sub in ast.walk(node.target):
                # An augmented target is read before it is written.
                if isinstance(sub, ast.Name) and sub.id in self.tracked:
                    if sub.id not in assigned:
                        self.violations.setdefault(sub.id, node.lineno)
            self._read(node.value, assigned)
            return assigned | _stored([node.target])
        if isinstance(node, ast.AnnAssign):
            if node.value is None:
                return assigned
            self._read(node.value, assigned)
            return self._bind(node.target, assigned)
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self._read(node.iter, assigned)
            self.block(node.body, self._bind(node.target, set(assigned)))
            self.block(node.orelse, set(assigned))
            return assigned  # the loop may run zero times
        if isinstance(node, ast.While):
            self._read(node.test, assigned)
            self.block(node.body, set(assigned))
            self.block(node.orelse, set(assigned))
            return assigned
        if isinstance(node, ast.If):
            self._read(node.test, assigned)
            return self._join(
                [
                    self.block(node.body, set(assigned)),
                    self.block(node.orelse, set(assigned)),
                ]
            )
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._read(item.context_expr, assigned)
                if item.optional_vars is not None:
                    assigned = self._bind(item.optional_vars, assigned)
            return self.block(node.body, assigned)
        if isinstance(node, _TRY_STATEMENTS):
            # ast.Try and ast.TryStar have the same four fields.
            attempt: Any = node
            tried = self.block(attempt.body, set(assigned))
            paths = [None if tried is None else self.block(attempt.orelse, set(tried))]
            for handler in attempt.handlers:
                # The body may have raised before assigning anything.
                start = set(assigned)
                if handler.type is not None:
                    self._read(handler.type, assigned)
                if handler.name:
                    start.add(handler.name)
                paths.append(self.block(handler.body, start))
            joined = self._join(paths)
            # finalbody runs on every path, including one that assigned
            # nothing, so it is checked against the entry state.
            finally_ = self.block(attempt.finalbody, set(assigned))
            if joined is None or finally_ is None:
                return None
            return joined | (finally_ - assigned)
        if isinstance(node, _NESTED_SCOPES):
            # The nested body runs later, but nothing says when: require
            # whatever it reads to be assigned already.
            self._read(node, assigned)
            return assigned | {node.name}
        if isinstance(node, ast.Delete):
            for target in node.targets:
                self._read(target, assigned)
                # Deleting a name needs it to be bound, as reading it does.
                if isinstance(target, ast.Name) and target.id in self.tracked:
                    if target.id not in assigned:
                        self.violations.setdefault(target.id, node.lineno)
            return assigned - _stored(node.targets)
        if isinstance(node, ast.Match):
            self._read(node.subject, assigned)
            for case in node.cases:
                start = assigned | _stored([case.pattern])
                if case.guard is not None:
                    self._read(case.guard, start)
                self.block(case.body, start)
            return assigned  # no case may match
        # Expr, Assert, Import, Pass, Global, ...
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._read(child, assigned)
        return assigned | _stored([node])


# --------------------------------------------------------------------------
# Accumulator sites
# --------------------------------------------------------------------------


class _NotASite(Exception):
    """The statement is not a recordable write."""


@dataclass
class _Site:
    """One statement that writes to an accumulator.

    ``payloads`` are the expressions the body evaluates and logs;
    ``replay`` is the original statement with each of them replaced by a
    reference into the logged record, for ``post`` to execute.
    """

    stmt: ast.stmt
    root: str
    payloads: List[ast.expr]
    replay: ast.stmt
    #: Inside ``try`` or ``with``: made later only if the collector is of a
    #: kind the write cannot raise on (:func:`_conditional_kind`).
    guarded: bool = False
    #: A method call handed an object the loop reads again elsewhere: made
    #: later only if the collector is of this kind, "container" or
    #: "logger", whose methods leave their arguments as they were
    #: (:func:`_passes_what_is_read`, ``_CONTAINER_METHODS``).
    leaves_arguments: Optional[str] = None
    #: Any other method call handed an object the loop reads again: the
    #: piece checks, as it logs it, that what the call was handed is
    #: immutable (``__cx_note_handed``), and the loop runs in order if not.
    handed_must_be_immutable: bool = False


def _slice_as_expression(node: ast.expr) -> ast.expr:
    """Turn subscript syntax into a value that can be logged: ``a:b`` → slice."""
    if isinstance(node, ast.Slice):
        none = ast.Constant(value=None)
        return ast.Call(
            func=ast.Name(id="slice", ctx=ast.Load()),
            args=[node.lower or none, node.upper or none, node.step or none],
            keywords=[],
        )
    if isinstance(node, ast.Tuple):
        return ast.Tuple(
            elts=[_slice_as_expression(element) for element in node.elts],
            ctx=ast.Load(),
        )
    return node


def _site_for(stmt: ast.stmt) -> _Site:
    """Describe ``stmt`` as a recordable write, or raise :class:`_NotASite`."""
    payloads: List[ast.expr] = []

    def slot(expression: ast.expr) -> ast.expr:
        payloads.append(expression)
        return ast.Subscript(
            value=ast.Name(id=f"{_P}op", ctx=ast.Load()),
            slice=ast.Constant(value=len(payloads)),
            ctx=ast.Load(),
        )

    def chain(node: ast.expr, ctx: ast.expr_context) -> Tuple[str, ast.expr]:
        """Rebuild ``root[.attr|[index]]...`` with indexes taken from the log."""
        if isinstance(node, ast.Name):
            return node.id, ast.Name(id=node.id, ctx=ctx)
        if isinstance(node, ast.Attribute):
            root, value = chain(node.value, ast.Load())
            return root, ast.Attribute(value=value, attr=node.attr, ctx=ctx)
        if isinstance(node, ast.Subscript):
            root, value = chain(node.value, ast.Load())
            index = slot(_slice_as_expression(node.slice))
            return root, ast.Subscript(value=value, slice=index, ctx=ctx)
        raise _NotASite

    replay: ast.stmt
    expected_root_mentions = 1

    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if not isinstance(call.func, ast.Attribute):
            raise _NotASite
        root, receiver = chain(call.func.value, ast.Load())
        positional = slot(ast.Tuple(elts=list(call.args), ctx=ast.Load()))
        keyword = slot(
            ast.Dict(
                keys=[
                    None if kw.arg is None else ast.Constant(value=kw.arg)
                    for kw in call.keywords
                ],
                values=[kw.value for kw in call.keywords],
            )
        )
        replay = ast.Expr(
            value=ast.Call(
                func=ast.Attribute(value=receiver, attr=call.func.attr, ctx=ast.Load()),
                args=[ast.Starred(value=positional, ctx=ast.Load())],
                keywords=[ast.keyword(arg=None, value=keyword)],
            )
        )
    elif isinstance(stmt, ast.AugAssign):
        root, target = chain(stmt.target, ast.Store())
        # bandit B101: invariant of chain(); not a check on input.
        assert isinstance(
            target, (ast.Name, ast.Attribute, ast.Subscript)
        )  # nosec B101
        replay = ast.AugAssign(target=target, op=stmt.op, value=slot(stmt.value))
    elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target_node = stmt.targets[0]
        if isinstance(target_node, (ast.Subscript, ast.Attribute)):
            # Python evaluates the right-hand side before any part of the
            # target, and the record's fields are evaluated in slot order:
            # ``out[row.pop()] = row.pop()`` pops the value first.
            value = slot(stmt.value)
            root, target = chain(target_node, ast.Store())
            replay = ast.Assign(targets=[target], value=value)
        elif isinstance(target_node, ast.Name) and isinstance(stmt.value, ast.BinOp):
            # acc = acc + value   or   acc = value + acc
            root = target_node.id
            left, right = stmt.value.left, stmt.value.right

            def is_root(node: ast.expr) -> bool:
                return isinstance(node, ast.Name) and node.id == root

            current: ast.expr = ast.Name(id=root, ctx=ast.Load())
            if is_root(left) and not is_root(right):
                combined = ast.BinOp(left=current, op=stmt.value.op, right=slot(right))
            elif is_root(right) and not is_root(left):
                combined = ast.BinOp(left=slot(left), op=stmt.value.op, right=current)
            else:
                raise _NotASite
            replay = ast.Assign(
                targets=[ast.Name(id=root, ctx=ast.Store())], value=combined
            )
            expected_root_mentions = 2
        else:
            raise _NotASite
    else:
        raise _NotASite

    # The accumulator may appear only as the thing written to. If it also
    # appears in what is written, the write depends on earlier iterations.
    if _occurrences([stmt], root) != expected_root_mentions:
        raise _NotASite
    # The write's own line, for a warning or an error it raises.
    ast.copy_location(replay, stmt)
    ast.fix_missing_locations(replay)
    return _Site(stmt=stmt, root=root, payloads=payloads, replay=replay)


def _mutation_root(stmt: ast.stmt) -> Optional[str]:
    """The name ``stmt`` modifies in place, if it has that shape at all."""

    def root_of(node: ast.expr) -> Optional[str]:
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        return node.id if isinstance(node, ast.Name) else None

    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        if isinstance(stmt.value.func, ast.Attribute):
            return root_of(stmt.value.func.value)
        return None
    if isinstance(stmt, ast.AugAssign):
        if isinstance(stmt.target, (ast.Subscript, ast.Attribute)):
            return root_of(stmt.target)
        return None
    if isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            if isinstance(target, (ast.Subscript, ast.Attribute)):
                return root_of(target)
    return None


#: The methods of the built-in containers that change them. Read from
#: source, only these count as a change made by calling a method: any other
#: method may or may not change its object, which the run-time checks see
#: (the value's pickle and its state are compared around each piece, and a
#: value whose pickle does not keep its state is refused before dividing).
_MUTATING_METHODS = frozenset(
    (
        "append extend insert pop remove clear update setdefault add discard "
        "sort reverse popitem appendleft popleft extendleft rotate "
        "difference_update intersection_update symmetric_difference_update "
        "__setitem__ __delitem__ __iadd__"
    ).split()
)


def _chain_root(node: ast.AST) -> Optional[str]:
    """``o`` for ``o``, ``o.a``, ``o[k].b``: the name an expression reaches
    through attributes and items only (not through a call)."""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _aliases(statements: Sequence[ast.stmt], roots: Set[str]) -> Dict[str, str]:
    """Names in ``statements`` bound to (part of) one of ``roots``: ``p =
    o``, ``p = o.layer``, ``for p in o.params``, ``with o as p`` -- each to
    the root it reaches."""
    found: Dict[str, str] = {name: name for name in roots}
    pairs: List[Tuple[ast.AST, ast.AST]] = []
    for stmt in _statements(statements):
        if isinstance(stmt, ast.Assign):
            pairs.extend((target, stmt.value) for target in stmt.targets)
        elif isinstance(stmt, (ast.AnnAssign, ast.NamedExpr)) and stmt.value:
            pairs.append((stmt.target, stmt.value))
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            pairs.append((stmt.target, stmt.iter))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            pairs.extend(
                (item.optional_vars, item.context_expr)
                for item in stmt.items
                if item.optional_vars is not None
            )
    changed = True
    while changed:
        changed = False
        for target, value in pairs:
            values: List[ast.AST] = [value]
            if isinstance(value, (ast.Tuple, ast.List)):
                values = list(value.elts)
            for part in values:
                root = _chain_root(part)
                if root not in found:
                    continue
                for node in ast.walk(target):
                    if isinstance(node, ast.Name) and node.id not in found:
                        found[node.id] = found[root]
                        changed = True
    return found


def _changes_through(
    statements: Sequence[ast.stmt],
    aliases: Dict[str, str],
    statement_level_seen: bool = False,
    any_method_statement: bool = True,
) -> Dict[str, int]:
    """{root: first line} for every change ``statements`` may make to an
    object reached from one of ``aliases``: an attribute or item stored,
    deleted or augmented (``o.n += 1``, ``vars(o)[k] = v``),
    ``setattr``/``delattr`` on it, passed as ``out=`` (``np.add(a, 1,
    out=a)``), or one of the built-in containers'
    mutating methods (``_MUTATING_METHODS``) called on it anywhere in an
    expression (``x = o.pop()``, ``p = o; p.append(v)``), or any method
    called as a statement of its own, its result discarded (``o.step()``,
    ``p = o; p.zero_grad()``): called for what it does to its object.

    With ``statement_level_seen`` (the loop body, which ``_analyse_loop``
    has read already), a change written as its own statement directly on
    one of the roots (``out.append(v)``, ``acc[k] = v``, ``total += v``) is
    left to that analysis; only what it does not see is reported -- a
    change inside an expression, or through a name bound to a root.

    Without ``any_method_statement``, a method called as a statement of its
    own counts only when it is one of ``_MUTATING_METHODS``."""
    changes: Dict[str, int] = {}

    def note(node: Optional[ast.AST], line: int, top: bool = False) -> None:
        if node is None:
            return
        if isinstance(node, ast.Call) and _dotted(node.func) == "vars" and node.args:
            node = node.args[0]
        root = _chain_root(node)
        if root is None or root not in aliases:
            return
        if statement_level_seen and top and aliases[root] == root:
            return
        changes.setdefault(aliases[root], line)

    for stmt in _statements(statements):
        if isinstance(stmt, _NESTED_SCOPES):
            continue
        targets: List[ast.AST] = []
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        elif isinstance(stmt, (ast.AugAssign, ast.AnnAssign)):
            targets = [stmt.target]
        elif isinstance(stmt, ast.Delete):
            targets = list(stmt.targets)
        for target in targets:
            for node in ast.walk(target):
                if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(
                    node.ctx, (ast.Store, ast.Del)
                ):
                    note(node.value, stmt.lineno, top=True)
        for node in ast.walk(stmt) if not isinstance(stmt, _COMPOUND) else _head(stmt):
            if not isinstance(node, ast.Call):
                continue
            name = _dotted(node.func)
            for keyword in node.keywords:
                # ``np.add(a, 1, out=a)``: written into ``a``.
                if keyword.arg == "out":
                    note(keyword.value, node.lineno)
            if name in ("setattr", "delattr") and node.args:
                note(node.args[0], node.lineno)
            elif isinstance(node.func, ast.Attribute):
                top = isinstance(stmt, ast.Expr) and stmt.value is node
                if node.func.attr in _MUTATING_METHODS or (
                    top and any_method_statement
                ):
                    note(node.func.value, node.lineno, top=top)
    return changes


def _item_names(loop: ast.For) -> Tuple[Dict[str, str], Dict[str, int]]:
    """The names that hold the item the loop was handed, or a part of it
    (the loop's own variables, and ``r = rec``, ``row = rec["row"]`` as
    plain assignments -- not ``_aliases``, for which ``out[k] = (rec, v)``
    binds ``out`` too), each to the loop variable it reaches; and the first
    line at which the body rebinds each name to something else as a
    statement of its own (``rec = dict(rec)``), after which it holds the
    iteration's own object."""
    aliases = {name: name for name in _stored([loop.target])}
    changed = bool(aliases)
    while changed:
        changed = False
        for stmt in _statements(loop.body):
            if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or stmt.value is None:
                continue
            root = _chain_root(stmt.value)
            if root not in aliases:
                continue
            for target in (
                stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            ):
                if isinstance(target, ast.Name) and target.id not in aliases:
                    aliases[target.id] = aliases[root]
                    changed = True
    rebound: Dict[str, int] = {}
    for stmt in loop.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            for target in (
                stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            ):
                if (
                    isinstance(target, ast.Name)
                    and _chain_root(stmt.value) != target.id
                ):
                    rebound.setdefault(target.id, stmt.lineno)
    return aliases, rebound


def _item_change_blocker(name: str, line: int, how: str) -> Blocker:
    return Blocker(
        line,
        f"the loop changes {name}, an item of what it runs over{how}, which is "
        "the caller's object; a piece would change its own copy (rebind it "
        f"first, {name} = copy.copy({name}), to change a copy of its own)",
    )


def _item_change_blockers(loop: ast.For) -> List[Blocker]:
    """A write the loop body makes into the item it was handed (``rec["k"]
    = v``, ``row.x += 1``, ``del item[0]``, ``item.append(v)``, through a
    name bound to it too). The item is the caller's object; a piece changes
    its own copy, so the caller's would not be changed. Found after the
    pieces ran, that ran everything they do a second time. A name the body
    rebinds first (``rec = dict(rec)``) holds the iteration's own object.
    (A project function the item is passed to that changes it:
    ``_helper_blockers``.)"""
    aliases, rebound = _item_names(loop)
    changes = _changes_through(loop.body, aliases, any_method_statement=False)
    for name, line in sorted(changes.items(), key=lambda pair: pair[1]):
        if name in rebound and rebound[name] < line:
            continue
        return [_item_change_blocker(name, line, "")]
    return []


def _head(stmt: ast.stmt):
    """The expressions a compound statement evaluates itself (a ``for``'s
    iterable, an ``if``'s test, a ``with``'s items), not its body, which
    ``_statements`` visits on its own."""
    for name in ("test", "iter", "subject"):
        part = getattr(stmt, name, None)
        if part is not None:
            yield from _in_scope(part)
    for item in getattr(stmt, "items", []) or []:
        yield from _in_scope(item)


_COMPOUND = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    *((ast.Match,) if hasattr(ast, "Match") else ()),
    *((ast.TryStar,) if hasattr(ast, "TryStar") else ()),
)


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------


def _dotted(node: ast.expr) -> Optional[str]:
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _global_rng_calls(body: Sequence[ast.stmt]) -> List[Tuple[int, int, str, str]]:
    """Calls into a process-wide random generator, in source order."""
    calls = []
    for stmt in body:
        for node in _in_scope(stmt):
            if isinstance(node, ast.Call):
                name = _dotted(node.func)
                if name is None or "." not in name:
                    continue
                module, _, attribute = name.rpartition(".")
                if module in _GLOBAL_RNG_MODULES:
                    if attribute not in _RNG_CONSTRUCTORS:
                        calls.append((node.lineno, node.col_offset, name, attribute))
                elif module in _TORCH_RNG_MODULES and attribute in _TORCH_RNG_CALLS:
                    if not any(kw.arg == "generator" for kw in node.keywords):
                        calls.append((node.lineno, node.col_offset, name, attribute))
    return sorted(calls)


def _global_rng_blockers(body: Sequence[ast.stmt]) -> List[Blocker]:
    """Any direct use of a process-wide random generator, seeding included.

    Seeding at the top of each iteration does make the draws that follow
    depend on the iteration alone, but the generator is still one object
    shared by the whole process: what it holds after the loop -- which the
    code after the loop, and the caller, can draw from -- is the state the
    *last* iteration left, and a split leaves it untouched instead.
    """
    calls = _global_rng_calls(body)
    if not calls:
        return []
    line, _, name, _ = calls[0]
    return [Blocker(line, f"{name}() {_shared_generator_advice(name)}")]


_APPEND_MODE = re.compile(r"^[rwxbt+]*a[rwxbt+]*$")


def _appending_blockers(body: Sequence[ast.stmt]) -> List[Blocker]:
    """A file opened for appending in the loop (``open(p, "a")``,
    ``path.open("a")``, ``df.to_csv(p, mode="a")``). Divided, every piece
    appends to it at once, so its lines come in the order the pieces ran,
    which no check reads: found by the corpus, a CSV log whose rows came
    back out of order."""
    for stmt in body:
        for node in _in_scope(stmt):
            if not isinstance(node, ast.Call):
                continue
            modes = [k.value for k in node.keywords if k.arg == "mode"]
            name = _dotted(node.func) or ""
            if name.split(".")[-1] == "open":
                position = 0 if isinstance(node.func, ast.Attribute) else 1
                if name in ("io.open", "codecs.open", "gzip.open", "bz2.open"):
                    position = 1
                if len(node.args) > position:
                    modes.append(node.args[position])
            for mode in modes:
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
                    if _APPEND_MODE.match(mode.value):
                        return [
                            Blocker(
                                node.lineno,
                                f"{ast.unparse(node.func)}(...) opens a file for "
                                "appending; divided, the pieces would append "
                                "to it in the order they ran, not the loop's",
                            )
                        ]
    return []


def _frame_blockers(body: Sequence[ast.stmt]) -> List[Blocker]:
    """A call in the loop body that reads the call stack or an object by its
    address (:data:`_FRAME_READERS`), or passes ``stacklevel=`` other than 1.
    Divided, the frames above an iteration are a worker's (a piece got
    KeyError reading ``sys._getframe(1).f_locals["acc"]``; a warning with
    ``stacklevel=2`` was matched against another module's filter), and an
    address names an object of the caller's process (a worker crashed)."""
    readers = {
        f"{module}.{name}" for module, names in _FRAME_READERS.items() for name in names
    }
    for stmt in body:
        for node in _in_scope(stmt):
            if not isinstance(node, ast.Call):
                continue
            called = _dotted(node.func) or ""
            if called in readers or called.endswith(".from_address"):
                return [
                    Blocker(
                        node.lineno,
                        f"{called}() reads the call stack or memory by "
                        "address; in a piece those are a worker's, not this "
                        "call's",
                    )
                ]
            for keyword in node.keywords:
                if keyword.arg == "stacklevel" and not (
                    isinstance(keyword.value, ast.Constant) and keyword.value.value == 1
                ):
                    return [
                        Blocker(
                            node.lineno,
                            f"{ast.unparse(node.func)}(stacklevel=...) names a "
                            "frame above the loop body; in a piece that frame "
                            "is a worker's, not this call's",
                        )
                    ]
    return []


def _shared_generator_advice(name: str) -> str:
    """Why a call into a process-wide generator blocks a split, and what to
    write instead -- for torch, a ``torch.Generator``, not NumPy's."""
    if name.split(".")[0] == "torch":
        instead = (
            "create one per iteration and pass it as generator=, e.g. "
            "g = torch.Generator().manual_seed(seed + i); "
            "torch.rand(3, generator=g)"
        )
    else:
        instead = (
            "create one per iteration instead, e.g. "
            "rng = np.random.default_rng(seed + i)"
        )
    return (
        "uses a random generator shared by the whole process, so what it "
        "returns and what it leaves behind depend on the order of the "
        f"iterations; {instead}"
    )


#: How many calls deep the functions a loop calls are read (``_helper``).
_HELPER_DEPTH = 4


@dataclass
class _HelperFacts:
    """What reading a function the loop calls showed."""

    #: Its parameters (positional ones in order) and the line of the first
    #: statement that changes each one in place.
    positional: List[str]
    changes: Dict[str, int]
    #: The first call into a process-wide generator it makes, directly or
    #: through a function it calls: (where, the call as written).
    rng: Optional[Tuple[str, str]] = None
    #: Where it, or a function it calls, reaches a global by a computed
    #: name (``globals()[name]``, ``getattr(module, name)``).
    dynamic: Optional[str] = None
    #: Where it, or a function it calls, changes a module global: (where,
    #: the global's name).
    global_change: Optional[Tuple[str, str]] = None


#: Calls that create, change or remove files, or change directory, by a
#: path that may be relative to the working directory.
_FILESYSTEM_CALLS = frozenset(
    {
        "os.makedirs",
        "os.mkdir",
        "os.chdir",
        "os.symlink",
        "os.rename",
        "os.replace",
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "shutil.copy",
        "shutil.copy2",
        "shutil.copyfile",
        "shutil.copytree",
        "shutil.move",
        "shutil.rmtree",
        "np.save",
        "np.savez",
        "np.savetxt",
        "numpy.save",
        "numpy.savez",
        "numpy.savetxt",
    }
)
#: Methods that do the same on whatever they are called on (a Path, a
#: DataFrame, a figure).
_FILESYSTEM_METHODS = frozenset(
    {
        "mkdir",
        "touch",
        "write_text",
        "write_bytes",
        "to_csv",
        "to_parquet",
        "to_pickle",
        "savefig",
        "symlink_to",
        "unlink",
    }
)


def _is_absolute_path_literal(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(("/", "~"))
    )


#: Names through which code reaches a global it does not write down. The
#: run-time search (``__cx_generators``) reads them off compiled code, so
#: ``getattr`` is there whatever its arguments; read from source, a
#: ``getattr`` whose name is a string literal is not a lookup by a computed
#: name.
_DYNAMIC_LOOKUPS = frozenset(
    ("globals", "vars", "getattr", "__dict__", "eval", "exec", "__import__")
)


def _global_changes(
    node: ast.FunctionDef, func: Any = None
) -> Optional[Tuple[int, str, str]]:
    """The first change ``node``'s source shows to a module global or to a
    variable of an enclosing function: one it declares ``global`` or
    ``nonlocal`` and assigns, or a name it never binds whose attribute or
    item it stores, deletes or augments (``STATE["n"] += 1``), on which it
    calls a built-in container's mutating method (``CACHE.append(v)``), or
    that it passes to ``next`` (``next(COUNTER)``): (line, name, what it
    is). A name that ``func`` finds to be a module (``np.add(...)``) is
    not data."""
    closed = set(getattr(getattr(func, "__code__", None), "co_freevars", ()))
    space = getattr(func, "__globals__", {})
    local = set(_parameter_names(node.args)) | _stored(node.body)
    declared: Set[str] = set()
    for stmt in _statements(node.body):
        if isinstance(stmt, (ast.Global, ast.Nonlocal)):
            declared.update(stmt.names)
            if isinstance(stmt, ast.Nonlocal):
                closed.update(stmt.names)
    local -= declared
    found: List[Tuple[int, str]] = []
    for stmt in node.body:
        for child in _in_scope(stmt):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                if child.id in declared:
                    found.append((child.lineno, child.id))
            elif isinstance(child, (ast.Attribute, ast.Subscript)) and isinstance(
                child.ctx, (ast.Store, ast.Del)
            ):
                root = _chain_root(child.value)
                if root is not None and root not in local:
                    found.append((child.lineno, root))
            elif isinstance(child, ast.Call):
                if (
                    isinstance(child.func, ast.Attribute)
                    and child.func.attr in _MUTATING_METHODS
                ):
                    root = _chain_root(child.func.value)
                    if root is not None and root not in local:
                        found.append((child.lineno, root))
                elif _dotted(child.func) == "next" and child.args:
                    root = _chain_root(child.args[0])
                    if root is not None and root not in local:
                        found.append((child.lineno, root))
            elif isinstance(child, ast.AugAssign) and isinstance(
                child.target, ast.Name
            ):
                if child.target.id in declared:
                    found.append((child.lineno, child.target.id))
    builtin_names = set(dir(builtins))
    found = [
        (line, name)
        for line, name in found
        if name not in builtin_names
        and not (name not in closed and isinstance(space.get(name), types.ModuleType))
    ]
    if not found:
        return None
    line, name = min(found)
    if name in closed:
        enclosing = getattr(func, "__qualname__", "").rsplit(".<locals>.", 1)[0]
        return (
            line,
            name,
            f"the variable {name} of {enclosing or 'its enclosing function'}",
        )
    return line, name, f"the module global {name}"


def _dynamic_lookups(statements: Sequence[ast.stmt]) -> List[int]:
    """Lines where ``statements`` reach a value by a name computed at run
    time: ``globals()[...]``, ``vars(m)``, ``m.__dict__``, ``eval``,
    ``exec``, ``__import__``, ``getattr(m, name)`` with ``name`` not a
    literal."""
    lines = []
    for stmt in statements:
        for node in _in_scope(stmt):
            if isinstance(node, ast.Call) and _dotted(node.func) == "getattr":
                if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                    lines.append(node.lineno)
            elif isinstance(node, ast.Name) and node.id in _DYNAMIC_LOOKUPS - {
                "getattr"
            }:
                lines.append(node.lineno)
            elif isinstance(node, ast.Attribute) and node.attr == "__dict__":
                lines.append(node.lineno)
    return sorted(lines)


def _changes_files(statements: Sequence[ast.AST]) -> Optional[Tuple[int, str]]:
    """The first call in ``statements`` that may create, change or remove a
    file relative to the working directory: (line, the function called).
    Only the function is named, never its arguments: a literal there may
    be anything, a secret included, and this text is logged.

    On ssh and slurm the code before a divided loop runs as a job of its
    own, in its own directory, and each piece in another: ``os.makedirs(
    "results")`` there is not seen by the pieces, which then fail with
    FileNotFoundError. A path written as an absolute literal is shared and
    not reported."""
    for stmt in statements:
        for node in _in_scope(stmt):
            if not isinstance(node, ast.Call):
                continue
            name = _dotted(node.func)
            first = node.args[0] if node.args else None
            writes = name in _FILESYSTEM_CALLS or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _FILESYSTEM_METHODS
            )
            if name == "open":
                mode = node.args[1] if len(node.args) > 1 else None
                for keyword in node.keywords:
                    if keyword.arg == "mode":
                        mode = keyword.value
                writes = (
                    isinstance(mode, ast.Constant)
                    and isinstance(mode.value, str)
                    and bool(set(mode.value) & set("wax+"))
                ) or (mode is not None and not isinstance(mode, ast.Constant))
            receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
            if isinstance(receiver, ast.Call) and receiver.args:
                first = first if first is not None else receiver.args[0]
            if writes and not (first is not None and _is_absolute_path_literal(first)):
                return node.lineno, _callee_name(node.func) + "()"
    return None


def _callee_name(func: ast.expr) -> str:
    """``os.makedirs``, ``fh.write``, ``(...).mkdir``: the dotted name of
    what is called, with any expression it is called on (which may hold
    literals) left out."""
    dotted = _dotted(func)
    if dotted is not None:
        return dotted
    if isinstance(func, ast.Attribute):
        return f"(...).{func.attr}"
    return "(...)"


def _callee(scope: Callable, node: ast.Call) -> Any:
    """The function ``node`` calls, looked up in ``scope``, if it is a plain
    name or ``module.name``."""
    target = node.func
    if isinstance(target, ast.Name):
        found, value = _resolve(scope, target.id)
        return value if found else None
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        found, value = _resolve(scope, target.value.id)
        if found and isinstance(value, types.ModuleType):
            return vars(value).get(target.attr)
    return None


def _helper(
    func: Any, depth: int = _HELPER_DEPTH, reading: Optional[Set[Any]] = None
) -> Optional[_HelperFacts]:
    """What ``func`` does to its arguments and to the shared generators, read
    from its source -- or None for anything that is not a project function
    with source (an installed library's code is left to the run-time
    checks)."""
    from .utils import _travels_by_value

    reading = set() if reading is None else reading
    if (
        depth <= 0
        or not inspect.isfunction(func)
        or func.__code__ in reading
        or not _travels_by_value(func)
    ):
        return None
    try:
        node = _function_source(func)
    except Exception:
        return None
    reading = reading | {func.__code__}
    arguments = node.args
    positional = [a.arg for a in [*arguments.posonlyargs, *arguments.args]]
    parameters = set(_parameter_names(arguments))
    facts = _HelperFacts(positional=positional, changes={})
    where = f"{func.__qualname__}, line"
    # A parameter the helper rebinds is still the caller's object until it
    # does, so it is not excused: when unsure, it counts as changed.
    aliases = _aliases(node.body, parameters)
    facts.changes.update(_changes_through(node.body, aliases))
    dynamic = _dynamic_lookups(node.body)
    if dynamic:
        facts.dynamic = f"{where} {dynamic[0]}"
    changed = _global_changes(node, func)
    if changed is not None:
        facts.global_change = (f"{where} {changed[0]}", changed[2])
    calls = _global_rng_calls(node.body)
    if calls:
        facts.rng = (f"{where} {calls[0][0]}", calls[0][2])
    for stmt in node.body:
        for call in _in_scope(stmt):
            if not isinstance(call, ast.Call):
                continue
            inner = _helper(_callee(func, call), depth - 1, reading)
            if inner is None:
                continue
            if facts.rng is None and inner.rng is not None:
                facts.rng = inner.rng
            if facts.dynamic is None and inner.dynamic is not None:
                facts.dynamic = inner.dynamic
            if facts.global_change is None and inner.global_change is not None:
                facts.global_change = inner.global_change
            for parameter, value in _arguments_of(call, inner):
                root = _chain_root(value)
                if root is not None and root in aliases:
                    facts.changes.setdefault(aliases[root], call.lineno)
    return facts


def _arguments_of(call: ast.Call, facts: _HelperFacts) -> List[Tuple[str, ast.expr]]:
    """(parameter, argument) for each argument of ``call`` that goes to a
    parameter the called function changes."""
    pairs = []
    for position, value in enumerate(call.args):
        if isinstance(value, ast.Starred):
            break
        if position < len(facts.positional):
            pairs.append((facts.positional[position], value))
    pairs.extend((kw.arg, kw.value) for kw in call.keywords if kw.arg is not None)
    return [(p, v) for p, v in pairs if p in facts.changes]


def _helper_blockers(func: Callable, loop: ast.For, outer: Set[str]) -> List[Blocker]:
    """What the project functions the loop body calls show, read from their
    source: an argument they change in place, which would make a value the
    body only seems to read carry from one iteration to the next
    (``train_epoch(model, opt, X, y)`` calling ``opt.step()``), and a call
    into a process-wide generator (``torch.manual_seed`` in a helper), which
    otherwise is found only after every piece has run."""
    private = _stored(loop.body) | _stored([loop.target])
    items, rebound = _item_names(loop)
    blockers: List[Blocker] = []
    # In the body itself: ``out.append(opt.step())``, ``p = opt;
    # p.step()`` -- a change the statement-level analysis does not see.
    shared = outer - private
    for name, line in _changes_through(
        loop.body, _aliases(loop.body, shared), statement_level_seen=True
    ).items():
        blockers.append(
            Blocker(
                line,
                f"the loop changes {name} (a method called on it, or on a name "
                "bound to it, inside an expression), so an iteration can see "
                "what an earlier one did",
            )
        )
    for stmt in loop.body:
        for call in _in_scope(stmt):
            if not isinstance(call, ast.Call):
                continue
            facts = _helper(_callee(func, call))
            if facts is None:
                continue
            called = ast.unparse(call.func)
            if facts.rng is not None:
                where, name = facts.rng
                blockers.append(
                    Blocker(
                        call.lineno,
                        f"{called}() calls {name}() ({where}), which "
                        + _shared_generator_advice(name),
                    )
                )
            if facts.global_change is not None:
                where, changed = facts.global_change
                blockers.append(
                    Blocker(
                        call.lineno,
                        f"{called}() changes {changed} ({where}), which "
                        "every iteration shares; a piece would change its "
                        "own copy",
                    )
                )
            if facts.dynamic is not None:
                blockers.append(
                    Blocker(
                        call.lineno,
                        f"{called}() looks a global up by a computed name "
                        f"({facts.dynamic}), so which values the loop reads "
                        "cannot be known before it runs",
                    )
                )
            for parameter, value in _arguments_of(call, facts):
                root = _chain_root(value)
                item = items.get(root) if root is not None else None
                if item is not None and not (
                    item in rebound and rebound[item] < call.lineno
                ):
                    blockers.append(
                        _item_change_blocker(
                            item,
                            call.lineno,
                            f" (passed to {called}, which changes it: "
                            f"{parameter}, line {facts.changes[parameter]})",
                        )
                    )
                    continue
                if root is not None and root not in private:
                    value = ast.Name(id=root)
                if isinstance(value, ast.Name) and value.id not in private:
                    blockers.append(
                        Blocker(
                            call.lineno,
                            f"{value.id} is passed to {called}, which changes "
                            f"it ({parameter}, line {facts.changes[parameter]}), "
                            "so an iteration can see what an earlier one did",
                        )
                    )
    return sorted(blockers, key=lambda blocker: blocker.line)


def _parameter_names(arguments: ast.arguments) -> List[str]:
    return [
        argument.arg
        for argument in [
            *arguments.posonlyargs,
            *arguments.args,
            *([arguments.vararg] if arguments.vararg else []),
            *arguments.kwonlyargs,
            *([arguments.kwarg] if arguments.kwarg else []),
        ]
    ]


def _free_reads(scope: ast.AST) -> Set[str]:
    """Names a nested function, lambda or class reads from the scope around it.

    Those are the variables it *closes over*: it sees their current value
    whenever it is called, not the value they had when it was defined.
    """
    own: Set[str] = set()
    if isinstance(scope, ast.Lambda):
        own.update(_parameter_names(scope.args))
        roots: List[ast.AST] = [scope.body]
    elif isinstance(scope, ast.ClassDef):
        # A class body's own names do not hide anything from its methods.
        roots = list(scope.body)
    else:
        # bandit B101: invariant: the scope is a function here; not a check on input.
        assert isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))  # nosec B101
        own.update(_parameter_names(scope.args))
        own.update(_stored(scope.body))
        roots = list(scope.body)
    reads: Set[str] = set()
    stack = roots
    while stack:
        node = stack.pop()
        if isinstance(node, _NESTED_SCOPES):
            reads |= _free_reads(node)
            continue
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                reads.add(node.id)
            elif not isinstance(scope, ast.ClassDef):
                own.add(node.id)  # a comprehension's variable
        stack.extend(ast.iter_child_nodes(node))
    return reads - own


def _nested_scopes(nodes: Sequence[ast.AST]) -> List[ast.AST]:
    """The outermost functions, lambdas and classes defined under ``nodes``."""
    found: List[ast.AST] = []
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, _NESTED_SCOPES):
            found.append(node)
            continue
        stack.extend(ast.iter_child_nodes(node))
    return found


#: Method names that cannot raise on an exact list or deque, whatever they
#: are given (``__cx_kinds`` checks the type). Inside ``try`` or ``with``
#: only these, and ``acc[k] = v`` on a dict, are recorded for later:
#: ``counts[k] += 1`` under ``except KeyError``, ``seen.remove(x)`` under
#: ``contextlib.suppress``, ``out[i] = i`` on a list under ``except
#: IndexError`` and ``seen.add(row)`` with an unhashable row all rely on
#: raising *there*. ``extend``, ``add``, ``update`` and ``insert`` do raise,
#: for an argument of the wrong kind.
_APPENDING_METHODS = frozenset({"append", "appendleft"})


def _conditional_kind(stmt: ast.stmt) -> Optional[str]:
    """The kind of collector on which ``stmt`` cannot raise, if any.

    "sequence" for ``acc.append(v)``, "mapping" for ``acc[k] = v`` with the
    key hashed when the write is logged. Any other write can raise whatever
    it is applied to.
    """
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        function = stmt.value.func
        if (
            isinstance(function, ast.Attribute)
            and function.attr in _APPENDING_METHODS
            and isinstance(function.value, ast.Name)
            and len(stmt.value.args) == 1
            and not stmt.value.keywords
            and not isinstance(stmt.value.args[0], ast.Starred)
        ):
            return "sequence"
        return None
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target = stmt.targets[0]
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and not isinstance(target.slice, ast.Slice)
        ):
            return "mapping"
    return None


def _guarded_statements(body: Sequence[ast.stmt]) -> Dict[int, str]:
    """Statements of ``body`` nested in ``try`` ("try") or only ``with``
    ("with"), by ``id``."""
    found: Dict[int, str] = {}

    def visit(stmts: Sequence[ast.stmt], guard: Optional[str]) -> None:
        for stmt in stmts:
            if guard is not None:
                found[id(stmt)] = guard
            if isinstance(stmt, _NESTED_SCOPES):
                continue
            inner = guard
            if isinstance(stmt, _TRY_STATEMENTS):
                inner = "try"
            elif isinstance(stmt, (ast.With, ast.AsyncWith)) and guard is None:
                inner = "with"
            for name in ("body", "orelse", "finalbody"):
                visit(getattr(stmt, name, []) or [], inner)
            for handler in getattr(stmt, "handlers", []) or []:
                visit(handler.body, inner)
            for case in getattr(stmt, "cases", []) or []:
                visit(case.body, inner)

    visit(body, None)
    return found


#: Methods known to leave what they are handed as it was, by the kind of
#: collector they are called on: the public methods of the built-in
#: containers (``out.append(row)`` leaves ``row`` as it was) and a logger's
#: logging methods. Postponing one cannot change what the iteration reads
#: after it; ``__cx_kinds`` checks the collector's type before any chunk
#: runs. (A logger formats its message when the call is replayed; a value
#: changed after it was logged is caught by the late-changes check.)
_CONTAINER_METHODS = frozenset(
    name
    for kind in (list, dict, set, __import__("collections").deque)
    for name in dir(kind)
    if not name.startswith("_")
)
_LOGGING_METHODS = frozenset(
    "debug info warning warn error exception critical fatal log".split()
)
_LOGS = tuple(sorted(_LOGGING_METHODS))


def _passed_objects(call: ast.Call) -> Set[str]:
    """The names whose objects (or parts of them) ``call`` is handed
    itself: ``m(x)``, ``m(x.a[0])``, ``m([x, y])``, ``m(*xs, k=v)`` -- not
    ``m(f(x))`` or ``m(x + 1)``, which hand it a new value."""
    found: Set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Starred):
            visit(node.value)
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for element in node.elts:
                visit(element)
        elif isinstance(node, ast.Dict):
            for part in [*node.keys, *node.values]:
                if part is not None:
                    visit(part)
        else:
            root = _chain_root(node)
            if root is not None:
                found.add(root)

    for argument in [*call.args, *(keyword.value for keyword in call.keywords)]:
        visit(argument)
    return found


def _passes_what_is_read(site: "_Site", body: Sequence[ast.stmt]) -> Set[str]:
    """The names ``site``'s method call is handed whose objects the loop
    also reads somewhere else. A split makes the call after the loop, so a
    method that changes its argument (``rng.shuffle(deck)``) would change
    it only after every read had seen it unchanged."""
    if not (isinstance(site.stmt, ast.Expr) and isinstance(site.stmt.value, ast.Call)):
        return set()
    call = site.stmt.value
    inside = {
        id(node)
        for argument in [*call.args, *(k.value for k in call.keywords)]
        for node in ast.walk(argument)
    }
    passed = _passed_objects(call)
    return {
        node.id
        for stmt in body
        for node in ast.walk(stmt)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in passed
        and id(node) not in inside
    }


class _Write(NamedTuple):
    """A write to a collector, as ``__cx_postponable`` reads it.

    ``steps`` lead from ``root`` to what is written: ``"[]"`` into an item,
    any other string the attribute of that name. ``operation`` is ("call",
    method), ("item", ""), ("attribute", name) or ("add", ""), an augmented
    assignment. ``slots`` are the log record's fields it uses, last the ones
    it needs: a call's arguments, an assignment's value first and key last.
    """

    root: str
    steps: Tuple[str, ...]
    operation: Tuple[str, str]
    slots: Tuple[int, ...]


def _write_of(site: "_Site") -> _Write:
    stmt = site.stmt
    slots = tuple(range(1, len(site.payloads) + 1))
    target: Any
    if isinstance(stmt, ast.Expr):
        assert isinstance(stmt.value, ast.Call)  # nosec B101 - _site_for
        assert isinstance(stmt.value.func, ast.Attribute)  # nosec B101
        target, operation = stmt.value.func.value, ("call", stmt.value.func.attr)
    elif isinstance(stmt, ast.AugAssign):
        target, operation = stmt.target, ("add", "")
    else:
        assert isinstance(stmt, ast.Assign)  # nosec B101 - _site_for
        target = stmt.targets[0]
        if isinstance(target, ast.Subscript):
            target, operation = target.value, ("item", "")
        elif isinstance(target, ast.Attribute):
            target, operation = target.value, ("attribute", target.attr)
        else:
            operation = ("add", "")
    steps: List[str] = []
    while not isinstance(target, ast.Name):
        assert isinstance(target, (ast.Attribute, ast.Subscript))  # nosec B101
        steps.insert(0, "[]" if isinstance(target, ast.Subscript) else target.attr)
        target = target.value
    return _Write(site.root, tuple(steps), operation, slots)


def _references_are_counted() -> bool:
    """Whether ``sys.getrefcount`` tells who holds an object here: the test
    ``__cx_uncertified`` makes in each piece."""
    return sys.version_info < (3, 14) and bool(
        getattr(sys, "_is_gil_enabled", lambda: True)()
    )


def _impure_keys(
    classes: FrozenSet[type],
    wanted: Dict[int, Dict[int, Any]],
    helpers: Dict[str, Any],
) -> Optional[str]:
    """Why a key the loop writes to a dict or set may run code of its own
    when that is done after the loop, judged by the classes its calls and
    items are of, or None."""
    if not any("hashed" in needs.values() for needs in wanted.values()):
        return None
    for kind in sorted(classes, key=lambda kind: kind.__qualname__):
        if not helpers[f"{_P}pure_key_class"](kind):
            return (
                f"the loop writes to a dict or a set and uses {kind.__qualname__}, "
                "whose __hash__ or __eq__ does more than compute; as a key it "
                "would do so after the loop"
            )
    return None


def _postponed_writes(
    writes: Tuple[_Write, ...], env: Dict[str, Any], helpers: Dict[str, Any]
) -> Tuple[Optional[str], Dict[int, Dict[int, Any]]]:
    """Why a write the loop makes cannot be made after it instead, or None;
    and, by the write's number, what each value logged for it must be."""
    wanted: Dict[int, Dict[int, Any]] = {}
    for number, write in enumerate(writes):
        if write.root not in env:
            continue  # unbound: the write raises, as a direct call's does
        why, needs = helpers[f"{_P}postponable"]([env[write.root]], *write[1:])
        if why is not None:
            return (
                f"the loop collects into {write.root}, which {why}; only a "
                "change to a built-in container, a number, an array, a "
                "tensor, a pandas column or a logger is known to do nothing "
                "else, so it is not made after the loop"
            ), {}
        wanted.setdefault(number, {}).update(needs)
        # ``groups[k] = []`` and then ``groups[k].append(v)``: what one write
        # puts there another goes into.
        for later, other in enumerate(writes):
            depth = len(write.steps) + 1
            if (
                write.operation[0] == "item"
                and other.root == write.root
                and other.steps[: len(write.steps)] == write.steps
                and (other.steps[depth - 1 : depth] == ("[]",))
            ):
                wanted[number][write.slots[0]] = (
                    later,
                    other.steps[depth:],
                    other.operation,
                    other.slots,
                )
            elif (
                write.operation[0] == "item"
                and other.root == write.root
                and other.steps == write.steps
                and other.operation[0] == "add"
            ):
                wanted[number][write.slots[0]] = "operand"
    return None, wanted


def _may_be_deferred(stmt: ast.stmt, guard: Optional[str]) -> bool:
    """Whether a write to a collector may be made after the loop instead.

    Under ``try`` or ``with``, only a write that cannot raise on a list,
    deque or dict; that the collector *is* one is checked at run time,
    before any chunk runs (``__cx_kinds``). ``acc.attr = v`` raises for a
    property or a frozen object, ``acc[k] += v`` reads ``acc[k]`` first and
    ``total += v`` raises for a value of the wrong type.
    """
    if guard is None:
        return True
    return _conditional_kind(stmt) is not None


def _resolve(func: Callable, identifier: str) -> Tuple[bool, Any]:
    """What a free name in ``func`` refers to right now, if anything."""
    code = func.__code__
    if func.__closure__ and identifier in code.co_freevars:
        cell = func.__closure__[code.co_freevars.index(identifier)]
        try:
            return True, cell.cell_contents
        except ValueError:
            return False, None
    if identifier in func.__globals__:
        return True, func.__globals__[identifier]
    if hasattr(builtins, identifier):
        return True, getattr(builtins, identifier)
    return False, None


def _is_code(func: Callable, identifier: str) -> bool:
    found, value = _resolve(func, identifier)
    return found and isinstance(value, _CODE_TYPES)


def _as_written(text: str) -> str:
    """Undo the renaming a comprehension's variables get when it is rewritten
    as a loop, so a report names things the way the user's source does."""
    text = re.sub(rf"{_P}c\d+_(\w+)", r"\1", text)
    return re.sub(rf"{_P}comp\d+", "the comprehension's result", text)


def _analyse_loop(
    loop: ast.For,
    before: Sequence[ast.stmt],
    after: Sequence[ast.stmt],
    parameters: Set[str],
    is_code: Callable[[str], bool],
) -> Tuple[LoopAnalysis, List[_Site], Set[str]]:
    header = _as_written(f"for {ast.unparse(loop.target)} in {ast.unparse(loop.iter)}")
    analysis = LoopAnalysis(line=loop.lineno, header=header)
    block = analysis.blockers
    body = loop.body

    if loop.orelse:
        block.append(Blocker(loop.orelse[0].lineno, "the loop has an else clause"))
    if not _is_plain_target(loop.target):
        block.append(
            Blocker(
                loop.lineno,
                f"the loop assigns each item to {ast.unparse(loop.target)}, which "
                "is not a plain variable, so every iteration writes to the "
                "same place",
            )
        )

    # -- statements that end or escape the loop ------------------------------
    for stmt in _statements(body):
        if isinstance(stmt, ast.Return):
            block.append(Blocker(stmt.lineno, "the loop body returns"))
    for stmt in body:
        for node in _in_scope(stmt):
            if isinstance(node, (ast.Yield, ast.YieldFrom, ast.Await)):
                block.append(Blocker(node.lineno, "the loop body yields or awaits"))

    def breaks(stmts: Sequence[ast.stmt]):
        # A break inside a nested loop ends that loop, not this one.
        for stmt in stmts:
            if isinstance(stmt, ast.Break):
                yield stmt
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                yield from breaks(stmt.orelse)
            elif not isinstance(stmt, _NESTED_SCOPES):
                for name in ("body", "orelse", "finalbody"):
                    yield from breaks(getattr(stmt, name, []) or [])
                for handler in getattr(stmt, "handlers", []) or []:
                    yield from breaks(handler.body)
                for case in getattr(stmt, "cases", []) or []:
                    yield from breaks(case.body)

    for stmt in breaks(body):
        block.append(
            Blocker(
                stmt.lineno,
                "break stops the loop early, so later iterations depend on "
                "earlier ones",
            )
        )

    block.extend(_global_rng_blockers(body))
    block.extend(_appending_blockers(body))
    block.extend(_frame_blockers(body))
    block.extend(_item_change_blockers(loop))

    # -- classify names -------------------------------------------------------
    defined_before = parameters | _stored(before)
    target_names = _stored([loop.target])
    assigned_in_body = _stored(body) | target_names
    read_in_body = _loaded(body)
    # What the code after the loop reads *before assigning it*. Merely
    # being read there is not enough: the variable of a second loop is
    # assigned first, so it is not the value this loop left behind.
    liveness = _ReadBeforeAssigned(assigned_in_body)
    liveness.block(after, set())
    used_after = set(liveness.violations)
    read_in_header = _loaded([loop.iter])

    # A function defined before the loop keeps reading the variables of the
    # scope it was defined in. Split, the loop and the code after it run in
    # scopes of their own, so anything they assign would be invisible to it.
    assigned_later = assigned_in_body | _stored(after)
    for scope in _nested_scopes(before):
        for name in sorted(_free_reads(scope) & assigned_later):
            block.append(
                Blocker(
                    getattr(scope, "lineno", loop.lineno),
                    f"a function defined before the loop reads {name}, which "
                    "is assigned again in or after the loop; it would go on "
                    "seeing the old value",
                )
            )

    # A module imported, or a function or class defined, before the loop is
    # code rather than data: `np.save(...)` is a call into numpy, not a write
    # to an object called np.
    code_names = {
        name
        for stmt in before
        if isinstance(stmt, (ast.Import, ast.ImportFrom, *_NESTED_SCOPES))
        for name in _stored([stmt])
    } - _stored(
        [
            stmt
            for stmt in before
            if not isinstance(stmt, (ast.Import, ast.ImportFrom, *_NESTED_SCOPES))
        ]
    )

    deferred_refused: Dict[str, int] = {}
    sites: List[_Site] = []
    candidates: Dict[str, List[_Site]] = {}
    mutated: Dict[str, int] = {}
    #: Roots something is *assigned* through (``f.count = 1``), as opposed
    #: to having a method called on them (``np.save(...)``).
    assigned_through: Dict[str, int] = {}
    guarded = _guarded_statements(body)
    for stmt in _statements(body):
        root = _mutation_root(stmt)
        if root is None and not isinstance(stmt, (ast.Assign, ast.AugAssign)):
            continue
        if root is not None and isinstance(stmt, (ast.Assign, ast.AugAssign)):
            assigned_through.setdefault(root, stmt.lineno)
        try:
            site = _site_for(stmt)
        except _NotASite:
            if root is not None and root not in code_names:
                mutated.setdefault(root, stmt.lineno)
            continue
        if site.root in code_names:
            continue
        if not _may_be_deferred(stmt, guarded.get(id(stmt))):
            # Not recordable here: the name is then judged as modified. The
            # try/with rule is about collectors, whose writes a split
            # postpones; a name the iteration binds itself (``with open(p)
            # as fh: fh.write(...)``) and that exists only from inside the
            # loop is private to it, and written at once.
            if site.root in defined_before:
                deferred_refused.setdefault(site.root, stmt.lineno)
            mutated.setdefault(site.root, stmt.lineno)
            continue
        site.guarded = guarded.get(id(stmt)) is not None
        candidates.setdefault(site.root, []).append(site)
        mutated.setdefault(site.root, stmt.lineno)

    assumed_code: Set[str] = set()
    accumulators: Set[str] = set()
    for name, line in sorted(deferred_refused.items()):
        block.append(
            Blocker(
                line,
                f"{name} is changed inside try or with by something that can "
                "raise, and whether it raises decides what the loop does "
                "next; a split would make the change after the loop",
            )
        )
    for name in sorted(set(assigned_through) & code_names):
        block.append(
            Blocker(
                assigned_through[name],
                f"the loop assigns to an attribute or item of {name}, which is "
                "code shared by every iteration; a change made in a worker "
                "would be lost",
            )
        )
    for name, name_sites in candidates.items():
        if name not in defined_before or name in target_names:
            continue
        if name in deferred_refused:
            continue
        mentions = sum(
            (
                2
                if isinstance(s.stmt, ast.Assign)
                and isinstance(s.stmt.targets[0], ast.Name)
                else 1
            )
            for s in name_sites
        )
        if _occurrences(body, name) != mentions or name in read_in_header:
            continue
        accumulators.add(name)
        sites.extend(name_sites)

    for site in sites:
        read_again = _passes_what_is_read(site, body)
        if not read_again:
            continue
        function = site.stmt.value.func  # type: ignore[attr-defined]
        method = function.attr
        # Only on the collector itself: the type of ``groups[k]`` in
        # ``groups[k].append(row)`` is not known before the loop runs.
        on_the_collector = isinstance(function.value, ast.Name)
        if on_the_collector and method in _CONTAINER_METHODS:
            site.leaves_arguments = "container"
            continue
        if on_the_collector and method in _LOGGING_METHODS:
            site.leaves_arguments = "logger"
            continue
        # Any other method may change what it is handed: the piece checks,
        # as it logs the call, that what it was handed cannot be changed.
        site.handed_must_be_immutable = True

    for name, line in sorted(mutated.items()):
        if name in accumulators:
            continue
        if name in defined_before:
            if name in assigned_in_body and name not in used_after:
                # Reassigned in the body: judged below as iteration-local.
                continue
            block.append(
                Blocker(
                    line,
                    f"{name} is modified in the loop and also read in it, so an "
                    "iteration can see what an earlier one did",
                )
            )
        elif name not in assigned_in_body:
            if is_code(name) and name not in assigned_through:
                assumed_code.add(name)
            else:
                block.append(
                    Blocker(
                        line,
                        f"{name} is not created in this function and the loop "
                        "changes it; a change made in a worker would be lost. "
                        "Create it inside the function and return it",
                    )
                )

    private = assigned_in_body - accumulators
    checker = _ReadBeforeAssigned(private - target_names)
    checker.block(body, set(target_names))
    for name in sorted(private):
        if name in checker.violations:
            block.append(
                Blocker(
                    checker.violations[name],
                    f"{name} is read before the iteration assigns it, so it "
                    "carries a value from the previous iteration",
                )
            )
        elif name in used_after:
            block.append(
                Blocker(
                    loop.lineno,
                    f"{name} is assigned in the loop and used after it, which "
                    "depends on which iteration ran last",
                )
            )

    analysis.accumulators = sorted(accumulators)
    analysis.iteration_local = sorted(private - set(checker.violations))
    analysis.read_only = sorted(
        (read_in_body & defined_before) - assigned_in_body - accumulators
    )
    return analysis, sites, assumed_code


# --------------------------------------------------------------------------
# Rewriting
# --------------------------------------------------------------------------


class _ReturnsAsTuples(ast.NodeTransformer):
    """In ``pre``: a ``return`` means the function finished before the loop."""

    def visit_Return(self, node: ast.Return) -> ast.Return:
        value = node.value or ast.Constant(value=None)
        return ast.copy_location(
            ast.Return(
                value=ast.Tuple(
                    elts=[ast.Constant(value="return"), value], ctx=ast.Load()
                )
            ),
            node,
        )

    def _skip(self, node: ast.AST) -> ast.AST:
        return node

    visit_FunctionDef = _skip
    visit_AsyncFunctionDef = _skip
    visit_Lambda = _skip
    visit_ClassDef = _skip


class _LogWrites(ast.NodeTransformer):
    """In ``body``: replace each accumulator write with a log record."""

    def __init__(self, site_numbers: Dict[int, Tuple[int, _Site]]):
        self.site_numbers = site_numbers

    def generic_visit(self, node: ast.AST) -> ast.AST:
        entry = self.site_numbers.get(id(node))
        if entry is None:
            return super().generic_visit(node)
        number, site = entry
        payloads = list(site.payloads)
        if site.guarded and _conditional_kind(site.stmt) == "mapping":
            # ``acc[k] = v`` on a dict raises only for an unhashable key:
            # hashed now, it raises where the handler around it can see it.
            payloads[1] = ast.Call(
                func=ast.Name(id=f"{_P}hashed", ctx=ast.Load()),
                args=[payloads[1]],
                keywords=[],
            )
        record = ast.Tuple(elts=[ast.Constant(value=number), *payloads], ctx=ast.Load())
        note = "note_handed" if site.handed_must_be_immutable else "note"
        logged = ast.Expr(
            value=ast.Call(
                func=ast.Name(id=f"{_P}{note}", ctx=ast.Load()),
                args=[
                    ast.Name(id=f"{_P}log", ctx=ast.Load()),
                    ast.Name(id=f"{_P}marks", ctx=ast.Load()),
                    ast.Name(id=f"{_P}known", ctx=ast.Load()),
                    record,
                ],
                keywords=[],
            )
        )
        return ast.copy_location(logged, node)


def _parse_statements(source: str) -> List[ast.stmt]:
    return ast.parse(textwrap.dedent(source)).body


def _clone(tree: Any, copies: Optional[Dict[int, Any]] = None) -> Any:
    """A copy of a syntax tree: its fields and positions, nothing else.

    Not ``copy.deepcopy``, which also copies every attribute other code has
    hung on a node. ``ast.parse`` hands every tree the same ``Load()`` and
    ``Store()`` objects, and IPython's traceback display (``executing``)
    sets ``.parent`` on every node it walks, those shared ones included: in
    a notebook, after one traceback, each deepcopy of a statement copied a
    whole foreign module, and dividing a loop took a hundred times longer.
    ``copies``, when given, maps ``id(original)`` to its copy for each node.
    """
    if isinstance(tree, list):
        return [_clone(item, copies) for item in tree]
    if not isinstance(tree, ast.AST):
        return tree  # str, int, None, bytes...: immutable leaves
    # Fields passed to the constructor: ``type(tree)()`` and setattr warns
    # on Python 3.13 and is an error from 3.15.
    node = type(tree)(
        **{
            name: _clone(getattr(tree, name), copies)
            for name in (*tree._fields, *tree._attributes)
            if hasattr(tree, name)
        }
    )
    if copies is not None:
        copies[id(tree)] = node
    return node


def _bind_from_env(names: Sequence[str]) -> List[ast.stmt]:
    """``if 'x' in env: x = env['x']`` for each name.

    Conditional, because a name defined on only some paths before the loop
    may legitimately be absent; using it then raises ``NameError`` exactly as
    the original function would.
    """
    statements: List[ast.stmt] = []
    for name in names:
        statements.extend(
            _parse_statements(
                f"if {name!r} in {_P}env:\n    {name} = {_P}env[{name!r}]"
            )
        )
    return statements


#: The library iterables a loop may list first (``library_calls.json``
#: ``listable``), written into the generated code as a literal: it runs
#: where the code before the loop runs, which may not have clustrix.
_LISTABLE = loop_calls.listable_iterables()

#: Functions the generated code calls. They are compiled into the same
#: module as ``pre``/``body``/``post`` rather than imported, so a worker
#: without clustrix can still run them.
_CHANGES = tuple(sorted(_MUTATING_METHODS))
_HELPERS_SOURCE = f"""
def {_P}cls({_P}kind, {_P}name):
    # An attribute of a class, read through ``type``'s own slot for it, so
    # that a metaclass ``__getattribute__`` of the user's does not run: one
    # that raised escaped from the checks as the call's error.
    return type.__dict__[{_P}name].__get__({_P}kind)


def {_P}isa({_P}obj, {_P}kinds):
    # ``isinstance``, told by the object's own type: ``isinstance`` asks an
    # object whose type is not among ``kinds`` for its ``__class__``, which
    # runs a ``__getattribute__`` of the user's (a metaclass's, for a class)
    # and can raise, or name a class the object is not.
    return issubclass(type({_P}obj), {_P}kinds)


def {_P}module_space({_P}module):
    # A module's namespace, read through ``ModuleType``'s own ``__dict__``
    # slot: ``torch.classes.<name>`` raises RuntimeError for ``__file__``.
    # An object that only claims to be a module (``isinstance`` asks its
    # ``__class__``: cffi's ``Lib`` does) holds no globals of the project's.
    import types
    if not issubclass(type({_P}module), types.ModuleType):
        return {{}}
    return vars(types.ModuleType)["__dict__"].__get__({_P}module)


def {_P}fingerprint({_P}env, {_P}names, {_P}known=None):
    # A digest of each value's pickle and of its state (``state``): a value
    # whose pickle leaves its state out changes unseen by its pickle. With
    # ``known``, also records every object those pickles contain -- {{id:
    # (number, object)}} -- which is the pickler's own bookkeeping, so it
    # costs nothing extra.
    import hashlib

    class Digest:
        def __init__(self):
            self.sha1 = hashlib.sha1()

        def write(self, data):
            self.sha1.update(data)

    prints = {{}}
    for name in {_P}names:
        if name not in {_P}env:
            continue
        digest = Digest()
        # The state first: reading it can make an object's empty __dict__
        # (a StringIO's), which its pickle then holds -- after the piece,
        # not before, if the pickle came first.
        state = {_P}state({_P}env[name])
        try:
            pickler = {_P}digest_pickler(digest)
            pickler.dump({_P}env[name])
            if {_P}known is not None:
                {_P}known.update(pickler.memo.copy())
        except Exception:
            prints[name] = None
        else:
            prints[name] = (digest.sha1.hexdigest(), state)
    return prints


def {_P}libraries():
    # (library(filename), library_class(cls)): whether code is the standard
    # library's or an installed package's, which the checks do not enter.
    # Worked out once per process: the paths do not change, and a piece's
    # checks run it for every value. Kept on the sys module, not in this
    # function: a default argument would travel with the function to a job,
    # carrying the caller's paths -- and a job's interpreter lives elsewhere.
    import os
    import sys
    found = getattr(sys, "_clustrix_libraries", None)
    if found is not None and found[0] == os.getpid():
        return found[1]
    import site
    import sysconfig
    from importlib.machinery import ModuleSpec
    paths = sysconfig.get_paths()
    roots = {{paths.get(k) for k in ("stdlib", "platstdlib", "purelib", "platlib")}}
    try:
        roots.update(site.getsitepackages())
        roots.add(site.getusersitepackages())
    except Exception:
        pass
    # clustrix's own code too, wherever it is installed from: a loop that
    # calls a decorated function reaches the decorator's bookkeeping.
    own = sys.modules.get("clustrix")
    if own is not None and getattr(own, "__file__", None):
        roots.add(os.path.dirname(own.__file__))
    # Where the standard library really is: a relocated interpreter (the
    # managed CPython a job runs) reports its build-time paths through
    # sysconfig, and its stdlib classes were taken for this project's.
    version = "python%d.%d" % sys.version_info[:2]
    for prefix in {{sys.base_prefix, sys.prefix, sys.exec_prefix}}:
        roots.add(os.path.join(prefix, "lib", version))
    if getattr(os, "__file__", None):
        roots.add(os.path.dirname(os.__file__))
    roots = tuple(os.path.realpath(p) + os.sep for p in roots if p)
    verdicts = {{}}

    def library(filename):
        if filename not in verdicts:
            verdicts[filename] = filename.startswith("<frozen") or (
                os.path.realpath(filename).startswith(roots)
            )
        return verdicts[filename]

    def library_class(cls):
        # Read through type's and ModuleType's own slots (``cls``,
        # ``module_space``). A class whose module cannot be read so is the
        # project's: the checks then enter it.
        try:
            name = {_P}cls(cls, "__module__")
        except AttributeError:
            return False
        if type(name) is not str:
            return False
        if name in ("__main__", "builtins"):
            return name == "builtins"
        module = sys.modules.get(name)
        if not {_P}isa(module, type(sys)):
            return False
        space = {_P}module_space(module)
        spec = space.get("__spec__")
        origin = spec.origin if type(spec) is ModuleSpec else None
        if origin in ("frozen", "built-in"):
            return True
        filename = space.get("__file__")
        return type(filename) is str and bool(filename) and library(filename)

    sys._clustrix_libraries = (os.getpid(), (library, library_class))
    return library, library_class


def {_P}plain({_P}obj):
    # Whether an object is a number, a string or the like: written as its
    # value wherever it goes, since no code tells it from its copy. Not a
    # NaN: ``in``, ``==`` between lists and a dict's lookup find one by
    # which object it is, and pickle would make each reference another.
    kind = type({_P}obj)
    if any(
        kind is t for t in (int, str, bytes, bool, type(None), range)
    ):
        return True
    return (kind is float or kind is complex) and {_P}obj == {_P}obj


def {_P}all_plain({_P}objects):
    # ``plain`` of every one of a list, without a call for each.
    import operator
    kinds = set(map(id, map(type, {_P}objects)))
    if not kinds.issubset(map(id, (int, float, complex, str, bytes, bool,
                                   type(None), range))):
        return False
    if id(float) not in kinds and id(complex) not in kinds:
        return True
    return not any(map(operator.ne, {_P}objects, {_P}objects))


def {_P}digest_pickler({_P}file, active=None):
    # A pickler for digests, never for sending: a torch tensor is written as
    # its contents. torch pickles a tensor's storage through torch.save,
    # whose bytes name the storage by where it lives, so one state pickled
    # twice (a Generator's get_state(), made afresh each time; a tensor and
    # its copy in a worker) gave two digests, and a loop was refused, fell
    # back or had its failing item go unnamed, depending on the heap.
    import sys
    try:
        from cloudpickle import Pickler
    except ImportError:
        from pickle import Pickler
    torch = sys.modules.get("torch")
    numpy = sys.modules.get("numpy")
    # Bound here: a name with two leading underscores is mangled inside a
    # class body, so the method could not reach the helper by its own name.
    class_attribute = {_P}cls
    is_a = {_P}isa
    # The sets whose elements are being digested, outermost first.
    active = [] if active is None else active

    class DigestPickler(Pickler):
        def reducer_override(self, obj):
            if torch is not None and is_a(obj, torch.Tensor):
                try:
                    data = obj.detach().cpu().contiguous()
                    raw = data.view(-1).view(torch.uint8).numpy().tobytes()
                    return (
                        tuple,
                        ((class_attribute(type(obj), "__qualname__"), str(data.dtype),
                          tuple(data.shape), obj.requires_grad, raw),),
                    )
                except Exception:
                    pass  # sparse, quantized, meta: torch's own pickle
            parent = getattr(super(), "reducer_override", None)
            return NotImplemented if parent is None else parent(obj)

        def persistent_id(self, obj):
            # A plain dtype cannot change, and is one object or several as
            # NumPy happens to make them: a pandas 2 frame's object columns
            # share one, its pickled copy's have one each.
            if (
                numpy is not None
                and is_a(obj, numpy.dtype)
                and obj.num < 24
                and obj.names is obj.subdtype is obj.metadata is None
            ):
                return ("clustrix-dtype", obj.str)
            # A set pickles in the order its elements' hashes give, which a
            # string's hash seed (one per process) decides: written as its
            # elements' own digests, sorted, so that one set digests the
            # same in every process. (``reducer_override`` is not called
            # for a set; this is, for every object.) Only an exact set or
            # frozenset: a subclass's pickle holds more than its elements.
            # One met again while its own elements are digested (through
            # an object a member holds) is written as how far up it is.
            if type(obj) is not set and type(obj) is not frozenset:
                return None
            for depth, outer in enumerate(reversed(active)):
                if outer is obj:
                    return ("clustrix-set-cycle", depth)
            active.append(obj)
            try:
                members = tuple(sorted(nested(member) for member in obj))
            finally:
                active.pop()
            return ("clustrix-set", type(obj) is frozenset, members)

    def nested(member):
        import io
        buffer = io.BytesIO()
        {_P}digest_pickler(buffer, active).dump(member)
        return buffer.getvalue()

    return DigestPickler({_P}file, protocol=4)


def {_P}digest_dumps({_P}value):
    import io
    buffer = io.BytesIO()
    {_P}digest_pickler(buffer).dump({_P}value)
    return buffer.getvalue()


def {_P}state({_P}value, {_P}limit={_STATE_LIMIT}, {_P}grads=True, {_P}why=None):
    # A digest of what a value holds, independent of where it lives:
    # containers (subclasses too) by their contents, arrays by their data,
    # tensors by their data and, with ``grads``, their .grad; a torch module
    # by its parameters, buffers (non-persistent ones too) and submodules,
    # plus every attribute a subclass of this project adds; an optimizer by
    # its state_dict(); an instance of a class of this project by its
    # __dict__ and slots (and, for one built on a C type, its pickle too);
    # anything else -- numbers, strings, objects of installed libraries --
    # by its pickle. A library object's __dict__ is not compared: its
    # pickle may rebuild private attributes differently (torch's Adam drops
    # some), which is not a change. Two values with the same state digest
    # the same in any process, so comparing a value with its own pickled
    # copy shows whether its pickle keeps its state, and comparing it before
    # and after a piece shows a change its pickle would not. None when it
    # cannot be computed: an object that cannot be pickled (a lock, a queue,
    # an open file) cannot be read, and a value of more than ``limit``
    # objects is not read at all -- a digest of part of it would be the
    # same before and after a change to the rest. ``why``, a list, is told
    # which.
    import hashlib
    import sys
    import types
    dumps = {_P}digest_dumps
    numpy = sys.modules.get("numpy")
    ndarray = numpy.ndarray if numpy is not None else ()
    torch = sys.modules.get("torch")
    tensor = torch.Tensor if torch is not None else ()
    module_base = frozenset(vars(torch.nn.Module())) if torch is not None else ()
    library, library_class = {_P}libraries()
    code = (types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType,
            types.MethodType)
    atoms = (int, float, complex, str, bytes, bool, type(None))
    memo = {{}}
    budget = [{_P}limit]
    c_methods = (types.MethodDescriptorType, types.WrapperDescriptorType)

    def written_in_c(klass):
        # Not a heap type (``dict``), or one a C module builds from a spec
        # (``collections.deque``, ``_random.Random``: heap types since
        # 3.12), whose methods are C descriptors. A class statement's
        # methods are functions.
        return not ({_P}cls(klass, "__flags__") & 512) or any(
            any(type(member) is t for t in c_methods)
            for member in {_P}cls(klass, "__dict__").values()
        )

    class TooBig(Exception):
        pass

    def builtins_changed(space):
        # What a namespace's ``__builtins__`` (``exec`` puts it there) holds
        # other than this process's builtins, and the names it lacks. The
        # builtins themselves are the process's own, as a module's are
        # (``module_globals``): IPython adds ``get_ipython`` to them.
        import builtins
        own = vars(builtins)
        if space is own:
            return ("builtins", {{}}, [])
        missing = object()
        return (
            "builtins",
            {{
                k: e for k, e in space.items()
                if own.get(k, missing) is not e
                and (k not in own or {_P}state(own[k]) != {_P}state(e))
            }},
            sorted(k for k in own if k not in space),
        )

    def one(v):
        kind = type(v)
        if any(kind is t for t in atoms):
            return hashlib.sha1(repr(v).encode()).hexdigest()
        if id(v) in memo:
            return "@%d" % memo[id(v)][0]
        memo[id(v)] = (len(memo), v)  # kept alive: an id is unique only while it lives
        budget[0] -= 1
        if budget[0] < 0:
            raise TooBig
        h = hashlib.sha1({_P}cls(kind, "__qualname__").encode())
        if {_P}isa(v, code):
            h.update(str(getattr(v, "__qualname__", getattr(v, "__name__", ""))).encode())
            return h.hexdigest()
        container = True
        if {_P}isa(v, (list, tuple)):
            for e in v:
                h.update(one(e).encode())
        elif {_P}isa(v, (set, frozenset)):
            for d in sorted(one(e) for e in v):
                h.update(d.encode())
        elif {_P}isa(v, dict):
            for k, e in v.items():
                h.update(one(k).encode())
                if type(e) is dict and type(k) is str and k == "__builtins__":
                    e = builtins_changed(e)
                h.update(one(e).encode())
            h.update(one(getattr(v, "default_factory", None)).encode())
        elif ndarray and {_P}isa(v, ndarray):
            h.update(repr((v.dtype.str, v.shape)).encode())
            if v.dtype.hasobject:
                for e in v.flat:
                    h.update(one(e).encode())
            else:
                h.update(numpy.ascontiguousarray(v).tobytes())
        elif tensor and {_P}isa(v, tensor):
            data = v.detach().cpu()
            h.update(repr((str(data.dtype), tuple(data.shape), v.requires_grad)).encode())
            h.update(data.contiguous().view(-1).view(torch.uint8).numpy().tobytes())
            if {_P}grads and v.is_leaf:
                # backward() accumulates here, which the pickle leaves out.
                h.update(one(v.grad).encode())
        else:
            container = False
        if container:
            own = getattr(v, "__dict__", None)
            if {_P}cls(kind, "__flags__") & 512 and type(own) is dict:
                h.update(one(own).encode())
        elif torch is not None and {_P}isa(v, torch.nn.Module):
            h.update(one(v._parameters).encode())
            h.update(one(v._buffers).encode())
            h.update(one(v._modules).encode())
            if not library_class(kind):
                own = {{k: e for k, e in vars(v).items() if k not in module_base}}
                h.update(one(own).encode())
        elif torch is not None and {_P}isa(v, torch.optim.Optimizer):
            h.update(one(v.state_dict()).encode())
        elif not ({_P}cls(kind, "__flags__") & 512) or library_class(kind):
            h.update(dumps(v))
        else:
            own = getattr(v, "__dict__", None)
            if type(own) is dict:
                h.update(one(own).encode())
            for cls in {_P}cls(kind, "__mro__"):
                slots = {_P}cls(cls, "__dict__").get("__slots__", ())
                for slot in (slots,) if {_P}isa(slots, str) else slots:
                    if slot not in ("__dict__", "__weakref__") and hasattr(v, slot):
                        h.update(slot.encode())
                        h.update(one(getattr(v, slot)).encode())
            for base in {_P}cls(kind, "__mro__")[1:]:
                if base is not object and written_in_c(base):
                    # Built on a C type (a Random, a dict subclass): that
                    # part of its state is only in its pickle.
                    h.update(dumps(v))
                    break
        return h.hexdigest()

    try:
        return one({_P}value)
    except TooBig:
        if {_P}why is not None:
            {_P}why.append("holds more than %d objects to compare" % {_P}limit)
        return None
    except Exception:
        if {_P}why is not None:
            {_P}why.append("cannot be read")
        return None


def {_P}unkept({_P}values, {_P}reached=(), {_P}grads=False, {_P}pieces=()):
    # Why a piece could not be checked, or None: the first value whose
    # pickle does not keep its state (the copy a piece is sent is not the
    # value, so a change to it there could not be seen), or the first state
    # the loop can reach (``reached``: what its functions' globals, closures,
    # defaults, classes and modules hold) that cannot be read at all. Checked
    # in the caller before anything is divided. A value the body names that
    # cannot be pickled is left to the backend, which says so. A tensor's
    # .grad is compared only when the code reads one (``grads``): torch does
    # not pickle it, and a model fresh from backward() is sent without it.
    # ``pieces``, the items each piece is sent, are only checked for size:
    # a piece digests them before and after its iterations.
    for items in {_P}pieces:
        why = []
        if not {_P}isa(items, range) and {_P}state(items, {_P}why=why) is None:
            if why[0] != "cannot be read":
                return (
                    "the items of a piece %s, so a change to them could not be seen"
                    % why[0].replace("holds", "hold")
                )
    try:
        from cloudpickle import dumps, loads
    except ImportError:
        from pickle import dumps, loads
    checked = [(label, value, False) for label, value in {_P}values]
    checked.extend((label, value, True) for label, value in {_P}reached)
    for label, value, reached in checked:
        why = []
        if {_P}state(value, {_P}why=why) is None and (
            # A value the body names that cannot be pickled is the backend's
            # to report; one too big to compare is refused here.
            reached or why[0] != "cannot be read"
        ):
            return "%s (a %s) %s, so a change to it in a piece could not be seen" % (
                label, {_P}cls(type(value), "__name__"), why[0]
            )
    for label, value in [*{_P}values, *{_P}reached]:
        try:
            copy = loads(dumps(value))
        except Exception:
            continue
        here = {_P}state(value, {_P}grads={_P}grads)
        if here is None or here != {_P}state(copy, {_P}grads={_P}grads):
            return (
                "the pickle of %s does not keep its state, so a change to it "
                "in a piece could not be seen" % label
            )
    return None


def {_P}rng_state():
    import hashlib
    import random
    import sys
    digest = hashlib.sha1(repr(random.getstate()).encode())
    # NumPy is imported here when it is installed, not only looked up: a
    # loop whose first iteration imports it (directly, or through PyTorch)
    # would otherwise have no NumPy state before and one after, and be
    # refused for moving a generator nobody had drawn from. Through
    # ``importlib`` for the reason given in torch_rng: an import statement
    # here made NumPy a requirement of every divided loop on a cluster.
    numpy = sys.modules.get("numpy")
    if numpy is None:
        try:
            import importlib
            numpy = importlib.import_module("numpy")
        except ImportError:
            numpy = None
    if numpy is not None:
        try:
            state = numpy.random.get_state()
            digest.update(state[1].tobytes())
            digest.update(repr(state[2:]).encode())
        except Exception:
            pass
    return digest.hexdigest()


def {_P}walk({_P}roots, {_P}through_code, {_P}seen, {_P}stop):
    # Visit everything reachable from the roots, recording it in ``seen``
    # ({{id: object}}). Returns the id of the first object met that is in
    # ``stop``, or None. Numbers, strings and modules are not entered.
    # Raises OverflowError rather than stop silently: an unfinished search
    # has proved nothing.
    import gc
    import sys
    import types
    atomic = frozenset((int, float, complex, str, bytes, bool, type(None), range))
    # By identity: a type's ``==`` and hash are its metaclass's to answer.
    atomic_ids = frozenset(map(id, atomic))
    sequences = (list, tuple, set, frozenset)
    methods = (types.MethodType, types.BuiltinFunctionType, types.MethodWrapperType)
    numpy = sys.modules.get("numpy")
    ndarray = numpy.ndarray if numpy is not None else ()
    stack = list({_P}roots)
    while stack:
        obj = stack.pop()
        kind = type(obj)
        if any(kind is t for t in atomic):
            continue
        key = id(obj)
        if key in {_P}seen:
            continue
        {_P}seen[key] = obj
        if {_P}stop is not None and key in {_P}stop:
            return key
        if len({_P}seen) > {_WALK_LIMIT}:
            raise OverflowError
        # A container of nothing but numbers and strings is passed over in
        # one step; a million floats must not cost a million of these.
        if any(kind is t for t in sequences):
            if not atomic_ids.issuperset(map(id, map(type, obj))):
                stack.extend(obj)
        elif kind is dict:
            if not atomic_ids.issuperset(map(id, map(type, obj.values()))):
                stack.extend(obj.values())
            if not atomic_ids.issuperset(map(id, map(type, obj))):
                stack.extend(obj)
        elif {_P}isa(obj, types.ModuleType):
            pass
        elif {_P}isa(obj, type):
            # A class written in Python: its attributes are values too.
            if {_P}through_code and {_P}cls(obj, "__flags__") & 512:
                stack.extend({_P}cls(obj, "__dict__").values())
                stack.extend({_P}cls(obj, "__bases__"))
        elif {_P}isa(obj, types.FunctionType):
            if {_P}through_code:
                # Not its globals: that is the whole module.
                for cell in obj.__closure__ or ():
                    try:
                        stack.append(cell.cell_contents)
                    except ValueError:
                        pass
                stack.extend(obj.__defaults__ or ())
                stack.extend((obj.__kwdefaults__ or {{}}).values())
        elif {_P}isa(obj, methods):
            # ``out.__len__`` holds ``out``.
            stack.append(obj.__self__)
            if {_P}isa(obj, types.MethodType):
                stack.append(obj.__func__)
        elif {_P}isa(obj, ndarray):
            # The garbage collector does not look inside an array.
            if obj.dtype.hasobject:
                stack.extend(obj.flat)
            if obj.base is not None:
                stack.append(obj.base)
        else:
            stack.extend(gc.get_referents(obj))
    return None


def {_P}memory(objects):
    # [(start, end)] of the memory each NumPy array and torch tensor among
    # ``objects`` uses: an array's byte bounds, a tensor's whole storage.
    # Two objects that share memory need not reach each other --
    # ``torch.from_numpy(a)``, ``t.numpy()``, ``np.frombuffer`` -- so this
    # is how a view of a collector is found.
    import sys
    numpy = sys.modules.get("numpy")
    torch = sys.modules.get("torch")
    ranges = []
    for obj in objects:
        try:
            if numpy is not None and {_P}isa(obj, numpy.ndarray):
                if obj.nbytes:
                    bounds = getattr(numpy, "byte_bounds", None)
                    if bounds is None:
                        from numpy.lib.array_utils import byte_bounds as bounds
                    ranges.append(bounds(obj))
            elif torch is not None and {_P}isa(obj, torch.Tensor):
                storage = obj.untyped_storage()
                start = storage.data_ptr()
                if start and storage.nbytes():
                    ranges.append((start, start + storage.nbytes()))
        except Exception:
            continue
    return ranges


def {_P}aliases({_P}env, {_P}written, {_P}read, {_P}items=None):
    # Pairs (what the body reads, what the loop collects into) where the
    # first can reach an object the second can also reach, or an array or
    # tensor whose memory overlaps one the second holds. The body does not
    # perform its writes, so anything it could read them back through would
    # show it stale data.
    import types
    never_written = (tuple, frozenset, type, types.FunctionType,
                     types.BuiltinFunctionType, types.MethodType,
                     types.MethodWrapperType)
    targets = {{}}
    owned = {{}}
    try:
        for name in {_P}written:
            if name in {_P}env:
                reached = {{}}
                {_P}walk([{_P}env[name]], False, reached, None)
                owned[name] = list(reached.values())
                for key, obj in reached.items():
                    if not {_P}isa(obj, never_written):
                        targets.setdefault(key, name)
        if not targets:
            return []
        held = [
            (start, end, name)
            for name, objects in owned.items()
            for start, end in {_P}memory(objects)
        ]
        readers = [(name, {_P}env[name]) for name in {_P}read if name in {_P}env]
        if {_P}items is not None:
            readers.append(({_ITEMS!r}, {_P}items))
        found = []
        seen = {{}}
        for name, value in readers:
            first = len(seen)
            hit = {_P}walk([value], True, seen, targets)
            if hit is not None:
                found.append((name, targets[hit]))
                continue
            if held:
                new = list(seen.values())[first:]
                for start, end in {_P}memory(new):
                    owner = next(
                        (o for s, e, o in held if start < e and s < end), None
                    )
                    if owner is not None:
                        found.append((name, owner))
                        break
        return found
    except OverflowError:
        return [(None, sorted({_P}written)[0])]


def {_P}outside({_P}names, {_P}env):
    # The data the loop body reads from outside the function: module-level
    # values and the variables of an enclosing function. Code is left out,
    # told by its type: ``isinstance`` would ask a class for its
    # ``__class__``, running its metaclass.
    import types
    code = (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, type)
    scope = globals()
    return {{
        name: scope[name]
        for name in {_P}names
        if name in scope and name not in {_P}env
        and not issubclass(type(scope[name]), code)
    }}


def {_P}listed({_P}items, {_P}source):
    # (None, ()) when neither what the loop runs over nor the iterator it
    # got is in the table of listable library iterables (``listable`` in
    # library_calls.json); ("", held) when it is and may be listed, held
    # being what the producer reads from; (reason, ()) when it is but may
    # not be: a subclass or attribute from elsewhere, or a shared generator.
    import types
    table = {_LISTABLE!r}

    def name_of(kind):
        return {_P}cls(kind, "__module__") + "." + {_P}cls(kind, "__qualname__")

    def top(kind):
        return {_P}cls(kind, "__module__").split(".")[0]

    for obj in ({_P}source, {_P}items):
        if obj is None:
            continue
        if {_P}isa(obj, types.GeneratorType):
            frame = obj.gi_frame
            if frame is None:
                continue
            key = frame.f_globals.get("__name__", "") + "." + obj.__qualname__
            if key not in table:
                continue
            held = [v for v in frame.f_locals.values()]
            owner = frame.f_locals.get("self")
            package = key.split(".")[0]
            if owner is not None and top(type(owner)) != package:
                return "%s is a %s" % (key, name_of(type(owner))), ()
        else:
            definer = next(
                (
                    c
                    for c in {_P}cls(type(obj), "__mro__")
                    if "__iter__" in {_P}cls(c, "__dict__")
                ),
                None,
            )
            if (
                definer is None
                or name_of(definer) not in table
            ):
                continue
            key = name_of(definer)
            package = key.split(".")[0]
            owner = obj
            # The object, and the array a numpy iterator walks (``a.flat``
            # reads ``a`` as it goes; the iterator is not among a's referents).
            held = [obj]
            if getattr(obj, "base", None) is not None:
                held.append(obj.base)
            if top(type(obj)) != package:
                return "it is a %s" % name_of(type(obj)), ()
            for value in getattr(obj, "__dict__", {{}}).values():
                if top(type(value)) not in (package, "numpy", "builtins"):
                    return (
                        "%s holds a %s" % (name_of(type(obj)), name_of(type(value))),
                        (),
                    )
        if owner is not None:
            held.extend(getattr(owner, "__dict__", {{}}).values())
        if table[key]["reads_at_start"] or {_P}steady_index(obj):
            # What it reads is read as the first item is produced, as
            # listing produces it, or a change to it is seen and the loop
            # run in order goes over it again: the body may reach it.
            held = []
        if table[key]["seeded"] and owner is not None:
            seed = getattr(owner, "random_state", 0)
            if getattr(owner, "shuffle", True) and type(seed) is not int:
                return (
                    "%s draws from random_state=%r, which is not an int, as it "
                    "produces its items" % (key, seed),
                    (),
                )
        return "", tuple(held)
    return None, ()


def {_P}pure_map({_P}mapped):
    # Whether a map's function only reads its arguments: a NumPy array's
    # ``item`` (bound to that array), or a namedtuple class's ``_make``.
    import gc
    import sys
    import types
    numpy = sys.modules.get("numpy")
    for function in gc.get_referents({_P}mapped):
        if type(function) is tuple:
            continue
        if (
            numpy is not None
            and {_P}isa(function, types.BuiltinMethodType)
            and type(getattr(function, "__self__", None)) is numpy.ndarray
            and function.__name__ == "item"
        ):
            return True
        owner = getattr(function, "__self__", None)
        return (
            {_P}isa(function, types.MethodType)
            and {_P}isa(owner, type)
            and issubclass(owner, tuple)
            and hasattr(owner, "_fields")
            and function.__func__.__module__ == "collections"
            and function.__func__.__name__ == "_make"
        )
    return False


def {_P}lazy({_P}items, {_P}env, {_P}read, {_P}source=None):
    # Why the items cannot be listed before the loop starts, or None.
    # A list, a dict, an array can be: looping over one twice gives the same
    # items. A generator cannot in general: it may read what the loop
    # changes, raise half way, print, or never end, and listing it first
    # would move all of that to before the first iteration. Iterators that
    # only walk containers (zip, enumerate, reversed, ...) are safe to list.
    import gc
    import itertools
    import types
    # Asked of the type, not by calling iter(): that would run the object's
    # own code a second time.
    source = {_P}items if {_P}source is None else {_P}source
    if not hasattr(type({_P}items), "__next__"):
        # Not an iterator: an object iterated in C (``opened`` returned it
        # as it is). A loop run in order after the pieces iterates it again
        # when it is one of the types ``again`` names. Any other -- a list
        # or dict subclass, an OrderedDict -- is listed, which gives the
        # items a direct call gets only if the body cannot change it, or
        # anything it holds, as the loop goes (a callback that appends to
        # it, a helper that grows a global). If the body can reach any of
        # it, the loop is not divided, and runs in order over it.
        if {_P}again(source, {_P}items) is not None:
            return None
        return {_P}reaches_source(source, {_P}env, {_P}read)
    walkers = {{
        type(iter([])), type(iter(())), type(iter({{}})), type(iter(set())),
        type(iter(range(0))), type(iter("")), type(iter(b"")),
        type(iter({{}}.values())), type(iter({{}}.items())),
        type(reversed([])), type(reversed(())), type(reversed(range(0))),
        type(reversed({{}})), enumerate, zip, itertools.chain, itertools.islice,
        itertools.product, itertools.permutations, itertools.combinations,
        itertools.zip_longest,
    }}
    reason = (
        "it runs over %s, which produces its items as the loop goes; "
        "wrap it in list(...) if they can all be produced before the first "
        "iteration"
    )
    import types

    def named(obj):
        # What the loop runs over, as the code wrote it: the object asked
        # for its iterator (``df.columns``, a tqdm bar), or a library's
        # generator by its function (``DataFrame.iterrows()``), not the
        # generator inside either.
        if obj is {_P}items and {_P}source is not None and {_P}source is not obj:
            obj = {_P}source
        kind = {_P}cls(type(obj), "__name__")
        if {_P}isa(obj, types.GeneratorType):
            library, _ = {_P}libraries()
            if library(obj.gi_code.co_filename):
                return "%s(), a generator" % obj.__qualname__
        return ("an %s" if kind[:1].lower() in "aeiou" else "a %s") % kind
    # Listing runs the iterator to its end before the first iteration, so it
    # is sound only when nothing it will pull from runs code of its own:
    # every source is a walker above or a plain container, and so on down.
    # ``chain`` pulls from the elements of what it holds (its arguments,
    # or the iterable given to ``from_iterable``), so those are sources
    # too; a generator or any other object there is pulled lazily, and its
    # side effects (or an error half way) would move before the loop.
    views = (type({{}}.keys()), type({{}}.values()), type({{}}.items()))
    unchanging = (tuple, range, str, bytes, frozenset)
    plain = (
        list, tuple, range, str, bytes, bytearray, dict, set, frozenset, *views,
    )
    atoms = (int, float, complex, bool, type(None), str, bytes)
    container_iterators = {{
        type(iter([])), type(iter(())), type(iter({{}})), type(iter(set())),
        type(iter("")), type(iter(b"")), type(iter({{}}.values())),
        type(iter({{}}.items())), type(reversed([])), type(reversed(())),
    }}
    refused, found = {_P}listed({_P}items, {_P}source)
    if refused:
        return (reason % named({_P}items)) + " (%s)" % refused
    held = list(found)
    pending = [] if refused == "" else [({_P}items, False)]
    seen = set()
    while pending:
        obj, elements_are_sources = pending.pop()
        if (id(obj), elements_are_sources) in seen:
            continue
        seen.add((id(obj), elements_are_sources))
        if {_P}isa(obj, type) or any(type(obj) is t for t in atoms):
            # From Python 3.12 the itertools classes are heap types, so an
            # iterator's class is among its referents -- and a class has a
            # ``__next__`` attribute without being an iterator itself.
            continue
        kind = type(obj)
        if elements_are_sources:
            # Something whose elements will each be iterated: it must be a
            # plain container, or an iterator straight over one.
            if any(kind is t for t in container_iterators):
                pending.extend(
                    (r, True) for r in gc.get_referents(obj)
                    if not {_P}isa(r, type)
                )
            elif any(kind is t for t in plain):
                if not any(kind is t for t in unchanging):
                    held.append(obj)
                pending.extend((element, False) for element in obj)  # a dict: its keys
            else:
                return reason % named(obj)
        elif any(kind is t for t in plain):
            # Iterating it runs nothing; its elements are items. It is what
            # they are read from as the loop goes (a list the loop appends
            # to, the dict behind a view), so the body must not reach it.
            # One that cannot change (a tuple, a str) is safe to reach.
            if not any(kind is t for t in unchanging):
                held.append(obj)
            if any(kind is t for t in views):
                held.extend(gc.get_referents(obj))
            continue
        elif any(kind is t for t in walkers):
            sources = kind is itertools.chain
            for r in gc.get_referents(obj):
                if {_P}isa(r, type):
                    continue
                if (
                    (type(r) is tuple or type(r) is list)
                    and not sources
                    and not any(kind is t for t in container_iterators)
                ):
                    # What ``zip``, ``zip_longest``, ``product`` ... hold
                    # their sources in (``zip(gen(), range(8))`` holds both
                    # iterators in a tuple): an iterator there is a source,
                    # so it must itself be one that only walks containers.
                    # Anything else there is an item, or a pool of them.
                    pending.extend(
                        (e, False) for e in r
                        if hasattr(type(e), "__next__") and not {_P}isa(e, type)
                    )
                else:
                    pending.append((r, sources))
        elif kind is map and {_P}pure_map(obj):
            # ``map(array.item, range(n))`` (iterating a Series or an Index)
            # and ``map(Row._make, zip(...))`` (``df.itertuples()``): the
            # function only reads; what it maps over must pass too.
            for r in gc.get_referents(obj):
                if type(r) is tuple:
                    pending.extend((e, False) for e in r)
                elif not {_P}isa(getattr(r, "__self__", None), (type, type(None))):
                    held.append(r.__self__)  # the array ``item`` reads
        else:
            # A library producer the table lists (``enumerate(df.iterrows())``).
            refused, found = {_P}listed(obj, None)
            if refused == "":
                held.extend(found)
                continue
            if (
                obj is {_P}items
                and source is not obj
                and not hasattr(type(source), "__next__")
                and {_P}library_iteration(source, obj)
            ):
                # The iterator a library object hands out when asked (a tqdm
                # bar, a DataLoader): its code is the library's, run once
                # here as a direct call runs it once, and its items are the
                # direct call's unless the body can change the object.
                return {_P}reaches_source(source, {_P}env, {_P}read)
            if refused:
                return (reason % named(obj)) + " (%s)" % refused
            return reason % named(obj)
    # Listable -- unless the body can reach the iterator and advance it, or
    # reach what a listed library producer reads its items from and change
    # it before a later item is produced.
    # An array is reached by its memory too: the body may change a view of
    # it, or the array a Series was made over. np.may_share_memory errs
    # towards "may", which can only refuse more.
    import sys
    numpy = sys.modules.get("numpy")
    atoms_ = (int, float, complex, bool, str, bytes, type(None))
    held = [obj for obj in held if not any(type(obj) is t for t in atoms_)]
    stop = {{id({_P}items): None}}
    stop.update((id(obj), None) for obj in held)
    held_arrays = []
    if numpy is not None and held:
        inside = {{}}
        try:
            {_P}walk(held, False, inside, None)
        except OverflowError:
            return (
                "what %s produces its items from holds too many objects to "
                "check" % named({_P}items)
            )
        held_arrays = [o for o in inside.values() if {_P}isa(o, numpy.ndarray)]
    for name in {_P}read:
        if name in {_P}env:
            reached = {{}}
            try:
                found = {_P}walk([{_P}env[name]], True, reached, stop)
            except OverflowError:
                return (
                    "the loop body reaches too many objects through %s to "
                    "check that none is what %s produces its items from"
                    % (name, named({_P}items))
                )
            if found is None and held_arrays and any(
                {_P}isa(o, numpy.ndarray)
                and any(numpy.may_share_memory(o, h) for h in held_arrays)
                for o in reached.values()
            ):
                found = -1
            if found == id({_P}items):
                return (
                    "the loop body can reach the iterator it runs over (%s), "
                    "so it could take items out of turn" % name
                )
            if found is not None:
                return (
                    "the loop body can reach what %s produces its items from "
                    "(%s), so a change it made could reach a later item"
                    % (named({_P}items), name)
                )
    return None


def {_P}library_iteration({_P}source, {_P}iterator):
    # Whether iterating ``source`` runs only a library's code: its
    # ``__iter__`` and the iterator it returned (a generator's code, or its
    # type's ``__next__``) are both in an installed library. A project's
    # own ``__iter__`` may hand items out once, raise half way, or read
    # what the loop changes; listing it would move that ahead of the loop.
    import types
    library, _ = {_P}libraries()

    def in_library(function):
        code = getattr(function, "__code__", None)
        if code is None:
            # Written in C: the iterator's own, not the project's.
            return True
        return library(code.co_filename)

    method = getattr(type({_P}source), "__iter__", None)
    if method is None or not in_library(method):
        return False
    if {_P}isa({_P}iterator, types.GeneratorType):
        return library({_P}iterator.gi_code.co_filename)
    step = getattr(type({_P}iterator), "__next__", None)
    return step is not None and in_library(step)


def {_P}frames({_P}objects):
    # Why the code among ``objects`` (the functions of this project the
    # loop reaches) reads the call stack or memory by address, or None: a
    # name its code uses that is one of the readers of a module its globals
    # bind (``sys._getframe``), or the reader itself imported by name, or a
    # ``stacklevel=`` it passes. Divided, the frames above an iteration are a
    # worker's and an address is the caller's.
    import sys
    import types
    library, _ = {_P}libraries()
    readers = {_FRAME_READERS!r}

    def used(code, names, constants):
        names.update(code.co_names)
        for const in code.co_consts:
            if {_P}isa(const, types.CodeType):
                used(const, names, constants)
            elif type(const) is tuple:
                constants.update(c for c in const if type(c) is str)
            elif type(const) is str:
                constants.add(const)

    functions = {{
        id(reader): "%s.%s" % (module, name)
        for module, names in readers.items()
        if module in sys.modules
        for name in names
        for reader in (getattr(sys.modules[module], name, None),)
        if reader is not None
    }}
    for obj in {_P}objects:
        if not {_P}isa(obj, types.FunctionType):
            continue
        code = obj.__code__
        if library(code.co_filename):
            continue
        names, constants = set(), set()
        used(code, names, constants)
        space = obj.__globals__
        found = None
        for name in names:
            value = space.get(name)
            if value is None:
                continue
            if id(value) in functions:
                found = functions[id(value)]
                break
            module = getattr(value, "__name__", None)
            if {_P}isa(value, types.ModuleType) and module in readers:
                hit = names.intersection(readers[module])
                if hit:
                    found = "%s.%s" % (module, sorted(hit)[0])
                    break
        if found is None and "stacklevel" in constants:
            found = "a call with stacklevel="
        if found is not None:
            return (
                "%s, which the loop calls, uses %s, which reads the call stack "
                "or memory by address; in a piece those are a worker's, not "
                "this call's" % (obj.__qualname__, found)
            )
    return None


def {_P}watch_warnings({_P}sent):
    # Put the caller's warning filters and defaultaction in place for the
    # piece (``sent``; None leaves the process's own), and watch the
    # iterations observe warnings. Returns ``done()``: it puts back what
    # was there, the first time, and returns, every time, why the piece's
    # observations may not be the direct call's.
    #
    # A warning a "default", "once" or "module" action shows depends on
    # what earlier warnings left in the registries, and a piece starts with
    # none of its earlier iterations'. That matters only to a body that
    # sees which warnings were shown: one that records them
    # (``catch_warnings(record=True)``) or replaces ``showwarning``, while
    # the filters are not headed by a catch-all "always", "error" or
    # "ignore" (which consult no registry). A library entering
    # ``catch_warnings()`` to silence its own warnings is not flagged.
    import builtins
    import warnings
    saved = (warnings.filters[:], warnings.defaultaction)

    class Named(type):
        # A category a job was sent by name (``_named_categories``): a
        # warning's class matches it when that name is in its MRO, whatever
        # copy of the class the piece's code raises.
        def __subclasscheck__(cls, other):
            try:
                mro = type.__getattribute__(other, "__mro__")
            except TypeError:
                return False
            return cls.clustrix_name in {{
                "%s.%s" % (k.__module__, k.__qualname__) for k in mro
            }}

    def compiled(sent):
        # A pattern sent as its text and flags (``_named_categories``).
        if type(sent) is tuple and sent and sent[0] == "clustrix-pattern":
            import re
            return re.compile(sent[1], sent[2])
        return sent

    def category(sent):
        # Rebuilt by clustrix's tag only (``_named_categories``): a builtin
        # class is as it was sent.
        if type(sent) is tuple and sent and sent[0] == "clustrix-categories":
            return tuple(category(member) for member in sent[1])
        if type(sent) is not tuple or not sent or sent[0] != "clustrix-category":
            return sent
        _, name, mro = sent
        # Its nearest builtin base, which every warning category has.
        base = next((
            getattr(builtins, entry[len("builtins."):]) for entry in mro
            if entry.startswith("builtins.")
            and isinstance(getattr(builtins, entry[len("builtins."):], None), type)
            and issubclass(getattr(builtins, entry[len("builtins."):]), Warning)
        ), Warning)
        return Named(name.rpartition(".")[2], (base,), {{"clustrix_name": name}})

    if {_P}sent is not None:
        # resetwarnings() tells the machinery the filters changed, so a
        # registry an earlier task of this process filled is stale.
        warnings.resetwarnings()
        warnings.filters[:] = [
            (entry[0], compiled(entry[1]), category(entry[2]), compiled(entry[3]),
             entry[4])
            for entry in {_P}sent[0]
        ]
        warnings.defaultaction = {_P}sent[1]
    reasons = []
    original = warnings.catch_warnings

    def catch_all():
        if not warnings.filters:
            return False
        action, message, category, module, lineno = warnings.filters[0]
        return (
            action in ("always", "error", "ignore")
            and (message is None or message.pattern == "")
            and category is Warning
            and (module is None or module.pattern == "")
            and lineno == 0
        )

    def registered():
        actions = [entry[0] for entry in warnings.filters]
        actions.append(warnings.defaultaction)
        return any(action in ("default", "once", "module") for action in actions)

    class watched(original):
        def __enter__(self):
            self._cx_shown = warnings.showwarning
            return super().__enter__()

        def __exit__(self, *exc_info):
            observed = getattr(self, "_record", False) or (
                warnings.showwarning is not self._cx_shown
            )
            if observed and not catch_all() and registered() and not reasons:
                reasons.append(
                    "which warnings it saw (it recorded them, or replaced "
                    "showwarning, under filters that show a warning once): "
                    "a piece does not start from what the warnings before "
                    "it left"
                )
            return super().__exit__(*exc_info)

    warnings.catch_warnings = watched
    restored = []

    def done():
        if not restored:
            restored.append(True)
            warnings.catch_warnings = original
            if {_P}sent is not None:
                warnings.resetwarnings()
                warnings.filters[:] = saved[0]
                warnings.defaultaction = saved[1]
        return list(reasons)

    return done


def {_P}probes():
    # What the libraries loaded here keep for the whole process and any code
    # can set: {{(module, setting): (value, default)}}, each read by the
    # module's own getter. Compared around a piece's loop, since a change is
    # lost with the piece, and with the caller's before it. ``default`` is
    # what a process that has just loaded the module has; None means the
    # caller's is not compared (it is each process's own).
    import sys
    loaded = sys.modules.get
    found = {{("", "modules"): (frozenset(sys.modules), None)}}

    def read(module, setting, getter, default):
        try:
            value = repr(getter())
        except Exception as error:
            value = "unreadable: " + {_P}cls(type(error), "__name__")
        found[module, setting] = (value, None if default is None else repr(default))

    calendar = loaded("calendar")
    if calendar is not None:
        read("calendar", "firstweekday", calendar.firstweekday, 0)
    zoneinfo = loaded("zoneinfo")
    if zoneinfo is not None:
        read("zoneinfo", "TZPATH", lambda: zoneinfo.TZPATH, None)
    socket = loaded("socket")
    if socket is not None:
        read("socket", "default timeout", socket.getdefaulttimeout, "None")
        found["socket", "default timeout"] = (
            found["socket", "default timeout"][0], "None"
        )
    numpy = loaded("numpy")
    if numpy is not None:
        read("numpy", "bufsize", numpy.getbufsize, 8192)
        base = getattr(loaded("numpy.polynomial._polybase"), "ABCPolyBase", None)
        if base is not None:
            read("numpy.polynomial._polybase", "print style",
                 lambda: base._use_unicode, sys.platform != "win32")
    special = loaded("scipy.special")
    if special is not None:
        read("scipy.special", "errors",
             lambda: [
                 (name, action) for name, action in sorted(special.geterr().items())
                 if action != ("raise" if name == "memory" else "ignore")
             ], [])
    matplotlib = loaded("matplotlib")
    if matplotlib is not None and "matplotlib.rcsetup" in sys.modules:
        read("matplotlib", "interactive", matplotlib.is_interactive, None)
        read("matplotlib", "rcParams",
             # Not the backend, which is found when it is first asked for.
             lambda: hash(repr(sorted(
                 item for item in dict.items(matplotlib.rcParams)
                 if item[0] != "backend"
             ))), None)
    config = loaded("sklearn._config")
    if config is not None:
        plain = {{
            "assume_finite": False, "enable_metadata_routing": False,
            "transform_output": "default", "array_api_dispatch": False,
            "skip_parameter_validation": False,
        }}
        read("sklearn._config", "configuration", lambda: [
            (name, value) for name, value in sorted(config.get_config().items())
            if name in plain and value != plain[name]
        ], [])
    torch = loaded("torch")
    if torch is not None and hasattr(torch, "is_grad_enabled"):
        read("torch", "gradients", torch.is_grad_enabled, True)
        read("torch", "inference mode", torch.is_inference_mode_enabled, False)
        read("torch", "deterministic algorithms",
             torch.are_deterministic_algorithms_enabled, False)
        read("torch", "default device", lambda: str(torch.get_default_device()), "cpu")
        module = loaded("torch.nn.modules.module")
        if module is not None:
            read("torch.nn.modules.module", "hooks for every module", lambda: sum(
                len(held) for name, held in vars(module).items()
                if name.startswith("_global_") and isinstance(held, dict)
            ), 0)
        drawn = loaded("torch.distributions.distribution")
        if drawn is not None:
            read("torch.distributions.distribution", "argument checks",
                 lambda: drawn.Distribution._validate_args, __debug__)
    logging = loaded("logging")
    if logging is not None:
        # A process's own: a worker has none of the caller's handlers.
        for name, held in list(logging.Logger.manager.loggerDict.items()):
            if isinstance(held, logging.Logger):
                found["logging", name] = (
                    (held.level, held.propagate, held.disabled,
                     len(held.handlers), len(held.filters)), None,
                )
        root = logging.getLogger()
        found["logging", "root"] = (
            (root.level, root.propagate, root.disabled, len(root.handlers),
             len(root.filters), logging.root.manager.disable), None,
        )
    return found


def {_P}unlike_caller({_P}sent):
    # The settings of ``probes`` that are not the caller's here, before the
    # loop: ``sent`` holds the caller's that are not their module's default.
    # A module the caller set something of is loaded, to read its own.
    import importlib
    for module, _ in {_P}sent:
        importlib.import_module(module)
    here = {{
        key: value for key, (value, default) in {_P}probes().items()
        if default is not None and value != default
    }}
    return sorted(
        "%s's %s" % key for key in set(here) | set({_P}sent)
        if here.get(key) != {_P}sent.get(key)
    )


def {_P}probes_changed({_P}before):
    # The settings a loop changed since ``before``, by name. One of a module
    # it loaded is compared with that module's default, and a logger a
    # library made when it was loaded is the library's own.
    import sys
    library = {_P}libraries()[0]
    found = []
    for key, (value, default) in {_P}probes().items():
        module, setting = key
        if not module:
            continue
        if key in {_P}before:
            changed = value != {_P}before[key][0]
        elif module == "logging":
            home = setting.split(".")[0]
            place = getattr(sys.modules.get(home), "__file__", None)
            changed = value != (0, True, False, 0, 0) and not (
                home not in {_P}before["", "modules"][0]
                and type(place) is str
                and library(place)
            )
        else:
            changed = default is not None and value != default
        if changed:
            found.append(
                "the logger %r" % setting if module == "logging"
                else "%s's %s" % (module, setting)
            )
    return sorted(found)


def {_P}apply_settings({_P}sent):
    # Put the caller's library settings in place for the piece (``sent``,
    # from ``_library_settings``; None leaves the process's own) and return
    # ``done()``, which puts back what was there: a worker kept between
    # calls runs the next call's pieces under that call's settings. A
    # setting that cannot be applied raises RuntimeError({_UNLOADABLE!r} ...)
    # before any iteration runs, and the loop runs in order.
    import decimal
    import importlib
    import sys
    import warnings
    sent = {_P}sent or {{}}
    saved = []

    def restore(saved):
        for kind, value in reversed(saved):
            if kind == "numpy":
                numpy = sys.modules["numpy"]
                numpy.seterr(**value[0])
                numpy.set_printoptions(**value[1])
            elif kind == "decimal":
                decimal.setcontext(value)
            elif kind == "recursion":
                sys.setrecursionlimit(value)
            elif kind == "digits":
                sys.set_int_max_str_digits(value)
            elif kind == "locale":
                import locale
                for category, setting in value.items():
                    locale.setlocale(getattr(locale, category), setting)
            elif kind == "pandas":
                pandas = sys.modules["pandas"]
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for key, setting in value.items():
                        pandas.set_option(key, setting)
            elif kind == "matplotlib":
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    sys.modules["matplotlib"].rcParams.update(value)
            elif kind == "torch":
                sys.modules["torch"].set_default_dtype(value)
        saved.clear()

    def installed(name):
        # A library this process cannot import computes nothing here: its
        # settings are left out, and code that imports it fails as it would.
        import importlib.util
        return name in sys.modules or importlib.util.find_spec(name) is not None

    trying = "NumPy"
    try:
        # A library by a computed name: a static import would make it a
        # requirement of every job that runs a divided loop.
        if "numpy" in sent and installed("numpy"):
            numpy = importlib.import_module("numpy")
            saved.append(("numpy", (numpy.geterr(), numpy.get_printoptions())))
            numpy.seterr(**sent["numpy"][0])
            numpy.set_printoptions(**sent["numpy"][1])
        trying = "decimal"
        if "decimal" in sent:
            saved.append(("decimal", decimal.getcontext()))
            fields = dict(sent["decimal"])
            signals = {{
                kind: [getattr(decimal, name) for name in fields.pop(kind)]
                for kind in ("flags", "traps")
            }}
            decimal.setcontext(decimal.Context(**fields, **signals))
        trying = "sys"
        if "sys" in sent:
            limit, digits = sent["sys"]
            if limit != sys.getrecursionlimit():
                saved.append(("recursion", sys.getrecursionlimit()))
                sys.setrecursionlimit(limit)
            if digits is not None and digits != sys.get_int_max_str_digits():
                saved.append(("digits", sys.get_int_max_str_digits()))
                sys.set_int_max_str_digits(digits)
        trying = "locale"
        if "locale" in sent:
            import locale
            before = {{}}
            saved.append(("locale", before))
            for category, setting in sent["locale"].items():
                current = locale.setlocale(getattr(locale, category))
                if current != setting:
                    before[category] = current
                    locale.setlocale(getattr(locale, category), setting)
        trying = "pandas"
        if "pandas" in sent and installed("pandas"):
            pandas = importlib.import_module("pandas")
            before = {{}}
            saved.append(("pandas", before))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for key, setting in sent["pandas"].items():
                    before[key] = pandas.get_option(key)
                    pandas.set_option(key, setting)
        trying = "matplotlib"
        if "matplotlib" in sent and installed("matplotlib"):
            matplotlib = importlib.import_module("matplotlib")
            params = matplotlib.rcParams
            saved.append((
                "matplotlib",
                {{key: dict.__getitem__(params, key) for key in sent["matplotlib"]}},
            ))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                params.update(sent["matplotlib"])
        trying = "torch"
        if "torch" in sent and installed("torch"):
            torch = importlib.import_module("torch")
            saved.append(("torch", torch.get_default_dtype()))
            torch.set_default_dtype(getattr(torch, sent["torch"]))
    except Exception as error:
        restore(saved)
        raise RuntimeError(
            {_UNLOADABLE!r} + "its %s settings cannot be made the caller's there "
            "(%s)" % (trying, {_P}cls(type(error), "__name__"))
        ) from None

    def done():
        restore(saved)
        return []

    return done


def {_P}global_index():
    # {{id: [(module, path), ...]}} for every object that is the value of a
    # global of a module loaded here (path ``(name,)``), or of an attribute
    # of a class such a module defines (``(class, name)``): what a piece is
    # sent of these travels as a reference to them, so ``x is m.MISSING``
    # holds where it runs as it does here. Numbers and strings (no
    # identity worth keeping), modules, classes and functions (which
    # pickle by name already) are not indexed; nor is ``__main__``, which
    # a worker does not have; nor a tuple or frozenset of such values (the
    # empty tuple is one object that thousands of class attributes hold,
    # and no code tells such values apart by identity).
    import sys
    import types

    def valued(value):
        return {_P}plain(value) or (
            (type(value) is tuple or type(value) is frozenset)
            and {_P}all_plain(value)
        )

    named = (
        types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType,
        types.MethodType, types.MethodWrapperType, types.MethodDescriptorType,
        types.WrapperDescriptorType, types.GetSetDescriptorType,
        types.MemberDescriptorType, staticmethod, classmethod, property,
    )
    index = {{}}
    for module_name, module in list(sys.modules.items()):
        if (
            module is None
            or module_name in ("__main__", "__mp_main__")
            or getattr(module, "__spec__", None) is None
        ):
            continue
        try:
            space = dict(vars(module))
        except TypeError:
            continue
        for key, value in space.items():
            if type(key) is not str or key.startswith("__"):
                continue
            if {_P}isa(value, type):
                if (
                    {_P}cls(value, "__module__") == module_name
                    and {_P}cls(value, "__flags__") & 512
                ):
                    for attribute, held in list({_P}cls(value, "__dict__").items()):
                        if (
                            type(attribute) is str
                            and not attribute.startswith("__")
                            and not valued(held)
                            and not {_P}isa(held, named)
                        ):
                            index.setdefault(id(held), []).append(
                                (module_name, (key, attribute))
                            )
                continue
            if valued(value) or {_P}isa(value, named):
                continue
            index.setdefault(id(value), []).append((module_name, (key,)))
    return index


def {_P}global_state({_P}value, {_P}limit={_STATE_LIMIT}, {_P}code=True):
    # The state digest of a module's global: a function by what it is
    # (where its code is defined, the code itself, its defaults and what its
    # closure holds), not by its pickle, which names it and nothing else --
    # so ``hm.LOSS = hm.loss_b`` and a changed default are both seen.
    # The code is printed field by field, a nested code object by its own
    # print: its repr holds its address, and a frozenset constant's its
    # process's hash order. Without ``code``, a function's code is left out
    # (``module_globals``' lax digests, "lax:"; see ``lax_state``).
    import hashlib
    import types
    value = {_P}value
    named = {_P}named(value)
    if named is not None:
        return named
    if type(value) is staticmethod or type(value) is classmethod:
        # In a class's __dict__: by the function it wraps.
        inner = {_P}global_state(value.__func__, {_P}limit, {_P}code)
        return None if inner is None else "%s %s" % (type(value).__name__, inner)
    if type(value) is property:
        parts = [
            {_P}global_state(part, {_P}limit, {_P}code) if part is not None else "-"
            for part in (value.fget, value.fset, value.fdel)
        ]
        return None if None in parts else "property " + " ".join(parts)
    if type(value) is not types.FunctionType:
        return {_P}state(value, {_P}limit)

    def constant(c):
        if type(c) is types.CodeType:
            return code_print(c)
        if type(c) is frozenset:
            return "frozenset(%s)" % sorted(constant(e) for e in c)
        if type(c) is tuple:
            return "(%s)" % ",".join(constant(e) for e in c)
        return repr(c)

    def code_print(code):
        return "code(%r,%r,%r,%r,%s,%r,%r)" % (
            getattr(code, "co_qualname", code.co_name),  # 3.11+
            code.co_filename, code.co_firstlineno,
            code.co_code, constant(code.co_consts), code.co_names,
            code.co_varnames,
        )

    digest = hashlib.sha1(("function %s %s " % (
        value.__module__, value.__qualname__
    )).encode())
    if {_P}code:
        digest.update(code_print(value.__code__).encode())
    cells = []
    for cell in value.__closure__ or ():
        try:
            cells.append(cell.cell_contents)
        except ValueError:
            cells.append(("empty cell",))
    held = (value.__defaults__, value.__kwdefaults__, tuple(cells))
    if any(held):
        held_state = {_P}state(held)
        if held_state is None:
            return None
        digest.update(held_state.encode())
    return digest.hexdigest()


def {_P}named(value):
    # A class, a module or a builtin function (not one bound to an object):
    # what it is, by its name -- pickled by name too, so a piece's module
    # holding another under that global is given the caller's. None for
    # anything else.
    import types
    if {_P}isa(value, types.ModuleType):
        return "named module %s" % (getattr(value, "__name__", None),)
    if {_P}isa(value, type):
        return "named class %s %s" % (
            {_P}cls(value, "__module__"), {_P}cls(value, "__qualname__"),
        )
    if type(value) is types.BuiltinFunctionType and (
        value.__self__ is None or {_P}isa(value.__self__, types.ModuleType)
    ):
        return "named builtin %s %s" % (
            getattr(value, "__module__", None), value.__qualname__,
        )
    return None


def {_P}lax_state({_P}value, {_P}like=None, {_P}limit={_STATE_LIMIT}):
    # The digest of a module's global to compare with ``like``, made the
    # way ``like`` was. A global the loop does not reach as an object is
    # digested without its functions' code ("lax:"): a module whose code is
    # changed as it is imported (pytest rewrites a test module's asserts)
    # would otherwise differ in every fresh process; a function rebound to
    # another (``hm.LOSS = hm.loss_b``), or given other defaults, still
    # differs. A function whose code was edited in its file after the
    # caller imported it is seen only when the loop reaches its module.
    if {_P}like is None or {_P}like.startswith("lax:"):
        digest = {_P}global_state({_P}value, {_P}limit, False)
        return None if digest is None else "lax:" + digest
    return {_P}global_state({_P}value, {_P}limit)


def {_P}module_names({_P}objects):
    # The names of the modules among ``objects``.
    import types
    return frozenset(
        obj.__name__ for obj in {_P}objects
        if {_P}isa(obj, types.ModuleType) and type(obj.__name__) is str
    )


def {_P}module_globals(
    {_P}reached=frozenset(), {_P}only=None, {_P}exclude=None, {_P}names=None
):
    # Every global of every module of the caller's project that is loaded
    # here, and every attribute of a class such a module defines: a piece
    # compares each with what its own process holds and puts the caller's
    # in its place where it differs (``unpack``), however the loop reads it
    # (``getattr``, ``vars``, ``sys.modules``, ``importlib``, a rebound
    # function). Returns ([(bindings, value, digest)], why). A value that cannot be
    # compared (more than {_STATE_LIMIT} objects, or one that cannot be
    # read) in a module the loop reaches as an object (``reached``: handed
    # it, or a value it reaches holds it) is ``why``, and the loop runs in
    # order; in any other module it is left out -- as is one of more than
    # {_LAX_LIMIT} objects -- and a piece reads its own process's value:
    # reached only by a name computed at run time, it is among what no
    # check sees. A class or a builtin function is compared by its name.
    # Not compared: a module, and left as the piece's process has them: a
    # value a library module holds too (the library's state), other than a
    # function, and what is the process's own by nature -- locks, threads,
    # context variables, loggers and their handlers, an ABC's caches.
    # Only the modules in ``only`` (and ``reached``) when it is given, none
    # of those in ``exclude``; the names of the modules read are appended
    # to ``names`` when it is given.
    import logging
    import sys
    import threading
    import types
    library, _ = {_P}libraries()
    import contextvars
    own = (
        contextvars.ContextVar,
        types.ModuleType, type, threading.Thread, threading.Event,
        threading.Condition, threading.Semaphore, threading.local,
        logging.Logger, logging.Handler, logging.PlaceHolder, logging.Manager,
        type(threading.Lock()), type(threading.RLock()),
    )
    project = []
    library_held = set()
    import os
    for name, module in list(sys.modules.items()):
        filename = getattr(module, "__file__", None)
        if module is None or name in ("__main__", "__mp_main__"):
            continue
        # A module whose file is not a real path (``torch.ops``'s is
        # "_ops.py") is not taken for one of the project's.
        if (
            type(filename) is not str
            or not os.path.isabs(filename)
            or library(filename)
        ):
            try:
                library_held.update(map(id, dict(vars(module)).values()))
            except TypeError:
                pass
            continue
        if {_P}only is not None and name not in {_P}only and name not in {_P}reached:
            continue
        if {_P}exclude is not None and name in {_P}exclude:
            continue
        project.append((name, module))
        if {_P}names is not None:
            {_P}names.append(name)
    grouped = {{}}
    found = []

    def add(binding, value):
        # A class, a builtin function, a function: compared by what it is
        # (``global_state``), wherever else it is held. Not a module: a
        # package's submodules are its attributes only where they were
        # imported, and pytest binds ``@py_builtins`` in what it rewrites.
        by_name = not {_P}isa(value, types.ModuleType) and (
            {_P}named(value) is not None or type(value) is types.FunctionType
        )
        if {_P}isa(value, own) and not by_name:
            return
        if any(
            type(value) is t
            for t in (int, float, complex, str, bytes, bool, type(None))
        ):
            # Compared by value: a small int or an interned string is one
            # object shared with whatever else holds it.
            found.append(([binding], value))
        elif id(value) in library_held and not by_name:
            return
        elif id(value) in grouped:
            grouped[id(value)][0].append(binding)
        else:
            grouped[id(value)] = ([binding], value)
            found.append(grouped[id(value)])

    for name, module in project:
        try:
            space = dict(vars(module))
        except TypeError:
            continue
        for key, value in space.items():
            if type(key) is not str or key.startswith("__"):
                continue
            if {_P}isa(value, type):
                add((name, (key,)), value)
                if {_P}cls(value, "__module__") != name:
                    continue
                for attribute, held in list({_P}cls(value, "__dict__").items()):
                    if (
                        type(attribute) is str
                        and not attribute.startswith("__")
                        and not attribute.startswith("_abc_")
                        and not {_P}isa(held, (
                            types.MemberDescriptorType,
                            types.GetSetDescriptorType,
                        ))
                    ):
                        add((name, (key, attribute)), held)
                continue
            add((name, (key,)), value)
    compared = []
    import warnings
    for bindings, value in found:
        reached = any(name in {_P}reached for name, _ in bindings)
        # A module the loop does not reach as an object is compared within
        # a smaller budget ({_LAX_LIMIT} objects a value): every call digests
        # every global of every such module, and a big one would cost each
        # call what digesting it costs. A container longer than that is not
        # digested at all.
        limit = {_STATE_LIMIT} if reached else {_LAX_LIMIT}
        if not reached:
            try:
                if (
                    {_P}isa(value, (list, tuple, dict, set, frozenset))
                    and len(value) > limit
                ):
                    continue
            except Exception:
                pass
        # What digesting a value warns (itertools' pickling is deprecated)
        # is not the loop's warning.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if reached:
                digest = {_P}global_state(value, limit)
            else:
                digest = {_P}lax_state(value, None, limit)
        if digest is not None:
            compared.append((tuple(bindings), value, digest))
            continue
        if not reached:
            continue
        why = []
        {_P}state(value, {_P}why=why)
        return [], "%s.%s (a %s) %s, so it could not be compared with a piece's" % (
            bindings[0][0], ".".join(bindings[0][1]),
            {_P}cls(type(value), "__name__"),
            why[0] if why else "cannot be read",
        )
    return compared, None


def {_P}packing(
    {_P}env, {_P}chunks, {_P}reached=frozenset(), {_P}only=None, {_P}reads=None,
    {_P}local=True,
):
    # What the pieces are sent in place of ``env`` and each chunk, so that
    # an object a module's global holds here (``hm.MISSING``, a class's
    # ``END``, ``dataclasses.MISSING``) is that module's object where the
    # piece runs, as ``x is hm.MISSING`` needs; and so that each global of
    # the caller's project modules (``module_globals``) is what it is here.
    # Each such object is written as a reference into one table (bindings,
    # state digest, the object pickled by value when no bigger than
    # {_SHIP_LIMIT} bytes), and a piece loads the table before anything of
    # it runs (``unpack``), so a piece that cannot is found before any
    # piece has run.
    #
    # The table is worked out here, before anything is sent, by pickling
    # ``env`` and the chunks once without their arrays' data; the bytes a
    # piece is sent are made when the backend pickles it (``__reduce__``),
    # under whatever it pickles with -- a job's project modules by value.
    # ``env`` and ``chunks`` come back as they are when nothing in them or
    # in the project's modules is such an object, or when they cannot be
    # pickled here (the backend says why). Returns (env, chunks, why):
    # ``why`` says why the loop cannot be divided, and then it runs in
    # order before anything has run.
    #
    # What leaves this process (``local`` False: an ssh/slurm/HF job, whose
    # inputs are written to disk there): what the values sent hold, and the
    # module globals the loop's code reads as such (``reads``: exact
    # (module, path) pairs, ``parallelize._exact_reads``) -- by value.
    # Nothing else: no other global, no digest of anything, no key. The job reports digests of its own
    # project modules' globals (``uncovered``), compared here after it ran.
    # A local worker, this machine and user, is sent every covered global,
    # its digests keyed with a key made for this call (``keyed``), through
    # its pipe.
    import io
    import os
    import pickle
    import sys
    import types
    key = os.urandom(32) if {_P}local else None

    def read(bindings):
        return {_P}reads is not None and any(
            (name, tuple(path)) in {_P}reads for name, path in bindings
        )

    try:
        from cloudpickle import Pickler as base
    except ImportError:
        base = pickle.Pickler
    plain = {_P}plain
    # Each NaN met, by id: a piece makes one for each, so that two
    # references to one here are to one there.
    nans = {{}}
    index = {_P}global_index()
    state = {_P}global_state
    like = {_P}lax_state
    unpack = {_P}unpack
    same = {_P}same
    numpy = sys.modules.get("numpy")
    ndarray = numpy.ndarray if numpy is not None else ()
    # Bound here: a name with two leading underscores is mangled inside a
    # class body.
    is_a = {_P}isa
    # [(bindings, object, required)]. ``required``: "sent" for an object
    # the values a piece is sent hold, which it must load; "reached" for a
    # global of a module the loop reaches as an object, which it must load
    # where that module exists; "" for any other global, put in place where
    # it can be (``unpack``).
    found = []
    numbers = {{}}  # id(object) -> its number in ``found``
    rank = {{"": 0, "reached": 1, "sent": 2}}

    class Back(pickle.Unpickler):
        # The round trip checked here: a nested reference is the object.
        def persistent_load(self, token):
            return found[token[1]][1]

    by_name = (type({_P}isa), staticmethod, classmethod, property)

    def note(bindings, obj, required, digest=None):
        # The number of ``obj`` in the table, or None when its state cannot
        # be digested or its pickle does not keep it.
        key = None if plain(obj) else id(obj)
        if key is not None and key in numbers:
            number = numbers[key]
            if number is not None and rank[required] > rank[found[number][3]]:
                digest = found[number][2]
                if digest.startswith("lax:"):
                    # Held by what is sent: compared with its code too.
                    digest = state(obj)
                    if digest is None:
                        return None
                found[number] = (*found[number][:2], digest, required)
            return number
        if digest is None:
            digest = state(obj)
        number = None
        if digest is not None:
            if type(obj) in (float, complex) or plain(obj) or any(
                type(obj) is t for t in by_name
            ):
                # A value; or a function, or one a class wraps, which is
                # digested by its code (``global_state``), not its pickle.
                kept = True
            else:
                try:
                    copy = Back(io.BytesIO(Discover.dumps(
                        obj, obj, "",
                        (
                            "row",
                            "%s.%s" % (bindings[0][0], ".".join(bindings[0][1])),
                            required == "sent" or read(bindings),
                        ),
                    ))).load()
                    kept = like(copy, digest) == digest
                except Exception:
                    kept = False
            if kept:
                number = len(found)
                found.append((bindings, obj, digest, required))
        if key is not None:
            numbers[key] = number
        return number

    # [(part, the objects it pickled by id, or None)]: what each of the env,
    # each chunk and each row pickles by value, to find an object two of
    # them hold where one is a row the loop reads by name or the values
    # sent hold (``shared``).
    parts = []

    class Discover(base):
        # Pickles to nothing but the references it meets; an array's data
        # is not copied (an object array is: it can hold a sentinel).
        def __init__(self, file, skip=None, sent=""):
            super().__init__(file, protocol=4)
            self.skip = skip
            self.sent = sent

        @classmethod
        def dumps(cls, obj, skip, sent="", part=None):
            buffer = io.BytesIO()
            pickler = cls(buffer, skip, sent)
            pickler.dump(obj)
            if part is not None:
                try:
                    memo = {{
                        key: value[1] for key, value in pickler.memo.copy().items()
                    }}
                except Exception:
                    memo = None
                parts.append((part, memo))
            return buffer.getvalue()

        def persistent_id(self, obj):
            if plain(obj) or obj is self.skip:
                return None
            bindings = index.get(id(obj))
            if bindings:
                number = note(tuple(bindings), obj, self.sent)
                if number is not None:
                    return ("clustrix-ref", number)
            elif type(obj) is float or type(obj) is complex:
                nans.setdefault(id(obj), (len(nans), obj))
            elif self.sent and ndarray and is_a(obj, ndarray):
                if not obj.dtype.hasobject:
                    return ("array",)
            return None

    import warnings
    # The globals of ``only``'s project modules (every one when None): a
    # piece reports those of any other it has (``uncovered``).
    forced, why = {_P}module_globals({_P}reached, {_P}only)
    if why is not None:
        return {_P}env, {_P}chunks, why
    for bindings, obj, digest in forced:
        reached = any(name in {_P}reached for name, _ in bindings)
        if not {_P}local and not read(bindings):
            continue
        if not plain(obj):
            bindings = tuple(dict.fromkeys(bindings + tuple(index.get(id(obj), ()))))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            number = note(bindings, obj, "reached" if reached else "", digest)
        if number is None and reached:
            return {_P}env, {_P}chunks, (
                "%s.%s (a %s) does not keep its state when pickled, so it could "
                "not be compared with a piece's" % (
                    bindings[0][0], ".".join(bindings[0][1]),
                    {_P}cls(type(obj), "__name__"),
                )
            )
    try:
        # What pickling a value warns (itertools' pickling is deprecated) is
        # not the loop's warning; the backend's own pickling reports it.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            Discover.dumps({_P}env, {_P}env, "sent", ("env",))
            for position, chunk in enumerate({_P}chunks):
                Discover.dumps(chunk, chunk, "sent", ("chunk", position))
    except Exception:
        return {_P}env, {_P}chunks, None
    if not found and not nans:
        return {_P}env, {_P}chunks, None
    why = {_P}shared(parts, {_P}local)
    if why is not None:
        return {_P}env, {_P}chunks, why
    objects = [entry[1] for entry in found]
    library_class = {_P}libraries()[1]

    def library_s_own(obj):
        # A library's class or builtin function, found under its own name:
        # what is sent names it so. As a reference to a project module's
        # global that happens to hold it (an enum's ``_member_type_`` is
        # ``object``), it had a piece import that module.
        if {_P}isa(obj, type):
            if not library_class(obj):
                return False
            module = {_P}cls(obj, "__module__")
            qualname = {_P}cls(obj, "__qualname__")
        elif type(obj) is types.BuiltinFunctionType and obj.__self__ is not None:
            module = getattr(obj.__self__, "__name__", None)
            qualname = obj.__qualname__
        else:
            return False
        place = sys.modules.get(module) if type(module) is str else None
        for part in str(qualname).split("."):
            place = getattr(place, part, None)
        return place is obj

    # The objects a reference stands for, by id.
    numbered = {{
        id(obj): n for n, obj in enumerate(objects)
        if not plain(obj) and not library_s_own(obj)
    }}
    made = []  # the table, made once, at the first pickling

    class Send(base):
        def __init__(self, file, skip=()):
            super().__init__(file, protocol=4)
            self.skip = skip if type(skip) is tuple else (skip,)

        def persistent_id(self, obj):
            if plain(obj) or any(obj is s for s in self.skip):
                return None
            number = numbered.get(id(obj))
            if number is not None:
                return ("clustrix-ref", number)
            if type(obj) is float or type(obj) is complex:
                number = nans.setdefault(id(obj), (len(nans), obj))[0]
                return ("clustrix-nan", number, repr(obj), type(obj) is float)
            return None

    def dumps(obj, skip):
        buffer = io.BytesIO()
        Send(buffer, skip).dump(obj)
        return buffer.getvalue()

    def defined_there(bindings, obj):
        # A class, or a function with no defaults or closure, that a module
        # the loop does not reach defines under this very name: its digest
        # is its name, so a piece's process importing that module has it
        # as it is here, and pickling it for every call (every project
        # module's definitions) is what the call would wait for.
        if type(obj) is types.FunctionType:
            if obj.__defaults__ or obj.__kwdefaults__ or obj.__closure__:
                return False
        elif not {_P}isa(obj, type):
            return False
        module = {_P}cls(obj, "__module__") if {_P}isa(obj, type) else obj.__module__
        qualname = (
            {_P}cls(obj, "__qualname__") if {_P}isa(obj, type) else obj.__qualname__
        )
        return any(
            binding[0] == module and tuple(binding[1]) == (qualname,)
            for binding in bindings
        )

    def row(bindings, obj, digest, required):
        # Sent by its digest alone when its pickle is too big, or when it
        # cannot be pickled (a piece whose own differs is then not run).
        if not {_P}local:
            # A job is sent a module's global only as its value, and no
            # digest of anything: what it is not sent, its own module's
            # value stands for, which it reports (``uncovered``, ``unlike``)
            # for the caller to compare after it ran.
            try:
                by_value = dumps(obj, obj)
            except Exception:
                by_value = None
            if by_value is None or len(by_value) > {_SHIP_LIMIT}:
                return (
                    bindings, None, None, required if required == "sent" else "dropped"
                )
            return (bindings, None, by_value, required)
        digest = {_P}keyed(key, digest)
        if not required and defined_there(bindings, obj):
            return (bindings, digest, None, required)
        try:
            by_value = dumps(obj, obj)
        except Exception:
            by_value = None
        if by_value is not None and len(by_value) > (
            {_SHIP_LIMIT} if required else {_LAX_SHIP_LIMIT}
        ):
            by_value = None
        return (bindings, digest, by_value, required)

    # Made here, where what pickling a value warns can be kept from the
    # caller's warnings. An object the values sent hold is pickled again
    # when they are, under what the backend pickles with (a job's project
    # modules by value): where its module is missing, that copy is the one
    # the piece uses. A job's every row is made then: a function or class
    # it is sent from a project module the host cannot import is pickled
    # as the job's own payload pickles that module -- embedded where the
    # payload embeds it, by name where the payload names it -- never more.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        rows = [row(*entry) for entry in found] if {_P}local else []

    def table():
        if not made:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                made.append((key, tuple(
                    row(*entry)
                    if entry[3] == "sent" or not {_P}local
                    else rows[number]
                    for number, entry in enumerate(found)
                )))
        return made[0]

    # The objects the table's references loaded, by number: a piece's env
    # and items are pickled in one argument pickle (a local worker's task,
    # a job's arguments), so this dict is one object there.
    loaded = {{}}

    # What the backend is handed is still a mapping and sequences, with the
    # same entries (``map_chunks(body, env, chunks)``). Pickled, the env is
    # ``slot``, an empty dict; each piece's items are ``unpack`` of one
    # pickle of the env and the items together -- one memo, so an object
    # both hold is one object -- which fills that piece's ``slot`` with the
    # env and returns the items. Both are in the piece's one argument
    # pickle, so ``slot`` is one dict there.
    class PackedEnv(dict):
        clustrix_packed = True
        env = True

        def __init__(self, value, slot):
            dict.__init__(self, value)
            self.value = value
            self.slot = slot

        def kept(self):
            # Here, the objects the references name are the caller's own.
            return dict(self.value, **{{{_REFS!r}: tuple(objects)}})

        def __reduce__(self):
            return (same, (self.slot,))

    class PackedItems(list):
        clustrix_packed = True
        env = False

        def __init__(self, value, env, slot):
            list.__init__(self, value)
            self.value = value
            self.env_value = env
            self.slot = slot

        def kept(self):
            return self.value

        def __reduce__(self):
            pair = (self.env_value, self.value)
            return (
                unpack,
                (
                    dumps(pair, (pair, self.env_value, self.value)),
                    table(),
                    loaded,
                    self.slot,
                ),
            )

    slot = {{{_SLOT!r}: False}}
    return (
        PackedEnv({_P}env, slot),
        [PackedItems(chunk, {_P}env, slot) for chunk in {_P}chunks],
        None,
    )


def {_P}unpacked({_P}value):
    # A value ``packing`` made, where it was never pickled (a backend that
    # runs the piece in this process): the value itself.
    if getattr(type({_P}value), "clustrix_packed", False):
        return {_P}value.kept()
    if type({_P}value) is dict and {_P}value.get({_SLOT!r}, None) is False:
        raise RuntimeError(
            {_UNLOADABLE!r} + "the values it reads did not arrive with its items"
        )
    return {_P}value


def {_P}resolve({_P}bindings, {_P}each=False):
    # The object the bindings name here, imported if no binding's module
    # is loaded (the caller has it loaded); every loaded binding must name
    # the same object -- with ``each``, the list of what each loaded
    # binding names instead. None when the module does not exist here at
    # all (a project module on a cluster, whose code travels by value): the
    # caller's object is then used by value. Raises
    # RuntimeError({_UNLOADABLE!r} ...) otherwise.
    import importlib
    import sys

    def follow(module, path):
        obj = module
        for step in path:
            # A class's attribute is its __dict__ entry, as it was indexed
            # (``global_index``): a classmethod, not the bound method.
            if isinstance(obj, type) and step in obj.__dict__:
                obj = obj.__dict__[step]
            else:
                obj = getattr(obj, step)
        return obj

    try:
        found = [
            follow(sys.modules[name], path)
            for name, path in {_P}bindings
            if sys.modules.get(name) is not None
        ]
        if not found:
            name, path = {_P}bindings[0]
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError as error:
                parts = name.split(".")
                if error.name in {{".".join(parts[:n]) for n in range(1, len(parts) + 1)}}:
                    return None
                raise
            found.append(follow(module, path))
    except Exception as error:
        raise RuntimeError(
            {_UNLOADABLE!r} + "%s.%s cannot be found there (%s)" % (
                {_P}bindings[0][0], ".".join({_P}bindings[0][1]),
                {_P}cls(type(error), "__name__"),
            )
        ) from None
    if {_P}each:
        return found
    if any(obj is not found[0] for obj in found):
        raise RuntimeError(
            {_UNLOADABLE!r} + "%s names different objects there" % ", ".join(
                "%s.%s" % (name, ".".join(path)) for name, path in {_P}bindings
            )
        )
    return found[0]


def {_P}unpack({_P}blob, {_P}refs, {_P}loaded, {_P}slot=None):
    # The value ``packing`` sent, where the piece runs. Every reference in
    # the table is loaded first, whichever part names it, so a piece that
    # cannot load one is found before anything of it runs: the object the
    # module here holds under that name when its state is the caller's;
    # when it is not, the caller's value, by value, put in the module's
    # place (every binding) after checking it kept its state; when the
    # module does not exist here, the caller's value by value. Any doubt
    # raises RuntimeError({_UNLOADABLE!r} ...), before anything of the piece
    # runs, and the loop runs in order. The bytes are the caller's, inside
    # the payload the piece came in (a local worker's own pipe, or a job's
    # inputs, which the caller wrote and the job's code is read from too):
    # unpickling them trusts nothing that payload did not already hold.
    import io
    import pickle
    import sys
    key, refs = {_P}refs
    loaded = {_P}loaded

    def state(value, digest):
        # Made as the caller's digest was, under the call's key.
        return {_P}keyed(key, {_P}lax_state(value, digest))

    resolve = {_P}resolve
    library, _ = {_P}libraries()

    def where(bindings):
        return "%s.%s" % (bindings[0][0], ".".join(bindings[0][1]))

    claimed = {{}}  # id(object) -> the reference it was loaded for

    class Refs(pickle.Unpickler):
        def persistent_load(self, token):
            if token[0] == "clustrix-nan":
                if token[:2] not in loaded:
                    loaded[token[:2]] = (float if token[3] else complex)(token[2])
                return loaded[token[:2]]
            return load(token[1])

    def load(number):
        # Raises when the object cannot be established here.
        if number in loaded:
            return loaded[number]
        bindings, digest, by_value, _ = refs[number]
        named = resolve(bindings, True)
        if digest is None:
            # A job's value with no digest sent (``packing``): put in place,
            # and compared after the piece ran (``uncovered``).
            if by_value is None:
                raise RuntimeError(
                    {_UNLOADABLE!r} + "%s cannot be pickled or is too big to "
                    "send ({_SHIP_LIMIT} bytes at most)" % where(bindings)
                )
            theirs = Refs(io.BytesIO(by_value)).load()
            if named and any(other is not theirs for other in named):
                put(bindings, theirs)
            loaded[number] = theirs
            claimed[id(theirs)] = number
            return theirs
        # Where the caller's bindings name one object and the module's here
        # do not (``hm.LOSS = hm.loss_b`` in the caller), the one whose
        # state is the caller's is put under the others' names too.
        for candidate in named or ():
            if id(candidate) in claimed and claimed[id(candidate)] != number:
                # Already another reference's object (``A = []; B = A`` in
                # the file, two lists in the caller).
                continue
            if state(candidate, digest) == digest:
                if any(other is not candidate for other in named):
                    put(bindings, candidate)
                loaded[number] = candidate
                claimed[id(candidate)] = number
                return candidate
        here = named[0] if named else None
        if by_value is None:
            raise RuntimeError(
                {_UNLOADABLE!r} + "%s holds another value there, and the "
                "caller's cannot be pickled or is too big to send "
                "({_SHIP_LIMIT} bytes at most)" % where(bindings)
            )
        theirs = Refs(io.BytesIO(by_value)).load()
        if state(theirs, digest) != digest:
            if theirs is here:
                # Pickled by name (a module's function): what it holds
                # here -- its defaults, closure, attributes -- is not what
                # it holds in the caller, and cannot be sent with it.
                raise RuntimeError(
                    {_UNLOADABLE!r} + "%s holds other state there (its "
                    "defaults or what it encloses), which is not sent with "
                    "it" % where(bindings)
                )
            raise RuntimeError(
                {_UNLOADABLE!r} + "%s does not keep its state when sent"
                % where(bindings)
            )
        if here is not None:
            put(bindings, theirs)
        loaded[number] = theirs
        claimed[id(theirs)] = number
        return theirs

    def put(bindings, obj):
        # ``obj`` under every binding whose module is loaded here: a
        # project module's only, never a library's.
        for name, _ in bindings:
            filename = getattr(sys.modules.get(name), "__file__", None)
            if type(filename) is not str or library(filename):
                raise RuntimeError(
                    {_UNLOADABLE!r} + "%s, a library's, holds another "
                    "value there" % where(bindings)
                )
        try:
            for name, path in bindings:
                owner = sys.modules.get(name)
                if owner is None:
                    continue
                for step in path[:-1]:
                    owner = getattr(owner, step)
                setattr(owner, path[-1], obj)
        except Exception as error:
            raise RuntimeError(
                {_UNLOADABLE!r} + "%s holds another value there, and "
                "the caller's cannot be put in its place (%s)" % (
                    where(bindings), {_P}cls(type(error), "__name__"),
                )
            ) from None

    # ``required`` (``packing``): "sent", what the values sent hold, is
    # loaded whatever it takes. A global of a module this process does not
    # have (a project module on a cluster, where the loop's code travels by
    # value with what it names) is not; one of a module the loop reaches as
    # an object ("reached") is loaded where the module exists. Any other
    # global is put in place where its module is loaded here, and left as
    # it is when it cannot be; its module is not imported for it (each
    # worker would import every module of the project): if the piece
    # imports it while it runs, it is compared then (``late``).
    pending = []
    import warnings
    # What digesting a value warns is not the loop's warning.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for number in range(len(refs)):
            bindings, digest, _, required = refs[number]
            if required == "dropped":
                continue
            if required == "sent":
                load(number)
            elif required:
                if resolve(bindings, True) is not None:
                    load(number)
            elif not any(sys.modules.get(name) is not None for name, _ in bindings):
                if digest is not None:
                    pending.append((bindings, digest, key))
            else:
                try:
                    load(number)
                except Exception:
                    pass
    value = Refs(io.BytesIO({_P}blob)).load()
    if {_P}slot is None:
        return value
    # The env and the items, from one pickle: the env fills ``slot``, the
    # dict the piece's env was unpickled as (``packing``), and the items
    # are returned.
    env, items = value
    {_P}slot.update(env)
    # For the overlap witness's copy of an item, which keeps these objects
    # as themselves (``witness_items``), and for ``late``.
    {_P}slot[{_REFS!r}] = tuple(loaded.values())
    {_P}slot[{_PENDING!r}] = tuple(pending)
    {_P}slot[{_SLOT!r}] = True
    return items


def {_P}same({_P}value):
    # ``value`` itself: what a piece's packed env is unpickled as.
    return {_P}value


def {_P}shared({_P}parts, {_P}local):
    # Why an object one of the table's rows holds -- a global the loop's
    # code reads by name (``_exact_reads``), or one the values sent hold --
    # is also held by another part a piece is sent (the env, a chunk,
    # another row), or None. A global reached only by a name computed at
    # run time is not counted: among what no check sees. Each
    # row is a pickle of its own, so a piece would get two copies of it
    # where a direct call has one object (``x in m.REG`` over
    # ``list(m.REG)``). Not counted: a value (a number, a string, a tuple of
    # them), a class or a module, and an object that pickling gives back as
    # itself (an enum member, a library's singleton); over a remote backend
    # a function only when it is a library's (a project's goes by value).
    import sys
    import types
    try:
        from cloudpickle import dumps, loads
    except ImportError:
        from pickle import dumps, loads
    atomic = (int, float, complex, str, bytes, bool, type(None), range)
    library, _ = {_P}libraries()

    def harmless(obj):
        kind = type(obj)
        if any(kind is t for t in atomic):
            return True
        if kind is tuple or kind is frozenset:
            return all(harmless(member) for member in obj)
        if {_P}isa(obj, (type, types.ModuleType)):
            return True
        numpy = sys.modules.get("numpy")
        if numpy is not None and isinstance(obj, numpy.dtype):
            # Compared by value, never told apart by identity.
            return True
        if not {_P}local and kind is types.FunctionType:
            module = sys.modules.get(obj.__module__)
            filename = getattr(module, "__file__", None)
            if not (type(filename) is str and library(filename)):
                return False
            # A lambda or a closure of a library is sent by value: two
            # copies. Only one found again by its module and name is not.
            found = module
            for part in str(obj.__qualname__).split("."):
                found = getattr(found, part, None)
            return found is obj
        try:
            return loads(dumps(obj)) is obj
        except Exception:
            return False

    def counted(part):
        return part[0] == "row" and part[2]

    def said(part):
        if part[0] == "env":
            return "a value the loop is handed"
        if part[0] == "chunk":
            return "one of its items"
        return part[1]

    owners = {{}}
    for part, memo in {_P}parts:
        if memo is None:
            return (
                "clustrix could not see which objects the module globals it "
                "reaches share with what the loop is handed"
            )
        for key, obj in memo.items():
            if key in owners:
                owners[key][1].append(part)
            else:
                owners[key] = (obj, [part])
    for obj, held in owners.values():
        held = list(dict.fromkeys(held))
        if len(held) < 2 or not any(counted(part) for part in held):
            continue
        if harmless(obj):
            continue
        rows = [part for part in held if counted(part)]
        other = [part for part in held if part is not rows[0]][0]
        return (
            "a %s that %s holds is also %s; a piece would get a copy of each, "
            "two objects where a direct call has one" % (
                {_P}cls(type(obj), "__name__"), rows[0][1], said(other)
                if other[0] != "row" else "held by " + other[1],
            )
        )
    return None


def {_P}keyed({_P}key, {_P}digest):
    # ``digest`` under the call's key (HMAC-SHA256), its "lax:" kind kept in
    # the clear (``lax_state`` reads it): a digest of a low-entropy value
    # (a short password a module holds) cannot be tried against guesses by
    # whoever reads it without the key.
    import hashlib
    import hmac
    if {_P}digest is None or {_P}key is None:
        return {_P}digest
    kind = "lax:" if {_P}digest.startswith("lax:") else ""
    return kind + hmac.new({_P}key, {_P}digest.encode(), hashlib.sha256).hexdigest()


def {_P}module_closure({_P}names):
    # ``names`` and every project module their globals hold, or hold a
    # function or class of, again and again: the modules a piece's process
    # imports when it loads what the loop reaches.
    import sys
    import types
    library, _ = {_P}libraries()
    seen = set({_P}names)
    pending = list(seen)
    while pending:
        module = sys.modules.get(pending.pop())
        filename = getattr(module, "__file__", None)
        if module is None or type(filename) is not str or library(filename):
            continue
        try:
            space = dict(vars(module))
        except TypeError:
            continue
        for value in space.values():
            if {_P}isa(value, types.ModuleType):
                other = getattr(value, "__name__", None)
            elif type(value) is types.FunctionType:
                other = value.__module__
            elif {_P}isa(value, type):
                other = {_P}cls(value, "__module__")
            else:
                continue
            if type(other) is str and other not in seen and other in sys.modules:
                seen.add(other)
                pending.append(other)
    return frozenset(seen)


def {_P}uncovered({_P}covered):
    # The globals of the project modules this process has whose globals the
    # table did not hold (``covered``; None: it held every one): (their
    # names, {{(module, path): lax digest}}). The caller compares them with
    # its own after the piece ran, and runs the loop in order where one
    # differs (``run``); it covers these modules from the next call on.
    if {_P}covered is None:
        return None
    names = []
    compared, _ = {_P}module_globals((), None, {_P}covered, names)
    digests = {{}}
    for bindings, _, digest in compared:
        for binding in bindings:
            digests[(binding[0], tuple(binding[1]))] = digest
    return (tuple(names), digests)


def {_P}uncovered_reason({_P}covered):
    # For an error a piece raised: ``uncovered`` as one reason not to trust
    # it, which the caller reads and settles (``run``) -- a string, as every
    # reason travels with the error.
    import json
    try:
        found = {_P}uncovered({_P}covered)
    except Exception:
        return ["the globals of the modules it had, which could not be read"]
    if not found or not found[0]:
        return []
    return [{_UNCOVERED!r} + json.dumps([
        list(found[0]),
        [[name, list(path), digest] for (name, path), digest in found[1].items()],
    ])]


def {_P}late({_P}pending):
    # The globals of the caller's project modules that this piece imported
    # while it ran and that are not what they are in the caller: computed
    # with them, the piece's result may not be a direct call's.
    import sys
    found = []
    for bindings, digest, key in {_P}pending:
        if not any(sys.modules.get(name) is not None for name, _ in bindings):
            continue
        try:
            same = {_P}keyed(key, {_P}lax_state({_P}resolve(bindings), digest)) == digest
        except Exception:
            same = False
        if not same:
            found.append(
                "%s.%s, of a module the piece imported while it ran, is not "
                "what it is here" % (bindings[0][0], ".".join(bindings[0][1]))
            )
    return found


def {_P}reaches_source({_P}source, {_P}env, {_P}read):
    # Why the loop body may change what the object the loop runs over holds,
    # or None: a reader (a name the body reads, or what the code it calls
    # reaches) that can reach the object or anything that is not immutable
    # in what it holds.
    import types
    atoms = (int, float, complex, bool, str, bytes, type(None), range)
    never_written = (tuple, frozenset, type, types.FunctionType,
                     types.BuiltinFunctionType, types.MethodType,
                     types.MethodWrapperType, types.ModuleType)
    named = {_P}cls(type({_P}source), "__name__")
    held = {{}}
    try:
        {_P}walk([{_P}source], False, held, None)
    except OverflowError:
        return (
            "the %s it runs over holds too many objects to check that the "
            "loop body cannot change it" % named
        )
    stop = {{
        key: None
        for key, obj in held.items()
        if key == id({_P}source)
        or (not any(type(obj) is t for t in atoms) and not {_P}isa(obj, never_written))
    }}
    seen = {{}}
    for name in {_P}read:
        if name not in {_P}env:
            continue
        try:
            found = {_P}walk([{_P}env[name]], True, seen, stop)
        except OverflowError:
            return (
                "the loop body reaches too many objects through %s to check "
                "that none is the %s it runs over" % (name, named)
            )
        if found is not None:
            return (
                "the loop body can reach the %s it runs over, or what it holds "
                "(through %s), so it could change the items as the loop goes"
                % (named, name)
            )
    return None


def {_P}index({_P}env, {_P}items, {_P}outer=None):
    # Where each object that existed before the loop lives: {{id: (parent,
    # step, object)}}. Following parents gives a path -- a variable or an
    # item, then steps into containers, attributes and, last, the code of
    # this project the loop can call: a function's globals, closure and
    # defaults, a class's attributes, a module's globals -- which is how
    # such an object is named in the log instead of being copied into it.
    # What has no path (an element of a set, what a cache holds) is not
    # here. ``step_into`` follows one step of a path back.
    import collections
    import functools
    import operator
    import sys
    import types
    plain, all_plain, isa, cls = {_P}plain, {_P}all_plain, {_P}isa, {_P}cls
    library, library_class = {_P}libraries()
    numpy = sys.modules.get("numpy")
    ndarray = numpy.ndarray if numpy is not None else ()
    table = {{}}
    stack = []
    later = []  # code: only for what nothing nearer names
    wrappers = ((staticmethod, ("__func__",)), (classmethod, ("__func__",)),
                (property, ("fget", "fset", "fdel")),
                (functools.partial, ("func", "args", "keywords")),
                (types.MethodType, ("__func__", "__self__")))
    if type({_P}items) is not range:
        stack.extend(
            (None, ("i", number), item) for number, item in enumerate({_P}items)
        )
    stack.extend(
        (None, ("g", name), ({_P}outer or {{}})[name])
        for name in sorted({_P}outer or ())
    )
    stack.extend((None, ("e", name), {_P}env[name]) for name in sorted({_P}env))

    def names_of(code):
        found, pending = set(), [code]
        while pending:
            one = pending.pop()
            found.update(one.co_names)
            pending.extend(c for c in one.co_consts if type(c) is types.CodeType)
        return sorted(found)

    def code_steps(entry):
        obj = entry[2]
        if type(obj) is types.FunctionType:
            if library(obj.__code__.co_filename):
                return
            for number, cell in enumerate(obj.__closure__ or ()):
                try:
                    yield entry, ("c", number), cell.cell_contents
                except ValueError:
                    pass  # a cell not filled yet
            for number, value in enumerate(obj.__defaults__ or ()):
                yield entry, ("d", number), value
            for name, value in (obj.__kwdefaults__ or {{}}).items():
                yield entry, ("w", name), value
            for name in names_of(obj.__code__):
                if name in obj.__globals__:
                    yield entry, ("G", name), obj.__globals__[name]
        elif isa(obj, type):
            if library_class(obj):
                return
            for name, value in list(cls(obj, "__dict__").items()):
                if type(name) is str and name not in ("__dict__", "__weakref__"):
                    yield entry, ("C", name), value
            for number, base in enumerate(cls(obj, "__bases__")):
                yield entry, ("b", number), base
        elif isa(obj, types.ModuleType):
            space = {_P}module_space(obj)
            filename = space.get("__file__")
            if type(filename) is str and not library(filename):
                for name, value in list(space.items()):
                    if type(name) is str and not name.startswith("__"):
                        yield entry, ("M", name), value
        elif not library_class(type(obj)):
            yield entry, ("t", None), type(obj)

    while (stack or later) and len(table) < {_WALK_LIMIT}:
        if not stack:
            stack.extend(
                step for step in code_steps(later.pop(0)) if not plain(step[2])
            )
            continue
        entry = stack.pop()
        obj = entry[2]
        if plain(obj) or id(obj) in table:
            continue
        table[id(obj)] = entry
        if isa(obj, (type, types.ModuleType, types.FunctionType)):
            later.append(entry)
            continue
        inside = ()
        if isa(obj, list):
            inside = (("s", list(list.__iter__(obj))),)
        elif isa(obj, tuple):
            inside = (("s", list(tuple.__iter__(obj))),)
        elif isa(obj, collections.deque):
            inside = (("s", list(collections.deque.__iter__(obj))),)
        elif isa(obj, dict):
            inside = (("k", list(dict.keys(obj))), ("v", list(dict.values(obj))))
        elif ndarray and type(obj) is ndarray and obj.dtype == object:
            inside = (("o", obj.ravel().tolist()),)
        for step, parts in inside:
            if not all_plain(parts):
                stack.extend(
                    (entry, (step, number), part)
                    for number, part in enumerate(parts) if not plain(part)
                )
        for kind, names in wrappers:
            if type(obj) is kind:
                stack.extend((entry, ("A", name), getattr(obj, name)) for name in names)
        attributes = getattr(obj, "__dict__", None)
        if type(attributes) is dict:
            for name, e in attributes.items():
                if type(name) is str and not plain(e):
                    stack.append((entry, ("a", name), e))
        # ``__slots__`` attributes live in the object, not its __dict__.
        for klass in cls(type(obj), "__mro__"):
            if not cls(klass, "__flags__") & 512:
                continue  # a built-in type
            for name, member in cls(klass, "__dict__").items():
                if type(member) is not types.MemberDescriptorType:
                    continue
                try:
                    e = member.__get__(obj, type(obj))
                except AttributeError:
                    continue  # a slot never assigned
                if not plain(e):
                    stack.append((entry, ("a", name), e))
        if not library_class(type(obj)):
            later.append(entry)
    return table


def {_P}step_into(obj, kind, key, listed):
    # The object one step of a path (``index``) names here. ``listed`` keeps
    # what a container's elements were, so each is listed once.
    import collections
    import types
    isa, cls = {_P}isa, {_P}cls
    if kind in ("s", "k", "v", "o"):
        if (id(obj), kind) not in listed:
            if kind == "k":
                parts = list(dict.keys(obj))
            elif kind == "v":
                parts = list(dict.values(obj))
            elif kind == "o":
                parts = obj.ravel().tolist()
            else:
                base = next(b for b in (list, tuple, collections.deque) if isa(obj, b))
                parts = list(cls(base, "__dict__")["__iter__"](obj))
            listed[id(obj), kind] = (obj, parts)
        return listed[id(obj), kind][1][key]
    if kind == "c":
        return obj.__closure__[key].cell_contents
    if kind == "d":
        return obj.__defaults__[key]
    if kind == "w":
        return obj.__kwdefaults__[key]
    if kind == "G":
        return obj.__globals__[key]
    if kind == "C":
        return cls(obj, "__dict__")[key]
    if kind == "b":
        return cls(obj, "__bases__")[key]
    if kind == "M":
        return {_P}module_space(obj)[key]
    if kind == "t":
        return type(obj)
    if kind == "A":
        return getattr(obj, key)
    # Found in __dict__ or in a slot, wherever the chunk found it: a class
    # defined in __main__ reaches a worker rebuilt by value, and may keep
    # there in __dict__ what it keeps here in a slot.
    attributes = getattr(obj, "__dict__", None)
    if type(attributes) is dict and key in attributes:
        return attributes[key]
    for klass in cls(type(obj), "__mro__"):
        member = cls(klass, "__dict__").get(key)
        if type(member) is types.MemberDescriptorType:
            return member.__get__(obj, type(obj))
        if member is not None and not hasattr(type(member), "__get__"):
            # The class's own here; the copy had it in its __dict__, where
            # its unpickling put it (pandas 2's ``_metadata``).
            return member
    raise LookupError(
        "clustrix could not find %r on a %s that existed before the loop"
        % (key, cls(type(obj), "__name__"))
    )


def {_P}dump({_P}log, {_P}known, {_P}env, {_P}items, {_P}outer=None,
              {_P}paths=None, {_P}names=()):
    # The log as bytes. Returns (bytes, the variables the paths in it start
    # from, what went wrong). What ``uncertified`` let through is written as
    # one of: a path to the object that existed before the loop (``paths``,
    # which ``index`` makes); the name of a module's global (``names``, from
    # ``global_index``); a NaN, numbered, since pickle would make each
    # reference to one another; the whole state of an object whose own
    # pickle leaves some out (``rebuilt``); or its pickle.
    import io
    import pickle
    import sys
    import types
    try:
        from cloudpickle import Pickler as base, dumps as whole
    except ImportError:
        from pickle import Pickler as base, dumps as whole
    function = types.FunctionType
    # The functions the loop body defines are those whose code object is
    # one of the body's own constants (nested ones too). Not told by file
    # name: cloudpickle gives every function it ships by value the same
    # name as the generated code's, ``<dynamic-code>`` (a dataclass's
    # ``__repr__``, a ``super()`` closure).
    defined = set()
    try:
        pending = [{_P}body.__code__]
    except NameError:  # the helpers on their own, with no loop body
        pending = []
    while pending:
        for constant in pending.pop().co_consts:
            if type(constant) is types.CodeType and id(constant) not in defined:
                defined.add(id(constant))
                pending.append(constant)
    # Names starting __ are rewritten inside a class body; use plain ones.
    known, paths, names, plain = {_P}known, {_P}paths, {_P}names, {_P}plain
    if paths is None:
        paths = {_P}index({_P}env, {_P}items, {_P}outer)
    is_a, rebuilt = {_P}isa, {_P}rebuilt
    used = set()
    escaped = []
    numbers = {{}}  # id -> number, of what is written once and then named
    numpy = sys.modules.get("numpy")
    ndarray = numpy.ndarray if numpy is not None else ()
    arrays = {{}}
    # Under copy-on-write (always, from pandas 3), a frame or series that
    # shares memory with another is not a view anyone can write through:
    # sent as a copy, it is the same. One without object columns holds no
    # object the loop was handed, so it is pickled whole, and the arrays
    # inside it are not taken for views (``d.assign(z=...)`` shares d's).
    # Before pandas 3 its columns' arrays can be written through to, so they
    # are looked at like any other (``shared_view``); an index's cannot.
    pandas = sys.modules.get("pandas")
    frames, copies_on_write = (), True
    if pandas is not None:
        frames = (pandas.DataFrame, pandas.Series)
        copies_on_write = int(pandas.__version__.split(".")[0]) >= 3

    def plain_frame(obj):
        if not frames or not any(type(obj) is t for t in frames) or obj.attrs:
            return False
        dtypes = [obj.dtype] if is_a(obj, pandas.Series) else list(obj.dtypes)
        return not any(dtype == object for dtype in dtypes) and (
            obj.index.dtype != object
        )

    class Tokens(base):
        def persistent_id(self, obj):
            if plain(obj):
                return None
            key = id(obj)
            entry = paths.get(key)
            if entry is not None and entry[2] is obj:
                steps = []
                while entry is not None:
                    steps.append(entry[1])
                    entry = entry[0]
                steps.reverse()
                if steps[0][0] == "e":
                    used.add(steps[0][1])
                elif steps[0][0] == "i":
                    used.add({_ITEMS!r})
                return tuple(steps)
            if key in names:
                return (("N", tuple(names[key])),)
            if key in numbers:
                return (("again", numbers[key]),)
            kind = type(obj)
            token = None
            if kind is float or kind is complex:
                token = ("nan", len(numbers), repr(obj), kind is float)
            elif plain_frame(obj):
                if not copies_on_write:
                    for block in obj._mgr.blocks:
                        held = getattr(block.values, "_ndarray", block.values)
                        if is_a(held, ndarray):
                            arrays[id(held)] = held
                token = ("whole", len(numbers), whole(obj))
            else:
                parts = rebuilt(obj)
                if parts is not None:
                    token = ("rebuilt", len(numbers), parts)
            if token is not None:
                numbers[key] = len(numbers)
                return (token,)
            if is_a(obj, ndarray):
                # Sent by value unless it shares memory (``shared_view``).
                arrays[key] = obj
            elif kind is function and obj.__closure__ and id(obj.__code__) in defined:
                escaped.append(obj.__name__)
            return None

    buffer = io.BytesIO()
    try:
        Tokens(buffer, protocol=4).dump({_P}log)
    except Exception as error:
        return None, [], (
            "a value it collects, which cannot be copied between processes "
            "(%s: %s)" % ({_P}cls(type(error), "__name__"), error)
        )
    view = {_P}shared_view(arrays, known) if arrays else None
    if view is not None:
        return None, [], view
    if escaped:
        return None, [], (
            "the variables of a function defined in the loop body (%s), "
            "which is kept after its iteration" % escaped[0]
        )
    return buffer.getvalue(), sorted(used), None


def {_P}rebuilt({_P}obj):
    # (how, data, state) of an object whose own pickle leaves some of its
    # state out, or None: a read-only array, whose copy could be written to;
    # a masked array, which comes back with a full mask for none and without
    # its hard-mask flag; a NumPy polynomial, whose class's domain becomes
    # its own. ``state`` is the whole ``__dict__``.
    import sys
    numpy = sys.modules.get("numpy")
    if numpy is None:
        return None
    kind = type({_P}obj)
    if kind is numpy.ndarray:
        if {_P}obj.flags.writeable:
            return None
        return ("read-only", {_P}obj.copy(order="K"), None)
    if kind is numpy.ma.MaskedArray:
        return (
            "masked" if {_P}obj.flags.writeable else "masked read-only",
            numpy.array({_P}obj.view(numpy.ndarray), order="K"),
            dict(vars({_P}obj)),
        )
    polynomials = numpy.polynomial
    if any(kind is t for t in (
        polynomials.Polynomial, polynomials.Chebyshev, polynomials.Legendre,
        polynomials.Hermite, polynomials.HermiteE, polynomials.Laguerre,
    )):
        return ("polynomial", kind, dict(vars({_P}obj)))
    return None


def {_P}build({_P}parts):
    # The object ``rebuilt`` took apart.
    import sys
    how, data, state = {_P}parts
    if how == "polynomial":
        made = object.__new__(data)
        made.__dict__.update(state)
        return made
    made = data
    if how != "read-only":
        made = data.view(sys.modules["numpy"].ma.MaskedArray)
        made.__dict__.update(state)
    if how.endswith("read-only"):
        made.flags.writeable = False
    return made


def {_P}load({_P}blobs, {_P}env, {_P}items):
    # The chunks' logs as one list, each path replaced by the object it
    # names *here*. Nothing has been replayed yet, so where a path leads
    # nowhere the loop can still run in order.
    import io
    import pickle
    # Bound here: a name with two leading underscores is mangled inside a
    # class body.
    is_a, step_into, by_name, build = {_P}isa, {_P}step_into, {_P}resolve, {_P}build
    listed = {{}}

    def resolve(path, start):
        if path[0][0] == "e":
            obj = {_P}env[path[0][1]]
        elif path[0][0] == "g":
            obj = globals()[path[0][1]]
        else:
            obj = {_P}items[start + path[0][1]]
        for kind, key in path[1:]:
            obj = step_into(obj, kind, key, listed)
        return obj

    class Tokens(pickle.Unpickler):
        start = 0

        def persistent_load(self, path):
            first = path[0]
            if first[0] == "N":
                return by_name(first[1])
            if first[0] == "again":
                return self.made[first[1]]
            if first[0] in ("nan", "whole", "rebuilt"):
                if first[0] == "nan":
                    obj = (float if first[3] else complex)(first[2])
                elif first[0] == "whole":
                    # A pandas object pickled on its own (``dump``), inside
                    # the same blob as the rest of the log, which reached
                    # here only after its job's result passed HMAC
                    # verification.
                    obj = pickle.loads(first[2])
                else:
                    obj = build(first[2])
                self.made[first[1]] = obj
                return obj
            return resolve(path, self.start)

    log = []
    for blob, start in {_P}blobs:
        reader = Tokens(io.BytesIO(blob))
        reader.start = start
        reader.made = {{}}
        log.extend(reader.load())
    return log


def {_P}brought({_P}blobs, {_P}env, {_P}items):
    # ``load``, saying of any error that it is the transport's, and not one
    # the function's own code raised: the caller runs the loop in order.
    try:
        return {_P}load({_P}blobs, {_P}env, {_P}items)
    except Exception as error:
        raise RuntimeError(
            {_UNLOADABLE!r} + "what a piece collected cannot be put "
            "together here (%s: %s)" % ({_P}cls(type(error), "__name__"), error)
        ) from error


def {_P}shared_view({_P}arrays, {_P}known):
    # Why a NumPy array the log holds cannot be sent as a copy, or None.
    # A view shares its memory with the array it was taken from, and pickling
    # a view copies it: ``rows.append(data[i])`` would no longer see what the
    # code after the loop does to ``data``. That matters when the memory is
    # also that of an array the chunk was handed, or of another array the
    # log holds.
    import sys
    numpy = sys.modules["numpy"]

    def root(array):
        while {_P}isa(getattr(array, "base", None), numpy.ndarray):
            array = array.base
        return array if array.base is None else array.base

    handed = {{}}
    for _, obj in {_P}known.values():
        if {_P}isa(obj, numpy.ndarray):
            handed.setdefault(id(root(obj)), obj)
    groups = {{}}
    for array in {_P}arrays.values():
        groups.setdefault(id(root(array)), []).append(array)
    for key, members in groups.items():
        views = [array for array in members if array.base is not None]
        if not views:
            continue
        if key in handed:
            return (
                "a view of an array the loop was handed (%s), which would "
                "come back as a copy" % {_P}cls(type(handed[key]), "__name__")
            )
        for view in views:
            for other in members:
                if other is not view and numpy.may_share_memory(view, other):
                    return (
                        "two arrays it collects that share memory, which "
                        "would come back as separate copies"
                    )
    return None


def {_P}torch_rng({_P}load):
    # The state of torch's process-wide CPU generator, when torch is loaded.
    # Its CUDA generators are not read: that would initialise CUDA.
    # torch is imported here only when the loop's own code imports it
    # (``load``, decided from the loop body's source): a loop whose first
    # iteration imports it would otherwise have no state before and one
    # after, and be refused for moving a generator nobody had drawn from.
    # (torch seeds that generator at random on import, so a state recorded
    # later cannot stand in.) Otherwise torch is read only if it is already
    # loaded. Importing it whenever it was installed cost every local worker
    # of a pure-Python loop 227 MB. Torch first loaded during a chunk by
    # code the body calls still shows as a change, so that loop runs in
    # order: never a wrong answer.
    # ``importlib.import_module``, not an import statement: dependency
    # detection reads import statements from the code that travels
    # (``utils._body_imports``), and this one put torch and its nine
    # dependencies into the cluster environment of a pandas-only loop.
    import importlib
    import sys
    torch = sys.modules.get("torch")
    if torch is None:
        if not {_P}load:
            return None
        try:
            torch = importlib.import_module("torch")
        except Exception:
            return None
    try:
        state = torch.random.get_rng_state()
    except Exception:
        return "unreadable"
    try:
        return state.numpy().tobytes()
    except Exception:
        return bytes(state.tolist())


def {_P}generators({_P}names, {_P}env, {_P}attributes, {_P}shared=None,
                   {_P}reads=None, {_P}import=True, {_P}visited=None):
    # Every random generator object the loop can reach without naming it:
    # {{id: (where it was found, digest of its state)}}, or None when there
    # was too much to search. The process-wide generators are rng_state's
    # and torch_rng's; this finds the others -- ``rng =
    # np.random.default_rng(0)`` at module level, read by a helper the loop
    # calls, in a helper's default argument, in an object a helper's module
    # holds (``NET.run(a)``), or written ``model.RNG.normal()`` in the body.
    # Each piece would start from the same state and draw the same numbers.
    #
    # The search starts from what the body names (``names``: globals,
    # enclosing variables; ``env``: the function's own variables) and
    # follows containers, attributes, closures, defaults, bound methods and
    # classes, and of a function the globals its code names. A module is
    # entered only through the attributes the code that reached it names
    # (``attributes`` for the body). Functions and classes of the standard
    # library and of installed packages are not entered: their internal
    # state is listed among what no check sees. Only the bit generator's
    # state is read, never the object pickled.
    #
    # With ``shared``, the state the loop can reach other than what the body
    # names is put there too, {{description: value}}: of every function of
    # this project it enters, the module globals its code names that are
    # data (not modules, functions, classes, or a function's cache wrapper),
    # its closure cells, its defaults and keyword defaults and its own
    # attributes; of every class of this project it reaches (the class of
    # each value it reaches among them), the data in the class's __dict__;
    # of every module of this project those functions import (``import m``,
    # ``from m import x``, ``importlib.import_module("m")``), its data
    # globals. The caller fingerprints them around a piece, which sees
    # ``STATE["n"] += 1``, ``type(self).n += 1``, ``nonlocal n; n += 1``,
    # ``seen=[]`` filled as a default, ``m.counter += 1``. With ``reads``,
    # every name the code of those functions uses is added to it.
    import gc
    import hashlib
    import os
    import random
    import sys
    import types
    import weakref
    proxies = (weakref.ProxyType, weakref.CallableProxyType)
    numpy = sys.modules.get("numpy")
    torch = sys.modules.get("torch")
    kinds = [random.Random]
    ndarray = ()
    if numpy is not None:
        ndarray = numpy.ndarray
        kinds.extend((numpy.random.Generator, numpy.random.RandomState,
                      numpy.random.BitGenerator, numpy.random.SeedSequence))
    if torch is not None:
        # Only when the loop's code has loaded torch already: importing it
        # here would cost every worker of a loop that never uses it.
        kinds.append(torch.Generator)
    kinds = tuple(kinds)
    atomic = frozenset((int, float, complex, str, bytes, bool, type(None), range))
    # By identity: a type's ``==`` and hash are its metaclass's to answer.
    atomic_ids = frozenset(map(id, atomic))
    sequences = (list, tuple, set, frozenset)
    library, library_class = {_P}libraries()
    code = (types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType,
            types.MethodType, classmethod, staticmethod, property)
    import dis
    import importlib
    import importlib.util
    shared = {_P}shared
    body_names = frozenset({_P}names)
    here = globals()

    def data(v):
        return not {_P}isa(v, code) and {_P}cls(type(v), "__module__") != "functools"

    def hold(label, v):
        if shared is not None and data(v):
            shared.setdefault(label, v)

    def used(code):
        names = set(code.co_names)
        for const in code.co_consts:
            if {_P}isa(const, types.CodeType):
                names |= used(const)
        return names

    def source_tree(function):
        import ast
        import inspect
        import textwrap
        try:
            return ast.parse(textwrap.dedent(inspect.getsource(function)))
        except Exception:
            return None

    def looks_up_by_name(function, names):
        # Whether it reaches globals by a computed name. From its source
        # when there is one -- ``getattr(self, "n", 0)`` names its attribute
        # -- else from the names its code uses.
        if not names & dynamic:
            return False
        tree = source_tree(function)
        if tree is None:
            return True
        import ast
        for node in ast.walk(tree):
            if {_P}isa(node, ast.Call) and getattr(node.func, "id", None) == "getattr":
                if len(node.args) < 2 or not {_P}isa(node.args[1], ast.Constant):
                    return True
            elif {_P}isa(node, ast.Name) and node.id in dynamic - {{"getattr"}}:
                return True
            elif {_P}isa(node, ast.Attribute) and node.attr == "__dict__":
                return True
        return False

    def imported(function):
        # The modules a function's code imports, by name: ``import m`` and
        # ``from m import x`` from its bytecode, ``import_module("m")`` with
        # a literal from its source. Worked out once per code object and
        # kept on the sys module, as {_P}libraries keeps its paths: reading
        # the bytecode on every call of a small loop cost more than the loop.
        known = getattr(sys, "_clustrix_imported", None)
        if known is None or known[0] != os.getpid():
            known = (os.getpid(), weakref.WeakKeyDictionary())
            sys._clustrix_imported = known
        cached = known[1].get(function.__code__)
        if cached is not None:
            return set(cached)
        found = set()

        def statements(code):
            for instruction in dis.get_instructions(code):
                if instruction.opname == "IMPORT_NAME":
                    found.add(instruction.argval)
            for const in code.co_consts:
                if {_P}isa(const, types.CodeType):
                    statements(const)

        statements(function.__code__)
        if "import_module" in used(function.__code__):
            import ast
            tree = source_tree(function)
            for node in ast.walk(tree) if tree is not None else ():
                if (
                    {_P}isa(node, ast.Call)
                    and getattr(node.func, "attr", getattr(node.func, "id", None))
                    == "import_module"
                    and node.args
                    and {_P}isa(node.args[0], ast.Constant)
                    and {_P}isa(node.args[0].value, str)
                ):
                    found.add(node.args[0].value)
        known[1][function.__code__] = frozenset(found)
        return found

    def project_module(name):
        # The module, imported if it is not yet (it would be, by the first
        # iteration that runs the import), when it is of this project.
        module = sys.modules.get(name)
        if module is None and not {_P}import:
            # Asked before the loop runs, in the caller (``pre``): a module
            # not imported yet holds nothing the loop has made.
            return None
        if module is None:
            try:
                spec = importlib.util.find_spec(name)
            except Exception:
                return None
            origin = getattr(spec, "origin", None)
            if not origin or library(origin):
                return None
            try:
                module = importlib.import_module(name)
            except Exception:
                return None
        filename = getattr(module, "__file__", None)
        if not filename or library(filename):
            return None
        return module

    dynamic = frozenset({_DYNAMIC_LOOKUPS!r})
    stack = []
    scope = globals()
    for name in {_P}names:
        if name in scope and name not in {_P}env:
            stack.append((name, scope[name], {_P}attributes))

    for name in sorted({_P}env):
        stack.append((name, {_P}env[name], {_P}attributes))
    found = {{}}
    seen = set()
    while stack:
        label, obj, names = stack.pop()
        kind = type(obj)
        if any(kind is k for k in atomic) or id(obj) in seen:
            continue
        seen.add(id(obj))
        if len(seen) > {_WALK_LIMIT}:
            return None
        if {_P}visited is not None:
            # Everything the search passes through, for a caller that asks
            # what it can reach (``pre``'s collector check): a dict behind
            # a bound ``HOLDER.get``, a partial's arguments.
            {_P}visited.append(obj)
        if {_P}isa(obj, kinds):
            found[id(obj)] = (label, obj)
        elif any(kind is t for t in sequences):
            if not atomic_ids.issuperset(map(id, map(type, obj))):
                stack.extend((label, e, None) for e in obj)
        elif kind is dict:
            # Keys too: a generator can be one.
            if not atomic_ids.issuperset(map(id, map(type, obj.values()))):
                stack.extend((label, e, None) for e in obj.values())
            if not atomic_ids.issuperset(map(id, map(type, obj))):
                stack.extend((label, e, None) for e in obj)
        elif {_P}isa(obj, types.ModuleType):
            space = {_P}module_space(obj)
            filename = space.get("__file__")
            project = type(filename) is str and bool(filename) and not library(
                filename
            )
            if names is True:
                reached = list(space) if project else []
            elif names:
                reached = [n for n in names if n in space]
            else:
                reached = []
            stack.extend((label, space[n], names) for n in reached)
            if project:
                for n in reached:
                    if n != "__builtins__":
                        hold("the global %s of %s" % (n, space.get("__name__")), space[n])
        elif {_P}isa(obj, types.FunctionType):
            if not library(obj.__code__.co_filename):
                names = used(obj.__code__)
                space = obj.__globals__
                if looks_up_by_name(obj, names):
                    # It reaches globals by a computed name: all of them.
                    reached = list(space)
                    names = True
                else:
                    reached = [n for n in names if n in space]
                stack.extend((label, space[n], names) for n in reached)
                if {_P}reads is not None:
                    {_P}reads.update(used(obj.__code__))
                qualname = obj.__qualname__
                module = space.get("__name__", "?")
                for n in reached:
                    # ``__builtins__``: the interpreter's, each process's
                    # own (a function sent by value is given the job's).
                    if n != "__builtins__" and not (space is here and n in body_names):
                        hold("the global %s of %s" % (n, module), space[n])
                enclosing = qualname.rsplit(".<locals>.", 1)[0]
                for var, cell in zip(obj.__code__.co_freevars, obj.__closure__ or ()):
                    try:
                        contents = cell.cell_contents
                    except ValueError:
                        continue
                    stack.append((label, contents, names))
                    hold("the variable %s of %s" % (var, enclosing), contents)
                if obj.__defaults__:
                    stack.extend((label, e, names) for e in obj.__defaults__)
                    hold("the default values of %s" % qualname, obj.__defaults__)
                if obj.__kwdefaults__:
                    stack.extend(
                        (label, e, names) for e in obj.__kwdefaults__.values()
                    )
                    hold("the keyword defaults of %s" % qualname, obj.__kwdefaults__)
                own = getattr(obj, "__dict__", None)
                if own and any(k != "__wrapped__" for k in own):
                    hold("the attributes of %s" % qualname, dict(own))
                if own:
                    # A singledispatch function's registry, a wrapper's
                    # ``__wrapped__``: code it calls.
                    stack.extend((label, e, None) for e in own.values())
                for name in sorted(imported(obj)):
                    module = project_module(name)
                    if module is not None:
                        stack.append((label, module, True))
            else:
                # A library's wrapper of the project's code (a
                # ``functools.singledispatch`` function) keeps it in its
                # ``__dict__`` (``__wrapped__``, its registry); the
                # library's own code and state are not entered.
                own = getattr(obj, "__dict__", None)
                if own:
                    stack.extend((label, e, None) for e in own.values())
        elif {_P}isa(obj, types.MethodType):
            stack.append((label, obj.__func__, names))
            stack.append((label, obj.__self__, None))
        elif {_P}isa(obj, (types.BuiltinFunctionType, types.MethodWrapperType)):
            # ``rng.normal`` holds ``rng``; ``random.random`` the module's own.
            stack.append((label, obj.__self__, None))
        elif {_P}isa(obj, type):
            if {_P}cls(obj, "__flags__") & 512 and not library_class(obj):
                space = {_P}cls(obj, "__dict__")
                stack.extend((label, e, None) for e in space.values())
                stack.extend((label, e, None) for e in {_P}cls(obj, "__bases__"))
                # Its metaclass: a property there is read through the class.
                stack.append((label, type(obj), None))
                for key, value in space.items():
                    # ``_abc_impl``: an ABC's subclass caches, which the abc
                    # machinery keeps in each process for itself.
                    if key != "_abc_impl" and not (
                        key.startswith("__") and key.endswith("__")
                    ):
                        hold(
                            "the class attribute %s of %s"
                            % (key, {_P}cls(obj, "__qualname__")),
                            value,
                        )
        elif {_P}isa(obj, ndarray):
            if obj.dtype.hasobject:
                stack.extend((label, e, None) for e in obj.flat)
        elif {_P}isa(obj, weakref.ref):
            # A weak reference (a WeakValueDictionary's values among them)
            # does not report what it refers to as a referent.
            stack.append((label, obj(), None))
        elif any(type(obj) is k for k in proxies):
            # A proxy forwards attribute access, so its target's own
            # attributes are reachable through it.
            try:
                stack.extend((label, e, None) for e in vars(obj).values())
            except (TypeError, ReferenceError):
                pass
        else:
            # An instance (its __dict__, slots and class), a partial, ...
            stack.extend((label, e, None) for e in gc.get_referents(obj))

    def add(digest, value):
        if {_P}isa(value, dict):
            for key in sorted(value, key=repr):
                digest.update(repr(key).encode())
                add(digest, value[key])
        elif {_P}isa(value, (tuple, list)):
            for item in value:
                add(digest, item)
        elif ndarray and {_P}isa(value, ndarray):
            digest.update(value.tobytes())
        else:
            digest.update(repr(value).encode())

    states = {{}}
    for key, (label, obj) in found.items():
        digest = hashlib.sha1()
        try:
            if {_P}isa(obj, random.Random):
                add(digest, obj.getstate())
            elif numpy is not None and {_P}isa(obj, numpy.random.SeedSequence):
                add(digest, obj.n_children_spawned)
            elif numpy is not None and {_P}isa(
                obj, (numpy.random.Generator, numpy.random.BitGenerator)
            ):
                bits = getattr(obj, "bit_generator", obj)
                add(digest, bits.state)
                # ``rng.spawn(n)`` moves the seed sequence, not the state.
                add(digest, getattr(bits.seed_seq, "n_children_spawned", None))
            elif numpy is not None and {_P}isa(obj, numpy.random.RandomState):
                add(digest, obj.get_state())
            else:
                digest.update(bytes(obj.get_state().tolist()))
            # A subclass may keep state of its own (``random.Random`` with a
            # counter in ``random()``): getstate() does not show it, and the
            # pickle a piece is sent drops it, so it is read here too.
            own = getattr(obj, "__dict__", None)
            if own:
                add(digest, own)
        except Exception:
            # SystemRandom keeps no state. Anything else unreadable gets a
            # digest that never matches, so it counts as moved rather than
            # being taken as unchanged.
            if not {_P}isa(obj, random.SystemRandom):
                digest.update(os.urandom(16))
        states[key] = (label, digest.hexdigest())
    return states


def {_P}here_states({_P}prints):
    # What the caller's fingerprint of the state a loop reaches says about
    # each value's state, for a piece to compare with its own: only the
    # state digest, which is the same in any process for the same state
    # (a pickle is not: a set pickles in its own process's order).
    return {{
        label: found[1]
        for label, found in {_P}prints.items()
        if found is not None and found[1] is not None
    }}


def {_P}unlike({_P}here, {_P}prints):
    # The state a piece reaches that is not what the caller's was: a module
    # the piece imported afresh holds its file's value, not one the caller
    # set after importing it (``model.DT = 0.01``), and every piece would
    # compute with that. A job is sent no digest of the caller's (``here``
    # None): it reports its own, as one reason, which the caller compares
    # after it ran (``run``).
    mine = {_P}here_states({_P}prints)
    if {_P}here is None:
        import json
        return [{_THEIR_STATES!r} + json.dumps(sorted(mine.items()))] if mine else []
    return [
        "%s is not what it is here: the piece has its module's own value, "
        "not the one set in this process after the module was imported" % label
        for label in sorted({_P}here)
        if label in mine and mine[label] != {_P}here[label]
    ]


def {_P}moved({_P}before, {_P}after, {_P}reported):
    # What a piece's draws or seeding moved, by where it was found; not a
    # name already ``reported`` as changed (its pickle saw the state).
    if {_P}before is None or {_P}after is None:
        return [
            "the random generators the code it calls can reach, which could "
            "not all be found (more than {_WALK_LIMIT} objects to search)"
        ]
    labels = set()
    for key in set({_P}before) | set({_P}after):
        if {_P}before.get(key, (None, None))[1] != {_P}after.get(key, (None, None))[1]:
            labels.add(({_P}before.get(key) or {_P}after.get(key))[0])
    return [
        "a random number generator reachable from %s" % label
        for label in sorted(labels - set({_P}reported))
    ]


def {_P}seal({_P}record, {_P}known):
    # A digest of a log record as it is now, each object the chunk was handed
    # standing for itself. The log keeps the record's values, not copies, so
    # what a write consumed must still be what the record holds when the
    # chunk ends: ``out.extend(row)`` takes row's items *then*.
    import hashlib
    import pickle
    try:
        from cloudpickle import Pickler as base
    except ImportError:
        base = pickle.Pickler
    atomic = frozenset((int, float, complex, str, bytes, bool, type(None), range))
    # By identity: a type's ``==`` and hash are its metaclass's to answer.
    atomic_ids = frozenset(map(id, atomic))
    if atomic_ids.issuperset(map(id, map(type, {_P}record))):
        return ""
    known = {_P}known

    class Digest:
        def __init__(self):
            self.sha1 = hashlib.sha1()

        def write(self, data):
            self.sha1.update(data)

    class Marks(base):
        def persistent_id(self, obj):
            return id(obj) if id(obj) in known else None

    digest = Digest()
    try:
        Marks(digest, protocol=4).dump({_P}record)
    except Exception:
        return None
    return digest.sha1.hexdigest()


def {_P}sent_classes():
    # The ids of the classes cloudpickle rebuilt or sent by value here: the
    # caller knows each by the number it travelled under, so an instance
    # goes back to be one of the caller's own class.
    import sys
    module = sys.modules.get("cloudpickle.cloudpickle")
    tracked = getattr(module, "_DYNAMIC_CLASS_TRACKER_BY_CLASS", None) or {{}}
    return frozenset(id(kind) for kind in list(tracked))


def {_P}uncertified({_P}log, {_P}known, {_P}classes, {_P}env, {_P}items, {_P}outer):
    # Whether what the loop collected comes back from another process as
    # what it is here (invariant T, clustrix/AGENTS.md): (why not, paths,
    # names), the last two for ``dump``. Each object in the log is one that
    # existed before the loop (``paths``), a module's global (``names``), or
    # of a type listed here whose pickle, or ``rebuilt``, is known to keep
    # all of it, and held by nothing but the log -- something else that
    # holds it would go on holding the original while the caller got a
    # copy. ``classes``: the ids of the classes sent by value that were
    # here before the loop ran; one made since would be another class in
    # the caller.
    import collections
    import copyreg
    import datetime
    import decimal
    import enum
    import functools
    import gc
    import io
    import pathlib
    import random
    import re
    import sys
    import types
    known, classes = {_P}known, {_P}classes
    plain, all_plain, rebuilt = {_P}plain, {_P}all_plain, {_P}rebuilt
    cls, isa, digest = {_P}cls, {_P}isa, {_P}state
    numpy = sys.modules.get("numpy")
    torch = sys.modules.get("torch")
    pandas = sys.modules.get("pandas")
    ids = lambda kinds: frozenset(map(id, kinds))
    # Values: they cannot change, and only ``is`` tells one from its copy.
    values = [int, str, bytes, bool, type(None), range, type(Ellipsis),
              type(NotImplemented), re.Pattern, datetime.date,
              datetime.timedelta, datetime.timezone,
              # What a path keeps of its own text is worked out again.
              pathlib.PosixPath, pathlib.WindowsPath,
              pathlib.PurePosixPath, pathlib.PureWindowsPath]
    dated = [datetime.datetime, datetime.time]
    # Objects written in C whose pickle, tested on real ones, keeps all.
    opaque = [random.Random, object]
    frames, indexes, generators, trees, metrics, losses = (), (), (), (), (), ()
    if pandas is not None:
        values += [pandas.Timedelta, pandas.Period, type(pandas.NaT), type(pandas.NA)]
        dated.append(pandas.Timestamp)
        frames, indexes = (pandas.DataFrame, pandas.Series), (pandas.Index,)
        # From pandas 3 a frame never writes through to another's memory.
        copies_on_write = int(pandas.__version__.split(".")[0]) >= 3
    if numpy is not None:
        values.append(type(numpy.ma.masked))  # one object, pickled as itself
        generators = (numpy.random.Generator, numpy.random.RandomState)
        opaque += [numpy.random.SeedSequence]
        generators += (numpy.random.PCG64, numpy.random.PCG64DXSM,
                       numpy.random.MT19937, numpy.random.Philox,
                       numpy.random.SFC64)
    if "sklearn.tree._tree" in sys.modules:
        opaque.append(sys.modules["sklearn.tree._tree"].Tree)
    if "sklearn.neighbors._kd_tree" in sys.modules:
        trees = (sys.modules["sklearn.neighbors._kd_tree"].KDTree,)
    if "sklearn.metrics._dist_metrics" in sys.modules:
        metrics = (sys.modules["sklearn.metrics._dist_metrics"].DistanceMetric,)
    for name in ("sklearn._loss._loss", "_loss"):
        space = vars(sys.modules[name]) if name in sys.modules else {{}}
        losses += tuple(
            kind for title, kind in space.items()
            if title.startswith("Cy") and type(kind) is type
        )
    dated, values, opaque = ids(dated), ids(values), ids(opaque)
    sequences = (list, tuple, set, frozenset, collections.deque)
    mappings = (dict, collections.OrderedDict, collections.Counter,
                collections.defaultdict)
    exact = ids(sequences + mappings)
    code = (types.FunctionType, types.BuiltinFunctionType, type)
    c_methods = (types.MethodDescriptorType, types.WrapperDescriptorType)
    reducers = ("__reduce__", "__reduce_ex__", "__getstate__", "__setstate__",
                "__getnewargs__", "__getnewargs_ex__")

    def by_reference(obj):
        # Whether importing the name an object gives finds that object.
        name = getattr(obj, "__module__", None)
        if name is None and type(obj) is types.BuiltinFunctionType:
            name = "builtins"
        found = sys.modules.get(name) if type(name) is str else None
        if found is None or name == "__main__":
            return False
        for part in str(getattr(obj, "__qualname__", "")).split("."):
            found = getattr(found, part, None)
        return found is obj

    def of_c(klass):
        return not (cls(klass, "__flags__") & 512) or any(
            # Its own: ``__setattr__ = dict.__setitem__`` in a class
            # statement is dict's.
            any(type(member) is t for t in c_methods) and member.__objclass__ is klass
            for member in cls(klass, "__dict__").values()
        )

    def is_value(obj):
        kind = type(obj)
        if plain(obj) or id(kind) in values:
            return True
        if kind is tuple or kind is frozenset:
            return all(map(is_value, obj))
        if kind is slice:
            return all(map(is_value, (obj.start, obj.stop, obj.step)))
        if kind is decimal.Decimal:
            return not obj.is_nan()
        if id(kind) in dated:
            zone = obj.tzinfo
            return zone is None or type(zone) is datetime.timezone or (
                cls(type(zone), "__module__").split(".")[0]
                in ("zoneinfo", "pytz", "dateutil")
            )
        if pandas is not None and kind is pandas.Interval:
            return is_value(obj.left) and is_value(obj.right)
        if numpy is not None and issubclass(kind, numpy.dtype):
            return obj.metadata is None and obj.names is None
        if numpy is not None and issubclass(kind, numpy.generic):
            return cls(kind, "__module__").split(".")[0] == "numpy" and not (
                issubclass(kind, numpy.void)
                or issubclass(kind, numpy.inexact) and obj != obj
            )
        return False

    def is_nan(obj):
        kind = type(obj)
        return (
            any(kind is t for t in (float, complex, decimal.Decimal))
            or numpy is not None
            and issubclass(kind, numpy.inexact)
        ) and obj != obj

    def slots(obj):
        for klass in cls(type(obj), "__mro__"):
            if cls(klass, "__flags__") & 512:
                for name, member in cls(klass, "__dict__").items():
                    if type(member) is types.MemberDescriptorType:
                        try:
                            yield name, member.__get__(obj, type(obj))
                        except AttributeError:
                            pass

    def base_content(obj):
        # What an instance of a subclass of a container holds as one.
        for base in sequences + mappings[:2]:
            if isa(obj, base):
                if base in mappings:
                    return [part for pair in dict.items(obj) for part in pair]
                return list(cls(base, "__dict__")["__iter__"](obj))
        return []

    def own_reduce(kind):
        # Whether anything but object's own code says what a pickle holds.
        if any(kind is known_kind for known_kind in list(copyreg.dispatch_table)):
            return True
        for klass in cls(kind, "__mro__"):
            if klass is not object and any(
                name in cls(klass, "__dict__") for name in reducers
            ):
                return True
        return issubclass(kind, sequences + mappings)  # rebuilt by its methods

    def alike(one, other):
        # Whether two objects are the same type, value and sharing.
        pairs, there, back = [(one, other)], {{}}, {{}}
        while pairs:
            a, b = pairs.pop()
            kind = type(a)
            if a is b:
                continue
            if kind is not type(b):
                return False
            if is_value(a) or is_nan(a):
                if repr(a) != repr(b):
                    return False
                continue
            if id(a) in there or id(b) in back:
                if there.get(id(a), (None,))[0] is not b:
                    return False
                continue
            there[id(a)], back[id(b)] = (b, a), a
            if numpy is not None and kind is numpy.ndarray:
                if (a.dtype, a.shape) != (b.dtype, b.shape):
                    return False
                if a.dtype.hasobject:
                    pairs.extend(zip(a.ravel().tolist(), b.ravel().tolist()))
                elif a.tobytes() != b.tobytes():
                    return False
            elif rebuilt(a) is not None:
                # Written whole, whatever its own pickle keeps.
                pairs.append((dict(vars(a)), {{
                    name: value for name, value in vars(b).items() if name in vars(a)
                }}))
            elif id(kind) in exact or not of_c(kind):
                if isa(a, (set, frozenset)):
                    # In no order of its own: compared as a digest.
                    if digest(a) is None or digest(a) != digest(b):
                        return False
                    continue
                left, right = base_content(a), base_content(b)
                left.append(getattr(a, "default_factory", None))
                right.append(getattr(b, "default_factory", None))
                for base in (int, float, complex, str, bytes):
                    if isa(a, base) and base.__repr__(a) != base.__repr__(b):
                        return False
                if id(kind) not in exact:
                    for held, into in ((a, left), (b, right)):
                        space = getattr(held, "__dict__", None) or {{}}
                        members = dict(space, **dict(slots(held)))
                        for name in sorted(members, key=str):
                            into.extend((name, members[name]))
                if len(left) != len(right):
                    return False
                pairs.extend(zip(left, right))
            elif digest(a) is None or digest(a) != digest(b):
                return False
        return True

    # What one look at the log finds. ``edges``: how many references to
    # each object are the log's own; ``kept`` holds the only other one.
    paths, names, met = {{}}, {{}}, []
    kept, edges, stack, storages, reasons = {{}}, {{}}, [], {{}}, []

    def refuse(obj, why):
        kind = type(obj)
        reasons.append("a %s.%s %s" % (
            cls(kind, "__module__"), cls(kind, "__qualname__"), why
        ))

    def visit(child):
        if plain(child):
            return
        key = id(child)
        if key in names or key in paths and paths[key][2] is child:
            return
        if not met and key in known and known[key][1] is child and not is_value(child):
            met.append(True)  # it needs its path: looked for next time
        if key in edges:
            edges[key] += 1
        elif not is_value(child):
            edges[key] = 1
            kept[key] = child
            stack.append(key)

    def visit_all(children):
        if not all_plain(children):
            for child in children:
                visit(child)

    def class_travels(kind):
        return by_reference(kind) or id(kind) in classes

    def expand(obj):
        kind = type(obj)
        if isa(obj, code) or isa(obj, types.ModuleType):
            del kept[id(obj)]
            if isa(obj, types.ModuleType):
                if sys.modules.get(obj.__name__) is not obj:
                    refuse(obj, "that cannot be imported by its name")
            elif not (by_reference(obj) or id(obj) in classes):
                refuse(obj, "that is not found by its name (%s)" % obj.__qualname__)
        elif isa(obj, enum.Enum):
            del kept[id(obj)]
            if not class_travels(kind):
                refuse(obj, "of a class made in the loop")
        elif is_nan(obj) or id(kind) in opaque:
            pass
        elif id(kind) in exact:
            visit_all(base_content(obj))
            if kind is collections.OrderedDict:
                visit_all(list(dict.keys(obj)))  # held by its links as well
            if kind is collections.defaultdict:
                visit(obj.default_factory)
        elif numpy is not None and kind is numpy.ndarray:
            expand_array(obj)
        elif torch is not None and kind in (torch.Tensor, torch.nn.Parameter):
            expand_tensor(obj)
        elif kind in frames:
            expand_frame(obj, kind)
        elif indexes and isa(obj, indexes) and (
            cls(kind, "__module__").split(".")[0] == "pandas"
        ):
            expand_axis(obj, obj)
        elif kind in generators:
            visit(
                getattr(obj, "bit_generator", None)
                or getattr(obj, "_bit_generator", None)
                or getattr(obj, "seed_seq", None)
                or getattr(obj, "_seed_seq", None)
            )
        elif kind in trees:
            state = obj.__getstate__()
            for array in state[:4]:
                visit(array)  # the tree holds each twice: the array itself,
                visit(array)  # and a memoryview of it
            visit(state[11])
            visit(state[12])
        elif metrics and isa(obj, metrics):
            state = obj.__getstate__()
            if len(state) != 3:
                refuse(obj, "with a function of its own")
        elif any(kind is loss for loss in losses):
            # Either its class called with all it holds, or what Cython
            # writes for a class: (the class, its layout's checksum, all
            # it holds).
            made, arguments = obj.__reduce__()[:2]
            if not (
                all(map(is_value, arguments)) if made is kind
                else len(arguments) == 3 and arguments[0] is kind
                and arguments[2] == ()
            ):
                refuse(obj, "that is not on the list")
        elif kind is io.StringIO or kind is io.BytesIO:
            visit_all(list(vars(obj).values()))
        elif kind is functools.partial:
            visit_all([obj.func, obj.args, obj.keywords, *vars(obj).values()])
        elif kind is types.SimpleNamespace:
            visit_all(list(vars(obj).values()))
        elif rebuilt(obj) is not None:
            visit_all(list(vars(obj).values()))
            if numpy is not None and isa(obj, numpy.ndarray):
                expand_array(obj)
        else:
            expand_instance(obj, kind)

    def expand_array(obj):
        if obj.dtype.metadata is not None:
            refuse(obj, "whose dtype has metadata, which its pickle leaves out")
        if obj.dtype.hasobject:
            if obj.dtype != object:
                return refuse(obj, "with object fields")
            visit_all(obj.ravel().tolist())
        base = obj.base
        if base is not None:
            if type(base) is numpy.ndarray or (
                torch is not None and type(base) is torch.Tensor
            ):
                visit(base)
                if id(base) in paths or id(base) in names:
                    refuse(obj, "that is a view of an array the loop was handed")
            else:
                refuse(obj, "whose memory belongs to a %s" % cls(type(base), "__name__"))

    def expand_tensor(obj):
        if obj.grad_fn is not None:
            refuse(obj, "with a graph (grad_fn)")
        elif obj.grad is not None:
            refuse(obj, "with a gradient (.grad)")
        elif obj.layout is not torch.strided:
            refuse(obj, "that is not dense")
        elif getattr(obj, "__dict__", None):
            refuse(obj, "with attributes of its own")
        else:
            storages.setdefault(obj.untyped_storage()._cdata, []).append(obj)

    def expand_axis(obj, held):
        if held.dtype == object and not all(map(is_value, held)):
            refuse(obj, "holding objects")
        if not all(map(is_value, getattr(held, "names", None) or [held.name])):
            refuse(obj, "named by an object")

    def expand_frame(obj, kind):
        for name in vars(obj):
            # Before pandas 3, two notes about where a frame was taken
            # from, for a warning and for the other's cache.
            if name not in ("_mgr", "_item_cache", "_attrs", "_flags", "_name",
                            "_is_copy", "_cacher"):
                refuse(obj, "with an attribute (%s) its pickle leaves out" % name)
        visit_all(list(obj.attrs.values()))
        if not copies_on_write:
            for block in obj._mgr.blocks:
                held = getattr(block.values, "_ndarray", block.values)
                if type(held) is numpy.ndarray:
                    visit(held)
                else:
                    refuse(obj, "whose memory's owners cannot be counted")
        columns = [obj] if kind is pandas.Series else [
            obj.iloc[:, at] for at in range(obj.shape[1])
        ]
        for held in columns + list(obj.axes):
            expand_axis(obj, held)
        if not copies_on_write and kind is pandas.DataFrame:
            obj._clear_item_cache()  # columns looked up, over its memory

    def expand_instance(obj, kind):
        if issubclass(kind, BaseException):
            return refuse(obj, "(an exception: its traceback and cause are lost)")
        if of_c(kind):
            return refuse(obj, "that is not on the list")
        for base in cls(kind, "__mro__"):
            if of_c(base) and base is not object and id(base) not in exact and (
                id(base) not in values and base not in (float, complex)
            ):
                return refuse(obj, "built on %s.%s" % (
                    cls(base, "__module__"), cls(base, "__qualname__")
                ))
        if not class_travels(kind):
            return refuse(obj, "of a class made in the loop")
        if own_reduce(kind) and not alike(obj, pickled(obj)):
            return refuse(obj, "whose pickle does not keep all of it")
        space = getattr(obj, "__dict__", None)
        if type(space) is dict:
            visit_all(list(space.values()))
        visit_all([value for _, value in slots(obj)])
        visit_all(base_content(obj))

    def pickled(obj):
        # A copy, but for what ``dump`` will write as a path or a name.
        import io
        import pickle
        try:
            from cloudpickle import Pickler as writer
        except ImportError:
            writer = pickle.Pickler
        itself = []

        class Out(writer):
            def persistent_id(self, part):
                if id(part) in paths or id(part) in names:
                    itself.append(part)
                    return len(itself) - 1
                return None

        class Back(pickle.Unpickler):
            def persistent_load(self, number):
                return itself[number]

        buffer = io.BytesIO()
        Out(buffer, protocol=4).dump(obj)
        return Back(io.BytesIO(buffer.getvalue())).load()

    def held_elsewhere():
        # One entry of a dict and nothing else: what a reference count reads
        # for ``kept[key]`` beyond the references the log holds.
        alone = {{0: []}}
        base = sys.getrefcount(alone[0])
        return [
            key for key in kept
            if sys.getrefcount(kept[key]) - base != edges[key]
        ]

    def storages_elsewhere():
        count = getattr(torch._C, "_storage_Use_Count", None)
        lone = torch.empty(1)
        for key, tensors in storages.items():
            if len(tensors) > 1:
                refuse(tensors[0], "that shares its memory with another collected")
            elif count is None:
                refuse(tensors[0], "whose memory's owners cannot be counted")
            elif count(key) != count(lone.untyped_storage()._cdata):
                refuse(tensors[0], "whose memory something else holds")

    counted = sys.version_info < (3, 14) and (
        getattr(sys, "_is_gil_enabled", lambda: True)()
    )

    def look():
        # Fills ``reasons``. Nothing here outlives the call but ``kept``.
        for found in (kept, edges, stack, storages, reasons, met):
            found.clear()
        for record in {_P}log:
            # A call's keywords, last, are a dict the log made: with none
            # given it is nothing collected. (No key is a dict.)
            bare = len(record) > 2 and type(record[-1]) is dict and not record[-1]
            visit_all(record[1:-1] if bare else record[1:])
        while stack:
            expand(kept[stack.pop()])
            if len(reasons) > 20:
                return
        if not counted:
            if kept:
                reasons.append("something on a Python whose references cannot be counted")
            return
        if storages:
            storages_elsewhere()
        storages.clear()
        held = held_elsewhere()
        if held:
            gc.collect()  # a cycle nothing reaches may hold one
            held = held_elsewhere()
        for key in held:
            refuse(kept[key], "that something besides the loop's results holds")

    try:
        look()
        if reasons or met:
            paths.update({_P}index({_P}env, {_P}items, {_P}outer))
            look()
        if reasons:
            names.update({_P}global_index())
            look()
    except Exception as error:
        reasons.append("something that could not be examined (%s: %s)" % (
            cls(type(error), "__name__"), error
        ))
    return sorted(set(reasons)), paths, names


def {_P}silence():
    # What the witness's iteration prints, logs or warns is thrown away: it
    # ran once already, or will, in the piece it belongs to. Python's
    # streams, file descriptors 1 and 2, logging and warnings, restored by
    # ``speak``.
    import logging
    import os
    import sys
    import warnings
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    caught = warnings.catch_warnings(record=True)
    caught.__enter__()
    disabled = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    devnull = open(os.devnull, "w")
    descriptors = []
    for fd in (1, 2):
        try:
            descriptors.append((fd, os.dup(fd)))
            os.dup2(devnull.fileno(), fd)
        except OSError:
            pass
    streams = (sys.stdout, sys.stderr)
    sys.stdout = sys.stderr = devnull
    return streams, descriptors, devnull, caught, disabled


def {_P}speak({_P}quiet):
    import logging
    import os
    import sys
    streams, descriptors, devnull, caught, disabled = {_P}quiet
    try:
        devnull.flush()
    except Exception:
        pass
    sys.stdout, sys.stderr = streams
    for fd, saved in descriptors:
        os.dup2(saved, fd)
        os.close(saved)
    devnull.close()
    logging.disable(disabled)
    caught.__exit__(None, None, None)


def {_P}witness_items({_P}table, {_P}items, {_P}kept=(), {_P}caller_pid=None):
    # The next piece's first item, as a list of one, for this piece to run
    # once more after its own -- or None: no table (the loop's calls are not
    # safe to repeat), the last piece, or a first item that cannot be told
    # from another piece's. A copy: the witness must not touch what the
    # next piece is handed.
    if not {_P}table or not len({_P}items):
        return None
    try:
        key = (len({_P}items), {_P}item_digest({_P}items[0]))
    except Exception:
        return None
    found = [entry[2] for entry in {_P}table if (entry[0], entry[1]) == key]
    if len(found) != 1:
        return None
    import os
    if {_P}caller_pid is not None and {_P}caller_pid != os.getpid():
        # In another process the table is this piece's own copy, unpickled
        # with its values and items (``packing``): the item as it is keeps
        # what it shares with them, as the next piece's does there.
        return [found[0]]
    # An object a module's global holds stays itself in the copy, as it
    # does in what a piece is sent: ``kept``, what ``unpack`` loaded as
    # references (``x is hm.MISSING``).
    import io
    import pickle
    try:
        from cloudpickle import Pickler as base
    except ImportError:
        base = pickle.Pickler
    index = {{id(obj): obj for obj in {_P}kept}}
    kept = []

    class Keep(base):
        def persistent_id(self, obj):
            if id(obj) in index:
                kept.append(obj)
                return len(kept) - 1
            return None

    class Back(pickle.Unpickler):
        def persistent_load(self, number):
            return kept[number]

    try:
        buffer = io.BytesIO()
        Keep(buffer, protocol=4).dump(found[0])
        return [Back(io.BytesIO(buffer.getvalue())).load()]
    except Exception:
        return None


def {_P}note({_P}log, {_P}marks, {_P}known, {_P}record):
    {_P}log.append({_P}record)
    {_P}marks.append({_P}seal({_P}record, {_P}known))


def {_P}note_handed({_P}log, {_P}marks, {_P}known, {_P}record):
    # A method call that may change what it is handed, which the loop
    # reads again: made after the loop, it would change it too late. Its
    # arguments (the record's last two payloads) must be immutable; if not,
    # the mark says so and the loop runs in order.
    atomic = (int, float, complex, str, bytes, bool, type(None), range)

    def fixed(value):
        if type(value) is tuple or type(value) is frozenset:
            return all(fixed(part) for part in value)
        return any(type(value) is t for t in atomic)

    positional, keywords = {_P}record[-2], {_P}record[-1]
    if all(map(fixed, positional)) and all(map(fixed, keywords.values())):
        {_P}note({_P}log, {_P}marks, {_P}known, {_P}record)
        return
    {_P}log.append({_P}record)
    {_P}marks.append({_HANDED_MARK!r})


def {_P}stale({_P}log, {_P}marks, {_P}known):
    # Whether a record changed after its write was logged.
    for record, mark in zip({_P}log, {_P}marks):
        if mark and mark != {_HANDED_MARK!r} and {_P}seal(record, {_P}known) != mark:
            return True
    return False


def {_P}hashed({_P}key):
    hash({_P}key)
    return {_P}key


def {_P}clock():
    import time
    return time.perf_counter()


def {_P}mark({_P}error, {_P}at, {_P}items, {_P}changes, {_P}unlike, {_P}env=None):
    # Which iteration of this piece raised: (position in the piece, how many
    # items the piece had, a digest of the item, why the piece's result
    # would not have been the direct call's), recorded for the exception, for ``run``
    # to find its number and to decide whether to trust it. ``changes`` is
    # the piece's own check of what it changed (``state_changes``) and
    # ``unlike`` what it started from that is not the caller's: a piece
    # whose success would have been refused for either may have raised an
    # error a direct call never meets. Nothing of the item itself travels:
    # the caller holds the items and describes the one that failed. An
    # Exception here never hides the error; a check that cannot run is a
    # reason not to trust it.
    import hashlib
    if {_P}at < 0:
        return
    try:
        digest = {_P}item_digest({_P}items[{_P}at])
    except Exception:
        digest = None
    try:
        suspect = tuple(str(reason) for reason in {_P}changes())
        suspect += tuple(str(reason) for reason in {_P}unlike)
    except Exception:
        suspect = ("what the piece changed, which could not be checked",)
    # Which of the error's top-level arguments are, by identity, one of the
    # piece's items or a value it was handed: the caller puts its own
    # object back there (``_kept_arguments``), as a direct call's error
    # holds it. A value (a number, a string) needs nothing.
    try:
        import json
        atomic = (int, float, complex, str, bytes, bool, type(None))
        kept = []
        for index, argument in enumerate(getattr({_P}error, "args", ())):
            if any(type(argument) is t for t in atomic):
                continue
            found = [
                [index, "item", position]
                for position, item in enumerate({_P}items)
                if item is argument
            ] or [
                [index, "env", name]
                for name, value in ({_P}env or {{}}).items()
                if value is argument and not name.startswith({_P!r})
            ]
            if found:
                kept.append(found[0])
        if kept:
            suspect += ({_KEPT_ARGS!r} + json.dumps(kept),)
    except Exception:
        pass
    # Beside the exception, never on it (``loop_workers.MARKS``).
    import sys
    sys.__dict__.setdefault({_MARKS!r}, {{}})[id({_P}error)] = (
        {_P}error, ({_P}at, len({_P}items), digest, suspect)
    )


def {_P}item_digest({_P}item):
    # cloudpickle, as the item was sent: stdlib pickle cannot pickle a
    # class of __main__ (or a lambda) in a worker, and the item would go
    # unidentified. The caller digests its own items the same way; a tensor
    # by its contents (``digest_pickler``), or its copy would not match.
    import hashlib
    return hashlib.sha256({_P}digest_dumps({_P}item)).hexdigest()


def {_P}whole({_P}func, {_P}args, {_P}kwargs):
    # The function, undivided, with the caller's arguments: sent as code
    # with the split, so the worker needs nothing of clustrix to run it.
    return {_P}func(*{_P}args, **{_P}kwargs)


def {_P}kinds({_P}env, {_P}required):
    # Why a write the split would postpone could raise, or None. Each of
    # ``required`` is (collector, kind); the write cannot raise only on an
    # exact list or deque ("sequence") or dict ("mapping"). A method call
    # handed a value the loop reads again leaves it as it was only on a
    # built-in container ("container") or a logger ("logger").
    import collections
    import logging
    allowed = {{
        "sequence": (list, collections.deque),
        "mapping": (dict,),
        "container": (
            list, collections.deque, dict, set, collections.defaultdict,
            collections.OrderedDict, collections.Counter,
        ),
        "logger": (logging.Logger, logging.RootLogger, logging.LoggerAdapter),
    }}
    for name, kind in {_P}required:
        if name in {_P}env and type({_P}env[name]) not in allowed[kind]:
            if kind in ("container", "logger"):
                return (
                    "%s is a %s, and the loop hands its methods values it "
                    "reads again; a split makes those calls after the loop, "
                    "and only a built-in container's methods and a logger's "
                    "are known to leave what they are handed as it was"
                    % (name, {_P}cls(type({_P}env[name]), "__name__"))
                )
            return (
                "%s is a %s, and a change the loop makes to it could raise; "
                "only appending to a list or deque, or setting an item of a "
                "dict, is known not to"
                % (name, {_P}cls(type({_P}env[name]), "__name__"))
            )
    return None


def {_P}side_effect_free({_P}function, {_P}seen=()):
    # Whether the bytecode of a Python function shows it to compute from
    # what it is handed and nothing else: for the few calls a postponed
    # write makes by itself (a key's ``__hash__`` and ``__eq__``, a
    # defaultdict's factory). It may store only its own variables, and
    # name only the built-ins and types below; anything else is a no.
    import collections
    import dis
    import types
    if type({_P}function) is not types.FunctionType:
        return type({_P}function) in (
            types.WrapperDescriptorType, types.MethodDescriptorType
        )
    if {_P}libraries()[0]({_P}function.__code__.co_filename):
        return True
    if {_P}function in {_P}seen:
        return True
    allowed = {{id(value) for value in (
        hash, isinstance, issubclass, type, len, abs, round, sorted, repr, min,
        max, sum, any, all, zip, enumerate, map, range, tuple, list, dict, set,
        frozenset, int, float, complex, str, bytes, bool, NotImplemented,
        collections.defaultdict, collections.deque, collections.Counter,
        collections.OrderedDict,
    )}}
    space = {_P}function.__globals__
    builtin = space.get("__builtins__", {{}})
    builtin = builtin if type(builtin) is dict else vars(builtin)
    pending = [{_P}function.__code__]
    while pending:
        code = pending.pop()
        for step in dis.get_instructions(code):
            name = step.argval
            if step.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                value = space.get(name, builtin.get(name))
                if value is not None and id(value) in allowed:
                    continue
                if type(value) is types.ModuleType and value.__name__ == "numpy":
                    continue
                return False
            if "ATTR" in step.opname or "METHOD" in step.opname:
                if not step.opname.startswith("LOAD"):
                    return False
                if type(name) is str and (
                    name in {_CHANGES!r} or name == "random"
                ):
                    return False
            if step.opname.startswith(("STORE_", "DELETE_")) and (
                "FAST" not in step.opname
            ) or step.opname.startswith("IMPORT_"):
                return False
        pending.extend(c for c in code.co_consts if type(c) is types.CodeType)
    return True


def {_P}postponable({_P}holders, {_P}steps, {_P}operation, {_P}slots, {_P}key=None):
    # Why making a write later could run code that is not on this list, or
    # None (invariant P, clustrix/AGENTS.md), and what each value the loop
    # logs for it must be: (why, {{slot: kind}}), for ``unlisted``.
    # ``holders`` are what the write starts from: a collector, or the values
    # the loop put in one. ``steps`` lead from there to what is written:
    # "[]" into an item, any other the attribute of that name.
    import collections
    import logging
    import sys
    import types
    cls, pure, library_class = {_P}cls, {_P}side_effect_free, {_P}libraries()[1]
    numpy = sys.modules.get("numpy")
    torch = sys.modules.get("torch")
    pandas = sys.modules.get("pandas")
    arrays = () if numpy is None else (numpy.ndarray,)
    tensors = () if torch is None else (torch.Tensor,)
    frames = () if pandas is None else (pandas.DataFrame,)
    mappings = (dict, collections.defaultdict, collections.OrderedDict,
                collections.Counter)
    ordered = (list, collections.deque)
    containers = ordered + mappings + (set,)
    kind_of = lambda obj, kinds: any(type(obj) is kind for kind in kinds)

    def is_a(obj):
        return "is a %s.%s" % (
            cls(type(obj), "__module__"), cls(type(obj), "__qualname__")
        )

    def plain_attribute(obj, name):
        # Whether reading and setting it runs no code of the object's.
        mro = cls(type(obj), "__mro__")
        for own, default in (
            ("__setattr__", object), ("__getattribute__", object),
        ):
            for klass in mro:
                if own in cls(klass, "__dict__"):
                    if klass is not default:
                        return False
                    break
        for klass in mro:
            member = cls(klass, "__dict__").get(name)
            if member is not None:
                return type(member) is types.MemberDescriptorType or not (
                    hasattr(type(member), "__set__")
                )
        return type(getattr(obj, "__dict__", None)) is dict

    current = list({_P}holders)
    how, name = {_P}operation
    wanted = {{}}
    # The log's fields that hold the indexes the steps go by.
    indexes = list({_P}slots[1:] if how in ("item", "attribute") else {_P}slots)
    for step in {_P}steps:
        inside = []
        if step == "[]":
            wanted[indexes.pop(0)] = (
                "index" if current and not any(kind_of(o, mappings) for o in current)
                else "hashed"
            )
        for obj in current:
            if step != "[]":
                if library_class(type(obj)) or not plain_attribute(obj, step):
                    return "%s, whose .%s could run code when it is read" % (
                        is_a(obj), step
                    ), {{}}
                space = getattr(obj, "__dict__", {{}})
                if step in space:
                    inside.append(space[step])
                elif hasattr(obj, step) and any(
                    type(cls(k, "__dict__").get(step)) is types.MemberDescriptorType
                    for k in cls(type(obj), "__mro__")
                ):
                    inside.append(getattr(obj, step))
                else:
                    return "%s, which does not hold .%s itself" % (is_a(obj), step), {{}}
            elif kind_of(obj, mappings):
                inside.extend(dict.values(obj))
                factory = getattr(obj, "default_factory", None)
                if factory is not None:
                    if not (kind_of(factory, (type,)) and any(
                        factory is t for t in containers + (int, float, str, tuple)
                    )) and not pure(factory):
                        return "has a default_factory that is not known to be pure", {{}}
                    inside.append(factory())
            elif kind_of(obj, ordered + (tuple,)):
                inside.extend(obj)
            elif kind_of(obj, arrays) and not obj.dtype.hasobject or kind_of(
                obj, tensors
            ):
                inside.append(obj)
            else:
                return is_a(obj), {{}}
        current = inside
    for obj in current:
        if how == "call":
            if kind_of(obj, containers) and callable(getattr(type(obj), name, None)):
                if name.startswith("_") or name == "sort":
                    return "is changed by .%s()" % name, {{}}
                if name in ("append", "appendleft", "clear", "reverse", "rotate"):
                    continue
                wanted[{_P}slots[-2]] = (
                    "inserted" if name == "insert"
                    else "iterated" if kind_of(obj, ordered) and "extend" in name
                    else "values" if kind_of(obj, ordered)
                    else "hashed"
                )
                wanted[{_P}slots[-1]] = "hashed"
            elif kind_of(obj, (logging.Logger, logging.RootLogger,
                               logging.LoggerAdapter)) and name in {_LOGS!r}:
                logger = obj
                while logger is not None:
                    parts = [logger] + list(getattr(logger, "handlers", ()))
                    parts += [getattr(p, "formatter", None) for p in parts]
                    parts += [f for p in parts for f in getattr(p, "filters", ())]
                    for part in parts:
                        if part is not None and not library_class(type(part)):
                            return "logs through a %s" % (
                                cls(type(part), "__qualname__")
                            ), {{}}
                    logger = getattr(logger, "logger", None) or (
                        logger.parent if getattr(logger, "propagate", False) else None
                    )
                wanted[{_P}slots[-2]] = wanted[{_P}slots[-1]] = "printed"
            else:
                return is_a(obj), {{}}
        elif how == "attribute":
            if library_class(type(obj)) or not plain_attribute(obj, name):
                return "%s, whose .%s could run code when it is set" % (
                    is_a(obj), name
                ), {{}}
        elif how == "item":
            key, value = {_P}slots[-1], {_P}slots[0]
            if kind_of(obj, mappings):
                wanted[key] = "hashed"
            elif kind_of(obj, ordered):
                wanted[key] = "index"
                if kind_of({_P}key, (slice,)):
                    wanted[value] = "iterated"
            elif kind_of(obj, arrays):
                wanted[key] = "index"
                if not obj.dtype.hasobject:
                    wanted[value] = "operand"
            elif kind_of(obj, tensors):
                wanted[key], wanted[value] = "index", "operand"
            elif kind_of(obj, frames) and not {_P}steps:
                wanted[key], wanted[value] = "label", "operand"
            else:
                return is_a(obj), {{}}
        elif not {_P}operand(obj):  # "add": ``acc += v``, ``acc = acc + v``
            return is_a(obj), {{}}
        else:
            wanted[{_P}slots[-1]] = "operand"
    if how == "add" and not current:
        wanted[{_P}slots[-1]] = "operand"
    return None, wanted


def {_P}pure_key({_P}obj):
    # Whether hashing an object and comparing it run only listed code.
    import enum
    kind = type({_P}obj)
    if {_P}plain({_P}obj):
        return True
    if kind is tuple or kind is frozenset:
        return all(map({_P}pure_key, {_P}obj))
    if {_P}isa({_P}obj, enum.Enum):
        return True
    if not {_P}pure_key_class(kind):
        return False
    if {_P}isa({_P}obj, tuple) and not {_P}libraries()[1](kind):
        return all(map({_P}pure_key, tuple.__iter__({_P}obj)))
    return True


def {_P}pure_key_class({_P}kind):
    # Whether a class's ``__hash__`` and ``__eq__`` are listed code.
    if {_P}libraries()[1]({_P}kind):
        return True
    for name in ("__hash__", "__eq__"):
        for klass in {_P}cls({_P}kind, "__mro__"):
            member = {_P}cls(klass, "__dict__").get(name)
            if member is not None:
                if not {_P}side_effect_free(member):
                    return False
                break
    return True


def {_P}operand({_P}obj):
    # Whether arithmetic on an object runs only listed code: a number, a
    # string, a container, an array, a tensor or a pandas object, exactly.
    import collections
    import datetime
    import decimal
    import fractions
    import sys
    kind = type({_P}obj)
    if {_P}plain({_P}obj) or any(kind is t for t in (
        float, complex, list, tuple, dict, set, frozenset, collections.deque,
        collections.Counter, collections.defaultdict, collections.OrderedDict,
        decimal.Decimal, fractions.Fraction, datetime.timedelta, datetime.date,
        datetime.datetime, bytearray, slice,
    )):
        return True
    numpy, pandas = sys.modules.get("numpy"), sys.modules.get("pandas")
    torch, sparse = sys.modules.get("torch"), sys.modules.get("scipy.sparse")
    if numpy is not None and issubclass(kind, (numpy.generic, numpy.ndarray)):
        return {_P}libraries()[1](kind) and not {_P}obj.dtype.hasobject
    if torch is not None and (kind is torch.Tensor or kind is torch.nn.Parameter):
        return True
    if sparse is not None and sparse.issparse({_P}obj):
        return {_P}libraries()[1](kind)
    if pandas is None:
        return False
    if any(kind is t for t in (pandas.Timestamp, pandas.Timedelta, pandas.Series,
                               pandas.DataFrame)) or (
        issubclass(kind, (pandas.Index, pandas.api.extensions.ExtensionArray))
    ):
        if not {_P}libraries()[1](kind):
            return False
        columns = {_P}obj.dtypes if kind is pandas.DataFrame else (
            [getattr({_P}obj, "dtype", None)]
        )
        return not any(dtype == object for dtype in columns) or all(
            {_P}plain(v) or type(v) is float
            for v in ({_P}obj.to_numpy().ravel().tolist())
        )
    return False


def {_P}unlisted({_P}log, {_P}wanted):
    # Why a value the loop logged is not what its write needs it to be for
    # the write to run only listed code when it is made (``postponable``).
    if not {_P}wanted:
        return []
    import collections
    import types
    found = set()
    plain, pure_key, operand = {_P}plain, {_P}pure_key, {_P}operand
    listed = (list, tuple, set, frozenset, dict, collections.deque, str, bytes,
              range, collections.Counter, collections.OrderedDict,
              collections.defaultdict)

    def is_label(key):
        return plain(key) or type(key) is tuple and all(map(plain, key))

    def iterated(value):
        return any(type(value) is t for t in listed) or operand(value)

    def is_index(key):
        if type(key) is tuple or type(key) is list:
            return all(map(is_index, key))
        return plain(key) or key is Ellipsis or type(key) is slice or operand(key)

    def printed(value):
        if any(type(value) is t for t in listed) and type(value) is not str:
            parts = list(value)
            if isinstance(value, dict):
                parts += list(dict.values(value))
            return all(map(printed, parts))
        kind = type(value)
        if {_P}libraries()[1](kind):
            return True
        return all(
            {_P}side_effect_free(getattr(kind, name))
            for name in ("__str__", "__repr__", "__format__")
        )

    def fits(value, kind):
        if kind == "operand":
            return operand(value)
        if kind == "index":
            return is_index(value)
        if kind == "label":
            return is_label(value)
        if kind == "iterated":
            return all(map(iterated, value)) if type(value) is tuple else iterated(value)
        if kind == "inserted":
            return len(value) == 2 and is_index(value[0])
        if kind == "values":
            return all(map(plain, value))
        if kind == "printed":
            return printed(value)
        # "hashed": a key, or a method's arguments: each is a key, or holds
        # keys that are hashed when the method goes over it.
        for part in (dict.values(value) if type(value) is dict else (value,)):
            for one in part if type(part) is tuple else (part,):
                if any(one_type is type(one) for one_type in listed):
                    if not all(map(pure_key, one)):
                        return False
                elif not pure_key(one):
                    return False
        return True

    wanted = {{number: dict(needs) for number, needs in {_P}wanted.items()}}
    for record in {_P}log:
        for slot, kind in {_P}wanted.get(record[0], {{}}).items():
            if type(kind) is tuple:
                # What a later write goes into: listed itself, all the way,
                # and it says what that write's own values must be.
                number, steps, operation, slots = kind
                why, needs = {_P}postponable([record[slot]], steps, operation, slots)
                if why is not None:
                    found.add("a value that a later write goes into, which " + why)
                wanted.setdefault(number, {{}}).update(needs)
    for record in {_P}log:
        for slot, kind in wanted.get(record[0], {{}}).items():
            if type(kind) is not tuple and not fits(record[slot], kind):
                found.add(
                    "a %s.%s, whose own code a write to what it collects in "
                    "would run after the loop" % (
                        {_P}cls(type(record[slot]), "__module__"),
                        {_P}cls(type(record[slot]), "__qualname__"),
                    )
                )
    return sorted(found)


def {_P}opened({_P}items):
    # An object whose items come from its own Python code -- a class with
    # ``__iter__`` (a generator method, say) or only ``__getitem__`` -- is
    # asked for its iterator here, once, as the loop itself would ask. What
    # that returns says whether the items can be listed before the first
    # iteration: listing a generator would run it ahead of the loop. So is
    # a proxy written in C that hands iteration to what it wraps (a
    # mappingproxy, a weakref proxy): what it wraps may be such a class.
    import types
    import weakref
    kind = type({_P}items)
    if hasattr(kind, "__next__"):
        return {_P}items
    if any(
        kind is k
        for k in (types.MappingProxyType, weakref.ProxyType, weakref.CallableProxyType)
    ):
        return iter({_P}items)
    method = getattr(kind, "__iter__", None)
    if {_P}isa(method, types.FunctionType) or (
        method is None
        and {_P}isa(getattr(kind, "__getitem__", None), types.FunctionType)
    ):
        return iter({_P}items)
    return {_P}items


def {_P}steady_index({_P}obj):
    # Whether an object is a pandas Index a body that reaches it may still
    # be divided over. One can be changed in place (``np.asarray(df.columns)
    # [2] = "z"``; pandas 2's ``.values`` too), and a direct call then meets
    # the new label. So: iterating it again must run only pandas' and
    # NumPy's code over what it holds (the loop run in order goes over it,
    # not over the list), and the change must show in its pickle (the
    # pieces' digests). A MultiIndex iterates tuples it keeps beside the
    # codes it pickles, where a change shows nowhere.
    import sys
    pandas = sys.modules.get("pandas")
    if pandas is None or not {_P}isa({_P}obj, pandas.Index):
        return False
    top = lambda kind: str({_P}cls(kind, "__module__")).split(".")[0]
    return (
        not {_P}isa({_P}obj, pandas.MultiIndex)
        and top(type({_P}obj)) == "pandas"
        and all(
            top(type(held)) in ("pandas", "numpy", "builtins")
            for held in vars({_P}obj).values()
        )
    )


def {_P}again({_P}source, {_P}items):
    # What a loop run in order iterates, when it is not the list the items
    # were copied into: the object the loop runs over, if iterating it again
    # runs exactly what a direct call's loop would. A direct call reads each
    # item as it reaches it, after the iterations before it have run -- an
    # array a helper changes, a dict that grows and raises. That holds only
    # when the whole of iterating it is C code reading the object's own
    # storage, so a second iteration runs nothing a direct call's did not:
    # exactly one of the types below. Being written in C is not enough: a
    # mappingproxy, a weakref proxy or a memoryview hands iteration to what
    # it wraps, which may be the project's ``__iter__`` (a queue it drains).
    # A dict view iterates its dict's table, never the dict's ``__iter__``,
    # so one over a dict subclass is included. An OrderedDict is not: its
    # iteration looks each key up, which runs the key's ``__hash__`` and
    # ``__eq__``. Anything else -- a subclass of
    # any of these, a Series, an iterator (used up by listing) -- makes it
    # None, and the list is used: listing must then have been shown to give
    # the items a direct call gets (``lazy``).
    import array
    import collections
    import sys
    if {_P}steady_index({_P}source):
        return {_P}source
    if {_P}items is not {_P}source:
        return None
    plain = dict()
    kinds = set((
        list, tuple, range, str, bytes, bytearray, dict, set, frozenset,
        type(plain.keys()), type(plain.values()), type(plain.items()),
        collections.deque, collections.defaultdict, array.array,
    ))
    numpy = sys.modules.get("numpy")
    if numpy is not None:
        kinds.add(numpy.ndarray)
    return {_P}source if type({_P}source) in kinds else None


"""


def _generate(
    function: ast.FunctionDef,
    loop: ast.For,
    before: Sequence[ast.stmt],
    after: Sequence[ast.stmt],
    analysis: LoopAnalysis,
    sites: List[_Site],
    parameters: List[str],
    defined_before: Set[str],
) -> Tuple[ast.Module, Tuple[str, ...], Tuple[str, ...]]:
    accumulators = set(analysis.accumulators)
    body_names = tuple(sorted((_loaded(loop.body) & defined_before) - accumulators))
    post_names = tuple(
        sorted(((_bound_on_entry(after) & defined_before) | accumulators))
    )
    env_names = tuple(sorted(set(body_names) | set(post_names)))
    # Names the body reads that are not the function's own: globals, the
    # variables of an enclosing function, builtins. Which of them are data
    # is only known when there are values to look at.
    outer_names = tuple(
        sorted(
            _loaded(loop.body)
            - defined_before
            - _stored(loop.body)
            - _stored([loop.target])
        )
    )

    # -- pre ------------------------------------------------------------------
    pre_body: List[ast.stmt] = []
    for name in parameters:
        pre_body.extend(_parse_statements(f"{name} = {_P}args[{name!r}]"))
    transformer = _ReturnsAsTuples()
    pre_body.extend(transformer.visit(_clone(stmt)) for stmt in before)
    written = tuple(sorted(accumulators))
    guarded_writes = tuple(
        sorted(
            {
                (site.root, kind)
                for site in sites
                if site.guarded
                for kind in [_conditional_kind(site.stmt)]
                if kind is not None
            }
            | {
                (site.root, site.leaves_arguments)
                for site in sites
                if site.leaves_arguments is not None
            }
        )
    )
    # The attributes the body names: ``model.RNG.normal()`` reaches the
    # module ``model`` through them (``generators``).
    attributes = tuple(
        sorted(
            {
                node.attr
                for stmt in loop.body
                for node in ast.walk(stmt)
                if isinstance(node, ast.Attribute)
            }
        )
    )
    pre_body.extend(_parse_statements(f"""
            {_P}source = {ast.unparse(loop.iter)}
            {_P}items = {_P}opened({_P}source)
            {_P}ordered = {_P}again({_P}source, {_P}items)
            {_P}scope = locals()
            {_P}found = {{{_P}n: {_P}scope[{_P}n] for {_P}n in {env_names!r} if {_P}n in {_P}scope}}
            {_P}outer = {_P}outside({outer_names!r}, {_P}found)
            {_P}readable = dict({_P}outer)
            {_P}readable.update({_P}found)
            {_P}reads = {body_names!r} + tuple(sorted({_P}outer))
            # What the code the body calls reaches is read too: a helper,
            # a property, a method or a metaclass property that reads a
            # module global holding what the loop collects into, or the
            # object the loop runs over.
            {_P}shared = None
            {_P}reach = {{}}
            {_P}visited = []
            if {_P}generators(
                {outer_names!r},
                {{
                    {_P}n: {_P}v for {_P}n, {_P}v in {_P}found.items()
                    if {_P}n not in {written!r}
                }},
                {attributes!r},
                {_P}reach,
                None,
                False,
                {_P}visited,
            ) is None:
                {_P}shared = (
                    "the values the code it calls can reach could not all "
                    "be searched (more than {_WALK_LIMIT} objects)"
                )
            {_P}reach.update({_P}readable)
            # Last, so a reader with a name is the one reported.
            {_P}reach["what the code the loop calls reaches"] = {_P}visited
            {_P}readers = {_P}reads + tuple(
                sorted(set({_P}reach) - set({_P}readable))
            )
            if not {_P}shared:
                {_P}shared = {_P}frames({_P}visited)
            # Decided before the items are listed: listing a generator uses
            # it up, and may run code that belongs between iterations.
            if not {_P}shared:
                {_P}shared = {_P}lazy({_P}items, {_P}reach, {_P}readers, {_P}source)
                if {_P}shared:
                    # About this call's values, not the function.
                    {_P}shared = {_PER_CALL!r} + {_P}shared
            del {_P}source
            if not {_P}shared:
                {_P}shared = {_P}kinds({_P}found, {guarded_writes!r})
            if not {_P}shared:
                {_P}shared = {_P}aliases(
                    {_P}reach, {written!r}, {_P}readers, {_P}items
                )
            del {_P}reach, {_P}visited, {_P}readers
            if not {_P}shared and not isinstance({_P}items, range):
                {_P}items = list({_P}items)
                {_P}shared = {_P}aliases({_P}readable, {written!r}, (), {_P}items)
            if {_P}shared and {_P}inline:
                return ("fallback", {_P}shared, {_P}rest({_P}found, {_P}items))
            if not {_P}inline:
                # Run here: what a direct call would hold until it returns
                # stays held, for what only refers to it weakly (a pandas 2
                # frame warns that it is a slice of one still there).
                {_P}found[{_ALIVE!r}] = [
                    {_P}held for {_P}name, {_P}held in locals().items()
                    if not {_P}name.startswith({_P!r})
                ]
            return ("env", {_P}found, {_P}items, {_P}shared, {_P}ordered)
            """))
    pre = _function(f"{_P}pre", [f"{_P}args", f"{_P}inline=False"], pre_body)

    # -- body -----------------------------------------------------------------
    # Rewritten on a copy: the original statements are still being analysed
    # as the surroundings of any later loop.
    copies: Dict[int, Any] = {}
    body_copy = _clone(loop.body, copies)
    numbers = {
        id(copies[id(site.stmt)]): (number, site) for number, site in enumerate(sites)
    }
    logged_body = [_LogWrites(numbers).visit(stmt) for stmt in body_copy]
    # Whether the loop's own code imports torch: only then does the RNG
    # check import it before the first iteration (``torch_rng``).
    loads_torch = any(
        (
            isinstance(node, ast.Import)
            and any(alias.name.split(".")[0] == "torch" for alias in node.names)
        )
        or (
            isinstance(node, ast.ImportFrom)
            and not node.level
            and (node.module or "").split(".")[0] == "torch"
        )
        for stmt in loop.body
        for node in ast.walk(stmt)
    )
    body_statements: List[ast.stmt] = _parse_statements(f"""
            {_P}env = dict({_P}unpacked({_P}env))
            {_P}items = {_P}unpacked({_P}items)
            {_P}env.pop({_SLOT!r}, None)
            {_P}caller_pid = {_P}env.pop({_CALLER_PID!r}, None)
            {_P}here = {_P}env.pop({_HERE!r}, {{}})
            {_P}witness = {_P}env.pop({_WITNESS!r}, None)
            {_P}wanted = {_P}env.pop({_WANTED!r}, None)
            {_P}probed = {_P}env.pop({_PROBED!r}, None)
            {_P}filters = {_P}env.pop({_WARNINGS!r}, None)
            {_P}settings = {_P}env.pop({_SETTINGS!r}, None)
            {_P}refs = {_P}env.pop({_REFS!r}, ())
            {_P}pending = {_P}env.pop({_PENDING!r}, ())
            {_P}covered = {_P}env.pop({_COVERED!r}, None)
            {_P}body.__globals__.update({_P}env.pop({_GLOBALS!r}, {{}}))
            """)
    body_statements.extend(_bind_from_env(body_names))
    body_statements.extend(_parse_statements(f"""
            {_P}outer = {_P}outside({outer_names!r}, {_P}env)
            {_P}watched = dict({_P}outer)
            {_P}watched.update({_P}env)
            if not isinstance({_P}items, range):
                {_P}watched[{_ITEMS!r}] = {_P}items
            {_P}names = ({_ITEMS!r},) + {body_names!r} + tuple(sorted({_P}outer))
            {_P}known = {{}}
            {_P}before = {_P}fingerprint({_P}watched, {_P}names, {_P}known)
            {_P}rng_before = ({_P}rng_state(), {_P}torch_rng({loads_torch!r}))
            {_P}shared_before = {{}}
            {_P}generators_before = {_P}generators(
                {outer_names!r}, {_P}env, {attributes!r}, {_P}shared_before
            )
            {_P}globals_before = {_P}fingerprint(
                {_P}shared_before, sorted({_P}shared_before)
            )
            {_P}unlike_here = {_P}unlike({_P}here, {_P}globals_before)
            {_P}log = []
            {_P}marks = []
            {_P}classes = {_P}sent_classes()
            {_P}first = None
            {_P}warnings_done = {_P}watch_warnings({_P}filters)
            try:
                {_P}settings_done = {_P}apply_settings({_P}settings)
                {_P}probes_before = {_P}probes()
                if {_P}probed is not None:
                    {_P}others = {_P}unlike_caller({_P}probed)
                    if {_P}others:
                        {_P}settings_done()
                        raise RuntimeError(
                            {_UNLOADABLE!r} + "%s is set to something else in "
                            "the caller" % ", ".join({_P}others)
                        )
            except BaseException:
                {_P}warnings_done()
                raise
            """))
    # The iteration that raises is recorded on the exception (``mark``), so
    # the caller is told which item it was; the piece's other results are
    # lost with it either way.
    # The loop alone is timed: what the iterations cost, without the checks
    # around them or the job that carried them.
    # What this piece changed that its iterations share, and so why its
    # result cannot be the direct call's: checked after the loop, and on an
    # error too (``mark``) -- a piece whose success would be refused did not
    # start where a direct call starts, so its error need not be a direct
    # call's either.
    body_statements.extend(_parse_statements(f"""
            def {_P}state_changes():
                {_P}after = {_P}fingerprint({_P}watched, {_P}names)
                {_P}changed = sorted(
                    n for n in {_P}before if {_P}before[n] != {_P}after[n]
                )
                {_P}changed.extend(
                    n + ", which could not be checked for changes"
                    for n in sorted({_P}before) if {_P}before[n] is None
                )
                if ({_P}rng_state(), {_P}torch_rng({loads_torch!r})) != {_P}rng_before:
                    {_P}changed.append({_RNG!r})
                {_P}changed.extend({_P}warnings_done())
                # Before the worker's own settings are put back.
                {_P}changed.extend({_P}probes_changed({_P}probes_before))
                {_P}changed.extend({_P}settings_done())
                {_P}changed.extend({_P}late({_P}pending))
                {_P}shared_after = {{}}
                {_P}changed.extend({_P}moved(
                    {_P}generators_before,
                    {_P}generators(
                        {outer_names!r}, {_P}env, {attributes!r}, {_P}shared_after
                    ),
                    {_P}changed,
                ))
                {_P}globals_after = {_P}fingerprint(
                    {_P}shared_after, sorted({_P}shared_after)
                )
                {_P}changed.extend(
                    key
                    for key in sorted(set({_P}globals_before) | set({_P}globals_after))
                    if {_P}globals_before.get(key) != {_P}globals_after.get(key)
                    or {_P}globals_before.get(key) is None
                    or {_P}globals_before[key][1] is None
                )
                return {_P}changed
            """))
    guarded_loop = _parse_statements(f"""
            {_P}at = -1
            {_P}started = {_P}clock()
            try:
                pass
            except BaseException as {_P}error:
                {_P}warnings_done()
                {_P}settings_done()
                {_P}mark(
                    {_P}error,
                    {_P}at,
                    {_P}items,
                    {_P}state_changes,
                    {_P}unlike_here
                    + {_P}uncovered_reason({_P}covered)
                    + ([{_HANDED!r}] if {_HANDED_MARK!r} in {_P}marks else []),
                    {_P}env,
                )
                raise
            """)
    attempt = guarded_loop[2]
    # bandit B101: invariant: the statement parsed above; not a check on input.
    assert isinstance(attempt, ast.Try)  # nosec B101
    attempt.body = [
        ast.For(
            target=_clone(loop.target),
            iter=ast.Name(id=f"{_P}items", ctx=ast.Load()),
            body=[
                *_parse_statements(f"""
                    {_P}at += 1
                    if {_P}at == 1 and {_P}witness is not None:
                        {_P}first = {_P}state(list({_P}log))
                    """),
                *logged_body,
            ],
            orelse=[],
        )
    ]
    body_statements.extend(guarded_loop)
    body_statements.extend(_parse_statements(f"""
            {_P}seconds = {_P}clock() - {_P}started
            if {_P}first is None and {_P}at == 0 and {_P}witness is not None:
                {_P}first = {_P}state(list({_P}log))
            {_P}changed = {_P}state_changes()
            {_P}theirs = {_P}uncovered({_P}covered)
            if {_P}stale({_P}log, {_P}marks, {_P}known):
                {_P}changed.append({_STALE!r})
            if {_HANDED_MARK!r} in {_P}marks:
                {_P}changed.append({_HANDED!r})
            """))
    # What the last iteration left in the loop's own variables is not the
    # log's: let go of, so that ``uncertified`` counts only who else holds
    # what was collected. The witness binds what it reads again.
    temporaries = sorted(_stored([loop.target, *loop.body]))
    for name in temporaries:
        body_statements.extend(_parse_statements(f"{name} = None\ndel {name}"))
    body_statements.extend(_parse_statements(f"""
            {_P}doubts, {_P}paths, {_P}by_name = {_P}uncertified(
                {_P}log, {_P}known, {_P}classes, {_P}env, {_P}items,
                # With the functions and classes the body names: what their
                # code holds is found through them.
                {{**{{n: globals()[n] for n in {outer_names!r} if n in globals()}},
                  **{_P}outer}},
            )
            {_P}doubts += {_P}unlisted({_P}log, {_P}wanted)
            {_P}blob, {_P}used, {_P}problem = None, [], None
            if not {_P}doubts:
                {_P}blob, {_P}used, {_P}problem = {_P}dump(
                    {_P}log, {_P}known, {_P}env, {_P}items, {_P}outer,
                    {_P}paths, {_P}by_name
                )
            if {_P}problem is not None:
                {_P}changed.append({_P}problem)
            del {_P}paths, {_P}by_name
            {_P}witnessed = None
            {_P}again = {_P}witness_items(
                {_P}witness, {_P}items, {_P}refs, {_P}caller_pid
            )
            """))
    # The overlap witness: the next piece's first iteration, run here after
    # this piece's own, into a log of its own, its output thrown away. The
    # caller compares what it wrote with what that iteration wrote as the
    # first of its own piece: different, and an iteration depends on what
    # earlier ones left in state no check reads (a cache, a module reached
    # by name, a library's internals). It runs under the caller's warning
    # filters and library settings, as the piece's own iterations did.
    witness_copies: Dict[int, Any] = {}
    witness_body = _clone(loop.body, witness_copies)
    witness_numbers = {
        id(witness_copies[id(site.stmt)]): (number, site)
        for number, site in enumerate(sites)
    }
    witness_loop = _parse_statements(f"""
            if {_P}again is not None:
                {_P}log, {_P}marks, {_P}known = [], [], {{}}
                {_P}warnings_done = {_P}watch_warnings({_P}filters)
                {_P}settings_done = {_P}apply_settings({_P}settings)
                {_P}quiet = {_P}silence()
                try:
                    pass
                except BaseException as {_P}error:
                    # Any exception the iteration raises is what it did, a
                    # ``class Stop(BaseException)`` too: recorded, never let
                    # out of this piece, whose own iterations all succeeded.
                    {_P}log.append((-1, type({_P}error).__qualname__))
                finally:
                    {_P}speak({_P}quiet)
                    {_P}settings_done()
                    {_P}warnings_done()
                {_P}witnessed = {_P}state({_P}log)
            """)
    witness_if = witness_loop[0]
    assert isinstance(witness_if, ast.If)  # nosec B101 -- parsed just above
    attempt = witness_if.body[4]
    assert isinstance(attempt, ast.Try)  # nosec B101 -- parsed just above
    attempt.body = [
        *_bind_from_env([name for name in body_names if name in temporaries]),
        ast.For(
            target=_clone(loop.target),
            iter=ast.Name(id=f"{_P}again", ctx=ast.Load()),
            body=[_LogWrites(witness_numbers).visit(stmt) for stmt in witness_body],
            orelse=[],
        ),
    ]
    body_statements.extend(witness_loop)
    body_statements.extend(_parse_statements(f"""
            return (
                {_P}blob,
                {_P}changed,
                {_P}used,
                {_P}seconds,
                {{
                    "unlike": {_P}unlike_here,
                    "globals": {_P}theirs,
                    "first": {_P}first,
                    "witness": {_P}witnessed,
                    "uncertified": {_P}doubts,
                }},
            )
            """))
    body = _function(f"{_P}body", [f"{_P}env", f"{_P}items"], body_statements)

    # -- post -----------------------------------------------------------------
    post_statements: List[ast.stmt] = _bind_from_env(post_names)
    post_statements.extend(
        _parse_statements(f"{_P}log = {_P}brought({_P}blobs, {_P}env, {_P}items)")
    )
    if sites:
        branches: Optional[ast.stmt] = None
        for number, site in reversed(list(enumerate(sites))):
            test = ast.Compare(
                left=ast.Subscript(
                    value=ast.Name(id=f"{_P}op", ctx=ast.Load()),
                    slice=ast.Constant(value=0),
                    ctx=ast.Load(),
                ),
                ops=[ast.Eq()],
                comparators=[ast.Constant(value=number)],
            )
            branches = ast.If(
                test=test,
                body=[site.replay],
                orelse=[branches] if branches is not None else [],
            )
        # bandit B101: invariant: set by the loop above; not a check on input.
        assert branches is not None  # nosec B101
        post_statements.append(
            ast.For(
                target=ast.Name(id=f"{_P}op", ctx=ast.Store()),
                iter=ast.Name(id=f"{_P}log", ctx=ast.Load()),
                body=[branches],
                orelse=[],
            )
        )
    post_statements.extend(_clone(stmt) for stmt in after)
    post = _function(
        f"{_P}post", [f"{_P}env", f"{_P}blobs", f"{_P}items"], post_statements
    )

    # -- rest: the original loop and what follows it, unsplit -----------------
    rest_statements: List[ast.stmt] = _bind_from_env(env_names)
    rest_statements.append(
        ast.For(
            target=_clone(loop.target),
            iter=ast.Name(id=f"{_P}items", ctx=ast.Load()),
            body=_clone(loop.body),
            orelse=[],
        )
    )
    rest_statements.extend(_clone(stmt) for stmt in after)
    rest = _function(f"{_P}rest", [f"{_P}env", f"{_P}items"], rest_statements)

    # -- keeps: whether every value a piece is sent keeps its state ----------
    keeps_statements = _parse_statements(f"""
            {_P}shared = {{}}
            {_P}reads = set({attributes!r})
            {_P}visited = []
            {_P}generators(
                {outer_names!r}, {_P}env, {attributes!r}, {_P}shared, {_P}reads,
                True, {_P}visited,
            )
            {_P}reached = {_P}module_names({_P}visited)
            del {_P}visited
            {_P}values = [(n, {_P}env[n]) for n in {body_names!r} if n in {_P}env]
            {_P}values.extend(sorted({_P}outside({outer_names!r}, {_P}env).items()))
            {_P}why = {_P}unkept(
                {_P}values, sorted({_P}shared.items()), "grad" in {_P}reads,
                {_P}pieces,
            )
            if {_P}why is not None:
                return {_P}why, {{}}, {_P}reached
            return None, {_P}here_states(
                {_P}fingerprint({_P}shared, sorted({_P}shared))
            ), {_P}reached
            """)
    keeps = _function(f"{_P}keeps", [f"{_P}env", f"{_P}pieces=()"], keeps_statements)

    generated = [pre, body, post, rest, keeps]
    for function in generated:
        ast.fix_missing_locations(function)
    module = ast.Module(body=[*_helper_statements(), *generated], type_ignores=[])
    return module, body_names, post_names


@functools.lru_cache(maxsize=None)
def _helper_statements() -> Tuple[ast.stmt, ...]:
    """The helpers every split module starts with, parsed once: they are
    the same each time, already have their locations, and ``compile`` only
    reads a tree. Parsing them and walking them for locations was a fifth
    of the time a short divided loop took to plan."""
    return tuple(_parse_statements(_HELPERS_SOURCE))


def _function(
    name: str, parameters: List[str], body: List[ast.stmt]
) -> ast.FunctionDef:
    function = _parse_statements(f"def {name}({', '.join(parameters)}):\n    pass")[0]
    # bandit B101: invariant: parsed from a def; not a check on input.
    assert isinstance(function, ast.FunctionDef)  # nosec B101
    function.body = body or [ast.Pass()]
    return function


# --------------------------------------------------------------------------
# Comprehensions as loops
# --------------------------------------------------------------------------


def _comprehension_as_loop(stmt: ast.stmt, number: int) -> Optional[List[ast.stmt]]:
    """Rewrite ``x = [f(i) for i in xs]`` as an explicit loop, when equivalent.

    Only a statement that *is* one comprehension with one ``for`` is handled.
    The comprehension's variables become ordinary locals, so they are renamed
    to names nothing else can be using.
    """
    if isinstance(stmt, (ast.Assign, ast.Return, ast.AnnAssign)):
        value = stmt.value
    else:
        return None
    if not isinstance(value, (ast.ListComp, ast.SetComp, ast.DictComp)):
        return None
    if len(value.generators) != 1 or value.generators[0].is_async:
        return None
    generator = value.generators[0]
    targets = _stored([generator.target])

    inner: List[ast.AST] = [*generator.ifs]
    if isinstance(value, ast.DictComp):
        inner.extend([value.key, value.value])
    else:
        inner.append(value.elt)
    for node in inner:
        for sub in ast.walk(node):
            # A nested scope that rebinds one of the names would make a
            # blanket rename wrong; leave such comprehensions alone.
            if isinstance(sub, ast.Lambda):
                arguments = sub.args
                names = {
                    a.arg
                    for a in [
                        *arguments.posonlyargs,
                        *arguments.args,
                        *arguments.kwonlyargs,
                        *([arguments.vararg] if arguments.vararg else []),
                        *([arguments.kwarg] if arguments.kwarg else []),
                    ]
                }
                if names & targets:
                    return None
            elif isinstance(sub, _COMPREHENSIONS):
                for nested in sub.generators:
                    if _stored([nested.target]) & targets:
                        return None
            elif isinstance(sub, ast.NamedExpr):
                return None

    renames = {name: f"{_P}c{number}_{name}" for name in targets}

    class Rename(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.Name:
            if node.id in renames:
                return ast.copy_location(
                    ast.Name(id=renames[node.id], ctx=node.ctx), node
                )
            return node

    def renamed(node: ast.AST) -> Any:
        return Rename().visit(_clone(node))

    collected = f"{_P}comp{number}"
    acc = ast.Name(id=collected, ctx=ast.Load())
    if isinstance(value, ast.DictComp):
        empty: ast.expr = ast.Dict(keys=[], values=[])
        write: ast.stmt = ast.Assign(
            targets=[
                ast.Subscript(value=acc, slice=renamed(value.key), ctx=ast.Store())
            ],
            value=renamed(value.value),
        )
    else:
        method = "append" if isinstance(value, ast.ListComp) else "add"
        empty = (
            ast.List(elts=[], ctx=ast.Load())
            if isinstance(value, ast.ListComp)
            else ast.Call(func=ast.Name(id="set", ctx=ast.Load()), args=[], keywords=[])
        )
        write = ast.Expr(
            value=ast.Call(
                func=ast.Attribute(value=acc, attr=method, ctx=ast.Load()),
                args=[renamed(value.elt)],
                keywords=[],
            )
        )
    inner_body: List[ast.stmt] = [write]
    for condition in reversed(generator.ifs):
        inner_body = [ast.If(test=renamed(condition), body=inner_body, orelse=[])]

    loop = ast.For(
        target=renamed(generator.target),
        iter=generator.iter,
        body=inner_body,
        orelse=[],
    )
    result = copy.copy(stmt)
    result.value = ast.Name(id=collected, ctx=ast.Load())  # type: ignore[attr-defined]
    statements: List[ast.stmt] = [
        ast.Assign(targets=[ast.Name(id=collected, ctx=ast.Store())], value=empty),
        loop,
        result,
    ]
    for statement in statements:
        ast.copy_location(statement, stmt)
        ast.fix_missing_locations(statement)
    return statements


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def _is_cheap_expression(node: ast.expr, local_names: Set[str]) -> bool:
    """True when evaluating ``node`` does no work that belongs on a cluster,
    and reads nothing that could be different there.

    ``os.environ["HOME"]`` and ``sys.platform`` are cheap and wrong: they
    are facts about the machine they are evaluated on. So an attribute or an
    index is allowed only on a variable of the function itself.
    """
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            function = sub.func
            if isinstance(function, ast.Name) and function.id in _CHEAP_BUILTINS:
                continue
            if isinstance(function, ast.Attribute) and function.attr in _CHEAP_METHODS:
                continue
            return False
        if isinstance(sub, (*_COMPREHENSIONS, ast.Lambda, ast.Await, ast.Yield)):
            return False
        if isinstance(sub, (ast.Attribute, ast.Subscript)):
            root: ast.expr = sub
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if isinstance(root, ast.Name) and root.id not in local_names:
                return False
    return True


def _is_plain_target(target: ast.expr) -> bool:
    """A name, or a tuple or list of them: binding it runs no code."""
    if isinstance(target, (ast.Tuple, ast.List)):
        return all(_is_plain_target(element) for element in target.elts)
    if isinstance(target, ast.Starred):
        return _is_plain_target(target.value)
    return isinstance(target, ast.Name)


def _is_cheap_block(statements: Sequence[ast.stmt], local_names: Set[str]) -> bool:
    """True for a block of imports and of plain assignments and returns of
    cheap expressions. ``local_names`` are the function's own variables on
    entry to the block; the block's assignments are added as it goes.

    An import counts as cheap although it runs code: a function whose only
    preparation is ``import os`` should not cost a job for it. If the module
    is not installed where the caller is, :func:`run` notices and runs the
    block where the rest of the work runs instead. What it imports is not
    one of the function's own variables, though: ``os.getcwd()`` after it is
    still a question about a machine.
    """
    known = set(local_names)
    for stmt in statements:
        if isinstance(stmt, (ast.Pass, ast.Import, ast.ImportFrom)):
            known -= _stored([stmt])
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue  # a docstring
        if isinstance(stmt, ast.Return):
            if stmt.value is not None and not _is_cheap_expression(stmt.value, known):
                return False
            continue
        if isinstance(stmt, ast.Assign) and all(
            _is_plain_target(target) for target in stmt.targets
        ):
            if not _is_cheap_expression(stmt.value, known):
                return False
            known |= _stored(stmt.targets)
            continue
        return False
    return True


#: Instructions whose presence depends on how the source was laid out or on
#: how long the code is, not on what it does.
_LAYOUT_ONLY = frozenset({"PUSH_NULL", "PRECALL", "EXTENDED_ARG", "NOP", "CACHE"})
_SAME_INSTRUCTION = {"LOAD_METHOD": "LOAD_ATTR", "CALL_METHOD": "CALL_FUNCTION"}
_JUMPS = frozenset(dis.hasjrel) | frozenset(dis.hasjabs)


def _without_definition_site(value: Any, prefix: str) -> Any:
    """``value``, minus ``prefix`` when it is a qualified name starting there.

    Before Python 3.11 a function stores the qualified name of every function
    made inside it as a constant (``outer.<locals>.f.<locals>.<genexpr>``).
    That name starts with wherever the function was defined, which a copy
    compiled on its own cannot share, so it is compared by what follows.
    """
    if prefix and isinstance(value, str) and value.startswith(prefix):
        return ("qualified name", value[len(prefix) :])
    return value


def _instructions(code: types.CodeType, prefix: str = "") -> List[Tuple[str, Any]]:
    """What ``code`` does, as a list that ignores where its source lines fall.

    Bytecode is not a pure function of the syntax tree: the compiler picks
    a shorter sequence for ``obj.method(x)`` when the call sits on one line,
    and a tool that rewrites a module as it is imported (pytest does, for
    ``assert``) moves lines without changing meaning. Jump distances shift
    with either. Everything else is compared.
    """
    result = []
    for instruction in dis.get_instructions(code):
        name = _SAME_INSTRUCTION.get(instruction.opname, instruction.opname)
        if name in _LAYOUT_ONLY:
            continue
        value: Any = _without_definition_site(instruction.argval, prefix)
        if instruction.opcode in _JUMPS or isinstance(value, types.CodeType):
            value = None
        elif not isinstance(value, (str, int, float, bytes, type(None), tuple)):
            value = repr(value)
        result.append((name, (type(value).__name__, value)))
    return result


def _same_code(
    ours: types.CodeType,
    theirs: types.CodeType,
    qualnames: Tuple[str, str] = ("", ""),
) -> bool:
    """Whether two code objects are the same program, wherever they came from.

    ``qualnames`` is the qualified name of each side's function; see
    ``_without_definition_site``.
    """
    mine_prefix, other_prefix = (
        f"{name}.<locals>." if name else "" for name in qualnames
    )
    for attribute in ("co_names", "co_varnames", "co_freevars"):
        if getattr(ours, attribute) != getattr(theirs, attribute):
            return False
    if _instructions(ours, mine_prefix) != _instructions(theirs, other_prefix):
        return False
    if len(ours.co_consts) != len(theirs.co_consts):
        return False
    for mine, other in zip(ours.co_consts, theirs.co_consts):
        if isinstance(mine, types.CodeType) and isinstance(other, types.CodeType):
            if not _same_code(mine, other, qualnames):
                return False
            continue
        mine = _without_definition_site(mine, mine_prefix)
        other = _without_definition_site(other, other_prefix)
        if type(mine) is not type(other) or mine != other:
            return False
    return True


def _compiles_to(
    node: ast.FunctionDef, func: Callable, in_its_class: bool = False
) -> bool:
    """Whether ``node``, compiled on its own, is the code ``func`` runs.

    It is not when the file was edited after it was imported, when the
    source found belongs to some other function of the same name, or when
    the function only means what it does inside its class (``self.__x`` is
    stored under another name there, and ``super()`` needs the class). The
    split is compiled from this source on its own, so in each of those cases
    it would be a different program.

    ``in_its_class`` compiles it inside a class of its class's name instead,
    for reading what it calls (``loop_calls``), never for running it: then
    ``super()`` and private names mean what they do in its class.
    """
    code = func.__code__
    owner = func.__qualname__.split(".")[-2] if "." in func.__qualname__ else ""
    in_class = in_its_class and owner not in ("", "<locals>")
    if "__class__" in code.co_freevars and not in_class:
        return False  # super(): only meaningful inside its class
    alone = _clone(node)
    alone.decorator_list = []
    inner: ast.stmt = alone
    qualname = node.name
    if in_class:
        inner = ast.ClassDef(
            name=owner, bases=[], keywords=[], body=[alone], decorator_list=[]
        )
        if sys.version_info >= (3, 12):
            inner.type_params = []  # type: ignore[attr-defined]
        qualname = f"{owner}.{node.name}"
    statements: List[ast.stmt] = [inner]
    closed_over = [
        name for name in code.co_freevars if name != "__class__" or not in_class
    ]
    if closed_over:
        # Compile it as a closure over the same names, as it was.
        outer = _function(
            f"{_P}outer",
            [],
            [
                *_parse_statements("\n".join(f"{name} = None" for name in closed_over)),
                inner,
            ],
        )
        statements = [outer]
        qualname = f"{_P}outer.<locals>.{qualname}"
    module = ast.Module(body=statements, type_ignores=[])
    ast.fix_missing_locations(module)
    futures = 0
    for feature in __future__.all_feature_names:
        futures |= getattr(__future__, feature).compiler_flag
    try:
        compiled = compile(
            module,
            "<clustrix check>",
            "exec",
            flags=code.co_flags & futures,
            dont_inherit=True,
        )
    except (SyntaxError, ValueError):
        return False
    pending = [compiled]
    while pending:
        candidate = pending.pop()
        if candidate.co_name == node.name and candidate is not compiled:
            return _same_code(candidate, code, (qualname, func.__qualname__))
        pending.extend(c for c in candidate.co_consts if isinstance(c, types.CodeType))
    return False


class _NotItsSource(Exception):
    """There is source, and it is not the program the function runs."""


def _function_source(func: Callable, in_its_class: bool = False) -> ast.FunctionDef:
    lines, first_line = inspect.getsourcelines(func)
    tree = ast.parse(textwrap.dedent("".join(lines)))
    # Report lines as the user's editor numbers them, not relative to the def.
    ast.increment_lineno(tree, first_line - 1)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func.__name__:
            # ``inspect`` finds source by file name and line number. For a
            # function compiled from a string under a made-up file name it
            # can come back with some *other* text entirely; splitting a
            # function according to source that is not its own would run
            # the wrong code.
            code = func.__code__
            declared = code.co_varnames[
                : code.co_argcount
                + code.co_kwonlyargcount
                + bool(code.co_flags & inspect.CO_VARARGS)
                + bool(code.co_flags & inspect.CO_VARKEYWORDS)
            ]
            arguments = node.args
            written = [
                argument.arg
                for argument in [
                    *arguments.posonlyargs,
                    *arguments.args,
                    *arguments.kwonlyargs,
                    *([arguments.vararg] if arguments.vararg else []),
                    *([arguments.kwarg] if arguments.kwarg else []),
                ]
            ]
            if list(declared) != written:
                raise ValueError("the source found does not belong to this function")
            if not _compiles_to(node, func, in_its_class):
                raise _NotItsSource(
                    "the source found is not what the function runs: the "
                    "file changed after it was loaded, or the function uses "
                    "super() or a class-private name"
                )
            return node
    raise ValueError("the source does not contain a plain function definition")


def plan(func: Callable) -> ParallelPlan:
    """Analyse ``func`` and, if one of its loops can be split, prepare the split.

    Never raises for a function it cannot handle: the returned plan says why.
    """
    name = getattr(func, "__name__", repr(func))
    result = ParallelPlan(func_name=name)

    if not inspect.isfunction(func):
        result.unavailable = "not a Python function"
        return result
    if hasattr(func, "__wrapped__"):
        # ``inspect`` would hand back the source of the function inside, and
        # running a split of that would skip whatever the wrapper does.
        result.unavailable = (
            "it is wrapped by another decorator, whose own code a split "
            "would skip; put @cluster directly on the function with the loop"
        )
        return result
    if inspect.isgeneratorfunction(func) or inspect.iscoroutinefunction(func):
        result.unavailable = "generators and coroutines are not split"
        return result
    if inspect.isasyncgenfunction(func):
        result.unavailable = "generators and coroutines are not split"
        return result
    try:
        function = _function_source(func)
    except _NotItsSource as error:
        result.unavailable = str(error)
        return result
    except (
        OSError,
        TypeError,
        SyntaxError,
        ValueError,
        IndentationError,
        tokenize.TokenError,
    ) as error:
        result.unavailable = f"its source is not available ({error})"
        return result

    parameters = _parameter_names(function.args)

    for node in ast.walk(function):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            # Split, the function's pieces run in scopes of their own and,
            # for the loop, in other processes; an assignment to a variable
            # that lives outside the function would land in the wrong place.
            result.unavailable = (
                f"line {node.lineno} declares {', '.join(node.names)} "
                f"{'global' if isinstance(node, ast.Global) else 'nonlocal'}; "
                "a function that assigns variables outside itself is not split"
            )
            return result

    # Comprehension statements become explicit loops so one analysis serves both.
    statements: List[ast.stmt] = []
    for number, stmt in enumerate(function.body):
        rewritten = _comprehension_as_loop(stmt, number)
        statements.extend(rewritten if rewritten is not None else [stmt])

    imported = {
        name
        for node in ast.walk(function)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for name in _stored([node])
    }

    for index, stmt in enumerate(statements):
        if not isinstance(stmt, ast.For):
            continue
        before, after = statements[:index], statements[index + 1 :]
        analysis, sites, assumed_code = _analyse_loop(
            stmt, before, after, set(parameters), functools.partial(_is_code, func)
        )
        # Values the function holds before the loop; not modules it
        # imported or functions and classes it defined, which are code.
        code_before = _stored(
            [
                s
                for s in before
                if isinstance(s, (ast.Import, ast.ImportFrom, *_NESTED_SCOPES))
            ]
        )
        analysis.blockers.extend(
            _helper_blockers(
                func, stmt, (set(parameters) | _stored(before)) - code_before
            )
        )
        analysis.blockers.extend(
            Blocker(
                line,
                "the loop looks a global up by a computed name (globals(), "
                "vars(), getattr(module, name), ...), so which values it reads "
                "cannot be known before it runs",
            )
            for line in _dynamic_lookups(stmt.body)[:1]
        )
        result.loops.append(analysis)
        if result.chosen is not None or not analysis.parallelizable:
            continue
        defined_before = set(parameters) | _stored(before)
        module, body_names, post_names = _generate(
            function, stmt, before, after, analysis, sites, parameters, defined_before
        )
        result.code = compile(module, f"<clustrix split of {name}>", "exec")
        result.code_here = _code_here(module, func.__code__.co_freevars, name)
        result.chosen = analysis
        result.body_names = body_names
        result.post_names = post_names
        result.assumed_code = tuple(sorted(assumed_code))
        result.postpones_what_may_raise = any(
            not _may_be_deferred(site.stmt, "guarded") for site in sites
        )
        result.collector_writes = tuple(_write_of(site) for site in sites)
        kinds = [(site, _conditional_kind(site.stmt)) for site in sites]
        result.conditional_writes = tuple(
            sorted({(site.root, kind) for site, kind in kinds if kind is not None})
        )
        result.guarded_writes = tuple(
            sorted(
                {
                    (site.root, kind)
                    for site, kind in kinds
                    if kind is not None and site.guarded
                }
            )
        )
        own = set(parameters) - imported
        result.pre_is_cheap = _is_cheap_block(before, own) and _is_cheap_expression(
            stmt.iter, (own | _stored(before)) - imported
        )
        result.post_is_cheap = _is_cheap_block(
            after, (own | _stored(before) | _stored([stmt])) - imported
        )
        result.pre_changes_files = _changes_files([*before, stmt.iter])
        # A write to a collector is logged, not called: not among them.
        result.call_sites = tuple(
            site
            for site in loop_calls.sites(stmt.body)
            if not (
                len(site.path) == 2
                and site.path[0][0] == "name"
                and site.path[0][1] in analysis.accumulators
            )
        )
        result.loop_locals = frozenset(_stored([stmt]))
        result.loop_definitions = frozenset(loop_calls.local_definitions(stmt.body))
        result.loop_imports = tuple(sorted(loop_calls.local_imports(stmt.body).items()))
        result.before_call_sites = loop_calls.sites(list(before))
        result.before_imports = tuple(
            sorted(loop_calls.local_imports(list(before)).items())
        )
    return result


def explain(func: Callable) -> str:
    """Say whether ``func`` would be split across jobs, and why or why not.

    Accepts the function as written or as ``@cluster`` returns it.
    """
    trust: Tuple[str, ...] = ()
    if hasattr(func, "_cluster_config") and hasattr(func, "__wrapped__"):
        trust = tuple(func._cluster_config.get("trust") or ())
        func = func.__wrapped__
    found = plan(func)
    text = found.explain()
    if not found.parallelizable:
        return text
    # Without the values before the loop, a module the function imports
    # itself (``import matplotlib.pyplot as plt`` above the loop) is still
    # known when it is loaded. (A plan that divides read the source.)
    imports = {
        **loop_calls.local_imports(_function_source(func).body),
        **dict(found.loop_imports),
    }
    calls = loop_calls.classify_calls(
        found.call_sites,
        func,
        {},
        set(found.loop_locals),
        set(found.loop_definitions),
        imports,
        trust,
    )
    why = calls.why_not_divided()
    if why is None:
        why = loop_calls.classify_calls(
            found.before_call_sites,
            func,
            {},
            set(),
            set(),
            imports,
            trust,
        ).why_not_divided_after()
    if why is None:
        verdict = "  its calls: nothing found that keeps the loop in order"
        if calls.unresolved:
            # A module the function imports that is not loaded yet, a name
            # bound before the loop: what it calls is told when it runs.
            verdict += f"; not told here: {calls.unresolved[0]}"
    else:
        verdict = f"  its calls: the loop runs in order -- {why}"
    # The values before the loop and the items are not known here; a call
    # reached through them is classified when the function runs.
    return text + "\n" + verdict


# --------------------------------------------------------------------------
# Running a plan
# --------------------------------------------------------------------------


@dataclass
class SplitFunctions:
    """The callables a plan compiles to, bound to one function.

    ``rest`` is the original loop and the code after it, unsplit: what runs
    when a split turns out not to be safe after ``pre`` has already run.
    """

    pre: Callable[..., tuple]
    body: Callable[[Dict[str, Any], Sequence[Any]], tuple]
    post: Callable[[Dict[str, Any], List[tuple], Optional[Sequence[Any]]], Any]
    rest: Callable[[Dict[str, Any], Sequence[Any]], Any]
    #: ``aliases(env, written, read)``: the run-time search for shared objects.
    aliases: Callable[..., List[tuple]]
    #: ``kinds(env, required)``: why a postponed write could raise, or None.
    kinds: Callable[..., Optional[str]]
    #: ``whole(func, args, kwargs)``: the function called undivided.
    whole: Callable[..., Any]
    #: ``keeps(env, pieces)``: why a piece could not be checked -- a value
    #: whose pickle does not keep its state, state the loop reaches that
    #: cannot be read, or a value or a piece's items too big to compare --
    #: or None; and the digests of the state the loop reaches here, which
    #: each piece compares with its own before it runs; and the names of the
    #: modules the loop reaches as objects (``__cx_module_globals``).
    keeps: Callable[..., Tuple[Optional[str], Dict[str, str], FrozenSet[str]]]


#: The parts of a split that run the user's statements.
_PARTS = ("pre", "body", "post", "rest", "whole")


def _code_here(module: ast.Module, free: Tuple[str, ...], name: str) -> types.CodeType:
    """The code of a function that holds ``_PARTS`` as nested functions, for
    ``_here``: clustrix's own names, and the user's function's free ones, are
    free variables in them, so their globals can be the user's module's."""
    own = [
        statement.name
        for statement in module.body
        if isinstance(statement, (ast.FunctionDef, ast.ClassDef))
    ]
    own.extend(sorted(_stored(module.body) - set(own)))
    parts = [
        statement
        for statement in module.body
        if isinstance(statement, ast.FunctionDef)
        and statement.name in {f"{_P}{part}" for part in _PARTS}
    ]
    holder = _parse_statements(f"def {_P}here(): pass")[0]
    assert isinstance(holder, ast.FunctionDef)  # nosec B101 - as written above
    holder.args.args = [
        ast.arg(arg=argument)
        for argument in dict.fromkeys([*own, *free])
        if argument not in {part.name for part in parts}
    ]
    holder.body = [*parts]
    whole = ast.fix_missing_locations(ast.Module(body=[holder], type_ignores=[]))
    compiled = compile(whole, f"<clustrix split of {name}>", "exec")
    return next(c for c in compiled.co_consts if isinstance(c, types.CodeType))


def _named_parts(
    parallel_plan: ParallelPlan, func: Callable, namespace: Dict[str, Any]
) -> Dict[str, Tuple[types.CodeType, types.CodeType]]:
    """``ParallelPlan.named`` for ``func``: the code of each part that runs
    the user's statements, as it is sent and as it is run here (``_here``)."""
    code = func.__code__
    qualname = getattr(code, "co_qualname", "")  # 3.11+
    key = (code.co_name, qualname, code.co_filename)
    parts = parallel_plan.named.get(key)
    if parts is None:
        renamed = {"co_name": code.co_name}
        if qualname:
            renamed["co_qualname"] = qualname
        parts = {}
        nested = {
            constant.co_name: constant
            for constant in (parallel_plan.code_here or code).co_consts
            if isinstance(constant, types.CodeType)
        }
        for part in _PARTS:
            sent = namespace[f"{_P}{part}"].__code__.replace(**renamed)
            here = nested[f"{_P}{part}"]
            here = here.replace(**renamed)  # type: ignore[arg-type]
            parts[part] = (sent, _in_file(here, code.co_filename))
        parallel_plan.named[key] = parts
    return parts


def bind(parallel_plan: ParallelPlan, func: Callable) -> SplitFunctions:
    """Compile the plan against ``func``'s globals and closure as they are now.

    Done per call rather than once: a global the function reads may have been
    rebound since the plan was made, and the split must see what a direct
    call would see.
    """
    if parallel_plan.code is None:
        raise ValueError(f"{parallel_plan.func_name} has no loop to split")
    namespace: Dict[str, Any] = dict(func.__globals__)
    if func.__closure__:
        for cell_name, cell in zip(func.__code__.co_freevars, func.__closure__):
            try:
                namespace[cell_name] = cell.cell_contents
            except ValueError:  # an empty cell: the name is not bound yet
                pass
    # Not an importable module name, so serializers ship these by value.
    namespace["__name__"] = "__clustrix_split__"
    namespace.setdefault("__builtins__", builtins)
    # bandit B102: the rewrite plan() compiled from the user's own function.
    exec(parallel_plan.code, namespace)  # nosec B102
    # The functions keep ``__clustrix_split__`` as their ``__module__`` (what
    # serializers read), while the code runs with the module's own name, as
    # a direct call does: a warning filter by module (``-W
    # error::UserWarning:__main__``) is matched against it.
    namespace["__name__"] = func.__globals__.get("__name__", "__clustrix_split__")
    # A warning the loop's code raises here is the module's, shown once per
    # line as a direct call's is: the registry is the module's own, not a
    # new one in each call's namespace.
    registry = func.__globals__.get("__warningregistry__")
    if type(registry) is not dict:
        registry = {}
        try:
            func.__globals__["__warningregistry__"] = registry
        except TypeError:  # noqa: BLE001 - a read-only mapping: kept apart
            pass
    namespace["__warningregistry__"] = registry
    # The frames the user's statements run in are named after the function,
    # as a direct call's is: ``sys._getframe(1).f_code.co_name`` in a helper,
    # a logging record's funcName, a traceback's "in ..." line.
    cells = dict(zip(func.__code__.co_freevars, func.__closure__ or ()))
    for part, (sent, moved) in _named_parts(parallel_plan, func, namespace).items():
        generated = namespace[f"{_P}{part}"]
        generated.__code__ = sent
        # Run here (``_here``), its frames are in the function's own file:
        # a warning or a traceback names it, as a direct call's does. Sent
        # elsewhere it keeps the split's name, which names its job.
        _RUN_HERE[generated] = moved
        # There it reads the module's own globals and the function's own
        # cells, so it sees what a helper it calls sets in them, and a
        # function it makes is as a direct call makes it. (What is sent has
        # copies of both, as they are now.)
        _SCOPE_HERE[generated] = (
            func.__globals__,
            tuple(
                cells[name] if name in cells else types.CellType(namespace[name])
                for name in moved.co_freevars
            ),
        )
    return SplitFunctions(
        pre=namespace[f"{_P}pre"],
        body=namespace[f"{_P}body"],
        post=namespace[f"{_P}post"],
        rest=namespace[f"{_P}rest"],
        aliases=namespace[f"{_P}aliases"],
        kinds=namespace[f"{_P}kinds"],
        whole=namespace[f"{_P}whole"],
        keeps=namespace[f"{_P}keeps"],
    )


def bound_arguments(func: Callable, args: tuple, kwargs: dict) -> Dict[str, Any]:
    """``args``/``kwargs`` as the function's own parameter names would see them."""
    bound = inspect.signature(func).bind(*args, **kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)


def chunk(items: Sequence[Any], count: int) -> List[Sequence[Any]]:
    """Split ``items`` into at most ``count`` contiguous, near-equal runs."""
    total = len(items)
    count = max(1, min(count, total))
    size, extra = divmod(total, count)
    chunks, start = [], 0
    for index in range(count):
        stop = start + size + (1 if index < extra else 0)
        chunks.append(items[start:stop])
        start = stop
    return chunks


def will_be_abandoned(chunk_results: Sequence[tuple]) -> bool:
    """Whether :func:`run` will discard these chunk results and run the loop
    unsplit: some chunk reported that it changed something iterations share.

    For a backend that holds something back until the outcome is known --
    what the chunks printed, say, which the unsplit loop will print again.
    """
    return any(result[1] for result in chunk_results)


#: ``invoke(function, *arguments)``: run one of the split's functions
#: somewhere and return its result.
Invoke = Callable[..., Any]


#: Shown in a note as written, alone or in a plain tuple of them. Not str
#: or bytes: they are often paths, names or tokens.
_SHOWN_ITEM_TYPES = (bool, int, float, complex, type(None))
_SHOWN_ITEM_LENGTH = 80


def _shown_item(item: Any) -> str:
    """How a note names the item an iteration failed on: as written when it
    is a number, bool, None, or a short tuple (exactly ``tuple``, not a
    subclass with a ``__repr__`` of its own) of those; otherwise by its type
    and, when it has one, its length ("a str of 14 characters", "a dict of
    3 items"), since an item may hold anything -- a path, a token, a
    patient record -- and the note is printed and logged."""

    def plain(value: Any) -> bool:
        if type(value) is tuple:
            return all(plain(part) for part in value)
        return _of_type(value, *_SHOWN_ITEM_TYPES)

    if plain(item):
        text = repr(item)
        if len(text) <= _SHOWN_ITEM_LENGTH:
            return f"item {text}"
    name = type(item).__name__
    described = f"{'an' if name[:1].lower() in 'aeiou' else 'a'} {name}"
    try:
        length = len(item)
    except Exception:
        return described
    if isinstance(item, str):
        unit = "character"
    elif isinstance(item, (bytes, bytearray)):
        unit = "byte"
    else:
        unit = "item"
    return f"{described} of {length} {unit}{'' if length == 1 else 's'}"


def _iteration_mark(error: BaseException, take: bool = False) -> Optional[tuple]:
    """The mark ``__cx_mark`` recorded for ``error``, or None if it has none.

    The generated body records a mark only inside its guarded loop, after
    an iteration began: (position in the piece, the piece's length, a digest
    of the item, the reasons the piece's result would not have been
    trusted). It is kept beside the exception (``loop_workers.MARKS``), not
    on it, and reaches this process only with the exception: in a local
    worker's reply, or in a job's error report once its HMAC tag was
    verified, each of which records it here again. An error made here -- a
    result that failed verification, a host key that did not match, a lost
    connection, a job that failed or was cancelled, a worker that died, an
    interrupt of this process -- never has one, nor does an error raised
    ``from`` the loop's, nor an interrupt a worker took from a signal
    (``loop_workers`` sends none). ``take`` removes it; ``run`` takes it once.
    """
    mark = take_mark(error) if take else peek_mark(error)
    if (
        type(mark) is tuple
        and len(mark) == 4
        and type(mark[0]) is int
        and mark[0] >= 0
        and type(mark[1]) is int
        and type(mark[3]) is tuple
        and all(type(reason) is str for reason in mark[3])
    ):
        return mark
    return None


def _raised_by_an_iteration(error: BaseException) -> bool:
    """Whether ``error`` was raised by the loop's code in an iteration
    (:func:`_iteration_mark`)."""
    return _iteration_mark(error) is not None


#: NumPy's floating-point error handling and print options as a process
#: that imports it starts with (an option NumPy adds later and this does not
#: list counts as changed when it is not None).
_NUMPY_ERRORS = {"divide": "warn", "over": "warn", "under": "ignore", "invalid": "warn"}
_NUMPY_PRINT_OPTIONS = {
    "edgeitems": 3,
    "threshold": 1000,
    "floatmode": "maxprec",
    "precision": 8,
    "suppress": False,
    "linewidth": 75,
    "nanstr": "nan",
    "infstr": "inf",
    "sign": "-",
    "formatter": None,
    "legacy": False,
    "override_repr": None,
}


def _body_globals(body: Callable) -> Dict[str, Any]:
    """The globals the divided loop's body names, other than modules and
    clustrix's own: what the body's pickle carries by value along with it."""
    names: Set[str] = set()
    pending = [body.__code__]
    while pending:
        code = pending.pop()
        names.update(
            str(instruction.argval)
            for instruction in dis.get_instructions(code)
            if instruction.opname in ("LOAD_GLOBAL", "LOAD_NAME")
        )
        pending.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    space = body.__globals__
    return {
        name: space[name]
        for name in sorted(names)
        if name in space
        and not name.startswith("__")
        and not isinstance(space[name], types.ModuleType)
    }


def _class_attribute(cls: Any, name: str) -> Any:
    """An attribute of a class through ``type``'s own slot (no metaclass
    code runs), or None when ``cls`` is not a class."""
    if not isinstance(cls, type):
        return None
    return vars(type)[name].__get__(cls)


#: The instructions that load an attribute by the name written in the code.
_ATTRIBUTE_LOADS = frozenset(("LOAD_ATTR", "LOAD_METHOD"))
#: The instructions that load a local or enclosed variable: a parameter
#: whose default a function's code reads (one missed is a default not
#: followed, which sends less).
_VARIABLE_LOADS = frozenset(("LOAD_FAST", "LOAD_FAST_CHECK", "LOAD_DEREF"))


def _library_module(value: Any, library: Callable[[str], bool]) -> bool:
    """Whether ``value`` is a module loaded from a library's file."""
    if not isinstance(value, types.ModuleType):
        return False
    filename = getattr(value, "__file__", None)
    return isinstance(filename, str) and bool(filename) and library(filename)


def _replaced_in_a_library(value: Any, library: Callable[[str], bool]) -> bool:
    """Whether ``value``, found in a library module's namespace, is a Python
    function (a lambda too), a class or a ``functools.partial`` of the
    project's: its code's file, or its module's, is not a library's
    (``json.dumps = fast_dumps``). A library's own object put there by
    another library (``json.dumps = orjson.dumps``) is not seen."""
    if isinstance(value, functools.partial):
        return _replaced_in_a_library(value.func, library)
    module_name: Any
    if type(value) is types.FunctionType:
        code_file = value.__code__.co_filename
        # Code a library made with ``exec`` ("<string>") is told by its
        # module.
        if not code_file.startswith("<") and not library(code_file):
            return True
        module_name = value.__module__
    elif isinstance(value, type):
        # A builtin only if ``builtins`` holds this very class.
        if getattr(builtins, _class_attribute(value, "__name__") or "", None) is value:
            return False
        module_name = _class_attribute(value, "__module__")
    else:
        return False
    module = sys.modules.get(module_name) if isinstance(module_name, str) else None
    if module_name in sys.builtin_module_names:
        # In the interpreter itself (``_io``), with no file.
        name = _class_attribute(value, "__name__") if isinstance(value, type) else None
        if name and getattr(module, name, None) is value:
            return False
    filename = getattr(module, "__file__", None)
    return not (isinstance(filename, str) and filename and library(filename))


def _exact_reads(
    body: Callable,
    func: Callable,
    env: Dict[str, Any],
    library: Callable[[str], bool],
    patched: Optional[List[str]] = None,
) -> FrozenSet[Tuple[str, Tuple[str, ...]]]:
    """The module globals the code a job runs reads by a name written in
    it, as (module name, path): all a job may be sent by value (``packing``).

    ``patched``, when given, gets ``"json.dumps"`` for each attribute of a
    library module read the same way (``json.dumps``, ``os.path.join``)
    that holds a function, class or partial of the project's -- a library
    function replaced at run time (``_replaced_in_a_library``): a worker
    imports the library as it is.

    Read from bytecode, starting from the loop as the job runs it (the
    generated ``body``, whose global names resolve in ``func``'s globals --
    not the code before or after the loop, which runs here) and from the
    functions ``env`` hands it, then from the code those reads reach: a
    global a function loads by name in its own ``__globals__``; an
    attribute loaded by name, in a chain on such a global, from a project
    module (``cfg.KEY``, ``a.b.KEY``) or from a project class a module
    holds at its top level under its name, found in the class of its MRO
    that defines it (``Settings.N``). A function's closure cells and
    defaults are followed only where its code loads them. Nothing else: an
    attribute of any other object -- ``self.N`` included, since the
    instance may hold its own, ``self`` may be rebound, or the method may
    run on another class -- a name computed at run time, the other globals
    of a module or class reached. Whatever is not sent, the job's own value
    stands for, compared after it ran."""
    reads: Set[Tuple[str, Tuple[str, ...]]] = set()
    entered: Set[int] = set()
    keep: List[Any] = []  # what ``entered`` names stays alive
    stack: List[Any] = [value for value in env.values()]

    def project_module(value: Any) -> bool:
        if not isinstance(value, types.ModuleType):
            return False
        filename = getattr(value, "__file__", None)
        return isinstance(filename, str) and bool(filename) and not library(filename)

    def project_class(cls: Any) -> Optional[str]:
        # Its module's name when a project module holds it at its top level
        # under its own name, the binding ``__cx_module_globals`` writes.
        module = sys.modules.get(_class_attribute(cls, "__module__") or "")
        qualname = _class_attribute(cls, "__qualname__")
        if not project_module(module) or not isinstance(qualname, str):
            return None
        if "." in qualname or vars(module).get(qualname) is not cls:
            return None
        return module.__name__  # type: ignore[union-attr]

    def attribute(owner: Any, name: str) -> Optional[Tuple[Any, Any]]:
        # ((module, path), value) of ``owner.name`` when it is a module
        # global read exactly.
        if project_module(owner):
            space = vars(owner)
            if name in space:
                return (owner.__name__, (name,)), space[name]
            return None
        if isinstance(owner, type):
            for defining in _class_attribute(owner, "__mro__") or ():
                space = _class_attribute(defining, "__dict__") or {}
                if name in space:
                    module = project_class(defining)
                    if module is None:
                        return None
                    qualname = _class_attribute(defining, "__qualname__")
                    return (module, (qualname, name)), space[name]
        return None

    def functions_of(value: Any) -> List[Any]:
        # The functions whose code runs when ``value`` is called or read.
        if isinstance(value, (staticmethod, classmethod)):
            return [value.__func__]
        if isinstance(value, property):
            return [f for f in (value.fget, value.fset, value.fdel) if f]
        if isinstance(value, functools.partial):
            return [value.func]
        if isinstance(value, types.MethodType):
            return [value.__func__]
        return [value] if type(value) is types.FunctionType else []

    def read(
        code: types.CodeType,
        space: Dict[str, Any],
        cells: Dict[str, Any],
        bound: Dict[str, Any],
    ) -> None:
        # The exact reads of ``code`` and its nested code, whose globals
        # are ``space``; ``cells`` are the closure values it may load, and
        # ``bound`` the closure values the split loads as globals.
        module_name = space.get("__name__")
        codes = [code]
        while codes:
            current = codes.pop()
            codes.extend(c for c in current.co_consts if isinstance(c, types.CodeType))
            instructions = list(dis.get_instructions(current))
            for at, instruction in enumerate(instructions):
                if instruction.opname == "LOAD_DEREF" and instruction.argval in cells:
                    stack.append(cells[instruction.argval])
                    continue
                if instruction.opname != "LOAD_GLOBAL":
                    continue
                name = instruction.argval
                if name in bound:
                    stack.append(bound[name])
                    continue
                if not isinstance(name, str) or name not in space:
                    continue
                held = space[name]
                stack.append(held)
                # Only what is read: ``Settings.N`` reads ``N``, not the
                # class, which a row would carry by value with everything it
                # holds; ``holder.Settings.N`` reads neither ``holder`` nor
                # ``Settings``. A global or attribute is read where nothing
                # is loaded from it by name.
                last = (module_name, (name,)) if isinstance(module_name, str) else None
                for step in instructions[at + 1 :]:
                    # A jump lands on it (``(tag or cfg).KEY``): its owner
                    # is not certainly the global.
                    if (
                        step.opname not in _ATTRIBUTE_LOADS
                        or not isinstance(step.argval, str)
                        or getattr(step, "is_jump_target", True)
                    ):
                        break
                    if patched is not None and _library_module(held, library):
                        value = vars(held).get(step.argval)
                        if _replaced_in_a_library(value, library):
                            patched.append(f"{held.__name__}.{step.argval}")
                        # Not loaded as a value: nothing of the chain is
                        # read from the project.
                        last = None
                        held = value
                        stack.append(held)
                        continue
                    found = attribute(held, step.argval)
                    if found is None:
                        if isinstance(held, (type, types.ModuleType)):
                            # A load on a class or module that cannot be
                            # resolved: its owner is not loaded as a value,
                            # and what is read is unknown. Nothing is
                            # recorded; the job's own value stands in, and
                            # the comparison after it ran covers it.
                            last = None
                        break
                    last, held = found
                    stack.append(held)
                if last is not None:
                    reads.add(last)

    def cells_of(function: Any) -> Dict[str, Any]:
        found = {}
        for name, cell in zip(
            function.__code__.co_freevars, function.__closure__ or ()
        ):
            try:
                found[name] = cell.cell_contents
            except ValueError:
                pass
        return found

    # The loop as the job runs it: its globals are ``func``'s, and a name
    # the split binds from ``func``'s closure is that cell's value.
    read(body.__code__, func.__globals__, {}, cells_of(func))
    while stack:
        for function in functions_of(stack.pop()):
            if id(function) in entered:
                continue
            entered.add(id(function))
            keep.append(function)
            code = function.__code__
            if library(code.co_filename):
                continue
            loaded = {
                i.argval
                for c in _nested_codes(code)
                for i in dis.get_instructions(c)
                if i.opname in _VARIABLE_LOADS
            }
            parameters = code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]
            positional = parameters[: code.co_argcount]
            defaults = function.__defaults__ or ()
            for name, value in zip(
                positional[len(positional) - len(defaults) :], defaults
            ):
                if name in loaded:
                    stack.append(value)
            for name, value in (function.__kwdefaults__ or {}).items():
                if name in loaded:
                    stack.append(value)
            read(code, function.__globals__, cells_of(function), {})
    return frozenset(reads)


def _nested_codes(code: types.CodeType) -> List[types.CodeType]:
    """``code`` and every code object nested in it."""
    found = [code]
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            found.extend(_nested_codes(const))
    return found


def _uncovered_differ(
    module_globals: Callable[..., Any], reports: Sequence[Any], local: bool
) -> List[str]:
    """The globals pieces reported for modules the table did not cover
    (``__cx_uncovered``) that are not what they are here, in a module both
    have. A global only one side has differs too: one set here after the
    import (``mod.BOOST = 10``, read with ``getattr(mod, "BOOST", 1)``),
    or deleted here, is not the piece's."""
    names: Set[str] = set()
    theirs: Dict[Tuple[str, Tuple[str, ...]], str] = {}
    for report in reports:
        if report:
            names.update(report[0])
            theirs.update(report[1])
    if not names:
        return []
    if local:
        # Only a local worker's modules widen a later call's table: a job is
        # never sent more than its code reads.
        _SEEN_MODULES.update(names)
    here = [name for name in names if sys.modules.get(name) is not None]
    # ``module_globals`` keeps what digesting warns from the caller.
    compared, _ = module_globals((), frozenset(here))
    mine = {
        (binding[0], tuple(binding[1])): digest
        for bindings, _, digest in compared
        for binding in bindings
    }
    both = set(here)
    return sorted(
        "%s.%s, of a module a piece had that was not compared before it ran, "
        "is not what it is here" % (binding[0], ".".join(binding[1]))
        for binding in set(theirs) | set(mine)
        if binding[0] in both and theirs.get(binding, None) != mine.get(binding, None)
    )


def _settle_states(
    reasons: Sequence[str], caller_states: Dict[str, str], unlike: Callable[..., Any]
) -> List[str]:
    """``reasons`` with a job's report of the state its loop reaches
    (``_THEIR_STATES``) replaced by what differs from the caller's
    (``caller_states``), as ``__cx_unlike`` words it in a local worker."""
    settled = [r for r in reasons if not r.startswith(_THEIR_STATES)]
    for reason in reasons:
        if reason.startswith(_THEIR_STATES):
            try:
                theirs = dict(json.loads(reason[len(_THEIR_STATES) :]))
            except Exception:  # noqa: BLE001 - malformed: not trusted
                settled.append("the state it reached, unreadable")
                continue
            settled.extend(
                unlike(caller_states, {label: (None, d) for label, d in theirs.items()})
            )
    return settled


def _kept_arguments(mark: Tuple[Any, ...]) -> Tuple[Tuple[Any, ...], List[Any]]:
    """``mark`` without what ``__cx_mark`` recorded of which of the error's
    arguments were the piece's items or values (``_KEPT_ARGS``), and that
    record: ``[[index, "item"|"env", key], ...]``. A record that is not one
    is a reason of its own: which of the caller's objects the error held is
    then unknown, so the loop runs in order and raises the error itself."""
    kept: List[Any] = []
    reasons = []
    for reason in mark[3]:
        if reason.startswith(_KEPT_ARGS):
            try:
                kept = [
                    (operator.index(index), kind, key)
                    for index, kind, key in json.loads(reason[len(_KEPT_ARGS) :])
                ]
            except (ValueError, TypeError):
                reasons.append("the record of its error's arguments, unreadable")
        else:
            reasons.append(reason)
    return mark[:3] + (tuple(reasons),), kept


def _restore_arguments(
    error: BaseException,
    kept: List[Any],
    first: Sequence[Any],
    env: Dict[str, Any],
) -> None:
    """Put the caller's own objects back among ``error``'s top-level
    ``args`` where the piece found its item (in ``first``, the first
    piece's items) or a value it was handed (``env``) there, by identity:
    as a direct call's error holds them. Only where the copy is of the
    original's exact type, and only top-level ``args``: not an object
    nested in one, an attribute of the exception, its notes or the members
    of an exception group."""
    try:
        args = list(error.args)
        for entry in kept:
            index, kind, key = entry
            if not 0 <= index < len(args):
                continue
            if kind == "item" and type(key) is int and 0 <= key < len(first):
                own = first[key]
            elif kind == "env" and type(key) is str and key in env:
                own = env[key]
            else:
                continue
            if type(own) is type(args[index]):
                args[index] = own
        error.args = tuple(args)
    except Exception:  # noqa: BLE001 - its class's own ``args`` refused
        return


def _settle_uncovered(
    mark: Tuple[Any, ...], module_globals: Callable[..., Any], local: bool
) -> Tuple[Any, ...]:
    """``mark`` with the report of an errored piece's uncovered globals
    (``_UNCOVERED``) replaced by what differs from this process's, if
    anything does."""
    reasons = [r for r in mark[3] if not r.startswith(_UNCOVERED)]
    reports = []
    for reason in mark[3]:
        if reason.startswith(_UNCOVERED):
            try:
                names, digests = json.loads(reason[len(_UNCOVERED) :])
                reports.append((names, {(m, tuple(path)): d for m, path, d in digests}))
            except Exception:  # noqa: BLE001 - malformed: not trusted
                reasons.append("the globals of the modules it had, unreadable")
    reasons.extend(_uncovered_differ(module_globals, reports, local))
    return mark[:3] + (tuple(reasons),)


#: The names of the interpreter's own warning categories.
_BUILTIN_WARNING_NAMES = (
    "Warning",
    "UserWarning",
    "DeprecationWarning",
    "PendingDeprecationWarning",
    "SyntaxWarning",
    "RuntimeWarning",
    "FutureWarning",
    "ImportWarning",
    "UnicodeWarning",
    "BytesWarning",
    "ResourceWarning",
    "EncodingWarning",
)
#: ``Py_TPFLAGS_HEAPTYPE``: set on every class made by a ``class``
#: statement, never on the interpreter's own (static, C) types.
_HEAP_TYPE = 1 << 9


def _static_warning_classes() -> Tuple[type, ...]:
    """The interpreter's warning categories: each name of
    ``_BUILTIN_WARNING_NAMES`` ``builtins`` holds, kept only where it is a
    static type below ``Warning`` -- ``builtins`` may have been changed
    before clustrix was imported, and only a C type cannot have been
    written by Python code."""
    found = []
    for name in _BUILTIN_WARNING_NAMES:
        value = builtins.__dict__.get(name)
        if type(value) is not type:
            continue
        if type.__getattribute__(value, "__flags__") & _HEAP_TYPE:
            continue
        if any(base is Warning for base in type.__getattribute__(value, "__mro__")):
            found.append(value)
    return tuple(found)


#: The only categories a job is sent as classes; compared by identity.
_BUILTIN_WARNINGS = _static_warning_classes()


def _is_warning_action(value: Any) -> bool:
    """An exact str naming a warning action: a str subclass can say it is
    equal to anything."""
    return type(value) is str and value in WARNING_ACTIONS


def _of_type(value: Any, *types_: type) -> bool:
    """Whether ``value``'s type is one of ``types_``, by identity: ``in``
    compares types with ``==``, which a metaclass can answer."""
    kind = type(value)
    return any(kind is allowed for allowed in types_)


def _named_categories(filters: List[Any]) -> Optional[List[Any]]:
    """Warning filters for a job, or None when one cannot be sent so: a
    builtin category as it is; any other class as ("clustrix-category", its
    name, the names of its MRO), matched by name where the piece runs
    (``__cx_watch_warnings``); a tuple as ("clustrix-categories", its
    members converted the same way). The class itself would be sent by
    value with every attribute it holds, and a copy of it there is not the
    class the piece's code raises. Anything else in a category's place is
    None: the loop is not divided over a remote backend."""

    def named(cls: Any) -> Optional[str]:
        module = type.__getattribute__(cls, "__module__")
        qualname = type.__getattribute__(cls, "__qualname__")
        if type(module) is not str or type(qualname) is not str:
            return None
        return f"{module}.{qualname}"

    def converted(category: Any) -> Any:
        if type(category) is tuple:
            members = tuple(converted(member) for member in category)
            if any(member is None for member in members):
                return None
            return ("clustrix-categories", members)
        # Its real type, not what ``__class__`` says.
        if not issubclass(type(category), type):
            return None
        mro = type.__getattribute__(category, "__mro__")
        if not any(base is Warning for base in mro):
            return None
        # Builtin only if it is one of the interpreter's own warning classes
        # (``_BUILTIN_WARNINGS``): ``__module__ = "builtins"`` can be written
        # on any class, and ``builtins.X = MyWarning`` done by anyone.
        if any(category is known for known in _BUILTIN_WARNINGS):
            return category
        names: List[str] = []
        for k in mro:
            name = named(k)
            if name is None:
                return None
            names.append(name)
        # Matched by name there: a class of the caller's named as one of
        # the interpreter's warnings (``__module__ = "builtins"``,
        # ``__qualname__ = "UserWarning"``) would match the real one in the
        # job.
        if any(names[0] == "builtins." + known for known in _BUILTIN_WARNING_NAMES):
            return None
        return ("clustrix-category", names[0], tuple(names))

    refused = object()

    def pattern(value: Any) -> Any:
        # None or an exact str as it is; a compiled pattern as an exact-str
        # copy of its text and its flags, compiled again where the piece
        # runs (``__cx_watch_warnings``): its own pickle holds its text,
        # which may be a str subclass with attributes of its own. Anything
        # else is ``refused``.
        if value is None or type(value) is str:
            return value
        if type(value) is not re.Pattern:
            return refused
        text = value.pattern
        flags = value.flags
        text_mro = type.__getattribute__(type(text), "__mro__")
        if not any(base is str for base in text_mro) or type(flags) is not int:
            return refused
        # str's own __str__, never the subclass's: an exact copy.
        return ("clustrix-pattern", str.__str__(text), flags)

    sent = []
    for entry in filters:
        # (action, message, category, module, lineno). Each must be of an
        # exact type, since a subclass of str or int can carry anything.
        if type(entry) is not tuple or len(entry) != 5:
            return None
        action, message, _, module, lineno = entry
        if not _is_warning_action(action) or type(lineno) is not int:
            return None
        message, module = pattern(message), pattern(module)
        if message is refused or module is refused:
            return None
        category = converted(entry[2])
        if category is None:
            return None
        sent.append((action, message, category, module, lineno))
    return sent


def _atomic_setting(value: Any) -> bool:
    """A number, a string, a bool or None, by exact type: a subclass of int
    or str can carry anything."""
    return _of_type(value, int, float, str, bool, type(None))


def _sequence_setting(value: Any) -> bool:
    """An atomic setting (``_atomic_setting``), or a list or tuple of them."""
    if _of_type(value, list, tuple):
        return all(_atomic_setting(member) for member in value)
    return _atomic_setting(value)


def _exact_int(value: Any) -> bool:
    return type(value) is int


#: A locale's name: what ``setlocale`` reads as a name, never as a path.
_LOCALE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.@-]*")


def _locale_name(value: Any) -> bool:
    return type(value) is str and _LOCALE_NAME.fullmatch(value) is not None


def _one_of(*allowed: Any) -> Callable[[Any], bool]:
    return lambda value: type(value) is str and value in allowed


#: What a remote job may be sent of NumPy's settings: exact keys, each with
#: what its value may be. A key not here, or a value its check refuses,
#: keeps the loop from being divided over a remote backend.
_NUMPY_ERRORS_SENT: Dict[str, Callable[[Any], bool]] = {
    key: _one_of("ignore", "warn", "raise", "print")
    for key in ("divide", "over", "under", "invalid")
}
_NUMPY_PRINT_SENT: Dict[str, Callable[[Any], bool]] = {
    "edgeitems": _exact_int,
    "threshold": _exact_int,
    "precision": _exact_int,
    "linewidth": _exact_int,
    "floatmode": _one_of("fixed", "unique", "maxprec", "maxprec_equal"),
    "suppress": lambda value: type(value) is bool,
    "nanstr": lambda value: type(value) is str,
    "infstr": lambda value: type(value) is str,
    "sign": _one_of("-", "+", " "),
    "formatter": lambda value: value is None,
    "legacy": lambda value: value is False
    or _one_of("1.13", "1.21", "1.25", "2.1", "2.2")(value),
    "override_repr": lambda value: value is None,
}
#: The ``decimal`` context's fields (``_decimal_fields``), each with what
#: its value may be.
_DECIMAL_ROUNDINGS = (
    "ROUND_DOWN",
    "ROUND_HALF_UP",
    "ROUND_HALF_EVEN",
    "ROUND_CEILING",
    "ROUND_FLOOR",
    "ROUND_UP",
    "ROUND_HALF_DOWN",
    "ROUND_05UP",
)
_DECIMAL_SIGNALS = (
    "Clamped",
    "DivisionByZero",
    "Inexact",
    "Overflow",
    "Rounded",
    "Underflow",
    "InvalidOperation",
    "Subnormal",
    "FloatOperation",
)
_DECIMAL_SENT: Dict[str, Callable[[Any], bool]] = {
    "prec": _exact_int,
    "rounding": _one_of(*_DECIMAL_ROUNDINGS),
    "Emin": _exact_int,
    "Emax": _exact_int,
    "capitals": lambda value: type(value) is int and value in (0, 1),
    "clamp": lambda value: type(value) is int and value in (0, 1),
    "flags": lambda value: type(value) is tuple
    and all(_one_of(*_DECIMAL_SIGNALS)(name) for name in value),
    "traps": lambda value: type(value) is tuple
    and all(_one_of(*_DECIMAL_SIGNALS)(name) for name in value),
}
#: The pandas options a remote job may be sent, exactly: what changes what
#: pandas computes or how it shows a value. Values: ``_atomic_setting``.
_PANDAS_SENT = frozenset(
    {
        "compute.use_bottleneck",
        "compute.use_numba",
        "compute.use_numexpr",
        "display.chop_threshold",
        "display.colheader_justify",
        "display.date_dayfirst",
        "display.date_yearfirst",
        "display.expand_frame_repr",
        "display.large_repr",
        "display.max_categories",
        "display.max_columns",
        "display.max_colwidth",
        "display.max_info_columns",
        "display.max_info_rows",
        "display.max_rows",
        "display.max_seq_items",
        "display.memory_usage",
        "display.min_rows",
        "display.multi_sparse",
        "display.precision",
        "display.show_dimensions",
        "display.unicode.ambiguous_as_wide",
        "display.unicode.east_asian_width",
        "display.width",
        "future.infer_string",
        "future.no_silent_downcasting",
        "mode.chained_assignment",
        "mode.copy_on_write",
        "mode.string_storage",
        "mode.use_inf_as_na",
    }
)
#: The matplotlib rcParams a remote job may be sent, exactly: how a figure
#: is drawn, laid out and labelled. No hook, path, backend or command.
#: Values: ``_sequence_setting``.
_RC_PARAMS_SENT = frozenset(
    {
        "axes.autolimit_mode",
        "axes.edgecolor",
        "axes.facecolor",
        "axes.formatter.limits",
        "axes.formatter.offset_threshold",
        "axes.formatter.use_locale",
        "axes.formatter.use_mathtext",
        "axes.formatter.useoffset",
        "axes.grid",
        "axes.labelsize",
        "axes.linewidth",
        "axes.titlesize",
        "axes.unicode_minus",
        "axes.xmargin",
        "axes.ymargin",
        "figure.autolayout",
        "figure.dpi",
        "figure.facecolor",
        "figure.figsize",
        "font.family",
        "font.size",
        "font.weight",
        "grid.alpha",
        "grid.color",
        "grid.linestyle",
        "grid.linewidth",
        "hist.bins",
        "image.aspect",
        "image.cmap",
        "image.interpolation",
        "image.lut",
        "image.origin",
        "legend.fontsize",
        "legend.frameon",
        "legend.loc",
        "lines.color",
        "lines.linestyle",
        "lines.linewidth",
        "lines.marker",
        "lines.markersize",
        "patch.edgecolor",
        "patch.facecolor",
        "patch.force_edgecolor",
        "patch.linewidth",
        "path.simplify",
        "path.simplify_threshold",
        "savefig.bbox",
        "savefig.dpi",
        "savefig.format",
        "savefig.transparent",
        "scatter.marker",
        "xtick.direction",
        "xtick.labelsize",
        "ytick.direction",
        "ytick.labelsize",
    }
)
#: The default dtypes torch may be told to use in a remote job.
_TORCH_DTYPES_SENT = frozenset({"float16", "bfloat16", "float32", "float64"})
#: What ``warnings.defaultaction`` and a filter's action may be in a job.
WARNING_ACTIONS = frozenset(
    {"default", "error", "ignore", "always", "all", "module", "once"}
)


def _refused_setting(kind: str, key: Any, value: Any) -> str:
    return (
        f"{kind} {key!r} is set here to {type(value).__name__} value that "
        "clustrix does not send to a job (it sends only listed settings, "
        "each of an exact plain type), so the loop is not divided over a "
        "remote backend"
    )


def _unsendable_settings(settings: Dict[str, Any], local: bool) -> Optional[str]:
    """Why ``settings`` (``_library_settings``) are not sent, or None. A
    library whose options could not be read is not divided anywhere. Over
    a remote backend each setting is checked against a closed list -- exact
    keys, each with exact value types and, where there are few, values
    (``_NUMPY_ERRORS_SENT``, ``_NUMPY_PRINT_SENT``, ``_DECIMAL_SENT``,
    ``_PANDAS_SENT``, ``_RC_PARAMS_SENT``, ``_LOCALE_CATEGORIES``,
    ``_TORCH_DTYPES_SENT``): anything else (a NumPy ``formatter``, a pandas
    option not listed, ``figure.hooks``, which names modules to import)
    keeps the loop from being divided there. Locally every setting is sent:
    a worker is this machine's."""
    for library, why in settings.get("unreadable", {}).items():
        return f"{library}'s options could not be read here ({why})"
    numpy = settings.get("numpy")
    if type(numpy) is tuple and len(numpy) == 3 and type(numpy[0]) is dict:
        for key, action in numpy[0].items():
            if type(action) is str and action in ("call", "log"):
                return (
                    f"NumPy's error handling for {key!r} is {action!r}: it "
                    "calls the function np.seterrcall() set, which a piece "
                    "is not given"
                )
    if local:
        return None
    known = {"sys", "locale", "pandas", "matplotlib", "torch", "numpy", "decimal"}
    for name in settings:
        if type(name) is not str or name not in known:
            return _refused_setting("the setting", name, settings[name])
    checks: List[Tuple[str, Any, Dict[Any, Callable[[Any], bool]]]] = []
    if "numpy" in settings:
        if type(settings["numpy"]) is not tuple or len(settings["numpy"]) != 3:
            return _refused_setting("NumPy's", "settings", settings["numpy"])
        errors, options, module = settings["numpy"]
        if type(module) is not str or module != "numpy":
            return _refused_setting("NumPy's module", module, module)
        checks += [
            ("NumPy's error handling", errors, _NUMPY_ERRORS_SENT),
            ("NumPy's print option", options, _NUMPY_PRINT_SENT),
        ]
    if "decimal" in settings:
        checks.append(("the decimal context's", settings["decimal"], _DECIMAL_SENT))
    if "locale" in settings:
        checks.append(
            (
                "the locale category",
                settings["locale"],
                {name: _locale_name for name in _LOCALE_CATEGORIES},
            )
        )
    if "pandas" in settings:
        checks.append(
            (
                "the pandas option",
                settings["pandas"],
                {key: _atomic_setting for key in _PANDAS_SENT},
            )
        )
    if "matplotlib" in settings:
        checks.append(
            (
                "the rcParam",
                settings["matplotlib"],
                {key: _sequence_setting for key in _RC_PARAMS_SENT},
            )
        )
    for kind, values, allowed in checks:
        if type(values) is not dict:
            return _refused_setting(kind, "", values)
        for key, value in values.items():
            if type(key) is not str or key not in allowed or not allowed[key](value):
                return _refused_setting(kind, key, value)
    if "sys" in settings:
        if type(settings["sys"]) is not tuple or len(settings["sys"]) != 2:
            return _refused_setting("the interpreter's", "limits", settings["sys"])
        limit, digits = settings["sys"]
        if not _exact_int(limit) or not (digits is None or _exact_int(digits)):
            return _refused_setting("the interpreter's", "limits", (limit, digits))
    if "torch" in settings and (
        type(settings["torch"]) is not str
        or settings["torch"] not in _TORCH_DTYPES_SENT
    ):
        return _refused_setting("torch's default dtype", "", settings["torch"])
    return None


def _decimal_fields(context: Any) -> Dict[str, Any]:
    """``context``, a ``decimal.Context``, as plain fields: what a piece
    makes its own context from (``__cx_apply_settings``)."""
    return {
        "prec": context.prec,
        "rounding": context.rounding,
        "Emin": context.Emin,
        "Emax": context.Emax,
        "capitals": context.capitals,
        "clamp": context.clamp,
        "flags": tuple(sorted(s.__name__ for s, on in context.flags.items() if on)),
        "traps": tuple(sorted(s.__name__ for s, on in context.traps.items() if on)),
    }


#: The locale categories a piece runs under, as the caller has them when
#: they are not "C". ``LC_CTYPE`` is not: Python sets it from the
#: environment at start in every process, and no ``str`` operation reads it.
_LOCALE_CATEGORIES = ("LC_COLLATE", "LC_TIME", "LC_NUMERIC", "LC_MONETARY")


def _library_settings() -> Dict[str, Any]:
    """The settings of this process and the libraries it has loaded that
    change what the same code computes, for a piece to run under
    (``__cx_apply_settings``): NumPy's floating-point error handling and
    print options; this thread's ``decimal`` context; the recursion limit
    and ``sys.get_int_max_str_digits()``; the locale categories of
    ``_LOCALE_CATEGORIES`` that are not "C"; pandas options and matplotlib
    ``rcParams`` (but ``backend``) that are not the library's defaults; and
    torch's default dtype when it is not float32. A library not loaded here
    is not sent, and a piece leaves it as its own process has it.
    ``unreadable`` names a library whose options could not be read
    (``_unsendable_settings``). Other process-wide state is not carried:
    the umask, the interpreter's flags of a job, ``sys.float_repr_style``,
    the hash seed and torch's thread count (docs/source/parallel_loops.rst)."""
    settings: Dict[str, Any] = {}
    unreadable: Dict[str, str] = {}
    settings["sys"] = (
        sys.getrecursionlimit(),
        (
            sys.get_int_max_str_digits()
            if hasattr(sys, "get_int_max_str_digits")
            else None
        ),
    )
    locale = sys.modules.get("locale")
    if locale is not None:
        try:
            categories = {
                name: locale.setlocale(getattr(locale, name))
                for name in _LOCALE_CATEGORIES
            }
        except Exception as error:
            unreadable["locale"] = type(error).__name__
        else:
            changed = {k: v for k, v in categories.items() if v != "C"}
            if changed:
                settings["locale"] = changed
    pandas = sys.modules.get("pandas")
    if pandas is not None:
        try:
            registered = pandas._config.config._registered_options
            # Read where get_option reads them: it warns for a deprecated
            # option, and silencing that would silence every thread's.
            options = {}
            for key in registered:
                holder, last = pandas._config.config._get_root(key)
                options[key] = holder[last]
            changed = {
                key: value
                for key, value in options.items()
                if not _same_setting(value, registered[key].defval)
            }
        except Exception as error:
            unreadable["pandas"] = type(error).__name__
        else:
            if changed:
                settings["pandas"] = changed
    matplotlib = sys.modules.get("matplotlib")
    if matplotlib is not None:
        try:
            params, defaults = matplotlib.rcParams, matplotlib.rcParamsDefault
            changed = {
                key: value
                for key, value in dict.items(params)
                if not key.startswith("backend")
                and not _same_setting(value, dict.get(defaults, key))
            }
        except Exception as error:
            unreadable["matplotlib"] = type(error).__name__
        else:
            if changed:
                settings["matplotlib"] = changed
    torch = sys.modules.get("torch")
    if torch is not None:
        try:
            dtype = torch.get_default_dtype()
            if dtype != torch.float32:
                settings["torch"] = str(dtype).rpartition(".")[2]
        except Exception as error:
            unreadable["torch"] = type(error).__name__
    if unreadable:
        settings["unreadable"] = unreadable
    numpy = sys.modules.get("numpy")
    if numpy is not None:
        errors, options = numpy.geterr(), numpy.get_printoptions()
        # Sent only when they are not NumPy's defaults, which a process that
        # imports it has: a piece then imports NumPy only when it needs to.
        if errors != _NUMPY_ERRORS or any(
            options[key] != _NUMPY_PRINT_OPTIONS.get(key) for key in options
        ):
            settings["numpy"] = (errors, options, "numpy")
    decimal = sys.modules.get("decimal")
    if decimal is not None:
        settings["decimal"] = _decimal_fields(decimal.getcontext())
    return settings


def _same_setting(value: Any, default: Any) -> bool:
    """Whether an option's value is its default: ``==`` that is a bool,
    else identity (an array or a frame compares element by element)."""
    try:
        same = value == default
    except Exception:
        return value is default
    return same if type(same) is bool else value is default


def _first_piece_iteration(
    error: BaseException,
    mark: tuple,
    chunks: List[Sequence[Any]],
    digest_of: Callable[[Any], str],
) -> Optional[str]:
    """Which iteration of the first piece raised ``error`` -- "iteration 3
    of 20 (item 2)" -- or None unless the error can only have come from the
    first piece.

    The first piece starts from what a direct call starts from and runs the
    first iterations, so its error is the one a direct call raises -- when
    the checks that would have refused its success all pass (the mark's
    reasons are none; ``run`` asks that first). A later piece starts without
    what the iterations before it changed, so its error may be one a direct
    call never meets; for None, ``run`` runs the loop in order instead.

    The piece recorded its position, its length and a digest of its item
    for the error (``mark``, from ``__cx_mark``); ``digest_of`` is the generated
    ``__cx_item_digest`` it used. The first piece raised it when its item
    there agrees by digest and no later piece's does, or when no later piece
    has that length. A digest can differ across processes (a set's pickle),
    so an error that agrees with pieces by position only is not placed. The
    item goes on ``error._clustrix_failed_item``, unrendered, for a
    debugger."""
    at, length, digest, _ = mark
    first = chunks[0]
    if not (0 <= at < len(first) == length):
        return None

    # Whether each piece of that length has, there, the item that raised.
    agree: List[bool] = []
    for piece in chunks:
        if len(piece) != length:
            continue
        same = False
        if digest is not None:
            try:
                same = digest_of(piece[at]) == digest
            except Exception:
                same = False  # an item whose digest raises is not a match
        agree.append(bool(same))
    if len(agree) > 1 and (not agree[0] or any(agree[1:])):
        return None
    item = first[at]
    try:
        error._clustrix_failed_item = item  # type: ignore[attr-defined]
    # bandit B110: only for a debugger; an error that refuses attributes is
    # raised without it.
    except Exception:  # nosec B110
        pass
    total = sum(len(piece) for piece in chunks)
    return f"iteration {at + 1} of {total} ({_shown_item(item)})"


def _witness_table(
    chunks: List[Sequence[Any]], digest_of: Callable[[Any], str]
) -> List[Tuple[int, str, Any]]:
    """For the overlap witness: ``(length, digest of its first item, the
    next piece's first item)`` for each piece but the last, which a piece
    finds itself in by its own length and first item. Two pieces that
    agree on both are left out: neither could tell which next item is its."""
    keys: List[Tuple[int, str]] = []
    for piece in chunks[:-1]:
        try:
            keys.append((len(piece), digest_of(piece[0])))
        except Exception:
            keys.append((len(piece), ""))
    table = []
    for key, following in zip(keys, chunks[1:]):
        if key[1] and keys.count(key) == 1:
            table.append((key[0], key[1], following[0]))
    return table


def _witness_disagrees(
    chunks: List[Sequence[Any]], extras: List[Dict[str, Any]]
) -> Optional[str]:
    """Why the overlap witness says the iterations are not independent, or
    None: piece k ran piece k+1's first item again after its own items, and
    what that iteration wrote there is not what it wrote as the first of its
    own piece."""
    start = 0
    for position, (extra, following) in enumerate(zip(extras, extras[1:])):
        start += len(chunks[position])
        again, first = extra.get("witness"), following.get("first")
        if again is not None and first is not None and again != first:
            return (
                f"iteration {start + 1} gave a different result when run again "
                f"after iterations {start - len(chunks[position]) + 1}-{start} "
                "in their process than it did as the first of its own piece, "
                "so an iteration depends on what earlier ones left in state "
                "no check reads (a cache, a module reached by name, a "
                "library's internals). That was found after the loop had been "
                "run in pieces, so anything it does besides computing "
                "happened in that attempt as well"
            )
    return None


#: What ``_here`` runs for a split function: its code as compiled from the
#: file of the user's function (``bind``).
#: Weak, so a call's split functions go with the call.
_RUN_HERE: "weakref.WeakKeyDictionary[Callable, types.CodeType]" = (
    weakref.WeakKeyDictionary()
)
#: The globals it reads there, and the cells of its free variables.
_SCOPE_HERE: (
    "weakref.WeakKeyDictionary[Callable, Tuple[Dict[str, Any], Tuple[Any, ...]]]"
) = weakref.WeakKeyDictionary()


def _in_file(code: types.CodeType, filename: str) -> types.CodeType:
    """``code``, and the code nested in it, as compiled from ``filename``."""
    constants = tuple(
        (
            _in_file(constant, filename)
            if isinstance(constant, types.CodeType)
            else constant
        )
        for constant in code.co_consts
    )
    return code.replace(co_filename=filename, co_consts=constants)


def _here(function: Callable, *arguments: Any) -> Any:
    code = _RUN_HERE.get(function)
    if code is not None and type(function) is types.FunctionType:
        space, closure = _SCOPE_HERE[function]
        moved = types.FunctionType(
            code, space, function.__name__, function.__defaults__, closure
        )
        moved.__kwdefaults__ = function.__kwdefaults__
        function = moved
        registry = function.__globals__.get("__warningregistry__")
        if type(registry) is dict:
            from .loop_workers import keep_registry

            keep_registry(registry)
    return function(*arguments)


def run(
    parallel_plan: ParallelPlan,
    func: Callable,
    args: tuple,
    kwargs: dict,
    map_chunks: Callable[[Callable, Dict[str, Any], List[Sequence[Any]]], List[tuple]],
    jobs: int,
    invoke: Invoke = _here,
    on_fallback: Optional[Callable[[str], None]] = None,
    should_split: Optional[Callable[[int], bool]] = None,
    on_unsplit: Optional[Callable[[int, float], None]] = None,
    on_divided: Optional[Callable[[int, List[float]], None]] = None,
    trust: Sequence[str] = (),
) -> Any:
    """Execute ``func`` through its split and return what it would have.

    ``map_chunks(body, env, chunks)`` is the backend: it must call
    ``body(env, chunk)`` for every chunk, each on its **own copy** of
    ``env`` and in a **separate process** from this one, and return the
    results in chunk order. Both conditions are what make an abandoned split
    harmless: nothing a chunk did -- to the environment, or to this
    process's random generators -- is visible when the original loop runs.
    A piece's ``env`` and its chunk are pickled together, in one pickle
    (``(env, chunk)``, as a local worker's task and a job's arguments are):
    the chunk carries what the env holds, so an object both hold is one
    object (``__cx_packing``). An ``env`` pickled without its chunk arrives
    empty, and the piece raises rather than run (the loop runs in order).
    A backend that cannot copy ``env`` or a chunk raises :class:`CannotShip`,
    and the loop runs in order instead. An exception from an iteration must
    come out of ``map_chunks`` as the one from the earliest failing chunk:
    that is the one a sequential run would have raised.

    ``invoke`` runs the code around the loop. It is used for ``pre`` unless
    the plan found that code cheap enough to run here, for ``post`` likewise,
    and for the unsplit remainder if the split has to be abandoned. If it
    raises :class:`CannotShip` for ``pre`` or the remainder, the whole
    function is invoked as one unit with the caller's own arguments.

    The split is abandoned -- after ``pre``, before anything else the caller
    could observe -- when a check that needs real values fails: a value the
    loop only reads turns out to be the object it collects into, or a chunk
    reports that it changed something its iterations share. The original
    loop then runs once, in order, on the environment ``pre`` produced, so
    ``pre`` is never executed twice and the result is the sequential one.
    ``on_fallback`` is told why.

    ``should_split(count)`` lets the caller decline a split that is safe but
    not worth making. It is asked once, with the number of items, after
    ``pre`` and the aliasing check and only when there are items. If it
    answers False the original loop runs through ``invoke``, in order, on
    the environment ``pre`` produced -- the real objects, no copies. That is
    a choice and not a failed check, so ``on_fallback`` hears nothing;
    ``on_unsplit(count, seconds)`` is told how long that run took by the
    wall clock, so the caller can decide differently next time.
    ``on_divided(count, seconds)`` is told, after the pieces have run, how
    long each piece's iterations took where they ran -- the loop alone, not
    the checks around it or the job that carried it.

    Before anything is divided, every call the loop makes is classified
    (``loop_calls.classify_calls``). One that changes state of the process no
    check reads (pyplot's current figure, a logger's level), or a library
    call clustrix does not list, runs the loop in order; ``trust`` names
    packages (``"mylib"``, ``"mylib.sub"``) whose unlisted calls the caller
    asserts change nothing outside their arguments and reach nothing
    outside the process.
    """
    name = parallel_plan.func_name

    def tell(reason: str) -> None:
        # A reason of this call's values alone keeps its prefix
        # (``_PER_CALL``): told so, ``on_fallback`` does not hold it
        # against later calls (``decorator._abandon``).
        if reason.startswith(_PER_CALL):
            told = f"{name}: not split -- {reason[len(_PER_CALL):]}"
            if on_fallback is not None:
                on_fallback(_PER_CALL + told)
            else:
                logger.warning(
                    "%s. The loop ran in order instead, so the result is the "
                    "one a direct call gives; a call over other values may "
                    "still be divided.",
                    told,
                )
        elif on_fallback is not None:
            on_fallback(f"{name}: not split -- {reason}")

    split = bind(parallel_plan, func)
    changed_kind = [
        identifier
        for identifier in parallel_plan.assumed_code
        if not _is_code(func, identifier)
    ]
    if changed_kind:
        # The plan was made when this name was a module, a function or a
        # class. It is data now, and the loop writes to it. (Not through a
        # functools.partial: a job's payload needs the function's name.)
        tell(
            f"{changed_kind[0]} is not created in this function and the "
            "loop changes it; a change made in a worker would be lost"
        )
        return invoke(split.whole, func, args, kwargs)

    arguments = bound_arguments(func, args, kwargs)
    here: Invoke = _here
    around_pre = here if parallel_plan.pre_is_cheap else invoke
    around_post = here if parallel_plan.post_is_cheap else invoke

    def whole(reason: str) -> Any:
        # The pieces, and the loop's environment, cannot be sent where the
        # work runs; the arguments the caller passed may still be. That
        # runs the code before the loop a second time, there, which is
        # said. A value that has been to a job and back is not always one
        # that can be sent again (an optimizer whose state holds a
        # sentinel defined by name, for one).
        tell(
            f"{reason}; the whole function runs as one job instead, so the "
            "code before the loop runs again there"
        )
        try:
            return invoke(split.whole, func, args, kwargs)
        except CannotShip as error:
            raise (error.__cause__ or error)

    # Wherever ``pre`` runs away from here, it runs the loop itself if the
    # aliasing check fails: the values are there, and may not travel.
    try:
        outcome = around_pre(split.pre, arguments, around_pre is not _here)
    except CannotShip as error:
        return whole(str(error))
    except ImportError:
        if around_pre is invoke:
            raise
        # ``pre`` was run here because it only imports and assigns, and a
        # module it imports is not installed here. It may be where the work
        # runs; an import that fails there too is raised from there.
        outcome = invoke(split.pre, arguments, invoke is not _here)
    if outcome[0] == "return":
        return outcome[1]

    def shared(aliases: Any) -> str:
        if isinstance(aliases, str):
            return aliases
        reader, collected = aliases[0]
        if reader is None:
            return (
                "there are too many values to check that none of them is "
                f"what {collected} collects into"
            )
        return (
            f"{reader} can reach an object {collected} collects into, so an "
            "iteration could see what earlier ones collected"
        )

    if outcome[0] == "fallback":
        tell(shared(outcome[1]))
        return outcome[2]
    _, env, items, aliases, again = outcome
    alive = env.pop(_ALIVE, None)  # noqa: F841 - held until this returns
    # What every in-order run below iterates: the object the loop runs over
    # when it can run over it again as a direct call does (``again``), so
    # each item is read when the loop reaches it; else the listed items,
    # which ``lazy`` has shown are the ones a direct call gets.
    in_order = items if again is None else again

    def unsplit(reason: str) -> Any:
        tell(reason)
        try:
            return invoke(split.rest, env, in_order)
        except CannotShip as error:
            return whole(str(error))

    if aliases:
        return unsplit(shared(aliases))

    if not len(items):
        return around_post(
            split.post,
            {key: env[key] for key in parallel_plan.post_names if key in env},
            [],
            None,
        )

    # One item is one piece: nothing would run beside it, and a worker would
    # keep what it changes in its own process (a module global set through a
    # frame, say) where no check looks. It runs here.
    if len(items) < 2 or (should_split is not None and not should_split(len(items))):
        started = time.perf_counter()
        try:
            result = invoke(split.rest, env, in_order)
        except CannotShip as error:
            return whole(str(error))
        if on_unsplit is not None:
            on_unsplit(len(items), time.perf_counter() - started)
        return result

    # Pieces in local workers (this machine and user), or jobs elsewhere.
    local = invoke is _here

    caller_here: Dict[str, str] = {}

    def checked() -> Tuple[Optional[str], Any, List[Sequence[Any]]]:
        """(why the loop is not divided or None, the pieces' environment,
        the pieces). Only clustrix's checks run here, no code of the loop's,
        so whatever raises is a check that failed."""
        calls = loop_calls.classify_calls(
            parallel_plan.call_sites,
            func,
            env,
            set(parallel_plan.loop_locals),
            set(parallel_plan.loop_definitions),
            dict(parallel_plan.loop_imports),
            tuple(trust),
            items,
        )
        undivided = calls.why_not_divided()
        if undivided is None:
            undivided = loop_calls.classify_calls(
                parallel_plan.before_call_sites,
                func,
                env,
                set(),
                set(),
                dict(parallel_plan.before_imports),
                tuple(trust),
            ).why_not_divided_after()
        if undivided is not None:
            return undivided, {}, []
        undivided, wanted = _postponed_writes(
            parallel_plan.collector_writes, env, split.body.__globals__
        )
        if undivided is None and calls.why_not_witnessed() is not None:
            # A piece finds such a key in what it logged, once it has run:
            # then what the loop does outside the process is done twice.
            undivided = _impure_keys(calls.classes, wanted, split.body.__globals__)
        if undivided is not None:
            return undivided, {}, []
        body_env = {key: env[key] for key in parallel_plan.body_names if key in env}
        body_env[_WANTED] = wanted
        body_env[_PROBED] = {
            key: value
            for key, (value, default) in split.body.__globals__[f"{_P}probes"]().items()
            if default is not None and value != default
        }
        chunks = chunk(items, jobs)
        unkept, caller_states, reached = split.keeps(body_env, chunks)
        if unkept is not None:
            return unkept, {}, []
        # A job is sent no digest of the state its loop reaches: it reports
        # its own, compared here after it ran (``_settle_states``).
        caller_here.update(caller_states)
        body_env[_HERE] = caller_states if local else None
        # The filters a direct call's iterations would run under, for a
        # piece wherever it runs (a job's process starts with its own).
        filters = list(warnings.filters)  # type: ignore[attr-defined]
        sent_filters = filters if local else _named_categories(filters)
        default_action = warnings.defaultaction  # type: ignore[attr-defined]
        if not local and not _is_warning_action(default_action):
            return (
                "warnings.defaultaction is not one of the warning actions, so "
                "it cannot be sent to a job",
                {},
                [],
            )
        if sent_filters is None:
            return (
                "a warning filter holds something other than plain values "
                "(a string action, a message and module that are None, a "
                "string or a compiled pattern, a class or tuple of classes, "
                "an int line), so it cannot be sent to a job",
                {},
                [],
            )
        body_env[_WARNINGS] = (sent_filters, default_action)
        settings = _library_settings()
        unsendable = _unsendable_settings(settings, local)
        if unsendable is not None:
            return unsendable, {}, []
        body_env[_SETTINGS] = settings
        # A job always runs in another process: -1, which is no process,
        # says so without the caller's pid, which differs from one session
        # to the next and would change the job's key (job_records.call_key)
        # -- an interrupted loop's finished pieces were never taken back.
        body_env[_CALLER_PID] = os.getpid() if local else -1
        body_env[_GLOBALS] = _body_globals(split.body)
        unwitnessed = calls.why_not_witnessed()
        if unwitnessed is None:
            body_env[_WITNESS] = _witness_table(
                chunks, split.body.__globals__[f"{_P}item_digest"]
            )
        else:
            logger.debug("%s: no overlap witness: %s", name, unwitnessed)
        # The globals the table holds: those of the modules the loop reaches,
        # the modules they import, and any a piece of an earlier call had.
        helpers = split.body.__globals__
        seeds = set(reached)
        seeds.add(getattr(func, "__module__", None) or "__main__")
        for value in body_env.values():
            if isinstance(value, types.ModuleType):
                seeds.add(value.__name__)
            elif isinstance(value, (types.FunctionType, type)):
                seeds.add(getattr(value, "__module__", None) or "__main__")
        covered = helpers[f"{_P}module_closure"](seeds)
        if local:
            covered |= frozenset(_SEEN_MODULES)
            # A worker that loads these keeps them for a later call.
            _SEEN_MODULES.update(covered)
        # A job is sent only the globals its code reads (``packing``), so
        # it reports every project module's, compared after it ran.
        body_env[_COVERED] = covered if local else frozenset()
        # A job is sent a module's global only where the loop's code reads
        # it by a name written in it (``_exact_reads``); for a local worker
        # these are the globals whose objects must not be shared with what
        # the piece is handed (``__cx_shared``).
        patched: List[str] = []
        reads = _exact_reads(
            split.body, func, body_env, helpers[f"{_P}libraries"]()[0], patched
        )
        if patched:
            return (
                f"{patched[0]} is not {patched[0].rpartition('.')[0]}'s own "
                "function: it was replaced at run time with one of this "
                "project's, and a worker imports the library as it is",
                {},
                [],
            )
        sent_env, sent_chunks, unpacked = helpers[f"{_P}packing"](
            body_env,
            chunks,
            reached,
            covered,
            reads,
            local,
        )
        if unpacked is not None:
            return unpacked, {}, []
        return None, (sent_env, sent_chunks), chunks

    try:
        undivided, sent, chunks = checked()
    except Exception as check_error:
        # A metaclass, a property or a pickle's ``__reduce__`` of the
        # user's raised while a check read it. The loop runs in order, as
        # a direct call runs it; the error's type alone is said, since its
        # text can hold a value.
        undivided = (
            "clustrix could not check what the loop reads "
            f"({type(check_error).__name__} was raised while it looked)"
        )
        # The traceback, for whoever debugs clustrix: at DEBUG only, as the
        # error's text can hold a value.
        logger.debug("%s: %s", name, undivided, exc_info=True)
    if undivided is not None:
        return unsplit(undivided)
    failure: Optional[BaseException] = None
    try:
        results = map_chunks(split.body, *sent)
    except BaseException as caught:
        # BaseException: a ``class Stop(BaseException)``, KeyboardInterrupt
        # or GeneratorExit the loop's own code raises is its error like any
        # other, and a direct call leaves what it collected before it.
        # Handled below, outside this block: the loop run again in order
        # inside it would raise its own error with this one as its context
        # (``__context__``), a chain a direct call's error does not have.
        failure = caught
    if failure is not None:
        raised = failure
        if isinstance(raised, CannotShip):
            return unsplit(str(raised))
        if isinstance(raised, NotFromAnIteration):
            # Running the loop in order would meet the same failure again (a
            # second environment build, after the first timed out).
            raise raised
        mark = _iteration_mark(raised, take=True)
        kept_arguments: List[Any] = []
        if mark is not None:
            mark, kept_arguments = _kept_arguments(mark)
        if (
            mark is None
            and type(raised) is RuntimeError
            and str(raised).startswith(_UNLOADABLE)
        ):
            # A job could not load its piece (``__cx_unpack``): every piece
            # loads the same references before running anything, so none
            # has run. A local worker says so as NotLoadable instead.
            return unsplit(str(raised)[len(_UNLOADABLE) :])
        if mark is None:
            # Not the loop's own error: a result that failed verification, a
            # host key that did not match, a connection or a job that ended,
            # a worker that died, Ctrl-C or SIGTERM here or in a worker.
            # Raised as it is, with no second run -- which could go to the
            # same host, or end this process as it ended a worker -- so the
            # call's jobs are still cancelled.
            raise raised
        collected = tuple(parallel_plan.chosen.accumulators)  # type: ignore[union-attr]
        handed_in = {f"argument {key}": value for key, value in arguments.items()}
        may_raise = parallel_plan.postpones_what_may_raise or bool(
            split.kinds(env, parallel_plan.conditional_writes)
        )
        if invoke is _here and (
            may_raise
            or split.aliases(
                {**handed_in, **{key: env[key] for key in collected if key in env}},
                collected,
                tuple(handed_in),
            )
        ):
            # Either the caller can see what the loop collects into, and a
            # direct call would have left there everything collected before
            # the error; or a postponed write might have raised before this
            # error did. Running the loop in order here settles both, and
            # raises what a direct call raises. Not a failed check, so
            # nobody is told.
            return _here(split.rest, env, in_order)
        if may_raise:
            # Away from here the caller's objects are copies either way, but
            # which error comes first is still only known by running the
            # loop in order -- where the rest of the work runs.
            return invoke(split.rest, env, in_order)
        mark = _settle_uncovered(
            mark, split.body.__globals__[f"{_P}module_globals"], local
        )
        mark = mark[:3] + (
            tuple(
                _settle_states(
                    mark[3], caller_here, split.body.__globals__[f"{_P}unlike"]
                )
            ),
        )
        if mark[3]:
            # The piece that raised had changed, or started from, state a
            # direct call's iterations would not have: the checks that would
            # refuse its result refuse its error too.
            logger.warning(
                "%s: a piece of its divided loop raised %s, but %s; so it may "
                "be an error a direct call never meets. The loop is being run "
                "again in order, and what that does is the result: anything "
                "the pieces did besides computing (writing a file, calling a "
                "service) happened in that attempt as well.",
                name,
                type(raised).__name__,
                "the piece changed or started from " + "; ".join(sorted(set(mark[3]))),
            )
            try:
                return invoke(split.rest, env, in_order)
            except CannotShip as unshipped:
                return whole(str(unshipped))
        # Only an iteration's error comes this far (see above). Only the
        # first piece starts from what a direct call starts from; an error
        # from any later one, or one that cannot be placed (an item equal to
        # one in a later piece, a digest that differs between processes),
        # may be one a direct call never meets -- an earlier iteration changed
        # something no check sees. The loop runs in order, and what it does
        # is the answer. What the pieces printed is not shown: the backend
        # shows it only with the error it came with.
        where = _first_piece_iteration(
            raised, mark, chunks, split.body.__globals__[f"{_P}item_digest"]
        )
        if where is None:
            logger.warning(
                "%s: a piece of its divided loop after the first raised %s, "
                "which a direct call might not meet: a piece starts without "
                "what the iterations before it changed. The loop is being "
                "run again in order, and what that does is the result.",
                name,
                type(raised).__name__,
            )
            try:
                return invoke(split.rest, env, in_order)
            except CannotShip as unshipped:
                return whole(str(unshipped))
        _restore_arguments(raised, kept_arguments, chunks[0], env)
        if hasattr(raised, "add_note"):
            raised.add_note(
                f"Raised in {where} of the loop in {name}, which clustrix "
                "had divided among processes; the results of the other "
                "iterations are not returned. If an iteration can only "
                "succeed after an earlier one has run, pass parallel=False. "
                "To keep the other results, catch the exception inside the "
                "loop body and collect it with them."
            )
        raise raised

    blobs: List[tuple] = []
    modified: Set[str] = set()
    named: Set[str] = set()
    start = 0
    if on_divided is not None:
        on_divided(len(items), [result[3] for result in results])
    unlike: Set[str] = set()
    for piece, (blob, changed, used, _seconds, extra) in zip(chunks, results):
        blobs.append((blob, start))
        start += len(piece)
        modified.update(changed)
        named.update(used)
        unlike.update(
            _settle_states(
                extra["unlike"], caller_here, split.body.__globals__[f"{_P}unlike"]
            )
        )
    unlike.update(
        _uncovered_differ(
            split.body.__globals__[f"{_P}module_globals"],
            [result[4].get("globals") for result in results],
            local,
        )
    )
    doubts = {doubt for result in results for doubt in result[4]["uncertified"]}
    witnessed = _witness_disagrees(chunks, [result[4] for result in results])
    if _HANDED in modified:
        return unsplit(_HANDED)
    if unlike and not modified:
        # What the loop changed is the likelier cause when there is any: an
        # earlier piece in the same process leaves a later one a different
        # state too.
        return unsplit(
            "; ".join(sorted(unlike)) + ". That was found after the loop had "
            "been run in pieces, so anything it does besides computing "
            "(writing a file, calling a service) happened in that attempt as "
            "well"
        )
    if modified:
        return unsplit(
            f"the loop changed {', '.join(sorted(modified))}, which its "
            "iterations share. That was found after the loop had been run "
            "in pieces, so anything it does besides computing (writing a "
            "file, calling a service) happened in that attempt as well"
        )
    if doubts:
        return unsplit(
            f"it collects {'; '.join(sorted(doubts))}, so what came back from "
            "another process would not be what a direct call collects. That "
            "was found after the loop had been run in pieces, so anything it "
            "does besides computing (writing a file, calling a service) "
            "happened in that attempt as well"
        )
    if witnessed is not None:
        return unsplit(witnessed)

    # ``post`` gets what it reads, and whatever the log names instead of
    # copying: an object that existed before the loop is put back as itself.
    post_env = {
        key: env[key] for key in set(parallel_plan.post_names) | named if key in env
    }
    try:
        return around_post(
            split.post, post_env, blobs, items if _ITEMS in named else None
        )
    except RuntimeError as raised:
        if not str(raised).startswith(_UNLOADABLE):
            raise
        return unsplit(str(raised)[len(_UNLOADABLE) :])
