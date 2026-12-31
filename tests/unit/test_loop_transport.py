"""What a divided loop may collect (invariant T, ``clustrix/AGENTS.md``).

``uncertified`` looks at a piece's log and names what might not come back
from another process as what it is there: a type not on its list, a value its
pickle does not keep whole, or an object something besides the log holds. One
test for each entry of the list, and one for each way off it. They run the
generated helper itself, on real objects.
"""

import collections
import dataclasses
import datetime
import decimal
import enum
import functools
import pathlib
import random
import re
import sys

import pytest

from clustrix import parallelize

HELPERS = {}
exec(compile(parallelize._HELPERS_SOURCE, "<helpers>", "exec"), HELPERS)  # nosec B102

#: References are counted only where a count means one thing (see
#: ``uncertified``); elsewhere anything that is not a plain value is refused.
COUNTED = sys.version_info < (3, 14)


def doubts(make, known=(), classes=()):
    """What is said of a log holding only what ``make`` returns."""
    log = [(0, make()), (0, make())]
    handed = {id(obj): (number, obj) for number, obj in enumerate(known)}
    found = HELPERS[f"{parallelize._P}uncertified"](
        log, handed, frozenset(map(id, classes))
    )
    print(found)
    return found


class Plain:
    def __init__(self):
        self.rows = [1.5, "a"]
        self.inner = {"k": [2]}


class Slotted:
    __slots__ = ("a", "b")

    def __init__(self):
        self.a = [1]


@dataclasses.dataclass
class Record:
    name: str
    values: list


class Kept:
    """A pickle of its own that keeps everything."""

    def __init__(self):
        self.a = [1, float("nan")]

    def __getstate__(self):
        return dict(self.__dict__, version=1)

    def __setstate__(self, state):
        state.pop("version")
        self.__dict__.update(state)


class Lossy(Kept):
    def __getstate__(self):
        return {"a": None, "version": 1}


class Renumbering(dict):
    def __setitem__(self, key, value):
        super().__setitem__(key, (key, value))


class Tags(list):
    pass


class Colour(enum.Enum):
    RED = [1]


Point = collections.namedtuple("Point", "x y")


def node():
    parent, child = Plain(), Plain()
    parent.child, child.parent = child, parent
    return parent


def shared_inside():
    row = [1]
    return [row, row, {"again": row}]


LISTED = {
    "int": lambda: 10**30,
    "nan": lambda: float("nan"),
    "str": lambda: "a" * 50,
    "none": lambda: None,
    "range": lambda: range(5),
    "slice": lambda: slice(1, 5),
    "tuple of values": lambda: (1, ("a", 2.0)),
    "tuple": lambda: (1, [2]),
    "list": lambda: [1, [2, {}]],
    "dict": lambda: {"a": [1], (1, 2): {}},
    "set": lambda: {1, (2, 3)},
    "frozenset": lambda: frozenset({1, 2}),
    "deque": lambda: collections.deque([[1], 2], maxlen=4),
    "OrderedDict": lambda: collections.OrderedDict(a=[1], b=2),
    "OrderedDict with object keys": lambda: collections.OrderedDict({Plain(): 1}),
    "Counter": lambda: collections.Counter("aab"),
    "defaultdict": lambda: collections.defaultdict(list, a=[1]),
    "date": lambda: datetime.datetime(2026, 12, 31, tzinfo=datetime.timezone.utc),
    "Decimal": lambda: decimal.Decimal("1.50"),
    "pattern": lambda: re.compile("a+"),
    "class": lambda: collections.OrderedDict,
    "function": lambda: re.compile,
    "builtin function": lambda: len,
    "enum member": lambda: Colour.RED,
    "namedtuple": lambda: Point(1, [2]),
    "instance": Plain,
    "slots": Slotted,
    "dataclass": lambda: Record("a", [1]),
    "instances that hold each other": node,
    "sharing inside the log": shared_inside,
    "a pickle of its own that keeps all": Kept,
    "a list subclass": lambda: Tags([1, [2]]),
    "random.Random": lambda: random.Random(3),
    "path": lambda: pathlib.Path("a") / "b",
    "partial": lambda: functools.partial(int, base=2),
}


@pytest.mark.skipif(not COUNTED, reason="references are not counted here")
@pytest.mark.parametrize("name", LISTED)
def test_a_listed_value_held_only_by_the_log_is_certified(name):
    assert doubts(LISTED[name]) == []


NUMPY = {
    "scalar": "np.float32(1.5)",
    "array": "np.arange(4.0)",
    "a view of an array nothing else holds": "np.arange(8.0).reshape(2, 4)[1]",
    "object array": "np.array([[1], 'a', None], dtype=object)",
    "structured array": "np.zeros(2, dtype=[('a', 'i4'), ('b', 'f8')])",
    "strings": "np.array(['a', 'bc'])",
    "dtype": "np.dtype('float32')",
    "ufunc result in a dict": "{'mean': np.arange(4.0).mean(), 'z': np.ones(3) * 2}",
    "Generator": "np.random.default_rng(1)",
    "RandomState": "np.random.RandomState(1)",
}


