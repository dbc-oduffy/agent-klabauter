"""
coordinator_core.ops.deliverable_cascade — JSON-RPC "deliverable.cascade_terminal" operation.

Purpose: the SHARED, addressable cascade mechanism PM rulings R1/R1a call for — a plan
reaching `status: implemented` (or, later, C6b's second trigger: a handoff concluding
terminally-positive) advances every LIVE handoff joined to it by `deliverable_id`, in the
same operation, with zero additional EM-facing steps. This is the ONE implementation both
triggers call; per Addendum Q4, its home is `coordinator_core/ops/` (not a helper inside
`archive_stamp.py` or `plan_status_transition.py`) precisely so C6b (`post_commit_tail`) and
this chunk's trigger (`plan_status_transition.main()`, after a successful non-no-op flip) both
route through ONE addressable op — AC6i's idempotency/no-re-entry guarantee only holds when
there is exactly one entrypoint, not two implementations that happen to agree.

Delivers: AC6, AC6c, AC6e, AC6h, AC6g (row depth composed from the sibling
module `coordinator_core.ops.cascade_baton_rows` — see that module's own
docstring for the row-level join/write mechanism; this module's role in
AC6g is only to call it once per advanced candidate and fold its result
into this op's own response and provenance).
Spec backlink: pln-terminal-state-propagation-giv-c85539 § C6 (R1, R1a)

Join key: `deliverable_id`, matched against each live handoff's own frontmatter field —
NEVER the `plan:` pointer (1 of 80 live handoffs carries it; C12 retires it). The join is
plain string-equality on `deliverable_id`.

Second target kind (C2, this chunk): a CLOSED kind-descriptor (`_KindDescriptor`,
`_KIND_DESCRIPTORS`) parameterises `_collect_live_candidates_for_kind` over corpus dir,
record reader, lifecycle field/terminal-value set, validator schema, and the
DR-263 predicate-leg policy table. Two kinds are registered: `handoff`
(default, this section's description, byte-for-byte unchanged) and `sizing`
(`state/sizings/*.yaml`, whole-document YAML, `status`/`{"shipped"}` in place
of `deployment_state`/HANDOFF_TERMINAL_DEPLOYMENT). An unregistered kind name
raises (AC5), never degrades to an empty candidate set. This chunk wires the
descriptor and the read side only — C3 owns the sizing kind's per-target
write side, dispatched internally behind this SAME entrypoint (AC4, never a
second `register_op`). See `docs/plans/2026-08-10-sizing-objects-join-the-deliverable-spine.md`
§ C2 for the full spec, including AC6a's unreadable-record handling below.

Candidate surface (handoff kind): `state/handoffs/*.md` and `state/handoffs/YYYY-MM/*.md` ONLY (live corpus, never `archive/`) — mirrors
`handoff_transition._resolve_path`'s own containment discipline (mutation verbs are live-only;
archived handoffs are out of scope for a mutation verb by long-standing convention, see
docs/problems/2026-07-08-op-family-path-containment-investigation.md § 4). A candidate is
"still advertising its work as live" when its `deployment_state` is NOT a member of
`lifecycle_constants.HANDOFF_TERMINAL_DEPLOYMENT`.

Per-target predicate (AC6h) — evaluated on EVERY candidate BEFORE any write is attempted,
closing the gap Anti-scope/R1 name: DR-217's discriminator is evaluated on the node that
itself transitions; this cascade fans OUT from a transitioning plan to a query-selected set,
so none of DR-217's three conjuncts is knowable from the plan's own transition — each is read
off the candidate itself, here:
  (a) claimed by a live session? — `claimed_by`/`consumed_by` (dual-vocab) resolved against
      `coordinator_core.liveness.resolve_live_session_ids()`, mirroring the established
      `archive_handoffs._is_terminal` consumed_by-liveness fallback idiom.
  (b) has a live successor/continuation? — composes the existing `handoff.has_live_children`
      resolver in-process (never re-derives reverse-membership) with THIS candidate as the
      query. `referenced=True` (exit_code 0) or an indeterminate/fail-closed read (exit_code 2)
      both refuse — an ambiguous "cannot tell" answer is never treated as a green light.
  (c) is its own work-state consistent with terminal? — `deployment_state` must be one of
      `{"ready_to_fire", "in_flight"}`. `awaiting_gate` is live-but-blocked-on-something-else,
      not "simply idle and safe to close" — it fails this leg and is named, not flipped.

Any leg failing REFUSES the candidate — named in the result's `refused` list, never silently
dropped, and no write of any kind is attempted for it (AC6h — "rather than flipping it").

Fixpoint iteration (chain convergence) — `_handler` re-runs the candidate loop while the
PREVIOUS pass advanced (or found already-advanced) at least one candidate, bounded at
`len(candidates)` passes (a chain of N candidates can never need more than N passes to fully
drain; the bound is a write-safety property, not a nicety). This exists because leg (b) is
evaluated once per candidate per SINGLE pass over the whole batch — on a chain A -> B sharing
one `deliverable_id` where both are live and B names A as predecessor, a single pass judges A
against B while B is still (from disk's point of view) live, refusing A in the same pass B
itself clears and advances. Iterating lets a later pass re-judge A once B is no longer a
candidate.

Re-judging A is NOT enough on its own, however: `handoff.has_live_children`'s own liveness
definition for a referencing child is keyed off that child's `status` frontmatter field
(`archival._is_terminal_or_archived_child`) — `_advance_one` below deliberately leaves `status`
untouched when it flips a candidate's `deployment_state` to `shipped` (see `build_ship_mutate`'s
own "status untouched" contract). Re-reading B fresh off disk on pass 2 therefore does NOT, by
itself, make leg (b) see B as gone — verified empirically: advancing B and then re-querying
`handoff.has_live_children` for A, with no other change, still returns `referenced=True`. Leg
(b) is NOT weakened to fix this (its `exit_code != 0` fail-closed arm, and its behaviour for any
successor NOT advanced by this same run, are both untouched) — instead, `_handler` accumulates
the resolved paths of every candidate THIS RUN has itself advanced (or found already-advanced)
and threads them through `_predicate_refusal`'s `exclude_children_check` param into
`handoff.has_live_children`'s own `exclude` param (an existing, documented scan-set-adjustment
knob, not a new backdoor) on every subsequent pass. This is scoped strictly to paths this same
invocation itself just proved terminal via its own authoritative `deployment_state` write — a
genuinely live successor sitting elsewhere on disk, or a successor some OTHER process advanced
outside this run, is never excluded and leg (b) still refuses on it exactly as before.

Write (only for a candidate that clears all three legs): reuses the SAME established
primitives every other terminal-ship path in this repo already composes — never re-derives
shipped_in resolution or the deployment_state flip:
  1. `archive_stamp.resolve_source_ship_sha(source_path, not_after=advanced_at)`, tried
     FIRST (2026-08-04) — the commit that landed the artifact whose terminal transition
     FIRED this cascade (the plan that reached `status: implemented`, or the terminal
     handoff C6b's trigger names) is honest, already-known evidence, stamped via
     `stamp_shipped_in(kind="ship-commit", sha=<that commit>)`. Only when this yields
     nothing does resolution fall back to:
  2. `archive_stamp.stamp_shipped_in(kind="scope-derived", allow_branch_tip_fallback=False,
     not_after=advanced_at)` — Position A self-derivation from the candidate's own
     `scope:` paths, guarded against an implausible (postdating-the-trigger) match by the
     same `not_after` param. A genuine no-commit-found result from EITHER leg is NOT an
     error (existing established contract) — it REFUSES this candidate (named: "no commit
     evidence resolvable for shipped_in") rather than flipping a handoff to `shipped` with
     no `shipped_in`, which the schema's post-cutoff cross-field rule
     (`_cf_shipped_in_required`) would reject anyway. See `_advance_one`'s own docstring
     for why source-first, never the reverse.
  3. `handoff_transition.build_ship_mutate` — the SAME mutate closure `_ship` itself calls,
     composed here (not re-invented) inside ONE extra `locked_rmw` pass that ALSO stamps this
     cascade's own provenance fields (`advanced_by`, `advanced_at`) atomically with the
     deployment_state flip — AC6e's provenance is written in the SAME write as the flip it
     describes, not a second racing write.
  4. Commit (C2, 2026-08-14): every candidate this run itself advanced (both the handoff and
     sizing per-target writes) is a `locked_rmw` write to the worktree ONLY — steps 1-3 above
     never touch git. `_handler` accumulates the resolved paths of every `advanced` entry and
     commits exactly that set, once, via `git.commit.commit_paths` (`_commit_mutated_paths`),
     before returning. This is the substitute committer the negative-spec below never named:
     an uncommitted terminal write here is simultaneously too-terminal for the closers
     (`promote_shipped_in_flight_stubs`/`handoff.close_origin_stub`, both of which exclude a
     terminal `deployment_state`) and not-terminal-enough for the archiver (the disk/HEAD
     drift guard in `ops/fleet/_common.py` refuses on an uncommitted mutation).

Idempotency/no-re-entry (AC6i): falls out of construction, not extra bookkeeping. A second
invocation over the same join-closure re-scans state/handoffs/ and finds every
previously-advanced candidate now `deployment_state:shipped` — i.e. no longer live — so it is
excluded from the candidate set before the predicate even runs; nothing is re-evaluated, nothing
is re-written. This op never calls itself and never re-invokes the cascade recursively on an
artifact it just advanced — re-entrancy across the TWO triggers (this chunk's plan trigger and
C6b's handoff trigger) is a property of trigger wiring, not of this op, and is C6b's to satisfy
by calling through this same entrypoint rather than duplicating it.

Failure posture (per C6's body, mirroring C2's "pairs_resolved=0 is never silent" discipline):
a cascade that resolves NO downstream artifact — zero candidates matched, OR candidates matched
but every one refused — is the C2 case, not success. `exit_code` is 1 whenever `advanced` is
empty, with `message` naming the deliverable_id and (when candidates existed) every refusal
already present in `refused`. A successful cascade with at least one advanced artifact is
`exit_code: 0` even when SOME candidates were refused — refusal-of-some is a correct, named
outcome per AC6h, not a failure of the cascade as a whole.

Self-registration: importing this module calls register_op("deliverable.cascade_terminal") as
a side-effect. Add this module to coordinator_core/ops/__init__.py's eager-import table to
trigger registration at start_server() time (done in this same chunk).

Negative-spec:
  - Does NOT widen `close_out_and_stamp`'s `stage_paths` — this op's writes are its own,
    reached from `plan_status_transition.main()` directly, never from `close_out_and_stamp`.
  - Does NOT touch `docs/plans/*.md` — the plan whose stamp fired this cascade is read
    (`deliverable_id` is supplied by the caller as a param, never re-derived from the plan file
    here) but never written by this op.
  - Does NOT scan `archive/handoffs/` — mutation targets are live-only (see Candidate surface
    above); a candidate that has already been archived is, by construction, no longer
    advertising its work as live and is outside this op's join surface.
  - Does NOT build a decision-record artifact or any confirmation step (R1a's anchor) — the
    caller's stamp IS the decision; this op is pure bookkeeping fan-out.
  - AC6g's baton-row depth (rows inside a roadmap-baton handoff's own body, joined via
    `_determine_shipped`/`_committed_chunk_ids`) IS implemented, but not IN this module — see
    `coordinator_core.ops.cascade_baton_rows.resolve_baton_rows`, called once per advanced
    candidate below (§ JSON-RPC handler). This module never re-derives that join itself.
  - Does NOT implement AC6f's retraction (C6d) or the second trigger's wiring into
    `post_commit_tail` (C6b) — both are explicitly out of this chunk's scope and are named as
    depending on THIS op's provenance shape (AC6e) rather than re-deriving it.
"""

