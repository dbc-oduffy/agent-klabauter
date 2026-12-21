"""A structured reply that lost only its last bracket is read; a cut-off one is not."""
import json

import pytest

from coordinator_core.codex_runner.workflow import _repair_json_text

REPLY = {"rows": [{"id": "J7", "note": "brackets ]} and a \" quote"}], "meta": {"sources": [{"plugin": "ue"}]}}


@pytest.mark.parametrize("value", [REPLY, [REPLY, {"a": [1]}]])
@pytest.mark.parametrize("tail", ["", "\n"])
def test_one_missing_last_bracket_is_closed(value, tail):
    text = json.dumps(value)
    assert _repair_json_text(text[:-1] + tail) == value


def test_a_literal_newline_in_a_string_and_a_missing_last_bracket_are_both_mended():
    assert _repair_json_text('{"a": {"b": "one\ntwo"}') == {"a": {"b": "one\ntwo"}}


@pytest.mark.parametrize("text", [
    '{"rows": [{"id": "J7"}',
    '{"rows": [{"id": "J7"}], "meta": {"k": "cut of',
    '{"rows": [{"id": "J7"}], "n": 1',
])
def test_a_cut_off_reply_is_still_refused(text):
    with pytest.raises(ValueError):
        _repair_json_text(text)
