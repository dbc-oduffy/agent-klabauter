"""workflow.revise on an owner-lost halted run answers script replay (dispatch.resume_paused), not a sizing refire."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl, run_token, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import notify
from coordinator_core.session_hub_path import hub_for_common

RUN = "warp-2026-12-12-owner-lost-revise-7e3a9a-20261212T150000-aaaaaa"
REL = "state/sizings/2026-12-12-7e3a9a.yaml"
RUN_SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
DEAD_PID = 2**22 + 54321


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "owner lost", "estimate": {"tshirt": "S", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "owner lost"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="owner lost")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    sessions = config / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{DEAD_PID}.json").write_text(json.dumps({"sessionId": "s1", "pid": DEAD_PID}), encoding="utf-8")
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1)
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: tmp_path / "managed")
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: tmp_path / "legacy" / name)
    run_token.mint(tmp_path, RUN, RUN_SCRIPT, session_id="s1", sizing_rel=REL)
    run_token.consume(tmp_path, RUN)
    return tmp_path


def _halt(root: Path, kind: str = staged_stall.HALT_STAGED_STALL) -> None:
    halted_run.write_halt_marker(
        record_dir(root, RUN), halted=kind, sizing_rel=REL, reason="staged run idle", marker_only=True,
    )


def _fire(root: Path, **fields: object) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    record = {"fire_id": "7e3a9a1871df43a287e86417b28f08f3", "run_id": RUN, "executor": "headless",
              "pid": DEAD_PID, "state": "exited", "exit_code": None, "outcome": "failed",
              "outcome_basis": notify.DEAD_OWNER_BASIS, "started_at": "2026-12-12T14:00:00Z", **fields}
    (registry / f"{record['fire_id']}.json").write_text(json.dumps(record), encoding="utf-8")


def _revise(root: Path) -> dict:
    out = rl._handler({"run_id": RUN, "note": "carry this into the resumed run"}, repo_root=root)
    assert out["ok"] is True
    return out


def test_a_staged_stall_halt_with_a_dead_owner_replays_the_script(root: Path) -> None:
    _halt(root)
    _fire(root)
    out = _revise(root)
    assert out["run_live"] is False
    assert out["next"]["kind"] == "resume"
    assert "dispatch.resume_paused" in out["next"]["call"] and RUN in out["next"]["call"]
    assert "refire" not in json.dumps(out["next"])
    assert "script replay" in out["note"]


def test_a_running_record_whose_owner_pid_is_gone_replays_the_script(root: Path) -> None:
    _halt(root)
    _fire(root, state="running", outcome=None, outcome_basis=None, exit_code=None)
    out = _revise(root)
    assert out["next"]["kind"] == "resume" and "dispatch.resume_paused" in out["next"]["call"]


def test_the_revision_note_stays_recorded_for_the_resumed_run(root: Path) -> None:
    _halt(root)
    _fire(root)
    _revise(root)
    assert halted_run.unread_revision_ids(record_dir(root, RUN))


def test_a_staged_stall_halt_with_a_live_owner_keeps_the_refire_reply(root: Path) -> None:
    _halt(root)
    _fire(root, state="running", pid=os.getpid(), pid_birth_denied=True, outcome=None, outcome_basis=None)
    out = rl._handler({"run_id": RUN, "note": "steer"}, repo_root=root)
    assert out["ok"] is True
    assert out.get("next", {}).get("kind") != "resume"


def test_a_staged_stall_halt_that_never_fired_keeps_the_refire_reply(root: Path) -> None:
    _halt(root)
    out = _revise(root)
    assert out["next"]["kind"] == "refire"


def test_a_clean_sibling_fire_keeps_the_refire_reply(root: Path) -> None:
    _halt(root)
    _fire(root)
    _fire(root, fire_id="aaaa0000bbbb1111cccc2222dddd3333", state="exited", exit_code=0, outcome="clean",
          outcome_basis="exit 0")
    out = _revise(root)
    assert out["next"]["kind"] == "refire"


def test_a_non_stall_halt_keeps_the_refire_reply(root: Path) -> None:
    _halt(root, kind="review_blocked")
    _fire(root)
    out = _revise(root)
    assert out["next"]["kind"] == "refire"
