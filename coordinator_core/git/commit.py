"""coordinator_core.git.commit -- ONE commit path, zero spawns.

Written from first principles, not refactored out of `git_native.commit_scoped`.
That op was deleted at the kill bar (>500ms process time) after four rounds of
spawn-shaving left it at 1513ms / 31 procs; a fifth round of the same is not
what follows a delete. What follows is the requirement, restated:

    Commit exactly these paths, on a worktree ~50 sessions share, taking the
    bytes the caller meant, without silently clobbering a peer, and leave
    `git status` telling the truth afterwards.

Nothing in that requirement mentions git, an index, or a mechanism. A commit
of a known pathspec is four object writes and a ref swap:

    blobs -> trees -> commit object -> compare-and-swap the ref

`.git/index` appears nowhere in it. The index is git's answer to a question a
HUMAN has -- *which of my changes go in this commit?* -- and this function is
handed that answer as an argument. So it reads the index for exactly one
reason (below) and writes it for exactly one reason (below), and never to
decide anything.

WHY THERE IS NO SECOND BRANCH. The old op chose between `git commit -- <paths>`
(worktree bytes) and a throwaway private index (staged bytes), and the whole
`diverging_paths`/`_mode_delta_paths_chunked` apparatus existed to pick. Once
blobs are resolved per path in process, "which bytes" is a dict lookup. The
question is deleted rather than made cheaper.

THE TWO INVARIANTS, which survive the rewrite because they are the point:

1. **Staged-content fidelity, DECLARED.** A caller that deliberately staged
   something else (a partial hunk, a `--chmod`) names those paths in
   `prefer_staged`, and their staged blob is committed rather than the
   worktree's. It is NOT inferred from "the index differs from the worktree":
   that is equally true of an ordinary unstaged edit, which is the common
   case and whose worktree bytes are exactly what the caller means. Inferring
   it committed a stale blob and left the worktree dirty -- caught by this
   module's own shape-B test.
2. **The CAS ref landing.** The ref moves only if it still points where it did
   when the tree was built, so a concurrent commit is never silently orphaned.

AND THE ONE THE OLD OP GOT FOR FREE FROM `git add`:

3. **The shared index stays honest.** `git add` was the only `.git/index`
   write in a pass. Landing a commit without it leaves HEAD ahead of the
   index, and every peer's `git status` then reports fiction -- a
   newly-committed path reads `D ` (in HEAD, absent from index) plus `??`,
   an edited one reads `MM`. Measured, all three shapes. So this function
   splices the index itself, after the ref lands, via `index_write`.

THE GUARDED SEAM (`coordinator_core.git.action_guard`, C2). This module used
to consult nothing at all where `block_subagent_commit`'s dispatched-
committer guard consults an ownership-scope predicate on the Bash-tool
path -- verified at C2's own HEAD: no ownership check, no `dispatch_checks`
import, no claim this seam existed. `commit_paths` now calls `action_guard.
assert_pathspec_shape_permitted` unconditionally on every commit's pathspec
(see the DEFAULT-PATH SHAPE CHECK comment below) -- the sweeping/orphan/
out-of-repo legs, which need no caller identity. The ownership leg this op
route cannot reach (C2a, measured: zero occurrences of `agent_id`/
`session_id`/`subagent` in this module or `ops/ceremony/commit_v2.py`) has
no parameter here to invoke it with -- see `action_guard.assert_
noncooperative_identity_available`'s own docstring for why a parameter
accepting a caller-supplied substitute would be exactly the fail-open shape
this seam exists to refuse, and why "this route can never resolve identity"
belongs in that docstring and the DR/plan prose, not in a `commit_paths`
argument (review: overengineering-reviewer Finding 2, 2026-08-30).
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import shlex
import sys
import threading
import time
from contextvars import ContextVar, Token
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union, cast

from coordinator_core import dispatch_abandon
from coordinator_core.git_lock_retry import DEFAULT_BACKOFF_SCHEDULE_S
from coordinator_core.git import index_write
from coordinator_core.warm import dispatch_fence
from coordinator_core.git.git_dir import resolve_git_dir, resolve_git_common_dir
from coordinator_core.git.machine_local_paths import machine_local_refusal
from coordinator_core.git.path_canon import first_non_canonical_path_refusal
from coordinator_core.git import call_io_scope, checkin_attrs
from coordinator_core.git.content_hash import (
    eol_folded_sha256,
    _autocrlf_checkin_normalize,
    autocrlf_setting,
    _repo_autocrlf_true,
    _text_attribute_pinned,
)
# Alias keeps the phase name `commit.parse_index_identity` that commit_leg_profile.py and its baselines key on.
from coordinator_core.git.git_index import locate_selective, scoped_index_identity as parse_index_identity
from coordinator_core.git.git_objects import (
    _obj_path,
    _ref_exists_loose_or_packed,
    PackReadDeadline,
    _retry_transient_read,
    cas_ref,
    packed_contains,
    read_object,
    read_object_header,
    flush_object_batch,
    object_batch,
    write_object,
)
from coordinator_core.git.git_state import IndexParseError, head_blobs, head_branch, head_sha, head_tree_sha, index_read_cache_scope, index_scope_drop, read_commit, read_index, read_tree_spine
from coordinator_core.git import published_tree_classification
from coordinator_core.git import rollback_check
from coordinator_core.git.worktree_sync import sync_landed_paths
from coordinator_core.git import checkpoint_guard
from coordinator_core.git import merge_state
from coordinator_core.git.tree_spine import (
    _ABSENT,
    _rewrite_head_spine,
    _synthesize_absent_spine_dirs,
)

_DEFAULT_MODE = 0o100644
_EXEC_MODE = 0o100755


def _mode_for(path: Path) -> int:
    """`git add`'s own mode decision: exec bit set -> 100755, else 100644.
    Hardcoding 100644 silently dropped the exec bit off every newly-added
    script."""
    if os.name == "nt":
        # Windows reports the exec bit set on every file, so `st_mode` cannot
        # answer this -- deriving from it marked ordinary `.cmd` files 100755.
        # Git's own answer here is the index entry's recorded mode, which the
        # caller supplies; absent that, 100644.
        return _DEFAULT_MODE
    try:
        return _EXEC_MODE if (path.stat().st_mode & 0o111) else _DEFAULT_MODE
    except OSError:
        return _DEFAULT_MODE


#: Emitted workflow output, mirroring the .gitignore patterns: `<plan>.workflow.mjs`,
#: blitz/trail `fire-*.mjs`, mise-workflow scripts, and each one's `.emitted.json` receipt.
_EPHEMERAL_EMISSION_RE = re.compile(
    r"(?:\.workflow\.mjs|(?:^|/)state/plan-(?:blitz|trails)/.*/fire-[^/]*\.mjs|(?:^|/)state/mise-workflows/[^/]*\.mjs)(?:\.emitted\.json)?$"
)


class CommitRefused(Exception):
    """The commit did not land and nothing was written. Always safe to
    retry after reconciling -- no object, no ref move, no index write.

    `cause` / `first_unhashed` / `batch_count` are set by
    `hash_worktree_blobs_via_spawn`; every other raise leaves the defaults."""

    def __init__(
        self,
        message: str = "",
        *,
        cause: str = "",
        first_unhashed: Optional[str] = None,
        batch_count: int = 0,
    ) -> None:
        super().__init__(message)
        self.cause = cause
        self.first_unhashed = first_unhashed
        self.batch_count = batch_count


class CommitOutcome(NamedTuple):
    sha: str
    #: Paths whose STAGED bytes were committed in preference to differing
    #: worktree bytes (invariant 1). The caller reports these; a silent
    #: substitution is how a deliberate partial stage gets lost.
    staged_preferred: Tuple[str, ...]
    #: The counterpart, and the one that can LOSE something: paths whose
    #: worktree bytes were committed while the index held DIFFERENT bytes the
    #: caller never declared via `prefer_staged`.
    #:
    #: Reporting only `staged_preferred` had the field pointing the safe way.
    #: A declared preference is safe by construction -- the caller asked for
    #: it. The undeclared divergence is the lossy direction, and it is exactly
    #: what changes hands at the `commit_scoped` -> `commit_paths` cutover:
    #: for the same pathspec, `commit_scoped` INFERS a partial stage from
    #: divergence and commits the index blob, while this function commits the
    #: worktree. Both cannot be right, and the disagreement was invisible in
    #: the outcome of either.
    #:
    #: This is a REPORT, never a refusal. Divergence does not identify intent
    #: (see invariant 1 below): the common case is an ordinary unstaged edit
    #: whose worktree bytes are precisely what the caller meant, and refusing
    #: those would make the safe default unusable. Free to compute -- the
    #: staged identity and the worktree blob are both already in hand.
    worktree_over_staged: Tuple[str, ...] = ()
    #: Declared paths that contributed NOTHING to this commit -- their bytes
    #: already matched HEAD (or, for a `deleted_paths` member, HEAD already
    #: lacked them). The commit is real and legitimate; these paths are not
    #: in it because there was nothing of theirs to put there.
    #:
    #: The k-of-N counterpart to `NothingToCommit`'s N-of-N. A caller that
    #: names five paths and gets four has lost the same thing an empty commit
    #: loses -- a path it believes it delivered -- and the usual cause is a
    #: hook or a peer having already committed that path moments earlier
    #: (coordinator-content-repo's `874cf35dd`, where the plan `.md` the commit existed for
    #: was the missing one). NOT a refusal: a partial commit is legitimate and
    #: refusing it would break every ordinary scoped commit over a pathspec
    #: that is mostly unchanged.
    #:
    #: A FIELD IS NOT A SIGNAL (`commit_v2`'s own note). This one is only
    #: honest because `ceremony.commit_v2` raises it into `warnings` and
    #: `coordinator-safe-commit` prints it beside the sha -- a caller that
    #: must already suspect the bug to know to read the field reproduces the
    #: bug.
    no_delta: Tuple[str, ...] = ()
    #: Set ONLY when `commit.gpgsign` is true and signing did not happen --
    #: the commit landed unsigned anyway (`_sign_commit_tree`'s negative
    #: spec: signing must never refuse a commit). `None` on every ordinary
    #: commit (gpgsign unset) and on a commit that signed successfully --
    #: this field, like `no_delta`, is a REPORT that only exists when there
    #: is something to report (claude-klabauter#34).
    sign_warning: Optional[str] = None
    #: MERGE_HEAD's sha when this commit finished a merge (`finish_merge=True`); None otherwise.
    merge_parent: Optional[str] = None
    #: Supplied-blob paths whose worktree and index now both hold the committed blob: their
    #: worktree still equalled the pre-commit HEAD blob, so the landing brought it forward.
    converged: Tuple[str, ...] = ()
    #: Supplied-blob paths NOT converged because someone's bytes may be there (worktree or index
    #: differed from the pre-commit HEAD blob), or the shape is not rewritten in process
    #: (filter driver, symlink, undecidable CRLF, unreadable). Their worktree is byte-identical.
    left_alone: Tuple[str, ...] = ()
    #: Landed paths whose worktree now holds the landed hunks plus the worktree's own dirt
    #: (3-way synced); the index entry stays the landed blob.
    rebased: Tuple[str, ...] = ()
    #: Landed paths whose worktree could not be reconciled with the landing and stayed
    #: byte-identical. A report, never a rollback: the commit stands.
    sync_refused: Tuple[str, ...] = ()
    #: Landed paths whose worktree held an ended run's superseded draft: the draft was kept under
    #: that run's record dir and the worktree now holds the landed blob.
    superseded_draft_reclaimed: Tuple[str, ...] = ()
    #: Paths this commit carries from `derived_pages`, beyond the ones the caller named.
    derived: Tuple[str, ...] = ()


def sync_report(outcome: object) -> Dict[str, object]:
    """Reply fragment for a landing whose worktree sync refused paths: `worktree_sync_refused`
    plus `sync_incomplete: true`, and `superseded_draft_reclaimed` for reclaimed drafts; empty when
    neither applies. A report, never a deny."""
    refused = list(getattr(outcome, "sync_refused", ()) or ())
    reclaimed = list(getattr(outcome, "superseded_draft_reclaimed", ()) or ())
    report: Dict[str, object] = {}
    if reclaimed:
        report["superseded_draft_reclaimed"] = reclaimed
    if refused:
        report.update({"worktree_sync_refused": refused, "sync_incomplete": True})
    return report


class BlobDrift(NamedTuple):
    path: str
    #: "blob" (git blob sha) or "content-sha256" (sha256 of the bytes read).
    basis: str
    expected: str
    #: None = unverifiable: the committed bytes were not worktree bytes read here.
    actual: Optional[str]


class BlobDriftRefused(CommitRefused):
    """A path's blob or read bytes differ from the caller's declared
    expectation. Nothing was written: no object, no ref move, no index write.
    `drift` lists every failing path, not only the first."""

    def __init__(self, message: str, drift: Tuple[BlobDrift, ...] = ()) -> None:
        super().__init__(message)
        self.drift = tuple(drift)


class NothingToCommit(CommitRefused):
    """The assembled tree is byte-identical to HEAD's -- this commit would
    change zero files. Refused rather than landed, and it is `CommitRefused`
    so nothing was written: no object, no ref move, no index write.

    WHY A REFUSAL AND NOT A FIELD. The success line is the only signal most
    callers have, and a zero-delta commit reported as `committed sha=<x>`
    reads as delivery to every one of them. That cost a real review pass:
    `ffcebec80` in coordinator-content-repo reported an applied twelve-finding
    review-integration that had not landed, and it had to be re-authored from
    context. A new `CommitOutcome` field would have been just as invisible --
    a caller must already suspect the bug to know to read it, which is the
    bug. `git commit` itself refuses this without `--allow-empty`; this route
    now agrees. Deliberate marker commits opt in via `allow_empty=True`."""


class PhantomDeletionDeclared(CommitRefused):
    """A `deleted_paths` member is absent from HEAD -- there was no such path
    to delete. Refused rather than landed, real paths in the same call
    included: nothing is written, HEAD is unmoved, and any staged entry the
    member held is untouched.

    A path the caller `git add`-ed, then removed from disk, then declared in
    `deleted_paths` cannot land as a deletion -- HEAD has no entry for it, so
    the assembled tree carries no delta, and `commit_paths` would otherwise
    write `index_updates[p] = index_write.ABSENT`, unstaging the real staged
    content the index was holding with no tree ever carrying those bytes.
    That is a declaration the caller could not have meant, and it is what an
    untracked new file looks like after `coordinator-safe-commit ::
    _split_paths_for_commit_v2` misclassifies it from the wrong cwd
    (`state/audits/2026-08-31-committer-p0-*`). If you meant to commit a new
    file, name it in `paths`, not `deleted_paths`."""


class CommitDeniedByActionGuard(CommitRefused):
    """A pathspec-shape deny from `action_guard.assert_pathspec_shape_permitted`.

    `action_guard` raises THIS class directly, via a function-body lazy
    import (the same dodge it already uses twice to reach
    `block_subagent_commit`) -- collapsing the two-exception-types-for-one-
    deny shape (review: overengineering-reviewer Finding 7, 2026-08-30) that
    existed only to avoid `action_guard` importing this module at load time.
    That collapse became safe once Finding 1 deleted the two never-called
    `action_guard` functions whose standalone-importability was the shape's
    only stated reason to exist; `commit_paths` now calls `action_guard.
    assert_pathspec_shape_permitted` with no try/except of its own.

    A SUBCLASS of `CommitRefused`, so a guard deny is catchable BOTH ways at
    once: generically, by every existing `commit_paths` caller's
    `except (CommitRefused, FilterUnsupported)` (it IS a `CommitRefused`, so
    those five call sites need no edit), AND specifically, by the falsifier's
    behavioural probe (and any future caller) that needs to tell "the shape
    guard fired" apart from "some other check refused first" without
    string-matching a message."""


class FilterUnsupported(CommitRefused):
    """This path's bytes go through a filter this module does not reproduce
    (an LFS/`filter.*.clean` driver, or an explicit `text`/`eol` attribute
    pin). Refused rather than guessed: writing the RAW bytes would produce a
    blob sha git disagrees with, and the commit would look fine while the
    path reads permanently modified to every peer.

    `shape` names the refused surface in one clause (`_unsupported`); "" when unset."""

    shape: str = ""


def _unsupported(message: str, shape: str) -> "FilterUnsupported":
    exc = FilterUnsupported(message)
    exc.shape = shape
    return exc


class IndexFormUndecided(FilterUnsupported):
    """A path with CR bytes, under `text=auto` or `core.autocrlf=true`, whose check-in form hinges on the index blob, and that blob
    could not be read. `candidates` are the two byte forms git could have hashed: raw, LF-folded."""

    def __init__(self, message: str, candidates: Tuple[bytes, ...], detail: str = "") -> None:
        super().__init__(message)
        self.candidates = candidates
        self.detail = detail or message
        self.shape = "check-in form depends on the git index blob, which could not be read"


class StagedRollbackRefused(CommitRefused):
    """`rollback_check.refusal` fired -- one or more of this call's paths
    restore an exact-blob version `rollback_check.find_exact_blob_rollbacks`
    already found on HEAD's first-parent line (Part 2's in-process,
    zero-spawn replacement for the spawned-`git log` gate DR-359 killed; see
    `rollback_check`'s module docstring for the mechanism and negative
    spec). Opt-in only (`detect_rollback=True`) -- the default caller never
    pays this check's cost and never sees this exception; see the
    `commit_paths` docstring for who opts in and why.

    Raised AFTER per-path blob resolution (this function already holds every
    candidate's resolved sha, or `_ABSENT` for a declared deletion) and
    BEFORE any tree or commit object is written -- nothing is written for a
    refused call except the loose blob objects resolution itself already
    wrote (inert, content-addressed, gc-able; not tree/commit objects, which
    is the invariant this class actually protects
    <!-- Review: coordinator:staff-eng F1 -->).

    A path named in `declared_reverts` is EXCLUDED from the candidate set
    entirely -- a caller that means to restore an older version says so, and
    that path is invisible to `rollback_check` for this call, not merely
    exempted from refusal."""


def _autocrlf_once(root: Path) -> Callable[[], Optional[str]]:
    """A per-call memo of `autocrlf_setting(root)`: a loop over N paths reads
    the git-config layer stack once, not N times (the shared memo only holds
    inside an open `call_io_scope`)."""
    cell: List[Optional[str]] = []

    def resolve() -> Optional[str]:
        if not cell:
            cell.append(autocrlf_setting(root))
        return cell[0]

    return resolve


def _worktree_blob(
    gitdir: Path,
    root: Path,
    rel: str,
    data: bytes,
    created: Optional[set] = None,
    autocrlf: Optional[Callable[[], Optional[str]]] = None,
) -> str:
    """The blob sha `git add` would have produced for `rel`, in process.
    Raises `FilterUnsupported` for the shapes `_checkin_bytes` refuses."""
    return write_object(
        gitdir, b"blob", _checkin_bytes(root, rel, data, autocrlf), created=created
    )


def _absent_blob_guesses(gitdir: Path, repo: Union[str, Path], data: bytes) -> set:
    """Blob shas a checkin of `data` plausibly yields (raw, CRLF folded to LF)
    that the object store does not yet hold. Zero spawns.

    A guess proves nothing about what the filter produces; it is only a
    novelty witness: a fallback blob equal to a guess absent before the
    fallback ran cannot have been held by any ancestor."""
    common = resolve_git_common_dir(repo)
    absent = set()
    for payload in {data, data.replace(b"\r\n", b"\n")}:
        sha = hashlib.sha1(b"blob %d\x00" % len(payload) + payload).hexdigest()
        if not _obj_path(common, sha).exists() and not packed_contains(common, sha):
            absent.add(sha)
    return absent


def checkin_sizes(
    repo: Union[str, Path],
    paths: Sequence[str],
    *,
    blob_fallback: Callable[[Sequence[str]], Mapping[str, str]],
) -> Dict[str, Optional[int]]:
    """`{path: size of the blob git add would write}` for each worktree path.

    Zero spawns unless a path is refused by `_checkin_bytes`; all refused
    paths then resolve through ONE `blob_fallback` call and are sized from
    the object header. A path that cannot be read maps to None."""
    root = Path(repo)
    sizes: Dict[str, Optional[int]] = {}
    refused = []
    autocrlf_cached = _autocrlf_once(root)
    for p in paths:
        try:
            data = (root / p).read_bytes()
        except OSError:
            sizes[p] = None
            continue
        try:
            sizes[p] = len(_checkin_bytes(root, p, data, autocrlf_cached))
        except FilterUnsupported:
            refused.append(p)
    if refused:
        resolved = blob_fallback(refused)
        common = resolve_git_common_dir(root)
        for p in refused:
            obj = read_object_header(common, resolved[p])
            if obj is None:
                raise CommitRefused(f"{p}: blob {resolved[p]} written by the fallback is unreadable")
            sizes[p] = obj[1]
    return sizes


_AUTO_NONPRINTABLE = bytes([*range(1, 8), 11, *range(14, 27), *range(28, 32), 127])


def _auto_looks_binary(data: bytes) -> bool:
    """git's `convert_is_binary` for CR-bearing `data`: NUL, a lone CR, or too many
    non-printable bytes (`gather_stats` counts)."""
    if b"\x00" in data or re.search(rb"\r(?!\n)", data):
        return True
    nonprintable = len(data) - len(data.translate(None, _AUTO_NONPRINTABLE))
    if data.endswith(b"\x1a"):
        nonprintable -= 1
    printable = len(data) - nonprintable - data.count(b"\n") - data.count(b"\r")
    return (printable >> 7) < nonprintable


def _text_pin_checkin(root: Path, rel: str, data: bytes) -> Optional[bytes]:
    """git's checkin bytes for CR-bearing `data` at a path pinned by `text`, `text=auto` or
    `eol=lf` or `eol=crlf`, or None when this shape is not reproduced (`-text`, a macro or an
    unmodelled spelling, an unreadable index). Under `text=auto`, git skips conversion when
    the path's index blob already carries a CR; that blob is read here, never guessed. Raises
    `IndexFormUndecided` when that index blob cannot be read."""
    pin = checkin_attrs.resolve_text_pin(root, rel)
    if pin is None or pin.text == checkin_attrs.TEXT_UNSET:
        return None
    if pin.text == checkin_attrs.TEXT_UNSPECIFIED and pin.eol is None:
        return None
    if pin.text != checkin_attrs.TEXT_AUTO:
        return data.replace(b"\r\n", b"\n")
    if _auto_looks_binary(data):
        return data
    folded = data.replace(b"\r\n", b"\n")
    try:
        sha = call_io_scope.memo(f"pin-index-sha:{rel}", str(root), lambda: _index_entry_sha(root, rel))
        if sha is not None:
            common = call_io_scope.memo("pin-common-dir", str(root), lambda: resolve_git_common_dir(root))
            obj = read_object(common, sha)
            if obj is None:
                raise IndexFormUndecided(f"{rel}: index blob {sha} is not readable from the object store", (data, folded), f"index blob {sha} is not readable from the object store")
            if b"\r" in obj[1]:
                return data
    except IndexParseError as exc:
        raise IndexFormUndecided(f"{rel}: the git index is unreadable ({exc})", (data, folded), f"the git index is unreadable ({exc})") from exc
    return folded


def autocrlf_checkin_bytes(root: Path, rel: str, data: bytes) -> bytes:
    """git's checkin bytes for `data` at a path no attribute governs, under `core.autocrlf=true`: CRLF becomes LF unless
    git judges the content binary or the index already holds the path as text with CRLF. The index is the repo's own
    `.git/index`, the one `git add` reads. Raises `IndexFormUndecided` when that blob cannot be read."""
    if b"\r\n" not in data or _auto_looks_binary(data):
        return data
    folded = data.replace(b"\r\n", b"\n")
    try:
        sha = _index_entry_sha(root, rel)
    except IndexParseError as exc:
        listed = call_io_scope.memo("index-listed-by-git", str(root), lambda: _index_listed(root))
        if listed is None:
            raise IndexFormUndecided(f"{rel}: the git index is unreadable ({exc})", (data, folded), f"the git index is unreadable ({exc})") from exc
        sha = listed.get(rel)
    if sha is None:
        return folded
    obj = read_object(call_io_scope.memo("pin-common-dir", str(root), lambda: resolve_git_common_dir(root)), sha)
    if obj is None:
        detail = f"index blob {sha} is not readable from the object store"
        raise IndexFormUndecided(f"{rel}: {detail}", (data, folded), detail)
    return data if b"\r\n" in obj[1] and not _auto_looks_binary(obj[1]) else folded


#: The last index git listed for this process: `(index path, identity, {path: blob sha})`. One is enough: a call
#: works in one repo, and a big index is not worth holding twice.
_INDEX_LISTED: List[Tuple[Path, bytes, Dict[str, str]]] = []
_INDEX_LISTED_LOCK = threading.Lock()


def _index_identity(index_path: Path) -> Optional[bytes]:
    """The checksum git ends the index with, which covers the shared index it names; a hash of the whole file under
    `index.skipHash`."""
    try:
        with open(index_path, "rb") as fh:
            fh.seek(-20, os.SEEK_END)
            tail = fh.read()
            if tail != b"\0" * 20:
                return tail
            fh.seek(0)
            return hashlib.sha1(fh.read()).digest()
    except OSError:
        return None


def _index_listed(root: Path) -> Optional[Dict[str, str]]:
    """`_index_listed_by_git`, asked again only when the index changed."""
    index_path = resolve_git_dir(root) / "index"
    with _INDEX_LISTED_LOCK:
        identity = _index_identity(index_path)
        if identity is not None and _INDEX_LISTED and _INDEX_LISTED[0][:2] == (index_path, identity):
            return _INDEX_LISTED[0][2]
        listed = _index_listed_by_git(root)
        if listed is not None and identity is not None and _index_identity(index_path) == identity:
            _INDEX_LISTED[:] = [(index_path, identity, listed)]
        return listed


def _index_listed_by_git(root: Path) -> Optional[Dict[str, str]]:
    """`{path: blob sha}` from one `git ls-files -s`, for an index `_index_entry_sha` does not read (split, v4, a
    conflicted path, where git takes our side); None when git fails."""
    from coordinator_core.git.run import run_git

    listed = run_git(["ls-files", "-s", "-z"], cwd=str(root), binary=True)
    if listed.returncode != 0:
        return None
    found: Dict[str, str] = {}
    for row in listed.stdout_bytes.split(b"\0"):
        head, tab, name = row.partition(b"\t")
        if tab and head.split()[2] in (b"0", b"2"):
            found[name.decode("utf-8", "surrogateescape")] = head.split()[1].decode("ascii")
    return found


def _unset_checkin_bytes(root: Path, rel: str, data: bytes, autocrlf: Optional[Callable[[], Optional[str]]] = None) -> bytes:
    """git's checkin bytes for CR-bearing `data` at a path no attribute governs: `core.autocrlf` alone decides."""
    setting = autocrlf() if autocrlf is not None else autocrlf_setting(root)
    if setting == "off":
        return data
    if setting == "true":
        return autocrlf_checkin_bytes(root, rel, data)
    why = "core.autocrlf is input" if setting == "input" else "git gives no valid core.autocrlf"
    raise _unsupported(
        f"{rel}: contains CR bytes and {why}, a conversion not reproduced here. Give the path a text or -text line in "
        ".gitattributes, or set core.autocrlf to true or false in this repo.",
        f"CR bytes with no text attribute, and {why}",
    )


def _index_entry_sha(root: Path, rel: str) -> Optional[str]:
    """The stage-0 blob sha the index records for `rel`, None when untracked; `IndexParseError` for any
    index shape `read_index` refuses (v4, split, truncated) or a conflicted `rel`.

    Trap: a whole-index parse scales with index size. This locates the entry by a byte search
    for its NUL-terminated name and accepts a hit only on an entry-aligned start whose flags carry
    the name's length at stage 0; a path that is merely a suffix of a longer tracked path fails that check."""
    gitdir = resolve_git_dir(root)
    index_path = gitdir / "index"
    try:
        st = os.stat(index_path)
        raw, split = call_io_scope.memo(
            "pin-index-raw", f"{index_path}\x00{st.st_ino}\x00{st.st_mtime_ns}\x00{st.st_size}",
            lambda: (cast(bytes, _retry_transient_read(index_path.read_bytes)), any(True for _ in gitdir.glob("sharedindex.*"))),
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise IndexParseError(f"could not read {index_path}: {exc}") from exc
    if split:
        raise IndexParseError(f"split index detected alongside {index_path}")
    if len(raw) < 12 or raw[:4] != b"DIRC":
        raise IndexParseError(f"{index_path}: not a git index")
    version = int.from_bytes(raw[4:8], "big")
    if version not in (2, 3):
        raise IndexParseError(f"{index_path}: index version {version} is not scanned here")
    needle = rel.encode("utf-8", "surrogateescape")
    needle_nul = needle + b"\x00"
    at = raw.find(needle_nul, 12)
    while at != -1:
        for fixed in (62, 64):
            start = at - fixed
            if start < 12 or (start - 12) % 8:
                continue
            flags = int.from_bytes(raw[start + 60:start + 62], "big")
            extended = bool(flags & 0x4000)
            if extended != (fixed == 64) or (extended and version < 3):
                continue
            if (flags & 0x0FFF) != min(len(needle), 0x0FFF):
                continue
            if (flags >> 12) & 0x3:
                raise IndexParseError(f"{index_path}: {rel} is unmerged")
            return raw[start + 40:start + 60].hex()
        at = raw.find(needle_nul, at + 1)
    return None


def _checkin_bytes(
    root: Path, rel: str, data: bytes, autocrlf: Optional[Callable[[], Optional[str]]] = None
) -> bytes:
    """`_checkin_bytes_uncached` computed once per (root, rel, content) per `call_io_scope`.

    The size pass, the blob write and the hash-only gates of one landing present the same
    bytes for a path; keying on the content keeps an edited file from reusing a stale form.
    A refusal (`FilterUnsupported`) is not cached. Outside a scope every call computes."""
    key = f"{root}\x00{rel}\x00{len(data)}\x00{hash(data)}"
    # The entry keeps its input so a `hash` collision between two contents is a recompute, never
    # another content's check-in form.
    cached_data, form = call_io_scope.memo(
        "checkin-bytes", key, lambda: (data, _checkin_bytes_uncached(root, rel, data, autocrlf))
    )
    if cached_data is not data and cached_data != data:
        return _checkin_bytes_uncached(root, rel, data, autocrlf)
    return form


def _checkin_bytes_uncached(
    root: Path, rel: str, data: bytes, autocrlf: Optional[Callable[[], Optional[str]]] = None
) -> bytes:
    """The bytes git's checkin filter would hash for `rel`.

    `autocrlf` is a loop-hoisted resolver (`_autocrlf_once`); None resolves per call.

    `git add` does not record raw bytes -- it runs git's checkin filters, and
    on this box `core.autocrlf=true` means a CRLF worktree file hashes to its
    LF-normalized form. Writing the raw bytes instead yields a DIFFERENT sha,
    so the commit lands correct-looking while `git status` reports the path
    modified forever. This is the second face of a hazard that already bit
    this deliverable once: an LF-only fixture corpus kept a normalizer that
    misclassified 81% of real files on this box fully green.

    Trap: `git hash-object --path` never looks at the index, so it converts a file `git add` keeps with CRLF.
    Compare this function with a real `git add` only.

    REFUSES, never guesses, for the two surfaces it cannot reproduce: a
    `filter.*.clean` driver (git-lfs, which replaces content with a pointer)
    and an explicit `text`/`eol` attribute pin. This repo's `.gitattributes`
    pins `*.cmd`, `*.ps1`, `*.sh`, `*.diff`, `*.patch` and `**/_goldens/**`,
    so these are reachable on ordinary commits here, not hypothetical.
    """
    lfs = checkin_attrs.clean_filter_may_apply(root, rel)
    if lfs is not None:
        raise _unsupported(
            f"{rel}: {lfs} -- this path's blob is produced by a clean filter "
            "this commit path does not run, so its sha cannot be computed in "
            "process. Refused rather than written wrong.",
            "a filter.*.clean driver may apply to this path",
        )

    # REFUSE every path whose checkin conversion this module has not been
    # PROVEN to reproduce. Measured against `git hash-object -w --path=<p>`:
    # an attribute-aware attempt (eol=crlf / eol=lf / -text) produced four
    # WRONG shas, so the attribute surface is not solved and pretending
    # otherwise commits different bytes than the caller wrote.
    #
    # Total refusal before narrow refusal. A refused path falls to the
    # spawning `_hash_worktree_blobs` ladder, which is why that ladder stays.
    # Widen this ONLY against a corpus run: an LF-only fixture set already let
    # a normaliser misclassifying 81% of this box's files hold a 68/68 suite
    # green, and that is the same hazard wearing a different hat.
    disposition = checkin_attrs.checkin_disposition(root, rel)
    if disposition == checkin_attrs.BINARY:
        # `-text` -- no checkin conversion at all, so the raw bytes are
        # always what git would have hashed. Zero cost, no CR check needed.
        return data
    if disposition == checkin_attrs.TEXT:
        # `text` / `text=auto` / `eol=lf` / `eol=crlf` -- checkin always
        # normalizes CRLF -> LF (checkin_attrs.py's own point: the two `eol=`
        # spellings differ only on checkout). CR-free content has nothing to
        # normalize, so it is byte-identical to what git would write and
        # costs nothing. CR-bearing content under this pin (this repo's
        # `*.cmd`/`*.ps1` -> `eol=crlf` shape, measured with real CRLF
        # bytes) is the surface `_autocrlf_checkin_normalize`'s corpus was
        # never proven against -- an attribute-aware attempt at it produced
        # wrong shas (see module docstring), so it is refused to the
        # batched fallback rather than guessed.
        if bytes([13]) not in data:
            return data
        converted = _text_pin_checkin(root, rel, data)
        if converted is not None:
            return converted
        raise _unsupported(
            f"{rel}: a text/eol attribute ({disposition}) pins this path's "
            "checkin conversion and its content contains CR bytes -- "
            "normalizing that in process is not proven byte-identical to "
            "git, so it is refused to the batched fallback rather than "
            "guessed.",
            "CR bytes under a text/eol attribute spelling this module does not model",
        )
    if disposition == checkin_attrs.UNRESOLVED:
        raise _unsupported(
            f"{rel}: an [attr] macro governs this path's checkin attribute "
            "and is not resolved in process. Refused rather than guessed.",
            "an [attr] macro governs this path's check-in attribute",
        )

    return _unset_checkin_bytes(root, rel, data, autocrlf) if b"\r" in data else data


def checkin_form(root: Path, rel: str, data: bytes) -> Optional[bytes]:
    """The bytes git's checkin filter hands the object writer for `data` at `rel`, or
    None for every shape `_checkin_bytes` refuses (FilterUnsupported).

    Trap: compare against a HEAD blob only in checkin form, never raw worktree bytes
    (CRLF worktree bytes differ from the LF blob on every line).
    """
    try:
        return _checkin_bytes(Path(root), rel, data)
    except FilterUnsupported:
        return None


class ByteCounter:
    """Worktree bytes `checkin_blob_sha` has read under one binding; thread-safe because pool
    legs run in `copy_context` workers that share the box."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.total = 0

    def add(self, n: int) -> None:
        with self._lock:
            self.total += n


#: The byte counter of the innermost counting scope; None = not counting.
_BYTES_READ: ContextVar[Optional[ByteCounter]] = ContextVar("checkin_bytes_read", default=None)


def bind_byte_counter() -> Optional[Token]:
    """Start counting `checkin_blob_sha` reads in this context; returns the token for
    `reset_byte_counter`, or None when an enclosing scope already counts (its box is shared)."""
    if _BYTES_READ.get() is not None:
        return None
    return _BYTES_READ.set(ByteCounter())


def reset_byte_counter(token: Optional[Token]) -> None:
    if token is not None:
        _BYTES_READ.reset(token)


def bytes_read_total() -> int:
    """Bytes read so far under the bound counter; 0 when not counting."""
    box = _BYTES_READ.get()
    return 0 if box is None else box.total


def _checkin_blob_sha_read(root: Path, rel: str) -> Optional[str]:
    """The blob sha `git add` would record for the worktree file `rel`, or None.

    Hash-only: sha1(b"blob <len>\\0" + `_checkin_bytes` output). Writes no object and
    spawns nothing. None for every shape `_checkin_bytes` refuses with `FilterUnsupported`
    (clean filter, CR bytes under a text pin, an `[attr]` macro, CR bytes under a
    not-true autocrlf) and for an unreadable file, a non-regular file (a read of a named pipe
    blocks) or one whose bytes do not match its stat size. Adds the bytes it read to the bound
    byte counter, if any.

    `git_state.py` forbids re-opening the RAW-bytes question (hashing worktree bytes
    directly measured wrong on 326 of 400 files under `autocrlf=true`). This hashes
    the bytes git's checkin filter hands to the object writer, never raw bytes where a
    conversion applies, so the prohibition stands and is not lifted.
    """
    base = Path(root)
    try:
        path = base / rel
        st = os.stat(path)
        if not S_ISREG(st.st_mode):
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) != st.st_size:
        return None
    box = _BYTES_READ.get()
    if box is not None:
        box.add(len(data))
    out = checkin_form(base, rel, data)
    if out is None:
        return None
    digest = hashlib.sha1(b"blob %d\0" % len(out))
    digest.update(out)
    return digest.hexdigest()


class BlobDiagnosis(NamedTuple):
    """Why `_checkin_blob_sha_read` answered None. `cause` is one named clause; `alt_shas` are the blob
    shas git could have recorded when the form hinges on an unreadable index (`IndexFormUndecided`);
    `sha` is set only when the diagnosing read itself hashed (the earlier None was a stall)."""

    sha: Optional[str]
    cause: str
    alt_shas: Tuple[str, ...] = ()


def _blob_sha1(payload: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(payload) + payload).hexdigest()


def diagnose_checkin_blob(root: Path, rel: str) -> BlobDiagnosis:
    """Name the reason `_checkin_blob_sha_read(root, rel)` answers None, by one more unbounded in-process
    read; call it only after a None. Spawns nothing and counts no bytes."""
    base = Path(root)
    try:
        path = base / rel
        st = os.stat(path)
        if not S_ISREG(st.st_mode):
            return BlobDiagnosis(None, "not a regular file (a read of it could block)")
        data = path.read_bytes()
    except OSError as exc:
        return BlobDiagnosis(None, f"worktree file unreadable ({type(exc).__name__}: {exc.strerror or exc})")
    if len(data) != st.st_size:
        return BlobDiagnosis(None, "file size changed while it was read (being written)")
    try:
        out = _checkin_bytes(base, rel, data)
    except IndexFormUndecided as exc:
        return BlobDiagnosis(None, f"{exc.shape}: {exc.detail}", tuple(_blob_sha1(c) for c in exc.candidates))
    except FilterUnsupported as exc:
        return BlobDiagnosis(None, exc.shape or "check-in form not reproduced in process")
    return BlobDiagnosis(_blob_sha1(out), "read stalled past its deadline, then answered")


#: Caller-wait ceiling for one worktree read; past it the hash is "unknown" (None).
#: TRAP: None also answers a slow-but-live read (a large file, a loaded box), which drift-counting callers
#: read as "file changed"; the bound is a stall cutoff, not a size limit.
CHECKIN_READ_DEADLINE_SECS = 0.15


def checkin_blob_sha(root: Path, rel: str) -> Optional[str]:
    """`_checkin_blob_sha_read` under a `CHECKIN_READ_DEADLINE_SECS` bound.

    A stalled or slow (past the deadline) stat/open/read answers None, the unreadable-file answer; a
    stalled path answers None at once until its worker returns. Callers differ in what None means:
    `land_credited` drops that path's expected blob, `measured_rev`/`terminal_commit` count it drifted.
    The read runs on a worker under `copy_context`, so the bound byte counter still counts.
    """
    import contextvars

    from coordinator_core.bounded_io import run_bounded

    ctx = contextvars.copy_context()
    return run_bounded(
        f"checkin_blob_sha:{Path(root) / rel}",
        lambda: ctx.run(_checkin_blob_sha_read, root, rel),
        deadline=CHECKIN_READ_DEADLINE_SECS,
        default=None,
    )


def hash_worktree_blobs_via_spawn(
    paths: Sequence[str],
    *,
    cwd: Union[str, Path],
) -> Dict[str, str]:
    """The ONE-spawn `blob_fallback` for `commit_paths`/`stage_paths_in_process`:
    `git hash-object -w --stdin-paths`, batched over every refused path in a
    single call regardless of how many there are (the path list travels over
    stdin, not argv, so there is no Windows argv-length cap to chunk against).

    Restated here, small, rather than imported from
    `coordinator_core.ops.ceremony.git_native`'s `_hash_object_stdin_paths` /
    `_hash_worktree_blobs` -- `commit_v2`'s handler (this module's caller) is
    barred from importing `commit_pipeline.py` or `git_native.py` in any form
    (docs/plans/2026-08-27-something-must-commit-ceremony-commit-v2.md, C3
    body), so the ONE-spawn shape those modules already proved is restated
    directly against git, not re-derived.

    Returns `{path: blob_sha}` for every path in `paths`, in the same order
    `paths` was given (git's own `--stdin-paths` output-order contract).
    Raises `CommitRefused` on a non-zero exit or a sha count that does not
    match the path count -- never returns a partial or misaligned mapping.
    """
    if not paths:
        return {}
    from coordinator_core.git.run import run_git

    stdin_data = ("\n".join(paths) + "\n").encode("utf-8", "surrogateescape")
    result = run_git(["hash-object", "-w", "--stdin-paths"], cwd=str(cwd), input=stdin_data)
    shas = [line for line in result.stdout.splitlines() if line]
    if result.returncode != 0:
        if result.timed_out:
            cause = "timed out"
        elif result.stderr.strip():
            cause = result.stderr.strip()
        else:
            cause = f"exit {result.returncode} with no stderr"
        first = paths[len(shas)] if len(shas) < len(paths) else None
        raise CommitRefused(
            "git hash-object -w --stdin-paths failed for "
            f"{len(paths)} path(s) ({len(shas)} hashed; first unhashed: {first}): {cause}",
            cause=cause,
            first_unhashed=first,
            batch_count=len(paths),
        )
    if len(shas) != len(paths):
        raise CommitRefused(
            "git hash-object -w --stdin-paths returned "
            f"{len(shas)} sha(s) for {len(paths)} refused path(s) -- "
            "refusing to guess an alignment"
        )
    return dict(zip(paths, shas))


_CONFIG_IDENTITY_MEMO: "list[Tuple[Optional[str], Optional[str]]]" = []


def _user_section_identity(path: Path) -> Tuple[Optional[str], Optional[str]]:
    """``[user] name``/``email`` read out of one git-config file by hand.

    Deliberately a parser, not a ``git config`` call -- see
    ``_config_identity``. Handles what a real identity config uses: section
    headers with optional subsections, ``#``/``;`` comments, whitespace
    around ``=``, and double-quoted values. Anything it does not understand
    it skips rather than guessing, answering ``None`` for that field.

    Not supported, and the omission is deliberate rather than an oversight:
    ``include``/``includeIf`` directives are NOT followed. Following them
    means implementing git's conditional-include matching (gitdir globs,
    onbranch, case-insensitivity rules) in a commit hot path, and getting it
    subtly wrong would stamp a WRONG identity rather than fall through to
    one. An identity reachable only through an include therefore lands on
    the synthetic rung, which is visible and correctable, instead of on a
    plausible-looking guess.
    """
    name: Optional[str] = None
    email: Optional[str] = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (None, None)

    in_user = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            close = line.find("]")
            if close == -1:
                in_user = False
                continue
            header = line[1:close].strip()
            section = header.split(None, 1)[0] if header else ""
            in_user = section.lower() == "user"
            continue
        if not in_user or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().lower()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        if not value:
            continue
        if key == "name" and name is None:
            name = value
        elif key == "email" and email is None:
            email = value
    return (name, email)


def _config_identity(repo: Union[str, Path, None]) -> Tuple[Optional[str], Optional[str]]:
    """``user.name``/``user.email`` from git's config files, ZERO spawns.

    WHY A PARSER AND NOT ``git config``. ``commit_paths`` holds a pinned
    zero-spawn invariant (`tests/test_commit_zero_spawn.py`, `assert spawns
    == []`) because this whole module writes commit objects by hand for
    exactly that reason -- process creation is the cost, not the query. A
    first cut of this function asked ``git config --get-regexp`` and the
    zero-spawn tests stayed GREEN, because they set ``GIT_COMMITTER_*`` and
    so never reach this rung at all. Measured 2026-09-17 by spying
    ``subprocess.Popen`` with those vars cleared -- the shape cloud sessions
    actually run -- it spawned once per resolve: a spawn added to the commit
    path in precisely the environment the tests do not model. A
    ``subprocess.run`` spy saw nothing, because ``run_git`` hand-rolls
    ``Popen``; the wrong instrument reported zero.

    Precedence is git's own, low to high: global, then repo-local, so a repo
    that sets its own identity wins over the user's. The global file is
    ``$GIT_CONFIG_GLOBAL`` if set, else ``$XDG_CONFIG_HOME/git/config`` (or
    ``~/.config/git/config``), else ``~/.gitconfig``. System-level
    ``/etc/gitconfig`` is read first and lowest.

    Memoized per process: these strings do not move inside a session, and
    the memo is what keeps repeated commits from re-reading files. Any
    failure answers ``None`` for that field -- an unreadable or absent
    config is never a reason to refuse a commit.
    """
    if not _CONFIG_IDENTITY_MEMO:
        candidates: "list[Path]" = [Path("/etc/gitconfig")]

        global_override = os.environ.get("GIT_CONFIG_GLOBAL")
        if global_override:
            candidates.append(Path(global_override))
        else:
            xdg = os.environ.get("XDG_CONFIG_HOME")
            try:
                home = Path(os.path.expanduser("~"))
            except Exception:
                home = None
            if xdg:
                candidates.append(Path(xdg) / "git" / "config")
            elif home is not None:
                candidates.append(home / ".config" / "git" / "config")
            if home is not None:
                candidates.append(home / ".gitconfig")

        if repo:
            candidates.append(Path(repo) / ".git" / "config")

        name: Optional[str] = None
        email: Optional[str] = None
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            found_name, found_email = _user_section_identity(candidate)
            if found_name:
                name = found_name
            if found_email:
                email = found_email

        _CONFIG_IDENTITY_MEMO.append((name, email))
    return _CONFIG_IDENTITY_MEMO[0]


def _identity(repo: Union[str, Path, None] = None) -> Tuple[str, str]:
    """The author/committer identity this route stamps, in three rungs.

    GIT CONFIG IS THE RUNG THAT WAS MISSING, and its absence was visible on
    GitHub rather than in any test. This route writes the commit object
    itself, so it stamps whatever it resolves here -- it never inherits the
    identity a plain `git commit` would pick up from `user.name`/`user.email`.
    Reading only the `GIT_*` env vars meant that in any environment which
    configures identity the ordinary way (git config, no env vars) EVERY
    commit this route made was stamped `coordinator <coordinator@local>`,
    which GitHub renders **Unverified**. Measured 2026-09-17: a dispatched
    wave's commit landed unverified beside the EM's own verified ones on the
    same branch, differing only in which route wrote them.

    That is a provenance signal reviewers read, and it degraded silently:
    the commit succeeds, the sha is real, and nothing local looks wrong.

    Precedence, and it is git's own:
      1. ``GIT_COMMITTER_*`` / ``GIT_AUTHOR_*`` env -- an explicit override
         a caller set on purpose, so it outranks config exactly as it does
         for git itself.
      2. ``user.name`` / ``user.email`` from git config.
      3. ``coordinator`` / ``coordinator@local`` -- a last-resort synthetic
         so a repo with no identity at all still commits rather than
         refusing. Reaching this rung now means identity is genuinely
         absent, not merely configured somewhere this function did not look.

    The two fields resolve INDEPENDENTLY: a config carrying only
    ``user.email`` contributes that and leaves the name to fall through,
    rather than being discarded because its partner was missing.
    """
    name = os.environ.get("GIT_COMMITTER_NAME") or os.environ.get("GIT_AUTHOR_NAME")
    email = os.environ.get("GIT_COMMITTER_EMAIL") or os.environ.get("GIT_AUTHOR_EMAIL")
    if not name or not email:
        config_name, config_email = _config_identity(repo)
        name = name or config_name
        email = email or config_email
    return name or "coordinator", email or "coordinator@local"


_GPGSIGN_CACHE: "dict[tuple, bool]" = {}
_GPGSIGN_CACHE_CAP = 64

_CONFIG_TRUE = {"true", "yes", "on", "1"}


def _gpgsign_config_files(repo: Union[str, Path, None]) -> "list[Path]":
    """System, global, then the repo's COMMON-dir config -- git's precedence
    order, later files winning. The common dir, not `<repo>/.git`, because a
    linked worktree's `.git` is a file and its config lives in the common dir."""
    candidates: "list[Path]" = [Path("/etc/gitconfig")]
    global_override = os.environ.get("GIT_CONFIG_GLOBAL")
    if global_override:
        candidates.append(Path(global_override))
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        try:
            home: Optional[Path] = Path(os.path.expanduser("~"))
        except Exception:
            home = None
        if xdg:
            candidates.append(Path(xdg) / "git" / "config")
        elif home is not None:
            candidates.append(home / ".config" / "git" / "config")
        if home is not None:
            candidates.append(home / ".gitconfig")
    if repo:
        try:
            candidates.append(resolve_git_common_dir(repo) / "config")
        except Exception:
            candidates.append(Path(repo) / ".git" / "config")
    return candidates


def _gpgsign_enabled(repo: Union[str, Path, None]) -> bool:
    """``commit.gpgsign``, ZERO spawns. Defaults False: an operator who never
    touched ``gpgsign`` gets exactly today's unsigned commit at no added cost
    (claude-klabauter#34).

    Cached on each candidate file's (path, mtime) rather than memoized per
    process: the warm engine is one long-lived process committing for every
    repo on the box, so a per-process answer would carry one repo's local
    ``gpgsign`` into every other repo and never see a config edit. A stat per
    candidate is the whole cost of a hit.

    Negative-spec: ``include``/``includeIf`` targets are not followed -- a
    ``gpgsign`` set only inside an included file reads as unset.
    """
    files = _gpgsign_config_files(repo)
    key_parts = []
    for candidate in files:
        try:
            key_parts.append((str(candidate), candidate.stat().st_mtime_ns))
        except OSError:
            key_parts.append((str(candidate), None))
    key = tuple(key_parts)
    hit = _GPGSIGN_CACHE.get(key)
    if hit is not None:
        return hit

    enabled = False
    for (_, mtime), candidate in zip(key_parts, files):
        if mtime is None:
            continue
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        in_commit = False
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            if line.startswith("["):
                close = line.find("]")
                header = line[1:close].strip() if close != -1 else ""
                section = header.split(None, 1)[0] if header else ""
                in_commit = section.lower() == "commit"
                continue
            if not in_commit:
                continue
            key_name, eq, value = line.partition("=")
            if key_name.strip().lower() != "gpgsign":
                continue
            # A bare `gpgsign` with no `=` is git's spelling of true.
            enabled = (not eq) or value.strip().strip('"').lower() in _CONFIG_TRUE

    if len(_GPGSIGN_CACHE) >= _GPGSIGN_CACHE_CAP:
        _GPGSIGN_CACHE.clear()
    _GPGSIGN_CACHE[key] = enabled
    return enabled


_SSH_CONFIG_WANTED = ("gpg.format", "gpg.ssh.program", "user.signingkey", "i18n.commitencoding")
# Present when any config file has an include/includeIf section: the in-process signer
# cannot see what it overrides (e.g. a per-directory user.signingkey), so it defers to git.
_CONFIG_HAS_INCLUDE = "include"


def _signing_config(repo: Union[str, Path, None]) -> "dict[str, str]":
    """``gpg.format``, ``gpg.ssh.program`` and ``user.signingkey`` as git's precedence
    order resolves them (later file wins), ZERO spawns. Absent keys are absent.
    Same negative-spec as `_gpgsign_enabled`: includes are not followed."""
    found: "dict[str, str]" = {}
    for candidate in _gpgsign_config_files(repo):
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        prefix = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            if line.startswith("["):
                close = line.find("]")
                header = line[1:close].strip() if close != -1 else ""
                parts = header.split(None, 1)
                if parts and parts[0].lower() in ("include", "includeif"):
                    found[_CONFIG_HAS_INCLUDE] = "1"
                if not parts:
                    prefix = ""
                elif len(parts) == 2:
                    prefix = f"{parts[0].lower()}.{parts[1].strip().strip(chr(34))}."
                else:
                    prefix = parts[0].lower() + "."
                continue
            key_name, eq, value = line.partition("=")
            full = prefix + key_name.strip().lower()
            if eq and full in _SSH_CONFIG_WANTED:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] == chr(34):
                    value = value[1:-1]
                found[full] = value
    return found


