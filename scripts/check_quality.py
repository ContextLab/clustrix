#!/usr/bin/env python3
"""
Check code quality without changing any file, and report coverage.

The same checks as ``scripts/pre_push_check.py`` -- that script is the one
definition of them -- with black in check-only mode, and with the pytest run
writing ``coverage.json`` and printing the total.

This used to be a second, divergent copy: black, flake8 and mypy came from
whatever was first on PATH and covered ``clustrix/`` only (CI covers
``tests/`` and ``scripts/`` too), and the coverage it reported was read from a
``coverage.json`` that nothing it ran ever wrote.
"""

import sys

from pre_push_check import main

if __name__ == "__main__":
    sys.exit(main(["--check", "--coverage"]))