from __future__ import annotations

import dataclasses
import datetime
import os
import re
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional

import yaml

from coordinator_core.claim_state import resolve_claim_state
from coordinator_core.dag import _read_meta
from coordinator_core.frontmatter.baton_class import SPINOFF_KINDS, is_spinoff_kind
from coordinator_core.frontmatter.primitives import (
    insert_fm_field,
    read_fm_field,
    read_fm_field_unquoted,
    rebuild,
    replace_fm_field,
    split_frontmatter,
)
from coordinator_core.git.commit import (
    CommitRefused,
    FilterUnsupported,
    commit_paths,
    hash_worktree_blobs_via_spawn,
)
from coordinator_core.git.commit_trailers import apply_missing_trailers
from coordinator_core.git.index_write import IndexStaleAfterCommit, IndexWriteError
from coordinator_core.frontmatter.schema_validate import (
    format_validation_errors,
    validate_frontmatter,
)
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle_constants import HANDOFF_TERMINAL_DEPLOYMENT
from coordinator_core.liveness import resolve_live_session_ids
from coordinator_core.ops import requirement_register
from coordinator_core.session.output_tree_layout import is_month_dir, iter_entries
from coordinator_core.ops.cascade_baton_rows import resolve_baton_rows
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.fleet._common import main_worktree_root

# Vendored handoff schema path — same file every other handoff-mutating op in this
# package validates against; each mutating module keeps its own local copy of this
# constant by established convention (see e.g. ops/handoff_transition.py) rather than
# importing another module's private symbol.
_SCHEMA_PATH: Path = (
    Path(__file__).parent.parent / "frontmatter" / "schemas" / "handoff.schema.json"
)

_LIVE_DEPLOYMENT_STATES = frozenset({"ready_to_fire", "in_flight"})

# Leg (d)'s excluded-kind set, owned by `baton_class.SPINOFF_KINDS`; the name
# stays because test_handoff_transition_unclaim pins it against the backstop's set.
_SPINOFF_KINDS: FrozenSet[str] = SPINOFF_KINDS

# Vendored sizing-object schema path — the sizing kind's own validator, mirroring
# `_SCHEMA_PATH` above's per-module-local-copy convention. x-schema-version 1.8.0
# carries `deliverable_id`, the reverse `plan` FK, and `shipped` in `status.enum`
# (vendored C0, docs/plans/2026-08-10-sizing-objects-join-the-deliverable-spine.md).
_SIZING_SCHEMA_PATH: Path = (
    Path(__file__).parent.parent / "frontmatter" / "schemas" / "sizing-object.schema.json"
)

# Sizing kind's terminal-value set (leg (c) / lifecycle-field parameterisation) —
# `shipped` and `declined` are BOTH terminal (nothing further can advance either
# one); `superseded` means a different fact ("replaced by a later sizing for the
# same intent"), never "this shipped" or "this was declined". `declined` was added
# 2026-08-10 (docs/plans/2026-08-10-a-terminal-status-for-a-declined-sizing.md
# § C2): a declined sizing must be excluded from this cascade's live-candidate
# collection the same way `shipped` already is — it is done, by refusal rather
# than delivery, and this cascade's job (advancing a candidate to `shipped` when
# its deliverable ships) has nothing to do to it. Leaving it out of this set
# would still be caught by leg (c)'s `_SIZING_LIVE_STATUS` check below (refused,
# not silently flipped), but folding it in HERE is the more honest shape: a
# declined sizing was never a live candidate for this cascade in the first
# place, not a live one that happens to fail a downstream leg.
# This file's own hand-copy
# mirror is `coordinator/bin/coordinator-doc-new.py::_SIZING_TERMINAL_STATUSES`
# (plural). Not consolidated (EM-adjudicated) — but a future editor of
# either set should check the other before assuming parity; as of this
# comment they have already drifted (this set includes `declined`, the
# mirror does not).
_SIZING_TERMINAL_STATUS: FrozenSet[str] = frozenset({"shipped", "declined"})

# Leg (c)'s POSITIVE live-set for the sizing
# kind. `draft`/`superseded` are excluded deliberately: `draft` has no route
# chosen yet (nothing downstream to be consistent WITH), and `superseded`
# names a different fact than "still live" per `_SIZING_TERMINAL_STATUS`'s
# own comment — flipping either straight to `shipped` on a plan-trigger
# cascade would be exactly the "own work-state not consistent with terminal"
# case leg (c) exists to catch.
_SIZING_LIVE_STATUS: FrozenSet[str] = frozenset({"sized", "routed"})


def _validate_fm(fm_text: str) -> list:
    """Parse fm_text as YAML and validate against the vendored handoff schema.

    Mirrors handoff_transition._validate_fm's contract exactly (own local copy per
    this package's established per-module convention).
    """
    try:
        fm_dict = yaml.safe_load(fm_text) or {}
    except Exception as exc:  # noqa: BLE001
        return [{"field": "(parse)", "error": f"YAML parse error in frontmatter: {exc}", "hint": ""}]
    return validate_frontmatter(fm_dict, _SCHEMA_PATH)


def _validate_sizing_fm(fm_text: str) -> list:
    """Parse fm_text as YAML and validate against the vendored sizing-object schema.

    Mirrors `_validate_fm`'s contract exactly, against `_SIZING_SCHEMA_PATH`
    instead of `_SCHEMA_PATH` — the sizing kind's own local copy of the same
    per-module validate-before-write discipline every mutating op in this
    package follows (C3).
    """
    try:
        fm_dict = yaml.safe_load(fm_text) or {}
    except Exception as exc:  # noqa: BLE001
        return [{"field": "(parse)", "error": f"YAML parse error in frontmatter: {exc}", "hint": ""}]
    return validate_frontmatter(fm_dict, _SIZING_SCHEMA_PATH)


def _read_sizing_meta(file_path: str) -> dict:
    """Whole-document YAML reader for `state/sizings/*.yaml` records.

    Unlike `_read_meta` (`coordinator_core.dag`), which parses `---`-delimited
    frontmatter out of a `.md` file and returns `{}` — NOT an error — on a
    whole-document YAML file (see module docstring "Measured in the spike"), a
    sizing-object IS the entire document with no fences. This reader RAISES on
    a parse failure or a non-mapping result rather than swallowing it, so
    `_collect_live_candidates_for_kind`'s sizing-kind path (AC6a) can route the failure
    into `scan_incomplete`/`unreadable` instead of a silent empty-candidate
    zero — the same silent-zero-match hazard the spike measured, reached by a
    different door (a malformed record, not a wrong `base_dir`).
    """
    text = Path(file_path).read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"sizing-object at {file_path} did not parse to a YAML mapping")
    return parsed


# ---------------------------------------------------------------------------
# Kind descriptor (AC5, AC6, AC6a, AC11) — the CLOSED, per-target-kind shape
# `_collect_live_candidates_for_kind` (this chunk) and C3's per-kind write sides key
# off. Per the plan's own restated shape (§ "Restating the shape honestly"),
# this is THREE things, not two: the corpus/reader/lifecycle-field shape the
# read side parameterises over, PLUS a predicate-leg POLICY TABLE (AC11) —
# each leg entry drawn from a CLOSED vocabulary, `applies` or
# `exempt(reason: str)` only, never a callable or kind-specific branch logic.
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _PredicateLeg:
    """One DR-263 predicate leg's disposition for a kind — closed vocabulary:
    `applies` (evaluated normally) or `exempt(reason)` (short-circuited to
    pass, with the exemption recorded here rather than by silent omission).
    Never a callable, never kind-specific branch logic (per the plan body).
    """

    applies: bool
    reason: str = ""


@dataclasses.dataclass(frozen=True)
class _KindDescriptor:
    """Closed per-kind shape: corpus dir, record reader, lifecycle field,
    terminal-value set, validator schema path, and the DR-263 predicate-leg
    policy table (AC11). `strict_unreadable=False` preserves the handoff
    kind's existing swallow-and-continue read behaviour BYTE-FOR-BYTE (the
    plan body's own bar); `strict_unreadable=True` is the sizing kind's AC6a
    behaviour — an unreadable/unparseable record routes into
    `scan_incomplete`/`unreadable` instead of a clean, silent zero.
    """

    name: str
    corpus_subdir: str  # relative to the worktree root, e.g. "state/handoffs"
    suffix: str  # e.g. ".md" or ".yaml"
    reader: Callable[[str], dict]
    lifecycle_field: str
    terminal_values: FrozenSet[str]
    # Leg (c) needs a POSITIVE live-set check,
    # distinct from `terminal_values`. `terminal_values` alone degenerates
    # leg (c) into a re-test of `_collect_live_candidates_for_kind`'s own
    # exclusion filter (which already dropped every terminal record before
    # leg (c) ever runs) — the plan's claim that terminal_values "doubles as
    # leg (c)'s live-set" is false for any kind with intermediate non-live
    # states (e.g. sizing's `superseded`, which is not terminal but is also
    # not live). `live_values` names the states leg (c) treats as still
    # live-and-consistent; anything else refuses.
    live_values: FrozenSet[str]
    schema_path: Path
    strict_unreadable: bool
    predicate_legs: Dict[str, _PredicateLeg]  # keys: "a", "b", "c", "d"


_HANDOFF_KIND = _KindDescriptor(
    name="handoff",
    corpus_subdir="state/handoffs",
    suffix=".md",
    reader=lambda p: _read_meta(p),
    lifecycle_field="deployment_state",
    terminal_values=HANDOFF_TERMINAL_DEPLOYMENT,
    live_values=_LIVE_DEPLOYMENT_STATES,
    schema_path=_SCHEMA_PATH,
    strict_unreadable=False,
    predicate_legs={
        "a": _PredicateLeg(applies=True),
        "b": _PredicateLeg(applies=True),
        "c": _PredicateLeg(applies=True),
        "d": _PredicateLeg(applies=True),
    },
)

_SIZING_KIND = _KindDescriptor(
    name="sizing",
    corpus_subdir="state/sizings",
    suffix=".yaml",
    reader=_read_sizing_meta,
    lifecycle_field="status",
    terminal_values=_SIZING_TERMINAL_STATUS,
    live_values=_SIZING_LIVE_STATUS,
    schema_path=_SIZING_SCHEMA_PATH,
    strict_unreadable=True,
    predicate_legs={
        "a": _PredicateLeg(applies=True),
        "b": _PredicateLeg(
            applies=False,
            reason=(
                "no successor-edge vocabulary reaches a sizing-object — grepped "
                "handoff_children.py and dag.py for any edge kind whose source or "
                "target is a sizing-object: none exists. A sizing-object's only "
                "recorded downstream relationship is the `plan` FK (C4), which "
                "DR-263's join-closure leg (b) hazard does not analogue onto."
            ),
        ),
        "c": _PredicateLeg(applies=True),
        # A sizing-object has no `kind: spinoff` vocabulary — its schema's own
        # `kind` (a handoff-family field) does not exist on this record shape
        # at all, so there is nothing for this leg to read. Exempted here,
        # exactly as leg (b) is above, rather than the underlying `fm.get`
        # silently seeing `None` and never matching by accident (AC3: byte-
        # identical sizing-kind behaviour before and after this leg exists).
        "d": _PredicateLeg(
            applies=False,
            reason="a sizing-object carries no `kind` field — spinoff-kind policy does not apply",
        ),
    },
)

