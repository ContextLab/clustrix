"""Random loops, run as they are and divided, and what differs.

Each program is a function with one loop that collects into several things. Its
statements are drawn from tables: values of many types, writes with every
operator and kind of index, a second name of the value, and changes of the
value, by either name, after it was written. What the loop goes over is drawn
too: fresh and shared objects, views, iterators, functions, slotted records.

A divided loop has to do what the ordinary one does, or be refused with a
message. ``python -m tests.property.random_loops --count 20000 --seed 1`` runs
as many as wanted; ``tests/property/test_random_loops.py`` runs a few.
"""

import argparse
import array
import collections
import contextlib
import dataclasses
import enum
import functools
import io
import itertools
import linecache
import random
import re
import sys
import types
import typing
import warnings

import numpy as np
import pandas as pd

from clustrix import LoopError, cluster
from clustrix.config import configure

try:
    import torch
except ImportError:  # the tests run without it too
    torch = None


class Slotted:
    __slots__ = ("x", "parts")

    def __init__(self, x):
        self.x, self.parts = x, [x]


class Extended(Slotted):
    pass


@dataclasses.dataclass
class Record:
    x: int
    parts: list = dataclasses.field(default_factory=list)


class Doubled(list):
    """A list takes from it what its ``__iter__`` gives, not what is in it."""

    def __iter__(self):
        return (value for value in [*super().__iter__()] * 2)


#: Classes of the program itself: they are sent by value, and have to come back
#: as what they were.
OWN_CLASSES = """
class Named(typing.NamedTuple):
    x: int
    parts: list = []

class Options(dict):
    __getattr__ = dict.__getitem__

class Kind(enum.Enum):
    A = (1, 'one')
    B = (2, 'two')
    FIRST = (1, 'one')
    def __init__(self, number, label):
        self.label = label

class Model:
    made = []
    def __init__(self, x):
        self.x = x
    def value(self):
        return self.x + SCALE + len(self.made)

SCALE = 1
"""


class Trouble(Exception):
    def __init__(self, x):
        super().__init__(f"trouble {x}")
        self.x = x


# --------------------------------------------------------------------------
# The tables
# --------------------------------------------------------------------------

#: What is collected into -> how it is made. ``n`` is the number of passes.
COLLECTORS = {
    "L": "[]",
    "L1": "[[0.0, 0.0]]",
    "LN": "[None] * n",
    "LL": "[[] for _ in range(n)]",
    "LA": "[np.zeros(2) for _ in range(n)]",
    "LD": "[{} for _ in range(n)]",
    "M": "[[0, 0] for _ in range(n)]",
    "D": "{}",
    "D2": "{i: {} for i in range(n)}",
    "DA": "{i: np.zeros(2) for i in range(3)}",
    "DK": "{'a': [], 'b': set(), 'c': 0, 'd': (), 'e': np.zeros(2)}",
    "DL": "collections.defaultdict(list)",
    "DD": "collections.defaultdict(dict)",
    "DI": "collections.defaultdict(int)",
    "OD": "collections.OrderedDict()",
    "C": "collections.Counter()",
    "S": "set()",
    "Q": "collections.deque(maxlen=5)",
    "A": "np.zeros(n)",
    "A2": "np.zeros((n, 2))",
    "AI": "np.zeros((n, 2), int)",
    "AO": "np.empty(n, object)",
    "AO2": "np.empty((n, 2), object)",
    "AR": "np.zeros(n, dtype=[('p', float), ('q', float, 2)])",
    "AM": "np.ma.masked_all((n, 2))",
    "AY": "array.array('q', [0] * n)",
    "B": "bytearray()",
    "F": "pd.DataFrame(np.zeros((n, 2)), columns=['p', 'q'])",
    "FS": "pd.DataFrame({'name': ['a'] * n, 'p': 0.0, 'q': 0.0})",
    "FO": "pd.DataFrame({'p': [None] * n, 'q': [0] * n}, dtype=object)",
    "FM": "pd.DataFrame(np.zeros((n, 2)), columns=['p', 'q'], "
    "index=pd.MultiIndex.from_product([range(n), ['a']]))",
    "FE": "pd.DataFrame(columns=['p', 'q'])",
    "R": "pd.Series(0.0, index=range(n))",
    "RO": "pd.Series([None] * n, dtype=object)",
    "T": "torch.zeros(n, 2)",
    "TT": "torch.zeros(2)",
    "TC": "torch.zeros(n, dtype=torch.complex64)",
    "t": "0",
    "tl": "[]",
    "ts": "''",
    "tt": "()",
    "ta": "np.zeros(2)",
}

