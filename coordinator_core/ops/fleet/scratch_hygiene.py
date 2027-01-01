"""fleet.scratch_hygiene — purge fleet scratch/temp and nag scratch-hold.

The op result carries ``records`` (the contract's JSON objects, ending with the summary record, which the
caller prints one per line), ``contract_exit`` (0/1/2 per the contract) and ``exit_code`` (0, or 2 for
bad input), so a findings report never reads as an in-band failure.

An apply run records each deletion through ``DeletionJournal`` before it starts; ``trigger`` names
what started the run, and the result also carries ``named_inputs``, ``tracked_deleted`` and
``log_unwritable``.

Negative-spec: deletes nothing unless ``apply`` is true; never touches scratch-hold, ``_fleet`` or
another repo's Temp subtree. Processes spawned: git reads for a
repository inside an old entry, and one ``git grep`` on an apply run that deletes something under ``scratch/`` or ``state/scratch/``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from coordinator_core.ipc import register_op
from coordinator_core.ops.deletion_journal import DeletionJournal, current_trigger
from coordinator_core.ops.fleet.scratch_hygiene_apply import apply_purge
from coordinator_core.ops.fleet.scratch_hygiene_nag import hold_nag, hold_pending_nag
from coordinator_core.ops.fleet.scratch_hygiene_plan import (
    CURSOR_NAME,
    ENTRY_OVER_ALLOWANCE,
    _Context,
    classify_entry,
    ordered_candidate_scan,
)
from coordinator_core.ops.fleet.scratch_hygiene_records import contract_exit, summary_record
from coordinator_core.ops.records_off_switch import hold_reason

CADENCES = ("workday_start", "workday_complete", "workweek_start", "workweek_complete", "distill")
_NAG_CADENCES = ("workweek_start", "workweek_complete")


#: One call's walk-probe-delete allowance. The work scales with file count, so the op is
#: bounded by time and resumes on the next call; a background caller passes ``budget_secs``.
DEFAULT_BUDGET_SECS = 0.4

#: The share of a call's budget one entry's walk may spend, so one many-file directory
#: leaves the rest of the budget to the entries behind it.
ENTRY_ALLOWANCE_SHARE = 0.5


#: An over-allowance entry is resumed once per call, exempt from the shared deadline, with its own
#: allowance doubled per earlier cut up to this many seconds, so a walk longer than one call's
#: budget still completes within a bounded number of calls.
RETRY_ALLOWANCE_CAP_SECS = 60.0

#: Most over-allowance entries the cursor file remembers; the oldest cut are dropped first.
MAX_RETRY = 256

LOOKUP_CHARGE_SECS = 0.15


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


def _read_retry(repo_root: Path) -> dict[str, int]:
    """The over-allowance entries awaiting a resume, path to cut count, oldest cut first; ``{}`` when unrecorded."""
    try:
        raw = json.loads(_cursor_path(repo_root).read_text(encoding="utf-8")).get("retry")
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0}


def _write_cursor(repo_root: Path, entry: str | None, is_dir: bool | None, retry: dict[str, int]) -> None:
    """Temp file plus ``os.replace``: a concurrent reader sees an old or a new cursor, never a torn one.
    A missing scratch dir or a failed write leaves the cursor as it was."""
    target = _cursor_path(repo_root)
    tmp = target.with_name(f"{CURSOR_NAME}.{os.getpid()}.tmp")
    state: dict[str, Any] = {"retry": dict(list(retry.items())[-MAX_RETRY:])}
    if entry is not None:
        state["after"] = entry
        if is_dir is not None:
            state["dir"] = is_dir
    try:
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _deferred(rec: dict[str, Any]) -> bool:
    """True when the shared budget ran out before the entry was walked. An entry cut by its own
    allowance was walked, so the cursor moves past it and the entry is queued for a resume."""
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
    """Validate ``params`` and produce the op result; synchronous and in-process."""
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
    reason = hold_reason(repo_root) if apply else ""
    if reason:
        held = summary_record([], applied=False)
        return {"records": [held], "contract_exit": contract_exit([held]), "exit_code": 0, "held": reason}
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

    trigger = params.get("trigger")
    if trigger is not None and not (isinstance(trigger, str) and trigger):
        return _bad("trigger must be a non-empty string")
    budget = _number(params.get("budget_secs", DEFAULT_BUDGET_SECS))
    if budget is None:
        return _bad("budget_secs must be a non-negative number")
    # Every call, budget_secs given or not, gates its first entry, so the cursor moves every call.
    # That entry is exempt from the shared deadline only; its own allowance still cuts it.
    allowance = budget * ENTRY_ALLOWANCE_SHARE

    records: list[dict[str, Any]] = []
    applied = False
    walk: dict[str, int] | None = None
    ctx = _Context()
    journal: DeletionJournal | None = None
    if apply and not nag_only:
        journal = DeletionJournal(
            repo_root,
            "scratch_hygiene",
            trigger=trigger or current_trigger() or f"unlabelled:cadence={cadence}",
            roots=("scratch", "state/scratch"),
        )
    if not nag_only:
        after, after_dir = _read_cursor(repo_root)
        scan = ordered_candidate_scan(repo_root, after, after_dir)
        is_dir = dict(scan)
        # An over-allowance entry still on disk is resumed once per call, right behind the cursor's
        # own first entry, so a resume never starves the cursor.
        retry = {p: n for p, n in _read_retry(repo_root).items() if p in is_dir}
        resume = next(iter(retry), None) if allowance > 0 else None
        rest = [p for p, _d in scan if p != resume]
        candidates = rest[:1] + ([resume] if resume else []) + rest[1:]
        ctx.prime(repo_root)
    # invariant: armed after the listing and ctx.prime, so one-time setup never spends an entry's budget.
    deadline = time.monotonic() + budget
    if not nag_only:
        # Gate (and, on apply, delete) one entry at a time, so each entry is walked once and a budget
        # that runs out mid-pass has still freed what it gated.
        eligible = deleted = 0
        last_walked: str | None = None
        gated: list[dict[str, Any]] = []
        lookup_credited = False
        for i, entry in enumerate(candidates):
            resumed = entry == resume
            own = allowance
            if resumed:
                own = min(allowance * 2 ** min(retry[entry], 16), max(RETRY_ALLOWANCE_CAP_SECS, allowance))
            rec = classify_entry(
                entry,
                repo_root=repo_root,
                quiescence_hours=quiescence,
                verify_copy=verify_copy,
                deadline=None if i == 0 or resumed else deadline,
                entry_allowance=own,
                _ctx=ctx,
            )
            gated.append(rec)
            if apply:
                out = apply_purge(repo_root, [rec], recheck=lambda _entry, _rec=rec: _rec, journal=journal)
                records.extend(out)
                if journal is not None and journal.lookup_secs and not lookup_credited:
                    deadline += max(0.0, journal.lookup_secs - LOOKUP_CHARGE_SECS)
                    lookup_credited = True
            else:
                out = [rec]
                records.append(rec)
            if rec["action"] == "skipped-budget" and rec.get("reason") == ENTRY_OVER_ALLOWANCE:
                retry[entry] = retry.pop(entry, 0) + 1
            elif not _deferred(rec):
                retry.pop(entry, None)
            if not _deferred(rec) and not resumed:
                last_walked = entry
            if rec["action"] == "would-delete":
                eligible += 1
                deleted += out[0]["action"] == "deleted"
        applied = apply
        _write_cursor(
            repo_root,
            last_walked if last_walked is not None else after,
            is_dir[last_walked] if last_walked is not None else after_dir,
            retry,
        )
        walk = _walk_counts(gated)
        if apply:
            walk["deleted"] = deleted
            walk["recheck_kept"] = eligible - deleted
    if nag_only or cadence in _NAG_CADENCES:
        records = records + hold_nag(repo_root) + hold_pending_nag(repo_root)
    records.append(summary_record(records, applied=applied))
    result: dict[str, Any] = {"records": records, "contract_exit": contract_exit(records), "exit_code": 0}
    if not nag_only:
        result["kept_runs_unmatched"] = ctx.run_list_unmatched(repo_root)
    if walk is not None:
        result["walk"] = walk
    if journal is not None:
        result.update(journal.finish())
    return result


@register_op("fleet.scratch_hygiene")
async def _handler(params: dict, repo_root=None) -> dict:
    """fleet.scratch_hygiene — keyed on the ``repo_root`` param (_OP_KEY_SCOPE="none"), not the caller's tree."""
    return await asyncio.to_thread(run_hygiene, dict(params or {}))
