"""``clustrix.loop_calls``: what a loop's calls do, read before it is divided.

Real functions, resolved against real objects (a logger, a NumPy
generator, an lru_cache, a file); nothing is simulated. Each test prints
the report so a failure shows what was found.
"""

import ast
import collections
import dataclasses
import enum
import functools
import inspect
import itertools
import json
import logging
import operator
import os
import random
import re
import tempfile
import textwrap
import threading
import typing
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
    calls = loop_calls.classify_calls(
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
        # Was "safe": measured, a divided loop's records went to the
        # workers' handlers and never reached the caller's (logs tier).
        ("logging.Logger.info", "logs"),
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


@pytest.mark.parametrize(
    "name, tier",
    [
        # Review E, E5 (probe p11): reading a setting every piece is given
        # as the caller's (E2) is a read, not a change of the process; it
        # kept ``out.append(sys.getrecursionlimit())`` in order.
        ("sys.getrecursionlimit", "safe"),
        ("sys.get_int_max_str_digits", "safe"),
        # Setting them is still a change no check reads.
        ("sys.setrecursionlimit", "stateful"),
        ("sys.set_int_max_str_digits", "stateful"),
    ],
)
def test_reading_a_carried_sys_setting_is_a_read(name, tier):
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
    calls = loop_calls.classify_calls(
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
        ("uuid.uuid4()", "uuid.uuid4"),
    ],
)
def test_a_call_whose_value_varies_by_process_or_moment_gets_no_witness(call, name):
    """The witness compares what an iteration wrote in two processes. A
    process id or a clock differs there by itself: with one, every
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
    calls = loop_calls.classify_calls(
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


# -- Fail closed (the coordinator's scan of layer A) ---------------------
#
# Each of these was passed as safe before: a wrong "safe" lets the witness
# re-run an iteration whose effects happen twice, or compare state that no
# longer means what it did. Every unknown must refuse.


@pytest.mark.parametrize(
    "call", ["x.frobnicate()", "str(x).replace('a', 'b')", "x.fit(xs)", "x.get(1)"]
)
def test_a_method_of_a_value_the_loop_makes_is_unresolved_unless_known_pure(call):
    """``x`` is the loop's own value, of a type unknown before it runs.
    ``replace`` is ``str.replace`` and ``Path.replace`` (a rename); ``get``
    is ``dict.get`` and a requests Session's GET."""
    calls = report(call)

    assert calls.unresolved, calls
    assert "cannot be resolved" in calls.why_not_witnessed()


@pytest.mark.parametrize("call", ["str(x).strip()", "x.bit_length()", "[x].count(1)"])
def test_a_method_known_pure_by_name_passes(call):
    assert report(call) == loop_calls.Calls()


def test_a_method_named_like_an_effect_is_one_whatever_its_receiver(tmp_path):
    """``to_*``/``read_*`` on an object: a frame's ``to_csv``."""
    calls = report("x.to_parquet(path)", {"path": tmp_path})

    assert calls.effects == ["line 3: x.to_parquet()"]


def test_a_module_function_named_with_an_effect_prefix_is_decided_by_the_table():
    pandas = pytest.importorskip("pandas")

    calls = report("pd.to_numeric(x)", {"pd": pandas})

    assert calls == loop_calls.Calls()


class MadeWithNew:
    def __new__(cls, x):
        raises_the_level(x)
        return super().__new__(cls)


class BaseThatLogs:
    def __init__(self, x):
        raises_the_level(x)


class InheritsItsInit(BaseThatLogs):
    pass


class CallsSuperInit(BaseThatLogs):
    def __init__(self, x):
        super().__init__(x)


class UsesItsOwnHelper:
    def __init__(self, x):
        self.helper(x)

    def helper(self, x):
        raises_the_level(x)


class CallsWhatItWasGiven:
    def __init__(self, f):
        self.f = f
        self.f(1)


class CallableBase:
    def __call__(self, x):
        return raises_the_level(x)


class CallableChild(CallableBase):
    pass


CALLABLE_CHILD = CallableChild()


class CountingMeta(type):
    def __call__(cls, *args):
        raises_the_level(1)
        return super().__call__(*args)


class MadeByAMetaclass(metaclass=CountingMeta):
    pass


class CachedMethod:
    @functools.lru_cache(maxsize=None)
    def level(self, x):
        return raises_the_level(x)


CACHED = CachedMethod()


@dataclasses.dataclass
class PostInit:
    x: int

    def __post_init__(self):
        raises_the_level(self.x)


def a_new_file_list():
    with open(os.devnull, "a") as handle:
        handle.write("")
    return []


@dataclasses.dataclass
class FactoryWithEffects:
    items: list = dataclasses.field(default_factory=a_new_file_list)


@dataclasses.dataclass
class PlainData:
    x: int
    items: list = dataclasses.field(default_factory=list)


class Point(typing.NamedTuple):
    x: int
    y: int