#: Kind of value -> how it is made from the number ``x``, and how it changes.
VALUES = {
    "list": ("[x, x + 1]", "{v}[0] = -7|{v}.append(9)|{v}.clear()|{v}.reverse()"),
    "nest": ("[[x], x]", "{v}[0].append(9)|{v}[0][0] = -7|{v}[1] = -7"),
    "rows": ("[[x, 1.5], [2, x]]", "{v}[0].append(9)|{v}.pop()"),
    "array": (
        "np.array([x, 1.5])|np.array([x, 1.5])[::-1]|np.arange(4.)[1:3] + x",
        "{v} *= -3|{v}[0] = 99|{v}[:] = 0|{v}.sort()",
    ),
    "table": ("np.array([[x, 1.5]])|np.ones((2, 2)) * x", "{v} += 5|{v}[0] = 99"),
    "zero": ("np.array(x * 1.0)", "{v}[...] = 77|{v} += 1"),
    "objects": ("np.array([x, [x]], dtype=object)", "{v}[1].append(4)|{v}[0] = -7"),
    "record": (
        "np.array([(x, [1, x])], dtype=[('p', float), ('q', float, 2)])[0]",
        "{v}['p'] = 5|{v}['q'][0] = 8",
    ),
    "dict": (
        "{'p': x, 'q': [x]}",
        "{v}['p'] = -7|{v}['q'].append(8)|{v}.pop('p', None)",
    ),
    "counter": ("collections.Counter({'a': x + 1})", "{v}['a'] += 5"),
    "set": ("{x, x + 1}", "{v}.add(100)|{v}.discard(x)"),
    "deque": ("collections.deque([x, x + 2])", "{v}.append(5)|{v}.popleft()"),
    "tuple": ("(x, [x])", "{v}[1].append(4)"),
    "iterator": (
        "iter([x, x + 1])|map(abs, [x, -x])|(y for y in (x, x + 1))|zip([x], [2])",
        "next({v}, None)",
    ),
    "number": ("x * 1.5|x|np.float64(x)|np.int64(x)|True", "{v} += 1"),
    "text": ("f's{x}'", "{v} += 'z'"),
    "bytes": ("bytearray([x % 200])|b'a'", "{v} = {v} + b'z'"),
    "ints": ("array.array('q', [x, 3])", "{v}[0] = 9|{v}.append(1)"),
    "series": (
        "pd.Series([x, 2.0], index=['p', 'q'])",
        "{v}.iloc[0] = 55|{v}['q'] = 5",
    ),
    "slotted": (
        "Slotted(x)|Extended(x)|Record(x, [x])",
        "{v}.x = -7|{v}.parts.append(3)",
    ),
    "named": ("Named(x, [x])", "{v}.parts.append(3)"),
    "options": ("Options(p=x, q=[x])", "{v}['p'] = {v}.p + 1|{v}.q.append(3)"),
    "member": ("Kind.B|Kind.FIRST|Kind((1, 'one'))", "{v} = {v}.label"),
    "model": ("Model(x)|(lambda: SCALE + x)", "{v}.more = x"),
    "doubled": ("Doubled([x, 1])", "{v}.append(3)|{v}[0] = 7"),
    "error": ("Trouble(x)|ImportError('no', name=f'n{x}')", "{v}.more = [x]"),
    "function": ("(lambda y=x: y)|functools.partial(max, x)", "{v} = None"),
    "tensor": (
        "torch.tensor([x, 2.0])|torch.ones(3)[1:] * x|torch.arange(4.0)[::2] + x"
        "|torch.tensor([x + 1j, 2]).conj()",
        "{v}.mul_(3)|{v}[0] = 99",
    ),
    "matrix": (
        "(torch.arange(4.0).reshape(2, 2) + x).t()|torch.ones(2, 1).expand(2, 2)"
        "|(torch.arange(6.0) * x).reshape(3, 2).t()",
        "{v} = {v} * 2|{v}[0] = 99",
    ),
    "scalar": ("torch.tensor(x * 1.0)", "{v}.add_(1)"),
    # Of something that the pass has too, by the name ``base``.
    "view": (
        "base = np.arange(6.0).reshape(3, 2); {v} = base[x % 3]"
        "|base = np.arange(4.0) + x; {v} = base[::2]"
        "|base = np.ones((2, 3)) * x; {v} = base.T[1]",
        "base[:] = 3|base += 1|{v}[0] = 99|{v} *= 2",
    ),
    "tensor view": (
        "base = torch.arange(6.0).reshape(3, 2); {v} = base[x % 3]"
        "|base = torch.ones(2, 3) * x; {v} = base.t()[1]",
        "base.zero_()|{v}.add_(1)",
    ),
    "part": ("base = [[x], [x, 1]]; {v} = base[1]", "base[1].append(2)|base.clear()"),
    "inner": ("base = {{'k': [x, 2]}}; {v} = base['k']", "base['k'][0] = -1"),
}

