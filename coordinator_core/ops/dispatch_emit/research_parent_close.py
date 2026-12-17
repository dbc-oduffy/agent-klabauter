"""A research run that delivered closes its parent ask; a closed or research-closed ask is never wall-timed or woken."""
from __future__ import annotations

import posixpath
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

__all__ = ["ask_closed_by_research", "close_parent_on_research"]

_ENDED_STATUSES = ("closed", "superseded", "landed")
_OPEN_STATUSES = ("halted", "resumed")


def _epoch(value: object) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def ask_closed_by_research(root: Path, run_id: str) -> Optional[str]:
    """A reason string when the ask ``run_id`` is ended, else None. Never raises.

    The marker (closed/superseded/landed) is read first and short-circuits. Otherwise the ask's sizing must
    have a ``closed_research_run`` that finished AFTER the ask started: a later ask on the same sizing (the
    follow-on the research recommended) is never read as ended.
    """
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, pipeline_run
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
        from coordinator_core.ops.warp_run_deliverable import record_sizing_rel

        root = Path(root)
        marker = halted_run._read(record_dir(root, run_id))
        status = marker.get("status") if isinstance(marker, dict) else None
        if status in _ENDED_STATUSES:
            return f"marker: {status}"
        sizing = record_sizing_rel(root, run_id)
        if not sizing:
            return None
        research = pipeline_run.closed_research_run(root, sizing)
        if not research:
            return None
        started = _epoch((read_run_stage(root, run_id) or {}).get("started_at"))
        if started is None:
            return None
        finished = (root / pipeline_run.finished_rel(research)).stat().st_mtime
        return f"research_closed: {research}" if started < finished else None
    except Exception:  # noqa: BLE001
        return None


def _follow_on(root: Path, stem: str) -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    stamps = halted_run._warp_stamps(root / RECORD_DIR_ROOT, f"warp-{stem}-")
    return f"warp-{stem}-{max(stamps)}" if stamps else None


def close_parent_on_research(root: Path, research_run_id: str, sizing_rel: str) -> dict:
    """Close the parent ask(s) of a research run that delivered; ``{}`` unless ``research_finished`` (fail-closed).

    Each parent ``_end_parent_ask`` ends (its open-children guard is the only gate) with no marker, or a
    halted/resumed one, gets a ``closed`` marker (reason ``research_completed: <run>``), or ``superseded``
    naming the newest ``warp-<stem>-*`` follow-on run when one exists. Returns
    ``{"closed": [...], "superseded": {parent: successor}}``. Never raises.
    """
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, pipeline_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halted_run_superseded import _end_parent_ask

        root = Path(root)
        if not pipeline_run.research_finished(root, research_run_id):
            return {}
        stem = posixpath.splitext(posixpath.basename(str(sizing_rel).replace("\\", "/")))[0]
        successor = _follow_on(root, stem)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        reason = f"research_completed: {research_run_id}"
        closed: list = []
        superseded: dict = {}
        for rid in _end_parent_ask(root, research_run_id, sizing_rel):
            try:
                rd = record_dir(root, rid)
                status = (halted_run._read(rd) or {}).get("status")
                if status in _ENDED_STATUSES:
                    continue
                if status is None or (successor and status == halted_run.STATUS_RESUMED):
                    halted_run.write_halt_marker(rd, halted=rid, sizing_rel=sizing_rel, reason=reason, marker_only=True)
                if successor:
                    evidence = {"successor": successor, "research": research_run_id}
                    if halted_run.mark_superseded(rd, halted_run._read(rd) or {}, evidence):
                        superseded[rid] = successor
                elif halted_run.mark_closed(rd, reason, now):
                    closed.append(rid)
            except Exception:  # noqa: BLE001
                continue
        return {"closed": sorted(closed), "superseded": superseded}
    except Exception:  # noqa: BLE001
        return {}
