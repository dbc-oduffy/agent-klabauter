"""Tests for the Codex hook MCP server's degrade path: allow-with-advisory answers and the bounded cause log."""
from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import codex_held_spool as spool

SCRIPT = Path(__file__).resolve().parent.parent / "unimatrix-codex-hook-mcp.py"
BIN = SCRIPT.parent
SESSION = "parent-session"
MESSAGE = "held for the parent"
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


def _stdio_survives(tmp_path, raw: bytes) -> tuple[bool, bytes]:
    """Feed `raw` then a ping to the real server over stdio; (still answering the ping, its stderr tail)."""
    import os
    import subprocess
    import sys
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}
    ping = b'{"jsonrpc":"2.0","id":99,"method":"ping"}\n'
    proc = subprocess.Popen([sys.executable, str(SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env)
    try:
        out, err = proc.communicate(raw + ping, timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    return any(json.loads(line).get("id") == 99 for line in out.splitlines() if line.startswith(b"{")), err[-300:]


@pytest.mark.parametrize("raw", [
    b'{"jsonrpc":"2.0","id":1,"method":"ping","x":"\xff\xfe"}\n',
    b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[1]}\n',
    b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":"x"}\n',
    b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"hook","arguments":"x"}}\n',
], ids=["invalid-utf8", "params-list", "params-string", "arguments-string"])
def test_malformed_message_never_ends_the_server(tmp_path, raw):
    alive, err = _stdio_survives(tmp_path, raw)
    assert alive, err


def test_malformed_tools_call_is_answered_not_dropped(mcp):
    reply = mcp.respond({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "hook", "arguments": "x"}}, None)
    assert json.loads(reply["result"]["content"][0]["text"]) == {}


def test_respond_failure_answers_an_error_and_logs_it(mcp, monkeypatch):
    import io

    def boom(message, engine_root):
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp, "respond", boom)
    out = io.StringIO()
    mcp.serve(io.StringIO('{"jsonrpc":"2.0","id":4,"method":"ping"}\n{"jsonrpc":"2.0","id":5,"method":"ping"}\n'), out, None)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [4, 5] and all("error" in r for r in replies)
    assert [r["cause"] for r in rows(mcp)] == ["exception", "exception"]


def test_unhandled_exit_is_named_in_the_cause_log(mcp, monkeypatch):
    def broken(stdin, stdout, engine_root):
        raise OSError("pipe gone")

    import io
    monkeypatch.setattr(mcp, "serve", broken)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr("sys.stdout", SimpleNamespace(buffer=io.BytesIO()))
    assert mcp.main([]) == 1
    assert [(r["cause"], r["detail"]) for r in rows(mcp)] == [("server-exit", "OSError: pipe gone")]


def test_a_changed_hook_body_is_reloaded_and_a_broken_one_keeps_the_old(mcp, tmp_path, monkeypatch):
    monkeypatch.setattr(mcp, "HERE", tmp_path)
    monkeypatch.setattr(mcp, "_MODULES", {})
    monkeypatch.setattr(mcp, "_STAMPS", {})
    body = tmp_path / "body.py"
    body.write_text("V = 1\n")
    assert mcp._load("_b", "body.py").V == 1
    body.write_text("V = 22\n")
    assert mcp._load("_b", "body.py").V == 22
    body.write_text("V = (\n")
    assert mcp._load("_b", "body.py").V == 22
    body.write_text("V = 333\n")
    assert mcp._load("_b", "body.py").V == 333


# Held-message handoff through the PostToolUse dispatch.
@pytest.fixture
def hook(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("codex_hook_mcp", SCRIPT)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    spool.append(tmp_path, spool.HeldRecord("held", "sender", MESSAGE, thread_id=SESSION, peer="parent-peer"))

    def call(tool, thread=SESSION):
        response = server.respond({
            "id": 1, "method": "tools/call", "params": {
                "name": "hook", "_meta": {"threadId": thread}, "arguments": {
                    "event": {"hook_event_name": "PostToolUse", "session_id": SESSION, "tool_name": tool},
                },
            },
        }, None)
        # serve() settles the claims once the reply is on the wire; this helper stands in for that write.
        server._finish_unsettled("result" in response)
        return json.loads(response["result"]["content"][0]["text"])

    return call, bridge, spool.spool_dir(tmp_path)


@pytest.mark.complete
def test_shell_drains_without_resolving_or_calling_engine(hook, monkeypatch):
    call, bridge, _ = hook

    def unexpected(*_args):
        pytest.fail("shell hook reached the warm-engine path")

    monkeypatch.setattr(bridge, "_engine_root", unexpected)
    monkeypatch.setattr(bridge, "handle", unexpected)
    assert MESSAGE in call("shell")["hookSpecificOutput"]["additionalContext"]
    assert call("shell") == {}


@pytest.mark.complete
@pytest.mark.parametrize("tool", [
    "close_agent", "multi_agent_v1close_agent",
    "mcp__project-rag__project_symbol", "mcp__example_retrieval_repo__project_file",
])
def test_engine_consumers_still_run_after_claim(hook, monkeypatch, tmp_path, tool):
    call, bridge, directory = hook
    monkeypatch.setattr(bridge, "_engine_root", lambda _: tmp_path)

    def handle(root, event, payload, _env):
        assert (root, event, payload["tool_name"]) == (tmp_path, "PostToolUse", tool)
        assert (directory / "held.claimed").exists() and not (directory / "held.hooked").exists()
        return {"hookSpecificOutput": {"additionalContext": "engine context"}}, []

    monkeypatch.setattr(bridge, "handle", handle)
    context = call(tool)["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("engine context\n\n")
    assert MESSAGE in context
    assert (directory / "held.hooked").exists() and not (directory / "held.claimed").exists()


@pytest.mark.complete
def test_subagent_cannot_claim_parents_message(hook):
    call, _, directory = hook
    assert call("shell", thread="child-session") == {}
    assert (directory / "held.json").is_file()
    assert not (directory / "held.hooked").exists()
    assert MESSAGE in call("shell")["hookSpecificOutput"]["additionalContext"]
    assert (directory / "held.hooked").is_file()


@pytest.mark.complete
def test_close_agent_preserves_claim_on_engine_timeout(hook, monkeypatch, tmp_path):
    call, bridge, directory = hook
    release = threading.Event()

    def slow_round_trip(*_args):
        release.wait(1)
        return {"result": {"output": {}}}

    monkeypatch.setattr(bridge, "_engine_root", lambda _: tmp_path)
    monkeypatch.setattr(bridge, "_round_trip", slow_round_trip)
    monkeypatch.setattr(bridge, "DEADLINE_SECS", 0.01)
    try:
        output = call("close_agent")
    finally:
        release.set()
    assert "late-response" in output["systemMessage"]
    assert MESSAGE in output["hookSpecificOutput"]["additionalContext"]
    assert (directory / "held.hooked").is_file()