#: Writes that take a value of any kind.
ANY = """
L.append({v})|L.append((i, {v}))|L.append([{v}] * 2)|L.append({{'v': {v}}})
D[i] = {v}|D[i % 2] = {v}|D['k', i] = [{v}]|D[float(i)] = {v}|D[i] = LN[i] = {v}
DL[i % 2].append({v})|DL['a'] += [{v}]|DD[i % 2][i] = {v}|DD[i]['r'] = {v}
DK['a'].append({v})|DK['d'] += ({v},)|D2[i]['r'] = {v}|LD[i]['r'] = {v}|OD[x] = {v}
LN[i] = {v}|LN[i - n] = {v}|LL[i].append({v})|LL[i] += [{v}]|LL[i][0:0] = [{v}]
AO[i] = {v}|AO2[i, 0] = {v}|AO2[i, -1] = [{v}]|Q.append({v})|tt += ({v},)
RO[i] = {v}|FO.at[i, 'p'] = {v}|LN[i], D[i] = {v}, {v}|D[i], L2 = {v}, 1
L.append({v}); L.append({v})|tl += ({v},)|D |= {{i: {v}}}|LN[POSITION[i]] = {v}
pair = [i, {v}]; D |= [pair]; pair[1] = 5
"""
#: Those that go through it.
SEQUENCE = """
L.extend({v})|tl += {v}|L1 += {v}|LN[i:i + 1] = {v}|LL[i] += {v}|LL[i].extend({v})
DL[i % 2].extend({v})|DL[i % 2] += {v}|DK['a'] += {v}|DK['b'] |= {v}|Q.extend({v})
Q += {v}|M[i] = {v}|M[i][0:2] = {v}|s = slice(i, i + 1); LN[s] = {v}|S |= {v}
L.extend([{v}])|tl += list({v})|tl += [{v}]|D |= {v}|C += {v}|tt += {v}|AO2[i] = {v}
D[i], D[i + 50] = {v}|D[i], *LN[i:i + 1] = {v}|AO2[i, :] = {v}|DK['d'] += {v}
"""
#: Those that take two numbers.
PAIR = """
A2[i] = {v}|A2[i, :] = {v}|AI[i] = {v}|F.iloc[i] = {v}|F.loc[i] = {v}|A2[[i]] = {v}
F.loc[i, ['p', 'q']] = {v}|FE.loc[i] = {v}|FS.loc[i, ['p', 'q']] = {v}|ta += {v}
DA[i % 3] += {v}|DA[i % 3] = {v}|DK['e'] += {v}|DK['e'] = {v}|LA[i] += {v}
LA[i][:] = {v}|LA[i] = {v}|A2[i] += {v}|A2[i] *= {v}|AR['q'][i] = {v}|AM[i] = {v}
A2[i], AI[i] = {v}, {v}|A2[i, 0], A2[i, 1] = {v}|ta -= {v}|ta = ta|AY[i] = {v}[0]
A2[i, [1, 0]] = {v}|A2[np.array([i])] = {v}|A2[i, ::-1] = {v}|A2[i, ...] = {v}
T[i] = torch.as_tensor({v})|T[i] = {v}|TT += {v}|T[i, :] += {v}|T[i] = A2[i] = {v}
L.append({v}[:1])|D[i] = {v}[::-1]|TC[i] = complex({v}[0], 1)
"""
#: Those that take one.
NUMBER = """
A[i] = {v}|A[i] += {v}|t += {v}|t *= {v}|t -= {v}|C[i % 2] += {v}|DI[i % 2] += {v}
R[i] = {v}|R.loc[i] += {v}|F.at[i, 'p'] = {v}|F.iat[i, 1] = {v}|F.loc[i, 'q'] = {v}
FM.iat[i, 0] = {v}|FM.iloc[i, 1] = {v}|FS.at[i, 'p'] = {v}|FS.loc[i, 'q'] += {v}|AR[i] = ({v}, [{v}, {v}])|S.add({v})
A2[i, i % 2] = {v}|T[i, 0] = {v}|M[i][1] += {v}|AM[i, 0] = {v}|A[i] = A2[i, 0] = {v}
C['k'] = {v}|DK['c'] += {v}|tl *= {v}|A[POSITION[i]] = {v}|A[i:i + 1] = {v}|ta += {v}
A[np.arange(n)[i:i + 1][0]] = {v}|A[np.arange(n) == i] = {v}|ts += str({v})
L1 *= np.int64(1)|tl += [{v}, {v}]|AY[i] = int({v})|B.append(int({v}) % 200)
"""
BYTES = "B += {v}|B.extend({v})|L.append(bytes({v}))|AY[i] = {v}[0]"

#: A change of what the same pass may have stored.
OWN = """
D[i]['s'] = i|D[i].append(i)|D[i] += [i]|D[i] += 1|D[i][0] = i|LN[i].append(5)
LN[i] += [5]|LN[i][0] = 4|LN[i - n]['p'] = 3|L[-1].append(6)|L[-1][0] = 6|L[-1] += [1]
AO[i][0] = 2|AO[i] += 1|D2[i]['r'].append(1)|D2[i]['r'] += [1]|DD[i]['r'][0] = 1
DL['a'][-1].append(2)|DK['a'][-1][0] = 2|LL[i][-1].append(2)|LD[i]['r']['z'] = 1
AO2[i, 0][0] = 7|AO2[i, 0] += [7]|DA[i % 3][0] = i|LA[i][0] += i|L[i].append(i)
"""