@pytest.mark.skipif(not COUNTED, reason="references are not counted here")
@pytest.mark.parametrize("name", NUMPY)
def test_a_numpy_value_held_only_by_the_log_is_certified(name):
    np = pytest.importorskip("numpy")
    assert doubts(lambda: eval(NUMPY[name], {"np": np})) == []  # nosec B307


TORCH = {
    "tensor": "torch.arange(4.0)",
    "leaf that wants a gradient": "torch.ones(2, requires_grad=True)",
    "detached": "(torch.ones(2, requires_grad=True) * 2).detach()",
    "as an array": "(torch.ones(2, requires_grad=True) * 2).detach().numpy()",
    "module": "torch.nn.Linear(2, 1)",
    "state dict of clones": "{k: v.clone() for k, v in "
    "torch.nn.Linear(2, 1).state_dict().items()}",
}


@pytest.mark.skipif(not COUNTED, reason="references are not counted here")
@pytest.mark.parametrize("name", TORCH)
def test_a_torch_value_held_only_by_the_log_is_certified(name):
    torch = pytest.importorskip("torch")
    assert doubts(lambda: eval(TORCH[name], {"torch": torch})) == []  # nosec B307


PANDAS = {
    "frame": "pd.DataFrame({'a': [1.0, 2.0], 'b': ['x', 'y']})",
    "frame of a group": "next(iter(pd.DataFrame({'a': [1, 1, 2], 'b': [1.0, 2, 3]})"
    ".groupby('a')))[1]",
    "series": "pd.Series([1, 2], name='s')",
    "index": "pd.Index(['a', 'b'])",
    "timestamp": "pd.Timestamp('2026-12-31')",
    "categorical": "pd.Series(['a', 'b'], dtype='category')",
    "with attrs": "pd.DataFrame({'a': [1]}).assign(b=2)",
}


@pytest.mark.skipif(not COUNTED, reason="references are not counted here")
@pytest.mark.parametrize("name", PANDAS)
def test_a_pandas_value_held_only_by_the_log_is_certified(name):
    pd = pytest.importorskip("pandas")
    assert doubts(lambda: eval(PANDAS[name], {"pd": pd})) == []  # nosec B307


@pytest.mark.skipif(not COUNTED, reason="references are not counted here")
def test_a_scipy_result_is_certified():
    """Its class says ``__setattr__ = dict.__setitem__``: still not written in C."""
    optimize = pytest.importorskip("scipy.optimize")
    assert doubts(lambda: optimize.root_scalar(lambda v: v - 1, bracket=[0, 9])) == []


@pytest.mark.skipif(not COUNTED, reason="references are not counted here")
def test_a_fitted_forest_is_certified():
    ensemble = pytest.importorskip("sklearn.ensemble")
    np = pytest.importorskip("numpy")

    def fit():
        rng = np.random.default_rng(0)
        x = rng.random((30, 3))
        forest = ensemble.RandomForestClassifier(n_estimators=3, random_state=0)
        return forest.fit(x, x[:, 0] > 0.5)

    assert doubts(fit) == []


HELD = {"config": [1]}


@functools.lru_cache(None)
def cached():
    return [1]


def test_an_object_something_else_holds_is_refused():
    assert doubts(lambda: HELD["config"])
    assert doubts(cached)
    assert doubts(lambda: {"inside": [cached()]})


def test_an_object_the_loop_was_handed_is_its_path():
    held = HELD["config"]
    assert doubts(lambda: held, known=[held]) == []
    assert doubts(lambda: [held], known=[held]) == [] or not COUNTED


UNLISTED = {
    "a pickle that drops state": Lossy,
    "a dict whose own method rebuilds it differently": lambda: Renumbering(a=1),
    "exception": lambda: ValueError("a"),
    "memoryview": lambda: memoryview(b"abc"),
    "dict view": lambda: {"a": 1}.keys(),
    "iterator": lambda: iter([1]),
    "bytearray export": lambda: memoryview(bytearray(3)),
    "bound method": lambda: [].append,
    "a function of its own": lambda: (lambda: 1),
    "object()": object,
    "a class of its own": lambda: type("Made", (), {}),
    "an instance of a class of its own": lambda: type("Made", (), {})(),
}


@pytest.mark.parametrize("name", UNLISTED)
def test_what_is_not_on_the_list_is_refused(name):
    assert doubts(UNLISTED[name])


def test_a_class_sent_by_value_is_the_caller_s_own():
    """cloudpickle knows it by its number, and gives the caller's back."""
    made = type("Made", (), {})
    assert doubts(made, classes=[made]) == [] or not COUNTED


def test_arrays_a_copy_would_not_equal_are_refused():
    np = pytest.importorskip("numpy")

    class Unit(np.ndarray):
        pass

    whole = np.arange(8.0)
    frozen = lambda: np.broadcast_to(np.arange(3.0), (2, 3))  # noqa: E731
    assert doubts(frozen)
    assert doubts(lambda: np.arange(3.0).view(Unit))
    assert doubts(lambda: whole[:2])
    assert doubts(lambda: whole[:2], known=[whole])
    assert doubts(lambda: np.frombuffer(b"\0" * 16))


