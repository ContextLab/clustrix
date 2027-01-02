"""A few of the random loops of ``tests/property/random_loops.py``.

Before a change of the loop modules is merged, run thousands with a seed that
was not used before: ``python -m tests.property.random_loops --count 20000
--seed 7000000``. Each program has its own number, so one that differs can be
run again by itself: :func:`random_loops.run`.
"""

import pytest

pytest.importorskip("pandas")

from tests.property import random_loops  # noqa: E402


@pytest.mark.parametrize("first", range(0, 200, 50))
def test_random_loops_do_what_they_do_undivided(first):
    found = [random_loops.run(seed) for seed in range(first, first + 50)]
    for one in found:
        if not (one.refused or one.same or one.copied or one.warned):
            print(f"{one.text}\nordinary: {one.ordinary}\ndivided:  {one.divided}")
            raise AssertionError(f"the random loop {one.seed} differs")
    # They do something: most give a result, and it is the same.
    assert sum(one.same and one.ordinary[0][0] == "tuple" for one in found) > 30
    assert sum(bool(one.refused) for one in found) < 15


def test_a_difference_is_seen(monkeypatch):
    """The comparison can fail: each pass says which process it is in."""
    source = (
        "def f(n, *rest):\n"
        "    import os\n"
        "    out = []\n"
        "    for i in range(n):\n"
        "        out.append(os.getpid())\n"
        "    return (out, )\n"
    )
    monkeypatch.setattr(random_loops, "program", lambda seed, attempt=0: source)
    found = random_loops.run(1)
    assert not (found.same or found.copied or found.refused or found.warned)


def test_the_same_number_gives_the_same_program():
    assert random_loops.program(5) == random_loops.program(5)
    assert random_loops.program(5) != random_loops.program(6)
    assert len({random_loops.program(seed) for seed in range(100)}) == 100