#: Closed registry — the only two target kinds this cascade knows. AC5: an
#: unknown kind is a fail-loud error (`_kind_descriptor` raises), never a
#: silent skip or an empty candidate list.
_KIND_DESCRIPTORS: Dict[str, _KindDescriptor] = {
    "handoff": _HANDOFF_KIND,
    "sizing": _SIZING_KIND,
}


def _kind_descriptor(name: str) -> _KindDescriptor:
    """Resolve a target-kind name to its descriptor. Raises ValueError, never
    returns a default or an empty descriptor, on an unregistered name (AC5).
    """
    try:
        return _KIND_DESCRIPTORS[name]
    except KeyError:
        raise ValueError(
            f"deliverable.cascade_terminal: unknown target kind {name!r} — "
            f"registered kinds: {sorted(_KIND_DESCRIPTORS)}"
        ) from None


def _stem(value: Any) -> str:
    """Basename without suffix of a path-ish frontmatter value ('' when not a string)."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return Path(value.strip().replace("\\", "/")).name.removesuffix(".md")


def _is_handoff_source(source_kind: str, source_path: str) -> bool:
    """True when the terminal source is a handoff. The redrive reports a handoff source
    as kind `plan` once it carries a recorded `shipped_in`, so the path decides too."""
    if source_kind == "handoff":
        return True
    norm = (source_path or "").replace("\\", "/")
    return "/handoffs/" in norm or norm.startswith("handoffs/")


def _drop_source_successors(
    candidates: List[dict], source_paths: List[str], worktree_root: Path
) -> List[dict]:
    """Drop every candidate that is the SUCCESSOR (direct or transitive, among
    the candidates) of a terminal source handoff.

    A continuation minted for a deliverable whose predecessor just shipped or
    was superseded is the live head of its chain: it carries the same
    `deliverable_id` and is unfinished by construction, so the cascade that the
    predecessor's terminal state fires must never close it (it was advanced to
    `shipped`, pickup_ready false, with the predecessor's archive commit as
    shipped_in). A successor is recognised by `predecessor` naming a source's
    file stem, `predecessor_id` equal to a source's `handoff_id`, or a source's
    own `continued_into` naming it. A source may already sit in the archive, so
    identity falls back to the stem alone."""
    descendant_stems: set = set()
    descendant_ids: set = set()
    continued: set = set()
    for source_path in source_paths:
        stem = _stem(source_path)
        if not stem:
            continue
        descendant_stems.add(stem)
        src = Path(source_path)
        if not src.is_absolute():
            src = worktree_root / src
        for probe in (src, worktree_root / "archive" / "handoffs" / src.name):
            try:
                if probe.is_file():
                    sfm = _read_meta(str(probe)) or {}
                    if sfm.get("handoff_id"):
                        descendant_ids.add(str(sfm["handoff_id"]).strip())
                    continued.add(_stem(sfm.get("continued_into")))
                    break
            except Exception:  # noqa: BLE001 -- identity falls back to the stem
                continue
    continued.discard("")
    if not descendant_stems:
        return candidates
    dropped: set = set()
    changed = True
    while changed:
        changed = False
        for c in candidates:
            key = str(c["path"])
            if key in dropped:
                continue
            fm = c["fm"]
            own_stem = _stem(c["path"].name)
            if (
                _stem(fm.get("predecessor")) in descendant_stems
                or (fm.get("predecessor_id") and str(fm["predecessor_id"]).strip() in descendant_ids)
                or own_stem in continued
            ):
                dropped.add(key)
                descendant_stems.add(own_stem)
                if fm.get("handoff_id"):
                    descendant_ids.add(str(fm["handoff_id"]).strip())
                changed = True
    return [c for c in candidates if str(c["path"]) not in dropped]


def _predecessor_is_continued(predecessor: Any, worktree_root: Path) -> bool:
    """True when `predecessor` (a path-ish frontmatter value) resolves, live or archived,
    to a handoff whose `deployment_state` is `continued`."""
    if not isinstance(predecessor, str) or not predecessor.strip():
        return False
    rel = Path(predecessor.strip().replace("\\", "/"))
    if rel.is_absolute():
        probes = [rel]
    else:
        probes = [worktree_root / rel, worktree_root / "archive" / "handoffs" / rel.name]
    for probe in probes:
        try:
            if probe.is_file():
                return str((_read_meta(str(probe)) or {}).get("deployment_state") or "").strip() == "continued"
        except Exception:  # noqa: BLE001 -- an unreadable predecessor does not spare a candidate
            continue
    return False


def drop_handoff_successors(
    candidates: List[dict],
    source_kind: str,
    source_paths: List[str],
    worktree_root: Path,
) -> List[dict]:
    """Drop the live continuation of a terminal handoff source from the cascade candidates.

    Applies `_drop_source_successors` to the carried sources, then, for a handoff-kind
    trigger, drops every candidate whose `predecessor` resolves to a `continued` handoff
    (and its transitive successors), so a continued predecessor never makes its
    successor terminal even when no source path names it."""
    sources = [p for p in source_paths if p]
    handoff_trigger = source_kind == "handoff" or any(_is_handoff_source(source_kind, p) for p in sources)
    if sources and handoff_trigger:
        candidates = _drop_source_successors(candidates, sources, worktree_root)
    if not handoff_trigger:
        return candidates
    dropped_stems: set = set()
    for c in candidates:
        if _predecessor_is_continued(c["fm"].get("predecessor"), worktree_root):
            dropped_stems.add(_stem(c["path"].name))
    changed = bool(dropped_stems)
    while changed:
        changed = False
        for c in candidates:
            own = _stem(c["path"].name)
            if own not in dropped_stems and _stem(c["fm"].get("predecessor")) in dropped_stems:
                dropped_stems.add(own)
                changed = True
    return [c for c in candidates if _stem(c["path"].name) not in dropped_stems]


def _iso_now() -> str:
    """UTC ISO-8601 timestamp with a literal 'Z' suffix (no external tz dependency)."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _claimant(candidate_path: Path, repo_root: Path) -> Optional[str]:
    """Ledger-first (DR-ledger-authoritative) read of the handoff's current claim
    holder, if any.

    Routes through `coordinator_core.claim_state.resolve_claim_state` rather than
    reading the tracked-frontmatter mirror directly — a desynced mirror (branch
    switch reverted `claimed_by`/`consumed_by` while the branch-independent claim
    ledger still holds a live claim) must never read as "unclaimed" here: this
    leg's write TERMINALIZES the candidate, so a false "no claimant" is the
    highest-severity failure mode of the seven C6a sites.

    `repo_root` here is the git COMMON dir (see `_handler`'s own precondition
    docstring) — passed straight through as `resolve_claim_state`'s `common_dir`
    to skip a redundant `git_common_dir` resolution on this hot predicate path.
    """
    return resolve_claim_state(candidate_path, common_dir=repo_root).holder


# ---------------------------------------------------------------------------
# Candidate collection — live state/handoffs/ (flat + YYYY-MM shards; see module docstring)
# ---------------------------------------------------------------------------


_ARCHIVED_PLAN_RE = re.compile(r"^archive/specs/\d{4}-\d{2}/([^/]+)$")


def _plan_origin(path: str) -> str:
    """An archived plan path mapped back to its `docs/plans/` origin; any other path unchanged."""
    m = _ARCHIVED_PLAN_RE.match(path)
    return f"docs/plans/{m.group(1)}" if m else path


def _strip_root_prefix(value: str) -> str:
    """`value` POSIX-normalised with a leading `<root>:` prefix removed (a drive letter is not one)."""
    norm = value.strip().replace("\\", "/")
    head, sep, tail = norm.partition(":")
    return tail if sep and len(head) > 1 else norm


def _plan_fk_matches(value: Any, plan_fk: str) -> bool:
    """True when a record's `plan` field names `plan_fk`, tolerating a `<root>:` prefix.

    Either side may be the plan's archived path: archival moves the file, never the FK.
    """
    if not isinstance(value, str):
        return False
    return _plan_origin(_strip_root_prefix(value)) == _plan_origin(plan_fk)


def _collect_live_candidates_for_kind(
    worktree_root: Path,
    deliverable_id: str,
    kind: _KindDescriptor = _HANDOFF_KIND,
    *,
    metas_out: Optional[Dict[str, dict]] = None,
    plan_fk: str = "",
) -> tuple[List[dict], bool, List[dict]]:
    """Return ([{path, fm}, ...], scan_incomplete, unreadable) for every LIVE
    candidate of `kind` whose own `deliverable_id` field exact-matches the
    query, and whose lifecycle field (`kind.lifecycle_field`) is NOT a member
    of `kind.terminal_values` (i.e. still advertises its work as live).

    Parameterised over the kind descriptor (AC5/AC6/AC6a) — corpus dir,
    filename suffix, record reader, and lifecycle field/terminal-value set
    all come from `kind`. The default (`_HANDOFF_KIND`) reproduces the
    pre-existing handoff-only behaviour BYTE-FOR-BYTE: every existing caller
    that omits `kind` is unaffected by this parameterisation.

    scan_incomplete=True means the corpus directory could not be fully
    enumerated — because it does not exist (2026-08-10 fix: a nonexistent
    `base_dir` is no longer indistinguishable from a corpus that exists and
    legitimately has zero matches; a bad/misresolved `worktree_root` — e.g.
    the `main_worktree_root` drive-root-misresolution defect — must never
    read back as a clean, complete empty scan) or because enumeration raised
    (permission denied), OR — for a kind with `strict_unreadable=True` (the
    sizing kind) — at least one record in the corpus failed to read/parse.
    Either way the caller MUST treat this as "candidates may be missing,"
    never as "this is the complete set."

    unreadable is `[{"path": ..., "reason": ...}, ...]` for every record a
    `strict_unreadable=True` kind failed to read — AC6a's named list, kept
    distinct from a legitimate empty match set. For `strict_unreadable=False`
    (handoff), this is always `[]` and an unreadable/malformed record is
    silently dropped exactly as before (unchanged handoff behaviour).

    `metas_out`, when supplied, is populated with EVERY frontmatter this scan
    already read — matching or not — keyed by `os.path.abspath(str(path))`,
    the same key convention `handoff_children.has_live_children_from_metas`
    reads (see that module's own key-convention note). This lets a caller
    that needs the whole corpus for a downstream index (leg (b) of
    `_predicate_refusal`) reuse this read instead of re-scanning. Return
    arity, return values and every existing caller are unaffected — this is
    an out-param, not a new return.

    `plan_fk` (worktree-relative posix plan path, sizing kind only): a record whose
    own `plan` field names this plan also matches, so a sizing that never carried
    the plan's `deliverable_id` (minted onto the plan after the sizing was written)
    still joins.
    """
    base_dir = worktree_root / Path(kind.corpus_subdir)
    matches: List[dict] = []
    unreadable: List[dict] = []
    if not base_dir.is_dir():
        return matches, True, unreadable

    # Month-sharded (`<subdir>/YYYY-MM/`) beside any flat records; a flat-only scan misses the shards.
    # `iter_entries` skips an unreadable directory silently, so the root and every shard are
    # probed here: an unreadable one must surface as scan_incomplete, never as "no candidates".
    try:
        for name in os.listdir(base_dir):
            if is_month_dir(name) and (base_dir / name).is_dir():
                os.listdir(base_dir / name)
    except OSError:
        return matches, True, unreadable

    for rel in iter_entries(str(worktree_root), kind.corpus_subdir, kind.suffix):
        path = worktree_root / rel
        try:
            fm = kind.reader(str(path))
        except Exception as exc:  # noqa: BLE001 — quarantine an unreadable/malformed record
            if kind.strict_unreadable:
                unreadable.append({"path": str(path), "reason": str(exc)})
            continue
        if not fm:
            if kind.strict_unreadable:
                unreadable.append({"path": str(path), "reason": "empty or unparseable record"})
            continue
        if metas_out is not None:
            metas_out[os.path.abspath(str(path))] = fm
        artifact_did = fm.get("deliverable_id")
        did_match = bool(deliverable_id) and isinstance(artifact_did, str) and artifact_did.strip() == deliverable_id
        if not did_match and not (plan_fk and _plan_fk_matches(fm.get("plan"), plan_fk)):
            continue
        lifecycle_value = fm.get(kind.lifecycle_field)
        if lifecycle_value in kind.terminal_values:
            continue
        matches.append({"path": path, "fm": fm})

    scan_incomplete = bool(unreadable)
    return matches, scan_incomplete, unreadable


