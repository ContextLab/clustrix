"""Every loop review F found silently wrong gives the direct call's answer.

Two real interpreters run each probe of ``tests/property/review_f.py``, one
directly and one through ``@cluster``, as the differential harness does.
"""

import pytest

from tests.property.differential import run_cases
from tests.property.review_f import PROBES, as_case

#: Loops that still differ from a direct call, and why that is a limit the
#: documentation states rather than a check that is missing: what differs,
#: as (in the direct call, in the divided one).
DOCUMENTED = {
    # ``1.5 is 1.5`` is true of one constant and false of its copy. A
    # number's identity is CPython's to choose, not part of its value. The
    # NaNs of the same loop, whose identity ``in`` and ``==`` do use, agree.
    "nan_rowidx": ("[True, False, True, True]", "[True, False, True, False]"),
}


@pytest.fixture(scope="module")
def outcomes():
    found = run_cases([as_case(probe) for probe in PROBES], shards=2)
    return {outcome.case.route: outcome for outcome in found}


@pytest.mark.parametrize(
    "probe", PROBES, ids=[f"{probe.finding}-{probe.name}" for probe in PROBES]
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
    if probe.name in DOCUMENTED:
        direct, divided = DOCUMENTED[probe.name]
        assert direct in outcome.direct
        assert outcome.divided == outcome.direct.replace(direct, divided)
        return
    assert outcome.divided == outcome.direct
    assert not outcome.differs, outcome.shares
