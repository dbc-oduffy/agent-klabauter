"""
coordinator_core.ops.fleet._findings_reap — polarity-agnostic review-findings reap core.

Purpose: shared scan/act mechanics for the two-leg review-trail cleanup split
(DR-218) — state/review-trail/findings/*.md sidecars are reaped by either the
marker-PRESENT leg (a, DoE-owned) or the marker-ABSENT+aged leg (b, this repo's
fleet.reap_unintegrated_findings). Both legs share the SAME scan shape, the SAME
act-time re-verify discipline, and the SAME tracked/untracked delete mechanics —
only the terminality PREDICATE differs. This module hoists everything
polarity-agnostic into one home so a future leg never re-derives (and risks
diverging) the scan/reap plumbing; each leg supplies its own `classify`
callback and commit-subject text.

RAG-bait: scan_findings() is the read-only preview half (dry_run:true);
reap_findings() is the destructive act half (dry_run:false), with a full
act-time re-verify of the classify predicate immediately before delete —
this closes the race between a stale preview and a later act (mirrors
archive_shipped_handoffs._handle_act's T3 terminality re-check).

A candidate of a kept run (`ops.kept_runs`) is skipped with reason "kept-run".

Spec backlinks:
  - DR-211: docs/decisions/DR-211-fleet-op-substrate-write-boundary.md (D3/D4 git mechanics)
  - DR-218: docs/decisions/DR-218-review-trail-aged-unintegrated-reap-boundary.md
    (authorizes rm_and_commit's delete semantic against state/review-trail/findings/)

Negative-spec:
  - Does NOT itself decide reap-eligibility — that predicate is entirely the
    caller-supplied `classify` callback. This module has NO opinion on marker
    presence, age thresholds, or any other terminality condition.
  - Does NOT register any op — handler modules (e.g. reap_unintegrated_findings)
    own registration; this module is imported, never self-registers.
  - Does NOT use `rm -rf` or a plain `rm` for TRACKED survivors — those go
    through _common.rm_and_commit (plain `git rm`, never `-f`).
  - UNTRACKED survivors are `Path.unlink()`ed directly (no git history to
    preserve, no commit) — this is NOT a shortcut around rm_and_commit's
    safety properties, it is the correct mechanic for a file git has never
    tracked.
  - Does NOT count an untracked-unlink toward the commit-subject file count —
    the subject counts only the TRACKED files actually committed.
  - Does NOT treat a clean untracked-unlink as a failure — it lands in
    reaped[], never failed[]; only an OSError during unlink is a failure.
"""

from __future__ import annotations
import sys

import asyncio
import logging
import re
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from coordinator_core.ops.fleet._common import (
    _make_git_env,
    check_repo_root,
    main_worktree_root,
    rel_id,
    rm_and_commit,
)
from coordinator_core.ops.review_findings_ledger import (
    _extract_frontmatter_key,
    _frontmatter_bounds,
)
from coordinator_core.session.machinery_paths import review_trail_dir
from coordinator_core.win_portability import no_console_creationflags

_LOG = logging.getLogger(__name__)

# C12: review-trail-shaped citation token -- either root (pre-C7-move
# state/review-trail/... or post-move .coordinator-local/review-trail/...),
# capturing the part AFTER "review-trail/" so a citation to either root
# normalizes to the same on-disk-relative key.
_REVIEW_TRAIL_CITATION_RE = re.compile(
    r"(?:state|\.coordinator-local)/review-trail/([A-Za-z0-9_.\-/]+[A-Za-z0-9_])"
)


def _review_trail_roots(worktree_root: Path) -> List[Path]:
    """Both review-trail roots -- current (`.coordinator-local/review-trail`,
    C7) first, legacy (`state/review-trail`) second -- mirroring
    `extract_cited_sidecars._share_roots`: a file written before C7's move
    and a file written after are both real, and this reap core must find
    either."""
    return [
        Path(review_trail_dir(str(worktree_root))),
        worktree_root.joinpath("state", "review-trail"),
    ]