GROUPS = {
    "ANY": ANY,
    "SEQUENCE": SEQUENCE,
    "PAIR": PAIR,
    "NUMBER": NUMBER,
    "BYTES": BYTES,
    "OWN": OWN,
}
WRITES = {
    name: [one for line in text.strip().splitlines() for one in line.split("|")]
    for name, text in GROUPS.items()
}
#: ``|=`` was cut in two.
for _name, _found in WRITES.items():
    _whole = []
    for _part in _found:
        if _part.startswith("= ") or _part.startswith("= {{"):
            _whole[-1] += "|" + _part
        else:
            _whole.append(_part)
    WRITES[_name] = _whole

TAKES = {
    "list": ("SEQUENCE", "PAIR"),
    "nest": ("SEQUENCE",),
    "rows": ("SEQUENCE",),
    "array": ("SEQUENCE", "PAIR"),
    "table": ("SEQUENCE", "PAIR"),
    "zero": ("NUMBER", "SEQUENCE"),
    "objects": ("SEQUENCE",),
    "dict": ("SEQUENCE",),
    "counter": ("SEQUENCE",),
    "set": ("SEQUENCE",),
    "deque": ("SEQUENCE",),
    "tuple": ("SEQUENCE",),
    "iterator": ("SEQUENCE",),
    "number": ("NUMBER",),
    "text": ("SEQUENCE",),
    "bytes": ("BYTES", "SEQUENCE"),
    "ints": ("SEQUENCE", "PAIR"),
    "series": ("PAIR", "SEQUENCE"),
    "tensor": ("PAIR", "SEQUENCE"),
    "matrix": ("SEQUENCE",),
    "doubled": ("SEQUENCE",),
    "named": ("SEQUENCE",),
    "options": ("SEQUENCE",),
    "scalar": ("NUMBER", "SEQUENCE"),
    "view": ("SEQUENCE", "PAIR"),
    "tensor view": ("SEQUENCE", "PAIR"),
    "part": ("SEQUENCE", "PAIR"),
    "inner": ("SEQUENCE", "PAIR"),
}

#: What the loop goes over -> the loop variables, and what a pass may do to
#: the item. ``x`` is a number in each; ``o`` is an object.
ITEMS = {
    "range(n)": ("x", ""),
    "NUMBERS": ("x", ""),
    "enumerate(NUMBERS)": ("(_, x)", ""),
    "(y for y in NUMBERS)": ("x", ""),
    "zip(NUMBERS, np.ones((n, 2)))": ("(x, o)", "o[0] = 5|o *= 2"),
    "zip(NUMBERS, TABLE)": ("(x, o)", "o[0] = 5"),
    "zip(NUMBERS, itertools.repeat(SHARED))": ("(x, o)", "o['l'].append(1)"),
    "[(y, {'y': y}) for y in NUMBERS]": ("(x, o)", "o['y'] = 5|o.clear()"),
    "[(y, dict(SHARED, y=y)) for y in NUMBERS]": (
        "(x, o)",
        "o['y'] = 5|o['l'].append(1)",
    ),
    "[(y, [y, TABLE]) for y in NUMBERS]": ("(x, o)", "o[0] = 5|o[1][0] = 2"),
    "((y, buffer(y)) for y in NUMBERS)": ("(x, o)", "o[0] = 5"),
    "((y, refill(y)) for y in NUMBERS)": (
        "(x, o)",
        "L.append(o['l'][0])|L.append([*o['l']])|D[i] = dict(o)['y']|o['l'][0] += 1",
    ),
    "((y, map(len, [refill(y)['l']])) for y in NUMBERS)": ("(x, o)", "L += o"),
    "((y, [refill(y), y]) for y in NUMBERS)": ("(x, o)", "L.append(o[0]['l'][0])"),
    "zip(NUMBERS, DATES.iterrows())": ("(x, o)", "o[1]['a'] = 5"),
    "((k, g) for k, g in DATES.groupby('k'))": ("(x, o)", "o['a'] = 5"),
    "((y, np.full(3, y)) for y in NUMBERS)": ("(x, o)", "o[0] = 5|o += 1"),
    "[(y, iter([y, 1, 2])) for y in NUMBERS]": ("(x, o)", "next(o)|list(o)"),
    "((y, map(str, [y, 1])) for y in NUMBERS)": ("(x, o)", "next(o)"),
    "[(y, Slotted(y)) for y in NUMBERS]": ("(x, o)", "o.x = 5|o.parts.append(1)"),
    "[(y, Extended(y)) for y in NUMBERS]": ("(x, o)", "o.more = 5"),
    "zip(NUMBERS, RECORDS)": ("(x, o)", "o['a'] = 5"),
    "zip(NUMBERS, np.sort(RECORDS))": ("(x, o)", "o['a'] = 5"),
    "zip(NUMBERS, (lambda: y for y in NUMBERS))": ("(x, o)", "o()"),
    "[(y, counter(y)) for y in NUMBERS]": ("(x, o)", "o()"),
    "zip(NUMBERS, FRAME.iterrows())": ("(x, o)", "o[1]['a'] = 5"),
    "((k, g) for k, g in FRAME.groupby('k'))": ("(x, o)", "o['a'] = 5"),
    "((k, g) for k, g in itertools.groupby(NUMBERS))": ("(x, o)", "next(o)"),
    "zip(NUMBERS, torch.ones(n, 2))": ("(x, o)", "o[0] = 5|o.mul_(2)"),
    "zip(NUMBERS, torch.arange(4.0 * n).reshape(2, 2, n).mT.transpose(0, 1))": (
        "(x, o)",
        "o[0] = 5|o.mul_(2)|T[i] = o[0]",
    ),
}

