"""Phase ledger: the ask pipeline's phases, their dependency DAG, and what a halt invalidates.

A resume re-runs the halted phase and its transitive dependents (plus phases whose inputs a
`workflow.revise` changed) and reuses every other phase that left a durable artifact. Leaf module:
no subprocess, no import from ask_compose or terminal_commit.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Mapping, Optional

from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ALL_LANDED_HALT_KIND,
    HALT_PARKED,
    LEDGER_HALT_KIND,
    RUN_DIR_ROOT,
    UNCLAIMED_ROWS_HALT_KIND,
    record_dir,
)

PHASES = (
    "gate",
    "size",
    "plan",
    "plan_review",
    "plan_gate_rulings",
    "execute",
    "review",
    "test",
    "criterion",
    "commit",
)

#: phase -> the phases it consumes. A change to a phase invalidates every transitive dependent.
DEPENDS = {
    "gate": (),
    "size": ("gate",),
    "plan": ("size",),
    "plan_review": ("plan",),
    "plan_gate_rulings": ("plan_review",),
    "execute": ("plan_gate_rulings",),
    "review": ("execute",),
    "test": ("review",),
    "criterion": ("test",),
    "commit": ("criterion",),
}

#: Synthetic halt kind of a `commit` halt refused `verdict-pin-stale` (land_run.VERDICT_PIN_STALE).
VERDICT_PIN_STALE_HALT = "verdict_pin_stale"
_VERDICT_PIN_REFUSED = "verdict-pin-stale"
_VERDICT_PIN_REASON_PREFIX = "verdict-pin-stale:"
#: The lead-in `terminal_commit_review.verdict_pin_refusal` writes before the paths.
_VERDICT_PIN_PATHS_MARKER = "re-review only: "

# Twin of review_mint.execute_review.NO_SLICES_HALT (this leaf cannot import it); a test pins equality.
NO_SLICES_HALT_PREFIX = "review prep returned no slices"
#: Synthetic halt kind of a free-text halt starting with NO_SLICES_HALT_PREFIX; see `halt_kind_of`.
REVIEW_NO_SLICES_HALT = "review_no_slices"

# invariant: equals review_mint.execute_review.PREP_BRIEF_ABSENT_HALT.
BRIEF_ABSENT_HALT_PREFIX = "review brief file absent"
REVIEW_BRIEF_ABSENT_HALT = "review_brief_absent"

#: Halt kind of a run stopped before its test leg because a selected test file's authoring row never ran.
UNAUTHORED_TEST_HALT = "test_row_unauthored"

#: halt kind -> the phase that halted. An unlisted kind invalidates every phase.
HALT_PHASE = {
    "review_blocked": "review",
    REVIEW_NO_SLICES_HALT: "review",
    REVIEW_BRIEF_ABSENT_HALT: "review",
    "review_floor": "review",
    "test_infra_failure": "test",
    "footprint_gap": "execute",
    UNAUTHORED_TEST_HALT: "execute",
    "criterion_not_met": "execute",
    "plan_gate": "plan_gate_rulings",
    "plan_gate_ruling": "plan_gate_rulings",
    "ruling": "plan_gate_rulings",
    "rulings": "plan_gate_rulings",
    # Synthetic: `ask_gate._resume_phases` derives it from a `refusal` marker plus landed execute; no marker records it.
    "refusal_after_execute": "review",
    "orphaned_staged": "execute",
    "orphaned_planned": "plan_review",
    # An intentional stop-after-plan park: the plan is written, so a refire continues at plan_review.
    HALT_PARKED: "plan_review",
    # Synthetic, derived by `halt_refire.replan_halt_kind` from a halt's text and self-correction: the plan's
    # frozen footprint cannot hold the fix, so only a replan (plan phase on) mints the rows that can.
    "premise_widened": "plan",
    "outside_footprint": "plan",
    # Post-approval kinds the writers emit; each literal is pinned to its writer's constant in test_phase_ledger.
    # Stage leg: the plan is approved, execute has not landed.
    "stage_agent_refused": "execute",
    "stage_pending_unresolved": "execute",
    "staged_stall": "execute",
    # Verify leg, test side.
    "test_verdict_empty": "test",
    "test_leg_receipt_missing": "test",
    "test_indeterminate": "test",
    "test_leg_over_budget": "test",
    "tests_not_run": "test",
    "exact_tests_drift": "test",
    "test_runner_undeclared": "test",
    "test_relay_invalid": "test",
    "test_relay_hook_denied": "test",
    "uncommitted_foreign_dependency": "test",
    "run_owned_collection_failure": "test",
    "guard_refused": "test",
    "co_tenant_wait": "test",
    "mirror_busy": "test",
    "co_tenant_cycle": "test",
    "co_tenant_dependency": "test",
    # Verify leg, criterion side, and the ledger checks that follow it.
    "verify_reply_missing": "criterion",
    LEDGER_HALT_KIND: "criterion",
    ALL_LANDED_HALT_KIND: "criterion",
    UNCLAIMED_ROWS_HALT_KIND: "criterion",
    # Commit leg.
    "commit": "commit",
    "commit_stage": "commit",
    "completion-gate": "commit",
    # Synthetic: `ask_gate._resume_phases` derives it from a `commit` marker whose refusal is verdict-pin-stale
    # plus landed execute; the review judged other bytes, so review reruns and execute is reused.
    VERDICT_PIN_STALE_HALT: "review",
}

#: A revise-changed input -> the first phase that consumes it. An unlisted input invalidates every phase.
REVISED_INPUT_PHASE = {
    "sizing": "size",
    "plan": "plan_review",
    "rulings": "plan_gate_rulings",
    "requirement": "criterion",
}

#: Gate verdict field a resume carries: {reuse: [phase], rerun: [phase], verdicts: {phase: obj}}; verdicts also holds a landed `review` that is in rerun.
RESUME_PHASES_FIELD = "resume_phases"

KEPT_FILE = "kept.json"


def _dependents(phase: str) -> set:
    out = {phase}
    grew = True
    while grew:
        grew = False
        for p, deps in DEPENDS.items():
            if p not in out and out.intersection(deps):
                out.add(p)
                grew = True
    return out


def halt_kind_of(halted: object) -> object:
    """The HALT_PHASE key of a `halted` value: a free-text no-slices halt maps to REVIEW_NO_SLICES_HALT and an
    absent-brief halt to REVIEW_BRIEF_ABSENT_HALT.

    Every other value is returned unchanged. Every HALT_PHASE lookup goes through it; `resume.halted` stays verbatim."""
    if isinstance(halted, str) and halted.startswith(NO_SLICES_HALT_PREFIX):
        return REVIEW_NO_SLICES_HALT
    if isinstance(halted, str) and halted.startswith(BRIEF_ABSENT_HALT_PREFIX):
        return REVIEW_BRIEF_ABSENT_HALT
    return halted


def invalidated(halt_kind: Optional[str], revised: Iterable[str] = ()) -> frozenset:
    """The halted phase, its transitive dependents, and the phases a revise's changed inputs feed.

    `halt_kind` None means no halt (revise-only). An unknown halt kind or revised input returns
    every phase: a safe full pass."""
    out: set = set()
    if halt_kind is not None:
        phase = HALT_PHASE.get(halt_kind_of(halt_kind))
        if phase is None:
            return frozenset(PHASES)
        out |= _dependents(phase)
    for item in revised or ():
        phase = REVISED_INPUT_PHASE.get(item)
        if phase is None:
            return frozenset(PHASES)
        out |= _dependents(phase)
    return frozenset(out)


def past_plan_gate(halt_kind: Optional[str]) -> bool:
    """True when the halt landed at `execute` or later, so the approved plan stands.

    An unmapped or None kind is False: nothing proves the plan gate passed."""
    phase = HALT_PHASE.get(halt_kind_of(halt_kind)) if isinstance(halt_kind, str) else None
    return phase is not None and PHASES.index(phase) >= PHASES.index("execute")


def verdict_pin_stale_paths(marker: object) -> Optional[list]:
    """The drifted paths of a verdict-pin-stale commit refusal in a halt marker, else None.

    None: the marker is not a verdict-pin-stale halt. A list: it is one, and the list names the files to
    re-review. An empty list means the paths are unreadable (a truncated `...` list, no marker text, a
    non-string entry): the caller re-reviews everything, never nothing. A structured `refused` plus
    `refused_paths` wins over the `reason` text."""
    if not isinstance(marker, Mapping):
        return None
    reason = marker.get("reason") if isinstance(marker.get("reason"), str) else ""
    structured = marker.get("refused") == _VERDICT_PIN_REFUSED
    if not structured and not reason.startswith(_VERDICT_PIN_REASON_PREFIX):
        return None
    entries = marker.get("refused_paths") if structured else None
    if isinstance(entries, list) and entries:
        paths = [e.get("path") if isinstance(e, Mapping) else e for e in entries]
        return paths if all(isinstance(p, str) and p for p in paths) else []
    _, sep, tail = reason.partition(_VERDICT_PIN_PATHS_MARKER)
    if not sep or tail.rstrip().endswith("..."):
        return []
    paths = [p.strip() for p in tail.split(",")]
    return paths if all(paths) else []


def _run_dirs(repo_root: Path, run_id: str) -> list:
    if not isinstance(run_id, str) or not safe_id(run_id):
        return []
    root = Path(repo_root)
    dirs = []
    scratch = contained_path(root / RUN_DIR_ROOT / run_id, [root / RUN_DIR_ROOT])
    if scratch is not None:
        dirs.append(scratch)
    try:
        dirs.append(record_dir(root, run_id))
    except ValueError:
        pass
    return dirs


def derive(repo_root: Path, run_id: str) -> dict:
    """`{phase: verdict}` for each phase the predecessor run's `kept.json` proves landed.

    plan, plan_review and plan_gate_rulings come from a recorded plan gate, execute from kept chunks.
    A phase with no durable artifact (gate, size, review, test, criterion, commit) is absent: it
    always re-runs. An unsafe run_id, a missing or malformed file reads `{}`."""
    for run_dir in _run_dirs(repo_root, run_id):
        try:
            data = json.loads((run_dir / KEPT_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        out: dict = {}
        gate = data.get("plan_gate")
        if isinstance(gate, dict) and gate.get("plan"):
            out["plan"] = {"plan": gate["plan"], "plan_sha256": gate.get("plan_sha256")}
            if gate.get("reviews") is not None:
                out["plan_review"] = {"plan": gate["plan"], "reviews": gate["reviews"], "coverage": gate.get("coverage")}
                out["plan_gate_rulings"] = {"plan": gate["plan"], "coverage": gate.get("coverage")}
        chunks = data.get("chunks")
        if isinstance(chunks, dict) and chunks:
            out["execute"] = {"chunks": sorted(chunks)}
        return out
    return {}


def resume_phases(
    landed: Mapping,
    halt_kind: Optional[str],
    revised: Iterable[str] = (),
    *,
    cleared: Iterable[str] = (),
) -> dict:
    """The gate's `resume_phases` value: landed phases the halt left valid are reused with their verdicts.

    A landed `review` that is re-run also carries its verdict, as the seed for the partial re-review.
    `cleared` names halted phases the caller re-proved; only those leave the stale set, their
    dependents (execute onward) still rerun.
    """
    stale = set(invalidated(halt_kind, revised)) - set(cleared or ())
    reuse = [p for p in PHASES if p in landed and p not in stale]
    rerun = [p for p in PHASES if p not in reuse]
    verdicts = {p: landed[p] for p in reuse}
    if "review" in landed and "review" in rerun:
        verdicts["review"] = landed["review"]
    return {"reuse": reuse, "rerun": rerun, "verdicts": verdicts}
