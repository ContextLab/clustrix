"""``clustrix.loop_calls``: what a loop's calls do, read before it is divided.

Real functions, resolved against real objects (a logger, a NumPy
generator, an lru_cache, a file); nothing is simulated. Each test prints
the report so a failure shows what was found.
"""

import ast
import functools
import inspect
import json
import logging
import textwrap
from pathlib import Path

import numpy as np
import pytest

from clustrix import loop_calls, parallelize

LOG = logging.getLogger("test_loop_calls")
RNG = np.random.default_rng(0)


@functools.lru_cache(maxsize=None)
def table():
    return []


def fills_a_cached_list(x):
    t = table()
    t.append(x)
    return len(t)


def reads_its_callers_globals(x):
    return inspect.currentframe().f_back.f_globals


def raises_the_level(x):
    LOG.setLevel(LOG.level + 1)
    return LOG.level


def appends_to_a_file(x, path):
    with open(path, "a") as handle:
        handle.write(f"{x}\n")


def nested(x, depth):
    return nested(x, depth - 1) if depth else fills_a_cached_list(x)


def level0(x):
    return level1(x)


def level1(x):
    return level2(x)


def level2(x):
    return level3(x)


def level3(x):
    return level4(x)


def level4(x):
    return x


def line_of(func, offset=1):
    """The line ``offset`` lines below ``func``'s ``def``."""
    return inspect.getsourcelines(func)[1] + offset


class Carrier:
    def call(self, x):
        return raises_the_level(x)


CARRIER = Carrier()
CALLS = {"h": raises_the_level}
PARTIAL = functools.partial(raises_the_level)


def report(call, env=None):
    """The report for a loop ``for x in xs: out.append(<call>)``."""
    source = textwrap.dedent(f"""
        for x in xs:
            out.append({call})
        """)
    loop = ast.parse(source).body[0]
    sites = tuple(
        site for site in loop_calls.sites(loop.body) if site.path[0] != ("name", "out")
    )
    calls = loop_calls.classify(
        sites,
        report,
        {"xs": [1, 2], **(env or {})},
        parallelize._stored([loop]),
        loop_calls.local_definitions(loop.body),
        loop_calls.local_imports(loop.body),
    )
    print(call, "->", calls, "| not witnessed because:", calls.why_not_witnessed())
    return calls


def test_the_table_lists_no_name_in_two_tiers():
    data = json.loads(
        (Path(loop_calls.__file__).with_name("library_calls.json")).read_text()
    )
    seen = {}
    for tier in loop_calls.TIERS:
        for name in data[tier]:
            assert seen.setdefault(name, tier) == tier, (name, seen[name], tier)


@pytest.mark.parametrize(
    "name, tier",
    [
        ("numpy.add", "safe"),
        ("numpy.random._generator.Generator.normal", "safe"),
        ("numpy.seterr", "stateful"),
        ("numpy.save", "effects"),
        ("os.path.join", "safe"),
        ("os.remove", "effects"),
        ("logging.Logger.info", "safe"),
        ("logging.Logger.setLevel", "stateful"),
        ("matplotlib.pyplot.plot", "stateful"),
        ("matplotlib.pyplot.savefig", "effects"),
        ("builtins.print", "safe"),
        ("builtins.open", "effects"),
        ("somebody_elses_package.compute", None),
    ],
)
def test_the_longest_listed_prefix_decides(name, tier):
    assert loop_calls.tier_of(name) == tier


def test_a_project_function_is_read_and_a_cache_in_front_of_it_is_seen_through():
    calls = report("fills_a_cached_list(x)")

    assert calls == loop_calls.Calls()
    assert calls.why_not_witnessed() is None


def test_a_frame_lookup_is_stateful():
    calls = report("reads_its_callers_globals(x)")

    line = line_of(reads_its_callers_globals)
    assert calls.stateful == [f"line {line}: inspect.currentframe()"]
    assert calls.why_not_witnessed() is None