@pytest.mark.parametrize(
    "call",
    [
        "MadeWithNew(x)",
        "InheritsItsInit(x)",
        "CallsSuperInit(x)",
        "UsesItsOwnHelper(x)",
        "CALLABLE_CHILD(x)",
        "MadeByAMetaclass()",
        "CACHED.level(x)",
        "PostInit(x)",
    ],
)
def test_a_project_class_is_read_through_its_line_of_bases(call):
    """``__new__``, an inherited ``__init__``, ``super().__init__``,
    ``self.helper``, an inherited ``__call__``, a metaclass's ``__call__``,
    an lru_cache'd method, a dataclass's ``__post_init__``: each reaches
    ``LOG.setLevel``, and each was missed."""
    calls = report(call)

    line = line_of(raises_the_level)
    assert calls.stateful == [f"line {line}: logging.Logger.setLevel()"], calls


def test_a_dataclass_s_default_factory_is_classified():
    calls = report("FactoryWithEffects()")

    assert any("builtins.open" in entry for entry in calls.effects), calls


@pytest.mark.parametrize("call", ["PlainData(x)", "Point(x, x)"])
def test_a_generated_dataclass_or_namedtuple_constructor_is_safe(call):
    """No source, but only field assignment: not refused for that."""
    assert report(call) == loop_calls.Calls()


def test_calling_what_an_object_was_handed_is_unresolved():
    calls = report("CallsWhatItWasGiven(abs)")

    assert any("self.f()" in entry for entry in calls.unresolved), calls


@pytest.mark.parametrize(
    "call",
    [
        "list(map(raises_the_level, xs))",
        "list(filter(raises_the_level, xs))",
        "sorted(xs, key=raises_the_level)",
        "max(xs, key=raises_the_level)",
        "functools.reduce(raises_the_level, xs)",
        "functools.partial(raises_the_level)(x)",
        "list(itertools.starmap(raises_the_level, [(x,)]))",
        "np.vectorize(raises_the_level)(xs)",
        "textwrap.indent('a', ' ', raises_the_level)",
        "operator.methodcaller('setLevel', 1)(LOG)",
    ],
)
def test_a_callable_a_library_call_is_handed_is_classified(call):
    """The library function is safe; what it calls is not. The last two:
    ``textwrap.indent`` calls its predicate though no table lists it, and
    ``methodcaller`` calls a method by its name."""
    calls = report(call, {"functools": functools, "itertools": itertools})
    print(calls)

    assert calls.stateful or calls.unresolved, calls
    assert calls.why_not_witnessed() is not None or calls.stateful


@pytest.mark.parametrize(
    "body",
    [
        "f = abs\nsorted(xs, key=f)\n",
        "g = abs\nfunctools.reduce(g, xs)\n",
        "name = 'strip'\noperator.methodcaller(name)\n",
        "f = abs\nlist(map(f, xs))\n",
        "f = abs\nsorted(xs, **{'key': f})\n",
    ],
)
def test_a_callable_argument_that_cannot_be_resolved_makes_the_call_unresolved(body):
    calls = body_report(body, {"functools": functools, "operator": operator})

    assert calls.unresolved, calls


@pytest.mark.parametrize(
    "call",
    [
        "sorted(xs, key=lambda v: -v)",
        "isinstance(x, BaseThatLogs)",
        "np.zeros(3, dtype=np.float32)",
        "operator.methodcaller('strip')",
    ],
)
def test_a_handed_value_that_is_never_called_or_is_safe_passes(call):
    assert report(call, {"operator": operator}) == loop_calls.Calls()


@pytest.mark.parametrize(
    "name, tier",
    [
        ("io.open", "effects"),
        ("io.FileIO", "effects"),
        ("io.StringIO", "safe"),
        ("pathlib.Path.write_text", "effects"),
        ("pathlib.Path.replace", "effects"),
        ("pathlib.Path.unlink", "effects"),
        ("pathlib.Path.mkdir", "effects"),
        ("pathlib.Path.link_to", "effects"),
        ("pathlib.Path.exists", "varies"),
        ("pathlib.PurePath.joinpath", "safe"),
        ("pandas.read_csv", "effects"),
        ("pandas.io.parquet.read_parquet", "effects"),
        ("pandas.concat", "safe"),
        ("pandas.api.extensions.register_dataframe_accessor", None),
        ("torch.save", "effects"),
        ("torch.load", "effects"),
        ("torch.matmul", "safe"),
        ("torch.hub.load", "effects"),
        ("torch.utils.data.DataLoader", "effects"),
        ("torch.cuda.synchronize", None),
        ("logging.FileHandler", "effects"),
        ("logging.handlers.RotatingFileHandler", "effects"),
        # Configuring logging changes the process (the caller's root logger
        # would stay unconfigured if divided): stateful keeps the loop in
        # order, which also covers the file basicConfig(filename=) opens.
        ("logging.config.dictConfig", "stateful"),
        ("logging.basicConfig", "stateful"),
        ("logging.info", "stateful"),
        ("logging.Logger.info", "logs"),
        ("logging.getLogger", "safe"),
        ("transformers.pipeline", "effects"),
        ("transformers.AutoConfig", None),
        ("os.path.join", "safe"),
        ("os.path.exists", "varies"),
        ("glob.glob", "varies"),
    ],
)
def test_a_package_that_does_io_is_listed_function_by_function(name, tier):
    assert loop_calls.tier_of(name) == tier


