"""A stale verdict pin caused by a live sibling run parks the landing run on that sibling instead of refusing.

`live_sibling_owners` attributes every stale path to a live non-kin run through `co_tenant_owner.owner_of`
and answers None unless all of them have one (a path with no live owner keeps the refusal). `park` writes
the `stage_wait` record that `run_token._wake_stage_waiters` resolves when the sibling ends, which spools the
waiter's refire and so a fresh review pass. In-process reads only: no spawn, no poll.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit import co_tenant_cycle, co_tenant_owner, run_token, stage_wait

VERDICT_PIN_WAIT = "verdict-pin-wait"


def live_sibling_owners(root: Path, run_id: str, paths: Sequence[str]) -> Optional[dict]:
    """`{path: sibling run id}` when every path of `paths` has a live non-kin owner that a wait behind it can
    outlast, else None. None for no paths, a path with no owner, an owner whose wait would close a need cycle
    back to `run_id`, and an owner halted with nothing to resume it (`owner_of` does not drop that one)."""
    root = Path(root)
    if not paths:
        return None
    owners: dict = {}
    for path in paths:
        found = co_tenant_owner.owner_of(root, path, exclude_run_id=run_id, include_waiting=True)
        owner = found["run_id"]
        if not owner or co_tenant_cycle.cycle_through(root, run_id, owner):
            return None
        if co_tenant_owner._launcherless_halted(root, owner):
            return None
        owners[path] = owner
    return owners


def park(root: Path, run_id: str, owners: Mapping[str, str], paths: Sequence[str]) -> Optional[dict]:
    """Park `run_id` behind the distinct runs of `owners` with reason `verdict-pin-wait`; the wait record, or
    None when no record home resolves or an owner ended before the record landed (its wake already ran, so
    the record is cleared and the caller keeps its refusal)."""
    root = Path(root)
    blockers = sorted(set(owners.values()))
    if not blockers:
        return None
    record = run_token._read_rec(root, run_id) or {}
    parked = stage_wait.park(
        root, run_id, blockers, paths,
        session_id=record.get("session_id") or "", sizing_rel=record.get("sizing_rel") or "",
        reason=VERDICT_PIN_WAIT, resume_action="refire",
    )
    if parked is None:
        return None
    if not all(run_token.is_live(root, b) for b in blockers):
        stage_wait.clear(root, run_id)
        return None
    return parked