def test_tensors_a_copy_would_not_equal_are_refused():
    torch = pytest.importorskip("torch")
    whole = torch.arange(8.0)

    def graph():
        return (torch.ones(2, requires_grad=True) * 2).sum()

    def with_gradient():
        weight = torch.ones(2, requires_grad=True)
        (weight * 2).sum().backward()
        return weight

    def pair():
        tensor = torch.arange(4.0)
        return tensor, tensor[1:3]

    assert doubts(graph)
    assert doubts(with_gradient)
    assert doubts(pair)
    for view in (lambda: whole[:2], whole.detach, whole.numpy):
        assert doubts(view)


def test_a_frame_s_plain_attribute_is_refused():
    pd = pytest.importorskip("pandas")

    def labelled():
        frame = pd.DataFrame({"a": [1]})
        frame.__dict__["mine"] = 1
        return frame

    assert doubts(labelled)
    assert doubts(lambda: pd.Series([[1], [2]], dtype=object))


def test_a_frame_over_memory_something_else_holds():
    """Before pandas 3 a write to one shows in the other."""
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")
    whole = np.arange(4.0).reshape(2, 2)
    written_through = int(pd.__version__.split(".")[0]) < 3
    assert bool(doubts(lambda: pd.DataFrame(whole, copy=False))) == written_through


def test_garbage_that_still_refers_to_a_value_does_not_refuse_it():
    if not COUNTED:
        pytest.skip("references are not counted here")

    def made():
        value, ring = [1], []
        ring.extend([ring, value])
        return value

    assert doubts(made) == []


def test_an_object_that_raises_when_examined_is_refused_not_raised():
    class Raises:
        def __reduce__(self):
            raise RuntimeError("no")

    assert doubts(Raises, classes=[Raises])


def divided(name, source):
    """The loop run both ways, in two interpreters, and what differs."""
    from tests.property.differential import run_cases
    from tests.property.loop_corpus import Loop, as_case

    found = run_cases([as_case(Loop(name, source, True, "-"))], shards=1)[0]
    print("direct: ", found.direct)
    print("divided:", found.divided)
    print("said:   ", found.said)
    return found


def test_frames_made_from_a_group_come_back():
    """Unpickling a pandas 2 frame copies ``DataFrame._metadata``, the class's,
    into its ``__dict__``; a piece then named a path the caller's frame did not
    have, and the loop raised LookupError (Python 3.10, which has no pandas 3)."""
    pytest.importorskip("pandas")
    found = divided(
        "group_frames",
        """
import pandas as pd

def f(df):
    parts = {}
    for name, part in df.groupby("g"):
        parts[name] = part.assign(z=part["v"] - part["v"].mean())
    return {k: p.to_dict("list") for k, p in parts.items()}

ARGS = lambda: (pd.DataFrame({"g": list("aabbcc"), "v": [0.0, 1, 2, 3, 4, 5]}),)
observe = lambda: None
""",
    )
    assert not found.fell_back
    assert not found.differs


def test_a_namespace_is_collected_by_a_divided_loop():
    found = divided(
        "namespaces",
        """
from types import SimpleNamespace

def f(xs):
    out = []
    for x in xs:
        out.append(SimpleNamespace(x=x, rows=[x]))
    return out

ARGS = lambda: ([1, 2, 3, 4],)
observe = lambda: None
""",
    )
    assert not found.fell_back
    assert not found.differs


def test_a_class_of_a_builtin_module_is_the_library_s():
    """``io.StringIO`` is ``_io``'s, which has no file: it was taken for one of
    the project's put in its place, and the loop ran in order."""
    found = divided(
        "builtin_class",
        """
import io

def f(xs):
    out = []
    for x in xs:
        out.append(io.StringIO(f"{x},{x}").read().split(","))
    return out

ARGS = lambda: ([1, 2, 3, 4],)
observe = lambda: None
""",
    )
    assert not found.fell_back
    assert not found.differs


@pytest.mark.parametrize("divides", [True])
def test_code_after_the_loop_reads_the_globals_of_that_moment(divides):
    """What follows the loop ran on a copy of the module's globals and of the
    closure's variables taken before it, so it missed what a helper had set."""
    kept = "x" if divides else "lambda x=x: x"
    found = divided(
        "globals_after",
        f"""
K = 1

def bump():
    global K, LATE
    K += 1
    LATE = "made by the call"

def outer():
    count = 0
    def add():
        nonlocal count
        count += 1
    def f(xs):
        out = []
        for x in xs:
            out.append({kept})
        bump()
        add()
        return len(out), K, LATE, count, (lambda: K)()
    return f

f = outer()
ARGS = lambda: ([1, 2, 3, 4],)
observe = lambda: K
""",
    )
    assert found.fell_back is not divides
    assert not found.differs
