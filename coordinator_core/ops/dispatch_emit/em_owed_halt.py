"""Halt-side hand-off: a `criterion_not_met` / `ledger-check` halt whose every open plan row is `em_run`.

A refire dispatches nothing for such a run (prep derives zero executor rows), so it stops the same way each time;
the halt's `next_action` is instead a terminal exit naming the rows and the recording call.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit.halt_refire import ROUTE_LANDED, exit_next_action

QUALIFYING_HALTS = frozenset({"criterion_not_met", "ledger-check"})
_RECORD_OP = "dispatch.record_halted_run_landed"


def _mutate_call(params: dict) -> str:
    """A `coordinator-invoke plan.tasks.mutate` call, its JSON shell-quoted."""
    return f"coordinator-invoke plan.tasks.mutate {shlex.quote(json.dumps(params, separators=(',', ':')))}"


def _discharge_call(plan_rel: str, row_id: str, reason: object, raw: dict) -> str:
    """The call `plan.tasks.mutate` accepts to close the owed row `row_id` (placeholders in angle brackets)."""
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed
    from coordinator_core.ops.dispatch_emit.memo_rows import _is_memo_send_row, memo_row_slug
    from coordinator_core.ops.dispatch_emit.spine_read import memo_close_route

    if _is_memo_send_row(raw):
        return memo_close_route(row_id, memo_row_slug(raw))
    if reason == "operator":
        return _mutate_call({
            "verb": "resolve", "plan_path": plan_rel, "id": row_id, "disposition": "coded", "disposition_ref": "<sha>",
        })
    call = {"verb": "em-discharge", "plan_path": plan_rel, "id": row_id, "text": "<what you did>"}
    if not row_is_em_performed(raw):
        call = {**call, "commit": "<sha>", "evidence": "<proof>"}
    return _mutate_call(call)


def owed_handover(plan_rel: str, exclusions: list, raw_by_id: dict) -> Optional[dict]:
    """The `em_owed` field for a plan whose only blockers are rows the EM or an operator owes, else None.

    `exclusions` are the spine exclusions of the open rows. Root rows (an owned reason other than
    `withheld_by_owed_dependency`, not flagged `predecessors_unsatisfied`) carry a `discharge` call;
    withheld and unsatisfied rows are listed in `waiting` and carry none. Any other exclusion reason, or no root row, is None."""
    from coordinator_core.ops.dispatch_emit.spine_read import EM_OWNED_REASONS

    rows: list = []
    waiting: list = []
    for e in exclusions:
        reason = e.get("reason")
        row_id = e.get("id")
        if reason not in EM_OWNED_REASONS or not isinstance(row_id, str):
            return None
        if reason == "withheld_by_owed_dependency" or e.get("predecessors_unsatisfied"):
            waiting.append(row_id)
            continue
        raw = raw_by_id.get(row_id)
        rows.append({
            "id": row_id,
            "detail": e.get("detail") or "",
            "discharge": _discharge_call(plan_rel, row_id, reason, raw if isinstance(raw, dict) else {}),
        })
    if not rows:
        return None
    return {"plan": plan_rel, "rows": rows, "waiting": waiting}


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


def _em_owes(row: dict) -> bool:
    """True when a refire dispatches nothing for `row`: `em_run: true`, or an em-performed row that no
    other leg takes (a walk, live-measure or memo-send row keeps the refire; a publication-only row is not a walk)."""
    if row.get("em_run") is True:
        return True
    from coordinator_core.ops.dispatch_emit.em_only_act import publication_sole_act, row_is_em_performed
    from coordinator_core.ops.dispatch_emit.live_leg import classify_live_leg
    from coordinator_core.ops.dispatch_emit.memo_rows import _is_memo_send_row
    from coordinator_core.walk_leg.contract import is_walk_row

    if not row_is_em_performed(row):
        return False
    publication_only = publication_sole_act(row) and row.get("walk") is not True
    return not (
        (not publication_only and (is_walk_row(row) or classify_live_leg(row) is not None)) or _is_memo_send_row(row)
    )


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
        if not rows or not all(_em_owes(r) for r in rows):
            return None
        from coordinator_core.ops.dispatch_emit.em_only_act import publication_command

        def _named(r: dict) -> str:
            text = f"{r['id']}: {r.get('acceptance') or r.get('title') or 'no acceptance recorded'}"
            command = publication_command(r)
            return f"{text} (run `{command}`)" if command else text

        named = "; ".join(_named(r) for r in rows)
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
