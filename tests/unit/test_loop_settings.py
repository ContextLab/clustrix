"""Process-wide settings no table entry names: seen around a piece's loop.

``__cx_probes`` reads what libraries keep for the whole process. A loop that
changes one, or a caller that has set one its workers have not, runs in
order. Real libraries, real interpreters.
"""

import pytest

from clustrix import parallelize
from tests.property.differential import run_cases
from tests.property.loop_corpus import Loop, as_case

HELPERS = {}
exec(compile(parallelize._HELPERS_SOURCE, "<helpers>", "exec"), HELPERS)

XS = "ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)\n"

#: What the caller set before the call and a worker's own process has not.
SET_BY_THE_CALLER = {
    "calendar": """
import calendar

def f(xs):
    out = []
    for x in xs:
        out.append(calendar.weekheader(x))
    return out

GIVEN = ARGS
def ARGS():
    calendar.setfirstweekday(6)
    return GIVEN()

def observe():
    calendar.setfirstweekday(0)
""",
    "torch": """
import torch

def f(xs):
    out = []
    for x in xs:
        w = torch.ones(2, requires_grad=True)
        out.append((w * x).requires_grad)
    return out

GIVEN = ARGS
def ARGS():
    torch.set_grad_enabled(False)
    return GIVEN()

def observe():
    torch.set_grad_enabled(True)
""",
    "sklearn": """
import sklearn
from sklearn.preprocessing import StandardScaler

def f(xs):
    out = []
    for x in xs:
        try:
            StandardScaler().fit([[float("inf")], [x]])
            out.append("accepted")
        except ValueError:
            out.append("refused")
    return out

GIVEN = ARGS
def ARGS():
    sklearn.set_config(assume_finite=True)
    return GIVEN()

def observe():
    sklearn.set_config(assume_finite=False)
""",
}

#: What the loop itself sets, through a store no call shows.
SET_BY_THE_LOOP = {
    "logging": """
import logging

def f(xs):
    out = []
    for x in xs:
        logging.getLogger(__name__).propagate = False
        out.append(x)
    return out

observe = lambda: logging.getLogger(__name__).propagate
""",
    "matplotlib": """
import matplotlib

def f(xs):
    out = []
    for x in xs:
        matplotlib.rcParams["lines.linewidth"] = x
        out.append(x)
    return out

def observe():
    found = matplotlib.rcParams["lines.linewidth"]
    matplotlib.rcParams["lines.linewidth"] = 1.5
    return found
""",
}


@pytest.mark.parametrize("loops", [SET_BY_THE_CALLER, SET_BY_THE_LOOP])
@pytest.mark.parametrize("library", ["calendar", "torch", "sklearn", "logging"])
def test_a_setting_that_differs_keeps_the_loop_in_order(library, loops):
    if library not in loops:
        pytest.skip("not in this table")
    pytest.importorskip(library)
    found = run_cases(
        [as_case(Loop(library, XS + loops[library], True, "-"))], shards=1
    )[0]
    print(found.direct, found.divided, found.said, sep="\n")
    assert not found.direct.startswith("harness error"), found.direct
    assert not found.differs, found.shares
    assert found.fell_back


def test_matplotlib_s_parameters_are_compared_around_the_loop():
    pytest.importorskip("matplotlib")
    found = run_cases(
        [as_case(Loop("mpl", XS + SET_BY_THE_LOOP["matplotlib"], True, "-"))], shards=1
    )[0]
    print(found.direct, found.divided, found.said, sep="\n")
    assert not found.differs, found.shares
    assert found.fell_back


def test_a_process_that_set_nothing_has_the_defaults():
    """The table's defaults are the libraries': otherwise every loop would
    load, in its workers, each module the caller happens to have loaded."""
    import subprocess
    import sys
    import textwrap

    script = """
import calendar, logging, socket, zoneinfo
for name in ("numpy", "numpy.polynomial", "scipy.special", "matplotlib.pyplot",
             "sklearn", "torch", "torch.distributions"):
    try:
        __import__(name)
    except ImportError:
        pass
from clustrix import parallelize
space = {}
exec(compile(parallelize._HELPERS_SOURCE, "<helpers>", "exec"), space)
found = space["__cx_probes"]()
assert ("calendar", "firstweekday") in found
print({k: v for k, v in found.items() if v[1] is not None and v[0] != v[1]})
"""
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", textwrap.dedent(script)],
        capture_output=True,
        text=True,
    )
    print(done.stdout, done.stderr)
    assert done.stdout.strip() == "{}"


def test_only_what_changed_is_named():
    import logging

    before = HELPERS["__cx_probes"]()
    assert HELPERS["__cx_probes_changed"](before) == []
    logging.getLogger("cx.settings.changed").setLevel(logging.ERROR)
    # Of a library that was loaded already: the loop's doing, too.
    logging.getLogger("pytest.settings").setLevel(logging.ERROR)

    assert HELPERS["__cx_probes_changed"](before) == [
        "the logger 'cx.settings.changed'",
        "the logger 'pytest.settings'",
    ]


def test_a_logger_a_library_made_as_it_was_loaded_is_its_own():
    """Loading a library in the loop (its first use) sets up its loggers."""
    import subprocess
    import sys

    script = """
import logging
from clustrix import parallelize
space = {}
exec(compile(parallelize._HELPERS_SOURCE, "<helpers>", "exec"), space)
before = space["__cx_probes"]()
assert ("", "modules") in before and "hypothesis" not in before["", "modules"][0]
import hypothesis
logging.getLogger("hypothesis.made").addHandler(logging.NullHandler())
print(space["__cx_probes_changed"](before))
"""
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    print(done.stdout, done.stderr)
    assert done.stdout.strip() == "[]"


def test_a_caller_with_settings_of_its_own_still_divides():
    """matplotlib's are sent to the pieces, and a worker's own put back
    after: that was read as a change the loop had made."""
    pytest.importorskip("matplotlib")
    source = """
import matplotlib

def f(xs):
    out = []
    for x in xs:
        out.append((x, matplotlib.rcParams["font.size"]))
    return out

GIVEN = ARGS
def ARGS():
    matplotlib.rcParams["font.size"] = 17.0
    return GIVEN()

observe = lambda: matplotlib.rcParams.update({"font.size": 10.0})
"""
    found = run_cases([as_case(Loop("own", XS + source, True, "-"))], shards=1)[0]
    print(found.direct[:200], "\n", found.divided[:200], "\n", found.said)
    assert not found.differs and "(1, 17.0)" in found.direct
    assert not found.fell_back
