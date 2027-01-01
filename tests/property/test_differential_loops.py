"""Generated loops, run directly and divided in fresh interpreters.

``tests/property/loop_cases.py`` builds them. A loop that keeps the rules has
to give what the direct call gives; a loop with one of the mistakes a check
looks for has to be refused with that check's message.
``scripts/differential_loops.py`` runs any number of the generated loops.
"""

import pytest

from tests.property.differential import run_cases, same
from tests.property.loop_cases import MISTAKES, Case, generated

pytest.importorskip("pandas")


def test_generated_loops_that_keep_the_rules():
    outcomes = run_cases([generated(seed) for seed in range(150)], shards=2)
    assert len(outcomes) == 150
    # The runs do something: some raise, some print.
    assert 0 < sum(o.direct.startswith("raised") for o in outcomes) < 30
    assert sum(not o.direct.endswith("printed: ") for o in outcomes) > 20
    for outcome in outcomes:
        print(outcome.case.source if not outcome.equal else "", outcome.refused)
        assert not outcome.refused
        assert outcome.divided == outcome.direct or outcome.equal


def test_a_mistake_in_each_loop_is_noticed():
    cases = [
        Case(f"cx_mistake_{name}", source, needs="pandas", cores=cores)
        for name, (source, _) in MISTAKES.items()
        for cores in (1, 3)
    ]
    # Both numbers of cores under one name would be one module.
    for case in cases:
        case.name += f"_{case.cores}"
    outcomes = {o.case.name: o for o in run_cases(cases, shards=2)}
    for name, (_, words) in MISTAKES.items():
        for cores in (1, 3):
            message = outcomes[f"cx_mistake_{name}_{cores}"].refused
            print(f"{name}, cores={cores}: {message}")
            assert words in message


def test_the_comparison_sees_a_difference():
    assert same("list[float(0.1), int(2)]", "list[float(0.10000000000000002), int(2)]")
    assert not same("list[float(0.1)]", "list[float(0.1001)]")
    assert not same("list[int(1000000000000)]", "list[int(1000000000001)]")
    assert not same("list[int(1)]", "list[float(1)]")
    assert not same("list[int(1)]", "list[int(1), int(1)]")


def test_a_loop_that_differs_is_seen_to_differ():
    """The runner can fail: every pass asks which process it is in."""
    source = """
import os
HERE = os.getpid()
def f(xs):
    out = []
    for x in xs:
        out.append(os.getpid() == HERE)
    return out
ARGS = lambda: (range(9),)
observe = lambda: None
"""
    (outcome,) = run_cases([Case("cx_which_process", source, cores=3)], shards=1)
    assert "bool(True)" in outcome.direct and "bool(True)" not in outcome.divided
    assert not outcome.refused and not outcome.equal
