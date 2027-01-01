"""
coordinator_core.housekeeping.cycle — Step E (one move + ONE commit) and the
assembled `run(...)` entry point the falsifier targets as
`module:coordinator_core.housekeeping.cycle:run`.

Cite (BINDING): docs/research/2026-08-29-housekeeping-v2-target-shape.md § 2
pseudocode step E and the whole-cycle `housekeeping(repo, cap)` wrapper;
docs/plans/2026-08-29-the-housekeeping-cycle-stops-committing.md § C6c;
DR-384-the-housekeeping-cycle-archives-through.md (ratified 2026-08-29 —
this module composes `ops/fleet/_common.py :: archive_and_commit`, an
existing DR-211-D1-sanctioned primitive, and thereby EXTENDS DR-211 rather
than falling under it — same reading DR-270 gave `queue.close`).

Step E lands the terminal set (C6b's `compute_terminal_set` output) through
the EXISTING archival seam — `ops/fleet/_common.py :: archive_and_commit` —
authoring NO new commit route. That function os.replaces each `Move`
in-process and lands the whole batch as ONE commit via
`ops.ceremony.git_native._commit_via_head_spine` under a locked `cas_ref`
compare-and-swap; see its own docstring for the full mechanism (DR-211
D3/D4 compliance, the HEAD-race CAS, dst-exists / untracked-at-head
refusals, 100755 mode preservation). This module does not re-derive any of
that.

Three routes considered and rejected before landing on `archive_and_commit`
(so nobody re-derives them):
  - a private `GIT_INDEX_FILE` dance (read-tree/write-tree/commit-tree/
    update-ref) — RETIRED 2026-08-26; `_common.py`'s own docstring says the
    dance "is GONE", and a variant seeded by copying `.git/index` is not
    merely retired but INCORRECT (a whole-repo tree copy silently reverts
    any peer commit landed since the copy; an update-ref CAS does not catch
    it because the parent is right and the tree is wrong).
  - porcelain `git add -- <paths>` + `git commit -- <paths>` — correct and
    DR-211 D3-compliant, but measured 375ms / 2 spawns. Strictly worse than
    the seam.
  - removing the commit from the cycle entirely — forbidden by DR-211 D5.

Failure-surface disposition (D5 forbids a half state — complete-or-restore,
never leave-and-log):

  - `os.replace` fails partway through a batch (some moved, some not):
    handled INSIDE `archive_and_commit` — every acted move is reversed via
    `Path.rename` back to src and reclassified into `failed[]` before that
    function returns. This module never sees a partially-applied batch; it
    only ever sees a clean `(acted, failed)` pair.
  - the seam's `cas_ref` refuses because a peer moved HEAD: also handled
    INSIDE `archive_and_commit` — every acted item (os.replace already
    landed on disk) is reversed and reclassified to `failed[]` before
    return, same as the write-fails-partway case above.
  - a move is refused `dst-exists` or `untracked-at-head`: the move was
    never applied (os.replace was never called for it), so there is
    nothing to restore — the item lands directly in `failed[]`.
  This module's own contribution to that discipline is simply NOT to
  second-guess `archive_and_commit`'s `(acted, failed)` split: `acted`
  items are reported archived, `failed` items are reported failed, and
  nothing here retries, patches, or partially applies either list.

After a successful batch, the archive candidate index is warmed by
`archive_index.revalidate` (C4's cheap, spawn-free `os.scandir`+stat leg) —
the moved records now exist on disk at their `dst` paths, and revalidate
picks up exactly that changed subset. Mirrors the pseudocode's
`archive_idx.add(terminal)` without a new `ArchiveIndex.add` method:
`revalidate` is the sanctioned, already-tested way this index absorbs a
disk change, spawn-free by its own budget (5ms leg, C4).

`run(...)` assembles the whole cycle — steps A (`corpus.read_live_corpus`),
B (`archive_index.build_index`), C (`gate_clear.evaluate_gate_clear` /
`apply_gate_clear`, resolved via `resolve.make_resolver`), D
(`terminal.compute_terminal_set`), and E (the move + commit inline in
`run(...)` itself) — in one synchronous call, matching the
falsifier's `fn(repo_root: str, cap: int) -> dict` contract
(docs/plans/2026-08-29-the-housekeeping-cycle-stops-committing.falsifier.py
:: `measure_via_module`).

Negative-spec: this module does not walk `state/handoffs/` or
`archive/handoffs/` itself (C3/C4's job), does not decide gate-clear
semantics (C6's job) or the terminal-set membership rules (C6b's job), and
never opens a second commit route beyond `archive_and_commit` — a variant
that stages via `git add`/a private index, or that commits per-item instead
of once per batch, is the regression this module's own test suite exists
to catch.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from coordinator_core import machine_resolver
from coordinator_core.housekeeping import archive_index as archive_index_mod
from coordinator_core.housekeeping.archive_index import ArchiveIndex
from coordinator_core.housekeeping.corpus import LIVE_CORPUS_KEYS, read_live_corpus
from coordinator_core.housekeeping.gate_clear import (
    CONFLICT,
    apply_gate_clear,
    dead_blocker_reason,
    evaluate_gate_clear,
    record_after_clear,
)
from coordinator_core.housekeeping.resolve import make_resolver
from coordinator_core.housekeeping.terminal import (
    TERMINAL_DEPLOYMENT_STATES,
    TerminalEntry,
    compute_terminal_set,
)
from coordinator_core.git_lock_retry import is_lock_contention
from coordinator_core.ipc import register_op
from coordinator_core.ops.deletion_journal import trigger_scope
from coordinator_core.lifecycle import git_common_dir, main_worktree_root
from coordinator_core.locked_write import MutateAbort, locked_rmw
from coordinator_core.memo_corpus import memo_corpus_root
from coordinator_core.ops.fleet import archive_actioned_memos
from coordinator_core.ops.fleet._common import Move, archive_and_commit, handoff_archive_dest
from coordinator_core.ops.fleet.archive_terminal_handoffs import _dirty_handoff_relpaths
from coordinator_core.ops.fleet.prune_emitted import prune_emitted_output
from coordinator_core.ops.repo_scratch_sweep import sweep_repo_scratch
from coordinator_core.wire_paths import rel_id

_LOG = logging.getLogger(__name__)

PathLike = Union[str, Path]

#: The `deployment_state` value C6's gate-clear machinery acts on — mirrors
#: `gate_clear._AWAITING_GATE` (not re-imported: that name is module-private
#: there, and this module's own scope is which records to OFFER to
#: `evaluate_gate_clear`, not gate-clear's own internal vocabulary).
_AWAITING_GATE = "awaiting_gate"

#: The machine setting without whose `yes` the cycle deletes no old file.
_TIDY_KEY = "native.tidy"

#: Extra frontmatter keys the cycle's one live read carries so the post-commit redrive needs no second read.
_REDRIVE_KEYS: Tuple[str, ...] = ("deliverable_id", "shipped_in")

_EMPTY_REDRIVE: Dict[str, Any] = {
    "advanced": [], "refused": [], "commit_shas": [], "scan_incomplete": False, "errors": [],
}


def _redrive_and_report(
    common_dir: Path,
    worktree_root: Path,
    records: Dict[Path, Dict[str, Any]],
    moved_dst: Dict[str, Path],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Redrive batons whose terminal handoff or plan already licenses advancing them, and list
    plans parked at landed. Never raises: a failure lands in the redrive result's `errors`.

    `moved_dst` maps a live handoff relpath to the archive destination it was just moved to; a
    terminal record keys `handoff_metas` by that destination, an unmoved one by its live path.
    """
    metas: Dict[str, Dict[str, Any]] = {}
    for path, record in records.items():
        if record.get("deployment_state") not in TERMINAL_DEPLOYMENT_STATES:
            continue
        rel = rel_id(path, worktree_root)
        dst = moved_dst.get(rel)
        metas[rel_id(dst, worktree_root) if dst is not None else rel] = record
    try:
        from coordinator_core.ops.cascade_backstop_sweep import plan_frontmatters
        from coordinator_core.ops.cascade_redrive import landed_parked, redrive_terminal_divergences

        plan_fms = plan_frontmatters(worktree_root)
        redrive = redrive_terminal_divergences(common_dir, handoff_metas=metas, plan_fms=plan_fms)
        parked = landed_parked(worktree_root, plan_fms=plan_fms)
    except Exception as exc:  # noqa: BLE001 -- the redrive leg never fails the cycle
        return (
            {**_EMPTY_REDRIVE, "scan_incomplete": True,
             "errors": [{"deliverable_id": None, "error": f"{type(exc).__name__}: {exc}"}]},
            [],
        )
    return redrive, parked


