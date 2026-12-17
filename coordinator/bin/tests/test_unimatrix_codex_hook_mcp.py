"""Tests for the Codex hook MCP server's degrade path: allow-with-advisory answers and the bounded cause log."""
from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "unimatrix-codex-hook-mcp.py"
DENY = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                               "permissionDecisionReason": "no"}}


@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("unimatrix_codex_hook_mcp_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.PRETOOL_DEADLINE_SECS = 0.2
    module.OTHER_DEADLINE_SECS = 0.2
    return module


def call(mcp, event_name="PreToolUse"):
    message = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": "hook", "arguments": {"event": {"hook_event_name": event_name, "session_id": "s"}}}}
    reply = mcp.respond(message, None)
    result = reply["result"]
    assert result["isError"] is False
    return json.loads(result["content"][0]["text"])


def rows(mcp):
    path = mcp.cause_log_path()
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_body_blocking_past_deadline_answers_advisory_and_logs_timeout(mcp, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(mcp, "answer", lambda *a: release.wait(5) or {})
    try:
        out = call(mcp)
    finally:
        release.set()
    assert "decision" not in json.dumps(out) and "deny" not in json.dumps(out)
    assert "timeout" in out["systemMessage"]
    assert [r["cause"] for r in rows(mcp)] == ["timeout"]


def test_overrunning_worker_blocks_a_second_body_until_it_finishes(mcp, monkeypatch):
    release = threading.Event()
    started = []

    def slow(*a):
        started.append(1)
        release.wait(5)
        return {}

    monkeypatch.setattr(mcp, "answer", slow)
    try:
        call(mcp)
        mcp._DEGRADED_UNTIL.clear()
        second = call(mcp)
        assert "timeout" in second["systemMessage"]
        assert len(started) == 1
        assert [r["cause"] for r in rows(mcp)] == ["timeout", "timeout"]
    finally:
        release.set()
    mcp._STUCK[0].join(2)
    monkeypatch.setattr(mcp, "answer", lambda *a: {"ok": True})
    assert call(mcp) == {"ok": True}


def test_body_that_raises_answers_advisory_and_logs_exception(mcp, monkeypatch):
    def boom(*a):
        raise RuntimeError("kaput")

    monkeypatch.setattr(mcp, "answer", boom)
    out = call(mcp)
    assert "exception" in out["systemMessage"] and "kaput" in out["systemMessage"]
    assert [r["cause"] for r in rows(mcp)] == ["exception"]


def test_body_raising_system_exit_does_not_kill_the_call(mcp, monkeypatch):
    monkeypatch.setattr(mcp, "answer", lambda *a: (_ for _ in ()).throw(SystemExit(3)))
    out = call(mcp)
    assert "degraded" in out["systemMessage"]
    assert [r["cause"] for r in rows(mcp)] == ["exception"]


def test_unreachable_warm_engine_answers_advisory_and_logs_engine_unreachable(mcp, monkeypatch):
    bridge = mcp._load("_coordinator_external_session", "coordinator-external-session.py")

    def unreachable(*a, **k):
        raise FileNotFoundError("no warm engine endpoint")

    monkeypatch.setattr(bridge, "_engine_root", lambda args: Path("."))
    monkeypatch.setattr(bridge, "handle", unreachable)
    out = call(mcp, "UserPromptSubmit")
    assert "engine-unreachable" in out["systemMessage"]
    assert [r["cause"] for r in rows(mcp)] == ["engine-unreachable"]


def test_guard_degrade_is_advisory_with_the_guards_cause(mcp):
    def record_degrade(host, cause, *args, **kwargs):
        return None

    ns = SimpleNamespace(_record_degrade=record_degrade)

    def guard(host, text, engine_root, pending=None):
        ns._record_degrade(host, "run_error", 0.5, None, detail={"exc_type": "FileNotFoundError"})
        return {}, "degraded"

    ns.guard = guard
    mcp._MODULES["_unimatrix_host_guard"] = ns
    out = call(mcp)
    assert "engine-unreachable" in out["systemMessage"]
    assert [r["cause"] for r in rows(mcp)] == ["engine-unreachable"]


def test_guard_deny_passes_through_unchanged_and_logs_nothing(mcp):
    ns = SimpleNamespace(_record_degrade=lambda *a, **k: None, guard=lambda *a, **k: (DENY, "engine"))
    mcp._MODULES["_unimatrix_host_guard"] = ns
    assert call(mcp) == DENY
    assert rows(mcp) == []


def test_cause_log_stays_bounded_after_many_appends(mcp):
    mcp.CAUSE_LOG_MAX_BYTES = 2000
    for i in range(300):
        mcp.record_cause("timeout", f"append {i}", "PreToolUse", 0.1)
    path = mcp.cause_log_path()
    assert path.stat().st_size < 2000 + 400
    assert path.with_suffix(".jsonl.1").stat().st_size < 2000 + 400
    assert rows(mcp)[-1]["detail"] == "append 299"


def test_cause_log_resolves_from_settings_home(mcp, tmp_path):
    assert mcp.cause_log_path() == tmp_path / "host-hooks" / mcp.CAUSE_LOG_NAME
