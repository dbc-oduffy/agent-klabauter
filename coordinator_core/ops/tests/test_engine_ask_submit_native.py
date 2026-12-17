"""engine_ask.submit: a Claude EM gets the native Workflow call by default; other hosts and explicit choices still fire headless."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops import engine_ask_submit as op

OP = "engine_ask.submit"
FIRE = "coordinator_core.ops.workflow_fire.op._workflow_fire"


@pytest.fixture(autouse=True)
def verified_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "em", {}))


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict:
    box: dict = {}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(box))
    monkeypatch.setattr(op, "_interactive_em_family", lambda *a: (
        ("sess-1", "claude") if box.get("CLAUDECODE") and not box.get("CODEX_THREAD_ID") else None
    ))
    return box


@pytest.fixture
def fired(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake(p, cwd):
        calls.append(p)
        return {"fire_id": "fire-1"}

    monkeypatch.setattr(FIRE, fake)
    return calls


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = tmp_path / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")

    def evaluate(payload):
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, "Submitted to the engine as run run-abc123. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)


def _submit(tmp_path: Path, **extra) -> dict:
    params = {"ask": "build it", "ask_source": "pm", "session_id": "sess-1", "cwd": str(tmp_path), **extra}
    msg = {"jsonrpc": "2.0", "id": 1, "method": OP, "params": params,
           "_origin_worktree": str(Path(__file__).resolve().parents[3])}
    return asyncio.run(dispatch_message(msg))["result"]


def test_claude_em_default_returns_the_native_call_and_never_fires(tmp_path, env, fired, seen) -> None:
    env["CLAUDECODE"] = "1"
    reply = _submit(tmp_path, caller="claude-em")
    assert reply["native"] is True
    assert reply["native_call"].startswith("Workflow(")
    assert reply["script_path"] in reply["native_call"]
    assert "fire" not in reply and "fire_error" not in reply
    assert fired == []


def test_claude_em_explicit_headless_still_fires_and_names_the_choice(tmp_path, env, fired, seen) -> None:
    env["CLAUDECODE"] = "1"
    reply = _submit(tmp_path, caller="claude-em", executor="headless")
    assert len(fired) == 1
    assert reply["headless_by_choice"]["host"] == "claude"
    assert "native" not in reply


def test_codex_em_fires_headless_and_names_no_native_path(tmp_path, env, fired, seen) -> None:
    env["CODEX_THREAD_ID"] = "sess-1"
    reply = _submit(tmp_path, caller="codex-em")
    assert len(fired) == 1
    assert reply["no_native_path"] == "no_native_path: codex"
    assert "native" not in reply


def test_codex_em_in_a_claude_shell_stays_headless(tmp_path, env, fired, seen) -> None:
    env.update(CLAUDECODE="1", CODEX_THREAD_ID="sess-1")
    reply = _submit(tmp_path, caller="codex-em")
    assert len(fired) == 1
    assert reply["no_native_path"] == "no_native_path: codex"


@pytest.mark.parametrize("os_name", ["nt", "posix"])
def test_belt_gated_ask_on_either_os_is_native_and_spawns_no_claude_p(tmp_path, env, fired, seen, monkeypatch, os_name) -> None:
    import subprocess

    from coordinator_core.ops.workflow_fire import headless_agents

    spawned: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: os_name)
    env["CLAUDECODE"] = "1"
    reply = _submit(tmp_path, caller="claude-em", ask="photo match and roster test", context="research-belt gate")
    assert reply["native"] is True and reply["native_call"].startswith("Workflow(")
    assert fired == [] and spawned == []
    assert "headless_by_choice" not in reply and "no_native_path" not in reply


def test_claude_em_fire_false_mints_without_native_call_or_fire(tmp_path, env, fired, seen) -> None:
    env["CLAUDECODE"] = "1"
    reply = _submit(tmp_path, caller="claude-em", fire=False)
    assert fired == []
    assert "native_call" not in reply
    assert "fire_params" in reply


def _registry(monkeypatch: pytest.MonkeyPatch, records: list) -> None:
    from coordinator_core.ops.workflow_fire import fire

    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: Path("."))
    monkeypatch.setattr(fire, "_list_records", lambda registry: list(records))
    monkeypatch.setattr(fire, "_refresh_record_state", lambda record: record)


@pytest.mark.parametrize("caller,flag,executor", [("claude-em", "CLAUDECODE", None), ("codex-em", "CODEX_THREAD_ID", None),
                                                  ("claude-em", "CLAUDECODE", "headless")])
def test_active_fire_for_the_minted_run_is_named_and_nothing_fires(tmp_path, env, fired, seen, monkeypatch, caller, flag, executor) -> None:
    env[flag] = "sess-1" if flag == "CODEX_THREAD_ID" else "1"
    _registry(monkeypatch, [{"fire_id": "fire-live", "run_id": "run-abc123", "state": "running"}])
    extra = {"executor": executor} if executor else {}
    reply = _submit(tmp_path, caller=caller, **extra)
    assert reply["active_fire_id"] == "fire-live"
    assert "fire_params" not in reply and "native_call" not in reply and "fire" not in reply
    assert fired == []


def test_exited_fire_for_the_run_does_not_block_fire_params(tmp_path, env, fired, seen, monkeypatch) -> None:
    env["CODEX_THREAD_ID"] = "sess-1"
    _registry(monkeypatch, [{"fire_id": "fire-old", "run_id": "run-abc123", "state": "exited"},
                            {"fire_id": "fire-other", "run_id": "run-zzz", "state": "running"}])
    reply = _submit(tmp_path, caller="codex-em")
    assert "active_fire_id" not in reply and "fire_params" in reply
    assert len(fired) == 1


def test_active_fire_is_matched_by_script_and_sha_when_no_run_id_is_minted(tmp_path, env, fired, seen, monkeypatch) -> None:
    import hashlib

    env["CODEX_THREAD_ID"] = "sess-1"
    monkeypatch.setattr(
        hook, "evaluate",
        lambda payload: rewrite_input("PreToolUse", {"scriptPath": str(tmp_path / "run.mjs")}, "emitted") | {
            "hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"scriptPath": str(tmp_path / "run.mjs")}}})
    script = tmp_path / "run.mjs"
    sha = hashlib.sha256(script.read_bytes()).hexdigest()
    _registry(monkeypatch, [{"fire_id": "fire-live", "script_path": str(script), "sha256": sha, "state": "pending"}])
    reply = _submit(tmp_path, caller="codex-em")
    assert reply["active_fire_id"] == "fire-live"
    assert fired == []
