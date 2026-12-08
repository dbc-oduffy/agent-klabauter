"""Halt-side classifier: is a halt's only unmet work an installed-build `em_run` proof row?

`owed_proof_only` answers that for a `criterion_not_met` / `ledger-check` halt whose review and test
legs are green; the answer is the `[{id, recheck}]` proof rows `land_run.record_post_land_proofs` owes.
"""

from __future__ import annotations

from typing import Optional

QUALIFYING_HALTS = frozenset({"criterion_not_met", "ledger-check"})
_BLOCKING_VERDICTS = frozenset({"block", "blocked", "blocking", "reject", "rejected", "fail", "failed", "request_changes"})


def _review_green(run_outcome: object) -> bool:
    """True when ``run_outcome`` carries a dict ``inline_review`` with no blocking verdict, no blockers,
    and no failed test leg, and an empty ``incomplete_chunks``."""
    from coordinator_core.ops.dispatch_emit.land_run import test_leg_failure

    review = getattr(run_outcome, "inline_review", None)
    incomplete = getattr(run_outcome, "incomplete_chunks", None)
    if isinstance(run_outcome, dict):
        review, incomplete = run_outcome.get("inline_review"), run_outcome.get("incomplete_chunks")
    if not isinstance(review, dict) or incomplete:
        return False
    verdict = review.get("verdict")
    if isinstance(verdict, str) and verdict.strip().lower() in _BLOCKING_VERDICTS:
        return False
    if review.get("blockers"):
        return False
    return test_leg_failure(review) is None


def owed_proof_only(
    halted: dict, plan_text: Optional[str], run_outcome: object, done_ids: frozenset
) -> Optional[list]:
    """``[{id, recheck}]`` of the installed-build proof rows to owe when every blocking item of ``halted``
    is a register id served by a proof row and by no non-proof spine row outside ``done_ids``, the halt
    is a ``criterion_not_met`` / ``ledger-check`` one with no test blocker, and the run's review and test
    legs are green; None otherwise. Pure; never raises.

    Trap: a non-proof row serving the id keeps it blocking only while that row is not done, so a code
    row sharing the register id with the proof row does not defeat the deadlock fix."""
    try:
        from coordinator_core.ops.dispatch_emit import requirements_ledger
        from coordinator_core.ops.dispatch_emit.land_run_halt import _blocking_items, is_test_blocker_halt
        from coordinator_core.ops.review_test_blocker import TEST_BLOCKER

        if not isinstance(halted, dict) or halted.get("halted") not in QUALIFYING_HALTS:
            return None
        if is_test_blocker_halt(halted) or halted.get("blocker") == TEST_BLOCKER:
            return None
        if not plan_text or not _review_green(run_outcome):
            return None
        raw = halted.get("items")
        blocking = [i["id"] for i in _blocking_items(raw if isinstance(raw, list) else [])]
        if not blocking:
            return None
        spine = requirements_ledger._spine_rows(plan_text) or []
        proofs = requirements_ledger.proof_rows(plan_text)
        if not proofs:
            return None
        proof_ids = {p["id"] for p in proofs}
        done = frozenset(str(d) for d in done_ids)
        by_register: dict = {}
        for p in proofs:
            for reg in p["register_rows"]:
                by_register.setdefault(reg, []).append(p)
        unfinished = {
            str(reg) for row in spine
            if isinstance(row, dict) and str(row.get("id")) not in proof_ids and str(row.get("id")) not in done
            for reg in (row.get("register_rows") if isinstance(row.get("register_rows"), list) else ())
        }
        for bid in blocking:
            if bid not in by_register or bid in unfinished:
                return None
        owed = {p["id"]: {"id": p["id"], "recheck": p["recheck"]} for bid in sorted(set(blocking)) for p in by_register[bid]}
        return list(owed.values()) or None
    except Exception:  # noqa: BLE001 -- an unreadable halt or plan owes nothing
        return None
