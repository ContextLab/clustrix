"""Loops over library iterables that clustrix may list before dividing
(``listable`` in clustrix/library_calls.json), written by the corpus's
maintainer to differ if listing them early were wrong: in each loop marked
not divisible, a later item depends on what an earlier iteration did to
the object it is produced from, or on a generator the body also draws
from."""

from tests.property.loop_corpus import Loop

LOOPS = [
    Loop(
        name="listing_groupby_frame_scaled_by_a_helper",
        divisible=False,
        why="each group is taken from the frame after earlier ones scaled it",
        needs="pandas",
        source="""
import pandas as pd

def scale(frame, key):
    frame.loc[frame["k"] != key, "v"] *= 2

def f(n):
    df = pd.DataFrame({"k": [i % 4 for i in range(n)], "v": [1.0] * n})
    sums = []
    for key, group in df.groupby("k"):
        sums.append((key, float(group["v"].sum())))
        scale(df, key)
    return sums

ARGS = lambda: (16,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_series_changed_in_place_by_a_helper",
        divisible=False,
        why="iterating a Series reads its values as it goes; a helper doubles them",
        needs="pandas",
        source="""
import pandas as pd

def double_rest(series, position):
    series.iloc[position + 1:] *= 2

def f(n):
    s = pd.Series([1.0] * n)
    seen = []
    for position, value in enumerate(s):
        seen.append(value)
        double_rest(s, position)
    return seen

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_kfold_shares_its_random_state",
        divisible=False,
        why="the folds are shuffled by the RandomState the body also draws from",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.model_selection import ShuffleSplit

def f(n):
    rng = np.random.RandomState(0)
    X = np.arange(n * 2.0).reshape(n, 2)
    out = []
    for train, test in ShuffleSplit(n_splits=8, random_state=rng).split(X):
        noise = rng.normal()
        out.append((test.tolist(), round(noise, 12)))
    return out

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_kfold_global_rng_and_helper_draws",
        divisible=False,
        why="unseeded shuffling and the helper both draw from the global generator",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.model_selection import KFold

def jitter():
    return float(np.random.rand())

def f(X):
    np.random.seed(1)
    out = []
    for train, test in KFold(4, shuffle=True).split(X):
        out.append((test.tolist(), round(jitter(), 12)))
    return out

ARGS = lambda: (np.arange(16.0).reshape(8, 2),)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_own_generator_logs_as_it_goes",
        divisible=False,
        why="the generator records each row as it is produced, between iterations",
        source="""
SEEN = []

def rows(n):
    for i in range(n):
        SEEN.append(("produced", i))
        yield i

def f(n):
    out = []
    for i in rows(n):
        out.append((i, len(SEEN)))
    return out

ARGS = lambda: (10,)
observe = lambda: list(SEEN)
""",
    ),
    Loop(
        name="listing_groupby_frame_only_read",
        divisible=True,
        why="each group's statistic depends on that group alone",
        needs="pandas",
        source="""
import pandas as pd

def f(n):
    df = pd.DataFrame({"k": [i % 5 for i in range(n)], "v": [i * 0.5 for i in range(n)]})
    stats = {}
    for key, group in df.groupby("k"):
        stats[key] = (float(group["v"].mean()), len(group))
    return stats

ARGS = lambda: (25,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_columns_of_a_frame_the_body_reads",
        divisible=True,
        why="each column is summarised on its own; the Index cannot change",
        needs="pandas",
        source="""
import pandas as pd

def f(n):
    df = pd.DataFrame({"c%d" % j: [i * j for i in range(n)] for j in range(8)})
    out = {}
    for column in df.columns:
        out[column] = int(df[column].max() - df[column].min())
    return out

ARGS = lambda: (6,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_series_items",
        divisible=True,
        why="each (label, value) pair is formatted on its own",
        needs="pandas",
        source="""
import pandas as pd

def f(values):
    s = pd.Series(values, index=["r%d" % i for i in range(len(values))])
    lines = []
    for label, value in s.items():
        lines.append("%s=%.2f" % (label, value))
    return lines

ARGS = lambda: ([i / 3 for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_stratified_folds_seeded",
        divisible=True,
        why="the folds come from an int seed; each fold's score depends on it alone",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.model_selection import StratifiedKFold

def f(n):
    X = np.arange(n * 2.0).reshape(n, 2)
    y = np.array([i % 2 for i in range(n)])
    out = []
    folds = StratifiedKFold(4, shuffle=True, random_state=3)
    for fold, (train, test) in enumerate(folds.split(X, y)):
        out.append((fold, test.tolist(), float(X[train].mean())))
    return out

ARGS = lambda: (16,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_groupby_frame_scaled_through_an_object",
        divisible=False,
        why="an object holding the frame scales it after each group is taken",
        needs="pandas",
        source="""
import pandas as pd

class Scaler:
    def __init__(self, frame):
        self.frame = frame

    def bump(self, key):
        self.frame.loc[self.frame["k"] != key, "v"] *= 2

def f(n):
    df = pd.DataFrame({"k": [i % 4 for i in range(n)], "v": [1.0] * n})
    scaler = Scaler(df)
    sums = []
    for key, group in df.groupby("k"):
        sums.append((key, float(group["v"].sum())))
        scaler.bump(key)
    return sums

ARGS = lambda: (16,)
observe = lambda: None
""",
    ),
    Loop(
        name="listing_series_doubled_through_an_object",
        divisible=False,
        why="iterating a Series reads its values as it goes; an object doubles them",
        needs="pandas",
        source="""
import pandas as pd

class Doubler:
    def __init__(self, series):
        self.series = series

    def rest(self, position):
        self.series.iloc[position + 1:] *= 2

def f(n):
    s = pd.Series([1.0] * n)
    doubler = Doubler(s)
    seen = []
    for position, value in enumerate(s):
        seen.append(value)
        doubler.rest(position)
    return seen

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
]
