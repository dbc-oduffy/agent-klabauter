"""workflow.revise reports run_live true while a headless fire hosts the run, whatever its placeholder call did."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.session_hub_path import hub_for_common

RUN = "ask-20261203T000000-abc123"
REL = "state/sizings/2026-12-03-headless-revise.yaml"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
DEAD_PID = 2**22 + 12345
STEER = "PM fidelity steering: keep the photo match on the hosted roster"


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    sessions = config / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{DEAD_PID}.json").write_text(json.dumps({"sessionId": "s1", "pid": DEAD_PID}), encoding="utf-8")
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1)
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: tmp_path / "managed")
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: tmp_path / "legacy" / name)
    return tmp_path


def _mint(root) -> None:
    run_token.mint(root, RUN, SCRIPT, session_id="s1", sizing_rel=REL)
    warp_live.record_submission(
        root, RUN, session_id="s1", transcript_path=None, script_path=SCRIPT, sizing_rel=REL, tool_use_id=None
    )


def _fire(root, *, state="running", pid=None) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    from coordinator_core.ops.workflow_fire.fire import _pid_birth

    use = os.getpid() if pid is None else pid
    (registry / "f1.json").write_text(
        json.dumps({"fire_id": "f1", "run_id": RUN, "state": state, "pid": use, "pid_birth": _pid_birth(use)}),
        encoding="utf-8",
    )


def test_revise_is_live_while_a_headless_fire_runs_with_an_unproven_placeholder_token(root):
    _mint(root)
    _fire(root)
    out = rl._handler({"run_id": RUN, "note": "also cover Windows"}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is True
    assert "unproven" not in json.dumps(out)


def test_revise_is_live_while_a_headless_fire_runs_after_the_token_was_spent(root):
    _mint(root)
    run_token.consume(root, RUN)
    assert not run_token.is_live(root, RUN)
    _fire(root)
    out = rl._handler({"run_id": RUN, "note": "also cover Windows"}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is True


def test_revise_is_not_live_once_the_fire_exited(root):
    _mint(root)
    run_token.consume(root, RUN)
    _fire(root, state="exited", pid=DEAD_PID)
    out = rl._handler({"run_id": RUN, "note": "also cover Windows"}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is False


def test_revise_is_not_live_when_the_fire_driver_died(root):
    _mint(root)
    run_token.consume(root, RUN)
    _fire(root, state="running", pid=DEAD_PID)
    out = rl._handler({"run_id": RUN, "note": "also cover Windows"}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is False


def test_a_halted_run_accepts_a_pm_fidelity_steering_note(root):
    _mint(root)
    halted_run.write_halt_marker(root / RECORD_DIR_ROOT / RUN, halted="refusal", sizing_rel=REL, plan_rel=None)
    out = rl._handler({"run_id": RUN, "note": STEER}, repo_root=root)
    assert "error" not in out and out["ok"] is True
    assert out["run_live"] is False
    recorded = "".join(p.read_text(encoding="utf-8") for p in (root / RECORD_DIR_ROOT / RUN).rglob("*") if p.is_file())
    assert STEER in recorded
