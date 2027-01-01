"""Whatever plain cloudpickle brings back, clustrix's own pickler brings back.

``loop_piece.Sender`` adds to cloudpickle: the identity of some objects, the
fields of exceptions, a view without what it is a view of. None of that may
lose anything. Each object of a broad collection is sent to a piece and back.
"""

import argparse
import array
import collections
import copy
import copyreg
import dataclasses
import datetime
import decimal
import enum
import fractions
import functools
import inspect
import io
import pathlib
import re
import types
import uuid

import cloudpickle
import numpy as np
import pandas as pd
import pytest

from clustrix import parallelize

_PIECE = parallelize._PIECE


def slotted(name, slots, bases=(object,), **more):
    return type(name, bases, {"__slots__": slots, "__module__": __name__, **more})


@dataclasses.dataclass
class Plain:
    a: int = 1
    b: list = dataclasses.field(default_factory=lambda: [1])


@dataclasses.dataclass(slots=True)
class Slots:
    a: int = 1
    b: list = dataclasses.field(default_factory=lambda: [1])


@dataclasses.dataclass(frozen=True, slots=True)
class FrozenSlots:
    a: int = 1
    b: tuple = (1, 2)


@dataclasses.dataclass(frozen=True)
class FrozenError(Exception):
    a: int = 1


@dataclasses.dataclass(frozen=True, slots=True)
class FrozenSlotsError(Exception):
    a: int = 1


class Formats(Exception):
    def __init__(self, row):
        super().__init__(f"row {row}")
        self.row = row


class OwnReduce(Exception):
    def __init__(self, one, two):
        super().__init__(one)
        self.two = two

    def __reduce__(self):
        return type(self), (self.args[0], self.two)


class Colour(enum.Enum):
    RED = 1
    BLUE = "b"


Point = collections.namedtuple("Point", "x y")


def filled(kind, **values):
    made = kind.__new__(kind)
    for name, value in values.items():
        object.__setattr__(made, name, value)
    return made


def of_slots():
    """Slots in every combination: private, inherited, unset, with a dict."""
    base = slotted("Base", ("a",))
    private = slotted("Private", ("__p", "q"))
    yield filled(base, a=1)
    yield filled(base)
    yield filled(type("Child", (base,), {"__module__": __name__}), a=1)
    yield filled(type("Child", (base,), {"__module__": __name__}), a=1, more=2)
    yield filled(slotted("Both", ("a", "__dict__")), a=1, more=[2])
    yield filled(slotted("Weak", ("a", "__weakref__")), a=1)
    yield filled(slotted("Text", "text"), text=1)
    yield filled(slotted("Deep", ("b",), (base,)), a=1, b=[2])
    yield filled(private, _Private__p=1, q=2)
    yield filled(slotted("Sub", ("__p",), (private,)), _Private__p=1, _Sub__p=2)
    yield filled(slotted("Empty", ()))
    for name, bases in {"L": (list,), "D": (dict,), "T": (set,)}.items():
        made = slotted(name, ("a",), bases)()
        made.a = 1
        yield made


def of_exceptions():
    """Every built-in exception, with each field it lets one set."""
    arguments = {
        "UnicodeDecodeError": ("utf-8", b"\xff", 0, 1, "why"),
        "UnicodeEncodeError": ("ascii", "\xff", 0, 1, "why"),
        "UnicodeTranslateError": ("\xff", 0, 1, "why"),
        "_IncompleteInputError": ("bad", ("file", 1, 2, "text", 1, 3)),
        "IndentationError": ("bad", ("file", 1, 2, "text", 1, 3)),
        "TabError": ("bad", ("file", 1, 2, "text", 1, 3)),
        "BaseExceptionGroup": ("group", [ValueError(1), KeyError("k")]),
        "ExceptionGroup": ("group", [ValueError(1), KeyError("k")]),
        "SyntaxError": ("bad", ("file", 1, 2, "text", 1, 3)),
    }
    import builtins

    for name, kind in vars(builtins).items():
        if not (isinstance(kind, type) and issubclass(kind, BaseException)):
            continue
        yield kind(*arguments.get(name, ()))
        error = kind(*arguments.get(name, ("text", 2)))
        error.extra = [1]
        yield error
        if issubclass(kind, OSError):
            yield kind(2, "text", "one", None, "two")
        if issubclass(kind, ImportError):
            yield kind("text", name="module", path="path")
    yield from (FrozenError(5), FrozenSlotsError(5), OwnReduce(1, 2), Formats(3))


