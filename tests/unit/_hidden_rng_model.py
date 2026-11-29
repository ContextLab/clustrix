"""A project module that keeps its own random generators, the way a lab's
simulation code does. ``test_parallelize`` imports it: a loop that draws
from these must not be divided, because every piece would start from the
same state and draw the same numbers."""

import random

import numpy as np

RNG = np.random.default_rng(42)
PLAIN = random.Random(42)
_LAZY = None


def reset():
    global RNG, PLAIN, _LAZY
    RNG = np.random.default_rng(42)
    PLAIN = random.Random(42)
    _LAZY = None


def noisy(a):
    return a + RNG.normal()


def plain_noise(a):
    return a + PLAIN.random()


def lazily_seeded(a):
    """Creates its generator on first use: before a piece runs there is none."""
    global _LAZY
    if _LAZY is None:
        _LAZY = np.random.default_rng(7)
    return a + _LAZY.normal()


def spawned(a):
    """``spawn`` moves the seed sequence, not the bit generator's state."""
    return a + RNG.spawn(1)[0].normal()


def reseeds_the_global_generator(a):
    np.random.seed(int(a))
    return a + np.random.normal()


def only_looks(a):
    """Reads the generator without drawing from it."""
    return a + len(type(RNG).__name__)
