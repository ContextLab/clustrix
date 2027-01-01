"""A saved HuggingFace token that is not one is named, and never shown.

In Colab a token was pasted text; the job failed with "UnicodeEncodeError:
'ascii' codec can't encode character ..." out of the HTTP client, which says
neither what is wrong nor where the text came from.
"""

import logging
import traceback

import pytest

from clustrix import staging
from clustrix.config import ClusterConfig
from clustrix.hf_jobs import HFJobsManager, InvalidHuggingFaceTokenError
from clustrix.modern_notebook_widget import ModernClustrixWidget

#: Each holds MARK, so that a search for it finds any part that is shown.
MARK = "zq7PASTEDzq7"
BAD = {
    "an ellipsis": f"hf_{MARK}\u2026",
    "spaces": f"my token is {MARK}",
    "two lines": f"{MARK}\n{MARK}",
    "a tab": f"{MARK}\t{MARK}",
    "a control character": f"{MARK}\x07",
    "an accent": f"{MARK}\u00e9",
}
SOURCES = ("setting", "variable", "file")


@pytest.fixture
def no_token(monkeypatch, tmp_path):
    for name in ("HF_TOKEN", "HF_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HF_TOKEN_PATH", str(tmp_path / "saved-login"))
    return tmp_path


def _put(source, text, monkeypatch, tmp_path):
    """Put ``text`` in one source, and a good token in every later one."""
    if source == "file":
        (tmp_path / "saved-login").write_bytes(text.encode("utf-8"))
        return ClusterConfig(cluster_type="huggingface")
    (tmp_path / "saved-login").write_text("a-good-token")
    if source == "variable":
        monkeypatch.setenv("HF_TOKEN", text)
        return ClusterConfig(cluster_type="huggingface")
    monkeypatch.setenv("HF_TOKEN", "a-good-token")
    return ClusterConfig(cluster_type="huggingface", hf_token=text)


def _everything_shown(error):
    """The message, the traceback with each frame's variables, and the chain."""
    shown = [repr(error), str(error), repr(error.args)]
    shown += traceback.format_exception(type(error), error, error.__traceback__)
    for frame, _ in traceback.walk_tb(error.__traceback__):
        # IPython's verbose tracebacks print these.
        if "clustrix" in frame.f_globals["__name__"]:
            shown += map(repr, frame.f_locals.values())
    while error is not None:
        shown.append(repr(vars(error)))
        assert error.__cause__ is None and error.__context__ is None
        error = error.__cause__
    return "\n".join(shown)


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("kind", BAD)
@pytest.mark.parametrize("client", ["jobs", "staging"])
def test_text_that_is_no_token_is_refused_by_its_source(
    source, kind, client, no_token, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    config = _put(source, BAD[kind], monkeypatch, no_token)
    with pytest.raises(InvalidHuggingFaceTokenError) as refused:
        if client == "jobs":
            HFJobsManager(config).api
        else:
            staging._hf_api(config)
    said = str(refused.value)
    print(said)
    where = {
        "setting": "the hf_token setting",
        "variable": "the HF_TOKEN environment variable",
        "file": str(no_token / "saved-login"),
    }
    for name, place in where.items():
        # Only the message's own subject: how to replace it may name others.
        assert (place in said.split(" does not look like")[0]) is (name == source)
    assert "does not look like a HuggingFace token" in said
    assert "https://huggingface.co/settings/tokens" in said
    shown = _everything_shown(refused.value) + caplog.text
    assert MARK not in shown
    assert "\\u2026" not in shown and "\u2026" not in shown
    assert str(len(BAD[kind])) not in said.replace(where["file"], "")


@pytest.mark.parametrize("source", ["setting", "variable"])
def test_only_spaces_is_refused_rather_than_skipped(source, no_token, monkeypatch):
    config = _put(source, " \n", monkeypatch, no_token)
    with pytest.raises(InvalidHuggingFaceTokenError):
        HFJobsManager(config).api


def test_a_file_that_is_not_text_is_refused(no_token):
    (no_token / "saved-login").write_bytes(b"\xff\xfe" + MARK.encode())
    with pytest.raises(InvalidHuggingFaceTokenError) as refused:
        HFJobsManager(ClusterConfig(cluster_type="huggingface")).api
    assert MARK not in _everything_shown(refused.value)


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("token", ["hf_abc", "no-prefix-needed", "a.b:c/d+e="])
def test_a_token_is_used_without_the_space_around_it(
    source, token, no_token, monkeypatch
):
    config = _put(source, f"\n  {token} \r\n", monkeypatch, no_token)
    assert HFJobsManager(config).api.token == token
    assert staging._hf_api(config).token == token


def test_the_widget_says_so_in_its_result_box(no_token, monkeypatch, capsys):
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(no_token / "config"))
    form = ModernClustrixWidget()
    form.widgets["cluster_type"].value = "huggingface"
    form.widgets["hf_token"].value = BAD["an ellipsis"]
    for button in ("test_connect_btn", "test_submit_btn"):
        form.widgets[button].click()
        told = capsys.readouterr().out + "".join(
            o.get("text", "") for o in form.widgets["output"].outputs
        )
        print(told)
        assert "does not look like a HuggingFace token" in told
        assert "the hf_token setting" in told
        assert "Traceback" not in told and MARK not in told


def test_the_credential_commands_check_it_too(capsys, caplog):
    from clustrix.cli_credentials import _validate_huggingface_credentials_real

    caplog.set_level(logging.DEBUG)
    assert not _validate_huggingface_credentials_real({"HF_TOKEN": BAD["an ellipsis"]})
    told = capsys.readouterr().out
    print(told)
    assert "does not look like a HuggingFace token" in told
    assert "credential store" in told
    assert MARK not in told + caplog.text
