"""plain_stdout / render_stdout: which bytes a hook answer puts on stdout."""

from __future__ import annotations

import pytest

from coordinator_core._hook_envelope import plain_stdout, render_stdout


def test_plain_text_is_printed_as_is_with_no_newline():
    assert plain_stdout("keep the turns") == {"plainStdout": "keep the turns"}
    assert render_stdout(plain_stdout("keep the turns"), "PreCompact") == "keep the turns"


def test_an_empty_precompact_answer_prints_nothing():
    assert render_stdout({}, "PreCompact") == ""


@pytest.mark.parametrize("event", [None, "SubagentStart", "PreToolUse"])
def test_an_empty_answer_elsewhere_stays_json(event):
    assert render_stdout({}, event) == "{}\n"


@pytest.mark.parametrize("result", [{"plainStdout": "  "}, {"plainStdout": 3}, {"decision": "block"}])
def test_anything_but_non_blank_plain_text_stays_json(result):
    out = render_stdout(result, "PreCompact")
    assert out.startswith("{") and out.endswith("}\n")
