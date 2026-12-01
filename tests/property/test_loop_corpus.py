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


def test_a_corpus_loop_decides_the_same_alone_and_after_others():
    """Review E follow-up: sklearn_regression_alpha_sweep was divided or
    refused depending on what ran before it. The cause was not history but
    the hash seed: a library function's digest included the pickle of the
    sets it encloses (sklearn's ``StrOptions``), whose order each process's
    seed decides, so a worker never matched the caller -- and through the
    modules a kept worker had seen (``_SEEN_MODULES``), every later loop in
    the process was refused for an earlier loop's module. Each loop here
    must be divided, run alone and run after the others in one process,
    under the random hash seed a user's processes have."""
    import os

    import pytest

    pytest.importorskip("sklearn")
    from tests.property.differential import run_cases

    assert (
        "PYTHONHASHSEED" not in os.environ or os.environ["PYTHONHASHSEED"] == "random"
    )
    names = [
        "sklearn_pipeline_select_k",
        "sklearn_per_class_precision_recall",
        "sklearn_feature_pair_combinations",
        "sklearn_regression_alpha_sweep",
    ]
    by_name = {loop.name: loop for loop in corpus()}
    together = run_cases([as_case(by_name[name]) for name in names], shards=1)
    alone = [run_cases([as_case(by_name[name])], shards=1)[0] for name in names[-2:]]
    for outcome in together + alone:
        print(outcome.case.route, outcome.said)
    assert not [o.case.route for o in together + alone if o.differs]
    assert not [(o.case.route, o.said) for o in together + alone if o.fell_back]