NEEDS = ("T", "TT", "TC")


def buffer(y, _made=np.zeros(3)):
    """The same array each time, filled again."""
    _made[:] = y
    return _made


def refill(y, _made={"l": [0], "y": 0}):
    """The same dict each time, and the same list in it, filled again."""
    _made["l"][0] = _made["y"] = y
    return _made


def counter(y):
    count = [y]

    def add():
        count[0] += 1
        return count[0]

    return add


def program(seed, attempt=0):
    """The source of ``f(n, NUMBERS, ...)`` number ``seed``."""
    draw = random.Random(f"{seed} {attempt}")
    kinds = [k for k in VALUES if torch or "torch" not in VALUES[k][0]]
    over = draw.choice([k for k in ITEMS if torch or "torch" not in k])
    if draw.random() < 0.5:
        over = draw.choice(["range(n)", "NUMBERS", "enumerate(NUMBERS)"])
    target, changes = ITEMS[over]
    lines = ["i = x"]
    if "groupby" in over:
        lines = ["i = int(x) % n"]
    names = {}  # variable -> kind

    def write(name):
        groups = ["ANY", *TAKES.get(names[name], ())]
        found = draw.choice(WRITES[draw.choice(groups)])
        return found.format(v=name)

    def value(name):
        names[name] = draw.choice(kinds)
        made = draw.choice(VALUES[names[name]][0].split("|"))
        return made.format(v=name) if "{v}" in made else f"{name} = {made}"

    def statement(depth):
        roll = draw.random()
        if roll < 0.35 or not names:
            return [write(draw.choice(list(names)))] if names else [value("v")]
        if roll < 0.55:
            name = draw.choice(list(names))
            return [draw.choice(VALUES[names[name]][1].split("|")).format(v=name)]
        if roll < 0.63:
            name = draw.choice(list(names))
            names["w"] = names[name]
            return [f"w = {name}"]
        if roll < 0.72:
            return [draw.choice(WRITES["OWN"])]
        if roll < 0.76 and changes:
            return [draw.choice(changes.split("|"))]
        # The guide says what happens to an item that its iterator takes back.
        if (
            roll < 0.79
            and changes
            and not re.search(r"buffer|refill|itertools\.groupby", over)
        ):
            return [draw.choice(["L.append(o)", "D[i] = o", "LN[i] = [o]"])]
        if roll < 0.83:
            name = draw.choice(list(names))
            return [draw.choice([f"print(i, type({name}).__name__)", "print('p', i)"])]
        if roll < 0.87:
            return [value(draw.choice(["v", "u"]))]
        if depth > 1:
            return [write(draw.choice(list(names)))]
        inner = [f"    {line}" for _ in range(2) for line in statement(depth + 1)]
        head = draw.choice(
            ["if x % 2:", "try:", "for j in range(2):", "with open(THIS):"]
        )
        if head == "try:":
            after = draw.choice(["pass", "L.append(type(e).__name__)", "D[i] = str(e)"])
            return [head, *inner, "except Exception as e:", f"    {after}"]
        return [head, *inner]

    if draw.random() < 0.08:
        return _comprehension(draw, kinds, over, target, changes)
    lines.append(value("v"))
    if draw.random() < 0.15:  # by way of a function from before the loop
        lines.append(draw.choice(HELPED))
    lines.append(write("v"))
    for _ in range(draw.randint(1, 6)):
        lines += statement(0)
    held = None
    if draw.random() < 0.05:
        held, use = draw.choice(HOLDERS)
        lines += [use, write("v")]
    if not held and draw.random() < 0.04:
        held, use = draw.choice([view for view in VIEWS if torch or view[0] != "T"])
        lines += [use, write("v")]
    reader = draw.choice(READERS)
    if draw.random() < 0.06:
        lines += [
            draw.choice(["v = repr(PEEK())", "v = 1 if PEEK() else 2"]),
            write("v"),
        ]
    if draw.random() < 0.1:
        lines.insert(draw.randint(2, len(lines)), None)
        place = lines.index(None)
        while lines[place + 1 :] and lines[place + 1].startswith((" ", "except")):
            lines[place], lines[place + 1] = lines[place + 1], None
            place += 1
        lines[place] = "if x == 2: continue"
    lines = [part for line in lines for part in _apart(line)]
    text = "\n".join(lines)
    used = [
        name
        for name in COLLECTORS
        if re.search(rf"(?<![\w.'\"]){name}\b(?!['\"(])", f"{text}\n{held}")
        and (torch or name not in NEEDS)
    ]
    first = [f"    {name} = {COLLECTORS[name]}" for name in used]
    if held:
        first.append("    " + held)
    if "PEEK" in text:
        text = text.replace("PEEK()", reader[1])
        made = reader[0].format(draw.choice(used or ["n"]))
        first += [f"    {line}" for line in made.split("|")]
        if draw.random() < 0.15:  # what gives the items reads it too
            over = f"(p for p in {over} if {reader[1]} is not None)"
    if "twice()" in text:
        first.append("    def twice():\n        return [x, x]")
    return "\n".join(
        [
            "def f(n, NUMBERS, TABLE, SHARED, RECORDS, FRAME):",
            *first,
            f"    for {target} in {over}:",
            *(f"        {line}" for line in text.split("\n")),
            f"    return ({''.join(name + ', ' for name in used)})",
            "",
        ]
    )


