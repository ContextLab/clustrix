"""A corpus of loops written the way tutorials write them, for measuring
how often clustrix divides a loop it could divide, and checking that it is
never wrong.

Each group is a module in ``tests/property/corpus/`` holding ``LOOPS``, a
list of :class:`Loop`. A loop's ``source`` is a module of its own, in the
form :mod:`tests.property.differential` runs: it defines ``f``, the
function with the loop; ``ARGS()``, the arguments of the call; and
``observe()``, what the call left outside its return value (files written,
a module's state), or ``None``.

``divisible`` is the corpus author's judgment, made from the code and not
from what clustrix does: True when the iterations interact only through
what the loop builds up (``append``, ``d[k] = v``, ``total += x``, printed
output) and nothing an iteration changes outside the function is read by a
later one, so that a correct divider could run the iterations apart;
False when an iteration reads what an earlier one left (a running state, a
shared generator without a fixed seed per item, a file it appends to and
reads back). ``why`` says which. A divisible loop clustrix runs in order is
a false refusal; a loop whose divided run differs from its direct one is
wrong, divisible or not.
"""

import importlib
import pkgutil
from dataclasses import dataclass
from typing import List, Optional

from tests.property.loop_cases import Case


@dataclass
class Loop:
    """One corpus loop."""

    name: str
    source: str
    divisible: bool
    why: str
    needs: Optional[str] = None  # the import the loop cannot run without


def corpus() -> List[Loop]:
    """Every loop of every group, in group order."""
    from tests.property import corpus as package

    loops: List[Loop] = []
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        loops.extend(module.LOOPS)
    names = [loop.name for loop in loops]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise ValueError(f"corpus loops share names: {duplicated}")
    return loops


def as_case(loop: Loop, cores: int = 4) -> Case:
    """The loop in the form the differential runner takes."""
    return Case(
        name=f"cx_corpus_{loop.name}",
        route=loop.name,
        carrier="-",
        collector="-",
        iterable="-",
        source=loop.source,
        sibling=None,
        needs=loop.needs,
        caller_setup="",
        cores=cores,
    )
