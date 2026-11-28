#!/usr/bin/env python3
"""Check that the claims CLAUDE.md makes about this tree still hold (#125).

CLAUDE.md is the first thing an agent reads, so a claim in it that has gone
stale is followed as if it were true. This checks the claims that can be
checked mechanically:

1. **Backends.** The ``cluster_type`` values in the first table are exactly
   ``SUPPORTED_CLUSTER_TYPES`` in ``clustrix/config.py``, and none of the
   backends in the "Not supported" table is in it.
2. **Names that must exist.** A path in backticks (``clustrix/utils.py``,
   ``docs/evidence/``, a bare ``loop_workers.py``) exists, and a dotted name
   ``module.attribute`` whose module is ``clustrix/<module>.py`` is defined
   at the top level of that module.
3. **Names that must not.** In a sentence that says a thing is gone
   ("Deleted, do not document", "There is no", "Also absent"), every path in
   backticks is absent and every plain name in backticks is not defined as
   a function, class or top-level assignment anywhere in ``clustrix/``.
4. **Counts.** The "Of the N test modules, M match the pattern below"
   sentence agrees with running the two commands CLAUDE.md gives (the
   ``find`` and ``grep -lE`` pattern are read from the file itself), and
   the test files it names are exactly the ones that match.

It reads source text only: nothing in ``clustrix`` is imported.

Usage: ``python scripts/check_claude_md.py [--claude-md PATH] [--root DIR]``.
Exits 1 and lists every claim that does not hold.
"""

import argparse
import ast
import re
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Set

REPO_ROOT = Path(__file__).resolve().parent.parent

#: A sentence containing one of these says what it names does not exist.
ABSENCE_MARKERS = ("Deleted, do not document", "There is no", "Also absent")

#: File extensions a backticked word must have to be read as a path when it
#: has no ``/``. Others (``config.yml``, ``job.sh``, ``result.pkl``) name
#: files on a user's machine or a cluster, not in this tree.
PATH_SUFFIXES = (".py", ".md", ".toml")

#: Last components that make ``a.b`` a file name rather than an attribute.
FILE_EXTENSIONS = {"py", "md", "yml", "yaml", "json", "toml", "txt", "sh", "env"}

#: Directories never searched for a bare file name.
SKIPPED_DIRS = {".git", ".claude", "node_modules", "build", "__pycache__"}

