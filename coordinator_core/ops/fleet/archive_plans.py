"""
coordinator_core.ops.fleet.archive_plans — fleet.archive_completed_plans op (K-051).

Purpose: archive terminal, unclaimed plan documents from docs/plans/ into
archive/specs/YYYY-MM/, under the same confirm→act (dry_run:true preview /
dry_run:false act) wire contract every fleet.* archival family shares.

Kill-ledger note: K-051 killed the prior archive_plans.py (deleted along with
its registration) on 2026-08-23; this module is a fresh build against the
current corpus and infrastructure, not a restoration of the deleted code —
see the dispatch brief for this chunk ("Build ONE new op... PM overruled the
kill") and state/audits/2026-08-27-the-archival-occasion-map-re-verified.md
(which found `fleet.archive_completed_plans` unregistered, module absent).

Requirement discharged (not a design carried over from the killed module): a
session's completed plan docs end up archived without the operator doing it
by hand, and the operator can tell whether it happened. The second half is
`_sweep_receipt.record_sweep_outcome`, called on every exit path below.

Two-phase shape, composed from `archive_terminal_handoffs` (THE PRECEDENT for
this family): `plan_sweep` is pure classification (scan, cap-slot, every
exclusion rail) — mutates nothing, commits nothing, spawns nothing.
`apply_sweep` (reused unchanged, imported from `archive_terminal_handoffs` —
it is already move-generic, not handoff-specific: it operates on `Move`
objects via `os.replace` only) applies pre-planned moves with ZERO git
spawns. A future in-plane caller (a ceremony commit sweep, mirroring
`commit_pipeline._run_in_plane_archive_sweep`) composes `plan_sweep` +
`apply_sweep` + its own single batched commit, exactly as the handoff family
does — that wiring is a separate chunk (see this chunk's dispatch brief:
"the EM wires registration after all three land"), not built here.

Terminality predicate (established from the corpus, not guessed): a plan's
frontmatter `status:` in `coordinator_core.lifecycle_constants.
PLAN_ARCHIVABLE_STATUS` ({"implemented", "superseded", "abandoned"}) — the
SAME set `ops.fleet.archive_sizings` cites as precedent for "the archivability
predicate lives in one named constant, not a literal list re-derived per
module", and the set that constant's own docstring identifies as answering
this exact module's question ("can this plan's file be safely git-mv'd into
archive/?").

STATUS ALONE IS NOT TRUSTED, by design (dispatch brief: "mirror how
archive_terminal_handoffs proves terminality rather than trusting a status
field — close-out stamping fails open"). `coordinator_core.ops.
plan_status_transition`'s `stamp-implemented` and `stamp-superseded` are the
plan family's writers of a terminal `status:` value, both reachable only by
an explicit call — nothing today stamps a plan terminal automatically. Each
archives the stamped plan in the same pass (`_archive_stamped_plan`), which
is this module's occasion. A plan can therefore sit at a pre-terminal
status indefinitely after its work is genuinely done (the failure direction
`plan_status_transition` itself calls out as unclosed), which this module
cannot repair — inferring completion from anything OTHER than the status
field would be exactly the "never infer" boundary DR-293 forbids for the
sibling sizing family (archive_sizings.py's own "Never-infer boundary"
section), and re-deriving completion from chunk/spine state here would be a
second, competing terminality oracle the sizing precedent explicitly warns
against. What this module DOES add, mirroring the precedent's own Check 4
(live-claim-holder) rather than blindly trusting a static field the other
direction: a plan already AT a terminal status is still refused if a live
session holds its execute-plan claim (`_common.plan_claim_dir` — built
for exactly this module, per that helper's own docstring), so a plan
mid-execution under a stale-but-not-yet-reopened status is never archived
out from under the session working it. The close-out-never-fires gap stays
open and is out of this chunk's scope — it is a sweep-OCCASION problem
(nothing calls `plan_status_transition stamp-implemented` on a cadence),
not a terminality-PREDICATE problem this op can solve by itself.

Archive destination: archive/specs/YYYY-MM/<filename> — confirmed against
the tree via `coordinator_core.ops.deliverable_rollup`'s own module docstring
("archive/specs/**/*.md — archived plans. `fleet.archive_completed_plans`
moves a plan from docs/plans/ to archive/specs/<YYYY-MM>/ the moment its
status flips terminal") and the live tree
(archive/specs/2026-07/, archive/specs/2026-08/ already populated by hand/
other tooling). YYYY-MM is read from the plan's OWN FILENAME prefix
(YYYY-MM-DD-slug.md), never today's date. The derivation is
`wire_paths.archived_plan_path`, shared with the readers that follow an
archived plan.

Single-flight rail: a dedicated O_EXCL lock file
(<hub>/archive-completed-plans.lock, hub = session_hub_path.hub_for_common), same
acquire/break-stale-lock/release shape as
`archive_terminal_handoffs._acquire_sweep_lock` — copied rather than
imported because that helper's own lock PATH is hardcoded to the handoff
family's filename; the acquire/release LOGIC is small and self-contained
enough that importing it would mean monkeying with a private path constant
in a sibling module, which is worse than the ~30 duplicated lines here.

Spec backlinks:
  - Kill-ledger entry: K-051 (docs/plans/... roadmap-archival-sweeps-03, PM
    overrule 2026-08-27)
  - Precedent: coordinator_core/ops/fleet/archive_terminal_handoffs.py
    (two-phase plan_sweep/apply_sweep shape, single-flight lock rail)
  - Sibling: coordinator_core/ops/fleet/archive_sizings.py (status-only
    terminality, dest-collision predicate, never-infer boundary)
  - Observability artifact: coordinator_core/ops/fleet/_sweep_receipt.py
  - Destination confirmation: coordinator_core/ops/deliverable_rollup.py
    module docstring
  - Terminality vocabulary: coordinator_core/lifecycle_constants.py ::
    PLAN_ARCHIVABLE_STATUS

Negative-spec:
  - Does NOT stamp, flip, upgrade, or infer a plan's `status:` field — read-
    then-move or refuse-to-move only, same never-infer boundary as
    archive_sizings.
  - Does NOT re-derive completion from chunk/spine/AC-table state — status
    is this module's ONLY terminality source, by design (see docstring
    above on why that boundary is deliberate, not an oversight).
  - Does NOT walk a reverse-edge DAG or resolve `shipped_in` — plans carry
    no equivalent of a handoff's succession graph or shipped-commit
    evidence; the childlessness/shipped_in rails are handoff-specific and
    have no plan analogue to port.
  - Does NOT spawn any git process on the classification (`plan_sweep`) or
    apply (`apply_sweep`) path. The standalone op's dry_run:false act path
    still spawns via the shared `archive_and_commit` helper (one commit per
    invocation) — unchanged from every other fleet.* family.
  - Does NOT accept an absent `cap` on the standalone op path — same
    required-cap contract as archive_terminal_handoffs (no unbounded
    default).
  - Does NOT trust a sidecar's own `status:` field for terminality. A
    sidecar (`<date>-slug.<tag>.md` — `.prior-art-check.md`,
    `.plan-coverage-check.md`, `.review.md`, etc.) is review evidence
    ATTACHED to a primary plan, not an independently-lifecycled document; the
    corpus has cases (e.g. `2026-07-04-coordinator-core-global-multiplex-
    migration.md`) where the primary sits at a live `status: draft` while
    its sidecar independently reads `status: implemented`. Trusting the
    sidecar's own status would archive it out from under its still-live
    primary, splitting a plan from its own prior-art/coverage evidence — a
    genuinely corruption-shaped move, not a policy nicety. `_is_sidecar`
    (mirrors `backfill_reference_edges._is_sidecar` /
    `changelog_ops._is_plan_sidecar`, cited by both as this module's
    canonical predicate before it existed here) + `_primary_for_sidecar`
    resolve a sidecar's terminality, claim-liveness, AND archive eligibility
    from its PRIMARY, never from itself. A sidecar whose primary is missing
    or non-terminal is refused (`sidecar-orphan` / `sidecar-follows-primary`)
    rather than archived on its own say-so.
  - Does NOT leave a plan's fire script behind. `<stem>.workflow.mjs` and its
    `<stem>.workflow.mjs.emitted.json` receipt (written beside the plan by
    `emit-dispatch-workflow`) are sidecars under the same rule, and a sidecar
    whose primary is ALREADY in `archive/specs/` follows it there rather than
    reading as an orphan — that is how fire scripts stranded by earlier
    `.md`-only sweeps drain. A fire script with no primary anywhere (a
    baton-keyed or truncated-stem emit) stays, refused as `sidecar-orphan`.

REMOVED 2026-08-27 (PM ruling, abd587695): the in-plane archival sweep
`commit_pipeline._run_in_plane_archive_sweep` and its three legs are GONE from the
commit path. Text below describing it is retained only as history of why this code
looks the way it does -- it asserts nothing about the commit path today. Handoffs are
archived at the occasions that create the work (pickup, workstream-complete,
workday-complete, and the per-artifact lifecycle paths), never by sweeping a corpus on
commit. See state/kill-ledger.md.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from coordinator_core.git.git_state import read_tree_spine
from coordinator_core.liveness import cs_claim_holder_live
from coordinator_core.session.core import resolve_session_id
from coordinator_core.session.liveness import claim_held_by_me
from coordinator_core.session.output_tree_layout import is_month_dir
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle_constants import PLAN_ARCHIVABLE_STATUS
from coordinator_core.ops.fleet._common import (
    Move,
    _is_identical_duplicate,
    _REASON_DEST_CONFLICT,
    archive_and_commit,
    build_act_result,
    build_dry_run_result,
    build_setup_error_result,
    check_repo_root,
    main_worktree_root,
    parse_frontmatter_field,
    parse_frontmatter_status,
    plan_claim_dir,
    rel_id,
    validate_params,
)
from coordinator_core.ops.fleet.archive_terminal_handoffs import apply_sweep
from coordinator_core.wire_paths import archived_plan_path
from coordinator_core.ops.fleet._sweep_receipt import record_sweep_outcome

_LOG = logging.getLogger(__name__)

_OP_KEY = "fleet.archive_completed_plans"
_FAMILY = "plan"

_TERMINAL_STATUSES: frozenset = PLAN_ARCHIVABLE_STATUS

_SCAN_REASON_NOT_TERMINAL = "not-terminal"
_SCAN_REASON_LIVE_CLAIM = "live-claim-holder: a live session holds this plan's execute-plan claim"
_SCAN_REASON_CANNOT_DERIVE_DATE = "cannot-derive-date"
_SCAN_REASON_SIDECAR_ORPHAN = "sidecar-orphan: primary plan not found"
_SCAN_REASON_SIDECAR_FOLLOWS_PRIMARY = "sidecar-follows-primary: primary is not terminal"

_REASON_SIDECAR_DEST_EXISTS = "sidecar-dest-exists: refusing to overwrite an existing archived sidecar"

_EVIDENCE_SUFFIX = ".evidence.yaml"
_SEAM_SUFFIX = ".seam.yaml"
_FIRE_SCRIPT_SUFFIXES = (".workflow.mjs", ".workflow.mjs.emitted.json", _EVIDENCE_SUFFIX, _SEAM_SUFFIX)

# Single-flight lock — same stale-lock tolerance rationale as
# archive_terminal_handoffs._SWEEP_LOCK_STALE_S: sized generously above this
# op's own <500ms budget so a live, merely-slow invocation is never mistaken
# for stale, while a crashed holder self-heals rather than wedging every
# future sweep.
_SWEEP_LOCK_STALE_S = 120.0


def _sweep_lock_path(common_dir: Path) -> Path:
    from coordinator_core.session_hub_path import hub_for_common

    return hub_for_common(common_dir) / "archive-completed-plans.lock"


def _acquire_sweep_lock(common_dir: Path) -> Optional[Path]:
    lock_path = _sweep_lock_path(common_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd)
        return lock_path
    except FileExistsError:
        try:
            age_s = time.time() - lock_path.stat().st_mtime
        except OSError:
            return None
        if age_s <= _SWEEP_LOCK_STALE_S:
            return None
        try:
            lock_path.unlink()
        except OSError:
            return None
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
            return lock_path
        except OSError:
            return None
    except OSError as exc:
        _LOG.warning(
            "archive_plans: sweep-lock acquire failed for %s — %s; "
            "degrading to 'contended' (fail-closed-to-skip)", lock_path, exc,
        )
        return None


def _release_sweep_lock(lock_path: Optional[Path]) -> None:
    if lock_path is None:
        return
    try:
        lock_path.unlink()
    except OSError:
        pass


def _is_sidecar(path: Path) -> bool:
    """Return True if path is a sidecar: a review sidecar (<plan-stem>.<tag>.md)
    or a fire script (<plan-stem>.workflow.mjs[.emitted.json]).

    Mirrors backfill_reference_edges._is_sidecar exactly — THIS module is the
    one those docstrings (backfill_reference_edges.py:106,
    changelog_ops.py:946) already cite as the canonical owner of this
    predicate; it did not previously exist here. A sidecar filename has a
    dot in the stem after stripping `.md`; a primary plan's
    `YYYY-MM-DD-slug.md` stem does not (dashes only).
    """
    return "." in path.stem


def _primary_for_sidecar(path: Path) -> Path:
    primary_stem = path.name.split(".", 1)[0]
    return path.with_name(f"{primary_stem}.md")


def collect_live_plan_paths(worktree_root: Path) -> List[Path]:
    """Return sorted absolute paths for all live plan docs in docs/plans/*.md,
    plus the fire scripts (`_FIRE_SCRIPT_SUFFIXES`) that ride with them.

    Uses iterdir(), NOT glob("*.md") — mirrors
    _common.collect_live_handoff_paths's own documented reason: Path.glob()'s
    selector silently swallows PermissionError while walking a directory it
    cannot fully enumerate, which would make a bare `except OSError` here dead
    code for the exact permission-denied case it exists to guard.

    Raises OSError when docs/plans/ exists but cannot be enumerated — callers
    MUST catch it and degrade to "no live plans visible this call" (never let
    it crash the sweep, never conflate "scan raised" with "directory
    genuinely empty").
    """
    plans_dir = worktree_root / "docs" / "plans"
    if not plans_dir.is_dir():
        return []
    entries = list(plans_dir.iterdir())
    for sub in [e for e in entries if is_month_dir(e.name) and e.is_dir()]:
        entries.extend(sub.iterdir())
    return sorted(
        (
            p.resolve() for p in entries
            if (p.suffix == ".md" or p.name.endswith(_FIRE_SCRIPT_SUFFIXES)) and p.is_file()
        ),
        key=lambda p: (p.name, str(p)),
    )


def plan_archive_dest(worktree_root: Path, plan_path: Path) -> Optional[Path]:
    """Return ``wire_paths.archived_plan_path(worktree_root, plan_path)``, or
    None when the filename carries no YYYY-MM-DD prefix (named skip, no flat
    month-less fallback).

    Invariant: the readers' archive fallback (directives_lessons_plan, the
    dangling-backlink guard) derives the same path, so changing the
    destination here changes it everywhere.
    """
    return archived_plan_path(worktree_root, plan_path)


def _terminal_since(meta_updated: Optional[str], meta_created: Optional[str], plan_path: Path) -> Optional[str]:
    for val in (meta_updated, meta_created):
        if val:
            return str(val)
    try:
        mtime = plan_path.stat().st_mtime
        return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return None


def _is_claim_live(
    common_dir: Path, plan_path: Path, *, exempt_session_id: Optional[str] = None
) -> bool:
    """Check 4 analogue: is this plan's execute-plan claim held by a live
    session? Fail-closed (treated as live/retained) on any liveness-check
    exception, mirroring archive_terminal_handoffs's own Check 4 handling —
    an inability to answer "is the holder alive" must never be read as "no",
    since that direction silently archives a plan out from under a working
    session.

    ``exempt_session_id`` — the ARCHIVING caller's own session id (2026-09-11,
    example-store-repo-fb defect: a session stamping a plan ``implemented`` while
    it still holds that plan's own execute-plan claim was skipped here as
    "claim-held", the common case since the stamper is almost always the
    claimant). When the claim is live AND recorded under this exact id
    (``session.liveness.claim_held_by_me``, the same IDENTITY predicate
    claim-release already uses — never a second, bespoke equality check),
    it is the caller's OWN claim, not a foreign live holder, and does not
    block archival: this function returns ``False`` (not live-as-blocker)
    for that one case. A DIFFERENT live session's claim still blocks
    unchanged — this is an identity exemption for the caller alone, never a
    liveness bypass. ``None`` (the default) preserves prior behaviour
    byte-for-byte: every caller that does not know its own session id gets
    the original "any live claim blocks" answer.
    """
    claim_dir = plan_claim_dir(common_dir, plan_path)
    if not claim_dir.is_dir():
        return False
    try:
        live = bool(cs_claim_holder_live(str(claim_dir)))
    except Exception as exc:  # noqa: BLE001 — fail-closed-to-retain, see docstring
        _LOG.warning(
            "archive_plans: cs_claim_holder_live raised for %s — retaining "
            "(fail-closed-to-keep): %s", claim_dir, exc,
        )
        return True
    if not live:
        return False
    if exempt_session_id:
        try:
            if claim_held_by_me(str(claim_dir), exempt_session_id):
                return False
        except Exception as exc:  # noqa: BLE001 — fail-closed-to-retain: an
            _LOG.warning(
                "archive_plans: claim_held_by_me raised for %s — treating as "
                "foreign (fail-closed-to-keep): %s", claim_dir, exc,
            )
    return True


def _scan_terminal(
    worktree_root: Path,
    common_dir: Path,
    *,
    skipped: Optional[List[dict]] = None,
    exempt_session_id: Optional[str] = None,
) -> List[Tuple[Path, str, str, Optional[str]]]:
    """Return every terminal, unclaimed plan candidate — UNCAPPED, oldest-first
    (by filename, which carries the YYYY-MM-DD prefix) — as (path, note,
    status, terminal_since) tuples.

    Cap enforcement happens in the caller, over this function's already-
    sorted output — same split as archive_terminal_handoffs._scan_terminal.

    `skipped` — opt-in out-param. Every rail that refuses a candidate appends
    `{id, reason}`, so a refusal is observable instead of vanishing into a
    bare `continue` (mirrors the precedent's own AC-2 discharge).

    `exempt_session_id` — threaded straight through to every `_is_claim_live`
    call site below (see that function's own docstring); `None` preserves
    prior behaviour unchanged.
    """
    results: List[Tuple[Path, str, str, Optional[str]]] = []
    try:
        live_paths = collect_live_plan_paths(worktree_root)
    except OSError as exc:
        plans_dir = worktree_root / "docs" / "plans"
        _LOG.warning(
            "_scan_terminal: cannot scan live plans under %s — %s; "
            "returning zero candidates (degrade safe)", plans_dir, exc,
        )
        return results

    def _refuse(candidate_id: str, reason: str) -> None:
        if skipped is not None:
            skipped.append({"id": candidate_id, "reason": reason})

    for p in live_paths:
        rel = rel_id(p, worktree_root)

        if _is_sidecar(p):
            primary = _primary_for_sidecar(p)
            if not primary.is_file():
                archived_primary = plan_archive_dest(worktree_root, primary)
                if archived_primary is None or not archived_primary.is_file():
                    _refuse(rel, f"{_SCAN_REASON_SIDECAR_ORPHAN}: expected {primary.name!r}")
                    continue
                terminal_since = _terminal_since(
                    parse_frontmatter_field(archived_primary, "updated"),
                    parse_frontmatter_field(archived_primary, "created"),
                    archived_primary,
                )
                note = f"sidecar of already-archived {rel_id(archived_primary, worktree_root)}"
                results.append((p, note, "archived", terminal_since))
                continue
            primary_status = parse_frontmatter_status(primary)
            primary_normalized = (primary_status or "").strip().lower()
            if primary_normalized not in _TERMINAL_STATUSES:
                _refuse(
                    rel,
                    f"{_SCAN_REASON_SIDECAR_FOLLOWS_PRIMARY}: primary {primary.name!r} "
                    f"status={primary_status!r} (not in {sorted(_TERMINAL_STATUSES)!r})",
                )
                continue
            if plan_archive_dest(worktree_root, p) is None:
                _refuse(rel, f"{_SCAN_REASON_CANNOT_DERIVE_DATE}: filename {p.name!r} has no YYYY-MM-DD prefix")
                continue
            if _is_claim_live(common_dir, primary, exempt_session_id=exempt_session_id):
                _refuse(rel, _SCAN_REASON_LIVE_CLAIM)
                continue
            updated = parse_frontmatter_field(primary, "updated")
            created = parse_frontmatter_field(primary, "created")
            terminal_since = _terminal_since(updated, created, primary)
            note = f"sidecar of {rel_id(primary, worktree_root)}; primary status={primary_status}"
            results.append((p, note, primary_status or "", terminal_since))
            continue

        status = parse_frontmatter_status(p)
        normalized = (status or "").strip().lower()
        if normalized not in _TERMINAL_STATUSES:
            _refuse(rel, f"{_SCAN_REASON_NOT_TERMINAL}: status={status!r} (not in {sorted(_TERMINAL_STATUSES)!r})")
            continue

        if plan_archive_dest(worktree_root, p) is None:
            _refuse(rel, f"{_SCAN_REASON_CANNOT_DERIVE_DATE}: filename {p.name!r} has no YYYY-MM-DD prefix")
            continue

        if _is_claim_live(common_dir, p, exempt_session_id=exempt_session_id):
            _refuse(rel, _SCAN_REASON_LIVE_CLAIM)
            continue

        updated = parse_frontmatter_field(p, "updated")
        created = parse_frontmatter_field(p, "created")
        terminal_since = _terminal_since(updated, created, p)
        title = parse_frontmatter_field(p, "title") or p.stem
        note = f"status={status}; no live claim"
        results.append((p, note, status or "", terminal_since))

    results.sort(key=lambda t: t[0].name)
    return results


def _split_at_cap(ids: List[str], worktree_root: Path, cap: int) -> Tuple[set, set]:
    """Split ``ids`` (oldest first) into (allowed, deferred) at ``cap`` UNITS.

    A unit is a primary plan plus every sidecar of it, so the cap can never
    archive a sidecar while deferring the primary it follows (or vice versa).
    """
    unit_of = {
        cid: (_primary_for_sidecar(worktree_root / cid) if _is_sidecar(Path(cid)) else worktree_root / cid)
        for cid in ids
    }
    allowed_units = set(list(dict.fromkeys(unit_of[cid] for cid in ids))[:cap])
    allowed = {cid for cid in ids if unit_of[cid] in allowed_units}
    return allowed, set(ids) - allowed


def plan_sweep(
    worktree_root: Path,
    common_dir: Path,
    cap: int,
    *,
    candidate_ids: Optional[List[str]] = None,
    scan_skipped: Optional[List[dict]] = None,
    exempt_session_id: Optional[str] = None,
) -> Tuple[List[Move], List[dict]]:
    terminal = _scan_terminal(
        worktree_root, common_dir, skipped=scan_skipped, exempt_session_id=exempt_session_id,
    )
    terminal_by_id = {rel_id(p, worktree_root): (p, note) for p, note, _status, _ts in terminal}

    moves: List[Move] = []
    skipped: List[dict] = []

    def _plan_one(cid: str) -> None:
        plan_path, _note = terminal_by_id[cid]
        dst = plan_archive_dest(worktree_root, plan_path)
        if dst is None:
            skipped.append({"id": cid, "reason": _SCAN_REASON_CANNOT_DERIVE_DATE})
            return
        force = False
        if dst.exists():
            if not _is_identical_duplicate(plan_path, dst):
                _LOG.warning(
                    "archive_plans: %s NOT archived — a DIFFERENT file already "
                    "occupies the archive destination %s.",
                    cid, rel_id(dst, worktree_root),
                )
                skipped.append({"id": cid, "reason": _REASON_DEST_CONFLICT})
                return
            force = True
        moves.append(Move(src=plan_path, dst=dst, candidate_id=cid, force=force))

    if candidate_ids is None:
        ordered_ids = list(terminal_by_id.keys())
        _allowed, deferred_ids = _split_at_cap(ordered_ids, worktree_root, cap)
        for cid in ordered_ids:
            if cid in deferred_ids:
                skipped.append({"id": cid, "reason": f"deferred-cap: invocation cap ({cap}) reached"})
                continue
            _plan_one(cid)
        return moves, skipped

    requested_set = set(candidate_ids)
    oldest_first_requested = [cid for cid in terminal_by_id if cid in requested_set]
    allowed_ids, deferred_ids = _split_at_cap(oldest_first_requested, worktree_root, cap)

    for cid in candidate_ids:
        if cid not in terminal_by_id:
            src_guess = worktree_root / cid
            if not src_guess.exists():
                skipped.append({"id": cid, "reason": "already-archived"})
            else:
                skipped.append({"id": cid, "reason": "terminality-drift: no longer classifies as terminal"})
            continue
        if cid in deferred_ids:
            skipped.append({"id": cid, "reason": f"deferred-cap: invocation cap ({cap}) reached"})
            continue
        if cid not in allowed_ids:
            skipped.append({"id": cid, "reason": "duplicate-candidate-id"})
            continue
        _plan_one(cid)
        allowed_ids.discard(cid)

    return moves, skipped


__all__ = ["plan_sweep", "apply_sweep", "collect_live_plan_paths", "plan_archive_dest"]


def _partition_untracked_sidecars(
    worktree_root: Path,
    moves: List[Move],
) -> Tuple[List[Move], List[Move]]:
    sidecar_moves = [m for m in moves if _is_sidecar(m.src)]
    if not sidecar_moves:
        return moves, []

    src_rels = [rel_id(m.src, worktree_root) for m in sidecar_moves]
    spine = read_tree_spine(worktree_root, src_rels)

    def _is_tracked(move: Move) -> bool:
        if spine is None:
            return True
        rel = rel_id(move.src, worktree_root)
        parent, _, leaf = rel.rpartition("/")
        return spine.get(parent, {}).get(leaf) is not None

    untracked = [m for m in sidecar_moves if not _is_tracked(m)]
    # Row evidence is a durable record that `evidence-append` writes without committing; it
    # lands in the archive commit, hashed from disk. Seam records (prep, fire, wave-N) are the
    # same kind of durable record. Only the gitignored fire scripts move as plain files.
    adopted = {m.candidate_id for m in untracked if m.src.name.endswith((_EVIDENCE_SUFFIX, _SEAM_SUFFIX))}
    untracked_sidecar_ids = {m.candidate_id for m in untracked} - adopted
    moves = [m._replace(restage_src=True) if m.candidate_id in adopted else m for m in moves]
    if not untracked_sidecar_ids:
        return moves, []

    commit_moves = [m for m in moves if m.candidate_id not in untracked_sidecar_ids]
    fs_sidecar_moves = [m for m in moves if m.candidate_id in untracked_sidecar_ids]
    return commit_moves, fs_sidecar_moves


def _apply_untracked_sidecar_moves(moves: List[Move]) -> Tuple[List[dict], List[dict]]:
    """Plain filesystem rename for sidecars with no HEAD tree entry.

    Called ONLY after the tracked batch's `archive_and_commit` call (if any)
    has returned — never before — so an untracked fire-script sidecar can
    never land in the archive tree ahead of its primary's own commit. This
    is a pure `os.replace`: no git spawn, no commit, no index interaction of
    any kind — the file was never tracked, so there is nothing for git to
    know about.

    An existing destination is a named refusal (`sidecar-dest-exists`),
    never an overwrite: an untracked sidecar carries no committed history to
    diff against, so there is no safe "identical duplicate" check to fall
    back on the way `_is_identical_duplicate` gives tracked moves — see this
    module's own negative-spec.

    ALL-OR-NOTHING PER PLAN, never a transaction across the whole call. A
    plan's untracked sidecars (`.workflow.mjs` and its `.emitted.json`) carry
    DIFFERENT `candidate_id`s each (one per file, not one per plan — see
    `plan_sweep`), so `candidate_id` cannot be the grouping key; the unit
    that must travel together is whatever shares one primary plan, derived
    via `_primary_for_sidecar(move.src)` (the same derivation
    `_partition_untracked_sidecars` implicitly relies on to route sidecars
    alongside their primary's own archival cycle). If a later sibling's
    `os.replace` raises (e.g. its destination directory was removed mid-run
    by a peer), the sidecar(s) already moved for that SAME primary are
    rolled back via a reverse `os.replace` before either is reported, so the
    pair is never left split across two directories with no named
    re-driving path. This is honest about what it can guarantee: the
    rollback is itself a best-effort `os.replace`, and a rollback that ALSO
    raises is logged and the affected ids are still reported failed — there
    is no third leg to fall back to for a destination or source that has
    gone missing on both sides. A different plan's moves are never rolled
    back by another's failure: only sidecars sharing one primary are one
    unit.
    """
    acted: List[dict] = []
    failed: List[dict] = []

    moves_by_primary: "dict[Path, List[Move]]" = {}
    order: List[Path] = []
    for move in moves:
        primary = _primary_for_sidecar(move.src)
        if primary not in moves_by_primary:
            moves_by_primary[primary] = []
            order.append(primary)
        moves_by_primary[primary].append(move)

    for primary in order:
        group = moves_by_primary[primary]
        completed: List[Move] = []
        group_failed: List[dict] = []
        for move in group:
            cause: Optional[str] = None
            if move.dst.exists():
                cause = _REASON_SIDECAR_DEST_EXISTS
                this_failure = {"id": move.candidate_id, "reason": _REASON_SIDECAR_DEST_EXISTS}
            else:
                try:
                    move.dst.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(str(move.src), str(move.dst))
                except OSError as exc:
                    cause = str(exc)
                    this_failure = {"id": move.candidate_id, "reason": f"sidecar-replace-failed: {exc}"}
            if cause is None:
                completed.append(move)
                continue
            for done in reversed(completed):
                try:
                    os.replace(str(done.dst), str(done.src))
                except OSError as rollback_exc:
                    _LOG.warning(
                        "archive_plans: rollback of sidecar %s -> %s failed after "
                        "sibling sidecar move for primary=%s failed (%s): %s",
                        done.dst, done.src, primary, cause, rollback_exc,
                    )
            group_failed.extend(
                {
                    "id": m.candidate_id,
                    "reason": f"sidecar-set-rolled-back: sibling sidecar move failed: {cause}",
                }
                for m in completed
            )
            group_failed.append(this_failure)
            completed = []
            break
        if group_failed:
            failed.extend(group_failed)
        else:
            acted.extend({"id": m.candidate_id, "archived": True} for m in completed)

    return acted, failed


def _caller_session_id() -> Optional[str]:
    return resolve_session_id() or None


def _handle_act(
    mode: str,
    worktree_root: Path,
    common_dir: Path,
    candidate_ids: List[str],
    cap: int,
) -> dict:
    """Act path: re-verify each candidate_id at act time, cap the moves
    ACTUALLY APPLIED this invocation to `cap`, defer the rest with a named
    reason. Records the sweep outcome to the receipt on every branch.

    Untracked fire-script sidecars are split out of the commit batch by
    `_partition_untracked_sidecars` and applied via a plain filesystem
    rename (`_apply_untracked_sidecar_moves`) AFTER the tracked-commit call
    below returns — see both helpers' own docstrings.
    """
    moves, skipped = plan_sweep(
        worktree_root, common_dir, cap, candidate_ids=candidate_ids,
        exempt_session_id=_caller_session_id(),
    )

    acted: List[dict] = []
    failed: List[dict] = []

    commit_moves, fs_sidecar_moves = _partition_untracked_sidecars(worktree_root, moves)

    if commit_moves:
        import asyncio

        n = len(commit_moves)
        commit_subject = (
            f"fleet: archive {n} terminal plan(s)\n\n"
            f"Archived via {_OP_KEY} (dry_run:false)."
        )
        try:
            new_acted, new_failed = asyncio.run(
                archive_and_commit(
                    worktree_root=worktree_root,
                    moves=commit_moves,
                    subject=commit_subject,
                )
            )
        except Exception as exc:  # noqa: BLE001 — always report a receipt, never raise past this seam
            _LOG.warning("archive_plans: archive_and_commit raised — %s", exc)
            record_sweep_outcome(common_dir, _OP_KEY, "failed", count=len(moves), detail=str(exc))
            return build_act_result(mode, [], skipped, [
                {"id": m.candidate_id, "reason": f"commit-failed: {exc}"} for m in commit_moves
            ] + [
                {"id": m.candidate_id, "reason": f"commit-failed: {exc}; sidecar rename not attempted"}
                for m in fs_sidecar_moves
            ])
        acted.extend(new_acted)
        failed.extend(new_failed)

    if fs_sidecar_moves:
        fs_acted, fs_failed = _apply_untracked_sidecar_moves(fs_sidecar_moves)
        acted.extend(fs_acted)
        failed.extend(fs_failed)

    if failed:
        record_sweep_outcome(common_dir, _OP_KEY, "failed", count=len(failed), detail=str(failed[:5]))
    elif acted:
        record_sweep_outcome(common_dir, _OP_KEY, "applied", count=len(acted))
    else:
        record_sweep_outcome(common_dir, _OP_KEY, "nothing-to-do", count=0)

    return build_act_result(mode, acted, skipped, failed)


@register_op("fleet.archive_completed_plans")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """fleet.archive_completed_plans — cap-bounded terminal-plan archiver.

    Wire contract: coordinator_core/contract/cockpit-invoke-producer-contract.md.
    Mirrors archive_terminal_handoffs._handler's shape verbatim (same
    validate_params -> cap-required-int -> repo_root/D3 -> single-flight-lock
    -> dry_run branch structure); see that handler's own docstring for the
    contract this reproduces.

    dry_run:true  → preview: enumerate terminal plan/sidecar candidates
                    (`_scan_terminal`), capped oldest-first at `cap`; excess
                    candidates are named in the additive `deferred` key.
    dry_run:false → act: re-verify + move up to `cap` of the caller-supplied
                    candidate_ids, oldest-first (`_handle_act`); excess
                    candidate_ids are skipped with reason "deferred-cap".

    repo_root arg is the git common dir (_OP_KEY_SCOPE="common_dir").

    SYNCHRONOUS — mirrors archive_terminal_handoffs._handler's own C2
    rationale (docstring above verbatim): the dispatcher already offloads a
    sync handler to a thread and applies the per-op timeout itself; the ACT
    path's own asyncio.run(...) boundary is _handle_act's, not this
    handler's.
    """
    common_dir = Path(repo_root) if repo_root is not None else None

    def _setup_error(mode, dry_run, reason: str) -> dict:
        if common_dir is not None:
            record_sweep_outcome(common_dir, _OP_KEY, "failed", count=0, detail=reason)
        return build_setup_error_result(mode, dry_run, reason)

    parsed = validate_params(params)
    if isinstance(parsed, dict):
        if common_dir is not None:
            record_sweep_outcome(
                common_dir, _OP_KEY, "failed", count=0,
                detail=f"validate_params rejected params: {params!r}",
            )
        return parsed

    mode, dry_run, candidate_ids = parsed

    cap = params.get("cap")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
        return _setup_error(
            mode, dry_run,
            f"cap is required and must be a positive int, got {cap!r} — "
            f"no unbounded default",
        )

    if repo_root is None:
        _LOG.error("fleet.archive_completed_plans: repo_root handler arg is None")
        return build_setup_error_result(mode, dry_run, "repo_root handler arg is None")

    worktree = main_worktree_root(common_dir)

    mismatch = check_repo_root(params.get("repo_root"), common_dir)
    if mismatch:
        return _setup_error(mode, dry_run, mismatch)

    lock_path = _acquire_sweep_lock(common_dir)
    if lock_path is None:
        if dry_run:
            result = build_dry_run_result(mode, [])
        else:
            result = build_act_result(mode, [], [], [])
        result["contended"] = True
        return result

    try:
        if dry_run:
            terminal = _scan_terminal(
                worktree, common_dir, exempt_session_id=_caller_session_id(),
            )
            accepted = terminal[:cap]
            deferred = terminal[cap:]
            candidates = []
            for plan_path, note, status_label, terminal_since in accepted:
                candidates.append({
                    "id": rel_id(plan_path, worktree),
                    "title": parse_frontmatter_field(plan_path, "title") or plan_path.stem,
                    "status": status_label,
                    "family": _FAMILY,
                    "terminal_since": terminal_since,
                    "note": note,
                })
            result = build_dry_run_result(mode, candidates)
            if deferred:
                result["deferred"] = {
                    "count": len(deferred),
                    "ids": [rel_id(p, worktree) for p, _n, _s, _t in deferred],
                }
            return result

        if candidate_ids is None:
            return build_setup_error_result(
                mode, dry_run,
                "candidate_ids resolved to None on the act path after "
                "validate_params accepted it — contract violation, refusing",
            )

        return _handle_act(mode, worktree, common_dir, candidate_ids, cap)
    finally:
        _release_sweep_lock(lock_path)

