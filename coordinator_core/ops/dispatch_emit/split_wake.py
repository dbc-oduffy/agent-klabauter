"""
coordinator_core.ops.dispatch_emit.split_wake -- the wake line naming a split halt's unfired children.

Purpose: a run that exits on a split gate reserved child runs; the completion wake names them and the
one call that fires them. The children are read from the split's parent record and each child's status
file at call time, never from the halt (which cannot know which are still unfired).

Negative-spec:
  - Never raises: any unreadable input yields None, never a fabricated child list.
  - Reads status files directly; never calls ``run_close.release_view`` (it spawns git for a running child).
  - Fires nothing and writes nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit import run_close

FIRE_CALL = "coordinator-invoke dispatch.fire_next_sibling"


def _split_in(source: Any) -> Optional[Mapping]:
    split = source.get("split") if isinstance(source, Mapping) else None
    return split if isinstance(split, Mapping) and split.get("parent_id") else None


def _halt_split(record: Mapping) -> Optional[Mapping]:
    """The split halt a record carries: ``split`` beside ``fire`` in the result, its ``halted_by`` or the landing."""
    for key in ("result", "landing"):
        top = record.get(key)
        if not isinstance(top, Mapping):
            continue
        for source in (top, top.get("halted_by")):
            split = _split_in(source)
            if split is not None and isinstance(source, Mapping) and "fire" in source:
                return split
    return None


def _resume_split(repo_root: Path, record: Mapping) -> Optional[Mapping]:
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return None
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_resume_record import RESUME_FILE, bounded_json_object

    resume = bounded_json_object(record_dir(repo_root, run_id) / RESUME_FILE)
    verdict = resume.get("gate_verdict") if resume else None
    halt = verdict.get("halt") if isinstance(verdict, Mapping) else None
    return _split_in(halt)


def split_wake_line(repo_root: Path, record: Mapping) -> Optional[str]:
    """One wake line naming each unfired reserved child of the record's split halt and the call that fires them.

    None when the record has no split halt, the parent record is unreadable, or no child is ready/after.
    """
    try:
        base = Path(repo_root)
        split = _halt_split(record) or _resume_split(base, record)
        parent_id = split.get("parent_id") if split else None
        if not isinstance(parent_id, str) or not safe_id(parent_id):
            return None
        data = run_close._read_json(base / contract.parent_record_rel(parent_id))
        if data is None:
            return None
        parent = contract.ParentRecord.from_json(data)
        unfired = []
        for run in parent.runs:
            if not safe_id(run.run_id):
                continue
            status = (run_close._read_json(base / contract.status_rel(run.run_id)) or {}).get("status")
            if status in (contract.STATUS_READY, contract.STATUS_AFTER):
                unfired.append(f"{run.run_id} ({run.label}, {status})")
        if not unfired:
            return None
        return (
            f"Split {parent.parent_id}: reserved children unfired: {', '.join(unfired)}; fire them with "
            f"{FIRE_CALL} '{{\"parent_id\":\"{parent.parent_id}\"}}' (one per call; re-call until none)"
        )
    except Exception:  # noqa: BLE001 - the wake still delivers without the line
        return None
