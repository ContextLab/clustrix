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
import tempfile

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
    env = {f"v{number}": obj for number, obj in enumerate(known)}
    found = HELPERS[f"{parallelize._P}uncertified"](
        log, handed, frozenset(map(id, classes)), env, range(0), {}
    )[0]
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
    "object()": object,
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


def test_an_object_only_a_path_through_code_reaches():
    """A helper's global, a default, a closure cell and a class attribute."""

    def outer():
        cell = [1]

        def helper(default=[2]):  # noqa: B006
            return cell, default, HELD["config"], Plain.shared

        return helper

    Plain.shared = [3]
    helper = outer()
    assert doubts(helper, known=[helper, Plain]) == [] or not COUNTED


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


@pytest.mark.parametrize("divides", [True, False])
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


def carried(make):
    """What ``make()`` lists, collected by a piece, and what the caller makes
    of it. Made here, so that nothing but the log holds it."""
    name = parallelize._P
    log = [(0, thing) for thing in make()]
    found, paths, names = HELPERS[f"{name}uncertified"](
        log, {}, frozenset(), {}, range(0), {}
    )
    print("uncertified:", found)
    if not COUNTED:
        pytest.skip("references are not counted on this Python")
    assert found == []
    blob, used, problem = HELPERS[f"{name}dump"](
        log, {}, {}, range(0), {}, paths, names
    )
    assert (used, problem) == ([], None)
    back = HELPERS[f"{name}load"]([(blob, 0)], {}, range(0))
    return [record[1] for record in log], [record[1] for record in back]


def test_a_nan_is_one_object_wherever_it_was_one():
    def make():
        nan, other = float("nan"), float("nan")
        return [nan, nan, other], (nan, complex("nan"), 1.5)

    _, (row, pair) = carried(make)
    assert row[0] is row[1] and row[0] is pair[0]
    assert row[2] is not row[0]
    assert row[:2] == [row[0]] * 2
    assert pair[1] != pair[1] and pair[2] == 1.5


def test_a_library_s_nan_comes_back_as_the_library_s():
    np = pytest.importorskip("numpy")
    import math

    _, (row,) = carried(lambda: [[np.nan, math.nan, float("nan")]])
    assert row[0] is np.nan and row[1] is math.nan
    assert row[2] is not np.nan and row[2] is not math.nan


def test_a_read_only_array_comes_back_read_only():
    np = pytest.importorskip("numpy")

    def make():
        a = np.arange(6.0).reshape(2, 3).copy()
        a.flags.writeable = False
        return [[a, a]]

    _, (back,) = carried(make)
    assert back[0] is back[1]
    assert not back[0].flags.writeable
    assert back[0].tolist() == [[0.0, 1.0, 2.0], [3.0, 4.0, 5.0]]
    with pytest.raises(ValueError, match="read-only"):
        back[0][0, 0] = 1


def _masks():
    import numpy as np

    data = np.arange(6.0).reshape(2, 3)
    hard = np.ma.masked_greater(data, 3)
    hard.harden_mask()
    filled = np.ma.masked_equal(data.copy(), 2)
    filled.fill_value = -7
    unshared = np.ma.masked_less(data.copy(), 1)
    unshared.unshare_mask()
    fixed = np.ma.masked_less(data.copy(), 1)
    fixed.flags.writeable = False
    return {
        "no mask": np.ma.array(data.copy()),
        "hard": hard,
        "fill value": filled,
        "unshared": unshared,
        "read-only": fixed,
        "integers": np.ma.masked_equal([1, 2, 3], 2),
        "strings": np.ma.masked_equal(np.array(["a", "b"]), "b"),
        "slice": np.ma.masked_greater(data, 3)[1:].copy(),
    }


@pytest.mark.parametrize(
    "which",
    ["no mask", "hard", "fill value", "unshared", "read-only", "integers"]
    + ["strings", "slice"],
)
def test_a_masked_array_comes_back_with_all_its_state(which):
    """Its own pickle gives a full mask for none, and a soft one for a hard."""
    np = pytest.importorskip("numpy")
    (before,), (after,) = carried(lambda: [_masks()[which]])
    assert type(after) is np.ma.MaskedArray
    assert (after.mask is np.ma.nomask) == (before.mask is np.ma.nomask)
    assert np.array_equal(after.mask, before.mask)
    assert np.array_equal(after.data, before.data)
    assert after.dtype == before.dtype
    assert after.fill_value == before.fill_value
    for name in ("_hardmask", "_sharedmask", "_isfield", "_optinfo", "_basedict"):
        assert getattr(after, name) == getattr(before, name), name
    assert sorted(vars(after)) == sorted(vars(before))
    assert after.flags.writeable == before.flags.writeable
    if after.flags.writeable:
        for one in (before, after):
            one[...] = one.dtype.type(9)
        assert np.array_equal(after.data, before.data)
        assert np.array_equal(after.mask, before.mask)