def _transition_target_rel(worktree_root: Path, transition_params: Any) -> Set[str]:
    if not isinstance(transition_params, dict):
        return set()
    named = transition_params.get("handoff_path")
    if not named:
        return set()
    # `handoff_path` arrives REPO-RELATIVE from the real callers
    # (`baton_assemble/apply.py` builds `repo_root / predecessor_path` from
    # the same string). Resolving it bare would resolve against the process
    # CWD, so on any caller whose CWD is not the worktree root the exclusion
    # would silently match nothing -- a fail-OPEN on the one rail whose whole
    # job is to stop the sweep touching another leg's handoff.
    candidate = Path(named)
    root = worktree_root.resolve()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        return {candidate.resolve().relative_to(root).as_posix()}
    except (ValueError, OSError):
        return set()


def _evaluate_gates(
    records: Dict[Path, Dict[str, Any]],
    resolver: Any,
    worktree_root: Path,
    dead_blockers: List[Dict[str, Any]],
    unresolvable: List[Dict[str, Any]],
    held: List[Dict[str, Any]],
) -> List[Tuple[Path, Dict[str, Any]]]:
    """The gated records whose gate clears now, in corpus order. A gate clears
    only when every blocker resolves to a positively terminal record. An id
    that resolves to no record (a stub or roadmap id, a deliverable id, a peer
    name) is unknown, not dead: it stays gated and lands in `unresolvable`.
    `dead_blockers` takes only gates that can never clear (no blocker named,
    or an id that matches several distinct records). A gate whose blockers are
    over but that something else holds lands in `held`. Pure: no reads, no writes."""
    clearing: List[Tuple[Path, Dict[str, Any]]] = []
    for path, record in records.items():
        if record.get("deployment_state") != _AWAITING_GATE:
            continue
        verdict = evaluate_gate_clear(record, resolver)
        reason = dead_blocker_reason(verdict)
        if reason is not None:
            finding = {
                "id": rel_id(path, worktree_root),
                "blocker_id": verdict.blocker_id,
                "reason": reason,
            }
            (unresolvable if reason == "unresolved" else dead_blockers).append(finding)
        if verdict.held_by:
            held.append({"id": rel_id(path, worktree_root), "held_by": list(verdict.held_by)})
        if verdict.clears:
            clearing.append((path, record))
    return clearing


