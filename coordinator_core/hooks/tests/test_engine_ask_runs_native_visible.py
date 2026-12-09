"""An engine-ask under backend claude runs as the visible native Workflow run: the hook returns the emitted scriptPath unrewritten, spawns nothing and never calls workflow.fire."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.workflow_fire import op as fire_op

BELT_SCRIPT = (
    "export const meta = {}\n"
    "await agent('p', { label: 'pre-planning:alpha-plug', agentType: 'alpha-plug:scout' })\n"
    "return { ok: true }\n"
)
PLAIN_SCRIPT = "export const meta = {}\nreturn { ok: true }\n"
FIRE_ARGS = {"runToken": "tok-1"}


class _Spawned(AssertionError):
    pass


def _forbid_spawn(monkeypatch):
    def boom(*a, **k):
        raise _Spawned(f"spawned a process: {a!r}")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, boom)
    monkeypatch.setattr(fire_op, "_workflow_fire", boom)


def _evaluate(tmp_path: Path, script_text: str, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    script = tmp_path / "ask-x.workflow.mjs"
    script.write_text(script_text, encoding="utf-8")
    monkeypatch.setattr(mod, "_caller_is_codex", lambda: False)
    _forbid_spawn(monkeypatch)
    payload = {
        "tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"ask": "do it"}},
    }
    args = dict(FIRE_ARGS, repoRoot=str(tmp_path))
    emit = lambda params, root: {"path": str(script), "run_id": "r1", "fire_args": args}  # noqa: E731
    return mod.evaluate(payload, emit=emit), script, args


@pytest.mark.parametrize("script_text", [BELT_SCRIPT, PLAIN_SCRIPT], ids=["with-belt", "without-belt"])
def test_default_engine_ask_returns_the_native_script_path_unrewritten(tmp_path, monkeypatch, script_text):
    env, script, args = _evaluate(tmp_path, script_text, monkeypatch)
    out = env["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    assert out["updatedInput"] == {"scriptPath": str(script), "args": args}
    assert Path(out["updatedInput"]["scriptPath"]).read_text(encoding="utf-8") == script_text
    context = out["additionalContext"].lower()
    assert "workflow.fire" not in context and "headless" not in context


def test_a_non_submission_workflow_call_is_left_alone_without_a_spawn(tmp_path, monkeypatch):
    _forbid_spawn(monkeypatch)
    payload = {
        "tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1",
        "tool_input": {"scriptPath": str(tmp_path / "other.mjs")},
    }
    assert not mod.is_submission(payload)
    result = mod.evaluate(payload)
    assert not result or "updatedInput" not in result.get("hookSpecificOutput", {})
