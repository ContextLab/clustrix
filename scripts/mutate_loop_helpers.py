#!/usr/bin/env python
"""Mutation testing of the code clustrix generates for a divided loop.

mutmut cannot reach the run-time checks of loop division: they are the
``__cx_*`` helpers in ``parallelize._HELPERS_SOURCE``, a string compiled
into every split module, and mutmut leaves string contents alone. This
script mutates that program the way mutmut mutates Python, one change per
mutant:

* a comparison flipped (``==``/``!=``, ``<``/``<=``, ``>``/``>=``, ``is``/
  ``is not``, ``in``/``not in``);
* an ``if``/``while``/``elif``/conditional-expression test negated;
* ``and`` swapped for ``or`` and back;
* an arithmetic operator swapped (``+``/``-``, ``*``/``/``, ``//``/``/``,
  ``%``/``/``);
* a number changed (n -> n + 1), ``True``/``False`` swapped, ``None``
  replaced by ``0`` and back;
* a statement dropped (replaced by ``pass``): an expression, an
  assignment, ``return``, ``raise``, ``continue``, ``break``.

String constants are not mutated: they are messages, and the tests that
read one would only be measuring its wording.

Each mutant is run against the same pytest selection (``--tests``), with
``-x``, in its own process with a fresh HOME. The mutant reaches the run
through this file's pytest plugin (``-p mutate_loop_helpers``), which
replaces ``parallelize._HELPERS_SOURCE`` before any test runs; workers get
the split module from the caller, so they run the mutant too. A mutant that
no test fails on survives; each survivor needs a killing test or a written
reason it is equivalent.

    python scripts/mutate_loop_helpers.py --list
    python scripts/mutate_loop_helpers.py --jobs 4 --out results.jsonl
    python scripts/mutate_loop_helpers.py --sample 600 --seed 1 --jobs 4
    python scripts/mutate_loop_helpers.py --only 17 203      # rerun two
"""

import argparse
import ast
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_VAR = "CLUSTRIX_MUTATED_HELPERS"

DEFAULT_TESTS = [
    "tests/unit/test_parallelize.py",
    "tests/unit/test_loop_calls.py",
    "tests/unit/test_cluster_splits_loops.py",
    "tests/property/test_loop_corpus.py",
    "tests/unit/test_property_parallelize.py",
    "tests/property/test_differential_loops.py",
    "tests/unit/test_loop_helpers.py",
]

_COMPARE_SWAP = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
_BINARY_SWAP = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Div,
    ast.Div: ast.Mult,
    ast.FloorDiv: ast.Div,
    ast.Mod: ast.Div,
}
_DROPPABLE = (
    ast.Expr,
    ast.Assign,
    ast.AugAssign,
    ast.AnnAssign,
    ast.Return,
    ast.Raise,
    ast.Continue,
    ast.Break,
)


