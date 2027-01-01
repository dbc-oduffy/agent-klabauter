"""A raw ask whose first submission minted a run that never launched (a sibling PreToolUse hook denied the
Workflow call) is resubmitted: `hooks.submit_engine_ask.evaluate` answers with that run, not a second one.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import ask_compose, minted_run, run_token

_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_ASK = "add the widget"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return root


@pytest.fixture
def held_emit(repo: Path, monkeypatch: pytest.MonkeyPatch):
    """The first emit of the test stays in flight, past the hook budget, until teardown."""
    release = threading.Event()
    calls: list[int] = []

    compose = ask_compose.compose_ask_script

    def _held(*args: object, **kwargs: object) -> object:
        # trap: an earlier test's released emit thread composes through this patch too, for its own repo.
        if any(str(value).endswith(str(repo)) for value in (*args, *kwargs.values())):
            calls.append(1)
            if len(calls) == 1:
                release.wait(30)
        return compose(*args, **kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", _held)
    yield
    release.set()


def _payload(root: Path, ask: str = _ASK, session: str = "sess-deny-a") -> dict:
    return {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"ask": ask, "source": "relayed"}},
        "session_id": session,
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }


def _run_id(envelope: dict) -> str:
    hso = envelope["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", envelope
    return re.search(r"(?:run|emitted) (ask-\w+-\w+)", hso["permissionDecisionReason"]).group(1)


def _minted(root: Path) -> set[str]:
    return {r["run_id"] for r in run_token.held_records(root)}


def test_resubmitted_ask_reuses_the_unlaunched_minted_run(repo: Path, held_emit: None) -> None:
    first = _run_id(mod.evaluate(_payload(repo)))
    assert _minted(repo) == {first}

    second = _run_id(mod.evaluate(_payload(repo)))

    assert second == first
    assert _minted(repo) == {first}


def test_a_different_ask_mints_a_fresh_run(repo: Path) -> None:
    first = _run_id(mod.evaluate(_payload(repo)))

    other = _run_id(mod.evaluate(_payload(repo, ask="remove the widget")))

    assert other != first
    assert _minted(repo) == {first, other}


def test_a_different_session_mints_a_fresh_run(repo: Path, held_emit: None) -> None:
    first = _run_id(mod.evaluate(_payload(repo)))

    other = _run_id(mod.evaluate(_payload(repo, session="sess-deny-b")))

    assert other != first
    assert _minted(repo) == {first, other}


def test_an_emitting_run_older_than_the_reuse_window_is_not_held(
    repo: Path, held_emit: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _run_id(mod.evaluate(_payload(repo)))
    assert mod._emitting_holder(repo, _ASK, None, "sess-deny-a") == first
    monkeypatch.setattr(mod, "_EMITTING_REUSE_SECS", 0.0)

    assert mod._emitting_holder(repo, _ASK, None, "sess-deny-a") is None


def test_a_dead_emit_mints_a_fresh_run(repo: Path, held_emit: None, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _run_id(mod.evaluate(_payload(repo)))
    monkeypatch.setattr(minted_run, "emit_live", lambda root, run_id: False)

    other = _run_id(mod.evaluate(_payload(repo)))

    assert other != first