def of_python():
    yield from (None, True, 10**40, 1.5, -0.0, 2j, "é", b"b", bytearray(b"ab"), ...)
    yield from ([1, [2]], (1, (2,)), {"a": {"b": 1}}, {1, 2}, frozenset({1}), range(3))
    yield from (slice(1, None), NotImplemented, array.array("d", [1, 2]))
    yield collections.deque([1, 2], maxlen=3)
    yield collections.Counter("abca")
    yield collections.OrderedDict(b=1, a=2)
    yield collections.defaultdict(list, a=[1])
    yield collections.ChainMap({"a": 1}, {"b": 2})
    yield collections.UserDict(a=1)
    yield from (Point(1, 2), Colour.RED, Plain(), Slots(), FrozenSlots(3))
    yield argparse.Namespace(a=1)
    yield types.MappingProxyType({"a": 1})
    yield from (datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc),)
    yield datetime.timedelta(1, 2)
    yield from (decimal.Decimal("1.10"), fractions.Fraction(1, 3), uuid.UUID(int=5))
    yield from (pathlib.Path("a/b"), re.compile("a+", re.I), io.StringIO("text"))
    yield io.BytesIO(b"data")
    yield {"a": 1}.keys()
    yield memoryview(b"abc")
    yield inspect.signature(filled)
    yield from (iter([1, 2]), reversed([1, 2]), map(str, [1]), enumerate("ab"))
    yield from (zip("ab", [1, 2]), filter(None, [0, 1]))


def of_numpy():
    table = np.arange(12.0).reshape(3, 4)
    pairs = np.array([(1, 2.5), (3, 4.5)], dtype=[("a", int), ("b", float)])
    yield from (table, table[:, 1], table[::-1], table.T, np.asfortranarray(table))
    yield from (pairs, pairs[0], pairs.view(np.recarray)[1], pairs.view(np.recarray))
    yield from (np.array(3), np.float32(1.5), np.int8(3), np.bool_(True), np.str_("a"))
    yield from (np.datetime64("2026-01-01"), np.timedelta64(3, "s"), np.void(b"abc"))
    yield np.array([[1], "a", None], dtype=object)
    yield from (np.ma.masked_array([1, 2], [0, 1]), np.dtype("f4"), np.matrix([[1, 2]]))
    yield np.array(["a", "bc"])
    yield np.zeros((0, 3))
    yield np.random.default_rng(3)
    yield np.random.RandomState(3)
    yield np.poly1d([1, 2])


def of_pandas():
    frame = pd.DataFrame({"a": [1, 2], "b": ["x", None], "c": [[1], 2.5]})
    yield from (frame, frame["a"], frame.iloc[0], frame.index, frame.columns)
    yield frame.set_index(["a", "b"])
    yield pd.Series(pd.Categorical(["a", "b", "a"]))
    yield pd.Series(pd.date_range("2026", periods=3, tz="UTC"))
    yield from (pd.Timestamp("2026"), pd.Timedelta("1s"), pd.Interval(0, 1))
    yield pd.array([1, None], dtype="Int64")


def of_torch():
    torch = pytest.importorskip("torch")
    table = torch.arange(12.0).reshape(3, 4)
    yield from (table, table[1], table[:, 1], table.T, torch.tensor(3), table.bool())
    yield from (table.bfloat16(), table.half(), torch.view_as_complex(table.view(6, 2)))
    yield torch.view_as_complex(table.view(6, 2)).conj()
    yield torch.view_as_complex(table.view(6, 2)).conj().imag
    yield table.clone().requires_grad_()
    yield from (table.to_sparse(), torch.nn.Parameter(table[0]), torch.Size([1, 2]))
    yield torch.quantize_per_tensor(table, 0.1, 0, torch.qint8)
    yield torch.nn.LSTM(2, 3).eval()
    yield from (torch.float32, torch.device("cpu"), torch.zeros(0, 3))


def of_libraries():
    linear_model = pytest.importorskip("sklearn.linear_model")
    networkx = pytest.importorskip("networkx")
    sympy = pytest.importorskip("sympy")
    sparse = pytest.importorskip("scipy.sparse")
    stats = pytest.importorskip("scipy.stats")
    table = np.arange(8.0).reshape(4, 2) ** 2
    yield linear_model.LinearRegression().fit(table, [1, 2, 3, 5])
    yield linear_model.LogisticRegression()
    yield networkx.path_graph(4)
    yield sympy.Symbol("x") ** 2 + 1
    yield from (sparse.csr_matrix(table), sparse.lil_array(table), stats.norm(1, 2))