#: Something from before the loop that each pass changes or draws from, and how.
#: A divided loop cannot do this: it has to say so.
HOLDERS = [
    (f"H = {first}", f"v = {use.format(way)}")
    for held, way in [
        ("[{}]", "H[0]"),
        ("{{'r': ({}, 1)}}", "H['r'][0]"),
        ("np.array([{}, None], object)", "H[0]"),
        ("pd.DataFrame({{'r': [{}]}})", "H.r.iloc[0]"),
        (
            "pd.DataFrame({{'r': [{}]}}, index=pd.MultiIndex.from_tuples([(1, 2)]))",
            "H.r.iloc[0]",
        ),
        ("pd.Series([{}])", "H[0]"),
        ("types.SimpleNamespace(r={})", "H.r"),
        ("(lambda one: lambda: one)({})", "H()"),
        ("functools.partial(same, {})", "H()"),
        ("collections.deque([{}])", "H[0]"),
        ("Slotted({})", "H.parts[0]"),
        ("itertools.repeat({})", "next(H)"),
        ("{{1: [[{}]]}}.values()", "[*H][0][0][0]"),
    ]
    for made, use in [
        ("random.Random(3)", "{}.random()"),
        ("np.random.default_rng(3)", "{}.integers(9)"),
        ("np.random.RandomState(3)", "{}.rand()"),
        ("[1]", "{0}.append(x) or len({0})"),
        ("np.zeros(2)", "{0}.__iadd__(1).sum()"),
        ("torch.zeros(2)", "{0}.add_(1).sum().item()"),
        (
            "torch.ones(2, requires_grad=True)",
            "{0}.sum().backward() or {0}.grad.sum().item()",
        ),
        ("iter(range(99))", "next({})"),
        ("{{1}}", "{0}.add(x + 5) or len({0})"),
    ]
    for first in [held.format(made.format())]
]


#: A view from before the loop of what it may collect into, and a use of it.
VIEWS = [
    ("V = F['p'].to_numpy()", "v = V.sum()"),
    ("V = F['q'].array", "v = V[0]"),
    ("V = np.frombuffer(AY, 'q')", "v = int(V.sum())"),
    ("V = memoryview(AY)", "v = V[i - 1]"),
    ("V = A2.T", "v = V[0].sum()"),
    ("V = pd.DataFrame(A2, copy=False)", "v = V.iat[0, 0]"),
    ("V = T.t()", "v = V[0].sum().item()"),
    ("V = R.array", "v = V[i - 1]"),
]


#: A function from before the loop that reads what the loop collects into (the
#: empty braces), and how a pass calls it. A divided loop has to refuse it.
READERS = [
    ("def peek():|    return {}", "peek()"),
    ("peek = lambda: {}", "peek()"),
    ("def made():|    def peek():|        return {}|    return peek", "made()()"),
    ("def peek(f=lambda: {}):|    return f()", "peek()"),
    ("held = {{'f': [lambda: {}]}}", "held['f'][0]()"),
    ("peek = functools.partial(lambda a: {}, 1)", "peek()"),
    ("K = types.SimpleNamespace(f=lambda: {})", "K.f()"),
    ("class K:|    def f(self):|        return {}|k = K().f", "k()"),
]


#: What a pass does with the functions ``SPACE`` and ``first`` give it.
HELPED = [
    "v = same(v)",
    "u = pair(v); L.append(u)",
    "D[i] = pair(v); v = D[i][0]",
    "L.append(twice())",
    "u = [twice()]; LN[i] = u; u.append(1)",
    "each([1, 2], lambda y: L.append(y + x))",
    "S.update([])",
    "L.append([same(y) for y in (x, v)])",
]


