"""Format examples for the corpus (see tests/property/loop_corpus.py)."""

from tests.property.loop_corpus import Loop

LOOPS = [
    Loop(
        name="example_squares",
        divisible=True,
        why="each square depends only on its item",
        source="""
def f(values):
    squares = []
    for v in values:
        squares.append(v * v)
    return squares

ARGS = lambda: (list(range(40)),)
observe = lambda: None
""",
    ),
    Loop(
        name="example_running_mean",
        divisible=False,
        why="each mean reads the running total earlier items left",
        source="""
STATE = {"total": 0.0, "n": 0}

def f(values):
    means = []
    for v in values:
        STATE["total"] += v
        STATE["n"] += 1
        means.append(STATE["total"] / STATE["n"])
    return means

ARGS = lambda: ([float(k) for k in range(40)],)
observe = lambda: dict(STATE)
""",
    ),
]
