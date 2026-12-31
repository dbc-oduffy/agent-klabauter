"""
coordinator_core.ops.review_prep — registers ``review.prep``: one in-process call that freezes
a run's whole diff, partitions it into review slices and lists the foreign claims, returning
the ``review-prep-result`` shape of DoE's ``review-stage.schema.json`` plus ``error``.

Composes ``review_freeze_diff.freeze_diff`` and ``review_partition_slices.partition_slices``
in-process (no CLI). The whole diff is frozen under ``slice_prefix``; slices under
``<slice_prefix>-<n>``. Exactly one of ``head`` (committed ``base..head``) / ``worktree=true``.

Foreign claims: declared paths a commit in ``base..head`` (``base..HEAD`` in worktree mode) also
changed, kept only when a live session other than the caller's claims the path
(``claim_index.lookup``). The commit-range read is the one git spawn added over the two ops
composed; it is skipped when ``paths`` is empty.

Peer hunks: ``review_peer_bases.peer_path_bases`` maps a declared path a peer run committed ahead of
this run's own work on it to that peer commit; the whole diff and the partition then take that path
from the mapped base, so the reviewer sees only this run's hunks. The map is stored in the sidecar as
``peer_bases`` (outside ``_STORED_KEYS``) and a stored reply is served only while a fresh map equals
it, which costs one ``git log`` spawn on the served path.

Computes once per ``slice_prefix``: the success sidecar stores the whole reply, and a later call
with the same prefix, base, basis, head and paths reads it back and spawns no git. Concurrent
first callers claim ``<slice_prefix>.review-prep.lock`` with ``O_EXCL``; the loser waits at most
``_LOCK_WAIT_SECS`` for the winner's sidecar, then returns it or a refusal whose ``error`` starts
with ``REVIEW_PREP_BUSY_PREFIX`` for the caller to re-call. No path computes without the lock.
Only a success is stored, so a refusal is recomputed.

The sidecar also stores ``reviewed_sha256`` (repo-relative POSIX product path -> sha256 of the
bytes frozen) beside ``recorded_at``; it feeds terminal_commit's blob-drift check, not serving.
A worktree-mode sidecar also stores ``declared_sha256`` (declared path -> hash, null when absent;
the whole value null when a declared entry is a magic pathspec or directory). A worktree-mode stored
reply is served only when that is a map and every entry still matches the bytes on disk, so a path
that was absent or unchanged at the freeze and written later recomputes, shelving the prior freeze.
Range mode ignores it. Trap: both keys are deliberately outside ``_STORED_KEYS``, so an older sidecar
without them stays readable by ``stored_reply_for_run`` (and recomputes in worktree mode).

Shared files: a worktree-mode run_id prep narrows a declared file that another run (live or halted) also
holds uncommitted hunks of to HEAD plus the run's own hunks (``own_hunk_candidate.candidate``). A path is
dropped only when every hunk is proved foreign and the run journaled none; a tied or unprinted hunk stays frozen, a ``mixed`` hunk
(sharing a changed line with the run's own print) is left out of the view and named, and an unattributable
path is frozen whole. The reply and sidecar carry ``shared_hunks`` ``[{path, owner, outcome}]`` (outside
``_STORED_KEYS``, never in ``foreign_claims``: a sliced foreign claim refuses the review stamp), and a
stored reply is served only while the fresh view map and ``shared_hunks`` equal the stored ones. Outcomes: ``narrowed``,
``mixed``, ``ambiguous``, ``unprinted``, ``dropped``, ``refused``, ``unreadable``, ``deleted``, ``own-journal``,
``stage-split``, ``pre-stage`` and ``inherited``: lines already in the file when the run staged that halted runs of a
departed session recorded (owner: those runs), left out of the frozen view and the landing bytes, never credited to
the run. A pre-stage line no run recorded stays ``pre-stage``.

Shell edits: a worktree-mode run_id prep adds ``unattributed_edits`` ``[{path, hunks: [{lines, text, cut?}], cause}]``
(omitted when empty, outside ``_STORED_KEYS``) for each declared path a run agent wrote from the shell
(``own_edit_recover.shell_writes``) whose delta is missing from the diff in whole or part. The hunks are evidence
only: none joins a view. Such a path is never excluded as bare ``no-delta``, and a prep that would slice nothing
while hunks are unattributed replies with an ``error`` naming them.

Both modes write a write-once pre-review snapshot beside the sidecar (``review.reverify`` refuses a prefix without one):
``<slice_prefix>.pre-review/manifest.json`` (``base``, ``head``, ``recorded_at``, ``paths``, ``files``: product
path -> sha256) and one blob per distinct hash holding the bytes frozen. The reply names the manifest
as ``pre_review_manifest`` (outside ``_STORED_KEYS``, like ``reviewed_sha256``).

With ``run_id`` a file whose shared hunks cannot be attributed leaves review alone: the other files are frozen, the
reply names it under ``left_out`` (``{path, reason, owners}``) and the landing withholds it, so its row stays open. Only
when nothing froze does the reply refuse, naming ``unfrozen_paths``.

With ``run_id`` the handler also adds ``undeclared_edits``: paths dirty now with bytes the run's
``stage-dirt.json`` (``stage_dirt_snapshot``) did not hold, covered by no declared path and held by no
live peer. They join ``paths``, and the reply and sidecar list them as ``undeclared_edits``. A run
whose every declared path is an indexed file with no worktree change made no edit of its own, so it
adopts none: dirt elsewhere is a peer's. The reply also carries ``negative_space``: declared paths the run
never touched (its recorded touches and the stage marker say so), its own list beside ``undeclared_edits``.

``bind_run_id`` (with explicit ``paths``, never with ``run_id`` or ``leg``) binds frozen slices to a halted run:
``review_prep_bind.check_bind`` refuses a path outside the run's declared writes and witnessed add_writes, the
slices freeze under ``run_prep_slice_prefix(bind_run_id, base)`` and ``frozen-bind.json`` is written beside the
run record. ``bind_run_id`` with ``regenerate: true`` delegates to ``review_prep_bind.regenerate`` and freezes nothing.

Optional ``group_index`` / ``group_count`` (both or neither) narrow the reply's ``slices`` to the
one contiguous balanced group at ``group_index`` of ``min(slices, group_count)`` groups, the split
``execute_review._GROUP_SLICES_JS`` applies; every other field is the whole-run reply. Without
them ``slices`` is the full list.

``run_id`` (instead of ``paths``) resolves the declared paths via ``declared_paths_and_held`` (peer-held paths included): the run
manifest's ``review_declared_paths``, plus the leg footprint's ``writes`` only when ``leg`` is true.
``leg`` is explicit because ``leg-footprint.json`` outlives the ledger resume that wrote it, so
presence cannot signal this fire has a leg. A run_id resolving to no path is a refusal naming the
run, never the empty-``paths`` zero-file reply.

Negative-spec: a single-reviewer-ok verdict over product files returns ONE whole-diff slice,
never an empty list; zero product files returns no slices. Empty ``paths`` returns the zero-file
reply (no slices, ``product_files`` 0, no sidecar, lock or git) rather than a refusal. An all-record footprint
answers ``review_skip`` ``records-only`` with no slice, lock or sidecar; one git read names the declared paths
that differ from base in ``changed_declared`` and counts the product ones in ``product_files``. A refusal from either composed op is
returned as ``error`` with no slices, never raised. ``basis`` is ``"worktree"`` in worktree
mode and ``"range"`` in range mode. A group past the last populated one returns no slices; that
is not an error. ``stored_reply_for_run`` reads a run's stored reply back: it never computes, never
spawns git and takes no lock.
"""

from __future__ import annotations

MUTATES = [
    "state/review-trail/diffs/*.diff",
    "state/review-trail/diffs/*.head.sha",
    ".coordinator-local/subagent-share/*/*.review-prep.md",
    ".coordinator-local/subagent-share/*/*.review-prep-ptr.json",
    ".coordinator-local/subagent-share/*/*.review-prep.lock",
    ".coordinator-local/subagent-share/*/*.pre-review/*",
]

import hashlib
import json
import os
import posixpath
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

import yaml

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.frontmatter.primitives import rebuild, split_frontmatter
from coordinator_core.frontmatter.yaml_load import safe_load as _safe_load
from coordinator_core.git import git_state
from coordinator_core.git.content_hash import eol_folded_sha256
from coordinator_core.git.literal_pathspec import git_pathspec, is_magic_pathspec
from coordinator_core.git.run import run_git
from coordinator_core.ipc import register_op
from coordinator_core.ops import review_prep_legs
from coordinator_core.ops.dispatch_emit import own_edit_recover
from coordinator_core.ops.dispatch_emit.record_paths import is_record_path
from coordinator_core.ops.dispatch_emit.run_ownership import LiveRun, blocks, holders_from_held, owns_path
from coordinator_core.ops.pre_review_dir import pre_review_dir
from coordinator_core.ops.review_slice_id import RUN_PREP_PLAN_STEM
from coordinator_core.session import claim_index
from coordinator_core.session.core import resolve_session_id
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.session.touch_record import compute_content_hash

_SHA_RE = re.compile(r"^[0-9a-f]{4,64}$")
_GIT_TIMEOUT_SECS = 5.0

_LAZY_HEAVY = {
    "freeze_diff": ("coordinator_core.ops.review_freeze_diff", "freeze_diff"),
    "partition_slices": ("coordinator_core.ops.review_partition_slices", "partition_slices"),
    "diff_product_files": ("coordinator_core.ops.review_stamp", "product_files"),
}


def _heavy(name: str):
    """The freeze/partition/product-files callable, imported on first use and cached as a module
    global. A module global already set (a test patch) wins; `import review_prep` alone, as
    `stored_reply_for_run` callers do, never loads their closure."""
    got = globals().get(name)
    if got is None:
        import importlib

        module, attr = _LAZY_HEAVY[name]
        got = globals()[name] = getattr(importlib.import_module(module), attr)
    return got


def _file_list(value: Any) -> List[str]:
    """A slice's ``files`` value: always a list of strings; any non-list source yields ``[]``."""
    if not isinstance(value, (list, tuple)):
        return []
    return [f for f in value if isinstance(f, str)]


def __getattr__(name: str):
    if name in _LAZY_HEAVY:
        return _heavy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _fail(message: str) -> dict:
    return {
        "plan_id": "",
        "share_dir": "",
        "verdict": None,
        "basis": "",
        "run_base_sha": "",
        "whole_diff_path": None,
        "replaced_paths": [],
        "product_files": 0,
        "foreign_claims": [],
        "shared_hunks": [],
        "slices": [],
        "whole_diff_sidecars": {"kira": "", "personas": [], "delivery": ""},
        "excluded": [],
        "peer_held": [],
        "review_skip": None,
        "error": message,
    }


#: ``(path, mtime_ns, size) -> parsed frontmatter`` of the last plan read: ``_plan_id`` and the peer-bases
#: lookup read the same plan within one prep. Keyed on the file's stat, so an edited plan is re-read.
#: Holds one entry, so a warm engine never accumulates plans.
_PLAN_DOC: Dict[tuple, object] = {}


def _plan_doc(plan_file: Path) -> object:
    """The plan's parsed frontmatter (any YAML value, ``None`` when absent or unreadable)."""
    try:
        st = plan_file.stat()
        key = (str(plan_file), st.st_mtime_ns, st.st_size)
        if key in _PLAN_DOC:
            return _PLAN_DOC[key]
        split = split_frontmatter(plan_file.read_text(encoding="utf-8", errors="replace"))
        doc = _safe_load(split.fm_text) if split else None
    except (OSError, yaml.YAMLError):
        return None
    _PLAN_DOC.clear()
    _PLAN_DOC[key] = doc
    return doc


