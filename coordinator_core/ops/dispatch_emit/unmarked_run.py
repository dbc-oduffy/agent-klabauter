"""Find and settle a staged warp run that stopped between stages with no halt marker.

`find_unmarked` is read-only; `settle_unmarked` writes the markers and belongs in a write leg.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ACTION_RESUME = "resume"
ACTION_SETTLED = "settled"
ACTION_NONE = "none"

UNMARKED_HALT = "unmarked-stage-stop"


def _spent(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_gate import reservation_spent

    try:
        return reservation_spent(root, run_id)
    except (OSError, ValueError):
        return False


def find_unmarked(
    root: Path, sizing_rel: str, *, deadline_ms: float = 300.0, include_bound: bool = True
) -> Optional[tuple[str, bool]]:
    """`(run_id, spent)` of the newest `warp-<stem>-*` run bound to `sizing_rel` that is past `minted`, staged or
    halted by its stage record, and holds no `halted.json`; `spent` is whether its run token is spent. None when the
    newest run past `minted` is marked, landed, bound elsewhere or unreadable. Read-only, no git spawn.

    Candidates are the live run-token records and the live-run index, plus (`include_bound`) the sizing's own runs
    from `halted_run.bound_runs`; never a listing of `state/warp` beyond what `bound_runs` itself does."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import live_run_index, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, _norm, bound_runs
    from coordinator_core.ops.dispatch_emit.requirements_ledger import read_run

    root = Path(root)
    norm = _norm(sizing_rel)
    prefix = f"warp-{Path(norm).stem}-"
    base = root / RECORD_DIR_ROOT
    held = {r["run_id"] for r in run_token.live_records(root)}
    indexed = live_run_index.read(root, deadline_ms)
    if isinstance(indexed, dict):
        held.update(indexed)
    if include_bound:
        held.update(bound_runs(root, norm))
    names = sorted((n for n in held if n.startswith(prefix) and safe_id(n)), reverse=True)
    for name in names:
        rd = base / name
        if (rd / HALTED_FILE).exists():
            return None
        try:
            stage = json.loads((rd / RUN_STAGE_FILE).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # a minted-only shell hides no older run
        except (OSError, ValueError):
            return None
        kind = stage.get("stage") if isinstance(stage, dict) else None
        if kind in (None, "minted"):
            continue
        run = read_run(rd)
        if run is None or run.get("sizing_rel") != norm:
            return None
        if kind not in ("staged", "halted"):
            return None
        return name, _spent(root, name)
    return None


def settle_unmarked(root: Path, sizing_rel: str, session_id: Optional[str]) -> tuple[str, Optional[str]]:
    """`(action, run_id)` after writing the halt an unmarked staged run lacks.

    `resume`: the token is unspent or absent, the halt is written and the run resumes. `settled`: the token is spent,
    the halt is written and the run is closed `superseded-by-refire`; the caller mints and names the new run with
    `halted_run.stamp_refire_successor`. `none`: no such run, or it is live or held by another live session, and
    nothing is written. Writes: call it from a write leg, never a deadline-bound read."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.session.liveness import session_live
    from coordinator_core.warm import live_runs

    found = find_unmarked(root, sizing_rel)
    if found is None:
        return ACTION_NONE, None
    run_id, spent = found
    rd = record_dir(root, run_id)
    if halted_run._read(rd) is not None:
        return ACTION_NONE, None
    owner = (read_run_stage(root, run_id) or {}).get("session_id")
    if isinstance(owner, str) and owner and owner != session_id and session_live(owner):
        return ACTION_NONE, None
    if live_runs.run_is_live(root, run_id):
        return ACTION_NONE, None
    halted_run.mark_halted(rd, sizing_rel, {"halted": UNMARKED_HALT, "sizing_rel": halted_run._norm(sizing_rel)})
    if not spent:
        return ACTION_RESUME, run_id
    halted_run.mark_superseded_by_refire(
        rd,
        prior_engine=halted_run.ran_under_engine(rd),
        engine=hrr.engine_sha(),
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    return ACTION_SETTLED, run_id