def cited_review_trail_relpaths(worktree_root: Path) -> set:
    """Every review-trail-relative path cited anywhere in the durable
    corpus outside `state/` -- the pre-delete citation census the DR-218
    third leg gates on (C12 row body: "share the implementation, do not
    write it twice" -- reuses `extract_cited_sidecars`'s candidate-corpus
    walk, C5's own scan corpus, rather than re-deriving it). Normalized to
    the part AFTER `review-trail/` so a citation to either root (pre- or
    post-C7-move) matches the same on-disk file.

    Computed ONCE per call (one candidate-corpus walk, one read per
    candidate file) -- callers building a classify predicate should call
    this once and close over the result, never per-candidate-file.
    """
    from coordinator_core.ops.extract_cited_sidecars import _list_candidates

    cited: set = set()
    for rel_path in _list_candidates(str(worktree_root)):
        full = worktree_root / rel_path
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _REVIEW_TRAIL_CITATION_RE.finditer(text):
            cited.add(m.group(1))
    return cited

# "## Integrator Dispositions" as an anchored heading line — the RETIRED
# marker (coordinator-content-repo docs/plans/2026-09-26-retire-review-integrator.md,
# row M4): the review-integrator agent no longer exists, so no NEW sidecar
# ever carries this heading. Kept ONLY to keep classifying pre-retirement
# historical sidecars (Anti-scope: "Do not edit historical records") as
# integrated, alongside the ledger-verified predicate below.
_MARKER_RE = re.compile(r"^## Integrator Dispositions[ \t]*$", re.MULTILINE)


def _has_verified_findings_ledger(text: str) -> bool:
    """True when `text`'s frontmatter carries a non-empty `findings_ledger:`
    stamp — the ONLY thing a post-retirement reviewer sidecar writes to mark
    itself integrated (`review_findings_ledger.verify`, row M2). Reuses that
    module's own frontmatter-bounds/key-extraction helpers rather than
    re-deriving a second frontmatter parser here (row M4 body: "Import the
    parser from review_findings_ledger; do not copy it")."""
    bounds = _frontmatter_bounds(text)
    if bounds is None:
        return False
    head = text[: bounds[1]]
    value = _extract_frontmatter_key(head, "findings_ledger")
    return bool(value)


def is_integrated(text: str) -> bool:
    """`text` reads as an integrated review-findings sidecar: either the
    retired marker heading (historical sidecars) or a verified
    `findings_ledger` stamp (the current, post-retirement route)."""
    return bool(_MARKER_RE.search(text)) or _has_verified_findings_ledger(text)


# ---------------------------------------------------------------------------
# Date extraction — pinned three-tier cascade (PM-directed cleanliness 2026-07-14)
# ---------------------------------------------------------------------------


def _extract_authored_date(filename: str) -> Optional[date]:
    """Extract an authored calendar date from a findings filename, or None.

    Tries three tiers IN ORDER; the first tier that yields a VALID calendar
    date wins (this is NOT a naive dash-split int() parse — each tier is
    validated via datetime.date() construction inside try/except ValueError):

      tier 1 — LEADING ISO: re.match(r"(\\d{4})-(\\d{2})-(\\d{2})", name)
               (also matches "2026-07-12T125656Z-..." where a literal 'T'
               follows the day digits)
      tier 2 — LEADING COMPACT: re.match(r"(\\d{4})(\\d{2})(\\d{2})", name)
               (e.g. "20260705-114527-...")
      tier 3 — EMBEDDED ISO: re.search(r"(\\d{4})-(\\d{2})-(\\d{2})", name)
               (first ISO date hit anywhere in the name, e.g.
               "wsc-2026-07-01-....md", "zoli-...-2026-07-02.md")

    Returns None if no tier yields a valid date (fail-closed-to-keep — the
    caller must treat None as "cannot determine age, do not reap").
    """
    tiers = (
        re.match(r"(\d{4})-(\d{2})-(\d{2})", filename),
        re.match(r"(\d{4})(\d{2})(\d{2})", filename),
        re.search(r"(\d{4})-(\d{2})-(\d{2})", filename),
    )
    for m in tiers:
        if m is None:
            continue
        try:
            year, month, day = (int(g) for g in m.groups())
            return date(year, month, day)
        except ValueError:
            print(f"skip: _extract_authored_date: year, month, day = (int(g) for g in m.groups()) failed: {sys.exc_info()[1]}", file=sys.stderr)
            continue
    return None


