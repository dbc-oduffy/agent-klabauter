"""Names shared by the warp --ask seam: phases, op names, halt kinds, gate verdict, stage manifest.

Signatures implemented in their own modules:
  ask_gate.gate(repo_root: Path, sizing_rel: str, *, writes: Sequence[str] = (),
                 run_id: str | None = None) -> GateVerdict
  ask_stage.stage(repo_root: Path, *, run_id: str, plan_rel: str | None = None,
                  sizing_rel: str | None = None, writes: Sequence[str] = (),
                  ledger_resume: bool = False) -> StageManifest
                  (`ledger_resume=True` admits a spine with zero dispatchable rows, returning a
                  whole manifest with rows [])
  ask_compose.compose_ask_script(*, repo_root: str, prompt: str | None, sizing_rel: str | None,
                  run_id: str, session_id: str | None, baton: dict | None = None,
                  accept_pending: bool = False, em_brief: EmBrief | None = None,
                  stop_after: str | None = None, ask_source: str = "pm") -> str
                  (`baton` = {"path", "deliverable_id"}; the accept phase composes when
                  `accept_pending` or on a raw ask)
  ask_plan_blitz.wrap_stage(plan_blitz_text: str, *, agent_prefix_var: str | None = None)
                  -> tuple[str, list[str]]
  sizing_fire.resumable_plan(sizing, sizing_rel: str, repo_root, arm) -> ResumePlan | None
                  (`ResumePlan` is declared here; a plan with every row landed raises SizingFireRefused
                  unless a ledger-halt pointer names it, then `ResumePlan.ledger` carries the pointer;
                  an all-landed plan with a rulable register row resumes with a synthesised
                  `LedgerHalt(halted=ALL_LANDED_HALT_KIND)`, never written by write_ledger_halt)
  ask_brief.load_em_brief(repo_root, *, brief, brief_file, context=(), session_id="") -> EmBrief | None
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from coordinator_core._settings_home import settings_home_basename

if TYPE_CHECKING:
    from datetime import datetime

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git import call_io_scope
from coordinator_core.ops import _research_contract as _rc
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit.design_route import DESIGN_ROUTE_KEY, ROUTES as DESIGN_ROUTES
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import review_floor
from coordinator_core.ops.dispatch_emit.rag_use import HALT_RAG_CORPUS_DOWN  # noqa: F401  re-export: one kind string
from coordinator_core.ops.dispatch_emit.route_preference import ROUTE_PREFERENCE_FILE, ROUTE_VERDICT_KEY  # noqa: F401  re-export
from coordinator_core.ops.dispatch_emit.run_record_dir import (  # noqa: F401  re-export
    ASK_TEXT_FILE,
    MEASURED_REV_RECORD,
    PHASE_FIELD,
    PM_INTENT_FILE,
    RECORD_DIR_ROOT,
    RELAYED_ASK_FILE,
    RUN_DIR_ROOT,
    RUN_RECORD_FILES,
    RUN_STAGE_FILE,
    SPINE_SUFFIX,
    _contained_child,
    _maybe_junction,
    _record_dir,
)

ASK_PHASES = ("size", "gate", "accept", "plan", "stage", "execute", "review")
#: Serial groups, in run order. "stage" is the title ask_compose no longer composes (no standalone stage agent); the constant remains for `ASK_FALSIFIER_PHASE`.
ASK_STAGE_PHASE = "stage"
ASK_FALSIFIER_PHASE = ASK_STAGE_PHASE
#: The merged tail agent: scoped tests, criterion and ledger verdict, declared docs. Its label
#: and its single phase title; it replaces the "Scoped test run", "Criterion judge", "docs" and
#: "ledger-check" legs.
ASK_VERIFY_LABEL = "verify"
ASK_VERIFY_PHASE = "Verify"
#: Keys the merged leg must return, pinned by `test_ask_contract`; `ask_compose._verify_schema`
#: builds the real schema from its own properties and does not read these tuples. `test` and
#: `judge` are objects holding the first two tuples (their `status` keys collide, so they nest);
#: ledger and docs keys sit at the top level.
ASK_VERIFY_TEST_KEYS = ("status", "summary")
ASK_VERIFY_JUDGE_KEYS = ("status", "observation", "differs_from_baseline", "baseline_output", "roots_read")
ASK_VERIFY_LEDGER_KEYS = ("items", "all_of_pm_ask", "conflicts")
ASK_VERIFY_DOCS_KEYS = ("doc_paths", "note_path", "stale_docs")
ASK_VERIFY_RETURN_KEYS = ("test", "judge", *ASK_VERIFY_LEDGER_KEYS, *ASK_VERIFY_DOCS_KEYS)
OP_ASK_GATE, OP_ASK_STAGE = "dispatch.ask_gate", "dispatch.ask_stage"
HALT_ROOM, HALT_TOUCHPOINT, HALT_REFUSAL = "room", "touchpoint", "refusal"
#: The scout could not resolve a back-reference in the ask from the EM brief or `baton.pm_turns`.
HALT_NEEDS_CONTEXT = "needs_context"
#: plan-blitz returned no usable reviewer verdict; a refire can clear it.
HALT_REVIEWER_UNREADY = "reviewer_unready"
HALT_DEPENDENTS_UNSTARTED = "dependents_unstarted"
#: A resume owes unexecuted code rows and no executor leg was emitted for any of them.
HALT_NO_DISPATCHABLE_EXECUTOR = "no_dispatchable_executor"
#: Sizing-time halt: an EM-stated size of M or below met an engine size of XL or XXL.
HALT_MISALIGNED = "misaligned"
VALID_SIZES = ("XS", "S", "M", "L", "XL", "XXL")
_EM_SMALL_SIZES = frozenset(VALID_SIZES[:3])
_ENGINE_LARGE_SIZES = frozenset(VALID_SIZES[4:])


def size_misaligned(em_size: Optional[str], engine_tshirt: str) -> bool:
    """True only when the EM stated M or below and the engine sized XL or XXL; no EM size never halts."""
    if not isinstance(em_size, str) or not isinstance(engine_tshirt, str):
        return False
    return em_size.strip().upper() in _EM_SMALL_SIZES and engine_tshirt.strip().upper() in _ENGINE_LARGE_SIZES


HALT_SPLIT = "split"

#: The docs-checker cited a example-retrieval-repo or live-editor call the run's transcripts do not show.
HALT_CITATION_UNBACKED = "citation_unbacked"
HALT_RESEARCH = "research"
#: A plugin-declared research-belt agent (pre-planning or end-of-run) matched the run and could not do its job.
HALT_RESEARCH_BELT = "research_belt"
#: `HALT_RESEARCH_BELT` causes: the selected agent is not installed; it started and did not finish; it
#: finished without its output file; the output fails the plugin's validator; the corpus cannot answer.
BELT_CAUSE_AGENT_MISSING = "agent_missing"
BELT_CAUSE_AGENT_FAILED = "agent_failed"
BELT_CAUSE_OUTPUT_MISSING = "output_missing"
BELT_CAUSE_OUTPUT_MALFORMED = "output_malformed"
BELT_CAUSE_KNOWLEDGE_GAP = "knowledge_gap"
#: A UE-repo run at M or above owes both belts and no installed plugin declares (or size-passes) a provider for the slot.
BELT_CAUSE_DECLARATION_MISSING = "declaration_missing"
#: A mandatory end-of-run aligner reported a FINDING or MISS line; at M or above in a UE repo that halts the run.
BELT_CAUSE_ALIGNMENT_FINDING = "alignment_finding"
#: A UE-repo thin or knowledge_gap halt whose research-found envelope does not prove the UE bands were searched.
BELT_CAUSE_UE_BANDS_UNSEARCHED = "ue_bands_unsearched"
#: A skip, not a halt cause (so not in `BELT_CAUSES`): a provider's example-retrieval-repo index was degraded, its owed basis is waived and a thin row stands in.
BELT_SKIP_RAG_DEGRADED = "rag_degraded"
#: Skips, not halt causes: a provider wrote no found file (a thin row stands in), and open commissions over a thin corpus became thin rows.
BELT_SKIP_FOUND_MISSING = "found_missing"
BELT_SKIP_COMMISSION_UNANSWERED = "commission_unanswered"
#: A skip: an open commission answerable from the asking repo became a thin row instead of a `knowledge_gap` halt.
BELT_SKIP_COMMISSION_REPO_LOCAL = "commission_repo_local"
#: A skip: an open commission marked `not_needed` that the plan does not cite became a thin row instead of a `knowledge_gap` halt.
BELT_SKIP_COMMISSION_NOT_NEEDED = "commission_not_needed"
#: The refusal cause when a commission is marked `not_needed` but the plan names it.
COMMISSION_DEPENDED_ON = "commission_depended_on"
#: Halt text for research commissions still open (a `research_leg` reply or a `knowledge_gap` halt). The
#: found material behind it is valid, so a refire reuses it rather than re-running the belt.
BELT_COMMISSIONS_OPEN = "research belt commissions still need answers"
BELT_COMMISSIONS_UNANSWERED = "the research leg left commissions unanswered"
BELT_CAUSES = (
    BELT_CAUSE_AGENT_MISSING,
    BELT_CAUSE_AGENT_FAILED,
    BELT_CAUSE_OUTPUT_MISSING,
    BELT_CAUSE_OUTPUT_MALFORMED,
    BELT_CAUSE_KNOWLEDGE_GAP,
    BELT_CAUSE_DECLARATION_MISSING,
    BELT_CAUSE_ALIGNMENT_FINDING,
    BELT_CAUSE_UE_BANDS_UNSEARCHED,
)
#: Raised by the ask script when an ask_stage refusal starts with design_route.STAGE_REFUSAL_PREFIX;
#: the PM's recorded design_approval clears it.
HALT_DESIGN_REVIEW = "design-review"
#: Halt kind of a run revised to stop after a phase: a clean terminal that commits the run artifacts.
HALT_PARKED = "parked"
STOP_AFTER_PLAN = "plan"
#: The `stop_after` value that clears a recorded stop on a resume; the only value besides `STOP_AFTER_PLAN`.
STOP_AFTER_CLEAR = "none"
#: Halt-record field of a parked halt written for a run sized XS: it has no plan, and its marker is not used up by a plain refire.
SIZED_XS_FIELD = "sized_xs"
SIZED_XS_REASON = "sized XS, so there is no plan to stop after; nothing was built"
#: The one name for a stop-after phase: the engine-ask `args` key, the `asks[i]` key, the emit param
#: and the slice sizing's `em_analysis` key. `STOP_AFTER_PLAN` stops; `STOP_AFTER_CLEAR` clears.
STOP_AFTER_KEY = "stop_after"
_PARKED_NEXT_ACTION_HEAD = "Plan landed: "
_PARKED_NEXT_ACTION_TAIL = "; the sizing stages and runs it, no baton needed."
_PARKED_NEXT_ACTION_NO_PLAN = "No plan landed; nothing was built. The sizing refire continues the run."


def parked_next_action(plan_rel: str | None) -> str:
    """The `next_action` of a parked halt: the sizing refire that stages the landed plan (certified or not, the stage gates decide).

    With no plan path it says no plan landed and nothing was built."""
    if not plan_rel:
        return _PARKED_NEXT_ACTION_NO_PLAN
    return f"{_PARKED_NEXT_ACTION_HEAD}{plan_rel}{_PARKED_NEXT_ACTION_TAIL}"


_SIZED_XS_DETAIL = (
    "This call clears stop_after=plan and continues the same run; a plain refire halts again, because an XS run writes no plan to stop after."
)


def sized_xs_refire_next_action(*, run_id: str, sizing_rel: str, writes: Sequence[str] = ()) -> dict:
    """The refire envelope of a sized-XS parked halt: its call and `stop_after` key carry `STOP_AFTER_CLEAR`.

    `writes` ride in the call args when non-empty, so the continuing XS run keeps its footprint."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    args = f'"sizing": {json.dumps(sizing_rel)}, "{RESUME_RUN_ID_ARG}": {json.dumps(run_id)}'
    if writes:
        args += f', "writes": {json.dumps(list(writes))}'
    call = f'Workflow({{name: "coordinator:engine-ask", args: {{{args}}}}})'
    return halt_refire.refire_next_action(
        call=call,
        run_id=run_id,
        sizing=sizing_rel,
        halted=HALT_PARKED,
        detail=_SIZED_XS_DETAIL,
        stop_after=STOP_AFTER_CLEAR,
    )


def park_discharged(halt: Mapping[str, Any]) -> bool:
    """True when `halt` is a parked halt that its marker is used up by: a sized-XS halt stays stopped until the caller clears it."""
    return halt.get("halted") == HALT_PARKED and halt.get(SIZED_XS_FIELD) is not True


#: Halt-record field of a parked halt: the blocker run ids a stage-wait park waits on (a list), or
#: `{stop_after: plan}` for a PM-requested stop that nothing resumes by itself.
HALT_WAITS_ON_FIELD = "waits_on"
_STAGE_WAIT_DETAIL = "The engine resumes this run when {blockers} ends (run_token._wake_stage_waiters spools the refire for the owner session's hook to launch). Check: dispatch.stage_wait_status {check}; while it reads 'wake spooled, not started', run the start_call it prints; without one, start with dispatch.resume_paused {check}, then Workflow with the script_path and fire_args it returns."


def parked_waits_on_reason(waits_on: object) -> str:
    """The `reason` of a parked halt whose marker was written without one, named by what it waits on."""
    if isinstance(waits_on, list) and waits_on:
        return "parked: stage-wait: writes overlap live run " + ", ".join(str(b) for b in waits_on) + "; parked until it lands"
    return "parked after plan: stop_after=plan"


def parked_waits_on_detail(waits_on: object, plan_rel: str | None, run_id: str) -> str:
    """The human `detail` of a parked refire envelope: a stage-wait names its blockers and the call that starts
    `run_id`, a stop-after park names the plan.
    `run_id` is the parked run the status check names."""
    if isinstance(waits_on, list) and waits_on:
        check = json.dumps({"run_id": run_id})
        return _STAGE_WAIT_DETAIL.format(blockers=", ".join(str(b) for b in waits_on), check=check)
    return parked_next_action(plan_rel)


def parked_next_action_js(plan_expr: str) -> str:
    """A JS expression rendering `parked_next_action` over the runtime variable `plan_expr`."""
    return (
        f"({plan_expr} ? {json.dumps(_PARKED_NEXT_ACTION_HEAD)} + {plan_expr} + {json.dumps(_PARKED_NEXT_ACTION_TAIL)}"
        f" : {json.dumps(_PARKED_NEXT_ACTION_NO_PLAN)})"
    )


#: The engine-ask `args` key a refire carries: the halted run it resumes, resolved before the sizing lookup.
RESUME_RUN_ID_ARG = "resume_run_id"


def refire_next_action_for(halted: str, *, run_id: str, sizing_rel: str, detail: str) -> dict:
    """The `next_action` envelope of a `halted` halt that the run itself remedies: one engine-ask refire, no hand step.

    Used by `dependents_unstarted` (the refire runs the held dependents) and `parked` (the refire stages past
    the consumed stop-after marker); the halt record carries it so the refire resumes the work kept.
    """
    from coordinator_core.ops.dispatch_emit import halt_refire

    call = (
        f'Workflow({{name: "coordinator:engine-ask", args: {{"sizing": {json.dumps(sizing_rel)}, '
        f'"{RESUME_RUN_ID_ARG}": {json.dumps(run_id)}}}}})'
    )
    return halt_refire.refire_next_action(call=call, run_id=run_id, sizing=sizing_rel, halted=halted, detail=detail)


def parked_refire_next_action(plan_rel: str | None, *, run_id: str, sizing_rel: str) -> dict:
    """The refire envelope of a parked halt: continues past the plan, `parked_next_action` kept as its detail."""
    return refire_next_action_for(HALT_PARKED, run_id=run_id, sizing_rel=sizing_rel, detail=parked_next_action(plan_rel))


#: The revise form that releases a PARTIAL holder's dependents on the refire.
ACCEPT_PARTIAL_FORM = "workflow.revise run_id={run_id} accept_partial=[{{chunk, reason}}]"


#: The halt-record key carrying the holder fingerprint a refire compares against.
HOLDER_FINGERPRINT_FIELD = "holder_fingerprint"