def test_a_path_is_safe_to_make_and_not_to_write(tmp_path):
    calls = report("Path(x)")
    assert calls == loop_calls.Calls()

    calls = report("PATH.write_text('a')", {"PATH": tmp_path / "a.txt"})
    assert calls.effects, calls

    calls = report("PATH.exists()", {"PATH": tmp_path / "a.txt"})
    assert calls.varies, calls


def test_a_frame_s_methods_are_decided_by_name_and_class():
    pandas = pytest.importorskip("pandas")
    frame = pandas.DataFrame({"a": [1, 2]})

    assert report("DF.sum()", {"DF": frame}) == loop_calls.Calls()
    assert report("DF.to_numpy()", {"DF": frame}) == loop_calls.Calls()
    assert report("DF.to_csv('f.csv')", {"DF": frame}).effects
    assert report("DF.apply(raises_the_level)", {"DF": frame}).stateful
    assert report("DF.plot()", {"DF": frame}).why_not_witnessed() is not None


@pytest.mark.parametrize(
    "body",
    [
        "p = PREDICATES[x % 1]\ntextwrap.indent('a', ' ', p)\n",
        "p = PREDICATES[x % 1]\ntextwrap.indent('a', ' ', predicate=p)\n",
        "r = PREDICATES[x % 1]\nre.sub('a', r, 'abc')\n",
        "f = PREDICATES[x % 1]\nscipy.optimize.minimize_scalar(f)\n",
        "f = PREDICATES[x % 1]\nlist(iter(f, None))\n",
        "c = PREDICATES[x % 1]\ncollections.OrderedDict(callback=c)\n",
        "f = PREDICATES[x % 1]\njson.dumps(x, default=f)\n",
    ],
)
def test_a_listed_function_that_may_call_a_loop_variable_refuses(body):
    """The library function is listed safe, and it calls what it is handed
    (``textwrap.indent``'s predicate, ``re.sub``'s replacement, anything
    ``scipy.optimize`` is given, ``iter(f, sentinel)``, a ``callback=``):
    a callable the loop picks at run time cannot be read, so the call is
    unresolved. Before, only ``map``/``sorted``-like calls said which
    arguments they call, and these passed."""
    import collections
    import re

    import scipy.optimize

    env = {
        "PREDICATES": [bool],
        "re": re,
        "scipy": scipy,
        "collections": collections,
        "json": json,
    }
    calls = body_report(body, env)

    assert calls.unresolved, calls
    assert "cannot be resolved" in calls.why_not_witnessed()


@pytest.mark.parametrize(
    "body",
    [
        "re.sub('a', 'b', str(x))\n",
        "list(iter([x]))\n",
        "json.dumps(x)\n",
        "textwrap.indent(str(x), ' ')\n",
    ],
)
def test_a_listed_function_handed_no_callable_passes(body):
    import re

    calls = body_report(body, {"re": re, "json": json})

    assert calls == loop_calls.Calls()


def test_an_unlisted_library_function_handed_a_loop_variable_is_unknown():
    import email.utils

    calls = body_report(
        "f = PREDICATES[x % 1]\nemail.utils.formatdate(f)\n",
        {"email": email, "PREDICATES": [bool]},
    )

    # The call, then each operator on a value of untold type (x % 1, the
    # index) that may be something formatdate made: email lists none.
    assert calls.unknown[0] == "line 3: email.utils.formatdate()"
    assert calls.unknown[1:] and all(
        entry.startswith("line 2: ")
        and " on a value whose type cannot be told, which may be one "
        "email.utils.formatdate() makes (email.utils.formatdate was met at "
        "line 3)" in entry
        for entry in calls.unknown[1:]
    )
    # The operand, where it is written (review D2): ``x % 1``'s.
    assert any(entry.endswith("line 3); the value is x") for entry in calls.unknown)
    assert calls.why_not_witnessed() is not None


# -- operators: a call of the operand's class --------------------------------


def report_over(body, items, env=None):
    """The report for ``for x in items: <body>``, given the items."""
    source = "for x in items:\n" + textwrap.indent(textwrap.dedent(body), "    ")
    loop = ast.parse(source).body[0]
    calls = loop_calls.classify_calls(
        loop_calls.sites(loop.body),
        report,
        {"items": items, **(env or {})},
        parallelize._stored([loop]),
        loop_calls.local_definitions(loop.body),
        loop_calls.local_imports(loop.body),
        items=items,
    )
    print(body, "->", calls)
    return calls


def test_an_operator_on_an_item_of_a_project_class_reads_its_method():
    import _operator_model as model

    calls = report_over("y = x + 1\n", [model.LogsWhenAdded(1), model.LogsWhenAdded(2)])
    assert calls.stateful == ["line 15: logging.info()"]
    assert calls.why_not_divided() is not None


def test_sorting_items_of_a_project_class_reads_their_comparison():
    import _operator_model as model

    calls = report_over(
        "y = sorted([x, x])\n",
        [model.WritesWhenCompared(1), model.WritesWhenCompared(2)],
    )
    assert "line 24: builtins.open()" in calls.effects
    assert calls.why_not_witnessed() is not None


