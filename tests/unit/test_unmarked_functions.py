"""A function without ``parallel=True`` runs as it is written.

clustrix does not read its source, does not look for a loop, and does not load
the module that divides loops.
"""

import contextlib
import io
import os
import subprocess
import sys
import textwrap

import pandas as pd
import pytest

import clustrix
from clustrix import cluster
from clustrix.config import ClusterConfig, configure, get_config, load_config

LIMIT = 3


def names_first(a, b=2):
    seen = dict(locals())
    c = a + b
    return seen, c


def names_last(xs):
    out = []
    for x in xs:
        y = x * 2
        out.append(y)
    return out, sorted(locals())


def query_a_local(n):
    limit = 2
    return pd.DataFrame({"a": range(n)}).query("a > @limit")["a"].tolist()


def query_a_global(n):
    return pd.DataFrame({"a": range(n)}).query("a > @LIMIT")["a"].tolist()


def query_in_a_loop(frames):
    limit = 1
    out = []
    for frame in frames:
        out.append(len(frame.query("a > @limit")))
    return out


def running_count(xs):
    count = 0
    out = []
    for x in xs:
        count = count + x
        out.append(count)
    return out


def leaves_early(xs):
    for x in xs:
        if x > 2:
            return x
    return None


def breaks(xs):
    for x in xs:
        if x > 2:
            break
    else:
        x = -1
    return x


def prints(n):
    for i in range(n):
        print("pass", i)
    print("done")


def fails(xs):
    out = []
    for x in xs:
        out.append(1 / x)
    return out


def changes_its_argument(rows):
    for row in rows:
        row.append(0)
    return rows


def same_object(x):
    out = []
    for _ in range(3):
        out.append(x)
    return all(o is x for o in out)


def keywords(*args, scale=2, **kwargs):
    return [a * scale for a in args], kwargs


def makes_a_generator(n):
    return list(i * i for i in range(n))


def with_default(n, into=None):
    into = [] if into is None else into
    for i in range(n):
        into += [i]
    return into


def nested(n):
    def inner(k):
        return k + n

    return [inner(i) for i in range(n)]


def evaluates(a):
    b = 10
    return eval("a + b")


def frame_name():
    return sys._getframe().f_code.co_name


class Holder:
    value = 5

    def method(self, n):
        return [self.value + i for i in range(n)]


_namespace = {}
exec("def without_source(n):\n    return [i + 1 for i in range(n)]", _namespace)
without_source = _namespace["without_source"]
a_lambda = lambda n: [i * 3 for i in range(n)]  # noqa: E731

CASES = [
    (names_first, lambda: (1,)),
    (names_last, lambda: ([1, 2],)),
    (query_a_local, lambda: (5,)),
    (query_a_global, lambda: (6,)),
    (query_in_a_loop, lambda: ([pd.DataFrame({"a": range(4)})] * 2,)),
    (running_count, lambda: ([1, 2, 3],)),
    (leaves_early, lambda: ([1, 2, 3, 4],)),
    (breaks, lambda: ([1, 2],)),
    (prints, lambda: (3,)),
    (fails, lambda: ([2, 1, 0],)),
    (changes_its_argument, lambda: ([[1], [2]],)),
    (same_object, lambda: (object(),)),
    (keywords, lambda: (1, 2, 3)),
    (makes_a_generator, lambda: (4,)),
    (with_default, lambda: (3,)),
    (nested, lambda: (3,)),
    (evaluates, lambda: (4,)),
    (frame_name, lambda: ()),
    (without_source, lambda: (3,)),
    (a_lambda, lambda: (3,)),
    (Holder().method, lambda: (3,)),
]


def outcome(function, arguments):
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        try:
            answer = function(*arguments)
        except Exception as error:  # noqa: BLE001 - the outcome of the case
            answer = type(error), str(error)
    return answer, printed.getvalue(), arguments


@pytest.mark.parametrize("parallel", [None, False])
@pytest.mark.parametrize(
    "function, arguments", CASES, ids=[case[0].__name__ for case in CASES]
)
def test_it_does_what_the_undecorated_function_does(function, arguments, parallel):
    shared = arguments()
    direct = outcome(function, shared if function is same_object else arguments())
    decorated = outcome(
        cluster(parallel=parallel)(function),
        shared if function is same_object else arguments(),
    )
    assert repr(decorated[:2]) == repr(direct[:2])
    if function is not same_object:
        assert repr(decorated[2]) == repr(direct[2])


def test_the_module_that_divides_loops_is_not_loaded():
    program = textwrap.dedent("""
        import sys
        from clustrix import cluster

        @cluster(cores=2)
        def f(xs):
            out = []
            for x in xs:
                out.append(x)
            return out

        @cluster(parallel=False)
        def g(xs):
            return [x for x in xs]

        assert f([1, 2]) == g([1, 2]) == [1, 2]
        print("clustrix.parallelize" in sys.modules, "clustrix.loop_piece" in sys.modules)
        from clustrix import LoopError, explain
        print("clustrix.parallelize" in sys.modules, issubclass(LoopError, ValueError))
        """)
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0].split()[0] == "False"
    assert done.stdout.splitlines()[1] == "True True"


def test_the_package_offers_the_names_it_loads_late():
    assert {"LoopError", "explain"} <= set(clustrix.__all__)
    with pytest.raises(AttributeError, match="no_such_name"):
        clustrix.no_such_name


@pytest.mark.parametrize("value", [True, False])
class TestAutoParallelWasRemoved:
    def test_configure_says_what_to_write_instead(self, value):
        with pytest.raises(ValueError, match=r"@cluster\(parallel=True\)"):
            configure(auto_parallel=value)

    def test_the_constructor_says_it_too(self, value):
        with pytest.raises(ValueError, match=r"@cluster\(parallel=True\)"):
            ClusterConfig(auto_parallel=value)

    def test_a_saved_file_that_holds_it_loads(self, value, tmp_path, caplog):
        path = tmp_path / "config.yml"
        path.write_text(
            f"auto_parallel: {str(value).lower()}\ndefault_cores: 4\n"
            f"cluster_type: local\n"
        )
        load_config(str(path))
        assert not hasattr(get_config(), "auto_parallel")
        # The setting does not mark the file as one 0.1 wrote, whose 4 was
        # that version's default and not somebody's choice.
        assert get_config().default_cores == 4
        assert "auto_parallel" not in caplog.text
        get_config().save_to_file(str(tmp_path / "again.yml"))
        assert "auto_parallel" not in (tmp_path / "again.yml").read_text()


def test_no_environment_is_changed_by_an_unmarked_call():
    before = dict(os.environ)
    cluster()(running_count)([1, 2])
    assert dict(os.environ) == before
