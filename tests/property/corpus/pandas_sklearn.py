"""pandas and scikit-learn loops for the corpus (see tests/property/loop_corpus.py)."""

from tests.property.loop_corpus import Loop

PANDAS = [
    Loop(
        name="pandas_groupby_mean_dict",
        divisible=True,
        why="each group's mean depends only on that group",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    stores = ["s%d" % (k % 9) for k in range(90)]
    return pd.DataFrame({"store": stores, "sales": [float((k * 7) % 31) for k in range(90)]})

def f(df):
    means = {}
    for name, group in df.groupby("store"):
        means[name] = float(group["sales"].mean())
    return means

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_iterrows_total",
        divisible=True,
        why="a += total over rows, each term from its own row",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "price": [1.5 + 0.25 * k for k in range(30)],
        "qty": [k % 5 + 1 for k in range(30)],
    })

def f(df):
    total = 0.0
    for idx, row in df.iterrows():
        total += row["price"] * row["qty"]
    return float(total)

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_itertuples_records",
        divisible=True,
        why="each tuple is built from its own row",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "name": ["item%02d" % k for k in range(20)],
        "weight": [0.5 * k for k in range(20)],
    })

def f(df):
    out = []
    for row in df.itertuples(index=False):
        out.append((row.name.upper(), round(row.weight * 2.2046, 4)))
    return out

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_list_of_dicts_dataframe",
        divisible=True,
        why="each record dict is built from its own item; the frame is made after",
        needs="pandas",
        source="""
import pandas as pd

def f(users):
    records = []
    for user in users:
        records.append({
            "user": user["id"],
            "n_items": len(user["items"]),
            "spent": sum(user["items"]),
        })
    df = pd.DataFrame(records)
    return df.to_dict(orient="list")

ARGS = lambda: ([{"id": k, "items": [float(j) for j in range(k % 6)]} for k in range(16)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_concat_per_item_frames",
        divisible=True,
        why="each small frame comes from its own item; concat happens after the loop",
        needs="pandas",
        source="""
import pandas as pd

def f(experiments):
    frames = []
    for exp_id, values in experiments.items():
        frame = pd.DataFrame({"value": values})
        frame["experiment"] = exp_id
        frame["z"] = (frame["value"] - frame["value"].mean()).round(6)
        frames.append(frame)
    combined = pd.concat(frames, ignore_index=True)
    return combined.to_dict(orient="list")

ARGS = lambda: ({"exp%d" % k: [float((k * j) % 7) for j in range(5)] for k in range(10)},)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_groupby_write_csv",
        divisible=True,
        why="one separate CSV file per group",
        needs="pandas",
        source="""
import os
import pandas as pd

OUT = "out_pandas_groupby_write_csv"

def _data():
    return pd.DataFrame({
        "region": ["r%d" % (k % 8) for k in range(48)],
        "units": list(range(48)),
    })

def f(df):
    os.makedirs(OUT, exist_ok=True)
    for region, group in df.groupby("region"):
        group.to_csv(os.path.join(OUT, f"{region}.csv"), index=False)
    return sorted(os.listdir(OUT))

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        with open(os.path.join(OUT, name)) as fh:
            out[name] = fh.read()
    return out

ARGS = lambda: (_data(),)
""",
    ),
    Loop(
        name="pandas_loc_assign_module_frame",
        divisible=True,
        why="each iteration writes its own row's cell and reads only that row's inputs",
        needs="pandas",
        source="""
import pandas as pd

DF = pd.DataFrame({"x": [float(k) for k in range(12)], "y": [float(k * k) for k in range(12)]})
DF["ratio"] = 0.0

def f(rows):
    for i in rows:
        DF.loc[i, "ratio"] = DF.loc[i, "y"] / (DF.loc[i, "x"] + 1.0)
    return float(DF["ratio"].sum())

ARGS = lambda: (list(range(12)),)
observe = lambda: DF.to_dict(orient="list")
""",
    ),
    Loop(
        name="pandas_loc_cumulative_column",
        divisible=False,
        why="each row's cumulative value reads the cell the previous iteration wrote",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    df = pd.DataFrame({"x": [float(k % 4) for k in range(15)]})
    df["cum"] = 0.0
    return df

def f(df):
    df.loc[0, "cum"] = df.loc[0, "x"]
    for i in range(1, len(df)):
        df.loc[i, "cum"] = df.loc[i - 1, "cum"] + df.loc[i, "x"]
    return df["cum"].tolist()

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_set_option_per_iteration",
        divisible=True,
        why="each iteration sets the display option before it formats with it",
        needs="pandas",
        source="""
import pandas as pd

def f(precisions):
    s = pd.Series([3.14159265, 2.71828182])
    shown = []
    for p in precisions:
        pd.set_option("display.precision", p)
        shown.append(s.to_string())
    return shown

ARGS = lambda: (list(range(1, 10)),)
observe = lambda: pd.get_option("display.precision")
""",
    ),
    Loop(
        name="pandas_set_option_before_loop",
        divisible=True,
        why="the option is set once before the loop and no iteration changes it",
        needs="pandas",
        source="""
import pandas as pd

def f(groups):
    pd.set_option("display.precision", 2)
    texts = []
    for g in groups:
        s = pd.Series([v / 3.0 for v in g])
        texts.append(s.to_string())
    return texts

ARGS = lambda: ([[k, k + 1, k + 2] for k in range(10)],)
observe = lambda: pd.get_option("display.precision")
""",
    ),
    Loop(
        name="pandas_read_csv_per_item",
        divisible=True,
        why="each file is read and summarised on its own",
        needs="pandas",
        source="""
import os
import pandas as pd

IN = "in_pandas_read_csv_per_item"

def _files():
    os.makedirs(IN, exist_ok=True)
    paths = []
    for k in range(9):
        path = os.path.join(IN, "day%d.csv" % k)
        pd.DataFrame({"temp": [k + 0.5 * j for j in range(6)]}).to_csv(path, index=False)
        paths.append(path)
    return paths

def f(paths):
    summary = {}
    for path in paths:
        df = pd.read_csv(path)
        summary[os.path.basename(path)] = (float(df["temp"].min()), float(df["temp"].max()))
    return summary

ARGS = lambda: (_files(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_per_column_fillna_median",
        divisible=True,
        why="each column is filled from its own median",
        needs="pandas",
        source="""
import numpy as np
import pandas as pd

def _data():
    data = {}
    for c in range(8):
        col = [float(c * 10 + j) for j in range(10)]
        col[c % 10] = np.nan
        data["f%d" % c] = col
    return pd.DataFrame(data)

def f(df):
    for col in df.columns:
        df[col] = df[col].fillna(df[col].median())
    return df.to_dict(orient="list")

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_strip_lower_text_columns",
        divisible=True,
        why="each text column is cleaned on its own",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "c%d" % c: ["  Value%d_%d " % (c, j) for j in range(5)] for c in range(9)
    })