def plan_gate_releases(worktree_root: Path, common_dir: Path) -> Dict[str, Any]:
    """What the close pass would release, without writing: `would_release`
    (repo-relative ids), `gates_held` and `dead_blockers`. The dry-run counterpart of the
    close pass in `run`, sharing `_evaluate_gates` so the two cannot diverge."""
    archive_dir = worktree_root / "archive" / "handoffs"
    records = read_live_corpus(worktree_root / "state" / "handoffs").records
    if archive_dir.is_dir():
        archive_idx, _ = archive_index_mod.open_index(
            archive_dir, archive_index_mod.cache_path_for(common_dir)
        )
    else:
        archive_idx = ArchiveIndex(archive_dir=archive_dir)
    dead: List[Dict[str, Any]] = []
    unknown: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    clearing = _evaluate_gates(
        records, make_resolver(records, archive_idx), worktree_root, dead, unknown, held
    )
    return {
        "would_release": sorted(rel_id(p, worktree_root) for p, _ in clearing),
        "gates_held": sorted(held, key=lambda item: item["id"]),
        "dead_blockers": sorted(dead, key=lambda item: item["id"]),
        "unresolvable_blockers": sorted(unknown, key=lambda item: item["id"]),
    }


def _restore_clears(
    worktree_root: Path,
    clear_state: Dict[str, Tuple[Path, bytes, str]],
    ids: Set[str],
) -> None:
    """Put back the pre-release bytes for `ids` whose release did not land in
    a commit. Only a file still holding exactly the text this cycle wrote is
    touched; anything a peer changed since is theirs. Bytes, not text: the
    original may be CRLF, which a text round-trip would rewrite."""
    for cid in ids:
        path, old_bytes, new_text = clear_state[cid]

        def mutate(current: str, path: Path = path, old_bytes: bytes = old_bytes,
                   new_text: str = new_text) -> str:
            if current != new_text:
                raise MutateAbort("changed since release")
            path.write_bytes(old_bytes)  # under the lock; rmw sees no text change
            return current

        try:
            locked_rmw(path, mutate, repo_root=worktree_root)
        except MutateAbort:
            pass
        except Exception:  # noqa: BLE001 -- restore is best-effort, the error is already reported
            _LOG.warning("cycle.run: could not restore %s after a failed commit", cid, exc_info=True)


def _archived_none_reason(
    archived: List[str],
    failed: List[Dict[str, Any]],
    terminal_total: int,
    retained_total: int,
    handoff_moves: List[Move],
) -> Optional[str]:
    """Why `archived` is empty: none-terminal, all-excluded, lock-held or all-failed.
    None when something was archived."""
    if archived:
        return None
    if failed and len(failed) == len(handoff_moves):
        if all(is_lock_contention(str(item.get("reason", ""))) for item in failed):
            return "lock-held"
        return "all-failed"
    if terminal_total == 0 and retained_total > 0:
        return "all-excluded"
    return "none-terminal"


