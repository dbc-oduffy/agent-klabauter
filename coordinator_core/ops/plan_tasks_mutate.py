"""
coordinator_core.ops.plan_tasks_mutate — plan `## Tasks` task-spine mutation op
(plan.tasks.mutate).

Purpose: authoritative-mutation engine for the plan `## Tasks` task-spine —
verbs `add-task` (append a chunk row, fail-loud on duplicate `id`), `stamp`
(update fields across multiple ids in one atomic `locked_rmw`), and `resolve`
(write a row's `disposition`/`disposition_ref`/`disposition_detail` atomically,
refusing an ungated closed disposition — D4); plus `reopen` (id, disposition_detail),
`depends-on` (id, action, chunk, gate_kind?, note?), `evidence-append` (id, text, met?),
`em-discharge` (id, text, commit?, evidence?, ue_report? — records an em-performed row as done in
`<plan-stem>.evidence.yaml` under `em_discharged`, leaving the spine row as is; text or evidence that
only claims DEFERRED/unmeasured is refused),
`observation-receipt` (observation_id, measured_sha, measured_tree, command, output, host? — discharges one
landed-SHA post-land-proof observation only when the receipt matches the landed commit and tree; no plan_path),
`premise-record` (id, verdict, ref), `note` (id, text) and `clear-gate` (id?, owner_repo?, evidence?,
condition?, gate_index?; no id targets a row-less plan-level frontmatter gate). Zero-spawn hot-path: validates
rows in-process against the vendored `_PLAN_TASKS_SCHEMA`
(coordinator_core.frontmatter.schema_validate) — no runtime shell-out to DoE's
schema-cli.js.

Spec backlink: pln-pcli-need-1-plan-tasks-engine--53c00d § C3
    (add-task/stamp); docs/plans/2026-07-27-plan-line-item-resolution-model.md
    § C4 (resolve verb + stamp's reserved-field refusal); § C5 (resolve
    --backlogged delegates to coordinator-harvest-deferrals' own row-routing).

Verb contracts:

  add-task (params: plan_path, task) — appends `task` (a dict) as a new row
    to the `## Tasks` fenced block. Duplicate `id` -> MutateAbort, no write.
    `absent` spine (no fence located):
      - `## Tasks` heading exists, no adjacent fence -> fence inserted under
        the EXISTING heading (no second heading created).
      - No `## Tasks` heading at all -> a fresh `## Tasks` section + fence is
        synthesized at the end of the document.
    `malformed` spine (>1 fence, or fence not adjacent to heading) -> MutateAbort.

  stamp (params: plan_path, updates) — `updates` is a list of
    `{"id": <task id>, ...field-updates}` dicts; every named id must exist in
    the current spine and every row THIS BATCH WRITES must validate, or NONE
    of the updates are applied (all-or-nothing, one callback, one lock). A
    pre-existing invalid row this batch does not touch does not veto the
    write (2026-08-16 fix — see `_validate_all`'s docstring); it is instead
    surfaced in the reply's `warnings` list, naming its id, so a repair
    cannot silently normalize a broken spine into looking fine. Duplicate
    `id` within one `updates` batch -> MutateAbort, no write (F2; mirrors
    add-task's fail-loud-dup discipline rather than last-write-wins).
    `absent` spine -> MutateAbort regardless of heading/fence sub-case
    (nothing to stamp). `malformed` spine -> MutateAbort. RESERVED FIELDS
    (2026-07-27, D4): if ANY update entry in the batch names `disposition`,
    `disposition_ref`, or `disposition_detail`, the WHOLE batch is refused
    with an offer to use `--verb resolve` instead — those three fields are
    resolve's surface exclusively, so stamp cannot be used as a side door
    around resolve's pm_approved gate.

  resolve (params: plan_path, id, disposition, disposition_ref,
    disposition_detail — OR plan_path, resolves: [{id, disposition,
    disposition_ref, disposition_detail}, ...] for a BATCH) — writes N
    rows' `disposition` (required per row) plus optionally
    `disposition_ref` / `disposition_detail` atomically, in ONE
    `locked_rmw` transaction. Single-row resolve (the `id`/`disposition`
    param shape) is a batch of one — see `_handler`'s param-mapping. Batch
    resolve (C13, 2026-07-30) exists because a PM's grouping approval
    (below) ratifies a SET of rows in one motion, but the pre-batch
    `resolve` only ever closed one row per call — so a two-row approved
    cut-set was structurally unreachable: closing row 1 alone made the
    prospective membership `{row 1}`, which never matches a digest approved
    over `{row 1, row 2}`, and closing row 2 alone (after row 1 already
    failed) never runs. Batching multiple rows into ONE write is what makes
    the prospective membership equal the approved set at all.

    Refuses (MutateAbort, no write, whole batch aborts) a PM-GATED
    disposition on any row in the batch unless the plan's own authorization
    signal clears — mirrors `coordinator_core.ops.handoff_carry_gate`'s
    refuse-on-ungated-state pattern (D4). WHICH dispositions are PM-gated
    depends on the mode: GOVERNED gates `backlogged`/`wont_do`/`spun_off`
    (`_PLAN_TASKS_GOVERNED_PM_APPROVAL_GATED_DISPOSITIONS`), LEGACY gates
    `backlogged`/`wont_do` only (`_PLAN_TASKS_PM_APPROVAL_GATED_
    DISPOSITIONS`).

    `spun_off`'s history is why those are two sets and not one. DoE's
    2026-08-05 ruling took it out of the gate entirely ("the EM self-issues
    it now"), reasoning that moving a row to another plan drops no work.
    DR-183 (2026-08-29) reversed that. The reversal could not be honoured
    until `grouping_approvals` carried a `spun_off` key, since gating a
    grouping with no approval block makes every governed-plan `spun_off`
    resolve permanently unsatisfiable rather than merely PM-gated; the key
    could not originate here either, plan.schema.json being vendored
    byte-for-byte from coordinator-content-repo under `check_schema_drift`. It arrived on
    2026-08-30 with plan.schema.json 2.13.0, and
    `check_plan_tasks_grouping_approval` widened that day. This gate did NOT
    — it kept keying on the legacy frozenset for both legs until 2026-09-04,
    so a governed `spun_off` close succeeded here and produced a record the
    lint then refused. See `check_plan_tasks_grouping_approval` for the full
    sequence and for why the legacy leg must stay narrow.

    Which signal clears the two PM-gated dispositions depends on the plan
    (2026-07-29 grouping-approval contract; see `is_governed_plan`):
      - GOVERNED (frontmatter carries a `grouping_approvals` key at all —
        bare presence, no schema_version conjunct): EVERY grouping
        (`defer`/`ruled_out`, from `_PLAN_TASKS_GROUPING_BY_DISPOSITION`)
        touched by `backlogged`/`wont_do` rows in the batch must have a
        block reading `status: approved`, AND that block's `digest` must
        match a fresh `compute_grouping_digest` recomputation over the
        membership the WHOLE BATCH is about to produce — not a per-row
        recomputation. A batch may span groupings (one row to `defer`,
        another to `wont_do`/`ruled_out` in the same call); each affected
        grouping is checked independently, against its own approval block
        and its own prospective membership, but the prospective membership
        itself is always computed with every row in the batch applied at
        once — the cut-set the PM approved, not the pre-write one, and not
        a one-row-at-a-time slice of it; checking a narrower set would
        refuse the very first application of a freshly approved multi-row
        cut.
      - LEGACY (no `grouping_approvals` key): each such row's existing
        `pm_approved` field must be `True`, checked per row, no batching
        semantics apply (legacy plans have no groupings).
    `coded` is NOT closed and needs no authorization in either mode (D3).
    The GOVERNED refusal names NO command — this is deliberate, not an
    omission: an earlier version worded the refusal as an offer naming what
    would satisfy it (e.g. "stamp pm_approved: true first"), which is the
    write guard's own key printed back at whoever hit the gate — see the
    retired `_PM_APPROVAL_OFFER` banner below for the full excision. The
    LEGACY refusal DOES name `pm_approved`, and must (DoE ruling 2026-08-12,
    exit 1): the excision's reasoning holds only where the impossibility
    claim is true, and on a per-row boolean the same agent can stamp it
    never was — see `_LEGACY_PM_APPROVAL_HINT`'s own banner for why naming
    the field is the honesty layer rather than a re-offer. `resolve` does
    NOT itself grant authorization in either mode: a GOVERNED plan's
    `grouping_approvals` blocks are authored and approved by the PM
    directly in the plan's frontmatter, outside this op's surface entirely;
    a LEGACY plan's `pm_approved` is set via a separate `stamp` call (it is
    not one of the three reserved fields) — reflecting the read that PM
    ratification is a distinct, already-existing gate this verb checks, not
    one it grants. `resolve`
    also refuses `spun_off`/`backlogged` lacking a non-empty
    `disposition_detail` (Defect 2 fix, 2026-07-27): a synthesised detail
    (e.g. "routed to <disposition_ref>") would only restate the ref, adding
    no information — so the caller must supply real PM-reasoning prose,
    with the same offer-shaped refusal voice as the pm_approved gate.
    `wont_do` needs no separate check here (no `disposition_ref` to pair a
    detail with; the vendored schema already hard-requires its detail).

    REPOSITIONING (2026-08-06, D5 ordering-deadlock fix — queue
    state/bug-backlog/2026-08-06-plan-tasks-mutate-d5-ordering-deadlocks-
    c223a7208a5a.yaml): once every `disposition` field in the batch is
    written, `resolve` repositions the WHOLE spine into D5's required
    grouping order (`_reposition_rows_for_d5`) as part of the same write,
    rather than leaving row position untouched and merely checking it. A
    disposition change IS what determines which grouping a row belongs to
    (`_PLAN_TASKS_GROUPING_BY_DISPOSITION`); a row's position never moving
    on a disposition change, combined with a PRE-write refusal whenever
    the spine's existing order already violated D5, made some single-row
    transitions unsatisfiable in EITHER direction — e.g. closing a spine's
    last open row to `wont_do`/`backlogged` once every earlier row is
    already `coded` (an entirely ordinary spine, reached by coding rows in
    forward order): left in place, the do-suborder rule (open must sort
    above coded) already called that spine invalid, so the OLD pre-write
    check refused every subsequent resolve call on it outright, regardless
    of what the call was trying to do; hoisted to the front by a hand-edit
    to dodge that, the OLD post-write check refused instead (a `ruled_out`
    row may not sort above a `do` row). With no un-resolve verb and no
    reorder verb, no ordering satisfied both checks, and the plan's own
    doc comment used to advise "resolve in reverse spine order" as the
    workaround — which does not help THIS transition, since the deadlocked
    row is the one that must close last.

    The fix removes the now-unsatisfiable half of that old contract: the
    PRE-write precondition on `old_text`'s existing order is retired (see
    the retired-banner comment at its old call site, just before `rows` is
    parsed, for the full excision) rather than kept alongside
    repositioning, because repositioning makes it BOTH unnecessary (the
    write it used to gate can no longer land in an invalid state) and
    actively harmful (it is exactly the check that fired first in the
    deadlock above, before repositioning ever got a chance to run).
    Removing it does not relax D5's invariant on the RESULTING spine —
    only the precondition on the spine's PRE-existing state is gone; the
    post-mutation check below still enforces the invariant on what
    `resolve` actually writes.

    `_reposition_rows_for_d5` is a STABLE sort (Python's `sorted()`) keyed
    by the same grouping rank
    `check_plan_tasks_ordering` itself computes — never an independent
    reimplementation, so the two can never disagree about what "correct
    order" means. Stability is what keeps this narrow: a stable sort only
    ever reorders rows whose RANK differs; two rows that already shared a
    rank (same grouping) keep their existing relative
    order untouched, so a batch that touches one row's disposition can
    relocate that row without shuffling any row the batch did not touch —
    an untouched row's rank never changes, so its position relative to
    every OTHER untouched row is preserved exactly, regardless of what the
    spine's order was before this call.

    A post-mutation check (C13, 2026-07-30) still runs
    `check_plan_tasks_ordering` against the batch's real, now-repositioned
    `rows` before any dispatch side effect fires — retained as a defensive
    invariant assertion (the repositioning above makes it unreachable in
    ordinary operation; a stable sort by rank cannot itself produce an
    invalid order), not as the correctness mechanism itself. It runs AFTER
    every row's `disposition` field is written and the spine repositioned,
    but BEFORE any dispatch side effect (`_dispatch_backlogged`/
    `_dispatch_spun_off`) fires, not on the rendered `new_text` afterward:
    `locked_rmw` covers the spine write only, so a refusal raised after
    `_dispatch_backlogged` had already appended a queue/lesson entry would
    leave that entry on disk describing a deferral the spine never
    recorded. Checking the real mutated+repositioned `rows` (rather than a
    synthetic prospective copy, and rather than a post-dispatch
    postcondition on `new_text`) is deliberate: it is the one placement
    that stays safe if a future change makes `_reposition_rows_for_d5`
    fallible in some case not yet imagined — a check that ran after
    dispatch would reproduce the exact orphaned-harvest-entry defect
    `test_resolve_d5_refusal_fires_before_any_harvest_dispatch` exists to
    prevent. Raises MutateAbort with zero write on failure.

    ATOMICITY (C13, 2026-07-30): every check above — id existence,
    duplicate-id-in-batch, grouping/pm_approved authorization (per
    affected grouping, or per row for LEGACY), disposition_detail
    presence — runs for the WHOLE batch BEFORE any row is mutated or any
    `backlogged`/`spun_off` dispatch side effect fires, exactly mirroring
    the single-row gate-before-dispatch ordering this verb already used.
    Only once every entry in the batch clears every gate does any row
    mutate: every `disposition` field in the batch is written first, then
    the post-mutation D5 check runs, and only after THAT passes does the
    dispatch loop run (`backlogged`/`spun_off` side effects + `disposition_
    ref`/`disposition_detail` writes), followed by one
    `_validate_all(rows, governed=...)` call and one `_dump_rows`
    serialization. Any MutateAbort raised anywhere in this sequence — pre-
    or post-mutation — propagates out of the `mutate` closure untouched,
    so `locked_rmw` never calls back with a mutated string and the file on
    disk is left byte-identical (F1's round-trip-fidelity boundary already
    guarantees this for any raised MutateAbort; batching does not change
    that contract, it only widens what a single `mutate` call attempts).

    `disposition == "backlogged"` (C5, 2026-07-27): once the pm_approved
    gate above passes, resolve DELEGATES row-routing to
    `coordinator/bin/coordinator-harvest-deferrals`'s own dispatch
    functions — loaded in-process (see `_load_harvest_module`), never
    re-implemented — inheriting that CLI's change_kind split
    (9-value project-tier subset -> coordinator-queue-append
    --schema improvement-queue; {doctrine-edit, snippet-sync-update} ->
    coordinator-lesson-promote) and its `(plan_id, row id)` idempotency key
    verbatim, pinned to the plan's own worktree (never the process cwd). A
    single repo-relative `disposition_ref` supplied by the caller is kept
    verbatim for `backlogged` when it names an existing file in the plan's
    repo; otherwise (absent, absolute, or no such file) it is computed
    from the harvest dispatch's own result (the located queue/lesson entry's
    path). One `resolve --backlogged` call is one operation from the
    caller's point of view: the disposition write and the queue/lesson
    write both land, or neither does (MutateAbort on any harvest-dispatch
    failure aborts before the disposition write). See `_dispatch_backlogged`.

    `disposition == "spun_off"` (C12, 2026-07-29): the pm_approved/grouping
    gate above passes the same way, then resolve VERIFIES the caller-
    supplied `disposition_ref` rather than recording it unchecked — it must
    resolve to a file that actually exists (the spinoff artifact `/spinoff`
    already created before this call), and the recorded ref is the
    re-derived canonical repo-relative form, not the caller's literal
    string. Unlike `backlogged`, resolve does not create the artifact here
    (that write already landed) — it only refuses to record a pointer to
    something that isn't really there. See `_dispatch_spun_off`.

Every verb shares ONE `locked_rmw(plan_path, mutate, repo_root=...)` call —
the mutate closure never calls locked_rmw re-entrantly.

Round-trip fidelity boundary (F1): byte-preservation applies to everything
OUTSIDE the fence-body span (frontmatter, surrounding prose, fence markers).
INSIDE the span, an untouched row keeps its bytes and a changed row
re-serializes only its changed keys (`_patch_row_chunk`); normalization of
comments/key-order/quoting is an ACCEPTED loss only on the whole-row and
whole-body fallbacks — the `## Tasks` spine is machine-owned. Dump options (`sort_keys=False,
default_flow_style=False, allow_unicode=True, width=4096`) are pinned so
serialization is deterministic and diff-stable across invocations, which is
also what gives idempotency (F6) for free via `locked_rmw`'s byte-identity
skip — no separate semantic dict-compare path is needed.

Self-registration: importing this module fires @register_op("plan.tasks.mutate")
as a side-effect. Add the import to coordinator_core/ops/__init__.py to trigger
registration at start_server() time.

Negative-spec:
  - Does NOT re-implement the fenced-block locate rule inline — delegates to
    coordinator_core.frontmatter.body_blocks.locate_fenced_block exclusively.
  - Does NOT mutate plan frontmatter or any body text outside the fence-body
    span — this op is a body-block RMW, not a frontmatter transition; the
    memo/handoff replace_fm_field helpers do not apply here.
  - Does NOT support verbs beyond those named in Purpose above (no
    delete/dedup, and no standalone reorder verb — `resolve`'s own D5
    auto-repositioning, 2026-08-06, moves ONLY the rows a call itself
    just closed, into their disposition-derived grouping position; it is
    not a general row-reorder facility a caller can invoke independently
    of changing a disposition).
  - Does NOT re-implement coordinator-harvest-deferrals' change_kind ->
    queue/lesson routing table for `resolve --backlogged` — loads and calls
    that CLI's own dispatch functions in-process (`_load_harvest_module`;
    C5) rather than duplicating the mapping.
  - Does NOT independently re-derive which allOf branches require
    `pm_approved`. Correction (2026-07-29, write-guard-bypass fix): this
    bullet used to claim `_validate_json_schema_node` "does not support
    allOf/if/then, so that block is silently ignored by design" — that was
    simply wrong. `_validate_json_schema_node` DOES evaluate allOf and
    if/then (one level deep; see schema_validate.py's own module-docstring
    "supported keywords" list), so the vendored schema's two
    pm_approved-required branches (deferred=>pm_approved, and the three
    CLOSED dispositions=>pm_approved) DO run at the schema layer whenever
    the raw `_PLAN_TASKS_SCHEMA_DICT` is used — this was the actual root
    cause of a defect where both write guards rejected closed rows on
    GOVERNED plans that the grouping-approval predicate had already
    cleared. `_validate_row` selects `_PLAN_TASKS_SCHEMA_GOVERNED_DICT`
    (both branches' `required: [pm_approved]` stripped) for governed rows
    precisely so this schema-layer presence check can never re-reject a
    row the grouping predicate already approved. That filtered schema is
    derived in `coordinator_core.frontmatter.schema_validate`
    (`_plan_tasks_schema_without_pm_approved_required`), not hand-copied
    here, and the two write guards share the identical derivation. For
    LEGACY rows the branches stay live; their presence-only requirement is
    redundant with, not a substitute for,
    `_cf_plan_tasks_disposition_shape`'s stronger truthiness check
    (`pm_approved` must equal `True`, not merely be present) — enforcing
    the actual PM-ratification semantics is that cross-field rule's job,
    not this schema branch's. Ratification of DEFERRED rows specifically
    (the first allOf branch, orthogonal to the closed-disposition gate
    above) remains a downstream (plan-coverage-checker) concern, not an
    add-time gate — that branch's presence-only requirement is likewise
    non-hard-failing by the vendored schema's own $comment.
  - Does NOT call locked_rmw re-entrantly within one op invocation.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import fnmatch
import glob
import importlib.util
import logging
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional

import yaml

_LOG = logging.getLogger(__name__)

from coordinator_core.bin_lib_binding import ensure_bin_lib_bound
from coordinator_core.frontmatter.body_blocks import (
    LocateStatus,
    _compile_heading_re,
    locate_fenced_block,
)
from coordinator_core.frontmatter.schema_validate import (
    _PLAN_TASKS_PM_APPROVAL_GATED_DISPOSITIONS,
    _PLAN_TASKS_GOVERNED_PM_APPROVAL_GATED_DISPOSITIONS,
    _GROUPING_APPROVAL_HINT,
    _grouping_block_status,
    _PLAN_TASKS_GROUPING_BY_DISPOSITION,
    _PLAN_TASKS_GROUPING_ORDER,
    _PLAN_TASKS_SCHEMA_DICT,
    _PLAN_TASKS_SCHEMA_GOVERNED_DICT,
    _is_single_repo_relative_path,
    _plan_tasks_row_disposition,
    check_plan_tasks_ordering,
    compute_grouping_digest,
    format_validation_errors,
    is_governed_plan,
    parse_frontmatter,
    plan_tasks_row_errors,
)
from coordinator_core.ipc import register_op
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.module_load_lock import held_during_load
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.spine_dump import (
    SpineWriteRefused,
    assert_spine_parses,
    dump_spine_rows,
    splice_spine,
)
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.session import output_tree_layout, record_homes
from coordinator_core.wire_paths import rel_id


def _ok(applied: bool, message: str, *, warnings: Optional[list] = None) -> dict:
    reply = {"exit_code": 0, "applied": applied, "message": message}
    if warnings:
        reply["warnings"] = warnings
    return reply


def _err(message: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": message}


class _PathNotContained(Exception):
    pass


def _canonical_plan_path(plan_path: str, worktree: Path) -> tuple[Path, Optional[str]]:
    """The plan path a mutate acts on, plus the flat duplicate rel path when both spellings exist.

    A flat `docs/plans/<name>.md` redirects to its month shard when the shard file exists (the
    manifest's spelling); `output_tree_layout.locate` alone keeps the flat path whenever a flat file
    exists. A path outside docs/plans, or carrying `..`, comes back unchanged for containment.
    """
    p = Path(plan_path)
    if not p.is_absolute():
        p = worktree / p
    try:
        rel = p.relative_to(worktree).as_posix()
    except ValueError:
        return p, None
    if ".." in Path(rel).parts or not rel.startswith("docs/plans/"):
        return p, None
    located = output_tree_layout.locate(str(worktree), rel)
    flat_dup: Optional[str] = None
    if "/" not in rel[len("docs/plans/"):]:
        try:
            shard = output_tree_layout.shard_path("docs/plans", rel)
        except ValueError:
            shard = None
        if shard is not None and (worktree / shard).is_file():
            if (worktree / rel).is_file():
                flat_dup = rel
            located = shard
    return worktree / located, flat_dup


def _resolve_path(plan_path: str, worktree: Path, *, extra_roots: tuple = ()) -> Path:
    p, _ = _canonical_plan_path(plan_path, worktree)
    allowed_roots = [worktree / "docs" / "plans", *(worktree / r for r in extra_roots)]
    resolved = contained_path(p, allowed_roots)
    if resolved is None:
        raise _PathNotContained(f"plan_path escapes docs/plans/: {plan_path!r}")
    return resolved


_TASKS_HEADING_LINE = "## Tasks"
_FENCE_OPEN = "```yaml plan-tasks\n"
_FENCE_CLOSE = "\n```"


def _has_tasks_heading(source: str) -> bool:
    return _compile_heading_re("Tasks").search(source) is not None


def _synthesize_fence_under_heading(source: str, body_yaml: str) -> str:
    heading_re = _compile_heading_re("Tasks")
    match = heading_re.search(source)
    assert match is not None
    insert_at = match.end()
    fenced = f"\n\n{_FENCE_OPEN}{body_yaml}{_FENCE_CLOSE}\n"
    return source[:insert_at] + fenced + source[insert_at:]


def _synthesize_tasks_section(source: str, body_yaml: str) -> str:
    separator = "" if source.endswith("\n\n") else "\n\n"
    section = f"{_TASKS_HEADING_LINE}\n\n{_FENCE_OPEN}{body_yaml}{_FENCE_CLOSE}\n"
    return source + separator + section


def _non_string_key_errors(obj: object, path: str = "") -> list:
    """ErrorDicts naming each non-string mapping key in a row, with its row path.

    A key like True is a YAML 1.1 read of on/off/yes/no; dumping it would write `true:`.
    """
    errors: list = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str):
                errors.append({
                    "field": path or "<row>",
                    "error": (
                        f"key {key!r} is not a string (YAML 1.1 reads on/off/yes/no as booleans; quote it)"
                    ),
                    "hint": "quote the key",
                })
                continue
            errors.extend(_non_string_key_errors(value, f"{path}.{key}" if path else key))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            errors.extend(_non_string_key_errors(item, f"{path}[{i}]"))
    return errors


def _validate_row(row: dict, *, governed: bool = False, plan_created: Optional[str] = None) -> list:
    """Validate a single task row against the vendored base per-row shape
    PLUS the plan-tasks cross-field rules (DR-103 defect fix, 2026-07-29).

    Validates the base per-row shape without `validate_frontmatter`
    (F5's own reasoning still applies unchanged:
    this module never has a schema_name-keyed dict to hand
    validate_frontmatter, only the bare vendored schema), passing
    _PLAN_TASKS_SCHEMA_DICT as both schema and root_schema for a LEGACY row,
    or its governed-filtered variant, _PLAN_TASKS_SCHEMA_GOVERNED_DICT, when
    `governed=True` (see the closing paragraph below for why the two
    diverge).

    ALSO runs the cross-field rules (`_apply_cross_field_rules(row, 'plan-tasks')`) — the
    REGISTERED dispatch (`schema_validate._CROSS_FIELD_RULES_BY_SCHEMA
    ['plan-tasks']`), never the private `_cf_plan_tasks_disposition_shape`
    function imported directly, so the vendored schema's own $comment
    blocks (which document that hard-failing disposition-shape enforcement
    lives behind this registration, not in the schema itself) stay true.
    Before this fix, `_cf_plan_tasks_disposition_shape` had zero production
    callers — every verb here validated shape only, so a row could reach
    disk with e.g. `disposition: coded` and no `disposition_detail`, in
    direct violation of DR-103 ("`disposition_detail` holds prose and is
    required on every non-open row"). `close_out_and_stamp.py`'s own
    auto-resolve producer is fixed in the same change to always pair a
    `disposition_detail` with its `coded` stamp, so this newly-enforced gate
    does not red the very rows that op writes.

    Errors from both legs are merged into ONE list in the same ErrorDict
    shape, so `format_validation_errors` renders either source unchanged.
    Returns a (possibly empty) list of error dicts.

    The per-row shape-then-cross-field sequence is `plan_tasks_row_errors`
    in `schema_validate.py`, the same function the spine driver's `per_row`
    leg (`check_plan_tasks_source` and both write guards) runs — this
    function only picks the schema. `_PLAN_TASKS_SCHEMA_GOVERNED_DICT`/
    `_PLAN_TASKS_SCHEMA_DICT` live there too. This function's own
    precondition call to `check_plan_tasks_ordering` (in `_resolve`, below)
    stays a direct single-leg call rather than routing through the
    accumulating driver — it is a precondition on existing on-disk order,
    not a spine validation pass, and routing it through the driver would
    make a mutation refuse on defects it does not own.
    """
    non_string = _non_string_key_errors(row)
    if non_string:
        return non_string
    schema = _PLAN_TASKS_SCHEMA_GOVERNED_DICT if governed else _PLAN_TASKS_SCHEMA_DICT
    return plan_tasks_row_errors(
        row, schema, governed=governed, plan_created=plan_created,
    )


def _validate_all(
    rows: list,
    *,
    governed: bool = False,
    touched_ids: Optional[set] = None,
    plan_created: Optional[str] = None,
) -> list:
    untouched_invalid: list = []
    for row in rows:
        errors = _validate_row(row, governed=governed, plan_created=plan_created)
        if not errors:
            continue
        row_id = row.get("id")
        if touched_ids is None or row_id in touched_ids:
            details = format_validation_errors(errors)
            raise MutateAbort(f"schema-invalid row {row_id!r}: {details}")
        untouched_invalid.append(row_id)
    return untouched_invalid


def _untouched_invalid_warnings(untouched_invalid: list) -> list:
    if not untouched_invalid:
        return []
    ids = ", ".join(repr(i) for i in untouched_invalid)
    return [
        f"pre-existing schema-invalid row(s) not touched by this call, still "
        f"invalid on disk: {ids} — this write did not veto on them because "
        "they were not part of the mutation, but they remain broken; resolve "
        "each with its own call."
    ]


class SpineWriteAborted(MutateAbort, SpineWriteRefused):
    """A refused spine splice raised inside a `locked_rmw` mutate: aborts the write like any
    MutateAbort (file untouched, op returns its error) and stays a SpineWriteRefused."""


def _dump_rows(rows: list) -> str:
    """Delegate to the one spine dumper (`spine_dump.dump_spine_rows`)."""
    return dump_spine_rows(rows)


def _splice_body(old_text: str, span: tuple, new_body: str) -> str:
    """`old_text` with `span` replaced by `new_body`, refusing a body that does not safe_load."""
    try:
        return splice_spine(old_text, span, new_body)
    except SpineWriteRefused as exc:
        raise SpineWriteAborted(str(exc)) from exc


def _gate_body(body: str) -> str:
    """`body` unchanged once it safe_loads as a list of mappings, else a SpineWriteAborted."""
    try:
        assert_spine_parses(body)
    except SpineWriteRefused as exc:
        raise SpineWriteAborted(str(exc)) from exc
    return body


class _StringKeyLoader(yaml.SafeLoader):
    """SafeLoader that keeps a mapping key YAML 1.1 reads as a bool
    (on/off/yes/no/true/false) as its source text, so a spine row never
    round-trips `on:` into `true:`. Values keep the stock resolution.
    """

    def construct_mapping(self, node, deep: bool = False):
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
            for key_node, _ in node.value:
                if isinstance(key_node, yaml.ScalarNode) and key_node.tag == "tag:yaml.org,2002:bool":
                    key_node.tag = "tag:yaml.org,2002:str"
        return super().construct_mapping(node, deep)


def _load_spine_yaml(text: str):
    """The one spine-text loader: stock SafeLoader resolution except bool-looking keys stay strings."""
    return yaml.load(text, Loader=_StringKeyLoader)  # noqa: S506 - SafeLoader subclass


def _parse_rows_or_abort(body: str, verb: str) -> list:
    """Parse a LOCATED spine body, refusing the write when it does not parse.

    `locate_fenced_block` blanks HTML comments length-preservingly for its
    own scan but slices `body` from the ORIGINAL source, so a comment (or
    any other malformation) written INSIDE the fence locates cleanly and
    only fails here. Left as a bare `yaml.safe_load`, that raised a
    `yaml.YAMLError` straight through `locked_rmw` as an uncaught
    traceback; downstream readers (`plan_tasks_render.load_rows`) degrade
    the same body to MALFORMED and every spine CLI then reports a visibly
    present spine as absent, first noticed at `/execute-plan`.

    Negative-spec: this is a parse gate, not a schema gate — shape and
    cross-field rules stay `_validate_all`'s and `schema_validate.py`'s.
    It names the 1-based line WITHIN the fence body, not the file, because
    that is the offset the caller's own error mark carries; a file-line
    translation would be a second, driftable computation.
    """
    try:
        rows = _load_spine_yaml(body) or []
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1} of the fenced block" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc)
        raise MutateAbort(
            f"{verb}: task spine does not parse as YAML{where}: {problem}. "
            "The fence is present and renders, but its body is not loadable — "
            "fix the block before writing to it."
        ) from exc
    if not isinstance(rows, list):
        raise MutateAbort(f"{verb}: task spine body is not a YAML list")
    return rows


def _carry_prep_certificate(old_text: str, new_text: str) -> str:
    """A disposition write-back records execution state; it does not change
    what mise-prep certified or what plan review approved. When the plan was
    CERTIFIED / verified-approved before this write, move ``mise_prepped_sha`` /
    ``approved_body_sha`` onto the new body so executing a plan never
    de-certifies it. A plan that was not stays as it was."""
    if new_text == old_text:
        return new_text
    from coordinator_core.frontmatter.primitives import (
        APPROVED_BODY_OK,
        approval_body_sha,
        check_approved_body,
        rebuild,
        replace_fm_field,
        split_frontmatter,
        stamp_approved_body_sha,
    )
    from coordinator_core.roadmap.prep_gate import CERTIFIED, read_stamp

    if check_approved_body(old_text)[0] == APPROVED_BODY_OK:
        new_text = stamp_approved_body_sha(new_text)
    if read_stamp(old_text)["state"] != CERTIFIED:
        return new_text
    new_sha = approval_body_sha(new_text)
    split = split_frontmatter(new_text)
    if not new_sha or split is None:
        return new_text
    fm_text = replace_fm_field(split.fm_text, "mise_prepped_sha", new_sha, numeric_quoting=True)
    return rebuild(split, fm_text)


def _norm_write_path(value) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    norm = value.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm or None


def _declared_writes(row: dict) -> set:
    writes = row.get("writes")
    if not isinstance(writes, list):
        return set()
    return {n for n in map(_norm_write_path, writes) if n}


def _order_and_flag_new_row(rows: list, task: dict) -> tuple:
    """`(task, notes, warnings)` for a new open row against the open rows already in `rows`.

    Every open row sharing a declared write path with `task` becomes a
    `depends_on` edge on it (creator first) unless `task` already names that
    row; a register id also cited by another open row is a warning, never a
    refusal. A non-open `task` or non-open peer never counts. Reads `rows` once.
    """
    from coordinator_core.roadmap.prep_gate import duplicate_open_register_claims, row_is_open

    if not row_is_open(task):
        return task, [], []
    mine = _declared_writes(task)
    edges = task.get("depends_on")
    if edges is not None and not isinstance(edges, list):
        edges = None
        mine = set()
    named = {e.get("chunk") for e in (edges or []) if isinstance(e, dict)}
    added: list = []
    notes: list = []
    for row in rows:
        if not isinstance(row, dict) or not row_is_open(row) or row.get("id") in named:
            continue
        shared = sorted(mine & _declared_writes(row))
        if not shared:
            continue
        named.add(row.get("id"))
        added.append({
            "chunk": row["id"],
            "gate_kind": "output-consumption-runtime",
            "note": f"shares declared write path {shared[0]} with open row {row['id']}; it runs first",
        })
        notes.append(f"depends_on {row['id']} (shared write path {shared[0]})")
    if added:
        task = {**task, "depends_on": [*(edges or []), *added]}
    warnings = [
        f"register row {reg} is also claimed by open row(s) "
        f"{', '.join(i for i in ids if i != str(task['id']))}"
        for reg, ids in duplicate_open_register_claims([*rows, task]).items()
        if str(task["id"]) in ids
    ]
    return task, notes, warnings


_DEPENDS_ON_SHAPE = (
    "add-task: depends_on entries are a row id string or {chunk: <row id>, gate_kind?: "
    "output-consumption-runtime|epistemic-premise, note?: <text>}; got "
)


def _normalise_depends_on(task: dict) -> tuple:
    """`(task, error)`: a non-empty string edge becomes `{chunk: <id>, gate_kind: output-consumption-runtime}`
    (the schema requires a gate_kind on every edge); an entry that is neither a string
    nor a dict carrying `chunk` is refused naming the accepted shape. A non-list `depends_on` passes through."""
    edges = task.get("depends_on")
    if not isinstance(edges, list):
        return task, None
    out: list = []
    for edge in edges:
        if isinstance(edge, str) and edge:
            out.append({"chunk": edge, "gate_kind": "output-consumption-runtime"})
        elif isinstance(edge, dict) and "chunk" in edge:
            out.append({"gate_kind": "output-consumption-runtime", **edge})
        else:
            return task, _err(_DEPENDS_ON_SHAPE + repr(edge))
    return {**task, "depends_on": out}, None


def _live_peer_claims(worktree: Path, admit_run_id: str, writes: list) -> dict:
    """`{path: {run_id: stage}}` of the `writes` another live run's manifest claims and the holder truth
    (`path_holders.held_by`) calls held. A claimant at stage `landed` or `halted`, or one the holder truth
    does not name, holds nothing; a path left with no claimant is dropped."""
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.ops.dispatch_emit import path_holders

    writes = [w for w in writes if isinstance(w, str)]
    claimants = hrc.claimant_runs(worktree, admit_run_id, writes)
    terminal = hrc.terminal_only_claimed(claimants, writes)
    holders = path_holders.held_by(worktree, writes, own_run_ids=(admit_run_id,))
    out: dict = {}
    for p, owners in claimants.items():
        if p in terminal:
            continue
        held_runs = holders.get(p, ())
        kept = {run: stage for run, stage in owners.items() if run in held_runs}
        if kept:
            out[p] = kept
    return out


def _admit_exclusions(worktree: Path, admit_run_id: str) -> tuple:
    """`(excluded paths, error)`: the paths the run's sizing ask text and its live EM revise notes rule out.
    Any unresolvable or unreadable source yields an error and no paths (fail closed)."""
    from coordinator_core.ops.dispatch_emit import run_notes
    from coordinator_core.ops.dispatch_emit.adopt_predecessor_work import _sizing_of
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.ask_exclusions import excluded_paths
    from coordinator_core.ops.dispatch_emit.requirements_ledger import NOTES_FILE

    try:
        home = record_dir(worktree, admit_run_id)
    except ValueError as exc:
        return (), f"add-task: cannot resolve the record dir of {admit_run_id}: {exc}"
    rel = _sizing_of(home)
    if not rel:
        return (), f"add-task: {admit_run_id} records no sizing, so its exclusions cannot be read"
    try:
        root = worktree.resolve()
        sizing_path = (root / rel).resolve()
        sizing_path.relative_to(root)
        sizing = yaml.safe_load(sizing_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return (), f"add-task: the sizing {rel} of {admit_run_id} is unreadable: {exc}"
    if not isinstance(sizing, dict):
        return (), f"add-task: the sizing {rel} of {admit_run_id} is not a mapping"
    excluded = list(excluded_paths(sizing))
    for entry in run_notes.live(run_notes.entries(home / NOTES_FILE, admit_run_id)):
        excluded.extend(excluded_paths({"intent": entry["note"]}))
    return tuple(dict.fromkeys(excluded)), None


def _admit_filter(worktree: Path, admit_run_id: str, task: dict) -> tuple:
    """`(task, kept_and_dropped, refusal)`: an admitted row's `writes` less the paths that do not exist under
    the worktree, that the run's ask or live EM notes exclude, or that a live peer run holds. `surface`
    becomes the first kept write. Nothing kept refuses naming each dropped path and its reason."""
    from coordinator_core.ops.dispatch_emit.ask_exclusions import is_excluded

    body = task.get("body")
    if not (isinstance(body, str) and body.strip()):
        return task, None, _err("add-task: an admitted row needs a body")
    excluded, error = _admit_exclusions(worktree, admit_run_id)
    if error:
        return task, None, _err(error)
    raw = task.get("writes")
    writes = [w for w in raw if isinstance(w, str)] if isinstance(raw, list) else []
    root = worktree.resolve()

    def exists(rel: str) -> bool:
        try:
            target = (root / rel).resolve()
            target.relative_to(root)
            return target.exists()
        except (OSError, ValueError):
            return False

    nonexistent = [w for w in writes if not exists(w)]
    present = [w for w in writes if w not in nonexistent]
    dropped_excluded = [w for w in present if is_excluded(w, excluded)]
    allowed = [w for w in present if w not in dropped_excluded]
    held = _live_peer_claims(worktree, admit_run_id, allowed)
    kept = [w for w in allowed if w not in held]
    dropped = {"nonexistent": nonexistent, "held": held, "excluded": dropped_excluded}
    if not kept:
        reasons = [f"{p}: nonexistent" for p in nonexistent] + [f"{p}: excluded by the ask or an EM note" for p in dropped_excluded]
        reasons += [
            f"{p}: claimed by a live run " + ", ".join(f"{run} ({stage or 'no stage'})" for run, stage in sorted(owners.items()))
            for p, owners in sorted(held.items())
        ]
        reply = _err(f"add-task: no write left to admit for {admit_run_id}: " + "; ".join(reasons or ["writes empty"]))
        reply["dropped"] = dropped
        if held:
            reply["owners"] = held
        return task, None, reply
    return {**task, "writes": kept, "surface": kept[0]}, {"kept": kept, "dropped": dropped}, None


def _add_task(
    plan_path: str, task: dict, worktree: Path, repo_root: Path, admit_run_id: Optional[str] = None,
) -> dict:
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"add-task: {exc}")

    if not isinstance(task, dict) or not task.get("id"):
        return _err("add-task: 'task' must be a dict with a non-empty 'id'")
    body = task.get("body")
    if "description" in task and not (isinstance(body, str) and body.strip()):
        return _err(
            "add-task: 'task.description' is ignored by dispatch. Use 'task.body' for worker instructions."
        )
    task, bad_edge = _normalise_depends_on(task)
    if bad_edge:
        return bad_edge
    admitted: Optional[dict] = None
    if isinstance(admit_run_id, str) and admit_run_id:
        task, admitted, refusal = _admit_filter(worktree, admit_run_id, task)
        if refusal:
            return refusal

    _state: dict = {"applied": False, "message": "", "warnings": []}

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)

        if result.status is LocateStatus.MALFORMED:
            raise MutateAbort(
                "add-task: task spine is malformed (multiple 'yaml plan-tasks' fences, "
                "or a fence not directly under the '## Tasks' heading)"
            )

        plan_fm = parse_frontmatter(old_text).get("frontmatter")
        plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None
        governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False

        if result.status is LocateStatus.ABSENT:
            rows: list = []
            new_rows = rows + [task]
            try:
                untouched_invalid = _validate_all(
                    new_rows, governed=governed, touched_ids={task["id"]}, plan_created=plan_created,
                )
            except MutateAbort as exc:
                raise MutateAbort(f"add-task: {exc.args[0] if exc.args else exc}") from exc
            body_yaml = _gate_body(_dump_rows(new_rows))
            if _has_tasks_heading(old_text):
                new_text = _synthesize_fence_under_heading(old_text, body_yaml)
            else:
                new_text = _synthesize_tasks_section(old_text, body_yaml)
            _state["applied"] = True
            _state["message"] = f"add-task: created task spine and added task {task['id']!r}"
            _state["warnings"] = _untouched_invalid_warnings(untouched_invalid)
            return new_text

        rows = _parse_rows_or_abort(result.body, "add-task")

        existing_ids = {row.get("id") for row in rows if isinstance(row, dict)}
        if task["id"] in existing_ids:
            raise MutateAbort(f"add-task: duplicate task id {task['id']!r}")

        # Insert after the last row of equal or lower D5 rank, never re-sorting the
        # spine: an open row lands above closed ones and no existing row moves.
        new_task, order_notes, order_warnings = _order_and_flag_new_row(rows, task)
        rank = _plan_tasks_row_rank(new_task)
        at = len(rows)
        while at > 0 and isinstance(rows[at - 1], dict) and _plan_tasks_row_rank(rows[at - 1]) > rank:
            at -= 1
        new_rows = rows[:at] + [new_task] + rows[at:]
        try:
            untouched_invalid = _validate_all(
                new_rows, governed=governed, touched_ids={task["id"]}, plan_created=plan_created,
            )
        except MutateAbort as exc:
            raise MutateAbort(f"add-task: {exc.args[0] if exc.args else exc}") from exc

        body_yaml = _dump_rows(new_rows)
        new_text = _splice_body(old_text, result.span, body_yaml)
        _state["applied"] = True
        _state["message"] = f"add-task: added task {task['id']!r}"
        if order_notes:
            _state["message"] += " with " + "; ".join(order_notes)
        _state["warnings"] = order_warnings + _untouched_invalid_warnings(untouched_invalid)
        return new_text

    try:
        locked_rmw(path, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"add-task: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"add-task: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "add-task: mutation aborted")

    if _state["applied"] and isinstance(admit_run_id, str) and admit_run_id:
        _record_admitted_writes(worktree, admit_run_id, task)

    reply = _ok(_state["applied"], _state["message"], warnings=_state["warnings"])
    if admitted:
        reply.update(admitted)
        if admitted["dropped"]["held"]:
            reply["owners"] = admitted["dropped"]["held"]
    return reply


def _record_admitted_writes(worktree: Path, admit_run_id: str, task: dict) -> None:
    """Persist an admitted task's `writes` to the run's widen record so the measured and landing
    image read them. An unsafe run id records nothing."""
    from coordinator_core.ops.dispatch_emit import ask_contract, in_run_widen

    writes = task.get("writes")
    if not isinstance(writes, list):
        return
    try:
        home = ask_contract.record_dir(worktree, admit_run_id)
    except ValueError:
        return
    in_run_widen.record_widens(home, [{"row": task["id"], "path": p} for p in writes if isinstance(p, str)])


def _remove_tasks(plan_path: str, ids: list, worktree: Path, repo_root: Path, *, refuse) -> dict:
    """invariant: all-or-nothing; any abort leaves the plan byte-identical."""
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"remove-tasks: {exc}")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        return _err("remove-tasks: 'ids' must be a non-empty list of row ids")
    removed = set(ids)
    if len(removed) != len(ids):
        return _err("remove-tasks: duplicate id in 'ids'")

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)
        if result.status is not LocateStatus.LOCATED:
            raise MutateAbort("remove-tasks: plan has no readable task spine")
        rows = _parse_rows_or_abort(result.body, "remove-tasks")
        original_rows = copy.deepcopy(rows)
        for task_id in ids:
            count = sum(1 for r in rows if isinstance(r, dict) and r.get("id") == task_id)
            if count != 1:
                raise MutateAbort(
                    f"remove-tasks: task id {task_id!r} "
                    + ("not found" if count == 0 else f"appears {count} times")
                )
        for r in rows:
            if isinstance(r, dict) and r.get("id") in removed:
                reason = refuse(r)
                if reason:
                    raise MutateAbort(f"remove-tasks: row {r.get('id')!r} refused: {reason}")
        survivors = [r for r in rows if not (isinstance(r, dict) and r.get("id") in removed)]
        for r in survivors:
            if not isinstance(r, dict):
                continue
            for edge in r.get("depends_on") or []:
                if _edge_target(edge) in removed:
                    raise MutateAbort(
                        f"remove-tasks: row {r.get('id')!r} depends_on removed row {_edge_target(edge)!r}"
                    )
        if not survivors:
            raise MutateAbort("remove-tasks: removal would leave a spine with no rows")
        return _splice_body(old_text, result.span, _patch_body(result.body, original_rows, survivors))

    crlf = _uses_crlf(path)

    def rewrite(old: str) -> str:
        new = mutate(old)
        return new.replace("\n", "\r\n") if crlf and new != old else new

    try:
        locked_rmw(path, rewrite, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"remove-tasks: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"remove-tasks: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "remove-tasks: mutation aborted")
    return _ok(True, f"remove-tasks: removed {sorted(removed)}")


def _move_write(
    plan_path: str,
    path: str,
    from_id: str,
    to_id: str,
    worktree: Path,
    repo_root: Path,
    *,
    drop_emptied: bool,
    refuse,
) -> dict:
    """Move one write from row from_id to row to_id in one locked plan write.

    invariant: all-or-nothing; any abort leaves the plan byte-identical, and a path the
    source no longer holds that the target already lists is a no-op success. refuse(from_row,
    to_row) runs under the lock and returns a reason or None.
    """
    try:
        plan_file = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"move-write: {exc}")
    norm = _norm_write_path(path)
    if norm is None:
        return _err("move-write: 'path' must be a non-empty string")
    if not isinstance(from_id, str) or not from_id or not isinstance(to_id, str) or not to_id:
        return _err("move-write: 'from' and 'to' must be row ids")
    if from_id == to_id:
        return _err(f"move-write: 'from' and 'to' are the same row {from_id!r}")
    outcome = {"removed_row": False}

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)
        if result.status is not LocateStatus.LOCATED:
            raise MutateAbort("move-write: plan has no readable task spine")
        plan_fm = parse_frontmatter(old_text).get("frontmatter")
        plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None
        governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False
        rows = _parse_rows_or_abort(result.body, "move-write")
        original_rows = copy.deepcopy(rows)
        found = {}
        for task_id in (from_id, to_id):
            matches = [r for r in rows if isinstance(r, dict) and r.get("id") == task_id]
            if len(matches) != 1:
                raise MutateAbort(
                    f"move-write: task id {task_id!r} "
                    + ("not found" if not matches else f"appears {len(matches)} times")
                )
            found[task_id] = matches[0]
        src, dst = found[from_id], found[to_id]
        src_writes = src.get("writes") if isinstance(src.get("writes"), list) else []
        dst_writes = dst.get("writes")
        if not isinstance(dst_writes, list):
            raise MutateAbort(f"move-write: row {to_id!r} has no 'writes' list")
        in_src = [w for w in src_writes if _norm_write_path(w) == norm]
        in_dst = any(_norm_write_path(w) == norm for w in dst_writes)
        if not in_src and in_dst:
            outcome["noop"] = True
            return old_text
        reason = refuse(src, dst)
        if reason:
            raise MutateAbort(f"move-write: refused: {reason}")
        remaining = [w for w in src_writes if _norm_write_path(w) != norm]
        if "writes" in src:
            src["writes"] = remaining
        if not in_dst:
            dst["writes"] = dst_writes + [norm]
        if _norm_write_path(src.get("surface")) == norm and remaining:
            src["surface"] = remaining[0]
        survivors = rows
        if not remaining and drop_emptied:
            for r in rows:
                if not isinstance(r, dict) or r is src:
                    continue
                for edge in r.get("depends_on") or []:
                    if _edge_target(edge) == from_id:
                        raise MutateAbort(
                            f"move-write: row {r.get('id')!r} depends_on emptied row {from_id!r}"
                        )
            survivors = [r for r in rows if r is not src]
            outcome["removed_row"] = True
        touched = {r.get("id") for r in survivors if isinstance(r, dict) and r.get("id") in (from_id, to_id)}
        _validate_all(survivors, governed=governed, touched_ids=touched, plan_created=plan_created)
        return _splice_body(old_text, result.span, _patch_body(result.body, original_rows, survivors))

    crlf = _uses_crlf(plan_file)

    def rewrite(old: str) -> str:
        new = mutate(old)
        return new.replace("\n", "\r\n") if crlf and new != old else new

    try:
        locked_rmw(plan_file, rewrite, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"move-write: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"move-write: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        msg = exc.args[0] if exc.args else "move-write: mutation aborted"
        return _err(msg if msg.startswith("move-write: ") else f"move-write: {msg}")
    if outcome.get("noop"):
        reply = _ok(False, f"move-write: {norm!r} is already on {to_id!r}")
        reply["removed_row"] = False
        return reply
    reply = _ok(True, f"move-write: moved {norm!r} from {from_id!r} to {to_id!r}")
    reply["removed_row"] = outcome["removed_row"]
    return reply


_STAMP_RESERVED_DISPOSITION_FIELDS = frozenset(
    {"disposition", "disposition_ref", "disposition_detail", "delivered_via"}
)


_STAMP_REFUSED_APPROVAL_FIELDS = frozenset({"pm_approved", "signoff"})


def _stamp(plan_path: str, updates: list, worktree: Path, repo_root: Path) -> dict:
    """Apply the stamp verb: update fields on N ids in a single locked_rmw.

    All-or-nothing: any id-not-found or schema-invalid resulting row aborts
    the whole batch via MutateAbort — one callback, one lock, zero writes.

    Reserved-field refusal (D4, 2026-07-27): if ANY update entry in the
    batch names disposition/disposition_ref/disposition_detail, the WHOLE
    batch is refused before locked_rmw is even invoked — worded as an offer
    naming the alternative (`--verb resolve`), not a bare denial.

    The offer names the VERB and stops there (2026-08-14, consult memo
    cross-repo/archive/2026-08-14-coordinator-content-repo-em-stamp-reserved-field-refusal-carries-retired-pm-approval-offer.md).
    It used to trail "needs pm_approved: true stamped on the row first" —
    the retired `_PM_APPROVAL_OFFER` shape (see its banner below `resolve`)
    printed by the one verb that sets that field, so the refusal supplied
    the key to its own door. `_LEGACY_PM_APPROVAL_HINT`'s naming of the
    field is not a precedent here: that is resolve's honesty layer on a
    branch the caller has already reached, not stamp's exit offer.

    `pm_approved` and `signoff` are likewise refused for the whole batch:
    sign-off provenance (PM or APM) is recorded only through plan.signoff.

    `authorization` is accepted only as the em-inferred record; any other
    value (a signoff arm, a scalar) refuses the whole batch, so an EM op
    cannot self-grant a PM-grade signoff.
    """
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"stamp: {exc}")

    if not isinstance(updates, list) or not updates:
        return _err(
            "stamp: 'updates' must be a non-empty list of {id, ...fields} dicts; "
            + _MARK_CODED_SHAPE
        )
    for u in updates:
        if not isinstance(u, dict) or not u.get("id"):
            return _err("stamp: every update entry must be a dict with a non-empty 'id'")

    for u in updates:
        reserved_present = _STAMP_RESERVED_DISPOSITION_FIELDS & set(u.keys())
        if reserved_present:
            fields = ", ".join(sorted(reserved_present))
            return _err(
                f"stamp: update entry {u.get('id')!r} carries reserved field(s) "
                f"{fields} — disposition is resolve's surface: use --verb "
                "resolve. A closed disposition (spun_off/backlogged/wont_do) "
                "records that the PM ratified this cut, so it waits on their "
                "ruling. Refusing the whole batch — no writes applied. "
                + _MARK_CODED_SHAPE
            )

    for u in updates:
        approval_present = _STAMP_REFUSED_APPROVAL_FIELDS & set(u.keys())
        if approval_present:
            fields = ", ".join(sorted(approval_present))
            return _err(
                f"stamp: update entry {u.get('id')!r} carries sign-off field(s) "
                f"{fields} — use plan.signoff, which records whether the PM or "
                "the APM signed. Refusing the whole batch — no writes applied."
            )

    for u in updates:
        if "authorization" not in u:
            continue
        auth = u["authorization"]
        if not (isinstance(auth, dict) and auth.get("source") == "em-inferred"):
            return _err(
                f"stamp: update entry {u.get('id')!r} carries an authorization that is "
                "not the em-inferred record {source: em-inferred, rationale, on} — "
                "a pm/apm/g-em/uhura signoff is recorded only through plan.signoff. "
                "Refusing the whole batch — no writes applied."
            )

    _state: dict = {"applied": False, "message": "", "warnings": []}

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)

        if result.status is LocateStatus.MALFORMED:
            raise MutateAbort(
                "stamp: task spine is malformed (multiple 'yaml plan-tasks' fences, "
                "or a fence not directly under the '## Tasks' heading)"
            )
        if result.status is LocateStatus.ABSENT:
            raise MutateAbort("stamp: task spine is absent — nothing to stamp")

        plan_fm = parse_frontmatter(old_text).get("frontmatter")
        plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None
        governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False

        rows = _parse_rows_or_abort(result.body, "stamp")

        rows_by_id = {row.get("id"): row for row in rows if isinstance(row, dict)}

        update_ids = [u["id"] for u in updates]
        seen: set = set()
        for uid in update_ids:
            if uid in seen:
                raise MutateAbort(f"stamp: duplicate task id in updates batch: {uid!r}")
            seen.add(uid)

        stamped_ids: list = []
        for update in updates:
            task_id = update["id"]
            row = rows_by_id.get(task_id)
            if row is None:
                raise MutateAbort(f"stamp: task id not found: {task_id!r}")
            for field, value in update.items():
                if field == "id":
                    continue
                if value is None:
                    row.pop(field, None)
                else:
                    row[field] = value
            stamped_ids.append(task_id)

        try:
            untouched_invalid = _validate_all(
                rows, governed=governed, touched_ids=set(stamped_ids), plan_created=plan_created,
            )
        except MutateAbort as exc:
            raise MutateAbort(f"stamp: {exc.args[0] if exc.args else exc}") from exc

        body_yaml = _dump_rows(rows)
        new_text = _splice_body(old_text, result.span, body_yaml)
        _state["applied"] = True
        _state["message"] = f"stamp: updated {len(stamped_ids)} task(s): {stamped_ids}"
        _state["warnings"] = _untouched_invalid_warnings(untouched_invalid)
        return new_text

    try:
        locked_rmw(path, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"stamp: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"stamp: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "stamp: mutation aborted")

    return _ok(_state["applied"], _state["message"], warnings=_state["warnings"])


def _reopen(plan_path: str, task_id: str, detail: str, worktree: Path, repo_root: Path) -> dict:
    """Apply the reopen verb: a `coded` row back to `open`, `disposition_ref` dropped,
    `disposition_detail` naming why the coded stamp was wrong.

    The only way back from a wrong `coded`: an emit selects open rows, so a row coded
    over undelivered work is otherwise dropped from every later run. Refuses any
    disposition but `coded` -- a closed one (spun_off/backlogged/wont_do) is a scope
    decision with its own sign-off, never undone here."""
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"reopen: {exc}")
    if not task_id:
        return _err("reopen: 'id' is required")
    if not isinstance(detail, str) or not detail.strip():
        return _err("reopen: 'disposition_detail' is required: why the coded stamp was wrong")

    _state: dict = {"applied": False, "message": "", "warnings": []}

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)
        if result.status is LocateStatus.MALFORMED:
            raise MutateAbort("reopen: task spine is malformed")
        if result.status is LocateStatus.ABSENT:
            raise MutateAbort("reopen: task spine is absent — nothing to reopen")

        plan_fm = parse_frontmatter(old_text).get("frontmatter")
        plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None
        governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False

        rows = _parse_rows_or_abort(result.body, "reopen")
        original_rows = copy.deepcopy(rows)
        row = next((r for r in rows if isinstance(r, dict) and r.get("id") == task_id), None)
        if row is None:
            raise MutateAbort(f"reopen: task id not found: {task_id!r}")
        if _plan_tasks_row_disposition(row) != "coded":
            raise MutateAbort(
                f"reopen: row {task_id} is {_plan_tasks_row_disposition(row)!r}, not 'coded'; "
                "only a coded stamp is undone here"
            )
        row["disposition"] = "open"
        row.pop("disposition_ref", None)
        row["disposition_detail"] = detail.strip()
        rows = _reposition_rows_for_d5(rows)

        try:
            untouched_invalid = _validate_all(
                rows, governed=governed, touched_ids={task_id}, plan_created=plan_created,
            )
        except MutateAbort as exc:
            raise MutateAbort(f"reopen: {exc.args[0] if exc.args else exc}") from exc

        _state["applied"] = True
        _state["message"] = f"reopen: {task_id} coded -> open"
        _state["warnings"] = _untouched_invalid_warnings(untouched_invalid)
        return _splice_body(old_text, result.span, _patch_body(result.body, original_rows, rows))

    try:
        locked_rmw(path, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"reopen: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"reopen: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "reopen: mutation aborted")

    return _ok(_state["applied"], _state["message"], warnings=_state["warnings"])


def _note(plan_path: str, task_id: str, text: object, worktree: Path, repo_root: Path) -> dict:
    """Apply the note verb: set row `task_id`'s `note` to `text` via the spine dumper.

    The cheap correct path for a plan-author note: the dumper quotes a value
    carrying ": " so the spine stays parseable. An empty `text` is refused;
    drop a note with stamp's null."""
    if not task_id:
        return _err("note: 'id' is required")
    if not isinstance(text, str) or not text.strip():
        return _err("note: 'text' must be a non-empty string")
    result = _stamp(plan_path, [{"id": task_id, "note": text.strip()}], worktree, repo_root)
    if result.get("error"):
        return _err(result["error"].replace("stamp:", "note:", 1))
    result["message"] = result.get("message", "").replace("stamp:", "note:", 1)
    return result


_DEPENDS_ON_WRITABLE_KINDS = ("output-consumption-runtime", "epistemic-premise")


def _edge_target(edge: object) -> Optional[str]:
    if isinstance(edge, dict):
        return edge.get("chunk")
    return edge if isinstance(edge, str) else None


def _reaches(rows: list, start: str, goal: str) -> bool:
    """True when ``goal`` is reachable from ``start`` over the rows' depends_on edges."""
    deps = {
        r.get("id"): [_edge_target(e) for e in (r.get("depends_on") or [])]
        for r in rows
        if isinstance(r, dict)
    }
    seen: set = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(t for t in deps.get(node, []) if t)
    return False


def _depends_on(
    plan_path: str,
    task_id: str,
    action: str,
    chunk: str,
    gate_kind: Optional[str],
    note: Optional[str],
    worktree: Path,
    repo_root: Path,
) -> dict:
    """Apply the depends-on verb: add or remove ONE ``depends_on`` edge on row ``task_id``.

    ``add`` writes the object form ``{chunk, gate_kind, note?}`` (``gate_kind`` one of
    the two writable kinds; default ``output-consumption-runtime``). ``remove`` drops the
    edge naming predecessor ``chunk``. Refuses, writing nothing: unknown source row,
    unknown target, self-edge, duplicate add, absent-edge remove, an add that closes a
    cycle. Touches no field but ``depends_on``.
    """
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"depends-on: {exc}")
    if not task_id:
        return _err("depends-on: 'id' is required")
    if action not in ("add", "remove"):
        return _err("depends-on: 'action' must be 'add' or 'remove'")
    if not isinstance(chunk, str) or not chunk:
        return _err("depends-on: 'chunk' (the predecessor row id) is required")
    if action == "add":
        gate_kind = gate_kind or "output-consumption-runtime"
        if gate_kind not in _DEPENDS_ON_WRITABLE_KINDS:
            return _err(
                f"depends-on: gate_kind {gate_kind!r} is not writable; "
                f"use one of {', '.join(_DEPENDS_ON_WRITABLE_KINDS)}"
            )
        if note is not None and not isinstance(note, str):
            return _err("depends-on: 'note' must be a string")

    _state: dict = {"applied": False, "message": "", "warnings": []}

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)
        if result.status is LocateStatus.MALFORMED:
            raise MutateAbort("depends-on: task spine is malformed")
        if result.status is LocateStatus.ABSENT:
            raise MutateAbort("depends-on: task spine is absent — no row to edit")

        plan_fm = parse_frontmatter(old_text).get("frontmatter")
        plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None
        governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False

        rows = _parse_rows_or_abort(result.body, "depends-on")
        original_rows = copy.deepcopy(rows)
        ids = {r.get("id") for r in rows if isinstance(r, dict)}
        row = next((r for r in rows if isinstance(r, dict) and r.get("id") == task_id), None)
        if row is None:
            raise MutateAbort(f"depends-on: task id not found: {task_id!r}")
        edges = row.get("depends_on")
        edges = list(edges) if isinstance(edges, list) else []
        present = [i for i, e in enumerate(edges) if _edge_target(e) == chunk]

        if action == "add":
            if chunk == task_id:
                raise MutateAbort(f"depends-on: {task_id!r} cannot depend on itself")
            if chunk not in ids:
                raise MutateAbort(f"depends-on: target chunk not found in this plan: {chunk!r}")
            if present:
                raise MutateAbort(f"depends-on: {task_id!r} already depends on {chunk!r}")
            if _reaches(rows, chunk, task_id):
                raise MutateAbort(
                    f"depends-on: {task_id!r} -> {chunk!r} would create a cycle "
                    f"({chunk!r} already depends, directly or transitively, on {task_id!r})"
                )
            edge = {"chunk": chunk, "gate_kind": gate_kind}
            if note:
                edge["note"] = note
            edges.append(edge)
        else:
            if not present:
                raise MutateAbort(f"depends-on: {task_id!r} has no depends_on edge to {chunk!r}")
            edges = [e for i, e in enumerate(edges) if i not in present]

        if edges:
            row["depends_on"] = edges
        else:
            row.pop("depends_on", None)

        try:
            untouched_invalid = _validate_all(
                rows, governed=governed, touched_ids={task_id}, plan_created=plan_created,
            )
        except MutateAbort as exc:
            raise MutateAbort(f"depends-on: {exc.args[0] if exc.args else exc}") from exc

        _state["applied"] = True
        _state["message"] = f"depends-on: {action} {task_id!r} -> {chunk!r}"
        _state["warnings"] = _untouched_invalid_warnings(untouched_invalid)
        return _splice_body(old_text, result.span, _patch_body(result.body, original_rows, rows))

    try:
        locked_rmw(path, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"depends-on: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"depends-on: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "depends-on: mutation aborted")

    return _ok(_state["applied"], _state["message"], warnings=_state["warnings"])


