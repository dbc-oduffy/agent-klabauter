"""Halt-side hand-off: a `criterion_not_met` / `ledger-check` halt whose every open plan row is `em_run`.

A refire dispatches nothing for such a run (prep derives zero executor rows), so it stops the same way each time;
the halt's `next_action` is instead a terminal exit naming the rows and the recording call.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit.halt_refire import ROUTE_LANDED, exit_next_action

QUALIFYING_HALTS = frozenset({"criterion_not_met", "ledger-check"})
_RECORD_OP = "dispatch.record_halted_run_landed"


def _open_rows(root: Path, plan_rel: str) -> Optional[list]:
    """The plan's rows whose disposition is open; None when the plan or its task spine is unreadable."""
    try:
        text = (root / plan_rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    from coordinator_core.execute_plan_assemble.row_spans import _row_disposition
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.plan_tasks_render import load_rows

    loaded = load_rows(text)
    if loaded.status is not LocateStatus.LOCATED:
        return None
    return [r for r in loaded.rows if isinstance(r, dict) and isinstance(r.get("id"), str) and _row_disposition(r) == "open"]


_MERGE_ROW_RE = re.compile(r"\bmerge\b(?!\s+conflicts?\b)", re.IGNORECASE)


def _is_merge_row(row: dict) -> bool:
    """True when the row's title, acceptance or body names a merge."""
    return any(isinstance(row.get(k), str) and _MERGE_ROW_RE.search(row[k]) for k in ("title", "acceptance", "body"))


def merge_call(run_id: str) -> str:
    """The exact EM call that opens a merge owned by `run_id`."""
    return f"branch.merge_into_workstream {json.dumps({'stage': True, 'run_id': run_id}, separators=(',', ':'))}"


def hand_off(root: Path, record_dir: Path, halted: object, plan_rel: Optional[str], sizing_rel: Optional[str]) -> Optional[dict]:
    """The exit `next_action` for a qualifying halt whose open rows are all `em_run: true`, else None. Never raises."""
    try:
        if halted not in QUALIFYING_HALTS:
            return None
        if not plan_rel:
            from coordinator_core.ops.dispatch_emit.run_write_set import _json_object, _plan_rel

            plan_rel = _plan_rel(root, _json_object(record_dir / "manifest.json") or {}, sizing_rel)
        if not plan_rel:
            return None
        rows = _open_rows(root, plan_rel)
        if not rows or any(r.get("em_run") is not True for r in rows):
            return None
        named = "; ".join(
            f"{r['id']}: {r.get('acceptance') or r.get('title') or 'no acceptance recorded'}" for r in rows
        )
        run_id = record_dir.name
        merge_ids = [str(r["id"]) for r in rows if _is_merge_row(r)]
        merge_note = (
            f" Merge row(s) {', '.join(merge_ids)}: open the merge with exactly `{merge_call(run_id)}`, never a raw git merge"
            if merge_ids
            else ""
        )
        return exit_next_action(
            reason=(
                f"every outstanding row is EM-run and a refire dispatches none of them: {named}.{merge_note} Perform each and "
                f"record it (plan.tasks.mutate verb em-discharge), then record the run landed"
            ),
            route=ROUTE_LANDED,
            call=f"{_RECORD_OP} {json.dumps({'run_id': run_id, 'sha': '<sha that delivered it>'})}",
        )
    except Exception:  # noqa: BLE001 -- an unreadable plan keeps the refire
        return None