def test_an_operator_on_a_global_of_a_project_class_reads_its_method():
    import _operator_model as model

    calls = report_over("y = ADDER + x\n", [1, 2], {"ADDER": model.LogsWhenAdded(0)})
    assert calls.stateful == ["line 15: logging.info()"]


def test_setting_an_attribute_reads_the_class_s_setattr():
    import _operator_model as model

    calls = report_over("x.w = 1\n", [model.SetsTheLevelWhenAssigned()])
    assert calls.stateful == ["line 42: logging.Logger.setLevel()"]


def test_a_property_that_computes_and_operators_on_builtins_pass():
    import _operator_model as model

    assert report_over("y = x.doubled\n", [model.Counter(1)]) == loop_calls.Calls()
    assert (
        report_over(
            "y = (x + 1) * 2 < 3 and x in [1]\nz = {x: x}[x]\nw = f'{x}'\n", [1, 2]
        )
        == loop_calls.Calls()
    )


def test_an_operator_on_a_value_of_untold_type_counts_every_class_it_may_be():
    """``x.doubled`` is an int, but nothing before the loop says so: the
    ``+`` on it is classified against every project class the code read
    can reach. Reading Counter.doubled reached _operator_model, whose
    LogsWhenAdded.__add__ logs. Conservative by design."""
    import _operator_model as model

    calls = report_over("y = x.doubled + 1\n", [model.Counter(1)])
    assert calls.stateful == ["line 15: logging.info()"]


def test_an_operator_on_an_item_of_an_unlisted_library_class_is_unknown():
    import email.message

    message = email.message.Message()
    calls = report_over("y = x['Subject']\n", [message])
    assert calls.unknown[0] == "line 2: email.message.Message.__getitem__()"
    # And the operators on what a Message may make: email lists none.
    assert all(
        entry.startswith("line 2: ")
        and " on a value whose type cannot be told, which may be one "
        "email.message.Message" in entry
        and " was met at " in entry
        for entry in calls.unknown[1:]
    )
    assert calls.why_not_divided() is not None


def test_an_operator_on_a_library_object_made_in_the_loop_needs_an_entry():
    """``g`` is made in the loop, so its class is not known before it runs;
    networkx lists no in_place operator on what it makes (``nx.config``'s
    ``__setitem__`` changes what later calls read). This used ``x in g``
    until networkx's reading operators were listed."""
    import networkx

    calls = report_over(
        "g = networkx.Graph()\ng |= x\n", [1, 2], {"networkx": networkx}
    )
    assert calls.unknown and all(
        (
            entry.startswith("line 3: ")
            and entry.endswith(
                "which may be one networkx.Graph() makes "
                "(networkx.Graph was met at line 2); the value is g"
            )
        )
        or entry.startswith("line 3: builtins.")
        for entry in calls.unknown
    ), calls.unknown
    assert any(
        e.startswith("line 3: __ior__ on a value whose type cannot be told")
        for e in calls.unknown
    )
    assert calls.why_not_divided() is not None

    trusted = loop_calls.classify_calls(
        *_loop_arguments("g = networkx.Graph()\ng |= x\n", {"networkx": networkx}),
        trust=("networkx",),
        items=[1, 2],
    )
    assert trusted.unknown == []


def test_operators_on_numpy_and_standard_library_values_made_in_the_loop_pass():
    calls = report_over(
        "a = np.zeros(3)\nb = a + x\na += 1\nc = a[0] < 2\nd = Path('p') / str(x)\n",
        [1, 2],
        {"np": np, "Path": Path},
    )
    assert calls == loop_calls.Calls()


def _loop_arguments(body, env):
    source = "for x in items:\n" + textwrap.indent(textwrap.dedent(body), "    ")
    loop = ast.parse(source).body[0]
    return (
        loop_calls.sites(loop.body),
        report,
        {"items": [1, 2], **env},
        parallelize._stored([loop]),
        loop_calls.local_definitions(loop.body),
        loop_calls.local_imports(loop.body),
    )


class NamedPair(collections.namedtuple("NamedPair", "first second")):
    """A namedtuple subclass whose repr reads its fields."""

    def __repr__(self):
        return f"NamedPair({self.first})"


def test_reading_a_namedtuple_field_is_reading_a_tuple_item():
    """``self.first`` on a namedtuple is ``collections``' field descriptor,
    which only reads an item of the tuple. Found by the corpus: ``str(x)``
    in a loop, with such a class in reach, was refused as
    "NamedPair.first() is not in clustrix's table"."""
    calls = body_report("y = str(x)\n", {"NamedPair": NamedPair})

    assert calls == loop_calls.Calls()


# -- operators of sympy, networkx and Pillow ----------------------------------
#
# Each is listed with the groups its source was read for, and a reason
# (library_calls.json "operators"). The corpus's four sympy loops ran in
# order because "__str__ on what it makes" was not listed.