EVIDENCE_SIDECAR_SUFFIX = ".evidence.yaml"


def evidence_sidecar_path(plan_file: Path) -> Path:
    """The per-plan row-evidence sidecar: ``<plan-stem>.evidence.yaml`` beside the plan.

    Outside the plan body, so appending evidence never moves ``approved_body_sha``.
    Non-``.md`` so plan scans never mistake it for a plan.
    """
    return plan_file.with_name(plan_file.stem + EVIDENCE_SIDECAR_SUFFIX)


def read_row_evidence(plan_file: Path, row_id: Optional[str] = None):
    """Evidence entries recorded by ``evidence-append``.

    ``row_id`` given: that row's list of ``{recorded_at, text}`` (empty when none).
    ``row_id`` None: the whole ``{row_id: [entries]}`` mapping. A missing or
    unparsable sidecar reads as empty; this reader never raises.
    """
    try:
        loaded = yaml.safe_load(evidence_sidecar_path(plan_file).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        loaded = None
    rows = loaded.get("rows") if isinstance(loaded, dict) else None
    if not isinstance(rows, dict):
        rows = {}
    if row_id is None:
        return rows
    entries = rows.get(row_id)
    return entries if isinstance(entries, list) else []


def read_criterion_evidence(plan_file: Path) -> list:
    """Clause-keyed entries recorded by ``criterion_evidence.record``, oldest first.

    Lives beside ``rows`` in the same sidecar, so ``read_row_evidence`` never sees it.
    A missing or unparsable sidecar reads as empty; this reader never raises.
    """
    try:
        loaded = yaml.safe_load(evidence_sidecar_path(plan_file).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return []
    entries = loaded.get("criterion_evidence") if isinstance(loaded, dict) else None
    return entries if isinstance(entries, list) else []


def has_recorded_evidence(plan_file: Path) -> bool:
    """True when the sidecar holds row evidence or criterion-clause evidence.

    The judge and verifier are pointed at the sidecar only when this is true.
    """
    return bool(read_row_evidence(plan_file)) or bool(read_criterion_evidence(plan_file))


def _em_run_sha_stamp(plan_text: str, row_id: str, root: Path) -> dict:
    """`{head_sha, upstream_sha}` for an EM-run row (null when git cannot say); `{}` for any other row. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import sync_anchor
        from coordinator_core.ops.dispatch_emit.em_leg_met import _is_em_leg
        from coordinator_core.ops.plan_tasks_render import load_rows

        row = next((r for r in load_rows(plan_text).rows if r.get("id") == row_id), None)
        if row is None or not _is_em_leg(row):
            return {}
        return {"head_sha": sync_anchor.head_sha(root), "upstream_sha": sync_anchor.upstream_sha(root)}
    except Exception:
        return {}


def _evidence_append(
    plan_path: str, row_id: str, text: str, worktree: Path, repo_root: Path, met: object = None
) -> dict:
    """Apply the evidence-append verb: record ``text`` against ``row_id`` in the sidecar.

    The entry always carries ``met``, false unless ``met=True`` is given. On an EM leg the latest
    entry closes the leg only when met (``em_leg_met.met_em_legs``, which reads an entry with no
    ``met`` key as met).

    Never reads or writes the plan body. The row id is checked against the
    plan's spine when one exists; a plan without a parsable spine accepts any id.
    """
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"evidence-append: {exc}")
    if not row_id:
        return _err("evidence-append: 'id' is required")
    if not isinstance(text, str) or not text.strip():
        return _err("evidence-append: 'text' must be a non-empty string")
    if met is not None and not isinstance(met, bool):
        return _err(f"evidence-append: 'met' must be true or false, got {met!r}")
    try:
        plan_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _err(f"evidence-append: plan not found: {plan_path}")
    located = locate_fenced_block(plan_text)
    if located.status is LocateStatus.LOCATED:
        try:
            spine_ids = {
                r.get("id") for r in _load_spine_yaml(located.body) or [] if isinstance(r, dict)
            }
        except yaml.YAMLError:
            spine_ids = set()
        if spine_ids and row_id not in spine_ids:
            return _err(f"evidence-append: task id not found: {row_id!r}")

    import datetime

    from coordinator_core.repo_relative_text import relativize_text

    text = relativize_text(text, [(str(worktree), "")])
    entry = {
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "text": text,
    }
    em_stamp = _em_run_sha_stamp(plan_text, row_id, worktree)
    entry.update(em_stamp)
    entry["met"] = met is True

    def mutate(old_text: str) -> str:
        try:
            loaded = yaml.safe_load(old_text) if old_text.strip() else None
        except yaml.YAMLError as exc:
            raise MutateAbort(f"evidence-append: sidecar is not valid YAML: {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict) or not isinstance(loaded.get("rows", {}), dict):
            raise MutateAbort("evidence-append: sidecar has an unexpected shape")
        rows = loaded.setdefault("rows", {})
        rows.setdefault(row_id, []).append(entry)
        return yaml.safe_dump(loaded, sort_keys=False, allow_unicode=True, width=4096)

    sidecar = evidence_sidecar_path(path)
    try:
        locked_rmw(sidecar, mutate, repo_root=repo_root, missing_ok=True)
    except LockTimeout as exc:
        return _err(f"evidence-append: timed out waiting for file lock on {sidecar.name}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "evidence-append: mutation aborted")

    message = f"evidence-append: recorded evidence for {row_id!r} in {sidecar.name}"
    if em_stamp and met is True:
        message += f"; {row_id} now counts as met"
    elif em_stamp:
        message += (
            f"; {row_id} stays open. Met: append again with met: true (plan-evidence-append --met)"
        )
    return _ok(True, message)


EM_DISCHARGE_KEY = "em_discharged"


def read_em_discharges(plan_file: Path) -> dict:
    """``{row_id: {recorded_at, text}}`` recorded by ``em-discharge``.

    Lives beside ``rows`` in the evidence sidecar. A missing or unparsable sidecar,
    or a non-dict value, reads as ``{}``; this reader never raises.
    """
    try:
        loaded = yaml.safe_load(evidence_sidecar_path(plan_file).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    entries = loaded.get(EM_DISCHARGE_KEY) if isinstance(loaded, dict) else None
    return entries if isinstance(entries, dict) else {}


_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def em_discharge_closes(row: dict, entry: object) -> bool:
    """True when a recorded discharge closes ``row``: the row is em-performed, or ``entry`` is a
    dict carrying a non-empty ``evidence`` and either a non-empty ``commit`` or
    ``writes_verified: true`` (the discharge found every declared write on disk), or the entry
    and the row both carry ``deliverable_outside_repo: true``, or the entry carries
    ``writes_empty: true`` and the row declares ``writes: []`` (nothing on disk to verify)."""
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed

    if row_is_em_performed(row):
        return True
    return (
        isinstance(entry, dict)
        and (
            (isinstance(entry.get("commit"), str) and bool(entry["commit"].strip()))
            or entry.get("writes_verified") is True
            or (entry.get("writes_empty") is True and row.get("writes") == [])
            or (entry.get("deliverable_outside_repo") is True and row.get("deliverable_outside_repo") is True)
        )
        and isinstance(entry.get("evidence"), str)
        and bool(entry["evidence"].strip())
    )


_DISCHARGE_ACCEPTS = (
    "an executor row is discharged by 'evidence' plus 'commit', or by 'evidence' with every "
    "declared write on disk and changed against HEAD; a row with `deliverable_outside_repo: true` "
    "needs 'evidence' alone; a row declaring `writes: []` needs 'evidence' alone"
)

_HEX_PREFIX = re.compile(r"[0-9a-f]{4,39}")


def _commit_resolves(common_dir: Path, commit: str) -> Optional[str]:
    """The full 40-hex sha of ``commit`` when it names a commit, else None.

    A full sha is checked by object read (no spawn); an abbreviation costs one
    ``git rev-parse --verify <sha>^{commit}``. An ambiguous or unknown prefix
    and a non-commit object all read as None.
    """
    if _FULL_SHA.fullmatch(commit):
        from coordinator_core.git.git_objects import read_object_header

        try:
            header = read_object_header(common_dir, commit)
        except Exception:
            return None
        return commit if header is not None and header[0] == "commit" else None
    if not _HEX_PREFIX.fullmatch(commit):
        return None
    from coordinator_core.git.run import run_git

    result = run_git(["-C", str(common_dir), "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"])
    resolved = result.stdout.strip().lower()
    return resolved if result.returncode == 0 and _FULL_SHA.fullmatch(resolved) else None


def _writes_absent(row: dict, worktree: Path) -> list:
    """Declared ``writes`` paths of ``row`` not present under ``worktree``; a row declaring no
    writes, or a path escaping the worktree, reads as absent."""
    writes = row.get("writes")
    if not isinstance(writes, list) or not writes:
        return ["<no declared writes>"]
    root = worktree.resolve()
    absent = []
    for w in writes:
        if not isinstance(w, str) or not w.strip():
            absent.append(repr(w))
            continue
        target = (root / w.strip()).resolve()
        if root not in target.parents or not target.exists():
            absent.append(w)
    return absent


def _writes_unchanged(row: dict, worktree: Path) -> list:
    """Declared ``writes`` paths of ``row`` with no uncommitted change against HEAD (modified,
    added or untracked); every path reads as unchanged when git cannot answer. A modify-in-place
    row passes only through its own diff, so an evidence string alone never closes it."""
    from coordinator_core.git.run import run_git

    writes = [w.strip().replace("\\", "/").removeprefix("./") for w in row.get("writes") or [] if isinstance(w, str) and w.strip()]
    result = run_git(
        ["-C", str(worktree), "status", "--porcelain", "-z", "--untracked-files=all", "--", *writes]
    )
    if result.returncode != 0:
        return list(writes)
    changed = {e[3:].replace("\\", "/") for e in result.stdout.split("\0") if len(e) > 3 and e[2] == " "}
    return [
        w for w in writes
        if not any(c == w.rstrip("/") or c.startswith(w.rstrip("/") + "/") for c in changed)
    ]


def _ue_report_evidence(ue_report: object, worktree: Path) -> "str | dict":
    """The evidence string naming a UE automation report and its tests when every named test
    passed, else a typed ``_err`` reply naming the missing or failed tests."""
    from coordinator_core.ops.dispatch_emit.em_test_criterion import parse_ue_automation_report

    index_json = ue_report.get("index_json") if isinstance(ue_report, dict) else None
    tests = ue_report.get("tests") if isinstance(ue_report, dict) else None
    if (
        not isinstance(index_json, str)
        or not index_json.strip()
        or not isinstance(tests, list)
        or not tests
        or not all(isinstance(t, str) and t.strip() for t in tests)
    ):
        return _err("em-discharge: 'ue_report' must be {index_json: str, tests: [non-empty str, ...]}")
    report_path = Path(index_json.strip())
    if not report_path.is_absolute():
        report_path = worktree / report_path
    verdict = parse_ue_automation_report(report_path, tests)
    if not verdict.get("ok"):
        return _err(
            f"em-discharge: ue_report refused ({verdict.get('reason', 'tests not passed')}): "
            f"missing={verdict.get('missing') or []} failed={verdict.get('failed') or []}"
        )
    return f"UE automation report {report_path.as_posix()}: passed {', '.join(tests)}"


def _only_claims_deferred(claim: str) -> bool:
    """True when ``claim`` names deferral or non-measurement and carries no other word: it measured nothing."""
    from coordinator_core.ops.dispatch_emit.post_commit_observation import DEFERRAL, no_evidence

    return DEFERRAL.search(claim) is not None and no_evidence(claim)


def _observation_receipt(worktree: Path, params: dict) -> dict:
    """Apply the observation-receipt verb: verify the receipt against the landed SHA and tree of the
    open post-land-proof observation ``observation_id`` and, only then, write it and discharge the
    observation. A mismatching SHA or tree, empty or DEFERRED-only output, or a git failure refuses
    and leaves the observation open."""
    from coordinator_core.ops.dispatch_emit import post_commit_observation as pco

    fields = {}
    for key in ("observation_id", "measured_sha", "measured_tree", "command", "output"):
        value = params.get(key)
        if not isinstance(value, str) or not value.strip():
            return _err(f"observation-receipt: {key!r} must be a non-empty string")
        fields[key] = value
    host = params.get("host")
    receipt = pco.Receipt(host=host.strip() if isinstance(host, str) else "", **fields)
    refusal = pco.discharge(worktree, receipt)
    if refusal:
        return _err(f"observation-receipt: {refusal}")
    return _ok(True, f"observation-receipt: discharged {receipt.observation_id} at {receipt.measured_sha.strip().lower()[:12]}")


def _em_discharge(
    plan_path: str,
    row_id: str,
    text: str,
    worktree: Path,
    repo_root: Path,
    commit: object = None,
    evidence: object = None,
    ue_report: object = None,
) -> dict:
    """Apply the em-discharge verb: record that the EM performed em-performed row ``row_id``
    (declared ``performer: em``, or derived by ``em_only_act``), or that an executor row is
    satisfied by ``commit`` (a full or abbreviated hex sha resolving to one commit, stored in full) and ``evidence``.

    ``ue_report`` is ``{index_json, tests}``: the discharge is refused unless every named test
    passed in that UE automation report, and the entry's evidence names the report and the tests.
    ``index_json`` is taken as given when absolute, else against ``worktree``; it is
    never containment-checked, since the UE project's Saved dir is usually outside this repo.

    Writes only the evidence sidecar; the row's disposition and the plan body are untouched.
    A second discharge of the same row is a no-op, never an overwrite.
    """
    try:
        path = _resolve_path(plan_path, worktree, extra_roots=(record_homes.home_dir("", "warp"),))
    except _PathNotContained as exc:
        return _err(f"em-discharge: {exc}")
    if not row_id:
        return _err("em-discharge: 'id' is required")
    if not isinstance(text, str) or not text.strip():
        return _err("em-discharge: 'text' must be a non-empty string")
    for label, claim in (("text", text), ("evidence", evidence)):
        if isinstance(claim, str) and _only_claims_deferred(claim):
            return _err(
                f"em-discharge: {label} only claims DEFERRED/unmeasured, which discharges nothing; "
                "measure the landed commit and record it with verb observation-receipt "
                "(observation_id, measured_sha, measured_tree, command, output)"
            )
    try:
        plan_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _err(f"em-discharge: plan not found: {plan_path}")
    located = locate_fenced_block(plan_text)
    row = None
    if located.status is LocateStatus.LOCATED:
        try:
            for r in yaml.safe_load(located.body) or []:
                if isinstance(r, dict) and r.get("id") == row_id:
                    row = r
                    break
        except yaml.YAMLError:
            row = None
    if row is None:
        return _err(f"em-discharge: task id not found: {row_id!r}")
    from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed

    commit_s = commit.strip().lower() if isinstance(commit, str) else ""
    evidence_s = evidence.strip() if isinstance(evidence, str) else ""
    if ue_report is not None:
        crit = row.get("test_criterion")
        declared_tests = crit.get("tests") if isinstance(crit, dict) else None
        named = ue_report.get("tests") if isinstance(ue_report, dict) else None
        if isinstance(declared_tests, list) and isinstance(named, list):
            unnamed = [t for t in declared_tests if isinstance(t, str) and t not in named]
            if unnamed:
                return _err(f"em-discharge: ue_report omits the row's declared test_criterion tests: {unnamed}")
        ue_evidence = _ue_report_evidence(ue_report, worktree)
        if isinstance(ue_evidence, dict):
            return ue_evidence
        evidence_s = f"{evidence_s}; {ue_evidence}" if evidence_s else ue_evidence
    executor_row = not row_is_em_performed(row)
    writes_verified = False
    outside_repo = executor_row and row.get("deliverable_outside_repo") is True and bool(evidence_s)
    writes_empty = (
        executor_row
        and not outside_repo
        and bool(evidence_s)
        and not commit_s
        and isinstance(row.get("writes"), list)
        and row["writes"] == []
        and not row.get("writes_under")
        and not row.get("appends")
    )
    if outside_repo or writes_empty:
        pass
    elif executor_row and evidence_s and not commit_s:
        absent = _writes_absent(row, worktree)
        if absent:
            return _err(
                f"em-discharge: row {row_id!r} is not performer: em; {_DISCHARGE_ACCEPTS}; "
                f"absent: {absent}"
            )
        unchanged = _writes_unchanged(row, worktree)
        if unchanged:
            return _err(
                f"em-discharge: row {row_id!r} is not performer: em; {_DISCHARGE_ACCEPTS}; "
                f"unchanged: {unchanged}"
            )
        writes_verified = True
    elif executor_row and not (commit_s and evidence_s):
        return _err(
            f"em-discharge: row {row_id!r} is not performer: em; {_DISCHARGE_ACCEPTS}; "
            f"given: commit={'yes' if commit_s else 'no'}, evidence={'yes' if evidence_s else 'no'}"
        )

    from coordinator_core.ops.dispatch_emit.spine_read import (
        _is_memo_send_row,
        _is_operator_row,
        memo_close_route,
        memo_row_slug,
    )

    if _is_memo_send_row(row):
        return _err(
            f"em-discharge: row {row_id!r} is a memo-send row; "
            f"{memo_close_route(row_id, memo_row_slug(row))}"
        )
    if _is_operator_row(row):
        return _err(f"em-discharge: row {row_id!r} is execution_mode: operator; the operator releases it")
    if (row.get("disposition") or "open") != "open":
        return _err(f"em-discharge: row {row_id!r} disposition is {row.get('disposition')!r}, not open")
    if executor_row and not writes_verified and not writes_empty and not (outside_repo and not commit_s):
        resolved = _commit_resolves(repo_root, commit_s)
        if resolved is None:
            return _err(
                f"em-discharge: 'commit' {commit_s!r} did not resolve to a single commit "
                "(unknown, ambiguous or not a commit); give a hex sha of at least 4 digits"
            )
        commit_s = resolved

    import datetime

    from coordinator_core.repo_relative_text import relativize_text

    entry = {
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "text": relativize_text(text, [(str(worktree), "")]),
    }
    if commit_s:
        entry["commit"] = commit_s
    if writes_verified:
        entry["writes_verified"] = True
    if outside_repo:
        entry["deliverable_outside_repo"] = True
    if writes_empty:
        entry["writes_empty"] = True
    if evidence_s:
        entry["evidence"] = relativize_text(evidence_s, [(str(worktree), "")])
    state = {"applied": False}

    def mutate(old_text: str) -> str:
        try:
            loaded = yaml.safe_load(old_text) if old_text.strip() else None
        except yaml.YAMLError as exc:
            raise MutateAbort(f"em-discharge: sidecar is not valid YAML: {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict) or not isinstance(loaded.get(EM_DISCHARGE_KEY, {}), dict):
            found = type(loaded).__name__ if not isinstance(loaded, dict) else f"{EM_DISCHARGE_KEY}: {type(loaded[EM_DISCHARGE_KEY]).__name__}"
            raise MutateAbort(
                f"em-discharge: sidecar {sidecar.name} has an unexpected shape: wanted a mapping whose "
                f"{EM_DISCHARGE_KEY!r} is a mapping of row id to entry, found {found}"
            )
        discharged = loaded.setdefault(EM_DISCHARGE_KEY, {})
        if row_id in discharged:
            return old_text
        discharged[row_id] = entry
        state["applied"] = True
        return yaml.safe_dump(loaded, sort_keys=False, allow_unicode=True, width=4096)

    sidecar = evidence_sidecar_path(path)
    try:
        locked_rmw(sidecar, mutate, repo_root=repo_root, missing_ok=True)
    except LockTimeout as exc:
        return _err(f"em-discharge: timed out waiting for file lock on {sidecar.name}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "em-discharge: mutation aborted")

    if not state["applied"]:
        return _ok(False, f"em-discharge: {row_id!r} already discharged")
    return _ok(True, f"em-discharge: recorded discharge of {row_id!r} in {sidecar.name}")


def _premise_record(
    plan_path: str, row_id: str, verdict: object, ref: object, worktree: Path, repo_root: Path,
    added_scope: object = None, writes: object = None,
) -> dict:
    """Apply the premise-record verb: write ``premises.<row_id> = {verdict, ref, recorded_at}``
    to the evidence sidecar, read back by ``premise_gate.read_premise_verdicts``.

    ``widened`` (confirmed, but the evidence adds scope) additionally requires ``added_scope``.
    Optional ``writes`` is a list of repo-relative POSIX file paths the dependents edit, stored as
    ``premises.<row_id>.writes``; a non-list, absolute, ``..`` or directory-shaped entry is refused.
    Writes only the sidecar. A later record for the same row replaces the earlier one.
    """
    try:
        path = _resolve_path(plan_path, worktree, extra_roots=(record_homes.home_dir("", "warp"),))
    except _PathNotContained as exc:
        return _err(f"premise-record: {exc}")
    if not row_id:
        return _err("premise-record: 'id' is required")
    norm = verdict.strip().lower() if isinstance(verdict, str) else None
    if norm not in ("yes", "no", "widened"):
        return _err(f"premise-record: 'verdict' must be yes, no or widened, got {verdict!r}")
    if not isinstance(ref, str) or not ref.strip():
        return _err("premise-record: 'ref' must be a non-empty string")
    if norm == "widened" and (not isinstance(added_scope, str) or not added_scope.strip()):
        return _err("premise-record: verdict widened needs a non-empty 'added_scope' naming the scope the plan lacks")
    try:
        plan_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _err(f"premise-record: plan not found: {plan_path}")
    located = locate_fenced_block(plan_text)
    spine_ids: set = set()
    if located.status is LocateStatus.LOCATED:
        try:
            spine_ids = {
                r.get("id") for r in yaml.safe_load(located.body) or [] if isinstance(r, dict)
            }
        except yaml.YAMLError:
            spine_ids = set()
    if row_id not in spine_ids:
        return _err(f"premise-record: task id not found: {row_id!r}")

    import datetime

    from coordinator_core.repo_relative_text import relativize_text

    entry = {
        "verdict": norm,
        "ref": relativize_text(ref.strip(), [(str(worktree), "")]),
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if norm == "widened":
        entry["added_scope"] = added_scope.strip()
    if writes is not None:
        if not isinstance(writes, list):
            return _err(f"premise-record: 'writes' must be a list of repo-relative file paths, got {writes!r}")
        clean: list = []
        for item in writes:
            if not isinstance(item, str) or not item.strip():
                return _err(f"premise-record: 'writes' entry {item!r} is not a non-empty path string")
            rel = item.strip().replace("\\", "/")
            parts = rel.split("/")
            if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in parts:
                return _err(f"premise-record: 'writes' entry {item!r} must be repo-relative with no '..'")
            if rel.endswith("/"):
                return _err(f"premise-record: 'writes' entry {item!r} is directory-shaped; name files")
            clean.append(rel)
        entry["writes"] = clean

    def mutate(old_text: str) -> str:
        try:
            loaded = yaml.safe_load(old_text) if old_text.strip() else None
        except yaml.YAMLError as exc:
            raise MutateAbort(f"premise-record: sidecar is not valid YAML: {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict) or not isinstance(loaded.get("premises", {}), dict):
            raise MutateAbort("premise-record: sidecar has an unexpected shape")
        loaded.setdefault("premises", {})[row_id] = entry
        return yaml.safe_dump(loaded, sort_keys=False, allow_unicode=True, width=4096)

    sidecar = evidence_sidecar_path(path)
    try:
        locked_rmw(sidecar, mutate, repo_root=repo_root, missing_ok=True)
    except LockTimeout as exc:
        return _err(f"premise-record: timed out waiting for file lock on {sidecar.name}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "premise-record: mutation aborted")

    return _ok(True, f"premise-record: recorded {norm} for {row_id!r} in {sidecar.name}")


def _gate_matches(entry: object, owner_repo: str) -> bool:
    return (
        isinstance(entry, dict)
        and str(entry.get("owner_repo") or "").strip().casefold() == owner_repo.casefold()
    )


def _frontmatter_gate_items(fm_lines: list) -> Optional[tuple]:
    """Locate the top-level ``external_gate:`` block-list in frontmatter lines.

    Returns ``(item_spans, indent)`` where each span is a ``(start, end)`` line
    range of one ``- `` item, or None when the key is absent or not a
    block-style list.
    """
    head = next(
        (i for i, ln in enumerate(fm_lines) if ln.rstrip() == "external_gate:"), None
    )
    if head is None:
        return None
    end = len(fm_lines)
    for i in range(head + 1, len(fm_lines)):
        ln = fm_lines[i]
        if ln.strip() and not ln.startswith((" ", "\t", "-", "#")):
            end = i
            break
    starts = [
        i for i in range(head + 1, end) if fm_lines[i].lstrip().startswith("- ")
    ]
    if not starts:
        return None
    indent = min(len(fm_lines[i]) - len(fm_lines[i].lstrip()) for i in starts)
    starts = [i for i in starts if len(fm_lines[i]) - len(fm_lines[i].lstrip()) == indent]
    spans = [(s, starts[k + 1] if k + 1 < len(starts) else end) for k, s in enumerate(starts)]
    return spans, indent


def _clearance_fields(evidence: str) -> dict:
    """The gate keys clear-gate writes; test_clear_gate_writes_only_shared_set_keys pins them as a subset of GATE_CLEARANCE_KEYS."""
    return {"cleared": True, "closure_evidence": evidence}


_CLEAR_GATE_KEYS = frozenset(
    {"verb", "plan_path", "id", "owner_repo", "evidence", "condition", "gate_index"}
)


def _gate_condition(entry: object) -> str:
    return str(entry.get("condition") or "").strip() if isinstance(entry, dict) else ""


def _clear_gate(
    plan_path: str,
    task_id: str,
    owner_repo: str,
    evidence: str,
    worktree: Path,
    repo_root: Path,
    condition: str = "",
    gate_index: Optional[int] = None,
) -> dict:
    """Apply the clear-gate verb: set ``cleared: true`` + ``closure_evidence``
    on the one ``external_gate`` entry of row ``task_id`` whose ``owner_repo``
    matches — a row-level entry, or a frontmatter entry carrying ``row: <id>``.

    When several entries share the owner_repo, ``condition`` (exact, else
    unique prefix) or ``gate_index`` (1-based over row-level then frontmatter
    entries, as the refusal lists them) selects one.

    With no ``task_id`` the target is a plan-level gate: a frontmatter entry
    carrying no ``row`` (same owner_repo, evidence and selection rules).

    Refuses empty evidence, an unknown row, no matching gate, and an
    unresolved selection. An already-cleared gate is a no-op (applied False).
    """
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"clear-gate: {exc}")

    plan_level = not task_id
    if not owner_repo:
        return _err("clear-gate: 'owner_repo' is required")
    if not evidence:
        return _err(
            "clear-gate: 'evidence' is required and must be non-empty — "
            "a gate clears against recorded evidence, never bare"
        )

    _state: dict = {"applied": False, "message": "", "warnings": []}
    gate_label = (
        f"plan-level gate owner_repo={owner_repo!r}"
        if plan_level
        else f"{task_id!r} gate owner_repo={owner_repo!r}"
    )

    def mutate(old_text: str) -> str:
        result = None
        rows: list = []
        original_rows: list = []
        plan_created = None
        governed = False
        row_hits: list = []
        if not plan_level:
            result = locate_fenced_block(old_text)
            if result.status is LocateStatus.MALFORMED:
                raise MutateAbort(
                    "clear-gate: task spine is malformed (multiple 'yaml plan-tasks' fences, "
                    "or a fence not directly under the '## Tasks' heading)"
                )
            if result.status is LocateStatus.ABSENT:
                raise MutateAbort("clear-gate: task spine is absent — no gate to clear")

            plan_fm = parse_frontmatter(old_text).get("frontmatter")
            plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None
            governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False

            rows = _parse_rows_or_abort(result.body, "clear-gate")
            original_rows = copy.deepcopy(rows)
            row = next(
                (r for r in rows if isinstance(r, dict) and r.get("id") == task_id), None
            )
            if row is None:
                raise MutateAbort(f"clear-gate: task id not found: {task_id!r}")

            row_gates = row.get("external_gate")
            row_hits = [
                g for g in (row_gates if isinstance(row_gates, list) else [])
                if _gate_matches(g, owner_repo)
            ]

        from coordinator_core.frontmatter.primitives import rebuild, split_frontmatter

        split = split_frontmatter(old_text)
        fm_lines: list = split.fm_text.splitlines(keepends=True) if split else []
        fm_hits: list = []
        located = _frontmatter_gate_items(fm_lines) if split else None
        if located is not None:
            spans, indent = located
            for start, end in spans:
                block = "".join(ln[indent:] for ln in fm_lines[start:end])
                try:
                    item = yaml.safe_load(block)
                except yaml.YAMLError:
                    continue
                if (
                    isinstance(item, list) and item
                    and _gate_matches(item[0], owner_repo)
                    and (
                        not item[0].get("row") if plan_level
                        else item[0].get("row") == task_id
                    )
                ):
                    fm_hits.append((start, end, indent, item[0]))

        total = len(row_hits) + len(fm_hits)
        if total == 0:
            raise MutateAbort(f"clear-gate: no external_gate matches {gate_label}")
        if total > 1:
            named = [
                f"gate_index={i + 1} (row-level #{i + 1}: {_gate_condition(g)!r})"
                for i, g in enumerate(row_hits)
            ] + [
                f"gate_index={len(row_hits) + j + 1} (frontmatter {g[3].get('id', 'entry')!r}: "
                f"{_gate_condition(g[3])!r})"
                for j, g in enumerate(fm_hits)
            ]
            if gate_index is not None:
                if not 1 <= gate_index <= total:
                    raise MutateAbort(
                        f"clear-gate: gate_index={gate_index} out of range for {gate_label}; "
                        f"candidates: {'; '.join(named)}"
                    )
                pick = gate_index - 1
            elif condition:
                wanted = condition.strip()
                conds = [_gate_condition(g) for g in row_hits] + [
                    _gate_condition(g[3]) for g in fm_hits
                ]
                hits = [i for i, c in enumerate(conds) if c == wanted]
                if not hits:
                    hits = [i for i, c in enumerate(conds) if c.startswith(wanted)]
                if len(hits) != 1:
                    raise MutateAbort(
                        f"clear-gate: condition {wanted!r} matches {len(hits)} of {total} "
                        f"external_gate entries for {gate_label}; pass gate_index: "
                        f"{'; '.join(named)}"
                    )
                pick = hits[0]
            else:
                raise MutateAbort(
                    f"clear-gate: {total} external_gate entries match {gate_label}: "
                    f"{'; '.join(named)} — pass condition (exact or unique prefix) or gate_index"
                )
            if pick < len(row_hits):
                row_hits = [row_hits[pick]]
                fm_hits = []
            else:
                fm_hits = [fm_hits[pick - len(row_hits)]]
                row_hits = []
        elif gate_index not in (None, 1):
            raise MutateAbort(
                f"clear-gate: gate_index={gate_index} out of range for {gate_label}; "
                "1 candidate"
            )
        elif condition:
            only = _gate_condition(row_hits[0] if row_hits else fm_hits[0][3])
            if not only.startswith(condition.strip()):
                raise MutateAbort(
                    f"clear-gate: condition {condition.strip()!r} does not match the one "
                    f"external_gate entry for {gate_label}: {only!r}"
                )

        entry = row_hits[0] if row_hits else fm_hits[0][3]
        if entry.get("cleared") is True:
            _state["message"] = f"clear-gate: {gate_label} already cleared"
            return old_text

        if row_hits:
            entry.update(_clearance_fields(evidence))
            try:
                untouched_invalid = _validate_all(
                    rows, governed=governed, touched_ids={task_id}, plan_created=plan_created,
                )
            except MutateAbort as exc:
                raise MutateAbort(f"clear-gate: {exc.args[0] if exc.args else exc}") from exc
            new_text = _splice_body(old_text, result.span, _patch_body(result.body, original_rows, rows))
            _state["warnings"] = _untouched_invalid_warnings(untouched_invalid)
        else:
            start, end, indent, item = fm_hits[0]
            item.update(_clearance_fields(evidence))
            dumped = yaml.safe_dump(
                [item], sort_keys=False, allow_unicode=True, width=10_000
            ).splitlines(keepends=True)
            new_lines = fm_lines[:start] + [" " * indent + ln for ln in dumped] + fm_lines[end:]
            new_text = rebuild(split, "".join(new_lines))

        _state["applied"] = True
        _state["message"] = f"clear-gate: cleared {gate_label}"
        return new_text

    try:
        locked_rmw(path, lambda old: _carry_prep_certificate(old, mutate(old)), repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"clear-gate: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"clear-gate: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        return _err(exc.args[0] if exc.args else "clear-gate: mutation aborted")

    return _ok(_state["applied"], _state["message"], warnings=_state["warnings"])


# RETIRED 2026-07-29 — `_PM_APPROVAL_OFFER` lived here and is deliberately
# `_GROUPING_APPROVAL_HINT` from schema_validate, which is written as an

# LEGACY plans (no `grouping_approvals` key at all) have no groupings and no
# `pm_utterance` field anywhere in their schema — `_GROUPING_APPROVAL_HINT`
# above describes machinery that does not exist on the plan this branch
# fires for (Review: code-reviewer Finding 4).
#
# REWRITTEN 2026-08-12 (DoE ruling, exit 1 —
# cross-repo/inbox/2026-08-12-coordinator-content-repo-em-legacy-refusal-honesty-ruling.md;
# tripwire A-REFUSAL-MAY-NOT-CLAIM-IMPOSSIBILITY-IT-CANNOT-ENFORCE). The
# prior text carried the governed branch's impossibility claim ("there is
# deliberately no command that satisfies this from inside the session") onto
# a branch where a command does: `pm_approved` is a per-row boolean the same
# agent can set via the `stamp` verb. The claim was false, and false in the
# direction that costs the honest party everything and the self-certifying
# party one extra call — example-cockpit-repo-em read it as impossibility, could
# not record a verbatim PM ruling, and took a divergence (PM-ruled wont_do in
# plan prose, spine row still `open`).
#
# So the protection moves from the mechanism layer to the honesty layer,
# which is the strongest thing a self-settable boolean can carry: the
# assertion recording the field MAKES leads, and the field is named after it,
# never instead of it. Self-certification becomes a lie an agent has to tell
# rather than a door it cannot find. This is NOT a relaxation into a
# missing-field nit — "set this field to proceed" is the voice the retired
# `_PM_APPROVAL_OFFER` banner below correctly killed, because it teaches a
# well-meaning EM to satisfy the field. `_GROUPING_APPROVAL_HINT` above is
# untouched by this ruling: its impossibility claim is TRUE, and the
# membership digest is what makes it true.
_LEGACY_PM_APPROVAL_HINT = (
    "Recording pm_approved on this row asserts that the PM, or the APM "
    "signing for them, ratified this specific cut. Nothing in this session "
    "can verify that, so recording it without their word puts a false "
    "statement in the record. plan.signoff records which of the two signed, "
    "once they have ruled."
)

_PLAN_TASKS_DETAIL_REQUIRED_DISPOSITIONS = frozenset({'spun_off', 'backlogged', 'wont_do'})

_DELIVERED_ELSEWHERE = "delivered_elsewhere"
_DELIVERED_VIA = frozenset({"direct-message", "memo", "other"})

_DISPOSITION_DETAIL_OFFER = (
    "pass disposition_detail naming the PM's reasoning "
    "(--verb resolve --id {task_id} --disposition {disposition} "
    "--disposition-detail \"<why>\"), then re-run resolve"
)

# `case_against` (leg 1, 2026-08-06, plan
# docs/plans/2026-08-06-deferrals-carry-both-sides.md): the SAME two
# scope-cut dispositions as `_PLAN_TASKS_DETAIL_REQUIRED_DISPOSITIONS`
# minus `spun_off` — nothing leaves the corpus on a spinoff, so there is
# no scope cut to argue against, and widening this trigger set would
# re-open a boundary the PM already ruled on 2026-08-05. Where
# `disposition_detail` carries the case FOR closing (the EM's own
# reasoning), `case_against` carries the case AGAINST — the strongest
# honest argument for doing the work now — so a deferral surfaced to the
# PM is a real decision, not an ID list the EM has already convinced
# itself of. The vendored schema (1.6.0) makes this field REQUIRED via
# an `allOf` conditional on the same trigger set, but is presence-only /
# non-hard-failing at the schema layer (it checks the key exists, not
# that its prose is non-vacuous) — this op is the hard-rejection
# enforcement leg asked of agent-klabauter by that plan's C8 memo.
_PLAN_TASKS_CASE_AGAINST_REQUIRED_DISPOSITIONS = frozenset({'backlogged', 'wont_do'})

_VOIDED = "voided"


def _voided_detail(resolution: dict) -> str:
    """`disposition_detail` prose for a voided row: reason, UTC date, actor.
    Rows carry no date/actor field, so the three ride in the detail text."""
    import datetime

    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    actor = str(resolution.get("actor") or "").strip() or "unattributed"
    return f"{str(resolution['reason']).strip()} (voided {today} by {actor})"


_CASE_AGAINST_OFFER = (
    "pass case_against naming the strongest honest case for doing the "
    "work now (--verb resolve --id {task_id} --disposition {disposition} "
    "--case-against \"<why not cut>\"), then re-run resolve"
)


# Fixed, Path(__file__)-relative script location — mirrors
# coordinator_core.workday_complete.apply._CLI_SCRIPT_ROOT's established
# in-process-CLI-load convention (never a brief/param-derived import target).
_HARVEST_CLI_PATH = (
    Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "coordinator-harvest-deferrals.py"
)

_HARVEST_MODULE: Optional[ModuleType] = None


def _load_harvest_module() -> ModuleType:
    """Load `coordinator/bin/coordinator-harvest-deferrals` in-process
    (once, cached at module scope), via `importlib.util.spec_from_file_location`
    — the SAME in-process-CLI-load pattern
    `coordinator_core.workday_complete.apply._load_cli_module` (and its
    `workstream_complete`/`workweek_complete` siblings) already establish for
    dispatching a `coordinator/bin/*` script's functions without a subprocess
    spawn. Never re-implements the CLI's routing logic — this loads the real
    module and calls its own private functions (`_parse_plan_id`,
    `_harvest_key`, `_candidate_search_dirs`, `_already_harvested`,
    `_run_queue_append`, `_run_lesson_promote`,
    `_QUEUE_ELIGIBLE_CHANGE_KINDS`, `_LESSON_PROMOTE_CHANGE_KINDS`) directly,
    so the change_kind split and the `(plan_id, row id)` idempotency key
    cannot drift between the standalone CLI's own batch harvest and this
    verb's single-row delegation (C5's "do not copy-paste the mapping").

    Test seam: tests monkeypatch this module-level function itself (not the
    loaded module's internals) to inject a lightweight fake exposing the
    same attribute surface — see test_plan_tasks_mutate.py's
    `_make_fake_harvest_module`.

    The check-cache/register/exec sequence runs under `module_load_lock.
    held_during_load(module_name)` so a second concurrent caller (warm
    engine, shared threads) blocks on the first's `exec_module` rather than
    racing it over the same `sys.modules[module_name]` slot — see that
    module's docstring for the half-executed-module hazard this closes.
    """
    global _HARVEST_MODULE
    if _HARVEST_MODULE is not None:
        return _HARVEST_MODULE
    if not _HARVEST_CLI_PATH.is_file():
        raise MutateAbort(
            "resolve: could not locate coordinator-harvest-deferrals at "
            f"{_HARVEST_CLI_PATH} — cannot delegate backlogged row-routing"
        )
    module_name = "_plan_tasks_mutate_harvest_deferrals_cli"
    with held_during_load(module_name):
        if _HARVEST_MODULE is not None:
            return _HARVEST_MODULE
        ensure_bin_lib_bound(str(_HARVEST_CLI_PATH.parent))
        spec = importlib.util.spec_from_file_location(module_name, _HARVEST_CLI_PATH)
        if spec is None or spec.loader is None:
            raise MutateAbort(
                f"resolve: could not load coordinator-harvest-deferrals from {_HARVEST_CLI_PATH}"
            )
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
        _HARVEST_MODULE = module
        return module


def _find_evidence_file(key: str, search_dirs: list) -> Optional[str]:
    for directory in search_dirs:
        if not directory:
            continue
        for path in glob.glob(str(Path(directory) / "*.yaml")):
            try:
                with open(path, encoding="utf-8") as fh:
                    content = fh.read()
            except OSError:
                continue
            for line in content.splitlines():
                if line.strip().startswith("evidence:") and key in line:
                    return path
    return None


def _to_repo_relative(path: str, worktree: Path) -> str:
    try:
        return rel_id(Path(path).resolve(), worktree.resolve())
    except ValueError:
        return path


def _dispatch_spun_off(task_id: str, disposition_ref: Optional[str], worktree: Path) -> str:
    """Compute a `disposition: spun_off` row's `disposition_ref` by verifying
    it against the spinoff artifact actually created, rather than recording a
    caller-supplied string verbatim (AC17's "computed producer" bar — the
    row must never point at a spinoff that does not exist).

    This does NOT create the spinoff artifact itself — that write lands
    separately, before `resolve` is ever called for this row (the `/spinoff`
    authoring surface; see `coordinator/bin/spinoff-deliverable-and-commit.py`
    in coordinator-content-repo). What this function computes is the VERIFIED, canonical
    repo-relative form of the ref: it resolves the caller-supplied path
    against `worktree`, confirms a real file exists there, and re-derives the
    ref via `_to_repo_relative` rather than trusting the literal string —
    mirroring the principle `_dispatch_backlogged` establishes (a ref must be
    derived from a file that actually exists, not predicted or typed in
    advance), one step lighter because the artifact was already created by a
    prior write this op does not own.

    Raises MutateAbort (no write) when `disposition_ref` is missing/empty, or
    when it does not resolve to an existing file — a caller-supplied path
    that never landed on disk must abort the whole call, exactly as
    `_dispatch_backlogged` aborts before its disposition write on any harvest
    failure.
    """
    if not disposition_ref or not str(disposition_ref).strip():
        raise MutateAbort(
            f"resolve: disposition 'spun_off' for task {task_id!r} requires "
            "disposition_ref naming the spinoff artifact /spinoff already "
            "created (--disposition-ref <path>) — resolve does not create "
            "the spinoff itself, only verifies and records where it landed. "
            "No disposition was written."
        )

    candidate = Path(disposition_ref)
    resolved = candidate.resolve() if candidate.is_absolute() else (worktree / candidate).resolve()
    if not resolved.is_file():
        raise MutateAbort(
            f"resolve: task {task_id!r} disposition_ref {disposition_ref!r} does not "
            "point to a file that exists on disk — /spinoff must create the "
            "artifact before this row can be resolved to 'spun_off'. No "
            "disposition was written."
        )
    return _to_repo_relative(str(resolved), worktree)


def _dispatch_backlogged(
    row: dict,
    task_id: str,
    plan_text: str,
    worktree: Path,
    caller_ref: Optional[str] = None,
) -> str:
    """Route a backlogged row under `worktree`'s repo and return its ref.

    The harvest module is pinned to `worktree` for the call (a warm engine's
    cwd is the daemon's, not the plan's). A caller-supplied single
    repo-relative `caller_ref` naming an existing file under `worktree` is
    returned verbatim; anything else is replaced by the located entry's
    repo-relative path.
    """
    harvest = _load_harvest_module()
    scope = getattr(harvest, "scoped_repo_root", None)
    with scope(worktree) if scope else contextlib.nullcontext():
        found_ref = _dispatch_backlogged_in_scope(harvest, row, task_id, plan_text, worktree)
    kept = caller_ref.strip() if isinstance(caller_ref, str) else ""
    if kept and _is_single_repo_relative_path(kept) and (worktree / kept).is_file():
        return kept
    return found_ref


def _dispatch_backlogged_in_scope(
    harvest: ModuleType, row: dict, task_id: str, plan_text: str, worktree: Path
) -> str:
    plan_id = harvest._parse_plan_id(plan_text)
    if not plan_id:
        raise MutateAbort(
            "resolve: plan frontmatter has no 'plan_id' field — cannot form "
            "the (plan_id, row id) idempotency key coordinator-harvest-"
            "deferrals requires for backlogged delegation. Add "
            "'plan_id: \"...\"' to the plan's frontmatter and retry."
        )

    key = harvest._harvest_key(plan_id, task_id)
    search_dirs = harvest._candidate_search_dirs(row)

    if not harvest._already_harvested(key, search_dirs):
        change_kind = row.get("change_kind")
        if change_kind in harvest._LESSON_PROMOTE_CHANGE_KINDS:
            ok = harvest._run_lesson_promote(row, key, dry_run=False)
        elif change_kind in harvest._QUEUE_ELIGIBLE_CHANGE_KINDS:
            ok = harvest._run_queue_append(row, key, dry_run=False)
        else:
            raise MutateAbort(
                f"resolve: task {task_id!r} has unroutable change_kind "
                f"{change_kind!r} — coordinator-harvest-deferrals has no "
                "queue/lesson route for it, so backlogged delegation cannot "
                "proceed. No disposition was written."
            )
        if not ok:
            raise MutateAbort(
                f"resolve: coordinator-harvest-deferrals row-routing failed "
                f"for task {task_id!r} (change_kind={change_kind!r}) — see "
                "stderr from the underlying coordinator-queue-append/"
                "coordinator-lesson-promote call. No disposition was written."
            )

    found = _find_evidence_file(key, search_dirs)
    if not found:
        raise MutateAbort(
            f"resolve: task {task_id!r} routed successfully (or was already "
            f"harvested) under key {key!r}, but the written entry could not "
            "be located afterward for disposition_ref — check "
            "coordinator-harvest-deferrals' search-dir resolution. No "
            "disposition was written."
        )
    return _to_repo_relative(found, worktree)


def _plan_tasks_row_rank(row: dict) -> int:
    """D5 sort key for one task-spine row: its grouping's rank. Computed off the same
    tables `check_plan_tasks_ordering` reads, so the reposition and the lint can never
    disagree about what "correct order" means."""
    disposition = _plan_tasks_row_disposition(row)
    grouping = _PLAN_TASKS_GROUPING_BY_DISPOSITION.get(disposition, "do")
    return _PLAN_TASKS_GROUPING_ORDER.index(grouping)


def _reposition_rows_for_d5(rows: list) -> list:
    """Stable-sort `rows` into D5's required grouping order.

    A disposition change is exactly what determines which grouping a row
    belongs to — so once `resolve` has written a batch's new
    `disposition` fields onto `rows`, the row's POSITION must move to
    match in the same write; leaving position untouched and only checking
    it left some single-row transitions unsatisfiable in EITHER direction
    (see `_resolve`'s module-docstring section and the queue entry
    `state/bug-backlog/2026-08-06-plan-tasks-mutate-d5-ordering-deadlocks-
    c223a7208a5a.yaml` for the exact deadlock this fixes).

    Uses Python's `sorted()` — guaranteed STABLE — specifically so this
    stays narrow: rows that already share a rank (same grouping;
    and no sub-order) keep their existing relative order, untouched. A row not
    named in this batch keeps its existing disposition, hence its
    existing rank, so its position relative to every OTHER untouched row
    is unchanged no matter how the spine was ordered before this call —
    only rows whose rank this batch itself just changed can move. This
    holds regardless of whether the incoming spine already satisfied D5:
    unlike the retired pre-write check, this sort does not require the
    spine to already be valid — it MAKES it valid, which is what lets
    `resolve` no longer refuse a call just because some other, unrelated
    part of the spine was already out of order.

    LOG SIGNAL (Review: code-reviewer P3, EM-dispositioned as fix — the
    retired pre-write check used to refuse loudly on a spine whose order
    was ALREADY invalid for reasons unrelated to this call (hand-edit,
    merge-mangling, corruption); this sort now normalises that silently,
    with nothing recording that a repair happened at all. Repair is still
    the right behaviour — the retired check is what deadlocked ordinary
    forward progress — but a fired log line restores the signal without
    reintroducing the refusal: an `_LOG.info` line fires ONLY when the
    sort actually changes row order (i.e. an id at some position in the
    input differs from the id at that position in the output — the
    overwhelmingly common no-op case, where the batch's own rows already
    sat in D5 order, logs nothing), naming the id(s) whose position moved.
    A fired line means the spine arrived at this call ALREADY out of
    order for reasons this call's own disposition writes do not explain —
    worth investigating, not routine.
    """
    repositioned = sorted(rows, key=_plan_tasks_row_rank)
    moved_ids = [
        before.get("id")
        for before, after in zip(rows, repositioned)
        if before is not after
    ]
    if moved_ids:
        _LOG.info(
            "plan.tasks.mutate resolve: D5 repositioning changed row order — "
            "spine arrived already out of order; moved id(s): %r",
            moved_ids,
        )
    return repositioned


_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_MEMO_OUTBOX = ".coordinator-local/memo-outbox"


def _writes_match(changed: str, write: str) -> bool:
    write = write.strip().replace("\\", "/").rstrip("/")
    if not write:
        return False
    # Literal first: a Next.js `[param]` path is a literal write, not an fnmatch character class.
    if changed == write or changed.startswith(write + "/"):
        return True
    if any(ch in write for ch in "*?["):
        return fnmatch.fnmatchcase(changed, write)
    # memo.send moves an outbox draft into sent/, so the commit that delivers a memo-send
    # row touches the receipt, never the draft path the row declares.
    head, _, name = write.rpartition("/")
    return head.endswith(_MEMO_OUTBOX) and changed == f"{head}/sent/{name}"


def _coded_sha_refusal(resolutions: list, rows_by_id: dict, worktree: Path) -> Optional[str]:
    """Refusal text when a `coded` resolution cites a sha touching none of the
    row's declared `writes`, else None. Rows with no `writes` are exempt.
    ONE `git show` spawn covers every distinct sha in the batch; git failing
    (unknown sha, no repo) skips the check rather than blocking the resolve."""
    checks = []
    for r in resolutions:
        sha = str(r.get("disposition_ref") or "").strip()
        writes = rows_by_id[r["id"]].get("writes")
        if r["disposition"] != "coded" or not _HEX_SHA_RE.match(sha):
            continue
        if not isinstance(writes, list) or not any(isinstance(w, str) and w.strip() for w in writes):
            continue
        checks.append((r["id"], sha.lower(), [w for w in writes if isinstance(w, str)]))
    if not checks:
        return None
    from coordinator_core.git.run import run_git

    distinct = sorted({sha for _, sha, _ in checks})
    shown = run_git(
        ["show", "--no-renames", "-m", "--first-parent", "--name-only", "--format=\x02%H", *distinct, "--"],
        cwd=str(worktree),
    )
    if shown.timed_out or shown.returncode != 0:
        return None
    files_by_full: dict = {}
    for block in shown.stdout.split("\x02")[1:]:
        full, _, names = block.partition("\n")
        files_by_full.setdefault(full.strip().lower(), set()).update(
            n.strip() for n in names.splitlines() if n.strip()
        )
    for task_id, sha, writes in checks:
        changed: set = set()
        for full, names in files_by_full.items():
            if full.startswith(sha):
                changed |= names
        if not any(_writes_match(c, w) for c in changed for w in writes):
            first = next(w for w in writes if w.strip())
            return f"resolve: row {task_id}: {sha[:12]} touches none of its writes ({first}...)"
    return None


def _memo_receipt_refusal(resolutions: list, rows_by_id: dict, worktree: Path) -> dict:
    """`{row id: receipt path}` for every delivered_elsewhere resolution of a memo-send row,
    each verified: delivered_via memo, a sent-receipt ref, the row's declared slug, and the
    receipt present on disk under the worktree (no git spawn; the receipt may be untracked or
    gitignored in a consumer repo). Raises MutateAbort naming `memo_close_route` otherwise."""
    from coordinator_core.ops.dispatch_emit.spine_read import (
        _is_memo_send_row,
        memo_close_route,
        memo_receipt_slug,
        memo_row_slug,
    )
    from coordinator_core.ops.dispatch_emit.memo_rows import is_http_url_ref, memo_receiver_unregistered

    checked: dict = {}
    for r in resolutions:
        row = rows_by_id[r["id"]]
        if r["disposition"] != _DELIVERED_ELSEWHERE or not _is_memo_send_row(row):
            continue
        tid = r["id"]
        ref = str(r.get("disposition_ref") or "").strip().replace("\\", "/")
        declared = memo_row_slug(row)
        route = memo_close_route(tid, declared)
        slug = memo_receipt_slug(ref)
        if r.get("delivered_via") != "memo" or slug is None:
            unregistered = memo_receiver_unregistered(row.get("memo_to"))
            if unregistered and r.get("delivered_via") == "other" and is_http_url_ref(ref):
                continue
            hint = (
                "; receiver is unregistered: close with delivered_via other and an http(s) URL disposition_ref"
                if unregistered
                else ""
            )
            raise MutateAbort(
                f"resolve: row {tid}: a memo-send row closes on a sent receipt with delivered_via memo; {route}{hint}"
            )
        if declared is not None and declared != slug:
            raise MutateAbort(f"resolve: row {tid}: receipt names {slug!r}, row declares {declared!r}; {route}")
        checked[tid] = ref
    for tid, ref in checked.items():
        if not (worktree / ref).is_file():
            raise MutateAbort(
                f"resolve: row {tid}: receipt {ref} is not on disk under the worktree; "
                f"{memo_close_route(tid, memo_receipt_slug(ref))}"
            )
    return checked


def _gate_blocks_execution(g: object) -> bool:
    """Mirror of `spine_read._has_uncleared_execution_gate`'s per-entry test: a non-mapping
    entry always blocks; a mapping blocks unless `cleared: true` or `blocks: ac-closure`."""
    if not isinstance(g, dict):
        return True
    return g.get("cleared") is not True and g.get("blocks") in (None, "execution")


def _frontmatter_row_gate_hits(old_text: str) -> tuple:
    """`(split, fm_lines, hits)`: the plan's frontmatter `external_gate` items bound to a row
    (`row: <id>`), each hit `(row_id, start, end, indent, item)`."""
    from coordinator_core.frontmatter.primitives import split_frontmatter

    split = split_frontmatter(old_text)
    fm_lines: list = split.fm_text.splitlines(keepends=True) if split else []
    located = _frontmatter_gate_items(fm_lines) if split else None
    hits: list = []
    for start, end in (located[0] if located else ()):
        block = "".join(ln[located[1]:] for ln in fm_lines[start:end])
        try:
            item = yaml.safe_load(block)
        except yaml.YAMLError:
            continue
        if isinstance(item, list) and item and isinstance(item[0], dict) and isinstance(item[0].get("row"), str):
            hits.append((item[0]["row"], start, end, located[1], item[0]))
    return split, fm_lines, hits


def _clear_own_gates(row: dict, evidence: str) -> None:
    """Mark the row's own uncleared execution-blocking `external_gate` entries cleared,
    naming `evidence`. A string-form entry is rewritten as a cleared mapping."""
    gates = row.get("external_gate")
    if not isinstance(gates, list):
        return
    for i, g in enumerate(gates):
        if not _gate_blocks_execution(g):
            continue
        if not isinstance(g, dict):
            g = gates[i] = {"owner_repo": "unspecified", "condition": str(g)}
        g["cleared"] = True
        g["closure_evidence"] = evidence


def _clear_own_gates_for_coded_ref(
    row: dict, ref: Optional[str], worktree: Path, fm_open_rows: frozenset = frozenset()
) -> Optional[str]:
    """Clear the row's own uncleared execution-blocking `external_gate` entries, naming `ref`
    as closure evidence, when `ref` is a commit reachable from HEAD (the proof close-out
    demands). A string-form entry is rewritten as a cleared mapping (a string cannot carry
    `cleared`). Returns the verified sha when the row's id is in `fm_open_rows` (it owns an open
    frontmatter gate, cleared by `_clear_frontmatter_gates`), else None. An unverifiable ref
    leaves every gate open."""
    gates = row.get("external_gate")
    open_idx = (
        [i for i, g in enumerate(gates) if _gate_blocks_execution(g)] if isinstance(gates, list) else []
    )
    if not open_idx and row.get("id") not in fm_open_rows:
        return None
    from coordinator_core.execute_plan_assemble.close_out_and_stamp import _verify_disposition_ref

    sha, _ = _verify_disposition_ref(worktree, ref)
    if sha is None:
        return None
    _clear_own_gates(row, f"row resolved coded with verified ref {sha}")
    return sha


def _clear_frontmatter_gates(old_text: str, evidence_by_row: dict) -> str:
    """`old_text` with every execution-blocking frontmatter `external_gate` item bound to a row
    in `evidence_by_row` marked cleared with that row's evidence string; plan-wide items and
    other rows' items are untouched."""
    from coordinator_core.frontmatter.primitives import rebuild

    split, fm_lines, hits = _frontmatter_row_gate_hits(old_text)
    targets = [h for h in hits if h[0] in evidence_by_row and _gate_blocks_execution(h[4])]
    if not targets:
        return old_text
    for row_id, start, end, indent, item in reversed(targets):
        item["cleared"] = True
        item["closure_evidence"] = evidence_by_row[row_id]
        dumped = yaml.safe_dump([item], sort_keys=False, allow_unicode=True, width=10_000).splitlines(keepends=True)
        fm_lines[start:end] = [" " * indent + ln for ln in dumped]
    return rebuild(split, "".join(fm_lines))


def _uses_crlf(path: Path) -> bool:
    """True when every line break in the file is CRLF (a mixed file is not)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    crlf = raw.count(b"\r\n")
    return crlf > 0 and crlf == raw.count(b"\n")


def _split_row_chunks(body: str) -> tuple:
    """`(preamble, [chunk, ...])`: the fenced body cut at each top-level `- ` row start."""
    lines = body.splitlines(keepends=True)
    starts = [i for i, ln in enumerate(lines) if ln.startswith("- ") or ln.rstrip("\r\n") == "-"]
    if not starts:
        return body, []
    preamble = "".join(lines[: starts[0]])
    bounds = starts + [len(lines)]
    return preamble, ["".join(lines[a:b]) for a, b in zip(bounds, bounds[1:])]


_ROW_KEY_RE = re.compile(r"^(- |  )([A-Za-z_][\w-]*):(?=\s|$)")


def _patch_row_chunk(chunk: str, orig: dict, row: dict, force: frozenset = frozenset()) -> Optional[str]:
    """chunk with only the top-level keys whose values changed re-serialized, or None when the
    chunk's keys do not map onto orig or the patched text does not load back as row.

    A key's block runs to the next row-level key or row-level comment, so a comment between
    keys survives; a comment nested inside a changed key's value does not.
    """
    # The fence's last row may end without a newline; an appended key must not join its last line,
    # and a block scalar there changes chomping once a newline follows it, so it is re-rendered.
    if not chunk.endswith("\n") and not force:
        tail = [m.group(2) for ln in chunk.splitlines() if (m := _ROW_KEY_RE.match(ln))]
        if tail:
            return _patch_row_chunk(chunk, orig, row, frozenset(tail[-1:]))
    lines =(chunk if chunk.endswith("\n") else chunk + "\n").splitlines(keepends=True)
    starts = [(i, m.group(1), m.group(2)) for i, ln in enumerate(lines) if (m := _ROW_KEY_RE.match(ln))]
    if [k for _, _, k in starts] != list(orig):
        return None
    stops = [i for i, ln in enumerate(lines) if _ROW_KEY_RE.match(ln) or ln.startswith("  #")]
    span = {}
    for i, prefix, key in starts:
        end = next((j for j in stops if j > i), len(lines))
        span[key] = (i, end, prefix)

    def render(key: str, prefix: str) -> str:
        text = _dump_rows([{key: row[key]}])
        return prefix + text[2:]

    out: list = []
    pos = 0
    last_key = None
    for i, prefix, key in starts:
        _, end, _ = span[key]
        out.extend(lines[pos:i])
        if key not in row:
            pass
        elif row[key] == orig[key] and key not in force:
            out.extend(lines[i:end])
        else:
            out.append(render(key, prefix))
        pos = end
        last_key = key
        for added in _keys_added_after(key, orig, row):
            out.append(render(added, "  "))
    out.extend(lines[pos:])
    patched = "".join(out)
    if last_key is None or not patched.startswith("- "):
        return None
    try:
        return patched if _load_spine_yaml(patched) == [row] else None
    except yaml.YAMLError:
        return None


def _keys_added_after(key: str, orig: dict, row: dict) -> list:
    """Keys new in row that follow key in row's order, up to the next key orig already had."""
    keys = list(row)
    if key not in row:
        return []
    out = []
    for k in keys[keys.index(key) + 1:]:
        if k in orig:
            break
        out.append(k)
    return out


def _chunk_parses_to(chunk: str, orig: dict) -> bool:
    # A row whose alias points at an anchor in another row cannot be parsed
    # alone; it is not independently re-serializable, so the caller must take
    # the whole-body fallback rather than crash.
    try:
        return _load_spine_yaml(chunk) == [orig]
    except yaml.YAMLError:
        return False


def _patch_body(body: str, original_rows: list, rows: list) -> str:
    """The spine body with only the rows that changed re-serialized; every
    untouched row keeps its on-disk bytes. Falls back to a whole-body dump
    when the body's chunks do not map one-to-one onto the parsed rows."""
    preamble, chunks = _split_row_chunks(body)
    ids = [r.get("id") if isinstance(r, dict) else None for r in original_rows]
    if (
        len(chunks) != len(original_rows)
        or None in ids
        or len(set(ids)) != len(ids)
        or any(not _chunk_parses_to(chunk, orig) for chunk, orig in zip(chunks, original_rows))
    ):
        return _dump_rows(rows)
    by_id = dict(zip(ids, zip(original_rows, chunks)))
    out = [preamble]
    for row in rows:
        kept = by_id.get(row.get("id")) if isinstance(row, dict) else None
        if kept and kept[0] == row:
            text = kept[1]
        else:
            text = (kept and _patch_row_chunk(kept[1], kept[0], row)) or _dump_rows([row])
        out.append(text if text.endswith("\n") else text + "\n")
    patched = "".join(out)
    return patched[:-1] if not body.endswith("\n") and patched.endswith("\n") else patched


_MARK_CODED_SHAPE = (
    "to mark a row coded: {verb: 'resolve', plan_path: <docs/plans/...md>, "
    "id: <row id>, disposition: 'coded', disposition_ref: <7-40 char commit SHA>} "
    "(disposition_detail optional; a batch passes resolves: [{id, disposition, "
    "disposition_ref}, ...]). `stamp` cannot set disposition fields"
)


_MARK_DELIVERED_ELSEWHERE_SHAPE = (
    "to mark a row delivered_elsewhere: {verb: 'resolve', plan_path: <docs/plans/...md>, "
    "id: <row id>, disposition: 'delivered_elsewhere', disposition_ref: <where it landed>, "
    "disposition_detail: <prose: what landed there and why that closes this row>, "
    "delivered_via: 'direct-message'|'memo'|'other'} -- disposition_ref, disposition_detail "
    "and delivered_via are all required (a batch passes them per entry in resolves: [...])"
)


def _resolve_shape_hint(resolutions: list) -> str:
    """The required-fields example for the dispositions the call names: the
    delivered_elsewhere shape when any entry asks for it, else the coded one; both
    when the batch mixes them."""
    wants_de = isinstance(resolutions, list) and any(
        isinstance(r, dict) and r.get("disposition") == _DELIVERED_ELSEWHERE
        for r in resolutions
    )
    if not wants_de:
        return _MARK_CODED_SHAPE
    wants_other = any(
        isinstance(r, dict) and r.get("disposition") != _DELIVERED_ELSEWHERE
        for r in resolutions
    )
    if wants_other:
        return _MARK_DELIVERED_ELSEWHERE_SHAPE + "; " + _MARK_CODED_SHAPE
    return _MARK_DELIVERED_ELSEWHERE_SHAPE


def _resolve_missing_fields(resolutions: list) -> list:
    """Every required-field defect across the resolve batch, one string per row/field
    group, so a caller repairs the call in a single round trip. Pure: reads no plan.

    The first defect list also names the full shape for the dispositions asked
    (`_resolve_shape_hint`), so a caller one field short never has to discover the
    rest one error at a time."""
    problems = _resolve_field_defects(resolutions)
    if problems:
        problems.append(_resolve_shape_hint(resolutions))
    return problems


def _resolve_field_defects(resolutions: list) -> list:
    problems: list = []
    if not isinstance(resolutions, list) or not resolutions:
        return ["'id'/'disposition' (or a non-empty 'resolves' batch) is required"]
    for i, r in enumerate(resolutions):
        if not isinstance(r, dict):
            problems.append(f"entry {i}: must be a dict")
            continue
        tid = r.get("id")
        label = f"row {tid}" if tid else f"entry {i}"
        if not tid:
            problems.append(f"{label}: 'id' is required")
        if not r.get("disposition"):
            problems.append(f"{label}: 'disposition' is required")
            continue
        if r["disposition"] != _DELIVERED_ELSEWHERE:
            continue
        missing = [
            f
            for f in ("disposition_ref", "disposition_detail")
            if not str(r.get(f) or "").strip()
        ]
        if missing:
            problems.append(
                f"{label}: delivered_elsewhere requires a non-blank {', '.join(missing)}"
            )
        if r.get("delivered_via") not in _DELIVERED_VIA:
            problems.append(
                f"{label}: delivered_via must be one of {sorted(_DELIVERED_VIA)}"
            )
    return problems


def _ship_batons_after_landing(worktree: Path, plan: Path, written_paths: list[str]) -> dict:
    """Ship the just-landed plan's batons; never raises, a failure is ``{"status": "failed", ...}``."""
    try:
        from coordinator_core.ops.plan_landing_batons import (
            landing_sha,
            ship_landed_plan_batons,
        )

        root = Path(worktree)
        rel = Path(plan).resolve().relative_to(root.resolve()).as_posix()
        sha = landing_sha(root, Path(plan).read_text(encoding="utf-8"))
        return ship_landed_plan_batons(root, rel, sha or "", written_paths=written_paths)
    except Exception as exc:  # noqa: BLE001 — a derived side effect must never fail resolve
        _LOG.warning("plan.tasks.mutate resolve: baton ship failed for %s: %s", plan, exc)
        return {"status": "failed", "detail": str(exc), "batons": []}


def _resolve(
    plan_path: str,
    resolutions: list,
    worktree: Path,
    repo_root: Path,
) -> dict:
    """Apply the resolve verb: write N rows' disposition + ref + detail
    atomically under ONE locked_rmw call (C13, 2026-07-30 batch-resolve).

    `resolutions` is a non-empty list of `{"id": ..., "disposition": ...,
    "disposition_ref": ..., "disposition_detail": ...}` dicts — see
    `_handler` for how a single-row `id`/`disposition` call and a
    multi-row `resolves` call both normalize to this shape before reaching
    here. A batch of one behaves identically to the pre-batch verb (same
    checks, same error text, same message shape for len==1).

    Refuses (MutateAbort, no write, WHOLE BATCH aborts) when ANY row in the
    batch names a CLOSED disposition (spun_off / backlogged / wont_do)
    whose authorization signal does not clear — mirrors
    handoff_carry_gate's refuse-on-ungated-state pattern (D4). `coded` is
    not closed and needs no authorization (D3). On a GOVERNED plan, every
    grouping touched by the batch is checked once, against a prospective
    membership computed with the ENTIRE batch applied — not per row (see
    the module docstring's resolve-verb section for why per-row checking
    against a set-granularity approval is exactly the defect this exists
    to fix). On a LEGACY plan each row's own `pm_approved` field is
    checked independently (legacy plans have no groupings to batch over).

    Also refuses (MutateAbort, no write) when any `spun_off`/`backlogged`
    row in the batch lacks a non-empty `disposition_detail` — D4's "the
    verbatim PM reasoning ... goes in disposition_detail" requires real
    prose, not a synthesised placeholder that would only restate
    `disposition_ref` (Defect 2 fix). `wont_do` needs no separate check
    here — it has no `disposition_ref` to pair a detail with, and the
    vendored schema already hard-requires its detail at write time. Every
    refusal is worded as an offer naming the concrete next step, not a
    bare denial (D4) — this is the EM-facing surface that makes the PM
    gate legible at the moment of the cut.

    Every gate above runs for the WHOLE batch before any row is mutated or
    any backlogged/spun_off dispatch side effect fires — see the module
    docstring's "ATOMICITY" paragraph.
    """
    try:
        path = _resolve_path(plan_path, worktree)
    except _PathNotContained as exc:
        return _err(f"resolve: {exc}")

    if not isinstance(resolutions, list) or not resolutions:
        return _err("resolve: 'id'/'disposition' (or a non-empty 'resolves' batch) is required")

    problems = _resolve_missing_fields(resolutions)
    if problems:
        return _err("resolve: " + "; ".join(problems))

    seen_ids: set = set()
    for r in resolutions:
        rid = r["id"]
        if rid in seen_ids:
            return _err(f"resolve: duplicate task id in batch: {rid!r}")
        seen_ids.add(rid)

    _state: dict = {"applied": False, "message": "", "all_resolved": False, "warnings": []}

    def mutate(old_text: str) -> str:
        result = locate_fenced_block(old_text)

        if result.status is LocateStatus.MALFORMED:
            raise MutateAbort(
                "resolve: task spine is malformed (multiple 'yaml plan-tasks' fences, "
                "or a fence not directly under the '## Tasks' heading)"
            )
        if result.status is LocateStatus.ABSENT:
            raise MutateAbort("resolve: task spine is absent — nothing to resolve")

        # RETIRED 2026-08-06 (D5 ordering-deadlock fix, queue
        # state/bug-backlog/2026-08-06-plan-tasks-mutate-d5-ordering-
        # deadlocks-c223a7208a5a.yaml) — a PRE-write refusal used to live
        # here: "refuse before writing a new disposition onto a spine whose
        # EXISTING row order already violates D5", checked against
        # `old_text` as a precondition on the spine's on-disk state.
        #
        # That precondition is what made the deadlock this fix exists for:
        # a spine reaches "earlier rows coded, one open row trailing them"
        # by ordinary forward progress (code C1, then C2, ... leaving the
        # last row open) — but the do-suborder rule (open must sort above
        # coded) calls that same, ordinary spine ALREADY invalid, so this
        # precondition refused every subsequent resolve call on it
        # regardless of what the call was trying to do. There was no
        # un-resolve verb and no reorder verb, so no edit could satisfy the
        # precondition before making the write it was meant to gate.
        #
        # It is also no longer NEEDED: `_reposition_rows_for_d5` below now
        # runs a full stable sort of the batch's post-mutation `rows` by
        # the identical rank tuple this precondition checked, on every
        # resolve call — so the write this precondition used to guard
        # against ("compounding an already-invalid ordering") cannot
        # happen anymore; the write always ends in a D5-valid order
        # regardless of what order the spine started in. Removing this
        # precondition does not relax D5's invariant on the RESULTING
        # spine — that invariant is still enforced (the post-mutation
        # check below), just no longer ALSO demanded of the spine as it
        # stood before this call, which is the half of the old contract
        # that was unsatisfiable.
        rows = _parse_rows_or_abort(result.body, "resolve")
        original_rows = copy.deepcopy(rows)

        rows_by_id = {row.get("id"): row for row in rows if isinstance(row, dict)}

        for r in resolutions:
            if rows_by_id.get(r["id"]) is None:
                raise MutateAbort(f"resolve: task id not found: {r['id']!r}")

        sha_refusal = _coded_sha_refusal(resolutions, rows_by_id, worktree)
        if sha_refusal is not None:
            raise MutateAbort(sha_refusal)

        for r in resolutions:
            deferred = rows_by_id[r["id"]].get("deferred_until")
            if deferred not in (None, ""):
                raise MutateAbort(
                    f"resolve: row {r['id']} is deferred (deferred_until: {deferred}); "
                    f"lift it: plan.tasks.mutate stamp "
                    f'{{"updates":[{{"id":"{r["id"]}","deferred_until":null}}]}}'
                )

        # Authorization gate: a CLOSED disposition is a scope decision and
        # needs the PM's recorded assent. resolve never grants that itself —
        # it only checks — and refuses without offering any way to satisfy
        # the check from inside the session (see the retired
        # `_PM_APPROVAL_OFFER` banner above for why).
        #
        # Which signal carries the assent depends on the plan:
        #   - GOVERNED (frontmatter carries the `grouping_approvals` key at
        plan_fm = parse_frontmatter(old_text).get("frontmatter")
        governed = is_governed_plan(plan_fm) if isinstance(plan_fm, dict) else False
        plan_created = plan_fm.get("created") if isinstance(plan_fm, dict) else None

        new_disposition_by_id = {r["id"]: r["disposition"] for r in resolutions}

        def _prospective_rows() -> list:
            return [
                {**row, "disposition": new_disposition_by_id[row["id"]]}
                if isinstance(row, dict) and row.get("id") in new_disposition_by_id
                else row
                for row in rows
                if isinstance(row, dict)
            ]

        # GOVERNED reads `_PLAN_TASKS_GOVERNED_PM_APPROVAL_GATED_DISPOSITIONS`
        # `_PLAN_TASKS_PM_APPROVAL_GATED_DISPOSITIONS` ({backlogged,
        # governed `spun_off` close therefore SUCCEEDED here and the record
        # `_PLAN_TASKS_GROUPING_BY_DISPOSITION` (schema_validate.py), which
        _gated_dispositions = (
            _PLAN_TASKS_GOVERNED_PM_APPROVAL_GATED_DISPOSITIONS
            if governed
            else _PLAN_TASKS_PM_APPROVAL_GATED_DISPOSITIONS
        )
        closed_by_grouping: dict = {}
        for r in resolutions:
            disposition = r["disposition"]
            if disposition in _gated_dispositions:
                grouping = _PLAN_TASKS_GROUPING_BY_DISPOSITION[disposition]
                closed_by_grouping.setdefault(grouping, []).append((r["id"], disposition))

        for grouping, entries in closed_by_grouping.items():
            ids = [tid for tid, _ in entries]
            if governed:
                blocks = plan_fm.get("grouping_approvals")
                block = blocks.get(grouping) if isinstance(blocks, dict) else None

                if not isinstance(block, dict) or block.get("status") != "approved":
                    status = _grouping_block_status(block)
                    raise MutateAbort(
                        f"resolve: closing task(s) {ids!r} puts them in the {grouping!r} "
                        f"grouping, which reads status {status!r}. {_GROUPING_APPROVAL_HINT}"
                    )

                fresh = compute_grouping_digest(_prospective_rows(), grouping)
                if block.get("digest") != fresh:
                    raise MutateAbort(
                        f"resolve: the {grouping!r} grouping is approved, but over a "
                        f"different cut-set than this write would produce (approved "
                        f"{block.get('digest')!r}, this write {fresh!r}). Closing "
                        f"{ids!r} is not covered by that approval. {_GROUPING_APPROVAL_HINT}"
                    )

            else:
                for tid, disposition in entries:
                    row = rows_by_id[tid]
                    if row.get("pm_approved") is not True:
                        raise MutateAbort(
                            f"resolve: disposition {disposition!r} for task {tid!r} is a scope "
                            f"decision and needs the PM's ratification (D3/D4). "
                            f"{_LEGACY_PM_APPROVAL_HINT}"
                        )

        # Defect 2 fix (see _PLAN_TASKS_DETAIL_REQUIRED_DISPOSITIONS docstring
        for r in resolutions:
            disposition = r["disposition"]
            task_id = r["id"]
            disposition_detail = r.get("disposition_detail")
            if disposition in _PLAN_TASKS_DETAIL_REQUIRED_DISPOSITIONS and (
                not disposition_detail or not str(disposition_detail).strip()
            ):
                offer = _DISPOSITION_DETAIL_OFFER.format(task_id=task_id, disposition=disposition)
                raise MutateAbort(
                    f"resolve: disposition {disposition!r} for task {task_id!r} requires "
                    f"disposition_detail naming the PM's reasoning (D2/D4) — {offer}. "
                    "Refusing rather than recording a closed disposition with no rationale."
                )

        # case_against gate (leg 1, see _PLAN_TASKS_CASE_AGAINST_REQUIRED_
        # DISPOSITIONS docstring above): backlogged/wont_do also require an
        for r in resolutions:
            disposition = r["disposition"]
            task_id = r["id"]
            case_against = r.get("case_against")
            if disposition in _PLAN_TASKS_CASE_AGAINST_REQUIRED_DISPOSITIONS and (
                not case_against or not str(case_against).strip()
            ):
                offer = _CASE_AGAINST_OFFER.format(task_id=task_id, disposition=disposition)
                raise MutateAbort(
                    f"resolve: disposition {disposition!r} for task {task_id!r} requires "
                    f"case_against naming the strongest honest case for doing the work "
                    f"now, plus the EM's recommendation, confidence, and what would "
                    f"change it — not merely that the work is being cut — {offer}. "
                    "Refusing rather than recording a scope-cut with only the case for "
                    "cutting on the row."
                )

        memo_receipts = _memo_receipt_refusal(resolutions, rows_by_id, worktree)

        for r in resolutions:
            if r["disposition"] == _VOIDED and not str(r.get("reason") or "").strip():
                raise MutateAbort(
                    f"resolve: disposition 'voided' for task {r['id']!r} requires a "
                    "non-empty reason naming why the deliverable is no longer needed "
                    f"(--verb resolve --id {r['id']} --disposition voided --reason \"<why>\"). "
                    "Refusing rather than closing a row with no recorded cause."
                )

        for r in resolutions:
            rows_by_id[r["id"]]["disposition"] = r["disposition"]
            case_against = r.get("case_against")
            if case_against is not None:
                rows_by_id[r["id"]]["case_against"] = case_against

        rows = _reposition_rows_for_d5(rows)

        # spine as ACTUALLY mutated+repositioned above, before any
        # exists to prevent). Retained as a DEFENSIVE invariant assertion,
        mutated_text = _splice_body(old_text, result.span, _patch_body(result.body, original_rows, rows))
        mutated_ordering_error = check_plan_tasks_ordering(mutated_text)
        if mutated_ordering_error is not None:
            raise MutateAbort(
                "resolve: refusing to apply this batch — the resulting spine would "
                f"violate D5 ({format_validation_errors([mutated_ordering_error])}) "
                "even after automatic repositioning. This should be unreachable — "
                "please report it as a bug in plan_tasks_mutate.py's "
                "_reposition_rows_for_d5. No disposition was written."
            )

        resolved_ids: list = []
        evidence_by_row: dict = {}
        fm_open_rows = frozenset(
            h[0] for h in _frontmatter_row_gate_hits(old_text)[2] if _gate_blocks_execution(h[4])
        )
        delivered_warnings: list = []
        for r in resolutions:
            task_id = r["id"]
            disposition = r["disposition"]
            disposition_ref = r.get("disposition_ref")
            disposition_detail = r.get("disposition_detail")
            if disposition == _VOIDED:
                disposition_detail = _voided_detail(r)
            row = rows_by_id[task_id]

            # `_dispatch_spun_off` VERIFIES the caller-supplied
            effective_ref = disposition_ref
            if disposition == "backlogged":
                effective_ref = _dispatch_backlogged(
                    row, task_id, old_text, worktree, disposition_ref
                )
            elif disposition == "spun_off":
                effective_ref = _dispatch_spun_off(task_id, disposition_ref, worktree)

            if effective_ref is not None:
                row["disposition_ref"] = effective_ref
            if disposition_detail is not None:
                row["disposition_detail"] = disposition_detail
            if disposition == "coded":
                fm_sha = _clear_own_gates_for_coded_ref(row, effective_ref, worktree, fm_open_rows)
                if fm_sha is not None:
                    evidence_by_row[task_id] = f"row resolved coded with verified ref {fm_sha}"
            if disposition == _DELIVERED_ELSEWHERE:
                row["delivered_via"] = r["delivered_via"]
                if task_id in memo_receipts:
                    evidence = f"memo sent: {memo_receipts[task_id]} on disk"
                    _clear_own_gates(row, evidence)
                    evidence_by_row[task_id] = evidence
                    delivered_warnings.append(f"memo receipt verified: {evidence}")
                else:
                    delivered_warnings.append(
                        f"completion asserted, not commit-proven: {disposition_ref} via {r['delivered_via']}"
                    )
            resolved_ids.append(task_id)

        try:
            untouched_invalid = _validate_all(
                rows, governed=governed, touched_ids=set(resolved_ids), plan_created=plan_created,
            )
        except MutateAbort as exc:
            raise MutateAbort(f"resolve: {exc.args[0] if exc.args else exc}") from exc
        _state["warnings"] = delivered_warnings + _untouched_invalid_warnings(untouched_invalid)

        body_yaml = _patch_body(result.body, original_rows, rows)
        new_text = _clear_frontmatter_gates(_splice_body(old_text, result.span, body_yaml), evidence_by_row)

        _state["all_resolved"] = all(
            _plan_tasks_row_disposition(row) != "open"
            for row in rows
            if isinstance(row, dict)
        )

        if governed and any(r["disposition"] == "spun_off" for r in resolutions):
            from coordinator_core.ops.plan_narrow_criterion import narrow_call_hint

            _state["narrow_hint"] = narrow_call_hint(
                old_text, [r["id"] for r in resolutions if r["disposition"] == "spun_off"]
            )

        _state["applied"] = True
        if len(resolved_ids) == 1:
            _state["message"] = (
                f"resolve: {resolved_ids[0]!r} resolved to {resolutions[0]['disposition']!r}"
            )
        else:
            _state["message"] = f"resolve: resolved {len(resolved_ids)} task(s): {resolved_ids}"
        return new_text

    crlf = _uses_crlf(path)

    from coordinator_core.write_guards._case_fold_path import strip_extended_length_prefix

    # invariant: use the same resolved plans root and comparison spelling as contained_path.
    plans = Path("docs/plans")
    plans_root = Path(strip_extended_length_prefix(str((worktree / plans).resolve())))
    plan_rel = plans / Path(strip_extended_length_prefix(str(path))).relative_to(plans_root)
    plan_changed = False

    def rewrite(old: str) -> str:
        nonlocal plan_changed
        new = _carry_prep_certificate(old, mutate(old))
        plan_changed = new != old
        return new.replace("\n", "\r\n") if crlf and plan_changed else new

    try:
        locked_rmw(path, rewrite, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"resolve: plan not found: {plan_path}")
    except LockTimeout as exc:
        return _err(f"resolve: timed out waiting for file lock on {plan_path}: {exc}")
    except MutateAbort as exc:
        message = exc.args[0] if exc.args else "resolve: mutation aborted"
        if "schema-invalid" in message and any(r.get("disposition") == "coded" for r in resolutions):
            message = f"{message}; {_MARK_CODED_SHAPE}"
        return _err(message)

    result = _ok(_state["applied"], _state["message"], warnings=_state["warnings"])
    if _state.get("narrow_hint"):
        result["narrow_criterion"] = _state["narrow_hint"]

    stamped_paths: list[str] = []
    written_batons: list[str] = []
    # `status: landed` via the EXISTING sole writer
    if _state["applied"] and _state["all_resolved"]:
        try:
            from coordinator_core.execute_plan_assemble.close_out_and_stamp import (
                _stamp_plan_landed,
            )

            stamp_rc = _stamp_plan_landed(str(path), written_paths=stamped_paths)
            result["landed_stamp"] = "ok" if stamp_rc == 0 else "error"
            if stamp_rc == 0:
                result["batons_shipped"] = _ship_batons_after_landing(worktree, path, written_batons)
        except Exception as exc:  # noqa: BLE001 — a derived side effect must never fail resolve
            _LOG.warning(
                "plan.tasks.mutate resolve: landed-stamp attempt failed for %s: %s",
                path,
                exc,
            )
            result["landed_stamp"] = f"error: {exc}"

    result["uncommitted_paths"] = (
        [plan_rel.as_posix()] if plan_changed or stamped_paths else []
    ) + written_batons
    return result


# JSON-RPC handler


def _resolutions_from_params(params: dict):
    """Normalize resolve params (`resolves` batch or single-row shape) to
    `(resolutions, None)`, or `(None, error_reply)` on a malformed batch."""
    resolves_param = params.get("resolves")
    if resolves_param is None:
        return [_resolution_entry(params)], None
    if not isinstance(resolves_param, list) or not resolves_param:
        return None, _err(
            "plan.tasks.mutate: 'resolves' must be a non-empty list of "
            "{id, disposition, disposition_ref, disposition_detail, "
            "case_against} dicts"
        )
    for entry in resolves_param:
        if not isinstance(entry, dict):
            return None, _err(
                "plan.tasks.mutate: every 'resolves' entry must be a dict "
                "with a non-empty 'id'"
            )
    return [_resolution_entry(e) for e in resolves_param], None


def _resolution_entry(src: dict) -> dict:
    return {
        "id": (src.get("id") or "").strip(),
        "disposition": src.get("disposition"),
        "disposition_ref": src.get("disposition_ref"),
        "disposition_detail": src.get("disposition_detail"),
        "case_against": src.get("case_against"),
        "delivered_via": src.get("delivered_via"),
        "reason": src.get("reason"),
        "actor": src.get("actor"),
    }


@register_op("plan.tasks.mutate")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """plan.tasks.mutate: `_handler_core` plus `plan_path`/`advisory` naming the canonical path written."""
    result = await _handler_core(params, repo_root)
    plan_path = (params.get("plan_path") or "").strip()
    if repo_root is None or not plan_path or result.get("exit_code") != 0:
        return result
    worktree = main_worktree_root(repo_root)
    target, flat_dup = _canonical_plan_path(plan_path, worktree)
    try:
        rel = target.relative_to(worktree).as_posix()
    except ValueError:
        return result
    cited = Path(plan_path)
    cited_rel = (cited.relative_to(worktree) if cited.is_absolute() and worktree in cited.parents else cited).as_posix()
    if rel != cited_rel:
        result["plan_path"] = rel
    if flat_dup:
        result["plan_path"] = rel
        result["advisory"] = (
            f"flat duplicate {flat_dup} also exists; wrote the canonical shard {rel}"
        )
    return result


async def _handler_core(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC 'plan.tasks.mutate' handler — plan '## Tasks' task-spine mutations.

    MUTATING: writes to a docs/plans/*.md file's '## Tasks' fenced body block
    in-place. Does NOT git-commit.

    Required params:
        verb      (str) — one of: add-task | stamp | resolve | reopen | depends-on | clear-gate | evidence-append | em-discharge | observation-receipt.
        plan_path (str) — absolute or repo-relative path to the plan file
                           (must resolve under <worktree>/docs/plans/); not read by observation-receipt.

    Verb-specific required params:
        observation-receipt : observation_id (str, the owed-leg file stem), measured_sha, measured_tree,
                   command, output (all non-empty str), host (optional) — discharges the open post-land-proof
                   observation only when measured_sha is the landed sha, measured_tree is its git tree, and
                   output is real measurement; refused otherwise and the observation stays open.
        depends-on : id (str), action ('add'|'remove'), chunk (str, predecessor
                   row id), gate_kind (optional; output-consumption-runtime
                   default | epistemic-premise), note (optional) — adds or
                   removes one depends_on edge; refuses unknown row/target,
                   self-edge, duplicate, absent edge and cycles.
        clear-gate : id (str; omit to clear a row-less plan-level frontmatter
                   gate), owner_repo (str), evidence (str, non-empty),
                   condition (str, optional) | gate_index (int, optional,
                   1-based) — sets cleared: true + closure_evidence on the
                   one matching external_gate entry (row-level, or
                   frontmatter with row: id); condition (exact or unique
                   prefix) or gate_index picks among same-owner_repo gates.
                   Unknown parameters are refused by name.
        em-discharge : id (str), text (str, non-empty), commit (str, optional),
                   evidence (str, optional), ue_report ({index_json, tests},
                   optional; refused unless every named test passed in that UE
                   automation report, which is recorded as evidence) — records that the EM performed
                   `performer: em` row `id` under `em_discharged` in the
                   evidence sidecar; read back with `read_em_discharges`. An
                   executor row is discharged only with non-empty `evidence`
                   plus `commit` (a sha resolving to a commit), or `evidence`
                   with every declared write on disk and changed against HEAD;
                   a row declaring `deliverable_outside_repo: true` (its
                   deliverable lives outside the repo by design, e.g. a
                   cross-repo-memo send) discharges with `evidence` alone and
                   the entry records `deliverable_outside_repo`, never
                   `writes_verified`. Refuses unknown, uncited executor,
                   memo-send, operator and non-open rows; a repeat is a no-op
                   (applied false).
        premise-record : id (str), verdict ('yes'|'no'|'widened'), ref (str,
                   non-empty), added_scope (str, required for 'widened'),
                   writes (list of repo-relative file paths, optional) —
                   writes `premises.<id>` {verdict, ref, recorded_at[, added_scope][, writes]}
                   to the evidence sidecar; a repeat replaces. Refuses unknown id
                   and any other verdict.
        note     : id (str), text (str, non-empty) — sets the row's `note`
                   through the spine dumper (": " in text stays parseable).
        evidence-append : id (str), text (str, non-empty), met (bool, optional) —
                   appends a {recorded_at, text, met} entry for row `id` to the sidecar
                   `<plan-stem>.evidence.yaml` beside the plan. Never touches
                   the plan body, so `approved_body_sha` is unchanged. Read
                   back with `read_row_evidence`. On an EM leg the latest entry
                   closes the leg only with met: true; omitted records false.
        add-task : task   (dict) — the new row; must carry a non-empty 'id'.
        stamp    : updates (list[dict]) — [{"id": <id>, ...field-updates}, ...].
                   Refuses the WHOLE batch if any entry carries
                   disposition/disposition_ref/disposition_detail — use
                   resolve for those (D4).
        resolve  : EITHER id (str), disposition (str, required) — one of
                   open|coded|delivered_elsewhere|spun_off|backlogged|wont_do|voided
                   (delivered_elsewhere requires disposition_ref, disposition_detail
                   and delivered_via direct-message|memo|other; replies with a
                   "completion asserted, not commit-proven" warning; voided
                   requires reason; actor optional; both land in
                   disposition_detail with the UTC date); disposition_ref
                   (str, optional); disposition_detail (str, required for
                   spun_off/backlogged — see below; optional otherwise);
                   case_against (str, required for backlogged/wont_do —
                   see below; optional otherwise) — a single-row resolve
                   (unchanged shape/behaviour), OR resolves (list[dict]) —
                   [{"id": ..., "disposition": ..., "disposition_ref": ...,
                   "disposition_detail": ..., "case_against": ...}, ...]
                   for an ATOMIC BATCH of N rows in one write (C13,
                   2026-07-30). `resolves` wins if both shapes are present.
                   A single-row resolve is a batch of one internally — no
                   separate code path, no behaviour change for existing
                   callers.

                   Refuses (the WHOLE call/batch; no partial writes) a
                   closed disposition (spun_off/backlogged/wont_do) on any
                   row unless its authorization signal clears — on a
                   LEGACY plan, the row's own pm_approved: true (checked
                   per row); on a GOVERNED plan, its grouping's
                   status: approved PLUS a digest match against the
                   membership the WHOLE BATCH is about to produce, checked
                   once per grouping touched by the batch even when the
                   batch spans multiple groupings (D3/D4). Also refuses
                   spun_off/backlogged lacking a non-empty
                   disposition_detail on any row — D4 requires the PM's
                   verbatim reasoning there, not a synthesised placeholder
                   (Defect 2 fix). Also refuses backlogged/wont_do lacking
                   a non-empty case_against on any row — the both-sides ask
                   (leg 1, 2026-08-06): disposition_detail carries the case
                   FOR closing, case_against carries the strongest honest
                   case for doing the work now, so a deferral surfaced to
                   the PM is a real decision rather than an ID list.
                   disposition == "backlogged" IGNORES a
                   caller-supplied disposition_ref and instead delegates
                   row-routing to coordinator-harvest-deferrals for that
                   row, recording the resulting queue/lesson entry path as
                   disposition_ref (C5, AC5) — each backlogged row in a
                   batch delegates independently.

    Returns:
        {"exit_code": 0, "applied": bool,  "message": str, "warnings": list} on
            success or no-op — "warnings" is present only when non-empty (see
            `_ok`'s own docstring): it names any pre-existing schema-invalid
            row this call did not touch (2026-08-16, untouched-invalid-row
            deadlock fix).
        Successful resolves also include "uncommitted_paths", the repo-relative
            paths of the plan and handoffs changed by this invocation.
        {"exit_code": 1, "applied": False, "error":   str} on error.

    P9 WORKTREE DERIVATION: repo_root arrives as the git common dir
    (<worktree>/.git). main_worktree_root(repo_root) derives the worktree root
    used to resolve relative plan_path values and to containment-check under
    docs/plans/.
    """
    verb = (params.get("verb") or "").strip()
    plan_path = (params.get("plan_path") or "").strip()

    if not verb:
        return _err("plan.tasks.mutate: 'verb' is required (add-task | stamp | resolve | reopen | depends-on | clear-gate | evidence-append | em-discharge | observation-receipt); " + _MARK_CODED_SHAPE)
    if verb == "observation-receipt":
        if repo_root is None:
            return _err(
                "plan.tasks.mutate: repo_root is required "
                "(no founding root available — handler called without socket-authoritative common_dir)"
            )
        return await asyncio.to_thread(_observation_receipt, main_worktree_root(repo_root), params)
    if not plan_path:
        if verb == "resolve":
            resolutions, bad = _resolutions_from_params(params)
            if bad:
                return bad
            problems = ["'plan_path' is required"] + _resolve_field_defects(resolutions)
            return _err("resolve: " + "; ".join(problems + [_resolve_shape_hint(resolutions)]))
        return _err("plan.tasks.mutate: 'plan_path' is required; " + _MARK_CODED_SHAPE)

    if repo_root is None:
        return _err(
            "plan.tasks.mutate: repo_root is required "
            "(no founding root available — handler called without socket-authoritative common_dir)"
        )

    worktree = main_worktree_root(repo_root)

    if verb == "add-task":
        task = params.get("task")
        admit_run_id = params.get("admit_run_id")
        return await asyncio.to_thread(_add_task, plan_path, task, worktree, repo_root, admit_run_id)

    if verb == "stamp":
        updates = params.get("updates")
        return await asyncio.to_thread(_stamp, plan_path, updates, worktree, repo_root)

    if verb == "resolve":
        resolutions, bad = _resolutions_from_params(params)
        if bad:
            return bad
        return await asyncio.to_thread(_resolve, plan_path, resolutions, worktree, repo_root)

    if verb == "reopen":
        return await asyncio.to_thread(
            _reopen,
            plan_path,
            (params.get("id") or "").strip(),
            params.get("disposition_detail"),
            worktree,
            repo_root,
        )

    if verb == "depends-on":
        return await asyncio.to_thread(
            _depends_on,
            plan_path,
            (params.get("id") or "").strip(),
            (params.get("action") or "").strip(),
            (params.get("chunk") or "").strip(),
            params.get("gate_kind"),
            params.get("note"),
            worktree,
            repo_root,
        )

    if verb == "note":
        return await asyncio.to_thread(
            _note,
            plan_path,
            (params.get("id") or "").strip(),
            params.get("text"),
            worktree,
            repo_root,
        )

    if verb == "evidence-append":
        return await asyncio.to_thread(
            _evidence_append,
            plan_path,
            (params.get("id") or "").strip(),
            params.get("text"),
            worktree,
            repo_root,
            params.get("met"),
        )

    if verb == "em-discharge":
        return await asyncio.to_thread(
            _em_discharge,
            plan_path,
            (params.get("id") or "").strip(),
            params.get("text"),
            worktree,
            repo_root,
            params.get("commit"),
            params.get("evidence"),
            params.get("ue_report"),
        )

    if verb == "premise-record":
        return await asyncio.to_thread(
            _premise_record,
            plan_path,
            (params.get("id") or "").strip(),
            params.get("verdict"),
            params.get("ref"),
            worktree,
            repo_root,
            params.get("added_scope"),
            params.get("writes"),
        )

    if verb == "clear-gate":
        unknown = sorted(
            k for k in params if k not in _CLEAR_GATE_KEYS and not str(k).startswith("_")
        )
        if unknown:
            return _err(
                f"clear-gate: unknown parameter(s) {', '.join(map(repr, unknown))} — "
                f"accepted: {', '.join(sorted(_CLEAR_GATE_KEYS))}"
            )
        raw_index = params.get("gate_index")
        gate_index = None
        if raw_index is not None:
            if isinstance(raw_index, bool) or not isinstance(raw_index, (int, str)) or (
                isinstance(raw_index, str) and not raw_index.strip().isdigit()
            ):
                return _err(f"clear-gate: gate_index must be a 1-based integer, got {raw_index!r}")
            gate_index = int(raw_index)
            if (params.get("condition") or "").strip():
                return _err("clear-gate: pass condition or gate_index, not both")
        return await asyncio.to_thread(
            _clear_gate,
            plan_path,
            (params.get("id") or "").strip(),
            (params.get("owner_repo") or "").strip(),
            (params.get("evidence") or "").strip(),
            worktree,
            repo_root,
            (params.get("condition") or "").strip(),
            gate_index,
        )

    return _err(
        f"plan.tasks.mutate: unknown verb {verb!r} — supported: add-task, stamp, resolve, reopen, depends-on, clear-gate, evidence-append, em-discharge, observation-receipt, premise-record, note; "
        + _MARK_CODED_SHAPE
    )
