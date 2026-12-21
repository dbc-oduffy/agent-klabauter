"""EM legs of a plan that already carry appended evidence or a closing em-discharge, and the per-row brief block naming them."""

from __future__ import annotations

from coordinator_core.timestamps import with_age as _with_age

from pathlib import Path
from typing import Any, Dict, List, Optional

_TEXT_LIMIT = 200


def _is_em_leg(row: dict) -> bool:
    from coordinator_core.ops.dispatch_emit.em_only_act import em_run_acceptance_half, row_is_em_performed

    return row_is_em_performed(row) or em_run_acceptance_half(row) is not None


def _entry(raw: Any, text_key: str) -> Optional[Dict[str, str]]:
    if not isinstance(raw, dict):
        return None
    text = raw.get(text_key)
    at = raw.get("recorded_at")
    return {"recorded_at": str(at) if at is not None else "", "text": text if isinstance(text, str) else ""}


def met_em_legs(plan_text: str, plan_file: Path) -> Dict[str, dict]:
    """`{row id: {recorded_at, text}}` for each EM leg with an evidence-append entry or a closing em-discharge.

    The latest entry wins, and one recorded with `met: false` closes nothing; when an entry and a
    discharge both close, the later `recorded_at` wins. Never raises: a missing or
    unreadable sidecar or spine yields `{}`.
    """
    try:
        from coordinator_core.ops.plan_tasks_mutate import em_discharge_closes, read_em_discharges, read_row_evidence
        from coordinator_core.ops.plan_tasks_render import load_rows

        rows = load_rows(plan_text).rows
        if not rows:
            return {}
        evidence = read_row_evidence(plan_file)
        discharges = read_em_discharges(plan_file)
        met: Dict[str, dict] = {}
        for row in rows:
            rid = row.get("id")
            if not isinstance(rid, str) or not _is_em_leg(row):
                continue
            candidates: List[Dict[str, str]] = []
            entries = evidence.get(rid) if isinstance(evidence, dict) else None
            if isinstance(entries, list) and entries:
                latest = _entry(entries[-1], "text")
                if latest and entries[-1].get("met") is not False:
                    candidates.append(latest)
            discharge = discharges.get(rid) if isinstance(discharges, dict) else None
            if discharge is not None and em_discharge_closes(row, discharge):
                found = _entry(discharge, "evidence")
                if found:
                    candidates.append(found)
            if candidates:
                met[rid] = max(candidates, key=lambda c: c["recorded_at"])
        return met
    except Exception:
        return {}


def _dep_ids(row: dict) -> List[str]:
    deps = row.get("depends_on")
    if not isinstance(deps, list):
        return []
    ids: List[str] = []
    for dep in deps:
        chunk = dep.get("chunk") if isinstance(dep, dict) else dep
        if isinstance(chunk, str) and chunk:
            ids.append(chunk)
    return ids


def em_leg_closure(rows: list, row_id: str) -> List[str]:
    """EM-leg ids in the transitive `depends_on[].chunk` closure of `row_id`, plus `row_id` itself when it is an EM leg, in spine order."""
    by_id = {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
    seen = {row_id}
    stack = [row_id]
    while stack:
        current = by_id.get(stack.pop())
        if current is None:
            continue
        for dep in _dep_ids(current):
            if dep not in seen:
                seen.add(dep)
                stack.append(dep)
    return [rid for rid, row in by_id.items() if rid in seen and _is_em_leg(row)]


def met_leg_block(row_id: str, rows: list, met: Dict[str, dict]) -> Optional[str]:
    """A `## Met EM legs` section naming each met EM leg in the closure of `row_id`; None when there is none."""
    lines = []
    for leg in em_leg_closure(rows, row_id):
        info = met.get(leg)
        if not info:
            continue
        text = " ".join(str(info.get("text", "")).split())[:_TEXT_LIMIT]
        lines.append(
            f"{leg}: MET - evidence recorded {_with_age(info.get('recorded_at', ''))}: {text}. "
            "Discharged; do not return gate-blocker: needs-dependent for it."
        )
    if not lines:
        return None
    return "## Met EM legs\n\n" + "\n".join(lines) + "\n"