def f(df):
    text_cols = [c for c in df.columns if df[c].dtype == object]
    for col in text_cols:
        df[col] = df[col].str.strip().str.lower()
    return df.to_dict(orient="list")

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_history_concat_zscore",
        divisible=False,
        why="each z-score reads the history frame earlier iterations appended to",
        needs="pandas",
        source="""
import pandas as pd

def f(readings):
    history = pd.DataFrame({"v": [10.0, 11.0]})
    scores = []
    for v in readings:
        history = pd.concat([history, pd.DataFrame({"v": [v]})], ignore_index=True)
        std = history["v"].std()
        scores.append(round(float((v - history["v"].mean()) / std), 6))
    return scores

ARGS = lambda: ([float((k * 5) % 13) for k in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_append_shared_csv_log",
        divisible=False,
        why="every iteration appends to one shared CSV file",
        needs="pandas",
        source="""
import os
import pandas as pd

OUT = "out_pandas_append_shared_csv_log"
LOG = os.path.join(OUT, "metrics.csv")

def f(runs):
    os.makedirs(OUT, exist_ok=True)
    pd.DataFrame(columns=["run", "loss"]).to_csv(LOG, index=False)
    for run, losses in runs.items():
        row = pd.DataFrame({"run": [run], "loss": [min(losses)]})
        row.to_csv(LOG, mode="a", header=False, index=False)
    return len(runs)

def observe():
    with open(LOG) as fh:
        return fh.read()

ARGS = lambda: ({"run%d" % k: [1.0 / (k + j + 1) for j in range(4)] for k in range(10)},)
""",
    ),
    Loop(
        name="pandas_groupby_day_over_day_change",
        divisible=False,
        why="each day's change reads the previous day's total kept in prev",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "day": [k // 4 for k in range(40)],
        "amount": [float((k * 3) % 11) for k in range(40)],
    })

def f(df):
    changes = {}
    prev = None
    for day, g in df.groupby("day"):
        total = float(g["amount"].sum())
        if prev is not None:
            changes[int(day)] = total - prev
        prev = total
    return changes

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_groupby_sum_comprehension",
        divisible=True,
        why="each pair comes from its own group",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "cat": ["c%d" % (k % 10) for k in range(60)],
        "x": [k * 0.5 for k in range(60)],
    })

def f(df):
    summary = [(name, float(g["x"].sum()), len(g)) for name, g in df.groupby("cat")]
    return summary

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_iterrows_skip_missing",
        divisible=True,
        why="each kept row's value depends only on that row; skipping is per row",
        needs="pandas",
        source="""
import numpy as np
import pandas as pd

def _data():
    ages = [float(20 + k) if k % 4 else np.nan for k in range(20)]
    return pd.DataFrame({"name": ["p%d" % k for k in range(20)], "age": ages})

def f(df):
    adults = []
    for i, (idx, row) in enumerate(df.iterrows()):
        if pd.isna(row["age"]):
            continue
        adults.append((i, row["name"], int(row["age"]) // 10 * 10))
    return adults

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_zip_two_columns",
        divisible=True,
        why="each product uses only its own pair of values",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"a": [float(k) for k in range(25)], "b": [float(25 - k) for k in range(25)]})

def f(df):
    out = []
    for a, b in zip(df["a"], df["b"]):
        out.append(float(a * b))
    return out

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_helper_summarize_group",
        divisible=True,
        why="the helper reads only the group it is given",
        needs="pandas",
        source="""
import pandas as pd

def summarize(name, g):
    return {
        "team": name,
        "games": len(g),
        "avg_pts": round(float(g["pts"].mean()), 4),
        "best": int(g["pts"].max()),
    }

def _data():
    return pd.DataFrame({
        "team": ["t%d" % (k % 8) for k in range(64)],
        "pts": [(k * 13) % 40 for k in range(64)],
    })

def f(df):
    rows = []
    for name, g in df.groupby("team"):
        rows.append(summarize(name, g))
    return pd.DataFrame(rows).to_dict(orient="records")

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_class_collector",
        divisible=True,
        why="the collector only appends each item's result; nothing reads it during the loop",
        needs="pandas",
        source="""
import pandas as pd

class Results:
    def __init__(self):
        self.rows = []

    def add(self, **kw):
        self.rows.append(kw)

    def frame(self):
        return pd.DataFrame(self.rows)

def f(frames):
    res = Results()
    for name, frame in frames.items():
        res.add(name=name, mean=float(frame["v"].mean()), n=len(frame))
    return res.frame().to_dict(orient="list")

ARGS = lambda: ({"f%d" % k: pd.DataFrame({"v": [float(k + j) for j in range(k + 1)]}) for k in range(10)},)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_global_counts_dict",
        divisible=False,
        why="each iteration reads the module-level count an earlier one left",
        needs="pandas",
        source="""
import pandas as pd

COUNTS = {}

def f(batches):
    for batch in batches:
        vc = batch["label"].value_counts()
        for label, n in vc.items():
            COUNTS[label] = COUNTS.get(label, 0) + int(n)
    return dict(sorted(COUNTS.items()))

ARGS = lambda: ([pd.DataFrame({"label": ["l%d" % ((k + j) % 3) for j in range(k + 2)]}) for k in range(10)],)
observe = lambda: dict(sorted(COUNTS.items()))
""",
    ),
    Loop(
        name="pandas_nested_multi_key_groupby",
        divisible=True,
        why="each (key pair) group's statistics depend only on that group",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "a": ["x", "y", "z"] * 16,
        "b": [k % 4 for k in range(48)],
        "m1": [float(k) for k in range(48)],
        "m2": [float(k % 7) for k in range(48)],
    })

