"""hooks.claude_host_session_registry registers on SessionStart, ends on SessionEnd, and fails open."""

import os

import psutil
import pytest

from coordinator_core.hooks import claude_host_session_registry as hook
from coordinator_core.session import core, host_session_registry as reg

SID = "217c73d7-2e34-4008-bb67-298d4f9c067a"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(reg, "_claude_host", lambda: psutil.Process(os.getpid()))
    return tmp_path


def _payload(tmp_path, event):
    return {"hook_event_name": event, "source": "startup", "session_id": SID, "cwd": str(tmp_path)}


def test_session_start_writes_a_row_and_session_end_marks_it_ended(home):
    assert hook.run(_payload(home, "SessionStart")) == "registered"
    row = home / "host-sessions" / "claude" / f"{SID}.json"
    assert row.is_file() and "ended_at" not in row.read_text(encoding="utf-8")

    assert hook.run(_payload(home, "SessionEnd")) == "ended"
    assert "ended_at" in row.read_text(encoding="utf-8")


def test_other_events_write_nothing(home):
    assert hook.run(_payload(home, "Stop")) == "skipped"
    assert not (home / "host-sessions").exists()


def test_handler_fails_open_when_no_claude_ancestor(home, monkeypatch, capsys):
    monkeypatch.setattr(reg, "_claude_host", lambda: None)
    assert hook._handler({"payload": _payload(home, "SessionStart")}) == {}
    assert "no observed Claude ancestor" in capsys.readouterr().err
    assert not (home / "host-sessions" / "claude" / f"{SID}.json").exists()


def test_handler_registers_through_the_op(home):
    assert hook._handler({"payload": _payload(home, "SessionStart")}) == {}
    assert (home / "host-sessions" / "claude" / f"{SID}.json").is_file()