def _plan_frontmatter_str(repo_root: Path, plan_path: str, key: str) -> Optional[str]:
    """The plan's frontmatter string ``key``, or ``None`` when absent, blank or unreadable."""
    plan_file = Path(plan_path)
    if not plan_file.is_absolute():
        plan_file = repo_root / plan_file
    doc = _plan_doc(plan_file)
    value = doc.get(key) if isinstance(doc, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _plan_id(repo_root: Path, plan_path: str) -> str:
    """The plan's frontmatter ``plan_id``, else its file stem."""
    return _plan_frontmatter_str(repo_root, plan_path, "plan_id") or Path(plan_path).stem


def _unparseable_py_at_native(repo_root: Path, head: str, paths: List[str]) -> Optional[list]:
    """`unparseable_py_at` with the blobs read from the object store in process (no `cat-file` spawn).
    None when `head` is not a full sha or a tree or blob is unreadable here: the caller asks git."""
    wanted = [p for p in paths if p.endswith(".py")]
    if not wanted:
        return []
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        return None
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit.landing_halted_view import tree_entries
    from coordinator_core.ops.dispatch_emit.landing_integrity import _cached_parse_finding

    try:
        entries = tree_entries(repo_root, head, wanted)
        if entries is None:
            return None
        common = resolve_git_common_dir(repo_root)
        out = []
        for rel in wanted:
            if rel not in entries:
                continue
            blob = read_object(common, entries[rel][1])
            if blob is None or blob[0] != "blob":
                return None
            found = _cached_parse_finding(repo_root, rel, blob[1])
            if found:
                out.append(found)
        return out
    except Exception:  # noqa: BLE001 -- undecided here: git decides
        return None


def _peer_bases(repo_root: Path, base: str, head: Optional[str], paths: List[str], session: str, plan_path: str) -> dict:
    """Declared path -> effective base sha for every path a peer run committed ahead of this run's own work."""
    from coordinator_core.ops.review_peer_bases import peer_path_bases

    return peer_path_bases(
        repo_root, base, head, paths, session, _plan_frontmatter_str(repo_root, plan_path, "deliverable_id")
    )


def _with_no_delta_bases(
    repo_root: Path, base: str, head: Optional[str], paths: List[str], run_id: str, found: dict
) -> dict:
    """``found`` plus a base for each declared path with no ``base..head`` delta: a live revise note's
    named commit, and (only when every declared path is no-delta, the zero-slice halt shape) the first
    parent of the commit that introduced it unreviewed. Named wins over introducer; a peer base is never
    overridden. Range mode only; a degraded or non-``PeerBases`` result leaves ``found`` as is."""
    from coordinator_core.ops.review_peer_bases import PeerBases

    if not head or not run_id or not isinstance(found, PeerBases) or found.degraded:
        return found
    missing = [p for p in paths if not is_magic_pathspec(p) and not any(c == p or c.startswith(p.rstrip("/") + "/") for c in found.changed)]
    if not missing:
        return found
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    # A path with uncommitted bytes has a delta the partition measures HEAD->worktree; rebasing it
    # to an introducer's parent would freeze the whole file. Unprovable (no stat scan) keeps `found`.
    scanned = stage_dirt_snapshot._stat_touched(repo_root, missing)
    if scanned is None:
        return found
    dirty, entries = scanned
    clean = [p for p in missing if p.replace("\\", "/") in entries and p.replace("\\", "/") not in dirty]
    if not clean:
        return found
    all_no_delta = len(clean) == len(paths)
    missing = clean
    from coordinator_core.ops.review_named_base import named_review_base
    from coordinator_core.ops.review_unreviewed_bases import unreviewed_introducer_bases

    extra: Dict[str, str] = {}
    listed: set = set()
    if all_no_delta:
        extra.update(unreviewed_introducer_bases(repo_root, base, missing, listed))
    extra.update(named_review_base(repo_root, run_id, missing, listed))
    extra = {p: b for p, b in extra.items() if p not in found and b != base}
    if not extra:
        return found
    merged = PeerBases({**found, **extra})
    merged.changed = found.changed
    merged.degraded = found.degraded
    return merged


def _specs_by_base(paths: List[str], base: str, path_bases: dict) -> List[tuple]:
    """``(pathspec, effective base)`` per declared path, in declared order. Peer bases are keyed by
    file, so a declared directory holding keyed files stays on the run base minus those files
    (``:(exclude)`` entries) and each keyed file follows it on its own peer base."""
    from coordinator_core.ops.review_partition_slices import base_resolver

    effective_base = base_resolver(base, path_bases)
    out: List[tuple] = []
    for p in paths:
        eb = effective_base(p)
        out.append((p, eb))
        if eb != base:
            continue
        prefix = p.rstrip("/") + "/"
        inner = sorted(k for k in path_bases if k.startswith(prefix))
        out.extend((f":(exclude){k}", eb) for k in inner)
        out.extend((k, path_bases[k]) for k in inner)
    return out


def _plain_paths_by_base(repo_root: Path, specs: List[tuple]) -> Optional[Dict[str, List[str]]]:
    """``{effective base: [path]}`` when every spec is a plain file path, else None (magic, glob, directory)."""
    by_base: Dict[str, List[str]] = {}
    for p, eb in specs:
        if is_magic_pathspec(p) or p.endswith("/") or any(c in p for c in "*?") or (repo_root / p).is_dir():
            return None
        by_base.setdefault(eb, []).append(p)
    return by_base


def _merged_base(repo_root: Path, specs: List[tuple]) -> Optional[str]:
    """One rev whose worktree diff over every spec equals the per-base diffs, or None: the caller
    diffs per base. Either a base the other bases' paths are unchanged at (nothing written), else
    ``_sparse_base_tree``."""
    from coordinator_core.git.ref_cas_retry import paths_unchanged_between

    by_base = _plain_paths_by_base(repo_root, specs)
    if by_base is None:
        return None
    for cand in by_base:
        if all(
            paths_unchanged_between(repo_root, eb, cand, group) is True
            for eb, group in by_base.items()
            if eb != cand
        ):
            return cand
    return _sparse_base_tree(repo_root, by_base)


def _sparse_base_tree(repo_root: Path, by_base: Dict[str, List[str]]) -> Optional[str]:
    """Sha of a tree holding each path's blob at its own base (``by_base``), written in process (no
    spawn); ``git diff <tree> -- <paths>`` then diffs every path from its own base. None when a
    base tree is unreadable or a path is a gitlink or directory at its base."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import build_tree
    from coordinator_core.git.ref_cas_retry import _root_tree

    entries: dict = {}
    for eb, group in by_base.items():
        tree = _root_tree(repo_root, eb)
        spine = git_state.read_tree_spine(repo_root, group, root_tree_sha=tree) if tree else None
        if spine is None:
            return None
        for p in group:
            parent, _, name = p.rpartition("/")
            entry = spine.get(parent, {}).get(name)
            if entry is None:
                continue
            if entry[0] in (0o40000, 0o160000):
                return None
            entries[p] = entry
    try:
        return build_tree(resolve_git_common_dir(repo_root), entries)
    except (OSError, TimeoutError):
        return None


def _freeze_whole_by_base(
    repo_root: Path,
    base: str,
    head: Optional[str],
    paths: List[str],
    path_bases: dict,
    slice_prefix: str,
    fallback: Optional[List[str]] = None,
    worktree_paths: Optional[List[str]] = None,
) -> dict:
    """Freeze the whole diff with each path taken from its effective base, as the ``freeze_diff``
    reply shape for ``<slice_prefix>.diff``. ``fallback`` (range mode) paths have no range delta;
    they are frozen HEAD->worktree under ``<slice_prefix>-gfb-prep`` and concatenated last.

    One ``freeze_diff`` per distinct base under ids ``<slice_prefix>-g<n>-prep`` (distinct paths
    cannot share a ``freeze_diffs_batch`` call, and worktree mode never batches), concatenated in
    declared-path order. A path with nothing left after its peer base (peer-only work) drops out of
    its group; a path on the run base keeps ``freeze_diff``'s own refusals.

    Worktree mode over plain file paths with several bases is one ``freeze_diff`` (one ``git diff``)
    under ``<slice_prefix>-g1-prep`` against ``_merged_base``; the stanzas equal the per-base diffs."""
    from coordinator_core.ops.review_freeze_diff import _is_run_keyed_prep_id, _shelve_prior_attempt

    groups: dict = {}
    wt_set = set(worktree_paths or [])
    specs = _specs_by_base(paths, base, path_bases)
    for spec, eb in specs:
        # `worktree_paths` carry uncommitted bytes on top of a range delta: frozen base..worktree.
        groups.setdefault((eb, spec in wt_set), []).append(spec)
    texts: List[str] = []
    replaced: List[str] = []
    head_sha: Optional[str] = None
    if not head and not fallback and len(groups) > 1:
        merged_base = _merged_base(repo_root, specs)
        if merged_base:
            peer_keyed = {p for p, eb in specs if eb != base}
            merged_paths = list(paths)
            while True:
                try:
                    frozen = _heavy("freeze_diff")(repo_root, merged_base, f"{slice_prefix}-g1-prep", merged_paths, worktree=True)
                except ValueError:
                    frozen = {"error": "sparse base diff failed"}
                # A peer-base path with no delta left is uncovered: drop it, as the per-base loop does.
                drop = [p for p in (frozen.get("uncovered_paths") or []) if p in peer_keyed]
                if not frozen.get("error") or not drop:
                    break
                merged_paths = [p for p in merged_paths if p not in drop]
                if not merged_paths:
                    frozen = {"error": "no delta left"}
                    break
            if not frozen.get("error"):
                groups = {}
                head_sha = f"{base} worktree"
                texts.append(Path(frozen["diff_path"]).read_text(encoding="utf-8"))
                replaced.extend(p for p in frozen.get("replaced_paths") or [] if p not in replaced)
    for n, ((eb, in_wt), group) in enumerate(groups.items(), 1):
        slice_id = f"{slice_prefix}-g{n}-prep"
        while group:
            if head and not in_wt:
                frozen = _heavy("freeze_diff")(repo_root, f"{eb}..{head}", slice_id, group)
            else:
                frozen = _heavy("freeze_diff")(repo_root, eb, slice_id, group, worktree=True)
            err = frozen.get("error")
            if not err or eb == base:
                break
            uncovered = frozen.get("uncovered_paths") or []
            if uncovered:
                group = [p for p in group if p not in uncovered]
            elif "ZERO commits" in err:  # couples to freeze_diff's peer-only refusal wording; untested
                group = []
            else:
                break
        if not group:
            continue
        if frozen.get("error"):
            return frozen
        head_sha = head_sha or frozen["head_sha"]
        texts.append(Path(frozen["diff_path"]).read_text(encoding="utf-8"))
        replaced.extend(p for p in frozen.get("replaced_paths") or [] if p not in replaced)
    if fallback:
        frozen = _heavy("freeze_diff")(
            repo_root, git_state.head_sha(repo_root), f"{slice_prefix}-gfb-prep", fallback, worktree=True
        )
        if frozen.get("error"):
            return frozen
        head_sha = head_sha or frozen["head_sha"]
        texts.append(Path(frozen["diff_path"]).read_text(encoding="utf-8"))
        replaced.extend(p for p in frozen.get("replaced_paths") or [] if p not in replaced)
    diffs_dir = repo_root / "state" / "review-trail" / "diffs"
    diff_path, sha_path = diffs_dir / f"{slice_prefix}.diff", diffs_dir / f"{slice_prefix}.head.sha"
    text = "".join(texts)
    if diff_path.exists() and diff_path.read_bytes().decode("utf-8") != text:
        if not _is_run_keyed_prep_id(slice_prefix):
            return {"error": f"slice_id '{slice_prefix}' already names a frozen diff at {diff_path} with different content"}
        _shelve_prior_attempt(diff_path, sha_path)
    diff_path.write_text(text, encoding="utf-8", newline="\n")
    declare_write(diff_path)
    sha_path.write_text((head_sha or head or f"{base} worktree") + "\n", encoding="utf-8", newline="\n")
    declare_write(sha_path)
    return {"diff_path": str(diff_path), "error": None, "replaced_paths": replaced}


def foreign_claims(
    repo_root: Path,
    rev_range: str,
    paths: List[str],
    own_session: "str | Sequence[str] | frozenset",
    scanned: Optional[frozenset] = None,
    dirty: Optional[frozenset] = None,
) -> List[str]:
    """Declared `paths` changed by a commit in `rev_range`, or dirty in the worktree (`dirty`, an
    already-computed set: no spawn), that a live session other than `own_session` (one id, or a set of
    the run's own sessions) claims. `scanned`
    (the peer-base log's changed set) answers the commit side with no spawn; without it, one `git log`
    spawn; none when `paths` is empty."""
    if not paths:
        return []
    if scanned is not None:
        changed = sorted(scanned | dirty) if dirty else sorted(scanned)
    else:
        proc = run_git(
            ["-C", str(repo_root), "log", "--name-only", "--format=", rev_range, "--", *map(git_pathspec, paths)],
            timeout=_GIT_TIMEOUT_SECS,
        )
        if proc.returncode != 0:
            return []
        changed = sorted({ln.strip() for ln in proc.stdout.splitlines() if ln.strip()} | set(dirty or ()))
    if not changed:
        return []
    claims = claim_index.lookup(changed, cwd=str(repo_root))
    own = {own_session} if isinstance(own_session, str) else set(own_session)
    own.add(claim_index.UNANSWERABLE)
    return [p for p in changed if any(c not in own for c in claims.get(p, []))]


def _run_self_sessions(repo_root: Path, run_id: str, session_id: str) -> set:
    """``land_run._firing_sessions`` | ``_prior_pass_sessions`` of ``run_id``, read once per call scope. Callers copy: the set is shared."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import land_run

    return call_io_scope.memo(
        "review-prep-run-selves", f"{repo_root}\0{run_id}\0{session_id}",
        lambda: land_run._firing_sessions(repo_root, run_id, session_id or None) | land_run._prior_pass_sessions(repo_root, run_id),
    )


def lineage_self_sessions(repo_root: Path, run_id: str, session_id: str = "") -> set:
    """The sessions that are the run's own hand: ``land_run._firing_sessions`` and ``_prior_pass_sessions``
    of ``run_id`` and of every run in its ``run_lineage`` (a recovery fire's predecessor), plus
    ``session_id``. A session outside the lineage is never added. A failing record read adds nothing."""
    own = {session_id} if session_id else set()
    try:
        from coordinator_core.ops.dispatch_emit import land_run

        for rid in sorted(run_lineage(repo_root, run_id)):
            own |= _run_self_sessions(repo_root, rid, "")
    except Exception as exc:  # noqa: BLE001 -- an unreadable lineage names no extra self session
        print(f"review_prep: run lineage self sessions unreadable: {exc!r}", file=sys.stderr)
    return own


def _untracked_under_declared(repo_root: Path, paths: List[str]) -> List[str]:
    """Untracked, non-ignored files under declared directory or magic pathspecs. The worktree freeze
    synthesizes a new-file hunk only for a literal declared file, so a directory declaration would
    otherwise drop its untracked members. One `git ls-files` spawn, none when every path is a file."""
    wide = [p for p in paths if is_magic_pathspec(p) or p.endswith("/") or (repo_root / p).is_dir()]
    if not wide:
        return []
    proc = run_git(
        ["-C", str(repo_root), "--no-optional-locks", "ls-files", "--others", "--exclude-standard", "-z",
         "--", *map(git_pathspec, wide)],
        timeout=_GIT_TIMEOUT_SECS,
    )
    if proc.returncode != 0:
        raise ValueError(f"untracked-file listing under declared paths failed (rc {proc.returncode})")
    have = set(paths)
    return sorted({p for p in proc.stdout.split("\0") if p and p not in have})


def _changed_declared(repo_root: Path, base: str, head: Optional[str], paths: Sequence[str]) -> List[str]:
    """The sorted members of ``paths`` that differ from ``base``: ``base..head`` in range mode, else
    the worktree's tracked changes plus untracked non-ignored files. A declared directory expands to
    its members. Raises ValueError (one line) when a git call fails; never answers a count it did not measure."""
    if not paths:
        return []
    specs = [*map(git_pathspec, paths)]
    diff_args = ["diff", "--name-only", "-z", base, *([head] if head else []), "--", *specs]
    calls = [diff_args] if head else [diff_args, ["ls-files", "--others", "--exclude-standard", "-z", "--", *specs]]
    out: set = set()
    for args in calls:
        proc = run_git(["-C", str(repo_root), "--no-optional-locks", *args], timeout=_GIT_TIMEOUT_SECS)
        if proc.returncode != 0:
            raise ValueError(f"changed declared files listing failed (git {args[0]} rc {proc.returncode})")
        out.update(p for p in proc.stdout.split("\0") if p)
    return sorted(out)


def live_runs_from_params(raw: object) -> Optional[dict]:
    """Parse ``{run_id: {plan, superseded_by, successor_landed, withheld, claims}}`` into ``LiveRun``s; None when absent or malformed."""
    if not isinstance(raw, dict) or not raw:
        return None
    out = {}
    for rid, run in raw.items():
        if not isinstance(run, dict):
            return None
        out[str(rid)] = LiveRun(
            plan=str(run.get("plan") or ""),
            superseded_by=str(run.get("superseded_by") or ""),
            successor_landed=bool(run.get("successor_landed")),
            withheld=frozenset(str(p) for p in run.get("withheld") or []),
            claims=frozenset(str(p) for p in run.get("claims") or []),
        )
    return out


def _rel(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return path.as_posix()


def group_slices(slices: List[dict], group_count: int) -> List[List[dict]]:
    """``slices`` split into ``max(1, min(len(slices), group_count))`` contiguous groups whose sizes
    differ by at most one, empty groups dropped."""
    n = max(1, min(len(slices), group_count))
    groups: List[List[dict]] = []
    at = 0
    for i in range(n):
        size = len(slices) // n + (1 if i < len(slices) % n else 0)
        groups.append(slices[at : at + size])
        at += size
    return [g for g in groups if g]


def _for_group(reply: dict, group_index: Optional[int], group_count: Optional[int]) -> dict:
    if group_index is None or group_count is None or reply.get("error"):
        return reply
    groups = group_slices(reply["slices"], group_count)
    return {**reply, "slices": groups[group_index] if group_index < len(groups) else []}


_STORED_KEYS = (
    "plan_id", "share_dir", "run_base_sha", "verdict", "basis", "whole_diff_path", "product_files",
    "foreign_claims", "slices", "whole_diff_sidecars", "sidecar_path", "excluded", "review_skip",
)
REVIEW_PREP_BUSY_PREFIX = "review.prep busy:"
_LOCK_WAIT_SECS = 0.5
# 20x the wait: a live winner holding the lock this long is an over-bar op; a dead one clears fast.
_LOCK_STALE_SECS = 10.0
_LOCK_POLL_SECS = 0.05


def _declared_hashes(repo_root: Path, paths: List[str], known: Optional[dict] = None) -> Optional[dict]:
    """Declared path -> content hash (``None`` when absent), or ``None`` when any entry is a magic
    pathspec or a directory: such a declaration cannot be proven unmoved, so it is never served.
    ``known`` maps paths already hashed with ``eol_folded_sha256`` (same function as
    ``compute_content_hash``) to that hash; those files are not read again."""
    out: dict = {}
    for entry in paths:
        if is_magic_pathspec(entry) or entry.endswith("/") or (repo_root / entry).is_dir():
            return None
        key = entry.replace("\\", "/")
        out[key] = (known or {}).get(key) or compute_content_hash(repo_root / entry)
    return out


def _declared_bytes_unmoved(repo_root: Path, declared: object) -> bool:
    """True when ``declared`` is a ``declared_sha256`` map and every entry still hashes equal
    (absent still equals absent)."""
    if not isinstance(declared, dict):
        return False
    return all(compute_content_hash(repo_root / rel) == digest for rel, digest in declared.items())


def run_lineage(repo_root: Path, run_id: str) -> frozenset:
    """``run_id`` plus the run keys a review record stamped before a resume, refire or recovery fire may
    carry: the ``resumed_from`` / ``supersedes`` / ``predecessor`` links of each run's ``run.json`` under
    ``repo_root`` (``CARRIED_HOP_CAP`` hops, cycle-safe) and the ``run_id`` / ``emitted_root.run_id`` a fire
    record naming ``run_id`` is bound to, each followed the same way. Anything missing, unreadable or
    unsafe adds nothing. The ``resumed_from`` ancestors and descendants of ``run_lineage_ids`` (ask id <->
    expanded warp id) are kin too; no other run of the repo is kin."""
    from coordinator_core.ops.dispatch_emit.run_lineage import run_lineage_ids

    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    root = Path(repo_root)
    seen = {run_id}
    order = [run_id]

    def add(key: object) -> bool:
        if isinstance(key, str) and key and key not in seen and safe_id(key):
            seen.add(key)
            order.append(key)
            return True
        return False

    try:
        from coordinator_core.ops.dispatch_emit import staged_stall

        for _, record in staged_stall.fire_records_for_run(root, run_id):
            emitted = record.get("emitted_root")
            add(record.get("run_id"))
            add(emitted.get("run_id") if isinstance(emitted, dict) else None)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    links = (rl.RESUMED_FROM_FIELD, rl.SUPERSEDES_FIELD, rl.PREDECESSOR_FIELD)
    frontier = list(order)
    for _ in range(rl.CARRIED_HOP_CAP):
        nxt: List[str] = []
        for cur in frontier:
            try:
                rec = rl.read_run(rl.run_dir(root, cur)) or {}
            except (rl.LedgerRefused, OSError, ValueError):
                continue
            for key in links:
                if add(rec.get(key)):
                    nxt.append(rec[key])
        if not nxt:
            break
        frontier = nxt
    return frozenset(seen) | run_lineage_ids(root, run_id)


def _stored_reply(
    repo_root: Path,
    sidecar: Path,
    base: str,
    paths: List[str],
    head: Optional[str],
    peer_bases: Optional[Callable[[], dict]] = None,
    run_id: str = "",
    committed_only: bool = False,
    attribution: Optional[Tuple[Dict[str, str], List[dict]]] = None,
) -> Optional[dict]:
    """The reply a success sidecar stored, or ``None`` when absent, unreadable, written before
    replies were stored, written for another base, basis, head or path list, (with ``run_id``)
    not stamped with that run id (every manifest-driven run shares ``plan_id`` ``manifest``), (worktree mode)
    lacking a ``declared_sha256`` map or recorded over declared bytes that have since moved, or
    (when ``peer_bases`` is given) recorded under a ``peer_bases`` map that differs from the one it
    returns now: a peer commit can land without moving the declared bytes. ``attribution`` is the fresh
    ``(own-hunk view hashes, shared_hunks)``: a stored pair that differs recomputes, since a peer's record can
    move without the declared bytes."""
    try:
        split = split_frontmatter(sidecar.read_text(encoding="utf-8"))
        fm = _safe_load(split.fm_text) if split else None
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(fm, dict) or any(k not in fm for k in _STORED_KEYS):
        return None
    if (
        fm["run_base_sha"] != base
        or fm["basis"] != ("range" if head else "worktree")
        or fm.get("head") != (head or None)
        or fm.get("paths") != paths
        or (run_id and fm.get("run_id") != run_id and fm.get("run_id") not in run_lineage(repo_root, run_id))
        or bool(fm.get("committed_only")) != committed_only
    ):
        return None
    if not head and not _declared_bytes_unmoved(repo_root, fm.get("declared_sha256")):
        return None
    if attribution is not None and (
        (fm.get("own_views") or {}) != attribution[0] or (fm.get("shared_hunks") or []) != attribution[1]
    ):
        return None
    if peer_bases is not None and (fm.get("peer_bases") or {}) != peer_bases():
        return None
    reply = {**{k: fm[k] for k in _STORED_KEYS}, "error": None}
    reply["shared_hunks"] = fm.get("shared_hunks") or []
    for pinned in ("reviewed_sha256", VERDICT_JUDGED_KEY, "touched_no_delta", "unattributed_edits"):
        if pinned in fm:
            reply[pinned] = fm[pinned]
    reply["peer_held"] = fm.get("peer_held") or []
    reply["replaced_paths"] = fm.get("replaced_paths") or []
    reply["undeclared_edits"] = fm.get("undeclared_edits") or []
    return reply


VERDICT_JUDGED_KEY = "judged_sha256"


def slice_pins(reviewed: Mapping, sliced: Sequence[str]) -> Dict[str, str]:
    """``{path: sha256}`` of every file in the review slices, as hashed at review time: the producer
    of the verdict pin. A sliced file the prep could not read has no entry (nothing to pin)."""
    return {rel: reviewed[rel] for rel in dict.fromkeys(sliced) if isinstance(reviewed.get(rel), str)}


def judged_mismatches(repo_root: Path, judged: Mapping, paths: Sequence[str]) -> List[str]:
    """Sorted ``paths`` whose bytes now match none of the sha256 the verdicts recorded for them.

    ``judged`` maps a repo-relative POSIX path to one sha256 or a collection of them (one per
    verdict that judged it): the path stands when any recorded sha equals its current
    ``compute_content_hash``. A path with no recorded sha, a path absent from the tree and a path
    that cannot be read are no mismatch: nothing was pinned, or nothing can be compared.
    A sidecar's own ``VERDICT_JUDGED_KEY`` map names the bytes judged (re-hashed after any fix);
    otherwise the prep's own ``VERDICT_JUDGED_KEY`` (``slice_pins``) is the pin."""
    out: List[str] = []
    for rel in dict.fromkeys(paths):
        recorded = judged.get(rel)
        many = recorded if isinstance(recorded, (list, tuple, set, frozenset)) else ()
        wanted = {recorded} if isinstance(recorded, str) else {s for s in many if isinstance(s, str)}
        wanted.discard("")
        if not wanted:
            continue
        now = compute_content_hash(repo_root / rel)
        if now is not None and now not in wanted:
            out.append(rel)
    return sorted(out)


_POINTER_SUFFIX = ".review-prep-ptr.json"
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")


def _pointer_name(run_key: Optional[str], base: Optional[str]) -> str:
    """The fixed file name of the pointer to the reply stored for ``run_key`` at ``base``."""
    if run_key:
        safe = _UNSAFE_NAME.sub("-", run_key)
        return f"ptr-run-{safe}-{base[:12]}{_POINTER_SUFFIX}" if base else f"ptr-run-{safe}{_POINTER_SUFFIX}"
    return f"ptr-base-{(base or '')[:12]}{_POINTER_SUFFIX}"


def _read_pointer(path: Path) -> Optional[dict]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _named_for_run(name: str, run_key: Optional[str], base: Optional[str]) -> bool:
    """True when the pointer-named sidecar ``name`` may serve this selection. A run-owned
    ``manifest-<run key>-<base[:12]>-prep`` sidecar serves only its own run key (and base when
    given); a run-less selection never takes one; other names pass."""
    if not name.startswith(f"{RUN_PREP_PLAN_STEM}-"):
        return True
    if not run_key:
        return False
    safe = re.escape(_UNSAFE_NAME.sub("-", run_key))
    tail = re.escape(base[:12]) if base else "[0-9a-f]{12}"
    return re.fullmatch(rf"{RUN_PREP_PLAN_STEM}-{safe}-{tail}-prep\.review-prep\.md", name) is not None


def _write_pointers(share: Path, sidecar: Path, base: str, slice_prefix: str, plan_path: str) -> None:
    """Point the run-keyed, run-only and base-only names at ``sidecar``. A name already pointing at
    another existing sidecar is marked ``ambiguous``, which the reader answers ``None``. Written
    only for a prefix of the ``<plan stem>-<run key>-<base[:12]>-prep`` shape. A run-owned
    ``manifest-`` prefix writes no base-only pointer: that name is shared by every run at the base."""
    tail = f"-{base[:12]}-prep"
    if not slice_prefix.endswith(tail):
        return
    stem = _UNSAFE_NAME.sub("-", Path(plan_path.replace("\\", "/")).stem)
    head = slice_prefix[: -len(tail)]
    run_key = head[len(stem) + 1:] if head.startswith(stem + "-") else ""
    names = set() if slice_prefix.startswith(f"{RUN_PREP_PLAN_STEM}-") else {_pointer_name(None, base)}
    if run_key:
        names.update({_pointer_name(run_key, base), _pointer_name(run_key, None)})
    for name in sorted(names):
        path = share / name
        old = _read_pointer(path)
        other = old.get("sidecar") if old else None
        ambiguous = bool(old and old.get("ambiguous")) or (
            isinstance(other, str) and other != sidecar.name and (share / other).exists()
        )
        atomic_write_bytes(path, json.dumps({"sidecar": sidecar.name, "ambiguous": ambiguous}).encode("utf-8"))


def _covered_or_not_owed(wanted: set, stored: Sequence[str]) -> bool:
    """True when every ``wanted`` path is in ``stored`` or is not review-owed by the floor's own
    classifier: a landing's extra bookkeeping or doc path never voids a reply that read the code."""
    missing = wanted.difference(stored)
    if not missing:
        return True
    from coordinator_core.ops.dispatch_emit import review_floor

    return not review_floor.review_owed_paths(missing)


def stored_reply_for_run(
    repo_root: Path,
    session_id: str,
    base: Optional[str],
    *,
    run_key: Optional[str] = None,
    within: Sequence[str] = (),
    covering: bool = False,
) -> Optional[dict]:
    """The reply ``review.prep`` stored for one run, found without its slice prefix, or ``None``.

    Never walks the share dir: it opens the run-keyed pointer ``_write_pointers`` wrote when the
    reply was stored (``ptr-run-<run_key>-<base[:12]>``, ``ptr-run-<run_key>`` when ``base`` is
    ``None``, ``ptr-base-<base[:12]>`` when ``run_key`` is ``None``) and the sidecar it names, plus the
    ask route's canonical ``manifest-<run_key>-<base[:12]>-prep`` sidecar. A run-owned reply writes
    no ``ptr-base-`` pointer, and a pointer naming another run's ``manifest-`` sidecar is not taken.
    A candidate is kept when
    its ``agent_type`` is ``engine:prep-freeze``, its ``run_base_sha`` is ``base`` and, when
    ``within`` is non-empty, every ``paths`` entry is in it.
    ``covering=True`` (keyword-only, default off) flips that check: a file is kept when every
    ``within`` entry is in its ``paths``, so a review that read extra paths is still found. It has
    no effect when ``within`` is empty.
    With ``run_key``, a file stamped with a different ``run_id`` is dropped; one with no ``run_id``
    (stored before the stamp existed) is still kept.
    Exactly one kept file returns; none, several or an unreadable one return ``None``.

    ``base`` may be ``None`` only together with ``run_key``: the base check is skipped, so two
    replies for one run (different bases) return ``None``. Trap: a reply stored by an engine that
    wrote no pointer, under a plan-route prefix, is not found."""
    if not session_id or not (base or run_key):
        return None
    share = Path(share_dir(str(repo_root), session_id))
    allowed = set(within)
    kept: List[dict] = []
    lineage: Optional[frozenset] = None
    pointer = _read_pointer(share / _pointer_name(run_key, base))
    if pointer is not None and pointer.get("ambiguous"):
        return None
    candidates: List[Path] = []
    named = pointer.get("sidecar") if pointer else None
    if isinstance(named, str) and named and Path(named).name == named and _named_for_run(named, run_key, base):
        candidates.append(share / named)
    if run_key and base:
        from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

        canonical = share / f"{run_prep_slice_prefix(run_key, base)}.review-prep.md"
        if canonical not in candidates and canonical.is_file():
            candidates.append(canonical)
    for sidecar in candidates:
        try:
            split = split_frontmatter(sidecar.read_text(encoding="utf-8"))
            fm = _safe_load(split.fm_text) if split else None
        except (OSError, yaml.YAMLError):
            return None
        if not isinstance(fm, dict) or any(k not in fm for k in _STORED_KEYS):
            continue
        if fm.get("agent_type") != "engine:prep-freeze" or (base and fm["run_base_sha"] != base):
            continue
        if run_key and fm.get("run_id") not in (None, run_key):
            lineage = lineage if lineage is not None else run_lineage(repo_root, run_key)
            if fm.get("run_id") not in lineage:
                continue
        paths = fm.get("paths")
        if allowed:
            if not isinstance(paths, list):
                continue
            if covering:
                if not _covered_or_not_owed(allowed, paths):
                    continue
            elif not all(p in allowed for p in paths):
                continue
        entry = {
            **{k: fm[k] for k in _STORED_KEYS},
            "error": None,
            "sidecar_path": _rel(sidecar, repo_root),
            "shared_hunks": fm.get("shared_hunks") or [],
        }
        for optional in ("reviewed_sha256", "recorded_at", "touched_no_delta", "replaced_paths", "unattributed_edits"):
            if optional in fm:
                entry[optional] = fm[optional]
        kept.append(entry)
    return kept[0] if len(kept) == 1 else None


def prep_block(reply: dict) -> dict:
    """A stored reply in the run record's ``prep`` shape; ``slice_files`` is the ordered,
    deduplicated union of the dict slices' ``files``."""
    seen: dict = {}
    for s in reply.get("slices") or []:
        if isinstance(s, dict):
            for f in s.get("files") or []:
                seen.setdefault(f, None)
    for f in reply.get("touched_no_delta") or []:
        seen.setdefault(f, None)
    return {
        "run_base_sha": reply.get("run_base_sha"),
        "product_files": reply.get("product_files"),
        "foreign_claims": reply.get("foreign_claims") or [],
        "slice_files": list(seen),
    }


def _claim(lock: Path) -> bool:
    for _ in range(2):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return True
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime < _LOCK_STALE_SECS:
                    return False
                lock.unlink()
            except OSError:
                return False
        except OSError:
            return False
    return False


def _inside_repo(path: str) -> bool:
    """False for a path git cannot pathspec in this repo: absolute, drive-lettered, or escaping via ``..``
    (a withheld cross-repo row's write)."""
    norm = posixpath.normpath(path.replace("\\", "/"))
    return not (norm == ".." or norm.startswith("../") or norm.startswith("/") or PureWindowsPath(path).drive)


def _record_run_sidecar(repo_root: Path, run_id: str, sidecar: Path) -> None:
    """Ledger the sidecar under the run so its close leg reaps it; never raises into review.prep."""
    try:
        from coordinator_core.ops.dispatch_emit import run_scratch

        run_scratch.record_paths(repo_root, run_id, [_rel(sidecar, repo_root)])
    except (OSError, ValueError):  # recording is best-effort: a failed record must not fail the prep
        pass


def review_prep(
    repo_root: Path,
    *,
    base: str,
    paths: List[str],
    slice_prefix: str,
    plan_path: str,
    head: Optional[str] = None,
    session_id: str = "",
    group_index: Optional[int] = None,
    group_count: Optional[int] = None,
    run_id: str = "",
    live_runs: Optional[Mapping[str, LiveRun]] = None,
    undeclared_edits: Sequence[str] = (),
    peer_held: Sequence[str] = (),
    own_hunk_bytes: Optional[Mapping[str, bytes]] = None,
    committed_only: bool = False,
    shared_hunks: Sequence[dict] = (),
    bind_run_id: str = "",
) -> dict:
    """Freeze, partition and claim-check one run's diff once per ``slice_prefix``; see the module
    docstring. ``shared_hunks`` is the handler's ``[{path, owner, outcome}]`` naming each shared-file path
    narrowed, dropped or frozen whole beside a peer; it rides on the reply and the stored sidecar. ``committed_only`` (range mode only) freezes exactly ``base..head``: no declared path
    is measured or frozen from working-tree bytes, so a peer's uncommitted hunk in a shared tree
    never enters the slice (a path with no range delta is excluded ``no-delta``). ``own_hunk_bytes`` maps a worktree-mode path that also carries a halted peer's hunks to
    its HEAD bytes plus only the run's own hunks: the frozen diff holds that view for the path.
    ``undeclared_edits`` names the members of ``paths`` that no row declared and that
    changed since the stage dirt snapshot; the reply and sidecar carry them as ``undeclared_edits``.
    ``peer_held`` names members of ``paths`` a live session touches; they stay in review and ride on
    the reply's ``peer_held`` next to those ``live_runs`` withholds. An unparseable ``.py`` among
    ``undeclared_edits`` never refuses: it leaves review and rides on the reply's ``foreign_unparseable``.
    With ``live_runs``, a path another live run withholds or claims stays in review and is
    listed in ``peer_held``; the peer-hunks gate settles it at commit. The handler derives ``live_runs``
    from halted runs' withheld sets (``land_run.foreign_halted_withheld``) when ``params.run_id`` is
    given and ``params.live_runs`` is not. ``excluded`` lists each declared path not reviewed with its
    reason (``outside-repo``, ``no-delta``). ``bind_run_id`` (bind mode) derives an empty ``slice_prefix`` from the
    run and ``base`` and records itself and the given ``head`` in the pre-review manifest."""
    if bind_run_id and not slice_prefix and base:
        from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

        slice_prefix = run_prep_slice_prefix(bind_run_id, base)
    if not base or not slice_prefix or not plan_path:
        return _fail("base, paths, slice_prefix and plan_path are required")
    if not _SHA_RE.match(base):
        return _fail("base must be a lowercase commit sha")
    if committed_only and not head:
        return _fail("committed_only requires head (range mode)")
    if (group_index is None) != (group_count is None):
        return _fail("group_index and group_count go together")
    if group_count is not None and not (group_count >= 1 and 0 <= group_index < group_count):
        return _fail("group_index must be in [0, group_count) and group_count at least 1")
    excluded = [{"path": p, "reason": "outside-repo"} for p in paths if not _inside_repo(p)]
    paths = [posixpath.normpath(p.replace("\\", "/")) if ".." in p else p for p in paths if _inside_repo(p)]
    run_held = [p for p in paths if blocks(owns_path(run_id, p, live_runs, plan_path))] if live_runs else []
    peer_held = [*run_held, *(p for p in peer_held if p in paths and p not in run_held)]
    if not paths:
        # A pathspec-less `git diff <base>` would diff the whole tree: answer before any git, lock or sidecar.
        zero = _fail("")
        zero.update(
            plan_id=_plan_id(repo_root, plan_path),
            share_dir=_rel(Path(share_dir(str(repo_root), session_id)), repo_root) if session_id else "",
            basis="range" if head else "worktree",
            run_base_sha=base,
            excluded=excluded,
            error=None,
        )
        return _for_group(zero, group_index, group_count)
    if all(is_record_path(p) for p in paths):
        # Records are never product: answer a typed skip with no review, lock or sidecar. Git runs only to
        # name the declared files that differ from base, so a changed file is never reported as nothing.
        try:
            changed = _changed_declared(repo_root, base, head, [p for p in paths if p not in set(peer_held)])
        except ValueError as exc:
            return _fail(f"review.prep refused: {exc}")
        from coordinator_core.ops.review_stamp import is_product_path

        skip = _fail("")
        skip.update(
            changed_declared=changed,
            product_files=sum(1 for p in changed if is_product_path(p)),
            plan_id=_plan_id(repo_root, plan_path),
            share_dir=_rel(Path(share_dir(str(repo_root), session_id)), repo_root) if session_id else "",
            basis="range" if head else "worktree",
            run_base_sha=base,
            excluded=excluded,
            peer_held=peer_held,
            review_skip={"kind": "records-only", "paths": list(paths)},
            error=None,
        )
        return _for_group(skip, group_index, group_count)
    from coordinator_core.ops.dispatch_emit.landing_integrity import unparseable_py, unparseable_py_at

    from coordinator_core.ops.review_peer_bases import _has_object_store

    held = set(peer_held)
    own_paths = [p for p in paths if p not in held]
    with review_prep_legs.leg("parse_gate"):
        if head:
            broken = []
            if _has_object_store(repo_root):
                broken = _unparseable_py_at_native(repo_root, head, own_paths)
                if broken is None:
                    broken = unparseable_py_at(repo_root, head, own_paths)
        else:
            broken = unparseable_py(repo_root, own_paths)
    undeclared_set = set(undeclared_edits)
    foreign_broken = [f for f in broken if f.path in undeclared_set]
    broken = [f for f in broken if f.path not in undeclared_set]
    if broken:
        return _fail(
            "review.prep refused: py-unparseable: " + "; ".join(f"{f.path} {f.detail}" for f in broken)
        )
    foreign_unparseable = [{"path": f.path, "detail": f.detail} for f in foreign_broken]
    if foreign_unparseable:
        dropped = {f["path"] for f in foreign_unparseable}
        paths = [p for p in paths if p not in dropped]
        peer_held = [p for p in peer_held if p not in dropped]
        undeclared_edits = [p for p in undeclared_edits if p not in dropped]
        if not paths:
            zero = _fail("")
            zero.update(
                plan_id=_plan_id(repo_root, plan_path),
                share_dir=_rel(Path(share_dir(str(repo_root), session_id)), repo_root) if session_id else "",
                basis="range" if head else "worktree",
                run_base_sha=base,
                excluded=excluded,
                error=None,
                foreign_unparseable=foreign_unparseable,
            )
            return _for_group(zero, group_index, group_count)
    reply = _prepare(
        repo_root, base, paths, slice_prefix, plan_path, head, session_id, group_index, group_count,
        run_id, excluded, peer_held, undeclared_edits, own_hunk_bytes, committed_only, shared_hunks,
        bind_run_id,
    )
    if foreign_unparseable and not reply.get("error"):
        reply = {**reply, "foreign_unparseable": foreign_unparseable}
    return reply


def _prepare(
    repo_root: Path,
    base: str,
    paths: List[str],
    slice_prefix: str,
    plan_path: str,
    head: Optional[str],
    session_id: str,
    group_index: Optional[int],
    group_count: Optional[int],
    run_id: str,
    excluded: List[dict],
    peer_held: List[str],
    undeclared_edits: Sequence[str],
    own_hunk_bytes: Optional[Mapping[str, bytes]] = None,
    committed_only: bool = False,
    shared_hunks: Sequence[dict] = (),
    bind_run_id: str = "",
) -> dict:
    """The claim, serve-or-compute and group-slice tail of ``review_prep`` once the parse gate passed."""
    session = session_id or resolve_session_id(str(repo_root))
    if not session:
        return _fail("no session id: pass session_id or run under a session")
    shared = [dict(h) for h in shared_hunks]
    views = _view_hashes(own_hunk_bytes)

    share = Path(share_dir(str(repo_root), session))
    sidecar = share / f"{slice_prefix}.review-prep.md"
    lock = share / f"{slice_prefix}.review-prep.lock"
    if run_id:
        _record_run_sidecar(repo_root, run_id, sidecar)

    fresh_bases: List[dict] = []

    def peer_bases() -> dict:
        if not fresh_bases:
            with review_prep_legs.leg("peer_bases"):
                found = _peer_bases(repo_root, base, head, paths, session, plan_path)
                fresh_bases.append(_with_no_delta_bases(repo_root, base, head, paths, run_id, found))
        return fresh_bases[0]

    def served() -> Optional[dict]:
        with review_prep_legs.leg("stored_reply"):
            return _stored_reply(
                repo_root, sidecar, base, paths, head, peer_bases, run_id, committed_only, (views, shared)
            )

    def compute_locked() -> dict:
        try:
            return served() or _compute(
                repo_root, base, paths, slice_prefix, plan_path, head, session, share, sidecar, peer_bases(),
                excluded, peer_held, list(undeclared_edits), own_hunk_bytes, run_id, committed_only, shared,
                bind_run_id,
            )
        finally:
            try:
                lock.unlink()
            except OSError:
                pass

    reply = served()
    if reply is None:
        share.mkdir(parents=True, exist_ok=True)
        if _claim(lock):
            reply = compute_locked()
        else:
            deadline = time.monotonic() + _LOCK_WAIT_SECS
            while reply is None and lock.exists() and time.monotonic() < deadline:
                time.sleep(_LOCK_POLL_SECS)
                reply = served()
            reply = reply or served()
            if reply is None and not lock.exists() and _claim(lock):
                reply = compute_locked()
            if reply is None:
                reply = _fail(f"{REVIEW_PREP_BUSY_PREFIX} another caller holds the lock")
    manifest = _manifest_path(share, slice_prefix)
    if not reply.get("error") and "pre_review_manifest" not in reply and manifest.exists():
        reply = {**reply, "pre_review_manifest": _rel(manifest, repo_root)}
    degraded = getattr(fresh_bases[0], "degraded", None) if fresh_bases else None
    if degraded and not reply.get("error"):
        reply = {**reply, "peer_bases_degraded": degraded}
    return _for_group(reply, group_index, group_count)


def _freeze_resume_action(run_id: str, slice_prefix: str, cause: Optional[str]) -> str:
    """The resume call a freeze failure names: the run's `dispatch.resume_paused` command, else a re-call
    of `review.prep` for the same slice (the failed freeze stored nothing, so a re-call recomputes)."""
    if cause == "timeout":
        why = "the freeze hit its wall cap; resume once the box is quieter (the cap is not raised)"
    elif cause == "spawn":
        why = "git could not be started; fix the git executable or the box, then"
    else:
        why = "the freeze failed"
    if run_id:
        from coordinator_core.ops.dispatch_emit.halt_pauses import resume_command_for

        return f"{why}: resume run {run_id} with {resume_command_for(run_id)}"
    return f"{why}: re-call review.prep with the same params (slice_prefix {slice_prefix!r})"


def _compute(
    repo_root: Path,
    base: str,
    paths: List[str],
    slice_prefix: str,
    plan_path: str,
    head: Optional[str],
    session: str,
    share: Path,
    sidecar: Path,
    peer_bases: Optional[dict] = None,
    excluded: Optional[List[dict]] = None,
    peer_held: Optional[List[str]] = None,
    undeclared_edits: Optional[List[str]] = None,
    own_hunk_bytes: Optional[Mapping[str, bytes]] = None,
    run_id: str = "",
    committed_only: bool = False,
    shared_hunks: Optional[List[dict]] = None,
    bind_run_id: str = "",
) -> dict:
    if peer_bases is None:
        peer_bases = _peer_bases(repo_root, base, head, paths, session, plan_path)
    plan_id = _plan_id(repo_root, plan_path)
    whole_sidecars = {
        "kira": _rel(share / f"{slice_prefix}.kira.md", repo_root),
        "personas": [_rel(share / f"{slice_prefix}.whole-slice.md", repo_root)],
        "delivery": _rel(share / f"{slice_prefix}.delivery.md", repo_root),
    }
    out = _fail("")
    out.update(
        plan_id=plan_id,
        share_dir=_rel(share, repo_root),
        basis="range" if head else "worktree",
        run_base_sha=base,
        whole_diff_sidecars=whole_sidecars,
        excluded=list(excluded or []),
        peer_held=list(peer_held or []),
        undeclared_edits=list(undeclared_edits or []),
        shared_hunks=list(shared_hunks or []),
        own_views=_view_hashes(own_hunk_bytes),
        error=None,
    )

    rev_range = f"{base}..{head or 'HEAD'}"
    frozen_whole: List[dict] = []

    def freeze_whole(part: Optional[dict]) -> dict:
        # Frozen once: the partition cuts its slices from this same diff instead of re-freezing.
        if frozen_whole:
            return frozen_whole[0]
        fb = list(part.get("fallback_paths") or []) if part else []
        wt = list(part.get("worktree_paths") or []) if part else []
        rest = paths
        if fb:
            # Trap: with a fallback, only declared paths the partition saw as product are frozen in the whole diff.
            seen = part.get("product_paths") or []
            fb_index, seen_index = _cover_index(fb), _cover_index(seen)
            rest = [p for p in paths if not _covers(p, fb_index) and _covers(p, seen_index)]
        def freeze_over(live: List[str]) -> dict:
            if fb or wt:
                return _freeze_whole_by_base(
                    repo_root, base, head, [p for p in rest if p in live], peer_bases or {}, slice_prefix,
                    fallback=fb, worktree_paths=wt,
                )
            if peer_bases:
                return _freeze_whole_by_base(
                    repo_root, base, head,
                    live if head else live + _untracked_under_declared(repo_root, live),
                    peer_bases, slice_prefix,
                )
            if head:
                return _heavy("freeze_diff")(repo_root, rev_range, slice_prefix, live)
            return _heavy("freeze_diff")(
                repo_root, base, slice_prefix, live + _untracked_under_declared(repo_root, live), worktree=True
            )

        try:
            with review_prep_legs.leg("freeze_whole"):
                live = list(paths)
                while True:
                    got = freeze_over(live)
                    # committed_only has no worktree fallback to absorb a path with no range delta: it drops out.
                    gone = [p for p in (got.get("uncovered_paths") or []) if p in live] if committed_only else []
                    if not got.get("error") or not gone:
                        break
                    live = [p for p in live if p not in gone]
                    if not live:
                        got = {"error": f"no committed delta in {base}..{head} for any declared path"}
                        break
                if own_hunk_bytes and not got.get("error"):
                    _narrow_frozen_diff(repo_root, base, Path(got["diff_path"]), own_hunk_bytes, peer_bases, run_id)
        except ValueError as exc:
            got = {"error": str(exc), "cause": getattr(exc, "cause", None)}
        frozen_whole.append(got)
        return got

    def run_partition() -> dict:
        # Range mode: an own file with no `base..head` delta (withheld edit, untracked, peer-held)
        # is measured and frozen HEAD->worktree. Directory and magic declarations are left to range.
        # Trap: committed_only passes no fallback, which also leaves the partition's dirty-path probe
        # idle; both are the only routes by which worktree bytes enter a range-mode slice.
        fallback = [
            p for p in paths
            if head and not committed_only and not is_magic_pathspec(p) and not p.endswith("/") and not (repo_root / p).is_dir()
        ]
        with review_prep_legs.leg("partition"):
            return _heavy("partition_slices")(
                repo_root, base, paths, slice_prefix, head=head or None,
                **({"path_bases": peer_bases} if peer_bases else {}),
                **({"head_fallback": fallback} if fallback else {}),
                whole_diff=freeze_whole,
            )

    # Trap: range mode partitions first; the whole-diff freeze needs the fallback paths it names.
    part = run_partition() if head else None
    if part is not None and part["error"]:
        out["error"] = part["error"]
        return out
    whole = freeze_whole(part)
    if whole.get("error"):
        cause = whole.get("cause")
        out["error"] = f"freeze of {slice_prefix} failed{f' (cause {cause})' if cause else ''}: {whole['error']}"
        out["error_cause"] = cause
        out["next_action"] = _freeze_resume_action(run_id or bind_run_id, slice_prefix, cause)
        return out
    out["whole_diff_path"] = whole["diff_path"]
    out["replaced_paths"] = list(dict.fromkeys([*(whole.get("replaced_paths") or []), *((part or {}).get("replaced_paths") or [])]))
    product = _heavy("diff_product_files")(Path(whole["diff_path"]))
    out["product_files"] = len(product)
    # Trap: hashed after the freeze, so a write landing between the two is recorded as reviewed
    # though the frozen diff lacks it; the moved-bytes check then serves that stale freeze.
    with review_prep_legs.leg("hash_contents"):
        contents = {rel: None if committed_only else _read_or_none(repo_root / rel) for rel in product}
        if committed_only:
            # Pins come from the head blobs the frozen range names; a worktree read would pin dirt the slice lacks.
            contents = _range_blob_bytes(repo_root, head, contents)
        out["reviewed_sha256"] = {
            rel: eol_folded_sha256(data) for rel, data in contents.items() if data is not None
        }
    if head and not committed_only:
        with review_prep_legs.leg("range_blob_bytes"):
            contents = _range_blob_bytes(repo_root, head, contents)
    else:
        out["declared_sha256"] = _declared_hashes(repo_root, paths, out["reviewed_sha256"])
    with review_prep_legs.leg("hash_contents"):
        hashes = {rel: None if data is None else hashlib.sha256(data).hexdigest() for rel, data in contents.items()}
    with review_prep_legs.leg("pre_review_snapshot"):
        _write_pre_review_snapshot(
            share, repo_root, slice_prefix, base, paths, contents, hashes,
            head=(head or None) if bind_run_id else None, bind_run_id=bind_run_id,
        )
    out["pre_review_manifest"] = _rel(_manifest_path(share, slice_prefix), repo_root)

    out["peer_bases"] = dict(peer_bases)
    if part is None:
        part = run_partition()
        if part["error"]:
            out["error"] = part["error"]
            return out
    out["verdict"] = part["verdict"]
    if part["verdict"] == "PARTITION-MANDATORY":
        out["slices"] = [
            {
                "id": s["slice_id"],
                "files": _file_list(s["paths"]),
                "diff_path": s["diff_path"],
                "sidecar_path": whole_sidecars["personas"][0],
                "contract_blocks": 0,
            }
            for s in part["slices"]
        ]
    elif product:
        out["slices"] = [
            {
                "id": "whole-diff",
                "files": _file_list(product),
                "diff_path": whole["diff_path"],
                "sidecar_path": whole_sidecars["personas"][0],
                "contract_blocks": 0,
            }
        ]

    sliced = [f for s in out["slices"] for f in s["files"]]
    if not sliced and paths:
        out["no_slice_reason"] = (
            f"verdict {part['verdict']}: the frozen diff of {len(paths)} declared path(s) holds no product file"
        )
        unsliced = _header_only_product_paths(Path(whole["diff_path"]))
        if unsliced:
            out["error"] = (
                f"review prep sliced nothing from a non-empty frozen diff of {len(paths)} declared path(s); "
                f"product delta with no ---/+++ lines: {', '.join(unsliced[:5])}"
            )
    out[VERDICT_JUDGED_KEY] = slice_pins(out.get("reviewed_sha256") or {}, sliced)
    # A declared path the frozen diff holds a product delta for is never `no-delta`, sliced or not.
    sliced_index = _cover_index([*sliced, *product])
    out["excluded"].extend(
        {"path": p, "reason": "no-delta"}
        for p in paths
        if not is_magic_pathspec(p) and not _covers(p, sliced_index)
    )
    no_delta = [e["path"] for e in out["excluded"] if e["reason"] == "no-delta" and e["path"] in paths]
    if run_id and not head and no_delta:
        untouched = set(negative_space_for_run(repo_root, run_id, no_delta, session))
        out["touched_no_delta"] = [p for p in no_delta if p not in untouched and p not in set(peer_held)]
    with review_prep_legs.leg("foreign_claims"):
        from coordinator_core.ops.review_peer_bases import PeerBases

        scanned = peer_bases.changed if isinstance(peer_bases, PeerBases) else None
        dirty = frozenset(part.get("worktree_paths") or []) | frozenset(part.get("fallback_paths") or [])
        own_sessions = lineage_self_sessions(repo_root, run_id, session) if run_id else session
        out["foreign_claims"] = foreign_claims(repo_root, rev_range, paths, own_sessions, scanned, dirty or None)
    out["sidecar_path"] = _rel(sidecar, repo_root)
    with review_prep_legs.leg("write_sidecar"):
        _write_sidecar(sidecar, out, session, paths, head, run_id, committed_only)
        _write_pointers(share, sidecar, base, slice_prefix, plan_path)
    out.pop("declared_sha256", None)
    out.pop("peer_bases", None)
    out.pop("own_views", None)
    return out


class _PathView(NamedTuple):
    """The attribution of one shared path. ``view`` is HEAD plus only the run's own hunks (None: the bytes
    carry no foreign hunk); ``has_view`` is False when none could be built; ``drop`` is True only when every
    hunk is proved foreign; ``named`` is the ``(outcome, owner)`` pairs for ``shared_hunks``."""

    view: Optional[bytes]
    has_view: bool
    drop: bool
    named: Tuple[Tuple[str, str], ...]
    why: str = ""


def _owners(entries: Sequence[Mapping]) -> str:
    return ",".join(sorted({str(e.get("owner") or "") for e in entries}))


def _hand_edit_remedy(repo_root: Optional[Path], run_id: str, path: str) -> str:
    """The call that records an EM's hand edit of a run-declared `path` as the run's write print, else the re-run advice."""
    rerun = "re-run the chunk that wrote them so it records the file"
    if repo_root is None or not path:
        return rerun
    try:
        from coordinator_core.ops.dispatch_emit import measured_rev

        declared = {p.replace("\\", "/") for p in measured_rev._run_landing_paths(repo_root, run_id)}
    except Exception:  # noqa: BLE001 -- no declared-set evidence: keep the re-run advice
        return rerun
    if path.replace("\\", "/") not in declared:
        return rerun
    call = json.dumps({"run_id": run_id, "hand_edit_paths": [path]}, separators=(",", ":"))
    return f"if the file is your own hand edit of this run's declared path, coordinator-invoke dispatch.restore_evicted '{call}' to record it as the run's write (no re-run)"


def _refusal_why(run_id: str, res: Mapping, owner: str, repo_root: Optional[Path] = None, path: str = "") -> str:
    """What a refused attribution says: the hunks, the owner or the evidence that is missing, and the next call."""
    lines = res.get("lines") or "all"
    if res.get("refused") == "pre-stage-dirt":
        count = res.get("unexplained")
        if not isinstance(count, int) or count < 0:
            return (
                f"hunks {lines}: the pre-stage blob the run recorded cannot be read back (missing object or a check-in "
                "form git's filters leave unproved), so what was dirty before the run staged is unknown; evidence "
                "missing; next: re-stage the file clean, then re-send review.prep"
            )
        if res.get("inherited"):
            left = ", ".join(f"{n}: {c}" for n, c in sorted(res["inherited"].items()))
            return (
                f"hunks {lines}: {count} line(s) already dirty before the run staged are not the run's; halted run(s) of "
                f"a departed session recorded some of them ({left}) but the file cannot be split, or another run "
                "also records them; next: re-stage the file clean, then re-send review.prep"
            )
        return (
            f"hunks {lines}: {count} line(s) already dirty before the run staged are recorded by no run "
            "of its lineage or owner session, so they may be hand edits and no owner is recorded; evidence missing; "
            "next: have the owner commit or record those lines, or re-stage the file clean, then re-send review.prep"
        )
    if res.get("unproven"):
        return (
            f"hunks {lines}: {res['unproven']} line(s) are recorded only by a superseded or abandoned run, so "
            f"no owner is proved; next: {_hand_edit_remedy(repo_root, run_id, path)}, then re-send review.prep"
        )
    if owner and isinstance(res.get("peers"), dict):
        missing = res.get("missing") or {}
        shared = {n: c - len(missing.get(n, ())) for n, c in res["peers"].items()}
        said = []
        counts = ", ".join(f"{n}: {c}" for n, c in sorted(shared.items()) if c > 0)
        if counts:
            said.append(
                f"another owner session's record adds lines the file also adds that nothing explains ({counts}); "
                "next: let that run land them"
            )
        if missing:
            from coordinator_core.ops.dispatch_emit.own_hunk_candidate import LONE_LINE_PEER_AGE_S

            named = ", ".join(f"{n}: {' '.join(shas)}" for n, shas in sorted(missing.items()))
            call = json.dumps({"run_id": sorted(missing)[0], "path": path, "reason": "<why>"}, separators=(",", ":"))
            said.append(
                f"a peer run's recorded blob is missing from this repo, so its lines cannot be compared ({named}); next: "
                f"let that run land, or have its owner release the path (coordinator-invoke dispatch.release_halted_path '{call}'); "
                f"the claim lapses {LONE_LINE_PEER_AGE_S // 86400} days after the run started"
            )
        return f"hunks {lines}: {'; also '.join(said)}; then re-send review.prep"
    if owner:
        return (
            f"hunks {lines} belong to or collide with {owner}, whose record differs from this file's bytes; "
            f"next: let {owner} land or release them, then re-send review.prep"
        )
    if res.get("refused") == "coarse":
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        try:
            halted = (record_dir(repo_root, run_id) / "halted.json").is_file() if repo_root is not None else False
        except (OSError, ValueError):
            halted = False
        remedy = (
            f"coordinator-invoke dispatch.resume_paused '{{\"run_id\":\"{run_id}\"}}' to re-record the run's blobs"
            if halted
            else _hand_edit_remedy(repo_root, run_id, path)
        )
        return (
            f"hunks {lines}: the diff against HEAD is too coarse to split and no blob recorded by this run or its "
            f"lineage equals the file's bytes, so no owner is recorded; evidence missing; "
            f"next: {remedy}, then re-send review.prep"
        )
    return (
        f"hunks {lines} match no blob this run recorded and no run is named as their owner; evidence missing; "
        "next: re-run the chunk that wrote them so it records the file, then re-send review.prep"
    )


def _lineage_owned_views(
    repo_root: Path, run_id: str, views: Dict[str, _PathView], halted_foreign: Sequence[str] = ()
) -> Dict[str, _PathView]:
    """``views`` with each ``drop`` whose every owner is an earlier run of ``run_id``'s resume lineage
    (``run_lineage``) answered as no view and no drop: that hunk is the run's own prior work, so the path
    stays whole instead of leaving review. A path in ``halted_foreign`` and one with any non-lineage owner
    keep their view. Spawns nothing."""
    dropped = [p for p, v in views.items() if v.drop and p not in halted_foreign]
    if not dropped:
        return views
    try:
        kin = run_lineage(repo_root, run_id) - {run_id}
    except Exception:  # noqa: BLE001 -- no lineage evidence: every owner stays a peer
        return views
    out = dict(views)
    for path in dropped:
        owners = {o for _outcome, joined in views[path].named for o in joined.split(",") if o}
        if owners and owners <= kin:
            out[path] = _PathView(None, False, False, ())
    return out


def _own_kin(repo_root: Path, run_id: str, names: Sequence[str]) -> frozenset:
    """Those of ``names`` that are ``run_id``'s own earlier attempts or chain ancestors: never a peer."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import run_hunk_claims

    kin: set = set()
    for find in (
        lambda: run_lineage(repo_root, run_id),
        lambda: wrd.chain_ancestors(repo_root, run_id),
        lambda: run_hunk_claims.own_lineage(repo_root, run_id, dict.fromkeys(names, True)),
    ):
        try:
            kin |= set(find())
        except Exception:  # noqa: BLE001 -- no lineage evidence: the run stays a peer
            continue
    return frozenset(kin - {run_id})


def _peer_evidence(repo_root: Path, run_id: str, paths: Sequence[str]) -> Dict[str, Tuple[str, ...]]:
    """``{path: live peer runs declaring it}`` for each of ``paths`` another run's record names: a recorded
    blob, a logged print or a declaration in its manifest, among the recently modified run dirs. A path no
    other run names is absent. Spawns nothing; the dir listing and each record read once per call scope."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import (
        kept_work, own_hunk_candidate, run_token, run_write_prints, stranded_sibling,
    )
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

    base = Path(repo_root) / RECORD_DIR_ROOT
    peers = call_io_scope.memo(
        "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
    )
    kin = _own_kin(repo_root, run_id, [name for name, _ in peers])
    found: Dict[str, List[str]] = {}
    for name, rdir in peers:
        if name in kin:
            continue
        declared = stranded_sibling._declared_paths(_manifest_doc(rdir))
        kept, touched, blobs = call_io_scope.memo(
            "own-hunk-recorded", str(rdir),
            lambda rdir=rdir: (kept_work.kept_fingerprints(rdir), stranded_sibling.read(rdir), own_hunk_candidate.printed_blobs(rdir)),
        )
        named_by_record = {*(p for p, shas in kept.items() if shas), *touched, *blobs}
        if any(p.replace("\\", "/") not in declared and p.replace("\\", "/") not in named_by_record for p in paths):
            named_by_record.update(e["path"] for e in run_write_prints.print_log(repo_root, name) if not e["dropped"])
        live: Optional[bool] = None
        for path in paths:
            norm = path.replace("\\", "/")
            declares = norm in declared
            if not (declares or norm in named_by_record):
                continue
            if declares:
                live = run_token.is_live(repo_root, name) if live is None else live
            if norm in named_by_record or (declares and live):
                named = found.setdefault(path, [])
                if declares and live:
                    named.append(name)
    return {p: tuple(v) for p, v in found.items()}


def _unprinted(counted: dict, strict: dict) -> List[dict]:
    """Hunks the run owns only by declaration: unrecorded by any run (``strict`` attributes them to no
    one) yet kept by ``counted``."""
    if "bytes" not in counted:
        return []
    kept = {e["lines"] for e in counted["excluded"]}
    found = strict["excluded"] if "bytes" in strict else strict.get("foreign") or []
    return [e for e in found if e["owner"] == "unknown" and e["lines"] not in kept]


def _own_journal_image(repo_root: Path, run_id: str, path: str, head: bytes, tree: bytes) -> Optional[bytes]:
    """HEAD plus only the run's (lineage's) journaled edits of ``path``, or None (fail-closed).

    Each own edit must show in the LF ``tree`` on its own (an edit with new text: that text is present; a
    pure deletion: fewer copies of the old text than in HEAD; a write: the tree equals the image). The tree
    is never re-replayed. A HEAD blob that stores CR, a journal that does not replay, or an image equal to
    HEAD yields None."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if b"\r" in head:
        return None
    own = own_edit_journal.entries(record_dir(repo_root, run_id)).get(own_edit_journal.norm_path(path))
    if not own:
        return None
    base = own_edit_journal.replay(head, [], root=repo_root, path=path)
    image = own_edit_journal.replay(head, own, root=repo_root, path=path)
    recorded = _recorded_base_lf(repo_root, run_id, path)
    if recorded is not None:
        on_base = own_edit_journal.replay(recorded, own, root=repo_root, path=path)
        if on_base is not None:
            base, image = recorded, on_base
    if base is None or image is None or image == base:
        return None
    tree_lf = tree.replace(b"\r\n", b"\n")
    for entry in own:
        if entry.get("kind") == own_edit_journal.KIND_WRITE:
            if tree_lf != image:
                return None
            continue
        new = own_edit_journal._lf(entry.get("new", ""))
        old = own_edit_journal._lf(entry.get("old", ""))
        if new:
            if new not in tree_lf:
                return None
        elif tree_lf.count(old) >= base.count(old):
            return None
    if recorded is not None and base is recorded:
        from coordinator_core.ops.dispatch_emit import recorded_base

        return recorded_base.rebase_onto_head(base, image, head)
    return image


def _recorded_base_lf(repo_root: Path, run_id: str, path: str) -> Optional[bytes]:
    """The run's recorded base bytes of ``path`` in LF form; None when none is recorded or it still holds a CR."""
    from coordinator_core.ops.dispatch_emit import recorded_base
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    raw = recorded_base.recorded_base_image(repo_root, record_dir(repo_root, run_id), path)
    if raw is None:
        return None
    lf = raw.replace(b"\r\n", b"\n")
    return None if b"\r" in lf else lf


def _claims_of(repo_root: Path, rdirs: Sequence[Path], path: str, head_keys: list) -> Tuple[set, list]:
    """``(blocks, edits)`` the journals of ``rdirs`` record for ``path``: the ``(removed, added)`` blocks of each
    whole-file write against HEAD, and the ``(old, new)`` bytes of each edit."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import _key

    blocks: set = set()
    edits: list = []
    from coordinator_core.git import call_io_scope

    for rdir in rdirs:
        recorded = call_io_scope.memo("review-prep-peer-journal", str(rdir), lambda rdir=rdir: journal.entries(rdir))
        for entry in recorded.get(journal.norm_path(path)) or []:
            if entry.get("kind") == journal.KIND_WRITE:
                keys = _key(journal._lf(entry.get("new", "")))
                for _t, i1, i2, j1, j2 in _matched_hunks(rhc, head_keys, keys) or []:
                    blocks.add((tuple(head_keys[i1:i2]), tuple(keys[j1:j2])))
            else:
                edits.append((journal._lf(entry.get("old", "")), journal._lf(entry.get("new", ""))))
    return blocks, edits


def _claims_block(block: tuple, claims: Tuple[set, list]) -> bool:
    """True when ``claims`` cover ``block``: a recorded block, or an edit whose new text holds all of the block's
    added lines (a pure deletion: whose old text holds the removed lines)."""
    blocks, edits = claims
    if block in blocks:
        return True
    removed, added = b"\n".join(block[0]), b"\n".join(block[1])
    for old, new in edits:
        if (added in new) if added else (bool(removed) and removed in old and removed not in new):
            return True
    return False


def _merged_into(added: Sequence[bytes], edits: list, head_set: set) -> bool:
    """True when a peer edit is merged into the run's block: ``added`` holds two of the substantive lines the
    edit inserted that HEAD lacks, or the only one. One line shared with a longer edit identifies no writer."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc, run_hunk_claims as rhc

    for old, new in edits:
        new_keys = ohc._key(new)
        inserted = [
            line
            for _t, _i1, _i2, j1, j2 in rhc.changed_opcodes(ohc._key(old), new_keys)
            for line in new_keys[j1:j2]
            if len(line.strip()) >= 6 and line not in head_set
        ]
        if inserted and sum(line in added for line in inserted) >= min(2, len(inserted)):
            return True
    return False


def _atoms(ops: Sequence[tuple]) -> List[tuple]:
    """``(i1, i2, j1, j2)`` of each changed span, an equal-size replace split into one atom per line: adjacent edits
    of two runs merge into one replace, and each line is attributed alone."""
    atoms: List[tuple] = []
    for _t, i1, i2, j1, j2 in ops:
        if i2 - i1 == j2 - j1 and i2 - i1 > 1:
            atoms.extend((i1 + k, i1 + k + 1, j1 + k, j1 + k + 1) for k in range(i2 - i1))
        else:
            atoms.append((i1, i2, j1, j2))
    return atoms


def _blob_atoms(repo_root: Path, common: Path, rdirs: Sequence[Path], path: str, head_keys: list) -> set:
    """``(removed, added)`` atoms (``_atoms``) of every blob ``rdirs`` record for ``path``, against HEAD."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

    shas: set = set()
    for rdir in rdirs:
        shas |= ohc._recorded(rdir, path)
    held: set = set()
    for keys, i1, i2, j1, j2 in ohc._opcodes(repo_root, common, path, head_keys, sorted(shas)):
        for a1, a2, b1, b2 in _atoms([("", i1, i2, j1, j2)]):
            held.add((tuple(head_keys[a1:a2]), tuple(keys[b1:b2])))
    return held


def _distinct(lines: Sequence[bytes], head_set: set) -> bool:
    """True when a substantive line of ``lines`` is absent from HEAD, so it can identify who wrote it."""
    return any(len(line.strip()) >= 6 and line not in head_set for line in lines)


def _pending_blocks(edits: list, head_keys: list) -> set:
    """``(removed, added)`` atoms the journaled ``edits`` make where they apply to HEAD, in order. An edit
    whose old text is gone, or whose new text already stands, has landed and makes none."""
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import _key

    current = b"".join(line + b"\n" for line in head_keys)
    for old, new in edits:
        if old and old in current and not (old in new and new in current):
            current = current.replace(old, new, 1)
    keys = _key(current)
    return {
        (tuple(head_keys[i1:i2]), tuple(keys[j1:j2]))
        for i1, i2, j1, j2 in _atoms(_matched_hunks(rhc, head_keys, keys) or [])
    }


def _peer_wrote(block: tuple, journal: Tuple[set, list], head_set: set, pending: set) -> bool:
    """True when a peer's journal records all of ``block`` as its own, against a run blob that also holds it."""
    if block in journal[0] or block in pending:
        return True
    added = b"\n".join(block[1])
    return _distinct(block[1], head_set) and any(added in new and added not in old for old, new in journal[1])


def _peer_lines_within(added: Sequence[bytes], journal: Tuple[set, list], head_set: set) -> set:
    """Offsets in ``added`` of a peer edit merged into the run's block: every line run the edit inserted
    sits whole in ``added`` and holds a line HEAD lacks."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc, run_hunk_claims as rhc

    cut: set = set()
    for old, new in journal[1]:
        new_keys = ohc._key(new)
        found: set = set()
        for _t, _i1, _i2, j1, j2 in rhc.changed_opcodes(ohc._key(old), new_keys):
            run = new_keys[j1:j2]
            if not run:
                continue
            at = next((k for k in range(len(added) - len(run) + 1) if list(added[k:k + len(run)]) == run), None)
            if at is None or not _distinct(run, head_set):
                found = set()
                break
            found.update(range(at, at + len(run)))
        cut |= found
    return cut


def _peer_free_bytes(
    head: bytes, tree: bytes, head_keys: list, tree_keys: list, ops: Sequence[tuple], own: Tuple[set, list],
    peer: Tuple[set, list], pre_blocks: set, since_stage: bool, held: set, peer_journal: Tuple[set, list],
) -> Tuple[bytes, int, int]:
    """``(HEAD plus the kept hunks of tree, kept, dropped)``. A hunk the run's journal (``own``) claims is kept.
    One a run blob holds (``held``) is kept unless ``peer_journal`` records it whole; lines of a peer edit merged
    into it are cut. Else one a peer claims (``_claims_block``, ``_merged_into``) or one dirty before stage is
    dropped; the rest are kept when ``since_stage``."""
    h_lines, t_lines = head.splitlines(True), tree.splitlines(True)
    head_set = set(head_keys)
    pending = _pending_blocks(peer_journal[1], head_keys)
    out: List[bytes] = []
    pos = kept = dropped = 0
    for i1, i2, j1, j2 in _atoms(ops):
        block = (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2]))
        out += h_lines[pos:i1]
        journaled = _claims_block(block, own)
        if not journaled and block in held and not _peer_wrote(block, peer_journal, head_set, pending):
            cut = _peer_lines_within(block[1], peer_journal, head_set)
            survivors = [line for k, line in enumerate(t_lines[j1:j2]) if k not in cut]
            out += h_lines[i1:i2] if cut and not survivors else survivors
            kept += not cut or bool(survivors)
            dropped += bool(cut)
        elif journaled or (
            block not in held
            and since_stage
            and not (_claims_block(block, peer) or _merged_into(block[1], peer[1], head_set) or block in pre_blocks)
        ):
            out += t_lines[j1:j2]
            kept += 1
        else:
            out += h_lines[i1:i2]
            dropped += 1
        pos = i2
    out += h_lines[pos:]
    return b"".join(out), kept, dropped


def _stage_split_image(repo_root: Path, run_id: str, path: str, head: bytes, tree: bytes) -> Optional[bytes]:
    """HEAD plus the hunks written since the run's stage that no peer record claims, or None (fail-closed).

    The baseline is the stage snapshot: the path's pre-stage blob, or HEAD for a declared path the snapshot
    found clean. Hunks come from the anchored diff of HEAD against the tree, which splits where the single
    match bound would call the file coarse. A hunk the run's own records claim (journal or recorded blob) is
    kept; else one a peer's journal or recorded blob claims, and one already dirty at stage, are dropped; the
    rest were written since stage by a run that declares the path and are kept. None when no hunk is kept, the
    diff stays coarse, no snapshot exists, or an earlier run of the lineage names the path (its dirt is not
    separable by stage)."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_candidate as ohc, run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap, stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

    record = record_dir(repo_root, run_id)
    if snap.read_snapshot(record) is None or _lineage_named(repo_root, run_id, [path]):
        return None
    head_keys, tree_keys = ohc._key(head), ohc._key(tree)
    pre_blobs = snap.pre_stage_blobs(record)
    pre_blocks: set = set()
    if path in pre_blobs:
        raw = snap.pre_stage_bytes(record, pre_blobs[path])
        pre_form = kept_work.checkin_form(repo_root, path, raw) if raw is not None else None
        pre_ops = _matched_hunks(rhc, head_keys, ohc._key(pre_form)) if pre_form is not None else None
        if pre_ops is None:
            return None
        pre_keys = ohc._key(pre_form)
        pre_blocks = {(tuple(head_keys[i1:i2]), tuple(pre_keys[j1:j2])) for i1, i2, j1, j2 in _atoms(pre_ops)}
    elif path.replace("\\", "/") not in stranded_sibling._declared_paths(_manifest_doc(record)):
        return None
    tree_ops = _matched_hunks(rhc, head_keys, tree_keys)
    if tree_ops is None:
        return None
    common = resolve_git_common_dir(repo_root)
    own_dirs = [record_dir(repo_root, m) for m in sorted(ohc._lineage_ids(repo_root, run_id))]
    own_claims = _claims_of(repo_root, own_dirs, path, head_keys)
    peer_dirs = ohc._peer_dirs(repo_root, run_id, path)
    parent = ohc._chain_ask(repo_root, run_id)
    held_dirs = own_dirs if parent is None else [*own_dirs, parent]
    held = _blob_atoms(repo_root, common, held_dirs, path, head_keys)
    if parent is not None:
        peer_dirs.pop(parent.name, None)
    peer_journal = _claims_of(repo_root, list(peer_dirs.values()), path, head_keys)
    peer_blobs = ohc._peer_owners(repo_root, common, run_id, path, head_keys, peer_dirs)
    peer_claims = (peer_journal[0] | set(peer_blobs), peer_journal[1])
    view, kept, _dropped = _peer_free_bytes(
        head, tree, head_keys, tree_keys, tree_ops, own_claims, peer_claims, pre_blocks, True, held, peer_journal
    )
    return view if kept else None


def _journal_narrowed(repo_root: Path, run_id: str, path: str, head: bytes, view: bytes) -> bytes:
    """``view`` less each hunk a peer's journal takes from the run (``_peer_free_bytes``): the candidate
    reads peers' blobs only, so a peer that wrote through the journal alone leaves its hunks in ``view``."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc, run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    head_keys, keys = ohc._key(head), ohc._key(view)
    ops = _matched_hunks(rhc, head_keys, keys)
    if not ops:
        return view
    own_dirs = [record_dir(repo_root, m) for m in sorted(ohc._lineage_ids(repo_root, run_id))]
    peer_dirs = ohc._peer_dirs(repo_root, run_id, path)
    parent = ohc._chain_ask(repo_root, run_id)
    if parent is not None:
        peer_dirs.pop(parent.name, None)
    peer = _claims_of(repo_root, list(peer_dirs.values()), path, head_keys)
    if not peer[0] and not peer[1]:
        return view
    held_dirs = own_dirs if parent is None else [*own_dirs, parent]
    held = _blob_atoms(repo_root, resolve_git_common_dir(repo_root), held_dirs, path, head_keys)
    out, _kept, dropped = _peer_free_bytes(
        head, view, head_keys, keys, ops, _claims_of(repo_root, own_dirs, path, head_keys), peer, set(), True,
        held, peer,
    )
    return out if dropped else view


def _journaled_drop_image(
    repo_root: Path, run_id: str, path: str, head: bytes, tree: bytes, owners: Sequence[str]
) -> Optional[bytes]:
    """HEAD plus the run's hunks of a path the candidate proved all foreign although the run's journal claims
    one of them: a peer blob taken over the whole file also holds the run's hunks. Kept and dropped as
    ``_peer_free_bytes``. None when the run journaled none of the hunks, or an ``owners`` run journaled no edit
    of ``path`` (its hunks cannot be told apart)."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc, run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    head_keys, tree_keys = ohc._key(head), ohc._key(tree)
    ops = _matched_hunks(rhc, head_keys, tree_keys)
    if not ops:
        return None
    own_dirs = [record_dir(repo_root, m) for m in sorted(ohc._lineage_ids(repo_root, run_id))]
    own = _claims_of(repo_root, own_dirs, path, head_keys)
    if not any(
        _claims_block((tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2])), own) for i1, i2, j1, j2 in _atoms(ops)
    ):
        return None
    peer_dirs = ohc._peer_dirs(repo_root, run_id, path)
    parent = ohc._chain_ask(repo_root, run_id)
    if parent is not None:
        peer_dirs.pop(parent.name, None)
    for owner in owners:
        claims = _claims_of(repo_root, [record_dir(repo_root, owner)], path, head_keys)
        if not claims[0] and not claims[1]:
            return None
    peer = _claims_of(repo_root, list(peer_dirs.values()), path, head_keys)
    held_dirs = own_dirs if parent is None else [*own_dirs, parent]
    held = _blob_atoms(repo_root, resolve_git_common_dir(repo_root), held_dirs, path, head_keys)
    view, kept, _dropped = _peer_free_bytes(
        head, tree, head_keys, tree_keys, ops, own, peer, set(), False, held, peer
    )
    return view if kept else None


def _own_hunk_views(
    repo_root: Path, run_id: str, paths: Sequence[str], live_declared: Optional[Mapping[str, Sequence[str]]] = None
) -> Dict[str, _PathView]:
    """``{path: _PathView}`` for each of ``paths`` (declared by ``run_id``, dirty beside a peer's hunks).
    ``view`` is HEAD plus only the run's hunks (``own_hunk_candidate.candidate``), or None when the worktree
    bytes carry no foreign hunk. A path with no view says why: ``drop`` when every hunk is proved foreign,
    else it is refused (coarse, no evidence, a hunk both runs touch) or unreadable. ``live_declared`` maps
    a path to the live runs also declaring it: a hunk no run printed there is kept and named ``unprinted``.
    Spawns nothing."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_candidate

    plain = {p: p.removeprefix(":(literal)") for p in paths}
    if any(p != bare for p, bare in plain.items()):
        declared = {k.removeprefix(":(literal)"): v for k, v in (live_declared or {}).items()}
        bare_views = _own_hunk_views(repo_root, run_id, list(dict.fromkeys(plain.values())), declared)
        return {p: bare_views[bare] for p, bare in plain.items()}
    unreadable = _PathView(None, False, False, (("unreadable", ""),))
    views: Dict[str, _PathView] = {}
    try:
        common = resolve_git_common_dir(repo_root)
        entries = git_state.head_blobs(repo_root, list(paths))
    except Exception:  # noqa: BLE001 -- unreadable attribution inputs
        return {p: unreadable for p in paths}
    for path in paths:
        peers = tuple((live_declared or {}).get(path) or ())
        try:
            entry = entries.get(path)
            stored = read_object(common, entry[1]) if entry else (None if path in entries else ("blob", b""))
            raw = call_io_scope.read_bytes(repo_root / path)
            if raw is None and stored is not None and not os.path.lexists(repo_root / path):
                views[path] = _PathView(None, True, False, (("deleted", ""),))
                continue
            tree = kept_work.checkin_form(repo_root, path, raw) if raw is not None else None
            if stored is None or tree is None:
                views[path] = unreadable
                continue
            res = own_hunk_candidate.candidate(repo_root, run_id, path, stored[1], tree, declared=True)
            catalog = own_hunk_candidate.is_catalog(path)
            unprinted = (
                _unprinted(res, own_hunk_candidate.candidate(repo_root, run_id, path, stored[1], tree, declared=False))
                if peers and not catalog
                else []
            )
        except (OSError, ValueError):
            views[path] = unreadable
            continue
        if catalog and "bytes" not in res:
            why = str(res.get("error") or res.get("refused") or "")
            views[path] = _PathView(None, False, False, ((own_hunk_candidate.UNSPLITTABLE, ""),), why)
            continue
        if "bytes" not in res:
            if res.get("refused") == own_hunk_candidate.PRE_STAGE_DIRT and not peers and not own_hunk_candidate._peer_dirs(repo_root, run_id, path):
                own_view = _pre_stage_views(repo_root, run_id, [path]).get(path)
                if own_view is not None:
                    views[path] = _PathView(own_view, True, False, (("pre-stage", "pre-stage"),))
                    continue
            foreign = res.get("foreign") or []
            if res.get("refused") == own_hunk_candidate.COARSE:
                image = _own_journal_image(repo_root, run_id, path, stored[1], tree)
                if image is not None:
                    views[path] = _PathView(image, True, False, (("own-journal", _owners(foreign)),))
                    continue
                try:
                    split = _stage_split_image(repo_root, run_id, path, stored[1], tree)
                except (OSError, ValueError):
                    split = None
                if split is not None:
                    views[path] = _PathView(split, True, False, (("stage-split", _owners(foreign)),))
                    continue
            proved = bool(foreign) and res.get("refused") == own_hunk_candidate.NO_EVIDENCE and all(
                e["owner"] != own_hunk_candidate.UNKNOWN_OWNER and not e.get("mixed") for e in foreign
            )
            owner = _owners(foreign) or ("" if res.get("owner") in (None, own_hunk_candidate.UNKNOWN_OWNER) else str(res["owner"]))
            if proved:
                try:
                    journaled = _journaled_drop_image(repo_root, run_id, path, stored[1], tree, owner.split(","))
                except (OSError, ValueError):
                    journaled = None
                if journaled is not None:
                    views[path] = _PathView(journaled, True, False, (("narrowed", owner),))
                    continue
            views[path] = _PathView(
                None, False, proved, (("dropped" if proved else "refused", owner),), "" if proved else _refusal_why(run_id, res, owner, repo_root, path)
            )
            continue
        try:
            # A catalog image is whole entries; a line-level narrowing would cut inside one.
            narrowed = res["bytes"] if catalog else _journal_narrowed(repo_root, run_id, path, stored[1], res["bytes"])
        except (OSError, ValueError):
            narrowed = res["bytes"]
        if narrowed != res["bytes"]:
            res = {**res, "bytes": narrowed, "excluded": [*res["excluded"], {"lines": "journal", "owner": ",".join(peers) or "peer"}]}
        excluded = res["excluded"]
        if excluded and res["bytes"] == stored[1]:
            views[path] = _PathView(None, False, True, (("dropped", _owners(excluded)),))
            continue
        named = []
        inherited = [e for e in excluded if e.get("inherited")]
        if inherited:
            named.append(("inherited", _owners(inherited)))
        if any(e.get("pre_stage") for e in excluded):
            named.append(("pre-stage", "pre-stage"))
        plain = [e for e in excluded if not e.get("inherited") and not e.get("pre_stage")]
        if plain:
            named.append(("narrowed", _owners(plain)))
        mixed = [e for e in excluded if e.get("mixed")]
        if mixed:
            named.append(("mixed", _owners(mixed)))
        if res.get("ambiguous"):
            named.append(("ambiguous", _owners(res["ambiguous"])))
        if unprinted:
            named.append(("unprinted", ",".join(peers)))
        views[path] = _PathView(res["bytes"] if excluded else None, True, False, tuple(named))
    return views


def _lineage_named(repo_root: Path, run_id: str, paths: Sequence[str]) -> set:
    """The ``paths`` an earlier run of ``run_id``'s resume lineage (``run_lineage`` minus ``run_id``) names:
    declared in its manifest or recorded as kept, touched, blobbed or printed. Dirt on such a path at stage
    time is the lineage's own prior work, not a peer's. Spawns nothing."""
    from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_candidate, run_write_prints, stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

    named: set = set()
    try:
        ancestors = sorted(run_lineage(repo_root, run_id) - {run_id})
    except Exception:  # noqa: BLE001 -- no lineage evidence: the path stays pre-stage dirt
        return named
    for prior in ancestors:
        try:
            rdir = record_dir(repo_root, prior)
            declared = stranded_sibling._declared_paths(_manifest_doc(rdir))
            recorded = {
                *(p for p, shas in kept_work.kept_fingerprints(rdir).items() if shas),
                *stranded_sibling.read(rdir),
                *own_hunk_candidate.printed_blobs(rdir),
                *(e["path"] for e in run_write_prints.print_log(repo_root, prior) if not e["dropped"]),
            }
        except Exception:  # noqa: BLE001 -- an unreadable record names nothing
            continue
        recorded = {str(p).replace("\\", "/") for p in recorded}
        named.update(p for p in paths if p.replace("\\", "/") in declared or p.replace("\\", "/") in recorded)
    return named


def _matched_hunks(rhc, old: list, new: list):
    """The changed opcodes of ``old`` against ``new``; a changed middle past the match bound is split at
    patience anchors (``anchored_opcodes``). None when a span stays too coarse to attribute."""
    if not rhc.exceeds_match_bound(old, new):
        return rhc.changed_opcodes(old, new)
    ops, coarse = rhc.anchored_opcodes(old, new, line_budget=rhc.MAX_DIFFLIB_LINES)
    return None if coarse else [op for op in ops if op[0] != "equal"]


def _pre_stage_view(head: bytes, pre: bytes, tree: bytes) -> Optional[bytes]:
    """HEAD plus only the hunks of ``tree`` that are not hunks of ``pre`` (the bytes dirty before the
    stage began), or None when no hunk is pre-stage or the spans are too coarse to attribute. A tree equal
    to ``pre`` yields ``head``. A hunk that merges an own edit with a pre-stage span differs from every
    pre-stage block and is kept whole."""
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import _key

    head_keys, pre_keys, tree_keys = _key(head), _key(pre), _key(tree)
    pre_ops = _matched_hunks(rhc, head_keys, pre_keys)
    tree_ops = _matched_hunks(rhc, head_keys, tree_keys)
    if pre_ops is None or tree_ops is None:
        return None
    pre_blocks = {(tuple(head_keys[i1:i2]), tuple(pre_keys[j1:j2])) for _t, i1, i2, j1, j2 in pre_ops}
    h_lines, t_lines = head.splitlines(True), tree.splitlines(True)
    out: List[bytes] = []
    pos = 0
    dropped = 0
    for _t, i1, i2, j1, j2 in tree_ops:
        out += h_lines[pos:i1]
        if (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2])) in pre_blocks:
            out += h_lines[i1:i2]
            dropped += 1
        else:
            out += t_lines[j1:j2]
        pos = i2
    out += h_lines[pos:]
    return b"".join(out) if dropped else None


def _pre_stage_views(repo_root: Path, run_id: str, paths: Sequence[str], skip: Sequence[str] = ()) -> Dict[str, bytes]:
    """``{path: own-hunk view}`` for each of ``paths`` the run's stage snapshot recorded as already dirty
    (``stage_dirt_snapshot.pre_stage_blobs``): HEAD plus only the hunks written since the stage. A path
    whose worktree equals its pre-stage bytes maps to its HEAD bytes (no delta). A path with no snapshot
    entry, one in ``skip``, one an earlier run of the resume lineage names (its dirt is the run's own
    prior work, so the whole file reads against HEAD), one the EM admitted through a witnessed
    ``add_writes`` line (its dirt is the run's own delta), or one that cannot be read or attributed is absent
    and stays as it is. Spawns nothing."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work, stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        record = record_dir(repo_root, run_id)
        pre = stage_dirt_snapshot.pre_stage_blobs(record)
        wanted = [p for p in paths if p in pre and p not in skip]
        if wanted:
            own_prior = _lineage_named(repo_root, run_id, wanted)
            wanted = [p for p in wanted if p not in own_prior]
        if wanted:
            from coordinator_core.ops import review_prep_bind
            from coordinator_core.ops.dispatch_emit import halted_withheld_index

            adopted = set(review_prep_bind._witnessed_add_writes(record))
            wanted = [p for p in wanted if halted_withheld_index._norm(p) not in adopted]
        if not wanted:
            return {}
        common = resolve_git_common_dir(repo_root)
        entries = git_state.head_blobs(repo_root, wanted)
    except Exception:  # noqa: BLE001 -- no evidence: the path is frozen as before
        return {}
    views: Dict[str, bytes] = {}
    for path in wanted:
        try:
            entry = entries.get(path)
            stored = read_object(common, entry[1]) if entry else None
            raw = call_io_scope.read_bytes(repo_root / path)
            pre_raw = stage_dirt_snapshot.pre_stage_bytes(record, pre[path])
            if stored is None or raw is None or pre_raw is None:
                continue
            tree = kept_work.checkin_form(repo_root, path, raw)
            pre_form = kept_work.checkin_form(repo_root, path, pre_raw)
            if tree is None or pre_form is None:
                continue
            view = _pre_stage_view(stored[1], pre_form, tree)
        except (OSError, ValueError):
            continue
        if view is not None:
            views[path] = view
    return views


def _view_hashes(own: Optional[Mapping[str, bytes]]) -> Dict[str, str]:
    """``{path: sha256}`` of each own-hunk view: the stored reply's proof the narrowing it froze still holds."""
    return {p: hashlib.sha256(b).hexdigest() for p, b in (own or {}).items()}


#: Verdict and ``review_skip.kind`` of a clean derive that finds no own delta for any declared path.
EMPTY_DIFF_VERDICT = "empty-diff"

#: ``OwnDelta.reason`` prefix of a path with no journal, baseline or new-file evidence: no own writes.
_NO_OWN_WRITES_REASON = "the path is neither new in the run, journaled, nor in its write baseline"


class _OwnDeltas(NamedTuple):
    images: Dict[str, bytes]
    none: List[str]
    failed: List[str]


def _derived_own_deltas(repo_root: Path, run_id: str, base: str, paths: Sequence[str]) -> _OwnDeltas:
    """The run's own image of each of ``paths`` whose tree bytes equal their ``base`` blob (a halt's eviction
    left the tree at base), derived by ``own_delta_live.derive_own_delta`` and, for a path parked in the
    run chain's ``evicted.json``, else from the chain's recorded own-delta blob. ``images`` holds the paths
    with an own image that differs from base; ``none`` those proven to have no own delta; ``failed`` those
    whose own delta could not be named. Never raises: a read failure puts every candidate in ``failed``."""
    candidates: List[str] = []
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.git.rollback_check import _blob_at_commit
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit import halt_tree_evict, own_delta_live
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

        common = resolve_git_common_dir(repo_root)
        base_raw: Dict[str, Optional[bytes]] = {}
        for p in paths:
            if is_magic_pathspec(p) or p.endswith("/") or is_record_path(p) or (repo_root / p).is_dir():
                continue
            sha = _blob_at_commit(common, base, p)
            stored = read_object(common, sha) if isinstance(sha, str) else None
            if isinstance(sha, str) and stored is None:
                continue
            try:
                tree = (repo_root / p).read_bytes()
            except OSError:
                tree = None
            raw = stored[1] if stored is not None else None
            if tree == raw:
                candidates.append(p)
                base_raw[p] = raw
        if not candidates:
            return _OwnDeltas({}, [], [])
        derived = own_delta_live.derive_own_delta(repo_root, run_id, candidates)
        chain = [run_id, *(r for r in _resumed_chain(repo_root, run_id) if safe_id(r))]
        evicted: set = set()
        recorded: Dict[str, str] = {}
        for name in reversed(chain):
            evicted.update(halt_tree_evict._load(record_dir(repo_root, name)))
            recorded.update(recorded_own_delta(repo_root, name))
    except Exception as exc:  # noqa: BLE001 -- an unreadable record names no own delta, and never empty-diff
        print(f"review_prep: own-delta derive failed, paths held as failed: {exc!r}", file=sys.stderr)
        return _OwnDeltas({}, [], list(candidates) or [str(p) for p in paths])
    images: Dict[str, bytes] = {}
    none: List[str] = []
    failed: List[str] = []
    for p in candidates:
        raw = base_raw[p] or b""
        same = {raw, raw.replace(b"\r\n", b"\n")}
        d = derived.get(own_delta_live._norm(p))
        if d is not None and d.image is not None and d.image not in same:
            images[p] = d.image
        elif p in evicted:
            blob = recorded.get(p)
            got = read_object(common, blob) if blob else None
            if got is None or got[0] != "blob":
                failed.append(p)
            elif got[1] in same:
                none.append(p)
            else:
                images[p] = got[1]
        elif d is not None and (d.image is not None or d.reason.startswith(_NO_OWN_WRITES_REASON)):
            none.append(p)
        else:
            failed.append(p)
    return _OwnDeltas(images, none, failed)


def _own_section(path: str, old: bytes, new: bytes) -> str:
    """One ``diff --git`` stanza of ``old`` -> ``new`` for ``path``; empty when they are equal."""
    import difflib

    def lines(blob: bytes) -> List[str]:
        return blob.decode("utf-8", "surrogateescape").splitlines(True)

    body = []
    for line in difflib.unified_diff(lines(old), lines(new), f"a/{path}", f"b/{path}", n=3, lineterm="\n"):
        body.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return f"diff --git a/{path} b/{path}\n" + "".join(body) if body else ""


def _work_entry_pairs(repo_root: Path, run_id: str, paths: Sequence[str]) -> Dict[str, tuple]:
    """``{path: (entry, post)}`` for each of ``paths`` held by the run's source-only result; empty without one.
    Raises ``SourceOnlyUnreadable``."""
    from coordinator_core.ops._path_guard import safe_id

    if not run_id or not safe_id(run_id):
        return {}
    from coordinator_core.ops.dispatch_emit.source_only_contract import entry_and_post

    found = {p: entry_and_post(repo_root, run_id, p.removeprefix(":(literal)")) for p in paths}
    return {p: pair for p, pair in found.items() if pair is not None}


def _work_entry_section(path: str, entry: Optional[bytes], post: Optional[bytes]) -> str:
    """One stanza of ``path`` from its work-entry bytes to its finished bytes; None means an absent file."""
    old, new = (b"" if b is None else b.replace(b"\r\n", b"\n") for b in (entry, post))
    section = _own_section(path, old, new)
    if entry is None:
        section = section.replace(f"--- a/{path}\n", "new file mode 100644\n--- /dev/null\n", 1)
    elif post is None:
        section = section.replace(f"--- a/{path}\n", f"deleted file mode 100644\n--- a/{path}\n", 1)
        section = section.replace(f"+++ b/{path}\n", "+++ /dev/null\n", 1)
    return section


def _narrow_frozen_diff(
    repo_root: Path, base: str, diff_path: Path, own: Mapping[str, bytes], path_bases: Optional[Mapping[str, str]] = None,
    run_id: str = "",
) -> None:
    """Rewrite the frozen worktree diff at ``diff_path`` so each path of ``own`` carries its base -> its
    own-hunk view, never a peer's hunks beside it. A path's base is its ``path_bases`` entry (the peer
    commit the freeze diffed from) else ``base``. A path of ``own`` with no section in the diff (its tree
    bytes equal base) gets one appended, base -> its own bytes. A path held by ``run_id``'s source-only result
    carries work-entry -> finished bytes instead, never its base. Raises ValueError when a base blob is
    unreadable: a diff that still holds the foreign hunks is never served."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.rollback_check import _blob_at_commit

    common = resolve_git_common_dir(repo_root)
    text = diff_path.read_bytes().decode("utf-8")
    out = []
    seen = set()
    pairs = _work_entry_pairs(repo_root, run_id, list(own))
    names = {p: p.removeprefix(":(literal)") if p in pairs else p for p in own}
    for part in re.split(r"(?m)^(?=diff --git )", text):
        hit = next((p for p, n in names.items() if part.startswith(f"diff --git a/{n} b/{n}\n")), None)
        if hit is None:
            out.append(part)
            continue
        seen.add(hit)
        if hit in pairs:
            out.append(_work_entry_section(names[hit], *pairs[hit]))
            continue
        from_base = (path_bases or {}).get(hit) or base
        sha = _blob_at_commit(common, from_base, hit)
        stored = read_object(common, sha) if isinstance(sha, str) else None
        if stored is None:
            raise ValueError(f"own-hunk view of {hit}: base blob at {from_base[:12]} unreadable")
        out.append(_own_section(hit, stored[1], own[hit]))
    for path in own:
        if path in seen:
            continue
        if path in pairs:
            section = _work_entry_section(names[path], *pairs[path])
            if section:
                if out and not out[-1].endswith("\n"):
                    out[-1] += "\n"
                out.append(section)
            continue
        sha = _blob_at_commit(common, (path_bases or {}).get(path) or base, path)
        stored = read_object(common, sha) if isinstance(sha, str) else None
        if isinstance(sha, str) and stored is None:
            raise ValueError(f"own-hunk view of {path}: base blob unreadable")
        section = _own_section(path, stored[1] if stored is not None else b"", own[path])
        if section and stored is None:
            section = section.replace(f"--- a/{path}\n", "new file mode 100644\n--- /dev/null\n", 1)
        if section:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.append(section)
    narrowed = "".join(out)
    if narrowed != text:
        diff_path.write_text(narrowed, encoding="utf-8", newline="\n")
        declare_write(diff_path)


def _cover_index(files: Sequence[str]) -> frozenset:
    """Every file in ``files`` and every directory above one: `_covers` against it is one set lookup."""
    held = set()
    for f in files:
        while f and f not in held:
            held.add(f)
            f = f.rpartition("/")[0]
    return frozenset(held)


def _covers(declared: str, files: "Sequence[str] | frozenset") -> bool:
    """True when ``declared`` names one of ``files`` or a directory holding one. Pass a `_cover_index`
    when asking many declared paths of the same files."""
    d = declared.rstrip("/")
    if isinstance(files, frozenset):
        return d in files
    return any(f == d or f.startswith(d + "/") for f in files)


def _header_only_product_paths(diff_path: Path) -> List[str]:
    """Non-bookkeeping paths a frozen diff names in `diff --git` headers: a mode-only, rename-only or
    binary stanza carries no ---/+++ lines, so `product_files` never sees it."""
    from coordinator_core.ops.review_stamp import is_product_path

    data = _read_or_none(diff_path)
    if not data:
        return []
    found: List[str] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        if line.startswith("diff --git a/") and " b/" in line:
            path = line.rsplit(" b/", 1)[1]
            if path not in found and is_product_path(path):
                found.append(path)
    return found


def _read_or_none(path: Path) -> Optional[bytes]:
    from coordinator_core.git import call_io_scope

    try:
        return call_io_scope.read_bytes(path)
    except OSError:
        return None


def _range_blob_bytes(repo_root: Path, head: str, worktree: dict) -> dict:
    """``worktree`` with each path's bytes replaced by its blob at ``head``, the bytes the range's
    diff names (None when the path is absent at ``head``). In-process object reads, no spawn.
    Trap: an unreadable ``head`` commit or tree keeps the worktree bytes for every path."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.ref_cas_retry import _root_tree

    tree = _root_tree(repo_root, head)
    spine = git_state.read_tree_spine(repo_root, list(worktree), root_tree_sha=tree) if tree else None
    if spine is None:
        return worktree
    common_dir = resolve_git_common_dir(repo_root)
    out: dict = {}
    for rel in worktree:
        parent, _, name = rel.rpartition("/")
        entry = spine.get(parent, {}).get(name)
        found = read_object(common_dir, entry[1]) if entry is not None and entry[0] != 0o40000 else None
        if entry is not None and (found is None or found[0] != "blob"):
            return worktree
        out[rel] = None if entry is None else found[1]
    return out


def _manifest_path(share: Path, slice_prefix: str) -> Path:
    return pre_review_dir(share, slice_prefix) / "manifest.json"


def _land_blob(blob: Path, data: bytes) -> bool:
    """Write ``data`` to the content-addressed ``blob`` in place (no tempfile replace); True when written.

    Trap: a crash mid-write leaves a short or torn file, so an existing blob counts only when its
    bytes equal ``data``."""
    try:
        if blob.stat().st_size == len(data) and blob.read_bytes() == data:
            return False
    except OSError:
        pass
    blob.write_bytes(data)
    return True


def _write_pre_review_snapshot(
    share: Path,
    repo_root: Path,
    slice_prefix: str,
    base: str,
    paths: List[str],
    contents: dict,
    hashes: dict,
    head: Optional[str] = None,
    bind_run_id: str = "",
) -> None:
    """Write the P3 pre-review snapshot: one blob per distinct hash plus ``manifest.json``.
    A bind call passes its given ``head`` and ``bind_run_id``, which the manifest records in place of the tree's HEAD.

    Trap: write-once. A recompute for the same ``slice_prefix`` happens precisely when review has
    already moved bytes, so an existing manifest is never rewritten and its blobs are the
    pre-review truth. Blobs land before the manifest so a manifest never names a missing blob."""
    manifest = _manifest_path(share, slice_prefix)
    if manifest.exists():
        return
    snap = manifest.parent
    snap.mkdir(parents=True, exist_ok=True)
    files = {rel: h for rel, h in hashes.items() if h is not None}
    for rel, digest in files.items():
        if _land_blob(snap / digest, contents[rel]):
            declare_write(snap / digest)
    record = {
        "base": base,
        "head": head or git_state.head_sha(repo_root),
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "paths": paths,
        "files": files,
    }
    if bind_run_id:
        record["bind_run_id"] = bind_run_id
    body = json.dumps(
        record,
        indent=2,
        sort_keys=True,
    ).encode("utf-8")
    try:
        fd = os.open(manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return
    with os.fdopen(fd, "wb") as handle:
        handle.write(body)
    declare_write(manifest)


def _write_sidecar(
    sidecar: Path, result: dict, session: str, paths: List[str], head: Optional[str], run_id: str = "",
    committed_only: bool = False,
) -> None:
    fm = {
        "agent_type": "engine:prep-freeze",
        "status": "complete",
        "lead_session_id": session,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        **{k: result[k] for k in _STORED_KEYS},
        "reviewed_sha256": result.get("reviewed_sha256", {}),
        VERDICT_JUDGED_KEY: result.get(VERDICT_JUDGED_KEY, {}),
        **({"declared_sha256": result["declared_sha256"]} if "declared_sha256" in result else {}),
        "peer_bases": result.get("peer_bases", {}),
        "peer_held": result.get("peer_held", []),
        "replaced_paths": result.get("replaced_paths", []),
        "undeclared_edits": result.get("undeclared_edits", []),
        "shared_hunks": result.get("shared_hunks", []),
        **({"touched_no_delta": result["touched_no_delta"]} if "touched_no_delta" in result else {}),
        "own_views": result.get("own_views", {}),
        "head": head or None,
        "paths": paths,
        **({"run_id": run_id} if run_id else {}),
        **({"committed_only": True} if committed_only else {}),
    }
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.dump(
        fm, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), default_flow_style=False, sort_keys=False
    ).strip()
    atomic_write_bytes(
        sidecar,
        f"---\n{text}\n---\n\n## Review prep\n\nMechanical, no-agent record: review_prep.review_prep.\n".encode("utf-8"),
    )
    declare_write(sidecar)


#: Deadline of the one re-read after a stalled run-record read; it also waits out the in-flight read.
RUN_RECORD_REREAD_DEADLINE_MS = 500.0


STALLED_CAUSE = "stalled"


def _read_run_record(path: Path) -> Tuple[Optional[dict], str]:
    """``(record, "")``, or ``(None, cause)`` with cause ``absent``, ``malformed`` or ``stalled <N> ms``.
    A stalled first read is retried once, bounded by ``RUN_RECORD_REREAD_DEADLINE_MS``."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    t0 = time.monotonic()
    got = hrr.bounded_json_state(path, hrr.JSON_READ_DEADLINE_MS)
    if got is hrr.STALLED:
        got = hrr.bounded_json_state(path, RUN_RECORD_REREAD_DEADLINE_MS, await_inflight=True)
    if isinstance(got, dict):
        return got, ""
    if got is hrr.STALLED:
        return None, f"{STALLED_CAUSE} {round((time.monotonic() - t0) * 1000)} ms"
    return None, "absent" if got is hrr.MISSING else "malformed"


class RunRecordReadStalled(ValueError):
    """A run-record read outlasted both read bounds: transient and retryable, unlike an absent or
    malformed record. The message is the same one fact a plain ValueError carried."""


def _read_failure_type(cause: str) -> type:
    """Exception type for a `_read_run_record` cause: only the `stalled <N> ms` cause is retryable."""
    return RunRecordReadStalled if cause.startswith(STALLED_CAUSE) else ValueError


MANIFEST_WAIT_S = 0.4
MANIFEST_POLL_S = 0.02


def _read_manifest(base: Path) -> Tuple[Optional[dict], str]:
    """``(manifest, cause)`` of the run record dir `base` (``_read_run_record``). While a recompose claim
    stands there the read retries, capped at `MANIFEST_WAIT_S`; with none it is a single read. The claim
    is sampled before each read, so a None read with no claim standing is final."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import recompose_in_flight

    deadline = time.monotonic() + MANIFEST_WAIT_S
    while True:
        in_flight = recompose_in_flight(base, time.time())
        manifest, cause = _read_run_record(base / "manifest.json")
        if manifest is not None or not in_flight or time.monotonic() >= deadline:
            return manifest, cause
        time.sleep(MANIFEST_POLL_S)


def declared_paths_and_held(
    repo_root: Path, run_id: str, *, leg: bool = False, own_session: str = ""
) -> Tuple[List[str], Dict[str, List[str]]]:
    """``(paths, held)``: the run's whole write set (``run_write_set``: manifest ``review_declared_paths``,
    leg footprint writes, credited chunk writes, halted-withheld paths), deduped, peer-held paths
    included, plus ``{path: [session ids]}`` for those a live session other than ``own_session`` holds.
    Review is read-only, so a path the run wrote stays reviewable when a peer touched it. An empty
    ``own_session`` lets ``_peer_held`` resolve the calling session itself. Raises ValueError (one fact)
    on an unsafe run_id, a missing manifest, a non-list-of-str field, a missing footprint under ``leg``,
    or an empty write set. Spawns nothing."""
    from coordinator_core.ops.dispatch_emit.ask_contract import LEG_FOOTPRINT_FILE, record_dir
    from coordinator_core.ops.dispatch_emit.run_write_set import run_write_set_full

    base = record_dir(repo_root, run_id)
    manifest, cause = _read_manifest(base)
    if manifest is None:
        raise _read_failure_type(cause)(f"no readable manifest for run {run_id!r}: {cause}")
    declared = manifest.get("review_declared_paths")
    if not isinstance(declared, list) or not all(isinstance(p, str) for p in declared):
        raise ValueError(f"manifest review_declared_paths for run {run_id!r} is not a list of str")
    if leg:
        footprint, cause = _read_run_record(base / LEG_FOOTPRINT_FILE)
        writes = footprint.get("writes") if footprint is not None else None
        if not isinstance(writes, list) or not all(isinstance(p, str) for p in writes):
            raise _read_failure_type(cause)(
                f"no readable leg footprint writes list for run {run_id!r}: "
                + (cause or "writes is not a list of str")
            )
    ordered, held = run_write_set_full(repo_root, run_id, own_session)
    if not ordered:
        raise ValueError(f"run {run_id!r} has no reviewable paths (none declared, or all scratch)")
    return list(ordered), held


def _predecessor_records(repo_root: Path, run_id: str, paths: Sequence[str]) -> set:
    """Those of ``paths`` under another run's record directory (``state/warp/<other>/``) that nothing the run
    itself declared names: a halt withholds a predecessor's records as ``halt-record-only`` and the write set
    carries them, but the run owns none of them. Owned means named by the manifest's ``review_declared_paths``,
    the leg footprint's ``writes`` or a credited or EM-performed plan row's ``writes``, exactly or by a
    directory entry. Unreadable declaration evidence leaves a path in: it is never dropped unverified."""
    from coordinator_core.ops.dispatch_emit.ask_contract import LEG_FOOTPRINT_FILE, RECORD_DIR_ROOT, record_dir

    root = str(RECORD_DIR_ROOT).rstrip("/")
    own = f"{root}/{run_id}/"
    candidates = [p for p in paths if p.startswith(f"{root}/") and not p.startswith(own)]
    if not candidates:
        return set()
    try:
        base = record_dir(repo_root, run_id)
        manifest, _cause = _read_manifest(base)
        footprint, fp_cause = _read_run_record(base / LEG_FOOTPRINT_FILE)
        if manifest is None or (footprint is None and fp_cause != "absent"):
            return set()
        declared = [*(manifest.get("review_declared_paths") or []), *((footprint or {}).get("writes") or [])]

        def unowned(rows: Sequence[str]) -> List[str]:
            named = [d.replace("\\", "/").rstrip("/") for d in rows if isinstance(d, str) and d]
            return [p for p in candidates if not any(p == d or p.startswith(d + "/") for d in named)]

        left = unowned(declared)
        if left:
            from coordinator_core.ops.dispatch_emit import run_write_set as rws

            sizing_rel = rws._sizing_rel(base)
            credited, em = rws._plan_row_writes(repo_root, base, manifest, sizing_rel, with_em=True)
            left = [p for p in left if p in unowned([*credited, *em])]
        return set(left)
    except Exception:  # noqa: BLE001 -- no verified evidence of what the run declared: nothing is dropped
        return set()


def declared_paths_for_run(repo_root: Path, run_id: str, *, leg: bool = False, own_session: str = "") -> List[str]:
    """``declared_paths_and_held``'s paths minus those a live peer holds: the landing-side view.
    Raises ValueError naming each peer-held path and holder when none survive."""
    ordered, held = declared_paths_and_held(repo_root, run_id, leg=leg, own_session=own_session)
    resolved = [p for p in ordered if p not in held]
    if not resolved:
        named = "; ".join(f"{p} (held by {', '.join(sids)})" for p, sids in held.items())
        raise ValueError(
            f"run {run_id!r} has no reviewable paths (none declared, or all scratch or claimed by another session)"
            + (f"; peer-held: {named}" if named else "")
        )
    return resolved


def _declared_provably_clean(repo_root: Path, declared: Sequence[str]) -> bool:
    """True when every ``declared`` entry is an indexed file whose worktree stat matches the index:
    the run left no edit on its own paths. A directory, an untracked or deleted path, or an
    unreadable index is not proof, so it answers False. No git spawn. A staged edit matches the index
    and so reads as clean: the proof is worktree-vs-index, never index-vs-HEAD."""
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    if not declared:
        return False
    scanned = stage_dirt_snapshot._stat_touched(repo_root, declared)
    if scanned is None:
        return False
    dirty, entries = scanned
    for entry in declared:
        rel = entry.replace("\\", "/")
        # `_stat_touched` never stats non-product prefixes, so absence from `dirty` proves nothing there.
        if rel.startswith(stage_dirt_snapshot._NON_PRODUCT_PREFIXES) or rel not in entries or rel in dirty:
            return False
    return True


#: Most stray edits one run adopts. Past it the candidates are shared-tree dirt (hundreds of files
#: edited by peers since the stage marker), which the run cannot be told apart from: it adopts none.
MAX_ADOPTED_UNDECLARED = 16


#: Seconds a touch event may precede the stage marker and still count: the sink clock and the marker's file-mtime clock are read separately.
_TOUCH_CLOCK_SLACK_S = 2.0


def _line_ts_before(line: bytes, since: float) -> bool:
    """True when ``line``'s ``ts`` field reads cleanly and precedes ``since``: such a line cannot count, so
    it is never decoded. Trap: any line whose ``ts`` is absent or unparsable answers False and is decoded."""
    at = line.find(b'"ts":')
    end = line.find(b",", at)
    if at < 0 or end < 0:
        return False
    try:
        return float(line[at + 5 : end]) < since
    except ValueError:
        return False


def run_touched_paths(repo_root: Path, run_id: str, session_id: str, marker_ns: int) -> List[str]:
    """The run's own recorded touches: the paths of its last measurement (``measured_rev.touched_paths``)
    plus every non-read touch event at or after the stage marker in the sink of each self session and of
    each agent that session dispatched. Reads only the run's sinks, never the index or the tree; a
    sink that cannot be read adds nothing. Coverage is recorded touches only: an edit with no touch
    record (shell redirect, external tool) is absent, and a failing session lookup returns just the
    measured paths."""
    import os

    from coordinator_core.ops.dispatch_emit import land_run, measured_rev
    from coordinator_core.session import core, touch_record

    out = set(measured_rev.touched_paths(repo_root, run_id))
    since = marker_ns / 1e9 - _TOUCH_CLOCK_SLACK_S
    try:
        hub = core.sessions_dir(str(repo_root))
        selves = _run_self_sessions(repo_root, run_id, session_id)
    except Exception:  # noqa: BLE001 -- no session view means no recorded session touches
        return sorted(out)
    try:
        with os.scandir(os.path.join(hub, ".agents")) as it:
            agent_dirs: Optional[set] = {e.name for e in it}
    except OSError:
        agent_dirs = None  # trap: an unlistable agents dir filters nothing; each sink is statted as before
    for sid in sorted(selves):
        session_dir = os.path.join(hub, sid) if hub else ""
        if not session_dir:
            continue
        sink_dirs = [session_dir]
        try:
            for row in Path(session_dir, "dispatched-agents.txt").read_text(encoding="utf-8").splitlines():
                agent_id = row.split("\t", 1)[0]
                if agent_id and (agent_dirs is None or agent_id in agent_dirs):
                    sink_dirs.append(os.path.join(hub, ".agents", agent_id))
        except OSError:
            pass
        for sink_dir in sink_dirs:
            try:
                sink = os.path.join(sink_dir, touch_record.RECORD_FILENAME)
                if os.stat(sink).st_mtime < since:
                    continue
                for member in touch_record.discover_family(sink):
                    for line in touch_record.iter_complete_lines(member.read_bytes()):
                        if _line_ts_before(line, since):
                            continue
                        try:
                            event = touch_record.decode_line(line)
                        except touch_record.MalformedRecordLine:
                            continue
                        if (
                            event.verb == touch_record.VERB_TOUCH
                            and event.kind != touch_record.KIND_READ
                            and event.timestamp >= since
                        ):
                            out.add(event.path)
            except OSError:
                continue
    return sorted(out)


def negative_space_for_run(repo_root: Path, run_id: str, declared: Sequence[str], session_id: str = "") -> List[str]:
    """Declared (or planned) file paths the run never touched: ``declared`` minus the run's recorded
    touches (``run_touched_paths``), a path modified since the stage marker counting as touched. Bounded
    by ``len(declared)`` stats; never a tracked-tree scan. Empty without a snapshot. Sorted."""
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        record = record_dir(repo_root, run_id)
    except ValueError:
        return []
    marker = stage_dirt_snapshot.read_snapshot(record)
    if marker is None:
        return []
    touched = run_touched_paths(repo_root, run_id, session_id, marker)
    return stage_dirt_snapshot.negative_space(repo_root, record, declared, touched=touched)


def _foreign_plan_doc(path: str, plan_path: str) -> bool:
    """True for a ``docs/plans`` markdown doc that is not ``plan_path``: another run's plan. An empty
    ``plan_path`` names no own plan, so no plan doc is judged foreign."""
    if not plan_path:
        return False
    norm = str(path).replace("\\", "/").removeprefix("./")
    own = plan_path.replace("\\", "/").removeprefix("./")
    return norm.startswith("docs/plans/") and norm.endswith(".md") and norm != own


def undeclared_edits_for_run(
    repo_root: Path, run_id: str, declared: Sequence[str], session_id: str = "", plan_path: str = ""
) -> List[str]:
    """The adopted half of ``undeclared_split``; see it."""
    return undeclared_split(repo_root, run_id, declared, session_id, plan_path)[0]


def undeclared_split(
    repo_root: Path, run_id: str, declared: Sequence[str], session_id: str = "", plan_path: str = ""
) -> Tuple[List[str], List[str]]:
    """``(adopted, unclaimed_dirt)``. ``unclaimed_dirt`` is stage-snapshot dirt outside the declared set
    that the run did not adopt (not in its measured delta, or unclaimed, or peer-held): listed for review
    to see, never sliced as the run's own. ``adopted`` is the paths changed since the run's stage dirt
    snapshot that none of ``declared`` covers, no live peer holds (``run_write_set._without_peer_held``)
    and a self session positively claimed (``_without_foreign_claimed``). Neither kind of candidate is
    adopted when only another run's workflow agents wrote it (``_sibling_agent_only``). Snapshot candidates
    are empty without a snapshot, and empty when every declared path is clean
    (``_declared_provably_clean``): a run with no edit of its own adopts no foreign dirt. Empty too when
    more than ``MAX_ADOPTED_UNDECLARED`` survive: the frozen diff stays the declared footprint, and only
    the measured paths among them are kept (foreign-dirt candidates are all dropped). Spawns no
    git unless a candidate survives to the peer-hold check. Candidates come from ``run_touched_paths``
    and ``declared``, not a tracked-tree stat: an undeclared edit with no touch record is not seen.
    A path in the run's own ``measured_rev.touched_paths`` is adopted whatever the snapshot, the
    declared-clean shortcut and the claim lookup say (only a live peer's hold drops it), and more than
    ``MAX_ADOPTED_UNDECLARED`` of them raises ``MeasuredOverflow`` naming them, never an empty list."""
    from coordinator_core.ops.dispatch_emit.halted_hold_release import release_scope

    with release_scope():
        return _undeclared_split(repo_root, run_id, declared, session_id, plan_path)


def _undeclared_split(
    repo_root: Path, run_id: str, declared: Sequence[str], session_id: str, plan_path: str
) -> Tuple[List[str], List[str]]:
    from coordinator_core.ops.dispatch_emit import measured_rev, stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.run_write_set import _without_peer_held

    try:
        record = record_dir(repo_root, run_id)
    except ValueError:
        return [], []
    named = {str(d).replace("\\", "/") for d in declared}
    measured_all = measured_rev.touched_paths(repo_root, run_id)
    measured = sorted({p for p in measured_all if p not in named})
    found: List[str] = []
    raw: List[str] = []
    marker = stage_dirt_snapshot.read_snapshot(record)
    if marker is not None:
        changed = sorted({*run_touched_paths(repo_root, run_id, session_id, marker), *declared, *([plan_path] if plan_path else [])})
        found = stage_dirt_snapshot.undeclared_edits(repo_root, record, declared, touched=changed)
        found = [] if not found or _declared_provably_clean(repo_root, declared) else found
        raw = list(found)
        found = _without_foreign_claimed(repo_root, found, session_id, run_id) if found else []
        if measured_all:
            found = []
    measured = [p for p in measured if not _foreign_plan_doc(p, plan_path)]
    measured = _without_sibling_owned(repo_root, measured, run_id)
    found = [p for p in found if not _foreign_plan_doc(p, plan_path)]
    theirs = _sibling_agent_only(repo_root, run_id, [*measured, *found], session_id)
    candidates = [p for p in (*measured, *found) if p not in theirs]
    kept = list(_without_peer_held(repo_root, candidates, session_id, run_id)) if candidates else []
    kept_measured = [p for p in kept if p in measured]
    if len(kept_measured) > MAX_ADOPTED_UNDECLARED:
        raise MeasuredOverflow(
            f"review.prep refused: measured-overflow: {len(kept_measured)} measured paths outside the declared "
            f"set exceed the {MAX_ADOPTED_UNDECLARED}-path adoption cap: " + "; ".join(kept_measured)
        )
    adopted = kept if len(kept) <= MAX_ADOPTED_UNDECLARED else kept_measured
    unclaimed = sorted({p for p in raw if p not in adopted and p not in named and not _foreign_plan_doc(p, plan_path)})
    return adopted, unclaimed


class MeasuredOverflow(ValueError):
    """The run measured more undeclared paths than ``MAX_ADOPTED_UNDECLARED``; the message names them."""


def stale_pins(
    repo_root: Path, run_id: str, base: str, pinned: Sequence[str], session_id: str = "", held: Optional[Mapping[str, Sequence[str]]] = None
) -> Tuple[List[str], List[str], str]:
    """``(stale, repinned, status)`` for the declared ``pinned`` paths against the run's own delta. The delta
    is ``measured_rev.touched_paths`` plus (with a stage snapshot) ``run_touched_paths``. A pinned path
    outside it whose bytes differ from its blob at ``base`` (EOL-folded) was moved by a peer alone: it is
    ``repinned`` onto the current bytes, never refused, unless the run's own-edits journal replayed over the
    ``base`` blob equals the tree bytes, the run withheld it or landed it, or it is a new file the run's own
    records name. ``stale`` holds only a pinned path inside the delta that a peer also holds, that the run
    wrote (an own-edit-journal entry) and did not withhold, and whose foreign hunks ``_own_hunk_views``
    cannot separate from the run's own. Each entry reads ``path`` or ``path (held by <sessions>)``.
    ``status`` is ``no-measured-delta`` (pins unchanged, nothing checked) when the run has no readable
    measured record, ``measured-delta-only`` when the stage snapshot was unreadable so the delta is the
    measured record alone, else ``reconciled``, and ``base-unreadable`` (nothing checked) when ``base`` has
    no readable tree to compare against. In-process object reads; spawns nothing."""
    from coordinator_core.ops.dispatch_emit import measured_rev, stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    measured = measured_rev.touched_paths(repo_root, run_id)
    if not measured:
        return [], [], "no-measured-delta"
    delta = set(measured)
    status = "reconciled"
    try:
        marker = stage_dirt_snapshot.read_snapshot(record_dir(repo_root, run_id))
        if marker is not None:
            delta |= set(run_touched_paths(repo_root, run_id, session_id, marker))
    except ValueError:
        status = "measured-delta-only"
    normed = [str(p).replace("\\", "/") for p in pinned]
    holders = {str(k).replace("\\", "/"): list(v or []) for k, v in (held or {}).items()}

    def named(p: str) -> str:
        owners = holders.get(p) or []
        return f"{p} (held by {', '.join(owners)})" if owners else p

    withheld = measured_rev._withheld_paths(repo_root, run_id)
    own_held = [
        q
        for q in normed
        if q in delta
        and holders.get(q)
        and q not in withheld
        and measured_rev._journal_records_write(repo_root, run_id, q)
    ]
    stale: List[str] = []
    if own_held:
        own_edit_recover.recover(repo_root, run_id, own_held)
        views = _own_hunk_views(repo_root, run_id, own_held)
        stale = [named(p) for p in own_held if any(outcome == "refused" for outcome, _ in views[p].named)]
    outside = [q for q in normed if q not in delta]
    if not outside:
        return stale, [], status
    tree_bytes = {p: _read_or_none(repo_root / p) for p in outside}
    base_bytes = _range_blob_bytes(repo_root, base, tree_bytes)
    if base_bytes is tree_bytes:
        return stale, [], "base-unreadable"

    def fold(data: Optional[bytes]) -> Optional[str]:
        return None if data is None else eol_folded_sha256(data)

    from coordinator_core.ops.dispatch_emit import own_edit_journal

    own_dir = record_dir(repo_root, run_id)
    lineage_ids = {run_id} | {d.name for d in own_edit_journal._lineage_dirs(own_dir)}
    journal = {}
    for key, found in own_edit_journal.entries(own_dir).items():
        mine = [e for e in found if e.get("run_id") in (None, "", *lineage_ids)]
        if mine and len(mine) == len(found):
            journal[own_edit_journal.norm_path(key)] = mine
    settled = _landed_or_withheld(repo_root, run_id, tree_bytes, held)
    settled |= _own_halt_landed(repo_root, run_id, base, [p for p in outside if p not in settled])
    own_new: Optional[frozenset] = None

    def _own_new_paths() -> frozenset:
        # A new file (absent at base) the run's own records name, adopted unedited or admitted: never foreign.
        nonlocal own_new
        if own_new is None:
            from coordinator_core.ops.dispatch_emit import own_writes

            own_new = own_writes.paths(repo_root, run_id, session_id)
        return own_new

    repinned: List[str] = []
    for p in outside:
        if p in settled:
            continue
        if p in journal:
            image = own_edit_journal.replay(base_bytes.get(p), journal[p])
            if image is not None and fold(image) == fold(tree_bytes[p]):
                continue
        if base_bytes.get(p) is None and tree_bytes[p] is not None and p in _own_new_paths():
            continue
        if fold(tree_bytes[p]) != fold(base_bytes.get(p)):
            repinned.append(named(p))
    return stale, repinned, status


_HALT_WALK_CAP = 500  # first-parent commits scanned for the run's own halt commits


def _own_halt_landed(repo_root: Path, run_id: str, base: str, paths: Sequence[str]) -> set:
    """The ``paths`` that are the run's own: its delivery doc (``docs/delivery/<yyyy-mm>/<id>.md``, ``id``
    any run in its ``run_lineage``) or a path a commit with ``record halted <id>`` in its message landed on
    the first-parent chain from HEAD back to ``base`` (at most ``_HALT_WALK_CAP`` commits). A resumed run
    re-pins against a base older than its own halt commit, so these read as foreign drift though refiring
    cannot clear them. In-process object reads, no spawn; an unreadable chain adds nothing."""
    if not paths:
        return set()
    ids = sorted(run_lineage(repo_root, run_id))
    own = {p for p in paths if any(re.fullmatch(rf"docs/delivery/[^/]+/{re.escape(i)}\.md", p) for i in ids)}
    rest = set(paths) - own
    sha = git_state.head_sha(repo_root)
    needles = tuple(f"record halted {i}" for i in ids)
    for _ in range(_HALT_WALK_CAP):
        if not rest or not sha or sha == base:
            break
        commit = git_state.read_commit(repo_root, sha)
        if commit is None:
            break
        parent = commit.parents[0] if commit.parents else None
        if parent is not None and any(n in commit.message for n in needles):
            changes = git_state.diff_commit_trees(repo_root, parent, sha) or ()
            landed = {c.path for c in changes} & rest
            own |= landed
            rest -= landed
        sha = parent
    return own


def _landed_or_withheld(
    repo_root: Path, run_id: str, tree_bytes: Mapping[str, Optional[bytes]], held: Optional[Mapping[str, Sequence[str]]] = None
) -> set:
    """Pinned paths that are no live drift: the run withheld them, or their tree bytes (EOL-folded)
    equal HEAD's, so the change landed. A path a live peer holds never settles by landing: HEAD at it may
    be that peer's commit, so it is compared at its HEAD blob instead. Trap: an unreadable HEAD tree settles
    nothing by bytes."""
    from coordinator_core.ops.dispatch_emit import run_withhold

    settled = set(run_withhold.read(run_withhold.lineage_dirs(repo_root, run_id))) & set(tree_bytes)
    head = git_state.head_sha(repo_root)
    head_bytes = _range_blob_bytes(repo_root, head, dict(tree_bytes)) if head else None
    if head_bytes is not None:
        for p, data in tree_bytes.items():
            if p in head_bytes and not (held or {}).get(p) and head_bytes[p] is not data and (
                None if data is None else eol_folded_sha256(data)
            ) == (None if head_bytes[p] is None else eol_folded_sha256(head_bytes[p])):
                settled.add(p)
    return settled


def _without_foreign_claimed(
    repo_root: Path, found: Sequence[str], session_id: str, run_id: str
) -> List[str]:
    """``found`` narrowed to dirt the run positively wrote: a path stays only when a self session
    (``land_run._firing_sessions`` plus prior-pass sessions) holds a write claim on it. A path with no
    claimant, only foreign claimants, an unanswerable lookup, or a failing attribution is foreign and
    is dropped: absence of a witness is never evidence the run wrote it. A claimed path a live or halted
    sibling run owns (``_halted_sibling_owned``) is dropped too. One claim lookup; spawns nothing."""
    try:
        from coordinator_core.ops.dispatch_emit import land_run
        from coordinator_core.session import claim_index, touch_record

        selves = _run_self_sessions(repo_root, run_id, session_id) | lineage_self_sessions(repo_root, run_id)
        table = land_run._bounded_claim_lookup(claim_index, list(found), str(repo_root))
        kinds = getattr(table, "recorded_kind", None) or {}

        def writers(path: str) -> List[str]:
            claimants = table.get(path, [])
            return [s for s in claimants if touch_record.kind_blocks_a_peer_commit(kinds.get(path, {}).get(s))]

        claimed = [path for path in found if any(s in selves for s in writers(path))]
        sibling = (
            _sibling_declared(repo_root, claimed, run_id)
            | _cotenant_named(repo_root, claimed, run_id)
            | _halted_sibling_owned(repo_root, claimed, run_id)
        )
        return [path for path in claimed if path not in sibling]
    except Exception:  # noqa: BLE001 -- no witness is foreign: a failing attribution drops every candidate
        return []


def _without_sibling_owned(repo_root: Path, paths: Sequence[str], run_id: str) -> List[str]:
    """``paths`` minus those a live or halted-unlanded sibling run declares or records that this run's own
    edit journal never wrote: a measured set can hold a sibling's file (shared session), and a sibling's file
    is the sibling's. An unknowable sibling view drops nothing."""
    if not paths:
        return list(paths)
    try:
        from coordinator_core.ops.dispatch_emit import own_edit_journal
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        sibling = (
            _sibling_declared(repo_root, paths, run_id)
            | _cotenant_named(repo_root, paths, run_id)
            | _halted_sibling_owned(repo_root, paths, run_id)
        )
        if not sibling:
            return list(paths)
        journal = own_edit_journal.entries(record_dir(repo_root, run_id))
        return [p for p in paths if p not in sibling or journal.get(own_edit_journal.norm_path(p))]
    except Exception:  # noqa: BLE001 -- no sibling view: the measured path stays
        return list(paths)


def _sibling_agent_only(repo_root: Path, run_id: str, paths: Sequence[str], session_id: str) -> set:
    """Those of ``paths`` that only another run's workflow agents wrote. Writers are the agents of own-edit-miss
    rows and of recent run dirs' own journals; ``run_write_prints.workflow_owner`` names each agent's run,
    whether or not that run is live. A path is never listed when this run's journal or print log holds it, when
    any writer resolves to no run, when any writer's run is this one or its own lineage, or when a shell command
    of one of this run's agents may have written it (``own_edit_recover.shell_writes``). A main-session write
    that left no miss row or journal line is not seen. An unreadable input lists nothing. Spawns nothing."""
    if not paths:
        return set()
    try:
        from coordinator_core.git import call_io_scope
        from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints, stranded_sibling
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, read_run_stage, record_dir
        from coordinator_core.ops.dispatch_emit.resume_gate import _owners

        mine = set(own_edit_journal.entries(record_dir(repo_root, run_id)))
        mine |= {e["path"] for e in run_write_prints.print_log(repo_root, run_id) if not e["dropped"]}
        wanted = {p for p in paths if own_edit_journal.norm_path(p) not in mine}
        if not wanted:
            return set()
        writers = {
            path: set(agents)
            for path, agents in own_edit_recover.missed_writers(repo_root, run_id, sorted(wanted)).items()
        }
        base = Path(repo_root) / RECORD_DIR_ROOT
        peers = call_io_scope.memo(
            "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
        )
        for _name, rdir in peers:
            raw = call_io_scope.read_bytes(own_edit_journal.journal_path(rdir))
            for line in (raw or b"").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                    continue
                path, agent = own_edit_journal.norm_path(row["path"]), row.get("agent_id")
                if path in wanted and isinstance(agent, str):
                    writers.setdefault(path, set()).add(agent)
        if not writers:
            return set()
        sessions = sorted({*_owners(read_run_stage(repo_root, run_id) or {}), *([session_id] if session_id else [])})
        owners: Dict[str, Optional[str]] = {}
        for agent in sorted(set().union(*writers.values())):
            hit = next(
                (h for s in sessions if (h := run_write_prints.workflow_owner(repo_root, s, agent, (run_id,)))), None
            )
            owners[agent] = hit[0] if hit else None
        runs = {run for run in owners.values() if run}
        ours = {run_id} | _own_kin(repo_root, run_id, sorted(runs))
        theirs = {p for p, agents in writers.items() if all(owners[a] and owners[a] not in ours for a in agents)}
        if theirs:
            theirs -= own_edit_recover.shell_writes(repo_root, run_id, sorted(wanted))
        return theirs
    except Exception:  # noqa: BLE001 -- no evidence of another writer: every path stays a candidate
        return set()


def _sibling_declared(repo_root: Path, paths: Sequence[str], run_id: str) -> set:
    """Those of ``paths`` another live run declares by exact path, a sibling fired from this run's own
    session included: a session claim cannot tell sibling runs apart, a run's declaration can. A bare
    prefix declaration never counts, so it cannot swallow this run's genuine undeclared write. Raises
    when the live-run view is unknowable."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    view = wrd._peer_view(repo_root, "", None, None, run_id)
    if view is None:
        raise ValueError("live sibling declarations unreadable")
    wanted = {wrd._norm(p) for p in paths}
    return {p for _, _, _, declared, _, withheld in view for p in wanted & declared - withheld}


def _cotenant_named(repo_root: Path, paths: Sequence[str], run_id: str) -> set:
    """Those of ``paths`` another live run's own record names: under a directory it declares, or a kept
    fingerprint, stranded touch, printed blob or logged print of it. A session claim cannot tell a sibling
    fired from this run's session apart, a sibling's record can. Read-only; the record reads are
    ``_peer_evidence``'s, memoised per call scope. Raises when the live-run view is unknowable."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import (
        kept_work, own_hunk_candidate, run_token, run_write_prints, stranded_sibling,
    )
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    view = wrd._peer_view(repo_root, "", None, None, run_id)
    if view is None:
        raise ValueError("live sibling declarations unreadable")
    wanted = {wrd._norm(p) for p in paths}
    named: set = set()
    for _, _, _, declared, prefixes, withheld in view:
        for entry in (*declared, *prefixes):
            root = entry.rstrip("/")
            if root:
                named |= {p for p in wanted if p == root or p.startswith(root + "/")} - withheld
    base = Path(repo_root) / RECORD_DIR_ROOT
    peers = call_io_scope.memo(
        "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
    )
    for name, rdir in peers:
        if not wanted - named:
            break
        if not run_token.is_live(repo_root, name):
            continue
        kept, touched, blobs = call_io_scope.memo(
            "own-hunk-recorded", str(rdir),
            lambda rdir=rdir: (kept_work.kept_fingerprints(rdir), stranded_sibling.read(rdir), own_hunk_candidate.printed_blobs(rdir)),
        )
        recorded = {*(p for p, shas in kept.items() if shas), *touched, *blobs}
        recorded.update(e["path"] for e in run_write_prints.print_log(repo_root, name) if not e["dropped"])
        named |= wanted & {wrd._norm(p) for p in recorded}
    return named


def _halted_sibling_owned(repo_root: Path, paths: Sequence[str], run_id: str) -> set:
    """Those of ``paths`` a halted, unlanded sibling run owns: declared by exact path in its manifest, or in
    its own edit journal, withheld set or kept fingerprints. A path this run's own edit journal wrote is its
    own and never listed. A run in this run's lineage, and a landed, resumed or token-only run, owns
    nothing here (``warp_run_deliverable._halted`` is true only for a ``halted`` marker). No spawn; the
    record reads are memoised per call scope. Raises on an unreadable view."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import kept_work, own_edit_journal, run_withhold, stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

    wanted = {wrd._norm(p) for p in paths}
    base = Path(repo_root) / RECORD_DIR_ROOT
    peers = call_io_scope.memo(
        "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
    )
    kin = _own_kin(repo_root, run_id, [name for name, _ in peers])

    def journaled(rdir: Path) -> set:
        # trap: ``entries`` walks the lineage (a sizing-sibling scan per run dir); the sibling's own file is the evidence
        try:
            raw = own_edit_journal.journal_path(rdir).read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return set()
        out: set = set()
        for line in raw.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("path"), str):
                out.add(own_edit_journal.norm_path(rec["path"]))
        return out

    def recorded(rdir: Path) -> frozenset:
        kept = kept_work.kept_fingerprints(rdir)
        return frozenset(
            wrd._norm(p)
            for p in (
                *stranded_sibling._declared_paths(_manifest_doc(rdir)),
                *journaled(rdir),
                *run_withhold.read([rdir]),
                *(p for p, shas in kept.items() if shas),
            )
        )

    named: set = set()
    for name, rdir in peers:
        if not wanted - named:
            break
        if name in kin or not wrd._halted(repo_root, name):
            continue
        named |= wanted & call_io_scope.memo("review-prep-halted-owned", str(rdir), lambda rdir=rdir: recorded(rdir))
    if not named:
        return named
    own = own_edit_journal.entries(record_dir(repo_root, run_id))
    return {p for p in named if not own.get(own_edit_journal.norm_path(p))}


def _unfrozen_reply(
    unfrozen: Mapping[str, Tuple[str, List[str]]], shared_hunks: List[dict], reply: Optional[dict] = None,
) -> dict:
    paths = sorted(unfrozen)
    first = paths[0]
    cause, owners = unfrozen[first]
    error = f"review.prep: no own delta frozen for {first}: {cause} (sibling owners: {', '.join(owners) or 'none named'})"
    return {
        **(_fail(error) if reply is None else reply),
        "error": error, "review_skip": None, "shared_hunks": shared_hunks, "unfrozen_paths": paths,
    }


_HUNK_TEXT_CAP = 1000
_HUNKS_PER_PATH_CAP = 10
_UNATTRIBUTED_REASON = "unattributed-shell-edit"


def _hunk(lines: str, text: str) -> dict:
    cut = len(text) > _HUNK_TEXT_CAP
    return {"lines": lines, "text": text[:_HUNK_TEXT_CAP], **({"cut": True} if cut else {})}


def _unattributed_hunks(repo_root: Path, run_id: str, path: str, head: bytes, tree: bytes, view: bytes) -> List[dict]:
    """The hunks of ``tree`` against ``head`` that ``view`` (HEAD plus what the diff holds) lacks and no peer's
    journal or recorded blob claims."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc, run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if tree == head or tree == view:
        return []
    head_keys, tree_keys, view_keys = ohc._key(head), ohc._key(tree), ohc._key(view)
    ops = _matched_hunks(rhc, head_keys, tree_keys)
    if ops is None:
        return [_hunk("all", tree.decode("utf-8", "replace"))]
    held = {
        (tuple(head_keys[i1:i2]), tuple(view_keys[j1:j2]))
        for i1, i2, j1, j2 in _atoms(_matched_hunks(rhc, head_keys, view_keys) or [])
    }
    peer_dirs = ohc._peer_dirs(repo_root, run_id, path)
    parent = ohc._chain_ask(repo_root, run_id)
    if parent is not None:
        peer_dirs.pop(parent.name, None)
    for member in ohc._lineage_ids(repo_root, run_id):
        peer_dirs.pop(record_dir(repo_root, member).name, None)
    peer = _claims_of(repo_root, list(peer_dirs.values()), path, head_keys)
    blobs = _blob_atoms(repo_root, resolve_git_common_dir(repo_root), list(peer_dirs.values()), path, head_keys)
    head_set = set(head_keys)
    spans: List[list] = []
    for i1, i2, j1, j2 in _atoms(ops):
        block = (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2]))
        if block in held or block in blobs or _claims_block(block, peer) or _merged_into(block[1], peer[1], head_set):
            continue
        if spans and spans[-1][1] == i1 and spans[-1][3] == j1:
            spans[-1][1], spans[-1][3] = i2, j2
        else:
            spans.append([i1, i2, j1, j2])
    hunks = []
    for i1, i2, j1, j2 in spans[:_HUNKS_PER_PATH_CAP]:
        text = "\n".join(
            [*("-" + ln.decode("utf-8", "replace") for ln in head_keys[i1:i2]),
             *("+" + ln.decode("utf-8", "replace") for ln in tree_keys[j1:j2])]
        )
        hunks.append(_hunk(f"{j1 + 1}-{j2}" if j2 > j1 + 1 else str(j1 + 1), text))
    if len(spans) > _HUNKS_PER_PATH_CAP:
        hunks[-1]["cut"] = True
    return hunks


