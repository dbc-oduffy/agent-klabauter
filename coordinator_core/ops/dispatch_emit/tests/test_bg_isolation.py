"""Pins the bg-isolation refusal vocabulary, in-band parsing and the halt kind's recoverable registration."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import bg_isolation as bg
from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

MEMO_TEXT = (
    "This subagent's parent bg session hasn't isolated yet, so writes to the shared checkout are blocked. "
    "Re-spawn this agent with `isolation: \"worktree\"`"
)
BG_TEXT = "The background session hasn't isolated yet, so writes are blocked."


def _variants(text: str) -> dict[str, str]:
    curly = text.replace("'", "’")
    return {
        "raw": text,
        "curly": curly,
        "json": json.dumps(text),
        "json-curly": json.dumps(curly),
        "json-ascii-curly": json.dumps(curly, ensure_ascii=True),
    }


@pytest.mark.parametrize("text", [MEMO_TEXT, BG_TEXT])
@pytest.mark.parametrize("status", ["BLOCKED", "DONE"])
@pytest.mark.parametrize("form", ["raw", "curly", "json", "json-curly", "json-ascii-curly"])
def test_refusal_text_detected_in_every_form(text, status, form):
    body = _variants(text)[form]
    reply = f"{status}: C5\n{body}"
    assert bg.is_refusal(reply)
    assert bg.is_refusal(json.dumps(reply))


def test_refusal_is_case_insensitive():
    assert bg.is_refusal("PARENT BG SESSION HASN'T ISOLATED")


@pytest.mark.parametrize("text", ["", "BLOCKED: C1\nno write possible", "session isolated fine", None, 7])
def test_non_refusal_not_detected(text):
    assert not bg.is_refusal(text)


def test_refused_token_needs_value_and_line_anchor():
    assert bg.is_refusal("BLOCKED: C1\nBG-ISOLATION-REFUSED: coordinator_core/x.py")
    assert bg.is_refusal(json.dumps("BLOCKED: C1\nBG-ISOLATION-REFUSED: a.py"))
    assert bg.is_refusal("BG-ISOLATION-REFUSED: a.py")
    assert not bg.is_refusal("BLOCKED: C1\nBG-ISOLATION-REFUSED:")
    assert not bg.is_refusal("BLOCKED: C1\nBG-ISOLATION-REFUSED:   \nmore")
    assert not bg.is_refusal("see the BG-ISOLATION-REFUSED: a.py token mid-line")


def test_inband_text_after_status_line():
    reply = "DONE: C1\ngate-blocker: x\nREPORT-INBAND:\nfull report\nline two"
    assert bg.inband_text(reply) == "full report\nline two"


def test_inband_text_same_line_value():
    assert bg.inband_text("PARTIAL: C1\nREPORT-INBAND: short") == "short"


def test_inband_token_before_status_line_is_ignored():
    assert bg.inband_text("REPORT-INBAND:\nbody\nDONE: C1") is None


def test_inband_text_none_without_token_or_refusal():
    assert bg.inband_text("DONE: C1\nplain report") is None
    assert bg.inband_text("BLOCKED: C1\n" + MEMO_TEXT) is None
    assert bg.inband_text(None) is None
    assert bg.inband_text("DONE: C1\nREPORT-INBAND:\n") is None


def test_done_refusal_without_token_returns_whole():
    reply = "DONE: C5\n" + MEMO_TEXT
    assert bg.inband_text(reply) == reply


def test_inband_clause_names_tokens_and_forbids_workarounds():
    clause = bg.INBAND_CLAUSE
    assert bg.INBAND_TOKEN in clause and bg.REFUSED_TOKEN in clause
    assert "worktree" in clause and "gate-blocker" in clause


def test_next_action_names_foreground_refire_and_proposes_no_worktree():
    text = bg.NEXT_ACTION.lower()
    assert "foreground" in text and "user" in text
    assert "worktree" not in text


def test_constants():
    assert bg.HALT_BG_ISOLATION_REFUSED == "bg_isolation_refused"
    assert bg.INBAND_TOKEN == "REPORT-INBAND"
    assert bg.REFUSED_TOKEN == "BG-ISOLATION-REFUSED"


def test_halt_kind_is_mechanical_and_recoverable():
    kind = bg.HALT_BG_ISOLATION_REFUSED
    assert hrc.HALT_REMEDY[kind] == (hrc.MECHANICAL, "refire-from-foreground-session")
    assert kind not in hrc.IRREVERSIBLE_KINDS
    assert kind not in hrc.PM_RULED_KEEPER
    assert kind not in hrc.RECOVERABLE_DEBT
