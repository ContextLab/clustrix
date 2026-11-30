"""Generated loops, run directly and divided in fresh interpreters.

Each case reaches state outside its own locals by one route of the design
note in ``clustrix/AGENTS.md``; ``tests/property/loop_cases.py`` builds them
and ``tests/property/differential.py`` runs them (see their docstrings).
The divided run must print exactly what the direct one prints: the result
or exception, and what was left outside.

:data:`OPEN_ROUTES` are the routes on which this commit still gives a wrong
answer. They are not skipped quietly: the last test fails when one of them
stops differing, so the list cannot go stale. Each entry names the change
meant to close it. ``scripts/differential_loops.py`` runs every
combination, and any other commit's tree with ``--code``.
"""

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.property.differential import StateLeaked, _shards, run_cases
from tests.property.loop_cases import (
    Case,
    WHOLE_CASES,
    all_combinations,
    build_case,
    composed,
    compositions,
)

#: Routes that give a wrong answer at this commit, and the step of the plan
#: that is to close each.
#: Empty: pyplot_current_figure closed when a stateful call began keeping
#: the loop in order (plan step 4).
OPEN_ROUTES: dict = {}

COMBINATIONS = all_combinations()
CLOSED = [c for c in COMBINATIONS if c[0] not in OPEN_ROUTES]


def _one_per_route(combinations):
    seen, chosen = set(), []
    for combo in combinations:
        key = combo[0] if combo[3] in ("list", "-") else combo[3]
        if key not in seen:
            seen.add(key)
            chosen.append(combo)
    return chosen


def _differences(combinations):
    cases = [build_case(*combo, number) for number, combo in enumerate(combinations)]
    outcomes = run_cases(cases)
    for outcome in outcomes:
        c = outcome.case
        print(
            f"{c.route}/{c.carrier}/{c.collector}/{c.iterable}: "
            f"{'DIFFERS' if outcome.differs else 'same'}"
            + (f" ({outcome.said[0][:120]})" if outcome.said else "")
        )
    return outcomes, [o for o in outcomes if o.differs]


def _shown(differing):
    return "\n".join(
        f"{o.case.route} via {o.case.carrier}/{o.case.collector}/{o.case.iterable}:\n"
        f"  direct:  {o.direct[:200]}\n  divided: {o.divided[:200]}"
        for o in differing
    )


def test_every_route_this_commit_closes_gives_the_direct_answer():
    """One case per closed route, the whole-function cases included."""
    chosen = _one_per_route(CLOSED)
    assert {c[0] for c in chosen} >= set(WHOLE_CASES)
    outcomes, differing = _differences(chosen)

    assert len(outcomes) >= len(chosen) - 4  # torch, numpy, matplotlib may be absent
    assert not differing, _shown(differing)


@settings(
    max_examples=3,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(st.lists(st.sampled_from(CLOSED), min_size=10, max_size=25, unique=True))
def test_generated_loops_give_the_direct_answer(combinations):
    """Any carrier and collector, on any closed route; one batch per example
    (two interpreters), so a draw costs seconds, not minutes."""
    _outcomes, differing = _differences(combinations)

    assert not differing, _shown(differing)


@settings(
    max_examples=3,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(st.lists(compositions(CLOSED), min_size=10, max_size=25))
def test_composed_loops_give_the_direct_answer(drawn):
    """Any closed combination at any length (one item to 32), divided among
    two to six cores, over items starting anywhere: what
    ``scripts/differential_loops.py --composed`` runs a million of."""
    cases = [composed(composition, number) for number, composition in enumerate(drawn)]
    outcomes = run_cases(cases, shards=2)
    differing = [o for o in outcomes if o.differs]
    for o in outcomes:
        c = o.case
        print(
            f"{c.route}/{c.carrier}/{c.collector}/{c.iterable} n={c.n_items} "
            f"cores={c.cores}: {'DIFFERS' if o.differs else 'same'}"
        )

    assert not differing, _shown(differing)


def test_a_case_s_leftovers_reach_the_next_unless_put_back_and_the_canary_says_so():
    """Cases share an interpreter. Without the reset, what the leak case
    changes is still there for the next case, and the canary raises; with
    it, nothing is left and the run goes on."""
    cases = [build_case("pure", "direct", "append", "list", 0)]

    with pytest.raises(StateLeaked) as leaked:
        run_cases(cases, reset=False)
    print(leaked.value)
    for name in ("builtins", "cwd", "decimal", "environ", "filters", "level", "path"):
        assert repr(name) in str(leaked.value)

    outcomes = run_cases(cases)
    assert [o.differs for o in outcomes] == [False]


def test_shards_keep_each_number_of_cores_together():
    cases = [
        build_case("pure", "direct", "append", "list", n, cores=cores)
        for n, cores in enumerate([2, 2, 2, 6, 6, 3])
    ]

    parts = _shards(cases, 4)

    # Six cores times two cases outweighs two cores times three: the spare
    # shard goes to the six.
    assert sorted((len(p), p[0].cores) for p in parts) == [
        (1, 3),
        (1, 6),
        (1, 6),
        (3, 2),
    ]
    assert all(len({c.cores for c in part}) == 1 for part in parts)
    assert sorted(c.name for part in parts for c in part) == sorted(
        c.name for c in cases
    )
    assert len(_shards(cases, 2)) == 2


@pytest.mark.parametrize("route", sorted(OPEN_ROUTES))
def test_the_routes_listed_open_still_differ(route):
    """When this fails, the route is closed: move it out of OPEN_ROUTES."""
    combo = next(c for c in COMBINATIONS if c[0] == route)
    outcomes, differing = _differences([combo])
    if not outcomes:
        pytest.skip(f"{route} needs {build_case(*combo, 0).needs}, not installed")

    assert differing, f"{route} no longer differs ({OPEN_ROUTES[route]}): close it"


def test_the_case_interpreters_import_nothing_from_their_working_directory():
    """A module planted in the directory an interpreter starts in, or one a
    case changes into, must not be what ``import`` finds: neither '' nor the
    working directory is on ``sys.path``, in both interpreters."""
    source = (
        "import os, sys\n"
        "def f():\n"
        "    return ('' in sys.path, os.getcwd() in sys.path)\n"
        "ARGS = lambda: ()\n"
        "observe = lambda: None\n"
    )
    case = Case("cx_case_path_probe", "pure", "-", "-", "-", source, None, None, "")

    (outcome,) = run_cases([case])
    print(outcome.direct, outcome.divided)

    assert outcome.direct == outcome.divided == repr(((False, False), None))
