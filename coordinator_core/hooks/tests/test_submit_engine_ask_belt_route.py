"""Belt-gated engine-ask: the hook keeps the native scriptPath under every caller backend; no headless route exists."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod

BELT_SCRIPT = "export const meta = {}\nawait agent('p', { label: 'pre-planning:alpha-plug', agentType: 'alpha-plug:scout' })\nreturn { ok: true }\n"
PLAIN_SCRIPT = "export const meta = {}\nreturn { ok: true }\n"


def _evaluate(tmp_path: Path, script_text: str, monkeypatch, codex: bool):
    (tmp_path / ".git").mkdir(exist_ok=True)
    script = tmp_path / "ask-x.workflow.mjs"
    script.write_text(script_text, encoding="utf-8")
    monkeypatch.setattr(mod, "_caller_is_codex", lambda: codex)
    payload = {
        "tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"ask": "do it"}},
    }
    emit = lambda params, root: {"path": str(script), "run_id": "r1", "fire_args": {"repoRoot": str(tmp_path)}}  # noqa: E731
    return mod.evaluate(payload, emit=emit), script


@pytest.mark.parametrize("script_text", [BELT_SCRIPT, PLAIN_SCRIPT])
@pytest.mark.parametrize("codex", [False, True])
def test_every_script_keeps_the_native_rewrite_under_every_backend(tmp_path, monkeypatch, script_text, codex):
    env, script = _evaluate(tmp_path, script_text, monkeypatch, codex)
    out = env["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    assert out["updatedInput"] == {"scriptPath": str(script), "args": {"repoRoot": str(tmp_path)}}
    assert "workflow.fire" not in out["additionalContext"] and "headless" not in out["additionalContext"].lower()


def test_the_headless_belt_route_module_is_gone():
    assert importlib.util.find_spec("coordinator_core.hooks._belt_" + "headless_route") is None
