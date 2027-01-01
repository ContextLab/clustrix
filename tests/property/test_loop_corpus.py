"""The corpus of tutorial loops: well formed, and as the evidence file says.

``scripts/loop_corpus.py`` runs every loop and writes
``docs/evidence/loop-corpus.txt``; here every seventh one is run.
"""

import ast
import re
from pathlib import Path

import pytest

from scripts.loop_corpus import DOCUMENTED, classify
from tests.property.differential import run_cases
from tests.property.loop_corpus import as_case, corpus

EVIDENCE = Path(__file__).parents[2] / "docs" / "evidence" / "loop-corpus.txt"


def recorded():
    found = re.findall(r"^  (\w+): (.+)$", EVIDENCE.read_text(), re.M)
    return dict(found)


def test_every_corpus_loop_defines_what_the_runner_calls():
    loops = corpus()
    assert len(loops) >= 400
    for loop in loops:
        tree = ast.parse(loop.source)
        defined = {
            stmt.name for stmt in tree.body if isinstance(stmt, ast.FunctionDef)
        } | {
            target.id
            for stmt in tree.body
            if isinstance(stmt, ast.Assign)
            for target in stmt.targets
            if isinstance(target, ast.Name)
        }
        assert {"f", "ARGS", "observe"} <= defined, (loop.name, defined)
        assert loop.why, loop.name


def test_the_evidence_accounts_for_every_loop():
    outcomes = recorded()
    loops = corpus()
    assert set(outcomes) == {loop.name for loop in loops}
    divisible = [loop.name for loop in loops if loop.divisible]
    equal = [name for name in divisible if outcomes[name].startswith("equal")]
    print(f"{len(equal)} of {len(divisible)} divisible loops are divided and equal")
    assert len(equal) >= 280
    different = {n for n in divisible if outcomes[n].startswith("different")}
    assert different == set(DOCUMENTED)
    assert not [n for n, what in outcomes.items() if what.endswith("None")]


def test_a_sample_does_what_the_evidence_says():
    pytest.importorskip("sklearn")
    pytest.importorskip("torch")
    loops = corpus()[::7]
    by_case = {as_case(loop).name: loop for loop in loops}
    outcomes = recorded()
    for outcome in run_cases([as_case(loop, 3) for loop in loops], shards=2):
        loop = by_case[outcome.case.name]
        what, known = classify(loop, outcome)
        print(loop.name, what)
        assert known, outcome.refused
        if loop.divisible or outcome.refused:
            assert what == outcomes[loop.name]
