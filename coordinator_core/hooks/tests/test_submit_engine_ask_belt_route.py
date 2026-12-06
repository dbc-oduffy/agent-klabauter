"""Belt-bearing engine-ask: a Claude caller keeps the native Workflow run; only a codex caller is rewritten onto a headless-hosted run."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import _belt_headless_route as route_mod
from coordinator_core.hooks import submit_engine_ask as mod

BELT_SCRIPT = f"export const meta = {{}}\nthrow new Error('{route_mod.BELT_GATE_MARKER}; x')\n"
PLAIN_SCRIPT = "export const meta = {}\nreturn { ok: true }\n"


class _Fires:
    def __init__(self, reply=None, exc=None):
        self.calls: list[dict] = []
        self.reply = {"fire_id": "fire-1"} if reply is None else reply
        self.exc = exc

    def __call__(self, params: dict, root: Path) -> dict:
        self.calls.append(params)
        if self.exc:
            raise self.exc
        return self.reply


@pytest.fixture(autouse=True)
def _authority(monkeypatch):
    import coordinator_core.ops.workflow_fire.authority as auth

    monkeypatch.setattr(auth, "require_queue_authority", lambda cwd, sid: object())


def _evaluate(tmp_path: Path, script_text: str, monkeypatch, fires: _Fires, *, codex: bool = True):
    monkeypatch.setattr(mod, "_caller_is_codex", lambda: codex)
    (tmp_path / ".git").mkdir(exist_ok=True)
    script = tmp_path / "ask-x.workflow.mjs"
    script.write_text(script_text, encoding="utf-8")
    original = route_mod.route
    monkeypatch.setattr(
        route_mod, "route",
        lambda *a, **k: original(*a, **{**k, "fire": fires}),
    )
    payload = {
        "tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"ask": "do it"}},
    }
    emit = lambda params, root: {"path": str(script), "run_id": "r1", "fire_args": {"repoRoot": str(tmp_path)}}  # noqa: E731
    return mod.evaluate(payload, emit=emit), script


def _input(env: dict) -> dict:
    return env["hookSpecificOutput"]["updatedInput"]


def test_a_claude_callers_belt_script_stays_native_and_never_fires_headless(tmp_path, monkeypatch):
    fires = _Fires()
    env, script = _evaluate(tmp_path, BELT_SCRIPT, monkeypatch, fires, codex=False)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert fires.calls == []
    assert _input(env) == {"scriptPath": str(script), "args": {"repoRoot": str(tmp_path)}}


def test_a_codex_callers_belt_script_is_fired_headless_once_and_call_rewritten_inert(tmp_path, monkeypatch):
    fires = _Fires()
    env, script = _evaluate(tmp_path, BELT_SCRIPT, monkeypatch, fires)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(fires.calls) == 1
    call = fires.calls[0]
    assert call["script_path"] == str(script) and call["executor"] == "headless" and call["run_id"] == "r1"
    assert call["args"] == {"repoRoot": str(tmp_path)}
    rewritten = Path(_input(env)["scriptPath"])
    assert rewritten != script and rewritten.name == "belt-headless-r1.workflow.mjs"
    assert "routed_headless" in rewritten.read_text(encoding="utf-8") and "args" not in _input(env)
    assert "workflow.fire" in env["hookSpecificOutput"]["additionalContext"]


def test_non_belt_script_keeps_the_native_rewrite(tmp_path, monkeypatch):
    fires = _Fires()
    env, script = _evaluate(tmp_path, PLAIN_SCRIPT, monkeypatch, fires)
    assert fires.calls == []
    assert _input(env) == {"scriptPath": str(script), "args": {"repoRoot": str(tmp_path)}}


@pytest.mark.parametrize("fires", [_Fires(exc=RuntimeError("spawn")), _Fires(reply={"refused": "x"})])
def test_failed_route_falls_back_and_never_denies(tmp_path, monkeypatch, fires):
    env, script = _evaluate(tmp_path, BELT_SCRIPT, monkeypatch, fires)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert _input(env)["scriptPath"] == str(script)


def test_authority_refusal_falls_back(tmp_path, monkeypatch):
    import coordinator_core.ops.workflow_fire.authority as auth

    def refuse(cwd, sid):
        raise ValueError("not an EM")

    monkeypatch.setattr(auth, "require_queue_authority", refuse)
    fires = _Fires()
    env, script = _evaluate(tmp_path, BELT_SCRIPT, monkeypatch, fires)
    assert fires.calls == [] and _input(env)["scriptPath"] == str(script)