def _comprehension(draw, kinds, over, target, changes):
    """A loop that is an expression."""
    made = [m for k in kinds for m in VALUES[k][0].split("|") if "{v}" not in m]
    value = draw.choice(made)
    if changes and not re.search(r"buffer|refill|itertools\.groupby", over):
        value = draw.choice([value, "(x, o)", "[o, x]", "pair(o)"])
    value = draw.choice(
        [value, f"pair({value})", f"(w := {value}, w)", f"[{value}] * 2"]
    )
    only = draw.choice(["", "", " if x % 2", " if x if x < 3"])
    loop = f"for {target} in {over}{only}"
    whole = draw.choice(
        [
            f"[{value} {loop}]",
            f"{{x: {value} {loop}}}",
            f"{{type({value}).__name__ + str(x) {loop}}}",
        ]
    )
    return (
        f"def f(n, NUMBERS, TABLE, SHARED, RECORDS, FRAME):\n"
        f"    out = {whole}\n"
        f"    return (out, )\n"
    )


def _apart(line):
    """``a; b`` as two lines."""
    indent = line[: len(line) - len(line.lstrip())]
    return [indent + part.strip() for part in line.split("; ")]


# --------------------------------------------------------------------------
# Running one
# --------------------------------------------------------------------------


def same(value):
    return value


def pair(value):
    return [value, value]


def each(values, call):
    for value in values:
        call(value)


class Position:
    def __init__(self, at):
        self.at = at

    def __index__(self):
        return self.at


POSITION = [Position(at) for at in range(9)]
SPACE = {
    **{one.__name__: one for one in (array, collections, functools, itertools)},
    **{one.__name__: one for one in (random, types)},
    **{one.__name__: one for one in (Slotted, Extended, Record, Trouble)},
    **{one.__name__: one for one in (buffer, refill, counter, same, pair, each)},
    **{one.__name__: one for one in (Doubled, enum, typing)},
    **{"np": np, "pd": pd, "torch": torch, "POSITION": POSITION, "THIS": __file__},
    "__name__": __name__,
    "DATES": pd.DataFrame(
        {
            "k": [0, 1, 2, 3],
            "a": [1.5] * 4,
            "d": pd.date_range("2024-01-01", periods=4),
            "l": [[1], [2], [3], [4]],
        }
    ),
}


def compiled(seed, text):
    name = f"<random loop {seed}>"
    linecache.cache[name] = (len(text), None, text.splitlines(True), name)
    space = dict(SPACE, DATES=SPACE["DATES"].copy())
    exec(OWN_CLASSES, space)  # noqa: S102
    exec(compile(text, name, "exec"), space)  # noqa: S102
    return space["f"]


def arguments(n):
    numbers = [0, 1, 2, 3, 4, 5][:n]
    frame = pd.DataFrame({"k": numbers, "a": [1.5] * n, "b": ["t"] * n})
    records = np.array([(n - i, i) for i in numbers], dtype=[("a", int), ("b", float)])
    shared = {"l": [1], "a": np.zeros(2)}
    return n, numbers, np.arange(2.0 * n).reshape(n, 2), shared, records, frame


_GROUP = type(next(itertools.groupby("a"))[1])


def seen(value, known):
    """``value`` as plain text and tuples, with which parts are one object."""
    kind = type(value)
    if kind is _GROUP:  # a piece is given a list iterator
        value = iter(list(value))
        kind = type(value)
    if isinstance(value, (int, float, complex, str, bytes, type(None), np.generic)):
        if not isinstance(value, np.void):
            return kind.__name__, repr(value)
    if id(value) in known:
        return "again", known[id(value)][0]
    known[id(value)] = len(known), value
    inner = functools.partial(seen, known=known)
    if isinstance(value, np.ma.MaskedArray):
        return "masked", str(value), str(value.dtype)
    if isinstance(value, np.ndarray):
        whole = (
            value.tolist() if value.dtype != object else list(map(inner, value.flat))
        )
        return kind.__name__, str(value.dtype), value.shape, repr(whole)
    if torch is not None and isinstance(value, torch.Tensor):
        # The order of the dimensions in memory. A view comes back without the
        # gaps between its numbers.
        steps = [-step for step in value.stride()]
        layout = sorted(range(value.ndim), key=steps.__getitem__)
        return "tensor", str(value.dtype), layout, value.is_conj(), repr(value.tolist())
    if isinstance(value, pd.DataFrame):
        parts = [(str(name), inner(value[name])) for name in value.columns]
        return "frame", inner(list(value.index)), parts
    if isinstance(value, pd.Series):
        return "series", str(value.dtype), str(value.name), list(map(inner, value))
    if isinstance(value, dict):
        return kind.__name__, [(inner(k), inner(v)) for k, v in value.items()]
    if isinstance(value, (set, frozenset)):
        # In no order: which element was seen first says nothing.
        return kind.__name__, sorted(repr(seen(v, {})) for v in value)
    if isinstance(value, BaseException):
        fields = vars(value), value.args, getattr(value, "name", None)
        return kind.__name__, str(value), inner(fields)
    if isinstance(value, types.FunctionType):
        return "function", value.__name__, inner(value.__defaults__)
    if isinstance(value, functools.partial):
        return "partial", inner(value.args)
    if hasattr(kind, "__next__") and hasattr(kind, "gi_frame"):
        return "generator"
    if hasattr(kind, "__next__") or isinstance(
        value, (list, tuple, collections.deque, array.array, bytearray)
    ):
        return kind.__name__, [inner(v) for v in value]
    if isinstance(value, np.void):
        return "record", repr(value)
    if isinstance(value, enum.Enum):
        return kind.__name__, value.name, value.label
    slots = [getattr(value, name, "unset") for name in ("x", "parts")]
    return kind.__name__, inner(slots), inner(getattr(value, "__dict__", {}))