def holder_fingerprint(row: Mapping[str, Any], discharged: Mapping[str, Any] | None, landed_sha: str | None) -> str:
    """sha256 hex of a holding row's release state: status, em-discharge entry, landed commit and sorted writes.

    The evidence count is deliberately not an input: an evidence-append releases no hold, so counting it
    would re-admit the refire that halts the same way."""
    writes = row.get("writes")
    state = {
        "status": row.get("status", row.get("disposition")),
        "em_discharge": dict(discharged) if isinstance(discharged, Mapping) else discharged,
        "landed": landed_sha or None,
        "writes": sorted(str(w) for w in writes) if isinstance(writes, (list, tuple)) else [],
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def dependents_unstarted_refire_next_action(
    reason: str, *, run_id: str, sizing_rel: str, owed: Mapping[str, str] = {}
) -> dict:
    """The refire envelope of a held-dependents halt: the refire starts the dependents the hold left unstarted.

    The detail names `ACCEPT_PARTIAL_FORM`: a PARTIAL holder the EM accepts through it stops holding.
    `owed` maps each holding chunk to the act the EM owes; the detail names each act and its em-discharge call."""
    detail = f"{reason}; to start them over a PARTIAL holder: {ACCEPT_PARTIAL_FORM.format(run_id=run_id)}, then re-fire"
    if owed:
        acts = "; ".join(f"{cid}: {act} then plan.tasks.mutate em-discharge {cid}" for cid, act in sorted(owed.items()))
        detail = f"{reason}; owed: {acts}; then re-fire (a re-fire before the holder changes is refused)"
    return refire_next_action_for(HALT_DEPENDENTS_UNSTARTED, run_id=run_id, sizing_rel=sizing_rel, detail=detail)


#: A row reply line saying its writes were already in the tree and it made no edit; matched per line.
ALREADY_SATISFIED_LINE_RE = re.compile(
    r"^[\s>*_`#-]*(?:already[ -]satisfied\b|(?:writes|hunks|edits|changes)\b[^\n]{0,60}\balready (?:in|present in|landed in) (?:the )?(?:tree|worktree|head)\b"
    r"|no edits?\b[^\n]{0,40}\b(?:needed|made|required)\b|nothing to (?:change|edit|do)\b[^\n]{0,60}\balready\b)",
    re.IGNORECASE,
)
#: A line that voids an already-satisfied claim: the row still owes an edit or a check is red.
ALREADY_SATISFIED_REFUSAL_RE = re.compile(r"\b(?:still (?:owed|red|failing)|failing test|FAILED?\b|not satisfied)")
#: Reason the engine records when it releases the dependents of an already-satisfied holder.
ALREADY_SATISFIED_REASON = "writes already satisfied in the tree; no edit was needed"


def row_already_satisfied(report: object) -> bool:
    """True when a non-DONE row reply says its declared writes were already in the tree with no edit made.

    Such a holder delivered its row; it never holds its dependents. A reply that names edits it still
    owes, or a failing check, is not satisfied: any line reading BLOCKED/FAIL beyond the status word refuses."""
    if not isinstance(report, str) or not report.strip():
        return False
    lines = report.splitlines()
    if not any(ALREADY_SATISFIED_LINE_RE.match(line) for line in lines):
        return False
    return not any(ALREADY_SATISFIED_REFUSAL_RE.search(line) for line in lines)


def already_satisfied_js_regexes() -> tuple[str, str]:
    """`(claim, refusal)` JS regex literals of the already-satisfied predicate, so the composed script
    judges a holder reply by the same patterns `row_already_satisfied` does; flags `im` match per line."""
    def lit(rx: "re.Pattern[str]") -> str:
        return "/" + rx.pattern.replace("/", "\\/") + "/im"

    return lit(ALREADY_SATISFIED_LINE_RE), lit(ALREADY_SATISFIED_REFUSAL_RE)


def satisfied_holders_accepted(replies: Mapping[str, object]) -> dict[str, str]:
    """`{chunk: reason}` for each holder in `replies` whose reply `row_already_satisfied`; the engine's own
    `accept_partial` seed, so its dependents start without an EM `workflow.revise`."""
    return {str(cid): ALREADY_SATISFIED_REASON for cid, reply in replies.items() if row_already_satisfied(reply)}


#: A requirements.md row heading (`## <id> (<origin>)`) or revise-note head (`<run> N<k> at <time>:`).
_REQ_ROW_HEAD_RES = (re.compile(r"^## (\S+) \("), re.compile(r"^\S+ (N\d+) at \S+:\s*$"))
#: Characters of a requirement's first line a halt names.
REQUIREMENT_LINE_CHARS = 200


def requirement_first_lines(repo_root: Path, run_id: str) -> dict[str, str]:
    """`{row id: first line of its quoted text}` read from the run's own `requirements.md`; `{}` when the file
    is absent, unreadable or the run id unsafe. Never raises: the ledger leg falls back to the register's text."""
    try:
        text = (record_dir(Path(repo_root), run_id) / "requirements.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    out: dict[str, str] = {}
    row_id: Optional[str] = None
    for line in text.splitlines():
        head = next((m for m in (rx.match(line) for rx in _REQ_ROW_HEAD_RES) if m), None)
        if head:
            row_id = head.group(1)
        elif row_id and line.startswith(">"):
            out.setdefault(row_id, line[1:].strip()[:REQUIREMENT_LINE_CHARS])
            row_id = None
    return out


def requirement_line(repo_root: Path, run_id: str, row_id: str, item_text: object = "") -> str:
    """The requirement text a ledger halt names for `row_id`: the verify item's own text, else the run's
    `requirements.md`; '' only when neither carries it."""
    own = str(item_text or "").strip().splitlines()
    if own and own[0].strip():
        return own[0].strip()[:REQUIREMENT_LINE_CHARS]
    return requirement_first_lines(repo_root, run_id).get(row_id, "")


#: Record-dir file holding a run's revised stop-after phase.
STOP_AFTER_FILE = "stop-after.json"
#: The run.json keys linking a run to the run it descends from.
LINEAGE_KEYS = ("resumes_ask", "resumed_from", "reserved_parent", "chain_parent")
_LINEAGE_MAX_DEPTH = 16


def write_stop_after_marker(dir_: Path, stop_after: str, sender: object = None) -> dict:
    """Atomically write `STOP_AFTER_FILE` into `dir_`; the one writer of the marker. Returns the marker."""
    from datetime import datetime, timezone

    who = " ".join(sender.split()) if isinstance(sender, str) else ""
    marker = {
        "stop_after": stop_after,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": who or None,
    }
    atomic_write_bytes(
        Path(dir_) / STOP_AFTER_FILE, (json.dumps(marker, sort_keys=True) + "\n").encode("utf-8"), preserve_mode=False
    )
    return marker


def stop_after_plan_live(dir_: Path) -> bool:
    """True when `dir_` holds a `stop_after=plan` marker that its pass has not already outlived.

    A marker written after the pass staged (`run-stage.json` `staged_at` earlier than the marker's
    `at`) is stale: the pass moved past planning, so a refire never inherits it. A marker with no `at`,
    or a pass with no `staged_at` (never staged, or staged before the stamp existed), is live.
    The compare is strict at second granularity: a marker written in the same second as staging stays
    live, and a marker deliberately re-armed after the pass staged is ignored."""
    marker = _read_json_object(Path(dir_) / STOP_AFTER_FILE) or {}
    if marker.get(STOP_AFTER_KEY) != STOP_AFTER_PLAN:
        return False
    at = marker.get("at")
    staged_at = (_read_json_object(Path(dir_) / RUN_STAGE_FILE) or {}).get("staged_at")
    return not (isinstance(at, str) and isinstance(staged_at, str) and at > staged_at)


#: Edges that continue a run's own work (a refire, a reserved-id bind): an ancestor reached through one that
#: already recorded its park has discharged its marker. `chain_parent` is a handoff and never discharges.
_RESUME_KEYS = ("resumes_ask", "resumed_from", "reserved_parent")
#: Record-dir file of a run emitted without `stop_after` over an ancestor whose live marker it does not resume:
#: `stop_after_source` follows no resume edge out of that run, so the park is not inherited at stage time either.
RESUME_PARK_CUT_FILE = "stop-after-resume-cut.json"
#: `halted.json` `status` of a halt a later fire resumed: past a cut such an ancestor still arms its live marker.
_HALT_STATUS_RESUMED = "resumed"


def write_resume_park_cut(root: Path, run_dir: Path) -> bool:
    """Write `RESUME_PARK_CUT_FILE` into `run_dir` when its lineage holds an inherited live marker; True when written.

    Called for a fire whose effective stop_after is None: whatever marker `stop_after_source` still finds
    through a resume edge is one this fire did not resume, so the cut keeps it from parking the run later."""
    if _park_cut_kind(Path(run_dir)) == _CUT_CLEAR:
        return False
    source = stop_after_source(root, Path(run_dir).name)
    if not source or not source["inherited"]:
        return False
    atomic_write_bytes(Path(run_dir) / RESUME_PARK_CUT_FILE, b'{"cut": "resume"}\n', preserve_mode=False)
    return True


_CUT_CLEAR = "clear"


def _park_cut_kind(dir_: Path) -> Optional[str]:
    """The `cut` value of `dir_`'s `RESUME_PARK_CUT_FILE` ("resume" or `_CUT_CLEAR`); None when no cut file is there.

    A cut file that is present but unreadable counts as the resume cut."""
    path = Path(dir_) / RESUME_PARK_CUT_FILE
    if not path.is_file():
        return None
    cut = (_read_json_object(path) or {}).get("cut")
    return _CUT_CLEAR if cut == _CUT_CLEAR else "resume"


def write_stop_after_clear(root: Path, run_dir: Path) -> None:
    """Record that the caller cleared the stop on `run_dir`: drop the run's own marker and write the clear cut.

    `stop_after_source` then finds no ancestor marker for the run, over any edge; a later revise that writes a
    fresh marker re-arms the run's own stop. `root` is the repo root the run is recorded under."""
    (Path(run_dir) / STOP_AFTER_FILE).unlink(missing_ok=True)
    atomic_write_bytes(Path(run_dir) / RESUME_PARK_CUT_FILE, b'{"cut": "clear"}\n', preserve_mode=False)


def stop_after_cleared(root: Path, run_id: str) -> bool:
    """True when `run_id`, or a run it resumes (`_RESUME_KEYS`, depth-bounded, cycle-safe), carries the clear cut."""
    seen: set[str] = set()
    frontier = [run_id]
    for _ in range(_LINEAGE_MAX_DEPTH):
        nxt: list[str] = []
        for rid in frontier:
            if not isinstance(rid, str) or not rid or rid in seen:
                continue
            seen.add(rid)
            try:
                dir_ = record_dir(root, rid)
            except ValueError:
                continue
            if _park_cut_kind(dir_) == _CUT_CLEAR:
                return True
            run = _read_json_object(dir_ / "run.json") or {}
            nxt.extend(v for k in _RESUME_KEYS if isinstance(v := run.get(k), str))
        if not nxt:
            return False
        frontier = nxt
    return False


def stop_after_source(root: Path, run_id: str) -> Optional[dict]:
    """The nearest live `stop_after=plan` marker on `run_id` or an ancestor (`LINEAGE_KEYS` in run.json,
    depth-bounded, cycle-safe), as `{run_id, from, inherited}`; None when none arms a park. `from` is the
    marker's recorded sender ("" when none); `inherited` is False only for the run's own marker. An ancestor
    reached through a resume edge whose `halted.json` records `HALT_PARKED` has discharged its marker and
    contributes neither it nor its own ancestry. A run carrying `RESUME_PARK_CUT_FILE` drops a resume-edge
    ancestor that no fire resumed (halt status not `resumed`); a resumed ancestor with a live marker still arms. A run carrying
    the clear cut (`write_stop_after_clear`) contributes only its own live marker and no ancestor over any edge. A sized-XS halt
    (`park_discharged` False) does not discharge its marker. An unsafe or unknown run id contributes nothing."""
    seen: set[str] = set()
    frontier: list[tuple[str, bool, bool]] = [(run_id, False, False)]
    for depth in range(_LINEAGE_MAX_DEPTH):
        nxt: list[tuple[str, bool, bool]] = []
        for rid, via_resume, past_cut in frontier:
            if not isinstance(rid, str) or not rid or rid in seen:
                continue
            seen.add(rid)
            try:
                dir_ = record_dir(root, rid)
            except ValueError:
                continue
            halt = _read_json_object(dir_ / "halted.json") or {}
            if via_resume and park_discharged(halt):
                continue
            if past_cut and halt.get("status") != _HALT_STATUS_RESUMED:
                continue
            if stop_after_plan_live(dir_):
                sender = (_read_json_object(dir_ / STOP_AFTER_FILE) or {}).get("from")
                return {"run_id": rid, "from": sender if isinstance(sender, str) else "", "inherited": depth > 0}
            cut_kind = _park_cut_kind(dir_)
            if cut_kind == _CUT_CLEAR:
                continue
            run = _read_json_object(dir_ / "run.json") or {}
            cut = cut_kind is not None
            nxt.extend(
                (v, k in _RESUME_KEYS, cut and k in _RESUME_KEYS) for k in LINEAGE_KEYS if isinstance(v := run.get(k), str)
            )
        if not nxt:
            return None
        frontier = nxt
    return None


def lineage_stop_after(root: Path, run_id: str) -> Optional[str]:
    """`STOP_AFTER_PLAN` when `stop_after_source` finds a live marker for `run_id`; else None."""
    return STOP_AFTER_PLAN if stop_after_source(root, run_id) else None


def with_lineage_stop_after(root: Path, run_id: str, next_action: Any) -> Any:
    """`next_action` stamped with `stop_after` when it is an engine-ask refire/replan envelope without one and
    `lineage_stop_after(root, run_id)` is plan; any other value comes back unchanged. Returns a copy; idempotent."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    if (
        not isinstance(next_action, dict)
        or next_action.get("kind") not in (halt_refire.REFIRE_KIND, halt_refire.REPLAN_KIND)
        or next_action.get("op") != halt_refire.OP_ENGINE_ASK
        or next_action.get(halt_refire.STOP_AFTER_ENVELOPE_KEY)
        or not isinstance(next_action.get("call"), str)
    ):
        return next_action
    stop_after = lineage_stop_after(root, run_id)
    if not stop_after:
        return next_action
    return {
        **next_action,
        "call": halt_refire.call_with_stop_after(next_action["call"], stop_after),
        halt_refire.STOP_AFTER_ENVELOPE_KEY: stop_after,
    }


#: Record-dir file holding a run's revised premise-check base ref.
BASE_REF_FILE = "base_ref.json"
_BASE_REF_RUN_STAMP = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}")


def write_base_ref_marker(dir_: Path, ref: str, sender: object = None) -> dict:
    """Atomically write `BASE_REF_FILE` into `dir_`; the one writer of the marker. Returns the marker."""
    from datetime import datetime, timezone

    who = " ".join(sender.split()) if isinstance(sender, str) else ""
    marker = {
        "base_ref": ref,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": who or None,
    }
    atomic_write_bytes(
        Path(dir_) / BASE_REF_FILE, (json.dumps(marker, sort_keys=True) + "\n").encode("utf-8"), preserve_mode=False
    )
    return marker


def read_json_object_direct(path: Path) -> dict | None:
    """The JSON object in `path`, read on the calling thread; None when absent, unreadable, over
    `JSON_READ_MAX_BYTES`, malformed or not an object. For a caller whose own deadline already
    bounds a stalled read: `_read_json_object` hands every read to a worker thread, which costs
    a GIL handoff per file. Reads at most the file's own size: a `read(JSON_READ_MAX_BYTES + 1)`
    allocates the whole cap per call."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import JSON_READ_MAX_BYTES

    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > JSON_READ_MAX_BYTES:
                return None
            data = handle.read(size + 1)
    except OSError:
        return None
    return None if len(data) > JSON_READ_MAX_BYTES else _json_object_from_bytes(data)


def read_base_ref(dir_: Path, reader=None) -> Optional[str]:
    """The non-blank `base_ref` of `dir_`'s `BASE_REF_FILE`; None when absent or malformed.
    `reader` replaces the bounded `_read_json_object`."""
    ref = ((reader or _read_json_object)(Path(dir_) / BASE_REF_FILE) or {}).get("base_ref")
    return ref.strip() if isinstance(ref, str) and ref.strip() else None


def run_base_ref(root: Path, sizing_rel: object, reader=None) -> Optional[str]:
    """The base ref ruled for `sizing_rel`: the `read_base_ref` of the newest run of that sizing that
    carries a marker, any status (an in-flight run a revise reached, or a refire's predecessor), walking
    past newer marker-less runs so a second refire keeps the ruling. When no run carries a marker, the
    full-sha `run_base_sha` the newest run of that sizing that recorded one (run.json, else halted.json): a refire
    checks premises at the base its predecessor began from, not the tree holding the run's own fix. Runs
    are the `ask-<stamp>` and `warp-<stem>-<stamp>` dirs under `RECORD_DIR_ROOT` whose run.json (else
    halted.json) names the sizing. One directory listing, file reads only, no git spawn; None when no
    run carries a marker or a recorded base. `reader` replaces the bounded `_read_json_object` for
    every file read (`read_json_object_direct`)."""
    if not isinstance(sizing_rel, str) or not sizing_rel.strip():
        return None
    read = reader or _read_json_object
    norm = PurePosixPath(sizing_rel.strip().replace("\\", "/")).as_posix()
    stem = PurePosixPath(norm).stem
    dated = re.match(r"(\d{4})-(\d{2})-(\d{2})", stem)
    if dated is None:
        return None
    floor = "".join(dated.groups())
    warp = Path(root) / RECORD_DIR_ROOT
    warp_prefix = f"warp-{stem}-"
    from coordinator_core.ops.dispatch_emit import halted_run as hr

    stamped = []
    for n in hr.bound_runs(Path(root), norm):
        if n.startswith("ask-") and n[4:12] >= floor:
            stamped.append((n[4:], n))
        elif n.startswith(warp_prefix) and _BASE_REF_RUN_STAMP.fullmatch(n[len(warp_prefix):]):
            stamped.append((n[len(warp_prefix):], n))
    recorded = None
    for _, name in sorted(stamped, reverse=True):
        if not safe_id(name):
            continue
        for marker in ("run.json", "halted.json"):
            record = read(warp / name / marker) or {}
            named = record.get("sizing_rel")
            if isinstance(named, str):
                if PurePosixPath(named.replace("\\", "/")).as_posix() == norm:
                    ref = read_base_ref(warp / name, reader)
                    if ref is not None:
                        return ref
                    if recorded is None:
                        recorded = _recorded_run_base(warp / name, record, reader)
                break
    return recorded


UNCOMMITTED_NOT_LANDED = "uncommitted, not landed"


def premise_ref(root: Path, sizing_rel: object, reader=None) -> str:
    """The ref a premise check resolves against: `run_base_ref`, else "HEAD". Invariant: a premise check
    never treats the live tree as landed; a claim only the working tree satisfies is
    `UNCOMMITTED_NOT_LANDED`. No git spawn; the consumer's cat-file batch resolves "HEAD"."""
    return run_base_ref(root, sizing_rel, reader) or "HEAD"


def _recorded_run_base(dir_: Path, run_record: dict, reader=None) -> Optional[str]:
    """The full-sha `run_base_sha` of a run's `run.json` record, else of its `halted.json`; None when neither names one."""
    for record in (run_record, (reader or _read_json_object)(dir_ / "halted.json") or {}):
        base = record.get("run_base_sha")
        if isinstance(base, str) and _FULL_SHA_RE.fullmatch(base):
            return base
    return None


def ask_warp_run(root: Path, ask_id: str) -> Optional[str]:
    """The warp run an ask launched: its run-stage `warp_run` when stamped, else the newest
    `warp-<stem>-<stamp>` dir of the ask's sizing whose stamp is not older than the ask's, else the
    `pipeline-research-<stamp>` run emitted from that sizing (`_ask_research_run`). Two listings,
    file reads only, no git spawn. The listing path is a heuristic: a later run of the same sizing from another
    ask also matches, so only the stamped link is exact. None when the ask is unsafe, names no sizing, or launched nothing."""
    if not isinstance(ask_id, str) or not safe_id(ask_id):
        return None
    warp = Path(root) / RECORD_DIR_ROOT
    ask_dir = warp / ask_id
    stamped = (_read_json_object(ask_dir / RUN_STAGE_FILE) or {}).get("warp_run")
    if isinstance(stamped, str) and stamped.strip():
        return stamped.strip()
    ask_stamp = ask_id[4:] if ask_id.startswith("ask-") else ""
    if not _BASE_REF_RUN_STAMP.fullmatch(ask_stamp):
        return None
    sizing = (_read_json_object(ask_dir / "run.json") or {}).get("sizing_rel")
    if not isinstance(sizing, str) or not sizing.strip():
        return None
    norm = PurePosixPath(sizing.strip().replace("\\", "/")).as_posix()
    warp_prefix = f"warp-{PurePosixPath(norm).stem}-"
    try:
        listing = os.listdir(warp)
    except OSError:
        listing = []
    candidates = sorted(
        (n[len(warp_prefix):], n)
        for n in listing
        if n.startswith(warp_prefix)
        and _BASE_REF_RUN_STAMP.fullmatch(n[len(warp_prefix):])
        and n[len(warp_prefix):] >= ask_stamp
    )
    for _, name in reversed(candidates):
        if not safe_id(name):
            continue
        named = (_read_json_object(warp / name / "run.json") or {}).get("sizing_rel")
        if isinstance(named, str) and PurePosixPath(named.replace("\\", "/")).as_posix() == norm:
            return name
    return _ask_research_run(root, ask_stamp, norm)


_RESEARCH_RUN_PREFIX = "pipeline-research-"
_RESEARCH_RECEIPT_SUFFIX = ".workflow.mjs.emitted.json"
_BRIEF_POINTER_BYTES = 400


def _receipt_keys(base: Path, name: str) -> set:
    """Every `/`-boundary suffix of each path the research run's receipt names: its `sizing`, its `brief`, and the
    tokens of the first bytes of the scratch `brief.md` a `brief` pointing at one stands for."""
    receipt = _read_json_object(base / f"{name}{_RESEARCH_RECEIPT_SUFFIX}") or {}
    named = [receipt.get("sizing"), receipt.get("brief")]
    brief = receipt.get("brief")
    if isinstance(brief, str) and brief.replace("\\", "/").endswith("/brief.md"):
        try:
            with open(base / name / "brief.md", encoding="utf-8", errors="replace") as fh:
                named += fh.read(_BRIEF_POINTER_BYTES).split("`")
        except OSError:
            pass
    keys: set = set()
    for text in named:
        if isinstance(text, str):
            path = text.strip().replace("\\", "/")
            while path:
                keys.add(path)
                path = path.partition("/")[2]
    return keys


#: `str(RUN_DIR_ROOT)` -> (its mtime_ns, {sizing path: newest research run naming it}), one entry per repo.
_RESEARCH_INDEX: dict = {}
_RESEARCH_SETTLE_NS = 2_000_000_000


def _research_index(base: Path, wrd) -> Optional[dict]:
    """`{sizing path: newest `pipeline-research-<stamp>` run whose receipt names it}`, rebuilt only when `base`'s
    mtime changed; None when `base` is unreadable. trap: a receipt written within `_RESEARCH_SETTLE_NS` may still be
    mid-write and its directory mtime will not move again, so such an index is not kept."""
    try:
        sig = os.stat(base).st_mtime_ns
    except OSError:
        return None
    held = _RESEARCH_INDEX.get(str(base))
    if held is not None and held[0] == sig:
        return held[1]
    entries = wrd.listing(base)
    if entries is None:
        return None
    index: dict = {}
    recent = False
    for entry in sorted(entries, key=lambda e: e.name):
        n = entry.name
        if not (n.startswith(_RESEARCH_RUN_PREFIX) and n.endswith(_RESEARCH_RECEIPT_SUFFIX)):
            continue
        run = n[: -len(_RESEARCH_RECEIPT_SUFFIX)]
        if not safe_id(run):
            continue
        recent = recent or time.time_ns() - entry.mtime_ns < _RESEARCH_SETTLE_NS
        for key in _receipt_keys(base, run):
            index[key] = run
    if recent:
        _RESEARCH_INDEX.pop(str(base), None)
    else:
        _RESEARCH_INDEX[str(base)] = (sig, index)
    return index


def _ask_research_run(root: Path, ask_stamp: str, norm: str) -> Optional[str]:
    """The newest `pipeline-research-<stamp>` run, stamped no earlier than the ask, emitted from the ask's sizing.

    A research ask launches as a pipeline-research run, live or closed (the close leaves its scratch dir and
    emission receipt in place), never as a `warp-<stem>` run. The receipt's `brief` is the sizing itself, or
    the scratch `brief.md` whose first line points at it. Each receipt is read once per change of `RUN_DIR_ROOT`
    (`_research_index`), no git spawn. Like the warp listing this is a heuristic: a later research run
    of the same sizing matches too."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    name = (_research_index(Path(root) / RUN_DIR_ROOT, wrd) or {}).get(norm)
    start = len(_RESEARCH_RUN_PREFIX)
    return name if name and name[start:start + 15] >= ask_stamp[:15] else None


#: `dispatch.ask_stage` reply key of a `stop_after=plan` park: the `stop_after_source` dict.
PARK_SOURCE_REPLY_KEY = "park_source"
#: `workflow.late_rows`: the live ledger ids the run's staged manifest holds no work for.
OP_LATE_ROWS = "workflow.late_rows"
LATE_ROWS_FIELD = "late_rows"
#: `dispatch.ask_stage` reply key marking a parked run (no manifest handle follows).
PARKED_REPLY_KEY = "parked"
SIZING_SCOUT_AGENT_TYPE = "coordinator:sizing-scout"
NO_PLAN_HAND_OFF_FLAG = "--no-plan-hand-off"
#: Marks a sizing-assemble write as a warp run's own; it takes no session XS lane.
WARP_RUN_FLAG = "--warp-run"
#: Engine op that runs sizing-assemble in-process from the scout's fields.
OP_SIZING_ASSEMBLE_SCOUTED = "sizing.assemble_scouted"
#: Halt kind of a scout whose sizing-assemble exec the harness refused.
HALT_EXEC_REFUSED = "exec_refused"
#: Halt kind of a scout that returned `not_run` twice, making no shell call either time.
HALT_SCOUT_NO_SHELL_CALL = "scout_no_shell_call"
#: JS regex literal matching sizing-assemble's refusal of a `--research-target` ref it cannot resolve.
RESEARCH_TARGET_REFUSAL_RE = r"/--research-target [^\n]*not a registered research target/i"
#: Next-action text of a halt whose sizing-assemble refused a research target.
RESEARCH_TARGET_REFUSAL_REMEDY = (
    "Correct the `repo=<ref>` research target the refusal names: a filesystem path, a research key "
    "(`research_<name>`) or a repo name registered in the machine-local repos registry; then resume: "
)
#: Halt field and workflow arg carrying the scout's values, so a refire skips the scout.
SCOUT_VALUES_ARG = "scout_values"
#: Scout return keys describing the refused exec; kept scout values omit them so a resume re-runs the assemble.
SCOUT_EXEC_RESULT_KEYS = ("exit_code", "exec_status", "exec_refusal", "stdout", "stderr", "arm", "halt", "sizing_path")
#: Tail of the research-target halt's next_action: how the kept scout values resume the run.
SCOUT_VALUES_RESUME_NOTE = (
    " with args.scout_values set to this halt's scout_values, `research.targets` corrected, "
    "so the scout is not re-run"
)
#: Scout `exec_status` values.
EXEC_STATUSES = ("ran", "refused", "not_run")


def settings_bin_cmd(cli: str) -> str:
    """The quoted settings-home launcher spelling for `cli`, resolved at call time."""
    return f'"${{COORDINATOR_SETTINGS_HOME:-$HOME/{settings_home_basename()}}}/bin/{cli}"'


def __getattr__(name: str) -> str:
    if name == "DOC_NEW_CMD":
        return settings_bin_cmd("coordinator-doc-new")
    if name == "SIZING_ASSEMBLE_CMD":
        return settings_bin_cmd("sizing-assemble")
    raise AttributeError(name)


#: The sizing scout's return fields; every scout prompt concatenates this one passage.
SCOUT_RETURN_CLAUSE = (
    "Return its inputs: tshirt (XS|S|M|L|XL|XXL), intent (one sentence), "
    "name (a short kebab-case slug), premise_provenance (executed|read|not-applicable) with "
    "premise_evidence, exit_criterion (one sentence stating what done means; never name a suite tier or a "
    "test-runner command in it -- write 'tests covering touched files pass'), and as `writes` "
    "the repo-relative files the ask will create, edit or delete -- every file the ask names, "
    "plus any you find it must touch. An XS with empty `writes` is refused at the gate. Set "
    "jtbd_unclear true when the job the ask serves is unclear (it routes the ask to shaping), "
    "and well_trodden_step_change true only when the ask proposes a new direction on ground "
    "recently built (it also routes the ask to shaping, a PM conversation). An ask that "
    "continues a workstream an existing sizing, plan, ruling or baton already scoped is "
    "not a step change, however much it rebuilds. Return "
    "as `gated` every deliverable the ask declares as owned by another repo or blocked on an "
    "external gate (title, owner_repo, requires): never fold one into `writes` and never omit "
    "one."
)
#: Scout-prompt passage: a back-reference in the ask is resolved from context, never refused.
CONTEXT_REFERENCE_CLAUSE = (
    "An ask that refers back to earlier turns (\"these issues\", \"the above\") is never refused for "
    "that reason: resolve the referent from the EM brief (em_context/context) and `baton.pm_turns`, "
    "size against the resolved referent, and leave the ask text untouched. Only when neither "
    "resolves it, return `halt: {kind: 'needs_context', reason: <one line naming exactly the missing "
    "context>}`, never `refused`. For a back-reference this clause supersedes the scout definition's "
    "\"a brief you cannot size returns {refused: true, reason}\" rule."
)
_STR = {"type": "string"}
SCOUT_SCHEMA = {
    "type": "object",
    "required": ["tshirt", "intent", "name", "premise_provenance", "premise_evidence", "exit_criterion", "writes"],
    "properties": {
        "tshirt": {"type": "string", "enum": ["XS", "S", "M", "L", "XL", "XXL"]},
        "intent": _STR,
        "name": _STR,
        "premise_provenance": {"type": "string", "enum": ["executed", "read", "not-applicable"]},
        "premise_evidence": _STR,
        "exit_criterion": _STR,
        "writes": {"type": "array", "items": _STR},
        "jtbd_unclear": {"type": "boolean"},
        "well_trodden_step_change": {"type": "boolean"},
        "gated": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "owner_repo"],
                "properties": {"title": _STR, "owner_repo": _STR, "requires": _STR},
            },
        },
    },
}
#: The ask scout's return: SCOUT_SCHEMA plus its closing acts (sizing-assemble, then
#: dispatch.ask_gate). Separate so the grind scout's embedded schema stays byte-identical.
ASK_SCOUT_SCHEMA = {
    **SCOUT_SCHEMA,
    "required": list(SCOUT_SCHEMA["required"]),
    "properties": {
        **SCOUT_SCHEMA["properties"],
        "scout_evidence": {
            "type": "array",
            "items": _STR,
            "description": "Read-evidence strings (files/sites actually read) supporting an S over XS; omit when none.",
        },
        "boundary_in_notch": {
            "type": "string",
            "enum": ["yes", "no"],
            "description": "Whether a cross-repo boundary sits in the change's notch; omit when unread.",
        },
        "precedent": {
            "type": "string",
            "enum": ["shipped-before", "novel"],
            "description": "Whether this change shape has shipped before; omit when unknown.",
        },
        "probe_signal": {
            "type": "string",
            "enum": ["collapse", "raise"],
            "description": "Scout's size probe: collapse toward smaller or raise toward larger; omit when none.",
        },
        "exit_code": {"type": "integer"},
        "exec_status": {
            "type": "string",
            "enum": list(EXEC_STATUSES),
            "description": "ran when sizing-assemble executed; refused when the harness denied the exec; not_run otherwise.",
        },
        "exec_refusal": {"type": "string", "description": "The harness's verbatim denial text when exec_status is refused."},
        "stdout": _STR,
        "stderr": _STR,
        "arm": {"type": ["string", "null"]},
        "halt": {"type": ["object", "null"]},
        "baton": {"type": ["object", "null"]},
        "sizing_path": {"type": ["string", "null"]},
        "resume_plan": {"type": ["string", "null"]},
        "pending_rulings": {"type": ["array", "null"], "items": {"type": "string"}},
        "resume_rows": {"type": ["array", "null"], "items": _STR},
        "spine_plan": {"type": ["string", "null"]},
        "route": _STR,
        "route_override_reason": {"type": ["string", "null"]},
        ROUTE_VERDICT_KEY: {"type": ["object", "null"]},
        "design_route": {"type": "string", "enum": list(DESIGN_ROUTES)},
        "manifest": {"type": ["object", "null"]},
        "falsifier": {"type": ["object", "null"]},
        "research": {
            "type": ["object", "null"],
            "required": ["class"],
            "properties": {
                "class": {"type": "string", "enum": list(_rc.VALUE_CLASSES)},
                "appetite": {"type": "string", "enum": list(_rc.APPETITES)},
                "sources": {"type": "array", "items": {"type": "string", "enum": list(_rc.SOURCES)}},
                "depth": {"type": "string", "enum": list(_rc.DEPTHS)},
                "targets": {"type": "array", "items": _STR},
                "seeds": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "pattern": r"^(" + "|".join(_rc.SEED_KINDS) + r")=\S+$",
                    },
                },
                "questions": {"type": "array", "items": _STR},
                "question_targets": {"type": "array", "items": _STR},
                "question_requirements": {"type": "array", "items": _STR},
                "then_build": {"type": "boolean"},
            },
        },
        "acceptance_rows": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "required": ["statement", "writes", "check"],
                "properties": {
                    "statement": _STR,
                    "writes": {"type": "array", "items": _STR},
                    "check": _STR,
                },
            },
        },
    },
}
#: Scout prompt passage: when to return `acceptance_rows`. Appended to the ask scout's prompt.
ACCEPTANCE_ROWS_CLAUSE = (
    "Return `acceptance_rows` (each row: statement, writes, check) only when every row can name "
    "its file writes -- exact files, no glob and no directory -- and a runnable check that proves "
    "it; otherwise return it null. Never pad rows to fill the field."
)
#: Scout prompt passage: when to return `research`. Appended to the ask scout's prompt.
RESEARCH_CLASSIFY_CLAUSE = (
    "Return `research` (class, appetite, sources, depth, targets as `<source>=<ref>`, questions) "
    "only when the ask's deliverable is knowledge -- a question answered, a survey, a comparison, "
    "a diagnosis written up -- rather than a change to files; otherwise return it null. A pure "
    "research ask returns `writes` as []: the research route's findings artifact is not a write. "
    "An ask that also asks for a build returns both `research` and its `writes`; a research-then-build "
    "ask whose writes only the research can determine returns `writes` as [] and sets "
    "`research.then_build` true. "
    "Set `research.appetite` to `small`, `medium` or `large`. Keep queue-grind presets "
    "like `standard` in queue-grind settings. "
    "Class: `scouts` for a bare question a few searches answer; `corpus` for a comprehension "
    "ask -- understand a repo or topic, survey, compare or rank candidates -- at any target count; "
    "`unblock` only when the EM is stuck delivering something and needs the unblock team; `spike` "
    "for a binary verdict on one unproven mechanism. More thoroughness is `depth` "
    "(`deep`, `deeper`, `deepest`) or `appetite: large`, never class `unblock`; the PM's "
    "words \"deep research\" mean `depth: deep`, never a class. "
    "URLs the ask names to study go in `seeds` as `<kind>=<url>`, kind video, doc, repo or paper, "
    "and never in `targets`. "
    "A `repo=<ref>` target's ref is a filesystem path, a research key (`research_<name>`), or a "
    "repo name registered in the machine-local repos registry; never invent a repo name. "
    "For live private fleet or box state, use local evidence or an SSH probe (fleet roster, "
    "box probes, Unimatrix) and never use web. Use class `scouts` at small or medium appetite; "
    "leave `sources`, `targets` and `seeds` empty. For each numbered `questions` entry, set a "
    "`question_targets` entry `<n>=local:<probe>` using an allowlisted probe ref (with its "
    "argument if required), and pass it as `--research-question-target` when assembling. "
    "Name every recorded requirement (a register row id or a revise note id) under the question "
    "that answers it with `question_requirements` entries `<n>=<requirement id>`, passed as "
    "`--research-question-requirement` when assembling; a requirement no question names halts the emit. "
    "When no allowlisted probe answers an ask whose whole evidence is the live state of a named machine "
    "(processes, builds, installed versions), return `research` null and one inventory report path in "
    "`writes`: a worker runs read-only commands on that machine (over SSH for another one) and fills the "
    "report. Never give such a question a web, repo or Unreal target. "
    "An ask that declares one writes path and reads a bounded input set it names (files, "
    "transcripts, cells) is a change to files, not knowledge: return `research` null, even "
    "when it says census or classify or is read-only. A synthesis over the research outputs of "
    "sibling asks is knowledge, not that census: return `research` set."
)
#: `ask_gate` halt route for a research sizing: the hand-back to the sizing door.
RESEARCH_HANDBACK_ROUTE = "research"
_BOUNDED_INPUT_RE = re.compile(
    r"\b\d+\s+(?:cells?|files?|transcripts?|runs?|logs?|records?|rows?|reports?)\b"
    r"|\b(?:XXL|XS|XL|S|M|L)\s*[–—-]\s*(?:XXL|XS|XL|S|M|L)\b"
)
_SIBLING_SYNTHESIS_RE = re.compile(r"\bsynthes\w*\b(?=.*\bsiblings?\b)", re.IGNORECASE | re.DOTALL)


def research_is_bounded_single_write(sizing: Mapping, writes: Sequence[str]) -> bool:
    """True when a research-carrying sizing declares exactly one writes path over a bounded, enumerated
    input set (a counted noun or a size range in its intent): a file change, so the execute arm, not research.
    A synthesis over sibling asks' outputs is knowledge and stays False.

    Trap: lexical; an input set described without a count or range is not recognised, and a synthesis
    is recognised by the word `synthesis` followed later by `sibling`."""
    paths = {str(w).strip() for w in writes if str(w).strip()}
    research = sizing.get("research")
    if len(paths) != 1 or not (isinstance(research, Mapping) and research):
        return False
    intent = str(sizing.get("intent") or "")
    return _BOUNDED_INPUT_RE.search(intent) is not None and _SIBLING_SYNTHESIS_RE.search(intent) is None


ASSEMBLE_SCHEMA = {
    "type": "object",
    "required": ["exit_code", "stdout"],
    "properties": {"exit_code": {"type": "integer"}, "stdout": _STR, "stderr": _STR},
}


#: JS variable the ask composer passes as ``scouted``; only it gets the S-evidence flags,
#: because the grind composer's golden output is byte-pinned.
ASK_ASSEMBLE_FIELDS_VAR = "_asmFields"


@functools.lru_cache(maxsize=64)
def scout_assemble_flags_js(scouted: str, quote: str, extra: str = "") -> str:
    """JS expression text appending the sizing-assemble flags a scout's return fills.

    The S-evidence flags are appended only when ``scouted`` is ``ASK_ASSEMBLE_FIELDS_VAR``.

    ``scouted`` names the JS variable holding the scout's return and ``quote`` the JS
    shell-quoting function in scope; ``extra`` is spliced after ``--exit-criterion``.
    Starts with `` + `` so it follows the command literal directly.
    """
    return (
        f" + ' --tshirt ' + {quote}({scouted}.tshirt)"
        f" + ' --intent ' + {quote}({scouted}.intent) + ' --name ' + {quote}({scouted}.name)"
        f" + ' --premise-provenance ' + {quote}({scouted}.premise_provenance)"
        f" + ' --premise-evidence ' + {quote}({scouted}.premise_evidence)"
        f" + ' --exit-criterion ' + {quote}({scouted}.exit_criterion){extra}"
        f" + ({scouted}.jtbd_unclear === true ? ' --jtbd-unclear' : '')"
        f" + ({scouted}.well_trodden_step_change === true ? ' --well-trodden-step-change' : '')"
        + (_s_evidence_flags_js(scouted, quote) if scouted == ASK_ASSEMBLE_FIELDS_VAR else "")
    )


def _s_evidence_flags_js(scouted: str, quote: str) -> str:
    """JS text appending the S-evidence flags (`--precedent`, `--boundary-in-notch`,
    `--probe-signal`, `--scout-evidence`) each only when the scout return carries it; with
    none present it adds nothing, so route() keeps demoting an evidence-free S to XS."""
    enum = lambda field, flag, values: (  # noqa: E731
        f" + ([{', '.join(repr(v) for v in values)}].includes({scouted}.{field})"
        f" ? ' {flag} ' + {quote}({scouted}.{field}) : '')"
    )
    ev = f"{scouted}.scout_evidence"
    return (
        enum("precedent", "--precedent", ("shipped-before", "novel"))
        + enum("boundary_in_notch", "--boundary-in-notch", ("yes", "no"))
        + enum("probe_signal", "--probe-signal", ("collapse", "raise"))
        + f" + [].concat({ev} || []).filter(function (v) {{ return typeof v === 'string' && v.trim() !== ''; }})"
        f".map(function (v) {{ return ' --scout-evidence ' + {quote}(v); }}).join('')"
    )


@functools.lru_cache(maxsize=64)
def research_assemble_flags_js(scouted: str, quote: str) -> str:
    """JS expression text appending the `--research-*` sizing-assemble flags from
    ``<scouted>.research``; the empty string when that is not a non-null object.
    Starts with `` + `` so it follows the command literal directly."""
    r = f"{scouted}.research"
    each = lambda field, flag: (  # noqa: E731
        f"[].concat({r}.{field} || []).map(function (v) {{ return ' {flag} ' + {quote}(v); }}).join('')"
    )
    return (
        f" + ({r} !== null && typeof {r} === 'object' ? ''"
        f" + ' --research-class ' + {quote}({r}.class)"
        f" + ({r}.appetite ? ' --research-appetite ' + {quote}({r}.appetite) : '')"
        f" + {each('sources', '--research-source')}"
        f" + ({r}.depth ? ' --research-depth ' + {quote}({r}.depth) : '')"
        f" + {each('targets', '--research-target')}"
        f" + {each('seeds', '--research-seed')}"
        f" + {each('questions', '--research-question')}"
        f" + {each('question_targets', '--research-question-target')}"
        f" + {each('question_requirements', '--research-question-requirement')}"
        f" : '')"
    )


@functools.lru_cache(maxsize=64)
def acceptance_rows_assemble_flags_js(scouted: str, quote: str) -> str:
    """JS expression text appending ``--acceptance-rows-json`` from ``<scouted>.acceptance_rows``;
    the empty string unless that is a non-empty array. Starts with `` + `` so it follows the
    command literal directly."""
    a = f"{scouted}.acceptance_rows"
    return (
        f" + (Array.isArray({a}) && {a}.length > 0"
        f" ? ' --acceptance-rows-json ' + {quote}(JSON.stringify({a})) : '')"
    )


@functools.lru_cache(maxsize=64)
def design_route_assemble_flags_js(scouted: str, quote: str) -> str:
    """JS expression text appending ``--design-route <v>`` from ``<scouted>.design_route``;
    the empty string unless that is one of ``design_route.ROUTES``. Starts with `` + `` so it
    follows the command literal directly."""
    d = f"{scouted}.design_route"
    routes = ", ".join(f"'{r}'" for r in DESIGN_ROUTES)
    return f" + ([{routes}].includes({d}) ? ' --design-route ' + {quote}({d}) : '')"


def _items(value: Any) -> list[Any]:
    """A list-valued scout field as items: a list is its items, a falsy value none, any
    other value (a string) one item. Mirrors the JS `[].concat(v || [])`."""
    if isinstance(value, list):
        return value
    return [value] if value else []


def scout_assemble_argv(
    scouted: Mapping[str, Any],
    *,
    write_path: str,
    run_id: str,
    deliverable_id: str = "",
    relayed_ask_file: str = "",
) -> list[str]:
    """The sizing-assemble argv (no program name) the scout's return fills.

    Mirrors the JS flag builders flag for flag and in order: the scout, research,
    design-route and acceptance-rows flags, then `--write`, `--warp-run`, `--json`,
    `NO_PLAN_HAND_OFF_FLAG` and, when given, `--relayed-ask-file`.
    """
    g = scouted.get
    argv = [
        "--tshirt", str(g("tshirt")),
        "--intent", str(g("intent")),
        "--name", str(g("name")),
        "--premise-provenance", str(g("premise_provenance")),
        "--premise-evidence", str(g("premise_evidence")),
        "--exit-criterion", str(g("exit_criterion")),
    ]
    if deliverable_id:
        argv += ["--deliverable-id", deliverable_id]
    if g("jtbd_unclear") is True:
        argv.append("--jtbd-unclear")
    if g("well_trodden_step_change") is True:
        argv.append("--well-trodden-step-change")
    for field_name, flag, values in (
        ("precedent", "--precedent", ("shipped-before", "novel")),
        ("boundary_in_notch", "--boundary-in-notch", ("yes", "no")),
        ("probe_signal", "--probe-signal", ("collapse", "raise")),
    ):
        if g(field_name) in values:
            argv += [flag, str(g(field_name))]
    evidence = g("scout_evidence")
    for item in _items(evidence):
        if isinstance(item, str) and item.strip() != "":
            argv += ["--scout-evidence", item]
    research = g("research")
    if isinstance(research, Mapping):
        argv += ["--research-class", str(research.get("class"))]
        if research.get("appetite"):
            argv += ["--research-appetite", str(research["appetite"])]
        for key, flag in (("sources", "--research-source"),):
            for v in _items(research.get(key)):
                argv += [flag, str(v)]
        if research.get("depth"):
            argv += ["--research-depth", str(research["depth"])]
        for key, flag in (
            ("targets", "--research-target"),
            ("seeds", "--research-seed"),
            ("questions", "--research-question"),
            ("question_targets", "--research-question-target"),
            ("question_requirements", "--research-question-requirement"),
        ):
            for v in _items(research.get(key)):
                argv += [flag, str(v)]
    if g("design_route") in DESIGN_ROUTES:
        argv += ["--design-route", str(g("design_route"))]
    rows = g("acceptance_rows")
    if isinstance(rows, list) and rows:
        argv += ["--acceptance-rows-json", json.dumps(rows, separators=(",", ":"))]
    argv += ["--write", write_path, WARP_RUN_FLAG, run_id, "--json", NO_PLAN_HAND_OFF_FLAG]
    if relayed_ask_file:
        argv += ["--relayed-ask-file", relayed_ask_file]
    return argv


#: Scout prompt passage: when to return `design_route`. Appended to the ask scout's prompt.
DESIGN_ROUTE_CLAUSE = (
    "Return `design_route` (canvas, reviewer or none) per the DoE page "
    "coordinator/docs/wiki/coordinator-tripwires/a-large-design-ask-goes-to-the-canvas.md; "
    "omit it when the ask is not a design ask."
)

PM_EXIT_QUESTION_KEY = "pm_exit_question"
ASK_SOURCE_PM, ASK_SOURCE_RELAYED = "pm", "relayed"
ASK_SOURCES = (ASK_SOURCE_PM, ASK_SOURCE_RELAYED)
RELAYED_ASK_HEADING = "## Relayed ask (not the PM's words)"
ASK_MANIFEST_MARKER = "// coordinator:ask-run-manifest v1 "
#: `dispatch.land_run` params key whose dict value (a non-empty str `halted`) selects the
#: halted-run record-only mode.
HALTED_RECORD_PARAM = "halted_by"
#: `dispatch.land_run` params key for the roadmap fan-out record:
#: `{plans: [repo-relative plan path, ...]}`.
FANOUT_RECORD_PARAM = "fanout"
#: `dispatch.emit` result key naming where an ask's script went when the halted run's path was not taken.
OUTPUT_PATH_REDIRECT_KEY = "output_path_redirect"
#: Field names of that entry: the halted script, the fresh script, the halted run id, its recorded
#: emitter session, and one `OUTPUT_PATH_REDIRECT_REASONS` member.
OUTPUT_PATH_REDIRECT_FIELDS = ("from", "to", "halted_run", "prior_session", "reason")
#: `emitter-gone`: the halted run's recorded emitter session is no longer live (ended, or handed off and ended).
OUTPUT_PATH_REDIRECT_REASONS = ("emitter-gone",)
HALT_REASON_FIELDS = ("reason", "detail", "refused", "error")
HALT_REASON_MAX_CHARS = 300


#: Stands in for a halt's plan path that is not on disk, inside its `next_action` text.
HALT_MISSING_PLAN_PLACEHOLDER = "<the plan>"


def halted_naming_existing_plan(repo_root: Path, halted: dict) -> dict:
    """`halted`, or a copy whose `plan` names the on-disk month-dir or flat twin (`next_action`
    text rewritten to match) when the named plan moved after the run minted the path; with
    neither form a file under `repo_root`, a copy whose `plan` is None and whose `next_action`
    text carries `HALT_MISSING_PLAN_PLACEHOLDER`. At most two stats; no search. Pure."""
    # Function-local: ask_stage imports this module at top level.
    from coordinator_core.ops.dispatch_emit.ask_stage import _plan_edge_layouts

    plan = halted.get(HALT_PLAN_FIELD) if isinstance(halted, dict) else None
    if not isinstance(plan, str) or not plan:
        return halted
    root = Path(repo_root)
    target = contained_path(root / plan, [root])
    if target is not None and target.is_file():
        return halted
    resolved = next(
        (twin for twin in _plan_edge_layouts(plan) if (hit := contained_path(root / twin, [root])) is not None and hit.is_file()),
        None,
    )
    out = {**halted, HALT_PLAN_FIELD: resolved}
    next_action = halted.get("next_action")
    if next_action is not None:
        needle = json.dumps(plan)[1:-1]
        replacement = json.dumps(resolved)[1:-1] if resolved else HALT_MISSING_PLAN_PLACEHOLDER
        out["next_action"] = json.loads(json.dumps(next_action).replace(needle, replacement))
    return out


#: `Halt-Reason:` text of a halt record carrying no reason field and no blocking item.
HALT_NO_REASON_TEXT = "halt record carries no reason field and no blocking items"


def _blocking_items_reason(items) -> str:
    """`id: remaining` for each blocking item, joined by `; `, whitespace collapsed; '' when none names an id."""
    parts = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        remaining = item.get("remaining")
        if isinstance(remaining, (list, tuple)):
            remaining = ", ".join(str(r) for r in remaining)
        parts.append(" ".join(f"{item['id']}: {remaining or 'unmet'}".split()))
    return "; ".join(parts)


HALT_REVIEW_BLOCKED = "review_blocked"
HALT_NO_CAUSE_REFUSAL = "halt-no-cause"


def _failing_tests_reason(failing) -> str:
    """`N failing tests: id, id, ...` over the non-empty ids of `failing` (strings or `{node_id}` objects); '' when none."""
    raw = [f.get("node_id") if isinstance(f, dict) else f for f in failing] if isinstance(failing, list) else []
    ids = [" ".join(f.split()) for f in raw if isinstance(f, str) and f.strip()]
    return f"{len(ids)} failing test{'s' if len(ids) != 1 else ''}: {', '.join(ids)}" if ids else ""


def _unapplied_findings_reason(halted: dict) -> str:
    """`N unapplied review findings` (with the blocked slice ids when named); '' unless `unapplied_findings` is a positive int."""
    count = halted.get("unapplied_findings")
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return ""
    slices = halted.get("slices")
    ids = [str(s["slice_id"]) for s in slices if isinstance(s, dict) and s.get("slice_id")] if isinstance(slices, list) else []
    return f"{count} unapplied review finding{'s' if count != 1 else ''}" + (f" in slices {', '.join(ids)}" if ids else "")


def halt_cause_text(halted: dict) -> str:
    """The cause a halt record names, whitespace collapsed: the first non-empty of `HALT_REASON_FIELDS`,
    else `blocking_items`, else the failing test ids, else `items`, else the unapplied findings; '' when
    it names none. Pure."""
    for field in HALT_REASON_FIELDS:
        value = halted.get(field)
        text = " ".join(str(value).split()) if value else ""
        if text:
            return text
    return (
        _blocking_items_reason(halted.get(HALT_BLOCKING_ITEMS_FIELD))
        or _failing_tests_reason(halted.get("failing"))
        or _blocking_items_reason(halted.get("items"))
        or _unapplied_findings_reason(halted)
    )


def halt_names_no_cause(halted: dict) -> bool:
    """True for a `review_blocked` halt that names no cause (`halt_cause_text` is empty). Pure."""
    return halted.get("halted") == HALT_REVIEW_BLOCKED and not halt_cause_text(halted)


def withheld_cause_text(withheld: Optional[Mapping]) -> str:
    """`N product path(s) withheld: <path>: <reason>; ...`, whitespace collapsed; '' when nothing is withheld. Pure."""
    parts = [" ".join(f"{p}: {why or 'unrecorded: withheld_cause_text'}".split()) for p, why in sorted((withheld or {}).items())]
    if not parts:
        return ""
    return f"{len(parts)} path{'s' if len(parts) != 1 else ''} withheld from this record: " + "; ".join(parts)


def halt_reason_line(halted: dict, withheld: Optional[Mapping] = None) -> str:
    """The `Halt-Reason:` trailer line: `halt_cause_text`, else the withheld set (`withheld_cause_text`), else
    `HALT_NO_REASON_TEXT`; cut to `HALT_REASON_MAX_CHARS`. Pure."""
    text = halt_cause_text(halted) or withheld_cause_text(withheld) or HALT_NO_REASON_TEXT
    return f"Halt-Reason: {text[:HALT_REASON_MAX_CHARS]}"


def halted_record_message(
    run_id: str, halted: dict, withheld: Optional[Mapping] = None, contents: Optional[Mapping] = None,
) -> str:
    """Commit message for a halted run's record-only commit: subject, blank line, `Halted-By:`
    and always one non-empty `Halt-Reason:` line (`halt_reason_line`). With `contents` (from
    `halt_commit_contents.contents`) the subject gains the left-out suffix and `Holds:`/`Left-Out:`/`Row-Left:`
    lines form their own paragraph before the trailers. Pure."""
    subject = f"warp: record halted {run_id} run artifacts"
    lines = [subject, "", f"Halted-By: {halted.get('halted')}"]
    if contents is not None:
        from coordinator_core.ops.dispatch_emit import halt_commit_contents as _hcc

        left_out = contents.get("left_out") or {}
        lines = [
            subject + _hcc.record_suffix(left_out), "",
            *_hcc.body_lines(contents.get("holds"), left_out, contents.get("rows_left") or {}), "",
            f"Halted-By: {halted.get('halted')}",
        ]
    lines.append(halt_reason_line(halted, withheld))
    plan = halted.get(HALT_PLAN_FIELD)
    if isinstance(plan, str) and _relative_inside(plan) and plan == "".join(plan.split()):
        lines.append(f"{HALT_PLAN_TRAILER}: {plan}")
    return "\n".join(lines)


#: Op that measures the run's write set as a candidate commit; env var naming the measured rev
#: for a HEAD-measured test; the record file it leaves; that record's keys.
MEASURED_REV_OP = "dispatch.measured_rev"
MEASURED_REV_ENV = "COORDINATOR_MEASURED_REV"
MEASURED_REV_KEYS = ("sha", "base_sha", "paths", "removed", "blobs", "tree")


def measured_rev_record_path(repo_root: Path, run_id: str) -> Path:
    """`<RECORD_DIR_ROOT>/<run_id>/measured-rev.json`. Invariant: the record sits beside
    `manifest.json` (never under `RUN_DIR_ROOT`), so both `_ledger_gate` sites find it through
    the `run_dir` they already hold. Raises ValueError on an unsafe run_id or an escape."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        raise ValueError(f"run_id {run_id!r} is not a single safe path segment")
    root = Path(repo_root)
    state = contained_path(root / RECORD_DIR_ROOT / run_id, [root / RECORD_DIR_ROOT])
    if state is None:
        raise ValueError(f"record dir for {run_id!r} escapes {RECORD_DIR_ROOT}")
    return root / RECORD_DIR_ROOT / run_id / MEASURED_REV_RECORD


def record_dir(repo_root: Path, run_id: str) -> Path:
    """The run's record directory: `state/warp/<run_id>`, except an in-flight run whose record
    file sits only under `scratch/warp/<run_id>`. Only a record file selects scratch, never the
    directory's existence. Raises ValueError on an unsafe run_id or an escape. Inside a
    `call_io_scope` the answer is computed once per (root, run_id)."""
    if not isinstance(run_id, str):
        return _record_dir(repo_root, run_id)
    return call_io_scope.memo("record-dir", f"{repo_root}\0{run_id}", lambda: _record_dir(repo_root, run_id))


#: halted.json key a ledger-check halt records its blocking register row ids under.
HALT_BLOCKING_FIELD = "blocking"
#: `resume_ledger` verdict key carrying the plan's em-discharged rows as `{row_id: text}`.
RESUME_LEDGER_EM_DISCHARGED_FIELD = "em_discharged"
#: `resume_ledger` verdict key carrying the halt commit's full 40-hex sha.
RESUME_LEDGER_HALT_SHA_FIELD = "halt_sha"
#: `resume_ledger` verdict key carrying the full sha the since-halt check measures from (the run's first halt).
RESUME_LEDGER_SINCE_SHA_FIELD = "since_sha"
#: `resume_ledger` verdict key carrying the full shas of this plan's checkpoint commits newer than the since-halt base.
RESUME_LEDGER_SINCE_HALT_SHAS_FIELD = "since_halt_shas"
#: `resume_ledger` verdict key carrying `{row_id: full sha}` from `dispatch.record_halted_run_landed`'s `met_by`:
#: hand commits at or after the halt, which `since_halt_shas` (checkpoint commits only) never holds.
RESUME_LEDGER_LANDED_MET_BY_FIELD = "landed_met_by"
#: `resume_ledger` verdict key carrying `{row_id: {command, output}}` from the marker's `met_by_wired`: the live-run
#: proof a hand credit recorded, which the verify retry carries onto the judge item as `wired`, `command`, `observed`.
RESUME_LEDGER_LANDED_MET_BY_WIRED_FIELD = "landed_met_by_wired"
#: `resume_ledger` verdict key carrying `{row_id: {remaining: [str], evidence: str}}` for blocking rows.
RESUME_LEDGER_REMAINING_FIELD = "remaining"
#: `resume_ledger` verdict key carrying the revise note texts, oldest first.
RESUME_LEDGER_NOTES_FIELD = "revise_notes"
#: `resume_ledger` verdict key carrying the blocking ids whose register anchor is a `revision@` anchor.
RESUME_LEDGER_REVISED_FIELD = "revised"
#: `resume_ledger` verdict key carrying the open register rows the halted plan's `register_claims.rows`
#: omit (a revise minted them after the plan was written): the re-plan leg must serve and claim them.
RESUME_LEDGER_UNCLAIMED_FIELD = "unclaimed_rows"
#: `resume_ledger` verdict key carrying the blocking register ids no plan row serves and the gate derived
#: no row for: the ledger-replan leg serves them at every arm.
RESUME_LEDGER_UNSERVED_FIELD = "unserved_rows"
#: `resume_ledger` verdict key carrying the ids an earlier halt judged met that a later no-landing halt re-listed.
RESUME_LEDGER_CARRIED_MET_FIELD = "carried_met"
#: `resume_ledger` verdict key carrying the open plan rows the halted run staged that no checkpoint
#: or halt commit landed; `[]` when every staged row landed.
RESUME_LEDGER_UNLANDED_FIELD = "unlanded"
#: `resume_ledger` verdict key carrying the `ledger_remaining_paths.remaining_leg_plan` result.
RESUME_LEDGER_LEG_FIELD = "remaining_leg"
#: `resume_ledger` verdict key carrying the ids of the rows derived for open ledger items.
RESUME_LEDGER_DERIVED_FIELD = "derived_rows"
#: `resume_ledger` verdict key carrying `{item_id: row_sha}` for blocking ledger items whose every serving
#: plan row (resolved from the spine by `register_rows`, else frontmatter `register_claims.rows`, the rule
#: `ledger_remaining_paths.plan_rows_serving` applies) landed after the halt commit; such items are
#: removed from `blocking` and `remaining`.
RESUME_LEDGER_CREDITED_FIELD = "credited_landed"
#: `resume_ledger` verdict key listing blocking ids whose every serving plan row the EM discharged with
#: closing evidence; they stay in `blocking` (the ledger re-judge rules them) but owe no work.
RESUME_LEDGER_EM_DONE_FIELD = "em_discharged_items"
#: `resume_ledger` verdict key echoing the halted run's arm.
RESUME_LEDGER_ARM_FIELD = "arm"
#: Id prefix of a row derived for an open ledger item (`L<item>`).
LEDGER_DERIVED_ROW_PREFIX = "L"
#: `remaining_leg.action` values: run the leg, skip it (re-ruling-only revise), or refuse before dispatch.
LEG_DISPATCH, LEG_SKIP, LEG_REFUSE = "dispatch", "skip", "refuse"
#: Prefix of the compose halt reason when the ledger-remaining leg is refused.
LEG_REFUSAL_HEAD = "ledger-remaining leg refused: "
#: halted.json key a ledger-check halt records `[{id, remaining, evidence}]` for its blocking rows under.
HALT_BLOCKING_ITEMS_FIELD = "blocking_items"
#: halted.json key a halt records `[{id, reason}]` for rows a blocking ledger item names that the gate held back.
HALT_HELD_ROWS_FIELD = "held_rows"
#: Register sentence framing every halt remaining line; carried verbatim into refire briefs, the fix prompt, the resume ledger judge clause and derived row bodies.
HALT_GAP_RULE = (
    "Each remaining line names a state that is still true and must become false; closing it changes "
    "the tree so the line no longer holds; a row, test, or verdict that asserts the line's state "
    "pins the gap and does not close it."
)
#: Title prefix `derive_ledger_rows` puts on a row derived from a halt remaining line.
GAP_TITLE_PREFIX = "Close gap: "
#: Verdict item key holding `[{gap, how}]`: one entry per halt remaining line the row closed.
GAPS_CLOSED_FIELD = "gaps_closed"
#: land_run failure reason for a met blocking row with a halt gap line lacking a `gaps_closed` entry.
HALT_GAP_UNCLOSED_REASON = "a halt remaining line has no gaps_closed entry with a non-empty how"
#: Speculative, no non-test consumer yet: `workflow.revise` param naming the register row ids a ruling claims.
CLAIM_PARAM = "claim"
#: Speculative, no non-test consumer yet: filename of the remaining-leg footprint artifact inside `RECORD_DIR_ROOT/<run_id>/`.
LEG_FOOTPRINT_FILE = "leg-footprint.json"
#: Speculative, no non-test consumer yet: landing withheld reason for a write outside the ledger-resume row's footprint.
OUTSIDE_ROW_FOOTPRINT = "outside-row-footprint"
#: `dispatch.land_run` param carrying `{run_id, halt_sha, blocking}` on a ledger resume.
TERMINAL_RESUME_LEDGER_PARAM = "resume_ledger"
#: Ledger failure reason for a blocking row judged met when no declared product path changed since the halt.
UNCHANGED_SINCE_HALT_REASON = "no declared product path changed since the halt commit"
_HALT_SUBJECT_RE = re.compile(
    r"^warp: record halted (\S+) run artifacts(?: \(records only(?:; left out: .+)?\))?(?: \(process files\))?\s*$"
)


def left_out_from_message(message: str) -> dict:
    """`{path: reason}` read back from a halt commit message's `Left-Out:` lines. Pure."""
    from coordinator_core.ops.dispatch_emit.halt_commit_contents import left_out_from_message as _read

    return _read(message)


def halted_run_id(subject: str) -> str | None:
    """The run id a `halted_record_message` subject (with or without the ' (process files)'
    suffix) names; None for any other subject or an unsafe id. Pure."""
    match = _HALT_SUBJECT_RE.match(subject) if isinstance(subject, str) else None
    if match is None or not safe_id(match.group(1)):
        return None
    return match.group(1)


_HALT_CODE_SUBJECT_RE = re.compile(
    r"^halted: land the verified code writes of (\S+)(?: \(left out: .+\))?(?: \(process files\))?\s*$"
)
_HALT_NOTES_SUBJECT_RE = re.compile(
    r"^halted: land the notes and plan files of (\S+) \(records only(?:; left out: .+)?\)(?: \(process files\))?\s*$"
)


def halted_code_run_id(subject: str) -> str | None:
    """The run id a halt lane's second-commit subject (`halted: land the verified code writes of <id>` or
    `halted: land the notes and plan files of <id> (records only)`, each with an optional left-out phrase and the
    ' (process files)' suffix) names; None for any other subject or an unsafe id. Pure."""
    match = None
    if isinstance(subject, str):
        match = _HALT_CODE_SUBJECT_RE.match(subject) or _HALT_NOTES_SUBJECT_RE.match(subject)
    if match is None or not safe_id(match.group(1)):
        return None
    return match.group(1)


_RUN_STAMP_TAIL_RE = re.compile(r"-\d{8}T\d{6}-[0-9a-f]{6}$")


def run_lineage(run_id: str | None) -> str | None:
    """The sizing lineage of a `warp-<stem>-<stamp>` run id: ``warp-<stem>``, shared by every refire
    of one sizing. None for an `ask-` id, any id without a stamp tail, or a bare ``warp``. Pure."""
    if not isinstance(run_id, str) or not run_id.startswith("warp-"):
        return None
    stripped = _RUN_STAMP_TAIL_RE.sub("", run_id)
    return stripped if stripped != run_id and stripped != "warp" else None


@dataclass(frozen=True)
class HaltRecord:
    """A ledger-check halt's committed record: the plan it named (None when halted.json predates
    the `plan` key), its sizing, every row id it staged (rows, owed, gated), and the register row
    ids that blocked it (None when unrecorded)."""

    run_id: str
    plan_rel: str | None
    sizing_rel: str
    staged: frozenset[str]
    blocking: tuple[str, ...] | None
    #: `{row_id: {remaining: [str], evidence: str}}`; empty when halted.json predates the key.
    remaining: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Register row ids the run staged as rulable (manifest `rulable_ids`); empty when the manifest predates the key.
    rulable: frozenset[str] = frozenset()

    @property
    def met(self) -> frozenset[str]:
        """Rulable ids the halt did not list as blocking; empty when `blocking` was unrecorded."""
        if self.blocking is None:
            return frozenset()
        return self.rulable - frozenset(self.blocking)


#: Mirrors `halted_record_commit._blocking_items`, which writes this shape; change both together.
def _read_remaining(halted: dict) -> dict[str, dict[str, Any]]:
    items = halted.get(HALT_BLOCKING_ITEMS_FIELD)
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        rem = item.get("remaining")
        evidence = item.get("evidence")
        out[item["id"]] = {
            "remaining": [r for r in rem if isinstance(r, str)] if isinstance(rem, list) else [],
            "evidence": evidence if isinstance(evidence, str) else "",
        }
    return out


def _read_json_object(path: Path) -> dict | None:
    from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object

    return bounded_json_object(path)


_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _json_object_from_bytes(data: bytes) -> dict | None:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_json_at_commit(repo_root: Path, sha: str, rel: str) -> dict | None:
    """The JSON object at ``rel`` in commit ``sha``'s tree, read in-process; None when the blob
    is absent, unreadable or not a JSON object."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit

    try:
        common_dir = resolve_git_common_dir(repo_root)
        blob = _blob_at_commit(common_dir, sha, rel)
        if blob is None or blob is ABSENT:
            return None
        obj = read_object(common_dir, blob)
    except (OSError, ValueError):
        return None
    if obj is None or obj[0] != "blob":
        return None
    return _json_object_from_bytes(obj[1])


def read_halt_record(repo_root: Path, run_id: str, at_sha: str | None = None) -> HaltRecord | None:
    """Read `halted.json` and `manifest.json` from the run's record dir. None on an unsafe run id,
    an unreadable or malformed file, or a halt that is not `ledger-check`. Two file reads.

    A refire that rebinds the halted run id rewrites `halted.json` on its own halt, so the
    ledger-check record survives only in its halt commit. When the worktree record is not a
    ledger-check halt and ``at_sha`` is a 40-hex sha, both files are read from that commit's tree
    instead: at most two extra blob reads, no spawn. Scratch records are never committed."""
    try:
        base = record_dir(repo_root, run_id)
    except ValueError:
        return None
    halted = _read_json_object(base / "halted.json")
    manifest = _read_json_object(base / "manifest.json")
    if (halted is None or manifest is None or halted.get("halted") != "ledger-check") and (
        isinstance(at_sha, str) and _FULL_SHA_RE.fullmatch(at_sha)
    ):
        rel = f"{RECORD_DIR_ROOT}/{run_id}"
        halted = _read_json_at_commit(Path(repo_root), at_sha, f"{rel}/halted.json")
        manifest = _read_json_at_commit(Path(repo_root), at_sha, f"{rel}/manifest.json")
    if halted is None or manifest is None or halted.get("halted") != "ledger-check":
        return None
    sizing_rel = halted.get("sizing_rel")
    if not isinstance(sizing_rel, str) or not sizing_rel:
        return None
    staged: set[str] = set()
    for key in ("rows", "owed", "gated"):
        items = manifest.get(key, [])
        if not isinstance(items, list):
            return None
        staged.update(i["id"] for i in items if isinstance(i, dict) and isinstance(i.get("id"), str))
    plan = halted.get(HALT_PLAN_FIELD)
    blocking = halted.get(HALT_BLOCKING_FIELD)
    rulable = manifest.get("rulable_ids")
    return HaltRecord(
        run_id=run_id,
        plan_rel=plan if isinstance(plan, str) and plan else None,
        sizing_rel=sizing_rel,
        staged=frozenset(staged),
        blocking=tuple(blocking) if isinstance(blocking, list) and all(isinstance(b, str) for b in blocking) else None,
        remaining=_read_remaining(halted),
        rulable=frozenset(r for r in rulable if isinstance(r, str)) if isinstance(rulable, list) else frozenset(),
    )


def carry_forward(
    newest: tuple[HaltRecord, bool], earlier: Sequence[tuple[HaltRecord, bool]]
) -> tuple[tuple[str, ...], dict[str, dict[str, Any]], tuple[str, ...]]:
    """`(blocking, remaining, carried_met)` for a resume from ``newest``. Each argument is a
    `(record, lands_chunks)` pair; ``earlier`` is newest first. An id an earlier halt judged met
    and every newer halt re-listed is carried met, unless a halt between landed a chunk (its
    blocking was judged on changed work). Remaining per still-blocking id is newest first, merged
    across the walked records, deduplicated. Pure."""
    head, head_lands = newest
    pool = set(head.blocking or ())
    walked = [head]
    carried: set[str] = set()
    if not head_lands:
        for rec, lands in earlier:
            walked.append(rec)
            carried |= pool & rec.met
            if lands:
                break
            if rec.blocking is not None:
                pool &= set(rec.blocking)
    blocking = tuple(i for i in (head.blocking or ()) if i not in carried)
    remaining: dict[str, dict[str, Any]] = {}
    for item in blocking:
        steps: list[str] = []
        evidence = ""
        for rec in walked:
            entry = rec.remaining.get(item)
            if entry is None:
                continue
            steps.extend(s for s in entry.get("remaining", ()) if s not in steps)
            evidence = evidence or entry.get("evidence", "")
        if steps or evidence:
            remaining[item] = {"remaining": steps, "evidence": evidence}
    return blocking, remaining, tuple(i for i in (head.blocking or ()) if i in carried)


#: The run's delivery note (`<dir>/<run_id>.md`): what was asked, what shipped, review findings,
#: judge verdict. The first of an ask run's declared doc writes.
DELIVERY_NOTE_DIR = "docs/delivery"


def delivery_note_rel(run_id: str) -> str:
    """Repo-relative path a run's delivery note is written at: its `<YYYY-MM>` shard, flat for an undated id."""
    from coordinator_core.session.output_tree_layout import write_rel

    return write_rel(DELIVERY_NOTE_DIR, f"{run_id}.md")


def delivery_note_locate(root: Any, run_id: str) -> str:
    """Repo-relative path a run's delivery note lives at now: the flat file when present, else its shard."""
    from coordinator_core.session.output_tree_layout import locate

    return locate(str(root), f"{DELIVERY_NOTE_DIR}/{run_id}.md")


LEDGER_HALT_FILE = "ledger-halt.json"
HALT_PLAN_FIELD = "plan"
#: `halted.json` list of split dependency trees (`halt_split_tree.find_split_trees`); key absent when none.
HALT_LIVE_BREAKAGE_FIELD = "live_breakage"
#: Commit trailer naming the plan a halt commit landed chunks for; `resume_landed_rows` reads it.
HALT_PLAN_TRAILER = "Halt-Plan"
RESUME_LEDGER_KEY = "resume_ledger"
#: `LedgerHalt.halted` of a ledger-check pointer (the default); a commit-halt pointer says "commit".
LEDGER_HALT_KIND = "ledger-check"
#: `LedgerHalt.halted` of a resume synthesised at gate time from an all-landed plan; never a pointer on disk.
ALL_LANDED_HALT_KIND = "all-landed"
#: Halt kind of a refire whose lineage already halted twice on the same blocking ids and remaining lines.
SAME_REASON_REHALT = "same_reason_rehalt"
#: `LedgerHalt.halted` of a resume for a plan that leaves register rows unclaimed.
UNCLAIMED_ROWS_HALT_KIND = "unclaimed-rows"
#: Stage refusal code for a plan whose claims omit register rows.
REGISTER_ROWS_UNCLAIMED_REFUSAL = "REGISTER-ROWS-UNCLAIMED"
#: Stage refusal prefix for a refire whose staged set omits unfinished plan rows with no recorded reason.
ROWS_DROPPED_WITHOUT_REASON = "ROWS-DROPPED-WITHOUT-REASON"
#: `resume_ledger` verdict key carrying the halted kind; absent means `LEDGER_HALT_KIND`.
RESUME_LEDGER_KIND_FIELD = "kind"
#: `resume_ledger` key (and top-level `halted.json` marker) set true when the halt was a PIVOT verdict.
RESUME_LEDGER_PIVOT_FIELD = "pivot"
#: The run's recorded review outcome, in its record dir; the source of a re-fire's `inline_review`.
RUN_OUTCOME_FILE = "run-outcome.json"
RUN_OUTCOME_KEYS = (
    "inline_review", "incomplete_chunks", "landed_chunks", "ledger_verdict", "plan_path", "objective_loop",
)
#: `inline_review` key naming the halted run whose review a resumed landing reuses.
RESUMED_RUN_ID_KEY = "resumed_run_id"


#: Anchor prefix of a register row minted from plan row `<id>`: `plan-row:<id>`.
PLAN_ROW_ANCHOR_PREFIX = "plan-row:"
#: Ledger failure reason when the register holds no row to judge.
EMPTY_REGISTER_REASON = "the register holds no requirement row: nothing was judged"
#: `empty_register_refusal(path)` is `EMPTY_REGISTER_REASON + head + path + tail`; the composed ask
#: script splices its runtime sizing path between the two.
EMPTY_REGISTER_REFUSAL_HEAD = " -- the requirement_register of "
EMPTY_REGISTER_REFUSAL_TAIL = " has no row; record the requirement with workflow.revise verbatim, which resumes the run"
_EMPTY_REGISTER_UNNAMED_SIZING = "this run's sizing"


def empty_register_refusal(sizing_rel: Optional[str]) -> str:
    """The refusal text for a run whose register has no row: `EMPTY_REGISTER_REASON`, then the
    register named by ``sizing_rel`` (the run's sizing when None) and the remedy. Pure."""
    return (
        EMPTY_REGISTER_REASON
        + EMPTY_REGISTER_REFUSAL_HEAD
        + (sizing_rel or _EMPTY_REGISTER_UNNAMED_SIZING)
        + EMPTY_REGISTER_REFUSAL_TAIL
    )


def _pivot_in_pulled(pulled: Any) -> bool:
    """True when a pull entry in ``pulled`` holds a non-premise-check review whose verdict is PIVOT."""
    if not isinstance(pulled, Sequence) or isinstance(pulled, (str, bytes)):
        return False
    for entry in pulled:
        if not isinstance(entry, Mapping):
            continue
        reviews = entry.get("reviews")
        if reviews is None:
            reviews = entry.get("reviewVerdicts")
        if not isinstance(reviews, Sequence) or isinstance(reviews, (str, bytes)):
            continue
        for r in reviews:
            if (
                isinstance(r, Mapping)
                and r.get("reviewer") != "premise-check"
                and str(r.get("verdict") if r.get("verdict") is not None else "").upper() == "PIVOT"
            ):
                return True
    return False


def halt_carries_pivot(halted: Mapping) -> bool:
    """True when a `halted.json` record marks a PIVOT halt: its top-level `RESUME_LEDGER_PIVOT_FIELD`
    is True, or `blitz.pulled[]` / `blitz.regate.pulled[]` holds a non-premise-check PIVOT review
    (the PIVOT arm of `ask_compose._PULL_REVIEW_UNSAVEABLE_JS`). OK, BLOCKED, ABORT and
    premise-check entries never qualify. Pure; a non-mapping is False."""
    if not isinstance(halted, Mapping):
        return False
    if halted.get(RESUME_LEDGER_PIVOT_FIELD) is True:
        return True
    blitz = halted.get("blitz")
    if not isinstance(blitz, Mapping):
        return False
    regate = blitz.get("regate")
    return _pivot_in_pulled(blitz.get("pulled")) or (
        isinstance(regate, Mapping) and _pivot_in_pulled(regate.get("pulled"))
    )


def rulable_ids(rows: Any) -> tuple[str, ...]:
    """Ids of the register rows whose status is neither met nor waived and that no recorded
    out-of-scope ruling withholds, in register order; a row that is not a mapping is skipped. Pure."""
    # Deferred: requirements_ledger imports this module at load.
    from coordinator_core.ops.dispatch_emit.requirements_ledger import ruled_out_ids

    mappings = [r for r in rows if isinstance(r, dict)]
    out = set(ruled_out_ids(mappings))
    return tuple(
        str(r.get(rr.ROW_ID))
        for r in mappings
        if not rr.pm_obligation(r.get(rr.ROW_ANCHOR))
        and r.get(rr.ROW_STATUS) not in (rr.STATUS_MET, rr.STATUS_WAIVED) and str(r.get(rr.ROW_ID)) not in out
    )


@dataclass(frozen=True)
class LedgerHalt:
    """The pointer a ledger halt leaves beside its plan's dispatch reports: the run that halted,
    the plan and sizing it ran, and the register row ids that blocked it.

    ``halted == ALL_LANDED_HALT_KIND`` is synthesised at gate time for a plan whose rows are all
    landed and never persisted: ``to_json`` raises ValueError and ``from_json`` refuses the kind.
    Its run_id is the newest run that landed the plan, or "none" when unknown; halt_sha is None;
    blocking is the rulable register ids not met; remaining is the newest halt record's remaining
    for those ids, else {}.

    ``landed_since_halt``: ids of plan rows landed by commits newer than ``halt_sha``; filled only when
    the walk's ``ledger_sha`` equals ``halt_sha`` and empty otherwise (empty means no credit, never
    "everything landed after")."""

    run_id: str
    plan_rel: str
    sizing_rel: str
    blocking: tuple[str, ...]
    #: The halt commit's full sha; filled from git at resume, never persisted in the pointer.
    halt_sha: str | None = None
    remaining: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    halted: str = LEDGER_HALT_KIND
    outcome: str | None = None
    #: Derived from the halt chain at resume; never persisted in the pointer.
    carried_met: tuple[str, ...] = ()
    #: Open plan rows that no checkpoint or halt commit of this plan landed; derived at resume, never persisted.
    unlanded: tuple[str, ...] = ()
    #: Ids a claim-ruling added after the halt.
    ruled: tuple[str, ...] = ()
    #: Plan row ids landed after the halt commit; derived at resume, never persisted.
    landed_since_halt: frozenset = frozenset()
    #: The first halt of the run's halt chain; derived at resume, never persisted.
    since_sha: str | None = None
    #: Full shas of this plan's checkpoint commits newer than ``since_sha``; derived at resume, never persisted.
    since_halt_shas: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        if self.halted == ALL_LANDED_HALT_KIND:
            raise ValueError("an all-landed resume is derived at gate time and never persisted")
        out: dict[str, Any] = {
            "run_id": self.run_id,
            HALT_PLAN_FIELD: self.plan_rel,
            "sizing": self.sizing_rel,
            "blocking": list(self.blocking),
        }
        if self.halted != LEDGER_HALT_KIND:
            out["halted"] = self.halted
        if self.outcome is not None:
            out["outcome"] = self.outcome
        if self.ruled:
            out["ruled"] = list(self.ruled)
        return out

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "LedgerHalt":
        blocking = data["blocking"]
        if not isinstance(blocking, list) or not all(isinstance(b, str) for b in blocking):
            raise ValueError("blocking is not a list of str")
        halted = data.get("halted", LEDGER_HALT_KIND)
        outcome = data.get("outcome")
        if not isinstance(halted, str) or not halted:
            raise ValueError("halted is not a non-empty str")
        if halted == ALL_LANDED_HALT_KIND:
            raise ValueError("an all-landed resume is never a pointer on disk")
        if outcome is not None and not isinstance(outcome, str):
            raise ValueError("outcome is not a str")
        return cls(
            run_id=data["run_id"],
            plan_rel=data[HALT_PLAN_FIELD],
            sizing_rel=data["sizing"],
            blocking=tuple(blocking),
            halted=halted,
            outcome=outcome,
            ruled=tuple(str(r) for r in data.get("ruled") or ()),
        )


def ledger_halt_path(repo_root: Path, plan_rel: str) -> Path:
    """`<repo_root>/<dispatch report dir>/<plan stem>/ledger-halt.json`."""
    from coordinator_core.ops.dispatch_emit.emit import _DISPATCH_REPORT_DIR

    return Path(repo_root) / _DISPATCH_REPORT_DIR / Path(plan_rel).stem / LEDGER_HALT_FILE


def _relative_inside(value: str) -> bool:
    p = PurePosixPath(value.replace("\\", "/"))
    return bool(value) and not p.is_absolute() and ".." not in p.parts and not PureWindowsPath(value).is_absolute()


def read_ledger_halt(path: Path) -> LedgerHalt | None:
    """The halt pointer at ``path``, or None on an unreadable file, bad JSON, a missing or
    mistyped field, an unsafe run_id, or an absolute or escaping path. One read; pure."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        halt = LedgerHalt.from_json(data)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not (isinstance(halt.run_id, str) and safe_id(halt.run_id)):
        return None
    for rel in (halt.plan_rel, halt.sizing_rel):
        if not isinstance(rel, str) or not _relative_inside(rel):
            return None
    if halt.outcome is not None and not _relative_inside(halt.outcome):
        return None
    return halt


def write_run_outcome(repo_root: Path, run_id: str, outcome: dict[str, Any]) -> Path:
    """Atomically write the admitted keys of ``outcome`` to `<record_dir>/run-outcome.json` and
    return the path. Raises ValueError on an unsafe run id or an `inline_review` that is not a dict."""
    if not isinstance(outcome.get("inline_review"), dict):
        raise ValueError("run outcome needs an inline_review dict")
    path = record_dir(repo_root, run_id) / RUN_OUTCOME_FILE
    kept = {k: outcome[k] for k in RUN_OUTCOME_KEYS if k in outcome}
    if _criterion_status(kept["inline_review"]) not in _JUDGE_VERDICTS:
        stored = _criterion_of(_read_json_object(path) or {})
        if stored.get("authored_by") == ENGINE_JUDGE_AUTHOR and stored.get("status") in _ENGINE_RECORDED_STATUSES:
            kept["inline_review"] = {**kept["inline_review"], "criterion": stored}
    atomic_write_bytes(path, (json.dumps(kept, indent=2) + "\n").encode("utf-8"))
    return path


#: `inline_review.criterion.authored_by` of an engine-recorded verdict; differs from
#: `completion_gate.JUDGE_AGENT` so `completion_blockers` still blocks it.
ENGINE_JUDGE_AUTHOR = "engine:judge-coverage"
_JUDGE_VERDICTS = ("met", "not_met")
#: Criterion status of a run that concluded with no judge verdict: an engine gap, never a refusal of the ask.
JUDGE_MISSING_STATUS = "engine_judge_missing"
#: Halt kind of a conclusion that stopped for `JUDGE_MISSING_STATUS`; its refire re-runs the judge leg.
HALT_JUDGE_MISSING = "judge_missing"
_ENGINE_RECORDED_STATUSES = (*_JUDGE_VERDICTS, JUDGE_MISSING_STATUS)


def _criterion_of(outcome: Mapping) -> dict[str, Any]:
    review = outcome.get("inline_review")
    criterion = review.get("criterion") if isinstance(review, dict) else None
    return criterion if isinstance(criterion, dict) else {}


def _criterion_status(review: Any) -> Any:
    return _criterion_of({"inline_review": review}).get("status")


def judge_missing_refire_next_action(*, run_id: str, sizing_rel: str) -> dict:
    """The refire envelope of a `HALT_JUDGE_MISSING` halt: one engine-ask refire that re-runs the judge leg, work kept."""
    return refire_next_action_for(
        HALT_JUDGE_MISSING, run_id=run_id, sizing_rel=sizing_rel,
        detail="no exit-criterion judge verdict at conclusion (engine gap, not a refusal of the ask); "
        "re-fire to re-run the judge leg, the work is kept",
    )


def record_terminal_judge_at(record_path: Path) -> bool:
    """Record `inline_review.criterion.status` `JUDGE_MISSING_STATUS` in `<record_path>/run-outcome.json`
    when it is not already met, not_met or that status; True when written. One read, at most one write,
    no subprocess."""
    path = Path(record_path) / RUN_OUTCOME_FILE
    data = _read_json_object(path) or {}
    old = _criterion_of(data)
    if old.get("status") in _JUDGE_VERDICTS or (
        old.get("status") == JUDGE_MISSING_STATUS and old.get("authored_by") == ENGINE_JUDGE_AUTHOR
    ):
        return False
    kept = {k: data[k] for k in RUN_OUTCOME_KEYS if k in data}
    review = dict(kept["inline_review"]) if isinstance(kept.get("inline_review"), dict) else {}
    review["criterion"] = {
        **old,
        "status": JUDGE_MISSING_STATUS,
        "authored_by": ENGINE_JUDGE_AUTHOR,
        "reason": "no exit-criterion judge verdict at conclusion",
        "prior_status": old.get("status"),
    }
    kept["inline_review"] = review
    atomic_write_bytes(path, (json.dumps(kept, indent=2) + "\n").encode("utf-8"))
    return True


def read_run_outcome(repo_root: Path, run_id: str) -> dict[str, Any] | None:
    """The run's recorded outcome (admitted keys only), or None on an unsafe run id, an unreadable
    or malformed file, or a missing `inline_review` dict. One read."""
    try:
        data = _read_json_object(record_dir(repo_root, run_id) / RUN_OUTCOME_FILE)
    except ValueError:
        return None
    if data is None or not isinstance(data.get("inline_review"), dict):
        return None
    return {k: data[k] for k in RUN_OUTCOME_KEYS if k in data}


#: Names the baton an M+ run minted. Its own file, not a `run.json` key: `requirements_ledger.start`
#: rewrites `run.json` with two keys, dropping any other, and its presence marks a run ledger-bearing.
RUN_BATON_FILE = "run-baton.json"


def _safe_baton_rel(baton_rel: Any) -> str | None:
    """``baton_rel`` as a forward-slash repo-relative path, or None when empty, absolute or climbing."""
    if not isinstance(baton_rel, str):
        return None
    posix = baton_rel.replace("\\", "/")
    if not posix.strip() or PurePosixPath(posix).is_absolute() or PureWindowsPath(posix).drive:
        return None
    if ".." in posix.split("/"):
        return None
    return posix


def write_run_baton(repo_root: Path, run_id: str, baton_rel: str) -> Path:
    """Atomically write the minted baton's repo-relative path to `<record_dir>/run-baton.json` and
    return the path. Raises ValueError on an unsafe run id or an empty, absolute or `..` baton path."""
    rel = _safe_baton_rel(baton_rel)
    if rel is None:
        raise ValueError(f"baton path {baton_rel!r} is not a repo-relative path")
    path = record_dir(repo_root, run_id) / RUN_BATON_FILE
    atomic_write_bytes(path, (json.dumps({"baton": rel}) + "\n").encode("utf-8"))
    return path


def read_run_baton(repo_root: Path, run_id: str) -> str | None:
    """The run's recorded baton path (forward-slash, repo-relative), or None on an unsafe run id, an
    unreadable or malformed file, or a non-str or unsafe `baton`. One read."""
    try:
        data = _read_json_object(record_dir(repo_root, run_id) / RUN_BATON_FILE)
    except ValueError:
        return None
    return None if data is None else _safe_baton_rel(data.get("baton"))


RUN_STAGES = ("minted", "staged", "halted", "landed")

_RUN_STAGE_LOCKS: dict[str, "threading.RLock"] = {}
_RUN_STAGE_LOCKS_GUARD = threading.Lock()
_RUN_STAGE_HELD = threading.local()
RUN_STAGE_LOCK_TIMEOUT = 0.10
DURABLE_STAGE_LOCK_TIMEOUT = 0.90


class RunStageLockTimeout(OSError):
    """A run's evidence publication section could not be entered in time."""


def _run_stage_root(path: Path) -> Path | None:
    for base in (Path(RECORD_DIR_ROOT), Path(RUN_DIR_ROOT)):
        if path.parent.parts[-len(base.parts):] == base.parts:
            return path.parents[len(base.parts)]
    return None


def _run_stage_lock_path(record_path: Path) -> Path:
    path = Path(record_path).resolve()
    root = _run_stage_root(path)
    if root is not None:
        return root / ".coordinator-local" / "run-stage-locks" / (path.name + ".lock")
    return path.parent / ".run-stage-locks" / (path.name + ".lock")


def _initial_halt_present(record_path: Path) -> bool:
    path = Path(record_path).resolve()
    root = _run_stage_root(path)
    directories = [path]
    if root is not None:
        directories = [root / base / path.name for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT)]
    for directory in directories:
        try:
            (directory / "halted.json").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


@contextmanager
def run_stage_section(record_path: Path, *, timeout: float = RUN_STAGE_LOCK_TIMEOUT):
    """Per-run reentrant kernel lock, shared by admission and evidence writers."""
    from coordinator_core.locked_write import LockTimeout, _acquire_flock, _plat_unlock

    path = _run_stage_lock_path(record_path)
    key = os.path.normcase(str(path))
    held = getattr(_RUN_STAGE_HELD, "keys", None)
    if held is None:
        held = _RUN_STAGE_HELD.keys = set()
    if key in held:
        yield
        return
    deadline = time.monotonic() + timeout
    with _RUN_STAGE_LOCKS_GUARD:
        lock = _RUN_STAGE_LOCKS.setdefault(key, threading.RLock())
    if not lock.acquire(timeout=max(0, deadline - time.monotonic())):
        raise RunStageLockTimeout(f"run-stage lock timed out: {record_path.name}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                _acquire_flock(fd, max(0, deadline - time.monotonic()))
            except LockTimeout as exc:
                raise RunStageLockTimeout(f"run-stage lock timed out: {record_path.name}") from exc
            held.add(key)
            try:
                yield
            finally:
                held.remove(key)
                _plat_unlock(fd)
        finally:
            os.close(fd)
    finally:
        lock.release()


def _locks_run_stage(
    record_of: Callable[..., Path] = lambda record_path, *_a, **_k: record_path,
    *, best_effort: bool = False, durable: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Serialize the wrapped run-stage read-modify-write across threads and processes."""

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def locked(*args: Any, **kwargs: Any) -> Any:
            try:
                record_path = Path(record_of(*args, **kwargs))
            except ValueError:
                return fn(*args, **kwargs)
            try:
                timeout = DURABLE_STAGE_LOCK_TIMEOUT if durable else RUN_STAGE_LOCK_TIMEOUT
                with run_stage_section(record_path, timeout=timeout):
                    return fn(*args, **kwargs)
            except RunStageLockTimeout as exc:
                if durable:
                    logging.getLogger(__name__).error("RunStageLockTimeout: %s (%s)", exc, fn.__name__)
                if best_effort:
                    return False
                raise
            except OSError:
                if best_effort:
                    return False
                raise

        return locked

    return wrap


#: Moment a same-id resume re-armed the run wall; absent on a run never resumed. The reaper measures
#: the wall from it, falling back to `started_at`, which stays provenance.
WALL_START_FIELD = "wall_started_at"


def _stage_after_mint_stamp(stage: str, prior: dict[str, Any] | None) -> str:
    """The stage a stamp records. A `minted` stamp over a run already past mint never demotes it: a
    `staged` record, or a `halted` one carrying `staged_at`, reads `staged`; a `landed` record stays
    `landed`. Every other stamp is taken as given."""
    if stage != "minted" or not prior:
        return stage
    was = prior.get("stage")
    if was == "staged" or (was == "halted" and "staged_at" in prior):
        return "staged"
    if was == "landed":
        return "landed"
    return stage


def rearms_run_wall(prior: dict[str, Any] | None, stage: str) -> bool:
    """True when a `stage` stamp over `prior` re-arms the run wall: a `minted`/`staged` stamp over a
    `halted` record (a same-id resume). A restage of a live run never does."""
    return bool(prior) and stage in ("minted", "staged") and prior.get("stage") == "halted"


#: run-stage.json key holding the session that first stamped the run; the resume gate counts it as an owner.
SUBMITTER_FIELD = "submitter_session_id"

_HALT_PASSABLE_STAGES = frozenset({"halted", "landed"})


class RunHalted(RuntimeError):
    """A further stage was stamped over a run whose `halted.json` records `wall_timeout`: the launcher
    must exit. Not a ValueError or OSError, so `stamp_run_stage_at`'s best-effort wrapper lets it
    through. A resume rewrites the marker to `resumed` before it stamps (`halt_pauses.resume_paused`, the emit
    rebound and the Claude Workflow hook each mark it), so it never meets this."""

    def __init__(self, record_path: Path, stage: str) -> None:
        super().__init__(f"run {Path(record_path).name} halted wall_timeout; stage {stage!r} refused")
        self.record_path = Path(record_path)
        self.stage = stage


def _wall_timeout_halted(record_path: Path) -> bool:
    """True when the run's marker is a live `halted` one for `wall_timeout`. An absent or unreadable
    marker reads not halted (a check that cannot run allows)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        marker = halted_run.read_strict(Path(record_path))
    except Exception:  # noqa: BLE001 -- unknown: the stamp goes through
        return False
    return bool(marker) and marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") == "wall_timeout"


def _predecessor_submitter(record_path: Path) -> tuple[bool, str | None]:
    """`(linked, submitter)`: whether `<record_path>/run.json` names a run this one resumes or supersedes, and
    the submitter that run's stage record carries, else None."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    run = rl.read_run(record_path) or {}
    names = [run[k] for k in (rl.RESUMED_FROM_FIELD, rl.SUPERSEDES_FIELD) if isinstance(run.get(k), str) and rl.safe_id(run[k])]
    for name in names:
        stage = _read_json_object(record_path.parent / name / RUN_STAGE_FILE) or {}
        for key in (SUBMITTER_FIELD, "session_id"):
            if isinstance(stage.get(key), str) and stage[key]:
                return True, stage[key]
    return bool(names), None


@_locks_run_stage(durable=True)
def write_run_stage_at(
    record_path: Path, stage: str, *, steps_planned: int | None = None, now: str | None = None,
    warp_run: str | None = None, session_id: str | None = None, rag_use: dict[str, Any] | None = None,
) -> Path:
    """Atomically write `stage` into `<record_path>/run-stage.json` and return the path. `rag_use`
    (a `dispatch.stage_rag_gate` reply) is written as the record's `rag_use` key when given and kept
    from the prior file otherwise. One read of
    the prior file, one write. `session_id`/`started_at` come from the prior file; the first stamp of
    any stage sets them (`session_id` null when unresolvable), so a run that never passed the ledger
    start still projects as a `WorkflowRun`. The first stamp records `session_id` when given, else the
    request's carried caller session, else the submitter of the run this one resumes or supersedes (null
    when that run names none), else (cold only) the process environment's. A warm-served request with
    none of these records null, never the engine spawner's. `steps_planned` is kept from the
    prior file unless given. A `minted`/`staged` stamp over a halted prior (`rearms_run_wall`) re-arms
    the run wall: it writes `WALL_START_FIELD`.
    Raises RunHalted for any stage but `halted`/`landed` over a `wall_timeout` halt marker, and ValueError
    on a stage outside RUN_STAGES. A durable lock timeout is reported and raises RunStageLockTimeout."""
    from datetime import datetime, timezone

    if stage not in _HALT_PASSABLE_STAGES and _wall_timeout_halted(Path(record_path)):
        raise RunHalted(Path(record_path), stage)
    if stage not in RUN_STAGES:
        raise ValueError(f"run stage {stage!r} is not one of {RUN_STAGES}")
    path = Path(record_path) / RUN_STAGE_FILE
    prior = _read_json_object(path)
    stamp = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data: dict[str, Any] = dict(prior) if prior else {}
    if "started_at" not in data:
        from coordinator_core.session.core import carried_session_id, in_warm_served_request, resolve_session_id

        data["session_id"] = session_id or carried_session_id()
        if not data["session_id"]:
            linked, submitter = _predecessor_submitter(Path(record_path))
            data["session_id"] = submitter if linked or in_warm_served_request() else resolve_session_id() or None
        data["started_at"] = stamp
        if data["session_id"]:
            data[SUBMITTER_FIELD] = data["session_id"]
    if rearms_run_wall(prior, stage):
        data[WALL_START_FIELD] = stamp
        data.pop("fire_id", None)
        data.pop("registration_generation", None)
        if data.get(PHASE_FIELD) in _TAIL_PHASES:
            data[PHASE_FIELD] = "executing"
    stage = _stage_after_mint_stamp(stage, prior)
    data["stage"] = stage
    data["last_activity_at"] = stamp
    if stage == "minted":
        data.pop("plan_started_at", None)
    if stage == "staged" and "staged_at" not in data:
        data["staged_at"] = stamp
    if steps_planned is not None:
        data["steps_planned"] = int(steps_planned)
    if warp_run:
        data["warp_run"] = warp_run
    if rag_use:
        data["rag_use"] = rag_use
    atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return path


HEARTBEAT_MIN_S = 60.0
_HEARTBEAT_TERMINAL = frozenset({"halted", "complete", "landed"})

RUN_PHASES = ("executing", "plan-author", "review", "testing", "verifying", "committing")
#: Steps past execution; a resume drops them back to `executing`.
_TAIL_PHASES = frozenset({"testing", "verifying", "committing"})


@_locks_run_stage(best_effort=True)
def stamp_run_phase_at(record_path: Path, phase: str, *, now: str | None = None) -> bool:
    """Set `phase` (one of `RUN_PHASES`) on `<record_path>/run-stage.json` and advance `last_activity_at`.
    True when it wrote. False for an unknown phase, an absent, malformed, stage-less or terminal
    (halted/landed) record, or a record already at `phase`. `stage` is untouched. One read, at most one
    atomic write; never raises."""
    from datetime import datetime, timezone

    if phase not in RUN_PHASES:
        return False
    path = Path(record_path) / RUN_STAGE_FILE
    try:
        data = _read_json_object(path)
        if not data:
            return False
        stage = data.get("stage")
        if not isinstance(stage, str) or not stage or stage in _HEARTBEAT_TERMINAL:
            return False
        if data.get(PHASE_FIELD) == phase:
            return False
        data[PHASE_FIELD] = phase
        data["last_activity_at"] = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except (ValueError, OSError):
        return False
    return True


#: run-stage.json key stamped when a resume relaunches the run: the stage file's proof the run executes again.
RESUMED_AT_FIELD = "resumed_at"


@_locks_run_stage(best_effort=True)
def stamp_run_resumed_at(record_path: Path, *, now: str | None = None) -> bool:
    """Stamp `resumed_at`, `phase` `executing` and a fresh `last_activity_at` on a non-terminal run-stage
    record; `stage` is untouched. False (no write) for an absent, malformed or stage-less record or one at
    `halted`/`landed`/`complete`. Never raises."""
    from datetime import datetime, timezone

    path = Path(record_path) / RUN_STAGE_FILE
    try:
        data = _read_json_object(path)
        stage = data.get("stage") if data else None
        if not isinstance(stage, str) or not stage or stage in _HEARTBEAT_TERMINAL:
            return False
        stamp = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        data[RESUMED_AT_FIELD] = stamp
        data[PHASE_FIELD] = "executing"
        data["last_activity_at"] = stamp
        atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except (ValueError, OSError):
        return False
    return True


@_locks_run_stage()
def stamp_agent_dispatch_at(record_path: Path, phase: str = "") -> bool:
    """An agent dispatch of the run: `stamp_run_phase_at` for a labelled `phase`, else (no phase, or the phase already set) a `touch_run_activity` heartbeat, so a dispatch always advances `last_activity_at` within the throttle. A `minted` run takes only the heartbeat for an execution-side `phase`. True when it wrote; never raises."""
    try:
        # invariant: the drain sweep reads `minted` plus `executing` as a stalled launcher child.
        if phase == "executing" or phase in _TAIL_PHASES:
            data = _read_json_object(Path(record_path) / RUN_STAGE_FILE)
            if data and data.get("stage") == "minted":
                phase = ""
        if phase and stamp_run_phase_at(record_path, phase):
            return True
        return touch_run_activity(record_path)
    except Exception:  # noqa: BLE001 -- a liveness stamp never surfaces a failure
        return False


@_locks_run_stage(best_effort=True)
def touch_run_activity(record_path: Path, *, now: "datetime | None" = None) -> bool:
    """Advance `<record_path>/run-stage.json`'s `last_activity_at` only, at most once per `HEARTBEAT_MIN_S`.

    True when it wrote. False for an absent, malformed, stage-less or terminal file, or a stamp younger
    than the throttle (nothing written). `stage` and every other key are untouched, except that a
    record past `minted` with no `phase` gets `phase` `executing` in the same write, which the throttle
    never defers. A `minted` run never gains `executing` here: it has not dispatched, and its phase is
    only a subagent-start label (`stamp_run_phase_at`).
    One read, at most one atomic write; never raises on an unwritable file."""
    from datetime import datetime, timezone

    path = Path(record_path) / RUN_STAGE_FILE
    data = _read_json_object(path)
    if not data:
        return False
    stage = data.get("stage")
    if not isinstance(stage, str) or not stage or stage in _HEARTBEAT_TERMINAL:
        return False
    moment = now or datetime.now(timezone.utc)
    first_phase = PHASE_FIELD not in data and stage != "minted"
    if not first_phase:
        try:
            last = datetime.fromisoformat(str(data.get("last_activity_at")).strip().replace("Z", "+00:00"))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if (moment - last).total_seconds() < HEARTBEAT_MIN_S:
                return False
        except ValueError:
            pass
    else:
        data[PHASE_FIELD] = "executing"
    data["last_activity_at"] = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except OSError:
        return False
    return True


_DEFERRED_HEARTBEATS: dict[str, "threading.Thread"] = {}
_DEFERRED_GUARD = threading.Lock()


def touch_run_activity_deferred(record_path: Path) -> "threading.Thread | None":
    """`touch_run_activity` on a daemon thread, one pending stamp per `record_path`: the caller never
    waits on the read or the write. Returns the thread, or None when a stamp for this run is already
    pending (the second call coalesces into it) or no thread could start. Never raises.
    Trap: a process that exits before the thread writes loses that one throttle stamp; the stamp is
    liveness, not truth."""
    key = str(record_path)

    def run() -> None:
        try:
            touch_run_activity(Path(key))
        except Exception:  # noqa: BLE001 -- a liveness stamp never surfaces a failure
            pass
        finally:
            with _DEFERRED_GUARD:
                _DEFERRED_HEARTBEATS.pop(key, None)

    thread = threading.Thread(target=run, name="run-activity-heartbeat", daemon=True)
    with _DEFERRED_GUARD:
        if key in _DEFERRED_HEARTBEATS:
            return None
        _DEFERRED_HEARTBEATS[key] = thread
    try:
        thread.start()
    except RuntimeError:
        with _DEFERRED_GUARD:
            _DEFERRED_HEARTBEATS.pop(key, None)
        return None
    return thread


PLAN_STARTED_FIELD = "plan_started_at"


@_locks_run_stage(best_effort=True)
def stamp_plan_phase_at(record_path: Path, *, now: str | None = None) -> bool:
    """Record that the run's Workflow began its plan stage: set `plan_started_at` (first stamp wins)
    and advance `last_activity_at` on a `minted` run-stage record; `stage` stays `minted`. True when
    it wrote. False for an absent or malformed record, any stage past minted, or an already-stamped
    run. One read, at most one atomic write; never raises."""
    from datetime import datetime, timezone

    path = Path(record_path) / RUN_STAGE_FILE
    try:
        data = _read_json_object(path)
        if not data or data.get("stage") != "minted" or PLAN_STARTED_FIELD in data:
            return False
        stamp = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        data[PLAN_STARTED_FIELD] = stamp
        data["last_activity_at"] = stamp
        atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except (ValueError, OSError):
        return False
    return True


def stamp_plan_phase(repo_root: Path, run_id: str) -> bool:
    """`stamp_plan_phase_at` over the run's record dir; False on an unsafe run id."""
    try:
        return stamp_plan_phase_at(record_dir(repo_root, run_id))
    except ValueError:
        return False


@_locks_run_stage()
def adopt_run_stage_at(record_path: Path, session_id: str, *, now: str | None = None) -> Path:
    """Rewrite `<record_path>/run-stage.json`'s `session_id` to `session_id`, appending the prior one to
    `adopted_from`; `started_at`, `stage` and `steps_planned` stay. Raises ValueError when the file is
    absent or malformed, or `session_id` is empty."""
    from datetime import datetime, timezone

    path = Path(record_path) / RUN_STAGE_FILE
    data = _read_json_object(path)
    if data is None or not isinstance(session_id, str) or not session_id:
        raise ValueError(f"cannot adopt {path}: no run-stage record or empty session id")
    old = data.get("session_id")
    adopted = [s for s in data.get("adopted_from") or [] if isinstance(s, str)]
    if isinstance(old, str) and old and old != session_id and old not in adopted:
        adopted.append(old)
    data["session_id"] = session_id
    data["adopted_from"] = adopted
    data["last_activity_at"] = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return path


@_locks_run_stage(durable=True)
def record_driver_session_at(record_path: Path, session_id: str, *, initial_only: bool = False) -> Path:
    """Append `session_id` to `<record_path>/run-stage.json`'s `driver_session_ids` (once); every other field
    stays. The stall detector reads these sessions for liveness beside `session_id`. Raises ValueError when
    the file is absent or malformed, or `session_id` is empty."""
    path = Path(record_path) / RUN_STAGE_FILE
    if initial_only and _initial_halt_present(path.parent):
        raise ValueError(f"cannot record an initial driver on halted run {path.parent.name}")
    data = _read_json_object(path)
    if data is None or not isinstance(session_id, str) or not session_id:
        raise ValueError(f"cannot record a driver on {path}: no run-stage record or empty session id")
    drivers = [s for s in data.get("driver_session_ids") or [] if isinstance(s, str)]
    if session_id not in drivers:
        drivers.append(session_id)
    data["driver_session_ids"] = drivers
    original = path.read_bytes() if initial_only else None
    atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    if initial_only and _initial_halt_present(path.parent):
        # A halt must publish even if a wedged holder exhausts its lock wait.
        atomic_write_bytes(path, original)
        raise ValueError(f"halt published during initial driver claim on {path.parent.name}")
    return path


def write_run_stage(
    repo_root: Path, run_id: str, stage: str, *, steps_planned: int | None = None, rag_use: dict[str, Any] | None = None,
) -> Path:
    """`write_run_stage_at` over the run's record dir. Raises ValueError on a bad stage or an unsafe
    run id."""
    return write_run_stage_at(record_dir(repo_root, run_id), stage, steps_planned=steps_planned, rag_use=rag_use)


def read_run_stage(repo_root: Path, run_id: str) -> dict[str, Any] | None:
    """The run's stage record, or None on an unsafe run id or an absent or malformed file. One read."""
    try:
        return _read_json_object(record_dir(repo_root, run_id) / RUN_STAGE_FILE)
    except ValueError:
        return None


@_locks_run_stage(lambda repo_root, run_id, *_a, **_k: record_dir(repo_root, run_id), best_effort=True)
def stamp_run_fire(
    repo_root: Path, run_id: str, fire_id: str, registration_generation: str | None = None,
) -> bool:
    """Bind the run's stage record to the headless fire that just reserved it.

    Sets `fire_id` and `registration_generation` (dropped when None, so a prior owner's token never
    labels this fire). True when it wrote. False, nothing written, for an unsafe run id, an absent or
    malformed record, or a halted/landed one: a terminal stage belongs to a superseded attempt. The one
    exception: a halted stage whose halt is a stale detached-emit failure with its script standing is
    superseded (`halted_run.supersede_detached_emit_halt`) and bound as `staged`.
    Never raises."""
    try:
        path = record_dir(repo_root, run_id) / RUN_STAGE_FILE
        data = _read_json_object(path)
        if data and fire_id and data.get("stage") == "halted":
            from coordinator_core.ops.dispatch_emit import halted_run

            if halted_run.supersede_detached_emit_halt(repo_root, run_id, fire_id):
                data["stage"] = "staged"
        if not data or data.get("stage") in _HEARTBEAT_TERMINAL or not fire_id:
            return False
        data["fire_id"] = fire_id
        if registration_generation:
            data["registration_generation"] = registration_generation
        else:
            data.pop("registration_generation", None)
        atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except (ValueError, OSError):
        return False
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    halt_resume_record.promote_pending_refire(path.parent, fire_id)  # a parked refire launch is now bound
    return True


def stamp_run_stage(
    repo_root: Path, run_id: str, stage: str, *, steps_planned: int | None = None, session_id: str | None = None,
    rag_use: dict[str, Any] | None = None,
) -> None:
    """Best-effort `write_run_stage`: a ValueError or OSError never reaches the op it rides on."""
    try:
        stamp_run_stage_at(
            record_dir(repo_root, run_id), stage, steps_planned=steps_planned, session_id=session_id,
            rag_use=rag_use,
        )
    except ValueError:
        pass


def publish_request_fire(repo_root: Path, run_id: str, fire_id: str, owner, reserved_at: float | None) -> tuple[str | None, bool]:
    """Associate a reserved fire with its current admission, reporting whether the stage was handled."""
    from coordinator_core.ops.dispatch_emit.requirements_ledger import read_run, verified_route
    from coordinator_core.tui_status.session_status import SessionStatusStore

    try:
        run = read_run(record_dir(repo_root, run_id)) or {}
        route = verified_route(run)
        generation = run.get("request_generation")
        if not isinstance(generation, str) or route is None or route["session_id"] != owner.session_id:
            return None, False
        store = SessionStatusStore()
        if store.bind_request_run(owner, repo_root, generation, run_id, fire_id=fire_id, reserved_at=reserved_at,
                                  stamp_fire=lambda: stamp_run_fire(repo_root, run_id, fire_id, owner.generation)):
            return generation, True
        # A stale reservation for this same run must not overwrite a newer stage stamp.
        current = store.request_binding(owner.session_id, repo_root)
        if current is not None and current.get("run_id") == run_id:
            return None, True
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None, False


def stamp_run_stage_at(
    record_path: Path, stage: str, *, steps_planned: int | None = None, warp_run: str | None = None,
    session_id: str | None = None, rag_use: dict[str, Any] | None = None,
) -> None:
    """Best-effort `write_run_stage_at`: a ValueError or OSError never reaches the op it rides on; `RunHalted` does."""
    try:
        write_run_stage_at(
            record_path, stage, steps_planned=steps_planned, warp_run=warp_run, session_id=session_id,
            rag_use=rag_use,
        )
    except RunStageLockTimeout:
        return  # The mandatory write reported the timeout; no terminal judge without the stamp.
    except (ValueError, OSError):
        pass
    if stage == "landed":
        try:
            record_terminal_judge_at(record_path)
        except (ValueError, OSError):
            pass


#: Record dirs older than this are not scanned for an ask a research close settles; the drain's sweep window.
CLOSED_ASK_LOOKBACK_SECONDS = 24 * 3600


def stamp_closed_research_asks(
    repo_root: Path, run_id: str, sizing_rel: str | None, *, now: float | None = None,
) -> list[str]:
    """Stamp `landed` on every ask still at `minted` that a committed research close settles; returns their ids.

    An ask is settled when its id is `run_id`, or its `run.json` names `sizing_rel`. Only a never-staged
    `minted` record with no `warp_run` is stamped, so the never-launched sweep skips it and the run is
    not judged. One scandir, one run-stage read per recent `ask-*` dir, no git spawn. Never raises."""
    import time

    root = Path(repo_root)
    cutoff = (time.time() if now is None else now) - CLOSED_ASK_LOOKBACK_SECONDS
    norm = PurePosixPath(sizing_rel.replace("\\", "/")).as_posix() if sizing_rel else None
    stamped: list[str] = []
    names: list[str] = []
    try:
        with os.scandir(root / RECORD_DIR_ROOT) as it:
            for e in it:
                if not e.name.startswith("ask-"):
                    continue
                try:
                    if e.name == run_id or e.stat().st_mtime >= cutoff:
                        names.append(e.name)
                except OSError:
                    continue
    except OSError:
        return stamped
    for name in sorted(names):
        try:
            if not safe_id(name):
                continue
            rd = record_dir(root, name)
            stage = _read_json_object(rd / RUN_STAGE_FILE)
            if not stage or stage.get("stage") != "minted" or stage.get("warp_run") or "staged_at" in stage:
                continue
            if name != run_id:
                named = (_read_json_object(rd / "run.json") or {}).get("sizing_rel")
                if not (norm and isinstance(named, str) and PurePosixPath(named.replace("\\", "/")).as_posix() == norm):
                    continue
            write_run_stage_at(rd, "landed")
            stamped.append(name)
        except (ValueError, OSError):
            continue
    return stamped


def write_ledger_halt(path: Path, halt: LedgerHalt) -> None:
    """Atomically write ``halt`` to ``path``."""
    atomic_write_bytes(path, (json.dumps(halt.to_json(), indent=2) + "\n").encode("utf-8"))


class ResumePlan(NamedTuple):
    """`sizing_fire.resumable_plan`'s return: the plan to resume and the ids of its rows still
    to run, in spine order; ``ledger`` is the halt pointer a ledger-halted run resumes from;
    ``landed_open`` is ``(row id, landing sha)`` for each row still ``open`` on disk that a
    commit landed. ``held`` is ``(row id, reason)`` for rows a blocking ledger item names that the
    gate did not hand the stage."""

    plan_rel: str
    incomplete: tuple[str, ...]
    ledger: LedgerHalt | None = None
    landed_open: tuple[tuple[str, str], ...] = ()
    #: Row ids whose finished product a halted run kept, from the run ``kept_run``.
    kept: tuple[str, ...] = ()
    kept_run: str | None = None
    held: tuple[tuple[str, str], ...] = ()
    #: ``(row id, reason)`` for each spine row the gate does not hand the stage.
    not_run_reasons: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class GateVerdict:
    """dispatch.ask_gate reply: an arm to run, or a halt dict
    {"kind": HALT_*, "reason": str, "touchpoint"?: str, "route"?: str,
    "fire"?: list[str]} (a research halt's one ready Workflow call); the verdict's
    "design_route" key carries the sizing's payload and never halts; baton is the
    minted {"id", "path"} at an M+ arm."""

    arm: str | None
    halt: dict | None
    baton: dict | None = None
    # Set only when the engine's size rule discharged a null `exit_criterion.accepted`: the
    # sizing object cannot carry this, so the verdict is the record that nobody was asked.
    acceptance: dict | None = None
    # Plan path of an accepted, unfired sizing: the script stages it instead of authoring one.
    resume_plan: str | None = None
    # With `resume_plan`: the ids of its rows still to run; the script stages only these.
    resume_rows: list[str] | None = None
    # With `resume_plan`: the J<n> ruling ids the ledger still owes; empty means no apply-rulings leg.
    pending_rulings: list[str] | None = None
    # Plan path of the spine the gate minted at M+ from a sizing whose acceptance rows are all
    # concrete: the script reviews it instead of planning.
    spine_plan: str | None = None
    # Set only when the request carried `record`: {"ok": bool, "error"?: str}, the ruling's write.
    recorded: dict | None = None
    # Set when a ledger-halted run's row was satisfied out of band: the halt pointer's JSON.
    resume_ledger: dict | None = None
    # The design-registry brief the plan author owes (design_conformance.brief_text); emitted
    # under DESIGN_BRIEF_KEY only when non-empty.
    design_brief: str = ""
    # The sizing's design_route payload (design_route.read); emitted under DESIGN_ROUTE_KEY
    # only when not None.
    design_route: dict | None = None
    # A refused plan whose bytes are unchanged and whose carried reviews now pass: resume without re-planning.
    resume_ready: bool = False

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "arm": self.arm,
            "halt": self.halt,
            "baton": self.baton,
            "resume_plan": self.resume_plan,
            "resume_rows": list(self.resume_rows) if self.resume_rows is not None else None,
        }
        if self.resume_ready:
            out["resume_ready"] = True
        if self.design_brief:
            out["design_brief"] = self.design_brief
        if self.design_route is not None:
            out[DESIGN_ROUTE_KEY] = self.design_route
        if self.resume_ledger is not None:
            out[RESUME_LEDGER_KEY] = self.resume_ledger
        if self.recorded is not None:
            out["recorded"] = self.recorded
        if self.acceptance is not None:
            out["acceptance"] = self.acceptance
        if self.pending_rulings is not None:
            out["pending_rulings"] = list(self.pending_rulings)
        if self.spine_plan is not None:
            out["spine_plan"] = self.spine_plan
        return out


#: Closed set of `ManifestRow.route_source` values.
ROUTE_SOURCES = ("route-table", "overlay", "default")


@dataclass(frozen=True)
class ManifestRow:
    id: str
    agent_type: str
    model: str
    brief_path: str
    writes: tuple[str, ...]
    wave: int
    #: The rows this one waits on (`DagNode.after`): never a whole earlier wave.
    deps: tuple[str, ...] = ()
    #: Rows sharing a non-empty `group` share one agent; each keeps its own `_runRow` entry.
    group: str = ""
    #: Work-class route (`agent_route.Route.to_json()`); `None` for a row the routing table did not touch.
    route: Optional[dict[str, Any]] = None
    #: Register row ids this row delivers.
    register_rows: tuple[str, ...] = ()
    #: Run id whose halt kept this row's finished product; the row is staged kept, not executed.
    kept_from: str = ""
    #: True for a row that adopts stranded dirt under review; it writes nothing by design, so
    #: the no-change rules skip its paths. Serialised only when true.
    adopts_stranded: bool = False
    #: The row's reasoning-effort tag; serialised only when set, and part of the shared-agent key.
    effort: Optional[str] = None
    #: Where the row's agent choice came from; one of `ROUTE_SOURCES`. Always serialised.
    route_source: str = "default"
    #: Code-index (RAG) calls the row made; `None` until measured. Always serialised.
    rag_calls: Optional[int] = None
    #: Binding-resolved family and role for a stage-role row, with the claude fallback brief it
    #: reruns on; each serialised only when non-empty.
    family: str = ""
    stage_role: str = ""
    fallback_brief_path: str = ""
    fallback_agent_type: str = ""
    #: Directory prefixes the row's brief grants beyond `writes`; serialised only when non-empty.
    writes_under: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.route_source not in ROUTE_SOURCES:
            raise ValueError(f"route_source {self.route_source!r} not in {ROUTE_SOURCES}")

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "agent_type": self.agent_type,
            "model": self.model,
            "brief_path": self.brief_path,
            "writes": list(self.writes),
            "wave": self.wave,
            "deps": list(self.deps),
            "route_source": self.route_source,
            "rag_calls": self.rag_calls,
        }
        if self.effort is not None:
            out["effort"] = self.effort
        if self.group:
            out["group"] = self.group
        if self.route is not None:
            out["route"] = self.route
        if self.register_rows:
            out["register_rows"] = list(self.register_rows)
        if self.kept_from:
            out["kept_from"] = self.kept_from
        if self.adopts_stranded:
            out["adopts_stranded"] = True
        for key in ("family", "stage_role", "fallback_brief_path", "fallback_agent_type"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.writes_under:
            out["writes_under"] = list(self.writes_under)
        return out

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "ManifestRow":
        return cls(
            id=data["id"],
            agent_type=data["agent_type"],
            model=data["model"],
            brief_path=data["brief_path"],
            writes=tuple(data["writes"]),
            wave=data["wave"],
            deps=tuple(data.get("deps") or ()),
            group=data.get("group") or "",
            route=data.get("route"),
            register_rows=tuple(str(r) for r in data.get("register_rows") or ()),
            kept_from=str(data.get("kept_from") or ""),
            adopts_stranded=bool(data.get("adopts_stranded")),
            route_source=str(data.get("route_source") or "default"),
            rag_calls=data.get("rag_calls"),
            family=str(data.get("family") or ""),
            stage_role=str(data.get("stage_role") or ""),
            fallback_brief_path=str(data.get("fallback_brief_path") or ""),
            fallback_agent_type=str(data.get("fallback_agent_type") or ""),
            writes_under=tuple(str(p) for p in data.get("writes_under") or ()),
        )


@dataclass(frozen=True)
class GatedRow:
    """A row withheld from the run; ``reason`` is ``external_gate`` or
    ``transitive_gate_closure`` and ``gate`` describes the blocking gate.
    ``owner_root`` is the owner repo's checkout on this box, filled at stage time;
    ``""`` when the box's registry has no entry for it. ``title`` and ``register_rows`` are the
    row's own, so a judge can name the clauses the withheld row delivers."""

    id: str
    reason: str
    gate: str
    owner_repo: str = ""
    closure_key: Any = None
    owner_root: str = ""
    title: str = ""
    register_rows: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id, "reason": self.reason, "gate": self.gate,
            "owner_repo": self.owner_repo, "closure_key": self.closure_key,
            "owner_root": self.owner_root,
        }
        if self.title:
            out["title"] = self.title
        if self.register_rows:
            out["register_rows"] = list(self.register_rows)
        return out

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "GatedRow":
        return cls(
            id=data["id"], reason=data["reason"], gate=data["gate"],
            owner_repo=data.get("owner_repo") or "", closure_key=data.get("closure_key"),
            owner_root=data.get("owner_root") or "",
            title=data.get("title") or "",
            register_rows=tuple(str(r) for r in data.get("register_rows") or ()),
        )