def seen(value, known=None):
    """What can be seen of ``value``: its type, and everything it is made of."""
    known = {} if known is None else known
    kind = type(value)
    named = f"{kind.__module__}.{kind.__qualname__}"
    if id(value) in known:
        return "again", known[id(value)][0]
    if isinstance(value, (int, float, complex, str, bytes, type(None))):
        return named, repr(value)
    known[id(value)] = len(known), value
    if isinstance(value, type) or callable(value) and hasattr(value, "__qualname__"):
        return "named", value.__qualname__
    if isinstance(value, np.ndarray) and not value.dtype.hasobject:
        return named, str(value.dtype), value.shape, value.tolist().__repr__()
    if isinstance(value, np.generic):
        return named, str(value.dtype), repr(value)
    if named == "torch.Tensor" and value.layout.__repr__() == "torch.strided":
        whole = value.dequantize() if value.is_quantized else value
        whole = whole.resolve_conj().resolve_neg()
        return named, str(value.dtype), value.requires_grad, whole.tolist().__repr__()
    if hasattr(kind, "__next__"):
        return named, [seen(v, known) for v in copy.copy(value)]
    if isinstance(value, BaseException):
        fields = {
            name: getattr(value, name, None)
            for base in kind.__mro__
            for name in vars(base)
            if not name.startswith("_") and not callable(getattr(value, name, None))
        }
        fields = {k: seen(v, known) for k, v in sorted(fields.items())}
        fields.update({k: seen(v, known) for k, v in sorted(vars(value).items())})
        return named, str(value), seen(value.args, known), fields
    if kind in copyreg.dispatch_table:
        reduced = copyreg.dispatch_table[kind](value)
    elif kind in (types.MappingProxyType, memoryview, type({}.keys())):
        return named, [seen(v, known) for v in value]
    else:
        reduced = value.__reduce_ex__(4)
    if isinstance(reduced, str):
        return named, reduced
    parts = [list(p) if hasattr(type(p), "__next__") else p for p in reduced]
    return named, [
        (
            [seen(v, known) for v in part]
            if isinstance(part, (list, tuple, set, frozenset))
            else (
                {repr(k): seen(v, known) for k, v in part.items()}
                if isinstance(part, dict)
                else seen(part, known)
            )
        )
        for part in parts
    ]


def through_cloudpickle(value):
    return cloudpickle.loads(
        cloudpickle.dumps(cloudpickle.loads(cloudpickle.dumps(value)))
    )


def through_a_piece(value):
    """To a piece and back, as an input or item and then as a result."""
    caller, piece = parallelize._carried(), _PIECE.Carried(in_caller=False)
    there = piece.opened(_PIECE.sent([value], caller))
    return caller.opened(_PIECE.sent(there, piece))[0]


def as_an_item(value):
    """The same, captured when an iterator yielded it."""
    caller, piece = parallelize._carried(), _PIECE.Carried(in_caller=False)
    captured = parallelize._Capture(caller).of(value)
    there = piece.opened(_PIECE.sent([captured], caller))[0].opened(piece)
    return caller.opened(_PIECE.sent([there], piece))[0]


@pytest.mark.parametrize(
    "objects",
    [of_slots, of_exceptions, of_python, of_numpy, of_pandas, of_torch, of_libraries],
)
@pytest.mark.parametrize("way", [through_a_piece, as_an_item])
def test_what_cloudpickle_brings_back(objects, way):
    checked = 0
    for value in objects():
        expected = seen(value)
        try:
            if seen(through_cloudpickle(value)) != expected:
                continue
        except Exception:  # noqa: BLE001 - cloudpickle cannot do it either
            continue
        assert seen(way(value)) == expected, value
        checked += 1
    assert checked >= 5


def test_what_cloudpickle_loses_of_an_exception():
    error = NameError("text", name="n")
    assert through_cloudpickle(error).name is None
    assert through_a_piece(error).name == "n"
    assert through_a_piece(Formats(3)).args == ("row 3",)
    assert through_cloudpickle(Formats(3)).args == ("row row row 3",)


def test_the_slots_of_a_script_s_class_are_slots_there():
    for value in of_slots():
        there = _PIECE.Carried(in_caller=False).opened(
            _PIECE.sent(value, parallelize._carried())
        )
        assert hasattr(there, "__dict__") == hasattr(value, "__dict__")


def test_functions_that_share_a_variable_share_it_there():
    def pair():
        count = 0

        def add():
            nonlocal count
            count += 1

        return add, lambda: count

    for way in (through_a_piece, as_an_item):
        add, read = way(pair())
        add()
        add()
        assert read() == 2


def test_a_function_that_calls_itself():
    def outer():
        def factorial(n):
            return 1 if n < 2 else n * factorial(n - 1)

        return factorial

    for way in (through_a_piece, as_an_item):
        assert way(functools.partial(outer(), 5))() == 120
