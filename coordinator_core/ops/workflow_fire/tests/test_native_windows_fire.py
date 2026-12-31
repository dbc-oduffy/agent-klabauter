"""A Windows (os.name nt) Claude Code EM's ask is handed the native Workflow call, never a headless worker; a Claude worker argv carries no per-command invoke grant."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops import engine_ask_submit
from coordinator_core.ops.workflow_fire import headless_agents

OP = "engine_ask.submit"
FIRE = "coordinator_core.ops.workflow_fire.op._workflow_fire"


@pytest.fixture(autouse=True)
def verified_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "em", {}))


_ORIGIN = str(Path(__file__).resolve().parents[4])


def _submit(tmp_path: Path, **extra) -> dict:
    params = {"ask": "build it", "ask_source": "pm", "session_id": "sess-1", "cwd": str(tmp_path), **extra}
    msg = {"jsonrpc": "2.0", "id": 1, "method": OP, "params": params,
           "_origin_worktree": _ORIGIN}
    return asyncio.run(dispatch_message(msg))["result"]


def test_windows_claude_ask_emits_native_workflow_and_spawns_no_headless_worker(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")

    def evaluate(payload):
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, "Submitted to the engine as run run-abc123. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    fired: list = []
    spawned: list = []
    monkeypatch.setattr(hook, "evaluate", evaluate)
    monkeypatch.setattr(FIRE, lambda p, cwd: fired.append(p) or {"fire_id": "fire-1"})
    monkeypatch.setattr(headless_agents.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(headless_agents, "_run_admitted", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {"CLAUDECODE": "1"})
    monkeypatch.setattr(engine_ask_submit, "_interactive_em_family", lambda *a: ("sess-1", "claude"))
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: "nt")

    reply = _submit(tmp_path, caller="claude-em")

    assert reply["native"] is True
    assert reply["native_call"].startswith("Workflow(")
    assert fired == [] and spawned == []


@pytest.mark.parametrize("os_name", ["nt", "posix"])
def test_claude_worker_argv_inherits_em_permission_mode_with_no_invoke_allowlist(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, os_name: str) -> None:
    seen: list[list[str]] = []

    def run(argv, prompt, **kw):
        seen.append(list(argv))
        raise headless_agents.AgentFailed("stop after argv")

    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "acceptEdits")
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: os_name)
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: sys.executable)
    monkeypatch.setattr(headless_agents, "_run_admitted", run)
    monkeypatch.setattr(headless_agents, "servers_for", lambda grant, out: out / "mcp.json")
    with pytest.raises(headless_agents.AgentFailed):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude")

    argv = seen[0]
    tail = argv[argv.index("--allowedTools") + 1:]
    granted = tail[:next(i for i, t in enumerate(tail) if t.startswith("--"))]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert granted and all(t.startswith("mcp__project-rag__") for t in granted)
    assert not any("coordinator-invoke" in t or "coordinator-doc-new" in t for t in argv)