def _env_overrides_signing_config() -> bool:
    """True when ``git -c`` / ``GIT_CONFIG_KEY_<n>`` injects a key the file reader
    would otherwise answer (or an include), so only git can resolve it."""
    watched = _SSH_CONFIG_WANTED + ("include.path",)
    injected = os.environ.get("GIT_CONFIG_PARAMETERS", "").lower()
    if any(k in injected for k in watched) or "includeif." in injected:
        return True
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        return True
    for n in range(count):
        key = os.environ.get(f"GIT_CONFIG_KEY_{n}", "").lower()
        if key in watched or key.startswith("includeif."):
            return True
    return False


# Below this much signing budget a signature cannot plausibly complete (one agent exchange or one
# spawn), so signing is skipped and the commit lands unsigned.
_MIN_SIGN_BUDGET_SECS = 1.0


def _signing_budget() -> Optional[float]:
    """Seconds signing may still take before the dispatcher stops waiting for the reply, net of the
    reply margin; None when no dispatcher deadline is bound (cold path: unbounded)."""
    left = dispatch_abandon.remaining()
    if left is None:
        return None
    return max(0.0, left - dispatch_abandon.REPLY_MARGIN_SECS)


def _deadline_skip_warning(budget: float) -> str:
    return (
        "commit.gpgsign is set but signing was skipped: the dispatch deadline leaves "
        f"{budget:.1f}s -- committed unsigned"
    )


