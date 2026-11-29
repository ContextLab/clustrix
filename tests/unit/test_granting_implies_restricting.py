"""Whatever trust grants for a place, the restricting rules see too.

``classify`` grants trust to a file in a configuration directory only by
an anchor (``trusted_directory_anchor``, compared by identity), and takes
the restricting answers -- in a configuration directory, redirected --
broadly, by spelling and identity (``_directly_in``, ``_beneath``). The two
were once written separately and disagreed: a restricting check that
failed open where a path did not exist, and a ``profiles/`` decided by a
case-sensitive name on one side and by identity on the other.

Every spelling (case, NFC/NFD, trailing slash, ``.``, ``..``, a symlinked
parent, nonexistent) of every position (the root, its ``profiles/``, a
directory beneath it) of every kind of configuration directory
(``~/.clustrix``; a listed ``$CLUSTRIX_CONFIG_DIR``; one not yet made) is
judged. For each: granting implies restricting; every one of them is
restricted (each names a place in or beneath a configuration directory);
an anchor implies ``in_config_dir``; and restricted without an anchor is
untrusted. Real directories and symlinks; ``$HOME`` is the empty one
``tests/conftest.py`` gives every test.
"""

import itertools
import os
import sys
import unicodedata
from pathlib import Path

import pytest

from clustrix import config as config_module

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")

#: A root name that NFC and NFD spell differently.
NFC_NAME = unicodedata.normalize("NFC", "Café-config")
KINDS = ("home", "listed", "unmade")
POSITIONS = ("root", "profiles", "beneath")
SPELLINGS = (
    "exact",
    "case",
    "nfd",
    "trailing-slash",
    "dot",
    "dotdot",
    "symlinked-parent",
    "nonexistent",
)
RELATIVE = {"root": "", "profiles": "profiles", "beneath": "sub/deeper"}
FILE = {"root": "config.yml", "profiles": "lab.yml", "beneath": "x.yml"}


def _swap_case(name: str) -> str:
    return name.swapcase()


def _root(kind: str, tmp_path: Path, monkeypatch) -> Path:
    if kind == "home":
        root = Path.home() / ".clustrix"
        monkeypatch.delenv("CLUSTRIX_CONFIG_DIR", raising=False)
    elif kind == "listed":
        root = tmp_path / "clone" / NFC_NAME
        monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(root))
    else:
        root = tmp_path / "clone" / ("Unmade-" + NFC_NAME)
        monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(root))
        return root
    (root / "profiles").mkdir(parents=True)
    (root / "sub" / "deeper").mkdir(parents=True)
    for position in POSITIONS:
        directory = root / RELATIVE[position]
        (directory / FILE[position]).write_text("cluster_type: local\n")
    if kind == "listed":
        config_module.trust_config_dir(root)
    return root


def _spelled(root: Path, position: str, spelling: str, tmp_path: Path) -> str:
    """The file at ``position`` beneath ``root``, as ``spelling`` writes it."""
    rest = RELATIVE[position]
    name = FILE[position]
    tail = f"{rest}/{name}" if rest else name
    if spelling == "exact":
        return f"{root}/{tail}"
    if spelling == "case":
        return f"{root.parent}/{_swap_case(root.name)}/{tail}"
    if spelling == "nfd":
        return f"{root.parent}/{unicodedata.normalize('NFD', root.name)}/{tail}"
    if spelling == "trailing-slash":
        return f"{root}/{rest}/" + ("/" if rest else "") + name
    if spelling == "dot":
        return f"{root}/./{tail}"
    if spelling == "dotdot":
        return f"{root}/sub/../{tail}"
    if spelling == "symlinked-parent":
        link = tmp_path / "link-to-root"
        if not os.path.lexists(link):
            link.symlink_to(root, target_is_directory=True)
        return f"{link}/{tail}"
    assert spelling == "nonexistent"
    return f"{root}/{rest + '/' if rest else ''}missing/never.yml"


def _granted(file: str) -> bool:
    directory = Path(os.path.abspath(file)).parent
    if config_module.trusted_directory_anchor(directory) is not None:
        return True
    return config_module.classify(file, found=False).anchor is not None


def _restricted(file: str) -> bool:
    directories = config_module._restricting_directories()
    spellings = {Path(os.path.abspath(file)), Path(os.path.realpath(file))}
    return any(
        config_module._directly_in(spelling, directory)
        or config_module._beneath(spelling, directory)
        for spelling in spellings
        for directory in directories
    )


@pytest.mark.parametrize("kind", KINDS)
def test_granting_implies_restricting_for_every_spelling_and_position(
    kind, tmp_path, monkeypatch
):
    root = _root(kind, tmp_path, monkeypatch)
    problems = []
    granted_any = False
    for position, spelling in itertools.product(POSITIONS, SPELLINGS):
        file = _spelled(root, position, spelling, tmp_path)
        granted = _granted(file)
        restricted = _restricted(file)
        origin = config_module.classify(file, found=False)
        granted_any = granted_any or granted
        print(
            f"{kind:7} {position:9} {spelling:17} granted={granted!s:5} "
            f"restricted={restricted!s:5} source={origin.source} "
            f"anchor={origin.anchor} in_config_dir={origin.in_config_dir}"
        )
        if granted and not restricted:
            problems.append((position, spelling, "granted but not restricted"))
        if not restricted:
            problems.append((position, spelling, "not restricted"))
        if origin.anchor is not None and not origin.in_config_dir:
            problems.append((position, spelling, "anchored outside a config dir"))
        if restricted and origin.anchor is None and origin.trusted:
            problems.append((position, spelling, "restricted, unanchored, trusted"))
    assert problems == [], problems
    # The trusted kinds do grant: the property is not met by refusing all.
    assert granted_any == (kind != "unmade")
