"""Turn intent on the Stop channel."""

from __future__ import annotations

import json
import uuid

import pytest

from coordinator_core.hooks import guard_turn_intent as gti
from pathlib import Path


def _git_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _assert_model_visible_block(envelope) -> None:
    assert envelope.get("decision") == "block", envelope
    assert envelope.get("reason"), envelope
    assert "hookSpecificOutput" not in envelope
    assert "systemMessage" not in envelope
    json.dumps(envelope)


def test_turn_intent_announce_block_is_stop_decision_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path)
    monkeypatch.setenv("COORDINATOR_COCKPIT", "1")
    monkeypatch.setattr(gti, "apply_guard_level", lambda _n, env: env)
    payload = {
        "session_id": str(uuid.uuid4()),
        "cwd": str(repo),
        "last_assistant_message": "I'll now run the full fast test suite and report the results.",
    }
    _assert_model_visible_block(gti._handler({"payload": payload}))


def test_turn_intent_outside_cockpit_does_not_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_COCKPIT", raising=False)
    monkeypatch.setattr(gti, "apply_guard_level", lambda _n, env: env)
    payload = {
        "session_id": str(uuid.uuid4()),
        "cwd": str(_git_repo(tmp_path)),
        "last_assistant_message": "I'll now run the full fast test suite and report the results.",
    }
    assert gti._handler({"payload": payload}) == {}
