"""Pure guard naming a refire that can only re-halt identically.

A ledger-check or all-landed resume with a blocking item, nothing executable staged, nothing derived,
no dispatching leg, and no change since the halt (no credited id, since-halt sha, unclaimed row, revised
id, revise note or blocking id the register has since ruled) would spend the ledger-check and halt-commit agents to reach the same verdict.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Mapping, Sequence

from coordinator_core.git.run import run_git

from .ask_contract import (
    ALL_LANDED_HALT_KIND,
    LEDGER_HALT_KIND,
    LEG_DISPATCH,
    RESUME_LEDGER_CREDITED_FIELD,
    RESUME_LEDGER_EM_DISCHARGED_FIELD,
    RESUME_LEDGER_HALT_SHA_FIELD,
    RESUME_LEDGER_KIND_FIELD,
    RESUME_LEDGER_NOTES_FIELD,
    RESUME_LEDGER_REVISED_FIELD,
    RESUME_LEDGER_SINCE_HALT_SHAS_FIELD,
    RESUME_LEDGER_UNCLAIMED_FIELD,
    RESUME_LEDGER_UNSERVED_FIELD,
    UNCLAIMED_ROWS_HALT_KIND,
)
from .run_truth_contract import MutationReply
from .spine_read import DISPOSITION_ALIASES, NON_DISPATCHABLE_DISPOSITIONS

_BLOCKING_FIELD = "blocking"
_LEG_ACTION_FIELD = "action"
# A blocking id absent from the register's rulable ids was ruled (met/waived) after the halt: a change.
_RULABLE_FIELD = "rulable_ids"


#: `resume_ledger` verdict fields whose presence means the world changed since the halt.
CHANGE_SIGNAL_FIELDS = (
    RESUME_LEDGER_CREDITED_FIELD,
    RESUME_LEDGER_SINCE_HALT_SHAS_FIELD,
    RESUME_LEDGER_UNCLAIMED_FIELD,
    RESUME_LEDGER_UNSERVED_FIELD,
    RESUME_LEDGER_REVISED_FIELD,
    RESUME_LEDGER_NOTES_FIELD,
)
_LINEAGE_BOUND = 16


def _has_change_signal(resume_ledger: Mapping) -> bool:
    return any(resume_ledger.get(field) for field in CHANGE_SIGNAL_FIELDS)


def _halt_signature(record) -> tuple | None:
    """`(sorted blocking ids, per-id remaining lines)` of a ledger-check halt record, None when it has no blocking ids."""
    if not record.blocking:
        return None
    ids = tuple(sorted(record.blocking))
    lines = tuple(
        (i, tuple(str(r) for r in (record.remaining.get(i) or {}).get("remaining") or ())) for i in ids
    )
    return ids, lines


def same_reason_rehalt(repo_root, run_id: str, resume_ledger: Mapping | None = None) -> str | None:
    """The earlier run id when the newest two ledger-check halts of `run_id`'s `resumed_from` lineage
    carry the same blocking ids and remaining lines, else None.

    `resume_ledger` is the gate's verdict: any change signal set on it means the world moved, so None. With
    no verdict (the spool guard) the halt-record comparison alone decides. Walks at most 16 hops.
    """
    if resume_ledger and _has_change_signal(resume_ledger):
        return None
    from .ask_contract import _read_json_object, read_halt_record, record_dir

    root = Path(repo_root)
    halts: list[tuple[str, tuple]] = []
    seen: set[str] = set()
    cur = run_id
    for _ in range(_LINEAGE_BOUND):
        if not isinstance(cur, str) or cur in seen:
            break
        seen.add(cur)
        try:
            record = read_halt_record(root, cur)
            if record is not None and (sig := _halt_signature(record)) is not None:
                halts.append((cur, sig))
                if len(halts) == 2:
                    break
            cur = (_read_json_object(record_dir(root, cur) / "run.json") or {}).get("resumed_from")
        except ValueError:
            break
    if len(halts) == 2 and halts[0][1] == halts[1][1]:
        return halts[1][0]
    return None


def identical_rehalt_reason(
    resume_ledger: Mapping | None,
    manifest_rows: Sequence,
    owed: Sequence,
    gated: Sequence,
    derived: Sequence[str],
    leg: Mapping | None,
) -> str | None:
    """One-line reason when the refire can only re-halt identically, else None.

    A memo_close entry is not an executable row, so it is not a parameter: the caller passes only
    staged rows (`manifest_rows`), rows still `owed`, and `gated` rows.
    """
    if not resume_ledger:
        return None
    kind = resume_ledger.get(RESUME_LEDGER_KIND_FIELD, LEDGER_HALT_KIND)
    if kind not in (LEDGER_HALT_KIND, ALL_LANDED_HALT_KIND, UNCLAIMED_ROWS_HALT_KIND):
        return None
    blocking = resume_ledger.get(_BLOCKING_FIELD) or []
    if not blocking:
        return None
    if manifest_rows or owed or gated or derived:
        return None
    rulable = resume_ledger.get(_RULABLE_FIELD)
    if rulable is not None and any(b not in rulable for b in blocking):
        return None
    if leg and leg.get(_LEG_ACTION_FIELD) == LEG_DISPATCH:
        return None
    if _has_change_signal(resume_ledger):
        return None
    halt_sha = str(resume_ledger.get(RESUME_LEDGER_HALT_SHA_FIELD) or "")[:10] or "unknown"
    ids = ", ".join(str(b) for b in blocking)
    return (
        f"refire would re-halt identically: {ids} still blocking and nothing changed since halt {halt_sha}. "
        "`workflow.revise` a note naming the work, or land it."
    )


def _order_recorded_after_halt(root: Path, halted_run_id: str, sizing_rel: str) -> bool:
    """True when the newest `order_rows` entry is later than the halt record's write time, or not earlier than its
    `revised_at` (`workflow.revise` rewrites the record after recording the order). Raises OSError/ValueError/TypeError."""
    from datetime import datetime, timezone

    from .ask_contract import _read_json_object, record_dir
    from .run_order import read_entry_for_sizing

    order, at = read_entry_for_sizing(root, halted_run_id, sizing_rel)
    if not order or not at:
        return False
    stamped = datetime.fromisoformat(at.replace("Z", "+00:00"))
    record = record_dir(root, halted_run_id) / "halted.json"
    if stamped > datetime.fromtimestamp(record.stat().st_mtime, timezone.utc):
        return True
    revised = (_read_json_object(record) or {}).get("revised_at")
    return bool(revised) and stamped >= datetime.fromisoformat(revised.replace("Z", "+00:00"))


def order_revised_since_halt(root, halted_run_id: str, sizing_rel: str | None) -> bool:
    """True when a `workflow.revise` row order for `sizing_rel` postdates `halted_run_id`'s halt: the refire schedules
    rows differently, so it is no identical re-run. Never raises."""
    if not sizing_rel or not halted_run_id:
        return False
    try:
        return _order_recorded_after_halt(Path(root), halted_run_id, sizing_rel)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def unserved_blocking_reason(
    resume_ledger: Mapping | None,
    serving: Sequence[Mapping],
    order_revised: bool = False,
) -> str | None:
    """One-line reason when a ledger-check refire has no open spine row serving a blocking id, else None.

    `serving` is the spine rows serving a blocking id (`ledger_remaining_paths.serving_rows`). A row is
    open when its disposition is dispatchable and the plan has not em-discharged it. A revise note, a revised
    row order (`order_revised`) or a blocking id the register has since ruled releases it. A dispatch leg built
    from the ledger's remaining paths does not: it carries no spine row, so it cannot discharge the id.
    """
    if not resume_ledger or order_revised:
        return None
    if resume_ledger.get(RESUME_LEDGER_KIND_FIELD, LEDGER_HALT_KIND) != LEDGER_HALT_KIND:
        return None
    blocking = resume_ledger.get(_BLOCKING_FIELD) or []
    if not blocking or resume_ledger.get(RESUME_LEDGER_NOTES_FIELD):
        return None
    rulable = resume_ledger.get(_RULABLE_FIELD)
    if rulable is not None and any(b not in rulable for b in blocking):
        return None
    discharged = resume_ledger.get(RESUME_LEDGER_EM_DISCHARGED_FIELD) or {}
    for row in serving:
        disposition = DISPOSITION_ALIASES.get(str(row.get("disposition") or "").strip(), row.get("disposition"))
        if disposition not in NON_DISPATCHABLE_DISPOSITIONS and str(row.get("id")) not in discharged:
            return None
    ids = ", ".join(str(b) for b in blocking)
    return (
        f"refire would re-halt: no open spine row serves {ids}. "
        "`plan.tasks.mutate` add a row serving it, or `workflow.revise` a note naming the work."
    )


def identical_rehalt_refusal(
    resume_ledger: Mapping | None,
    manifest_rows: Sequence,
    owed: Sequence,
    gated: Sequence,
    derived: Sequence[str],
    leg: Mapping | None,
    target: str | None = None,
) -> MutationReply | None:
    """A refused MutationReply (nothing applied) when the refire can only re-halt identically, else None."""
    reason = identical_rehalt_reason(resume_ledger, manifest_rows, owed, gated, derived, leg)
    if reason is None:
        return None
    return MutationReply(applied=(), refused=(reason,), target=target)


def _holder_landed_sha(root, base_sha: str | None, chunk_id: str) -> str | None:
    """Newest commit after `base_sha` whose `Lands-Chunks:` trailer names `chunk_id`, else None (also when git fails
    or the base is unknown: a landing the check cannot see changes nothing it can compare)."""
    from .ask_contract import _FULL_SHA_RE

    if not isinstance(base_sha, str) or not _FULL_SHA_RE.fullmatch(base_sha):
        return None
    done = run_git(
        ["-C", str(root), "log", "--grep=^Lands-Chunks:", "--format=%H%x1f%B%x1e", f"{base_sha}..HEAD"],
    )
    if done.returncode != 0:
        return None
    out = done.stdout
    pattern = re.compile(r"^Lands-Chunks:(.*)$", re.MULTILINE)
    for entry in out.split("\x1e"):
        sha, _, body = entry.strip().partition("\x1f")
        for m in pattern.finditer(body):
            if chunk_id in {t.strip() for t in re.split(r"[,\s]+", m.group(1)) if t.strip()}:
                return sha
    return None


def _owed_act(row: Mapping) -> str | None:
    from .em_only_act import em_run_acceptance_half, row_is_em_performed

    half = em_run_acceptance_half(dict(row))
    if half is not None:
        return f"run {half} after the code lands"
    if row_is_em_performed(dict(row)):
        return "perform its EM-only act"
    return None


def _ruled_since_halt(root: Path, halted_run_id: str, halted: Mapping, holders: Sequence[str]) -> bool:
    """True when a run of the halted run's sizing, started after it, carries a ruling the halt never saw: an
    `accept_partial` naming a holder, or a `workflow.revise` `order_rows` entry recorded after the halt record was written."""
    from .ask_contract import record_dir
    from .halted_run import _run_stamp, bound_runs
    from .run_accept_partial import read as read_accept_partial

    sizing = halted.get("sizing_rel")
    if not isinstance(sizing, str) or not sizing:
        return False
    try:
        for name in bound_runs(root, sizing):
            if name != halted_run_id and _run_stamp(name) > _run_stamp(halted_run_id) and set(read_accept_partial([record_dir(root, name)])) & set(holders):
                return True
        return _order_recorded_after_halt(root, halted_run_id, sizing)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def unchanged_holder_reason(root, halted_run_id: str, plan_rel: str | None = None) -> str | None:
    """One-line refusal when `halted_run_id` halted `dependents_unstarted` and every holder it fingerprinted is unchanged.

    A later run of the sizing that accepted a holder partial, or an `order_rows` ruling recorded after the halt,
    releases the refusal: the refire is then a different pass.

    The persisted `holder_fingerprint` map in `halted.json` is compared with `ask_contract.holder_fingerprint`
    recomputed from the plan row, its em-discharge entry and any landing since the halt's run base; evidence
    count is not an input. None (admit) when the record is not such a halt, carries no fingerprints, any
    holder changed or vanished, a holder's EM-leg closure is non-empty and every leg in it is met
    (`em_leg_met.met_em_legs`), the hold is stale, or anything is unreadable. Reads files only; spawns one `git log`.
    """
    from .ask_contract import (
        HALT_DEPENDENTS_UNSTARTED,
        HOLDER_FINGERPRINT_FIELD,
        _read_json_object,
        holder_fingerprint,
        record_dir,
    )

    try:
        root = Path(root)
        halted = _read_json_object(record_dir(root, halted_run_id) / "halted.json")
        if not halted or halted.get("halted") != HALT_DEPENDENTS_UNSTARTED:
            return None
        persisted = halted.get(HOLDER_FINGERPRINT_FIELD)
        if not isinstance(persisted, dict) or not persisted:
            return None
        plan = halted.get("plan") or plan_rel
        if not isinstance(plan, str) or not plan:
            return None
        if _ruled_since_halt(root, halted_run_id, halted, sorted(persisted)):
            return None
        from .halted_hold_release import stale_release

        if stale_release(root, halted_run_id) is not None:
            return None
        from coordinator_core.ops.plan_tasks_mutate import read_em_discharges
        from coordinator_core.ops.plan_tasks_render import load_rows

        plan_file = root / plan
        from .em_leg_met import em_leg_closure, met_em_legs

        plan_text = plan_file.read_text(encoding="utf-8")
        row_list = load_rows(plan_text).rows
        rows = {r["id"]: r for r in row_list if isinstance(r, dict) and isinstance(r.get("id"), str)}
        discharged = read_em_discharges(plan_file)
        met = met_em_legs(plan_text, plan_file)
        acts = []
        for cid, was in sorted(persisted.items()):
            row = rows.get(cid)
            if row is None:
                return None
            landed = _holder_landed_sha(root, halted.get("run_base_sha"), cid)
            if holder_fingerprint(row, discharged.get(cid), landed) != was:
                return None
            closure = em_leg_closure(row_list, cid)
            if closure and all(leg in met for leg in closure):
                return None
            acts.append(f"{cid} owes {_owed_act(row) or 'its act'}, then plan.tasks.mutate em-discharge {cid}")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (
        f"refire would re-run the pass and halt identically: holder unchanged since halt {halted_run_id}: "
        + "; ".join(acts) + ". Perform it and record it, then refire."
    )


_MATCHED_HEAD_OUTCOMES = ("DONE", "PARTIAL")


def matched_head_leg(
    row: Mapping, *, outcome: str, edited_paths: Sequence[str], matches_head: bool, targets: Sequence[str],
    run_leg, record_verdict, poll_verdict=None,
) -> dict:
    """The engine's own matched-head test leg for a no-edit row, so its dependents start without an EM step.

    Eligible when `outcome` is DONE or PARTIAL, `edited_paths` is empty, `matches_head` (the row's declared
    content already equals HEAD) and `targets` names test files. Then `run_leg(targets)` measures them and
    `record_verdict(result)` records the verdict (`test_verdict.record`'s door). Returns
    `{ran, row, reason, verdict}`: `ran` False with the typed `reason` when the row is not eligible, the leg
    raised, or it measured nothing; the caller leaves the row held rather than reading that as a pass.

    `poll_verdict` (optional, no args) reads the detached job's journaled verdict. A mapping with state 'done'
    and a string `verdict` returns `{ran: True, reason: "journaled", verdict}` with no measuring and no
    `record_verdict` call (the job recorded it); a failed or timed_out journal falls through to `run_leg`."""
    rid = row.get("id") if isinstance(row, Mapping) else None
    verdict = {"ran": False, "row": rid, "reason": None, "verdict": None}
    if str(outcome).upper() not in _MATCHED_HEAD_OUTCOMES:
        return {**verdict, "reason": f"outcome {outcome!r} is not DONE or PARTIAL"}
    if edited_paths:
        return {**verdict, "reason": "the row made edits; its own leg measures them"}
    if not matches_head:
        return {**verdict, "reason": "the row's content does not match HEAD"}
    if not targets:
        return {**verdict, "reason": "no test targets to measure"}
    if poll_verdict is not None:
        try:
            journaled = poll_verdict()
        except Exception:  # noqa: BLE001 -- an unreadable journal is no verdict; the leg measures instead
            journaled = None
        if isinstance(journaled, Mapping) and journaled.get("state") == "done" and isinstance(journaled.get("verdict"), str):
            return {**verdict, "ran": True, "reason": "journaled", "verdict": journaled["verdict"]}
    try:
        result = run_leg(list(targets))
        if not isinstance(result, Mapping) or not isinstance(result.get("tests_run"), int) or result["tests_run"] <= 0:
            return {**verdict, "reason": "the matched-head leg measured no test"}
        recorded = record_verdict(dict(result))
    except Exception as exc:  # noqa: BLE001 -- a failed leg leaves the row held with its reason, never passed
        return {**verdict, "reason": f"matched-head leg failed: {exc}"}
    return {**verdict, "ran": True, "verdict": (recorded or {}).get("test_verdict") if isinstance(recorded, Mapping) else None}
