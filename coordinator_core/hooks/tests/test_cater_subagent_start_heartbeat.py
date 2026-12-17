"""cater_subagent_start._advance_run_phase heartbeats run-stage last_activity_at for a stage label with no phase."""

from __future__ import annotations

import json

from coordinator_core.hooks import cater_subagent_start as css
from coordinator_core.ops.dispatch_emit import run_stage_lookup
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

RUN = "warp-2026-12-16-heartbeat-abc123"
OLD = "2020-01-01T00:00:00Z"


def _setup(tmp_path, monkeypatch, stage_label, found=True):
    rec = record_dir(tmp_path, RUN)
    rec.mkdir(parents=True)
    write_run_stage_at(rec, "staged", now=OLD, session_id="sess-a")
    monkeypatch.setattr(
        run_stage_lookup, "resolve", lambda payload: ("wf", {"stage": stage_label}) if found else None
    )
    monkeypatch.setattr(css, "_show_toplevel_no_spawn", lambda cwd: str(tmp_path))
    monkeypatch.setattr(chan, "spawn_transcript_path", lambda payload: None)
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda path: f"read state/warp/{RUN}/ask.md")
    return rec


def _stage(rec):
    return json.loads((rec / "run-stage.json").read_text(encoding="utf-8"))


def test_unlabelled_stage_advances_last_activity_not_phase(tmp_path, monkeypatch):
    rec = _setup(tmp_path, monkeypatch, "implement-wave")
    css._advance_run_phase({}, str(tmp_path))
    data = _stage(rec)
    assert data["last_activity_at"] != OLD
    assert data["stage"] == "staged"


def test_phase_label_still_stamps_phase(tmp_path, monkeypatch):
    rec = _setup(tmp_path, monkeypatch, "plan")
    css._advance_run_phase({}, str(tmp_path))
    data = _stage(rec)
    assert data["phase"] == "plan-author"
    assert data["last_activity_at"] != OLD


def test_unresolved_child_stamps_nothing(tmp_path, monkeypatch):
    rec = _setup(tmp_path, monkeypatch, "implement-wave", found=False)
    css._advance_run_phase({}, str(tmp_path))
    assert _stage(rec)["last_activity_at"] == OLD
