"""Run generated loops directly and divided, each in a fresh interpreter.

The oracle is the direct call. :func:`run_cases` writes each case module to
a directory, then starts two interpreters with nothing but that directory
and the code under test on ``sys.path``: one calls every case's ``f``
directly, the other through ``@cluster(cores=4)``. Each case is a module of
its own, imported once, so what one call leaves in its module cannot reach
another; the global random generators are seeded the same way before each
case in both. A case differs when the two interpreters print different
``repr((result, observe()))`` -- a returned value, a raised exception
(type and message), or what was left outside.

``code`` is the directory holding the ``clustrix`` package to test; the
differential script points it at an old commit's tree to check that the
harness finds what the reviews found there.
"""

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from tests.property.loop_cases import Case

#: The program each interpreter runs. It reads the cases from stdin, one
#: JSON object per line, and prints one JSON line per case.
RUNNER = r"""
import importlib, json, logging, random, sys

mode = sys.argv[1]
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

for line in sys.stdin:
    case = json.loads(line)
    del records[:]
    random.seed(0)
    try:
        import numpy
        numpy.random.seed(0)
    except ImportError:
        pass
    if case["needs"] == "torch":
        import torch
        torch.manual_seed(0)
    try:
        exec(case["caller_setup"], {})
        module = importlib.import_module(case["name"])
        function = module.f
        if mode == "divided":
            function = cluster(cores=4)(function)
        try:
            result = function(*module.ARGS())
        except Exception as error:
            result = ("raised", type(error).__name__, str(error)[:200])
        shown = repr((result, module.observe()))
    except Exception as error:
        shown = "harness error: %s: %s" % (type(error).__name__, error)
    said = [m[:300] for m in records if "not split" in m or "in order" in m]
    print(json.dumps({"name": case["name"], "shown": shown, "said": said}), flush=True)
"""


@dataclass
class Outcome:
    """One case, run both ways."""

    case: Case
    direct: str
    divided: str
    said: List[str]

    @property
    def differs(self) -> bool:
        return self.direct != self.divided

    @property
    def fell_back(self) -> bool:
        return bool(self.said)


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
    mode: str, cases: List[Case], directory: Path, code: Path, timeout: float
) -> Dict[str, dict]:
    # Absolute: the interpreter runs in ``directory``, where a relative path
    # names nothing.
    path = [str(Path(code).resolve()), str(directory)]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(path)
    # No configuration of the user's, and no saved settings between runs.
    home = directory / f"home_{mode}"
    home.mkdir(exist_ok=True)
    environment["HOME"] = str(home)
    environment["CLUSTRIX_CONFIG_DIR"] = str(home / "config")
    environment["MPLBACKEND"] = "Agg"
    lines = "".join(
        json.dumps({"name": c.name, "needs": c.needs, "caller_setup": c.caller_setup})
        + "\n"
        for c in cases
    )
    completed = subprocess.run(
        [sys.executable, "-c", RUNNER, mode],
        input=lines,
        capture_output=True,
        text=True,
        cwd=str(directory),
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
    return shown


def run_cases(
    cases: List[Case], code: Path = REPOSITORY, timeout: float = 1800.0
) -> List[Outcome]:
    """Every case run directly and divided, with the clustrix in ``code``;
    cases whose import is missing (torch, numpy) are left out."""
    runnable = [c for c in cases if _available(c.needs)]
    with tempfile.TemporaryDirectory(prefix="cx_differential_") as name:
        directory = Path(name)
        write_cases(runnable, directory)
        direct = _run("direct", runnable, directory, code, timeout)
        divided = _run("divided", runnable, directory, code, timeout)
    return [
        Outcome(
            c,
            direct[c.name]["shown"],
            divided[c.name]["shown"],
            divided[c.name]["said"],
        )
        for c in runnable
    ]
