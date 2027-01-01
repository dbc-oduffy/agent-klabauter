"""The Workflow runner's byte cap binds a script the Workflow tool runs, not one a headless fire runs.

Entry points: `engine_ask.submit` (what it tells the hook) and the hook's `evaluate` -> `dispatch.emit` (what the emit enforces).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.session_baton import store
from coordinator_core.ops import baton_pm_turns as PT

SID = "sess-headless-cap"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_TINY_CAP = 2000
FIRE = "coordinator_core.ops.workflow_fire.op._workflow_fire"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    (root / "state" / "sizings").mkdir(parents=True)
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (tmp_path / "hub" / SID).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    assert PT.append_turn("make the exporter streaming", session_id=SID)["ok"]
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return root


def _hook_submit(root: Path, queue_fire: dict | None, emit_fn=None) -> dict:
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME,
                       "args": {"ask": "make the exporter streaming", "source": "pm"}},
        "session_id": SID,
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }
    if queue_fire is not None:
        payload["queue_fire"] = queue_fire
    return hook.evaluate(payload, emit=emit_fn)


@pytest.fixture(autouse=True)
def _emit_runs_to_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hook emits inline and answers a minted-notice once the emit outlives its budget; a cap-scope pin waits for the emit."""
    monkeypatch.setattr(hook, "_DOOR_HOOK_READ_DEADLINE_S", 600.0)
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "600")


def _recording_emit(raised: list):
    """The hook's own emit, recording the exception it raises (the hook answers a minted run's over-cap emit as a notice, not a refusal)."""

    def emit_fn(params: dict, root: Path) -> dict:
        try:
            return hook._default_emit(params, root)
        except BaseException as exc:
            raised.append(exc)
            raise

    return emit_fn


def test_a_headless_submission_emits_a_script_over_the_runner_cap(repo, monkeypatch) -> None:
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _TINY_CAP)
    raised: list = []
    env = _hook_submit(repo, {"backend": "codex", "executor": "headless", "headless_runner": True}, _recording_emit(raised))
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert not raised, raised
    assert len(Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"]).read_bytes()) > _TINY_CAP


@pytest.mark.parametrize(
    "queue_fire",
    [None, {"backend": "claude", "executor": "headless", "headless_runner": False}],
    ids=["workflow-tool", "claude-headless-runner-false"],
)
def test_a_workflow_tool_submission_over_the_runner_cap_is_still_refused(repo, monkeypatch, queue_fire) -> None:
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _TINY_CAP)
    raised: list = []
    _hook_submit(repo, queue_fire, _recording_emit(raised))
    (refused,) = raised
    assert isinstance(refused, (ask_compose.AskComposeRefused, emit.ScriptOverCapError)), refused
    assert f"{_TINY_CAP}-byte cap" in str(refused)


def test_the_flag_does_not_leak_into_a_later_emit(repo, monkeypatch) -> None:
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _TINY_CAP)
    raised: list = []
    _hook_submit(repo, {"headless_runner": True}, _recording_emit(raised))
    assert not raised, raised
    assert emit.runner_byte_cap() == _TINY_CAP


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list:
    payloads: list = []
    script = tmp_path / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")

    def evaluate(payload):
        payloads.append(payload)
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, "Submitted to the engine as run run-abc123. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)
    monkeypatch.setattr(FIRE, lambda p, cwd: {"fire_id": "fire-1"})

    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "em", {}))
    return payloads


def _submit(tmp_path: Path, **extra) -> dict:
    params = {"ask": "build it", "ask_source": "pm", "session_id": "sess-1", "cwd": str(tmp_path), **extra}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "engine_ask.submit", "params": params,
           "_origin_worktree": str(Path(__file__).resolve().parents[4])}
    return asyncio.run(dispatch_message(msg))["result"]


@pytest.mark.parametrize(
    ("env_vars", "extra", "headless_runner"),
    [
        ({}, {"caller": "codex-em"}, True),
        ({"CLAUDECODE": "1"}, {"caller": "claude-em"}, False),
        ({"CLAUDECODE": "1"}, {"caller": "claude-em", "executor": "headless"}, True),
        ({"CLAUDECODE": "1"}, {"caller": "claude-em", "executor": "claude"}, False),
        ({}, {"caller": "codex-em", "fire": False}, False),
    ],
    ids=["codex-default", "claude-native-default", "claude-explicit-headless", "claude-executor", "no-fire"],
)
def test_engine_ask_submit_names_the_runner_to_the_emit(tmp_path, monkeypatch, seen, env_vars, extra, headless_runner) -> None:
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(env_vars))
    family = extra["caller"].removesuffix("-em")
    monkeypatch.setattr(
        "coordinator_core.ops.engine_ask_submit._interactive_em_family",
        lambda repo_root, claimed=None: ("sess-1", family),
    )
    _submit(tmp_path, **extra)
    assert seen and seen[-1]["queue_fire"]["headless_runner"] is headless_runner


def test_the_runner_flag_does_not_turn_a_stored_resume_into_a_recompose() -> None:
    assert "headless_runner" in hook._RESUME_NEUTRAL_PARAMS
