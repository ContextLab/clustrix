"""State an iteration leaves where no digest reads it, for
``test_overlap_witness``: each helper counts, and each count lives somewhere
the state checks do not see -- behind an lru_cache, in a module found
through ``sys.modules``, in a caller's frame, in a logger's level, in a
context variable, behind a cached property, behind a cached method. A
worker imports this module from its file, so every piece starts its own
count from zero; run in order the counts go on rising."""

import contextvars
import functools
import inspect
import logging
import sys


@functools.lru_cache(maxsize=None)
def table():
    return []


def through_a_cache(x):
    t = table()
    t.append(x)
    return len(t)


COUNT = 0


def through_sys_modules(x):
    module = sys.modules[__name__]
    module.COUNT += 1
    return module.COUNT


FRAMES = 0


def through_a_frame(x):
    frame = inspect.currentframe()
    frame.f_globals["FRAMES"] += 1
    return frame.f_globals["FRAMES"]


LOG = logging.getLogger("clustrix_test_witness_model")
LOG.setLevel(1)


def through_a_logger(x):
    LOG.setLevel(LOG.level + 1)
    return LOG.level


CV = contextvars.ContextVar("clustrix_test_witness_cv", default=0)


def through_a_context_variable(x):
    CV.set(CV.get() + 1)
    return CV.get()


class Box:
    @functools.cached_property
    def seen(self):
        return []


BOX = Box()


def through_a_cached_property(x):
    BOX.seen.append(x)
    return len(BOX.seen)


class Store:
    @functools.lru_cache(maxsize=None)
    def items(self):
        return []


STORE = Store()


def through_a_cached_method(x):
    s = STORE.items()
    s.append(x)
    return len(s)


def reset():
    global COUNT, FRAMES
    table.cache_clear()
    Store.items.cache_clear()
    COUNT = 0
    FRAMES = 0
    LOG.setLevel(1)
    CV.set(0)
    BOX.__dict__.pop("seen", None)


def pure(x):
    return x * x