@dataclass(frozen=True)
class OwedRow:
    """A row the run excluded because the EM or an operator performs it. ``reason`` is one of
    ``spine_read.EM_OWNED_REASONS``: ``em-performed``, ``memo-send`` (a memo-send row the EM still
    sends: ``performer: em``, no slug, or an unregistered receiver), ``operator``, or
    ``withheld_by_owed_dependency`` (a row transitively behind one of those)."""

    id: str
    reason: str
    detail: str

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "reason": self.reason, "detail": self.detail}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "OwedRow":
        return cls(id=data["id"], reason=data["reason"], detail=data.get("detail") or "")


@dataclass(frozen=True)
class StageManifest:
    """The manifest.json payload in the run dir, which the dispatch.ask_stage reply's manifest_handle points at.
    ``gated`` lists rows withheld, never staged; an absent key reads as ``()``.
    ``owed`` lists rows the run excluded because the EM or an operator performs them, and the
    run never performs them; an absent key reads as ``()``.
    ``test_targets`` is the spine's terminal test scope; ``no_test_target`` is set (``{reason,
    unmapped_paths, testable_omissions}``) when the locator found no runnable target for a
    testable write -- the run's tests read degraded, never pass. ``doc_writes`` is the docs
    stage's declared write set, carried in the commit request's ``docs`` chunk.
    ``memo_close`` lists ``{id, memo}`` for a zero-row manifest whose every spine row only
    closes an inbox memo; an absent key reads as ``()``."""

    run_dir: str
    rows: tuple[ManifestRow, ...]
    review_declared_paths: tuple[str, ...]
    marker_path: str
    plan_id: str | None = None
    gated: tuple[GatedRow, ...] = ()
    test_targets: tuple[str, ...] = ()
    #: The subset of ``test_targets`` the plan itself names (its Test surface); never pruned silently by the test leg.
    declared_test_targets: tuple[str, ...] = ()
    no_test_target: dict[str, Any] | None = None
    #: `{row, kind, tests}` when the run's only test obligation is an EM-performed UE automation
    #: criterion (`em_test_criterion.em_owed_test_criterion`); None otherwise.
    em_owed_test_criterion: dict[str, Any] | None = None
    doc_writes: tuple[str, ...] = ()
    #: Rows delivered in the engine plane, in the owner-clause row shape `{id, owner_repo,
    #: owner_root, root_class, engine}`; an absent key reads as ``()``.
    engine_rows: tuple[dict[str, Any], ...] = ()
    owed: tuple[OwedRow, ...] = ()
    #: Register row ids still unruled (neither met nor waived) at stage time.
    rulable_ids: tuple[str, ...] = ()
    #: Register row ids the ledger judges, and those a recorded out-of-scope ruling withholds
    #: (`requirements_ledger.ledger_ids`); an absent key reads as ``()``.
    ledger_item_ids: tuple[str, ...] = ()
    withheld_ids: tuple[str, ...] = ()
    #: Sorted gate resume rows the re-planned spine no longer carries: reported, never staged;
    #: an absent key reads as ``()``.
    retired_resume_rows: tuple[str, ...] = ()
    #: Declared writes the stage dropped, as `{path, sentence}`; an absent key reads as ``()``.
    dropped_writes: tuple[dict[str, str], ...] = ()
    #: The staged rows' `fanout_cost.FanoutCost.meta_dict()` (agents, basis, groups); None when unset.
    fanout: dict[str, Any] | None = None
    #: Open `needs_slot` rows as `{id, title, register_rows}`: withheld from the judge beside
    #: `gated`, without widening `gated`; an absent key reads as ``()``.
    slot_withheld: tuple[dict[str, Any], ...] = ()
    #: `{id, memo}` per row that only closes an inbox memo when every spine row was so excluded
    #: (`memo_rows.memo_close_only`); an absent key reads as ``()``.
    memo_close: tuple[dict[str, Any], ...] = ()
    #: Wave number (as a string, a JSON object key) -> test scope of waves 0..n. Cumulative so
    #: rows carried from an earlier withheld wave are tested before they ride into a later
    #: checkpoint. Serialised only when non-empty; an absent key reads as ``{}``.
    wave_test_targets: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: Declared write path -> `kept_work.fingerprint` taken at stage, before any executor
    #: (None = absent). Serialised only when non-empty; an absent key reads as ``{}``.
    write_baseline: dict[str, Optional[str]] = field(default_factory=dict)
    #: Declared write path -> baseline blob sha, for each path already dirty against HEAD when the FIRST
    #: stage of the run chain captured `write_baseline` (a refire inherits it, never re-derives it): dirt
    #: another run left, which no kept blob of this run may credit as its own. Serialised only when
    #: non-empty; an absent key reads as ``{}``.
    foreign_at_baseline: dict[str, str] = field(default_factory=dict)
    #: Dirty-at-baseline paths the submitting session owns (own newest touch hash, no live peer claim),
    #: dropped from `write_baseline` and `foreign_at_baseline` at the first stage. Serialised only when
    #: non-empty; an absent key reads as ``()``.
    session_adopted: tuple[str, ...] = ()
    #: Plan chunk ids a ledger resume holds unrun; serialised only when non-empty, an absent
    #: key (a pre-change manifest) reads as ``()``.
    held_ids: tuple[str, ...] = ()
    #: Unfinished plan rows the stage did not stage, as `{id, reason}`; serialised only when non-empty.
    dropped_rows: tuple[dict[str, str], ...] = ()
    #: The code subset of `review_declared_paths` (`review_floor.code_paths`); an absent key reads as ``()``.
    review_code_paths: tuple[str, ...] = ()
    #: The recorded `order_rows` priority ids the waves honoured, and `{id, reason}` for those they
    #: could not (landed, held out, absent); serialised only when non-empty, an absent key reads as ``()``.
    applied_order: tuple[str, ...] = ()
    unhonoured_order: tuple[dict[str, str], ...] = ()
    #: `{id, reason, detail}` for each unfinished plan row the stage left out of every wave, so none is
    #: dropped silently; serialised only when non-empty, an absent key reads as ``()``.
    remaining_rows: tuple[dict[str, str], ...] = ()
    #: The run's pinned exact test list and the derived targets it skips (`exact_tests.narrow`); serialised
    #: only when set, an absent key reads as ``()``.
    exact_tests: tuple[str, ...] = ()
    exact_tests_not_run: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        out = self._base_json()
        if self.exact_tests:
            out["exact_tests"] = list(self.exact_tests)
        if self.exact_tests_not_run:
            out["exact_tests_not_run"] = list(self.exact_tests_not_run)
        if self.remaining_rows:
            out["remaining_rows"] = [dict(r) for r in self.remaining_rows]
        if self.applied_order:
            out["applied_order"] = list(self.applied_order)
        if self.unhonoured_order:
            out["unhonoured_order"] = [dict(r) for r in self.unhonoured_order]
        if self.dropped_rows:
            out["dropped_rows"] = [dict(r) for r in self.dropped_rows]
        if self.held_ids:
            out["held_ids"] = list(self.held_ids)
        if self.write_baseline:
            out["write_baseline"] = dict(self.write_baseline)
        if self.foreign_at_baseline:
            out["foreign_at_baseline"] = dict(self.foreign_at_baseline)
        if self.session_adopted:
            out["session_adopted"] = list(self.session_adopted)
        if self.declared_test_targets:
            out["declared_test_targets"] = list(self.declared_test_targets)
        if self.wave_test_targets:
            out["wave_test_targets"] = {k: list(v) for k, v in self.wave_test_targets.items()}
        if self.memo_close:
            out["memo_close"] = [dict(r) for r in self.memo_close]
        if self.slot_withheld:
            out["slot_withheld"] = [dict(r) for r in self.slot_withheld]
        if self.fanout is not None:
            out["fanout"] = dict(self.fanout)
        return out

    def _base_json(self) -> dict[str, Any]:
        return {
            "rulable_ids": list(self.rulable_ids),
            "ledger_item_ids": list(self.ledger_item_ids),
            "withheld_ids": list(self.withheld_ids),
            "retired_resume_rows": list(self.retired_resume_rows),
            "dropped_writes": [dict(r) for r in self.dropped_writes],
            "owed": [o.to_json() for o in self.owed],
            "engine_rows": [dict(r) for r in self.engine_rows],
            "plan_id": self.plan_id,
            "run_dir": self.run_dir,
            "rows": [r.to_json() for r in self.rows],
            "review_declared_paths": list(self.review_declared_paths),
            review_floor.MANIFEST_KEY: list(self.review_code_paths),
            "marker_path": self.marker_path,
            "gated": [g.to_json() for g in self.gated],
            "test_targets": list(self.test_targets),
            "no_test_target": self.no_test_target,
            "em_owed_test_criterion": self.em_owed_test_criterion,
            "doc_writes": list(self.doc_writes),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "StageManifest":
        return cls(
            run_dir=data["run_dir"],
            rows=tuple(ManifestRow.from_json(r) for r in data["rows"]),
            review_declared_paths=tuple(data["review_declared_paths"]),
            review_code_paths=tuple(data.get(review_floor.MANIFEST_KEY) or ()),
            marker_path=data["marker_path"],
            plan_id=data.get("plan_id"),
            gated=tuple(GatedRow.from_json(g) for g in data.get("gated") or ()),
            test_targets=tuple(data.get("test_targets") or ()),
            declared_test_targets=tuple(data.get("declared_test_targets") or ()),
            no_test_target=data.get("no_test_target"),
            em_owed_test_criterion=data.get("em_owed_test_criterion"),
            doc_writes=tuple(data.get("doc_writes") or ()),
            engine_rows=tuple(dict(r) for r in data.get("engine_rows") or ()),
            owed=tuple(OwedRow.from_json(o) for o in data.get("owed") or ()),
            rulable_ids=tuple(data.get("rulable_ids") or ()),
            ledger_item_ids=tuple(data.get("ledger_item_ids") or ()),
            withheld_ids=tuple(data.get("withheld_ids") or ()),
            retired_resume_rows=tuple(data.get("retired_resume_rows") or ()),
            dropped_writes=tuple(dict(r) for r in data.get("dropped_writes") or ()),
            fanout=dict(data["fanout"]) if data.get("fanout") else None,
            slot_withheld=tuple(dict(r) for r in data.get("slot_withheld") or ()),
            memo_close=tuple(dict(r) for r in data.get("memo_close") or ()),
            held_ids=tuple(str(i) for i in data.get("held_ids") or ()),
            dropped_rows=tuple(dict(r) for r in data.get("dropped_rows") or ()),
            applied_order=tuple(str(i) for i in data.get("applied_order") or ()),
            unhonoured_order=tuple(dict(r) for r in data.get("unhonoured_order") or ()),
            remaining_rows=tuple(dict(r) for r in data.get("remaining_rows") or ()),
            exact_tests=tuple(str(t) for t in data.get("exact_tests") or ()),
            exact_tests_not_run=tuple(str(t) for t in data.get("exact_tests_not_run") or ()),
            wave_test_targets={
                str(k): tuple(v) for k, v in (data.get("wave_test_targets") or {}).items()
            },
            write_baseline={
                str(k): (None if v is None else str(v))
                for k, v in (data.get("write_baseline") or {}).items()
            },
            foreign_at_baseline={
                str(k): str(v) for k, v in (data.get("foreign_at_baseline") or {}).items() if isinstance(v, str)
            },
            session_adopted=tuple(str(p) for p in data.get("session_adopted") or ()),
        )
