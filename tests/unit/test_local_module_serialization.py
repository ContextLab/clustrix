"""A function that reaches into the user's own project must take it along.

dill and cloudpickle both store an importable object by *reference* -- "import
mypkg.mathutils, then get triple". That is right for numpy, which the worker
also has, and wrong for the user's own modules, which exist on no machine but
theirs. Every such function used to fail remotely with
`ModuleNotFoundError: No module named 'mypkg'`.

These tests deserialize in a subprocess whose sys.path cannot reach the
package, which is the only way to tell an embedded module from an imported one.
"""

import pathlib
import subprocess
import sys
import textwrap
import types

import pytest

from clustrix.utils import (
    _dumps_by_value,
    _is_local_module,
    _referenced_local_modules,
    serialize_function,
)

LOCAL_PROJECT = pathlib.Path(__file__).parent / "localproject"
sys.path.insert(0, str(LOCAL_PROJECT))

from mypkg.mathutils import SCALE, Widget, triple  # noqa: E402


def uses_local_function(x):
    return triple(x) + SCALE


def uses_local_class(n):
    return Widget(n).value()


def takes_local_instance(widget):
    return widget.value() * 2


def _round_trip(func, args):
    """Deserialize and call in an interpreter that cannot import the package."""
    data = serialize_function(func, args, {})
    program = textwrap.dedent("""
        import sys, base64
        import cloudpickle, dill

        def load(raw):
            try:
                return cloudpickle.loads(raw)
            except Exception:
                return dill.loads(raw)

        func = load(base64.b64decode(sys.argv[1]))
        args = load(base64.b64decode(sys.argv[2]))
        print(repr(func(*args)))
        """)
    import base64

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            base64.b64encode(data["function"]).decode(),
            base64.b64encode(data["args"]).decode(),
        ],
        capture_output=True,
        text=True,
        cwd="/",  # so the package is not importable via the working directory
        env={"PATH": "/usr/bin:/bin", "HOME": "/tmp"},
    )
    if result.returncode != 0:
        pytest.fail(f"remote-side execution failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


class TestLocalModulesTravel:
    def test_function_from_a_sibling_module(self):
        assert _round_trip(uses_local_function, (4,)) == repr(uses_local_function(4))

    def test_class_from_a_sibling_module(self):
        assert _round_trip(uses_local_class, (3,)) == repr(uses_local_class(3))

    def test_instance_passed_as_an_argument(self):
        widget = Widget(2)
        assert _round_trip(takes_local_instance, (widget,)) == repr(
            takes_local_instance(widget)
        )


class TestWhatCountsAsLocal:
    def test_a_project_module_is_local(self):
        import mypkg.mathutils

        assert _is_local_module(mypkg.mathutils)

    @pytest.mark.parametrize("name", ["json", "pathlib", "subprocess"])
    def test_the_standard_library_is_not_local(self, name):
        assert not _is_local_module(__import__(name))

    def test_an_installed_package_is_not_local(self):
        """The worker mirrors the local environment, so installs are already there."""
        import cloudpickle

        assert not _is_local_module(cloudpickle)

    def test_clustrix_itself_is_never_embedded(self):
        """A checkout of clustrix in every payload would be pure weight."""
        import clustrix.utils

        assert not _is_local_module(clustrix.utils)

    def test_detection_finds_the_module_and_its_parent(self):
        found = {m.__name__ for m in _referenced_local_modules(uses_local_function)}
        assert {"mypkg", "mypkg.mathutils"} <= found

    def test_detection_reaches_instances_inside_containers(self):
        """Arguments arrive wrapped in the args tuple, one container deep."""
        found = {m.__name__ for m in _referenced_local_modules((Widget(1),))}
        assert "mypkg.mathutils" in found


class TestFailuresAreLoudNotSilent:
    """The worst outcome is a payload that looks fine and fails on the cluster."""

    def test_an_unembeddable_module_raises_here_not_there(self, tmp_path, monkeypatch):
        """Some objects cannot be embedded at all, and that must be said now.

        A function that takes a module-level lock cannot be serialized by
        value. The attempt raised, and the code fell through to a dill payload
        that referenced the module by name -- so the user saw
        ModuleNotFoundError minutes later, on the cluster, naming a module
        sitting on their own disk. It must fail here, with the real reason.

        (A lock the function does not touch is fine: cloudpickle embeds only
        what is actually referenced.)

        The message has to name the object that actually failed and where it
        is. `LOCK` here is bound in the enclosing scope, so it reaches
        `guarded` through a closure cell; the message must say so rather than
        blame module level and advise moving it into a function, which is
        where it already is.
        """
        package = tmp_path / "lockpkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "util.py").write_text("import threading\nLOCK = threading.Lock()\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        # A module of this name imported by an earlier session in this process
        # (pytest.main run twice, as mutmut does) is from a directory since
        # deleted: its source cannot be read. Import this one.
        for name in ("lockpkg", "lockpkg.util"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        from lockpkg.util import LOCK

        def guarded(x):
            with LOCK:
                return x * 2

        with pytest.raises(RuntimeError) as excinfo:
            serialize_function(guarded, (1,), {})

        message = str(excinfo.value)
        assert "closure variable 'LOCK'" in message, message
        assert "guarded()" in message, message
        assert "_thread.lock" in message, message

    def test_an_unreferenced_unpicklable_object_is_not_a_problem(
        self, tmp_path, monkeypatch
    ):
        """Embedding is per-object, so a bystander lock must not block a job."""
        package = tmp_path / "okpkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "util.py").write_text(
            "import threading\nLOCK = threading.Lock()\n\ndef helper(x):\n    return x + 1\n"
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        # A module of this name imported by an earlier session in this process
        # (pytest.main run twice, as mutmut does) is from a directory since
        # deleted: its source cannot be read. Import this one.
        for name in ("okpkg", "okpkg.util"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        from okpkg.util import helper

        def uses_helper(x):
            return helper(x)

        assert serialize_function(uses_helper, (1,), {})["function"]


class TestTheWalkIsBounded:
    """This runs on every submission, so it must not be pathological."""

    def test_a_million_element_argument_is_cheap(self):
        """Scalars cannot reference a module, so they are never enqueued.

        Compared with a plain Python loop doing one ``isinstance`` per
        element, timed on the same machine at the same moment: the walk must
        not cost more than twice that. Measured at about a third of it; a
        walk that enqueued each scalar does Python-level work per element
        and cannot come in under it.
        """
        import statistics
        import time

        payload = list(range(1_000_000))

        def timed(function):
            runs = []
            for _ in range(3):
                start = time.perf_counter()
                function()
                runs.append(time.perf_counter() - start)
            return statistics.median(runs)

        def one_check_per_element():
            for item in payload:
                isinstance(item, (list, dict))

        walk = timed(lambda: _referenced_local_modules((payload,)))
        baseline = timed(one_check_per_element)
        assert walk < 2 * baseline, f"walk {walk:.3f}s, baseline {baseline:.3f}s"

    def test_a_self_referential_argument_terminates(self):
        cycle: list = []
        cycle.append(cycle)
        assert _referenced_local_modules((cycle,)) == []

    def test_mutually_referencing_containers_terminate(self):
        left: dict = {}
        right = {"left": left}
        left["right"] = right
        assert _referenced_local_modules((left,)) == []


class TestRegistryHygiene:
    """cloudpickle's by-value registry is process-global state."""

    def test_the_registry_is_left_as_it_was_found(self):
        import cloudpickle

        before = set(cloudpickle.list_registry_pickle_by_value())
        serialize_function(uses_local_function, (4,), {})
        assert set(cloudpickle.list_registry_pickle_by_value()) == before

    def test_a_users_own_registration_survives(self):
        """Unregistering the user's module would change how their code pickles."""
        import cloudpickle

        import mypkg.mathutils

        cloudpickle.register_pickle_by_value(mypkg.mathutils)
        try:
            serialize_function(uses_local_function, (4,), {})
            registry = {
                getattr(m, "__name__", m)
                for m in cloudpickle.list_registry_pickle_by_value()
            }
            assert "mypkg.mathutils" in registry
        finally:
            cloudpickle.unregister_pickle_by_value(mypkg.mathutils)

    def test_concurrent_serialization_keeps_modules_embedded(self):
        """Two threads racing the registry used to hand one of them a
        by-reference payload that failed remotely."""
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            sizes = [
                len(f.result()["function"])
                for f in [
                    pool.submit(serialize_function, uses_local_function, (4,), {})
                    for _ in range(5)
                ]
            ]
        # An embedded module is several hundred bytes; a bare reference is ~300.
        assert min(sizes) == max(sizes), f"payload sizes diverged: {sizes}"
        assert min(sizes) > 500, f"payload dropped to by-reference: {sizes}"


# -- a module whose attribute lookup runs code ----------------------------
#
# ``torch.classes.<anything>`` is a ModuleType whose ``__getattr__`` raises
# RuntimeError for any name it was not registered with, ``__file__``
# included. Once one sat in a namespace the walk reached, every job that
# walk ran for failed (24 tests in one full run, in whatever order put one
# there first). A module's ``__file__`` is read from its ``__dict__``,
# which runs none of its code.


class RaisesOnEveryAttribute(types.ModuleType):
    looked_up: list = []

    def __getattr__(self, name):
        type(self).looked_up.append(name)
        raise RuntimeError(f"no attribute {name} here")


def test_a_module_whose_getattr_raises_is_not_local_and_runs_no_code():
    module = RaisesOnEveryAttribute("raises_on_every_attribute")
    RaisesOnEveryAttribute.looked_up.clear()

    assert _is_local_module(module) is False
    assert RaisesOnEveryAttribute.looked_up == []


def test_a_function_whose_globals_hold_such_a_module_still_serializes():
    import dill

    namespace = {"odd": RaisesOnEveryAttribute("odd_namespace")}
    exec("def made_here(x):\n    return x + 1\n", namespace)
    RaisesOnEveryAttribute.looked_up.clear()

    payload = _dumps_by_value(namespace["made_here"])

    assert dill.loads(payload)(41) == 42
    print(RaisesOnEveryAttribute.looked_up)


def test_a_torch_class_namespace_in_reach_still_serializes():
    torch = pytest.importorskip("torch")
    import dill

    namespace = {"make": torch.classes.make}
    exec("def made_here(x):\n    return x + 1\n", namespace)

    assert _is_local_module(torch.classes.make) is False
    assert dill.loads(_dumps_by_value(namespace["made_here"]))(41) == 42


# -- a class or an instance whose attribute lookup raises -------------------
#
# Finding what a payload needs reads a class's ``__module__``, an instance's
# ``__dict__`` and its slots. Each read through ``getattr`` runs the
# metaclass's or the class's own code; an error other than AttributeError
# from it stopped the job from being sent at all. Each is read from where
# Python keeps it, so nothing of the user's runs.


class MetaRaisingOnModule(type):
    def __getattribute__(cls, name):
        if name == "__module__":
            raise RuntimeError("no __module__ through the metaclass")
        return super().__getattribute__(name)


class MadeByMetaRaisingOnModule(metaclass=MetaRaisingOnModule):
    def __init__(self):
        self.widget = Widget(2)


class RaisesOnEveryLookup:
    def __init__(self):
        self.widget = Widget(3)

    def __getattribute__(self, name):
        raise RuntimeError(f"no {name} through __getattribute__")


class HoldsASlot:
    __slots__ = ("held", "__private")

    def __init__(self, held):
        self.held = held
        self.__private = Widget(5)


class ASlotBehindAProperty(HoldsASlot):
    __slots__ = ()

    def __init__(self, held):
        # The property hides the slot from ``self.held = ...``; set it
        # through the slot's own descriptor.
        vars(HoldsASlot)["held"].__set__(self, held)

    @property
    def held(self):
        raise RuntimeError("held is not to be read")


def _reached_as_an_argument(value):
    # Arguments arrive as the args tuple; instances are followed from there.
    return {m.__name__ for m in _referenced_local_modules((value,))}


@pytest.mark.parametrize(
    "make",
    [
        MadeByMetaRaisingOnModule,
        RaisesOnEveryLookup,
        lambda: ASlotBehindAProperty(Widget(4)),
    ],
    ids=["metaclass-module", "instance-getattribute", "slot-behind-property"],
)
def test_what_an_object_holds_is_found_without_running_its_lookups(make):
    """Each holds a ``Widget`` from the local ``mypkg.mathutils``, which the
    payload needs; finding it must neither raise nor miss it."""
    assert "mypkg.mathutils" in _reached_as_an_argument(make())


def test_a_private_slot_is_read_by_its_mangled_name():
    """``__private`` is stored as ``_HoldsASlot__private``: reading the slot
    by the name written in ``__slots__`` found nothing."""
    from clustrix.utils import _attribute_values

    values = _attribute_values(HoldsASlot(1))

    assert 1 in values
    assert any(isinstance(v, Widget) and v.n == 5 for v in values), values
