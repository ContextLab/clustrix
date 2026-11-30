"""No clustrix code writes ``os.environ`` from data it read.

The process environment is trusted: ``$HOME`` and ``$CLUSTRIX_CONFIG_DIR``
choose the configuration, so whoever sets them chooses it -- as whoever sets
``PATH`` or ``PYTHONPATH`` already chooses what runs. That is sound only if
clustrix never sets them itself from a file: a ``.env`` copied into
``os.environ`` (``load_dotenv`` did exactly that, #167) would let the file
choose ``HOME`` and with it which configuration is trusted.

This scans ``clustrix/`` for every way of changing the environment --
``os.environ[...] = ``, ``del os.environ[...]``, ``os.environ.update`` /
``setdefault`` / ``pop`` / ``popitem`` / ``clear`` / ``__setitem__`` /
``__delitem__``, ``os.putenv``, ``os.unsetenv``, ``load_dotenv`` -- and
allows exactly one, named with its reason. Text inside string literals (a job
script run on the remote side) is not code here and is not scanned.
"""

import ast
from pathlib import Path
from typing import List, Tuple

PACKAGE = Path(__file__).resolve().parents[2] / "clustrix"

#: (module, function) -> why its write is not from file data.
ALLOWED = {
    ("loop_workers.py", "_adopt"): (
        "a local worker subprocess takes on its parent's environment, sent "
        "over the worker pipe as dict(os.environ) (loop_workers._Batch): the "
        "parent process's own environment, not a file's contents"
    ),
}

MUTATORS = {
    "update",
    "setdefault",
    "pop",
    "popitem",
    "clear",
    "__setitem__",
    "__delitem__",
}


def _is_environ(node: ast.AST) -> bool:
    """``os.environ``, or a bare ``environ`` (``from os import environ``)."""
    if isinstance(node, ast.Attribute):
        return node.attr == "environ"
    return isinstance(node, ast.Name) and node.id == "environ"


def _writes(tree: ast.AST) -> List[Tuple[int, str, ast.AST]]:
    found = []
    for node in ast.walk(tree):
        targets: List[ast.AST] = []
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        elif isinstance(node, ast.Delete):
            targets = node.targets
        for target in targets:
            if isinstance(target, ast.Subscript) and _is_environ(target.value):
                found.append((node.lineno, "environ[...] write", node))
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in MUTATORS
                and _is_environ(func.value)
            ):
                found.append((node.lineno, f"environ.{func.attr}", node))
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else func.id if isinstance(func, ast.Name) else None
            )
            if name in ("putenv", "unsetenv", "load_dotenv"):
                found.append((node.lineno, name, node))
    return found


def _enclosing_functions(tree: ast.AST) -> dict:
    """Each node's innermost enclosing function name."""
    owner = {}

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = (
                child.name
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                else function
            )
            owner[id(child)] = name
            visit(child, name)

    visit(tree, "<module>")
    return owner


def _violations(source: str, module: str) -> List[str]:
    tree = ast.parse(source)
    owner = _enclosing_functions(tree)
    return [
        f"{module}:{line} {what} in {owner.get(id(node))}()"
        for line, what, node in _writes(tree)
        if (module, owner.get(id(node))) not in ALLOWED
    ]


def test_clustrix_never_changes_the_process_environment():
    problems = []
    seen = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        module = str(path.relative_to(PACKAGE))
        source = path.read_text(encoding="utf-8")
        problems += _violations(source, module)
        tree = ast.parse(source)
        owner = _enclosing_functions(tree)
        seen |= {(module, owner.get(id(node))) for _, _, node in _writes(tree)}
    print("\n".join(problems) or "no writes outside the allowed list")
    assert problems == []
    # The allowance is for a write that exists; a stale one would hide a
    # new write that reused its name.
    assert set(ALLOWED) <= seen, set(ALLOWED) - seen


def test_the_scan_sees_every_way_of_writing_the_environment():
    planted = """
import os
from os import environ
from dotenv import load_dotenv
def a(v): os.environ["HOME"] = v
def b(): del os.environ["HOME"]
def c(d): os.environ.update(d)
def d(v): os.environ.setdefault("HOME", v)
def e(): os.environ.pop("HOME")
def f(v): os.putenv("HOME", v)
def g(): os.unsetenv("HOME")
def h(p): load_dotenv(p)
def i(v): environ["CLUSTRIX_CONFIG_DIR"] = v
def j(v): os.environ.__setitem__("HOME", v)
def k(): os.environ.clear()
def l(v): os.environ["PATH"] += v
def fine(): return os.environ.get("HOME"), dict(os.environ)
def remote(): return "os.environ.pop('CLUSTRIX_HMAC_KEY')"
"""
    found = _violations(planted, "planted.py")
    print("\n".join(found))
    assert sorted(f.rsplit(" in ", 1)[1] for f in found) == sorted(
        f"{name}()" for name in "abcdefghijkl"
    )