NUMBER_WORDS = {
    "no": 0,
    "none": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_BACKTICKED = re.compile(r"`([^`\n]+)`")
_DOTTED = re.compile(r"^(?:clustrix\.)?([A-Za-z_]\w*)\.([A-Za-z_]\w*)$")
_IDENTIFIER = re.compile(r"^[A-Za-z_]\w*$")
_COUNT_SENTENCE = re.compile(
    r"Of the (\d+) test modules, (\w+) match(?:es)? the pattern below"
)
_GREP_PATTERN = re.compile(r'grep -lE "([^"]+)"')


def _sentences(text: str) -> List[str]:
    """Split on sentence ends outside backticks, one paragraph at a time."""
    sentences: List[str] = []
    for paragraph in re.split(r"\n\s*\n", text):
        flat = " ".join(paragraph.split())
        start, inside = 0, False
        for i, ch in enumerate(flat):
            if ch == "`":
                inside = not inside
            elif (
                not inside and ch in ".;" and (i + 1 == len(flat) or flat[i + 1] == " ")
            ):
                sentences.append(flat[start : i + 1])
                start = i + 1
        if flat[start:].strip():
            sentences.append(flat[start:])
    return sentences


def _is_path(word: str) -> bool:
    if any(c in word for c in "<>*$~ (){}=,\"'|") or word.startswith("/"):
        return False
    if word.startswith((".git/", "http")):
        return False
    if "/" in word:
        return bool(re.fullmatch(r"[\w.\-/]+", word))
    return word.endswith(PATH_SUFFIXES) and bool(re.fullmatch(r"[\w.\-]+", word))


def _exists(root: Path, word: str) -> bool:
    # A path is written from the root, or from the directory the sentence
    # is about ("`tests/` except `real_world/`").
    for base in (root, root / "clustrix", root / "tests"):
        if (base / word).exists():
            return True
    if "/" in word:
        return False
    for path in root.rglob(word):
        if not SKIPPED_DIRS & set(path.relative_to(root).parts):
            return True
    return False


def _defined_names(source: str) -> Set[str]:
    """Top-level functions, classes and assigned names of a module."""
    names: Set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        names.add(sub.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
    return names


def _defined_anywhere(root: Path, name: str) -> List[str]:
    """Files under clustrix/ that define ``name`` (def, class or ``name =``)."""
    pattern = re.compile(
        rf"^\s*(?:(?:async\s+)?def|class)\s+{re.escape(name)}\b"
        rf"|^{re.escape(name)}\s*[:=]",
        re.MULTILINE,
    )
    return [
        path.relative_to(root).as_posix()
        for path in sorted((root / "clustrix").rglob("*.py"))
        if pattern.search(path.read_text(encoding="utf-8"))
    ]


def _supported_cluster_types(root: Path) -> Set[str]:
    tree = ast.parse((root / "clustrix" / "config.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "SUPPORTED_CLUSTER_TYPES"
        ):
            return set(ast.literal_eval(node.value))
    raise ValueError("clustrix/config.py does not assign SUPPORTED_CLUSTER_TYPES")


def _tables(text: str) -> List[List[List[str]]]:
    """Each Markdown table as rows of cells, separator rows dropped."""
    tables: List[List[List[str]]] = []
    current: List[List[str]] = []
    for line in text.splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", c) for c in cells):
                current.append(cells)
        elif current:
            tables.append(current)
            current = []
    if current:
        tables.append(current)
    return tables


def check_backends(text: str, root: Path) -> List[str]:
    problems = []
    supported = _supported_cluster_types(root)
    listed: Optional[Set[str]] = None
    unsupported: Set[str] = set()
    for table in _tables(text):
        header = table[0][0]
        if header == "`cluster_type`":
            listed = {row[0].strip("`") for row in table[1:]}
        elif header == "Not supported":
            unsupported = {row[0].lower() for row in table[1:]}
    if listed is None:
        problems.append("no table whose first column is `cluster_type`")
    elif listed != supported:
        problems.append(
            f"the backend table lists {sorted(listed)}, but "
            f"SUPPORTED_CLUSTER_TYPES is {sorted(supported)}"
        )
    for name in sorted(unsupported & supported):
        problems.append(f"{name!r} is in the Not supported table and is supported")
    return problems


def check_names(text: str, root: Path) -> List[str]:
    problems = []
    module_names = {}
    for sentence in _sentences(text):
        absent = any(marker in sentence for marker in ABSENCE_MARKERS)
        for word in _BACKTICKED.findall(sentence):
            word = word.strip()
            if _is_path(word):
                there = _exists(root, word)
                if absent and there:
                    problems.append(f"`{word}` is said not to exist, but it does")
                elif not absent and not there:
                    problems.append(f"`{word}` is named but does not exist")
                continue
            if absent and _IDENTIFIER.match(word):
                found = _defined_anywhere(root, word)
                if found:
                    problems.append(
                        f"`{word}` is said not to exist, but is defined in "
                        f"{', '.join(found)}"
                    )
                continue
            dotted = _DOTTED.match(word)
            if dotted and dotted.group(2) in FILE_EXTENSIONS:
                continue  # config.yml is a file name, not config's attribute
            if dotted and not absent:
                module, attribute = dotted.groups()
                path = root / "clustrix" / f"{module}.py"
                if not path.is_file():
                    continue
                if module not in module_names:
                    module_names[module] = _defined_names(
                        path.read_text(encoding="utf-8")
                    )
                if attribute not in module_names[module]:
                    problems.append(
                        f"`{word}`: clustrix/{module}.py defines no {attribute}"
                    )
    return problems


def _test_modules(root: Path) -> List[Path]:
    return sorted(
        p for p in (root / "tests").rglob("test_*.py") if "__pycache__" not in p.parts
    )


def check_counts(text: str, root: Path) -> List[str]:
    claim = None
    for sentence in _sentences(text):
        found = _COUNT_SENTENCE.search(sentence)
        if found:
            claim = (sentence, found)
            break
    if claim is None:
        return ["no 'Of the N test modules, M match the pattern below' sentence"]
    sentence, found = claim
    grep = _GREP_PATTERN.search(text)
    if grep is None:
        return ['no `grep -lE "<pattern>"` recount command']
    pattern = re.compile(grep.group(1))
    modules = _test_modules(root)
    matching = sorted(
        p.relative_to(root).as_posix()
        for p in modules
        if pattern.search(p.read_text(encoding="utf-8", errors="replace"))
    )
    problems = []
    stated_total = int(found.group(1))
    word = found.group(2).lower()
    stated_matching = NUMBER_WORDS.get(word, int(word) if word.isdigit() else -1)
    if stated_total != len(modules):
        problems.append(
            f"CLAUDE.md says {stated_total} test modules; "
            f"find tests -name 'test_*.py' finds {len(modules)}"
        )
    if stated_matching != len(matching):
        problems.append(
            f"CLAUDE.md says {word} test module(s) match the mock pattern; "
            f"{len(matching)} do: {', '.join(matching) or 'none'}"
        )
    named = sorted(w for w in _BACKTICKED.findall(sentence) if w.startswith("tests/"))
    if named != matching:
        problems.append(
            f"CLAUDE.md names {named or 'no files'} as the matching modules; "
            f"the matching modules are {matching or 'none'}"
        )
    return problems


def check(claude_md: Path, root: Path) -> List[str]:
    text = claude_md.read_text(encoding="utf-8")
    return (
        check_backends(text, root) + check_names(text, root) + check_counts(text, root)
    )


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--claude-md", type=Path, default=REPO_ROOT / "CLAUDE.md")
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    options = parser.parse_args(None if argv is None else list(argv))
    # Problems quote CLAUDE.md, which is UTF-8; a Windows console defaults to
    # a code page that cannot print all of it.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    problems = check(options.claude_md, options.root.resolve())
    if problems:
        print(f"FAILED: {options.claude_md}: {len(problems)} claim(s) do not hold:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"OK: {options.claude_md}: every checked claim holds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
