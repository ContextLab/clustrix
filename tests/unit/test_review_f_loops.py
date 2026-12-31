"""Every loop review F found silently wrong gives the direct call's answer.

Two real interpreters run each probe of ``tests/property/review_f.py``, one
directly and one through ``@cluster``, as the differential harness does. A
finding still waiting on a step of the plan is ``xfail(strict=True)`` naming
that step; the commit that answers it removes the mark.
"""

import pytest

from tests.property.differential import run_cases
from tests.property.review_f import PROBES, as_case

#: The step of the plan (clustrix/AGENTS.md, invariants T and P) that answers
#: each finding not answered yet.
WAITING = {
    "F1": "step 3: a tensor with a graph is not a certified value",
    "F2": "step 4: only an exact collector's write is postponed",
    "F3": "step 3: a NaN keeps its identity in every pickle",
    "F4": "step 5: id() and hash() keep a loop in order",
    "F5": "step 3: an object that existed is a path, or the loop runs in order",
    "F6": "step 3: a collected value is what its copy is, member by member",
    "F7": "step 6: each safe name is audited, and process settings are probed",
    "F8": "step 3: a view is not collected",
}


@pytest.fixture(scope="module")
def outcomes():
    found = run_cases([as_case(probe) for probe in PROBES], shards=2)
    return {outcome.case.route: outcome for outcome in found}


@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(
            probe,
            id=f"{probe.finding}-{probe.name}",
            marks=(
                [pytest.mark.xfail(strict=True, reason=WAITING[probe.finding])]
                if probe.finding in WAITING
                else []
            ),
        )
        for probe in PROBES
    ],
)
def test_a_divided_loop_answers_as_the_direct_call(probe, outcomes):
    if probe.name not in outcomes:
        pytest.skip(f"{probe.needs} is not installed")
    outcome = outcomes[probe.name]
    print("direct: ", outcome.direct)
    print("divided:", outcome.divided)
    print("said:   ", outcome.said)

    assert not outcome.direct.startswith("harness error"), outcome.direct
    assert not outcome.divided.startswith("harness error"), outcome.divided
    assert outcome.divided == outcome.direct
