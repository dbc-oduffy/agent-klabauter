"""cater_subagent_start._advance_run_phase stamps a stage label's run step, else heartbeats last_activity_at."""

from __future__ import annotations

import json

import pytest

from coordinator_core.hooks import cater_subagent_start as css
from coordinator_core.ops.dispatch_emit import run_stage_lookup
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_phase_at, write_run_stage_at
from coordinator_core.usage import run_locate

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


@pytest.mark.parametrize(
    "label,phase",
    [("work:C1", "executing"), ("verify-tests", "testing"), ("verify", "verifying"), ("commit", "committing")],
)
def test_step_label_stamps_its_step(tmp_path, monkeypatch, label, phase):
    rec = _setup(tmp_path, monkeypatch, label)
    css._advance_run_phase({}, str(tmp_path))
    data = _stage(rec)
    assert data["phase"] == phase
    assert data["last_activity_at"] != OLD
    assert data["stage"] == "staged"


def test_unknown_label_keeps_the_step_it_found(tmp_path, monkeypatch):
    rec = _setup(tmp_path, monkeypatch, "implement-wave")
    stamp_run_phase_at(rec, "verifying", now=OLD)
    css._advance_run_phase({}, str(tmp_path))
    data = _stage(rec)
    assert data["phase"] == "verifying"
    assert data["last_activity_at"] != OLD


def test_unresolved_child_stamps_nothing(tmp_path, monkeypatch):
    rec = _setup(tmp_path, monkeypatch, "implement-wave", found=False)
    css._advance_run_phase({}, str(tmp_path))
    assert _stage(rec)["last_activity_at"] == OLD


def _workflow_run(tmp_path, monkeypatch, sibling_prompt):
    """A Workflow run as it stands at SubagentStart time: the journal names the child, the child has no transcript yet."""
    rec = record_dir(tmp_path, RUN)
    rec.mkdir(parents=True)
    write_run_stage_at(rec, "staged", now=OLD, session_id="sess-a")
    wf = tmp_path / "projects" / "slug" / "sess-a" / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    events = [
        {"type": "launched"},
        {"type": "started", "agentId": "earlier", "label": "work:C1"},
        {"type": "started", "agentId": "child", "label": "verify-tests"},
    ]
    (wf / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    if sibling_prompt is not None:
        record = {"type": "user", "message": {"content": sibling_prompt}}
        (wf / "agent-earlier.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    monkeypatch.setattr(run_locate, "projects_root", lambda: tmp_path / "projects")
    monkeypatch.setattr(css, "_show_toplevel_no_spawn", lambda cwd: str(tmp_path))
    return rec


#: The catering payload the SubagentStart shim sends: no transcript path.
_SHIM_PAYLOAD = {"session_id": "sess-a", "agent_id": "child", "agent_type": "coordinator:test-runner"}


def test_shim_payload_stamps_through_an_earlier_siblings_prompt(tmp_path, monkeypatch):
    rec = _workflow_run(tmp_path, monkeypatch, f"read state/warp/{RUN}/ask.md")
    css._advance_run_phase(dict(_SHIM_PAYLOAD), str(tmp_path))
    data = _stage(rec)
    assert data["phase"] == "testing"
    assert data["last_activity_at"] != OLD


@pytest.mark.parametrize("sibling_prompt", [None, "a prompt that names no run"])
def test_shim_payload_with_no_prompt_naming_a_run_stamps_nothing(tmp_path, monkeypatch, sibling_prompt):
    rec = _workflow_run(tmp_path, monkeypatch, sibling_prompt)
    css._advance_run_phase(dict(_SHIM_PAYLOAD), str(tmp_path))
    assert _stage(rec)["last_activity_at"] == OLD