# ---------------------------------------------------------------------------
# Scanner — polarity-agnostic; the classify callback supplies the predicate
# ---------------------------------------------------------------------------

ClassifyFn = Callable[[Path], Optional[str]]


def _empty_envelope(exit_code: int, dry_run: bool) -> dict:
    return {
        "exit_code": exit_code,
        "dry_run": dry_run,
        "candidates": [],
        "reaped": [],
        "skipped": [],
        "failed": [],
    }


def validate_reap_params(
    op_name: str,
    params: dict,
    repo_root: Optional[Path],
    *,
    main_worktree_root_fn: Callable[[Path], Path] = main_worktree_root,
    check_repo_root_fn: Callable[[object, Path], Optional[str]] = check_repo_root,
) -> Tuple[Optional[Path], bool, Optional[dict]]:
    """Shared setup preamble for reap-family op handlers (Review:
    overengineering-reviewer finding 1 -- `_handler` and
    `_handler_review_trail_rest` carried this same explicit-bool dry_run
    guard, repo_root-None guard, D3 mismatch guard, and four identical
    error envelopes verbatim; hoisted here so a third leg never re-derives
    it a third time).

    `main_worktree_root_fn`/`check_repo_root_fn` are looked-up-by-name
    callables, not hardcoded to this module's own imports -- callers pass
    their OWN module-level `main_worktree_root`/`check_repo_root` names
    (looked up at call time) so a caller-side test monkeypatching those
    names on the handler module still takes effect here.

    Returns `(worktree_root, dry_run, error_envelope)`. `error_envelope` is
    `None` on success (in which case `worktree_root` is the resolved main
    worktree root and `dry_run` is the validated bool); callers must
    early-return `error_envelope` unchanged the moment it is not `None` --
    `worktree_root` is not meaningful in that case.
    """
    dry_run_raw = params.get("dry_run")
    if not isinstance(dry_run_raw, bool):
        _LOG.error(
            "%s: dry_run must be an explicit bool, got %r", op_name, dry_run_raw
        )
        return None, False, _empty_envelope(1, False)
    dry_run = dry_run_raw

    if repo_root is None:
        _LOG.error("%s: repo_root is None -- cannot resolve worktree", op_name)
        return None, dry_run, _empty_envelope(1, dry_run)

    common_dir = Path(repo_root) if not isinstance(repo_root, Path) else repo_root
    worktree = main_worktree_root_fn(common_dir)

    mismatch = check_repo_root_fn(params.get("repo_root"), common_dir)
    if mismatch:
        _LOG.error("%s: %s", op_name, mismatch)
        return None, dry_run, _empty_envelope(1, dry_run)

    return worktree, dry_run, None


def scan_findings(worktree_root: Path, classify: ClassifyFn) -> List[Tuple[Path, str]]:
    """Scan `.coordinator-local/review-trail/findings/*.md` (the CURRENT,
    post-C7 root only), calling classify(path) on each.

    classify(path) -> Optional[str]: a note string means REAPABLE (the note
    is carried through to the wire candidates[].note field); None means KEEP.

    Returns [(path, note), ...] for every file classify() marks reapable.
    A missing findings directory degrades to [] (not an error).

    # single-root by design. The legacy
    # `state/review-trail/` root measurably holds zero files for THIS leg's
    # corpus; `_review_trail_roots`'s dual-root walk exists for
    # `scan_review_trail_rest` (C12's rest-of-corpus leg, where a genuine
    # two-live-roots problem exists), not for this scanner -- extending the
    # dual walk here was unpaid-for generality this leg did not need.
    """
    results: List[Tuple[Path, str]] = []
    findings_dir = Path(review_trail_dir(str(worktree_root))) / "findings"
    if not findings_dir.is_dir():
        return results
    for p in sorted(findings_dir.glob("*.md")):
        if not p.is_file():
            continue
        note = classify(p)
        if note is not None:
            results.append((p, note))
    return results


