"""A project module that runs its own functions in a multiprocessing pool."""

import functools
import multiprocessing
import os
from multiprocessing import Pool

OFFSET = None


def loud(func):
    @functools.wraps(func)
    def wrapper(*args):
        return func(*args)

    return wrapper


class Pair:
    def __init__(self, value):
        self.value = value


def set_offset(value):
    global OFFSET
    OFFSET = value


@loud
def shifted(x):
    return x + OFFSET


def paired(x):
    return Pair(x * 2)


def main(values, method="fork"):
    """Each worker's initializer sets a global that the tasks then read."""
    context = multiprocessing.get_context(method)
    with context.Pool(2, initializer=set_offset, initargs=(100,)) as pool:
        return pool.map(shifted, values)


def pairs(values):
    """Instances of a class of this module come back from the workers."""
    with multiprocessing.get_context("fork").Pool(2) as pool:
        found = pool.map(paired, values)
    return [pair.value for pair in found], all(type(p) is Pair for p in found)


def with_the_default_pool(values):
    """``Pool`` is a method of the default context of the machine it was
    imported on, whose start method is that machine's."""
    with Pool(2) as pool:
        return pool.map(paired_value, values)


def paired_value(x):
    return x * 2


class Tally:
    """Notes which process looked at its attributes."""

    looked = []

    def __reduce__(self):
        return Tally, ()

    @property
    def __dict__(self):
        type(self).looked.append(os.getpid())
        return {}