def f(df):
    stats = {}
    for (a, b), g in df.groupby(["a", "b"]):
        for col in ["m1", "m2"]:
            stats[(a, int(b), col)] = float(g[col].max() - g[col].min())
    return stats

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_pivot_per_region",
        divisible=True,
        why="each region's pivot table is built from that region's rows",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({
        "region": ["r%d" % (k % 8) for k in range(96)],
        "product": ["p%d" % (k % 3) for k in range(96)],
        "quarter": ["q%d" % (k % 4) for k in range(96)],
        "rev": [float(k % 17) for k in range(96)],
    })

def f(df):
    tables = {}
    for region in sorted(df["region"].unique()):
        sub = df[df["region"] == region]
        pt = sub.pivot_table(index="product", columns="quarter", values="rev", aggfunc="sum", fill_value=0)
        tables[region] = pt.to_dict()
    return tables

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_describe_each_frame",
        divisible=True,
        why="each frame is described on its own",
        needs="pandas",
        source="""
import pandas as pd

def f(frames):
    results = {}
    for name, frame in frames.items():
        results[name] = frame.describe().loc["mean"].round(4).to_dict()
    return results

ARGS = lambda: ({"ds%d" % k: pd.DataFrame({"a": [float(j * k) for j in range(6)], "b": [float(j + k) for j in range(6)]}) for k in range(9)},)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_merge_per_month",
        divisible=True,
        why="each month's revenue comes from that month's rows merged with a fixed price table",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    sales = pd.DataFrame({
        "month": [k % 12 + 1 for k in range(72)],
        "sku": ["s%d" % (k % 5) for k in range(72)],
        "qty": [k % 9 + 1 for k in range(72)],
    })
    prices = pd.DataFrame({"sku": ["s%d" % k for k in range(5)], "price": [1.0, 2.5, 4.0, 0.75, 10.0]})
    return sales, prices

def f(sales, prices):
    revenue = {}
    for month in range(1, 13):
        merged = pd.merge(sales[sales["month"] == month], prices, on="sku")
        revenue[month] = float((merged["qty"] * merged["price"]).sum())
    return revenue

ARGS = lambda: _data()
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_resample_per_sensor",
        divisible=True,
        why="each sensor's series is resampled on its own",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    idx = pd.date_range("2024-01-01", periods=48, freq="h")
    return pd.DataFrame({"s%d" % k: [float((j * (k + 1)) % 10) for j in range(48)] for k in range(8)}, index=idx)

def f(df):
    daily = {}
    for sensor in df.columns:
        r = df[sensor].resample("D").mean()
        daily[sensor] = [round(float(v), 6) for v in r]
    return daily

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_iterrows_carry_last_valid",
        divisible=False,
        why="a missing value takes the last valid value an earlier row left",
        needs="pandas",
        source="""
import numpy as np
import pandas as pd

def _data():
    return pd.DataFrame({"price": [float(k) if k % 3 else np.nan for k in range(1, 20)]})

def f(df):
    filled = []
    last_valid = None
    for idx, row in df.iterrows():
        if pd.isna(row["price"]):
            filled.append(last_valid)
        else:
            last_valid = float(row["price"])
            filled.append(last_valid)
    return filled

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_itertuples_running_balance",
        divisible=False,
        why="each recorded balance reads the running balance so far",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"amount": [float((k * 7) % 15 - 7) for k in range(20)]})

def f(df):
    balance = 100.0
    balances = []
    for t in df.itertuples():
        balance += t.amount
        balances.append(balance)
    return balances

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_dedupe_with_seen_set",
        divisible=False,
        why="whether a row is kept depends on the keys earlier rows added to seen",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"email": ["u%d@x.org" % (k % 7) for k in range(20)], "n": list(range(20))})

def f(df):
    seen = set()
    keep = []
    for row in df.itertuples(index=False):
        if row.email in seen:
            continue
        seen.add(row.email)
        keep.append(row.n)
    return keep

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_sample_fixed_seed_per_group",
        divisible=True,
        why="each group's sample uses a fixed random_state",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"g": ["g%d" % (k % 8) for k in range(80)], "v": list(range(80))})

def f(df):
    picked = {}
    for name, grp in df.groupby("g"):
        picked[name] = grp.sample(n=3, random_state=0)["v"].tolist()
    return picked

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_sample_shared_randomstate",
        divisible=False,
        why="one RandomState seeded before the loop is drawn from in every iteration",
        needs="pandas",
        source="""
import numpy as np
import pandas as pd

def _data():
    return pd.DataFrame({"g": ["g%d" % (k % 8) for k in range(80)], "v": list(range(80))})

def f(df):
    rng = np.random.RandomState(0)
    picked = {}
    for name, grp in df.groupby("g"):
        picked[name] = grp.sample(n=3, random_state=rng)["v"].tolist()
    return picked

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_bootstrap_shared_default_rng",
        divisible=False,
        why="one Generator seeded before the loop is drawn from in every resample",
        needs="pandas",
        source="""
import numpy as np
import pandas as pd

def f(s, n_boot):
    rng = np.random.default_rng(1)
    means = []
    for _ in range(n_boot):
        means.append(float(s.sample(frac=1.0, replace=True, random_state=rng).mean()))
    return means

ARGS = lambda: (pd.Series([float(k % 9) for k in range(30)]), 20)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_print_group_means",
        divisible=True,
        why="printing each group's own summary; nothing else is shared",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"species": ["sp%d" % (k % 9) for k in range(54)], "len": [k * 0.1 for k in range(54)]})

def f(df):
    for name, g in df.groupby("species"):
        print(f"{name}: n={len(g)} mean={g['len'].mean():.3f}")

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_row_to_json_files",
        divisible=True,
        why="one separate JSON file per row",
        needs="pandas",
        source="""
import os
import pandas as pd

OUT = "out_pandas_row_to_json_files"

def _data():
    return pd.DataFrame({"id": list(range(10)), "score": [k * 1.5 for k in range(10)]})

def f(df):
    os.makedirs(OUT, exist_ok=True)
    for i in range(len(df)):
        df.iloc[[i]].to_json(os.path.join(OUT, "row_%02d.json" % i), orient="records")
    return len(df)

def observe():
    out = []
    for name in sorted(os.listdir(OUT)):
        with open(os.path.join(OUT, name)) as fh:
            out.append((name, fh.read()))
    return out

ARGS = lambda: (_data(),)
""",
    ),
    Loop(
        name="pandas_value_counts_per_category",
        divisible=True,
        why="each column's counts depend only on that column",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"c%d" % c: ["v%d" % ((j * (c + 1)) % 4) for j in range(20)] for c in range(8)})

