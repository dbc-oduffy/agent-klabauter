"""Replay of the FIFA EM 3087 / fire 92dae153 shape through the registered `engine_ask.submit` op: a native Codex session with a started registry fire and no harness Workflow launch record."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops.workflow_fire import fire

CODEX_SID = "019e0000-3087-7000-8000-codex3087sid"
RUN_ID = "ask-20261203T235025-7be471"
FIRE_ID = "92dae153"
SUBMIT_OP = "engine_ask.submit"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(
        "coordinator_core.hooks.flag_em_poll_in_flight.session_workflow_run_ids", lambda sid: []
    )
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _write_fire(root: Path, *, state: str = "running", driver_alive: bool = True) -> None:
    registry = fire._registry_dir(str(root))
    record = {
        "fire_id": FIRE_ID,
        "run_id": RUN_ID,
        "state": state,
        "execution_started": True,
        "pid": os.getpid() if driver_alive else 2**22 + 12345,
        "pid_birth": fire._pid_birth(os.getpid()) if driver_alive else None,
        "log_path": str(registry / f"{FIRE_ID}.log"),
        "script_path": str(root / "run.mjs"),
        "reserved_at": 1.0,
    }
    fire._write_record(fire._record_path(registry, FIRE_ID), record)


def _submit(root: Path, **extra) -> dict:
    params = {**extra, "ask": "build it", "ask_source": "pm", "session_id": CODEX_SID, "cwd": str(root), "caller": "codex-em"}
    msg = {"jsonrpc": "2.0", "id": 1, "method": SUBMIT_OP, "params": params,
           "_origin_worktree": str(Path(__file__).resolve().parents[3])}
    return asyncio.run(dispatch_message(msg))["result"]


@pytest.fixture
def submit_env(repo: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(CODEX_SID, "em", {}))
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {"CODEX_THREAD_ID": CODEX_SID})
    script = repo / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")

    def evaluate(payload):
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, f"Submitted to the engine as run {RUN_ID}. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)
    fired: list = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire", lambda p, cwd: fired.append(p) or {"fire_id": "new-fire"}
    )
    return fired


def test_second_submit_while_the_fire_runs_names_it_and_returns_no_fire_params(repo: Path, submit_env: list) -> None:
    _write_fire(repo)
    reply = _submit(repo)
    assert reply["active_fire_id"] == FIRE_ID
    assert "fire_params" not in reply and "native_call" not in reply
    assert submit_env == []


def test_submit_after_the_fire_exited_returns_fire_params_again(repo: Path, submit_env: list) -> None:
    _write_fire(repo, state="exited", driver_alive=False)
    reply = _submit(repo)
    assert "active_fire_id" not in reply
    assert "fire_params" in reply


def test_submit_after_the_driver_died_returns_fire_params_again(repo: Path, submit_env: list) -> None:
    _write_fire(repo, driver_alive=False)
    reply = _submit(repo)
    assert "active_fire_id" not in reply
    assert "fire_params" in reply


def test_mint_only_submit_keeps_fire_params_despite_an_active_fire(repo: Path, submit_env: list) -> None:
    _write_fire(repo)
    reply = _submit(repo, fire=False)
    assert "active_fire_id" not in reply
    assert "fire_params" in reply