# ---------------------------------------------------------------------------
# AC6h per-target predicate — refuse-and-name, never silently flip
# ---------------------------------------------------------------------------


def _awaiting_gate_is_ungated(fm: dict) -> bool:
    """True for an `awaiting_gate` handoff that names no blocker: empty
    `blocked_by`, no `gate_dependency`/`gate_evidence`, and `blocking_notes`
    empty or the bare PLACEHOLDER scaffold literal."""
    if fm.get("blocked_by") or fm.get("gate_dependency") or fm.get("gate_evidence"):
        return False
    notes = fm.get("blocking_notes")
    notes = notes.strip() if isinstance(notes, str) else notes
    return not notes or (isinstance(notes, str) and notes.upper().startswith("PLACEHOLDER"))


async def _predicate_refusal(
    candidate_path: Path,
    fm: dict,
    repo_root: Path,
    exclude_children_check: Optional[List[str]] = None,
    kind: _KindDescriptor = _HANDOFF_KIND,
    corpus_metas: Optional[Dict[str, dict]] = None,
    caller_session_id: str = "",
) -> Optional[str]:
    """Evaluate the DR-263 three-legged per-target predicate, per `kind`'s own
    predicate-leg policy table (AC11). Returns a human-readable refusal reason,
    or None when the candidate clears every APPLIES leg (an EXEMPT leg always
    short-circuits to pass — recorded via its `_PredicateLeg.reason`, never a
    silent skip) and is safe to advance.

    `kind` defaults to `_HANDOFF_KIND` so `cascade_backstop_sweep.py`'s
    existing 3-positional-arg call site (which never supplies `kind`) is
    byte-for-byte unaffected — leg (c) below takes the pre-existing
    `deployment_state`/`_LIVE_DEPLOYMENT_STATES` branch for that kind
    specifically, reproducing the handoff kind's prior behaviour exactly
    rather than re-deriving it from the generic `terminal_values` set (which
    is coarser: it would not distinguish `awaiting_gate` from a genuinely
    terminal state the way the handoff-specific check does).

    exclude_children_check (keyword-only by convention, positional-compatible for
    the two existing 3-positional-arg callers -- cascade_backstop_sweep.py and this
    module's own single-pass-era call sites): paths (any absolute-path spelling;
    resolved internally before comparison) to drop from leg (b)'s live-successor
    scan. THIS module's `_handler` is the only caller that ever supplies a non-empty
    value -- see its own docstring/module docstring "Fixpoint iteration" note for
    why. `cascade_backstop_sweep.py` never passes this (report-only, single pass,
    no candidate of its own scan has been written yet -- nothing to exclude), and
    its omission is exactly the pre-existing default (None -> no exclusion, byte-
    identical to this function's prior behaviour).

    corpus_metas (C1, this chunk): when supplied, leg (b) ONLY answers its
    live-successor question from an index built over this pre-read corpus
    (`handoff_children.has_live_children_from_metas`) instead of re-scanning
    frontmatter `_handler`'s own collect pass already read. `None` (the
    default, and `cascade_backstop_sweep.py`'s own call shape, which never
    supplies it) takes the pre-existing `_handoff_has_live_children` path,
    byte-identical to this function's prior behaviour. Legs (a), (c) and (d)
    never read this param — they judge the candidate's own current state,
    which is the freshness contract the fixpoint loop exists to honour, not
    a snapshot from the corpus read at collection time.
    """
    early = _legs_c_a_refusal(candidate_path, fm, repo_root, kind, caller_session_id)
    if early is not None:
        return early

    if kind.predicate_legs["b"].applies:
        children_result = await _leg_b_children_result(
            candidate_path, repo_root, exclude_children_check, kind, corpus_metas
        )
        refusal_b = _leg_b_refusal(children_result)
        if refusal_b is not None:
            return refusal_b

    return _leg_d_refusal(fm, kind)


def _predicate_refusal_sync(
    candidate_path: Path,
    fm: dict,
    repo_root: Path,
    exclude_children_check: Optional[List[str]] = None,
    kind: _KindDescriptor = _HANDOFF_KIND,
    corpus_metas: Optional[Dict[str, dict]] = None,
    caller_session_id: str = "",
    leg_b_scope: Optional[List[str]] = None,
    leg_b_metas: Optional[Dict[str, dict]] = None,
) -> Optional[str]:
    """`_predicate_refusal` for a caller with no event loop. Same legs, same order.

    Only leg (b)'s live-successor check is async (`handoff_children`), so only a
    candidate that reaches leg (b) pays for an event loop; a candidate refused by
    leg (c) or (a), or a kind with no leg (b), never loads asyncio.

    leg_b_scope: when set, leg (b) judges over exactly these absolute handoff
    paths (`has_live_children_among_records`, with `leg_b_metas`) and reads no
    other handoff. `None` keeps the corpus-wide leg (b).
    """
    early = _legs_c_a_refusal(candidate_path, fm, repo_root, kind, caller_session_id)
    if early is not None:
        return early

    if kind.predicate_legs["b"].applies:
        import asyncio

        children_result = asyncio.run(
            _leg_b_children_result(
                candidate_path, repo_root, exclude_children_check, kind, corpus_metas,
                leg_b_scope, leg_b_metas,
            )
        )
        refusal_b = _leg_b_refusal(children_result)
        if refusal_b is not None:
            return refusal_b

    return _leg_d_refusal(fm, kind)


def handoff_state_refusal(fm: dict) -> Optional[str]:
    """Leg (c) for a handoff: the refusal text when `deployment_state` is not
    live (`ready_to_fire`/`in_flight`) and not an ungated `awaiting_gate`, else
    None. The one deployment_state predicate the cascade, close_report and
    close_commit all call."""
    state = fm.get(_HANDOFF_KIND.lifecycle_field)
    if state in _LIVE_DEPLOYMENT_STATES or (
        state == "awaiting_gate" and _awaiting_gate_is_ungated(fm)
    ):
        return None
    return (
        f"own work-state ({_HANDOFF_KIND.lifecycle_field}={state!r}) is not "
        "consistent with terminal — live-but-blocked-on-something-else, not simply idle"
    )


def _legs_c_a_refusal(
    candidate_path: Path,
    fm: dict,
    repo_root: Path,
    kind: _KindDescriptor,
    caller_session_id: str,
) -> Optional[str]:
    """Legs (c) then (a) of the per-target predicate; None when both clear."""
    # Leg (c) — own work-state consistent with live-and-advanceable. Review:
    # staff-eng — Finding 1: a POSITIVE check against `kind.live_values` for
    # every kind, uniformly — the prior `kind is _HANDOFF_KIND` branch made
    # this leg a no-op for sizing (re-testing `terminal_values`, which the
    # collector already excluded upstream), so a `superseded` sizing cleared
    # leg (c) and was flipped straight to `shipped`.
    leg_c = kind.predicate_legs["c"]
    if leg_c.applies:
        if kind is _HANDOFF_KIND:
            refusal_c = handoff_state_refusal(fm)
            if refusal_c is not None:
                return refusal_c
        elif fm.get(kind.lifecycle_field) not in kind.live_values:
            lifecycle_value = fm.get(kind.lifecycle_field)
            # `already terminal` was inaccurate for the not-live-but-not-terminal
            # values (`superseded` is neither in `_SIZING_TERMINAL_STATUS` nor in
            # `live_values`), so the message asserted a lifecycle fact that was
            # false for exactly the case leg (c) exists to catch.
            return (
                f"own work-state ({kind.lifecycle_field}={lifecycle_value!r}) is not "
                f"live-and-advanceable — advanceable from "
                f"{sorted(kind.live_values)}"
            )

    # Leg (a) — claimed by a live session. Ledger-first (see _claimant) — a
    # desynced mirror never reads as "unclaimed" here.
    leg_a = kind.predicate_legs["a"]
    if leg_a.applies:
        claimant = _claimant(candidate_path, repo_root)
        # The calling session's own claim is itself, never a foreign live claimant.
        if claimant is not None and not (caller_session_id and claimant == caller_session_id):
            live_sids = resolve_live_session_ids()
            if claimant in live_sids:
                return f"claimed by live session {claimant!r} — refusing to advance out from under it"
    return None


async def _leg_b_children_result(
    candidate_path: Path,
    repo_root: Path,
    exclude_children_check: Optional[List[str]],
    kind: _KindDescriptor,
    corpus_metas: Optional[Dict[str, dict]],
    leg_b_scope: Optional[List[str]] = None,
    leg_b_metas: Optional[Dict[str, dict]] = None,
) -> dict:
    """Leg (b) — has a live successor/continuation. EXEMPT for a kind whose
    descriptor names no successor-edge vocabulary (sizing) — the caller skips
    this when `kind.predicate_legs["b"].applies` is false."""
    # Function-local import: composes the existing resolver rather than re-deriving
    # reverse-membership; mirrors ops/handoff_children.py's own function-local-import
    # discipline note for a sibling case (avoid pulling its transitive import set into
    # every eager-registration pass just for a defensive edge that today is acyclic).
    from coordinator_core.ops.handoff_children import (
        CONCLUSION_EDGE_KINDS,
        _handoff_has_live_children,
        has_live_children_among_records,
        has_live_children_from_metas,
    )

    # This leg is conclusion-shaped, not archival-shaped: the write it gates is
    # `deployment_state -> shipped` with `status` untouched and NO file move
    # (`build_ship_mutate`'s "status untouched" contract, above). Nothing is
    # archived here, so no origin pointer can be stranded — see
    # dag.CONTINUATION_EDGE_KINDS for the general archival-vs-conclusion
    # rationale (example-cockpit-repo-em, 2026-08-05, cross-repo/inbox/2026-08-05-
    # example-cockpit-repo-em-wsc-leg-b-counts-spinoffs-as-live-children.md).
    # Narrowed here explicitly rather than taking the op's archival-shaped
    # default (`_DEFAULT_EDGE_KINDS`).
    if leg_b_scope is not None:
        return await has_live_children_among_records(
            str(candidate_path),
            repo_root,
            scope=leg_b_scope,
            edge_kinds=CONCLUSION_EDGE_KINDS,
            exclude=list(exclude_children_check) if exclude_children_check else None,
            metas=leg_b_metas,
        )
    if corpus_metas is None:
        children_params: Dict[str, Any] = {
            "candidate": str(candidate_path),
            "edge_kinds": CONCLUSION_EDGE_KINDS,
        }
        if exclude_children_check:
            children_params["exclude"] = list(exclude_children_check)
        return await _handoff_has_live_children(children_params, repo_root)
    return await has_live_children_from_metas(
        str(candidate_path),
        repo_root,
        edge_kinds=CONCLUSION_EDGE_KINDS,
        exclude=list(exclude_children_check) if exclude_children_check else None,
        metas=corpus_metas,
    )