@pytest.mark.parametrize(
    "call", ["raises_the_level(x)", "CARRIER.call(x)", "CALLS['h'](x)", "PARTIAL(x)"]
)
def test_a_logger_method_is_named_by_the_class_that_defines_it(call):
    """Through a method of a project object, a dict of callables and a
    partial too: each is resolved to the helper and read."""
    calls = report(call)

    line = line_of(raises_the_level)
    assert calls.stateful == [f"line {line}: logging.Logger.setLevel()"]


def test_a_root_logger_is_named_by_logger_not_its_own_class():
    calls = report("ROOT.setLevel(1)", {"ROOT": logging.getLogger()})

    assert calls.stateful == ["line 3: logging.Logger.setLevel()"]


def test_writing_a_file_has_effects_and_is_not_witnessed(tmp_path):
    calls = report("appends_to_a_file(x, path)", {"path": tmp_path / "f.txt"})

    line = line_of(appends_to_a_file)
    assert calls.effects == [
        f"line {line}: builtins.open()",
        f"line {line + 1}: handle.write()",
    ]
    assert calls.why_not_witnessed() == (
        f"line {line}: builtins.open() has effects outside the process"
    )


def test_a_library_function_the_table_does_not_list_is_unknown():
    import email.utils

    calls = report("email.utils.formatdate()", {"email": email})

    assert calls.unknown == ["line 3: email.utils.formatdate()"]
    assert "is not in clustrix's table" in calls.why_not_witnessed()


def test_a_function_held_by_a_variable_of_the_loop_is_unresolved():
    source = "for f in fs:\n    out.append(f(1))\n"
    loop = ast.parse(source).body[0]
    calls = loop_calls.classify(
        loop_calls.sites(loop.body)[1:],
        report,
        {"fs": [abs]},
        parallelize._stored([loop]),
        set(),
        {},
    )
    print(calls)

    assert calls.unresolved == ["line 2: f()"]


def test_a_method_on_a_value_made_in_the_loop_counts_by_its_name():
    calls = report("x.bit_length()")
    assert calls == loop_calls.Calls()

    calls = report("str(x).write(1)")
    assert calls.effects == ["line 3: write()"]


def test_reading_stops_at_the_depth_limit_and_says_so():
    calls = report("nested(x, 10)")
    assert calls == loop_calls.Calls(), "a function calling itself is read once"

    calls = report("level0(x)")

    line = line_of(level3)
    assert calls.unresolved == [
        f"line {line}: level4() (not read: more than 4 calls deep)"
    ]


def test_a_function_without_source_is_unresolved_and_says_so():
    namespace = {}
    exec(
        compile("def made(x):\n    return x\n", "<made>", "exec"), namespace
    )  # nosec B102
    calls = report("made(x)", {"made": namespace["made"]})

    assert calls.unresolved == ["line 3: made() (its source is not available)"]


@pytest.mark.parametrize(
    "call, name",
    [
        ("os.getpid()", "os.getpid"),
        ("time.time()", "time.time"),
        ("id(x)", "builtins.id"),
        ("uuid.uuid4()", "uuid.uuid4"),
    ],
)
def test_a_call_whose_value_varies_by_process_or_moment_gets_no_witness(call, name):
    """The witness compares what an iteration wrote in two processes. A
    process id, a clock or ``id()`` differs there by itself: with one, every
    loop that records it (``(value, os.getpid())``) was run in order for no
    reason, and the test suite's own pid-labelled loops failed."""
    import os
    import time
    import uuid

    calls = report(call, {"os": os, "time": time, "uuid": uuid})

    assert calls.varies == [f"line 3: {name}()"]
    assert calls.why_not_witnessed() == (
        f"line 3: {name}() returns something else in each process or at each call"
    )


