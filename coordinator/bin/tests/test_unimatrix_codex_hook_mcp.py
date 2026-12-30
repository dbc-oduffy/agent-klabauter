"""Tests for the Codex hook MCP server's degrade path: allow-with-advisory answers and the bounded cause log."""
from __future__ import annotations

import importlib.util
import json
import threading
import time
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


def call(mcp, event_name="PreToolUse", **event):
    message = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": "hook", "arguments": {"event": {"hook_event_name": event_name, "session_id": "s", **event}}}}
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

    def guard(host, text, engine_root):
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


def test_a_body_with_no_answer_refuses_an_irreversible_command_only(mcp, monkeypatch):
    def boom(*a):
        raise RuntimeError("kaput")

    release = threading.Event()
    for body in (boom, lambda *a: None, lambda *a: release.wait(5) or {}, boom):  # the last call meets the stuck third
        monkeypatch.setattr(mcp, "answer", body)
        mcp._DEGRADED_UNTIL.clear()
        out = call(mcp, tool_name="Bash", tool_input={"command": "git stash drop"})
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", out
        assert "degraded" in call(mcp, tool_name="Bash", tool_input={"command": "git status"})["systemMessage"]
    release.set()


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


@pytest.mark.deliberate_wall_clock(reason="holds one guard step past the host guard's default wall, a wait CPU time cannot see")
def test_a_guard_timeout_names_the_running_step_in_both_logs(mcp, monkeypatch, tmp_path):
    from coordinator_core.bash_guards import block_perforce_submit
    from coordinator_core.host_hooks import shim

    release = threading.Event()
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(block_perforce_submit, "check_mcp", lambda payload: release.wait(30) and None)
    mcp.PRETOOL_DEADLINE_SECS = 7.0
    event = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": str(tmp_path),
             "tool_name": "mcp__example_game_repo__source_control_status", "tool_input": {}}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "hook", "arguments": {"event": event}}}
    before = set(threading.enumerate())
    try:
        reply = mcp.respond(message, str(SCRIPT.parents[2]))
    finally:
        release.set()
        for worker in set(threading.enumerate()) - before:
            worker.join(5)

    step = "backstop:block-perforce-submit"
    assert step in json.loads(reply["result"]["content"][0]["text"])["systemMessage"]
    (cause_row,) = rows(mcp)
    assert cause_row["cause"] == "timeout" and f"running={step} running_ms=" in cause_row["detail"]
    log = tmp_path / "host-hooks" / "host-guard-degrades.jsonl"
    (guard_row,) = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert guard_row["running"] == step and guard_row["running_ms"] > 0
    assert guard_row["budget_secs"] == 0.5
    assert {"adapt", "dial"} <= {name for name, _ms in guard_row["steps"]}


def test_timeout_text_leads_with_the_running_step_and_other_causes_are_unchanged(mcp):
    detail = {"phase": "run", "running": "nag", "running_ms": 9.0,
              "steps": [["a", 1.0], ["b", 4.0], ["c", 3.0], ["d", 2.0]]}
    assert mcp._guard_text("timeout", detail) == "guard timeout running=nag running_ms=9.0 slowest=b:4.0,c:3.0,d:2.0"
    assert mcp._guard_text("timeout", {"phase": "import"}) == "guard timeout {'phase': 'import'}"
    assert mcp._guard_text("run_error", {"exc_type": "X"}) == "guard run_error {'exc_type': 'X'}"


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


