"""Loops for the differential runner: generated ones that keep the rules in
``docs/source/parallel_loops.rst``, and ones that break a rule each.

A case is a module of its own that defines ``f``, ``ARGS()`` (the arguments of
the call) and ``observe()`` (what to look at outside the returned value).
:func:`generated` builds a rule-abiding loop from a seed; the divided run has
to equal the direct one. :data:`MISTAKES` holds loops with a mistake that a
check looks for, and the words of the message that has to come. Nothing here
runs a loop: :mod:`tests.property.differential` does.
"""

import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass
class Case:
    """One module to run: its name, its source and a sibling module's."""

    name: str
    source: str
    sibling: Optional[Tuple[str, str]] = None  # (module name, source)
    needs: Optional[str] = None  # an optional package it imports
    cores: int = 4


#: (the loop's target and iterable, the names a pass can use as a number)
_HEADS: List[Tuple[str, List[str]]] = [
    ("x in xs", ["x"]),
    ("i, x in enumerate(xs)", ["i", "x"]),
    ("i in range(len(xs))", ["i", "xs[i]"]),
    ("a, b in zip(xs, reversed(xs))", ["a", "b"]),
    ("(i, x), k in zip(enumerate(xs), 'abcdefghijklmnop')", ["i", "x", "ord(k)"]),
    ("x in (v * 2 for v in xs)", ["x"]),
    ("i, row in enumerate(TABLE.tolist())", ["i", "row[0]", "sum(row)"]),
    ("x in sorted(set(xs), reverse=True)", ["x"]),
    ("x in np.arange(6) * 1.5", ["x"]),
    ("k, x in {n: n * n for n in xs}.items()", ["k", "x"]),
]

#: (what is made before the loop, the collecting statement, what is returned).
#: ``@`` stands for an expression and ``#`` for an integer.
_COLLECTORS: List[Tuple[str, str, str]] = [
    ("C = []", "C.append(@)", "C"),
    ("C = []", "C.append((#, @))", "C"),
    ("C = [None]", "C.extend([@, str(#)])", "C"),
    ("C = []", "C += [@]", "C"),
    ("C = set()", "C.add(# % 5)", "C"),
    ("C = {}", "C[#] = @", "C"),
    ("C = {}", "C[f'k{#}'] = [@]", "C"),
    ("C = collections.defaultdict(list)", "C[# % 3].append(@)", "dict(C)"),
    ("C = collections.Counter()", "C[# % 4] += 1", "C"),
    ("C = 0.0", "C += @", "C"),
    ("C = 1.0", "C *= 1 + (@) / 1e6", "C"),
    ("C = np.zeros(20)", "C[# % 20] = @", "C"),
    ("C = np.zeros((20, 2))", "C[# % 20, 1:] = @", "C"),
    ("C = np.zeros(7)", "C[# % 7] += @", "C"),
    ("C = pd.DataFrame({'v': np.zeros(20)})", "C.loc[# % 20, 'v'] = float(@)", "C"),
    ("C = pd.DataFrame({'v': range(3)})", "C[f'c{#}'] = float(@)", "C"),
    ("C = {n: {} for n in range(5)}", "C[# % 5]['last'] = @", "C"),
]

_EXPRESSIONS = [
    "v",
    "v * scale",
    "v ** 2 - 1",
    "helper(v)",
    "float(np.sqrt(abs(v)))",
    "round(np.random.default_rng(int(abs(v))).normal(), 9)",
    "sum(w * v for w in range(3))",
    "(lambda q: q + scale)(v)",
    "Model(scale).score(v)",
]

#: Statements a pass may hold before it collects. ``v`` is a number.
_STATEMENTS = [
    "print('pass', v)",
    "print(v, end=' ')",
    "if v == 3:\n    continue",
    "try:\n    v = 12 / (v - 2)\nexcept ZeroDivisionError as error:\n    print(error)",
    "for step in range(4):\n    if step > v:\n        break\n    v += step",
    "with contextlib.suppress(KeyError):\n    v = {0: 7}[v]",
    "left, right = v, scale\nv = left - right",
    "random.seed(int(abs(v)))\nv = v + random.random()",
    "own = [v]\nown.append(scale)\nv = sum(own)",
    "def local(q, by=scale):\n    return q * by\nv = local(v)",
    "while v > 50:\n    v -= 7",
    "warnings.warn(f'saw {v}')",
    "if v == 9:\n    raise ValueError(f'too large: {v}')",
]

_MODULE = """
import collections, contextlib, random, warnings
import numpy as np
import pandas as pd

TABLE = np.arange(12).reshape(4, 3)

class Model:
    def __init__(self, scale):
        self.scale = scale
    def score(self, v):
        return self.scale * v + 0.5

def helper(v):
    return v * 0.1 + len(TABLE)
"""


def _indented(text: str, by: int) -> List[str]:
    return [" " * by + line for line in text.split("\n")]


