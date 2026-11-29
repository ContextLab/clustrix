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


# Creates its generator on first use: before a piece runs there is none.
# Compiled from a string, so its source cannot be read: with source, its
# ``global _LAZY`` assignment refuses the loop before anything runs
# (``lazily_seeded_in_sight``), and the test that uses this one is about the
# run-time check behind that.
exec(
    "def lazily_seeded(a):\n"
    "    global _LAZY\n"
    "    if _LAZY is None:\n"
    "        _LAZY = np.random.default_rng(7)\n"
    "    return a + _LAZY.normal()\n"
)


def lazily_seeded_in_sight(a):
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
