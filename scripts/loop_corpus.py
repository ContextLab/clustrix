#!/usr/bin/env python
"""Run the corpus of tutorial loops directly and divided, and report how
many were divided, how many ran in order (and why), and how many were wrong.

    python scripts/loop_corpus.py                    # every loop
    python scripts/loop_corpus.py --only numpy_      # loops whose name starts so
    python scripts/loop_corpus.py --verbose          # one line per loop
    python scripts/loop_corpus.py --code DIR         # another tree's clustrix

The loops are in ``tests/property/corpus/`` (format: ``tests/property/
loop_corpus.py``); each runs as the differential harness runs a case
(``tests/property/differential.py``): once called directly, once through
``@cluster(cores=4)``, in fresh interpreters, and compared by ``repr`` of
what it returned and left outside.

A loop is *divided* when its plan splits it and nothing at run time made it
run in order; *refused* when the analysis found no loop to split (the
reason is the plan's) or a check ran it in order (the reason is the one
logged); *wrong* when the two runs differ. The false-refusal rate is the
share of loops the corpus marks divisible that were refused. Exits 1 if
any loop was wrong.
"""

import argparse
import importlib
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.property.differential import REPOSITORY, run_cases  # noqa: E402
from tests.property.loop_corpus import as_case, corpus  # noqa: E402


def static_reason(case, code: Path):
    """Why the plan does not split the loop, or None when it does."""
    if str(code) not in sys.path:
        sys.path.insert(0, str(code))
    from clustrix import parallelize

    found = parallelize.plan(importlib.import_module(case.name).f)
    if found.parallelizable:
        return None
    if found.unavailable:
        return f"not analysed: {found.unavailable}"
    if not found.loops:
        return "no loop at the top level of the function"
    return found.loops[0].blockers[0].reason


def bucket(reason: str) -> str:
    """A reason without what is particular to one loop, for counting."""
    reason = reason.split(" -- ", 1)[-1]
    reason = re.sub(r"line \d+: ", "", reason)
    reason = re.sub(r"`[^`]*`", "`...`", reason)
    reason = re.sub(r"\(met at [^)]*\)", "", reason)
    return reason.strip()[:110]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--only", default="", help="a prefix of loop names")
    parser.add_argument("--code", type=Path, default=REPOSITORY)
    parser.add_argument("--shards", type=int, default=6)
    parser.add_argument("--verbose", action="store_true")
    options = parser.parse_args()

    loops = [loop for loop in corpus() if loop.name.startswith(options.only)]
    by_case = {as_case(loop).name: loop for loop in loops}
    outcomes = run_cases(
        [as_case(loop) for loop in loops], code=options.code, shards=options.shards
    )
    skipped = len(loops) - len(outcomes)

    with tempfile.TemporaryDirectory(prefix="cx_corpus_") as name:
        directory = Path(name)
        for outcome in outcomes:
            (directory / f"{outcome.case.name}.py").write_text(outcome.case.source)
        sys.path.insert(0, str(directory))
        # Importing a loop's module may write files (its inputs) by a
        # relative path: there, not in the working directory.
        here = os.getcwd()
        os.chdir(directory)
        try:
            statics = {
                o.case.name: static_reason(o.case, options.code) for o in outcomes
            }
        finally:
            os.chdir(here)
            sys.path.remove(str(directory))

    tally = Counter()
    reasons = Counter()
    false_reasons = Counter()
    lines = []
    for outcome in outcomes:
        loop = by_case[outcome.case.name]
        reason = statics[outcome.case.name] or (
            outcome.said[0] if outcome.said else None
        )
        verdict = "divided" if reason is None else "refused"
        if outcome.differs:
            verdict = "WRONG"
        tally[verdict] += 1
        tally[("divisible" if loop.divisible else "dependent", verdict)] += 1
        if reason is not None:
            reasons[bucket(reason)] += 1
            if loop.divisible:
                false_reasons[bucket(reason)] += 1
        lines.append(
            f"{verdict:8} {'divisible' if loop.divisible else 'dependent':9} "
            f"{loop.name:44} {reason or ''}"
        )
        if outcome.differs:
            lines.append(f"    direct:  {outcome.direct[:300]}")
            lines.append(f"    divided: {outcome.divided[:300]}")

    if options.verbose:
        print("\n".join(lines))
    else:
        print("\n".join(line for line in lines if line.startswith("WRONG")))
    divisible = sum(1 for o in outcomes if by_case[o.case.name].divisible)
    refused_divisible = tally[("divisible", "refused")]
    print(
        f"\n{len(outcomes)} loops run ({skipped} skipped: an import missing): "
        f"{tally['divided']} divided, {tally['refused']} refused, "
        f"{tally['WRONG']} wrong"
    )
    print(
        f"divisible {divisible}: {tally[('divisible', 'divided')]} divided, "
        f"{refused_divisible} refused -- false-refusal rate "
        f"{refused_divisible / max(divisible, 1):.1%}"
    )
    print(
        f"dependent {len(outcomes) - divisible}: "
        f"{tally[('dependent', 'divided')]} divided (and equal), "
        f"{tally[('dependent', 'refused')]} refused"
    )
    print("\nwhy divisible loops were refused:")
    for reason, count in false_reasons.most_common():
        print(f"  {count:4}  {reason}")
    print("\nwhy any loop was refused:")
    for reason, count in reasons.most_common():
        print(f"  {count:4}  {reason}")
    return 1 if tally["WRONG"] else 0


if __name__ == "__main__":
    sys.exit(main())