def _sign_commit_in_process(
    repo: Union[str, Path],
    tree_sha: str,
    parent_sha: Optional[str],
    name: str,
    email: str,
    when: str,
    message: Union[str, bytes],
    *,
    extra_parents: Sequence[str] = (),
) -> Optional[str]:
    """Signed commit for ``gpg.format=ssh`` via the ssh-agent, 0 spawns; the loose
    object is written here. None means "use the git path": not ssh format, a
    ``gpg.ssh.program`` other than 1Password's ``op-ssh-sign``, no resolvable public key,
    no agent, key not loaded, or refusal."""
    from coordinator_core.git import sshsig

    if _env_overrides_signing_config():
        return None
    cfg = _signing_config(repo)
    program = cfg.get("gpg.ssh.program", "")
    if cfg.get("gpg.format", "").lower() != "ssh" or (program and not sshsig.is_onepassword_signer(program)):
        return None
    if _CONFIG_HAS_INCLUDE in cfg:
        return None
    if cfg.get("i18n.commitencoding", "utf-8").lower().replace("-", "") != "utf8":
        return None  # git would add an `encoding` header this writer does not emit
    pub = sshsig.load_signing_key(cfg.get("user.signingkey", ""))
    if pub is None:
        return None
    who = f"{name} <{email}> {when}"
    head = f"tree {tree_sha}\n"
    if parent_sha:
        head += f"parent {parent_sha}\n"
    for extra in extra_parents:
        head += f"parent {extra}\n"
    head += f"author {who}\ncommitter {who}\n"
    head_b = head.encode("utf-8", "surrogateescape")
    msg = message if isinstance(message, bytes) else message.encode("utf-8", "surrogateescape")
    budget = _signing_budget()
    # sign_via_agent joins its worker on 2 * timeout, so the per-exchange bound is half the budget.
    timeout = sshsig._DEFAULT_TIMEOUT_S if budget is None else min(sshsig._DEFAULT_TIMEOUT_S, budget / 2)
    address = sshsig.agent_address_for(program, os.environ) if program else None
    if program and address is None:
        return None  # a 1Password signer on an OS with no documented socket: never SSH_AUTH_SOCK
    try:
        armored = sshsig.sign_via_agent(head_b + b"\n" + msg, pub, timeout=timeout, address=address)
    except sshsig.AgentUnavailable:
        return None
    gpgsig = "gpgsig " + armored.rstrip("\n").replace("\n", "\n ") + "\n"
    signed = head_b + gpgsig.encode("ascii") + b"\n" + msg
    return write_object(resolve_git_common_dir(repo), b"commit", signed)