def run(
    repo_root: PathLike,
    cap: int,
    *,
    close: bool = True,
    exclude: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """The assembled cycle — steps A through E in one synchronous call.

    Matches the falsifier's `fn(repo_root: str, cap: int) -> dict` contract
    (`docs/plans/2026-08-29-the-housekeeping-cycle-stops-committing.
    falsifier.py :: measure_via_module`), reached as
    `module:coordinator_core.housekeeping.cycle:run`.

    Returns a JSON-serializable result dict: `closed` (int, gates cleared
    this cycle), `conflicts` (list of str paths whose gate-clear lost a
    race — CONFLICT, never a silent overwrite), `archived` (list of
    HANDOFF candidate ids `archive_and_commit` reports `acted` on), `failed`
    (list of `{id, reason}` dicts for any HANDOFF terminal entry
    `archive_and_commit` could not land), `live_read_count` (C3's own
    read-count, asserted read-once by C7), and `scan_gaps` (C3's own
    directory-listing gaps, preserved rather than folded into an empty
    result), `emitted_pruned` (repo-relative paths of untracked emitted
    workflow output deleted this cycle), `emitted_retained_count` (int) and
    `emitted_prune_error` (str or None; the prune leg is non-fatal and never
    changes `exit_code`), `scratch_swept` (`sweep_repo_scratch` result dict, or
    None) and `scratch_sweep_error` (str or None; non-fatal like the prune leg;
    schedule: every housekeeping cycle, one bounded batch of DEFAULT_BATCH
    removals). Both deleting legs run only when `native.tidy` is `yes`; otherwise
    `not_swept` (list of str, present only then) says why. `gates_held` (`{id,
    held_by}`) lists gates whose blockers are over but that a note or hold keeps
    shut. `atlas_catchup` (`CatchUpResult` as a dict, or None) and
    `atlas_catchup_error` (str or None; non-fatal, never changes `exit_code`), `cascade_redrive` (`redrive_terminal_divergences`
    result; a raising redrive lands in its `errors`, never fails the cycle),
    `landed_parked` (plans parked at landed past the day threshold), and
    `invariant` (every run, close or not): `archive_nonterminal`
    (`{id, deployment_state}` for archived records not in a terminal state,
    read after this cycle's own moves), `remaining` (int: archivable terminal
    handoffs this call did not attempt, cap-deferred; a re-call picks them up
    because candidates re-derive from disk), `more` (`remaining > 0`) and
    `archived_none_reason` (None, or one of none-terminal, all-failed,
    all-excluded, lock-held when `archived` is empty), and `gate_dead_blockers` (`{id,
    blocker_id, reason}` for gated records that can never clear: no blocker
    named, or an ambiguous id) and `gate_unresolvable_blockers` (same shape,
    for gated records whose blocker id matches no handoff: unknown, not dead,
    never released).

    `memos_archived` / `memos_failed` / `memos_skipped` (2026-08-30, the
    actioned-memo class gets an occasion, C2) — the MEMO family's own
    sibling keys, folded into this same cycle and the SAME commit as the
    handoff family, but kept out of `archived`/`failed` so those two stay
    BYTE-COMPATIBLE for existing consumers (`baton_assemble/apply.py`, the
    ceremony spines) that read handoffs only. `memos_skipped` is
    `archive_actioned_memos.plan_sweep`'s own returned skip semantics
    (scan-time rail refusals plus plan-time dest-conflict/deferred-cap),
    never swallowed.

    `exclude` — repo-relative POSIX paths this sweep must not touch, because
    something else in the same call already owns them. `_handler` passes the
    targeted transition's own handoff. Without it the population sweep can
    COMPLETE a move the transition failed to make: the transition's
    git-mv-failure branch is deliberately non-fatal and returns exit_code 0,
    so the call does not stop, and the sweep then archives the same record
    through its own seam. `cs_chain_archive_handoff` verifies a move by
    source-gone AND destination-present, which cannot tell whose move it was,
    so a failed archival reads as a successful one.
    """
    root = Path(repo_root)
    common_dir = git_common_dir(root)
    worktree_root = main_worktree_root(common_dir)
    live_dir = worktree_root / "state" / "handoffs"
    archive_dir = worktree_root / "archive" / "handoffs"

    live_result = read_live_corpus(live_dir, keys=LIVE_CORPUS_KEYS + _REDRIVE_KEYS)
    records = live_result.records

    cache_path = archive_index_mod.cache_path_for(common_dir)
    archive_dir_exists = archive_dir.is_dir()
    archive_idx: ArchiveIndex
    if archive_dir_exists:
        archive_idx, index_rebuilt = archive_index_mod.open_index(
            archive_dir, cache_path
        )
    else:
        archive_idx, index_rebuilt = ArchiveIndex(archive_dir=archive_dir), False

    resolver = make_resolver(records, archive_idx)

    # Evaluation is pure and in memory: it decides which gates release and
    # which are dead, and writes nothing. The writes happen below, after the
    # dirty check, and ride the cycle's single commit.
    conflicts: List[str] = []
    close_errors: List[str] = []
    gate_dead_blockers: List[Dict[str, Any]] = []
    gate_unresolvable: List[Dict[str, Any]] = []
    gates_held: List[Dict[str, Any]] = []
    clearing: List[Tuple[Path, Dict[str, Any]]] = []
    try:
        clearing = _evaluate_gates(
            records, resolver, worktree_root, gate_dead_blockers, gate_unresolvable, gates_held
        )
    except Exception as exc:  # noqa: BLE001 -- the sweep survives a close failure
        close_errors.append(f"{type(exc).__name__}: {exc}")
    if not close:
        clearing = []

    excluded = exclude or frozenset()
    candidate_rels = sorted({
        path.relative_to(worktree_root).as_posix()
        for path, record in records.items()
        if record.get("deployment_state") in TERMINAL_DEPLOYMENT_STATES
    })

    # -- Memo family (C2, the actioned-memo class gets an occasion). --
    # `archive_actioned_memos.plan_sweep` owns its own scan/classify/cap-slot
    # machinery entirely -- this module never re-derives it. The ONE thing
    # folding the memo family into this cycle needs from HERE is its own
    # candidate relpaths, unioned into the SINGLE dirty-check call below, so
    # the memo family never triggers a second `git status` spawn.
    # Resolved through the same named resolver `archive_actioned_memos`'s own
    # candidate/dest resolution uses -- migration-aware (`state/cross-repo/`
    # vs legacy `cross-repo/`), never the retired `INBOX_RELDIR` literal (see
    # state/bug-backlog/2026-09-03-cycle-py-fallback-pathspec-still-hardcodes-
    # the-legacy-cross-repo-inbox-literal.yaml).
    memo_inbox_dir = Path(memo_corpus_root(str(worktree_root))) / "inbox"

    memo_scan_error: Optional[str] = None
    try:
        memo_candidate_paths = archive_actioned_memos.collect_inbox_memo_paths(worktree_root)
    except OSError as exc:
        memo_candidate_paths = []
        inbox_dir = memo_inbox_dir
        memo_scan_error = f"{inbox_dir}: {exc}"
        _LOG.warning(
            "cycle.run: cannot scan %s — %s; treating memo family as empty "
            "this cycle (degrade safe)", inbox_dir, exc,
        )
    memo_candidate_rels = sorted({
        p.relative_to(worktree_root).as_posix() for p in memo_candidate_paths
    })

    clearing_rels = [p.relative_to(worktree_root).as_posix() for p, _ in clearing]
    dirty_rels = _dirty_handoff_relpaths(
        worktree_root,
        sorted(set(candidate_rels) | set(memo_candidate_rels) | set(clearing_rels)),
        fallback_pathspecs=(
            "state/handoffs",
            memo_inbox_dir.relative_to(worktree_root).as_posix(),
        ),
    )

    # Collect-then-commit. A record whose release fails (nested-shape or
    # otherwise) fails BEFORE any write for that record, so the others still
    # release; every written release rides the one commit below as an in-place
    # Move, and a failed commit restores the bytes written. A record dirty
    # against HEAD is left for the next cycle: the commit would absorb a
    # peer's uncommitted edit under this cycle's subject.
    clear_moves: List[Move] = []
    clear_state: Dict[str, Tuple[Path, bytes, str]] = {}
    for (path, record), rel in zip(clearing, clearing_rels):
        if rel in dirty_rels or rel in excluded:
            conflicts.append(str(path))
            continue
        try:
            old_bytes = path.read_bytes()
            old_text = path.read_text(encoding="utf-8")
            applied = apply_gate_clear(path, worktree_root, old_text=old_text)
        except Exception as exc:  # noqa: BLE001 -- one record never strands the rest
            close_errors.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        if applied.status == CONFLICT:
            conflicts.append(str(path))
            continue
        records[path] = record_after_clear(record)
        cid = rel_id(path, worktree_root)
        clear_moves.append(Move(
            src=path, dst=path, candidate_id=cid, force=False, restage_src=True,
        ))
        clear_state[cid] = (path, old_bytes, applied.new_text or "")

    def _retained(path: Path, record: Dict[str, Any]) -> bool:
        rel = path.relative_to(worktree_root).as_posix()
        return rel in excluded or rel in dirty_rels

    terminal_entries = compute_terminal_set(records, cap, retained=_retained)
    terminal_total = sum(
        1 for path, record in records.items()
        if record.get("deployment_state") in TERMINAL_DEPLOYMENT_STATES
        and not _retained(path, record)
    )
    retained_total = len(candidate_rels) - terminal_total

    handoff_moves = [
        Move(
            src=entry.path,
            dst=handoff_archive_dest(worktree_root, entry.path),
            candidate_id=rel_id(entry.path, worktree_root),
            force=False,
            restage_src=False,
        )
        for entry in terminal_entries
    ]

    memos_skipped: List[dict] = []
    memo_moves, memo_plan_skipped = archive_actioned_memos.plan_sweep(
        worktree_root, common_dir, cap,
        known_dirty_relpaths=dirty_rels,
        scan_skipped=memos_skipped,
        inbox_paths=memo_candidate_paths,
    )
    memos_skipped.extend(memo_plan_skipped)

    subject_parts = []
    if terminal_entries:
        subject_parts.append(f"{len(terminal_entries)} terminal handoff(s)")
    if memo_moves:
        subject_parts.append(f"{len(memo_moves)} actioned memo(s)")
    clauses = []
    if clear_moves:
        clauses.append(f"release {len(clear_moves)} gated handoff(s)")
    if subject_parts:
        clauses.append("archive " + " and ".join(subject_parts))
    subject = "housekeeping: " + "; ".join(clauses) if clauses else \
        "housekeeping: archive 0 terminal handoff(s)"

    combined_moves = clear_moves + handoff_moves + memo_moves
    if combined_moves:
        try:
            acted, failed = asyncio.run(
                archive_and_commit(worktree_root, combined_moves, subject)
            )
        except BaseException:
            _restore_clears(worktree_root, clear_state, set(clear_state))
            raise
    else:
        acted, failed = [], []

    clear_failed = {item["id"]: item for item in failed if item["id"] in clear_state}
    _restore_clears(worktree_root, clear_state, set(clear_failed))
    closed = sum(1 for item in acted if item["id"] in clear_state)
    for cid, item in clear_failed.items():
        close_errors.append(f"{cid}: gate release not committed: {item['reason']}")
    close_error = "; ".join(close_errors) or None

    handoff_move_ids = {m.candidate_id for m in handoff_moves}
    memo_move_ids = {m.candidate_id for m in memo_moves}
    memos_archived = [item["id"] for item in acted if item["id"] in memo_move_ids]
    memos_failed = [item for item in failed if item["id"] in memo_move_ids]
    archived = [item["id"] for item in acted if item["id"] in handoff_move_ids]
    failed = [item for item in failed if item["id"] in handoff_move_ids]
    remaining = max(0, terminal_total - len(archived) - len(failed))
    archived_none_reason = _archived_none_reason(
        archived, failed, terminal_total, retained_total, handoff_moves
    )

    index_changed = (
        bool(archive_index_mod.revalidate(archive_idx)) if archive_dir_exists else False
    )

    archived_set = set(archived)
    cascade_redrive, landed_parked_plans = _redrive_and_report(
        common_dir,
        worktree_root,
        records,
        {m.candidate_id: m.dst for m in handoff_moves if m.candidate_id in archived_set},
    )

    archive_nonterminal = sorted(
        (
            {"id": rel_id(Path(p), worktree_root), "deployment_state": state}
            for p, state in archive_idx.nonterminal_by_path.items()
        ),
        key=lambda item: item["id"],
    )
    gate_dead_blockers.sort(key=lambda item: item["id"])
    gate_unresolvable.sort(key=lambda item: item["id"])
    if archive_nonterminal or gate_dead_blockers or gate_unresolvable:
        _LOG.warning(
            "cycle.run invariant: %d non-terminal archived record(s), "
            "%d gated record(s) with a dead blocker, "
            "%d gated record(s) whose blocker id resolves to no handoff",
            len(archive_nonterminal), len(gate_dead_blockers), len(gate_unresolvable),
        )

    emitted_pruned: List[str] = []
    emitted_retained_count = 0
    emitted_prune_error: Optional[str] = None
    scratch_swept: Optional[dict] = None
    scratch_sweep_error: Optional[str] = None
    left = _why_old_files_stay()
    if left is None:
        try:
            with trigger_scope("housekeeping-cycle"):
                prune_result = prune_emitted_output(worktree_root, common_dir, dry_run=False)
            emitted_pruned = list(prune_result["pruned"])
            emitted_retained_count = len(prune_result["retained"])
        except Exception as exc:  # noqa: BLE001 -- the prune leg never fails the cycle
            emitted_prune_error = f"{type(exc).__name__}: {exc}"

        try:
            with trigger_scope("housekeeping-cycle"):
                scratch_swept = sweep_repo_scratch(worktree_root)
        except Exception as exc:  # noqa: BLE001 -- the scratch sweep never fails the cycle
            scratch_sweep_error = f"{type(exc).__name__}: {exc}"

    atlas_catchup: Optional[dict] = None
    atlas_catchup_error: Optional[str] = None
    try:
        import dataclasses
        import importlib

        catchup_mod = importlib.import_module("coordinator_core.cartography.atlas_catchup")
        atlas_catchup = dataclasses.asdict(catchup_mod.catch_up(worktree_root))
    except Exception as exc:  # noqa: BLE001 -- the atlas catch-up never fails the cycle
        atlas_catchup_error = f"{type(exc).__name__}: {exc}"

    # Persist for the next cycle, ONLY when the on-disk cache would differ.
    # Best-effort by construction: a cache that cannot be written costs the
    # next cycle a rebuild, nothing else.
    #
    # The write is gated because it is NOT free and it was previously
    # unconditional: `save_index` serialises the whole index to JSON, measured
    # at 94ms / 16232 `_iterencode` calls over a 1,470-record archive by
    # cProfile on process_time (2026-08-30). A cycle that archived nothing
    # rewrote byte-identical content every run, which at backlog scale was the
    # difference between the two-family cycle sitting inside
    # CYCLE_PROCESS_TIME_BUDGET_MS and breaching it. Two cases genuinely need
    # the write: a rebuild (there was no usable cache, or it was stale), and a
    # revalidate that actually patched the index. `revalidate` itself now
    # runs on every cycle with an archive tree (F4 above), so it also catches
    # cross-process drift; `save_index` stays gated on the same
    # `index_rebuilt or index_changed` pair -- only the (cheap) detection
    # moved off the `acted` gate, not the (expensive) write.
    index_cache_written = (
        archive_index_mod.save_index(archive_idx, cache_path)
        if archive_dir_exists and (index_rebuilt or index_changed)
        else False
    )

    result = {
        "closed": closed,
        "gates_held": sorted(gates_held, key=lambda item: item["id"]),
        "close_error": close_error,
        "conflicts": conflicts,
        "archived": archived,
        "failed": failed,
        "remaining": remaining,
        "more": remaining > 0,
        "archived_none_reason": archived_none_reason,
        "memos_archived": memos_archived,
        "memos_failed": memos_failed,
        "memos_skipped": memos_skipped,
        "memo_scan_error": memo_scan_error,
        "emitted_pruned": emitted_pruned,
        "emitted_retained_count": emitted_retained_count,
        "emitted_prune_error": emitted_prune_error,
        "scratch_swept": scratch_swept,
        "scratch_sweep_error": scratch_sweep_error,
        "atlas_catchup": atlas_catchup,
        "atlas_catchup_error": atlas_catchup_error,
        "live_read_count": live_result.read_count,
        "scan_gaps": live_result.scan_gaps,
        "index_rebuilt": index_rebuilt,
        "index_cache_written": index_cache_written,
        "cascade_redrive": cascade_redrive,
        "landed_parked": landed_parked_plans,
        "invariant": {
            "archive_nonterminal": archive_nonterminal,
            "gate_dead_blockers": gate_dead_blockers,
            "gate_unresolvable_blockers": gate_unresolvable,
        },
    }
    if left is not None:
        result["not_swept"] = [left]
    return result


def _why_old_files_stay() -> Optional[str]:
    """None when `native.tidy` says `yes`, else why nothing old is deleted. Not to know is a no."""
    try:
        said = machine_resolver.registry_get_strict(_TIDY_KEY)
    except Exception as exc:  # noqa: BLE001 -- an unreadable setting never allows a deletion
        return f"{_TIDY_KEY} cannot be read ({exc}), so nothing old was deleted"
    if said == "yes":
        return None
    return f"{_TIDY_KEY} is not yes, so nothing old was deleted; allow it with: machine-local set {_TIDY_KEY} yes"


# ---------------------------------------------------------------------------
# The op boundary — `housekeeping.cycle`
# ---------------------------------------------------------------------------
#
# DR-384 admits `housekeeping.cycle` to DR-211 § D1's sanctioned-writer list.
# That decision was ratified against an op that did not exist: `run()` above is
# a module function, and nothing in this package called `register_op`. The
# consequence is not cosmetic -- `handoff.housekeeping`'s key is carried in
# `authz/classification.py` (as MUTATING) and referenced by the bash guards, and
# a caller reaches it through the registry, not by import. A replacement that
# never registers cannot be repointed onto, only imported around.
#
# `run()` also does not accept what two of its three real callers pass:
#   - `close=False`, for a caller that has already closed records itself and
#     wants the sweep alone.
#   - `transition`, a targeted transition on ONE named handoff, which
#     `baton_assemble/apply.py`'s d6 needs because it must stamp
#     `continued`/`continued_into` on a predecessor whose successor was minted
#     seconds ago by the same run -- a fact no population scan can derive.
#
# So the op boundary lives here, with the same parameter contract, and delegates
# the transition leg to `handoff_archive_transition` exactly as before (that
# module is NOT part of this plan's deletion set and stays where it is).

OP_KEY = "housekeeping.cycle"

#: Move cap applied when the caller passes no `cap`.
DEFAULT_CAP = 150

_KNOWN_KEYS = frozenset({"cap", "close", "sweep", "transition"})


def _setup_error(message: str) -> Dict[str, Any]:
    return {"exit_code": 1, "error": message}


def _named_handoff(
    transition_params: Any, repo_root: Optional[Path], reply: Dict[str, Any]
) -> Dict[str, Any]:
    """What this call did to the handoff its transition named: `path`,
    `outcome` (`archived`, `not_moved` or `failed`) and `reason` (None when
    archived). `archived` requires the transition's own `moved`."""
    named = (
        transition_params.get("handoff_path")
        if isinstance(transition_params, dict)
        else None
    )
    if isinstance(named, str) and named and repo_root is not None:
        root = main_worktree_root(Path(repo_root))
        named = next(iter(_transition_target_rel(root, transition_params)), named)

    transition = reply.get("transition")
    if not isinstance(transition, dict) or transition.get("exit_code") != 0:
        outcome, reason = "failed", reply.get("error")
    elif transition.get("moved"):
        outcome, reason = "archived", None
    else:
        outcome = "not_moved"
        reason = transition.get("message") or "; ".join(
            transition.get("warnings") or []
        ) or transition.get("error")
    return {"path": named, "outcome": outcome, "reason": reason}


def _handler(params: Dict[str, Any], repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """`housekeeping.cycle` — clear finished gates, file terminal handoffs.

    Any other key is a setup error and nothing runs. There is no preview:
    `dry_run` is refused, never ignored.

    Params:
        cap (int)             positive move cap. Absent means DEFAULT_CAP
                              (150); an explicit non-positive, bool or
                              non-int value is a setup error.
        close (bool)          run the gate-clear pass. Default True. False
                              sweeps and archives only.
        transition (dict)     OPTIONAL targeted transition on ONE named
                              handoff, passed verbatim to
                              `handoff_archive_transition._handler`. Its
                              result comes back under `transition`, unmodified.
        sweep (bool)          run the general sweep. Default True. False runs
                              the transition and nothing else from the cycle;
                              it needs a `transition`. A non-bool is a setup
                              error.

    Reply: `named_handoff` ({path, outcome, reason}; present whenever a
    transition was passed) describes the NAMED handoff. Top-level `archived`
    and the other sweep keys describe the general sweep, which excludes it.
    `sweep_ran` says whether the sweep ran.

    A FAILED TRANSITION STOPS THE CALL; a failed close pass does not. They are
    different kinds of failure: the close pass is a population sweep whose
    failure leaves the archival job still worth doing, while a transition is
    one named handoff, and sweeping past it would report a green run over a
    succession that never landed.
    """
    reply = _transition_and_sweep(params, repo_root)
    reply.setdefault("sweep_ran", False)
    if params.get("transition"):
        reply["named_handoff"] = _named_handoff(
            params["transition"], repo_root, reply
        )
    return reply


def _transition_and_sweep(
    params: Dict[str, Any], repo_root: Optional[Path]
) -> Dict[str, Any]:
    if repo_root is None:
        return _setup_error("repo_root handler arg is None")

    unknown = sorted(set(params) - _KNOWN_KEYS)
    if unknown:
        return _setup_error(
            f"unknown param(s): {', '.join(unknown)}; nothing ran. "
            f"Accepted: {', '.join(sorted(_KNOWN_KEYS))}. "
            "Archive preview: handoff-housekeeping --dry-run"
        )

    common_dir = repo_root if isinstance(repo_root, Path) else Path(repo_root)

    cap = params.get("cap", DEFAULT_CAP)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
        return _setup_error(f"cap must be a positive int, got {cap!r}")

    sweep = params.get("sweep", True)
    if not isinstance(sweep, bool):
        return _setup_error(f"sweep must be a bool, got {sweep!r}")

    transition_result = None
    transition_params = params.get("transition")
    if not sweep and not transition_params:
        return _setup_error("sweep false needs a transition: nothing else would run")
    if transition_params:
        import asyncio

        from coordinator_core.ops.handoff_archive_transition import (
            _handler as _transition_handler,
        )

        try:
            transition_result = asyncio.run(
                _transition_handler(dict(transition_params), common_dir)
            )
        except Exception as exc:  # noqa: BLE001 -- a raising leg is a failed
            return {
                "exit_code": 1,
                "error": f"transition raised: {type(exc).__name__}: {exc}",
                "transition": None,
            }
        if transition_result.get("exit_code") != 0:
            return {
                "exit_code": transition_result.get("exit_code", 1),
                "error": transition_result.get("error", "transition failed"),
                "transition": transition_result,
            }

    if not sweep:
        return {"exit_code": 0, "transition": transition_result}

    worktree_root = main_worktree_root(common_dir)
    result = run(
        worktree_root,
        cap,
        close=bool(params.get("close", True)),
        exclude=_transition_target_rel(worktree_root, transition_params),
    )
    result["sweep_ran"] = True
    result["exit_code"] = 0
    if transition_result is not None:
        result["transition"] = transition_result
    return result


register_op(
    OP_KEY,
    _handler,
    params_schema={
        "type": "object",
        "properties": {key: {} for key in sorted(_KNOWN_KEYS)},
        "additionalProperties": False,
        "x-unknown-param-hint": "Archive preview: handoff-housekeeping --dry-run",
    },
)
