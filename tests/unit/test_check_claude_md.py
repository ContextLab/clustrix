"""scripts/check_claude_md.py: CLAUDE.md's checkable claims hold, and a broken
one is caught (#125).

Each broken case is a real copy of the repository's CLAUDE.md, written to a
temporary file with one claim made false, and checked against the real tree,
both through ``check()`` and by running the script as a program.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_claude_md.py"
CLAUDE_MD = REPO_ROOT / "CLAUDE.md"


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_claude_md", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


checker = _load_checker()


def _broken_copy(tmp_path: Path, old: str, new: str) -> Path:
    text = CLAUDE_MD.read_text(encoding="utf-8")
    assert old in text, f"the claim to break is no longer in CLAUDE.md: {old!r}"
    copy = tmp_path / "CLAUDE.md"
    copy.write_text(text.replace(old, new, 1), encoding="utf-8")
    return copy


def test_the_real_claude_md_holds():
    problems = checker.check(CLAUDE_MD, REPO_ROOT)
    print("problems:", problems)
    assert problems == []


def test_the_script_exits_0_on_the_real_file():
    run = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        encoding="utf-8",
        cwd=REPO_ROOT,
    )
    print(run.stdout, run.stderr)
    assert run.returncode == 0
    assert "every checked claim holds" in run.stdout


@pytest.mark.parametrize(
    "old, new, expected",
    [
        pytest.param(
            "| `huggingface` | Verified end to end against real HF Jobs containers |\n",
            "",
            "the backend table lists ['local', 'slurm', 'ssh'], but "
            "SUPPORTED_CLUSTER_TYPES is ['huggingface', 'local', 'slurm', 'ssh']",
            id="a supported backend left out of the table",
        ),
        pytest.param(
            "| PBS |",
            "| SSH |",
            "'ssh' is in the Not supported table and is supported",
            id="a supported backend listed as not supported",
        ),
        pytest.param(
            "- `clustrix/decorator.py` — `@cluster`.",
            "- `clustrix/decorators.py` — `@cluster`.",
            "`clustrix/decorators.py` is named but does not exist",
            id="a file that does not exist",
        ),
        pytest.param(
            "`utils._payload_import_names`",
            "`utils._payload_import_name`",
            "`utils._payload_import_name`: clustrix/utils.py defines no "
            "_payload_import_name",
            id="a module attribute that does not exist",
        ),
        pytest.param(
            "- **Deleted, do not document:** `clustrix/file_packaging.py`,",
            "- **Deleted, do not document:** `clustrix/parallelize.py`, "
            "`clustrix/file_packaging.py`,",
            "`clustrix/parallelize.py` is said not to exist, but it does",
            id="a file listed as deleted that exists",
        ),
        pytest.param(
            "There is no `ClusterType` enum;",
            "There is no `ClusterExecutor` class;",
            "`ClusterExecutor` is said not to exist, but is defined in "
            "clustrix/executor_core.py",
            id="a name said to be absent that is defined",
        ),
    ],
)
def test_a_broken_claim_is_reported(tmp_path, old, new, expected):
    copy = _broken_copy(tmp_path, old, new)
    problems = checker.check(copy, REPO_ROOT)
    print("problems:", problems)
    assert expected in problems
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--claude-md", str(copy)],
        capture_output=True,
        encoding="utf-8",
        cwd=REPO_ROOT,
    )
    print(run.stdout, run.stderr)
    assert run.returncode == 1
    assert expected in run.stdout


def test_a_wrong_module_count_is_reported(tmp_path):
    real = len(checker._test_modules(REPO_ROOT))
    copy = _broken_copy(
        tmp_path, f"Of the {real} test modules", f"Of the {real + 7} test modules"
    )
    problems = checker.check(copy, REPO_ROOT)
    print("problems:", problems)
    assert (
        f"CLAUDE.md says {real + 7} test modules; "
        f"find tests -name 'test_*.py' finds {real}"
    ) in problems


def test_a_wrong_match_count_and_list_are_reported(tmp_path):
    copy = _broken_copy(
        tmp_path,
        "two match the pattern below — `tests/unit/test_no_mocks_in_shipped_code.py` "
        "and `tests/unit/test_no_stand_ins_in_tests.py`",
        "one matches the pattern below — `tests/unit/test_no_mocks_in_shipped_code.py`",
    )
    problems = checker.check(copy, REPO_ROOT)
    print("problems:", problems)
    assert any(
        p.startswith("CLAUDE.md says one test module(s) match the mock pattern; 2 do:")
        for p in problems
    )
    assert any(
        p.startswith("CLAUDE.md names ['tests/unit/test_no_mocks_in_shipped_code.py']")
        for p in problems
    )


def test_the_count_follows_the_tree_it_is_given(tmp_path):
    """A new matching test module in the tree, CLAUDE.md unchanged, fails."""
    root = tmp_path / "repo"
    (root / "clustrix").mkdir(parents=True)
    (root / "clustrix" / "config.py").write_text(
        'SUPPORTED_CLUSTER_TYPES = ("local",)\n', encoding="utf-8"
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_plain.py").write_text("def test_a():\n    pass\n")
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text(
        "| `cluster_type` | Status |\n|-|-|\n| `local` | The default |\n\n"
        "Of the 1 test modules, no match the pattern below. Recount: "
        '`grep -lE "forbidden_word" $(find tests -name "test_*.py") | wc -l`.\n',
        encoding="utf-8",
    )
    assert checker.check(claude_md, root) == []

    (root / "tests" / "test_new.py").write_text("forbidden_word = 1\n")
    problems = checker.check(claude_md, root)
    print("problems:", problems)
    assert "CLAUDE.md says 1 test modules; find tests -name 'test_*.py' finds 2" in (
        problems
    )
    assert (
        "CLAUDE.md says no test module(s) match the mock pattern; 1 do: "
        "tests/test_new.py"
    ) in problems