def _unattributed_edits(
    repo_root: Path, run_id: str, paths: Sequence[str], sliced: Sequence[str], views: Mapping[str, Optional[bytes]]
) -> List[dict]:
    """One ``{path, hunks, cause}`` per declared path the run wrote from the shell whose delta is missing from the
    slices in whole or part. Spawns nothing."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work

    wanted = {}
    for p in paths:
        bare = str(p).removeprefix(":(literal)").replace("\\", "/")
        if is_magic_pathspec(bare) or bare.endswith("/") or is_record_path(bare) or not _inside_repo(bare):
            continue
        if not (repo_root / bare).is_dir():
            wanted[bare] = p
    if not wanted:
        return []
    written = own_edit_recover.shell_writes(repo_root, run_id, sorted(wanted))
    if not written:
        return []
    index = _cover_index(sliced)
    common = resolve_git_common_dir(repo_root)
    heads = git_state.head_blobs(repo_root, sorted(written))
    entries: List[dict] = []
    for path in sorted(written):
        in_slices = _covers(path, index)
        view = views.get(path, views.get(str(wanted[path])))
        if in_slices and view is None:
            continue
        try:
            stored = read_object(common, heads[path][1]) if path in heads and heads[path] else None
            head = stored[1] if stored is not None else b""
            raw = _read_or_none(repo_root / path)
            tree = b"" if raw is None else kept_work.checkin_form(repo_root, path, raw)
            if tree is None or (path in heads and stored is None):
                raise ValueError("unreadable")
            hunks = _unattributed_hunks(repo_root, run_id, path, head, tree, view if in_slices else head)
        except (OSError, ValueError):
            entries.append({"path": path, "hunks": [], "cause": "written from the shell; its bytes are unreadable"})
            continue
        if hunks:
            cause = "written from the shell; no record attributes these hunks"
        elif in_slices:
            continue
        elif tree == head:
            cause = "written from the shell; the file equals HEAD"
        else:
            cause = "written from the shell; every hunk is claimed by a peer's records"
        entries.append({"path": path, "hunks": hunks, "cause": cause})
    return entries


def _store_unattributed(sidecar: Path, fm: dict, split: Any) -> None:
    text = yaml.dump(
        fm, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), default_flow_style=False, sort_keys=False
    ).strip()
    atomic_write_bytes(sidecar, rebuild(split, text).encode("utf-8"))


def unattributed_summary(entries: Sequence[Mapping]) -> str:
    """``path lines a-b, c`` per entry that names hunks, joined by ``; ``."""
    return "; ".join(
        f"{e['path']} lines {', '.join(str(h.get('lines')) for h in e['hunks'])}" if e.get("hunks")
        else f"{e['path']} (no hunk)"
        for e in entries
    )


def _with_unattributed(
    repo_root: Path, run_id: str, reply: dict, paths: Sequence[str], views: Mapping[str, Optional[bytes]]
) -> dict:
    """``reply`` carrying ``unattributed_edits``, also written into its stored record."""
    sidecar = fm = split = None
    named = reply.get("sidecar_path")
    if named:
        sidecar = repo_root / str(named)
        try:
            split = split_frontmatter(sidecar.read_text(encoding="utf-8"))
            fm = _safe_load(split.fm_text) if split else None
        except (OSError, yaml.YAMLError):
            fm = None
    full = fm if isinstance(fm, dict) else reply
    sliced = [f for s in full.get("slices") or [] for f in _file_list(s.get("files"))]
    entries = _unattributed_edits(repo_root, run_id, paths, sliced, views)
    named_paths = {e["path"] for e in entries}

    def relabel(excluded: Sequence[dict]) -> List[dict]:
        return [
            {**x, "reason": _UNATTRIBUTED_REASON}
            if x.get("reason") == "no-delta" and x.get("path") in named_paths else x
            for x in excluded or []
        ]

    if isinstance(fm, dict):
        updated = {**fm, "excluded": relabel(fm.get("excluded"))}
        updated.pop("unattributed_edits", None)
        if entries:
            updated["unattributed_edits"] = entries
        if updated != fm:
            _store_unattributed(sidecar, updated, split)
    reply = {k: v for k, v in reply.items() if k != "unattributed_edits"}
    if not entries:
        return reply
    reply["unattributed_edits"] = entries
    reply["excluded"] = relabel(reply.get("excluded"))
    with_hunks = [e for e in entries if e["hunks"]]
    if with_hunks and (reply.get("error") or not sliced):
        detail = "; ".join(
            f"{e['path']} " + " ".join(f"[lines {h['lines']}: {h['text']}]" for h in e["hunks"]) for e in with_hunks
        )
        prior = reply.get("error") or "review.prep: nothing sliced"
        reply["error"] = f"{prior}; unattributed shell edits: {detail}"
        reply["review_skip"] = None
        reply["verdict"] = None
    return reply


def _bare(path: object) -> str:
    return str(path).removeprefix(":(literal)").replace("\\", "/")


def _catalog(path: object) -> bool:
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate

    return own_hunk_candidate.is_catalog(_bare(path))


def _dirty_catalogs(repo_root: Path, paths: Sequence[str]) -> set:
    """The generated catalogs among ``paths`` whose worktree bytes differ from HEAD; all of them when unreadable."""
    catalogs = [p for p in paths if _catalog(p)]
    if not catalogs:
        return set()
    from coordinator_core.contract.catalog_entry_split import load_images

    try:
        head, tree = load_images(repo_root)
    except Exception:  # noqa: BLE001 -- unreadable: attribution then drops the path with its reason
        return set(catalogs)
    return {p for p in catalogs if head.get(_bare(p)) != tree.get(_bare(p))}


def _all_withheld_reply(
    repo_root: Path, params: dict, base: str, head: str, withheld: Sequence[str],
    group_index: Optional[int], group_count: Optional[int],
) -> dict:
    """The empty-diff reply of a run whose every path is withheld: no slices, no error, so it reaches its commit."""
    plan_path = str(params.get("plan_path") or "")
    session = str(params.get("session_id") or "")
    reply = _fail("")
    reply.update(
        plan_id=_plan_id(repo_root, plan_path) if plan_path else "",
        share_dir=_rel(Path(share_dir(str(repo_root), session)), repo_root) if session else "",
        basis="range" if head else "worktree",
        run_base_sha=base,
        verdict=EMPTY_DIFF_VERDICT,
        review_skip={"kind": EMPTY_DIFF_VERDICT, "paths": sorted(withheld)},
        error=None,
    )
    return _for_group(reply, group_index, group_count)


@register_op("review.prep")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "review.prep". Params: ``base`` (str sha), exactly one of ``paths`` (list[str]) and
    ``run_id`` (str; the run's declared paths are read from its record), optional ``leg`` (bool,
    only with ``run_id``; requires the leg footprint; the run's whole write set is reviewed
    either way), ``slice_prefix``
    (str), ``plan_path`` (str), optional ``session_id``, and exactly one of ``head`` (str,
    committed range mode) or ``worktree: true``; optional ``committed_only`` (bool, with ``head`` only: the
    slice is exactly ``base..head``, never working-tree bytes). With ``run_id`` the slice prefix is always
    ``review_slice_id.run_prep_slice_prefix(run_id, base)``: a typed ``slice_prefix`` is ignored
    and may be omitted; with ``paths`` it is required. Optional ``group_index`` / ``group_count`` (ints,
    together) return only that slice group. Keying scope: show_top."""
    from coordinator_core.git.call_io_scope import call_io_scope

    def _scoped() -> dict:
        # One scope for the whole call: peer records and worktree files are each read once across the declared-path,
        # hold-scan, own-hunk, parse-gate, freeze and content-hash legs.
        with call_io_scope():
            return _handle(params, repo_root)

    return review_prep_legs.run(_scoped)