def _leg_b_refusal(children_result: dict) -> Optional[str]:
    """Refusal reason for a leg (b) result, or None when no live successor exists."""
    children_exit = children_result.get("exit_code")
    if children_exit == 0:
        children = children_result.get("children") or []
        return f"has a live successor/continuation (referenced by: {children})"
    if children_exit != 1:
        # 2 (indeterminate) or any other unexpected value — fail-closed, never
        # treat "cannot tell" as a green light.
        return (
            "live-successor check indeterminate: "
            f"{children_result.get('error', 'unknown error')} — refusing (fail-closed)"
        )
    return None


def _leg_d_refusal(fm: dict, kind: _KindDescriptor) -> Optional[str]:
    """Leg (d) of the per-target predicate; None when it clears."""
    # Leg (d) — kind policy (AC1/AC2/AC3, this chunk): a `kind: spinoff`
    # candidate is never advanced through this join, even when its
    # `deliverable_id` exact-matches the query. A spinoff is not the same
    # deliverable as the plan/handoff it was forked from (docs/plans/2026-08-
    # 18-a-spinoff-is-not-its-parents-deliverable.md § "Why minting fresh
    # does not violate carry-not-remint") — an inherited id is a legacy
    # defect, not a true join.
    #
    # Detector semantics: exact-equality-after-`canonicalize` on the
    # candidate's OWN `kind` field (`baton_class.canonical_kind`), never the
    # origin edge (`origin_plan_id`/`origin_handoff` — 95% of spinoffs carry
    # neither, see the plan's Problem section) and never a slug-prefix match.
    # `_SPINOFF_KINDS` is the excluded-kind set this leg tests against —
    # sourced from `baton_class.py`, never a second hand-rolled literal here.
    #
    # Engaging staff-eng-063f0261 finding 3 (cited in
    # `cascade_backstop_sweep`'s own docstring): "adding a `kind` filter to
    # the same exact-equality join would not see [the slug-prefix-family]
    # shape" — true, and not what this leg is for. This leg only ever stops a
    # candidate that ALREADY cleared the exact-equality `deliverable_id` join
    # upstream in `_collect_live_candidates_for_kind`; it adds no join
    # capability of its own and does nothing for the slug-prefix-family case
    # `cascade_backstop_sweep`'s separate, second check exists to catch.
    #
    # Reader's note, not a bug: unlike legs (a)/(b)/(c), which are
    # state-dependent and re-evaluated fresh every fixpoint pass (a candidate
    # refused this pass may clear on a later one as the corpus around it
    # changes), a `kind` refusal here is permanent for the life of the
    # candidate — nothing this cascade does changes a record's `kind`. A
    # refused spinoff still sits in `still_pending` and is re-judged every
    # pass up to `max_passes`, at the (small, single `fm.get`) cost of
    # re-deriving the same refusal each time.
    leg_d = kind.predicate_legs["d"]
    if leg_d.applies:
        if is_spinoff_kind(fm.get("kind")):
            return (
                f"kind={fm.get('kind')!r} is a spinoff — a spinoff's deliverable_id, "
                "even when it exact-matches this join, is not its parent's deliverable"
            )

    return None


# ---------------------------------------------------------------------------
# Write — shipped_in stamp + deployment_state flip + AC6e provenance, one locked_rmw
# ---------------------------------------------------------------------------


def _current_shipped_in(candidate_path: Path) -> Optional[str]:
    """Read the on-disk `shipped_in` value straight off disk, or None (absent/unreadable)."""
    try:
        text = candidate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    split = split_frontmatter(text)
    if split is None:
        return None
    value = read_fm_field(split.fm_text, "shipped_in")
    return value if value not in (None, "null", "") else None


#: `_advance_one`'s own marker string for the benign-race/idempotency-floor
#: outcome — distinct from a genuine per-target refusal reason, so
#: `_handler` can route it to `already_advanced` rather than `refused`.
#: Review: coordinator:code-reviewer Finding 4.
_ALREADY_ADVANCED_MARKER = "already advanced (idempotent no-op)"


