"""Parity oracle: none (net-new section; covered by tests/test_sizings_and_workflow_runs_sections.py).

Section porter — SizingSummary (envelope key: ``sizings``; served by ``sizings.summary``).

One row per sizing under ``state/sizings/``, flat or in a ``YYYY-MM/`` folder, newest first, read
in-process through the ceremony ``sizing-object`` record query (its content-keyed parse memo and
per-worktree record cache). ``newest`` reads only as many files as it serves. Emits nothing
while the vendored schema pin lacks ``sizing-summary.schema.json``, so emit never fails
validation before the pin is re-vendored. A sizing missing a required field is returned in
the malformed list, which ``sizings.summary`` reports as ``{path, reason}``.
"""

from __future__ import annotations

import re
from contextlib import closing

from pydantic import ValidationError

from coordinator_core.contract.cockpit_schema.entities.sizing_summary import SizingSummary
from coordinator_core.ops.ceremony.records_query import newest_records
from coordinator_core.ops.emit.context import EmitContext
from coordinator_core.ops.emit.validate import _entity_schema_path

ENTITY = "sizing-summary"
_CLOSED_STATUSES = frozenset({"closed", "archived"})
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})-")


def _resolution(status: str, linked_plan: str | None) -> str:
    if linked_plan:
        return "planned"
    if status in _CLOSED_STATUSES:
        return "closed"
    return "unresolved"


def _nonempty_str(v: object) -> str | None:
    return v if isinstance(v, str) and v else None


def _project(path: str, fm: dict) -> dict:
    estimate = fm.get("estimate")
    exit_criterion = fm.get("exit_criterion")
    accepted = exit_criterion.get("accepted") if isinstance(exit_criterion, dict) else None
    status = fm.get("status")
    plan = _nonempty_str(fm.get("plan"))
    m = _DATE_PREFIX.match(path.rsplit("/", 1)[-1])
    return {
        "path": path,
        "intent": fm.get("intent"),
        "route": fm.get("route"),
        "tshirt": estimate.get("tshirt") if isinstance(estimate, dict) else None,
        "status": status,
        "xl_exit": _nonempty_str(fm.get("xl_exit")),
        "created": m.group(1) if m else None,
        "exit_criterion_accepted": bool(accepted),
        "linked_plan": plan,
        "resolution": _resolution(status if isinstance(status, str) else "", plan),
    }


def newest(ctx: EmitContext, limit: int | None) -> tuple[list[dict], list[dict], int]:
    """``(records, malformed, total)``: the newest ``limit`` rows (all when None), the malformed
    sizings met on the way to them, and the sizing files on disk less those malformed ones."""
    if not _entity_schema_path(ENTITY).exists():
        return [], [], 0
    root = ctx.subprocess_root if ctx.subprocess_root is not None else ctx.repo_root
    files, loaded = newest_records("sizing-object", root)

    records: list[dict] = []
    malformed: list[dict] = []
    with closing(loaded):
        for rec in loaded:
            path, fm = rec["path"], rec["frontmatter"]
            row = _project(path, fm)
            try:
                SizingSummary.model_validate(row)
            except ValidationError as exc:
                malformed.append(
                    {
                        "path": path,
                        "reason": f"fails SizingSummary: {exc.error_count()} violation(s)",
                        "frontmatter_keys": sorted(fm.keys()),
                    }
                )
                continue
            records.append(row)
            if limit is not None and len(records) >= limit:
                break
        else:
            return records, malformed, len(records)
    return records, malformed, files - len(malformed)


def collect(ctx: EmitContext) -> tuple[list[dict], list[dict]]:
    return newest(ctx, None)[:2]
