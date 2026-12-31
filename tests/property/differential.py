"""Run generated loops directly and divided, many cases per interpreter.

The oracle is the direct call. :func:`run_cases` writes each case module to
a directory, then starts pairs of interpreters with nothing but that
directory and the code under test on ``sys.path``: one of each pair calls
its cases' ``f`` directly, the other through ``@cluster(cores=...)``, the
case's own number of cores. ``shards`` pairs run at once, each over its
share of the cases. A case differs when the two interpreters print
different ``repr((result, observe()))`` -- a returned value, a raised
exception (type and message), or what was left outside.

Cases share an interpreter, so each is kept from the others: it is a module
of its own, imported once, so what one call leaves in its module cannot
reach another; and before each case the runner puts back what a case could
leave in the process (``reset`` in :data:`RUNNER`: the random generators,
reseeded; the environment, working directory, ``sys.path``, the
``decimal`` context, warning filters, the root logger's level, names added
to ``builtins``, open pyplot figures). That this works is checked, not
assumed: every shard starts with a case that leaves all of these changed
(:data:`LEAK_CASE`), and a canary case after it and after every
:data:`CANARY_EVERY` cases compares the process with how it was before the
first case. A canary that finds a difference raises :class:`StateLeaked`:
the run is not evidence of anything. A change to a library module's own
attributes is not among what is put back or compared.

``code`` is the directory holding the ``clustrix`` package to test; the
differential script points it at an old commit's tree to check that the
harness finds what the reviews found there.
"""

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from tests.property.loop_cases import Case