def _handle(params: dict, repo_root: Optional[Path]) -> dict:
    if repo_root is None:
        return _fail("review.prep requires a show_top-keyed dispatch; repo_root was not supplied")
    paths = params.get("paths")
    run_id = params.get("run_id")
    leg = params.get("leg")
    bind_run_id = params.get("bind_run_id")
    bind_added: List[str] = []
    if bind_run_id is not None:
        if run_id is not None or leg is not None:
            return _fail("review.prep bind_run_id takes no run_id or leg")
        if not isinstance(bind_run_id, str) or not bind_run_id:
            return _fail("review.prep bind_run_id must be a non-empty string")
        from coordinator_core.ops import review_prep_bind

        if params.get("regenerate"):
            return review_prep_bind.regenerate(repo_root, bind_run_id)
        if not isinstance(paths, list) or not paths:
            return _fail("review.prep bind_run_id requires params.paths as a non-empty list")
        if not _SHA_RE.match(str(params.get("base") or "")):
            return _fail("base must be a lowercase commit sha")
        checked = review_prep_bind.check_bind(repo_root, bind_run_id, paths)
        if not checked["ok"]:
            return _fail(str(checked["refusal"]))
        paths = checked["paths"]
        bind_added = list(checked["added"])
    if run_id is not None:
        if paths is not None:
            return _fail("review.prep takes exactly one of paths or run_id")
        if not isinstance(run_id, str) or not run_id:
            return _fail("review.prep run_id must be a non-empty string")
        if leg is not None and not isinstance(leg, bool):
            return _fail("review.prep leg must be a boolean")
        try:
            with review_prep_legs.leg("handler.declared_paths"):
                paths, held_by_peer = declared_paths_and_held(
                    repo_root, run_id, leg=bool(leg), own_session=str(params.get("session_id") or "")
                )
        except RunRecordReadStalled as exc:
            return _fail(f"{REVIEW_PREP_BUSY_PREFIX} {exc}; re-run the same call")
        except ValueError as exc:
            return _fail(str(exc))
        foreign_records = _predecessor_records(repo_root, run_id, paths)
        if foreign_records:
            paths = [p for p in paths if p not in foreign_records]
            held_by_peer = {p: v for p, v in held_by_peer.items() if p not in foreign_records}
            if not paths:
                return _fail(f"run {run_id!r} has no reviewable paths (every declared path is a predecessor run record)")
        try:
            with review_prep_legs.leg("handler.undeclared_edits"):
                undeclared, unclaimed_dirt = undeclared_split(
                    repo_root, run_id, paths, str(params.get("session_id") or ""), plan_path=str(params.get("plan_path") or "")
                )
        except MeasuredOverflow as exc:
            return _fail(str(exc))
        with review_prep_legs.leg("handler.negative_space"):
            negative = negative_space_for_run(repo_root, run_id, paths, str(params.get("session_id") or ""))
        declared_pins = list(paths)
        paths = [*paths, *undeclared]
    else:
        declared_pins = []
        undeclared = []
        unclaimed_dirt = []
        negative = []
        held_by_peer = {}
        if leg is not None:
            return _fail("review.prep leg is accepted only with run_id")
        if not isinstance(paths, list):
            return _fail("review.prep requires params.paths as a list")
    head = str(params.get("head") or "")
    if bool(head) == bool(params.get("worktree")):
        return _fail("review.prep requires exactly one of head (range mode) or worktree=true")
    group_index, group_count = params.get("group_index"), params.get("group_count")
    if any(v is not None and (isinstance(v, bool) or not isinstance(v, int)) for v in (group_index, group_count)):
        return _fail("review.prep group_index and group_count must be integers")
    base = str(params.get("base") or "")
    if run_id is not None:
        if not _SHA_RE.match(base):
            return _fail("base must be a lowercase commit sha")
        from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

        slice_prefix = run_prep_slice_prefix(run_id, base)
        with review_prep_legs.leg("handler.stale_pins"):
            stale, repinned_peer_drift, pin_reconcile = stale_pins(
                repo_root, run_id, base, declared_pins, str(params.get("session_id") or ""), held_by_peer
            )
        if stale:
            return _fail("review.prep refused: stale-pin: " + "; ".join(stale))
    elif bind_run_id is not None:
        from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

        pin_reconcile = ""
        repinned_peer_drift = []
        slice_prefix = run_prep_slice_prefix(bind_run_id, base)
    else:
        pin_reconcile = ""
        repinned_peer_drift = []
        slice_prefix = str(params.get("slice_prefix") or "")
    live_runs = live_runs_from_params(params.get("live_runs"))
    if params.get("live_runs") and live_runs is None:
        return _fail("review.prep params.live_runs must map run ids to objects")
    run_id = str(params.get("run_id") or "")
    halted_foreign: List[str] = []
    own_hunk_bytes: Dict[str, Optional[bytes]] = {}
    shared_hunks: List[dict] = []
    held: Dict[str, str] = {}
    own_deltas = _OwnDeltas({}, [], [])
    foreign_withheld: List[str] = []
    unfrozen: Dict[str, Tuple[str, List[str]]] = {}
    left_out: Dict[str, Tuple[str, List[str]]] = {}
    declared_set = {str(p).removeprefix(":(literal)").replace("\\", "/") for p in declared_pins}

    def _declared(p: object) -> bool:
        return str(p).removeprefix(":(literal)").replace("\\", "/") in declared_set

    if run_id:
        from coordinator_core.ops.dispatch_emit.measured_rev import _withheld_paths

        own_withheld = _withheld_paths(repo_root, run_id)
        if own_withheld:
            dropped = [str(p) for p in paths if _bare(p) in own_withheld]
            paths = [p for p in paths if _bare(p) not in own_withheld]
            declared_pins = [p for p in declared_pins if _bare(p) not in own_withheld]
            if dropped and not paths:
                return _all_withheld_reply(repo_root, params, base, head, dropped, group_index, group_count)
            held_by_peer = {p: v for p, v in held_by_peer.items() if str(p).replace("\\", "/") not in own_withheld}
            undeclared = [p for p in undeclared if str(p).replace("\\", "/") not in own_withheld]
        from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _foreign_withheld_only as foreign_only
        from coordinator_core.ops.dispatch_emit.land_run import foreign_halted_withheld

        with review_prep_legs.leg("handler.halted_withheld"):
            held = foreign_halted_withheld(repo_root, run_id, str(params.get("plan_path") or "") or None, [str(p) for p in paths])
            # A catalog is owned per op entry, so a peer's file-level claim does not decide it.
            foreign_withheld = sorted(
                p for p in foreign_only(repo_root, run_id, sorted(held), held=held) if not _catalog(p)
            )
        if foreign_withheld:
            for p in foreign_withheld:
                if not _declared(p):
                    continue
                unfrozen[p] = ("every hunk is withheld by a halted peer's claim", [held[p]] if held.get(p) else [])
            paths = [p for p in paths if str(p) not in foreign_withheld]
            held_by_peer = {p: v for p, v in held_by_peer.items() if p not in foreign_withheld}
            undeclared = [p for p in undeclared if p not in foreign_withheld]
            held = {p: r for p, r in held.items() if p not in foreign_withheld}
        if live_runs is None and not head:
            halted_foreign = [str(p) for p in paths if str(p) in held]
    try:
        entry_pairs = _work_entry_pairs(repo_root, run_id or bind_run_id or "", [str(p) for p in paths])
    except ValueError as exc:
        return _fail(f"review.prep refused: {exc}")
    # A source-only path is measured from work entry, so no base-relative attribution applies to it.
    halted_foreign = [p for p in halted_foreign if p not in entry_pairs]
    if run_id and not head:
        with review_prep_legs.leg("handler.peer_hunks"):
            evidence = _peer_evidence(
                repo_root, run_id, [str(p) for p in paths if str(p) not in {*halted_foreign, *entry_pairs}]
            )
            # A peer's dirt in a catalog is often unrecorded, so a dirty one is attributed without evidence.
            dirty_catalogs = _dirty_catalogs(
                repo_root, [str(p) for p in paths if _declared(p) and str(p) not in entry_pairs]
            )
            attributed = [
                str(p) for p in paths if str(p) in halted_foreign or str(p) in evidence or str(p) in dirty_catalogs
            ]
            if attributed:
                own_edit_recover.recover(repo_root, run_id, [p.removeprefix(":(literal)") for p in attributed])
            views = _own_hunk_views(repo_root, run_id, attributed, evidence) if attributed else {}
            views = _lineage_owned_views(repo_root, run_id, views, halted_foreign)
        shared_hunks = [
            {"path": p, "owner": owner, "outcome": outcome, **({"reason": v.why} if outcome == "unsplittable" else {})}
            for p, v in sorted(views.items()) for outcome, owner in v.named
        ]
        failures = {
            "unreadable": "shared-file attribution inputs are unreadable",
            "refused": "shared-file hunk attribution was refused",
        }
        failed_peer_views = {
            p: (
                failures[outcome] + (f" ({views[p].why})" if views[p].why else ""),
                sorted({*evidence[p], *owner.split(",")} - {""}),
            )
            for p in evidence if _inside_repo(p) and not _catalog(p)
            for outcome, owner in views[p].named if outcome in failures
            if _declared(p)
        }
        if not any(_inside_repo(str(p)) and not is_record_path(str(p)) for p in paths):
            failed_peer_views = {}
        from coordinator_core.ops.dispatch_emit import landing_remedy

        try:
            landing_remedy.record_review_left_out(repo_root, run_id, paths, failed_peer_views)
        except (OSError, ValueError):
            refusal = _unfrozen_reply(failed_peer_views, shared_hunks) if failed_peer_views else _fail(
                f"review.prep: {landing_remedy.REVIEW_LEFT_OUT_FILE} of run {run_id} cannot be read or written"
            )
            return _with_unattributed(repo_root, run_id, refusal, [p for p in declared_pins if not _catalog(p)], {})
        if failed_peer_views:
            left_out = failed_peer_views
            unfrozen.update(left_out)
            paths = [p for p in paths if str(p) not in left_out]
            held_by_peer = {p: v for p, v in held_by_peer.items() if p not in left_out}
            undeclared = [p for p in undeclared if p not in left_out]
            held = {p: r for p, r in held.items() if p not in left_out}
            halted_foreign = [p for p in halted_foreign if p not in left_out]
            evidence = {p: v for p, v in evidence.items() if p not in left_out}
            views = {p: v for p, v in views.items() if p not in left_out}
        from coordinator_core.ops.dispatch_emit import measured_rev

        own_measured = set(measured_rev.touched_paths(repo_root, run_id))
        gone = {p for p in halted_foreign if not views[p].has_view and p not in own_measured and not _catalog(p)} | {
            p for p in evidence if views[p].drop and not _catalog(p)
        }
        own_hunk_bytes = {p: v.view for p, v in views.items() if v.view is not None}
        # A catalog with no own entry, or one that cannot be split, leaves review without halting it.
        catalog_out = {p for p, v in views.items() if _catalog(p) and (v.drop or not v.has_view)}
        if catalog_out:
            paths = [p for p in paths if str(p) not in catalog_out]
            held_by_peer = {p: v for p, v in held_by_peer.items() if p not in catalog_out}
            undeclared = [p for p in undeclared if p not in catalog_out]
            held = {p: r for p, r in held.items() if p not in catalog_out}
        if gone:
            for p in sorted(gone):
                if not _declared(p):
                    continue
                owners = {o for _, o in views[p].named if o} if p in views else set()
                owners |= set(evidence.get(p, ())) | ({held[p]} if held.get(p) else set())
                cause = (
                    "every hunk in the file is a sibling run's" if p in evidence and views[p].drop
                    else "a halted peer holds the file and no own hunk was found"
                )
                unfrozen[p] = (cause, sorted(owners))
            paths = [p for p in paths if str(p) not in gone]
            held_by_peer = {p: v for p, v in held_by_peer.items() if p not in gone}
            undeclared = [p for p in undeclared if p not in gone]
            held = {p: r for p, r in held.items() if p not in gone}
        with review_prep_legs.leg("handler.pre_stage"):
            pre_views = _pre_stage_views(
                repo_root, run_id, [str(p) for p in paths], skip=[*views, *halted_foreign, *entry_pairs]
            )
        own_hunk_bytes.update(pre_views)
        shared_hunks.extend({"path": p, "owner": "pre-stage", "outcome": "pre-stage"} for p in sorted(pre_views))
        with review_prep_legs.leg("handler.pre_stage"):
            own_deltas = _derived_own_deltas(
                repo_root, run_id, base,
                [str(p) for p in paths if str(p) not in {*views, *pre_views, *halted_foreign, *held_by_peer, *entry_pairs}],
            )
        own_hunk_bytes.update(own_deltas.images)
    own_hunk_bytes.update({p: post or b"" for p, (_entry, post) in entry_pairs.items()})
    if live_runs is None and run_id:
        live_runs = holders_from_held(held) or None
    from coordinator_core.ops.review_freeze_diff import diff_targets_batch

    with diff_targets_batch(repo_root):
        reply = review_prep(
            repo_root,
            base=base,
            paths=[str(p) for p in paths],
            slice_prefix=slice_prefix,
            plan_path=str(params.get("plan_path") or ""),
            head=head or None,
            session_id=str(params.get("session_id") or ""),
            group_index=group_index,
            group_count=group_count,
            run_id=run_id or (bind_run_id or ""),
            live_runs=live_runs,
            undeclared_edits=undeclared,
            peer_held=list(held_by_peer),
            own_hunk_bytes={p: b for p, b in own_hunk_bytes.items() if b is not None and p in paths},
            committed_only=bool(params.get("committed_only")) or (bind_run_id is not None and bool(head)),
            shared_hunks=shared_hunks,
            bind_run_id=bind_run_id or "",
        )
    if not reply.get("error"):
        reply = _with_untrack_slice(repo_root, reply, str(params.get("plan_path") or ""), [str(p) for p in paths], slice_prefix)
    if (
        own_deltas.none and not unfrozen and not own_deltas.failed and not reply.get("error") and not reply.get("slices")
        and not reply.get("product_files") and not reply.get("review_skip")
        and all(str(p) in own_deltas.none or is_record_path(str(p)) for p in paths)
    ):
        reply = {
            **reply, "verdict": EMPTY_DIFF_VERDICT, "error": None,
            "review_skip": {"kind": EMPTY_DIFF_VERDICT, "paths": [str(p) for p in paths]},
        }
    for p in own_deltas.failed:
        if not _declared(p):
            continue
        unfrozen.setdefault(str(p), ("the run's own delta could not be named", []))
    if "slices" in reply and not reply.get("error") and not reply.get("slices") and not reply.get("verdict"):
        skip = reply.get("review_skip")
        if skip and skip.get("kind") == "records-only":
            unfrozen = {p: cause for p, cause in unfrozen.items() if not is_record_path(p)}
        if unfrozen and (not skip or skip.get("kind") == "records-only"):
            reply = _unfrozen_reply(unfrozen, shared_hunks, reply)
        elif not skip:
            reply = {
                **reply,
                "verdict": EMPTY_DIFF_VERDICT,
                "review_skip": {"kind": EMPTY_DIFF_VERDICT, "paths": []},
            }
    if not reply.get("error"):
        reply = {**reply, "shared_hunks": shared_hunks, "negative_space": [p for p in negative if p in paths]}
    if left_out and not reply.get("error"):
        reply = {**reply, "left_out": [
            {"path": p, "reason": why, "owners": owners} for p, (why, owners) in sorted(left_out.items())
        ]}
    if unclaimed_dirt and not reply.get("error"):
        reply = {**reply, "unclaimed_dirt": unclaimed_dirt}
    if pin_reconcile in ("no-measured-delta", "measured-delta-only", "base-unreadable") and not reply.get("error"):
        reply = {**reply, "pin_reconcile": pin_reconcile}
    if repinned_peer_drift and not reply.get("error"):
        reply = {**reply, "repinned_peer_drift": repinned_peer_drift}
    if halted_foreign or foreign_withheld:
        reply = {**reply, "foreign_claims": sorted({*(reply.get("foreign_claims") or []), *halted_foreign, *foreign_withheld})}
    if run_id and not head:
        with review_prep_legs.leg("handler.unattributed_edits"):
            reply = _with_unattributed(
                repo_root, run_id, reply,
                [p for p in declared_pins if not _catalog(p) and (reply.get("error") or p not in left_out)], own_hunk_bytes,
            )
    if bind_run_id is not None and not reply.get("error"):
        reply = _record_bind(repo_root, bind_run_id, base, slice_prefix, paths, bind_added, reply)
    return reply


