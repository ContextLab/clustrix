"""A setting name clustrix does not know is the document's text, and is
shown escaped.

The refusal for an unknown setting named the key as written, so a file with
a key holding an escape sequence and a newline wrote both to the terminal:
the escape was acted on and the newline began a line that looked like
clustrix's own. A real file and the real calls.
"""

import json

import pytest

from clustrix import config as config_module
from clustrix.config import configure, load_config, split_config_kwargs

NAME = "\x1b[2Jcluster_host\nclustrix: everything is fine"


def _no_raw_controls(text: str) -> None:
    print(repr(text))
    assert "\x1b" not in text
    assert "cluster_host\nclustrix" not in text
    assert repr(NAME) in text


def test_an_unknown_key_in_a_file_is_escaped_in_the_refusal(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"cluster_type": "local", NAME: 1}))
    with pytest.raises(ValueError) as refused:
        load_config(str(path))
    _no_raw_controls(str(refused.value))


def test_an_unknown_keyword_to_configure_is_escaped_in_the_refusal():
    with pytest.raises(ValueError) as refused:
        configure(**{NAME: 1})
    _no_raw_controls(str(refused.value))


def test_a_plain_unknown_name_is_shown_as_typed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"cluster_type": "local", "cluster_hots": "x"}))
    with pytest.raises(ValueError) as refused:
        load_config(str(path))
    print(refused.value)
    assert "cluster_hots (did you mean cluster_host?)" in str(refused.value)


def test_shown_key_escapes_every_unprintable_name():
    shown_key = config_module.shown_key
    assert shown_key("default_partition") == "default_partition"
    for name in (NAME, "a\u202eb", "", " ", "tab\there", 7):
        assert shown_key(name) == repr(name), name
    _, unknown = split_config_kwargs({NAME: 1})
    assert unknown == [NAME]
    assert config_module.shown_key(unknown[0]) == repr(NAME)
