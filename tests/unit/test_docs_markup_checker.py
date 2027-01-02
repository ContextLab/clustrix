"""``scripts/check_docs_markup.py`` reads built pages; these are real files."""

import subprocess
import sys
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[2] / "scripts" / "check_docs_markup.py"


def check(folder):
    done = subprocess.run(
        [sys.executable, str(CHECKER), str(folder)], capture_output=True, text=True
    )
    print(done.stdout, done.stderr)
    return done.returncode, done.stdout


def test_a_link_to_a_file_the_build_does_not_hold_fails(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "index.html").write_text('<a class="nav-link" href="PyPI">GitHub</a>')
    (tmp_path / "api" / "a.html").write_text('<img alt="" src="../gone.png">')
    code, said = check(tmp_path)
    assert code == 1
    assert "index.html: dead local link: PyPI" in said
    assert "dead local link: ../gone.png" in said


def test_links_that_lead_somewhere_pass(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "index.html").write_text('<a href="../a%20b.html?x=1#y">b</a>')
    (tmp_path / "a b.html").write_text(
        '<a href="api/">a</a><a href="#here">h</a><a href="">self</a>'
        '<a href="https://pypi.org/project/clustrix/">p</a>'
        '<a href="mailto:someone@example.com">m</a><a href="//example.com/x">x</a>'
    )
    code, said = check(tmp_path)
    assert code == 0
    assert said.startswith("OK:")


def test_nested_markup_fails(tmp_path):
    (tmp_path / "index.html").write_text("<strong>at ``stage_max_bytes``</strong>")
    code, said = check(tmp_path)
    assert code == 1
    assert "nested inline markup: <strong>at ``stage_max_bytes``</strong>" in said