def test_an_install_that_changes_engine_modules_reaches_a_running_server(tmp_path):
    import os
    import subprocess
    import sys

    here, pkg = tmp_path / "bin", tmp_path / "engine" / "coordinator_core" / "host_hooks"
    here.mkdir()
    pkg.mkdir(parents=True)
    for init in (pkg / "__init__.py", pkg.parent / "__init__.py"):
        init.write_text("", encoding="utf-8")
    (here / SCRIPT.name).write_bytes(SCRIPT.read_bytes())
    (here / "unimatrix-host-guard.py").write_text(
        "import sys\n"
        "def _load_shim(root):\n"
        "    sys.path[:0] = [] if root in sys.path else [root]\n"
        "    from coordinator_core.host_hooks import shim\n"
        "    return shim\n"
        "def _record_degrade(*a, **k): pass\n"
        "def guard(host, text, root):\n"
        "    return {'systemMessage': _load_shim(root).helper()}, 'engine'\n",
        encoding="utf-8",
    )
    # The changed module is not the shim itself: any loaded engine file must count.
    (pkg / "shim.py").write_text(
        "from coordinator_core.host_hooks import part\ndef helper(): return part.TEXT\n", encoding="utf-8")
    (pkg / "part.py").write_text("TEXT = 'old engine'\n", encoding="utf-8")
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")}
    proc = subprocess.Popen([sys.executable, str(here / SCRIPT.name), "--engine-root", str(tmp_path / "engine")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)

    def ask(number):
        message = {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {
            "name": "hook", "arguments": {"event": {"hook_event_name": "PreToolUse", "tool_name": "mcp__x__y"}}}}
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        return proc.stdout.readline()

    try:
        assert "old engine" in ask(1)
        (pkg / "part.py").write_text("TEXT = 'the new engine'\n", encoding="utf-8")
        ask(2)
        assert "the new engine" in ask(3)
    finally:
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()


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
    monkeypatch.setattr(bridge, "request_title_refresh", lambda *a, **k: None)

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
    "close_agent", "multi_agent_v1close_agent", "apply_patch",
    "mcp__project-rag__project_symbol", "mcp__project_rag__project_file",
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


# Mid-turn title refresh asked for by PostToolUse.
@pytest.fixture
def titled(mcp, tmp_path, monkeypatch):
    bridge = mcp._load("_coordinator_external_session", "coordinator-external-session.py")
    sent, clock = [], [1000.0]
    reply = {"result": {"accepted": True}}

    def round_trip(root, request):
        sent.append((root, request))
        return reply

    monkeypatch.setattr(bridge, "_engine_root", lambda _: tmp_path)
    monkeypatch.setattr(bridge, "_round_trip", round_trip)
    monkeypatch.setattr(bridge, "_clock", lambda: clock[0])

    def post(thread=SESSION, tool="shell"):
        out = mcp.respond({"id": 1, "method": "tools/call", "params": {
            "name": "hook", "_meta": {"threadId": thread}, "arguments": {"event": {
                "hook_event_name": "PostToolUse", "session_id": SESSION, "tool_name": tool,
                "cwd": str(tmp_path), "transcript_path": "rollout.jsonl"}}}}, None)
        return json.loads(out["result"]["content"][0]["text"])

    def settle():
        for sender in list(bridge._REFRESH_OUTSTANDING):
            sender.join(5)

    return SimpleNamespace(bridge=bridge, sent=sent, clock=clock, reply=reply, post=post, settle=settle)


def test_shell_call_sends_one_refresh_request(mcp, titled, tmp_path):
    assert titled.post() == {}
    titled.settle()
    [(root, request)] = titled.sent
    assert root == tmp_path and request["method"] == "codex_status.refresh"
    assert request["params"] == {"event": "PostToolUse", "session_id": SESSION, "cwd": str(tmp_path),
                                 "transcript_path": "rollout.jsonl"}
    assert request["_origin_worktree"] == str(tmp_path)
    assert rows(mcp) == []


def test_refresh_is_throttled_to_one_per_thread_per_interval(titled):
    def post(at, thread=SESSION):
        titled.clock[0] = at
        titled.post(thread)
        titled.settle()
        return len(titled.sent)

    assert post(1000.0) == 1
    assert post(1029.9) == 1
    assert post(1029.9, "child-session") == 2
    assert post(1030.0) == 3


def test_throttle_table_is_capped_and_evicts_the_oldest_thread(titled, monkeypatch):
    monkeypatch.setattr(titled.bridge, "_REFRESH_MAX_THREADS", 2)
    for thread in ("thread-a", "thread-b", "thread-c", "thread-a"):
        titled.post(thread)
        titled.settle()
    assert len(titled.sent) == 4
    assert list(titled.bridge._REFRESH_SENT) == [(SESSION, "thread-c"), (SESSION, "thread-a")]


@pytest.mark.deliberate_wall_clock(reason="the engine is silent; the answer must not wait for it")
def test_answer_never_waits_on_a_silent_engine_and_one_request_stays_outstanding(mcp, titled, monkeypatch):
    import subprocess
    release, calls = threading.Event(), []

    def silent(*_args):
        calls.append(1)
        release.wait(10)
        return {"result": {"accepted": True}}

    def spawned(*_args, **_kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess, "Popen", spawned)
    monkeypatch.setattr(titled.bridge, "_round_trip", silent)
    monkeypatch.setattr(titled.bridge, "DEADLINE_SECS", 0.05)
    try:
        started = time.monotonic()
        assert titled.post() == {}
        assert time.monotonic() - started < 2.0
        deadline = time.monotonic() + 5
        while not rows(mcp) and time.monotonic() < deadline:
            time.sleep(0.01)
        titled.clock[0] += 60
        assert titled.post() == {}
        assert len(calls) == 1
        assert not mcp._STUCK
    finally:
        release.set()
    titled.settle()
    assert [(r["cause"], r["event"]) for r in rows(mcp)] == [("timeout", "PostToolUse")]
    titled.post()
    titled.settle()
    assert len(calls) == 2


@pytest.mark.parametrize("reply", [{"error": {"code": -32602, "message": "unsupported refresh event"}},
                                   {"result": {"accepted": False}}])
def test_refused_refresh_leaves_one_row_and_waits_out_the_interval(mcp, titled, reply):
    titled.reply.clear()
    titled.reply.update(reply)
    assert titled.post() == {}
    titled.settle()
    titled.clock[0] += 29
    assert titled.post() == {}
    titled.settle()
    assert len(titled.sent) == 1
    assert [(r["cause"], r["event"]) for r in rows(mcp)] == [("exception", "PostToolUse")]

@pytest.mark.parametrize("target", ["_round_trip", "request_title_refresh"])
def test_a_raising_refresh_never_changes_the_answer(mcp, titled, monkeypatch, target):
    def boom(*_args, **_kwargs):
        raise RuntimeError("refresh broke")

    monkeypatch.setattr(titled.bridge, target, boom)
    assert titled.post() == {}
    titled.settle()
    assert [r["event"] for r in rows(mcp)] == (["PostToolUse"] if target == "_round_trip" else [])


def test_pretool_degraded_deny_survives_mcp_advisory(mcp):
    ns = SimpleNamespace(_record_degrade=lambda *a, **k: None, guard=lambda *a, **k: (DENY, "degraded"))
    mcp._MODULES["_unimatrix_host_guard"] = ns
    assert call(mcp) == DENY
    assert len(rows(mcp)) == 1


def test_body_exception_and_held_worker_use_the_same_pretool_fallback(mcp, monkeypatch):
    event = {"hook_event_name": "PreToolUse", "tool_name": "exec_command", "tool_input": {"cmd": "git stash drop"}}
    monkeypatch.setattr(mcp, "answer", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    for stuck in (False, True):
        if stuck:
            mcp._STUCK[:] = [SimpleNamespace(is_alive=lambda: True)]
        out = mcp.answer_bounded(event, None, str(BIN.parents[1]))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert len(rows(mcp)) == 2