def f(df):
    counts = {}
    for col in df.columns:
        counts[col] = df[col].value_counts().sort_index().to_dict()
    return counts

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_leaderboard_loc_append_rank",
        divisible=False,
        why="each rank reads the rows earlier iterations appended to the board",
        needs="pandas",
        source="""
import pandas as pd

def f(scores):
    board = pd.DataFrame(columns=["player", "score"])
    ranks = []
    for player, score in scores:
        board.loc[len(board)] = [player, score]
        ranks.append(int((board["score"] > score).sum()) + 1)
    return ranks

ARGS = lambda: ([("p%d" % k, (k * 37) % 50) for k in range(14)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_module_log_append_only",
        divisible=True,
        why="iterations only append to the module-level log; none reads it",
        needs="pandas",
        source="""
import pandas as pd

LOG = []

def f(frames):
    for name, frame in frames:
        LOG.append({"name": name, "rows": len(frame), "nulls": int(frame.isna().sum().sum())})
    return len(LOG)

ARGS = lambda: ([("t%d" % k, pd.DataFrame({"a": [None if j == k else j for j in range(10)]})) for k in range(10)],)
observe = lambda: list(LOG)
""",
    ),
    Loop(
        name="pandas_manual_ewma",
        divisible=False,
        why="each smoothed value reads the previous smoothed value",
        needs="pandas",
        source="""
import pandas as pd

def f(series, alpha):
    ema = series.iloc[0]
    smoothed = []
    for x in series:
        ema = alpha * x + (1 - alpha) * ema
        smoothed.append(round(float(ema), 8))
    return smoothed

