#!/usr/bin/env python
"""Mutation testing of loop division.

One change at a time is made to a copy of ``clustrix/parallelize.py`` or
``clustrix/loop_piece.py``:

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

Each change is run against the same tests (``--tests``), with ``-x``, in a
copy of the package and the tests with a fresh HOME. A change that no test
fails on survives; each survivor needs a killing test or a written reason
why it changes nothing.

    python scripts/mutate_loops.py --list
    python scripts/mutate_loops.py --sample 200 --seed 1 --jobs 4 --out results.jsonl
    python scripts/mutate_loops.py --only loop_piece:17 parallelize:203
"""

import argparse
import ast
import json
import os
import queue
import random
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULES = ("loop_piece", "parallelize")

DEFAULT_TESTS = [
    "tests/unit/test_parallelize.py",
    "tests/unit/test_divided_loops.py",
    "tests/unit/test_reachable_generators.py",
    "tests/unit/test_findings.py",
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


def source_of(module):
    return (ROOT / "clustrix" / f"{module}.py").read_text(encoding="utf-8")


def mutant(module, index):
    """``(name, line number, description, line, mutated source)`` of one
    change, or None if it changes nothing or does not compile."""
    source = source_of(module)
    tree = ast.parse(source)
    baseline = ast.dump(tree)
    node, (kind, extra) = _sites(tree)[index]
    number = node.lineno
    what = _apply(node, kind, extra)
    if what is None:
        return None
    if kind == "drop":
        _Dropper(node).visit(tree)
    ast.fix_missing_locations(tree)
    if ast.dump(tree) == baseline:
        return None
    text = ast.unparse(tree)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            compile(text, "<mutant>", "exec")
    except SyntaxError:
        return None
    line = source.splitlines()[number - 1].strip()
    return f"{module}:{index}", number, f"{kind}: {what}", line, text


def run_one(change, copies, tests, timeout, python):
    """What the tests say of ``change``, run in one of ``copies``."""
    name, number, what, line, text = change
    module = name.partition(":")[0]
    root = copies.get()
    target = root / "clustrix" / f"{module}.py"
    started = time.time()
    try:
        target.write_text(text, encoding="utf-8")
        with tempfile.TemporaryDirectory() as home:
            environment = dict(os.environ, HOME=home, PYTHONPATH=str(root))
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            command = [python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]
            try:
                done = subprocess.run(
                    [*command, *tests],
                    cwd=root,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                outcome = {0: "survived", 1: "killed"}.get(
                    done.returncode, f"killed (pytest exit {done.returncode})"
                )
                said = [r for r in done.stdout.splitlines() if r.startswith("FAILED")]
            except subprocess.TimeoutExpired:
                outcome, said = "timeout", []
    finally:
        target.write_text(source_of(module), encoding="utf-8")
        copies.put(root)
    return {
        "mutant": name,
        "line": number,
        "change": what,
        "source": line,
        "outcome": outcome,
        "by": said[:1],
        "seconds": round(time.time() - started, 1),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--only", nargs="*", help="MODULE:INDEX ...")
    parser.add_argument("--sample", type=int)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--tests", nargs="*", default=DEFAULT_TESTS)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--out", type=Path)
    options = parser.parse_args()

    names = options.only or [
        f"{module}:{index}"
        for module in MODULES
        for index in range(len(_sites(ast.parse(source_of(module)))))
    ]
    if options.sample:
        names = random.Random(options.seed).sample(names, options.sample)
    split = [name.partition(":") for name in names]
    changes = [mutant(module, int(index)) for module, _, index in split]
    changes = [change for change in changes if change is not None]
    if options.list:
        for name, number, what, line, _ in changes:
            print(f"{name} line {number}  {what}  {line}")
        return 0

    results = []
    with tempfile.TemporaryDirectory() as scratch:
        copies = queue.Queue()
        for number in range(options.jobs):
            root = Path(scratch) / str(number)
            for part in ("clustrix", "tests", "scripts"):
                shutil.copytree(ROOT / part, root / part)
            shutil.copy(ROOT / "pyproject.toml", root)
            copies.put(root)
        with ThreadPoolExecutor(options.jobs) as threads:
            jobs = [
                threads.submit(
                    run_one,
                    change,
                    copies,
                    options.tests,
                    options.timeout,
                    options.python,
                )
                for change in changes
            ]
            for job in jobs:
                results.append(job.result())
                print(json.dumps(results[-1]), flush=True)
                if options.out:
                    with options.out.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(results[-1]) + "\n")
    survived = sum(result["outcome"] == "survived" for result in results)
    print(f"{len(results)} changes, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
