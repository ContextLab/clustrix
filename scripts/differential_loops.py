#!/usr/bin/env python
"""Generated loops that keep the rules, run directly and divided.

    python scripts/differential_loops.py                 # seeds 0 to 999
    python scripts/differential_loops.py --seeds 5000 6000

``tests/property/test_differential_loops.py`` runs some of the same loops.
Prints every loop whose divided run differs from the direct call or was
refused, with its source; exits 1 if there is one.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.property.differential import run_cases  # noqa: E402
from tests.property.loop_cases import generated  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--seeds", type=int, nargs=2, default=(0, 1000), metavar=("FIRST", "END")
    )
    parser.add_argument("--shards", type=int, default=3)
    options = parser.parse_args()

    outcomes = run_cases(
        [generated(seed) for seed in range(*options.seeds)], shards=options.shards
    )
    wrong = [o for o in outcomes if o.refused or not o.equal]
    for outcome in wrong:
        print(f"{outcome.case.name}\n{outcome.case.source}")
        print(f"direct:  {outcome.direct}")
        print(f"divided: {outcome.refused or outcome.divided}\n")
    raised = sum(o.direct.startswith("raised") for o in outcomes)
    print(f"{len(outcomes)} loops ({raised} raise), {len(wrong)} wrong")
    return 1 if wrong or not outcomes else 0


if __name__ == "__main__":
    sys.exit(main())
