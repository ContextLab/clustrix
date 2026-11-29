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

from tests.property.differential import run_cases
from tests.property.loop_cases import WHOLE_CASES, all_combinations, build_case

#: Routes that give a wrong answer at this commit, and the step of the plan
#: that is to close each.
OPEN_ROUTES = {
    "caller_set_module_attribute": "step 2 (C: the caller's digest)",
    "frame_lookup": "step 3 (B) / step 4 (A: inspect is stateful)",
    "logger_level": "step 3 (B) / step 4 (A: Logger.setLevel is stateful)",
    "lru_cache_mutable": "step 3 (B: the overlap witness)",
    "pyplot_current_figure": "step 4 (A: pyplot is stateful)",
}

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


@pytest.mark.parametrize("route", sorted(OPEN_ROUTES))
def test_the_routes_listed_open_still_differ(route):
    """When this fails, the route is closed: move it out of OPEN_ROUTES."""
    combo = next(c for c in COMBINATIONS if c[0] == route)
    outcomes, differing = _differences([combo])
    if not outcomes:
        pytest.skip(f"{route} needs {build_case(*combo, 0).needs}, not installed")

    assert differing, f"{route} no longer differs ({OPEN_ROUTES[route]}): close it"
