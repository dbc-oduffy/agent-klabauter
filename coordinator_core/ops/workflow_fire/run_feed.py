"""Run view: one fire record joined with its run's stage row into the fields a run feed and status line carry.

Lookup failure versus observed failed fire, for `workflow.fire_status` and `workflow.fire_wait`:
an unknown fire_id is a lookup failure (`found: false`, `run_view` None; the invoke CLI exits 1 for
fire_status with a `LOOKUP FAILED` stderr line). A found fire that itself failed is a successful
lookup: `found: true`, `exit_code`/outcome and `run_view.terminal_outcome` "failed" in the payload,
and `FAILED in-band` on stderr naming the same `exit_code`. fire_status exits 0 on it; fire_wait
exits 1 but still emits the terminal JSON.
"""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.workflow_fire.intended_stop import INTENDED_STOP_OUTCOMES
from coordinator_core.ops.workflow_fire.session_runs import fire_outcome

_TERMINAL_STAGES = frozenset({"landed", "halted"})


def _owner_gone(record: dict) -> bool:
    """True only on a positive witness: a recorded driver pid that no longer runs or was reborn as another process."""
    from coordinator_core.ops.workflow_fire import fire

    pid = record.get("notify_owner_pid", record.get("pid"))
    if type(pid) is not int or pid <= 0:
        return False
    if not fire._pid_alive(pid):
        return True
    birth = record.get("notify_owner_birth", record.get("pid_birth"))
    if type(birth) in (int, float):
        current = fire._pid_birth(pid)
        return current is not None and not fire._birth_matches(pid, birth)
    return False


def _action(command: str, params: dict) -> str:
    return f"coordinator-invoke {command} '{json.dumps(params, separators=(',', ':'))}'"


def _next_action(freshness: str, stage: str | None, fire_id: str, run_id: str | None) -> str:
    if freshness == "terminal" and stage == "landed" and run_id:
        return f"git log -1 --format=%H --grep={run_id}"
    if freshness == "live":
        return _action("workflow.fire_wait", {"fire_id": fire_id})
    return _action("workflow.fire_status", {"fire_id": fire_id})


def run_view(repo_root: Path, record: dict) -> dict:
    """Project a fire record and its run's stage row; never raises on a missing or malformed run-stage.json.

    Keys: run_id, fire_id, stage, phase, freshness, observed_at, terminal_outcome, exit_code,
    worker_family, next_action. ``freshness`` is `terminal` once the run landed or halted or the fire
    exited, `stale` only on a positive death witness for the recorded driver, else `live`; a recency
    window never marks a run stale. ``stage`` is None when the run has no readable run-stage.json or its
    row is bound to another fire (or to none): a stage row is joined to the fire by exact ``fire_id`` only.
    """
    from coordinator_core.ops.emit.sections import workflow_runs

    run_id = record.get("run_id") if isinstance(record.get("run_id"), str) and record.get("run_id") else None
    fire_id = record.get("fire_id")
    _, stage_rec = workflow_runs.run_snapshot(Path(repo_root), run_id) if run_id else (None, None)
    stage_rec = stage_rec or {}
    if not fire_id or stage_rec.get("fire_id") != fire_id:
        stage_rec = {}
    stage = stage_rec.get("stage") if isinstance(stage_rec.get("stage"), str) else None
    phase = stage_rec.get("phase") if isinstance(stage_rec.get("phase"), str) else None
    observed = stage_rec.get("last_activity_at")
    exit_code = record.get("exit_code")
    outcome = fire_outcome(record)
    if stage in _TERMINAL_STAGES or record.get("state") == "exited":
        freshness = "terminal"
    elif record.get("state") in ("pending", "running") and _owner_gone(record):
        freshness = "stale"
    else:
        freshness = "live"
    if outcome == "failed" or outcome in INTENDED_STOP_OUTCOMES:
        terminal_outcome = outcome
    elif stage in _TERMINAL_STAGES:
        terminal_outcome = stage
    else:
        terminal_outcome = outcome
    family = record.get("backend", record.get("family"))
    return {
        "run_id": run_id,
        "fire_id": fire_id,
        "stage": stage,
        "phase": phase,
        "freshness": freshness,
        "observed_at": observed if isinstance(observed, str) else None,
        "terminal_outcome": terminal_outcome,
        "exit_code": exit_code if type(exit_code) is int else None,
        "worker_family": family if isinstance(family, str) else None,
        "next_action": _next_action(freshness, stage, fire_id, run_id),
    }
