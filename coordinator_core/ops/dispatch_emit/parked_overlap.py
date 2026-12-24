"""Which live runs still hold a parked waiter: its recorded blockers plus every live run overlapping its writes. Read-only.

Sibling modules are imported inside the functions: `blocker_check` and `co_tenant_owner` import `stage_wait`
at module level. Nothing here may take `stage_wait._lock`: a caller holds it.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Collection, Mapping

_LOG = logging.getLogger(__name__)


def held_by(
    root: Path, run_id: str, record: Mapping, *, ended: Collection[str] = (), unread: list | None = None,
) -> list[dict]:
    """Sorted `{kind, ref, state, paths}` rows of the runs and blockers still holding waiter `run_id`; [] when free.

    Recorded blockers are kept while `blocker_check.evaluate` reads them live or pending; one already dropped by a
    wake only while live, and never when its run is halted. Added to them is every live run, outside the waiter's
    chain and no wait cycle with it, whose staged footprint or edit journal overlaps `record["writes"]`.
    `paths` are those overlapping paths, [] when none are known. `ended` and the record's `proceeded_without`
    never hold. An unreadable footprint leaves the recorded blockers only and appends `run_id` to `unread`."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    root = Path(root)
    excluded = {ref for ref in (*ended, *(record.get("proceeded_without") or ())) if isinstance(ref, str)}
    typed = stage_wait.typed_blockers(record)
    typed_refs = {b["ref"] for b in typed}
    dropped = [b for b in stage_wait.recovery_blockers(record) if isinstance(b, dict) and b.get("ref") not in typed_refs]
    excluded |= {b["ref"] for b in dropped if b.get("ref") and _halted(root, b["ref"])}

    rows: dict[str, dict] = {}
    for blockers, keep in ((typed, ("live", "pending")), (dropped, ("live",))):
        for blocker in blockers:
            ref = blocker.get("ref")
            if not ref or ref in excluded:
                continue
            state = _state(root, blocker)
            if state in keep and (ref not in rows or state == "live"):
                rows[ref] = {"kind": blocker.get("kind", "run_end"), "ref": ref, "state": state, "paths": []}

    try:
        for ref, paths in _overlapping(root, run_id, record.get("writes") or (), excluded).items():
            row = rows.setdefault(ref, {"kind": "run_end", "ref": ref, "state": "live", "paths": []})
            row["paths"] = paths
    except Exception:  # noqa: BLE001 -- an unreadable footprint keeps the recorded blockers
        _LOG.warning("parked overlap read failed for %s", run_id, exc_info=True)
        if unread is not None:
            unread.append(run_id)
    return sorted(rows.values(), key=lambda row: (row["kind"], row["ref"]))


def _state(root: Path, blocker: Mapping) -> str:
    from coordinator_core.ops.dispatch_emit import blocker_check

    try:
        return blocker_check.evaluate(root, blocker).state
    except Exception:  # noqa: BLE001 -- an evaluator failure is undecided, never cleared
        return "pending"


def _halted(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except (ValueError, OSError):
        return False
    return bool(marker) and marker.get("status") == halted_run.STATUS_HALTED


def _overlapping(root: Path, run_id: str, writes: Collection[Any], excluded: set) -> dict[str, list[str]]:
    """`{run id: overlapping paths}` of the live runs that hold part of `writes`."""
    from coordinator_core.ops.dispatch_emit import (
        co_tenant_owner, live_run_writes, own_edit_journal, run_lineage, run_token,
    )
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    writes = [w for w in writes if isinstance(w, str) and w]
    if not writes:
        return {}
    footprints = dict(co_tenant_owner._live_footprints(root, run_id))
    footprints.update(co_tenant_owner._resumed_footprints(root, run_id, footprints))
    candidates = {r["run_id"] for r in (*run_token.live_records(root), *run_token.held_records(root))}
    candidates = sorted((candidates | set(footprints)) - excluded - {run_id})
    candidates = [rid for rid in candidates if run_token.is_live(root, rid) or run_token.landing_held(root, rid)]
    kin = run_lineage.chain_kin(root, run_id, candidates)

    found: dict[str, list[str]] = {}
    for rid in candidates:
        if rid in kin:
            continue
        journal = set(own_edit_journal.entries(record_dir(root, rid)))
        held = journal | set(footprints.get(rid) or ())
        paths = live_run_writes.overlaps(writes, {rid: frozenset(held)}).get(rid, [])
        paths = [p for p in paths if not co_tenant_owner._run_withholds_path(root, rid, p)]
        if paths and not _releases(root, run_id, rid, bool(journal)):
            found[rid] = paths
    return found


def _releases(root: Path, waiter: str, rid: str, edited: bool) -> bool:
    """True when the overlapping run `rid` does not hold `waiter`."""
    from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_cycle, co_tenant_owner, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if blocker_check.run_terminal(root, rid):
        return True
    if _halted(root, rid) and co_tenant_owner.holder_liveness(root, rid) == co_tenant_owner.NOT_LIVE:
        return True
    if not edited:
        if (read_run_stage(root, rid) or {}).get("stage") in (None, "minted"):
            return True
        wait = stage_wait.read(root, rid)
        if wait is not None and not wait.get("started"):
            return True
    # trap: a run the `run_end` verdict reads ended would be dropped by the next sweep and re-added here forever.
    if _state(root, {"kind": "run_end", "ref": rid}) not in ("live", "pending"):
        return True
    return co_tenant_cycle.cycle_through(root, waiter, rid) is not None