def _with_untrack_slice(repo_root: Path, reply: dict, plan_path: str, paths: Sequence[str], slice_prefix: str) -> dict:
    """The reply with one slice for the plan's untrack rows' declared paths among `paths`: an index-only
    removal changes no byte, so the frozen diff holds none of them. The slice's diff file carries a
    header-only deletion stanza per path and never file content. A plan with no untrack row, or none of
    whose paths is in `paths`, returns `reply` unchanged."""
    if not plan_path:
        return reply
    from coordinator_core.ops.dispatch_emit import requirements_ledger, untrack_rows
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit

    try:
        text = (repo_root / plan_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return reply
    ids = untrack_rows.untrack_row_ids(text)
    if not ids:
        return reply
    chunks = [
        ChunkCommit(id=str(r["id"]), title=str(r.get("title") or r["id"]), paths=tuple(
            str(w) for w in (r.get("writes") or ()) if isinstance(w, str) and w
        ))
        for r in requirements_ledger._spine_rows(text.replace("\r\n", "\n")) or []
        if isinstance(r, dict) and str(r.get("id")) in ids
    ]
    wanted = set(paths)
    declared = sorted(p for p in (untrack_rows.untrack_row_paths(repo_root, text, chunks) or []) if p in wanted)
    if not declared:
        return reply
    share = reply.get("share_dir")
    if not share:
        return reply
    shared = Path(share) if Path(share).is_absolute() else repo_root / share
    shared.mkdir(parents=True, exist_ok=True)
    diff = shared / f"{slice_prefix}-untrack.diff"
    body = "".join(
        f"diff --git a/{p} b/{p}\ndeleted file mode 100644\n" for p in declared
    ) + "index-only removal: the file stays on disk\n"
    diff.write_text(body, encoding="utf-8", newline="\n")
    declare_write(diff)
    sidecars = reply.get("whole_diff_sidecars") or {}
    personas = sidecars.get("personas") if isinstance(sidecars, dict) else None
    reviewed = dict(reply.get("reviewed_sha256") or {})
    for p in declared:
        data = _read_or_none(repo_root / p)
        if data is not None:
            reviewed[p] = eol_folded_sha256(data)
    slices = [
        *(reply.get("slices") or []),
        {
            "id": "untrack", "files": list(declared), "diff_path": str(diff),
            "sidecar_path": personas[0] if personas else None, "contract_blocks": 0,
        },
    ]
    sliced = [f for s in slices for f in s["files"]]
    out = {
        **reply, "slices": slices, "reviewed_sha256": reviewed,
        "product_files": int(reply.get("product_files") or 0) + len(declared),
        VERDICT_JUDGED_KEY: slice_pins(reviewed, sliced),
    }
    out.pop("review_skip", None)
    if out.get("verdict") == EMPTY_DIFF_VERDICT or not out.get("verdict"):
        out["verdict"] = "single-reviewer-ok"
    out["excluded"] = [e for e in out.get("excluded") or [] if e.get("path") not in declared]
    return out


def _record_bind(
    repo_root: Path, bind_run_id: str, base: str, slice_prefix: str, paths: Sequence, added: Sequence[str], reply: dict
) -> dict:
    """Write the run's ``frozen-bind.json`` for a successful bind prep, naming the reply's pre-review manifest."""
    from coordinator_core.ops import review_prep_bind
    from coordinator_core.ops.dispatch_emit import ask_contract

    record_dir = ask_contract.record_dir(repo_root, bind_run_id)
    target = review_prep_bind.record_bind(
        record_dir, base, slice_prefix, [str(p) for p in paths], added, reply.get("pre_review_manifest")
    )
    return {**reply, "bind_record": _rel(target, repo_root)}
