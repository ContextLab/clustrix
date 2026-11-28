"""Hand-written stand-ins in the test suite are caught, not just mocks.

``tests/unit/test_no_mocks_in_shipped_code.py`` keeps test machinery out of
``clustrix/``, and the mocking policy in CLAUDE.md bans ``unittest.mock``
from the tests. Neither caught what the tests had grown instead: a
``FakeShell`` assigned over ``ConnectionManager.execute_remote_command``, a
``FakeConnection`` put in place of a ``ClusterExecutor``'s connection
manager, a ``SimpleNamespace(run_job=...)`` in place of the HuggingFace API.
Each made a test pass against a canned answer, which is what a mock does
under another name.

This scans every Python file under ``tests/`` with ``ast`` -- not text, so a
name in a string or a comment does not count -- for three shapes:

* a class whose name starts with ``Fake``, ``Mock``, ``Stub`` or ``Dummy``;
* any use of ``SimpleNamespace``, the usual material for an ad-hoc object
  that answers whatever attribute a test needs;
* an assignment over an attribute named like a method of a class in
  ``clustrix/`` (``mgr.execute_remote_command = shell``), the usual way of
  replacing one method on a real object.

Use a real object instead: ``tests/ssh_server.py`` for SSH, a real
subprocess, real files. What it does not catch: ``monkeypatch.setattr`` with
a replacement function (used for ``builtins.input`` and the like), and a
stand-in by any other name.
"""

import ast
import pathlib
import textwrap

import pytest

TESTS_ROOT = pathlib.Path(__file__).resolve().parents[1]

STAND_IN_CLASS_PREFIXES = ("Fake", "Mock", "Stub", "Dummy")


def _is_property(function: ast.AST) -> bool:
    for decorator in getattr(function, "decorator_list", []):
        if isinstance(decorator, ast.Name) and decorator.id == "property":
            return True
        if isinstance(decorator, ast.Attribute) and decorator.attr in (
            "setter",
            "getter",
            "deleter",
        ):
            return True
    return False


def _clustrix_method_names():
    """Every method name defined on a class in the shipped package.

    Properties are left out, anywhere they appear: assigning one goes through
    its setter, which is the real object's own code.
    """
    methods, properties = set(), set()
    for path in (TESTS_ROOT.parent / "clustrix").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if _is_property(item):
                    properties.add(item.name)
                elif not item.name.startswith("__"):
                    methods.add(item.name)
    return frozenset(methods - properties)


CLUSTRIX_METHODS = _clustrix_method_names()


def _replaces_a_clustrix_method(node: ast.AST) -> bool:
    """``obj.execute_remote_command = ...`` on anything but ``self``."""
    return isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Attribute)
        and target.attr in CLUSTRIX_METHODS
        and not (isinstance(target.value, ast.Name) and target.value.id == "self")
        for target in node.targets
    )


def _stand_ins(tree: ast.AST):
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name.startswith(
            STAND_IN_CLASS_PREFIXES
        ):
            found.append((node.lineno, f"class {node.name}"))
        elif isinstance(node, ast.Name) and node.id == "SimpleNamespace":
            found.append((node.lineno, "SimpleNamespace"))
        elif isinstance(node, ast.Attribute) and node.attr == "SimpleNamespace":
            found.append((node.lineno, "SimpleNamespace"))
        elif isinstance(node, (ast.ImportFrom, ast.Import)) and any(
            alias.name == "SimpleNamespace" for alias in node.names
        ):
            found.append((node.lineno, "import of SimpleNamespace"))
        elif _replaces_a_clustrix_method(node):
            found.append((node.lineno, "a clustrix method replaced by assignment"))
    return found


def _test_files():
    return sorted(
        path
        for path in TESTS_ROOT.rglob("*.py")
        if "__pycache__" not in path.parts and path.resolve() != pathlib.Path(__file__)
    )


def test_the_scan_reads_the_suite():
    files = _test_files()
    names = {path.name for path in files}
    # If the walk silently found nothing, every assertion below would pass.
    assert len(files) > 100, len(files)
    assert {"ssh_server.py", "conftest.py", "test_hf_jobs.py"} <= names


def test_no_hand_written_stand_ins_in_the_tests():
    offenders = []
    for path in _test_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for line, what in _stand_ins(tree):
            offenders.append(f"{path.relative_to(TESTS_ROOT.parent)}:{line}: {what}")
    assert not offenders, (
        "Stand-ins for real objects in the tests -- use a real one "
        "(tests/ssh_server.py, a subprocess, real files):\n" + "\n".join(offenders)
    )


CAUGHT = {
    "fake class": """
        class FakeShell:
            def __call__(self, command):
                return "/home/alice", ""
    """,
    "mock-named class": "class MockClient:\n    pass\n",
    "stub class": "class StubApi(object):\n    pass\n",
    "SimpleNamespace import": "from types import SimpleNamespace\n",
    "SimpleNamespace through the module": """
        import types
        api = types.SimpleNamespace(run_job=print)
    """,
    "method replaced with a lambda": """
        manager.execute_remote_command = lambda command: ("/home/alice", "")
    """,
    "method replaced with a local object": """
        shell = Recorder()
        mgr.execute_remote_command = shell
    """,
}


@pytest.mark.parametrize("name", sorted(CAUGHT))
def test_each_shape_is_caught(name):
    tree = ast.parse(textwrap.dedent(CAUGHT[name]))
    assert _stand_ins(tree), f"{name} was not caught"


INNOCENT = {
    "a fixture named fake_site holding real files": """
        def fake_site(tmp_path):
            return tmp_path / "site"
    """,
    "a class that merely contains the word": "class TestFakeHostsAreRefused:\n    pass\n",
    "the word in a string": 'reason = "SimpleNamespace stand-ins are banned"\n',
    "a lambda bound to a plain name": "key = lambda item: item[1]\n",
    "a function put on a module the test builds": """
        library = types.ModuleType("only_on_the_cluster")
        library.double = lambda x: 2 * x
    """,
    "an ordinary attribute set on a real object": "config.cluster_port = 22\n",
}


@pytest.mark.parametrize("name", sorted(INNOCENT))
def test_legitimate_code_is_left_alone(name):
    tree = ast.parse(textwrap.dedent(INNOCENT[name]))
    assert _stand_ins(tree) == []
