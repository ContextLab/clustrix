"""Standard library and logging loops (see tests/property/loop_corpus.py)."""

from tests.property.loop_corpus import Loop

LOOPS = [
    # ------------------------------------------------------------------
    # str / re / json / csv
    # ------------------------------------------------------------------
    Loop(
        name="stdlib_clean_titles",
        divisible=True,
        why="each title is cleaned from its own string",
        source=r"""
def f(titles):
    cleaned = []
    for t in titles:
        t = t.strip().replace("_", " ")
        cleaned.append(t.title())
    return cleaned

ARGS = lambda: ([f"  the_{w}_report_{i} " for i, w in enumerate("abcdefghijkl")],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_word_counts_per_doc",
        divisible=True,
        why="a Counter is built per document and stored under its key",
        source=r"""
from collections import Counter

DOCS = {
    f"doc{i}": " ".join(["spam", "eggs", "ham"][: 1 + i % 3] * (i + 1))
    for i in range(10)
}

def f(docs):
    counts = {}
    for name, text in docs.items():
        c = Counter(text.split())
        counts[name] = dict(c.most_common())
    return counts

ARGS = lambda: (DOCS,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_regex_extract_emails",
        divisible=True,
        why="each line's matches depend only on the line",
        source=r"""
import re

EMAIL = re.compile(r"[\w.]+@[\w]+\.(?:com|org)")

def f(lines):
    found = []
    for line in lines:
        found.extend(EMAIL.findall(line))
    return found

ARGS = lambda: ([f"contact user{i}@example.com or admin{i}@site.org now" for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_json_parse_records",
        divisible=True,
        why="each line is parsed alone; bad lines are skipped with continue",
        source=r"""
import json

def f(lines):
    records = []
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("score", 0) < 3:
            continue
        records.append((rec["id"], rec["score"] * 2))
    return records

ARGS = lambda: ([('{"id": %d, "score": %d}' % (i, i % 7)) if i % 4 else "{bad json" for i in range(20)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_csv_row_totals",
        divisible=True,
        why="each row's total is computed from that row",
        source=r"""
import csv
import io

CSV_TEXT = "name,q1,q2,q3\n" + "\n".join(f"item{i},{i},{i*2},{i*3}" for i in range(12))

def f(text):
    reader = csv.DictReader(io.StringIO(text))
    totals = {}
    for row in reader:
        totals[row["name"]] = sum(int(row[k]) for k in ("q1", "q2", "q3"))
    return totals

ARGS = lambda: (CSV_TEXT,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_total_utf8_bytes",
        divisible=True,
        why="a += total of per-item lengths",
        source=r"""
def f(words):
    total = 0
    for w in words:
        total += len(w.encode("utf-8"))
    return total

ARGS = lambda: (["café", "naïve", "über", "plain", "日本", "ok"] * 3,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_sha256_per_item",
        divisible=True,
        why="each digest depends only on its item",
        source=r"""
import hashlib

def f(names):
    digests = {}
    for name in names:
        digests[name] = hashlib.sha256(name.encode()).hexdigest()[:16]
    return digests

ARGS = lambda: ([f"sample_{i:03d}.dat" for i in range(15)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_struct_pack_records",
        divisible=True,
        why="each record is packed and unpacked on its own",
        source=r"""
import struct

FMT = "<iHf"

def f(records):
    out = []
    for rec_id, flags, value in records:
        blob = struct.pack(FMT, rec_id, flags, value)
        out.append((len(blob), struct.unpack(FMT, blob)))
    return out

ARGS = lambda: ([(i, i % 4, i * 0.5) for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_hex_checksum_struct",
        divisible=True,
        why="each packet's checksum uses only its own bytes",
        source=r"""
import struct

def checksum(data):
    return sum(data) & 0xFFFF

def f(packets):
    results = []
    for seq, payload in enumerate(packets):
        header = struct.pack(">HH", seq, len(payload))
        results.append(f"{seq}:{checksum(header + payload):04x}")
    return results

ARGS = lambda: ([bytes(range(i, i + 8)) for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_textwrap_paragraphs",
        divisible=True,
        why="each paragraph is wrapped independently",
        source=r"""
import textwrap

def f(paragraphs, width=30):
    wrapped = []
    for p in paragraphs:
        wrapped.append(textwrap.fill(p, width=width))
    return wrapped

ARGS = lambda: ([("lorem ipsum dolor sit amet " * (i + 1)).strip() for i in range(9)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_slug_comprehension",
        divisible=True,
        why="comprehension statement, each slug from its title",
        source=r"""
import re

def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower())
    return s.strip("-")

def f(titles):
    slugs = [slugify(t) for t in titles]
    return slugs

ARGS = lambda: ([f"Chapter {i}: The {w} Problem!" for i, w in enumerate(["Big", "Small", "Odd", "Even", "Hard", "Easy", "New", "Old", "Last"])],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_word_lengths_dictcomp",
        divisible=True,
        why="dict comprehension statement keyed by each word",
        source=r"""
def f(words):
    lengths = {w: len(w) for w in words}
    return lengths

ARGS = lambda: ("the quick brown fox jumps over the lazy dog again and again".split(),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_parse_key_value_class",
        divisible=True,
        why="a stateless parser object handles each line alone",
        source=r"""
class ConfigLine:
    def __init__(self, sep="="):
        self.sep = sep

    def parse(self, line):
        key, _, value = line.partition(self.sep)
        return key.strip(), value.strip()

PARSER = ConfigLine()

def f(lines):
    settings = {}
    for line in lines:
        if not line or line.startswith("#"):
            continue
        k, v = PARSER.parse(line)
        settings[k] = v
    return settings

ARGS = lambda: ([f"opt{i} = {i * 3}" if i % 3 else f"# comment {i}" for i in range(14)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_namedtuple_records",
        divisible=True,
        why="each record is converted from its own tuple",
        source=r"""
from collections import namedtuple

Point = namedtuple("Point", "x y")

def f(pairs):
    norms = []
    for x, y in pairs:
        p = Point(x, y)
        norms.append((p.x ** 2 + p.y ** 2) ** 0.5)
    return norms

ARGS = lambda: ([(i, i + 1) for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_defaultdict_group_by_letter",
        divisible=True,
        why="appends into a defaultdict built only by the loop",
        source=r"""
from collections import defaultdict

def f(words):
    groups = defaultdict(list)
    for w in words:
        groups[w[0]].append(w)
    return dict(groups)

ARGS = lambda: (["apple", "avocado", "banana", "blueberry", "cherry", "cranberry", "date", "fig", "grape", "guava"],)
observe = lambda: None
""",
    ),
    # ------------------------------------------------------------------
    # itertools / functools / math / statistics / fractions / decimal
    # ------------------------------------------------------------------
    Loop(
        name="stdlib_itertools_pair_distances",
        divisible=True,
        why="each pair's distance depends only on the pair",
        source=r"""
import itertools
import math

POINTS = [(i, (i * 7) % 5) for i in range(6)]

def f(points):
    dists = {}
    for (i, a), (j, b) in itertools.combinations(enumerate(points), 2):
        dists[(i, j)] = math.dist(a, b)
    return dists

ARGS = lambda: (POINTS,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_itertools_product_grid",
        divisible=True,
        why="each grid point is scored alone",
        source=r"""
import itertools

def score(lr, depth):
    return round(1.0 / (1 + abs(lr - 0.1) * 10 + abs(depth - 4)), 6)

def f(lrs, depths):
    results = {}
    for lr, depth in itertools.product(lrs, depths):
        results[(lr, depth)] = score(lr, depth)
    return results

ARGS = lambda: ([0.01, 0.05, 0.1, 0.5], [2, 3, 4, 5])
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_lru_cache_fib_per_item",
        divisible=True,
        why="the lru_cache memoises a pure function; results do not depend on it",
        source=r"""
from functools import lru_cache

@lru_cache(maxsize=None)
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)

def f(ns):
    out = []
    for n in ns:
        out.append(fib(n))
    return out

ARGS = lambda: (list(range(5, 40, 3)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_functools_reduce_per_row",
        divisible=True,
        why="reduce runs within each row",
        source=r"""
from functools import reduce
import operator

def f(rows):
    products = []
    for row in rows:
        products.append(reduce(operator.mul, row, 1))
    return products

ARGS = lambda: ([[1 + (i + j) % 4 for j in range(5)] for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_math_primes_continue",
        divisible=True,
        why="each number is tested alone; continue skips composites",
        source=r"""
import math

def f(numbers):
    primes = []
    for n in numbers:
        if n < 2:
            continue
        if any(n % d == 0 for d in range(2, math.isqrt(n) + 1)):
            continue
        primes.append(n)
    return primes

ARGS = lambda: (list(range(60)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_nested_multiplication_table",
        divisible=True,
        why="each row of the table is built from its own index",
        source=r"""
def f(n):
    table = []
    for i in range(1, n + 1):
        row = []
        for j in range(1, n + 1):
            row.append(i * j)
        table.append(row)
    return table

ARGS = lambda: (9,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_zip_dot_product",
        divisible=True,
        why="a += sum of elementwise products",
        source=r"""
def f(a, b):
    dot = 0.0
    for x, y in zip(a, b):
        dot += x * y
    return dot

ARGS = lambda: ([i * 0.5 for i in range(20)], [1.0 / (i + 1) for i in range(20)])
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_statistics_per_group",
        divisible=True,
        why="each group's statistics use only its values",
        source=r"""
import statistics

def f(groups):
    summary = {}
    for name, values in groups.items():
        summary[name] = {
            "mean": statistics.mean(values),
            "median": statistics.median(values),
            "stdev": statistics.stdev(values),
        }
    return summary

ARGS = lambda: ({f"g{k}": [float((i * k) % 11) for i in range(1, 9)] for k in range(1, 10)},)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_fraction_terms",
        divisible=True,
        why="each term is a Fraction of its own index",
        source=r"""
from fractions import Fraction

def f(n):
    terms = []
    for k in range(1, n + 1):
        terms.append(str(Fraction(1, k) - Fraction(1, k + 1)))
    return terms

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_decimal_prices_with_tax",
        divisible=True,
        why="each price is quantized on its own",
        source=r"""
from decimal import Decimal, ROUND_HALF_UP

TAX = Decimal("0.0825")

def f(prices):
    totals = []
    for p in prices:
        gross = Decimal(p) * (1 + TAX)
        totals.append(str(gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)))
    return totals

ARGS = lambda: ([f"{i}.{i * 7 % 100:02d}" for i in range(1, 13)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_math_angles",
        divisible=True,
        why="each angle converted alone",
        source=r"""
import math

def f(degrees):
    coords = []
    for d in degrees:
        r = math.radians(d)
        coords.append((math.cos(r), math.sin(r)))
    return coords

ARGS = lambda: (list(range(0, 360, 30)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_random_per_seed_simulation",
        divisible=True,
        why="each replicate seeds its own random.Random(seed + i)",
        source=r"""
import random

def simulate(rng, steps=50):
    pos = 0
    for _ in range(steps):
        pos += rng.choice((-1, 1))
    return pos

def f(seed, n_reps):
    finals = []
    for i in range(n_reps):
        rng = random.Random(seed + i)
        finals.append(simulate(rng))
    return finals

ARGS = lambda: (100, 12)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_random_bootstrap_per_rep",
        divisible=True,
        why="each bootstrap replicate has its own seeded generator",
        source=r"""
import random
import statistics

DATA = [float((i * 37) % 23) for i in range(30)]

def f(data, reps):
    means = []
    for r in range(reps):
        rng = random.Random(r)
        sample = [rng.choice(data) for _ in data]
        means.append(statistics.mean(sample))
    return means

ARGS = lambda: (DATA, 10)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_global_tally_not_read",
        divisible=True,
        why="a module-level Counter is only incremented, never read during the loop",
        source=r"""
from collections import Counter

TALLY = Counter()

def f(events):
    labels = []
    for e in events:
        kind = "even" if e % 2 == 0 else "odd"
        TALLY[kind] += 1
        labels.append(kind)
    return labels

ARGS = lambda: (list(range(15)),)
observe = lambda: dict(sorted(TALLY.items()))
""",
    ),
    # ------------------------------------------------------------------
    # datetime / pathlib / files
    # ------------------------------------------------------------------
    Loop(
        name="stdlib_dates_weekday_names",
        divisible=True,
        why="each date's weekday depends only on the date",
        source=r"""
import datetime as dt

def f(start, n):
    names = {}
    for k in range(n):
        d = start + dt.timedelta(days=k)
        names[d.isoformat()] = d.strftime("%A")
    return names

ARGS = lambda: (dt.date(2024, 1, 1), 14)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_days_until_deadlines",
        divisible=True,
        why="comprehension statement over fixed dates",
        source=r"""
from datetime import date

TODAY = date(2024, 3, 15)

def f(deadlines):
    remaining = [(d - TODAY).days for d in deadlines]
    return remaining

ARGS = lambda: ([date(2024, m, 1 + m) for m in range(1, 13)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_parse_timestamps",
        divisible=True,
        why="each timestamp string is parsed alone",
        source=r"""
from datetime import datetime

def f(stamps):
    hours = []
    for s in stamps:
        t = datetime.strptime(s, "%Y-%m-%d %H:%M")
        hours.append((t.hour, t.minute, t.isoweekday()))
    return hours

ARGS = lambda: ([f"2023-06-{d:02d} {d % 24:02d}:{(d * 7) % 60:02d}" for d in range(1, 13)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_pathlib_write_per_item",
        divisible=True,
        why="each item writes its own file",
        source=r"""
from pathlib import Path

OUT = Path("out_stdlib_pathlib_write_per_item")

def f(items):
    OUT.mkdir(exist_ok=True)
    sizes = []
    for i, text in enumerate(items):
        p = OUT / f"item_{i:02d}.txt"
        p.write_text(text.upper())
        sizes.append(len(text))
    return sizes

ARGS = lambda: ([f"record number {i}" for i in range(10)],)
observe = lambda: [(p.name, p.read_text()) for p in sorted(OUT.glob("*.txt"))]
""",
    ),
    Loop(
        name="stdlib_json_dump_per_record",
        divisible=True,
        why="each record is dumped to its own json file",
        source=r"""
import json
import os

OUT = "out_stdlib_json_dump_per_record"

def f(records):
    os.makedirs(OUT, exist_ok=True)
    paths = []
    for rec in records:
        path = os.path.join(OUT, f"{rec['id']}.json")
        with open(path, "w") as fh:
            json.dump(rec, fh, sort_keys=True)
        paths.append(path)
    return paths

ARGS = lambda: ([{"id": f"r{i:02d}", "value": i * i, "tags": ["a", "b"][: i % 3]} for i in range(9)],)
observe = lambda: [open(os.path.join(OUT, n)).read() for n in sorted(os.listdir(OUT))]
""",
    ),
    Loop(
        name="stdlib_csv_writer_per_group",
        divisible=True,
        why="one csv file per group",
        source=r"""
import csv
from pathlib import Path

OUT = Path("out_stdlib_csv_writer_per_group")

def f(groups):
    OUT.mkdir(exist_ok=True)
    counts = {}
    for name, rows in groups.items():
        with open(OUT / f"{name}.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["x", "y"])
            w.writerows(rows)
        counts[name] = len(rows)
    return counts

ARGS = lambda: ({f"grp{k}": [(i, i * k) for i in range(k + 1)] for k in range(8)},)
observe = lambda: [(p.name, p.read_text()) for p in sorted(OUT.glob("*.csv"))]
""",
    ),
    Loop(
        name="stdlib_read_input_files",
        divisible=True,
        why="each input file is read and summarised alone",
        source=r"""
from pathlib import Path

IN = Path("in_stdlib_read_input_files")
IN.mkdir(exist_ok=True)
for _i in range(10):
    (IN / f"part{_i}.txt").write_text("\n".join(str(_i * j) for j in range(5)))

def f(folder):
    sums = {}
    for p in sorted(Path(folder).glob("*.txt")):
        nums = [int(x) for x in p.read_text().split()]
        sums[p.stem] = sum(nums)
    return sums

ARGS = lambda: ("in_stdlib_read_input_files",)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_hash_files_write_manifest_per_file",
        divisible=True,
        why="each file's md5 is written to its own sidecar file",
        source=r"""
import hashlib
from pathlib import Path

OUT = Path("out_stdlib_hash_files_write_manifest_per_file")

def f(blobs):
    OUT.mkdir(exist_ok=True)
    for name, data in blobs.items():
        digest = hashlib.md5(data).hexdigest()
        (OUT / f"{name}.md5").write_text(digest)
    return len(blobs)

ARGS = lambda: ({f"blob{i}": bytes([i]) * (i + 3) for i in range(9)},)
observe = lambda: [(p.name, p.read_text()) for p in sorted(OUT.iterdir())]
""",
    ),
    # ------------------------------------------------------------------
    # print
    # ------------------------------------------------------------------
    Loop(
        name="stdlib_print_progress",
        divisible=True,
        why="prints and squares per item; nothing shared",
        source=r"""
def f(items):
    results = []
    for i, x in enumerate(items):
        print(f"processing {i + 1}/{len(items)}: {x}")
        results.append(x ** 2)
    print("done")
    return results

ARGS = lambda: (list(range(3, 15)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_print_table_rows",
        divisible=True,
        why="each row is formatted and printed alone",
        source=r"""
def f(rows):
    print(f"{'name':<10}{'qty':>5}{'price':>8}")
    for name, qty, price in rows:
        print(f"{name:<10}{qty:>5}{price:>8.2f}")

ARGS = lambda: ([(f"item{i}", i * 2, i * 1.25) for i in range(10)],)
observe = lambda: None
""",
    ),
    # ------------------------------------------------------------------
    # logging, otherwise divisible
    # ------------------------------------------------------------------
    Loop(
        name="stdlib_log_basicconfig_info",
        divisible=True,
        why="logs each item to the console; results per item",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
logger = logging.getLogger("preprocess")

def f(files):
    sizes = {}
    for name in files:
        logger.info("Processing %s", name)
        sizes[name] = len(name) * 10
    return sizes

ARGS = lambda: ([f"img_{i:03d}.png" for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_debug_level",
        divisible=True,
        why="debug messages per item to the console; nothing shared",
        source=r"""
import logging

logging.basicConfig(level=logging.DEBUG)
log = logging.getLogger("tokenizer")

def f(sentences):
    tokens = []
    for s in sentences:
        toks = s.lower().split()
        log.debug("sentence %r -> %d tokens", s, len(toks))
        tokens.append(toks)
    return tokens

ARGS = lambda: ([f"The cat number {i} sat" for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_streamhandler_stdout",
        divisible=True,
        why="a StreamHandler to stdout; per-item output only",
        source=r"""
import logging
import sys

logger = logging.getLogger("etl")
logger.setLevel(logging.INFO)
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
logger.addHandler(_handler)

def f(records):
    cleaned = []
    for rec in records:
        value = rec.strip().lower()
        logger.info("cleaned %s", value)
        cleaned.append(value)
    return cleaned

ARGS = lambda: ([f"  Record-{i}  " for i in range(11)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_warning_skip_bad",
        divisible=True,
        why="warns and skips bad items; each decision is per item",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def f(values):
    good = []
    for v in values:
        if v < 0:
            logger.warning("skipping negative value %d", v)
            continue
        good.append(v ** 0.5)
    return good

ARGS = lambda: ([i if i % 3 else -i for i in range(1, 16)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_getlogger_name_per_record",
        divisible=True,
        why="console logging with getLogger(__name__); per-record results",
        source=r"""
import logging

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(name)s - %(message)s")

def f(users):
    emails = {}
    for user in users:
        email = f"{user.lower()}@example.com"
        logger.info("user=%s email=%s", user, email)
        emails[user] = email
    return emails

ARGS = lambda: ([f"User{i}" for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_json_records",
        divisible=True,
        why="each json line parsed and logged alone",
        source=r"""
import json
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("loader")

def f(lines):
    rows = []
    for n, line in enumerate(lines):
        obj = json.loads(line)
        logger.info(f"line {n}: keys={sorted(obj)}")
        rows.append(obj["v"] + 1)
    return rows

ARGS = lambda: ([json.dumps({"v": i, "k": str(i)}) for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_csv_rows",
        divisible=True,
        why="console logging while validating each csv row",
        source=r"""
import csv
import io
import logging

logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
logger = logging.getLogger("csvcheck")

TEXT = "id,amount\n" + "\n".join(f"{i},{i * 3 - 10}" for i in range(14))

def f(text):
    valid = []
    for row in csv.DictReader(io.StringIO(text)):
        amount = int(row["amount"])
        if amount < 0:
            logger.debug("row %s has negative amount", row["id"])
            continue
        logger.info("row %s ok", row["id"])
        valid.append(int(row["id"]))
    return valid

ARGS = lambda: (TEXT,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_stats_per_group",
        divisible=True,
        why="per-group statistics, logged to the console",
        source=r"""
import logging
import statistics

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("stats")

def f(groups):
    out = {}
    for name, vals in groups.items():
        m = statistics.mean(vals)
        logger.info("%s: n=%d mean=%.3f", name, len(vals), m)
        out[name] = m
    return out

ARGS = lambda: ({f"subj{i:02d}": [float((i + j) % 5) for j in range(6)] for i in range(10)},)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_parse_errors",
        divisible=True,
        why="each value is converted alone; errors logged, not carried",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("convert")

def f(raw):
    numbers = []
    for s in raw:
        try:
            numbers.append(int(s))
        except ValueError:
            logger.error("could not parse %r", s)
            numbers.append(None)
    return numbers

ARGS = lambda: ([str(i) if i % 4 else f"x{i}" for i in range(16)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_child_logger",
        divisible=True,
        why="a child logger propagates to the console; per-item work",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO, format="%(name)s:%(message)s")
step_log = logging.getLogger("pipeline.normalize")

def normalize(xs):
    m = max(xs)
    return [x / m for x in xs]

def f(batches):
    out = []
    for i, batch in enumerate(batches):
        step_log.info("batch %d has %d values", i, len(batch))
        out.append(normalize(batch))
    return out

ARGS = lambda: ([[float(j + i) for j in range(1, 5)] for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_per_seed_simulation",
        divisible=True,
        why="each seed has its own Random; results logged to the console",
        source=r"""
import logging
import random

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("sim")

def f(seeds):
    results = {}
    for seed in seeds:
        rng = random.Random(seed)
        hits = sum(1 for _ in range(200) if rng.random() ** 2 + rng.random() ** 2 < 1)
        est = 4 * hits / 200
        logger.info("seed=%d pi~%.3f", seed, est)
        results[seed] = est
    return results

ARGS = lambda: (list(range(10)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_dates",
        divisible=True,
        why="each fixed date is formatted and logged alone",
        source=r"""
import logging
from datetime import date, timedelta

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("calendar")

START = date(2022, 12, 25)

def f(offsets):
    labels = []
    for k in offsets:
        d = START + timedelta(weeks=k)
        logger.info("week %d starts %s", k, d.isoformat())
        labels.append(d.strftime("%Y-W%W"))
    return labels

ARGS = lambda: (list(range(10)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_progress_every_n",
        divisible=True,
        why="logs every fifth item; the condition is on the index",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("progress")

def f(n):
    squares = []
    for i in range(n):
        if i % 5 == 0:
            logger.info("%d/%d done", i, n)
        squares.append(i * i)
    return squares

ARGS = lambda: (25,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_dict_items_config",
        divisible=True,
        why="each config entry validated and logged alone",
        source=r"""
import logging

logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("config")

DEFAULTS = {f"param_{i}": i * 0.1 for i in range(10)}

def f(overrides):
    merged = {}
    for key, default in DEFAULTS.items():
        value = overrides.get(key, default)
        if key in overrides:
            logger.info("override %s: %s -> %s", key, default, value)
        else:
            logger.debug("default %s = %s", key, value)
        merged[key] = value
    return merged

ARGS = lambda: ({"param_2": 9.0, "param_7": -1.0},)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_class_with_logger",
        divisible=True,
        why="a stateless processor object logs each item to the console",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO)

class Resizer:
    def __init__(self, scale):
        self.scale = scale
        self.log = logging.getLogger(self.__class__.__name__)

    def run(self, w, h):
        nw, nh = int(w * self.scale), int(h * self.scale)
        self.log.info("resize %dx%d -> %dx%d", w, h, nw, nh)
        return nw, nh

R = Resizer(0.5)

def f(sizes):
    out = []
    for w, h in sizes:
        out.append(R.run(w, h))
    return out

ARGS = lambda: ([(100 + 10 * i, 80 + 8 * i) for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_hash_and_write_files",
        divisible=True,
        why="one output file per item plus console logging",
        source=r"""
import hashlib
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("hasher")
OUT = Path("out_stdlib_log_hash_and_write_files")

def f(items):
    OUT.mkdir(exist_ok=True)
    for i, item in enumerate(items):
        h = hashlib.sha1(item.encode()).hexdigest()
        (OUT / f"{i:02d}.sha1").write_text(h)
        logger.info("wrote %s", h[:8])
    return len(items)

ARGS = lambda: ([f"payload-{i}" for i in range(9)],)
observe = lambda: [(p.name, p.read_text()) for p in sorted(OUT.iterdir())]
""",
    ),
    Loop(
        name="stdlib_log_set_level_per_item",
        divisible=True,
        why="each iteration sets the level itself before logging",
        source=r"""
import logging

logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
logger = logging.getLogger("verbose")

def f(jobs):
    done = []
    for name, verbose in jobs:
        logger.setLevel(logging.DEBUG if verbose else logging.INFO)
        logger.debug("details for %s", name)
        logger.info("finished %s", name)
        done.append(name.upper())
    return done

ARGS = lambda: ([(f"job{i}", i % 2 == 0) for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_textwrap_summary",
        divisible=True,
        why="each abstract shortened and logged alone",
        source=r"""
import logging
import textwrap

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("abstracts")

def f(abstracts):
    shorts = []
    for i, text in enumerate(abstracts):
        short = textwrap.shorten(text, width=40, placeholder="...")
        logger.info("abstract %d: %s", i, short)
        shorts.append(short)
    return shorts

ARGS = lambda: ([("we study the effect of variable %d on outcome measures across many trials" % i) for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_regex_extract",
        divisible=True,
        why="each log line parsed alone, findings logged to the console",
        source=r"""
import logging
import re

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

PATTERN = re.compile(r"status=(\d+) time=(\d+)ms")

def f(lines):
    slow = []
    for line in lines:
        m = PATTERN.search(line)
        if m is None:
            logger.warning("unparseable: %s", line)
            continue
        status, ms = int(m.group(1)), int(m.group(2))
        if ms > 100:
            logger.info("slow request: %d ms (status %d)", ms, status)
            slow.append(ms)
    return slow

ARGS = lambda: ([f"GET /a status={200 + i % 3} time={i * 17}ms" if i % 5 else "garbage" for i in range(15)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_fraction_series",
        divisible=True,
        why="a += total of independent terms with debug logging",
        source=r"""
import logging
from fractions import Fraction

logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("series")

def f(n):
    total = Fraction(0)
    for k in range(1, n + 1):
        term = Fraction(1, k * k)
        logger.debug("term %d = %s", k, term)
        total += term
    return str(total)

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
    # ------------------------------------------------------------------
    # not divisible
    # ------------------------------------------------------------------
    Loop(
        name="stdlib_running_balance",
        divisible=False,
        why="each balance in the history reads the running balance",
        source=r"""
def f(transactions, opening=100.0):
    balance = opening
    history = []
    for amount in transactions:
        balance += amount
        history.append(balance)
    return history

ARGS = lambda: ([(-1) ** i * (i * 3.5) for i in range(15)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_shared_random_seeded_once",
        divisible=False,
        why="one random.Random seeded before the loop is drawn from each iteration",
        source=r"""
import random

def f(names):
    rng = random.Random(42)
    assignment = {}
    for name in names:
        assignment[name] = rng.choice(["control", "treatment"])
    return assignment

ARGS = lambda: ([f"participant_{i:02d}" for i in range(16)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_module_random_seed_once",
        divisible=False,
        why="random.seed once, then the module generator is drawn in every iteration",
        source=r"""
import random

def f(n):
    random.seed(1234)
    noisy = []
    for i in range(n):
        noisy.append(i + random.gauss(0, 0.1))
    return noisy

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_shuffle_shared_rng",
        divisible=False,
        why="each shuffle advances the one generator the next shuffle uses",
        source=r"""
import random

def f(decks):
    rng = random.Random(7)
    hands = []
    for deck in decks:
        deck = list(deck)
        rng.shuffle(deck)
        hands.append(deck[:3])
    return hands

ARGS = lambda: ([list(range(i, i + 10)) for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_dedupe_seen_set",
        divisible=False,
        why="whether an item is kept depends on what earlier items added to seen",
        source=r"""
def f(emails):
    seen = set()
    unique = []
    for e in emails:
        key = e.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(key)
    return unique

ARGS = lambda: ([f"User{i % 6}@Mail.com " for i in range(18)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_append_file_read_back",
        divisible=False,
        why="appends to one shared file and reads its length back each iteration",
        source=r"""
import os

PATH = "out_stdlib_append_file_read_back.txt"

def f(entries):
    with open(PATH, "w") as fh:
        fh.write("header\n")
    line_numbers = []
    for e in entries:
        with open(PATH, "a") as fh:
            fh.write(e + "\n")
        with open(PATH) as fh:
            line_numbers.append(len(fh.readlines()))
    return line_numbers

ARGS = lambda: ([f"entry {i}" for i in range(10)],)
observe = lambda: open(PATH).read()
""",
    ),
    Loop(
        name="stdlib_append_shared_csv",
        divisible=False,
        why="every row is appended to one shared csv; order of a shared output",
        source=r"""
import csv

PATH = "out_stdlib_append_shared_csv.csv"

def f(measurements):
    with open(PATH, "w", newline="") as fh:
        csv.writer(fh).writerow(["trial", "value"])
    for trial, value in enumerate(measurements):
        with open(PATH, "a", newline="") as fh:
            csv.writer(fh).writerow([trial, value * 2])
    return len(measurements)

ARGS = lambda: ([i * 0.25 for i in range(12)],)
observe = lambda: open(PATH).read()
""",
    ),
    Loop(
        name="stdlib_log_filehandler",
        divisible=False,
        why="a logging FileHandler appends every message to one shared log file",
        source=r"""
import logging

LOG_PATH = "out_stdlib_log_filehandler.log"

def f(items):
    logger = logging.getLogger("filelog")
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(LOG_PATH, mode="w")
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.addHandler(handler)
    results = []
    for item in items:
        logger.info("processing %s", item)
        results.append(item * 3)
    logger.removeHandler(handler)
    handler.close()
    return results

ARGS = lambda: (list(range(12)),)
observe = lambda: open(LOG_PATH).read()
""",
    ),
    Loop(
        name="stdlib_log_filehandler_module_level",
        divisible=False,
        why="a module-level FileHandler collects every iteration's message in one file",
        source=r"""
import logging

LOG_PATH = "out_stdlib_log_filehandler_module_level.log"
# Not basicConfig, which does nothing where another case set a handler.
logging.getLogger().addHandler(logging.FileHandler(LOG_PATH, mode="w"))
logging.getLogger().setLevel(logging.INFO)
logger = logging.getLogger(__name__)

def f(words):
    lengths = []
    for w in words:
        logger.info("%s has %d letters", w, len(w))
        lengths.append(len(w))
    logging.getLogger().handlers[-1].flush()
    return lengths

ARGS = lambda: ("alpha beta gamma delta epsilon zeta eta theta iota kappa".split(),)
# clustrix's own warning reaches the file too: only the loop's lines count.
observe = lambda: [line for line in open(LOG_PATH) if " letters" in line]
""",
    ),
    Loop(
        name="stdlib_log_level_switch_after_error",
        divisible=False,
        why="after the first bad item the logger switches to DEBUG for the rest",
        source=r"""
import logging

logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
logger = logging.getLogger("adaptive")
logger.setLevel(logging.INFO)

def f(values):
    out = []
    for v in values:
        logger.debug("value %d", v)
        if v % 7 == 3:
            logger.warning("odd value %d, turning on debug output", v)
            logger.setLevel(logging.DEBUG)
        out.append(v * 2)
    return out

ARGS = lambda: (list(range(14)),)
observe = lambda: logging.getLogger("adaptive").level
""",
    ),
    Loop(
        name="stdlib_previous_item_diff",
        divisible=False,
        why="each difference reads the previous item carried in prev",
        source=r"""
def f(readings):
    prev = None
    deltas = []
    for r in readings:
        if prev is not None:
            deltas.append(r - prev)
        prev = r
    return deltas

ARGS = lambda: ([(i * i) % 17 for i in range(14)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_fibonacci_iterative",
        divisible=False,
        why="a, b carry the previous two values into each iteration",
        source=r"""
def f(n):
    a, b = 0, 1
    seq = []
    for _ in range(n):
        seq.append(a)
        a, b = b, a + b
    return seq

ARGS = lambda: (20,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_ewma_smoothing",
        divisible=False,
        why="the smoothed value reads the previous smoothed value",
        source=r"""
ALPHA = 0.3

def f(series):
    smoothed = []
    s = series[0]
    for x in series:
        s = ALPHA * x + (1 - ALPHA) * s
        smoothed.append(s)
    return smoothed

ARGS = lambda: ([float((i * 5) % 9) for i in range(15)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_assign_ids_first_seen",
        divisible=False,
        why="a new id is the count of names earlier iterations registered",
        source=r"""
def f(names):
    ids = {}
    encoded = []
    for name in names:
        if name not in ids:
            ids[name] = len(ids)
        encoded.append(ids[name])
    return encoded, ids

ARGS = lambda: (["cat", "dog", "cat", "bird", "dog", "fish", "cat", "emu", "bird", "ant"],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_hash_chain",
        divisible=False,
        why="each block's hash includes the previous block's hash",
        source=r"""
import hashlib

def f(blocks):
    prev = "0" * 64
    chain = []
    for data in blocks:
        h = hashlib.sha256((prev + data).encode()).hexdigest()
        chain.append(h[:12])
        prev = h
    return chain

ARGS = lambda: ([f"tx-{i}" for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_lcg_generator",
        divisible=False,
        why="each state of the linear congruential generator reads the last",
        source=r"""
A, C, M = 1103515245, 12345, 2 ** 31

def f(seed, n):
    x = seed
    values = []
    for _ in range(n):
        x = (A * x + C) % M
        values.append(x / M)
    return values

ARGS = lambda: (2024, 12)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_inventory_orders",
        divisible=False,
        why="whether an order is filled depends on stock earlier orders used up",
        source=r"""
STOCK = {"apple": 10, "pear": 4, "plum": 6}

def f(orders):
    filled = []
    for item, qty in orders:
        if STOCK.get(item, 0) >= qty:
            STOCK[item] -= qty
            filled.append((item, qty))
        else:
            filled.append((item, 0))
    return filled

ARGS = lambda: ([("apple", 3), ("pear", 2), ("plum", 4), ("apple", 5), ("pear", 3), ("plum", 2), ("apple", 4), ("pear", 1), ("plum", 1)],)
observe = lambda: dict(STOCK)
""",
    ),
    Loop(
        name="stdlib_counter_threshold_alerts",
        divisible=False,
        why="an alert fires when the global count reaches 3, reading earlier increments",
        source=r"""
from collections import Counter

FAILURES = Counter()

def f(events):
    alerts = []
    for host, ok in events:
        if ok:
            continue
        FAILURES[host] += 1
        if FAILURES[host] == 3:
            alerts.append(host)
    return alerts

ARGS = lambda: ([(f"h{i % 3}", i % 4 == 0) for i in range(20)],)
observe = lambda: dict(sorted(FAILURES.items()))
""",
    ),
    Loop(
        name="stdlib_line_numbers_across_files",
        divisible=False,
        why="the global line number continues from the previous file",
        source=r"""
def f(files):
    lineno = 0
    numbered = []
    for name, lines in files:
        for line in lines:
            lineno += 1
            numbered.append(f"{name}:{lineno}:{line}")
    return numbered

ARGS = lambda: ([(f"f{i}.txt", [f"l{j}" for j in range(i % 3 + 1)]) for i in range(9)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_decimal_compound_interest",
        divisible=False,
        why="each year's balance multiplies the previous year's",
        source=r"""
from decimal import Decimal

def f(principal, rates):
    balance = Decimal(principal)
    yearly = []
    for r in rates:
        balance = (balance * (1 + Decimal(r))).quantize(Decimal("0.01"))
        yearly.append(str(balance))
    return yearly

ARGS = lambda: ("1000.00", [f"0.0{k}" for k in range(1, 10)])
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_fraction_continued_fraction",
        divisible=False,
        why="x is rebuilt from its previous value each iteration",
        source=r"""
from fractions import Fraction

def f(n):
    x = Fraction(1)
    convergents = []
    for _ in range(n):
        x = 1 + 1 / x
        convergents.append(str(x))
    return convergents

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_paginate_lines",
        divisible=False,
        why="the page a line lands on depends on how full earlier lines left it",
        source=r"""
import textwrap

PAGE_LINES = 5

def f(paragraphs):
    pages = [[]]
    for p in paragraphs:
        for line in textwrap.wrap(p, width=25):
            if len(pages[-1]) == PAGE_LINES:
                pages.append([])
            pages[-1].append(line)
    return pages

ARGS = lambda: ([("word " * (3 + i * 2)).strip() for i in range(9)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_deque_moving_average",
        divisible=False,
        why="each average reads the window earlier iterations filled",
        source=r"""
from collections import deque

def f(values, k=3):
    window = deque(maxlen=k)
    averages = []
    for v in values:
        window.append(v)
        averages.append(sum(window) / len(window))
    return averages

ARGS = lambda: ([float(i % 7) for i in range(15)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_state_machine_parser",
        divisible=False,
        why="the parser's section state carries from header lines into later lines",
        source=r"""
class IniReader:
    def __init__(self):
        self.section = None
        self.data = {}

    def feed(self, line):
        if line.startswith("[") and line.endswith("]"):
            self.section = line[1:-1]
            self.data[self.section] = {}
        elif "=" in line:
            k, v = line.split("=", 1)
            self.data[self.section][k.strip()] = v.strip()

def f(lines):
    reader = IniReader()
    for line in lines:
        reader.feed(line.strip())
    return reader.data

ARGS = lambda: ([("[s%d]" % (i // 4)) if i % 4 == 0 else f"key{i} = {i}" for i in range(16)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_first_fit_bin_packing",
        divisible=False,
        why="where an item goes depends on the bins earlier items filled",
        source=r"""
CAPACITY = 10

def f(sizes):
    bins = []
    for s in sizes:
        for b in bins:
            if sum(b) + s <= CAPACITY:
                b.append(s)
                break
        else:
            bins.append([s])
    return bins

ARGS = lambda: ([(i * 7) % 9 + 1 for i in range(14)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_sessionize_events",
        divisible=False,
        why="the session id increments based on the gap from the previous event",
        source=r"""
from datetime import datetime, timedelta

GAP = timedelta(minutes=30)
T0 = datetime(2023, 5, 1, 9, 0)

def f(minutes):
    session = 0
    last = None
    labels = []
    for m in minutes:
        t = T0 + timedelta(minutes=m)
        if last is not None and t - last > GAP:
            session += 1
        labels.append(session)
        last = t
    return labels

ARGS = lambda: ([0, 5, 12, 50, 55, 120, 125, 126, 200, 205],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_itertools_count_ticket",
        divisible=False,
        why="next() on one shared itertools.count advances across iterations",
        source=r"""
import itertools

def f(customers):
    ticket = itertools.count(100)
    tickets = {}
    for c in customers:
        tickets[c] = next(ticket)
    return tickets

ARGS = lambda: ([f"cust{i}" for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_gradient_descent_steps",
        divisible=False,
        why="each optimizer step updates the weight the next step reads",
        source=r"""
DATA = [(x, 2.0 * x + 1.0) for x in range(10)]

def f(lr, epochs):
    w, b = 0.0, 0.0
    losses = []
    for epoch in range(epochs):
        gw = sum(2 * (w * x + b - y) * x for x, y in DATA) / len(DATA)
        gb = sum(2 * (w * x + b - y) for x, y in DATA) / len(DATA)
        w -= lr * gw
        b -= lr * gb
        losses.append(sum((w * x + b - y) ** 2 for x, y in DATA) / len(DATA))
    return losses, (w, b)

ARGS = lambda: (0.01, 15)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_markov_chain_walk",
        divisible=False,
        why="the next state depends on the current state and a shared generator",
        source=r"""
import random

TRANSITIONS = {"sun": ["sun", "sun", "rain"], "rain": ["rain", "sun"]}

def f(days):
    rng = random.Random(5)
    state = "sun"
    path = []
    for _ in range(days):
        state = rng.choice(TRANSITIONS[state])
        path.append(state)
    return path

ARGS = lambda: (14,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_memo_dict_filled_and_read",
        divisible=False,
        why="the loop reads totals an earlier iteration stored in the cache",
        source=r"""
def f(n):
    cache = {0: 0}
    for k in range(1, n + 1):
        cache[k] = cache[k - 1] + k * k
    return cache

ARGS = lambda: (15,)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_log_running_total",
        divisible=False,
        why="logs a running total each item reads from the last",
        source=r"""
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ledger")

def f(amounts):
    running = 0
    snapshots = []
    for a in amounts:
        running += a
        logger.info("added %d, running total %d", a, running)
        snapshots.append(running)
    return snapshots

ARGS = lambda: ([i * 3 - 7 for i in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_global_history_list",
        divisible=False,
        why="each step reads the module-level history earlier steps appended",
        source=r"""
HISTORY = []

def f(values):
    flags = []
    for v in values:
        flags.append(v > max(HISTORY, default=float("-inf")))
        HISTORY.append(v)
    return flags

ARGS = lambda: ([(i * 7) % 11 for i in range(14)],)
observe = lambda: list(HISTORY)
""",
    ),
    # The module-level logging functions (logging.info, ...), as many
    # tutorials call them. Added by the corpus's maintainer, not the
    # agents who wrote the rest, to measure how often they keep a loop in
    # order: logging.info calls basicConfig when the root logger has no
    # handler, which is why the table lists it as stateful.
    Loop(
        name="stdlib_root_logging_info_after_basicconfig",
        divisible=True,
        why="each line is logged and squared on its own; basicConfig is set once",
        source=r"""
import logging
import sys

logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")

def f(values):
    squares = []
    for v in values:
        logging.info("squaring %d", v)
        squares.append(v * v)
    return squares

ARGS = lambda: (list(range(12)),)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_root_logging_debug_without_config",
        divisible=True,
        why="debug lines go nowhere; each total depends on its row alone",
        source=r"""
import logging

def f(rows):
    totals = []
    for row in rows:
        logging.debug("row %s", row)
        totals.append(sum(row))
    return totals

ARGS = lambda: ([[i, i + 1, i + 2] for i in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="stdlib_root_logging_warning_on_bad_value",
        divisible=True,
        why="each value is checked and converted on its own",
        source=r"""
import logging

def f(texts):
    numbers = []
    for text in texts:
        if not text.strip().isdigit():
            logging.warning("skipping %r", text)
            continue
        numbers.append(int(text))
    return numbers

ARGS = lambda: (["1", "x", "3", " 4", "five", "6", "7", "", "9", "10"],)
observe = lambda: None
""",
    ),
]