def _sites(tree):
    """Every (node, kind) a mutation applies to, in a fixed order."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if type(op) in _COMPARE_SWAP:
                    found.append((node, ("compare", i)))
        elif isinstance(node, (ast.If, ast.While, ast.IfExp)):
            found.append((node, ("negate", None)))
        elif isinstance(node, ast.BoolOp):
            found.append((node, ("boolop", None)))
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY_SWAP:
            found.append((node, ("binop", None)))
        elif isinstance(node, ast.Constant) and not isinstance(
            node.value, (str, bytes)
        ):
            found.append((node, ("constant", None)))
        if isinstance(node, _DROPPABLE) and not (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            found.append((node, ("drop", None)))
    return found


def _apply(node, kind, extra):
    """Mutate ``node`` in place; return a short description, or None when
    the mutation would change nothing."""
    if kind == "compare":
        old = node.ops[extra]
        node.ops[extra] = _COMPARE_SWAP[type(old)]()
        return f"{type(old).__name__} -> {type(node.ops[extra]).__name__}"
    if kind == "negate":
        node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
        return "test negated"
    if kind == "boolop":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        return f"-> {type(node.op).__name__}"
    if kind == "binop":
        old = node.op
        node.op = _BINARY_SWAP[type(old)]()
        return f"{type(old).__name__} -> {type(node.op).__name__}"
    if kind == "constant":
        value = node.value
        if value is True or value is False:
            node.value = not value
        elif value is None:
            node.value = 0
        elif isinstance(value, (int, float)):
            node.value = value + 1
        else:
            return None
        return f"{value!r} -> {node.value!r}"
    if kind == "drop":
        return "statement dropped"
    raise ValueError(kind)


class _Dropper(ast.NodeTransformer):
    def __init__(self, target):
        self.target = target

    def generic_visit(self, node):
        super().generic_visit(node)
        for field in ("body", "orelse", "finalbody"):
            statements = getattr(node, field, None)
            if isinstance(statements, list) and self.target in statements:
                at = statements.index(self.target)
                statements[at] = ast.copy_location(ast.Pass(), self.target)
        return node


def original_source():
    sys.path.insert(0, str(ROOT))
    from clustrix import parallelize

    return parallelize._HELPERS_SOURCE


def mutants(source):
    """[(index, line, description, mutated source)] for every mutant that
    compiles and differs from the original."""
    sys.path.insert(0, str(ROOT))
    from clustrix import parallelize

    base = ast.parse(source)
    baseline = ast.dump(base)
    count = len(_sites(base))
    out = []
    for index in range(count):
        tree = parallelize._clone(base)
        node, (kind, extra) = _sites(tree)[index]
        what = _apply(node, kind, extra)
        if what is None:
            continue
        if kind == "drop":
            _Dropper(node).visit(tree)
        ast.fix_missing_locations(tree)
        if ast.dump(tree) == baseline:
            continue
        text = ast.unparse(tree)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                compile(text, "<mutant>", "exec")
        except SyntaxError:
            continue
        line = source.splitlines()[node.lineno - 1].strip()
        out.append((index, node.lineno, f"{kind}: {what}", line, text))
    return out


def run_one(mutant, tests, timeout, python):
    index, lineno, what, line, text = mutant
    with tempfile.TemporaryDirectory(prefix="mutant.") as scratch:
        path = Path(scratch) / "helpers.py"
        path.write_text(text)
        home = Path(scratch) / "home"
        home.mkdir()
        env = dict(
            os.environ,
            HOME=str(home),
            PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "scripts")]),
            **{ENV_VAR: str(path)},
        )
        started = time.time()
        try:
            done = subprocess.run(
                [python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]
                + ["-p", "mutate_loop_helpers", *tests],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            code = done.returncode
            tail = done.stdout.strip().splitlines()[-3:]
        except subprocess.TimeoutExpired:
            code, tail = "timeout", []
    killer = next((t for t in tail if t.startswith("FAILED ")), "")
    return {
        "index": index,
        "line": lineno,
        "what": what,
        "source": line,
        "killed": code != 0,
        "code": code,
        "by": killer or (tail[-1] if tail else ""),
        "seconds": round(time.time() - started, 1),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--sample", type=int, default=0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--only", type=int, nargs="*")
    parser.add_argument("--tests", nargs="*", default=DEFAULT_TESTS)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--out", default="-")
    args = parser.parse_args()

    every = mutants(original_source())
    print(f"{len(every)} mutants of the generated helpers", file=sys.stderr)
    if args.list:
        for index, lineno, what, line, _ in every:
            print(f"{index:5} line {lineno:5} {what:28} {line[:80]}")
        return 0
    chosen = every
    if args.only:
        chosen = [m for m in every if m[0] in set(args.only)]
    elif args.sample and args.sample < len(every):
        chosen = sorted(random.Random(args.seed).sample(every, args.sample))
        print(f"sampled {len(chosen)} (seed {args.seed})", file=sys.stderr)
    out = sys.stdout if args.out == "-" else open(args.out, "a")
    survived = 0
    with ThreadPoolExecutor(args.jobs) as pool:
        results = pool.map(
            lambda m: run_one(m, args.tests, args.timeout, sys.executable), chosen
        )
        for n, result in enumerate(results, 1):
            survived += not result["killed"]
            out.write(json.dumps(result) + "\n")
            out.flush()
            print(
                f"{n}/{len(chosen)} {'killed ' if result['killed'] else 'SURVIVED'}"
                f" #{result['index']} line {result['line']} {result['what']}",
                file=sys.stderr,
            )
    print(f"{len(chosen)} run, {survived} survived", file=sys.stderr)
    return 1 if survived else 0


# -- the pytest plugin (-p mutate_loop_helpers) ------------------------------


def pytest_configure(config):
    path = os.environ.get(ENV_VAR)
    if not path:
        raise RuntimeError(f"-p mutate_loop_helpers needs {ENV_VAR}")
    from clustrix import parallelize

    parallelize._HELPERS_SOURCE = Path(path).read_text()
    parallelize._helper_statements.cache_clear()


if __name__ == "__main__":
    sys.exit(main())
