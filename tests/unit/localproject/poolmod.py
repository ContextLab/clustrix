"""A project module that runs its own functions in a multiprocessing pool."""

import functools
import multiprocessing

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