@pytest.mark.parametrize(
    "kind",
    ["Polynomial", "Chebyshev", "Legendre", "Hermite", "HermiteE", "Laguerre"],
)
def test_a_polynomial_comes_back_with_all_its_state(kind):
    np = pytest.importorskip("numpy")
    made = getattr(np.polynomial, kind)
    x = np.linspace(2.0, 5.0, 20)
    (plain, fitted), (back, refitted) = carried(
        lambda: [made([1.0, 2.0]), made.fit(x, x**2, 2, symbol="t")]
    )
    for before, after in ((plain, back), (fitted, refitted)):
        assert type(after) is made
        assert sorted(vars(after)) == sorted(vars(before))
        assert np.array_equal(after.coef, before.coef)
        assert np.array_equal(after.domain, before.domain)
        assert np.array_equal(after.window, before.window)
        assert after.symbol == before.symbol
        assert after(3.0) == before(3.0)
    # What the class holds is the class's, not a copy of it.
    assert back.domain is plain.domain and back.window is plain.window


def test_a_k_d_tree_comes_back_with_all_its_state():
    np = pytest.importorskip("numpy")
    neighbors = pytest.importorskip("sklearn.neighbors")
    x = np.random.default_rng(0).normal(size=(60, 3))
    before, after = carried(
        lambda: [
            neighbors.KDTree(x.copy(), leaf_size=5),
            neighbors.KDTree(x.copy(), metric="minkowski", p=3),
        ]
    )
    for one, other in zip(before, after):
        assert type(one) is type(other)
        left, right = one.__getstate__(), other.__getstate__()
        assert len(left) == len(right) == 13
        for a, b in zip(left[:4], right[:4]):
            assert a.dtype == b.dtype and a.tobytes() == b.tobytes()
        assert left[4:11] == right[4:11]
        assert type(left[11]) is type(right[11])
        assert left[12] is None and right[12] is None
        for a, b in zip(one.query(x, k=4), other.query(x, k=4)):
            assert np.array_equal(a, b)


def test_a_k_d_tree_whose_data_something_else_holds_is_not_collected():
    np = pytest.importorskip("numpy")
    neighbors = pytest.importorskip("sklearn.neighbors")
    x = np.random.default_rng(0).normal(size=(60, 3))
    assert doubts(lambda: neighbors.KDTree(x))


def test_every_loss_sklearn_has_comes_back_with_all_its_state():
    np = pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    from sklearn._loss import loss as losses

    make = lambda: [  # noqa: E731
        losses.HalfSquaredError(),
        losses.AbsoluteError(),
        losses.PinballLoss(quantile=0.2),
        losses.HuberLoss(quantile=0.7, delta=2.5),
        losses.HalfPoissonLoss(),
        losses.HalfGammaLoss(),
        losses.HalfTweedieLoss(power=1.7),
        losses.HalfTweedieLossIdentity(power=1.3),
        losses.HalfBinomialLoss(),
        losses.ExponentialLoss(),
        losses.HalfMultinomialLoss(n_classes=3),
    ]
    before, after = carried(make)
    y = np.array([0.0, 1.0, 1.0, 0.0])
    raw = np.array([0.3, 0.6, 0.2, 0.9])
    for one, other in zip(before, after):
        assert type(one) is type(other) and type(one.closs) is type(other.closs)
        assert one.closs.__reduce__()[1] == other.closs.__reduce__()[1]
        assert sorted(vars(one)) == sorted(vars(other))
        assert type(one.link) is type(other.link)
        predicted = (
            raw
            if one.n_classes is None or one.n_classes < 3
            else (np.stack([raw, raw / 2, raw / 3], axis=1))
        )
        a = one.loss(y_true=y, raw_prediction=predicted)
        b = other.loss(y_true=y, raw_prediction=predicted)
        assert np.array_equal(a, b)


def test_numpy_s_global_generator_comes_back_as_itself():
    np = pytest.importorskip("numpy")
    _, (row,) = carried(lambda: [[np.random.mtrand._rand]])
    assert row[0] is np.random.mtrand._rand
    # Another of its type is sent as its state, not as the global one.
    (before,), (after,) = carried(lambda: [np.random.RandomState(3)])
    assert after is not np.random.mtrand._rand
    assert after.normal() == before.normal()


