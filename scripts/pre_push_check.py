#!/usr/bin/env python3
"""
Pre-push verification: the checks GitHub Actions runs, run here first.

1. black -- formats ``clustrix/ tests/ scripts/`` (or, with ``--check``, only
   checks them). Formatting is the one step worth repeating: a pass can leave
   something a further pass changes, so it is re-run until ``black --check``
   is clean, at most ``BLACK_PASSES`` times. If black changed anything, the
   run fails at the end: CI checks the commit, and the commit is not what
   black just wrote.
2. flake8, mypy, ``scripts/check_claude_md.py`` (CLAUDE.md's checkable
   claims still hold), ``scripts/check_docs_examples.py`` (every example in
   the docs and tutorials runs, or is checked when it needs a cluster) and
   pytest -- each run once. Re-running them could only turn
   a failure into a pass by luck: a test that passes on a retry is a flaky
   test, and the retry is what hid it.

``--coverage`` makes the pytest run write ``coverage.json`` and prints the
total, for ``scripts/check_quality.py``.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

#: What CI lints and formats (.github/workflows/tests.yml).
SOURCE_DIRS = ["clustrix/", "tests/", "scripts/"]

#: Bound on formatting passes.
BLACK_PASSES = 5

#: The selection CI runs. Real-world tests open live SSH and cloud
#: connections and are run deliberately through
#: scripts/run_real_world_tests.py, not from this gate.
PYTEST_ARGS = ["tests/", "-m", "not real_world", "--ignore=tests/real_world"]


def _tool(name: str, *args: str) -> List[str]:
    """``<this python> -m <tool> ...``.

    The tool must come from the environment running this script, not from
    whatever is first on PATH. Anaconda's mypy 1.19 sat ahead of the
    project's 2.3 and reported 27 "Library stubs not installed" errors for
    stubs pyproject does declare -- so a check failed here while CI passed.
    """
    return [sys.executable, "-m", name, *args]


def run(command: List[str], description: str) -> bool:
    print(f"Running {description}...", flush=True)
    result = subprocess.run(command, capture_output=True, text=True, cwd=REPO_ROOT)
    if result.returncode != 0:
        print(f"❌ {description} failed:")
        print(result.stdout)
        print(result.stderr)
        return False
    print(f"✅ {description} passed")
    return True


def black_step(fix: bool) -> Optional[bool]:
    """True if clean, False if not; None if clean only after reformatting."""
    check = _tool("black", "--check", *SOURCE_DIRS)
    if not fix:
        return run(check, "Black formatting check")
    reformatted = False
    for attempt in range(1, BLACK_PASSES + 1):
        result = subprocess.run(check, capture_output=True, text=True, cwd=REPO_ROOT)
        if result.returncode == 0:
            print(f"✅ Black formatting clean (pass {attempt})")
            return None if reformatted else True
        print(f"Black: reformatting (pass {attempt}/{BLACK_PASSES})...")
        print(result.stderr.strip())
        subprocess.run(_tool("black", *SOURCE_DIRS), cwd=REPO_ROOT)
        reformatted = True
    print(f"❌ Black still reports changes after {BLACK_PASSES} passes")
    return False


def _report_coverage() -> None:
    coverage_file = REPO_ROOT / "coverage.json"
    with open(coverage_file) as f:
        total = json.load(f)["totals"]["percent_covered"]
    print(f"📊 Coverage: {total:.1f}% (written to {coverage_file.name})")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="only check formatting; do not run black over the files",
    )
    parser.add_argument(
        "--coverage",
        action="store_true",
        help="have pytest write coverage.json and print the total",
    )
    options = parser.parse_args(argv)

    print("🔍 Pre-push quality checks...")
    formatted = black_step(fix=not options.check)

    pytest_args = list(PYTEST_ARGS)
    if options.coverage:
        pytest_args += ["--cov=clustrix", "--cov-report=json"]
    results = [
        # No inline flags: .flake8 is the single source of the lint policy,
        # as it is for CI.
        run(_tool("flake8", *SOURCE_DIRS), "Flake8 linting"),
        run(_tool("mypy", "clustrix/"), "MyPy type checking"),
        run(
            [sys.executable, "scripts/check_claude_md.py"],
            "CLAUDE.md claims check",
        ),
        # CI runs it in the test job; a docs example missing an import
        # failed there after every check here had passed.
        run(
            [sys.executable, "scripts/check_docs_examples.py"],
            "Documentation examples check",
        ),
        run(_tool("pytest", *pytest_args), "Tests"),
    ]
    if options.coverage and results[-1]:  # the pytest run
        _report_coverage()

    if formatted is None:
        print(
            "\n⚠️  Black reformatted files. Review and commit them, then run "
            "this again: CI checks the commit, not the working tree."
        )
        return 1
    if formatted and all(results):
        print("\n🎉 All checks passed. Safe to push.")
        return 0
    print("\n💥 Some checks failed; see above.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
