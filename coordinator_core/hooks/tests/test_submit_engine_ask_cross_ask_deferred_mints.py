"""A new raw-ask submission never retires another ask's deferred mint through the submit hook's PreToolUse handler."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import ask_compose, run_token

_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_OWNER = "sess-owner-a"
_CALLER = "sess-caller-b"
_DEAD_PID = 2147483646
_AGED_SECONDS = 9000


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
    config = tmp_path / "claude-config"
    (config / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    # The answer must carry the emit's own script, not the early minted-run receipt a slow box gets.
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "600")
    monkeypatch.setattr(mod, "_DOOR_HOOK_READ_DEADLINE_S", 600.0)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    monkeypatch.setattr(mod, "_is_first_turn", lambda _payload: True)
    return root


def _register(session_id: str, pid: int) -> None:
    sessions = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "sessions"
    (sessions / f"{session_id}.json").write_text(json.dumps({"sessionId": session_id, "pid": pid}), encoding="utf-8")


def _submit(root: Path, session_id: str, ask: str) -> str:
    """Submit one raw ask through the hook's PreToolUse handler; the minted run id it answers. The emitted
    script is never run and its run dir is dropped, leaving the dirless mint a deferred emit leaves."""
    env = mod.evaluate({
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"ask": ask, "source": "relayed"}},
        "session_id": session_id,
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    })
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    run_id = hso["successorRunId"]
    shutil.rmtree(root / "state" / "warp" / run_id, ignore_errors=True)
    return run_id


def _age(root: Path, run_id: str, seconds: float) -> None:
    path = run_token._record_path(root, run_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - seconds
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")


def _live(root: Path) -> set:
    return {r["run_id"] for r in run_token.live_records(root)}


def test_a_live_owner_keeps_its_deferred_mint_when_another_ask_is_submitted(repo) -> None:
    _register(_OWNER, os.getpid())
    _register(_CALLER, os.getpid())
    first = _submit(repo, _OWNER, "add the widget")
    _age(repo, first, _AGED_SECONDS)

    second = _submit(repo, _CALLER, "remove the gadget completely")

    assert _live(repo) == {first, second}
    home = run_token._record_home(repo)
    assert not (home / run_token._DIR / run_token._RETIRED / f"{first}.json").exists()


def test_a_deferred_mint_of_an_exited_owner_survives_another_ask_submission(repo) -> None:
    _register(_OWNER, _DEAD_PID)
    _register(_CALLER, os.getpid())
    first = _submit(repo, _OWNER, "add the widget")
    _age(repo, first, _AGED_SECONDS)
    assert first in _live(repo)

    second = _submit(repo, _CALLER, "remove the gadget completely")

    assert _live(repo) == {first, second}
    home = run_token._record_home(repo)
    assert not (home / run_token._DIR / run_token._RETIRED / f"{first}.json").exists()


_SIZING = "state/sizings/2026-12/2026-12-04-same-ask.yaml"


def _retired_receipt(root: Path, run_id: str) -> dict:
    home = run_token._record_home(root)
    return json.loads((home / run_token._DIR / run_token._RETIRED / f"{run_id}.json").read_text(encoding="utf-8"))


def _mint_dirless(root: Path, run_id: str, sizing_rel: str) -> None:
    run_token.mint(root, run_id, f"scratch/warp/{run_id}.workflow.mjs", session_id=_OWNER, sizing_rel=sizing_rel)
    _age(root, run_id, _AGED_SECONDS)


def test_a_dirless_mint_of_the_same_sizing_retires_naming_the_new_run_and_key(repo) -> None:
    old = "ask-20261204T010101-aaaaa1"
    _mint_dirless(repo, old, _SIZING)

    assert mod._runner_less_run(repo, _SIZING, None, "ask-20261204T020202-bbbbb2") is None

    assert old not in _live(repo)
    cause = _retired_receipt(repo, old)["retired_cause"]
    assert cause["by_run_id"] == "ask-20261204T020202-bbbbb2"
    assert cause["matching_key"] == f"sizing_rel:{run_token.normalize_sizing_rel(repo, _SIZING)}"
    assert cause["path"]


def test_a_dirless_mint_of_another_sizing_is_not_retired_by_the_sizing_supersede(repo) -> None:
    old = "ask-20261204T010101-aaaaa1"
    _mint_dirless(repo, old, "state/sizings/2026-12/2026-12-04-other-ask.yaml")

    assert mod._runner_less_run(repo, _SIZING, None, "ask-20261204T020202-bbbbb2") is None

    assert old in _live(repo)