@pytest.mark.parametrize("draws", [True, False])
def test_a_fit_that_draws_from_the_global_generator_runs_in_order(draws):
    pytest.importorskip("sklearn")
    found = divided(
        "global_generator",
        f"""
import numpy as np
from sklearn.svm import SVC

X = np.random.RandomState(0).normal(size=(40, 3))
y = (X[:, 0] > 0).astype(int)

def f(cs):
    models = []
    for c in cs:
        model = SVC(C=c, random_state=np.random.mtrand._rand)
        {"model.gamma = np.random.uniform(0.1, 1)" if draws else "pass"}
        models.append(model.fit(X, y))
    same = [m.random_state is np.random.mtrand._rand for m in models]
    return same, [m.decision_function(X).tolist() for m in models]

ARGS = lambda: (np.random.seed(1), [0.1, 1.0, 10.0, 100.0])[1:]
observe = lambda: float(np.random.uniform())
""",
    )
    assert not found.differs
    if draws:
        assert found.fell_back


def test_a_buffer_comes_back_with_its_text_place_and_newlines():
    import io

    def make():
        text = io.StringIO("a\r\nb\n", newline=None)
        text.readline()
        raw = io.BytesIO(b"abcdef")
        raw.seek(4)
        raw.label = ["mine"]
        return [text, raw, io.StringIO("x\n", newline="\r\n")]

    before, after = carried(make)
    for one, other in zip(before, after):
        assert type(one) is type(other)
        assert one.tell() == other.tell() and one.getvalue() == other.getvalue()
        assert vars(one) == vars(other)
        for held in (one, other):
            held.write("z\n" if type(held) is io.StringIO else b"z")
        assert one.getvalue() == other.getvalue()


def test_what_cannot_be_put_together_here_runs_the_loop_in_order():
    """Its pickle can be read in the worker and not in the caller: nothing
    has been replayed by then, so the loop still can run in order."""
    found = divided(
        "unreadable_here",
        """
import sys

class Picky:
    def __init__(self, v):
        self.v = v

    def __setstate__(self, state):
        if "worker_main()" not in " ".join(sys.orig_argv):
            raise LookupError("not here")
        self.__dict__.update(state)

def f(xs):
    out = [Picky(-1)]
    for x in xs:
        out.append(Picky(x))
    return [p.v for p in out]

ARGS = lambda: ([1, 2, 3, 4],)
observe = lambda: None
""",
    )
    assert not found.differs
    assert "cannot be put together here (LookupError: not here)" in str(found.said)


def test_a_function_made_before_the_loop_is_as_a_direct_call_makes_it():
    """Its globals are the module's own and its closure the call's: code that
    looks at them (cloudpickle, clustrix) finds what a direct call's has."""
    found = divided(
        "made_before",
        """
from collections import defaultdict

def outer():
    held = [0]
    def f(xs):
        make = lambda: defaultdict(list)
        see = lambda: held
        out = []
        for x in xs:
            out.append(len(make()) + x)
        return (out, make.__globals__ is globals_here(), make.__module__,
                see() is held_here(), make.__globals__.get("defaultdict") is not None)
    def held_here():
        return held
    globals()["held_here"] = held_here
    return f

def globals_here():
    return globals()

f = outer()
ARGS = lambda: ([1, 2, 3, 4],)
observe = lambda: None
""",
    )
    assert not found.fell_back
    assert not found.differs
    assert "True" in found.direct and "False" not in found.direct


def test_a_variable_from_before_the_loop_lives_until_the_call_returns():
    found = divided(
        "lives_on",
        """
import weakref

class Owner:
    pass

def f(xs):
    owner = Owner()
    seen = weakref.ref(owner)
    out = []
    for x in xs:
        out.append(x)
    return out, seen() is not None

ARGS = lambda: ([1, 2, 3, 4],)
observe = lambda: None
""",
    )
    assert not found.fell_back
    assert not found.differs


def test_where_references_cannot_be_counted_objects_run_in_order_and_explain_says_so():
    """From Python 3.14 a reference count no longer tells who holds an
    object: numbers still divide there, a list the body made does not."""
    source = """
def f():
    out = []
    for x in range(8):
        out.append(%s)
    return out
ARGS = lambda: ()
observe = lambda: None
"""
    counted = sys.version_info < (3, 14)
    numbers = divided("numbers", source % "x * 2")
    lists = divided("lists", source % "[x]")
    assert not numbers.differs and not lists.differs
    assert not numbers.fell_back
    assert lists.fell_back is not counted

    space = {}
    path = tempfile.mkdtemp() + "/cx_counted.py"
    with open(path, "w") as module:
        module.write(source % "[x]")
    exec(compile(source % "[x]", path, "exec"), space)
    said = parallelize.plan(space["f"]).explain()
    print(said)
    assert ("cannot tell whether something else holds" in said) is not counted