def _sign_commit_tree(
    repo: Union[str, Path],
    tree_sha: str,
    parent_sha: Optional[str],
    name: str,
    email: str,
    when: str,
    message: str,
    *,
    extra_parents: Sequence[str] = (),
) -> Tuple[Optional[str], Optional[str]]:
    """Produce a SIGNED commit object via ONE spawn of ``git commit-tree
    -S``, called ONLY when ``_gpgsign_enabled`` already read true -- this
    module otherwise hand-writes every object with zero spawns, and this is
    the one place that changes: a real GPG/SSH signature cannot be produced
    without invoking the signing program, so the choice is a spawn or no
    signature at all.

    Delegated to ``git commit-tree`` rather than driving ``gpg``/
    ``ssh-keygen`` directly: ``commit-tree`` already resolves
    ``gpg.format``, ``gpg.program``, ``gpg.ssh.program`` and
    ``user.signingkey`` the way ``git commit`` does, so reimplementing that
    resolution here would duplicate git's own config surface and get it
    subtly wrong for a shape this module does not control (ssh vs openpgp,
    a relative signingkey path, an agent socket). The identity and
    timestamp passed via ``GIT_AUTHOR_*``/``GIT_COMMITTER_*`` env are the
    SAME values ``_identity``/``_stamp`` already resolved for the unsigned
    path, so a signed commit is byte-identical to what the hand-rolled path
    would have written except for the ``gpgsig`` header.

    Returns ``(sha, None)`` on success -- git already wrote the (signed)
    object into the object store, so the caller does NOT also call
    ``write_object`` for it. Returns ``(None, warning)`` on ANY failure
    (missing/unreadable signing key, wrong ``gpg.format``, no agent
    available, non-zero exit, a timeout) -- NEVER raises: an environment
    whose signing setup is broken must still be able to commit, or enabling
    ``commit.gpgsign`` without finishing the signing setup stops every op
    on this route dead -- the exact shape reported in claude-klabauter#34,
    where an empty/unreadable ``user.signingkey`` left ``gpgsign=true`` with
    no way to satisfy it.
    """
    from coordinator_core.git.run import run_git

    budget = _signing_budget()
    if budget is not None and budget < _MIN_SIGN_BUDGET_SECS:
        return None, _deadline_skip_warning(budget)
    try:
        in_process = _sign_commit_in_process(
            repo, tree_sha, parent_sha, name, email, when, message,
            extra_parents=extra_parents,
        )
    except Exception:  # noqa: BLE001 -- any in-process failure answers with the git path
        in_process = None
    if in_process is not None:
        return in_process, None

    args = ["commit-tree", "-S", tree_sha]
    if parent_sha:
        args += ["-p", parent_sha]
    for extra in extra_parents:
        args += ["-p", extra]
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": when,
    })
    budget = _signing_budget()  # re-read: the in-process attempt may have spent some
    if budget is not None and budget < _MIN_SIGN_BUDGET_SECS:
        return None, _deadline_skip_warning(budget)
    try:
        result = run_git(
            args, cwd=str(repo), input=message.encode("utf-8", "surrogateescape"), env=env,
            timeout=budget,
        )
    except Exception as exc:  # noqa: BLE001 -- signing must never break a commit
        return None, (
            f"commit.gpgsign is set but signing raised {exc!r} -- committed unsigned"
        )
    if result.returncode != 0:
        stderr = result.stderr.strip() or "no stderr captured"
        return None, (
            "commit.gpgsign is set but `git commit-tree -S` failed -- "
            f"committed unsigned instead: {stderr}"
        )
    sha = result.stdout.strip()
    if not sha:
        return None, (
            "commit.gpgsign is set but `git commit-tree -S` reported success "
            "with no sha -- committed unsigned instead"
        )
    return sha, None


def _stamp() -> str:
    now = int(time.time())
    off = -(time.altzone if time.daylight and time.localtime().tm_isdst else time.timezone)
    sign = "+" if off >= 0 else "-"
    off = abs(off)
    return f"{now} {sign}{off // 3600:02d}{(off % 3600) // 60:02d}"