@pytest.mark.parametrize(
    "library, operator, listed",
    [
        ("sympy.core.symbol.Symbol", "__add__", True),
        ("sympy.simplify", "__hash__", True),
        ("sympy.matrices.dense.MutableDenseMatrix", "__getitem__", True),
        # Matrix.__setitem__ changes the matrix: in_place is not listed.
        ("sympy.matrices.dense.MutableDenseMatrix", "__setitem__", False),
        ("networkx.classes.graph.Graph", "__getitem__", True),
        ("networkx.clustering", "__round__", True),
        # nx.config["..."] = ... changes what every later call reads.
        ("networkx.utils.configs.Config", "__setitem__", False),
        ("PIL.Image.Image", "__eq__", True),
        # ImageSequence.Iterator.__getitem__ seeks the image to a frame.
        ("PIL.ImageSequence.Iterator", "__getitem__", False),
        ("PIL.Image.Image", "__exit__", False),
    ],
)
def test_the_operators_listed_for_sympy_networkx_and_pillow(library, operator, listed):
    assert loop_calls.operator_is_listed(library, operator) is listed


def test_every_library_listed_by_groups_gives_its_reason():
    table = json.loads(
        (Path(loop_calls.__file__).parent / "library_calls.json").read_text()
    )
    for library in ("sympy", "networkx", "PIL"):
        entry = table["operators"][library]
        print(library, entry)
        assert entry["reason"] and entry["groups"]


# -- found by mutmut on loop_calls.py ------------------------------------------
#
# Each test below failed on a mutant of ``loop_calls`` that every other test
# passed: the route it names was not exercised, or only its outcome and not
# the entry it writes was checked.


class OwnMethod:
    def f(self, x):
        return x


OWN = OwnMethod()
# The object's own attribute, not the class's pure method, is what is called.
OWN.f = raises_the_level


class LoggerSubclass(logging.Logger):
    pass


SUB_LOGGER = LoggerSubclass("test_loop_calls.sub")
LEVEL_SET = f"line {line_of(raises_the_level)}: logging.Logger.setLevel()"


def test_an_attribute_the_object_holds_itself_is_read_not_its_class_s_method():
    assert report("OWN.f(x)") == loop_calls.Calls(stateful=[LEVEL_SET])


def test_a_library_method_reached_through_a_project_subclass_is_named_by_its_definer():
    """``Sub.setLevel(obj, 5)``: looked up on the class, not on ``type``."""
    calls = report("LoggerSubclass.setLevel(SUB_LOGGER, 5)")

    assert calls == loop_calls.Calls(stateful=["line 3: logging.Logger.setLevel()"])


_EXECUTED: dict = {}
exec("def __init__(self, x):\n    self.x = x\n", _EXECUTED)  # nosec B102
exec("def __new__(cls, x):\n    return object.__new__(cls)\n", _EXECUTED)  # nosec B102


class InitWithoutSource:
    __init__ = _EXECUTED["__init__"]


class NewWithoutSource:
    __new__ = _EXECUTED["__new__"]


@pytest.mark.parametrize("cls", ["InitWithoutSource", "NewWithoutSource"])
def test_a_method_without_source_on_a_plain_class_is_not_taken_for_a_generated_one(
    cls,
):
    """Only a dataclass's own methods and a namedtuple's ``__new__`` are
    known to store fields; an exec'd ``__init__``/``__new__`` elsewhere is
    unresolved."""
    assert report(f"{cls}(x)") == loop_calls.Calls(
        unresolved=[f"line 3: {cls}() (its source is not available)"]
    )


@dataclasses.dataclass(frozen=True, slots=True)
class FrozenSlots:
    x: int


FROZEN = FrozenSlots(1)


def test_a_function_dataclasses_defines_without_a_wrapper_is_classified():
    """A frozen slots dataclass's ``__getstate__`` is dataclasses' own
    function, with no ``__wrapped__``."""
    assert report("FrozenSlots.__getstate__(FROZEN)") == loop_calls.Calls()


@dataclasses.dataclass
class MakesADirectory:
    where: str = dataclasses.field(default_factory=tempfile.mkdtemp)


class HoldsALibraryFunction:
    render = staticmethod(tempfile.mkdtemp)
    bound = functools.partial(tempfile.mkdtemp)


@pytest.mark.parametrize(
    "call",
    [
        "MakesADirectory()",
        "HoldsALibraryFunction.render()",
        "HoldsALibraryFunction.bound()",
    ],
)
def test_a_library_function_a_project_class_holds_is_named_with_its_line(call):
    assert report(call) == loop_calls.Calls(effects=["line 3: tempfile.mkdtemp()"])


class ExtendsADataclass(MakesADirectory):
    def __init__(self):
        super().__init__()


def test_super_init_of_a_dataclass_classifies_its_default_factories():
    """``super().__init__()`` reaches the ``__init__`` dataclasses wrote,
    which calls each field's ``default_factory``."""
    line = line_of(ExtendsADataclass.__init__, 1)

    assert report("ExtendsADataclass()") == loop_calls.Calls(
        effects=[f"line {line}: tempfile.mkdtemp()"]
    )


class Starts(threading.Thread):
    pass


class StartsToo(Starts):
    pass


@pytest.mark.parametrize("call", ["Starts()", "StartsToo()"])
def test_each_library_base_of_a_project_class_is_classified_and_no_project_one(call):
    assert report(call) == loop_calls.Calls(
        effects=["line 3: threading.Thread.__init__()", "line 3: threading.Thread()"]
    )