def _advance_one(
    candidate_path: Path,
    deliverable_id: str,
    advanced_at: str,
    repo_root: Path,
    source_path: str = "",
    source_kind: str = "",
    fallback_sha: str = "",
) -> tuple[bool, Optional[str]]:
    """Attempt to advance a single candidate that has already cleared the AC6h predicate.

    `fallback_sha`: the caller's terminal-transition commit; stamped as `ship-commit`
    only when no better evidence resolved.

    Returns (advanced, refusal_reason). Never raises — every failure mode is folded into
    a named refusal reason instead.

    shipped_in evidence priority (2026-08-04, revised 2026-08-14 — see
    archive/specs/2026-08/2026-08-14-cascade-ship-evidence-and-write-durability.md
    at 89e588c7e5^ § C1): Position 1
    (`archive_stamp.resolve_source_ship_sha(source_path, ...)`, kind `"ship-commit"`) is
    trustworthy ONLY on the handoff trigger (`source_kind == "handoff"`), where
    `source_path` is the handoff that itself concluded terminally-positive and "what last
    touched it" is the proxy `_advance_one`'s original contract was built around. On the
    plan trigger (`source_kind == "plan"`), `source_path` is the plan document that
    `plan_status_transition._commit_plan_flip` commits immediately before calling this
    cascade — Position 1 would then resolve the caller's own bookkeeping flip commit as
    ship evidence, which neither of `resolve_source_ship_sha`'s own guards can catch
    (the flip commit both touches `source_path` most-recently AND predates
    `advanced_at`). So the plan trigger skips Position 1 entirely and goes straight to
    Position A — scope-derived self-derivation from the CANDIDATE's own `scope:` paths
    (`kind="scope-derived"`, `allow_branch_tip_fallback=False`, `not_after=advanced_at`).
    When neither position resolves and the caller passed its own terminal-transition
    commit (`fallback_sha`, e.g. stamp-implemented's stamp commit, reached only on a
    met judge), that sha is stamped as `ship-commit`: every shipped change is its
    ancestor. With no `fallback_sha`, a no-commit-found result is NOT an error — it
    REFUSES this candidate (named: "no commit evidence resolvable for shipped_in").

    Negative spec — res-1 is retracted, not repaired (see
    docs/plans/2026-09-07-baton-lifecycle-refusal-drain-authz.md): a resolved-looking
    walk-back of this contract was proposed and reverted. Do not rebuild it. Position 1
    stays off the plan trigger — denylisting `plan-status-transition:` does NOT make it
    safe, because the walk-back lands on plan-authoring and bulk commits (the
    wave-0-be8f7d72 PIVOT); and the reverted drain's false stamps were `ship-commit`,
    not `scope-derived` (302c181d0e).
    """
    from coordinator_core.archive_stamp import resolve_source_ship_sha, stamp_shipped_in

    source_sha = (
        resolve_source_ship_sha(
            source_path, not_after=advanced_at, worktree=main_worktree_root(repo_root)
        )
        if source_kind == "handoff"
        else None
    )
    if source_sha:
        outcome = stamp_shipped_in(
            str(candidate_path),
            kind="ship-commit",
            sha=source_sha,
        )
    else:
        outcome = stamp_shipped_in(
            str(candidate_path),
            kind="scope-derived",
            allow_branch_tip_fallback=False,
            not_after=advanced_at,
            fallback_sha=fallback_sha or None,
        )
    if outcome.exit_code != 0:
        return False, f"stamp_shipped_in failed: {outcome.error}"

    # Last resort: the caller's own terminal-transition commit, already held (no git
    # spawn). Reached only when neither the source nor the scope resolved evidence.
    if fallback_sha and not _current_shipped_in(candidate_path):
        outcome = stamp_shipped_in(str(candidate_path), kind="ship-commit", sha=fallback_sha)
        if outcome.exit_code != 0:
            return False, f"stamp_shipped_in failed: {outcome.error}"

    # Position A: a genuine no-commit-found result is an honest non-error that still
    # leaves shipped_in unset — the schema's post-cutoff cross-field rule
    # (_cf_shipped_in_required) requires shipped_in whenever deployment_state:shipped
    # is written, so an unresolved shipped_in here means the flip below cannot proceed.
    if not _current_shipped_in(candidate_path):
        return False, (
            "no commit evidence resolvable for shipped_in (source-derived: no evidence "
            "from source_path; scope-derived Position A: no branch-tip fallback) — "
            "deferred, not flipped"
        )

    _state: Dict[str, Any] = {"applied": False, "message": ""}

    def mutate(old_text: str) -> str:
        from coordinator_core.ops.handoff_transition import build_ship_mutate

        ship_mutate, ship_state = build_ship_mutate(str(candidate_path))
        after_ship = ship_mutate(old_text)
        if after_ship == old_text:
            # Already shipped (idempotency floor) — nothing to advance or provenance-stamp.
            _state["applied"] = False
            _state["message"] = ship_state["message"]
            return old_text

        split = split_frontmatter(after_ship)
        if split is None:
            raise MutateAbort(f"advance: no parseable YAML frontmatter after ship mutation for {candidate_path}")
        fm_text = split.fm_text

        # AC6e provenance — inserted (never left absent) in the SAME write as the flip
        # it describes, per this module's docstring.
        if read_fm_field(fm_text, "advanced_by") is not None:
            fm_text = replace_fm_field(fm_text, "advanced_by", deliverable_id)
        else:
            fm_text = insert_fm_field(fm_text, "advanced_by", deliverable_id, "deployment_state")
        if read_fm_field(fm_text, "advanced_at") is not None:
            fm_text = replace_fm_field(fm_text, "advanced_at", advanced_at)
        else:
            fm_text = insert_fm_field(fm_text, "advanced_at", advanced_at, "advanced_by")

        errors = _validate_fm(fm_text)
        if errors:
            details = format_validation_errors(errors)
            raise MutateAbort(f"advance: post-mutation schema validation failed: {details}")

        _state["applied"] = True
        _state["message"] = f"advanced {candidate_path} (deployment_state: shipped, advanced_by: {deliverable_id})"
        return rebuild(split, fm_text)

    try:
        locked_rmw(candidate_path, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return False, f"advance: handoff not found: {candidate_path}"
    except LockTimeout as exc:
        return False, f"advance: timed out waiting for file lock on {candidate_path}: {exc}"
    except MutateAbort as exc:
        return False, (exc.args[0] if exc.args else "advance: mutation aborted")

    return bool(_state["applied"]), None if _state["applied"] else _ALREADY_ADVANCED_MARKER


def _advance_one_sizing(
    candidate_path: Path,
    plan_path: str,
    repo_root: Path,
) -> tuple[bool, Optional[str]]:
    """Per-kind mutate for the sizing kind (C3) — sibling to `_advance_one`,
    dispatched internally behind the SAME `deliverable.cascade_terminal`
    entrypoint (AC4, never a second `register_op`). Writes `status: shipped`
    plus the `plan` FK, and ONLY those two fields.

    Deliberately does NOT write `shipped_in`, `advanced_by`, or `advanced_at`
    — those are handoff-shaped ship-commit provenance
    (`_cf_shipped_in_required` has no sizing-schema analogue) — and
    deliberately does NOT route through `_advance_one`/`build_ship_mutate`,
    which compose `resolve_source_ship_sha` and REFUSE the flip when no
    ship-commit evidence resolves (correct for a handoff, meaningless for a
    sizing-object that has no `shipped_in` field at all). See module
    docstring / plan § C3.

    Returns (advanced, refusal_reason), mirroring `_advance_one`'s contract.
    Idempotent by construction (AC3 layer-2, inherited not automatic — plan
    § "Idempotency must be inherited, not assumed"): `mutate` returns
    `old_text` UNCHANGED, byte-for-byte, whenever the record's own `status`
    is already a member of the sizing kind's terminal-value set, which is
    exactly what makes `locked_rmw` short-circuit to the same idempotency
    floor `_advance_one` gives handoffs.
    """
    _state: Dict[str, Any] = {"applied": False}

    def mutate(old_text: str) -> str:
        # A sizing-object is whole-document YAML with no `---` frontmatter
        # fences (see `_read_sizing_meta`'s own docstring) — `split_frontmatter`
        # returns None for it. The regex-based fm-field primitives operate on
        # any block of `key: value` text, not specifically a frontmatter
        # fence's interior, so the entire document IS the "fm text" here.
        split = split_frontmatter(old_text)
        whole_doc = split is None
        fm_text = old_text if whole_doc else split.fm_text

        # The idempotency-floor comparison is
        # against an unquoted in-memory value (_SIZING_TERMINAL_STATUS), so it
        # must read through read_fm_field_unquoted (per that function's own
        # documented use rule) rather than read_fm_field's raw on-disk bytes —
        # otherwise `status: 'shipped'` or a trailing-comment-bearing
        # `status: shipped  # ...` misses the set and is spuriously rewritten.
        current_status = read_fm_field_unquoted(fm_text, "status")
        if current_status in _SIZING_TERMINAL_STATUS:
            # Already terminal — idempotency floor (AC3 layer-2). Byte-identical
            # no-op, same contract as _advance_one's "already shipped" arm.
            _state["applied"] = False
            return old_text

        if current_status is None:
            raise MutateAbort(f"advance: sizing at {candidate_path} has no 'status' field")
        # This cascade
        # write holds the terminal fact for the `plan` FK and OVERWRITES an
        # existing, differing value without a collision guard — the opposite
        # policy from coordinator-doc-new::_mutate_sizing_reverse_edge, which
        # raises MutateAbort on a differing existing value. The asymmetry is
        # deliberate, not accidental: this cascade wins because it fires from
        # the terminal (plan reached status: implemented) event, so a stale
        # or provisional FK written earlier by the reverse-edge path must
        # yield to it. See _mutate_sizing_reverse_edge's own docstring for
        # the mirror statement of this same policy.
        if plan_path:
            # The FK names the plan's docs/plans origin: a plan archived before its cascade runs
            # fires with its archive path, which the sizing schema's `plan` pattern refuses.
            plan_fk_value = _plan_origin(plan_path)
            if read_fm_field(fm_text, "plan") is not None:
                if read_fm_field_unquoted(fm_text, "plan") != plan_fk_value:
                    fm_text = replace_fm_field(fm_text, "plan", plan_fk_value)
            else:
                fm_text = insert_fm_field(fm_text, "plan", plan_fk_value, "status")

        # A register-bearing sizing ships only through the register rollup; a
        # refusal still keeps the plan FK and names the blocking row (DR-263).
        shipped_text, register_refusal = requirement_register.ship_text(fm_text)
        if register_refusal:
            _state["register_refusal"] = register_refusal
        else:
            fm_text = shipped_text or replace_fm_field(fm_text, "status", "shipped")

        errors = _validate_sizing_fm(fm_text)
        if errors:
            if register_refusal:
                # The register itself is schema-invalid (e.g. deferred without a
                # ruling); name the blocking row and write nothing.
                raise MutateAbort(f"sizing not shipped: {register_refusal}")
            details = format_validation_errors(errors)
            raise MutateAbort(f"advance: post-mutation schema validation failed: {details}")

        _state["applied"] = not register_refusal
        return fm_text if whole_doc else rebuild(split, fm_text)

    try:
        locked_rmw(candidate_path, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return False, f"advance: sizing not found: {candidate_path}"
    except LockTimeout as exc:
        return False, f"advance: timed out waiting for file lock on {candidate_path}: {exc}"
    except MutateAbort as exc:
        return False, (exc.args[0] if exc.args else "advance: mutation aborted")

    if _state.get("register_refusal"):
        return False, f"sizing not shipped: {_state['register_refusal']}"
    return bool(_state["applied"]), None if _state["applied"] else _ALREADY_ADVANCED_MARKER


# ---------------------------------------------------------------------------
# Commit (C2, 2026-08-14) — this op's own writes get a named committer: itself.
# ---------------------------------------------------------------------------


def _compose_cascade_commit_message(deliverable_id: str, mutated_paths: List[str]) -> str:
    """Commit message for the cascade's own follow-up commit -- names the
    deliverable and every path it advanced, mirroring
    `post_commit_tail._compose_origin_stub_close_message`'s shape (subject
    line + a bulleted path list) rather than inventing a new one.
    """
    lines = [
        f"deliverable.cascade_terminal: advance {len(mutated_paths)} candidate(s) "
        f"for deliverable_id={deliverable_id}",
        "",
    ]
    for p in mutated_paths:
        lines.append(f"- {p}")
    return "\n".join(lines) + "\n"


def _commit_mutated_paths(
    mutated_paths: List[str], worktree_root: Path, deliverable_id: str
) -> "tuple[Optional[str], Optional[str]]":
    """Commit exactly `mutated_paths` via `git.commit.commit_paths` -- the
    substitute committer this op's own negative-spec never named (see module
    docstring "Negative-spec" and
    archive/specs/2026-08/2026-08-14-cascade-ship-evidence-and-write-durability.md
    at 89e588c7e5^ § C2).

    Never `git add -A`/`.`/`-a` -- `commit_paths` commits exactly the named
    paths, splices the shared index to agree with the new HEAD, and refuses an
    empty or directory-shaped pathspec rather than silently widening it.
    `prefer_deliberate_stage=True` keeps a peer's deliberately staged bytes on a
    committed path.

    Returns `(commit_error, commit_notice)`. `commit_error` is None on a
    landed commit (including one whose only fault is a stale index after the
    ref moved), or a human-readable error string on a commit failure -- the
    caller folds a non-None `commit_error` into the result's `commit_error`
    field (AC8: a commit failure must surface, never be swallowed) without
    touching `exit_code`, which stays keyed off `advanced` alone.
    `commit_paths` reports no stderr, so `commit_notice` is always None.
    """
    message = apply_missing_trailers(
        _compose_cascade_commit_message(deliverable_id, mutated_paths),
        worktree_root,
        mutated_paths,
    )
    try:
        commit_paths(
            worktree_root,
            mutated_paths,
            message,
            prefer_deliberate_stage=True,
            blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=worktree_root),
        )
    except IndexStaleAfterCommit:
        return None, None
    except (CommitRefused, FilterUnsupported, IndexWriteError) as exc:
        return f"deliverable.cascade_terminal: commit failed: {exc}", None
    return None, None


# ---------------------------------------------------------------------------
# JSON-RPC handler
# ---------------------------------------------------------------------------


# `deliverable.cascade_terminal` was DELETED as an op 2026-08-27 under the 200ms
# process-time bar (kill ledger K-104). The dispatchable surface is gone; this
# body survives UNDECORATED because `plan_status_transition._run_cascade`
# imports it by name at call time (a function-local import, to avoid an
# archive_stamp cycle) and the terminal-state cascade still has to run.
#
# The lazy import is why removing this body left the module importable: it would
# have failed only when a plan actually reached a terminal state. Re-adding
# `@register_op` puts a deleted op back over the bar.
def cascade_terminal_sync(params: dict, repo_root: Optional[Path] = None) -> dict:
    """The shared cascade entrypoint, synchronous; `_handler` delegates here.

    Runs with no event loop of its own, so an in-process caller with none
    (`plan_status_transition._run_cascade`) never loads asyncio on a cascade that
    finds no candidate. Leg (b), the only async step, opens a loop per candidate that
    reaches it.

    Precondition on `repo_root`: this MUST be the git COMMON dir (the directory
    ending in `.git`), never the worktree root — `main_worktree_root(repo_root)`
    below takes `.parent`, which only derives the correct worktree root when
    `repo_root` IS the common dir. The router's own JSON-RPC dispatch supplies
    this correctly (C1b-ii convention, see `handoff_children._handoff_has_live_children`'s
    identical precondition note); a caller invoking this handler in-process directly
    (as `plan_status_transition._run_cascade` does) must resolve and pass the common
    dir itself, NOT a raw worktree/repo root — passing the wrong one does not raise,
    it silently scans `<repo_root>.parent/state/handoffs` and finds nothing (a real,
    previously-observed false negative; see `plan_status_transition`'s own
    `git_common_dir`-named binding and its rename note).

    Required params:
        deliverable_id (str) — the join key. Every live handoff whose own frontmatter
                                `deliverable_id` exact-matches this value is a candidate.
        source_kind    (str) — "plan" | "handoff" — the kind of terminal node that fired
                                this cascade. Purely a provenance/labeling input in THIS
                                chunk (only the plan trigger is wired); C6b wires the
                                "handoff" trigger through this SAME entrypoint.
        source_path    (str) — path of the terminal node that fired the cascade. Excluded
                                from its own candidate set when it happens to itself be a
                                live handoff (source_kind == "handoff") — self-advance
                                guard, needed by C6b, harmless no-op for C6's plan trigger.

    Optional params:
        at (str) — ISO-8601 timestamp for `advanced_at`. Defaults to now (UTC) when absent.
        caller_session_id (str) — the invoking session; leg (a) treats a claim held by this
                             exact session as the caller's own, not a foreign live claim.
        target_kind (str) — which kind descriptor's corpus to scan (AC5). Defaults to
                             "handoff" (the pre-existing, only behaviour before this chunk),
                             so every existing caller that omits this param is unaffected.
                             An unregistered value RAISES (fail-loud, AC5) rather than
                             returning an empty candidate set — see `_kind_descriptor`.
                             This chunk (C2) wires the kind descriptor and read side only;
                             C3 owns the per-kind write side this selects into.

    Returns:
        {
          "exit_code": 0 | 1,
          "deliverable_id": ..., "source_kind": ..., "source_path": ...,
          "candidates_matched": <int>,
          "advanced": [{"handoff_path": ..., "message": ...,
                        "baton_rows_advanced": [{"row_id": ..., "message": ...}, ...],
                        "baton_rows_unresolved": [{"row_id": ..., "reason": ...}, ...],
                        "baton_rows_error": <str, present only on a genuine row-resolution
                                             failure -- see cascade_baton_rows.py>}, ...],
          "refused":  [{"handoff_path": ..., "reason": ...}, ...],
          "already_advanced": [{"handoff_path": ..., "reason": ...}, ...],
          "scan_incomplete": <bool>,
          "unreadable": [{"path": ..., "reason": ...}, ...],  # AC6a — only populated
                                                                 # for a strict_unreadable
                                                                 # kind (sizing); always
                                                                 # [] for handoff.
          "error": <str, present iff exit_code==1>,
          "commit_error": <str, present iff the follow-up commit of this run's own
                           mutated paths failed -- see "Commit" below. Independent of
                           exit_code (AC8: a commit failure surfaces without being
                           swallowed, but does not override the advanced-artifact
                           success signal).>,
          "commit_notice": <str, present iff the follow-up commit landed ok AND
                            carried non-empty stderr (C3); `commit_paths` reports
                            none, so this is never set today. Never present
                            alongside commit_error (mutually exclusive: a failed
                            commit's text lives in commit_error, a landed commit's
                            non-empty stderr lives here).>,
        }

    Commit (C2, 2026-08-14): every path this run itself mutated -- every `advanced`
    entry, on both the handoff and sizing kinds -- is committed by this op, in ONE
    follow-up commit scoped to exactly that path list, before this handler returns
    (see `_commit_mutated_paths`). Zero advanced candidates -> zero mutated paths ->
    no commit attempted, no error. A refused or already-advanced candidate
    contributes no path -- `already_advanced` names a candidate this run did NOT
    itself write (see its own docstring below), so it is excluded from the commit
    scope the same way a `refused` candidate is.

    Failure posture (see module docstring): exit_code is 1 whenever `advanced` is empty —
    zero candidates matched, or every candidate matched was refused — mirroring C2's
    "pairs_resolved=0 is never silent" discipline. Every per-target refusal is named in
    `refused` regardless of the aggregate outcome (AC6h).

    `already_advanced` is a DISTINCT list from `refused` (Review: coordinator:code-reviewer
    -- a candidate that cleared the AC6h predicate but turned out already-shipped by the
    time the write lock was acquired, e.g. a genuinely concurrent second trigger racing
    the identical join-closure, is a benign idempotency outcome, not a genuine AC6h
    predicate refusal — folding it into `refused` made the two indistinguishable to a
    caller reading AC6e's provenance/explainability contract).
    """
    deliverable_id: str = (params.get("deliverable_id") or "").strip()
    source_kind: str = (params.get("source_kind") or "").strip()
    source_path: str = (params.get("source_path") or "").strip()
    fallback_sha: str = (params.get("ship_sha") or "").strip().lower()
    at: str = (params.get("at") or "").strip() or _iso_now()
    caller_session_id: str = (params.get("caller_session_id") or "").strip()
    target_kind_name: str = (params.get("target_kind") or "").strip() or "handoff"
    # Fail-loud on an unregistered kind (AC5) — never caught here, propagates
    # as a genuine exception rather than degrading to an empty candidate set.
    target_kind: _KindDescriptor = _kind_descriptor(target_kind_name)

    plan_fk_only = target_kind is _SIZING_KIND and source_kind == "plan" and bool(source_path)
    if not deliverable_id and not plan_fk_only:
        return {
            "exit_code": 1,
            "deliverable_id": deliverable_id,
            "source_kind": source_kind,
            "source_path": source_path,
            "candidates_matched": 0,
            "advanced": [],
            "refused": [],
            "already_advanced": [],
            "scan_incomplete": False,
            "unreadable": [],
            "error": "deliverable.cascade_terminal: 'deliverable_id' is required",
        }
    # Fail-loud on an unenumerated source_kind (Review: coordinator:code-reviewer
    # -- an unvalidated value silently fell into `_advance_one`'s `== "handoff"`
    # gate's else-branch, taking the plan-trigger path and losing Position 1 for
    # any caller that ever passed something other than the exact literal
    # "handoff"). Both current callers pass hardcoded literals, so this is
    # dormant risk today, not a live bug -- validated here so a future third
    # caller errors instead of quietly losing ship evidence.
    if source_kind not in ("plan", "handoff"):
        return {
            "exit_code": 1,
            "deliverable_id": deliverable_id,
            "source_kind": source_kind,
            "source_path": source_path,
            "candidates_matched": 0,
            "advanced": [],
            "refused": [],
            "already_advanced": [],
            "scan_incomplete": False,
            "unreadable": [],
            "error": (
                "deliverable.cascade_terminal: 'source_kind' must be 'plan' or "
                f"'handoff', got {source_kind!r}"
            ),
        }
    if repo_root is None:
        return {
            "exit_code": 1,
            "deliverable_id": deliverable_id,
            "source_kind": source_kind,
            "source_path": source_path,
            "candidates_matched": 0,
            "advanced": [],
            "refused": [],
            "already_advanced": [],
            "scan_incomplete": False,
            "unreadable": [],
            "error": "deliverable.cascade_terminal: repo_root is required (no founding root available)",
        }

    worktree_root = main_worktree_root(repo_root)

    # C1: leg (b) of `_predicate_refusal` (the live-successor check) answers
    # from an index built over this same scan's frontmatter instead of
    # re-reading the corpus per candidate — `corpus_metas` is threaded below.
    corpus_metas: dict = {}

    # Sizing kind's write side (C3) writes the `plan` FK alongside `status:
    # shipped` — normalized worktree-relative posix, matching the vendored
    # schema's `^docs/plans/.+\.md$` pattern, regardless of how `source_path`
    # arrived (absolute, OS-native-separator, or already relative).
    sizing_plan_fk = ""
    # An unresolvable `source_path` (out-of-
    # worktree mount, symlinked temp root, etc.) used to degrade silently to
    # `""` — the record still flips to `shipped` with the `plan` FK dropped
    # and no signal in the response. Track the failure explicitly so the
    # advanced entry can name it (`plan_fk_unresolved`) rather than reading
    # as a clean, unqualified success.
    sizing_plan_fk_unresolved = False
    if target_kind is _SIZING_KIND and source_kind == "plan" and source_path:
        try:
            candidate_source = Path(source_path)
            resolved = candidate_source if candidate_source.is_absolute() else (worktree_root / candidate_source)
            sizing_plan_fk = resolved.resolve().relative_to(worktree_root.resolve()).as_posix()
        except (OSError, ValueError):
            sizing_plan_fk = ""
            sizing_plan_fk_unresolved = True

    candidates, scan_incomplete, unreadable = _collect_live_candidates_for_kind(
        worktree_root, deliverable_id, kind=target_kind, metas_out=corpus_metas,
        plan_fk=sizing_plan_fk,
    )

    # Self-advance guard (needed by C6b's handoff trigger; a no-op for C6's plan
    # trigger, whose source_path is never itself a handoff in this scan surface).
    # `source_path` arrives from `post_commit_tail._run_deliverable_cascade` as
    # `str(handoff_abs)` -- an OS-native absolute path, deliberately never
    # `.as_posix()`-normalized. Safe by construction: the comparison two lines
    # below is `Path(...).resolve()` identity via `contained_path`, not string
    # equality, so an OS-native path string is fine here on any platform,
    # including Windows -- do not "fix" this into a posix-normalized string
    # (Review: coordinator:code-reviewer Finding 5).
    if source_kind == "handoff" and source_path:
        try:
            resolved_source = contained_path(
                Path(source_path), [worktree_root / "state" / "handoffs"]
            )
        except Exception:  # noqa: BLE001
            resolved_source = None
        if resolved_source is not None:
            candidates = [c for c in candidates if c["path"].resolve() != resolved_source]
    extra_sources = [p for p in (params.get("source_paths") or []) if isinstance(p, str)]
    if target_kind is _HANDOFF_KIND:
        candidates = drop_handoff_successors(
            candidates, source_kind, [source_path, *extra_sources], worktree_root
        )

    advanced: List[dict] = []
    refused: List[dict] = []
    already_advanced: List[dict] = []

    # Fixpoint iteration (see module docstring "Fixpoint iteration (chain
    # convergence)") -- `pending` holds candidates not yet finally resolved;
    # a candidate leaves `pending` the moment it advances, is found
    # already-advanced, or a pass's write attempt fails for a reason other
    # than the predicate (all three are terminal outcomes for this run).
    # `refused` is provisional per-pass — REPLACED (never appended twice for
    # the same path) so a candidate refused in an early pass and advanced in
    # a later one appears ONLY in `advanced`, per AC6i provenance coherence.
    pending: List[dict] = list(candidates)
    refused_reason: Dict[str, str] = {}
    # Resolved (realpath) paths of every candidate THIS RUN has itself proven
    # terminal (advanced or found already-advanced) — threaded into leg (b)'s
    # live-successor scan on every subsequent pass so a chain converges
    # without weakening leg (b) for anything this run did NOT itself resolve.
    resolved_this_run: List[str] = []

    max_passes = len(candidates)
    passes_done = 0
    progressed = True
    while pending and progressed and passes_done < max_passes:
        progressed = False
        passes_done += 1
        still_pending: List[dict] = []

        # A pass after the first judges a corpus THIS RUN has itself changed
        # (an earlier pass's advance/write) — leg (b) must see that, so the
        # index is rebuilt from a fresh scan on every pass but the first.
        # At the 95.8%-of-traffic one-candidate shape, max_passes == 1, so
        # this rebuild never fires and the corpus is read exactly once.
        if passes_done > 1:
            corpus_metas = {}
            _collect_live_candidates_for_kind(
                worktree_root, deliverable_id, kind=target_kind, metas_out=corpus_metas,
                plan_fk=sizing_plan_fk,
            )

        for candidate in pending:
            candidate_path: Path = candidate["path"]

            # Re-read the record fresh off disk each pass -- legs (a)/(c)
            # must judge CURRENT state, not a snapshot from before this run's
            # own earlier passes may have changed the corpus around it.
            # Uses `target_kind.reader` (not the handoff-fixed `_read_meta`)
            # so a re-read for the sizing kind actually parses whole-document
            # YAML instead of silently returning `{}` on a file with no
            # `---` frontmatter fences.
            try:
                fm = target_kind.reader(str(candidate_path)) or candidate["fm"]
            except Exception:  # noqa: BLE001 — fall back to the snapshot read at collection time
                fm = candidate["fm"]

            refusal = _predicate_refusal_sync(
                candidate_path,
                fm,
                repo_root,
                exclude_children_check=resolved_this_run,
                kind=target_kind,
                corpus_metas=corpus_metas,
                caller_session_id=caller_session_id,
            )
            if refusal is not None:
                refused_reason[str(candidate_path)] = refusal
                still_pending.append(candidate)
                continue

            if target_kind is _SIZING_KIND:
                # C3's per-kind write side -- never routed through _advance_one
                # (see module docstring / _advance_one_sizing's own docstring
                # for why: it composes ship-commit resolution that has no
                # sizing-schema analogue and would refuse every sizing).
                did_advance, write_refusal = _advance_one_sizing(
                    candidate_path, sizing_plan_fk, repo_root
                )
            else:
                did_advance, write_refusal = _advance_one(
                    candidate_path, deliverable_id, at, repo_root, source_path,
                    source_kind, fallback_sha,
                )
            if did_advance:
                entry = {
                    # "path" alongside the
                    # legacy "handoff_path" key, which the sizing kind's own
                    # tests already assert on and stays for compatibility —
                    # a kind-agnostic name for the growing set of non-handoff
                    # callers.
                    "handoff_path": str(candidate_path),
                    "path": str(candidate_path),
                    "message": (
                        f"advanced (status: shipped{', plan: ' + sizing_plan_fk if sizing_plan_fk else ''})"
                        if target_kind is _SIZING_KIND
                        else f"advanced (deployment_state: shipped, advanced_by: {deliverable_id})"
                    ),
                }
                if target_kind is _SIZING_KIND and sizing_plan_fk_unresolved:
                    # Name the dropped join
                    # rather than let a silent "" pass as a clean success.
                    entry["plan_fk_unresolved"] = source_path
                if target_kind is not _SIZING_KIND:
                    # AC6g depth: the candidate itself just advanced -- also resolve
                    # any rows its OWN body carries (evidence-joined, never blanket;
                    # see cascade_baton_rows.py's own docstring). Composed here, not
                    # re-derived -- deciding WHETHER this candidate advances stays
                    # entirely this module's per-target predicate (AC6h); row
                    # resolution only ever runs for a candidate already decided.
                    # Handoff-kind only: a sizing-object has no baton-row body to
                    # scan, and AC6g's join is defined over roadmap-baton handoffs.
                    baton_rows = resolve_baton_rows(
                        candidate_path, deliverable_id, at, repo_root
                    )
                    entry["baton_rows_advanced"] = baton_rows["advanced"]
                    entry["baton_rows_unresolved"] = baton_rows["unresolved"]
                    if baton_rows.get("error"):
                        entry["baton_rows_error"] = baton_rows["error"]
                advanced.append(entry)
                refused_reason.pop(str(candidate_path), None)
                resolved_this_run.append(str(candidate_path.resolve()))
                progressed = True
            elif write_refusal == _ALREADY_ADVANCED_MARKER:
                already_advanced.append(
                    {"handoff_path": str(candidate_path), "path": str(candidate_path), "reason": write_refusal}
                )
                refused_reason.pop(str(candidate_path), None)
                resolved_this_run.append(str(candidate_path.resolve()))
                progressed = True
            else:
                refused_reason[str(candidate_path)] = write_refusal or "not advanced"
                still_pending.append(candidate)

        pending = still_pending

    # Every candidate still pending when the loop exits (no more progress, or
    # the pass bound was reached) is a genuine, final refusal.
    for candidate in pending:
        path_str = str(candidate["path"])
        refused.append(
            {
                "handoff_path": path_str,
                "path": path_str,
                "reason": refused_reason.get(path_str, "not advanced"),
            }
        )

    # Commit (C2) — every path this run itself mutated (advanced entries only;
    # a refused or already-advanced candidate contributes none) is committed
    # in ONE follow-up commit scoped to exactly that list, before this
    # handler returns. Worktree-relative posix, mirroring the shape
    # `post_commit_tail`'s own follow-up commit paths already carry.
    mutated_paths: List[str] = []
    for entry in advanced:
        candidate_path = Path(entry["path"])
        try:
            rel = candidate_path.resolve().relative_to(worktree_root.resolve()).as_posix()
        except ValueError:
            rel = str(candidate_path)
        mutated_paths.append(rel)

    commit_error: Optional[str] = None
    commit_notice: Optional[str] = None
    if mutated_paths:
        commit_error, commit_notice = _commit_mutated_paths(
            mutated_paths, worktree_root, deliverable_id
        )

    result = {
        "exit_code": 0 if advanced else 1,
        "deliverable_id": deliverable_id,
        "source_kind": source_kind,
        "source_path": source_path,
        "candidates_matched": len(candidates),
        "advanced": advanced,
        "refused": refused,
        "already_advanced": already_advanced,
        "scan_incomplete": scan_incomplete,
        "unreadable": unreadable,
    }
    if commit_error:
        result["commit_error"] = commit_error
    if commit_notice:
        result["commit_notice"] = commit_notice
    if not advanced:
        if not candidates:
            # This message was hardcoded to
            # the handoff kind and named the wrong corpus/artifact class when
            # run with target_kind="sizing" — the zero-candidate path is the
            # only signal an EM gets, so it must name the corpus it actually
            # scanned.
            result["error"] = (
                f"deliverable.cascade_terminal: no live {target_kind.name} in "
                f"{target_kind.corpus_subdir}/ carries deliverable_id={deliverable_id!r} "
                "— nothing to advance"
            )
        else:
            result["error"] = (
                f"deliverable.cascade_terminal: {len(candidates)} candidate(s) matched "
                f"deliverable_id={deliverable_id!r}, none advanced: {len(refused)} refused, "
                f"{len(already_advanced)} already advanced, {len(unreadable)} unreadable"
                + (" — see 'refused'" if refused else "")
            )
    return result


_RUN_KINDS = (("state/sizings/", _SIZING_KIND), ("state/handoffs/", _HANDOFF_KIND))


def cascade_run(
    worktree_root: Path,
    deliverable_id: str,
    record_rels: List[str],
    ship_sha: str,
    *,
    repo_root: Optional[Path] = None,
    plan_path: str = "",
    at: str = "",
    caller_session_id: str = "",
) -> dict:
    """The terminal cascade over exactly `record_rels` -- the sizing and baton
    records a run's own manifest names -- never a corpus scan.

    Same predicate, same per-kind advance, same result shape as
    `cascade_terminal_sync` (minus the follow-up commit: the caller commits the
    paths in `mutated_paths`). A record outside `state/sizings/` and
    `state/handoffs/`, or an unreadable one, is named in `unreadable` and sets
    `scan_incomplete`. A record that is terminal or names another deliverable
    is skipped, as the corpus scan would skip it.

    `repo_root` is the git COMMON dir (defaults to `<worktree_root>/.git`).
    `plan_path` is the plan the run implemented (the sizing `plan` FK);
    `ship_sha` is the handoff `ship-commit` fallback. Leg (b), the live-successor
    check, is run-scoped: it judges over the handoff records in `record_rels`
    only (`handoff_children.has_live_children_among_records`), reading no other
    handoff. Tradeoff: a successor baton outside the run that names a run baton
    as predecessor is not seen here; `cascade_terminal_sync` and the backstop
    sweep keep the corpus-wide check.

    Divergence from `cascade_terminal_sync`: a handoff of ANOTHER deliverable is also admitted when it
    links `plan_path` and every plan it links is implemented (`links_and_all_implemented`). The corpus
    scan never admits it, since widening a scan-fired flip is forbidden.

    The candidate loop restates `cascade_terminal_sync`'s; the only guard against drift between the two
    is `test_cascade_run_outcome_equals_cascade_terminal_sync`.
    """
    worktree_root = Path(worktree_root)
    common_dir = Path(repo_root) if repo_root is not None else worktree_root / ".git"
    at = at or _iso_now()
    sizing_plan_fk = ""
    if plan_path:
        try:
            p = Path(plan_path)
            resolved = p if p.is_absolute() else worktree_root / p
            sizing_plan_fk = resolved.resolve().relative_to(worktree_root.resolve()).as_posix()
        except (OSError, ValueError):
            sizing_plan_fk = ""

    candidates: List[dict] = []
    unreadable: List[dict] = []
    leg_b_scope: List[str] = []
    run_metas: Dict[str, dict] = {}
    for rel in record_rels:
        norm = rel.replace("\\", "/")
        kind = next((k for prefix, k in _RUN_KINDS if norm.startswith(prefix)), None)
        path = worktree_root / norm
        kind_prefix = next((pre for pre, k in _RUN_KINDS if k is kind), "")
        if kind is None or path.suffix != kind.suffix or contained_path(path, [worktree_root / kind_prefix]) is None:
            unreadable.append({"path": norm, "reason": "not a sizing or handoff record"})
            continue
        try:
            fm = kind.reader(str(path))
        except Exception as exc:  # noqa: BLE001 -- named in `unreadable`, never a silent zero
            unreadable.append({"path": norm, "reason": str(exc)})
            continue
        if not fm:
            unreadable.append({"path": norm, "reason": "empty or unparseable record"})
            continue
        if kind is _HANDOFF_KIND:
            abs_path = os.path.abspath(str(path))
            leg_b_scope.append(abs_path)
            run_metas[abs_path] = fm
        artifact_did = fm.get("deliverable_id")
        did_match = bool(deliverable_id) and isinstance(artifact_did, str) and artifact_did.strip() == deliverable_id
        if not did_match and not (
            kind is _SIZING_KIND and sizing_plan_fk and _plan_fk_matches(fm.get("plan"), sizing_plan_fk)
        ):
            from coordinator_core.ops.dispatch_emit.plan_linked_handoffs import links_and_all_implemented

            if not (
                kind is _HANDOFF_KIND
                and sizing_plan_fk
                and links_and_all_implemented(fm, sizing_plan_fk, worktree_root)
            ):
                continue
        if fm.get(kind.lifecycle_field) in kind.terminal_values:
            continue
        candidates.append({"path": path, "fm": fm, "kind": kind})

    advanced: List[dict] = []
    already_advanced: List[dict] = []
    refused_reason: Dict[str, str] = {}
    resolved_this_run: List[str] = []
    pending = list(candidates)
    progressed = True
    passes = 0
    while pending and progressed and passes < len(candidates):
        progressed = False
        passes += 1
        still_pending: List[dict] = []
        for cand in pending:
            path: Path = cand["path"]
            kind = cand["kind"]
            fm = cand["fm"]
            if passes > 1:
                try:
                    fm = kind.reader(str(path)) or fm
                except Exception:  # noqa: BLE001 -- fall back to the snapshot read above
                    pass
            refusal = _predicate_refusal_sync(
                path, fm, common_dir,
                exclude_children_check=resolved_this_run,
                kind=kind,
                leg_b_scope=leg_b_scope if kind is _HANDOFF_KIND else None,
                leg_b_metas=run_metas if kind is _HANDOFF_KIND else None,
                caller_session_id=caller_session_id,
            )
            if refusal is None:
                if kind is _SIZING_KIND:
                    did_advance, write_refusal = _advance_one_sizing(path, sizing_plan_fk, common_dir)
                else:
                    did_advance, write_refusal = _advance_one(
                        path, deliverable_id, at, common_dir, plan_path, "plan", ship_sha,
                    )
            else:
                did_advance, write_refusal = False, refusal
            if did_advance:
                entry = {
                    "handoff_path": str(path),
                    "path": str(path),
                    "message": (
                        f"advanced (status: shipped{', plan: ' + sizing_plan_fk if sizing_plan_fk else ''})"
                        if kind is _SIZING_KIND
                        else f"advanced (deployment_state: shipped, advanced_by: {deliverable_id})"
                    ),
                }
                if kind is _HANDOFF_KIND:
                    baton_rows = resolve_baton_rows(path, deliverable_id, at, common_dir)
                    entry["baton_rows_advanced"] = baton_rows["advanced"]
                    entry["baton_rows_unresolved"] = baton_rows["unresolved"]
                    if baton_rows.get("error"):
                        entry["baton_rows_error"] = baton_rows["error"]
                advanced.append(entry)
                refused_reason.pop(str(path), None)
                resolved_this_run.append(str(path.resolve()))
                progressed = True
            elif refusal is None and write_refusal == _ALREADY_ADVANCED_MARKER:
                already_advanced.append(
                    {"handoff_path": str(path), "path": str(path), "reason": write_refusal}
                )
                refused_reason.pop(str(path), None)
                resolved_this_run.append(str(path.resolve()))
                progressed = True
            else:
                refused_reason[str(path)] = write_refusal or "not advanced"
                still_pending.append(cand)
        pending = still_pending

    refused = [
        {
            "handoff_path": str(c["path"]),
            "path": str(c["path"]),
            "reason": refused_reason.get(str(c["path"]), "not advanced"),
        }
        for c in pending
    ]
    mutated_paths: List[str] = []
    for entry in advanced:
        try:
            mutated_paths.append(
                Path(entry["path"]).resolve().relative_to(worktree_root.resolve()).as_posix()
            )
        except ValueError:
            mutated_paths.append(entry["path"])
    return {
        "exit_code": 0 if advanced else 1,
        "deliverable_id": deliverable_id,
        "source_kind": "plan",
        "source_path": plan_path,
        "candidates_matched": len(candidates),
        "advanced": advanced,
        "refused": refused,
        "already_advanced": already_advanced,
        "scan_incomplete": bool(unreadable),
        "unreadable": unreadable,
        "mutated_paths": mutated_paths,
    }


async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Awaitable form of `cascade_terminal_sync` (see its docstring for params and result).

    Off-loaded to a thread: the sync core runs blocking git and file-lock work, and
    opens its own event loop for leg (b), which cannot nest inside a running one.
    """
    import asyncio

    return await asyncio.to_thread(cascade_terminal_sync, params, repo_root)
