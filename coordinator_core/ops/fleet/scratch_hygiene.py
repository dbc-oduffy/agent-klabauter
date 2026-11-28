"""fleet.scratch_hygiene — purge fleet scratch/temp and nag scratch-hold.

The op result carries ``records`` (the contract's JSON objects, ending with the summary record, which the
caller prints one per line), ``contract_exit`` (0/1/2 per the contract) and ``exit_code`` (0, or 2 for
bad input), so a findings report never reads as an in-band failure.

Negative-spec: deletes nothing unless ``apply`` is true; never touches scratch-hold, ``_fleet`` or
another repo's Temp subtree; spawns no process.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from coordinator_core.ipc import register_op
from coordinator_core.ops.fleet.scratch_hygiene_apply import apply_purge
from coordinator_core.ops.fleet.scratch_hygiene_nag import hold_nag, hold_pending_nag
from coordinator_core.ops.fleet.scratch_hygiene_plan import (
    CURSOR_NAME,
    ENTRY_OVER_ALLOWANCE,
    _Context,
    classify_entry,
    ordered_candidate_scan,
    plan_purge,
)
from coordinator_core.ops.fleet.scratch_hygiene_records import contract_exit, summary_record

CADENCES = ("workday_start", "workday_complete", "workweek_start", "workweek_complete", "distill")
_NAG_CADENCES = ("workweek_start", "workweek_complete")


#: One call's walk-probe-delete allowance. The work scales with file count, so the op is
#: bounded by time and resumes on the next call; a background caller passes ``budget_secs``.
DEFAULT_BUDGET_SECS = 0.4

#: The share of a call's budget one entry's walk may spend, so one many-file directory
#: leaves the rest of the budget to the entries behind it.
ENTRY_ALLOWANCE_SHARE = 0.5


def _bad(message: str) -> dict[str, Any]:
    return {"error": message, "records": [], "contract_exit": 2, "exit_code": 2}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def _cursor_path(repo_root: Path) -> Path:
    return repo_root / "scratch" / CURSOR_NAME


def _read_cursor(repo_root: Path) -> tuple[str | None, bool | None]:
    """The last walked entry's path and whether it was a directory (None when unrecorded);
    ``(None, None)`` when the file is missing or unreadable."""
    try:
        data = json.loads(_cursor_path(repo_root).read_text(encoding="utf-8"))
        value, is_dir = data.get("after"), data.get("dir")
    except (OSError, ValueError, AttributeError):
        return None, None
    return (value if isinstance(value, str) and value else None), (is_dir if isinstance(is_dir, bool) else None)


def _write_cursor(repo_root: Path, entry: str, is_dir: bool) -> None:
    """Temp file plus ``os.replace``: a concurrent reader sees an old or a new cursor, never a torn one.
    A missing scratch dir or a failed write leaves the cursor as it was."""
    target = _cursor_path(repo_root)
    tmp = target.with_name(f"{CURSOR_NAME}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({"after": entry, "dir": is_dir}), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _deferred(rec: dict[str, Any]) -> bool:
    """True when the shared budget ran out before the entry was walked. An entry cut by its own
    allowance was walked, so the cursor moves past it."""
    return rec["action"] == "skipped-budget" and rec.get("reason") != ENTRY_OVER_ALLOWANCE


def _walk_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    """``eligible`` = would-delete, ``walked`` = gated before the budget ran out, ``skipped_budget`` = the rest."""
    skipped = sum(_deferred(r) for r in records)
    return {
        "eligible": sum(r["action"] == "would-delete" for r in records),
        "walked": len(records) - skipped,
        "skipped_budget": skipped,
    }


def run_hygiene(params: dict) -> dict[str, Any]:
    """Validate ``params`` and produce the op result; synchronous, in-process, zero spawns."""
    raw_root = params.get("repo_root")
    if not isinstance(raw_root, str) or not raw_root:
        return _bad("repo_root is required")
    repo_root = Path(raw_root)
    if not repo_root.is_dir():
        return _bad(f"repo_root is not an existing directory: {raw_root}")
    cadence = params.get("cadence")
    if cadence not in CADENCES:
        return _bad(f"cadence must be one of {', '.join(CADENCES)}")
    apply = params.get("apply", False)
    nag_only = params.get("nag_only", False)
    if not isinstance(apply, bool) or not isinstance(nag_only, bool):
        return _bad("apply and nag_only must be bools")
    quiescence = _number(params.get("quiescence_hours", 24))
    if quiescence is None:
        return _bad("quiescence_hours must be a non-negative number")
    verify_copy = params.get("verify_copy")
    if verify_copy is not None:
        if not (
            isinstance(verify_copy, dict)
            and isinstance(verify_copy.get("source"), str)
            and isinstance(verify_copy.get("dest"), str)
        ):
            return _bad("verify_copy must be {source, dest} strings")
        verify_copy = {"source": verify_copy["source"], "dest": verify_copy["dest"]}

    budget = _number(params.get("budget_secs", DEFAULT_BUDGET_SECS))
    if budget is None:
        return _bad("budget_secs must be a non-negative number")
    # A call with no explicit budget always gates its first entry, so the cursor moves every call.
    # That entry is exempt from the shared deadline only; its own allowance still cuts it.
    guarantee = "budget_secs" not in params
    allowance = budget * ENTRY_ALLOWANCE_SHARE

    records: list[dict[str, Any]] = []
    applied = False
    walk: dict[str, int] | None = None
    ctx = _Context()
    if not nag_only:
        scan = ordered_candidate_scan(repo_root, *_read_cursor(repo_root))
        candidates = [p for p, _d in scan]
        is_dir = dict(scan)
        ctx.prime(repo_root)
    # invariant: armed after the listing and ctx.prime, so one-time setup never spends an entry's budget.
    deadline = time.monotonic() + budget
    if not nag_only and not apply:
        records = plan_purge(
            repo_root,
            quiescence_hours=quiescence,
            verify_copy=verify_copy,
            deadline=deadline,
            candidates=candidates,
            first_unbounded=guarantee,
            entry_allowance=allowance,
            ctx=ctx,
        )
        walk = _walk_counts(records)
        last = next((c for c, r in zip(reversed(candidates), reversed(records)) if not _deferred(r)), None)
        if last is not None:
            _write_cursor(repo_root, last, is_dir[last])
    elif not nag_only:
        # Gate and delete one entry at a time, so each entry is walked once and a budget
        # that runs out mid-pass has still freed what it gated.
        eligible = deleted = 0
        last_walked: str | None = None
        gated: list[dict[str, Any]] = []
        for i, entry in enumerate(candidates):
            rec = classify_entry(
                entry,
                repo_root=repo_root,
                quiescence_hours=quiescence,
                verify_copy=verify_copy,
                deadline=None if guarantee and i == 0 else deadline,
                entry_allowance=allowance,
                _ctx=ctx,
            )
            gated.append(rec)
            out = apply_purge(repo_root, [rec], recheck=lambda _entry, _rec=rec: _rec)
            records.extend(out)
            if not _deferred(rec):
                last_walked = entry
            if rec["action"] == "would-delete":
                eligible += 1
                deleted += out[0]["action"] == "deleted"
        applied = True
        if last_walked is not None:
            _write_cursor(repo_root, last_walked, is_dir[last_walked])
        walk = _walk_counts(gated)
        walk["deleted"] = deleted
        walk["recheck_kept"] = eligible - deleted
    if nag_only or cadence in _NAG_CADENCES:
        records = records + hold_nag(repo_root) + hold_pending_nag(repo_root)
    records.append(summary_record(records, applied=applied))
    result: dict[str, Any] = {"records": records, "contract_exit": contract_exit(records), "exit_code": 0}
    if walk is not None:
        result["walk"] = walk
    return result


@register_op("fleet.scratch_hygiene")
async def _handler(params: dict, repo_root=None) -> dict:
    """fleet.scratch_hygiene — keyed on the ``repo_root`` param (_OP_KEY_SCOPE="none"), not the caller's tree."""
    return await asyncio.to_thread(run_hygiene, dict(params or {}))