class LevelHolder:
    level = functools.partial(raises_the_level)


class CallsTheLevel:
    def __call__(self, x):
        return raises_the_level(x)


class CallableHolder:
    level = CallsTheLevel()


LEVEL_HOLDER = LevelHolder()
CALLABLE_HOLDER = CallableHolder()


@pytest.mark.parametrize("call", ["LEVEL_HOLDER.level(x)", "CALLABLE_HOLDER.level(x)"])
def test_a_partial_or_callable_object_a_class_holds_is_followed(call):
    assert report(call) == loop_calls.Calls(stateful=[LEVEL_SET])


class DrawsFromItsBase(random.Random):
    def draw(self):
        return super().random()


DRAWS = DrawsFromItsBase(0)


def test_a_c_method_of_a_library_base_reached_by_super_is_classified():
    """``random.Random.random`` is written in C: not a function to read,
    named by the class that defines it."""
    assert report("DRAWS.draw()") == loop_calls.Calls()


class NotCallable:
    f = 3


def test_calling_a_class_attribute_that_is_not_callable_is_unresolved():
    assert report("NotCallable.f(x)") == loop_calls.Calls(
        unresolved=["line 3: NotCallable.f()"]
    )


class SteppingBase:
    def run(self):
        return self.step()

    def flush_level(self):
        return raises_the_level(1)


class Steps(SteppingBase):
    def step(self):
        return raises_the_level(2)

    def go(self):
        return super().run()

    def odd(self):
        return super().helper.flush_level()

    def missing(self):
        return super().nothing_here()


class RunsFirst:
    def run(self):
        return raises_the_level(3)


class RunsSecond(RunsFirst):
    def run(self):
        return super().run()


class RunsThird(RunsSecond):
    def go(self):
        return super().run()


STEPS = Steps()
RUNS = RunsThird()


@pytest.mark.parametrize("call", ["STEPS.go()", "RUNS.go()"])
def test_a_method_super_finds_is_read_as_the_object_s_class_and_its_definer(call):
    """``Steps.go`` -> ``SteppingBase.run`` -> ``self.step``, which is
    ``Steps``'; ``RunsThird.go`` -> ``RunsSecond.run`` -> ``super().run``,
    which needs to know ``RunsSecond`` defined it."""
    assert report(call) == loop_calls.Calls(stateful=[LEVEL_SET])


@pytest.mark.parametrize(
    "method, shown",
    [("odd", "super().helper.flush_level()"), ("missing", "super().nothing_here()")],
)
def test_super_followed_by_more_than_a_method_or_by_nothing_is_unresolved(
    method, shown
):
    """``super().helper.flush_level()`` is not ``SteppingBase.flush_level``."""
    line = line_of(getattr(Steps, method))

    assert report(f"STEPS.{method}()") == loop_calls.Calls(
        unresolved=[f"line {line}: {shown}"]
    )


def closes_over_a_name_never_bound():
    def inner(x):
        return later(x)  # noqa: F821

    return inner
    later = None  # noqa: F841  (never runs: the cell stays empty)


def closes_over_the_level():
    level = raises_the_level

    def inner(x):
        return level(x)

    return inner


EMPTY_CELL = closes_over_a_name_never_bound()
FULL_CELL = closes_over_the_level()


def test_a_closure_s_empty_cell_is_skipped_and_its_full_one_read():
    line = line_of(closes_over_a_name_never_bound, 2)

    assert report("EMPTY_CELL(x)") == loop_calls.Calls(
        unresolved=[f"line {line}: later()"]
    )
    assert report("FULL_CELL(x)") == loop_calls.Calls(stateful=[LEVEL_SET])


class Shade(enum.Enum):
    DARK = 1


def test_calling_a_class_whose_metaclass_is_a_library_s_is_classified():
    """``Shade(1)`` runs ``enum.EnumType.__call__``, listed safe."""
    assert report("Shade(x)") == loop_calls.Calls()


def test_a_project_metaclass_s_call_is_read_knowing_where_it_is_defined():
    """``CountingMeta.__call__`` calls ``super().__call__``, which resolves
    only when its reader knows ``CountingMeta`` defines it."""
    assert report("MadeByAMetaclass()") == loop_calls.Calls(stateful=[LEVEL_SET])


class SetsItsOwnLevel(logging.Logger):
    def lower(self):
        return super().setLevel(5)


OWN_LEVEL = SetsItsOwnLevel("test_loop_calls.own_level")


def test_a_library_function_super_finds_is_named_with_the_line_that_calls_it():
    line = line_of(SetsItsOwnLevel.lower)

    assert report("OWN_LEVEL.lower()") == loop_calls.Calls(
        stateful=[f"line {line}: logging.Logger.setLevel()"]
    )


exec("def no_source(*args):\n    return []\n", _EXECUTED)  # nosec B102
exec(  # nosec B102
    "def __call__(cls, *args):\n    return type.__call__(cls, *args)\n", _EXECUTED
)


class HasNoSource:
    m = _EXECUTED["no_source"]


class ReachesItBySuper(HasNoSource):
    def go(self):
        return super().m()


