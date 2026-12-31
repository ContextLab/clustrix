"""What pip said about a package it could not install, in one sentence."""

import re
from typing import List, Tuple

#: Where pip names the package, most exact first. pip 23 to 26 differ.
_NAMES = (
    r"^ERROR: Failed to build installable wheels for .*\((?P<names>[^)]+)\)",
    r"^ERROR: Could not build wheels for (?P<names>.+?), which is required",
    r"^ERROR: Failed to build '(?P<names>[^']+)'",
    r"^ERROR: No matching distribution found for (?P<names>.+)",
    r"^ERROR: Cannot install (?P<names>.+) because these package versions",
    r"^╰─> (?!See above)(?P<names>.+)",
)
#: What pip prints as it takes up a package, by name or from a directory.
_TAKEN_UP = ("Collecting ", "Processing ")

_COMPILER = r"[^']*(?:gcc|cc|clang|g\+\+|c\+\+)"
_NO_COMPILER = re.compile(
    rf"No such file or directory: '{_COMPILER}'"
    rf"|command '{_COMPILER}' failed: No such file"
    r"|Unknown compiler\(s\)"
)
#: The line of a failed build that says why: ``ValueError: ...``.
_WHY = re.compile(r"^\s+((?:fatal )?error|ERROR|[\w.]*(?:Error|Exception)): \S")
_PASSWORD = re.compile(r"(?<=://)[^/@\s]+@")
_REASON_CHARS = 200


def pip_failure(log: List[str]) -> Tuple[List[str], str]:
    """The packages pip failed on, and why, from what it printed.

    Either may be empty: pip does not always say. Where it names no package,
    the last one it took up is the one it failed on.
    """
    names: List[str] = []
    for pattern in _NAMES:
        found = [m["names"] for m in (re.match(pattern, line) for line in log) if m]
        if found:
            names = re.split(r", (?:and )?| and ", found[-1].strip())
            break
    else:
        taken_up = [line.split()[1] for line in log if line.startswith(_TAKEN_UP)]
        names = taken_up[-1:]
    return [_PASSWORD.sub("", name) for name in names], _reason(log)


def _reason(log: List[str]) -> str:
    text = "\n".join(log)
    if _NO_COMPILER.search(text):
        return "it has to be compiled, and the job's container has no C compiler"
    if "ERROR: Cannot install " in text:
        return "their requirements contradict each other"
    if "ERROR: No matching distribution found" in text:
        if "(from versions: none)" in text:
            return "the package index has nothing by that name for this Python"
        return "the package index does not have that version for this Python"
    causes = [
        line.strip()
        for line in log
        if _WHY.match(line) and "subprocess-exited-with-error" not in line
    ]
    fatal = [cause for cause in causes if "fatal error:" in cause]
    return _PASSWORD.sub("", ((fatal or causes) or [""])[-1])[:_REASON_CHARS]