# ---------------------------------------------------------------------------
# Third leg -- rest-of-corpus, size/date-only, citation-census-gated (C12)
# ---------------------------------------------------------------------------


def scan_review_trail_rest(worktree_root: Path, classify: ClassifyFn) -> List[Tuple[Path, str]]:
    """Scan the rest of the (post-C7-CLOSED) review-trail corpus -- every
    file NOT under `findings/`, which legs (a)/(b) already own -- calling
    `classify(path)` on each. Same classify-callback shape as
    `scan_findings`: a note string means REAPABLE, None means KEEP.

    Both review-trail roots are walked and de-duplicated on their
    root-relative path (a file present under only one root, the steady-state
    case, is reported once; a file that happens to exist under both is not
    double-counted). A missing/absent review-trail tree degrades to []
    (not an error), matching `scan_findings`.
    """
    results: List[Tuple[Path, str]] = []
    seen: set = set()
    for root_dir in _review_trail_roots(worktree_root):
        if not root_dir.is_dir():
            continue
        for p in sorted(root_dir.rglob("*")):
            if not p.is_file():
                continue
            try:
                rel_to_root = p.relative_to(root_dir).as_posix()
            except ValueError:
                continue
            if rel_to_root == "findings" or rel_to_root.startswith("findings/"):
                continue  # owned by legs (a)/(b)
            if rel_to_root in seen:
                continue
            seen.add(rel_to_root)
            note = classify(p)
            if note is not None:
                results.append((p, note))
    return results


# ---------------------------------------------------------------------------
# Act path — full act-time re-verify immediately before delete
# ---------------------------------------------------------------------------


async def _is_tracked(worktree_root: Path, path: Path) -> str:
    """Classify path's git-tracked status via `git ls-files --error-unmatch`.

    Returns a tri-state string:
      "tracked"      — rc==0 (git ls-files found the path)
      "untracked"    — rc==1 (git ls-files' definitive "not tracked" signal)
      "indeterminate" — any OTHER rc (fatal git error, e.g. index-lock
                        contention) — NOT the same as untracked; callers must
                        route this to failed[], never to the raw unlink()
                        branch (Review: code-reviewer — A1: rc==1 and rc!=0
                        used to collapse to the same False, silently
                        downgrading a possibly-tracked destructive delete).

    Uses _make_git_env() (no idx_path — read-only main-index query), matching
    every other git subprocess call in _common.py (Review: code-reviewer — A2).
    """
    proc = await asyncio.create_subprocess_exec(
        "git", "ls-files", "--error-unmatch", "--", str(path),
        cwd=str(worktree_root),
        env=_make_git_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **no_console_creationflags(),
    )
    _out, stderr = await proc.communicate()
    if proc.returncode == 0:
        return "tracked"
    if proc.returncode == 1:
        return "untracked"
    err_msg = stderr.decode(errors="replace").strip()
    _LOG.error(
        "_is_tracked: indeterminate git ls-files result for %s (rc=%d): %s",
        path, proc.returncode, err_msg,
    )
    return "indeterminate"