#: The program each interpreter runs. It reads the cases from stdin, one
#: JSON object per line, and prints one JSON line per case.
RUNNER = r"""
import builtins, decimal, importlib, json, logging, os, random, sys, warnings

# Nothing is imported from the working directory: PYTHONSAFEPATH keeps ''
# off the path on 3.11 and later, and this on 3.10.
sys.path[:] = [p for p in sys.path if p not in ("", os.getcwd())]

mode = sys.argv[1]
resetting = sys.argv[2] == "reset"
records = []

class Keep(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())

logging.getLogger("clustrix").addHandler(Keep())
logging.getLogger("clustrix").setLevel(logging.INFO)
import clustrix
print(json.dumps({"clustrix": clustrix.__file__}), flush=True)
if mode == "divided":
    from clustrix import cluster

try:
    import numpy  # before saving: importing it adds warning filters
except ImportError:
    pass
saved = {
    "environ": dict(os.environ),
    "cwd": os.getcwd(),
    "path": list(sys.path),
    "decimal": decimal.getcontext().copy(),
    "filters": list(warnings.filters),
    "level": logging.root.level,
    "disable": logging.root.manager.disable,
    "builtins": set(vars(builtins)),
}


def seed():
    random.seed(0)
    try:
        import numpy
        numpy.random.seed(0)
    except ImportError:
        pass
    if "torch" in sys.modules:
        sys.modules["torch"].manual_seed(0)


def reset():
    os.environ.clear()
    os.environ.update(saved["environ"])
    os.chdir(saved["cwd"])
    sys.path[:] = saved["path"]
    decimal.setcontext(saved["decimal"].copy())
    warnings.filters[:] = saved["filters"]
    warnings._filters_mutated()
    logging.root.setLevel(saved["level"])
    logging.disable(saved["disable"])
    for name in set(vars(builtins)) - saved["builtins"]:
        delattr(builtins, name)
    if "matplotlib.pyplot" in sys.modules:
        sys.modules["matplotlib.pyplot"].close("all")


def sharing(*roots):
    # Which objects are one, and what a repr does not say of them: every
    # object that can be changed, or is a NaN, found from ``roots`` (the
    # result, then the case's module), numbered in the order it is met.
    # A pickle's copy has equal values and other sharing (review F).
    import types
    numbers, memory, found, pending = {}, {}, [], []
    atoms = (int, str, bytes, bool, type(None), range, type(Ellipsis))

    def atom(o):
        if type(o) in (float, complex):
            return o == o
        if type(o) in (tuple, frozenset):
            return all(map(atom, o))
        return isinstance(o, atoms) or isinstance(o, types.ModuleType)

    def place(owner):
        return memory.setdefault(owner, len(memory))

    def visit(o, path):
        if atom(o) or len(found) > 3000:
            return
        if id(o) in numbers:
            found.append((path, "is", numbers[id(o)]))
            return
        numbers[id(o)] = len(numbers)
        keep.append(o)
        said = [type(o).__name__]
        inside = []
        if isinstance(o, dict):
            inside = [("[%r]" % (k,) if atom(k) else "[key]", v)
                      for k, v in list(o.items())]
        elif isinstance(o, (list, tuple)):
            inside = [("[%d]" % i, v) for i, v in enumerate(o)]
        elif isinstance(o, type):
            if o.__module__ == case["name"]:
                inside = [("." + k, v) for k, v in sorted(vars(o).items())
                          if not k.startswith("__")]
        elif isinstance(o, types.FunctionType):
            if o.__module__ == case["name"]:
                inside = [("cell", c.cell_contents) for c in o.__closure__ or ()]
                inside += [("default", v) for v in o.__defaults__ or ()]
        elif isinstance(o, BaseException):
            said += [o.__traceback__ is not None, type(o.__cause__).__name__,
                     type(o.__context__).__name__, o.__suppress_context__]
        elif type(o).__module__ == "torch" and hasattr(o, "untyped_storage"):
            said += [o.requires_grad, type(o.grad_fn).__name__, o.grad is not None,
                     o._is_view(), place(o.untyped_storage()._cdata)]
        elif type(o).__module__.split(".")[0] == "numpy" and hasattr(o, "flags"):
            base = o
            while getattr(base, "base", None) is not None:
                base = base.base
            keep.append(base)
            if hasattr(o, "__array_interface__") and hasattr(o, "base"):
                said += [o.flags.writeable, place(id(base))]
            if hasattr(o, "hardmask"):
                import numpy
                said += [o.hardmask, o._mask is numpy.ma.nomask, repr(o.fill_value)]
        else:
            attributes = getattr(o, "__dict__", None)
            if type(attributes) is dict and type(o).__module__ == case["name"]:
                inside = [("." + str(k), v) for k, v in attributes.items()]
        found.append((path, numbers[id(o)]) + tuple(said))
        for step, part in inside:
            pending.append((part, path + step))

    keep = []
    for name, root in roots:
        pending.append((root, name))
        while pending:
            visit(*pending.pop(0))
    return found


def world():
    # What a case could leave in the process, as the canary compares it;
    # the generators just after they are reseeded.
    seed()
    figures = []
    if "matplotlib.pyplot" in sys.modules:
        figures = sys.modules["matplotlib.pyplot"].get_fignums()
    return {
        "environ": sorted(os.environ.items()),
        "cwd": os.getcwd(),
        "path": list(sys.path),
        "decimal": repr(decimal.getcontext()),
        "filters": repr(warnings.filters),
        "level": logging.root.level,
        "disable": logging.root.manager.disable,
        "builtins": sorted(set(vars(builtins)) - saved["builtins"]),
        "figures": figures,
        "random": repr(random.getstate()),
    }


before = world()

for line in sys.stdin:
    case = json.loads(line)
    del records[:]
    if resetting:
        reset()
    if case["name"].startswith("cx_canary"):
        now = world()
        changed = sorted(key for key in before if now.get(key) != before[key])
        print(json.dumps({"name": case["name"], "shown": repr(changed), "said": []}),
              flush=True)
        continue
    seed()
    if case["needs"] == "torch":
        import torch
        torch.manual_seed(0)
    try:
        exec(case["caller_setup"], {})
        module = importlib.import_module(case["name"])
        function = module.f
        if mode == "divided":
            function = cluster(cores=case["cores"])(function)
        try:
            result = function(*module.ARGS())
        except BaseException as error:
            # A route's own BaseException (``class Stop(BaseException)``) is
            # an outcome; an interrupt or an exit of this runner is not.
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            # The whole chain, as Python would print it (review C5).
            chain, seen = [], error
            while seen is not None and len(chain) < 6:
                chain.append((type(seen).__name__, str(seen)[:200]))
                seen = seen.__cause__ or (
                    None if seen.__suppress_context__ else seen.__context__
                )
            result = ("raised",) + chain[0] + (tuple(chain[1:]),)
        shares = sharing(("result", result), *(
            (name, value) for name, value in sorted(vars(module).items())
            if not name.startswith("__") and name != "f"
        ))
        shown = repr((result, module.observe()))
    except Exception as error:
        shown = "harness error: %s: %s" % (type(error).__name__, error)
        shares = []
    said = [m[:300] for m in records if "not split" in m or "in order" in m]
    print(json.dumps({"name": case["name"], "shown": shown, "said": said,
                      "shares": repr(shares)}), flush=True)
"""


