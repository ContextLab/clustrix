#!/usr/bin/env python
"""Run the generated loops directly and divided, and report each difference.

    python scripts/differential_loops.py                  # every combination
    python scripts/differential_loops.py --sample 200 --seed 3
    python scripts/differential_loops.py --code /path/to/old/tree   # an old commit
    python scripts/differential_loops.py --routes queue_global frame_lookup

The cases are built by ``tests/property/loop_cases.py`` and run by
``tests/property/differential.py`` (see their docstrings). ``--code`` names
a directory holding a ``clustrix`` package, such as the output of
``git archive <commit> clustrix | tar -x -C DIR``, so that the harness can
be checked against the commits the adversarial reviews reported on.

Prints one line per route: how many of its cases were run, how many
differed, how many fell back, its class in the design note, and the
review rows it stands for. Exits 1 if any case differed.
"""

import argparse
import random
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.property.differential import REPOSITORY, run_cases  # noqa: E402
from tests.property.loop_cases import (  # noqa: E402
    all_combinations,
    build_case,
    review_rows,
    route_class,
)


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
    options = parser.parse_args()

    combos = all_combinations()
    if options.routes:
        combos = [c for c in combos if c[0] in options.routes or c[3] in options.routes]
    if options.sample:
        combos = random.Random(options.seed).sample(
            combos, min(options.sample, len(combos))
        )
    cases = [build_case(*combo, number) for number, combo in enumerate(combos)]
    outcomes = run_cases(cases, code=options.code)

    by_route = defaultdict(list)
    for outcome in outcomes:
        key = outcome.case.route
        if outcome.case.iterable not in ("list", "-"):
            key = outcome.case.iterable
        by_route[key].append(outcome)
    print(f"{'route':32} {'cases':>5} {'differ':>6} {'fell back':>9}  class  rows")
    for key in sorted(by_route):
        group = by_route[key]
        case = group[0].case
        print(
            f"{key:32} {len(group):5} {sum(o.differs for o in group):6} "
            f"{sum(o.fell_back for o in group):9}  "
            f"{route_class(case.route, case.iterable):5}  "
            f"{review_rows(case.route, case.iterable)}"
        )
    differing = [o for o in outcomes if o.differs]
    print(f"\n{len(outcomes)} cases, {len(differing)} differ")
    if options.show:
        for o in differing:
            c = o.case
            print(f"\n{c.route} / {c.carrier} / {c.collector} / {c.iterable}")
            print(f"  direct:  {o.direct[:300]}")
            print(f"  divided: {o.divided[:300]}")
            for message in o.said[:2]:
                print(f"  said:    {message[:200]}")
    return 1 if differing else 0


if __name__ == "__main__":
    sys.exit(main())