async def _is_tracked_batch(worktree_root: Path, paths: List[Path]) -> Dict[Path, str]:
    """Batched form of `_is_tracked` -- one `git ls-files --error-unmatch`
    spawn covering every path in `paths`, rather than one spawn per path.

    `git ls-files --error-unmatch` evaluates every named pathspec even when
    some are unmatched -- an unmatched entry only ever adds an extra stderr
    line, it never short-circuits the rest (measured live: identical stdout
    whether the unmatched entry is first, middle, or last;
    docs/plans/2026-08-19-burn-down-the-amplification-hitlist.md). So a
    single call's stdout is exactly the tracked subset of `paths`.

    Returns {path: tri-state}, same tri-state contract as `_is_tracked`:
      "tracked"       -- rc==0, OR rc==1 and path's git-relative form is in
                         stdout
      "untracked"     -- rc==1 and path's git-relative form is absent from
                         stdout
      "indeterminate" -- any other rc (fatal git error, e.g. index-lock
                         contention) -- fails CLOSED for EVERY path in the
                         batch. This is strictly MORE conservative than the
                         per-item form (which would only mark the paths it
                         individually probed), never less -- callers must
                         still route this to failed[], never to a raw
                         unlink() (Review: code-reviewer -- A1).

    `paths` may be absolute or relative to `worktree_root`; git prints
    matched entries relative to `cwd` regardless of how the pathspec was
    supplied (verified live), so matching is done against each path's form
    relative to `worktree_root`, not the raw pathspec string.

    Uses `-z` (NUL-terminated, unquoted output) rather than the default
    newline-terminated stdout -- under git's default `core.quotePath=true`,
    a matched entry containing non-ASCII bytes, a backslash, a double-quote,
    or other "special" characters is emitted C-quoted (wrapped in `"…"`) on
    the default form, which silently misclassified any such TRACKED path as
    untracked when membership-tested against the raw, unquoted `rel` string
    (Review: code-reviewer -- amp-s8 Finding 1). `-z` disables quoting
    entirely and is NUL-delimited, so it also sidesteps a literal-newline
    filename splitting incorrectly on `splitlines()`. Verified live that
    `-z` composes with `--error-unmatch` without disturbing the rc tri-state
    (rc==0/1/other unchanged; docs/plans/2026-08-19-burn-down-the-
    amplification-hitlist.md).

    Empty `paths` returns {} without spawning.
    """
    if not paths:
        return {}
    rels: List[str] = []
    for p in paths:
        try:
            rels.append(p.relative_to(worktree_root).as_posix())
        except ValueError:
            rels.append(str(p))
    proc = await asyncio.create_subprocess_exec(
        "git", "ls-files", "-z", "--error-unmatch", "--", *rels,
        cwd=str(worktree_root),
        env=_make_git_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **no_console_creationflags(),
    )
    out, stderr = await proc.communicate()
    if proc.returncode == 0:
        return {p: "tracked" for p in paths}
    if proc.returncode == 1:
        tracked_rels = set(out.decode(errors="replace").split("\0"))
        tracked_rels.discard("")
        return {
            p: ("tracked" if rel in tracked_rels else "untracked")
            for p, rel in zip(paths, rels)
        }
    err_msg = stderr.decode(errors="replace").strip()
    _LOG.error(
        "_is_tracked_batch: indeterminate git ls-files result for %d paths (rc=%d): %s",
        len(paths), proc.returncode, err_msg,
    )
    return {p: "indeterminate" for p in paths}


class _KeepEverything:
    def holds(self, path) -> bool:
        return True

    def report(self) -> list:
        return []


def _open_kept(worktree_root: Path):
    """One keep-list pass; its `holds(path)` is asked before each delete."""
    try:
        from coordinator_core.ops import kept_runs

        return kept_runs.open_pass(worktree_root, "findings_reap")
    except Exception as exc:  # noqa: BLE001 -- invariant: an unreadable keep list keeps everything
        print(f"skip: findings_reap: keep list reader failed, keeping everything: {exc}", file=sys.stderr)
        return _KeepEverything()


