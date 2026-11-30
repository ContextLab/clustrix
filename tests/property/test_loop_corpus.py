"""The corpus of tutorial loops is well formed (scripts/loop_corpus.py runs it)."""

import ast

from tests.property.loop_corpus import as_case, corpus


def test_every_corpus_loop_defines_what_the_runner_calls():
    loops = corpus()
    print(len(loops), "loops")

    assert len(loops) >= 300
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


def test_a_corpus_loop_becomes_a_case_of_its_own_name():
    loop = corpus()[0]
    case = as_case(loop, cores=3)

    assert case.name == f"cx_corpus_{loop.name}"
    assert (case.source, case.needs, case.cores) == (loop.source, loop.needs, 3)
