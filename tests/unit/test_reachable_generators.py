"""Random generators a loop reaches without naming them.

Every piece of a divided loop has its own copy of a generator made before the
loop, in the same state, so the pieces repeat each other's draws. The numbers
look right and are not, so each case here has to be an error.
"""

import random
import tempfile

import numpy as np
import pytest

from clustrix import LoopError, cluster

rng = np.random.default_rng(0)
LEGACY = np.random.RandomState(0)
PLAIN = random.Random(0)
BY_NAME = {"noise": np.random.default_rng(1)}


class Network:
    shared = np.random.default_rng(5)

    def __init__(self, seed):
        self.rng = np.random.default_rng(seed)

    def run(self, a):
        return a + self.rng.normal()

    def run_shared(self, a):
        return a + self.shared.normal()


NET = Network(1)


def noisy(a):
    return a + rng.normal()


def twice_removed(a):
    return noisy(a)


def with_default(a, generator=np.random.default_rng(2)):
    return a + generator.normal()


def with_keyword_default(a, *, generator=np.random.default_rng(3)):
    return a + generator.normal()


def legacy(a):
    return a + LEGACY.normal()


def plain(a):
    return a + PLAIN.random()


def from_a_dictionary(a):
    return a + BY_NAME["noise"].normal()


def through_an_object(a):
    return NET.run(a)


def makes_one(a):
    return Network(int(a)).run(a)


def shares_one(a):
    return Network(int(a)).run_shared(a)


def seeds_the_global_one(a):
    np.random.seed(int(a))
    random.seed(int(a))
    return a + np.random.normal() + random.random()


def writes_a_temporary_file(a):
    with tempfile.TemporaryFile() as handle:
        handle.write(b"x")
        return a + handle.tell()


def sweep(n, step):
    out = []
    for i in range(n):
        out.append(step(float(i)))
    return out


@pytest.mark.parametrize(
    "step",
    [
        noisy,
        twice_removed,
        with_default,
        with_keyword_default,
        legacy,
        plain,
        from_a_dictionary,
        through_an_object,
        shares_one,
        NET.run,
    ],
    ids=lambda step: step.__qualname__,
)
def test_a_generator_made_before_the_loop_is_an_error_wherever_it_is(step):
    with pytest.raises(LoopError) as raised:
        cluster(parallel=True, cores=2)(sweep)(6, step)
    print(raised.value)
    assert "random" in str(raised.value) and "default_rng" in str(raised.value)


def test_a_torch_generator_too():
    torch = pytest.importorskip("torch")
    generator = torch.Generator().manual_seed(0)

    def step(a):
        return a + float(torch.randn((), generator=generator))

    with pytest.raises(LoopError, match="random"):
        cluster(parallel=True, cores=2)(sweep)(6, step)


@pytest.mark.parametrize(
    "step",
    [makes_one, seeds_the_global_one, writes_a_temporary_file],
    ids=lambda step: step.__qualname__,
)
def test_a_generator_made_or_seeded_in_the_pass_is_not_an_error(step, recwarn):
    assert cluster(parallel=True, cores=2)(sweep)(6, step) == sweep(6, step)
    assert [str(w.message) for w in recwarn.list] == []


def test_a_library_the_loop_uses_is_not_searched(recwarn):
    """Every one of these keeps generators of its own."""
    sympy = pytest.importorskip("sympy")
    torch = pytest.importorskip("torch")

    def step(a):
        torch.manual_seed(int(a))
        x = sympy.Symbol("x")
        slope = float(sympy.diff(x**2 + a * x, x).subs(x, 1))
        return slope + float(torch.nn.Linear(2, 1).weight.detach().sum())

    assert cluster(parallel=True, cores=2)(sweep)(4, step) == sweep(4, step)
    assert [str(w.message) for w in recwarn.list] == []
