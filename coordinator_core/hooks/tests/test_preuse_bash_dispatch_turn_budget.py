"""preuse_bash_dispatch: the launch record runs only when the guard chain answers nothing."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import dispatch as chain
from coordinator_core.hooks import preuse_bash_dispatch as mod
from coordinator_core.session import em_turn_count as etc

_DENY = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                "permissionDecisionReason": "no"}}


def _run() -> dict:
    return mod._handler({"payload": {"tool_name": "Bash", "tool_input": {"command": "ls"},
                                     "session_id": "s", "cwd": "."}})


@pytest.fixture
def calls(monkeypatch):
    seen: list = []
    monkeypatch.setattr(etc, "record_launch", lambda params: seen.append(params))
    return seen


def test_chain_deny_returned_unchanged_and_nothing_recorded(monkeypatch, calls):
    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: _DENY)
    assert _run() == _DENY
    assert calls == []


def test_chain_advisory_wins_and_nothing_recorded(monkeypatch, calls):
    adv = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "chain"}}
    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: adv)
    assert _run() == adv
    assert calls == []


@pytest.mark.parametrize("verdict", [None, "not-a-dict"])
def test_launch_recorded_and_silent_when_chain_answers_nothing(monkeypatch, calls, verdict):
    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: verdict)
    assert _run() == {}
    assert len(calls) == 1


def test_record_exception_is_no_advisory(monkeypatch):
    def boom(params):
        raise RuntimeError("x")

    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: None)
    monkeypatch.setattr(etc, "record_launch", boom)
    assert _run() == {}
