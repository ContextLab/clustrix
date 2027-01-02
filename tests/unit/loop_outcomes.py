"""What a loop did, called as it is and divided, in a form that compares."""

import collections

import numpy as np
import pandas as pd
import pytest

from clustrix import LoopError, cluster


def plain(value):
    """``value`` as something ``==`` compares; NaN equals NaN."""
    if isinstance(value, (pd.Series, pd.DataFrame)):
        return [type(value).__name__, plain(np.asarray(value))]
    if isinstance(value, np.ndarray) or type(value).__module__ == "torch":
        return [type(value).__name__, plain(value.tolist())]
    if isinstance(value, (list, tuple, collections.deque)):
        return [type(value).__name__, *map(plain, value)]
    if isinstance(value, dict):
        return [type(value).__name__, *map(plain, value.items())]
    return "nan" if isinstance(value, float) and value != value else value


def outcome(function, arguments):
    """What a call did: its result or error, and its arguments afterwards."""
    given = arguments()
    try:
        result = plain(function(*given))
    except Exception as error:  # noqa: BLE001 - compared
        result = type(error), str(error)
    lists = [plain(a) for a in given if isinstance(a, (list, dict, np.ndarray))]
    return result, lists


def same(function, arguments=lambda: (4,)):
    """All ways of calling ``function`` agree; returns what it returns."""
    expected = outcome(function, arguments)
    for cores in (1, 2, 4):
        divided = cluster(parallel=True, cores=cores)(function)
        assert outcome(divided, arguments) == expected, f"cores={cores}"
    return expected[0]


def refused(function, *arguments, match):
    for cores in (1, 2):
        with pytest.raises(LoopError, match=match):
            cluster(parallel=True, cores=cores)(function)(*arguments)