@pytest.mark.parametrize(
    "call, name",
    [
        ("os.getcwd()", "os.getcwd"),
        ("os.getenv('CUDA_VISIBLE_DEVICES')", "os.getenv"),
        ("os.environ.get('CUDA_VISIBLE_DEVICES')", "os.environ.get"),
        ("os.path.abspath(x)", "os.path.abspath"),
        ("os.path.realpath(x)", "os.path.realpath"),
        ("pathlib.Path.cwd()", "pathlib.Path.cwd"),
        ("socket.gethostname()", "socket.gethostname"),
        ("platform.node()", "platform.node"),
    ],
)
def test_a_call_that_reads_where_its_piece_runs_gets_no_witness(call, name):
    """Each piece of an ssh or slurm loop runs in its own job directory,
    possibly on its own node, with its own ``CUDA_VISIBLE_DEVICES``. A loop
    that records ``os.getcwd()`` therefore wrote something else when piece
    k re-ran piece k+1's first item than piece k+1 did, and was run whole
    (``test_cluster_splits_loops_over_ssh`` caught it: 4 jobs, not 3)."""
    import os
    import pathlib
    import platform
    import socket

    namespace = {"os": os, "pathlib": pathlib, "platform": platform}
    calls = report(call, {**namespace, "socket": socket})

    assert calls.varies == [f"line 3: {name}()"]


def body_report(body, env=None):
    """The report for ``for x in xs:`` followed by ``body`` (indented)."""
    source = "for x in xs:\n" + textwrap.indent(textwrap.dedent(body), "    ")
    loop = ast.parse(source).body[0]
    calls = loop_calls.classify(
        loop_calls.sites(loop.body),
        report,
        {"xs": [1, 2], **(env or {})},
        parallelize._stored([loop]),
        loop_calls.local_definitions(loop.body),
        loop_calls.local_imports(loop.body),
    )
    print(source, "->", calls, "| not witnessed because:", calls.why_not_witnessed())
    return calls


@pytest.mark.parametrize(
    "body, name",
    [
        ("import os\nos.getcwd()\n", "os.getcwd"),
        ("import os as system\nsystem.getpid()\n", "os.getpid"),
        ("import os.path\nos.getcwd()\n", "os.getcwd"),
        ("from os import getcwd\ngetcwd()\n", "os.getcwd"),
        ("from os import getcwd as here\nhere()\n", "os.getcwd"),
    ],
)
def test_a_module_the_loop_imports_itself_is_resolved(body, name):
    """``import os`` inside the loop binds a name the loop's variables do
    not hold yet. Treated as unknowable, ``os.getcwd()`` was a method of an
    unknown value, looked up by its name alone and passed as safe: the
    ssh test's loop, which records ``os.getcwd()`` after an ``import os``
    in its body, was witnessed and run whole."""
    calls = body_report(body)

    assert calls.varies == [f"line 3: {name}()"]


def test_a_name_the_loop_binds_otherwise_too_is_not_taken_for_the_import():
    calls = body_report("import os\nos = x\nos.getcwd()\n")

    assert calls.varies == []
    assert calls.why_not_witnessed() is None or "os.getcwd" not in str(calls.varies)


def test_a_module_not_loaded_is_unresolved_not_imported():
    import sys

    name = "clustrix_no_such_module_is_loaded"
    calls = body_report(f"import {name}\n{name}.run()\n")

    assert name not in sys.modules
    assert calls.unresolved == [f"line 3: {name}.run()"]


def imports_and_asks_where():
    import os

    return os.getcwd()


def test_a_module_a_project_function_imports_is_resolved():
    calls = report(
        "imports_and_asks_where()", {"imports_and_asks_where": imports_and_asks_where}
    )

    assert calls.varies and calls.varies[0].endswith("os.getcwd()"), calls


def test_numpy_and_a_generator_s_methods_are_safe():
    calls = report("np.add(x, RNG.normal())")

    assert calls == loop_calls.Calls()