def generated(seed: int) -> Case:
    """A loop that keeps the rules, the same one for the same seed."""
    choose = random.Random(seed)
    head, numbers = choose.choice(_HEADS)
    comprehension = choose.random() < 0.15
    lines = ["def f(xs, scale=3):"]
    if comprehension:
        value = choose.choice(_EXPRESSIONS).replace("v", choose.choice(numbers))
        kept = f" if {choose.choice(numbers)} != 2" if choose.random() < 0.5 else ""
        made = choose.choice(
            ["[@ for &]", "{str(@) for &}", "np.array([@ for &])", "{str(@): 1 for &}"]
        )
        lines.append(f"    return {made.replace('@', value).replace('&', head + kept)}")
    else:
        picked = choose.sample(_COLLECTORS, choose.randint(1, 3))
        returned = []
        for number, (made, _, result) in enumerate(picked):
            lines += _indented(made.replace("C", f"c{number}", 1), 4)
            returned.append(result.replace("C", f"c{number}"))
        lines += [f"    for {head}:", f"        v = {choose.choice(numbers)}"]
        for statement in choose.sample(_STATEMENTS, choose.randint(0, 3)):
            lines += _indented(statement, 8)
        for number, (_, write, _) in enumerate(picked):
            write = write.replace("C", f"c{number}", 1)
            write = write.replace("@", choose.choice(_EXPRESSIONS))
            write = write.replace("#", "int(v)")
            guard = choose.random()
            if guard < 0.2:
                lines += [f"        if {choose.choice(numbers)} != 1:"]
                lines += _indented(write, 12)
            elif guard < 0.3:
                lines += ["        with contextlib.suppress(KeyError):"]
                lines += _indented(write, 12)
            else:
                lines += _indented(write, 8)
        lines.append(f"    return {', '.join(returned)}")
    size = choose.randint(0, 14)
    arguments = [choose.randint(0, 9) for _ in range(size)]
    source = (
        _MODULE
        + "\n"
        + "\n".join(lines)
        + f"\n\nARGS = lambda: ({arguments!r},)\nobserve = lambda: None\n"
    )
    return Case(
        name=f"cx_generated_{seed}",
        source=source,
        needs="pandas",
        cores=choose.choice([1, 3, 4]),
    )


def _mistake(body: str, arguments: str = "[1, 2, 3, 4, 5]") -> str:
    return (
        f"{_MODULE}\nRNG = np.random.default_rng(3)\n\n{body.strip()}\n\n"
        f"ARGS = lambda: ({arguments},)\nobserve = lambda: None\n"
    )


#: name -> (the module, words of the message). At least one for every check.
MISTAKES: Dict[str, Tuple[str, str]] = {
    "carried": (
        _mistake("""
def f(xs):
    n, out = 0, []
    for x in xs:
        n = n + x
        out.append(n)
    return out
"""),
        "carried from one pass to the next",
    ),
    "carried_under_with": (
        _mistake("""
def f(xs):
    out = []
    for x in xs:
        with contextlib.suppress(ZeroDivisionError):
            v = 1 / (x - 3)
        out.append(v)
    return out
"""),
        "has no value in this pass",
    ),
    "leaves_early": (
        _mistake("""
def f(xs):
    out = []
    for x in xs:
        if x == 3:
            break
        out.append(x)
    return out
"""),
        "`break` ends the loop early",
    ),
    "reads_what_it_collects": (
        _mistake("""
def f(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out
"""),
        "reads `out` and also collects into it",
    ),
    "unseeded": (
        _mistake("""
def f(xs):
    return [x + np.random.rand() for x in xs]
"""),
        "global generator of `numpy.random`",
    ),
    "unseeded_in_a_helper": (
        _mistake("""
def noise():
    return random.gauss(0, 1)
def f(xs):
    return [x + noise() for x in xs]
"""),
        "global generator of `random`",
    ),
    "shared_generator": (
        _mistake("""
def f(xs):
    return [x + RNG.normal() for x in xs]
"""),
        "draws random numbers from the global `RNG` (a Generator)",
    ),
    "array_changed": (
        _mistake(
            """
def f(a):
    out = []
    for row in a:
        row /= row.sum()
        out.append(row.max())
    return out
""",
            "np.arange(1.0, 13.0).reshape(4, 3)",
        ),
        "(a ndarray), which was made before the loop",
    ),
    "dict_changed_by_another_name": (
        _mistake("""
SEEN = {}
def f(xs):
    out = []
    for x in xs:
        seen = SEEN
        seen[x] = seen.get(x, 0) + 1
        out.append(seen[x])
    return out
"""),
        "the global `SEEN` (a dict)",
    ),
    "read_after_the_loop": (
        _mistake("""
def f(xs):
    for x in xs:
        last = x * 2
    return last
"""),
        "read outside it",
    ),
    "not_picklable": (
        _mistake("""
def f(xs):
    out = []
    for x in xs:
        out.append(v for v in range(x))
    return len(out)
"""),
        "cannot be pickled",
    ),
}