class MetaWithoutSource(type):
    __call__ = _EXECUTED["__call__"]


class MadeByIt(metaclass=MetaWithoutSource):
    pass


@dataclasses.dataclass
class FactoryWithoutSource:
    items: list = dataclasses.field(default_factory=_EXECUTED["no_source"])


class PartialWithoutSource:
    p = functools.partial(_EXECUTED["no_source"])


BY_SUPER = ReachesItBySuper()


@pytest.mark.parametrize(
    "call, entry",
    [
        ("BY_SUPER.go()", "line {go}: super().m()"),
        ("MadeByIt()", "line 3: MadeByIt()"),
        ("FactoryWithoutSource()", "line 3: FactoryWithoutSource()"),
        ("PartialWithoutSource.p()", "line 3: PartialWithoutSource.p()"),
    ],
)
def test_a_function_without_source_is_named_by_the_call_that_reached_it(call, entry):
    """Through ``super()``, a metaclass's ``__call__``, a dataclass's
    default factory and a partial a class holds."""
    shown = entry.format(go=line_of(ReachesItBySuper.go))

    assert report(call) == loop_calls.Calls(
        unresolved=[f"{shown} (its source is not available)"]
    )


class MetaStoresALibraryFunction(type):
    __call__ = logging.Logger.setLevel


class MadeByALibraryFunction(metaclass=MetaStoresALibraryFunction):
    pass


def test_a_library_function_a_project_metaclass_calls_is_named_at_the_call():
    assert report("MadeByALibraryFunction()") == loop_calls.Calls(
        stateful=["line 3: logging.Logger.setLevel()"]
    )


def test_an_operator_a_generated_method_applies_is_named_where_it_is_called():
    """``PAIR.__eq__(x)`` compares fields with the item: the item's
    ``__eq__``, unlisted for ``email.message.Message``, is named with the
    line of the call."""
    import email.message

    calls = report_over(
        "y = PAIR.__eq__(x)\n",
        [email.message.Message(), email.message.Message()],
        {"PAIR": PlainData(1)},
    )

    assert calls == loop_calls.Calls(
        unknown=[
            "line 2: __eq__ on a value whose type cannot be told, which may be "
            "one email.message.Message() makes (email.message.Message was met "
            "at the items)"
        ]
    )


def closes_over_a_class_found_nowhere_else():
    class AddsAndLogs:
        def __add__(self, other):
            raises_the_level(1)
            return self

    kind = AddsAndLogs

    def adds(a, b):
        # Not ``assert``: pytest rewrites asserts in this module, and the
        # reader refuses code that is not what its source compiles to.
        if kind is None:
            raise TypeError
        return a + b

    return adds


ADDS = closes_over_a_class_found_nowhere_else()


def test_a_class_held_only_in_a_closure_is_a_candidate_for_its_operators():
    """``a + b`` on parameters: the operand may be any project class the
    code can reach, a closure's cell included."""
    assert report("ADDS(x, x)") == loop_calls.Calls(stateful=[LEVEL_SET])


@pytest.mark.parametrize(
    "operators, unknown",
    [({"lib": ["missing"]}, "['missing']"), ({"lib": ["_about"]}, "['_about']")],
)
def test_a_library_naming_a_group_the_table_does_not_define_is_refused(
    operators, unknown
):
    data = {
        "operator_groups": {"_about": "what the groups are", "math": ["__add__"]},
        "operators": {"_about": "ignored", "fine": ["math"], **operators},
    }

    with pytest.raises(
        ValueError, match=re.escape(f"library_calls.json: lib names {unknown}")
    ):
        loop_calls._operator_entries(data)
    del data["operators"]["lib"]
    assert loop_calls._operator_entries(data) == {"fine": frozenset({"__add__"})}


