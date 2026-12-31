#!/usr/bin/env python
"""Run the generated loops directly and divided, and report each difference.

    python scripts/differential_loops.py                  # every combination
    python scripts/differential_loops.py --sample 200 --seed 3
    python scripts/differential_loops.py --code /path/to/old/tree   # an old commit
    python scripts/differential_loops.py --routes queue_global frame_lookup
    python scripts/differential_loops.py --composed 1000000 --seed 1 --shards 12

The cases are built by ``tests/property/loop_cases.py`` and run by
``tests/property/differential.py`` (see their docstrings). ``--code`` names
a directory holding a ``clustrix`` package, such as the output of
``git archive <commit> clustrix | tar -x -C DIR``, so that the harness can
be checked against the commits the adversarial reviews reported on.

``--composed N`` runs N cases composed at random from ``--seed``
(``loop_cases.compose``: any combination, length, number of cores and first
item), ``--batch`` at a time across ``--shards`` pairs of interpreters,
printing the rate after each batch.

Prints one line per route: how many of its cases were run, how many
differed, how many fell back, its class in the design note, and the
review rows it stands for. Exits 1 if any case differed.
"""

import argparse
import os
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.property.differential import REPOSITORY, run_cases  # noqa: E402
from tests.property.loop_cases import (  # noqa: E402
    all_combinations,
    build_case,
    compose,
    review_rows,
    route_class,
)


def _key(outcome):
    if outcome.case.iterable not in ("list", "-"):
        return outcome.case.iterable
    return outcome.case.route


def _composed(options):
    """Run ``options.composed`` composed cases; returns (counts by route,
    the differing outcomes, cases run)."""
    rng = random.Random(options.seed)
    counts = defaultdict(lambda: [0, 0, 0])
    differing = []
    done = 0
    started = time.perf_counter()
    while done < options.composed:
        size = min(options.batch, options.composed - done)
        cases = [compose(rng, done + k) for k in range(size)]
        outcomes = run_cases(cases, code=options.code, shards=options.shards)
        for outcome in outcomes:
            entry = counts[_key(outcome)]
            entry[0] += 1
            entry[1] += outcome.differs
            entry[2] += outcome.fell_back
            if outcome.differs:
                differing.append(outcome)
        done += size
        seconds = time.perf_counter() - started
        print(
            f"{done} cases in {seconds:.0f}s: {done / seconds:.1f} cases/s, "
            f"{len(differing)} differ",
            flush=True,
        )
    return counts, differing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--code",
        type=Path,
        default=REPOSITORY,
        help="directory holding clustrix/ (default: this checkout)",
    )
    parser.add_argument("--routes", nargs="*", help="only these routes")
    parser.add_argument("--sample", type=int, help="this many combinations, at random")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--show", action="store_true", help="print each difference")
    parser.add_argument("--composed", type=int, help="this many composed cases")
    parser.add_argument(
        "--shards",
        type=int,
        default=max(1, (os.cpu_count() or 2) // 2),
        help="pairs of interpreters at once (default: half the CPUs)",
    )
    parser.add_argument(
        "--batch", type=int, default=2400, help="composed cases per run of the shards"
    )
    options = parser.parse_args()

    if options.composed:
        counts, differing = _composed(options)
        total = sum(entry[0] for entry in counts.values())
    else:
        combos = all_combinations()
        if options.routes:
            combos = [
                c for c in combos if c[0] in options.routes or c[3] in options.routes
            ]
        if options.sample:
            combos = random.Random(options.seed).sample(
                combos, min(options.sample, len(combos))
            )
        cases = [build_case(*combo, number) for number, combo in enumerate(combos)]
        outcomes = run_cases(cases, code=options.code, shards=options.shards)
        counts = defaultdict(lambda: [0, 0, 0])
        for outcome in outcomes:
            entry = counts[_key(outcome)]
            entry[0] += 1
            entry[1] += outcome.differs
            entry[2] += outcome.fell_back
        differing = [o for o in outcomes if o.differs]
        total = len(outcomes)

    routes = {c[0]: c for c in all_combinations()}
    routes.update({c[3]: c for c in all_combinations() if c[3] not in ("list", "-")})
    print(f"{'route':32} {'cases':>5} {'differ':>6} {'fell back':>9}  class  rows")
    for key in sorted(counts):
        cases_run, differ, fell_back = counts[key]
        combo = routes[key]
        print(
            f"{key:32} {cases_run:5} {differ:6} {fell_back:9}  "
            f"{route_class(combo[0], combo[3]):5}  {review_rows(combo[0], combo[3])}"
        )
    print(f"\n{total} cases, {len(differing)} differ")
    if options.show:
        for o in differing:
            c = o.case
            print(
                f"\n{c.route} / {c.carrier} / {c.collector} / {c.iterable} / "
                f"{c.n_items} items / cores={c.cores}"
            )
            print(f"  direct:  {o.direct[:300]}")
            print(f"  divided: {o.divided[:300]}")
            print(f"  shares:  {o.shares[0][:300]}\n           {o.shares[1][:300]}")
            for message in o.said[:2]:
                print(f"  said:    {message[:200]}")
    return 1 if differing else 0


if __name__ == "__main__":
    sys.exit(main())
