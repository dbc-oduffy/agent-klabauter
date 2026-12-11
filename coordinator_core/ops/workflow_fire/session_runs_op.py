"""coordinator_core.ops.workflow_fire.session_runs_op -- JSON-RPC "workflow.session_runs".

Purpose: list every unfinished Workflow run a session owns, with the ownership proof a handoff
needs. Read-only: it never touches a stopped marker, never removes or resolves a run record,
spawns nothing and sleeps never.

Wire params:
    session_id (str, required) -- validated against the safe-id pattern.

Reply: a list; each run carries ``run_id``, ``status``
(``in_flight`` | ``stalled`` | ``abandoned``), ``resume_call`` (None when none renders),
``sizing_path`` ("unknown" without a receipt), ``pm_turn``, ``emitting_session_id``.

Negative-spec:
  - No horizon cut-off: a run older than the notice's stall horizon is still listed.
  - No transcript is read, so the tail facts (task finished, paused, gone) are unknown: a
    record with no stopped marker is never dropped for them, and a marked record is dropped.
  - A headless fire (``open_runs_for_session``) is listed ``in_flight`` while its fire has not
    exited per the ``fire_status`` source, ``abandoned`` once it has (its run is still open); its
    resume call is the halted-refire call when its run's ``halted.json`` carries one, else None.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.temp_layout import managed_tempdir

_RUN_STATUSES = ("in_flight", "stalled", "abandoned")


def _read_record(path: str) -> "dict | None":
    try:
        from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object

        return bounded_json_object(path)
    except Exception:  # noqa: BLE001 -- an unreadable record is absent
        return None


def _entry(run_id: str, status: str, resume_call: "str | None", script_path: "str | None",
           record_session_id: str) -> dict:
    from coordinator_core.ops.workflow_fire.session_runs import read_run_ownership

    ownership = read_run_ownership(script_path, record_session_id)
    return {
        "run_id": run_id,
        "status": status,
        "resume_call": resume_call or None,
        "sizing_path": ownership["sizing_path"],
        "pm_turn": ownership["pm_turn"],
        "emitting_session_id": ownership["emitting_session_id"],
    }


def _record_runs(session_id: str, now: float) -> list:
    from coordinator_core import launch_records
    from coordinator_core.ops.workflow_fire.session_runs import classify_workflow_run
    from coordinator_core.workflow_watch import stall

    tmpdir = str(managed_tempdir())
    records = [r for r in map(_read_record, launch_records.session_record_paths(tmpdir, session_id)) if r]
    newest: dict = {}
    for record in records:
        run_id = record.get("run_id")
        fired_at = record.get("fired_at")
        if (record.get("pending") or not isinstance(run_id, str)
                or not isinstance(fired_at, (int, float)) or isinstance(fired_at, bool)):
            continue
        if run_id not in newest or fired_at > newest[run_id]["fired_at"]:
            newest[run_id] = record

    runs = []
    for run_id, record in newest.items():
        task_id = record.get("task_id")
        if record.get("session_id") != session_id or not isinstance(task_id, str):
            continue
        try:
            marker_present = os.path.exists(stall.stopped_marker_path(tmpdir, session_id, task_id))
        except ValueError:
            continue
        status = classify_workflow_run(record, records, None, "", now,
                                       marker_present=marker_present, horizon=False)
        if status not in _RUN_STATUSES:
            continue
        script_path = record.get("scriptPath")
        if status == "in_flight":
            resume_call = None
        else:
            resume_call = (stall.halted_refire_call(script_path) if status == "abandoned" else None) \
                or stall.render_resume_call(run_id, script_path, record.get("args"), task_id)
        runs.append(_entry(run_id, status, resume_call, script_path, session_id))
    return runs


def _headless_runs(repo_root: "Path | None", session_id: str, seen: set) -> list:
    if repo_root is None:
        return []
    from coordinator_core.ops.workflow_fire.session_runs import open_runs_for_session
    from coordinator_core.workflow_watch import stall

    runs = []
    for open_run in open_runs_for_session(repo_root, session_id):
        run_id = open_run.get("run_id")
        if not isinstance(run_id, str) or not run_id or run_id in seen or not safe_id(run_id):
            continue
        script_path = str(Path(repo_root) / "scratch" / "warp" / f"{run_id}.workflow.mjs")
        status = "abandoned" if open_run.get("fire_state") == "exited" else "in_flight"
        runs.append(_entry(run_id, status, stall.halted_refire_call(script_path), script_path,
                           session_id))
    return runs


@register_op("workflow.session_runs")
def _workflow_session_runs(params: dict, repo_root: Optional[Path] = None) -> list:
    """JSON-RPC "workflow.session_runs" handler -- see module docstring for the wire contract.

    Raises:
        ValueError -- if ``session_id`` is missing or not a safe id.
    """
    session_id = params.get("session_id")
    if not isinstance(session_id, str) or not session_id or not safe_id(session_id):
        raise ValueError("workflow.session_runs requires param: session_id (safe id)")
    runs = _record_runs(session_id, time.time())
    runs.extend(_headless_runs(repo_root, session_id, {r["run_id"] for r in runs}))
    return runs