ARGS = lambda: (pd.Series([float((k * 3) % 10) for k in range(25)]), 0.3)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_groups_assign_team_mean",
        divisible=True,
        why="each group writes its own rows' cells and reads only its own points",
        needs="pandas",
        source="""
import pandas as pd

DF = pd.DataFrame({"team": ["t%d" % (k % 8) for k in range(40)], "pts": [float((k * 11) % 23) for k in range(40)]})
DF["team_mean"] = 0.0

def f():
    for name, idx in DF.groupby("team").groups.items():
        DF.loc[idx, "team_mean"] = DF.loc[idx, "pts"].mean()
    return DF["team_mean"].round(6).tolist()

ARGS = lambda: ()
observe = lambda: DF.round(6).to_dict(orient="list")
""",
    ),
    Loop(
        name="pandas_read_csv_chunks",
        divisible=True,
        why="each chunk's total depends only on that chunk",
        needs="pandas",
        source="""
import os
import pandas as pd

IN = "in_pandas_read_csv_chunks"

def _file():
    os.makedirs(IN, exist_ok=True)
    path = os.path.join(IN, "big.csv")
    pd.DataFrame({"v": [float(k % 13) for k in range(100)]}).to_csv(path, index=False)
    return path

def f(path):
    totals = []
    for chunk in pd.read_csv(path, chunksize=10):
        totals.append(float(chunk["v"].sum()))
    return totals

ARGS = lambda: (_file(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_grow_category_mapping",
        divisible=False,
        why="each code is the size of the mapping earlier rows built",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    cities = ["Boston", "Austin", "Boston", "Denver", "Austin", "Miami", "Reno", "Denver", "Tampa", "Boston"]
    return pd.DataFrame({"city": cities})

def f(df):
    mapping = {}
    codes = []
    for city in df["city"]:
        if city not in mapping:
            mapping[city] = len(mapping)
        codes.append(mapping[city])
    return codes, mapping

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pandas_rename_columns_dict",
        divisible=True,
        why="each new name depends only on the old name",
        needs="pandas",
        source="""
import pandas as pd

def _data():
    return pd.DataFrame({"Col Name %d " % k: [k] for k in range(10)})

def f(df):
    new_names = {}
    for col in df.columns:
        new_names[col] = col.strip().lower().replace(" ", "_")
    df = df.rename(columns=new_names)
    return list(df.columns)

ARGS = lambda: (_data(),)
observe = lambda: None
""",
    ),
]

SKLEARN = [
    Loop(
        name="sklearn_kfold_manual_scores",
        divisible=True,
        why="a new model is fit per fold; folds come from a fixed random_state",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold

def f(X, y):
    kf = KFold(n_splits=8, shuffle=True, random_state=0)
    scores = []
    for train_idx, test_idx in kf.split(X):
        clf = LogisticRegression(max_iter=500)
        clf.fit(X[train_idx], y[train_idx])
        scores.append(float(clf.score(X[test_idx], y[test_idx])))
    return scores

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_kfold_scaler_per_fold",
        divisible=True,
        why="the scaler and model are fit fresh on each fold's training rows",
        needs="sklearn",
        source="""
from sklearn.datasets import load_wine
from sklearn.model_selection import StratifiedKFold
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC

def f(X, y):
    skf = StratifiedKFold(n_splits=8, shuffle=True, random_state=42)
    accs = []
    for fold, (tr, te) in enumerate(skf.split(X, y)):
        scaler = StandardScaler()
        X_tr = scaler.fit_transform(X[tr])
        X_te = scaler.transform(X[te])
        model = SVC(kernel="rbf", C=1.0)
        model.fit(X_tr, y[tr])
        accs.append((fold, round(float(model.score(X_te, y[te])), 6)))
    return accs

ARGS = lambda: load_wine(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_grid_over_C",
        divisible=True,
        why="each C gets its own freshly built model",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.model_selection import train_test_split
from sklearn.svm import SVC

def f(X, y):
    X_tr, X_te, y_tr, y_te = train_test_split(X, y, test_size=0.3, random_state=0)
    results = {}
    for C in [0.001, 0.01, 0.1, 0.5, 1, 5, 10, 100]:
        clf = SVC(C=C, kernel="linear").fit(X_tr, y_tr)
        results[C] = float(clf.score(X_te, y_te))
    return results

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_grid_product_tree",
        divisible=True,
        why="each (depth, leaf) pair fits its own tree with a fixed random_state",
        needs="sklearn",
        source="""
from itertools import product
from sklearn.datasets import load_wine
from sklearn.model_selection import train_test_split
from sklearn.tree import DecisionTreeClassifier

def f(X, y):
    X_tr, X_te, y_tr, y_te = train_test_split(X, y, random_state=1)
    best = []
    for depth, leaf in product([2, 3, 4, 6], [1, 5, 10]):
        tree = DecisionTreeClassifier(max_depth=depth, min_samples_leaf=leaf, random_state=0)
        tree.fit(X_tr, y_tr)
        best.append({"depth": depth, "leaf": leaf, "acc": float(tree.score(X_te, y_te))})
    return best

ARGS = lambda: load_wine(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_model_outside_refit_subsets",
        divisible=True,
        why="the shared model is refit fully each time; its score depends only on that subset",
        needs="sklearn",
        source="""
from sklearn.datasets import load_wine
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import scale

def f(X, y, subsets):
    model = LogisticRegression(max_iter=1000)
    scores = []
    for cols in subsets:
        model.fit(X[:, cols], y)
        scores.append(round(float(model.score(X[:, cols], y)), 6))
    return scores

def _args():
    X, y = load_wine(return_X_y=True)
    return scale(X), y, [[k, (k + 3) % 13, (k + 7) % 13] for k in range(10)]

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_warm_start_logreg_path",
        divisible=False,
        why="warm_start makes each fit start from the coefficients the previous C left",
        needs="sklearn",
        source="""
import warnings
from sklearn.datasets import load_iris
from sklearn.linear_model import LogisticRegression

def f(X, y):
    warnings.filterwarnings("ignore")
    clf = LogisticRegression(warm_start=True, max_iter=5)
    coefs = []
    for C in [0.01, 0.03, 0.1, 0.3, 1.0, 3.0, 10.0, 30.0]:
        clf.set_params(C=C)
        clf.fit(X, y)
        coefs.append([round(float(c), 6) for c in clf.coef_[0]])
    return coefs

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_sgd_partial_fit_batches",
        divisible=False,
        why="partial_fit updates the model the earlier batches trained",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import make_classification
from sklearn.linear_model import SGDClassifier

def f(X, y):
    clf = SGDClassifier(random_state=0)
    classes = np.unique(y)
    scores = []
    for start in range(0, len(X), 25):
        xb, yb = X[start:start + 25], y[start:start + 25]
        clf.partial_fit(xb, yb, classes=classes)
        scores.append(float(clf.score(X, y)))
    return scores

ARGS = lambda: make_classification(n_samples=250, n_features=6, random_state=3)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_mlp_partial_fit_epochs",
        divisible=False,
        why="each epoch continues training the network earlier epochs left",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.neural_network import MLPClassifier

def f(X, y, epochs):
    X = X / 16.0
    net = MLPClassifier(hidden_layer_sizes=(16,), random_state=0)
    losses = []
    for epoch in range(epochs):
        net.partial_fit(X, y, classes=list(range(10)))
        losses.append(round(float(net.loss_), 8))
    return losses

def _args():
    X, y = load_digits(return_X_y=True)
    return X[:300], y[:300], 10

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_per_class_precision_recall",
        divisible=True,
        why="each class's metrics read only fixed predictions",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.metrics import precision_score, recall_score
from sklearn.naive_bayes import GaussianNB

def f(X, y):
    pred = GaussianNB().fit(X, y).predict(X)
    report = {}
    for cls in range(10):
        p = precision_score(y == cls, pred == cls)
        r = recall_score(y == cls, pred == cls)
        report[cls] = (round(float(p), 6), round(float(r), 6))
    return report

ARGS = lambda: load_digits(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_pipeline_select_k",
        divisible=True,
        why="each k builds and fits its own pipeline",
        needs="sklearn",
        source="""
from sklearn.datasets import load_wine
from sklearn.feature_selection import SelectKBest, f_classif
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import cross_val_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

def f(X, y):
    scores = {}
    for k in range(1, 11):
        pipe = Pipeline([
            ("scale", StandardScaler()),
            ("select", SelectKBest(f_classif, k=k)),
            ("clf", LogisticRegression(max_iter=500)),
        ])
        scores[k] = round(float(cross_val_score(pipe, X, y, cv=3).mean()), 6)
    return scores

ARGS = lambda: load_wine(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_rf_random_state_none_global_seed",
        divisible=False,
        why="random_state=None draws from the global NumPy generator seeded once before the loop",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import load_iris
from sklearn.ensemble import RandomForestClassifier

def f(X, y):
    np.random.seed(0)
    importances = []
    for trial in range(8):
        rf = RandomForestClassifier(n_estimators=5, random_state=None)
        rf.fit(X, y)
        importances.append([round(float(v), 6) for v in rf.feature_importances_])
    return importances

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_shared_randomstate_forests",
        divisible=False,
        why="one RandomState is passed to every forest and advanced by each fit",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import load_wine
from sklearn.ensemble import RandomForestClassifier

def f(X, y, n_trials):
    rs = np.random.RandomState(42)
    oob = []
    for _ in range(n_trials):
        rf = RandomForestClassifier(n_estimators=10, oob_score=True, random_state=rs)
        rf.fit(X, y)
        oob.append(round(float(rf.oob_score_), 6))
    return oob

def _args():
    X, y = load_wine(return_X_y=True)
    return X, y, 8

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_fixed_seed_per_fit",
        divisible=True,
        why="each fit uses its own fixed integer seed",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.ensemble import ExtraTreesClassifier

def f(X, y):
    acc = []
    for seed in range(10):
        et = ExtraTreesClassifier(n_estimators=5, random_state=seed).fit(X, y)
        acc.append(float(et.score(X, y)))
    return acc

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_split_seeds_knn",
        divisible=True,
        why="each split uses its own seed and its own model",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.model_selection import train_test_split
from sklearn.neighbors import KNeighborsClassifier

def f(X, y):
    scores = []
    for seed in range(12):
        X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.25, random_state=seed, stratify=y)
        knn = KNeighborsClassifier(n_neighbors=5)
        knn.fit(X_train, y_train)
        scores.append(round(float(knn.score(X_test, y_test)), 6))
    return sum(scores) / len(scores), scores

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_one_model_per_dataset",
        divisible=True,
        why="each dataset gets its own model",
        needs="sklearn",
        source="""
from sklearn.datasets import make_classification
from sklearn.naive_bayes import GaussianNB

def f(datasets):
    results = []
    for i, (X, y) in enumerate(datasets):
        nb = GaussianNB().fit(X, y)
        results.append((i, round(float(nb.score(X, y)), 6)))
    return results

ARGS = lambda: ([make_classification(n_samples=80, n_features=5, random_state=s) for s in range(9)],)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_feature_pair_combinations",
        divisible=True,
        why="each feature pair fits its own tree with a fixed seed",
        needs="sklearn",
        source="""
from itertools import combinations
from sklearn.datasets import load_wine
from sklearn.model_selection import cross_val_score
from sklearn.tree import DecisionTreeClassifier

def f(X, y):
    pair_scores = {}
    for i, j in combinations(range(5), 2):
        clf = DecisionTreeClassifier(max_depth=3, random_state=0)
        pair_scores[(i, j)] = round(float(cross_val_score(clf, X[:, [i, j]], y, cv=3).mean()), 6)
    return pair_scores

ARGS = lambda: load_wine(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_kmeans_elbow",
        divisible=True,
        why="each k fits its own KMeans with a fixed random_state",
        needs="sklearn",
        source="""
from sklearn.cluster import KMeans
from sklearn.datasets import load_iris

def f(X):
    inertias = []
    for k in range(1, 10):
        km = KMeans(n_clusters=k, n_init=3, random_state=0)
        km.fit(X)
        inertias.append(round(float(km.inertia_), 6))
    return inertias

ARGS = lambda: (load_iris().data,)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_kmeans_init_previous_window",
        divisible=False,
        why="each window's KMeans starts from the centers the previous window found",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.cluster import KMeans
from sklearn.datasets import make_blobs

def f(X, window):
    centers = X[:3]
    history = []
    for start in range(0, len(X), window):
        km = KMeans(n_clusters=3, init=centers, n_init=1)
        km.fit(X[start:start + window])
        centers = km.cluster_centers_
        history.append(np.round(centers, 6).tolist())
    return history

def _args():
    X, _ = make_blobs(n_samples=240, centers=3, random_state=7)
    return X, 30

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_compare_models_cross_val",
        divisible=True,
        why="each model is cross-validated on its own; seeds are fixed",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression, RidgeClassifier
from sklearn.model_selection import cross_val_score
from sklearn.naive_bayes import GaussianNB
from sklearn.neighbors import KNeighborsClassifier
from sklearn.svm import SVC
from sklearn.tree import DecisionTreeClassifier

MODELS = {
    "logreg": LogisticRegression(max_iter=500),
    "lda": LinearDiscriminantAnalysis(),
    "knn": KNeighborsClassifier(),
    "tree": DecisionTreeClassifier(random_state=0),
    "nb": GaussianNB(),
    "svm": SVC(),
    "ridge": RidgeClassifier(),
    "rf": RandomForestClassifier(n_estimators=10, random_state=0),
}

def f(X, y):
    results = []
    for name, model in MODELS.items():
        cv = cross_val_score(model, X, y, cv=4)
        results.append((name, round(float(cv.mean()), 6), round(float(cv.std()), 6)))
    return results

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_stratified_confusion_sum",
        divisible=True,
        why="a += sum of per-fold confusion matrices, each from a fresh model",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import load_iris
from sklearn.metrics import confusion_matrix
from sklearn.model_selection import StratifiedKFold
from sklearn.tree import DecisionTreeClassifier

def f(X, y):
    total_cm = np.zeros((3, 3), dtype=int)
    for tr, te in StratifiedKFold(n_splits=10, shuffle=True, random_state=0).split(X, y):
        clf = DecisionTreeClassifier(random_state=0).fit(X[tr], y[tr])
        total_cm += confusion_matrix(y[te], clf.predict(X[te]), labels=[0, 1, 2])
    return total_cm.tolist()

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_one_vs_rest_digits_auc",
        divisible=True,
        why="each digit fits its own binary model",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score

def f(X, y):
    X = X / 16.0
    aucs = {}
    for digit in range(10):
        y_bin = (y == digit).astype(int)
        clf = LogisticRegression(max_iter=300).fit(X, y_bin)
        aucs[digit] = round(float(roc_auc_score(y_bin, clf.predict_proba(X)[:, 1])), 6)
    return aucs

def _args():
    X, y = load_digits(return_X_y=True)
    return X[:500], y[:500]

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_manual_learning_curve",
        divisible=True,
        why="each training size fits its own model on a fixed prefix",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.naive_bayes import GaussianNB

def f(X, y, sizes):
    X_test, y_test = X[1000:], y[1000:]
    curve = []
    for n in sizes:
        model = GaussianNB().fit(X[:n], y[:n])
        curve.append((n, round(float(model.score(X_test, y_test)), 6)))
    return curve

def _args():
    X, y = load_digits(return_X_y=True)
    return X, y, [50, 100, 200, 300, 400, 500, 700, 1000]

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_pca_variance_sweep",
        divisible=True,
        why="each PCA is fit fresh with its own component count",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.decomposition import PCA

def f(X):
    explained = []
    for n in range(1, 11):
        pca = PCA(n_components=n, svd_solver="full")
        pca.fit(X)
        explained.append(round(float(pca.explained_variance_ratio_.sum()), 6))
    return explained

ARGS = lambda: (load_digits().data[:400],)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_scaler_partial_fit_stream",
        divisible=False,
        why="partial_fit folds each batch into the running mean earlier batches left",
        needs="sklearn",
        source="""
from sklearn.datasets import load_wine
from sklearn.preprocessing import StandardScaler

def f(X, batch):
    scaler = StandardScaler()
    means = []
    for start in range(0, len(X), batch):
        scaler.partial_fit(X[start:start + batch])
        means.append(round(float(scaler.mean_[0]), 8))
    return means

ARGS = lambda: (load_wine().data, 20)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_incremental_pca_batches",
        divisible=False,
        why="IncrementalPCA.partial_fit updates the components earlier batches fitted",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.decomposition import IncrementalPCA

def f(X):
    ipca = IncrementalPCA(n_components=3)
    var = []
    for batch_id, start in enumerate(range(0, 400, 40)):
        ipca.partial_fit(X[start:start + 40])
        var.append((batch_id, round(float(ipca.explained_variance_ratio_.sum()), 6)))
    return var

ARGS = lambda: (load_digits().data[:400],)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_gbm_warm_start_estimators",
        divisible=False,
        why="warm_start adds trees to the ensemble the previous iteration grew",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.ensemble import GradientBoostingClassifier

def f(X, y):
    gb = GradientBoostingClassifier(warm_start=True, max_depth=2, random_state=0)
    scores = []
    for n in range(5, 45, 5):
        gb.n_estimators = n
        gb.fit(X, y)
        scores.append((n, round(float(gb.train_score_[-1]), 8)))
    return scores

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_rf_warm_start_grow_forest",
        divisible=False,
        why="warm_start keeps the trees earlier iterations grew and adds new ones",
        needs="sklearn",
        source="""
from sklearn.datasets import load_wine
from sklearn.ensemble import RandomForestClassifier

def f(X, y):
    rf = RandomForestClassifier(warm_start=True, oob_score=True, random_state=0, n_estimators=10)
    oob = {}
    for n_trees in range(10, 50, 5):
        rf.set_params(n_estimators=n_trees)
        rf.fit(X, y)
        oob[n_trees] = round(float(rf.oob_score_), 6)
    return oob

ARGS = lambda: load_wine(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_label_encoder_per_column",
        divisible=True,
        why="each column gets its own encoder",
        needs="sklearn",
        source="""
from sklearn.preprocessing import LabelEncoder

def f(table):
    encoded = {}
    encoders = {}
    for col, values in table.items():
        le = LabelEncoder()
        encoded[col] = [int(v) for v in le.fit_transform(values)]
        encoders[col] = list(le.classes_)
    return encoded, encoders

ARGS = lambda: ({"c%d" % c: ["v%d" % ((j * (c + 2)) % 5) for j in range(12)] for c in range(9)},)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_encoder_outside_refit",
        divisible=True,
        why="one encoder made outside is refit fully on each column alone",
        needs="sklearn",
        source="""
from sklearn.preprocessing import OrdinalEncoder

def f(columns):
    enc = OrdinalEncoder()
    codes = []
    for values in columns:
        enc.fit([[v] for v in values])
        codes.append([float(c) for c in enc.transform([[v] for v in values]).ravel()])
    return codes

ARGS = lambda: ([["k%d" % ((j + c) % (c + 2)) for j in range(8)] for c in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_manual_bagging_shared_rng",
        divisible=False,
        why="the bootstrap indices come from one RandomState drawn from in every iteration",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import load_iris
from sklearn.tree import DecisionTreeClassifier

def f(X, y, n_bags):
    rng = np.random.RandomState(0)
    votes = np.zeros((len(X), 3), dtype=int)
    for b in range(n_bags):
        idx = rng.randint(0, len(X), len(X))
        tree = DecisionTreeClassifier(max_depth=2, random_state=0).fit(X[idx], y[idx])
        votes[np.arange(len(X)), tree.predict(X)] += 1
    return votes.argmax(axis=1).tolist()

def _args():
    X, y = load_iris(return_X_y=True)
    return X, y, 10

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_manual_bagging_seed_per_bag",
        divisible=True,
        why="each bag seeds its own RandomState with its index",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import load_iris
from sklearn.tree import DecisionTreeClassifier

def f(X, y, n_bags):
    preds = []
    for b in range(n_bags):
        rng = np.random.RandomState(b)
        idx = rng.randint(0, len(X), len(X))
        tree = DecisionTreeClassifier(max_depth=2, random_state=b).fit(X[idx], y[idx])
        preds.append(tree.predict(X[:10]).tolist())
    return preds

def _args():
    X, y = load_iris(return_X_y=True)
    return X, y, 10

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_gridsearch_per_dataset",
        divisible=True,
        why="each dataset runs its own grid search with fixed seeds",
        needs="sklearn",
        source="""
from sklearn.datasets import make_classification
from sklearn.model_selection import GridSearchCV
from sklearn.tree import DecisionTreeClassifier

def f(datasets):
    best = {}
    for name, (X, y) in datasets.items():
        gs = GridSearchCV(DecisionTreeClassifier(random_state=0), {"max_depth": [1, 2, 4]}, cv=3)
        gs.fit(X, y)
        best[name] = (gs.best_params_["max_depth"], round(float(gs.best_score_), 6))
    return best

ARGS = lambda: ({"d%d" % s: make_classification(n_samples=60, n_features=4, n_informative=2, random_state=s) for s in range(8)},)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_print_model_report",
        divisible=True,
        why="each line printed comes from its own model; nothing else is shared",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.model_selection import train_test_split
from sklearn.neighbors import KNeighborsClassifier

def f(X, y):
    X_tr, X_te, y_tr, y_te = train_test_split(X, y, random_state=0)
    for k in range(1, 16, 2):
        knn = KNeighborsClassifier(n_neighbors=k).fit(X_tr, y_tr)
        print(f"k={k:2d}  train={knn.score(X_tr, y_tr):.3f}  test={knn.score(X_te, y_te):.3f}")

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_dump_model_per_fold",
        divisible=True,
        why="one separate model file per fold",
        needs="sklearn",
        source="""
import os
import joblib
from sklearn.datasets import load_iris
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold

OUT = "out_sklearn_dump_model_per_fold"

def f(X, y):
    os.makedirs(OUT, exist_ok=True)
    for fold, (tr, te) in enumerate(KFold(n_splits=8, shuffle=True, random_state=3).split(X)):
        model = LogisticRegression(max_iter=500).fit(X[tr], y[tr])
        joblib.dump(model, os.path.join(OUT, f"fold_{fold}.joblib"))
    return sorted(os.listdir(OUT))

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        model = joblib.load(os.path.join(OUT, name))
        out[name] = [round(float(v), 6) for v in model.coef_.ravel()]
    return out

ARGS = lambda: load_iris(return_X_y=True)
""",
    ),
    Loop(
        name="sklearn_append_scores_one_csv",
        divisible=False,
        why="every iteration appends a line to one shared results file",
        needs="sklearn",
        source="""
import os
from sklearn.datasets import load_wine
from sklearn.ensemble import RandomForestClassifier
from sklearn.model_selection import cross_val_score

OUT = "out_sklearn_append_scores_one_csv"
PATH = os.path.join(OUT, "results.csv")

def f(X, y):
    os.makedirs(OUT, exist_ok=True)
    with open(PATH, "w") as fh:
        fh.write("max_depth,score\\n")
    for depth in range(1, 9):
        clf = RandomForestClassifier(n_estimators=5, max_depth=depth, random_state=0)
        score = cross_val_score(clf, X, y, cv=3).mean()
        with open(PATH, "a") as fh:
            fh.write(f"{depth},{score:.6f}\\n")
    return PATH

def observe():
    with open(PATH) as fh:
        return fh.read()

ARGS = lambda: load_wine(return_X_y=True)
""",
    ),
    Loop(
        name="sklearn_threshold_sweep",
        divisible=True,
        why="each threshold reads only probabilities computed before the loop",
        needs="sklearn",
        source="""
from sklearn.datasets import make_classification
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score

def f(X, y):
    proba = LogisticRegression().fit(X, y).predict_proba(X)[:, 1]
    f1s = []
    for t in [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]:
        f1s.append((t, round(float(f1_score(y, (proba >= t).astype(int))), 6)))
    best_t = max(f1s, key=lambda p: p[1])[0]
    return best_t, f1s

ARGS = lambda: make_classification(n_samples=200, n_features=5, random_state=11)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_nested_cv_inner_grid",
        divisible=True,
        why="each outer fold runs its own inner search with fresh models",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.model_selection import KFold, cross_val_score
from sklearn.svm import SVC

def f(X, y):
    outer = KFold(n_splits=8, shuffle=True, random_state=0)
    outer_scores = []
    for tr, te in outer.split(X):
        best_C, best_score = None, -1.0
        for C in [0.1, 1.0, 10.0]:
            s = cross_val_score(SVC(C=C), X[tr], y[tr], cv=3).mean()
            if s > best_score:
                best_C, best_score = C, s
        model = SVC(C=best_C).fit(X[tr], y[tr])
        outer_scores.append((best_C, round(float(model.score(X[te], y[te])), 6)))
    return outer_scores

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_sgd_early_stopping_patience",
        divisible=False,
        why="each epoch trains the model earlier epochs left and compares with the best so far",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import make_classification
from sklearn.linear_model import SGDClassifier

def f(X, y, max_epochs):
    X_tr, y_tr, X_val, y_val = X[:200], y[:200], X[200:], y[200:]
    clf = SGDClassifier(loss="log_loss", random_state=0)
    best, bad_epochs, history = -1.0, 0, []
    for epoch in range(max_epochs):
        clf.partial_fit(X_tr, y_tr, classes=np.array([0, 1]))
        val = float(clf.score(X_val, y_val))
        history.append(val)
        if val > best:
            best, bad_epochs = val, 0
            continue
        bad_epochs += 1
    return best, bad_epochs, history

def _args():
    X, y = make_classification(n_samples=300, n_features=8, random_state=5)
    return X, y, 12

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_module_config_models",
        divisible=True,
        why="each config entry builds and fits its own model with a fixed seed",
        needs="sklearn",
        source="""
from sklearn.datasets import load_wine
from sklearn.ensemble import GradientBoostingClassifier, RandomForestClassifier
from sklearn.model_selection import train_test_split

CONFIG = {
    "rf_small": (RandomForestClassifier, {"n_estimators": 5, "max_depth": 2}),
    "rf_medium": (RandomForestClassifier, {"n_estimators": 10, "max_depth": 4}),
    "rf_deep": (RandomForestClassifier, {"n_estimators": 10, "max_depth": None}),
    "rf_sqrt": (RandomForestClassifier, {"n_estimators": 8, "max_features": "sqrt"}),
    "gb_fast": (GradientBoostingClassifier, {"n_estimators": 5, "learning_rate": 0.5}),
    "gb_slow": (GradientBoostingClassifier, {"n_estimators": 10, "learning_rate": 0.05}),
    "gb_stumps": (GradientBoostingClassifier, {"n_estimators": 10, "max_depth": 1}),
    "gb_sub": (GradientBoostingClassifier, {"n_estimators": 8, "subsample": 0.7}),
}

def f(X, y):
    X_tr, X_te, y_tr, y_te = train_test_split(X, y, random_state=0)
    scores = {}
    for name in CONFIG:
        cls, params = CONFIG[name]
        model = cls(random_state=0, **params)
        model.fit(X_tr, y_tr)
        scores[name] = round(float(model.score(X_te, y_te)), 6)
    return scores

ARGS = lambda: load_wine(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_global_best_model",
        divisible=False,
        why="each iteration compares with and overwrites the module-level best an earlier one left",
        needs="sklearn",
        source="""
from sklearn.datasets import load_iris
from sklearn.model_selection import cross_val_score
from sklearn.neighbors import KNeighborsClassifier

BEST = {"k": None, "score": -1.0}

def f(X, y):
    for k in range(1, 20, 2):
        score = float(cross_val_score(KNeighborsClassifier(n_neighbors=k), X, y, cv=5).mean())
        if score > BEST["score"]:
            BEST["k"] = k
            BEST["score"] = round(score, 6)
    return BEST["k"]

ARGS = lambda: load_iris(return_X_y=True)
observe = lambda: dict(BEST)
""",
    ),
    Loop(
        name="sklearn_regression_alpha_sweep",
        divisible=True,
        why="each alpha fits its own Ridge model",
        needs="sklearn",
        source="""
import numpy as np
from sklearn.datasets import load_diabetes
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_squared_error

def f(X, y):
    rmse = {}
    for alpha in np.logspace(-3, 2, 9):
        model = Ridge(alpha=alpha).fit(X[:300], y[:300])
        rmse[round(float(alpha), 6)] = round(float(np.sqrt(mean_squared_error(y[300:], model.predict(X[300:])))), 6)
    return rmse

ARGS = lambda: load_diabetes(return_X_y=True)
observe = lambda: None
""",
    ),
    Loop(
        name="sklearn_feature_importance_rank_dict",
        divisible=True,
        why="each target class fits its own fixed-seed forest",
        needs="sklearn",
        source="""
from sklearn.datasets import load_digits
from sklearn.ensemble import RandomForestClassifier

def f(X, y):
    top = {}
    for digit in range(10):
        rf = RandomForestClassifier(n_estimators=5, max_depth=4, random_state=digit)
        rf.fit(X, (y == digit).astype(int))
        order = rf.feature_importances_.argsort()[::-1][:3]
        top[digit] = [int(i) for i in order]
    return top

def _args():
    X, y = load_digits(return_X_y=True)
    return X[:400], y[:400]

ARGS = _args
observe = lambda: None
""",
    ),
]

LOOPS = PANDAS + SKLEARN
