"""Registry of halt kinds: which may reach the EM (decision) and which the run remedies itself (mechanical).

A mechanical kind's remedy is already computed by the engine; the run performs it through `remedy_or_halt`
and halts only when its attempt failed with no clearance witness. `tests/test_no_mechanical_halt_reaches_em.py` fails when a
mechanical kind still has an emitting site outside `remedy_or_halt`.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional, Sequence

from coordinator_core.ops.dispatch_emit import rag_use as _rag_use
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_SCOUT_NO_SHELL_CALL, SAME_REASON_REHALT
from coordinator_core.ops.dispatch_emit.bg_isolation import HALT_BG_ISOLATION_REFUSED

HALT_UE_RETRIEVAL_MISSING = _rag_use.HALT_UE_RETRIEVAL_MISSING
HALT_UE_RETRIEVAL_CHECK_FAILED = _rag_use.HALT_UE_RETRIEVAL_CHECK_FAILED
HALT_PROJECT_RAG_OUTAGE_REPORTED = _rag_use.HALT_PROJECT_RAG_OUTAGE_REPORTED
HALT_UE_PHASE_RETRIEVAL_MISSING = _rag_use.HALT_UE_PHASE_RETRIEVAL_MISSING

DECISION = "decision"
MECHANICAL = "mechanical"

#: The remedy of a red test or acceptance: a Sonnet fix leg changes the bytes, then the failing set re-runs in place.
RED_FIX_REMEDY = "red-fix-leg-then-retest"

PACK_READ_STALL_HALT_KIND = "pack-read-stall"

#: kind -> (class, in-run remedy name). A decision kind carries no remedy (None).
#: Keys are the kind strings the halt sites emit; pseudo-kinds name a condition with no constant of its own.
HALT_REMEDY: dict[str, tuple[str, Optional[str]]] = {
    # ask_contract: the run needs a human or G-EM answer.
    "room": (DECISION, None),
    "needs_context": (DECISION, None),
    "touchpoint": (DECISION, None),
    "refusal": (MECHANICAL, "wait-out-transient-refusal"),
    "dependents_unstarted": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "stranded_green_unlanded": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "fix-leg-out-of-scope": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "fix-leg-scope-unmeasured": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "split": (DECISION, None),
    "misaligned": (DECISION, None),
    "research": (DECISION, None),
    "design-review": (DECISION, None),
    "parked": (MECHANICAL, "halt-record-carries-refire-next-action"),
    # ask_compose terminal halts.
    "usage_limit": (DECISION, None),
    "family_cli_failure": (DECISION, None),
    "review_blocked": (DECISION, None),
    "criterion_not_met": (DECISION, None),
    "delivery_fail": (DECISION, None),
    # A coordination delivery where a recipient was held, refused, unregistered or has not replied.
    "incomplete": (DECISION, None),
    # A tripwire the land skipped went red on the landed sha: the commit stands, so a human reads the reds.
    "post_land_tripwire_red": (DECISION, None),
    "objective_calibration": (DECISION, None),
    "objective_impossible": (DECISION, None),
    "objective_escalated": (DECISION, None),
    # review and landing: a real conflict or a recorded-only outcome.
    "review_floor": (DECISION, None),
    "exec_refused": (DECISION, None),
    "judge_missing": (DECISION, None),
    "ledger_rows_unstarted": (DECISION, None),
    "peer-contested": (DECISION, None),
    "deleted": (DECISION, None),
    "out-of-worktree": (DECISION, None),
    "halt-record-only": (MECHANICAL, "refire-resumes-kept-work"),
    "halt-on-run-owned-merge": (DECISION, None),
    "halted-run": (MECHANICAL, "refire-resumes-kept-work"),
    "review-reverify-failed": (MECHANICAL, "landing-runs-targeted-retest"),
    "review-reverify-indeterminate": (MECHANICAL, "landing-runs-targeted-retest"),
    "indeterminate": (MECHANICAL, "landing-runs-targeted-retest"),
    "test-verdict-names-no-failure": (MECHANICAL, "landing-runs-targeted-retest"),
    "test-leg-timed-out": (MECHANICAL, "landing-runs-targeted-retest"),
    "test-leg-indeterminate": (MECHANICAL, "landing-runs-targeted-retest"),
    "tests_not_run": (MECHANICAL, "landing-runs-targeted-retest"),
    "exact_tests_drift": (DECISION, None),
    "test_relay_invalid": (MECHANICAL, "refire-resumes-kept-work"),
    "test_relay_hook_denied": (DECISION, None),
    # Mechanical: the remedy is computed into halted_by.next_action, so the run executes it.
    "REGISTER-ROWS-UNCLAIMED": (MECHANICAL, "replan-claim-omitted-rows"),
    "arm-no-replan-leg": (MECHANICAL, "replan-claim-omitted-rows"),
    "targeted-tests-failed": (MECHANICAL, RED_FIX_REMEDY),
    "ledger-unmet-acceptance-red": (MECHANICAL, RED_FIX_REMEDY),
    "stale-retest-freshness": (MECHANICAL, "retest-fresh-by-blob"),
    "live-briefed-revise-refused": (MECHANICAL, "replan-delta-rows-in-run"),
    "pre-existing-dirt-own-sizing": (MECHANICAL, "adopt-own-sizing-residue"),
    "own-path-revert-blocked": (MECHANICAL, "admit-own-path-revert"),
    "review_blocked-designed_red": (MECHANICAL, "honour-designed-red-marker"),
    "review_blocked-foreign_red": (MECHANICAL, "foreign-red-fix-leg-then-attribute"),
    "review_blocked-failing_test": (MECHANICAL, RED_FIX_REMEDY),
    "run_owned_collection_failure": (MECHANICAL, RED_FIX_REMEDY),
    # A run-touched file keeps a peer hunk the run's own cannot be separated from; a red-fix leg cannot remove a peer's hunk,
    # so the halt record carries the named next action (land or release the peer's hunks, then resume).
    "overlay_inseparable": (MECHANICAL, "halt-record-carries-refire-next-action"),
    # The run's own tests read an untracked file the overlay lacks; a red-fix leg cannot declare it, so the halt record
    # carries the named next action (declare the path in the row's writes or track it, then resume).
    "overlay_incomplete": (MECHANICAL, "halt-record-carries-refire-next-action"),
    # A zero-run collection failed importing an untracked module a parked or halted peer run owns; a red-fix leg cannot
    # land the peer's module, so the halt record carries the named next action (land the owner or both runs jointly).
    "held_by_owning_run": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "research_close_failed": (MECHANICAL, "halt-record-carries-close-call"),
    "mirror_busy": (MECHANICAL, "wait-for-mirror-slot-then-retest"),
    "cross_repo_owner_red": (DECISION, None),
    "co_tenant_wait": (MECHANICAL, "wait-for-co-tenant-then-retest"),
    "co_tenant_dependency": (MECHANICAL, "wait-for-co-tenant-then-retest"),
    "uncommitted_foreign_dependency": (MECHANICAL, "wait-for-co-tenant-then-retest"),
    "halt-deferred-on-peer-merge": (MECHANICAL, "retry-halt-commit-after-peer-merge"),
    # The scout leg ended without a shell call; a refire reruns the scout.
    HALT_SCOUT_NO_SHELL_CALL: (MECHANICAL, "refire-reruns-the-scout"),
    # ask_compose JS halts: the halted record carries the computed revise-and-refire next_action, so the halt
    # commit keeps the run's work and the refire resumes it.
    "not_closeable": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "stop_rule": (DECISION, None),
    # An executor threw: the record carries a same-sizing refire. A provider refusal is the PM's to review.
    "executor_error": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "provider_refusal": (DECISION, None),
    # A nested emit or start leg (chain-emit included) ended refused with no halt kind of its own: the record carries
    # the same-sizing refire the owner runs.
    "nested_refused": (MECHANICAL, "halt-record-carries-refire-next-action"),
    SAME_REASON_REHALT: (MECHANICAL, "fixer-leg-or-owner-route"),
    # From the halt census: converting sites call remedy_or_halt under these kinds and never write this table.
    "accepted-plan-exists": (MECHANICAL, "bind-accepted-plan-and-resume"),
    "plan-exists-stage1-overwrite": (MECHANICAL, "resume-existing-plan"),
    "plan-already-ran": (MECHANICAL, "route-all-landed-to-verify"),
    "unread-revise-notes-on-ran": (MECHANICAL, "reopen-on-unread-revise-notes"),
    "plan-not-decent": (MECHANICAL, "upgrade-plan-in-run"),
    "run-token-spent": (MECHANICAL, "mint-new-run-token-and-refire"),
    "orphan-pending-unadopted": (MECHANICAL, "adopt-orphan-pending-run"),
    "baton-not-this-sizings": (MECHANICAL, "rebind-baton-from-sizing"),
    "anchor-falsified-by-own-landed-rows": (MECHANICAL, "reanchor-to-post-conversion-check-pinned-to-baseline-ref"),
    # The dry-refire publish gate replays a built-in sample.
    "dry-refire-no-refireable-run": (MECHANICAL, "replay-built-in-sample"),
    # A halt kind with no constant of its own (orphan_adopt.ORPHAN_PENDING); the census classes it recoverable.
    "orphan_pending": (MECHANICAL, "adopt-orphan-pending-run"),
    # A pack read still stalled after its one bounded retry: the storage stall is transient, a refire resumes.
    PACK_READ_STALL_HALT_KIND: (MECHANICAL, "refire-after-pack-read-stall"),
    # DECISION: a refire alone re-halts; the answer is outside the engine (restore example-retrieval-repo, back the citations).
    "rag_corpus_down": (DECISION, None),
    # Legacy read-only rows: unused/under-cadence example-retrieval-repo is the rag_not_used flag and no longer halts;
    # old halted.json files still carry these kinds.
    "project_rag_unused": (DECISION, None),
    "project_rag_cadence": (MECHANICAL, "emit-reruns-only-halted-agent-labels"),
    # DECISION: a bare refire re-halts until the corpus serves.
    "project_rag_not_serving": (DECISION, None),
    "ue_corpus_gap": (DECISION, None),
    # Legacy read-only: ue_retrieval_missing and ue_phase_retrieval_missing are now `ue_retrieval.flag` / `ue_phase.flag`
    # and never halt; old halted.json files still carry them.
    HALT_UE_RETRIEVAL_MISSING: (DECISION, None),
    HALT_UE_RETRIEVAL_CHECK_FAILED: (DECISION, None),
    HALT_PROJECT_RAG_OUTAGE_REPORTED: (DECISION, None),
    HALT_UE_PHASE_RETRIEVAL_MISSING: (DECISION, None),
    # commit_stage_halt: the commit agent was cancelled or failed; the watcher lands the marker through
    # remedy_or_halt and a refire resumes the kept work.
    "commit_stage": (MECHANICAL, "refire-resumes-kept-work"),
    # commit_stage_halt.halt_run_on_unrecorded_end: the run ended with no halt record; a refire resumes the kept work.
    "run-ended-unrecorded": (MECHANICAL, "refire-resumes-kept-work"),
    "citation_unbacked": (DECISION, None),
    "research_belt": (DECISION, None),
    # ask_gate: the bound plan's spine derives zero dispatchable rows; a refire re-derives the same spine, so the plan needs an edit.
    "nothing-executable": (DECISION, None),
    # staged_stall.halt_stalled: a staged run silent past the stall bound; a refire resumes the kept work.
    "staged_stall": (MECHANICAL, "refire-resumes-kept-work"),
    "live-leg-slot-wait": (MECHANICAL, "refire-after-slot-grant"),
    # run_cancel: workflow.cancel stopped the run on purpose; the halted record carries the refire next_action.
    "cancelled": (MECHANICAL, "refire-resumes-kept-work"),
    "test_infra_failure": (MECHANICAL, RED_FIX_REMEDY),
    # A test leg ran zero tests because pytest reported a target not found: an engine path-resolution defect,
    # not a red to fix.
    "engine_path_fault": (MECHANICAL, "engine-defect-path-resolution"),
    # A test leg ran zero tests because the clean export lacks modules the collected tests import: an engine defect
    # whose halt names the missing imports; the retest going green clears it.
    "export_missing_imports": (MECHANICAL, "engine-defect-names-missing-imports"),
    # The test leg wrote no readable receipt: an engine fault the halt names by receipt path; a resume re-runs the leg.
    "test_leg_receipt_missing": (MECHANICAL, "engine-defect-names-missing-receipt"),
    HALT_BG_ISOLATION_REFUSED: (MECHANICAL, "refire-from-foreground-session"),
    # The fire or stage ended without finishing: kept work stands, and a refire resumes it.
    "fire_ended": (MECHANICAL, "refire-resumes-kept-work"),
    "run_failed": (MECHANICAL, "refire-resumes-kept-work"),
    "stage_pending_unresolved": (MECHANICAL, "refire-resumes-kept-work"),
    # A clean driver exit that never staged: the record names a refire when a sizing resolves, else an abandon the owner chooses.
    "driver_exited_unstaged": (DECISION, None),
    # A driver exited not_landed over a staged run: the staged work is kept and a refire resumes it.
    "driver_exited_staged_not_landed": (MECHANICAL, "refire-resumes-kept-work"),
    # Wrapper kinds: the reason inside may name a decision kind, which wins (`wrapped_kind`).
    "commit": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "ledger-check": (MECHANICAL, "halt-record-carries-refire-next-action"),
    # The run's process died after it began; its kept work resumes.
    "died_mid_stage": (MECHANICAL, "refire-resumes-kept-work"),
    # Nothing was started, so there is no kept work to resume.
    "minted_without_dispatch": (MECHANICAL, "refire-same-sizing"),
    # The halted record carries the computed next_action (refire, re-review, or replan to the widened scope).
    "premise_widened": (MECHANICAL, "refire-replans-widened-scope"),
    "outside_footprint": (MECHANICAL, "refire-replans-widened-scope"),
    "reviewer_unready": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "no_dispatchable_executor": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "review_scope_empty": (MECHANICAL, "halt-record-carries-refire-next-action"),
    # A bounded read or write stalled and the reply is typed retry-safe: the same call is the remedy.
    "halt-read-indeterminate": (MECHANICAL, "retry-safe-recall"),
    "halt-write-indeterminate": (MECHANICAL, "retry-safe-recall"),
    # The refusal names the fields to add; re-halting with them is the remedy.
    "halt-no-cause": (MECHANICAL, "refusal-names-fields-to-re-halt-with"),
    # Direction-class and landed-state kinds stay DECISION rows; IRREVERSIBLE_KINDS cites each harm.
    "plan-not-continuable": (DECISION, None),
    # A re-verify whose JS/TS target met no declared test runner: the declaration to add is the user's, and a refire alone re-halts.
    "test_runner_undeclared": (DECISION, None),
    # The stage agent's harness refusal: a refire reproduces it, so the permission is the user's.
    "stage_agent_refused": (DECISION, None),
    "executor_null_reply": (MECHANICAL, "halt-record-carries-refire-next-action"),
    # The halt record commit withholds a product path: the run's landing carries the product, and the record commit keeps docs only.
    "halt-record-commit-refuses-product-path": (MECHANICAL, "land-carries-product-paths"),
    # An empty test verdict: the pause kinds above (co_tenant_*, test_infra_failure, collection failure) carry the remedy; the residual retests.
    "test_verdict_empty": (MECHANICAL, "landing-runs-targeted-retest"),
    "land-deadline": (MECHANICAL, "refire-resumes-kept-work"),
    # stop_halt: a run stop that left no halt marker; stop_next_action carries the same-sizing refire the owner runs.
    "emit-deadline": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "emit-receipt-unverified": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "unmarked-stage-stop": (MECHANICAL, "halt-record-carries-refire-next-action"),
    "gate-parked": (MECHANICAL, "resume-queue-relands"),
    "closure_unresolved": (DECISION, None),
}

#: Class label of a kind whose continuing would do irreversible harm or commit an unasked direction.
#: These kinds stay DECISION rows in HALT_REMEDY (the shape guard pins that table's two classes).
IRREVERSIBLE = "irreversible"

#: kind -> the harm that makes continuing wrong. A halt of one of these kinds may reach the EM.
IRREVERSIBLE_KINDS: dict[str, str] = {
    # Direction-class: only the PM/APM can answer; proceeding unasked spends the run on the wrong scope.
    "room": "route is room-owned: scope/shape needs the PM or G-EM",
    "touchpoint": "exit criterion unaccepted: a run without one has no stop to be judged against",
    "split": "xl_exit split: the bundle becomes sibling runs, a scope decision",
    "misaligned": "EM-stated size M or below met an engine size of XL or XXL: which size governs is the PM's or G-EM's call",
    "research": "research sizing: the fire entry, not this run, owns it",
    "design-review": "design approval is the PM's recorded ruling",
    "objective_calibration": "objective calibration needs the PM's ruling",
    "objective_impossible": "objective judged impossible: continuing spends on an unreachable end",
    "objective_escalated": "objective escalated to the PM",
    # External or terminal-verdict: the halt is the run's true end state.
    "usage_limit": "third-party quota exhausted: no engine remedy exists",
    "family_cli_failure": "family CLI auth or launch failed: a login renewal is a human act",
    "review_blocked": "review blocked the code: landing it is shipping rejected work",
    "review_floor": "review floor unmet: landing it is shipping unreviewed work",
    "criterion_not_met": "exit criterion unmet: continuing claims a false completion",
    "delivery_fail": "delivery failed: the deliverable is not deliverable",
    # Data-loss / clobber.
    "peer-contested": "overwrites a peer's uncommitted edit: data loss",
    "deleted": "restores or removes a deleted path: data loss",
    "out-of-worktree": "writes outside the worktree",
    "halt-on-run-owned-merge": "resolves a merge over run-owned history unasked: history rewrite",
    "provider_refusal": "the provider's safety filter refused the turn: a refire re-dispatches it, and rewording or re-routing it is the PM's call",
    # Unverifiable claims: continuing ships docs whose citations were never checked against the corpus.
    "rag_corpus_down": "code-index corpus down: the docs-check cannot back citations; continuing ships them unchecked",
    "project_rag_unused": "legacy halt, no longer raised (flag only): gated agents made no project-rag call, so the findings skipped the code index; refire after they call it",
    "project_rag_not_serving": "project-rag is not serving: agents cannot ground UE work; restore it, then refire",
    "ue_corpus_gap": "the ue-addon corpus answered empty for the run's UE queries: the knowledge is missing; index it, then refire",
    HALT_UE_RETRIEVAL_MISSING: "legacy halt, no longer raised (flag only): a UE-declared run made no UE-corpus retrieval: its UE claims rest on ungrounded knowledge; refire with agents that query the corpus",
    HALT_UE_RETRIEVAL_CHECK_FAILED: "the research gate denied agents of a UE run: the retrieval check never passed; fix the gate cause, then refire",
    HALT_PROJECT_RAG_OUTAGE_REPORTED: "an agent reported a project-rag outage during a UE run: the corpus was not served; restore it, then refire",
    HALT_UE_PHASE_RETRIEVAL_MISSING: "legacy halt, no longer raised (flag only): a required phase (sizing, planning or review) of a UE run made no UE-corpus retrieval: that phase ran ungrounded; refire with its agents querying the corpus",
    "citation_unbacked": "docs-check found citations the corpus does not back: continuing ships unbacked claims",
    "exec_refused": "the harness refused the scout's sizing-assemble exec: a refire reproduces the refusal, and the permission is the user's",
    "judge_missing": "the run concluded with no exit-criterion judge verdict: continuing claims a completion no judge read",
    "ledger_rows_unstarted": "live ledger rows were never dispatched: landing claims requirements complete that no one executed",
    "research_belt": "a declared research-belt agent could not do its job: continuing plans or lands UE work from model memory, unchecked against the research",
    # Direction-class: the answer rewrites the sizing's or plan's own scope, which no engine step owns.
    "nothing-executable": "the bound plan's spine derives zero dispatchable rows: a refire re-derives the same spine, and dispatching anyway claims rows complete that no one executed",
    "test_runner_undeclared": "no declared test runner covers the JS/TS target: the declaration to add is the user's, and a refire alone re-halts",
    "exact_tests_drift": "a leg was handed a test outside the run's exact test list: a retest hits the same drift, and the list is the PM's to change",
    "stage_agent_refused": "the harness refused the stage agent: a refire reproduces the refusal, and the permission is the user's",
    "closure_unresolved": "the closure imports names no halted run supplies: landing it ships code whose imports do not resolve",
    "cross_repo_owner_red": "the owner repo's own tests are red or ran none for this footprint: a refire re-derives the same empty home selection, and routing the change would hand the owner EM a red footprint",
    "plan-not-continuable": "the sizing cites an ended or missing plan: resuming it revives finished work, and dropping the `plan:` edge rewrites the sizing's scope",
    # A human answer or act is owed; no engine step supplies it.
    "stop_rule": "the run met its own stop rule: a restart meets the same stop, so the EM's answer is what changes the outcome",
    "needs_context": "a leg lacks context only a human can supply: proceeding guesses it",
    "incomplete": "a coordination delivery was held, refused or unanswered: continuing claims a message nobody received",
    "test_relay_hook_denied": "a hook denied the test relay: a refire reproduces the denial, and the permission is the user's",
    "driver_exited_unstaged": "the fire exited before staging: with no resolvable sizing, abandoning the run is the owner's call",
    # Landed state: the commit stands and cannot be un-landed by a refire.
    "post_land_tripwire_red": "a tripwire the land skipped went red on the landed sha: the commit stands, and continuing builds on a sha a guard flagged",
}

#: Pause kind -> the `pause_resume` predicate that says its recorded cause has cleared. A pause kind absent
#: here never auto-resumes: it stays surfaced.
CAUSE_CLEARED: dict[str, str] = {
    **{k: "retest-green" for k in (
        "targeted-tests-failed", "ledger-unmet-acceptance-red", "test_infra_failure", "export_missing_imports", "test_leg_receipt_missing", "review-reverify-failed",
        "review-reverify-indeterminate", "indeterminate", "test-verdict-names-no-failure", "test-leg-timed-out", "test-leg-indeterminate", "tests_not_run",
        "review_blocked-foreign_red", "review_blocked-failing_test", "run_owned_collection_failure",
    )},
    **{k: "co-tenant-gone" for k in ("co_tenant_wait", "co_tenant_dependency", "uncommitted_foreign_dependency")},
    "mirror_busy": "mirror-slot-free",
    **{k: "head-moved" for k in ("stale-retest-freshness", "deleted")},
    "peer-contested": "co-tenant-gone",
    "usage_limit": "usage-window-reset",
    **{k: "human-answer-recorded" for k in (
        "room", "touchpoint", "split", "misaligned", "design-review", "objective_calibration",
        "objective_escalated", "plan-not-continuable", "nothing-executable",
        # A restart meets the same stop: the EM's answer is what changes the outcome.
        "objective_impossible", "needs_context", "stop_rule", "provider_refusal", "stage_agent_refused",
        "out-of-worktree", "halt-on-run-owned-merge",
    )},
    # `research` is absent on purpose: its handoff is routing the fire entry owns, never a human answer.
}

#: kind -> the PM ruling that keeps it a refusal. Never a recoverable debt; the stop_after refusal is the only one.
PM_RULED_KEEPER: dict[str, str] = {
    "stop_after-refusal": (
        "docs/plans/2026-10-28-refuse-stop-after-in-engine-ask.md: PM, 'why would we want to support bringing "
        "back in the behaviors that workflows are there to prevent?'"
    ),
}

#: Recoverable DECISION kinds, kind -> emitting module. Empty: a new recoverable halt kind is MECHANICAL above.
RECOVERABLE_DEBT: dict[str, str] = {}


def is_mechanical(kind: str) -> bool:
    """True when `kind` is classified mechanical; an unclassified kind is False (the guard test refuses it)."""
    return HALT_REMEDY.get(kind, (DECISION, None))[0] == MECHANICAL


_TEST_ID_RE = re.compile(r"^[^\s:]+\.py::\S+$|^[^\s:]+\.test\.m?js(::\S+)?$")

REVIEW_BLOCKED_FAILING_TEST = "review_blocked-failing_test"


def review_blocked_kind(halted: dict) -> str:
    """The HALT_REMEDY key of a `review_blocked` halted record.

    `review_blocked-failing_test` when it carries blocking items and every one is a failing test id
    (`path.py::name` or a node-test file); otherwise `review_blocked`, which stays a DECISION halt.
    """
    items = halted.get("blocking_items")
    if halted.get("halted") != "review_blocked" or not isinstance(items, list) or not items:
        return "review_blocked"
    for item in items:
        ident = item.get("id") if isinstance(item, dict) else item
        if not isinstance(ident, str) or not _TEST_ID_RE.match(ident.strip()):
            return "review_blocked"
    return REVIEW_BLOCKED_FAILING_TEST


_WRAPPER_KINDS = ("commit", "ledger-check")
#: A reason's opening words -> the kind they name, where the words are not the kind's own spelling.
_REASON_OPENINGS = (
    (re.compile(r"criterion[ _]not_met\b"), "criterion_not_met"),
    (re.compile(r"review blocked\b(?! by \d+ failing test)"), "review_blocked"),
)
_REASON_KIND_RE = re.compile(r"(?:land-not-landed: |refused: |refusal: )?([A-Za-z][\w-]*)(?=:|\s|$)")


def wrapped_kind(halted: dict) -> str:
    """The HALT_REMEDY key a halted record is classed by.

    A `commit` or `ledger-check` halt only says where the run stopped: when its reason opens with an irreversible
    kind, that kind wins. The match is on the opening words, since a reason also quotes file names and row text."""
    kind = halted.get("halted")
    if kind == "review_blocked":
        return review_blocked_kind(halted)
    reason = halted.get("reason")
    if kind not in _WRAPPER_KINDS or not isinstance(reason, str):
        return kind if isinstance(kind, str) else ""
    text = reason.strip()
    for opening, inner in _REASON_OPENINGS:
        if opening.match(text):
            return inner
    named = _REASON_KIND_RE.match(text)
    return named.group(1) if named and is_irreversible(named.group(1)) else kind


def is_irreversible(kind: str) -> bool:
    """True when `kind` is in IRREVERSIBLE_KINDS: a halt of it may reach the EM."""
    return kind in IRREVERSIBLE_KINDS


def remedy_or_halt(
    kind: str,
    attempt_fn: Callable[[int], Any],
    halt_fn: Callable[[Sequence[str]], Any],
    cleared: Optional[Callable[[Sequence[str]], bool]] = None,
) -> Any:
    """Run `attempt_fn(n)`; return its first non-raising result.

    Every halt site of a mechanical `kind` calls this. A failed attempt is never retried blind: the next attempt
    runs only while `cleared(failures)` returns True (a verified-clearance witness). With no `cleared`, or once
    it returns False, `halt_fn(failures)` runs with one message per failed attempt and its result (or
    exception) is the caller's held halt. No count bounds the attempts.
    """
    if not is_mechanical(kind):
        raise ValueError(f"remedy_or_halt: {kind!r} is not a mechanical halt kind")
    failures: list[str] = []
    n = 0
    while True:
        n += 1
        try:
            return attempt_fn(n)
        except Exception as exc:  # a failed attempt is data for the halt record, not a crash
            failures.append(f"attempt {n}: {type(exc).__name__}: {exc}")
        if cleared is None or not cleared(failures):
            return halt_fn(failures)
