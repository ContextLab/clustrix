#!/usr/bin/env python
"""Run the corpus of tutorial loops directly and divided, and say of every
loop what ``@cluster(parallel=True)`` did with it.

    python scripts/loop_corpus.py                    # every loop
    python scripts/loop_corpus.py --only numpy_      # loops whose name starts so
    python scripts/loop_corpus.py --out docs/evidence/loop-corpus.txt

The loops are in ``tests/property/corpus/``; each is labelled there as
divisible (its passes are independent) or dependent. Each runs as
``tests/property/differential.py`` says: once called directly, once through
``@cluster(parallel=True, cores=N)``, in fresh interpreters. The outcomes:

* ``equal``: divided, and equal to the direct call;
* ``refused, check N``: a ``LoopError``, by the check of that number in
  ``CHECKS`` below;
* ``one file written by passes that run at the same time``: divided, and equal
  or not by chance (``RACES`` below);
* ``different``: divided, and not equal. For a dependent loop, that is a rule
  of ``docs/source/parallel_loops.rst`` the user broke and no check sees. For
  a divisible one it has to be a difference the documentation lists, and the
  loop has to be named in ``DOCUMENTED`` with the difference.

Exits 1 if a loop is on none of these lists.
"""

import argparse
import datetime
import platform
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.property.differential import run_cases  # noqa: E402
from tests.property.loop_corpus import as_case, corpus  # noqa: E402

#: The checks, and words of the message each gives.
CHECKS = {
    "1 (a value carried between passes)": [
        "carried from one pass to the next",
        "has no value in this pass",
    ],
    "2 (the loop ends early)": [
        "`break` ends the loop early",
        "`return` inside the loop",
        "the loop has an `else`",
    ],
    "3 (a collection is read in the pass)": [
        "and also collects into it",
        "and also reaches it through",
        "goes over",
    ],
    "4 (the global random generator)": ["global generator of"],
    "5 and 6 (something made before the loop is changed)": [
        "which was made before the loop",
        "was made before the loop. Each piece",
        "collects into an attribute of",
        "a variable from outside the function",
    ],
    "7 (a value that cannot be sent)": [
        "cannot be pickled",
        "cannot be sent",
        "autograd graph",
    ],
    "8 (a name of the loop is read after it)": ["read outside it"],
    "shape (no loop at the top level, or a target that is not a name)": [
        "there is no loop to divide",
        "Use a plain name",
    ],
}

#: Divisible loops whose divided run differs from the direct call, each by a
#: difference the documentation lists.
DOCUMENTED = {
    "pandas_set_option_per_iteration": "settings: an option set in a pass stays in the worker",
    "pandas_set_option_before_loop": "settings: an option set before the loop is not set in the worker",
    "mpl_rcparams_set_each_item": "settings: rcParams set in a pass stay in the worker",
    "torch_per_sample_gradients": "copies: the .grad left on a model made before the loop is lost",
    "pandas_class_collector": "a user's class is changed by a method of its own: lost, with the warning",
    "nx_add_weighted_edges_only": "a change to a graph made before the loop is lost, with the warning",
}

#: Dependent loops whose passes append to one file. Pieces run at the same
#: time, so whether the lines are in order differs from run to run.
RACES = {
    "numpy_append_log_and_count",
    "numpy_savetxt_append_one_file",
    "pandas_append_shared_csv_log",
    "scipy_append_results_file",
    "sklearn_append_scores_one_csv",
    "stdlib_append_file_read_back",
    "stdlib_append_shared_csv",
    "stdlib_log_filehandler",
    "stdlib_log_filehandler_module_level",
}


def check_of(message):
    """The check a ``LoopError``'s message comes from."""
    for check, words in CHECKS.items():
        if any(word in message for word in words):
            return check
    return None


def classify(loop, outcome):
    """``(what happened, whether that is accounted for)``."""
    if outcome.refused:
        check = check_of(outcome.refused)
        return f"refused, check {check}", check is not None
    if loop.name in RACES:
        return "one file written by passes that run at the same time", True
    warned = ", with the warning that a change is lost" if outcome.lost else ""
    if outcome.equal:
        return "equal" + warned, True
    if loop.divisible:
        reason = DOCUMENTED.get(loop.name)
        return f"different: {reason}", reason is not None
    return f"different: rule 1 or 2 broken, not detectable{warned}", True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--only", default="", help="a prefix of loop names")
    parser.add_argument("--cores", type=int, default=3)
    parser.add_argument("--shards", type=int, default=3)
    parser.add_argument("--out", type=Path)
    options = parser.parse_args()

    loops = [loop for loop in corpus() if loop.name.startswith(options.only)]
    outcomes = {
        outcome.case.name: outcome
        for outcome in run_cases(
            [as_case(loop, options.cores) for loop in loops], shards=options.shards
        )
    }
    listed = {True: [], False: []}
    unaccounted = []
    skipped = []
    for loop in loops:
        outcome = outcomes.get(as_case(loop).name)
        if outcome is None:
            skipped.append(loop.name)
            continue
        what, known = classify(loop, outcome)
        listed[loop.divisible].append((loop.name, what))
        if not known:
            unaccounted.append((loop.name, what, outcome.refused))

    command = "python scripts/loop_corpus.py"
    lines = [
        "The loop corpus under @cluster(parallel=True)",
        "=============================================",
        "",
        f"Date: {datetime.date.today()}. Python {platform.python_version()}, "
        f"{platform.system()}. Command: {command} --out FILE",
        f"(cores={options.cores}). The outcomes are explained at the top of the "
        "script.",
        "",
    ]
    for divisible, title in ((True, "divisible"), (False, "dependent")):
        found = listed[divisible]
        tally = Counter(what.split(":")[0].split(", with")[0] for _, what in found)
        lines.append(f"Loops labelled {title}: {len(found)}")
        lines += [f"  {count:4}  {what}" for what, count in tally.most_common()]
        lines.append("")
    if skipped:
        lines += [f"Not run, a package is missing: {', '.join(skipped)}", ""]
    for divisible, title in ((True, "divisible"), (False, "dependent")):
        lines += [f"Each loop labelled {title}", ""]
        lines += [f"  {name}: {what}" for name, what in listed[divisible]]
        lines.append("")
    text = "\n".join(lines)
    if options.out:
        options.out.write_text(text)
    print("\n".join(lines[: lines.index("Each loop labelled divisible")]))
    for name, what, message in unaccounted:
        print(f"NOT ACCOUNTED FOR: {name}: {what} {message}")
    return 1 if unaccounted else 0


if __name__ == "__main__":
    sys.exit(main())