@dataclass
class Outcome:
    """One case, run both ways."""

    case: Case
    direct: str
    divided: str
    said: List[str]
    #: What ``sharing`` found, directly and divided: which objects are one.
    shares: Tuple[str, str] = ("", "")

    @property
    def differs(self) -> bool:
        # A case neither side could run says nothing: not a match.
        return (
            self.direct != self.divided
            or self.shares[0] != self.shares[1]
            or self.direct.startswith("harness error")
        )

    @property
    def fell_back(self) -> bool:
        return bool(self.said)


class StateLeaked(RuntimeError):
    """A canary case found the process not as it was before the first case."""


#: A case that leaves behind everything the runner puts back, so that the
#: canary after it shows the reset works; it is run both ways like any.
LEAK_CASE = """
import builtins, decimal, logging, os, random, sys, tempfile, warnings
def f():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        plt.figure()
    except ImportError:
        pass
    os.environ["CX_LEAKED"] = "1"
    # A directory of its own, made inside the run's case directory (which
    # is removed with it): never a shared one such as /tmp.
    os.chdir(tempfile.mkdtemp(dir=os.path.dirname(__file__)))
    sys.path.append("/cx/leaked")
    decimal.getcontext().prec = 3
    warnings.simplefilter("ignore")
    logging.root.setLevel(1)
    builtins.cx_leaked = 1
    random.random()
ARGS = lambda: ()
observe = lambda: None
"""

#: Never run: the runner answers for a ``cx_canary`` case itself.
CANARY_CASE = "def f():\n    pass\nARGS = lambda: ()\nobserve = lambda: None\n"

#: A canary after this many cases, in each shard.
CANARY_EVERY = 100


def _with_canaries(cases: List[Case], shard: int) -> List[Case]:
    """``cases`` after the leak case and a canary, with a canary after every
    :data:`CANARY_EVERY` of them and at the end."""

    def special(kind: str, number: int, source: str) -> Case:
        name = f"cx_{kind}_{shard}_{number}"
        return Case(name, kind, "-", "-", "-", source, None, None, "")

    out = [special("leak", 0, LEAK_CASE), special("canary", 0, CANARY_CASE)]
    for position, case in enumerate(cases, 1):
        out.append(case)
        if position % CANARY_EVERY == 0:
            out.append(special("canary", position, CANARY_CASE))
    out.append(special("canary", len(cases) + 1, CANARY_CASE))
    return out


_MATPLOTLIB_DIRECTORY: List[str] = []


def _matplotlib_directory() -> str:
    """This process's matplotlib configuration directory, made on first use
    (``mkdtemp``: mode 0700) and removed when the process ends."""
    if not _MATPLOTLIB_DIRECTORY:
        made = tempfile.mkdtemp(prefix="cx_mplconfig_")
        atexit.register(shutil.rmtree, made, True)
        _MATPLOTLIB_DIRECTORY.append(made)
    return _MATPLOTLIB_DIRECTORY[0]


def _available(module: Optional[str]) -> bool:
    if module is None:
        return True
    try:
        __import__(module)
    except ImportError:
        return False
    return True


def write_cases(cases: Iterable[Case], directory: Path) -> None:
    for case in cases:
        (directory / f"{case.name}.py").write_text(case.source)
        if case.sibling is not None:
            sibling_name, sibling_source = case.sibling
            (directory / f"{sibling_name}.py").write_text(sibling_source)


#: The tree these tests belong to. Run without ``--code``, the cases test
#: it, not whichever clustrix the interpreter has installed (an editable
#: install may point at another checkout).
REPOSITORY = Path(__file__).resolve().parents[2]