async def reap_findings(
    worktree_root: Path,
    paths: List[Path],
    classify: ClassifyFn,
    subject_builder: Callable[[int], str],
    subject_prefix: str = "",
) -> Tuple[List[dict], List[dict], List[dict]]:
    """Act-time re-verify each candidate, then reap the survivors.

    Mirrors archive_shipped_handoffs._handle_act's terminality re-check at T3:
    the FULL reap predicate (classify) is re-evaluated immediately before
    delete, closing the race between a dry_run:true preview and a later
    dry_run:false act.

    Survivors are partitioned three ways by _is_tracked's tri-state result:
    TRACKED (committed via _common.rm_and_commit, subject built from
    subject_prefix + subject_builder(N) where N is the count of TRACKED
    survivors actually committed), UNTRACKED (unlinked directly — no git
    history to preserve, no commit), and INDETERMINATE (git ls-files itself
    failed, e.g. index-lock contention — routed to failed[], NEITHER delete
    path is taken; fail-closed-to-keep, Review: code-reviewer A1). Immediately
    before each untracked unlink, tracked-status is re-verified a second time
    to narrow the TOCTOU window between partition-time classification and
    act-time unlink on the shared worktree (Review: code-reviewer A3) — if
    the re-check no longer reports "untracked", the item is routed to
    failed[] instead of unlinked.

    subject_prefix note (Review: code-reviewer A5): this function does NOT
    insert a separator between subject_prefix and subject_builder(n) — the
    caller must include its own trailing separator (e.g. "distill: ") if one
    is wanted. Bare concatenation is intentional, not an oversight.

    Returns (reaped, skipped, failed) — reaped/failed for tracked survivors
    come from rm_and_commit; untracked survivors are appended to reaped[] on
    a clean unlink or failed[] on OSError; skipped covers already-gone files
    and terminality-drift (a reason CONTAINING the substring
    "terminality-drift" for the drift case). indeterminate-tracked-status
    candidates land in failed[], never skipped[] — they are not a clean
    no-op, they are an unresolved git error on a candidate this function
    was asked to reap.
    """
    skipped: List[dict] = []
    survivors: List[Path] = []
    kept = _open_kept(worktree_root)

    for path in paths:
        rel = rel_id(path, worktree_root)

        if not path.exists():
            skipped.append({"id": rel, "reason": "already-reaped"})
            continue

        note = classify(path)
        if note is None:
            skipped.append({"id": rel, "reason": "terminality-drift"})
            continue

        if kept.holds(path):
            skipped.append({"id": rel, "reason": "kept-run"})
            continue

        survivors.append(path)

    kept.report()

    tracked_survivors: List[Path] = []
    untracked_survivors: List[Path] = []
    failed: List[dict] = []

    # amplification hitlist (2026-08-19): one batched `git ls-files
    # --error-unmatch` spawn for the whole partition, replacing N
    # concurrently-gathered per-path spawns; classification is independent
    # per-path so `_is_tracked_batch`'s dict lookup preserves the same
    # per-path result as the old gather+zip form.
    status_map = await _is_tracked_batch(worktree_root, survivors)
    for path in survivors:
        status = status_map[path]
        rel = rel_id(path, worktree_root)
        if status == "tracked":
            tracked_survivors.append(path)
        elif status == "untracked":
            untracked_survivors.append(path)
        else:
            failed.append({"id": rel, "reason": "tracked-status-indeterminate: git ls-files rc!=0/1"})

    reaped: List[dict] = []

    if tracked_survivors:
        n = len(tracked_survivors)
        subject = subject_prefix + subject_builder(n)
        reaped_tracked, failed_tracked = await rm_and_commit(worktree_root, tracked_survivors, subject=subject)
        reaped.extend(reaped_tracked)
        failed.extend(failed_tracked)

    for path in untracked_survivors:
        rel = rel_id(path, worktree_root)
        # A3: re-verify tracked-status immediately before unlink — narrows
        # the TOCTOU window between partition-time classification and
        # act-time unlink on the shared worktree. Deliberately NOT hoisted
        # into `_is_tracked_batch` (amplification hitlist, 2026-08-19):
        # batching this recheck ahead of the loop would widen the window
        # for every survivor after the first, the same property that keeps
        # distill_apply_disposal.py's L1283 equivalent unbatched — see this
        # chunk's findings.md for the discrepancy against the assigning
        # brief, which had classified this site as batchable.
        recheck = await _is_tracked(worktree_root, path)
        if recheck != "untracked":
            failed.append({
                "id": rel,
                "reason": f"tracked-status-changed-before-unlink: now {recheck}",
            })
            continue
        try:
            path.unlink()
            reaped.append({"id": rel, "reaped": True})
        except OSError as e:
            failed.append({"id": rel, "reason": f"unlink-failed: {e}"})

    return reaped, skipped, failed