def test_a_loaded_submodule_its_package_does_not_hold_is_still_found(
    tmp_path, monkeypatch
):
    """``from pkg import sub`` binds ``sys.modules["pkg.sub"]`` when ``pkg``
    has no attribute ``sub``."""
    import importlib
    import sys

    package = tmp_path / "mutmut_pkg_7f3"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "sub.py").write_text(
        "import logging\n"
        "LOG = logging.getLogger('mutmut_pkg_7f3')\n"
        "def f(x):\n"
        "    LOG.setLevel(x)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module("mutmut_pkg_7f3.sub")
    try:
        delattr(sys.modules["mutmut_pkg_7f3"], "sub")
        calls = body_report("from mutmut_pkg_7f3 import sub\nsub.f(x)\n")
    finally:
        sys.modules.pop("mutmut_pkg_7f3.sub", None)
        sys.modules.pop("mutmut_pkg_7f3", None)

    assert calls.unresolved == [] and calls != loop_calls.Calls(), calls


def test_every_built_in_has_a_tier():
    """A name of ``builtins`` the table says nothing of would be refused as
    unknown, or worse, be covered by a prefix nobody weighed it under."""
    import builtins

    interactive = {"copyright", "credits", "exit", "quit", "license", "help"}
    missing = [
        name
        for name in dir(builtins)
        if callable(getattr(builtins, name))
        and not name.startswith("__")
        and name not in interactive
        and loop_calls.tier_of(f"builtins.{name}") is None
    ]
    assert missing == []


@pytest.mark.parametrize(
    "call",
    [
        "id(x)",
        "hash(x)",
        "sys.getrefcount(x)",
        "sorted(xs, key=id)",
        "list(map(id, xs))",
    ]
    + ["seen(x)"],
)
def test_a_call_that_tells_which_object_it_has_runs_in_order(call):
    space = {}
    source = f"""
import sys

def seen(x):
    return id(x)

def f(xs):
    out = []
    for x in xs:
        out.append({call})
    return out
"""
    path = Path(tempfile.mkdtemp()) / "cx_addresses.py"
    path.write_text(source)
    exec(compile(source, str(path), "exec"), space)
    plan = parallelize.plan(space["f"])
    calls = loop_calls.classify_calls(
        plan.call_sites,
        space["f"],
        {"xs": [object()]},
        set(plan.loop_locals),
        set(plan.loop_definitions),
        dict(plan.loop_imports),
        (),
        [object()],
    )
    print(calls)
    assert calls.addresses
    assert "tells which object it is handed" in calls.why_not_divided()


def _setters():
    import calendar
    import zoneinfo

    yield calendar.setfirstweekday, None
    yield calendar.TextCalendar(0).setfirstweekday, None
    yield zoneinfo.reset_tzpath, None
    yield collections.abc.Sized.register, collections.abc.Sized
    yield functools.singledispatch(len).register, None
    yield np.setbufsize, None
    yield np.polynomial.set_default_printstyle, None


def test_a_library_function_that_sets_something_shared_is_found():
    for called, owner in _setters():
        print(called)
        assert loop_calls.sets_shared_state(called, owner)


@pytest.mark.parametrize(
    "library, names",
    [
        ("matplotlib", ["interactive", "style.use"]),
        ("scipy.special", ["seterr"]),
        ("sklearn.utils", ["check_random_state"]),
        (
            "torch",
            [
                "nn.modules.module.register_module_forward_hook",
                "distributions.Distribution.set_default_validate_args",
            ],
        ),
    ],
)
def test_a_package_s_function_that_sets_something_shared_is_found(library, names):
    package = pytest.importorskip(library)
    if library == "matplotlib":
        pytest.importorskip("matplotlib.style")
    for name in names:
        owner, called = None, package
        for part in name.split("."):
            owner, called = called, getattr(called, part)
        assert loop_calls.sets_shared_state(
            called, owner if isinstance(owner, type) else None
        ), name


def test_a_library_function_that_only_computes_is_not_a_setter():
    import json as library
    import statistics

    class Holder:
        pass

    for called, owner in [
        (np.setdiff1d, None),
        (np.mean, None),
        (np.linalg.solve, None),
        (statistics.mean, None),
        (library.dumps, None),
        (os.path.join, None),
        (collections.Counter(a=1).most_common, collections.Counter(a=1)),
        (textwrap.dedent, None),
    ]:
        assert not loop_calls.sets_shared_state(called, owner), called


def test_a_method_that_sets_its_own_object_s_state_is_not_a_setter():
    """``model.set_params(...)`` changes the model, which the checks see."""
    linear_model = pytest.importorskip("sklearn.linear_model")
    model = linear_model.Ridge()
    assert not loop_calls.sets_shared_state(model.set_params, model)
    assert not loop_calls.sets_shared_state(model.fit, model)


def test_a_compiled_function_is_judged_by_its_own_name():
    """Cython's functions have a type of a module no package holds, and were
    taken for the project's: every one of them passed, listed or not."""
    special = pytest.importorskip("scipy.special")
    space = {"seterr": special.seterr, "geterr": special.geterr}
    exec(
        "def f(xs):\n"
        "    out = []\n"
        "    for x in xs:\n"
        "        out.append(geterr())\n"
        "        seterr(all='ignore')\n"
        "    return out\n",
        space,
    )
    tree = ast.parse("geterr()\nseterr(all='ignore')\n")
    calls = loop_calls.classify_calls(
        loop_calls.sites(tree.body), space["f"], {}, set(), set(), {}
    )
    assert calls.stateful == ["line 2: scipy.special._ufuncs.seterr()"]
    assert calls.unknown == []


def test_a_class_whose_hash_calls_hash_can_be_a_key():
    """``return hash((self.a, self.b))`` is how a ``__hash__`` is written: a
    dict shows no address, so a loop that writes to one still divides."""
    space = {}
    source = """
class Key:
    def __init__(self, a):
        self.a = a

    def __hash__(self):
        return hash((self.a, 1))

    def __eq__(self, other):
        return self.a == other.a

def f(xs):
    out = {}
    for x in xs:
        out[x] = x.a
    return out
"""
    path = Path(tempfile.mkdtemp()) / "cx_hashes.py"
    path.write_text(source)
    exec(compile(source, str(path), "exec"), space)
    plan = parallelize.plan(space["f"])
    calls = loop_calls.classify_calls(
        plan.call_sites,
        space["f"],
        {"out": {}},
        {"x"},
        set(),
        {},
        (),
        [space["Key"](1)],
    )
    assert calls.addresses == []
