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
  replacing one method on a real object;
* a ``setattr`` call -- ``monkeypatch.setattr`` or the builtin -- whose
  attribute is named like a function, class or method defined in
  ``clustrix/``: ``monkeypatch.setattr("clustrix.x.detect_environment",
  lambda: "unknown")``, ``monkeypatch.setattr(ProfileManager, "__init__",
  ...)``. Setting a value (a constant, ``sys.stdout``, the config singleton)
  is not caught, because no clustrix callable carries its name.

A use that cannot be made real goes in :data:`ALLOWED_SETATTR` with the
reason. Use a real object instead: ``tests/ssh_server.py`` for SSH, a real
subprocess, real files. What it does not catch: a stand-in by any other name,
or a ``setattr`` whose attribute name is not a literal.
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


def _clustrix_callable_names():
    """Every function, class and method name defined in ``clustrix/``.

    Dunders included: ``__init__`` replaced on a clustrix class is the
    constructor replaced. A name some module also assigns a value to at
    module level is left out: ``config._config`` is the configuration
    singleton, a value a test may set, although a method elsewhere shares
    its name.
    """
    names, values = set(), set()
    for path in (TESTS_ROOT.parent / "clustrix").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else []
            if isinstance(node, ast.AnnAssign):
                targets = [node.target]
            values.update(t.id for t in targets if isinstance(t, ast.Name))
    return frozenset(names - values)


CLUSTRIX_CALLABLES = _clustrix_callable_names()

#: ``(file relative to the repository, attribute)`` -> why the replacement
#: is not a stand-in. Every entry must still be found by the scan
#: (``test_every_allowance_is_still_needed``).
ALLOWED_SETATTR = {
    ("tests/test_decorator.py", "ClusterExecutor"): (
        "A subclass of the real ClusterExecutor whose submit_job records "
        "the job and then calls the real submit_job (super()), which really "
        "connects and fails on an unresolvable host: nothing is answered "
        "for clustrix. It is how the test sees the serialized kwargs that "
        "reach the executor."
    ),
    ("tests/unit/test_queue_setting_removed.py", "ClusterExecutor"): (
        "The same recording subclass of the real ClusterExecutor: it "
        "records job_config and calls the real submit_job, which really "
        "fails on an unresolvable host."
    ),
    (
        "tests/real_world/test_hf_jobs_submission_real.py",
        "_new_folder",
    ): (
        "None is what the real one returns for a token that may not make a "
        "bucket, and only the account's owner can make such a token. The job "
        "is a real one on HuggingFace, and its result comes through its log."
    ),
}


def _setattr_target(node: ast.AST):
    """The attribute a ``setattr`` call replaces, when it is a literal."""
    if not isinstance(node, ast.Call) or not node.args:
        return None
    func = node.func
    is_setattr = (isinstance(func, ast.Attribute) and func.attr == "setattr") or (
        isinstance(func, ast.Name) and func.id == "setattr"
    )
    if not is_setattr:
        return None
    first = node.args[0]
    if (
        isinstance(func, ast.Attribute)
        and len(node.args) == 2
        and isinstance(first, ast.Constant)
        and isinstance(first.value, str)
    ):
        # monkeypatch.setattr("package.module.name", value)
        return first.value.rsplit(".", 1)[-1]
    if (
        len(node.args) >= 3
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return node.args[1].value
    return None


def _replaces_a_clustrix_callable(node: ast.AST):
    name = _setattr_target(node)
    return name if name in CLUSTRIX_CALLABLES else None


def _replaces_a_clustrix_method(node: ast.AST) -> bool:
    """``obj.execute_remote_command = ...`` on anything but ``self``."""
    return isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Attribute)
        and target.attr in CLUSTRIX_METHODS
        and not (isinstance(target.value, ast.Name) and target.value.id == "self")
        for target in node.targets
    )


def _stand_ins(tree: ast.AST, path: str = ""):
    found = []
    for node in ast.walk(tree):
        replaced = _replaces_a_clustrix_callable(node)
        if replaced and (path, replaced) not in ALLOWED_SETATTR:
            found.append((node.lineno, f"setattr replacing clustrix's {replaced}"))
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
        relative = path.relative_to(TESTS_ROOT.parent).as_posix()
        for line, what in _stand_ins(tree, relative):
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
    "a clustrix function replaced by dotted path": """
        monkeypatch.setattr("clustrix.auth_fallbacks.detect_environment", f)
    """,
    "a clustrix constructor replaced": """
        monkeypatch.setattr(ProfileManager, "__init__", patched)
    """,
    "a clustrix function replaced on its module": """
        monkeypatch.setattr(utils, "serialize_function", lambda *a: b"")
    """,
    "a clustrix method replaced with the builtin": """
        setattr(manager, "execute_remote_command", shell)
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
    "a module constant lowered": """
        monkeypatch.setattr(auto_stage, "_HASH_LIMIT_BYTES", 4)
    """,
    "a stream replaced": "monkeypatch.setattr(sys, 'stdout', buffer)\n",
    "a computed attribute name": "setattr(config, field_name, value)\n",
}


@pytest.mark.parametrize("name", sorted(INNOCENT))
def test_legitimate_code_is_left_alone(name):
    tree = ast.parse(textwrap.dedent(INNOCENT[name]))
    assert _stand_ins(tree) == []


def test_every_allowance_is_still_needed():
    """An entry whose use has gone would excuse the next one silently."""
    used = set()
    for path in _test_files():
        relative = path.relative_to(TESTS_ROOT.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            replaced = _replaces_a_clustrix_callable(node)
            if replaced:
                used.add((relative, replaced))
    assert set(ALLOWED_SETATTR) <= used, set(ALLOWED_SETATTR) - used
