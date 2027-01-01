"""
coordinator_core.quick_wrap_assemble — the `quick-wrap-assemble` computed-skill engine.

Purpose: emit `/quick-wrap`'s four-condition entry test as computed fields instead of
EM prose. Before this module, quick-wrap was the only session-terminating ceremony in
the corpus with no assembler at all, so 100% of its entry gate was re-derived by an
Opus-tier EM at every light close — and its skill body carried five `engine-gap`
markers naming fields no producer emitted.

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: state/handoffs/2026-08-14-fact-layer-library-sweep.md § Specification
Fold-in ask: cross-repo/archive/2026-08-14-coordinator-content-repo-em-quick-wrap-has-no-assembler-at-all.md
Governing ruling: docs/decisions/DR-306-a-computed-fact-left-in-prose-is-break.md

Registration seam: consumed by the `coordinator/bin/quick-wrap-assemble` trampoline via
`entry_point_shim.ASSEMBLE_TARGETS`, mirroring `orient-assemble brief`'s
template shape (build_envelope/_emit chokepoint, `main(argv) -> int`).

**All five close-gate facts are read off the session-fact facade**
(`coordinator_core.session.session_facts`, `fl-core-02` — DR-323's cutover, chunk C7).
This module previously carried its own one-fact-per-function readers as an INTERIM
seam; that lift has happened, and the readers are gone. `brief()` is now purely a
composition: call the five `session_<noun phrase>` facts, unwrap each DR-319 record's
`value` for `_entry_test`/`_judgment_points`/`_directives` (which still consume the
same bare-dict payload shape those interim readers produced — only the producer
changed), and emit the raw DR-319 record itself in `close_gate` so `source`/`collision`
travel to the ceremony's own consumers rather than being discarded at this seam.

  1. `pickup_kind`       — `session_facts.session_pickup_kind`
  2. `governing_plan`    — `session_facts.session_governing_plan`
  3. `diff`              — `session_facts.session_diff_brightline`
  4. `terminal_sizings`  — `session_facts.session_terminal_sizings`
  5. `fold_sidecars`     — `session_facts.session_fold_sidecars`

DEGRADED-FACT POSTURE (DR-319 § (c), never fail-open): a degraded record has no
`value` key, so unwrapping it with a bare `.get("value")` would silently read as
`None` at every downstream field access — the exact fail-open conflation DR-323 names
as the dangerous direction of a wrong answer. This module instead threads each
degraded fact into a CLOSED substitute (`_closed_pickup_kind`/`_closed_governing_plan`/
`_closed_diff` below) that fails its own entry-test condition and carries a visibly
degraded evidence string, or — for the two facts with no entry-test condition of their
own (`terminal_sizings`, `fold_sidecars`) — raises an explicit untrusted-gate judgment
point naming the degradation (`_degraded_probe_judgment_point`). Nothing here decides
what a degraded fact MEANS; it only ensures the ceremony cannot mistake "could not
read" for "read and clean."

UNCOMMITTED-AT-GATE POSTURE (same refusal, one axis over): `session_diff_brightline`
is COMPUTED, not degraded, for a session whose work is still in the tree — it scopes
by `Session-Id` trailer over COMMITS, and the checklist commits in step 1, AFTER this
gate. Its zeroes are then a true statement about commits and a false one about the
session, so condition 2 could not fail. `_uncommitted_at_gate` consults
`baton_assemble._compute_dirty_tree_attribution` for this session's own dirty paths
and routes a positive (or unreadable) answer into `_closed_diff_uncommitted`, which
fails condition 2 with the same `None` numerics rather than a trustworthy zero.

Dirty-vs-clean (baton § Specification item 2): every scan that can collide with a live
peer emits its collision state. A terminal sizing carrying a peer's uncommitted edits is
reported `dirty: true` — detection is ours, the decision to skip rather than sweep stays
the EM's. `git mv` on a dirty record would drag in-flight work into `archive/`.

READ-ONLY, by construction, WITH ONE NAMED CARVE-OUT (C5, see Negative-spec below): this
module reads disk/git state, and `brief(commit=True)` additionally calls C4's hardened
`commit_session_offer_async` in-process to commit this session's own claimed dirty paths
before returning. Every OTHER mutating action is still returned as a `directives[]` entry
naming an existing atomic CLI.

CALLER-OPT-IN, NOT A GLOBAL CARVE-OUT (state/bug-backlog/2026-09-06-quick-wrap-assemble-
brief-commits-while-every-sibling-brief-only-reads.yaml): `commit` defaults to `False`, so
`brief()` called bare — the shape every sibling assembler's `brief()` has — stays genuinely
read-only, matching `pickup-assemble brief`/`plan-assemble brief`/`sizing-assemble`/
merge-assemble's `brief()`. Only the real close ceremony, `main()`'s `brief(commit=True)`
call reached through the `quick-wrap-assemble brief` CLI, opts in. This narrows the C5
carve-out's blast radius to its one deliberate caller; it does not reverse or gate C5's own
commit behaviour for that caller, which remains unconditional and prompt-free.

Negative-spec:
    - Do NOT add a mutating code path here, beyond the TWO narrow carve-outs already
      introduced. C5 (docs/plans/2026-08-20-the-close-ceremony-commits-what-the-session-
      wrote.md § C5): `_run_close_commit`'s in-process call to
      `coordinator_core.ops.session.safe_commit_offer.commit_session_offer_async`,
      replacing the former `safe-commit-offer` directive by explicit PM ruling (being
      asked whether to commit was itself the defect). C1
      (docs/plans/2026-09-26-silent-engine-bookkeeping.md § C1): `_ship_landed_dispatch_sizings`,
      reachable only under `commit=True` and after `_run_close_commit` has returned, which
      writes only `status: shipped` on the `state/sizings/` paths the candidate rule
      selects, via the existing `sizing.ship` applier (`ops.sizing_ship._handler`), and
      commits that write in one scoped `git.commit.commit_paths` call. The PM ruled that an
      EM hand-stamping a plan-less dispatch sizing is a failing, and a `directives[]` entry
      cannot reach a committed state before `d5` classifies it. Neither carve-out is a
      precedent for "the assembler should just do X" for any other X that writes to disk;
      every other mutating finding still belongs in a `directives[]` entry. Quick-wrap's own
      anti-scope forbids deletes, force-pushes, and history rewrites; this producer must not
      be the seam that reintroduces one.
    - The run-report divergence scan (`divergence.py`) is read-only, and its prose is
      untrusted evidence: never move it into `narration` or a directive.
    - Do NOT decide entry-test condition 4 ("work is finished"). It is genuine EM
      discretion — the carve-out the doctrine page explicitly preserves — and is emitted
      as a `judgment_points[]` entry, never as a computed verdict. Conditions 1-3 are
      computed; 4 is asked.
    - Do NOT re-derive `_emit`/`build_envelope` locally; import the shipped
      `contract/decision_object/envelope.py` chokepoint.
    - Do NOT reimplement session scoping or any of the five facts' own read logic. That
      logic lives on `session_facts` now; a size pass that "notices" this module has no
      scoping logic of its own is reading correct reuse as a gap, not forking a second
      copy into this ceremony.
    - Do NOT silently substitute `None`/`0`/an empty collection for a degraded fact at
      any of the five call sites below — DR-319 § (c)'s failure posture is binding here
      too, propagated via the closed-fallback/judgment-point mechanism this module owns.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from coordinator_core.contract.decision_object.envelope import (
    _emit,
    build_envelope,
    extend_exit_codes,
)
from coordinator_core.contract.decision_object.judgment import (
    build_disposition,
    build_untrusted_gate_judgment_point,
)
from coordinator_core.coverage import _is_bookkeeping_path, _is_planning_artifact_path
from coordinator_core.git.commit import CommitRefused, commit_paths
from coordinator_core.git.commit_trailers import apply_missing_trailers
from coordinator_core.ops.sizing_ship import _handler as _sizing_ship_handler

#: Re-exported for the pre-lift characterization pin (`test_quick_wrap_assemble.py`
#: § "C1(d) — pre-lift characterization pin (fl-core-02)"), which references
#: `qwa.SCOPING_METHOD_AMBIGUOUS` as an input fixture. DR-323 § (d) forbids that pin's
#: assertions from changing shape across this cutover, so the symbol stays reachable at
#: this same attribute path even though no code below branches on it directly anymore
#: (`session_facts.session_diff_brightline` owns that comparison now).
from coordinator_core.ops.ceremony.branch_resolution import (  # noqa: F401
    SCOPING_METHOD_AMBIGUOUS,
)
from coordinator_core.frontmatter.primitives import (
    read_fm_field_unquoted,
    split_frontmatter,
)
from coordinator_core.ops.extract_scope_paths import _extract_scope_paths
from coordinator_core.ops.session.safe_commit_offer import commit_session_offer_async
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.session import scope as session_scope
from coordinator_core.session import session_facts
from coordinator_core.quick_wrap_assemble.divergence import (
    collect_diverged_sidecars,
    diverged_sidecars_judgment_point,
)
from coordinator_core.sibling_fact import _resolve_archive_handoffs_fallback_reasoned
from coordinator_core.workstream_complete.directives_session_hygiene import (
    build_terminal_handoff_sweep_directive,
    build_terminal_sizing_sweep_directive,
)
from coordinator_core.session_baton.store import merge_baton
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.telemetry.op_latency import new_correlation_id
from coordinator_core.win_portability import no_console_creationflags

#: Locally scoped exit codes — NOT inherited from a sibling assembler. Built through the
#: shipped `extend_exit_codes` factory because `ExitCodeBase` is deliberately final;
#: subclassing it is a type error, not a style preference.
#:
#: SUCCESS is emitted whenever a decision object was computed, INCLUDING when the entry
#: test fails: a failing gate is a successful computation of a routing verdict, not a
#: transport error. A caller treating a non-zero exit as "the entry test passed" has the
#: polarity backwards — read `gates.entry_test.verdict`.
QuickWrapExitCode = extend_exit_codes("QuickWrapExitCode", USAGE=2, TRANSPORT=3)


# ---------------------------------------------------------------------------
# Session resolution
# ---------------------------------------------------------------------------


def _git_out(args: list[str], cwd: Path) -> str:
    """Read-only git invocation. Returns "" on any failure rather than raising —
    a fact this assembler cannot read degrades that fact to `null`/`unknown`, it never
    takes down the close ceremony. `--no-optional-locks` because this repo is a shared
    worktree with a dozen concurrent sessions and a read must never contend for
    `.git/index.lock`.

    `no_console_creationflags()` because this runs on the close-ceremony hot path:
    `git.exe` is a console-subsystem binary, so an unsuppressed spawn allocates a
    `conhost.exe` window that flashes and steals keyboard focus on Windows."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            **no_console_creationflags(),
        )
    except (OSError, ValueError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _resolve_session(worktree_root: Path | None = None) -> tuple[Path, Path, str]:
    """Return (worktree_root, common_dir, session_id).

    Raises `RuntimeError` when no enclosing git worktree or no session id resolves —
    the two genuine transport failures, distinct from a fact simply being absent.
    """
    if worktree_root is None:
        top = _git_out(["rev-parse", "--show-toplevel"], Path.cwd()).strip()
        if not top:
            raise RuntimeError("no enclosing git worktree")
        worktree_root = Path(top)

    common_dir = resolve_git_common_dir(worktree_root)

    from coordinator_core.ops.session_context import resolve_current_session_id

    sid = resolve_current_session_id(worktree_root=worktree_root)
    if not sid:
        raise RuntimeError(
            "could not resolve a session id — set COORDINATOR_SESSION_ID, "
            "CLAUDE_SESSION_ID, or CLAUDE_CODE_SESSION_ID in the environment"
        )
    return worktree_root, common_dir, sid


# ---------------------------------------------------------------------------
# Degraded-fact fallbacks (DR-319 § (c) propagated into this ceremony's own
# entry-test conditions and judgment points — see module docstring
# "DEGRADED-FACT POSTURE").
# ---------------------------------------------------------------------------


def _closed_pickup_kind() -> dict[str, Any]:
    """Substitute for `session_pickup_kind`'s `value` when that fact is degraded.

    Forces entry-test condition 3 to FAIL (`consumed_predecessor: True`): a session
    whose pickup kind could not be read is treated as having consumed a predecessor,
    routing to `/workstream-complete` rather than silently passing a light close on a
    fact this ceremony never actually confirmed. `classification: "degraded"` makes the
    substitution visible in condition 3's own evidence string rather than reading as an
    ordinary `"none"`.
    """
    return {
        "classification": "degraded",
        "artifact_path": None,
        "basename": None,
        "deliverable_id": None,
        "actioned_memos": [],
        "consumed_predecessor": True,
    }


#: Plan lifecycle states that are NOT terminal but DO mean every chunk's code is
#: already on the branch -- i.e. the plan is past execution and the only thing
#: between it and `implemented` is a terminal status write nobody has made.
#: Read off `coordinator_core/frontmatter/schemas/plan.schema.json`'s own `status`
#: enum and its description, which states the property this constant depends on:
#: "'landed' sits between 'executing' and 'implemented' ... It is NOT terminal --
#: a plan in 'landed' still has outstanding row-level work to close out before it
#: can move to 'implemented'."
#:
#: DELIBERATELY ONLY `landed`. `executing` is also non-terminal, but a plan there
#: is owed WORK, not a write, and reporting `terminal_write_owed` for it would
#: point an operator at `stamp-plan-implemented` for a plan whose chunks have not
#: landed -- the remedy would be wrong, which is worse than silence. `draft`,
#: `reviewed`, `approved` are pre-execution for the same reason. `deferred`,
#: `abandoned`, `superseded` are terminal by disposition and owe nothing.
#:
#: A ONE-MEMBER SET IS A PREDICATE (review: overengineering-reviewer, finding
#: #6) -- every candidate for membership is foreclosed by the comment above,
#: so `_terminal_write_owed` compares `status` to the literal directly rather
#: than testing membership in a collection of one.
_TERMINAL_WRITE_OWED_STATUS = "landed"


def _terminal_write_owed(governing_plan: dict[str, Any]) -> bool:
    """Does this governing plan still owe a terminal status write?

    `cross-repo/archive/2026-08-21-project-rag-em-quick-wrap-landed-plan-stalls-
    silently.md`, the sender's own option (3) and stated first preference: *"A
    `close_gate.governing_plan.terminal_write_owed: true` ... would have turned my
    misread into a directive. This is the cheapest of the three fixes and the one
    that would actually have caught me, since I read the brief and did not read the
    tripwire page."*

    The failure it closes: an EM read `close_gate.governing_plan.status: "landed"`,
    read the sizing back as non-terminal, and concluded the deliverable cascade
    owned the flip and would get there. It does not -- the cascade waits on a
    terminal plan status nobody had written, and one `archive-stamp-cli
    stamp-plan-implemented` advanced the plan AND fired the cascade in the same
    call. The brief already held `status: "landed"`; nothing in it said that was a
    state the reader was expected to ACT on, so a stall read as designed behaviour.
    The doctrine tripwire for exactly this misread already existed as prose and did
    not fire, because a reader who is about to make this error is not the reader who
    goes looking for the page about it.

    COMPUTED FROM `status` ALONE -- no spine read, no plan-body parse, no git.
    A stricter reading is available and is deliberately NOT taken: "every spine row
    is dispositioned AND the status is non-terminal" is what makes a plan ready for
    `implemented` RIGHT NOW, and answering that needs the spine rows, which this
    module does not read and would have to go to disk for on the close path. That
    is a cost this field does not justify and a precision the caller does not need:
    `landed` is non-terminal BY DEFINITION, so a `landed` plan at close-out is owed
    a terminal write whether or not it is ready for one this second. The narrower
    question -- ready now vs. owed eventually -- belongs to the ceremony that does
    the stamping, which already reads the spine.

    Degraded reads answer `False`. `_closed_governing_plan()` substitutes
    `status: None` when the governing-plan fact could not be resolved, and a
    `None` status is not evidence of an owed write -- claiming one there would
    point an operator at `stamp-plan-implemented` for a plan this call could not
    even read.

    // Review: coordinator-code-reviewer (finding #1) -- `terminal_write_owed:
    // false` alone does not distinguish "nothing owed" from "couldn't tell";
    // it collapses degraded reads and genuine non-owed status to the same
    // boolean. A consumer must read `present`/`degraded` in the same
    // `governing_plan` record alongside this key, not this key in isolation.
    """
    if not governing_plan.get("present"):
        return False
    status = (governing_plan.get("status") or "").strip().lower()
    return status == _TERMINAL_WRITE_OWED_STATUS


def _closed_governing_plan() -> dict[str, Any]:
    """Substitute for `session_governing_plan`'s `value` when that fact is degraded.

    Forces entry-test condition 1 to FAIL: `present: True` with `scope_mode:
    "degraded"` (never `"spec-dispatch"`) means the deferred-obligation carve-out
    cannot apply, so a session whose governing-plan read could not complete is treated
    as plan-governed and routes out — the same "dangerous direction of a wrong answer"
    DR-323 names for the original `_read_governing_plan` bug, refused here rather than
    repeated.
    """
    return {
        "present": True,
        "path": None,
        "status": None,
        "scope_mode": "degraded",
        "slug": None,
    }


def _closed_diff() -> dict[str, Any]:
    """Substitute for `session_diff_brightline`'s `value` when that fact is degraded.

    Forces entry-test condition 2 to FAIL (`under_brightline: False`): a session whose
    diff brightline could not be computed is treated as breaching it, routing to a
    scoped review rather than silently passing. Numeric fields are `None`, never `0` —
    `0` reads as "genuinely clean," the exact fail-open conflation this substitute
    exists to avoid; `None` interpolated into condition 2's evidence string is visibly
    abnormal instead. `trustworthy: True` is deliberate: this substitute already makes
    the degradation visible via condition 2's own failure, so it does not also trip
    `_judgment_points`' separate `j-scoping-ambiguous` point, which exists for a
    different, non-degraded condition (an ambiguous but successfully-read trailer).
    """
    return {
        "scoping_method": "degraded",
        "trustworthy": True,
        "novel_loc": None,
        "gross_loc": None,
        "doc_only_loc": None,
        "novel_commit_count": None,
        "commit_count": None,
        "surface_count": None,
        "novel_surface_count": None,
        "breached": ["degraded"],
        "under_brightline": False,
    }


def _closed_diff_uncommitted(evidence: str) -> dict[str, Any]:
    """Substitute for a COMPUTED `session_diff_brightline` value when this session's
    work is not committed yet.

    That fact scopes by `Session-Id` trailer over COMMITS, and the quick-wrap
    checklist commits in step 1 — which runs AFTER this entry test. A session still
    holding its work in the tree therefore reports zero LOC over zero surfaces and
    PASSES condition 2 on numbers describing nothing: a condition that cannot fail,
    which reads to the EM exactly like a condition that was tested and passed.
    Observed 2026-08-21 on a session carrying ~516 novel LOC across 4 surfaces.
    Distinct from `session_commit_count_attributed`'s known undercount (commits made
    via plumbing lose the trailer) — this is work that is not committed AT ALL, the
    normal state when the gate runs.

    Reuses `_closed_diff`'s numerics-are-`None` posture wholesale: the two cases
    differ in WHY condition 2 is unevaluable, never in how it must fail — `0` reads
    as "genuinely clean," which is the fail-open this substitute exists to refuse.
    Only `scoping_method`/`breached` are overridden, so the reason travels into
    condition 2's own evidence string rather than being discarded here.
    """
    closed = _closed_diff()
    closed["scoping_method"] = f"uncommitted-at-gate: {evidence}"
    closed["breached"] = ["uncommitted-at-gate"]
    return closed


def _uncommitted_at_gate(root: Path, dirty: dict[str, Any] | None = None) -> str | None:
    """Why condition 2's commit-scoped counts cannot describe this session yet, or
    `None` once they can.

    Consults `baton_assemble._compute_dirty_tree_attribution` — the existing
    session-attributed dirty-tree probe — and reads only its `mine` half. A peer's
    uncommitted file says nothing about THIS session's diff, and on a shared worktree
    with a dozen live sessions, reading `residue_count` would fail condition 2
    permanently for everyone.

    A degraded probe is itself a reason to fail closed: "could not establish that
    nothing is uncommitted" is not "established that nothing is," the same DR-319 §
    (c) posture the closed substitutes above carry. Imported inside the call, matching
    `_resolve_session`'s own local import, so this module does not pay
    `baton_assemble`'s import cost at every load.
    """
    from coordinator_core.baton_assemble import (
        _DIRTY_TREE_EVIDENCE_PATH_CAP,
        _compute_dirty_tree_attribution,
    )

    attribution = _compute_dirty_tree_attribution(root, dirty=dirty)
    if attribution["degraded"]:
        return f"attribution probe degraded — {attribution['evidence']}"
    mine = attribution["mine"]
    if not mine:
        return None
    shown = mine[:_DIRTY_TREE_EVIDENCE_PATH_CAP]
    listing = ", ".join(shown)
    remainder = len(mine) - len(shown)
    if remainder > 0:
        listing += f", and {remainder} more"
    return f"{len(mine)} uncommitted path(s) claimed by this session: {listing}"


def _degraded_probe_judgment_point(id_: str, label: str, evidence: str) -> dict[str, Any]:
    """An untrusted-gate judgment point for a fact with no entry-test condition of its
    own (`terminal_sizings`, `fold_sidecars`) that came back degraded.

    Neither fact feeds `_entry_test`, so there is no condition to fail closed the way
    `_closed_pickup_kind`/`_closed_governing_plan`/`_closed_diff` do above — the only
    other place a degraded fact would otherwise go unmentioned is here, or silently
    into an empty scan indistinguishable from "nothing found." This raises it as a
    question instead: DETECTS that the probe could not run, and asks the EM to verify
    manually, never guessing what the missing scan would have found (DR-306's
    detect/decide split, the same discipline every other judgment point in this module
    already carries).
    """
    return build_untrusted_gate_judgment_point(
        id=id_,
        question=f"{label} could not be computed for this session — verify it manually?",
        dispositions=[
            build_disposition(
                "verified",
                guidance="Confirmed manually; proceed with the checklist.",
            ),
            build_disposition(
                "cannot-verify",
                guidance="Route to /workstream-complete rather than guess.",
            ),
        ],
        evidence=evidence,
        reason=(
            "The session fact facade reported this probe degraded, not computed — "
            "this assembler does not substitute a value for a fact it could not read."
        ),
    )


# ---------------------------------------------------------------------------
# Entry test
# ---------------------------------------------------------------------------


#: `handoff.schema.json`'s `kind` enum member whose `predecessor` is, by convention,
#: a crashed session's commit SHA rather than an ancestor baton
#: ("recovery: requires predecessor: <crashed-sha> or null (no cross-field rule
#: enforced, convention only)"). A commit SHA is never null/none/empty, so
#: `_is_ancestry_null` correctly reads it as ancestry-bearing — that reading is right
#: for every OTHER kind, and wrong only for `recovery`, whose `predecessor` names the
#: crash it reconstructs, not a baton this session inherited scope from. `_c3_ancestry`
#: special-cases this one kind so a recovery baton with a SHA `predecessor` still
#: classifies as chain-root.
_RECOVERY_KIND = "recovery"


def _is_ancestry_null(raw: Any) -> bool:
    """True for the on-disk spellings coordinator-content-repo `coordinator/skills/quick-wrap/
    SKILL.md`'s `‡` footnote treats as "no ancestor here" for a chain-root
    baton's `predecessor:`/`forked_from:`: absent (`None`), present-but-empty,
    or the literal `none`/`null` scalar (case-insensitive)."""
    if raw is None:
        return True
    stripped = str(raw).strip().lower()
    return stripped in ("", "none", "null")


def _read_ancestry_fields(worktree_root: Path, artifact_path: str) -> dict[str, Any] | None:
    """Read `predecessor`/`additional_predecessors`/`forked_from` off the
    session's claimed artifact — SKILL.md's `‡` footnote: "Until
    `artifact.ancestry` lands, read those three frontmatter fields off the
    same brief."

    Returns `None` when the file cannot be read or carries no parseable
    frontmatter (absent, archived mid-session, malformed) so condition 3's
    caller fails CLOSED rather than guessing a chain-root split from a file
    it never actually read. Never raises. Also returns `None` when
    `additional_predecessors` is present but carries an inline value —
    `_extract_scope_paths` only recognizes the `  - <value>` block-list
    shape and silently reads anything else (a scalar, a flow-style `[...]`
    list) as empty, which would let an artifact with real ancestry pass as a
    chain root. A key line with nothing after the colon (the legitimate
    block-list header, `read_fm_field_unquoted` reading back `""`) is not
    flagged — that shape IS what `_extract_scope_paths` parses.

    Reuses `coordinator_core.frontmatter.primitives` (`split_frontmatter`,
    `read_fm_field_unquoted`) and the same nested-list-block scanner
    `pickup_assemble` already runs for this exact key
    (`coordinator_core.ops.extract_scope_paths._extract_scope_paths`,
    `key="additional_predecessors"`) — no new YAML parser.
    """
    abs_path = (worktree_root / artifact_path).resolve()
    try:
        text = abs_path.read_text(encoding="utf-8")
    except OSError:
        return None
    split = split_frontmatter(text)
    if split is None:
        return None
    fm_text = split.fm_text
    if read_fm_field_unquoted(fm_text, "additional_predecessors"):
        return None
    return {
        "kind": read_fm_field_unquoted(fm_text, "kind"),
        "predecessor": read_fm_field_unquoted(fm_text, "predecessor"),
        "forked_from": read_fm_field_unquoted(fm_text, "forked_from"),
        "additional_predecessors": _extract_scope_paths(
            fm_text, key="additional_predecessors"
        ),
    }


def _c3_ancestry(pickup_kind: dict[str, Any], worktree_root: Path) -> tuple[bool, str]:
    """Condition 3: ANCESTRY, not pickup (SKILL.md `‡` — "A pickup is not
    itself the disqualifier — ancestry is").

    - Nothing claimed this session (`classification == "none"`) — nothing to
      read, passes.
    - `classification == "memo"` — passes, and NOT via the no-`artifact_path`
      branch below. A memo is not a baton: `memo.schema.json` has no
      `predecessor`, `additional_predecessors`, or `forked_from`, so the three
      fields this condition reads cannot exist on one, and actioning a memo
      inherits no prior session's scope — which is the whole rationale test 3
      encodes ("a chain that accumulated history owes a coverage gate").
      Structural, not a datum this could recover: `session_pickup_kind`'s memo
      branch records `actioned_memos[].basename` and never an `artifact_path`,
      so before this branch existed EVERY memo-only session failed c3 closed
      and was routed to `/workstream-complete` — a heavy close for a session
      that consumed no chain at all. Keyed on the classification rather than on
      resolving the basename back to a path deliberately: that resolution
      (inbox vs. a month-subfoldered archive) is the exact fragility the
      fail-closed branch below exists to distrust, and reading the file would
      buy nothing when the schema guarantees the fields are absent.
    - Something claimed but no `artifact_path` resolved — most commonly the
      SAME ceremony's own step 2 already `ship-handoff --archive`-d the
      chain-root baton this session claimed, moving it under a
      month-subfoldered `archive/handoffs/<YYYY-MM>/` this fact's
      `artifact_path` never found. `sibling_fact.
      _resolve_archive_handoffs_fallback_reasoned` (the single, hardened
      definition of this predicate — see that function's own docstring for
      why promoting the hardened variant here is safe) probes that subtree
      for `pickup_kind["basename"]` (already emitted alongside the null
      `artifact_path`) and, on EXACTLY ONE same-basename match, resolves it
      and proceeds to read ancestry off the archived file instead. Zero
      matches, more than one match, an empty/non-bare-filename basename, or a
      resolved match that escapes the repo all fail CLOSED, unchanged — the
      probe repairs the one case it targets (a record this session itself
      just archived) and never becomes a general path search. This also
      covers `_closed_pickup_kind()`'s degraded-fact substitute
      (`classification: "degraded"`, `artifact_path: None`, `basename: None`),
      which keeps failing condition 3 because its `basename` is null and the
      probe falls through — asserted by test rather than relied on, since a
      future edit to `_closed_pickup_kind` could silently open the gate.
    - An artifact_path resolved but the file cannot be read at close time
      (archived mid-session) — fails CLOSED, never guessed.
    - Read succeeds and `kind == "recovery"` — passes unconditionally. A
      recovery baton's `predecessor` is, by schema convention, the crashed
      session's own commit SHA, not an ancestor baton this session inherited
      scope from; reading a SHA as ancestry (as `_is_ancestry_null` correctly
      would for every other kind) misroutes a recovery baton to
      `/workstream-complete` instead of chain-root.
    - Read succeeds (any other kind) — passes iff the artifact is a chain
      root: `predecessor` and `forked_from` both null/absent/`"none"`,
      `additional_predecessors` empty. Any ancestor fails.
    """
    classification = pickup_kind.get("classification")
    artifact_path = pickup_kind.get("artifact_path")

    if classification == "none":
        return True, "classification='none' — nothing claimed this session, no ancestry to read"

    if classification == "memo":
        return True, (
            "classification='memo' — a memo is not a baton and carries no "
            "predecessor/additional_predecessors/forked_from, so it inherits no prior "
            "session's scope and owes no coverage gate"
        )

    if not artifact_path:
        basename = pickup_kind.get("basename")
        # `contained_path` hands back a `.resolve()`d path, so the root it is
        # relativised against must be resolved too or `relative_to` raises
        # ValueError on any symlinked or relative worktree root — an
        # UNCAUGHT EXCEPTION where every other exit of this function returns
        # a controlled `(False, reason)`. A crash is not a fail-closed: it
        # takes the ceremony down instead of refusing it. `resolve()` itself
        # can raise OSError on an unreachable root, which is why it is inside
        # the try rather than beside it.
        def _probe_failed(reason: str) -> tuple[bool, str]:
            return False, (
                f"classification={classification!r} claimed but no artifact_path resolved, and "
                f"the archive/handoffs probe did not resolve one either ({reason}) "
                "— treating as unreadable/absent, failing closed"
            )

        try:
            probe_root = worktree_root.resolve()
        except OSError:
            return _probe_failed("worktree root could not be resolved")
        archived_path, probe_reason = _resolve_archive_handoffs_fallback_reasoned(probe_root, basename or "")
        if archived_path is None:
            return _probe_failed(probe_reason)
        artifact_path = str(archived_path.relative_to(probe_root))

    ancestry = _read_ancestry_fields(worktree_root, artifact_path)
    if ancestry is None:
        return False, (
            f"claimed artifact {artifact_path!r} could not be read (absent or archived "
            "mid-session) — failing closed"
        )

    if ancestry["kind"] == _RECOVERY_KIND:
        return True, (
            f"claimed artifact {artifact_path!r} is kind='recovery' — its predecessor "
            f"({ancestry['predecessor']!r}) is a crashed session's commit SHA by "
            "convention, not an ancestor baton, so it classifies as chain-root"
        )

    is_root = (
        _is_ancestry_null(ancestry["predecessor"])
        and not ancestry["additional_predecessors"]
        and _is_ancestry_null(ancestry["forked_from"])
    )
    if is_root:
        return True, (
            f"claimed artifact {artifact_path!r} is a chain root "
            "(predecessor/additional_predecessors/forked_from all absent)"
        )

    carriers = []
    if not _is_ancestry_null(ancestry["predecessor"]):
        carriers.append(f"predecessor={ancestry['predecessor']!r}")
    if ancestry["additional_predecessors"]:
        carriers.append(f"additional_predecessors={ancestry['additional_predecessors']!r}")
    if not _is_ancestry_null(ancestry["forked_from"]):
        carriers.append(f"forked_from={ancestry['forked_from']!r}")
    return False, f"claimed artifact {artifact_path!r} carries ancestry: " + ", ".join(carriers)


def _entry_test(
    pickup_kind: dict[str, Any],
    governing_plan: dict[str, Any],
    diff: dict[str, Any],
    worktree_root: Path,
) -> dict[str, Any]:
    """Conditions 1-3 computed; condition 4 is EM discretion and is NOT decided here.

    Routing follows the skill body's own table verbatim: condition 2 failing routes to
    scoped-review-then-wrap (still quick-wrap), while 1, 3, or 4 failing routes out of
    the ceremony entirely. A `spec-dispatch` scope_mode passes condition 1 as a deferred
    obligation rather than failing it.

    Consumes the same bare-dict payload shape `session_pickup_kind`/
    `session_governing_plan`/`session_diff_brightline`'s `value` field carries (or one
    of this module's own closed substitutes when a fact degraded) — never a raw DR-319
    record. `brief()` is the seam that unwraps or substitutes before calling this.
    """
    scope_mode = (governing_plan.get("scope_mode") or "").strip().lower()
    plan_present = bool(governing_plan.get("present"))
    spec_dispatch = plan_present and scope_mode == "spec-dispatch"

    c1_pass = (not plan_present) or spec_dispatch
    c2_pass = bool(diff.get("under_brightline"))
    c3_pass, c3_evidence = _c3_ancestry(pickup_kind, worktree_root)

    conditions = [
        {
            "id": "c1",
            "condition": "No governing plan drove this session's work",
            "passed": c1_pass,
            "deferred_obligation": spec_dispatch,
            "evidence": (
                "no plan claim held by this session"
                if not plan_present
                else f"plan {governing_plan.get('path') or governing_plan.get('slug')!r} "
                f"scope_mode={scope_mode or 'null'}"
            ),
            "route_on_fail": "/workstream-complete",
        },
        {
            "id": "c2",
            "condition": "Diff under the review brightline",
            "passed": c2_pass,
            "evidence": (
                f"novel_loc={diff.get('novel_loc')} of {diff.get('gross_loc')} gross "
                f"({diff.get('doc_only_loc')} doc-only carved out), "
                f"novel_commits={diff.get('novel_commit_count')} of "
                f"{diff.get('commit_count')}, novel_surfaces="
                f"{diff.get('novel_surface_count')} of {diff.get('surface_count')}, "
                f"scoping={diff.get('scoping_method')}"
                + "".join(
                    f", {diff[k]}" for k in ("loc_skipped", "doc_loc_skipped") if diff.get(k)
                )
            ),
            "breached": diff.get("breached", []),
            "route_on_fail": "scoped review, then wrap (stays in quick-wrap)",
        },
        {
            "id": "c3",
            "condition": "What this session claimed has no ancestors",
            "passed": c3_pass,
            "evidence": c3_evidence,
            "route_on_fail": "/workstream-complete — a consumed handoff owes a coverage gate",
        },
        {
            "id": "c4",
            "condition": "Work is finished — nothing in-flight for a successor",
            "passed": None,
            "evidence": "EM judgment — deliberately not computed",
            "route_on_fail": "commit and checkpoint the in-flight work, then continue it",
        },
    ]

    computed_failures = [c["id"] for c in conditions if c["passed"] is False]
    if not computed_failures:
        verdict = "computed-conditions-pass"
        route = "quick-wrap (pending condition 4)"
    elif computed_failures == ["c2"]:
        verdict = "review-owed"
        route = "scoped review, then wrap"
    else:
        verdict = "routed-out"
        route = "/workstream-complete"

    return {
        "conditions": conditions,
        "computed_failures": computed_failures,
        "verdict": verdict,
        "route": route,
    }


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


def _directives(sizing_drain: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The ceremony's unconditional CLI steps: d3, d4, d5.

    `sizing_drain` is the counters of the in-process terminal-sizing drain `brief()` ran
    (`workstream_complete.drain_terminal_sizings`); d5 carries them under `drain`.

    C5 (docs/plans/2026-08-20-the-close-ceremony-commits-what-the-session-wrote.md
    § C5): the former `safe-commit-offer` directive (step 1) is GONE from this list —
    being asked whether to commit was itself the defect (PM ruling), and an agent
    directive that may never actually run satisfies that ruling less completely than
    calling `commit_session_offer_async` in-process does. `brief()` now makes that call
    itself, before this function is invoked; see `_run_close_commit`. This function no
    longer emits any commit-shaped directive at all — do not re-add one.

    There is no `d2`: ids d3/d4/d5 are pinned by tests and skill text, so do not
    renumber. Sidecar reconciliation is a judgment point, not a directive.
    """
    directives: list[dict[str, Any]] = []
    directives.append(
        {
            "id": "d3",
            "cli": "regenerate-orientation-cache",
            "args": ["--invoker", "quick-wrap"],
            "already_satisfied": False,
            # Was `depends_on: "d1"` (the former `safe-commit-offer` directive).
            # C5 removed d1 in favor of an in-process call `brief()` makes
            # itself before this function runs — nothing left to depend on.
            "depends_on": None,
        }
    )
    # d4 — the terminal-handoff drain. PM ruling 2026-09-03 (coordinator-content-repo-em
    # memo `cross-repo/inbox/2026-09-03-coordinator-content-repo-em-close-verbs-must-emit-
    # a-terminal-handoff-drain-directive.md`): both close verbs MUST archive
    # completed batons out of `state/handoffs/` at resolution, reversing the
    # prior "the next ceremony sweeps it" doctrine that left the interval
    # unbounded. Unconditional, like `d3`, and for a stronger reason: the
    # drain files EVERY session's terminal residue, so gating it on whether
    # this quick-wrap had a baton of its own would skip the case the ruling
    # exists for. Last in the list so any stamp this ceremony performed has
    # landed before the sweep classifies. Builder owns the contract,
    # including why `already_satisfied` is permanently `False` and why no
    # `--dry-run` arg belongs here — this call site only overrides `id` to
    # this envelope's own positional-id scheme (`d4`), never hand-copies the
    # builder's dict shape (a hand-copy of this exact dict, differing only in
    # `id`, IS the defect this call site now avoids — see
    # `build_terminal_handoff_sweep_directive`'s own docstring).
    d4 = build_terminal_handoff_sweep_directive()
    d4["id"] = "d4"
    directives.append(d4)
    # d5 — the sizings sibling of d4's terminal-handoff drain (C3,
    # docs/plans/2026-09-03-close-verb-archival-stops-asking-for-wri.md).
    # `fleet.archive_terminal_sizings` (coordinator_core/ops/fleet/
    # archive_sizings.py) already existed but had no caller — this
    # directive, plus `sweep-terminal-sizings.py`, is that caller. After
    # d4 for the same reason d4 is last before it: every stamp this
    # ceremony performed must land before the sweep classifies. Same
    # builder-owns-the-contract discipline as d4 above — see
    # `build_terminal_sizing_sweep_directive`'s own docstring.
    d5 = build_terminal_sizing_sweep_directive()
    d5["id"] = "d5"
    if sizing_drain is not None:
        from coordinator_core.workstream_complete import apply_sizing_drain

        apply_sizing_drain(d5, sizing_drain)
    directives.append(d5)
    return directives


#: Run-bound leg that pays each quick-wrap directive; a plan-run close that ran the leg
#: discharges the directive. The close ledger's free-prose `discharged_by` is a different surface.
_DIRECTIVE_LEGS = {
    "d3": "orientation-refresh",
    "d4": "baton-drain",
    "d5": "baton-drain",
}


def _session_birth_floor(common_dir: Path, sid: str) -> float | None:
    """Session claim dir birth time (epoch seconds), or `None` when the platform has none."""
    from coordinator_core.ops.dispatch_emit.run_close import dir_birth_time

    return dir_birth_time(session_dir_for(common_dir, sid))


def _run_close_gate(
    root: Path, common_dir: Path, sid: str, directives: list[dict[str, Any]]
) -> dict[str, Any]:
    """Stamp `discharged_by` on `directives` and return `gates.run_close`.

    Never raises: a reader failure leaves every directive undischarged and reports
    `verdict: indeterminate`.
    """
    from coordinator_core.ops.dispatch_emit import run_close

    try:
        closes, unreadable = run_close.session_closes(
            root, sid, datetime.now().astimezone(), _session_birth_floor(common_dir, sid)
        )
        run_less = closes[0] if closes and closes[0].run_id.endswith(".md") else None
        payload = run_close.discharge(
            directives, lambda d: _DIRECTIVE_LEGS.get(str(d.get("id"))), closes,
            unreadable=unreadable,
        )
        payload["close_id"] = run_less.run_id if run_less is not None else None
    except Exception as exc:  # noqa: BLE001 — must never block brief()'s own computation
        for directive in directives:
            directive[run_close.DISCHARGED_BY_KEY] = None
        payload = {
            "applies": False, "run_ids": [], "outstanding": [], "discharged": {},
            "verdict": "indeterminate",
            "reason": f"run-close read raised {type(exc).__name__}: {exc}",
            "close_id": None,
        }
    return payload


def _judgment_points(
    sizings: dict[str, Any], diff: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every point routes through the shipped `judgment.py` builders.

    All three are UNTRUSTED-GATE points — they carry no `recommendation` by construction,
    because each asks for a fact this assembler genuinely cannot compute (is the work
    finished; is a peer's edit really theirs; is an ambiguous trailer trustworthy).
    Hand-building the dicts instead, as this module first did, produced a shape no other
    producer in the fleet emits — no `dispositions`, no `reason`, a dict `evidence` — and
    it slipped past `_emit` only because the one structural check there keys on
    `recommendation is not None`, which an absent key makes vacuously false. That is not
    conformance; it is bypassing the demotion mechanism every sibling goes through.

    Consumes the same bare-dict payload shape `session_terminal_sizings`/
    `session_diff_brightline`'s `value` field carries — never a raw DR-319 record; see
    `_entry_test`'s docstring for the same contract. A DEGRADED `terminal_sizings` or
    `fold_sidecars` fact is not this function's call site at all —
    `_degraded_probe_judgment_point` above and `brief()` below own that case, since
    neither fact has a slot in this function's fixed three points.
    """
    points: list[dict[str, Any]] = [
        build_untrusted_gate_judgment_point(
            id="j-work-finished",
            question="Is the work finished, with nothing in-flight for a successor?",
            dispositions=[
                build_disposition(
                    "finished",
                    guidance="Proceed with the checklist.",
                ),
                build_disposition(
                    "in-flight",
                    guidance=(
                        "Commit and checkpoint the in-flight work, then continue it."
                    ),
                ),
            ],
            evidence=(
                "Entry-test condition 4. No disk fact answers it: whether a successor "
                "is owed depends on intent this assembler cannot read."
            ),
            reason=(
                "Genuine EM discretion — the carve-out the computed-fact doctrine "
                "preserves. An assembler that guesses this has crossed from detecting "
                "into deciding."
            ),
        )
    ]

    dirty_terminal = [s for s in sizings.get("terminal", []) if s.get("dirty")]
    if dirty_terminal:
        points.append(
            build_untrusted_gate_judgment_point(
                id="j-dirty-terminal-sizing",
                question=(
                    "A terminal sizing-object carries uncommitted edits — archive it or "
                    "leave it?"
                ),
                dispositions=[
                    build_disposition(
                        "leave",
                        guidance=(
                            "Leave it. A git mv would sweep a live peer's in-flight "
                            "work into archive/."
                        ),
                    ),
                    build_disposition(
                        "archive",
                        guidance=(
                            "Only if the edits are this session's own and committed "
                            "first."
                        ),
                    ),
                ],
                evidence="; ".join(
                    f"{record['path']} ({record['status']})" for record in dirty_terminal
                ),
                reason=(
                    "Detecting the collision is mechanical; deciding whether the edits "
                    "are a live peer's is not."
                ),
            )
        )

    if not diff.get("trustworthy"):
        points.append(
            build_untrusted_gate_judgment_point(
                id="j-scoping-ambiguous",
                question=(
                    "Session-Id trailer scoping is ambiguous — are the diff counts this "
                    "session's own?"
                ),
                dispositions=[
                    build_disposition(
                        "supply-commit-set",
                        guidance=(
                            "Supply the commit set explicitly; the emitted counts may "
                            "include a peer's commits."
                        ),
                    ),
                    build_disposition(
                        "accept",
                        guidance=(
                            "Accept only if you can name why the trailer is reliable "
                            "here."
                        ),
                    ),
                ],
                evidence=f"scoping_method={diff.get('scoping_method')}",
                reason=(
                    "On a shared branch an ambiguous trailer means the counts may carry "
                    "a peer's commits; only the EM can say whether they do."
                ),
            )
        )
    return points


#: `close_ledger` entry status values. `"discharged"` means a landing artifact
#: was named; `"could-not-establish"` means the underlying close-gate leg was
#: degraded or untrustworthy and this function refuses to guess either "closed"
#: or "open" for it. There is deliberately no third value for "nothing to
#: report" — a leg with nothing to discharge (no memo actioned, no governing
#: plan) emits no entry at all rather than a manufactured null entry.
_LEDGER_DISCHARGED = "discharged"
_LEDGER_COULD_NOT_ESTABLISH = "could-not-establish"

#: Pushed verbatim into `brief()`'s narration, same pattern `sizing_assemble`'s
#: `next_move` and `plan_assemble`'s route segments already use in this repo:
#: one fact, once, no self-legitimacy, no override key
#: (docs/wiki/guard-messaging.md § Register). Module-level so tests can assert
#: on it directly rather than substring-matching the composed narration.
_CLOSE_LEDGER_NARRATION = (
    "close_ledger names what this session discharged — report it verbatim, "
    "not a composed residual/open-items list."
)


def _close_ledger(
    close_gate: dict[str, Any], *, install_clone: bool = False
) -> list[dict[str, Any]]:
    """Ledger entries for the session; see `_close_ledger_entries`.

    A session rooted in an install clone has no history to establish, so its
    could-not-establish rows collapse into one install-clone finding.
    """
    entries = _close_ledger_entries(close_gate)
    if not install_clone:
        return entries
    from coordinator_core.ops.ceremony.branch_resolution import INSTALL_CLONE_FINDING

    kept = [e for e in entries if e["status"] != _LEDGER_COULD_NOT_ESTABLISH]
    kept.append(
        {
            "item": "session root",
            "status": _LEDGER_COULD_NOT_ESTABLISH,
            "evidence": INSTALL_CLONE_FINDING,
        }
    )
    return kept


def _close_ledger_entries(close_gate: dict[str, Any]) -> list[dict[str, Any]]:
    """What this session DISCHARGED, named against its landing artifact —
    never a composed "still open" list (see module docstring's Negative-spec
    additions and the sizing object this module was built against,
    `state/sizings/2026-09-06-close-out-emits-what-is-discharged-so-th.yaml`).

    The failure this closes: an EM's close-out report re-opened two items this
    session had already discharged — one fixed by the very diff being
    reported, one already landed as a bug-backlog row. Doctrine already
    forbids composing a residual "still open" section (CLAUDE.md §
    Communication Style), but a rule the EM must remember is the wrong
    discharge point; this emits the facts mechanically instead.

    Three legs, each read off the SAME `close_gate` dict `brief()` already
    assembles (the raw DR-319 records, `governing_plan`'s `value` already
    carrying `terminal_write_owed` merged in by the time this is called):

      - `pickup_kind.value.actioned_memos` — one entry per actioned memo,
        named by its own recorded decision.
      - `governing_plan.value` — one entry naming the plan and its current
        status, when a plan is present. A plan's mere presence is not itself
        a discharge; the entry exists so the EM can cite the plan's own
        status as the landing artifact rather than re-describing plan state
        in prose.
      - `diff.value` — one entry naming the session's own commit range as the
        landing artifact for its code changes, when the diff read is both
        computed AND trustworthy (an ambiguous Session-Id trailer already
        raises `j-scoping-ambiguous`; this ledger does not repeat that
        judgment call as a false "discharged").

    DEGRADED/UNTRUSTWORTHY POSTURE (the honesty requirement this function
    exists to satisfy, same DR-319 § (c) discipline as the closed-fallback
    functions above): a degraded record or an untrustworthy diff produces an
    explicit `_LEDGER_COULD_NOT_ESTABLISH` entry naming which leg and why —
    never silent omission, which would read as "nothing was discharged here"
    and is the same class of false signal in the opposite direction.

    NEVER emits an "open"/"remaining" entry for anything — this function only
    knows what was discharged, not what remains, and inventing the latter
    from partial knowledge is the sizing object's other named failure mode.
    """
    entries: list[dict[str, Any]] = []

    pickup_record = close_gate["pickup_kind"]
    if pickup_record["degraded"]:
        entries.append(
            {
                "item": "memos actioned this session",
                "status": _LEDGER_COULD_NOT_ESTABLISH,
                "evidence": pickup_record["evidence"],
            }
        )
    else:
        for memo in pickup_record["value"].get("actioned_memos") or []:
            entries.append(
                {
                    "item": f"memo {memo.get('basename')}",
                    "status": _LEDGER_DISCHARGED,
                    "discharged_by": f"actioned this session, decision={memo.get('decision')!r}",
                }
            )

    plan_record = close_gate["governing_plan"]
    if plan_record["degraded"]:
        entries.append(
            {
                "item": "governing plan",
                "status": _LEDGER_COULD_NOT_ESTABLISH,
                "evidence": plan_record["evidence"],
            }
        )
    else:
        plan = plan_record["value"]
        if plan.get("present"):
            entries.append(
                {
                    "item": f"governing plan {plan.get('path') or plan.get('slug')}",
                    "status": _LEDGER_DISCHARGED,
                    "discharged_by": (
                        f"plan status={plan.get('status')!r}, "
                        f"terminal_write_owed={plan.get('terminal_write_owed')}"
                    ),
                }
            )

    diff_record = close_gate["diff"]
    if diff_record["degraded"]:
        entries.append(
            {
                "item": "session code changes",
                "status": _LEDGER_COULD_NOT_ESTABLISH,
                "evidence": diff_record["evidence"],
            }
        )
    else:
        diff = diff_record["value"]
        if not diff.get("trustworthy"):
            entries.append(
                {
                    "item": "session code changes",
                    "status": _LEDGER_COULD_NOT_ESTABLISH,
                    "evidence": (
                        f"scoping_method={diff.get('scoping_method')} is ambiguous — "
                        "commit attribution to this session is not trustworthy"
                    ),
                }
            )
        elif diff.get("commit_count"):
            entries.append(
                {
                    "item": "session code changes",
                    "status": _LEDGER_DISCHARGED,
                    "discharged_by": (
                        f"{diff.get('commit_count')} commit(s), "
                        f"sha_range={diff.get('sha_range')!r}, "
                        f"surface_count={diff.get('surface_count')}"
                    ),
                }
            )

    return entries


#: `state/sizings/` is itself under `_is_bookkeeping_path`'s `"state/"` prefix, so a
#: session that only touches its own sizing object never satisfies clause 5 on its own —
#: clause 5 needs a DIFFERENT path that is neither bookkeeping nor a planning artifact.
_SIZING_PATH_PREFIX = "state/sizings/"

#: Statuses `sizing.ship._handler` accepts as a shippable predecessor — mirrored here only
#: to pre-filter `draft` (clause 3's explicit exclusion: a `draft` sizing has no route
#: chosen yet, so nothing could have shipped off it, and it must never reach the handler
#: at all — reaching it would produce the same `MutateAbort` shape as a genuine refusal
#: like `declined`, which this step DOES want surfaced as a judgment point). Every other
#: status (`sized`, `routed`, `shipped`, `declined`, `superseded`, or an unrecognised
#: scalar) is handed to the handler, which is the single place that already knows how to
#: tell an idempotent no-op from a genuine refusal — duplicating that judgment here would
#: fork a second, divergent copy of `_handler`'s own predecessor-status table.
_SIZING_DRAFT_STATUS = "draft"

_SIZING_SHIP_FAILED_JP_ID = "j-dispatch-sizing-ship-failed"


def _sizing_ship_candidates(root: Path, session_paths: list[str]) -> list[str]:
    """Candidate rule clauses 1, 2, 4 (§ Design) — paths this close MAY attempt to ship.

    Clause 1 (repo-relative path under `state/sizings/`, in the session's committed-path
    set) is the caller's `session_paths` argument, already unioned from
    `close_gate.diff.value.touched_paths` and the close commit's `outcome.committed_paths`.
    Clause 2 (`route: dispatch`) and clause 4 (no `plan:` FK, or `plan: null`) are read
    directly off each candidate file — both are whole-document YAML (same shape
    `sizing_ship._validate_sizing_fm` already assumes), so `read_fm_field_unquoted` reads
    the raw file text unmodified, exactly as `sizing_ship.mutate` does for `status`.

    Clause 3 (`sized`/`routed`, `draft` excluded) is deliberately NOT filtered here — see
    `_SIZING_DRAFT_STATUS`'s comment above for why `draft` alone is pre-filtered inside
    this function while every other status is left to the handler itself.

    An unreadable candidate (removed between the commit and this read, or not valid
    UTF-8) is silently excluded — this function only proposes paths it could itself
    confirm are eligible; the handler is never asked to fail on a file this step already
    could not read.
    """
    candidates: list[str] = []
    for rel_path in sorted(set(p for p in session_paths if p.startswith(_SIZING_PATH_PREFIX))):
        abs_path = root / rel_path
        try:
            text = abs_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if read_fm_field_unquoted(text, "route") != "dispatch":
            continue
        status = read_fm_field_unquoted(text, "status")
        if status == _SIZING_DRAFT_STATUS:
            continue
        plan = read_fm_field_unquoted(text, "plan")
        if plan is not None and str(plan).strip().lower() not in ("", "null", "none"):
            continue
        candidates.append(rel_path)
    return candidates


def _ship_landed_dispatch_sizings(
    root: Path,
    session_paths: list[str],
    commit_outcome: dict[str, Any],
    *,
    sid: str | None = None,
) -> list[dict[str, Any]]:
    """§ Design's C1 step: ship this session's landed, plan-less, `dispatch`-routed
    sizing(s) at close, silent on success. Returns zero or one judgment point — never
    raises (see this module's Negative-spec C1 carve-out and `brief()`'s own fail-open
    wrapper around this call).

    Runs only when the close commit itself reports a non-`error` status with no
    `conflicted_paths` (if the close commit could not land the session's work, nothing
    is stamped) and only when at least one path in the session's committed-path set is
    neither a bookkeeping path nor a planning-artifact path (clause 5 — "work landed,
    not just ceremony exhaust or a plan/research doc"). Reuses `_is_bookkeeping_path`/
    `_is_planning_artifact_path` unchanged from `coverage.py`, the same pairing
    `ops.memo.surface_advisory._all_paper` already applies to a touched-path set.

    Every path the handler reports `applied: True` for is committed in ONE scoped
    `git.commit.commit_paths` call, trailer-applied via
    `git.commit_trailers.apply_missing_trailers` so the commit carries this session's
    Session-Id — the same in-process commit shape `ops.session.safe_commit_offer`
    already uses for C5's own carve-out. A handler refusal (declined/superseded), a
    handler exception, or a commit that fails for an already-applied candidate each
    append that path to the single `j-dispatch-sizing-ship-failed` judgment point
    this function ever emits — never more than one point, regardless of how many
    candidates failed.
    """
    if commit_outcome.get("status") == "error":
        return []
    if commit_outcome.get("conflicted_paths"):
        return []

    unique_paths = sorted(set(session_paths))
    if not unique_paths:
        return []

    has_landed_work = any(
        not _is_bookkeeping_path(p) and not _is_planning_artifact_path(p)
        for p in unique_paths
    )
    if not has_landed_work:
        return []

    candidates = _sizing_ship_candidates(root, unique_paths)
    if not candidates:
        return []

    shipped: list[str] = []
    failure_notes: list[str] = []

    for rel_path in candidates:
        try:
            result = _sizing_ship_handler({"sizing_path": rel_path}, repo_root=root)
        except Exception as exc:  # noqa: BLE001 — a handler crash must not raise into brief()
            failure_notes.append(f"{rel_path}: handler raised {type(exc).__name__}: {exc}")
            continue
        if result.get("exit_code") != 0:
            failure_notes.append(f"{rel_path}: {result.get('error')}")
        elif result.get("applied"):
            shipped.append(rel_path)
        # applied False, exit_code 0 — already shipped; idempotent no-op, no note.

    if shipped:
        message = apply_missing_trailers(
            "quick-wrap: ship dispatch-routed sizing(s)",
            root,
            shipped,
            session_id_override=sid,
        )
        try:
            commit_paths(root, shipped, message)
            if sid:
                try:
                    session_scope.release_committed_claims(sid, list(shipped), cwd=str(root))
                except Exception:  # noqa: BLE001 -- release is bookkeeping; the commit has landed
                    pass
        except CommitRefused as exc:
            failure_notes.append(
                f"commit refused for {', '.join(shipped)}: {exc}"
            )
        except Exception as exc:  # noqa: BLE001 — must never raise into brief()
            failure_notes.append(
                f"commit failed for {', '.join(shipped)}: {type(exc).__name__}: {exc}"
            )

    if not failure_notes:
        return []

    return [
        build_untrusted_gate_judgment_point(
            id=_SIZING_SHIP_FAILED_JP_ID,
            question=(
                "A plan-less dispatch sizing could not be shipped at close — resolve by hand?"
            ),
            dispositions=[
                build_disposition(
                    "resolved",
                    guidance="Stamp or reconcile the named sizing(s) by hand, then re-close.",
                ),
                build_disposition(
                    "leave",
                    guidance="Leave the sizing at its current status for now.",
                ),
            ],
            evidence="; ".join(failure_notes),
            reason=(
                "sizing.ship refused, raised, or its commit failed for at least one "
                "candidate this close could otherwise have shipped silently."
            ),
        )
    ]


def _run_close_commit(root: Path, sid: str) -> dict[str, Any]:
    """C5 (docs/plans/2026-08-20-the-close-ceremony-commits-what-the-session-
    wrote.md § C5): call C4's hardened `commit_session_offer_async` in-process
    instead of emitting `safe-commit-offer` as an agent directive that may
    never actually run. Engine-side and deterministic — no prompt, no EM
    decision, no doctrine the operator has to remember.

    Fail-open by construction: any exception here is swallowed into a
    synthesized `"error"`-status `CommitOfferReport` rather than raised into
    `brief()`'s own envelope computation — a failure inside this call must
    never prevent the close ceremony's own decision-object computation from
    completing (AC9's own "does not prevent the ceremony from completing").

    Residue (whatever this call could not attribute to this session) is
    returned unchanged inside the report and stays dirty on disk — the next
    session's own workstream-start dirty-tree read surfaces it structurally,
    without this module writing anywhere new for it (AC9's second half).
    """
    try:
        report = asyncio.run(commit_session_offer_async(sid, str(root)))
        return dict(report)
    except Exception as exc:  # noqa: BLE001 — must never block brief()'s own computation
        return {
            "session_id": sid,
            "groups": [],
            "excluded": [],
            "failed_groups": [],
            "dropped_groups": [],
            "residue": {},
            "outcome": {
                "status": "error",
                "detail": f"commit_session_offer_async raised {type(exc).__name__}: {exc}",
                "committed_paths": [],
                "conflicted_paths": [],
            },
        }


def _skipped_commit_report(sid: str) -> dict[str, Any]:
    """Synthesized report for a `brief(commit=False)` call — the default — which never
    attempts `_run_close_commit` at all.

    Distinct from that function's own `"error"`-status fallback: nothing here failed,
    the caller simply did not opt into the C5 carve-out. `"skipped"` keeps that
    distinction visible in `commit_outcome["status"]` rather than reusing `"empty"`,
    which already means "the commit ran and found nothing to commit."
    """
    return {
        "session_id": sid,
        "groups": [],
        "excluded": [],
        "failed_groups": [],
        "dropped_groups": [],
        "residue": {},
        "outcome": {
            "status": "skipped",
            "detail": "commit=False — this brief() call did not attempt the close commit.",
            "committed_paths": [],
            "conflicted_paths": [],
        },
    }


def _history_with_numstat(root: Path, history: Any) -> tuple[Any, str, str]:
    """(history, loc_skipped, doc_loc_skipped): own commits touching a code file get line counts
    from one `git log --no-walk`; doc-only own commits are not diffed (their blobs are the cost
    and no brightline axis reads them), which `doc_loc_skipped` names. A failed spawn returns the
    raw history with `loc_skipped`. Binary rows stay None, as in the full walk."""
    import dataclasses

    from coordinator_core.workstream_complete.session_history import FileChange

    own = history.own
    code = [
        c for c in own if any(session_facts._classify_path(f.path) == "code" for f in c.files)
    ]
    doc_note = (
        "gross_loc/doc_only_loc not computed: doc-only commits not diffed"
        if len(code) < len([c for c in own if c.files])
        else ""
    )
    if not code:
        return history, "", doc_note
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.quotepath=false", "log", "--no-walk=unsorted",
             "--stdin", "--numstat", "-M", "--format=%x1e%H"],
            input="".join(f"{c.sha}\n" for c in code), cwd=str(root), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=15,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return history, "loc not computed: numstat spawn failed", ""
    if proc.returncode != 0:
        return history, f"loc not computed: numstat exit {proc.returncode}", ""

    counts: dict[str, list[tuple[int | None, int | None]]] = {}
    for chunk in proc.stdout.replace("\r\n", "\n").split("\x1e")[1:]:
        sha, _, body = chunk.partition("\n")
        rows: list[tuple[int | None, int | None]] = []
        for line in body.split("\n"):
            if line and line[0] in "0123456789-" and line.count("\t") >= 2:
                a, d, _ = line.split("\t", 2)
                rows.append((None if a == "-" else int(a), None if d == "-" else int(d)))
        counts[sha.strip()] = rows

    by_sha = {}
    for c in code:
        rows = counts.get(c.sha, [])
        by_sha[c.sha] = dataclasses.replace(c, files=tuple(
            FileChange(f.path, f.status, *(rows[i] if i < len(rows) else (None, None)))
            for i, f in enumerate(c.files)
        ))
    window = tuple(by_sha.get(c.sha, c) for c in history.window)
    return dataclasses.replace(history, window=window), "", doc_note


def brief(worktree_root: Path | None = None, *, commit: bool = False) -> dict[str, Any]:
    """Compute `/quick-wrap`'s decision object. READ-ONLY unless `commit=True`, C5's
    named carve-out (`_run_close_commit`, see module docstring "CALLER-OPT-IN" section)
    — that call commits this session's own claimed dirty paths in-process before the
    envelope is emitted. Defaults to `False` so a direct/probe call matches every sibling
    assembler's `brief()`; `main()` below is the one caller that passes `commit=True`,
    reached only through the real `quick-wrap-assemble brief` CLI invocation.

    Reads all five close-gate facts off `coordinator_core.session.session_facts`
    (DR-323's cutover, chunk C7 — see module docstring). Each DR-319 record's `value`
    is unwrapped for `_entry_test`/`_judgment_points`/`_directives`, which still consume
    the same bare-dict payload shape as before this cutover; a degraded record has no
    `value` to unwrap, so it is threaded through the closed-fallback/judgment-point
    mechanism instead (module docstring, "DEGRADED-FACT POSTURE") rather than read via
    a bare `.get("value")` that would silently resolve to `None`. `close_gate` itself
    carries the raw DR-319 record for each fact — `source`/`collision`/`degraded`
    travel to this ceremony's own consumers rather than being discarded here.

    Mints one `invocation_id` (`telemetry.op_latency.new_correlation_id`) per call
    and threads it to every one of the five facts below, so their `fact_span` rows
    are joinable into a single per-ceremony aggregate at read time instead of
    collapsing to this session's `sid` across every `brief()` call it makes —
    `record_fact_span`'s own docstring, and
    `state/bug-backlog/2026-08-27-fact-span-rows-cannot-yield-a-per-ceremo-d9be470c2039.yaml`.
    """
    root, common_dir, sid = _resolve_session(worktree_root)
    invocation_id = new_correlation_id()
    from coordinator_core.workstream_complete.session_history import read_session_history

    history = read_session_history(root, sid, numstat=False)
    loc_skipped = doc_loc_skipped = ""
    if history.resolved:
        raw_breaches = session_facts.raw_brightline_breaches(history)
        if raw_breaches:
            loc_skipped = "loc not computed: already over brightline on " + ", ".join(raw_breaches)
        else:
            history, loc_skipped, doc_loc_skipped = _history_with_numstat(root, history)
    dirty = session_facts._dirty_paths(root)

    pickup_kind_record = session_facts.session_pickup_kind(
        root, common_dir, sid, invocation_id=invocation_id
    )
    governing_plan_record = session_facts.session_governing_plan(
        root, common_dir, sid, dirty=dirty, invocation_id=invocation_id
    )
    diff_record = session_facts.session_diff_brightline(
        root, common_dir, sid, history, invocation_id=invocation_id, loc_skipped=loc_skipped,
        doc_loc_skipped=doc_loc_skipped,
    )
    sizings_record = session_facts.session_terminal_sizings(
        root, dirty=dirty, invocation_id=invocation_id
    )
    fold_record = session_facts.session_fold_sidecars(
        root, dirty=dirty, invocation_id=invocation_id
    )

    pickup_kind = (
        pickup_kind_record["value"]
        if not pickup_kind_record["degraded"]
        else _closed_pickup_kind()
    )
    governing_plan = (
        governing_plan_record["value"]
        if not governing_plan_record["degraded"]
        else _closed_governing_plan()
    )
    diff = diff_record["value"] if not diff_record["degraded"] else _closed_diff()
    if not diff_record["degraded"]:
        uncommitted = _uncommitted_at_gate(root, dirty)
        if uncommitted is not None:
            diff = _closed_diff_uncommitted(uncommitted)
    sizings = (
        sizings_record["value"]
        if not sizings_record["degraded"]
        else {"scanned": 0, "terminal": [], "non_terminal_count": 0}
    )
    entry_test = _entry_test(pickup_kind, governing_plan, diff, root)

    # `terminal_write_owed` rides INSIDE the `governing_plan` record's own `value`,
    # which is where the memo asked for it (`close_gate.governing_plan.
    # terminal_write_owed`) and the only place it reads as a property OF THE PLAN
    # rather than a sixth independent close-gate probe. Added to the record's value
    # rather than beside it so a consumer that already destructures
    # `close_gate.governing_plan` gets it without learning a new key path.
    #
    # Mutating a copy, never `governing_plan_record["value"]` in place: that dict is
    # `session_facts.session_governing_plan`'s own return, and this module must not
    # write a computed field back into a FACT another caller may hold a reference to.
    governing_plan_record = dict(governing_plan_record)
    governing_plan_record["value"] = {
        **governing_plan,
        "terminal_write_owed": _terminal_write_owed(governing_plan),
    }

    close_gate = {
        "pickup_kind": pickup_kind_record,
        "governing_plan": governing_plan_record,
        "diff": diff_record,
        "terminal_sizings": sizings_record,
        "fold_sidecars": fold_record,
    }

    judgment_points = _judgment_points(sizings, diff)
    if sizings_record["degraded"]:
        judgment_points.append(
            _degraded_probe_judgment_point(
                "j-terminal-sizings-degraded",
                "The terminal sizing-object scan",
                sizings_record["evidence"],
            )
        )
    if fold_record["degraded"]:
        judgment_points.append(
            _degraded_probe_judgment_point(
                "j-fold-sidecars-degraded",
                "The fold-execution-record sidecar scan",
                fold_record["evidence"],
            )
        )

    divergence = collect_diverged_sidecars(root, sid)
    if divergence["degraded"]:
        judgment_points.append(
            _degraded_probe_judgment_point(
                "j-diverged-sidecars-degraded",
                "The run-report divergence scan",
                divergence["evidence"],
            )
        )
    else:
        diverged_point = diverged_sidecars_judgment_point(divergence["entries"])
        if diverged_point is not None:
            judgment_points.append(diverged_point)

    from coordinator_core.repo_standing import is_install_clone

    close_ledger = _close_ledger(close_gate, install_clone=is_install_clone(root))

    failures = entry_test["computed_failures"]
    if not failures:
        narration = (
            "Entry-test conditions 1-3 pass on computed fields; condition 4 is yours. "
            f"Session diff: {diff['novel_loc']} novel LOC across "
            f"{diff['novel_commit_count']} novel commit(s) "
            f"(of {diff['commit_count']} total), {diff['novel_surface_count']} "
            f"novel surface(s)."
        )
    else:
        narration = (
            f"Entry test fails on {', '.join(failures)} — {entry_test['route']}. "
            "This is a routing verdict, not an error."
        )
    narration += " " + _CLOSE_LEDGER_NARRATION

    commit_report = _run_close_commit(root, sid) if commit else _skipped_commit_report(sid)
    commit_outcome = dict(commit_report.get("outcome") or {})
    commit_outcome["residue"] = commit_report.get("residue") or {}

    if commit:
        session_paths = sorted(
            set(diff.get("touched_paths") or [])
            | set(commit_outcome.get("committed_paths") or [])
        )
        try:
            judgment_points.extend(
                _ship_landed_dispatch_sizings(
                    root, session_paths, commit_outcome, sid=sid
                )
            )
        except Exception as exc:  # noqa: BLE001 — must never block brief()'s own computation
            judgment_points.append(
                build_untrusted_gate_judgment_point(
                    id=_SIZING_SHIP_FAILED_JP_ID,
                    question=(
                        "A plan-less dispatch sizing could not be shipped at close — "
                        "resolve by hand?"
                    ),
                    dispositions=[
                        build_disposition(
                            "resolved",
                            guidance="Stamp or reconcile the affected sizing(s) by hand, then re-close.",
                        ),
                        build_disposition(
                            "leave",
                            guidance="Leave the sizing(s) at their current status for now.",
                        ),
                    ],
                    evidence=f"_ship_landed_dispatch_sizings raised {type(exc).__name__}: {exc}",
                    reason="The sizing-ship step itself raised rather than returning cleanly.",
                )
            )

    sizing_drain = None
    if commit:
        from coordinator_core.workstream_complete import drain_terminal_sizings

        sizing_drain = drain_terminal_sizings(root)
    directives = _directives(sizing_drain)
    run_close_gate = _run_close_gate(root, common_dir, sid, directives)

    envelope = build_envelope(
        artifact={"session_id": sid, "worktree_root": str(root), "ceremony": "quick-wrap"},
        preflight={},
        gates={
            "close_gate": close_gate,
            "entry_test": entry_test,
            "commit_outcome": commit_outcome,
            "run_close": run_close_gate,
        },
        directives=directives,
        judgment_points=judgment_points,
        decisions={"close_ledger": close_ledger},
        narration=narration,
        next_move=entry_test["route"],
    )
    _print_commits_into_baton(root, sid, history)
    return dict(_emit(envelope))


def _print_commits_into_baton(root: Path, sid: str, history: Any) -> None:
    """C5 (docs/plans/2026-08-18-a-session-always-has-a-baton.md § C5, part
    b): merge this session's attributed commit shas (``history.own``, the
    brief's single floor..head read) into the session's baton
    record (``session_baton.store.merge_baton`` — dedup-extends, never
    replaces).

    Compatible with ``brief()``'s own READ-ONLY contract: that docstring
    means "mutates no TRACKED-tree state" (handoffs, plans — the Tier-B
    stateless-computation guarantee); the session baton is the ephemeral,
    ``.coordinator-local/coordinator-sessions/<sid>/`` -scoped advisory record C1
    establishes, already written unconditionally on every session's first
    prompt (``session_baton_mint``) — a second, best-effort merge here adds
    no new mutation SURFACE, only more complete data on an existing one.

    Fail-open: any resolution/write failure is swallowed — an advisory
    record must never block `/quick-wrap`'s own decision-object computation
    (mirrors `session_baton.store`'s own fail-open posture throughout).
    """
    if not sid:
        return
    shas = [c.sha for c in history.own]
    if not shas:
        return
    try:
        merge_baton(sid, cwd=str(root), commits=shas)
    except Exception:  # noqa: BLE001 — advisory write must never raise into brief()
        pass


def _usage(stream: Any = None) -> int:
    print("usage: quick-wrap-assemble brief", file=stream or sys.stderr)
    return int(QuickWrapExitCode.USAGE)


def main(argv: list[str]) -> int:
    """`quick-wrap-assemble brief` CLI entrypoint."""
    if argv[:1] and argv[0] in ("--help", "-h"):
        _usage(stream=sys.stdout)
        return int(QuickWrapExitCode.SUCCESS)

    if not argv or argv[0] != "brief":
        return _usage()

    if argv[1:]:
        print(
            f"quick-wrap-assemble: unrecognized argument {argv[1]!r}",
            file=sys.stderr,
        )
        return _usage()

    try:
        decision_object = brief(commit=True)
    except RuntimeError as exc:
        print(f"quick-wrap-assemble: {exc}", file=sys.stderr)
        return int(QuickWrapExitCode.TRANSPORT)

    print(json.dumps(decision_object, indent=2, sort_keys=True))
    return int(QuickWrapExitCode.SUCCESS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
