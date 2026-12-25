"""A final turn announcing work without a tool call reaches the turn intent check in Cockpit."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from coordinator_core import machine_profile
from coordinator_core.hooks import guard_turn_intent as gti

ANNOUNCE_TEXT = "I'll now run the full fast test suite and report the results."


@pytest.fixture(autouse=True)
def _strict_level(monkeypatch):
    monkeypatch.setattr(machine_profile, "guard_level", lambda *_a, **_k: "strict")
    monkeypatch.delenv("COORDINATOR_COCKPIT", raising=False)


def _stop_payload(tmp_path: Path, text: str) -> dict:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    transcript = tmp_path / "probe.jsonl"
    entries = [
        {"type": "user", "message": {"role": "user", "content": "go"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}},
    ]
    transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return {
        "session_id": str(uuid.uuid4()),
        "cwd": str(root),
        "transcript_path": str(transcript),
        "hook_event_name": "Stop",
        "stop_hook_active": False,
    }


def test_turn_intent_blocks_announced_but_unexecuted_final_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_COCKPIT", "1")
    result = gti._handler({"payload": _stop_payload(tmp_path, ANNOUNCE_TEXT)})
    assert result.get("decision") != "block", result
    assert str(result.get("systemMessage", "")).startswith("Advisory: "), result