def _run(
    mode: str,
    cases: List[Case],
    directory: Path,
    code: Path,
    timeout: float,
    shard: int = 0,
    reset: bool = True,
) -> Dict[str, dict]:
    # Absolute: the interpreter runs in ``directory``, where a relative path
    # names nothing.
    path = [str(Path(code).resolve()), str(directory)]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(path)
    # No configuration of the user's, and no saved settings between runs.
    home = directory / f"home_{mode}_{shard}"
    home.mkdir(exist_ok=True)
    environment["HOME"] = str(home)
    environment["CLUSTRIX_CONFIG_DIR"] = str(home / "config")
    environment["MPLBACKEND"] = "Agg"
    # One font cache for every run of this process: matplotlib builds it
    # under a new HOME, in each interpreter and worker, which took longer
    # than the cases. A private directory, not a predictable shared path.
    environment["MPLCONFIGDIR"] = _matplotlib_directory()
    environment["PYTHONSAFEPATH"] = "1"
    lines = "".join(
        json.dumps(
            {
                "name": c.name,
                "needs": c.needs,
                "caller_setup": c.caller_setup,
                "cores": c.cores,
            }
        )
        + "\n"
        for c in cases
    )
    completed = subprocess.run(
        [sys.executable, "-c", RUNNER, mode, "reset" if reset else "keep"],
        input=lines,
        capture_output=True,
        text=True,
        # Not the case directory, which is on the path: the working
        # directory is kept off it, and a case's own chdir is put back.
        cwd=str(home),
        env=environment,
        timeout=timeout,
    )
    shown = {}
    tested = None
    for line in completed.stdout.splitlines():
        if line.startswith("{"):
            record = json.loads(line)
            if "clustrix" in record:
                tested = record["clustrix"]
            else:
                shown[record["name"]] = record
    expected = Path(code).resolve() / "clustrix" / "__init__.py"
    if tested is not None and Path(tested).resolve() != expected:
        raise RuntimeError(f"the {mode} interpreter imported {tested}, not {expected}")
    missing = [c.name for c in cases if c.name not in shown]
    if missing:
        raise RuntimeError(
            f"the {mode} interpreter stopped before {missing[0]} "
            f"(exit {completed.returncode}):\n{completed.stderr[-3000:]}"
        )
    for name, record in shown.items():
        if name.startswith("cx_canary") and record["shown"] != "[]":
            raise StateLeaked(
                f"the {mode} interpreter's canary {name} found changed: "
                f"{record['shown']} -- a case left state that reached the next"
            )
    return shown


def _shards(cases: List[Case], shards: int) -> List[List[Case]]:
    """``cases`` divided among ``shards`` interpreters, each shard's cases
    with as few numbers of cores as can be: the workers' share of threads is
    fixed when they start, so a change of cores restarts a pool's workers,
    which cost more than the cases. With shards to spare, each number of
    cores gets shards in proportion to its pieces (cases times cores)."""
    groups: Dict[int, List[Case]] = {}
    for case in cases:
        groups.setdefault(case.cores, []).append(case)
    values = sorted(groups)
    if shards < len(values):
        parts: List[List[Case]] = [[] for _ in range(shards)]
        for position, value in enumerate(values):
            parts[position % shards].extend(groups[value])
        return parts
    given = {value: 1 for value in values}
    for _ in range(shards - len(values)):
        neediest = max(values, key=lambda v: len(groups[v]) * v / given[v])
        given[neediest] += 1
    return [
        groups[value][k :: given[value]]
        for value in values
        for k in range(given[value])
    ]


def run_cases(
    cases: List[Case],
    code: Path = REPOSITORY,
    timeout: float = 1800.0,
    shards: int = 1,
    reset: bool = True,
) -> List[Outcome]:
    """Every case run directly and divided, with the clustrix in ``code``,
    in ``shards`` pairs of interpreters at once; cases whose import is
    missing (torch, numpy) are left out. ``reset=False`` leaves what each
    case changed in the process, which the canaries must then report."""
    runnable = [c for c in cases if _available(c.needs)]
    jobs = []
    with tempfile.TemporaryDirectory(prefix="cx_differential_") as name:
        directory = Path(name)
        for shard, part in enumerate(_shards(runnable, shards)):
            if part:
                part = _with_canaries(part, shard)
                write_cases(part, directory)
                jobs += [(mode, part, shard) for mode in ("direct", "divided")]
        shown: Dict[str, Dict[str, dict]] = {"direct": {}, "divided": {}}
        with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
            futures = [
                (
                    mode,
                    pool.submit(
                        _run, mode, part, directory, code, timeout, shard, reset
                    ),
                )
                for mode, part, shard in jobs
            ]
            for mode, future in futures:
                shown[mode].update(future.result())
    direct, divided = shown["direct"], shown["divided"]
    return [
        Outcome(
            c,
            direct[c.name]["shown"],
            divided[c.name]["shown"],
            divided[c.name]["said"],
            (direct[c.name]["shares"], divided[c.name]["shares"]),
        )
        for c in runnable
    ]
