"""Every loop the earlier reviews found, under ``@cluster(parallel=True)``.

``tests/property/findings.py`` holds the loops and says what each does. Each
runs directly and divided in fresh interpreters.
"""

import pytest

from tests.property.differential import run_cases
from tests.property.findings import DIFFERENT, EQUAL, PROBES, REFUSED, as_case

DIFFERENCES = {name: why for why, names in DIFFERENT.items() for name in names}


@pytest.fixture(scope="module")
def outcomes():
    found = run_cases([as_case(probe) for probe in PROBES], shards=2)
    return {outcome.case.name: outcome for outcome in found}


def test_every_loop_is_classed_once():
    classed = [*EQUAL, *REFUSED, *DIFFERENCES]
    assert sorted(classed) == sorted(probe.name for probe in PROBES)
    assert sum(len(names) for names in DIFFERENT.values()) == len(DIFFERENCES)


@pytest.mark.parametrize(
    "probe", PROBES, ids=[f"{probe.finding}-{probe.name}" for probe in PROBES]
)
def test_a_loop_does_what_its_class_says(probe, outcomes):
    outcome = outcomes.get(as_case(probe).name)
    if outcome is None:
        pytest.skip(f"{probe.needs} is not installed")
    if "No module named 'torch'" in outcome.direct:
        pytest.skip("torch is not installed")
    print("direct: ", outcome.direct)
    print("divided:", outcome.divided)
    print("refused:", outcome.refused)

    assert not outcome.direct.startswith("harness error")
    if probe.name in REFUSED:
        assert REFUSED[probe.name] in outcome.refused
        return
    assert not outcome.refused
    if probe.name in EQUAL:
        assert outcome.equal
    else:
        # Not that it differs: a later version may bring more back.
        print("differs:", DIFFERENCES[probe.name])