def _cas_target(repo: Union[str, Path]) -> Optional[Tuple[Path, str]]:
    """`(gitdir, ref)` for the ref this commit must swap, or None.

    A packed-only ref (the post-`git pack-refs` shape) resolves here rather
    than refusing: `cas_ref` reads its comparand out of `packed-refs` and
    writes a loose ref that shadows it, which is what git itself does on the
    first ref update after a pack.

    # The loose-or-packed existence
    # check is shared with the sibling resolver in git_native.py via
    # `git_objects._ref_exists_loose_or_packed`, so the two stay in sync
    # rather than drifting as hand-kept-identical copies.
    """
    worktree_gitdir = resolve_git_dir(repo)
    try:
        head_text = (worktree_gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head_text.startswith("ref:"):
        return worktree_gitdir, "HEAD"
    ref_rel = head_text[len("ref:"):].strip()
    common = resolve_git_common_dir(repo)
    if not _ref_exists_loose_or_packed(common, ref_rel):
        return None
    return common, ref_rel


def _unborn_cas_target(repo: Union[str, Path]) -> Optional[Tuple[Path, str]]:
    """`(common_dir, ref)` when HEAD is a symref to a branch with no ref yet
    (loose or packed), else None. The CAS then swaps from absent."""
    try:
        head_text = (resolve_git_dir(repo) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head_text.startswith("ref:"):
        return None
    ref_rel = head_text[len("ref:"):].strip()
    common = resolve_git_common_dir(repo)
    if _ref_exists_loose_or_packed(common, ref_rel):
        return None
    return common, ref_rel


_REQUIRED = object()


def _attach_session_id_trailer(message: str, repo: Union[str, Path]) -> str:
    """Append a `Session-Id: <sid>` trailer to `message` when it carries none
    already and a sid resolves -- fixes dispatched wave-commit agents that
    call `commit_paths` in-process and land commits with no `Session-Id`
    trailer (`state/bug-backlog/2026-09-24-wave-commit-agent-called-commit-
    paths-in-fc03df470bcc.yaml`). Resolves via the SAME rung `ops/ceremony/
    commit_v2.py` uses (`session_core.resolve_session_id`) -- env/ContextVar
    only, no subprocess spawn, so this stays inside `commit_paths`' zero-
    spawn contract.

    Never refuses: an unresolvable sid, or a message that already carries
    the trailer, both leave `message` unchanged. Idempotency is a plain
    case-sensitive `^Session-Id:` line match -- the same convention `ops/
    ceremony/branch_resolution.py` already uses -- rather than `commit_
    trailers.py`'s trailer-block-aware parser, which needs a message staged
    to disk; a false negative here only ever means one extra (harmless,
    add-only) trailer, never a dropped one.
    """
    if any(line.startswith("Session-Id:") for line in message.splitlines()):
        return message
    from coordinator_core.session import core as session_core

    sid = session_core.resolve_session_id(str(repo))
    if not sid:
        return message

    from coordinator_core.git.commit_trailers import (
        can_format_trailers_in_process,
        format_trailers_in_process,
    )

    raw = message.encode("utf-8", errors="surrogateescape")
    if not can_format_trailers_in_process(raw):
        # The rare out-of-envelope shape (a `#` comment line) needs a `git
        # interpret-trailers` spawn to format correctly -- `commit_paths`
        # never spawns, so this leaves `message` unchanged rather than trade
        # the zero-spawn invariant for one trailer.
        return message
    return format_trailers_in_process(raw, [f"Session-Id: {sid}"]).decode(
        "utf-8", errors="surrogateescape"
    )


def _in_object_batch(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with object_batch():
            return fn(*args, **kwargs)

    return run


PUSH_DUE_MARKER = "push-due"


def write_due_marker(common_dir: Union[str, Path], sha: str) -> None:
    """Atomically create `<common_dir>/push-due` holding `sha`, for the warm push cadence to find.

    Temp sibling then `os.replace`; never raises (the 600s sweep stays the backstop)."""
    target = Path(common_dir) / PUSH_DUE_MARKER
    tmp = target.with_name(f"{PUSH_DUE_MARKER}.{os.getpid()}.tmp")
    try:
        tmp.write_text(sha, encoding="utf-8")
        os.replace(tmp, target)
    except Exception:  # noqa: BLE001 -- a marker is advisory; the commit already landed
        try:
            tmp.unlink()
        except OSError:
            pass


def mark_cold_commit(root: Union[str, Path], sha: str) -> None:
    """Cold-process commit seam: on a work branch, leave the due marker. No spawn, never raises."""
    try:
        from coordinator_core.hooks.auto_push import branch_gate

        branch = head_branch(root)
        if branch and branch_gate(branch, str(root))[0]:
            write_due_marker(resolve_git_common_dir(root), sha)
    except Exception:  # noqa: BLE001 -- advisory, see write_due_marker
        pass


from coordinator_core.ops.workflow_fire.finalizer import guarded_commit as _private_guarded_commit


@_in_object_batch
@_private_guarded_commit
def commit_paths(
    repo: Union[str, Path] = _REQUIRED,  # type: ignore[assignment]
    paths: Sequence[str] = _REQUIRED,  # type: ignore[assignment]
    message: str = _REQUIRED,  # type: ignore[assignment]
    *,
    repo_root: Union[str, Path, None] = None,
    deleted_paths: Sequence[str] = (),
    untracked_paths: Sequence[str] = (),
    supplied_blobs: Optional[Mapping[str, str]] = None,
    prefer_staged: Sequence[str] = (),
    prefer_deliberate_stage: bool = False,
    allow_empty: bool = False,
    blob_fallback: Optional[Callable[[Sequence[str]], Mapping[str, str]]] = None,
    detect_rollback: bool = False,
    declared_reverts: Sequence[str] = (),
    modes: Optional[Mapping[str, int]] = None,
    expected_blobs: Optional[Mapping[str, str]] = None,
    expected_content_sha256: Optional[Mapping[str, str]] = None,
    finish_merge: bool = False,
    written_content: Optional[Mapping[str, Tuple[bytes, int]]] = None,
    validate_tree: Optional[Callable[[str], None]] = None,
    sign: bool = True,
    derived_pages: Optional[
        Callable[[str, Sequence[str], Sequence[str]], Mapping[str, bytes]]
    ] = None,
) -> CommitOutcome:
    """Commit exactly `paths` (+ remove `deleted_paths`).

    No git spawn, except `blob_fallback` (when supplied and a path's check-in form needs git),
    commit signing (when `commit.gpgsign` is set), the `git update-index --index-info` publish
    on a v4 or split index, and the `git reset` repair when the index publish fails after the
    ref moved. `derived_pages` adds none here: it is
    called between the parent capture and the compare-and-swap, so it must only hand back a
    result the caller computed beforehand (commit_v2's atlas recount runs its one
    `git ls-tree` before this call).

    `derived_pages(parent_sha, added, removed)` returns `{path: bytes}` to commit beside the
    caller's paths, or `{}` when its result was not computed against `parent_sha`, the parent
    this call compare-and-swaps on. `added` are paths HEAD lacks, `removed` paths leaving HEAD.
    A page whose index entry is unmerged, absent, or differs from the parent's in mode or blob
    is dropped and its entry left alone; a page whose worktree cannot be synced is not reported
    in `sync_refused`. A page staged after that check, seen under `index.lock`, is still
    committed (the tree is built by then) but keeps the peer's index entry and worktree. Those pages take the `supplied_blobs`
    route (index, tree, worktree sync), are outside the nothing-to-commit and rollback
    refusals, are listed in `CommitOutcome.derived`, and are never added when finishing a
    merge or on an unborn branch. A path the parent lacks, or one the caller names, is
    dropped; a callable that raises adds nothing.

    `written_content` ({path: (bytes, mtime_ns)}): bytes the caller just wrote. A path whose
    worktree stat still shows that length and mtime_ns commits those bytes without a re-read;
    any other path is read as usual.

    `finish_merge` (DEFAULT FALSE): with `<gitdir>/MERGE_HEAD` present, commit the merge
    with parents HEAD then MERGE_HEAD. `paths` + `deleted_paths` + `untracked_paths` must
    equal the merge's own path set, no unmerged path may be left out, and no conflict marker
    may remain (`merge_state.merge_refusal`); the merge state is cleared once the ref moves.
    Without MERGE_HEAD it is an ordinary commit. The other four sequencer files still refuse.

    `sign=False` commits unsigned even when `commit.gpgsign` is set, so the call never waits
    on a signer's approval prompt.

    `validate_tree`, if supplied, receives the assembled tree object ID before commit creation
    or any ref or index update. Raising refuses the commit.

    `modes` declares a path's tree-entry mode (e.g. 0o100755), taking
    precedence over the index entry and `_mode_for`. None leaves every
    path's mode to those two.

    `supplied_blobs` commits `{path: blob sha}` without reading the worktree. After the index
    publishes, each supplied path whose worktree and pre-splice index still equal the
    pre-commit HEAD blob is converged to the committed blob and listed in `converged`; any
    other supplied path keeps its worktree bytes and is listed in `left_alone` when it was
    a candidate that could not be rewritten.

    `untracked_paths` names files this commit removes from HEAD and the index
    while the worktree keeps them (`git rm --cached`). It is the only way to
    say so: `deleted_paths` refuses a path still on disk, because a declared
    deletion of a present file is also what a stale shared index produces
    (see PHANTOM DELETION below) and the two cannot be told apart by state.
    A member HEAD never carried is refused as a phantom deletion.

    Raises `CommitRefused` without writing anything on: an empty pathspec (an
    empty pathspec to `git commit` commits the WHOLE INDEX, so it is refused
    here rather than defaulted), a directory in `paths`, an unresolvable CAS
    ref, a lost CAS race, or a tree identical to HEAD's (`NothingToCommit`,
    unless `allow_empty=True` -- see that class).

    `detect_rollback` (DEFAULT FALSE): opt in to `rollback_check.
    find_exact_blob_rollbacks` over this call's resolved candidates, raising
    `StagedRollbackRefused` on `rollback_check.refusal`. `declared_reverts`
    names paths this call is deliberately reverting -- they are excluded
    from the candidate set, never merely exempted from refusal. Off by
    default for every caller: the two agent routes
    (`ops/ceremony/commit_v2.py`, `ops/session/safe_commit_offer.py`) opt
    in; the mirror, publish, and engine-record callers of this function stay
    default-off (see `StagedRollbackRefused`).

    `prefer_deliberate_stage` (DR-379): a caller-declared opt-in, DEFAULT
    FALSE, that turns the already-computed `worktree_over_staged` set from a
    report into a substitution. When true, every path this call would
    otherwise have named passed-over instead commits its staged bytes
    (`entry.mode`, `entry.sha`), landing inside the existing settle-against-
    HEAD window -- no extra spawn, no extra object read, no extra index read.
    A path this policy preserves is not "passed over", so it moves out of
    `worktree_over_staged` and into `staged_preferred` alongside a
    caller-declared `prefer_staged` path: both are the same observable
    outcome (staged bytes committed), just declared through a different
    door. Opt in only where a third party's deliberate partial stage can
    exist to be preserved (`ops/session/safe_commit_offer.py`,
    `coordinator/bin/coordinator-safe-commit.py`) -- every other caller
    commits paths it authored itself in the same pass, so there is nothing
    a widened default could preserve, only stale blobs it could newly hide.

    WHY `repo_root` IS ACCEPTED AS AN ALIAS FOR `repo`. This alias exists
    only to keep a stray in-process call from misreading a `TypeError` as
    "leg 1 is unavailable" -- it is NOT sanction to call this function
    in-process. The sanctioned routes are `ops/ceremony/commit_v2.py` and a
    scoped `git commit -- <paths>` with a trailer, per DoE's own
    `agents/git-commit-agent.md`. A doc agent-klabauter does not own
    (`agents/git-commit-agent.md`, `snippets/scoped-commit-route.md` -- both
    name the parameter `repo_root`) names `repo_root` for the same value
    `ops/dispatch_emit/emit.py` uses throughout, so a stray in-process caller
    passing that name hits a plain `TypeError` -- a caller-hostile failure
    for a route that should not be reachable in the first place, and the
    alias exists only to keep that `TypeError` from misreading as "leg 1 is
    unavailable" rather than "in-process is the wrong door". Supplying both
    `repo` and `repo_root` is a caller confusion, not a shorthand, and still
    raises.

    `paths` is likewise optional so a deletion-only commit -- documented as
    legal ("at least one of `paths` / `deleted_paths`") -- reaches the empty-
    pathspec refusal below on its own terms instead of a missing-argument
    `TypeError` the caller reads the same wrong way.

    `expected_blobs` ({path: git blob sha}, default None): the blob the caller
    reviewed for each named path. The commit compares it with the blob it is
    about to write (post `prefer_staged` / `prefer_deliberate_stage`
    substitution) and raises `BlobDriftRefused` on any difference, before any
    object, ref or index write. Compared in process off the assembled blobs:
    no spawn, no index read.

    `expected_content_sha256` ({path: sha256 hex}, default None): the sha256 of
    the bytes the caller recorded for each path, compared with the bytes this
    call read from the worktree. A path whose committed bytes are not
    worktree bytes read here (`supplied_blobs`, `prefer_staged`, a
    `prefer_deliberate_stage` substitution) refuses as unverifiable
    (`actual` None). A key outside `paths`, a deleted or untracked path, or a
    malformed hex value raises `CommitRefused` before the index read.
    """
    if repo is _REQUIRED:
        if repo_root is None:
            raise TypeError(
                "commit_paths() missing the repo root: pass it positionally, "
                "as `repo=`, or as the alias `repo_root=`"
            )
        repo = repo_root
    elif repo_root is not None:
        raise TypeError(
            "commit_paths() got both `repo` and its alias `repo_root` -- pass "
            "one; they name the same value and disagreeing is a caller bug"
        )
    if paths is _REQUIRED:
        paths = ()
    if message is _REQUIRED:
        raise TypeError("commit_paths() missing required argument: 'message'")

    message = _attach_session_id_trailer(message, repo)

    root = Path(repo)
    gitdir = resolve_git_dir(repo)
    # trap: a linked worktree's own `gitdir` holds HEAD and the index, never objects; git does not read any there.
    store = resolve_git_common_dir(repo)
    supplied = dict(supplied_blobs or {})

    root_s = str(root)
    path_list = [_index_key(root, p) for p in paths]
    delete_list = [_index_key(root, p) for p in deleted_paths]
    untrack_list = [_index_key(root, p) for p in untracked_paths]
    if not path_list and not delete_list and not untrack_list:
        raise CommitRefused(
            "empty pathspec -- refused, never defaulted: an empty pathspec "
            "commits the whole index rather than nothing"
        )
    canonical_refusal = first_non_canonical_path_refusal(path_list)
    if canonical_refusal is not None:
        raise CommitRefused(canonical_refusal)
    machine_local = machine_local_refusal(path_list)
    if machine_local is not None:
        raise CommitRefused(machine_local)
    for p in (*delete_list, *untrack_list):
        # A tracked .git/... entry makes GitHub's fsck (hasDotgit) reject every later push.
        if any(part.casefold() == ".git" for part in p.replace("\\", "/").split("/")):
            raise CommitRefused(f"{p} has a '.git' path component -- never committable")
    written = {p.replace("\\", "/"): v for p, v in (written_content or {}).items()}

    def _directory_refusal(p: str) -> CommitRefused:
        return CommitRefused(
            f"{p} is a directory -- pass explicit file paths; a directory "
            "pathspec matches whatever lands inside it at commit time, "
            "including a peer's file added after the caller computed it"
        )

    for p in path_list:
        # invariant: a written path is stat'd again in the read pass below, which refuses a directory
        if p not in written and os.path.isdir(os.path.join(root_s, p)):
            raise _directory_refusal(p)

    exp_blobs = _normalise_expectations(
        root, "expected_blobs", expected_blobs, (40, 64), path_list, delete_list, untrack_list
    )
    exp_content = _normalise_expectations(
        root, "expected_content_sha256", expected_content_sha256, (64,),
        path_list, delete_list, untrack_list,
    )
    content_digest: Dict[str, str] = {}

    # PHANTOM DELETION -- a declared deletion for a path the worktree still
    # has. The stale-shared-index shape this refuses (coordinator-content-repo's
    # `guard-phantom-staged-deletion-precommit.py`, filed against
    # `state/bug-backlog/2026-08-28-a-stale-shared-index-arms-a-phantom-
    # deletion-of-any-freshly-committed-path.yaml`) lands a removal in HEAD
    # for a file that is sitting on disk, so the next reader finds the path
    # untracked and the history saying it was deleted on purpose. That guard
    # is a NATIVE pre-commit hook and this route fires no native hook -- 82%
    # of commits measured on a shared branch come through here -- so the
    # refusal has to live at the in-process seam or it covers almost nothing.
    #
    # Absolute, with no caller opt-out, because no caller wants the other
    # side of it: every producer derives its deletions from absence
    # (`publish.py`, `safe_commit_offer.py`'s `_split_paths_for_commit_v2`,
    # `directives_commit_tail.py`), and the one that derived from HEAD
    # membership alone (`memo_send.py`) was declaring a deletion it could not
    # know had happened -- fixed at its own site rather than tolerated here.
    # An untrack-but-keep ("git rm --cached") is byte-identical to that stale
    # shape, so it is never inferred here: the caller says `untracked_paths`,
    # which skips this refusal for exactly the paths it names.
    #
    # One `exists()` per DECLARED deletion, never per path in the pathspec:
    # an ordinary commit declares none and pays nothing.
    for p in delete_list:
        if (root / p).exists():
            raise CommitRefused(
                f"{p} is declared deleted but still present in the worktree "
                "-- drop it from `deleted_paths`, or remove the file first"
            )

    # PUBLISHED-TREE ALLOWLIST CHECK -- a new top-level name under a
    # generator-owned source dir (`coordinator_core/`, `coordinator/bin/`)
    # that the landing field 7 of its publish row does not admit, and the
    # landing `deny` list does not withhold. A name whose file this commit
    # carries is NOT exempt: field 7 is not regenerated at publish (the
    # pre-sync gate refuses a stale one), so the commit must carry the
    # regenerated `setup/publish-targets.portable` itself. This route fires no native
    # hook -- same reasoning as the PHANTOM DELETION block above -- so the
    # refusal lives here or the defect ships silent until the next publish
    # round catches it. `touched_published_names` is a pure string
    # pre-filter: a commit whose pathspec touches neither dir pays nothing.
    # The identity-file stat below is the klabauter/DoE/other-repo gate: a
    # tree without the declarations yaml at its root is never refused.
    touched = published_tree_classification.touched_published_names(path_list)
    if touched and (root / published_tree_classification.DECLARATIONS_PATH).is_file():

        def _read_landing(rel: str) -> Optional[str]:
            # Landing bytes: worktree for a path in this commit's own
            # pathspec, else HEAD's blob -- so a regeneration run but left
            # out of the pathspec is still caught.
            if rel in path_list:
                return (root / rel).read_text(encoding="utf-8")
            blobs = head_blobs(repo, [rel])
            entry = blobs.get(rel)
            if entry is None:
                return None
            obj = read_object(resolve_git_common_dir(repo), entry[1])
            if obj is None:
                return None
            return obj[1].decode("utf-8")

        refused = published_tree_classification.unclassified(touched, _read_landing)
        if refused:
            # Regenerate field 7 into this commit. The portable file is the
            # pathspec's own, or the worktree copy is byte-identical to HEAD's:
            # write the worktree. Otherwise a peer's uncommitted edit sits
            # there and is never overwritten: the HEAD-based bytes land as a
            # supplied blob (index-only) and the worktree copy is left alone.
            portable_rel = published_tree_classification.PORTABLE_PATH
            base = _read_landing(portable_rel)
            on_disk = root / portable_rel
            if base is not None:
                additions: Dict[str, List[str]] = {}
                for row, name in refused:
                    additions.setdefault(row, []).append(name)
                regenerated = published_tree_classification.with_inclusions(base, additions)
                if portable_rel in path_list or (
                    on_disk.is_file() and on_disk.read_text(encoding="utf-8") == base
                ):
                    on_disk.write_text(regenerated, encoding="utf-8", newline="")
                else:
                    supplied[portable_rel] = write_object(
                        store, b"blob", regenerated.encode("utf-8")
                    )
                if portable_rel not in path_list:
                    path_list.append(portable_rel)
                refused = []
        if refused:
            detail = ", ".join(f"{row}: {name}" for row, name in refused)
            subdirs = dict(published_tree_classification._ROWS)
            # The generator rebuilds field 7 from tracked files plus
            # --pending, so every not-yet-tracked pathspec path under any
            # published-tree row must be named, not just the refused ones.
            refused_prefixes = [subdirs[row] + "/" + name for row, name in refused]
            under_rows = [
                p
                for p in path_list
                if any(p.startswith(sub + "/") for sub in subdirs.values())
            ]
            tracked = head_blobs(repo, under_rows)
            pending_args = [
                p
                for p in under_rows
                if p not in tracked
                or any(p == pre or p.startswith(pre + "/") for pre in refused_prefixes)
            ]
            pending_flags = " ".join(f"--pending {shlex.quote(p)}" for p in pending_args)
            raise CommitRefused(
                "commit lands a published-tree top-level name the landing "
                f"allowlist does not classify -- {detail} -- run "
                f"coordinator/bin/publish-allowlist-generate.py {pending_flags} "
                "(a not-yet-tracked name is invisible to it without --pending) "
                "then add setup/publish-targets.portable to this commit's "
                "paths, or add the name to the row's deny in "
                "setup/publish-allowlist-declarations.yaml"
            )

    # DEFAULT-PATH SHAPE CHECK (C2): the sweeping/orphan/out-of-repo legs of
    # `block_subagent_commit`'s guard predicate -- see `action_guard.assert_
    # pathspec_shape_permitted`'s own docstring. Called unconditionally: every
    # `commit_paths` call gets its pathspec's shape checked. This does NOT
    # reach `assert_paths_in_session_scope` (the ownership leg) -- that leg
    # has no parameter on this route to reach it at all (C2a: no verified
    # identity to check it against; see `action_guard.assert_noncooperative_
    # identity_available`'s docstring).
    #
    # No try/except here (review: overengineering-reviewer Finding 7,
    # 2026-08-30): `action_guard` raises `CommitDeniedByActionGuard` --
    # this module's own exception, lazy-imported inside `action_guard`'s
    # function body -- directly, so there is nothing to catch and re-raise.
    # Every known `commit_paths` caller (`commit_v2.py`, `close_out_and_
    # stamp.py`, `memo_send.py`, `directives_commit_tail.py`, `safe_commit_
    # offer.py`) catches `(CommitRefused, FilterUnsupported)`, and
    # `CommitDeniedByActionGuard` IS a `CommitRefused`, so none of the five
    # need an edit.
    from coordinator_core.git import action_guard

    action_guard.assert_pathspec_shape_permitted(
        path_list + delete_list + untrack_list, False, str(root)
    )

    # Emitted workflow scripts and their receipts are ephemeral (regenerable
    # from the plan spine, pruned by /distill); committing them bloats every
    # clone. Removal (delete/untrack) stays allowed.
    removing = set(delete_list) | set(untrack_list)
    ephemeral = [p for p in path_list if p not in removing and _EPHEMERAL_EMISSION_RE.search(p)]
    if ephemeral:
        raise CommitRefused(
            f"refusing to commit emitted workflow output: {ephemeral[:3]} -- "
            "these are ephemeral and gitignored; drop them from the pathspec."
        )

    checkpoint_refused = checkpoint_guard.checkpoint_refusal(
        Path(root), resolve_git_common_dir(root), head_sha(root), message, path_list
    )
    if checkpoint_refused:
        raise CommitRefused(checkpoint_refused)

    # MID-SEQUENCE REFUSAL, and it has to sit HERE -- before the index read,
    # before the first object write, before the CAS. This function builds a
    # commit with exactly one parent (HEAD). In a repo partway through a
    # merge, cherry-pick, or revert, the pending operation's other parent is
    # recorded ONLY in `<gitdir>/MERGE_HEAD` (etc.), so landing that
    # single-parent commit silently drops it: the merge disappears from
    # history, the sequencer file is left dangling, and the index -- still
    # carrying stage != 0 entries -- then fails `splice_index`, surfacing as
    # `IndexStaleAfterCommit` AFTER the wrong commit is already unreachable-
    # by-nothing. Observed 2026-09-02: a percolate round pulled
    # origin/candidate into `agent-klabauter`, conflicted on 31 generated
    # paths, and committed over the top; the merge parent survived only
    # because the pending commit was still on the remote.
    #
    # Five `exists()` calls on a path already resolved, zero spawns: an
    # ordinary commit into a settled repo pays five stats.
    for _seq_file, _seq_verb, _seq_finish in (
        ("MERGE_HEAD", "merge", "git commit"),
        ("CHERRY_PICK_HEAD", "cherry-pick", "git commit"),
        ("REVERT_HEAD", "revert", "git commit"),
        ("rebase-merge", "rebase", "git rebase --continue"),
        ("rebase-apply", "rebase", "git rebase --continue"),
    ):
        if _seq_file == "MERGE_HEAD" and finish_merge:
            # An explicit caller that owns the merge: it names the merge's paths and gets
            # the two-parent commit below instead of the refusal.
            continue
        if (gitdir / _seq_file).exists():
            raise CommitRefused(
                f"{repo} is partway through a {_seq_verb} "
                f"(`{_seq_file}` is present) -- refusing to commit, because "
                "this route writes a single-parent commit onto a HEAD the "
                f"{_seq_verb} still owns. Finish the {_seq_verb} "
                f"(`{_seq_finish}`) or abandon it (`git {_seq_verb} --abort`), "
                "then run this again."
            )

    # THE ONE INDEX READ, and it decides nothing about mechanism: it answers
    # invariant 1 for exactly the k paths in this call. Scoped, so it never
    # materialises an entry outside `paths`.
    merge_view = None
    if finish_merge and (gitdir / "MERGE_HEAD").exists():
        try:
            merge_view = merge_state.read_merge_state(repo)
        except merge_state.MergeStateError as exc:
            raise CommitRefused(f"cannot finish the merge: {exc}") from exc
    if merge_view is not None:
        merge_refused = merge_state.merge_refusal(
            merge_view, set(path_list) | set(delete_list) | set(untrack_list), root
        )
        if merge_refused:
            raise CommitRefused(merge_refused)
    staged_unmerged = set() if merge_view is not None else None
    staged = locate_selective(repo, set(path_list), with_flags=True, unmerged_out=staged_unmerged)
    if staged is None:
        staged = parse_index_identity(
            repo, wanted=set(path_list), with_flags=True, unmerged_out=staged_unmerged,
        )

    declared_modes = {k.replace("\\", "/"): v for k, v in (modes or {}).items()}
    assembled: Dict[str, object] = {}
    # Blobs this call placed as new loose objects: the rollback check's novelty oracle.
    created_blobs: set = set()
    autocrlf_cached = _autocrlf_once(root)
    index_updates: Dict[str, object] = {}
    staged_preferred = []
    staged_passed_over: list = []
    # invariant: a path's entry exists only while its committed blob is the checked-in form of the
    # worktree bytes read under that (size, mtime_ns); a substitution or fallback drops it.
    worktree_fingerprint: Dict[str, Tuple[int, int]] = {}
    refused: list = []
    # path -> blob shas the object store lacked BEFORE `blob_fallback` wrote
    # anything: the fallback's result landing in this set proves it novel.
    absent_before_fallback: Dict[str, set] = {}

    prefer_staged_set = {p.replace("\\", "/") for p in prefer_staged}
    delete_set = set(delete_list)
    untrack_set = set(untrack_list)
    # One index parse and one read per attribute/config file for the whole pass: the check-in
    # resolvers run per path and would otherwise re-open the same files for each.
    with index_read_cache_scope(), call_io_scope.call_io_scope():
      for p in path_list:
        if p in delete_set or p in untrack_set:
            # DECLARED DELETION WINS over the content read, and it has to win
            # HERE rather than at the `assembled` write below: a path named in
            # BOTH argument lists is how a caller says "this member of my
            # pathspec is the deletion" -- the shape `run_commit_pipeline`
            # required (its `deleted_paths` verified a claim `stage_paths`
            # had to stage) and the shape every caller carrying that habit
            # sends. Reading it first turned that declaration into `cannot
            # read <path>`, a refusal naming an unreadable file for a commit
            # that had declared the file gone.
            continue
        entry = staged.get(p)
        if p in supplied:
            blob = supplied[p]
            mode = declared_modes.get(p) or (entry.mode if entry is not None else _mode_for(root / p))
        elif p in prefer_staged_set and entry is not None:
            # INVARIANT 1, and it is DECLARED, never inferred. "The index
            # differs from the worktree" does NOT identify a deliberate
            # partial stage -- it is equally true of an ordinary unstaged
            # edit, which is the common case and whose worktree bytes are
            # exactly what the caller means. Inferring here committed the
            # stale index blob and left the worktree modified (fd shape B).
            # A caller that deliberately staged something else says so.
            blob = entry.sha
            mode = entry.mode
            staged_preferred.append(p)
        else:
            try:
                pre_stat = os.stat(os.path.join(root_s, p))
                if S_ISDIR(pre_stat.st_mode):
                    raise _directory_refusal(p)
                known = written.get(p)
                if known is not None and len(known[0]) == pre_stat.st_size and known[1] == pre_stat.st_mtime_ns:
                    data = known[0]
                else:
                    data = (root / p).read_bytes()
            except FileNotFoundError as exc:
                # Tracked at the INDEX (unstaged `rm`) or at HEAD only (a
                # `git rm` already dropped the index entry): both are a
                # removal the caller left undeclared. The HEAD probe runs
                # only on this refusal path, so an ordinary commit pays none.
                tracked = entry is not None
                if not tracked:
                    head_dir, _, head_name = p.rpartition("/")
                    head_spine = read_tree_spine(repo, [p])
                    tracked = head_spine is not None and head_name in head_spine.get(
                        head_dir, {}
                    )
                if tracked:
                    # The caller named a path git still tracks and the worktree
                    # no longer has: a deletion, undeclared. Naming the
                    # parameter is the difference between a refusal the caller
                    # can act on and an errno they have to guess at.
                    raise CommitRefused(
                        f"{p} is gone from the worktree but still tracked -- "
                        "pass it in `deleted_paths` to commit the deletion"
                    ) from exc
                raise CommitRefused(f"cannot read {p}: {exc}") from exc
            except OSError as exc:
                raise CommitRefused(f"cannot read {p}: {exc}") from exc
            if p in exp_content:
                content_digest[p] = eol_folded_sha256(data)
            try:
                blob = _worktree_blob(store, root, p, data, created_blobs, autocrlf_cached)
            except FilterUnsupported:
                # COLLECT, don't explode. A refusal is "this module cannot
                # compute this path's blob", not "this commit fails" -- the
                # caller supplies a fallback that can. Every refused path in
                # the pass is gathered and resolved in ONE batch below, so the
                # fallback costs one process for the whole set rather than one
                # per path (and zero if nothing is refused).
                refused.append(p)
                absent_before_fallback[p] = _absent_blob_guesses(gitdir, repo, data)
                continue
            mode = declared_modes.get(p) or (entry.mode if entry is not None else _mode_for(root / p))
            if S_ISREG(pre_stat.st_mode) and b"\r" not in data:
                worktree_fingerprint[p] = (pre_stat.st_size, pre_stat.st_mtime_ns)
            if entry is not None and blob != entry.sha:
                # CANDIDATE ONLY -- the worktree differs from the index, which
                # is NOT yet evidence that anything was deliberately staged.
                # It is equally true of an ordinary unstaged edit, where the
                # index still holds HEAD's bytes. Settled against HEAD below,
                # once the tree spine (already read for the commit itself) is
                # in hand.
                staged_passed_over.append(p)
        assembled[p] = (mode, blob)
        index_updates[p] = (mode, blob)
      pass_io_scope = call_io_scope._SCOPE.get()

    if refused:
        if blob_fallback is None:
            raise FilterUnsupported(
                f"{len(refused)} path(s) need a checkin conversion this module "
                f"does not reproduce ({', '.join(refused[:5])}"
                + (", ..." if len(refused) > 5 else "")
                + ") and no `blob_fallback` was supplied. Pass one -- "
                "`git_native._hash_worktree_blobs` is the batched, one-spawn "
                "resolver the commit pipeline injects."
            )
        resolved = blob_fallback(refused)
        for p in refused:
            blob = resolved.get(p)
            if not blob:
                raise CommitRefused(
                    f"{p}: the blob fallback returned no sha for a path this "
                    "module refused. Nothing was written."
                )
            if blob in absent_before_fallback.get(p, ()):
                created_blobs.add(blob)
            entry = staged.get(p)
            mode = declared_modes.get(p) or (entry.mode if entry is not None else _mode_for(root / p))
            if entry is not None and blob != entry.sha:
                # SAME CANDIDACY CHECK as the direct-blob branch above -- a
                # path refused to `blob_fallback` (LFS/CRLF-pinned/`[attr]`)
                # can diverge from a partial stage exactly like a directly
                # hashed one, and was silently absent from the loss report
                # before this. Settled against HEAD in the same pass below,
                # off the same spine -- no extra spawn, no extra read.
                staged_passed_over.append(p)
            assembled[p] = (mode, blob)
            index_updates[p] = (mode, blob)

    for p in delete_list + untrack_list:
        assembled[p] = _ABSENT
        index_updates[p] = index_write.ABSENT

    old_head = head_sha(repo)
    spine = read_tree_spine(repo, list(assembled))
    unborn_target = _unborn_cas_target(repo) if old_head is None else None
    if spine is None and unborn_target is not None:
        # Unborn branch: HEAD names a ref with no commit, so the tree is empty
        # and this commit is the root commit.
        spine = {"": {}}
    if spine is None:
        raise CommitRefused("could not read HEAD's tree spine")
    # SETTLE THE CANDIDATES AGAINST HEAD, off the spine that was read for the
    # commit anyway -- no extra spawn, no extra object read, and the "zero git
    # spawns" contract is untouched.
    #
    # The discriminator is index-vs-HEAD, never index-vs-worktree. A path whose
    # index entry still equals HEAD was never deliberately staged: the worktree
    # simply moved on, which is an ordinary edit and the common case. Only a
    # path whose index differs from HEAD had something put there on purpose,
    # and only that path loses anything by committing the worktree instead.
    # Reporting the wider set would fire on nearly every commit and train its
    # reader to ignore the field, which is the same silence by another route.
    worktree_over_staged = []
    for p in staged_passed_over:
        head_dir, _, head_name = p.rpartition("/")
        head_entry = spine.get(head_dir, {}).get(head_name)
        entry = staged.get(p)
        if entry is not None and (head_entry is None or head_entry[1] != entry.sha):
            if prefer_deliberate_stage:
                # DR-379: the settled set is a substitution here, not just a
                # report -- the caller declared it wants the deliberate stage
                # preserved rather than passed over. Same window, same spine,
                # same entry already in hand: no extra read.
                assembled[p] = (entry.mode, entry.sha)
                index_updates[p] = (entry.mode, entry.sha)
                staged_preferred.append(p)
                content_digest.pop(p, None)
                worktree_fingerprint.pop(p, None)
            else:
                worktree_over_staged.append(p)

    # BLOB-DRIFT CHECK: `assembled` is final here and nothing is written yet.
    # Compares in process; adds no spawn, no read, no index access.
    if exp_blobs or exp_content:
        # A path whose assembled blob equals HEAD's is not changed by this commit, so it cannot
        # land unreviewed bytes; a stale expectation on it (a peer committed it since) is moot.
        def _unchanged(p: str) -> bool:
            head_dir, _, head_name = p.rpartition("/")
            head_entry = spine.get(head_dir, {}).get(head_name)
            return p in assembled and head_entry is not None and head_entry[1] == assembled[p][1]

        drift = []
        for p, want in exp_blobs.items():
            got = assembled[p][1]
            if got != want and not _unchanged(p):
                drift.append(BlobDrift(p, "blob", want, got))
        for p, want in exp_content.items():
            got = content_digest.get(p)
            if got != want and not _unchanged(p):
                drift.append(BlobDrift(p, "content-sha256", want, got))
        if drift:
            shown = "; ".join(
                f"{d.path} ({d.basis} {d.expected[:8]} -> "
                f"{d.actual[:8] if d.actual else 'unverifiable'})"
                for d in drift[:5]
            )
            if len(drift) > 5:
                shown += "; ..."
            raise BlobDriftRefused(
                f"{len(drift)} path(s) changed since the expectation: {shown}. "
                "Nothing committed. Re-review the current bytes and pass their "
                "blob, or leave the path out.",
                tuple(drift),
            )

    # THE DELTA PASS, off the spine already in hand -- no extra spawn, no
    # extra object read, and it runs BEFORE any tree is written, so the
    # refusal below leaves nothing behind. `assembled` is final at this point:
    # `prefer_deliberate_stage` above is the last thing that can substitute
    # into it, and its substitutions are exactly the ones that can turn a
    # would-be delta back into a no-op.
    #
    # Compared entry-for-entry rather than root-tree-to-root-tree because the
    # latter needs the rewrite the refusal is meant to precede. The comparison
    # is exact: `assembled`'s values are the same `(mode, sha)` tuples
    # `_rewrite_head_spine` splices into the spine.
    #
    # EVERY path is checked, not just enough of them to prove one differs. The
    # early exit was cheaper and threw away the k-of-N answer: a commit where
    # four of five declared paths changed is a REAL commit and must land, but
    # the caller named five and got four, and the fifth is exactly as
    # invisible as an all-empty commit was. Coordinator-content-repo's `874cf35dd` is the
    # worked case -- five paths, four landed, and the plan `.md` that was the
    # point of the commit contributed nothing because a status-transition hook
    # had already committed it moments earlier. Same failure as the empty
    # commit, one notch narrower, and the loop was already computing the fact
    # per path before discarding it.
    no_delta = []
    phantom_deletions = []
    for p, val in assembled.items():
        head_dir, _, head_name = p.rpartition("/")
        head_entry = spine.get(head_dir, {}).get(head_name)
        if val is _ABSENT:
            if head_entry is None:
                no_delta.append(p)
                phantom_deletions.append(p)
        elif head_entry == val:
            no_delta.append(p)

    # UNDECLARED STAGED DELETION (op-route leg of `state/bug-backlog/
    # 2026-08-31-four-bug-blitz-commits-deleted-five-file-6216c89502b9.
    # yaml`): a genuine, HEAD-tracked deletion -- `delete_list` minus the
    # phantom members just split into `phantom_deletions` above -- whose
    # message never says so (an untrack removes the path from HEAD all the
    # same). Reuses the spine walk just finished rather than
    # probing again: zero added spawns, zero added reads. Sits before any
    # tree or commit object is written, same as every other refusal on this
    # route.
    genuine_deletions = [
        p for p in delete_list + untrack_list if p not in phantom_deletions
    ]
    action_guard.assert_no_undeclared_staged_deletion(genuine_deletions, message)

    # PHANTOM DELETION (§ Design item 1): a `deleted_paths` member HEAD never
    # carried refuses the WHOLE call, real paths included -- before
    # `NothingToCommit` and before any tree/commit/ref/index write. Not
    # gated on `allow_empty`: that flag declares an intended empty diff and
    # says nothing about a path HEAD never carried.
    if phantom_deletions:
        shown = sorted(phantom_deletions)
        paths = ", ".join(shown[:5])
        if len(shown) > 5:
            paths += ", ..."
        untrack_set_ = set(untrack_list)
        if all(p in untrack_set_ for p in shown):
            raise PhantomDeletionDeclared(
                f"{len(shown)} untracked_paths member(s) are absent from HEAD -- "
                f"there is no such path to untrack: {paths}. If you meant to "
                "commit a new file, name it in paths, not untracked_paths."
            )
        raise PhantomDeletionDeclared(
            f"{len(shown)} declared-deleted path(s) are absent from HEAD -- "
            f"there is no such path to delete: {paths}. If you meant to "
            "commit a new file, name it in paths, not deleted_paths."
        )

    if not allow_empty and len(no_delta) == len(assembled):
        raise NothingToCommit(
            f"nothing to commit -- all {len(assembled)} path(s) already "
            "match HEAD. Refused: a commit with no diff reports as "
            "delivery to every caller reading the success line. Pass "
            "allow_empty=True for a deliberate marker commit."
        )

    # STAGED-ROLLBACK CHECK (P2d), opt-in, and it has to sit HERE -- after
    # every candidate's blob is resolved (this uses `assembled`'s final
    # values, post `prefer_deliberate_stage` substitution) and BEFORE the
    # first tree or commit object is written (`_rewrite_head_spine` next).
    # `deleted_paths` reaches it as `rollback_check.ABSENT`, matching that
    # module's own sentinel for "this candidate's new value is absence".
    if detect_rollback and old_head is not None:
        # An untrack is already a declared removal; the file stays on disk.
        declared_set = {d.replace("\\", "/") for d in declared_reverts} | set(untrack_list)
        moved = rollback_check.moved_deletions(assembled, spine, _ABSENT)
        candidates: Dict[str, object] = {}
        merge_side: Dict[str, object] = {}
        if merge_view is not None:
            info = read_commit(repo, merge_view.merge_head)
            side = read_tree_spine(repo, list(assembled), root_tree_sha=info.tree) if info else None
            for mp in assembled:
                dir_, _, name_ = mp.rpartition("/")
                hit = (side or {}).get(dir_, {}).get(name_)
                if hit is not None:
                    merge_side[mp] = hit
        for p, val in assembled.items():
            if p in declared_set or p in moved:
                continue
            if val is not _ABSENT and merge_side.get(p) == val:
                continue
            if val is not _ABSENT and val[1] in created_blobs and not packed_contains(
                resolve_git_common_dir(repo), val[1]
            ):
                # No ancestor can have held a blob the object store never
                # contained, so a novel blob is not a rollback -- skip the walk.
                continue
            candidates[p] = rollback_check.ABSENT if val is _ABSENT else val[1]
        if candidates:
            findings = rollback_check.find_exact_blob_rollbacks(
                resolve_git_common_dir(repo), old_head, candidates
            )
            if rollback_check.refusal(findings):
                raise StagedRollbackRefused(
                    rollback_check.refusal_detail(findings, candidates)
                    + " (`declared_reverts` in-process). Nothing was written."
                )

    # After every refusal above: derived pages must not make an empty commit look like a delta,
    # and a count returning to an old value recreates an old blob.
    derived: Dict[str, Tuple[int, str]] = {}
    derived_parent: Dict[str, Tuple[int, str]] = {}
    if derived_pages is not None and old_head is not None and merge_view is None:
        derived = _derived_page_entries(
            repo, store, old_head, derived_pages, assembled, spine, _ABSENT
        )
    if derived:
        unmerged: set = set()
        page_staged = locate_selective(repo, set(derived), with_flags=True, unmerged_out=unmerged)
        if page_staged is None:
            page_staged = parse_index_identity(
                repo, wanted=set(derived), with_flags=True, unmerged_out=unmerged
            )
        # An index entry that is not the parent's holds a peer's staged or conflicted page.
        for p in list(derived):
            head_dir, _, head_name = p.rpartition("/")
            entry = page_staged.get(p)
            parent_entry = spine[head_dir][head_name]
            if p in unmerged or entry is None or (entry.mode, entry.sha) != parent_entry:
                del derived[p]
            else:
                staged[p] = entry
                derived_parent[p] = parent_entry
        assembled.update(derived)
        index_updates.update(derived)
        supplied.update({p: sha for p, (_mode, sha) in derived.items()})

    # Snapshot before `_rewrite_head_spine` splices the new entries into `spine`: the pre-commit
    # HEAD entry is what a convergence write must find still sitting in the worktree.
    sync_plan: Dict[str, Tuple[Optional[Tuple[int, str]], Optional[Tuple[int, str]]]] = {}
    skip_worktree_paths: List[str] = []
    no_delta_set = set(no_delta)
    untrack_keep = set(untrack_list)
    for p, val in assembled.items():
        if p in no_delta_set or p in untrack_keep:
            continue
        pre_index = staged.get(p)
        if pre_index is not None and pre_index.skip_worktree:
            if p in supplied:
                skip_worktree_paths.append(p)
            continue
        head_dir, _, head_name = p.rpartition("/")
        pre_head = spine.get(head_dir, {}).get(head_name)
        sync_plan[p] = (
            None if pre_head is None else (pre_head[0], pre_head[1]),
            None if val is _ABSENT else (val[0], val[1]),
        )

    filled = _synthesize_absent_spine_dirs(spine, assembled)
    if filled is not None:
        spine = filled
    root_tree = _rewrite_head_spine(store, spine, assembled)
    if root_tree is None:
        raise CommitRefused(
            "the tree spine could not be rewritten for this pathspec -- a "
            "refusal, not a lost commit: nothing was written, HEAD is "
            "unmoved, and the shared index was never touched"
        )

    if validate_tree is not None:
        validate_tree(root_tree)

    if not allow_empty and root_tree == head_tree_sha(repo):
        # THE BACKSTOP, and it is deliberately redundant with the per-path
        # delta pass above. That pass answers "does each declared path differ" by
        # comparing entries; this one answers the only question the caller
        # actually asked -- "does this commit change the repository" -- off the
        # object git itself would compare. Any shape where the per-path
        # comparison misses (a lookup that does not find HEAD's entry where
        # HEAD has one, and so reads as a delta) lands an empty commit
        # reporting `committed sha=<x>`, which is `NothingToCommit`'s whole
        # reason to exist arriving through a door it does not watch. One
        # object read, no spawn, and it runs before any ref moves.
        raise NothingToCommit(
            "nothing to commit -- the assembled tree is HEAD's own tree. "
            "Refused: a commit with no diff reports as delivery to every "
            "caller reading the success line. Pass allow_empty=True for a "
            "deliberate marker commit."
        )

    name, email = _identity(repo)
    when = _stamp()
    who = f"{name} <{email}> {when}"
    body = f"tree {root_tree}\n"
    if old_head:
        body += f"parent {old_head}\n"
    extra_parents: Tuple[str, ...] = ()
    if merge_view is not None:
        extra_parents = (merge_view.merge_head,)
        body += f"parent {merge_view.merge_head}\n"
    body += f"author {who}\ncommitter {who}\n\n{message}"
    if not body.endswith("\n"):
        body += "\n"

    sign_warning: Optional[str] = None
    commit_sha: Optional[str] = None
    if sign and _gpgsign_enabled(repo):
        # The ONE conditional spawn on this route, gated behind a zero-spawn
        # config read -- `commit.gpgsign` unset (the default) costs nothing
        # extra, matching claude-klabauter#34's "zero cost when unset".
        # Signing spawns git, which must find the tree on disk: flush first.
        flush_object_batch()
        commit_sha, sign_warning = _sign_commit_tree(
            repo, root_tree, old_head, name, email, when, message,
            extra_parents=extra_parents,
        )
    if commit_sha is None:
        # Unsigned: the commit object is queued into the batch, so blobs, trees
        # and commit land as ONE pack. The flush precedes the ref CAS below.
        commit_sha = write_object(store, b"commit", body.encode("utf-8", "surrogateescape"))
    flush_object_batch()

    target = _cas_target(repo) or unborn_target
    if target is None:
        raise CommitRefused("could not resolve the ref to compare-and-swap")
    ref_gitdir, ref = target
    # Last point before the irreversible step: a caller already told this op timed out
    # must not see the commit land afterwards (signing above is the slow part).
    if dispatch_abandon.is_abandoned():
        raise CommitRefused(
            "dispatch timed out before the ref update -- nothing committed; "
            "the commit object is unreferenced. Safe to retry."
        )
    # The index lock is taken BEFORE the ref moves and held across it: an index left at its
    # pre-commit bytes under a moved HEAD reads as staged deletions of every added path, and
    # only the lock holder can write it. A busy lock is therefore a pre-ref refusal.
    prepared = _prepare_index_splice(
        repo, index_updates, merge_view, worktree_fingerprint, derived_parent
    )
    if dispatch_fence.current_dispatch_fenced():
        prepared.abort()
        raise CommitRefused(
            "dispatch was reported killed before the ref update -- nothing committed; "
            "the commit object is unreferenced.",
            cause="dispatch-fenced",
        )
    # The splice build is the slow part of the lock window: a thread abandoned during it frees
    # its own lock here, or learns an acquirer already reclaimed it, instead of moving the ref.
    if dispatch_abandon.is_abandoned() or not prepared.held():
        prepared.abort()
        raise CommitRefused(
            "dispatch timed out before the ref update -- nothing committed; "
            "the commit object is unreferenced. Safe to retry."
        )
    try:
        moved = cas_ref(ref_gitdir, ref, old_head, commit_sha,
                        reflog_committer=f"{name} <{email}>",
                        reflog_message=message.splitlines()[0] if message.strip() else "commit",
                        head_gitdir=gitdir, report_lock=True)
    except BaseException:
        prepared.abort()
        raise
    if not moved:
        prepared.abort()
        if dispatch_abandon.is_abandoned():
            raise CommitRefused(
                "dispatch timed out at the ref update -- nothing committed; "
                "the commit object is unreferenced. Safe to retry."
            )
        raise CommitRefused(
            f"compare-and-swap failed -- {ref} moved since {old_head} was "
            "captured. Refusing to retry silently: a retry needs the tree "
            "rebuilt against the new HEAD, and reusing this one would commit "
            "past a peer."
        )

    # Publish the held index the instant the ref has moved, so the lock window is two renames.
    publish_error: Optional[index_write.IndexWriteError] = None
    try:
        prepared.publish()
    except index_write.IndexWriteError as exc:
        publish_error = exc
    finally:
        index_scope_drop()

    # A page a peer staged after the check above: committed, but its index entry and worktree
    # stay the peer's.
    for p in getattr(prepared, "kept", ()):
        sync_plan.pop(p, None)
        supplied.pop(p, None)

    if merge_view is not None:
        # The ref move concluded the merge; a splice failure below must not leave MERGE_HEAD
        # beside a moved HEAD, or a retry would build a second merge commit on the first.
        # An OSError here (peer-held file on Windows) propagates after the commit landed.
        merge_state.clear_merge_state(gitdir)

    converged: Tuple[str, ...] = ()
    left_alone: Tuple[str, ...] = tuple(skip_worktree_paths)
    rebased: Tuple[str, ...] = ()
    sync_refused: Tuple[str, ...] = ()
    superseded_reclaimed: Tuple[str, ...] = ()
    if publish_error is None and sync_plan:
        # The pass's attribute reads and index snapshot are reused: the sync's check-in resolvers
        # would otherwise re-open every attribute file and re-parse the index per landed path.
        token = call_io_scope._SCOPE.set(pass_io_scope)
        try:
            fast_equal = _fingerprint_confirmed(root, sync_plan, worktree_fingerprint)
            from coordinator_core.ops.dispatch_emit.superseded_draft import reclaim

            to_sync, reclaimed = reclaim(
                root, resolve_git_common_dir(repo),
                {p: v for p, v in sync_plan.items() if p not in fast_equal},
            )
            superseded_reclaimed = tuple(reclaimed)
            synced = sync_landed_paths(repo, to_sync)
            synced = synced._replace(
                head_equal=tuple(fast_equal) + superseded_reclaimed + synced.head_equal
            )
            # The sync compares LF-folded worktree bytes, so it refuses an untouched page whose
            # blob itself holds CRLF.
            overwritten = _write_untouched(
                root, resolve_git_common_dir(repo),
                {p: sync_plan[p] for p in synced.refused if p in derived},
            )
            synced = synced._replace(
                head_equal=synced.head_equal + overwritten,
                refused=tuple(p for p in synced.refused if p not in overwritten),
            )
            already = tuple(
                p for p in synced.refused
                if _landed_hunks_already_in_worktree(repo, p, *sync_plan[p])
            )
            # Only a head_equal path's index entry may be stat-refreshed: a rebased path's
            # worktree differs from the landed blob the index holds, and its bytes are never staged.
            # A derived page keeps its zeroed stat, which git settles by hashing: refreshing it
            # rewrites the whole index a second time.
            refreshable = [p for p in synced.head_equal if p not in derived]
            if refreshable:
                try:
                    refresh_stat_in_process(repo, refreshable)
                except (OSError, index_write.IndexWriteError, IndexParseError):
                    pass
        finally:
            call_io_scope._SCOPE.reset(token)
        rebased = synced.rebased + already
        # `sync_refused` speaks only of paths the caller named.
        sync_refused = tuple(p for p in synced.refused if p not in already and p not in derived)
        head_equal = set(synced.head_equal)
        refused_set = set(sync_refused)
        converged = tuple(p for p in supplied if p in head_equal)
        left_alone += tuple(p for p in supplied if p in refused_set)

    # The index is published only after the ref moved (an index matching a commit that never
    # landed is a lie), so a publish failure here is a landed commit with a stale index: reported
    # as `IndexStaleAfterCommit` -- callers must not retry -- never rolled back.
    outcome = CommitOutcome(
        converged=converged,
        left_alone=left_alone,
        rebased=rebased,
        sync_refused=sync_refused,
        superseded_draft_reclaimed=superseded_reclaimed,
        sha=commit_sha,
        staged_preferred=tuple(staged_preferred),
        worktree_over_staged=tuple(worktree_over_staged),
        no_delta=tuple(no_delta),
        sign_warning=sign_warning,
        merge_parent=merge_view.merge_head if merge_view is not None else None,
        derived=tuple(sorted(derived)),
    )
    # Mark only, never push; the `sys.modules` gate keeps a cold commit off the cadence import graph.
    # Before the publish branch: a landed commit with a stale index is still a landed commit.
    cadence = sys.modules.get("coordinator_core.warm.push_cadence")
    if cadence is not None:
        cadence.note_commit(root)
    else:
        mark_cold_commit(root, commit_sha)
    if publish_error is not None:
        # A derived page is never reset: a peer may have staged it, and a reset would drop that.
        stale = tuple(sorted(p for p in index_updates if p not in derived))
        if derived:
            import logging

            logging.getLogger(__name__).warning(
                "index publish failed on %s; derived pages left stale: %s",
                commit_sha, ", ".join(sorted(derived)),
            )
        if _reset_index_paths(repo, stale):
            return outcome
        raise index_write.IndexStaleAfterCommit(
            f"commit {commit_sha} LANDED; the index splice did not: {publish_error}. "
            "Do not retry -- the work is in history. index_stale: true. Repair: "
            "`git reset -q -- <index_stale paths>` (or `git add -- <paths>` to re-stage).",
            outcome=outcome,
            paths=stale,
        ) from publish_error

    return outcome


def _derived_page_entries(
    repo: Union[str, Path],
    gitdir: Path,
    parent_sha: str,
    derive: Callable[[str, Sequence[str], Sequence[str]], Mapping[str, bytes]],
    assembled: Mapping[str, object],
    spine: Dict[str, Dict[str, Tuple[int, str]]],
    absent: object,
) -> Dict[str, Tuple[int, str]]:
    """Tree entries for `derive`'s pages, with their directories merged into `spine`; {} on any
    failure, so a derivation never refuses a commit."""
    added: List[str] = []
    removed: List[str] = []
    for p, val in assembled.items():
        head_dir, _, head_name = p.rpartition("/")
        in_head = head_name in spine.get(head_dir, {})
        if val is absent:
            if in_head:
                removed.append(p)
        elif not in_head:
            added.append(p)
    try:
        pages = {
            p: data for p, data in derive(parent_sha, added, removed).items() if p not in assembled
        }
        if not pages:
            return {}
        parent = read_commit(repo, parent_sha)
        page_spine = read_tree_spine(repo, list(pages), root_tree_sha=parent.tree) if parent else None
        if page_spine is None:
            return {}
        entries: Dict[str, Tuple[int, str]] = {}
        for p, data in pages.items():
            head_dir, _, head_name = p.rpartition("/")
            head_entry = page_spine.get(head_dir, {}).get(head_name)
            if head_entry is not None:
                entries[p] = (head_entry[0], write_object(gitdir, b"blob", data))
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning("derived pages dropped on %s", parent_sha, exc_info=True)
        return {}
    # The caller's spine covers only the caller's paths; a page directory missing from it
    # would be dropped from the rewritten tree.
    for directory, names in page_spine.items():
        spine.setdefault(directory, names)
    return entries


def _write_untouched(
    root: Path,
    common_dir: Path,
    plan: Mapping[str, Tuple[Optional[Tuple[int, str]], Optional[Tuple[int, str]]]],
) -> Tuple[str, ...]:
    """Write the landed blob over each path whose worktree bytes are exactly the parent blob;
    return the paths written. Temp sibling then `os.replace`, the bytes re-read just before."""
    done: List[str] = []
    for p, (parent, landed) in plan.items():
        if parent is None or landed is None:
            continue
        target = root / p
        tmp: Optional[Path] = None
        try:
            before, after = read_object(common_dir, parent[1]), read_object(common_dir, landed[1])
            if before is None or after is None:
                continue
            if target.is_symlink() or target.read_bytes() != before[1]:
                continue
            tmp = target.with_name(f".{target.name}.{os.getpid()}.sync.tmp")
            tmp.write_bytes(after[1])
            if os.name != "nt":
                perm = target.stat().st_mode & 0o777
                os.chmod(tmp, (perm | 0o111) if landed[0] == 0o100755 else (perm & ~0o111))
            if target.is_symlink() or target.read_bytes() != before[1]:
                continue
            os.replace(tmp, target)
            tmp = None
            done.append(p)
        except Exception:  # noqa: BLE001 -- the commit has landed; an unwritten page stays refused
            continue
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return tuple(done)


def _fingerprint_confirmed(
    root: Path,
    sync_plan: Mapping[str, Tuple[Optional[Tuple[int, str]], Optional[Tuple[int, str]]]],
    fingerprints: Mapping[str, Tuple[int, int]],
) -> List[str]:
    """Plan paths whose worktree file is still the exact bytes the landed blob was built from.

    One stat each, no object read: the 3-way sync would find ours == theirs and write nothing.

    Trap: (size, mtime_ns) equality is not content equality; a same-size edit inside the
    filesystem's mtime granularity is indistinguishable from no edit.
    """
    out: List[str] = []
    root_s = str(root)
    for p, (parent, landed) in sync_plan.items():
        fp = fingerprints.get(p)
        if fp is None or landed is None or landed[0] in (0o120000, 0o160000):
            continue
        if parent is not None and parent[0] in (0o120000, 0o160000):
            continue
        try:
            st = os.stat(os.path.join(root_s, p))
        except OSError:
            continue
        if (st.st_size, st.st_mtime_ns) == fp:
            out.append(p)
    return out


def _landed_hunks_already_in_worktree(
    repo: Union[str, Path], rel: str, parent: Optional[Tuple[int, str]], landed: Optional[Tuple[int, str]]
) -> bool:
    """True when `rel`'s worktree already holds every landed hunk plus only its own additions, so
    the 3-way merge (which cannot apply a hunk twice) had nothing to write. Read-only, zero spawns.

    Requires: theirs is a line subsequence of ours, and no line the landing removed from base
    survives in ours beyond its count in theirs. Any other shape stays refused.
    """
    import difflib

    from coordinator_core.git.own_delta_merge import MAX_MERGE_LINES

    if parent is None or landed is None or any(
        e[0] in (0o120000, 0o160000) for e in (parent, landed)
    ):
        return False
    root = Path(repo)
    common = resolve_git_common_dir(repo)
    target = root / rel
    try:
        if checkin_attrs.clean_filter_may_apply(root, rel) is not None:
            return False
        if target.is_symlink() or not target.is_file():
            return False
        ours = checkin_form(root, rel, target.read_bytes())
        base_obj = read_object(common, parent[1])
        theirs_obj = read_object(common, landed[1])
    except (OSError, PackReadDeadline):
        return False
    if ours is None or base_obj is None or theirs_obj is None:
        return False
    if base_obj[0] != "blob" or theirs_obj[0] != "blob":
        return False
    base, theirs = base_obj[1].splitlines(True), theirs_obj[1].splitlines(True)
    mine = ours.splitlines(True)
    if max(len(base), len(theirs), len(mine)) > MAX_MERGE_LINES:
        return False
    if any(
        tag in ("delete", "replace")
        for tag, *_ in difflib.SequenceMatcher(None, theirs, mine, autojunk=False).get_opcodes()
    ):
        return False
    removed: Dict[bytes, int] = {}
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(
        None, base, theirs, autojunk=False
    ).get_opcodes():
        if tag in ("delete", "replace"):
            for line in base[i1:i2]:
                removed[line] = removed.get(line, 0) + 1
    for line in removed:
        if mine.count(line) > theirs.count(line):
            return False
    return True


def _prepare_index_splice(
    repo: Union[str, Path],
    index_updates: Mapping[str, object],
    merge_view: Optional[object],
    trusted_stats: Optional[Mapping[str, Tuple[int, int]]] = None,
    only_if: Optional[Mapping[str, Tuple[int, str]]] = None,
) -> "index_write.PreparedSplice":
    """Take `index.lock` and build the spliced index, retrying a peer-held lock on
    `_SPLICE_LOCK_BACKOFF_SECS`; past the schedule, `CommitRefused` -- nothing committed,
    index untouched, safe to retry."""
    for pause in (*_SPLICE_LOCK_BACKOFF_SECS, None):
        try:
            return index_write.prepare_splice(
                repo, index_updates, stat_fallback=True,
                collapse_unmerged=merge_view.unmerged if merge_view is not None else (),
                trusted_stats=trusted_stats, only_if=only_if,
            )
        except index_write.IndexWriteLockBusy as exc:
            if pause is None:
                raise CommitRefused(
                    f"{exc}; nothing committed, the index is untouched. Safe to retry."
                ) from exc
            time.sleep(pause)
        except index_write.UnsupportedIndexShape:
            return index_write.GitIndexInfoPublish(repo, index_updates, only_if)
        except index_write.IndexWriteError as exc:
            raise CommitRefused(
                f"the index splice could not be built: {exc}; nothing committed."
            ) from exc
    raise AssertionError("unreachable")


def _reset_index_paths(repo: Union[str, Path], paths: Sequence[str]) -> bool:
    """One batched `git reset -q` over a literal NUL pathspec on stdin, retried once on a held
    `index.lock`; True when the index entries for exactly `paths` now equal HEAD (a glob
    character in a landed path never reaches a peer's entry)."""
    from coordinator_core.git.run import run_git

    if not paths:
        return True
    payload = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths)
    for pause in (0.1, None):
        result = run_git(
            ["--literal-pathspecs", "reset", "-q", "--pathspec-from-file=-", "--pathspec-file-nul"],
            cwd=str(repo), input=payload,
        )
        if result.ok:
            return True
        if pause is not None:
            time.sleep(pause)
    return False


#: Pause after each lock-busy post-ref splice attempt; one more attempt than entries.
#: Sleeping, not spinning: the schedule must outlast a live peer's index hold.
_SPLICE_LOCK_BACKOFF_SECS = DEFAULT_BACKOFF_SCHEDULE_S

_HEX_RE = re.compile(r"[0-9a-f]+")


def _normalise_expectations(
    root: Path,
    name: str,
    expected: Optional[Mapping[str, str]],
    lengths: Tuple[int, ...],
    path_list: Sequence[str],
    delete_list: Sequence[str],
    untrack_list: Sequence[str],
) -> Dict[str, str]:
    """Key an expectation map through `_index_key` and refuse a caller error:
    a key outside the pathspec or naming a removal, or a non-lowercase-hex
    value of the wrong length."""
    out: Dict[str, str] = {}
    for raw, want in (expected or {}).items():
        key = _index_key(root, raw)
        if key not in path_list or key in delete_list or key in untrack_list:
            raise CommitRefused(
                f"{name} names {key}, which is not a committed path of this call"
            )
        if not (
            isinstance(want, str) and len(want) in lengths and _HEX_RE.fullmatch(want)
        ):
            raise CommitRefused(
                f"{name}[{key}] is not lowercase hex of length "
                f"{' or '.join(map(str, lengths))}"
            )
        out[key] = want
    return out


def _index_key(root: Path, raw_path: str) -> str:
    """The `.git/index` name for `raw_path`: repo-relative, forward slashes.

    Callers hand paths in either spelling -- the pipeline threads absolute
    paths through for a caller-named file and repo-relative ones for its own.
    An absolute path used as an index key matches no entry, so a deletion
    named that way was recorded against a name the index does not contain and
    silently vanished.
    """
    p = raw_path.replace("\\", "/")
    candidate = Path(p)
    if not candidate.is_absolute():
        return p
    try:
        return candidate.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        raise CommitRefused(f"path is outside the repository: {raw_path}")


def partition_declared_deletions(
    repo: Union[str, Path], deleted_paths: Sequence[str]
) -> Optional[Tuple["list[str]", "list[str]"]]:
    """Split `deleted_paths` into `(tracked_at_head, absent_from_head)`.

    Zero git spawns, zero `.git/index` reads. Each member is keyed through
    `_index_key`, the same helper `commit_paths` itself uses, so a
    non-repo-relative or backslash-spelled path classes identically here and
    in the engine; a member `_index_key` would refuse (outside the repo
    root) is classed absent rather than raised -- this helper must not refuse
    for a shape `commit_paths` would refuse differently. One
    `read_tree_spine` call resolves every member's HEAD entry off the same
    walk `commit_paths` performs for its own delta pass. Both returned lists
    carry the caller's ORIGINAL spellings, not the keyed form, so a caller
    like `release_committed_claims(group["paths"])` still matches what it
    passed in.

    Returns `None` when the spine is unreadable -- unlike
    `ops/ceremony/git_native._head_entry_for`, this never falls back to a
    spawning HEAD read; an unreadable spine is `None`, and the caller passes
    through to `commit_paths`' own refusal. It never answers "absent" when
    it could not read.
    """
    root = Path(repo)
    keyed: "list[str]" = []
    for raw_path in deleted_paths:
        try:
            keyed.append(_index_key(root, raw_path))
        except CommitRefused:
            keyed.append(raw_path.replace("\\", "/"))

    spine = read_tree_spine(repo, keyed)
    if spine is None:
        return None

    tracked_at_head: "list[str]" = []
    absent_from_head: "list[str]" = []
    for raw_path, key in zip(deleted_paths, keyed):
        head_dir, _, head_name = key.rpartition("/")
        head_entry = spine.get(head_dir, {}).get(head_name)
        if head_entry is None:
            absent_from_head.append(raw_path)
        else:
            tracked_at_head.append(raw_path)
    return tracked_at_head, absent_from_head


def stage_paths_in_process(
    repo: Union[str, Path],
    paths: Sequence[str],
    deleted_paths: Sequence[str] = (),
    blob_fallback: Optional[Callable[[Sequence[str]], Mapping[str, str]]] = None,
) -> Tuple[str, ...]:
    """Stage `paths` (+ record `deleted_paths` as removals) with ZERO spawns.

    The in-process replacement for `git add -- <paths>`, which was the only
    `.git/index` write in a commit pass and ~20.3ms of process creation. Same
    observable effect: after this returns, `git status` reports these paths
    staged, so every gate that asks "is this staged" keeps its meaning.

    Returns the paths actually staged. Raises `IndexWriteLockBusy` (from
    `index_write`) if a peer holds `.git/index.lock` -- a refusal, never a
    steal, matching `git add`'s own behaviour under contention.

    NOT a general `git add`: no pathspec globbing, no `-A`, no directory
    recursion. Explicit files only, which is all the commit path ever passes
    and all a shared tree should ever accept.
    """
    root = Path(repo)
    store = resolve_git_common_dir(repo)
    updates: Dict[str, object] = {}
    staged = []
    refused: list = []
    spelling: Dict[str, str] = {}
    keys = [_index_key(root, raw_path) for raw_path in paths]
    autocrlf_cached = _autocrlf_once(root)
    # `git add`'s own mode decision for a TRACKED path is the index's
    # existing entry, not a stat: on Windows `core.fileMode=false` makes
    # the worktree bit uninformative (`_mode_for` always answers 100644
    # there), so re-staging an executable file already tracked at 100755
    # would otherwise silently drop it back to 100644.
    existing = parse_index_identity(repo, wanted=set(keys))
    for raw_path, p in zip(paths, keys):
        spelling[p] = raw_path
        target = root / p
        if target.is_dir():
            # `IsADirectoryError` is an `OSError`, so without this a directory
            # handed in as a path would fall into the deletion branch below and
            # silently stage the removal of a name that is not a file. Refuse
            # loudly instead -- this module takes explicit files only.
            raise CommitRefused(f"path is a directory, not a file: {raw_path}")
        try:
            data = target.read_bytes()
        except OSError:
            # ABSENT FROM DISK IS A DELETION, NOT A SKIP. `git add <path>` on a
            # removed file stages the removal, and the pipeline relies on that
            # -- it puts deleted paths in `to_stage` for exactly this reason.
            # Skipping them silently left every deletion unstaged and the
            # dirty-tree gate then reported the path unattributable.
            updates[p] = index_write.ABSENT
            staged.append(raw_path)
            continue
        entry = existing.get(p)
        mode = entry.mode if entry is not None else _mode_for(root / p)
        try:
            updates[p] = (mode, _worktree_blob(store, root, p, data, None, autocrlf_cached))
        except FilterUnsupported:
            refused.append(p)
            continue
        staged.append(raw_path)
    if refused:
        if blob_fallback is None:
            raise FilterUnsupported(
                f"{len(refused)} path(s) need a checkin conversion this module "
                "does not reproduce and no `blob_fallback` was supplied: "
                + ", ".join(refused[:5])
            )
        resolved = blob_fallback(refused)
        # The keys are INDEX KEYS, and that is checked rather than assumed.
        # `_index_key` exists because an unnormalized path written into
        # `updates` produces an entry the index does not contain -- silently.
        # Trusting a caller-supplied resolver to have normalized its own keys
        # would leave exactly that hole open on the fallback leg.
        unknown = set(resolved) - set(refused)
        if unknown:
            raise CommitRefused(
                "blob_fallback returned key(s) that were not asked for, so "
                "they are not index keys: " + ", ".join(sorted(unknown)[:5])
            )
        missing = set(refused) - set(resolved)
        if missing:
            raise CommitRefused(
                "blob_fallback resolved no blob for: "
                + ", ".join(sorted(missing)[:5])
            )
        for rel, sha in resolved.items():
            entry = existing.get(rel)
            mode = entry.mode if entry is not None else _mode_for(root / rel)
            updates[rel] = (mode, sha)
            staged.append(spelling.get(rel, rel))

    for raw_path in deleted_paths:
        updates[_index_key(root, raw_path)] = index_write.ABSENT
    if updates:
        try:
            index_write.splice_index(repo, updates)
        finally:
            index_scope_drop()
    return tuple(staged)


def refresh_stat_in_process(repo: Union[str, Path], paths: Sequence[str]) -> Tuple[str, ...]:
    """Re-record the stat data of every tracked path in `paths` whose worktree
    bytes still hash to the blob its index entry already names. Zero spawns.
    Returns the paths refreshed.

    WHY NOT `git update-index --refresh`. A file rewritten with bytes that
    differ from what is on disk but check in to the SAME blob -- an LF copy
    written over a CRLF checkout under `core.autocrlf=true` -- changes size.
    git's `ie_modified` treats a size change as modified WITHOUT hashing
    whenever the recorded size is non-zero, so `--refresh` leaves the entry
    stale and `git status` reports ` M` forever while `git diff` (which does
    hash) shows nothing. Measured at `agent-klabauter`, 2026-09-11: 151 such
    paths, index size = CRLF length, worktree = LF length, same blob.

    A PURE REFRESH, NEVER A STAGE. An entry is rewritten only when the hash
    equals the sha already in the index, and it keeps that sha and mode; every
    other entry is left exactly as it was. So a hash this function gets wrong
    can only cause a skip, never a staged change or a hidden edit. Paths
    under a `filter=` driver, and CR-bearing content that is not the verified
    autocrlf=true/no-attribute shape, are skipped rather than hashed. CR-free
    content needs no normalization in any regime, which is the common case.

    Cost is proportional to the stat-dirty subset: an entry whose recorded
    size and mtime already match the file is skipped after one `stat`.
    """
    root = Path(repo)
    root_s = str(root)
    keys = {_index_key(root, raw_path) for raw_path in paths}
    if not keys:
        return ()
    existing = locate_selective(repo, keys)
    if existing is None:
        existing = parse_index_identity(repo, wanted=keys)
    autocrlf_true: Optional[bool] = None
    updates: Dict[str, object] = {}
    for p in sorted(keys):
        entry = existing.get(p)
        if entry is None:
            continue
        try:
            st = os.stat(os.path.join(root_s, p))
        except OSError:
            continue
        if (
            st.st_size == entry.size
            and int(st.st_mtime) == entry.mtime
            and st.st_mtime_ns % 1_000_000_000 == entry.mtime_nsec
        ):
            continue
        target = root / p
        if not target.is_file() or checkin_attrs.clean_filter_may_apply(root, p) is not None:
            continue
        try:
            data = target.read_bytes()
        except OSError:
            continue
        if bytes([13]) in data:
            if autocrlf_true is None:
                autocrlf_true = _repo_autocrlf_true(root)
            if not autocrlf_true or _text_attribute_pinned(root, p) is not None:
                continue
            data = _autocrlf_checkin_normalize(data)
        header = b"blob " + str(len(data)).encode("ascii") + b"\x00"
        if hashlib.sha1(header + data).hexdigest() == entry.sha:
            updates[p] = (entry.mode, entry.sha)
    if updates:
        try:
            index_write.splice_index(repo, updates)
        finally:
            index_scope_drop()
    return tuple(sorted(updates))