def outcome(function, n):
    """``(what it returned or raised, what it printed, its arguments after)``."""
    given = arguments(n)
    printed = io.StringIO()
    buffer(0)
    with contextlib.redirect_stdout(printed), warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        try:
            result = function(*given)
        except LoopError:
            raise
        except Exception as error:  # noqa: BLE001 - compared
            # What was collected and printed until then is another question: a
            # write is made when the passes of its piece have run.
            notes = " ".join(getattr(error, "__notes__", ()))
            return ("raised", type(error).__name__, str(error)), None, None, [notes, ""]
    told = [str(one.message) for one in w]
    # A failed comparison is the error, so no message may hide in one.
    known = {}
    try:
        told.append(seen((result, given[1:]), _Always()))
    except RecursionError:
        told.append("something that holds itself")
    return seen(result, known), printed.getvalue(), seen(given[1:], known), told


class _Always(dict):
    """In the place of ``known``: no object is said to be one seen before."""

    def __setitem__(self, key, value):
        if len(self) > 5000:
            raise RecursionError
        super().__setitem__(len(self), value)


@dataclasses.dataclass
class Found:
    seed: int
    text: str
    ordinary: object
    divided: object
    refused: str = ""
    copied: bool = False
    warned: str = ""

    @property
    def same(self):
        return self.ordinary == self.divided


def run(seed, n=4, cores=2):
    # Half of the programs raise an error at once, and are soon done with: of
    # most seeds another is tried. One in eight is taken as it comes.
    for attempt in range(6 if seed % 8 else 1):
        text = program(seed, attempt)
        function = compiled(seed, text)
        *ordinary, (*_, plain) = outcome(function, n)
        if ordinary[0][0] != "raised":
            break
    try:
        *divided, (*told, values) = outcome(
            cluster(parallel=True, cores=cores)(function), n
        )
    except LoopError as error:
        return Found(seed, text, ordinary, None, refused=str(error))
    # What a divided loop says: of a change that it loses, and of an error that
    # came from a write, which no ``try`` in the loop can catch.
    warned = [one for one in told if "the loop changed" in one or "outside any" in one]
    # An object from before the loop that is collected comes back as a copy.
    copied = values == plain and ordinary[1] == divided[1] and _KEEPS_ITEM.search(text)
    return Found(
        seed, text, ordinary, divided, copied=bool(copied), warned=" ".join(warned)
    )


_KEEPS_ITEM = re.compile(r"append\(o\)|= \[?o\b|out = (?:(?! for ).)*\bo\b")


def kind_of(message):
    """A refusal without its names and numbers, to count the kinds."""
    message = re.sub(r"^.*?the loop at line \d+: |^f \(.*?\): ", "", message)
    message = re.sub(r"`[^`]*`|\d+", "_", message)
    return re.sub(r"\(an? [^)]*\)", "(_)", message)[:110]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=0, help="of the first program")
    parser.add_argument("--show", type=int, default=5, help="how many to print")
    options = parser.parse_args()
    configure(cluster_type="local", cluster_host=None)
    tally = collections.Counter()
    kinds = collections.defaultdict(list)
    shown = 0
    for seed in range(options.seed, options.seed + options.count):
        found = run(seed)
        if found.refused:
            tally["refused"] += 1
            kinds["refused: " + kind_of(found.refused)].append(seed)
        elif found.same:
            raised = found.ordinary[0][0] == "raised"
            tally["the same error" if raised else "the same result"] += 1
        elif found.copied:
            tally["the same, with a copy of an item"] += 1
        else:
            if found.warned:
                kinds["said: " + kind_of(found.warned)].append(seed)
            word = "different, and says so" if found.warned else "DIFFERENT"
            tally[word] += 1
            if not found.warned and shown < options.show:
                shown += 1
                print(f"--- seed {seed}\n{found.text}")
                print(f"ordinary: {found.ordinary}\ndivided:  {found.divided}\n")
            elif not found.warned:
                print(f"--- seed {seed}")
    for word, count in tally.most_common():
        print(f"{count:7} {word}")
    for kind, seeds in sorted(kinds.items(), key=lambda pair: -len(pair[1])):
        print(f"{len(seeds):7} as in {seeds[0]}: {kind}")
    return int(tally["DIFFERENT"] > 0)


if __name__ == "__main__":
    # Under its own name, which a worker can import.
    from tests.property import random_loops

    sys.exit(random_loops.main())
