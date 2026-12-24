"""
coordinator_core.ops.ceremony.commit_gates -- native ports of the deleted
`check-workstream-complete-deletion-blocks.sh` and `dirty-tree-gate.sh`.

`ceremony.commit_v2` imports `_pre_commit_gates` from here and calls it before landing a
commit. `deletion_block_gate` also has a CLI entry in `main()`, reached by
`coordinator/bin/check-workstream-complete-deletion-blocks` (registered in
`authz/dispatchable.py`). `commit_v2` is a zero-spawn committer: measure a gate in-process
before widening it.

Gates report (never raise): a typed outcome with a diagnostics list.

  deletion_block_gate() -- validates the composed message's "Deleted (Step 2.67):" /
      "Kept (Step 2.67):" blocks (see `commit_message.compose_message`):
        Assertion-1 -- every Deleted-claimed path is staged for deletion.
        Assertion-2 -- every Kept-claimed path exists at HEAD or in the staged set.
        Assertion-3 -- staged deletions with no Step 2.67 block at all is a fail.
      Scoped to `gate_paths`, never the whole index, so a sibling session's staged
      deletion cannot trip Assertion-3. An empty `gate_paths` and no Step 2.67 block is
      skipped, not scored as a pass.

Negative-spec:
  - deletion_block_gate() does NOT re-derive gate_paths; the caller is the sole source.
  - No gate shells out to bash, node, or awk; every git read routes through
    `git_native._git`, never a bare `subprocess.run`.
  - The em-dash split in Kept-block parsing uses a literal U+2014 string.
  - `tracked_at_head` is UNSCOPED to `gate_paths` (a HEAD snapshot, not staged state) but
    scoped to `parsed.kept_claimed`: both Assertion-2 legs read through
    `coordinator_core.git.git_state` (`read_index`, `head_blobs`) with no `git` spawn, and
    only when the message carries a Kept-claim.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import os
import re
import sys
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    AbstractSet, Callable, Dict, FrozenSet, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple, Union,
)

from coordinator_core import machine_path_leak
from coordinator_core.attribution import is_exempt_path, scan_added_lines
from coordinator_core.authz.registration_quad_static import (
    CONTRACT_JSON_PATHS,
    SURFACE_PATHS,
    registration_violations,
    registry_module_absences,
)
from coordinator_core.claude_md_budget import budget_verdict
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_index import (
    IndexParseError as _IndexV4ParseError,
    parse_index_identity,
)
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import (
    IndexParseError,
    head_blobs,
    head_branch,
    head_sha,
    read_index,
    read_tree_spine,
)
from coordinator_core.git.run import run_git
from coordinator_core.ops.handoff_carry_gate import CarryGateError, evaluate_gate, read_carried_items
from coordinator_core.session import record_homes

def __getattr__(name: str):
    if name in ("_git", "diff_cached_name_status"):
        from coordinator_core.ops.ceremony import git_native

        return getattr(git_native, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


#: U+2014 EM DASH, surrounded by single spaces -- matches
#: `commit_message.EM_DASH_SEPARATOR`; duplicated here (not imported) since
#: this module's own negative-spec is "no cross-module coupling beyond git
#: reads" for the block-parsing logic -- both modules independently encode
#: the same bash-original literal.
_EM_DASH_SEPARATOR = " — "

_DELETED_HEADER_RE = re.compile(r"^Deleted \(Step 2\.67\):\s*$")
_KEPT_HEADER_RE = re.compile(r"^Kept \(Step 2\.67\):\s*$")
_ANY_BLOCK_HEADER_RE = re.compile(r"^[A-Z][a-z]+ \(Step 2\.67\):\s*$")
_FOOTER_RE = re.compile(r"^--- end Step 2\.67 blocks ---$")
_HAS_BLOCK_RE = re.compile(r"^(Deleted|Kept) \(Step 2\.67\):", re.MULTILINE)


@dataclass(frozen=True)
class ParsedBlocks:
    """Result of parsing a composed commit message's Step-2.67 blocks.

    Fields:
        deleted_claimed -- bare paths claimed in the "Deleted (Step 2.67):"
            block, one per non-blank/non-indented line.
        kept_claimed -- paths successfully split from "<path> EM_DASH <reason>"
            lines in the "Kept (Step 2.67):" block.
        kept_malformed -- raw Kept-block lines that had no em-dash separator
            (unparseable -- always a diagnostic/mismatch, never silently
            dropped).
    """

    deleted_claimed: List[str] = field(default_factory=list)
    kept_claimed: List[str] = field(default_factory=list)
    kept_malformed: List[str] = field(default_factory=list)


def has_step267_block(msg_text: str) -> bool:
    """True iff the message contains a "Deleted (Step 2.67):" or "Kept (Step 2.67):" header.

    Purpose: the F3 skip-gate-when-empty predicate and the Assertion-3
    inverse-check predicate both key on this.
    """
    return bool(_HAS_BLOCK_RE.search(msg_text))


def parse_step267_blocks(msg_text: str) -> ParsedBlocks:
    """Parse the Deleted/Kept Step-2.67 blocks out of a composed commit message.

    Purpose: byte-reproduces the bash original's two-pass awk state machine
    (one pass per block type there; a single pass here since Python has no
    equivalent per-block subshell-capture friction) as a single line-by-line
    scan. Block-end is the next "Word (Step 2.67):" header OR the literal
    footer line -- blank lines INSIDE a block do NOT terminate it (paragraph
    grouping permitted, matching the awk `/^[^[:space:]]/` guard, which only
    ever matched non-blank lines to begin with).
    """
    deleted_claimed: List[str] = []
    kept_claimed: List[str] = []
    kept_malformed: List[str] = []

    in_del = False
    in_kept = False
    for line in msg_text.splitlines():
        if _DELETED_HEADER_RE.match(line):
            in_del, in_kept = True, False
            continue
        if _KEPT_HEADER_RE.match(line):
            in_del, in_kept = False, True
            continue
        if _ANY_BLOCK_HEADER_RE.match(line):
            in_del, in_kept = False, False
            continue
        if _FOOTER_RE.match(line):
            in_del, in_kept = False, False
            continue

        # Non-blank, non-leading-whitespace lines only (mirrors awk's
        # `/^[^[:space:]]/` -- blank lines never match, so they never
        # terminate the block and are never claimed as content).
        if not line or line[0].isspace():
            continue

        if in_del:
            deleted_claimed.append(line)
        elif in_kept:
            idx = line.find(_EM_DASH_SEPARATOR)
            if idx > 0:
                kept_claimed.append(line[:idx])
            else:
                kept_malformed.append(line)

    return ParsedBlocks(
        deleted_claimed=deleted_claimed,
        kept_claimed=kept_claimed,
        kept_malformed=kept_malformed,
    )


@dataclass(frozen=True)
class GateOutcome:
    """Typed result of `deletion_block_gate()`.

    Fields:
        passed -- True iff every claim matched staged reality (or the gate
            was skipped -- a skip is always a pass).
        skipped -- True iff the skip-gate-when-empty rule fired (empty
            `gate_paths` AND no Step 2.67 block in the message).
        diagnostics -- human-readable mismatch lines, empty when `passed`.
    """

    passed: bool
    skipped: bool
    diagnostics: List[str] = field(default_factory=list)


def _parse_name_status_deletions(name_status_stdout: str) -> List[str]:
    """Extract pure-deletion paths ("D\\t<path>") from `git diff --name-status` output.

    Purpose: the Python equivalent of `git diff --cached --diff-filter=D
    --name-only` without adding a new git_native wrapper for a diff-filter
    variant -- this module already needs the fuller `--name-status` output
    for nothing else, so filtering client-side keeps the git_native surface
    unchanged. Rename lines ("R100\\told\\tnew") are intentionally excluded --
    `--diff-filter=D` in the bash original only ever matched pure deletions,
    never renames. This exclusion is preserved for Assertion-3's own use of
    this function's output -- see `_parse_name_status_rename_sources` below
    for the SEPARATE, narrower reader Assertion-1 needs.
    """
    deletions: List[str] = []
    for line in name_status_stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0] == "D":
            deletions.append(parts[1])
    return deletions


def _parse_name_status_rename_sources(name_status_stdout: str) -> List[str]:
    """Extract rename SOURCE paths ("R<score>\\t<old>\\t<new>") from `git diff
    --name-status --find-renames` output.

    Purpose: a "Deleted (Step 2.67):" claim can be genuinely correct for a
    path even when the staged diff does not show it as a bare `D` line. If
    both the vacated source and the identical-content destination are
    staged in the SAME `git add` batch, git's own `--find-renames` diff
    pairs them into one `R100 old new` line instead of a `D old` + `A new`
    pair -- `_parse_name_status_deletions` above deliberately excludes
    rename lines (see its own docstring), so Assertion-1 (below) would
    otherwise see the source path as not staged for deletion and fail an
    accurate claim.

    This is a SEPARATE, narrower reader of the same `--name-status` output,
    used ONLY by Assertion-1 (below) to recognize that a rename source path
    has genuinely vacated its old location in the staged tree. Assertion-3's
    inverse check keeps using `_parse_name_status_deletions` UNCHANGED
    (rename lines still excluded there) -- an ordinary content-preserving
    rename must not be forced to carry a Step 2.67 block just because this
    function also exists; only Assertion-1's "does this CLAIM match staged
    reality" question widens.
    """
    sources: List[str] = []
    for line in name_status_stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].startswith("R"):
            sources.append(parts[1])
    return sources


def _staged_deletions_and_renames_in_process(
    cwd: Union[str, Path], gate_scope: Set[str]
) -> Tuple[Set[str], Set[str]]:
    """`(staged_deletions, rename_sources)` for `gate_scope`, in-process (no
    `git` spawn), using the same exact-(mode,sha)-match rename test as an
    ordinary swept-rename-delete classification, with its OWN fresh read of
    the CURRENT (post-add) index rather than a pre-add snapshot -- the argv
    is byte-identical to `git diff --cached --name-status --find-renames`,
    but the index state differs on either side of the `git add`.

    A `gate_scope` member present at HEAD but absent from the current index
    is either a swept DELETE or a swept RENAME: an exact `(mode, sha)` match
    against some OTHER current-index path is a spawn-free proof of a
    100%-identical rename (an ordinary `git mv`/add+rm of unmodified
    content); no exact match reads as a plain delete.

    Never called with an empty `gate_scope` -- there is no bounded candidate
    set to check `head_blobs` against without walking the whole HEAD tree,
    so the caller keeps the unscoped `diff_cached_name_status` spawn for
    that case (mirroring `deletion_block_gate`'s own unscoped/`whole_index`
    branch).

    Raises `IndexParseError` on an unmerged (mid-merge-conflict) index --
    caller decides the fallback, mirroring `_swept_rename_delete_paths`'s
    own contract.
    """
    staged_deletions: Set[str] = set()
    rename_sources: Set[str] = set()
    if not gate_scope:
        return staged_deletions, rename_sources

    index_snapshot = read_index(cwd)
    scoped_paths = sorted(gate_scope)
    head_result = head_blobs(cwd, scoped_paths)
    if not head_result:
        return staged_deletions, rename_sources

    sha_to_paths: Dict[str, List[str]] = {}
    for ip, entry in index_snapshot.items():
        sha_to_paths.setdefault(entry.sha, []).append(ip)

    for p in scoped_paths:
        head_entry = head_result.get(p)
        if head_entry is None:
            continue
        if p in index_snapshot:
            continue
        _, head_sha_value = head_entry
        candidates = [ip for ip in sha_to_paths.get(head_sha_value, []) if ip != p]
        if candidates:
            rename_sources.add(p)
        else:
            staged_deletions.add(p)

    return staged_deletions, rename_sources


def deletion_block_gate(
    msg_text: str,
    gate_paths: Sequence[str],
    *,
    cwd: Union[str, Path],
    whole_index: bool = False,
) -> GateOutcome:
    """Validate a composed commit message's Step-2.67 blocks against staged reality.

    Purpose: see module docstring for the three assertions and the
    skip-gate-when-empty / scoped-to-gate_paths rules.

    Protects against a commit message whose Step-2.67 Deleted/Kept claims
    diverge from staged reality -- git itself has no notion of
    commit-MESSAGE-vs-diff consistency, only diff content. Every call
    recomputes this from current git state; nothing is cached or held
    across calls. Outlet: fix the message body or re-stage to match the
    claims, then re-invoke -- a fresh sub-second gate call, no human wait
    (the CLI's own remedy text at the bottom of this module states the same
    retry path).

    Params:
        msg_text   -- the composed commit message (from `commit_message.
                       compose_message`).
        gate_paths -- the caller's dual-path-set output; the scope every
                      staged read below is filtered to (except
                      `tracked_at_head`, intentionally unscoped -- see
                      negative-spec). Ignored (treated as always-unscoped)
                      when `whole_index=True`.
        cwd        -- the git worktree root the gate reads staged/HEAD state
                      from.
        whole_index -- when True, disables the skip-gate-when-empty
                      shortcut. `gate_paths=[]` is ALREADY unscoped in the
                      staged-read filtering below regardless of this flag
                      (an empty `gate_scope` set falls through to the
                      unfiltered branch) -- the flag exists ONLY to
                      distinguish two different meanings of an empty
                      `gate_paths`: "nothing in scope, skip entirely"
                      (default, `whole_index=False`) vs. the CLI
                      trampoline's "no pathspec given, check the WHOLE
                      staged index" (`whole_index=True`) -- the bash
                      original's standalone/no-pathspec mode, where an
                      empty `gate_paths` must NOT short-circuit past the
                      Assertion-3 inverse check.
    """
    from coordinator_core.ops.ceremony.git_native import diff_cached_name_status

    has_block = has_step267_block(msg_text)
    # Index/HEAD keys are forward-slash; normalize once here, as commit_paths does.
    gate_paths = [p.replace("\\", "/") for p in gate_paths]
    gate_scope: Set[str] = set(gate_paths)

    if not whole_index and not gate_paths and not has_block:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    parsed = parse_step267_blocks(msg_text)

    # Assertion-1 needs rename sources too (a Deleted-claimed path git paired into a rename has
    # vacated). In-process when `gate_scope` is set; `IndexParseError` falls back to the
    # `diff --cached --name-status` spawn, filtered client-side. The unscoped case has no bounded
    # candidate set for `head_blobs`, so it keeps the spawn.
    if gate_scope:
        try:
            staged_deletions_set, rename_sources_set = _staged_deletions_and_renames_in_process(
                cwd, gate_scope
            )
        except IndexParseError:
            name_status_result = diff_cached_name_status(cwd, find_renames=True)
            all_staged_deletions = _parse_name_status_deletions(name_status_result.stdout)
            staged_deletions_set = {p for p in all_staged_deletions if p in gate_scope}
            all_rename_sources = _parse_name_status_rename_sources(name_status_result.stdout)
            rename_sources_set = {p for p in all_rename_sources if p in gate_scope}
        staged_deletions = sorted(staged_deletions_set)
    else:
        name_status_result = diff_cached_name_status(cwd, find_renames=True)
        staged_deletions = _parse_name_status_deletions(name_status_result.stdout)
        staged_deletions_set = set(staged_deletions)
        rename_sources_set = set(_parse_name_status_rename_sources(name_status_result.stdout))

    staged_or_renamed_away_set = staged_deletions_set | rename_sources_set

    # Assertion-2's reads only answer a Kept-claim, so a message without one skips both; the
    # HEAD leg is `head_blobs` scoped to `parsed.kept_claimed`, never a full `ls-tree -r HEAD`.
    staged_all_set: Set[str] = set()
    tracked_at_head: Set[str] = set()
    diagnostics: List[str] = []
    if parsed.kept_claimed:
        # `read_index` raises `IndexParseError` on any unmerged entry (mid-merge-conflict): a read
        # it cannot answer is a refusal, never a pass, and never a crash; it stays in `diagnostics`.
        try:
            all_staged = list(read_index(cwd).keys())
        except IndexParseError as exc:
            diagnostics.append(
                f"Kept-claim check: staged index unreadable ({exc}) -- "
                "degraded read, gate refuses rather than guessing"
            )
        else:
            staged_all = [p for p in all_staged if p in gate_scope] if gate_scope else all_staged
            staged_all_set = set(staged_all)

        tracked_at_head = set(head_blobs(cwd, parsed.kept_claimed).keys())

    # Assertion-1: every Deleted-claimed path MUST be staged for deletion --
    # a bare `D` line, OR the vacated source of a staged rename (see
    # `staged_or_renamed_away_set`'s own comment, immediately above).
    for path in parsed.deleted_claimed:
        if path not in staged_or_renamed_away_set:
            diagnostics.append(f"Deleted-claim NOT staged for deletion: {path}")

    # Assertion-2: every Kept-claimed path MUST exist (HEAD or staged).
    for path in parsed.kept_claimed:
        if path not in tracked_at_head and path not in staged_all_set:
            diagnostics.append(f"Kept-claim does not exist at HEAD or in staged set: {path}")

    # Malformed Kept lines (no em-dash separator) -- always a mismatch.
    for raw in parsed.kept_malformed:
        diagnostics.append(
            "Kept-line has no em-dash separator (unparseable, expected "
            f"'<path> — <reason>'): {raw}"
        )

    # Assertion-3 (F3, the inverse check): staged deletions IN SCOPE present
    # but no Step 2.67 block at all in the message is a fail. Scoped to
    # gate_paths -- a sibling session's own staged deletion outside
    # gate_paths never trips this (parity assertion (e)).
    if staged_deletions and not has_block:
        diagnostics.append("Staged deletions present but commit body has no Step 2.67 block:")
        for path in staged_deletions:
            diagnostics.append(f"  {path}")

    return GateOutcome(passed=not diagnostics, skipped=False, diagnostics=diagnostics)


def files_present(root: Union[str, Path], paths: Sequence[str]) -> Set[str]:
    """The members of `paths` that are files under `root` (symlinks followed, as `Path.is_file`).

    A directory holding many of `paths` is listed once and answered from the listing's entry
    metadata, which costs no per-file stat; a name the listing lacks (a case variant on a
    case-insensitive filesystem, or absent) is confirmed by one stat."""
    base = os.fspath(root)
    by_dir: Dict[str, List[Tuple[str, str]]] = {}
    for p in paths:
        head, _, name = (p.replace(os.sep, "/") if os.sep == "\\" else p).rpartition("/")
        by_dir.setdefault(head, []).append((p, name))
    present: Set[str] = set()
    for head, items in by_dir.items():
        listing: Optional[Dict[str, bool]] = None
        if len(items) >= 16:
            try:
                with os.scandir(os.path.join(base, head) if head else base) as entries:
                    listing = {e.name: e.is_file() for e in entries}
            except OSError:
                listing = None
        for p, name in items:
            known = listing.get(name) if listing is not None else None
            if known is None:
                known = os.path.isfile(os.path.join(base, p))
            if known:
                present.add(p)
    return present


def declared_deletion_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    declared_deletions: Sequence[str],
    known_present: Optional[Set[str]] = None,
) -> GateOutcome:
    """Every IN-SCOPE staged deletion must be declared in `declared_deletions`.

    `known_present` (forward-slash keys) are paths the caller already stat-ed as files this landing;
    they skip the existence stat.

    SIBLING to `deletion_block_gate`, not a replacement: its Assertion-3 needs a
    "Step 2.67" commit-body block, a convention `ceremony.commit_v2` cannot assume
    (it would refuse ~86% of this repo's commits). This gate checks staged reality
    against `params.deleted_paths`, with no commit-message parsing.

    Predicate: every path in `gate_paths` STAGED FOR DELETION must appear in
    `declared_deletions`. A declared path that is NOT staged for deletion is
    not this gate's business -- `commit_paths` already refuses `cannot read
    <path>` for that direction. An ordinary rename (source vacates one path,
    destination stages at another, same batch) is not staged-for-deletion
    reality here either -- reuses `_staged_deletions_and_renames_in_process`,
    which already separates a pure delete from a rename source via the exact
    (mode, sha) match test, so a plain rename never reaches this gate as an
    undeclared deletion.

    Scoped to `gate_paths` exactly, via `_staged_deletions_and_renames_in_
    process` -- never the whole index (see that function's own contract).
    A sibling session's own staged deletion outside `gate_paths` is not
    this caller's business and can never trip this gate.

    Skip-when-empty: an empty `gate_paths` has no bounded candidate set --
    skipped, not scored as an ambiguous pass.

    Raises no exception: `_staged_deletions_and_renames_in_process`'s
    `IndexParseError` (an unmerged, mid-merge-conflict index) is caught and
    reported as a FAILING outcome naming the unmerged state -- a read this
    gate cannot answer is a refusal, never a silent pass (same posture as
    `deletion_block_gate`'s own Kept-claim read above).

    CANDIDATE PRE-FILTER: `_staged_deletions_and_renames_in_process` reads the
    WHOLE index, so it runs only for a path that is both undeclared AND absent
    from the worktree -- a declared or still-present path cannot be an undeclared
    deletion, and both are answered by a set lookup or a stat. The call is scoped
    to that narrowed candidate set.

    Ordering is load-bearing: `declared_deletions` membership is checked
    BEFORE `os.path.exists`, so a correct N-path deletion commit that
    declares every one of them short-circuits per-path on the cheap set
    membership test and never reaches a single `stat` call, let alone the
    index read -- reversing the order would pay N stats to learn what the
    declaration already said.

    NAMED LIMIT, not an oversight: a path staged for deletion that STILL
    EXISTS on disk (mode/content changed at the git-index level relative to
    HEAD, but the file itself was never removed from the worktree -- an
    unusual git-level state, not merely "not on disk") will not be seen as
    an undeclared deletion by this fast path, because it fails the
    `os.path.exists` filter and is never handed to the real staged-deletion
    check. This is safe, not merely fast: `commit_paths` reads and commits
    exactly that file's worktree bytes for any `gate_paths` member in
    `paths`, so nothing is silently removed in that shape -- there is no
    deletion for the caller to have failed to declare.

    Zero `git` spawns on every reachable branch: the helper is spawn-free for a
    non-empty `gate_scope`, and the pre-filter is a set lookup plus a stat.
    """
    # Index/HEAD keys are forward-slash; normalize once here, as commit_paths does.
    gate_paths = [p.replace("\\", "/") for p in gate_paths]
    declared_deletions = [p.replace("\\", "/") for p in declared_deletions]
    gate_scope: Set[str] = set(gate_paths)
    if not gate_scope:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    declared_set = set(declared_deletions)
    root = os.fspath(worktree_root)
    candidates = {
        p for p in gate_scope
        if p not in declared_set
        and not (known_present is not None and p in known_present)
        and not os.path.exists(os.path.join(root, p))
    }
    if not candidates:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])

    try:
        staged_deletions_set, _rename_sources_set = _staged_deletions_and_renames_in_process(
            worktree_root, candidates
        )
    except IndexParseError as exc:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"declared_deletion_gate: staged index unreadable ({exc}) -- "
                "degraded read, gate refuses rather than guessing"
            ],
        )

    undeclared = sorted(staged_deletions_set - declared_set)
    if not undeclared:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])

    shown = undeclared[:5]
    diagnostics = [f"Staged deletion not declared in deleted_paths: {p}" for p in shown]
    remainder = len(undeclared) - len(shown)
    if remainder > 0:
        diagnostics.append(f"...and {remainder} more -- pass them in deleted_paths")

    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


_HANDOFF_PATH_RE = re.compile(r"^state/handoffs/(?!README\.md$)[^/]+\.md$")

_CARRY_GATE_RESTAGE_HINT = (
    "carry_gate: refused paths are left UNSTAGED -- fix the carried_items "
    "entries above and re-stage (the tree will show `?? state/...` for them "
    "until you do)."
)


def carry_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
) -> GateOutcome:
    """Refuse a staged `state/handoffs/*.md` whose `carried_items` declare
    undeclared state -- a sibling gate beside `deletion_block_gate` (same
    module, same `GateOutcome` shape).

    Purpose: delegates every rule to
    `coordinator_core.ops.handoff_carry_gate.evaluate_gate` -- this function
    does not re-implement the carry_id/disposition/disposition_detail rules,
    it only decides WHICH staged paths to run them against and how a
    violation reaches this pipeline's `diagnostics`.

    Scope: filtered to `gate_paths` entries matching `state/handoffs/*.md`
    (single path segment under `state/handoffs/`). An empty filtered set
    returns `skipped=True` without reading a single file -- this gate has
    nothing to say about a commit that stages no handoff.

    Per-path outcome:
      - The path is ABSENT from the worktree at gate time -- a legitimate
        skip, not a refusal, checked via `(root / path).exists()` BEFORE
        `read_carried_items` is ever called (never via catching the
        `OSError` that call would otherwise raise, which would conflate a
        deliberate deletion with a genuine read failure). A path only
        reaches this gate at all because the caller's `gate_paths` folds in
        every EM-authored `deleted_paths` entry alongside staged content; a
        deliberate `git rm state/handoffs/*.md` (`/distill` disposal, any
        handoff removal) is exactly that: an entry with no file behind it
        by design, not a read failure. Archival *swept* renames never reach
        `gate_paths` this way, so this skip is scoped to genuine
        EM-authored deletions only.
      - The path EXISTS but `read_carried_items` raises `CarryGateError`
        (unparseable frontmatter, `carried_items` not a list) or `OSError`
        (permissions, race, or any other read failure) -- a REFUSAL, not a
        skip, mirroring the unreadable-vs-refusal distinction one layer up
        in `baton_assemble.apply._dispatch_handoff_carry_gate`. The
        existence check above means this branch's `OSError` is never the
        ordinary "file is being deleted" case -- only a genuinely
        present-but-unreadable file reaches it.
      - `read_carried_items` returns `[]` (absent `carried_items` key, or an
        explicitly empty array) -- `evaluate_gate([])` is `ok=True`; this is
        a legitimate pass here: this gate only ever fires on a staged
        handoff, so absence of the FIELD (as opposed to absence of the
        FILE, above) genuinely means "nothing carried".
      - `evaluate_gate(items)` returns `ok=False` -- every violation line is
        appended to `diagnostics` VERBATIM, prefixed only with the path,
        never re-worded.

    Any refusal appends `_CARRY_GATE_RESTAGE_HINT` once -- the pipeline
    leaves a refused path unstaged; the operator must re-stage after fixing
    the entries above.

    Protects against a staged handoff whose `carried_items` claim state the
    entries themselves don't actually satisfy -- git stages file bytes, it
    has no notion of this field's semantics. Every call re-reads and
    re-evaluates the staged file fresh; nothing persists between calls.
    Outlet: the EM authoring the handoff fixes the flagged entries per the
    diagnostic (`_CARRY_GATE_RESTAGE_HINT` above), re-stages, and
    re-invokes -- a fresh sub-second gate call, no human wait.
    """
    root = Path(worktree_root)
    handoff_paths = [p for p in gate_paths if _HANDOFF_PATH_RE.match(p)]

    if not handoff_paths:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    diagnostics: List[str] = []

    for path in handoff_paths:
        # Absence is the deletion signal, checked BEFORE the read -- never
        # via catching read_carried_items' own OSError, which would also
        # swallow a genuinely unreadable EXISTING file.
        if not (root / path).exists():
            continue

        try:
            items = read_carried_items(str(root / path))
        except CarryGateError as exc:
            diagnostics.append(
                f"{path}: carry_gate: unparseable carried_items -- {exc}"
            )
            continue
        except OSError as exc:
            diagnostics.append(f"{path}: carry_gate: could not read handoff -- {exc}")
            continue

        result = evaluate_gate(items)
        if not result.ok:
            for violation in result.violations:
                diagnostics.append(f"{path}: {violation}")

    if diagnostics:
        diagnostics.append(_CARRY_GATE_RESTAGE_HINT)

    return GateOutcome(passed=not diagnostics, skipped=False, diagnostics=diagnostics)


_ATTRIBUTION_GATE_REMEDY = (
    "state the purpose, invariant or trap without naming the reviewer."
)
#: Appended when a hit path is new at HEAD: a moved file's old path pools only when declared.
_ATTRIBUTION_GATE_MOVE_REMEDY = (
    "a moved file: name its old path in deleted_paths so the old text is pooled."
)


def _head_text(
    spine: Optional[dict], common_dir: Path, path: str
) -> Optional[str]:
    """The decoded text of `path`'s blob per `spine`, or `None` if absent, unreadable, or not UTF-8.

    Own copy of `commit_v2.py::_blob_source`'s posture; never raises.
    """
    if spine is None:
        return None
    head_dir, _, head_name = path.rpartition("/")
    entry = spine.get(head_dir, {}).get(head_name)
    if entry is None:
        return None
    result = read_object(common_dir, entry[1])
    if result is None:
        return None
    _otype, payload = result
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


#: Every `PATTERNS` entry as one alternation, each under its own flags. Whole-text search is a
#: superset of the per-line scan, so a miss proves `scan_added_lines` would return nothing.
class _AnyAttributionPattern:
    """Lazy `search` over the alternation, so importing this module compiles nothing."""

    class _compiled:
        @functools.cached_property
        def pattern(self) -> str:
            from coordinator_core.attribution.patterns import PATTERNS

            return "|".join(
                f"(?i:{p.pattern})" if p.flags & re.IGNORECASE else f"(?:{p.pattern})"
                for p in PATTERNS.values()
            )

        @functools.cached_property
        def regex(self) -> "re.Pattern[str]":
            return re.compile(self.pattern)

    _compiled = _compiled()

    def search(self, text: str):
        return self._compiled.regex.search(text)


_ANY_ATTRIBUTION_PATTERN = _AnyAttributionPattern()


def attribution_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    prefer_staged: Sequence[str] = (),
    deliberate_stage: bool = False,
    vacated: Optional[Sequence[str]] = None,
    read_source: Optional[Callable[[str], Optional[bytes]]] = None,
) -> GateOutcome:
    """Refuse a commit whose staged content ADDS a reviewer-attribution line
    (`coordinator_core.attribution.scan_added_lines`) to a non-exempt tracked path.

    Zero-spawn. Exempt paths are filtered first; an empty remainder returns `skipped=True`.
    `old_text` is the path's HEAD text, else the pooled HEAD text of every deletion/rename source
    (over the UNFILTERED `gate_paths`), else `None`. New bytes are the worktree text, plus the
    staged blob when `prefer_staged`/`deliberate_stage` and it differs. Non-UTF-8 is skipped.

    `vacated` (declared deletions), when given, is the rename-source pool and skips the
    `read_index` rename scan; an attribution line moved into an unrelated new file then passes.

    `read_source` (the commit's memoised landed-bytes reader) serves the pass-1 worktree text of a
    path that is neither vacated nor staged-preferred, where landed bytes ARE the worktree bytes;
    every other path is read from disk.

    Diagnostics are `<path>:<line_no>: adds reviewer attribution ("<match>")`, every hit uncapped, then one
    remedy line (two when a hit path is new at HEAD). No override key, no bypass.
    """
    root = Path(worktree_root)
    remaining = [p for p in gate_paths if not is_exempt_path(p)]
    if not remaining:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    # Pass 1, worktree bytes only: a path whose worktree text no pattern can match, and whose staged
    # blob is not also scanned, cannot add an attribution line. Only the rest pay for HEAD/index reads.
    prefer_staged_set = set(prefer_staged)
    landed_is_worktree = read_source is not None and not deliberate_stage
    off_source = {_norm(p) for p in prefer_staged_set} | {_norm(p) for p in (vacated or ())}
    worktree_texts: Dict[str, Optional[str]] = {}
    suspects: List[str] = []
    for path in remaining:
        text: Optional[str] = None
        undecodable = False
        try:
            if landed_is_worktree and _norm(path) not in off_source:
                data = read_source(path)
                # Text mode's universal newlines, which `read_text` applied.
                text = None if data is None else data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            else:
                text = (root / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            undecodable = True
        except OSError:
            text = None
        worktree_texts[path] = text
        if undecodable and not (deliberate_stage or path in prefer_staged_set):
            # A present non-UTF-8 file adds no candidate text, so it cannot add an attribution line.
            continue
        if (
            text is None
            or deliberate_stage
            or path in prefer_staged_set
            or _ANY_ATTRIBUTION_PATTERN.search(text)
        ):
            suspects.append(path)
    if not suspects:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])

    common_dir = resolve_git_common_dir(root)
    spine = read_tree_spine(root, suspects)

    # Rename-source pool: over the UNFILTERED gate set (a source may sit under an exempt root).
    if vacated is not None:
        vacated_paths = {_norm(p) for p in vacated}
    else:
        try:
            staged_deletions, rename_sources = _staged_deletions_and_renames_in_process(
                root, set(gate_paths)
            )
        except IndexParseError:
            staged_deletions, rename_sources = set(), set()
        vacated_paths = staged_deletions | rename_sources

    # Built once: every head-absent suspect diffs against this one pool, and rebuilding it per
    # path is quadratic in a mass rename (932 renames outran the 30s op budget).
    rename_pool: Optional[Counter] = None
    if vacated_paths:
        vacated_spine = read_tree_spine(root, sorted(vacated_paths))
        pool: Counter = Counter()
        for vp in sorted(vacated_paths):
            text = _head_text(vacated_spine, common_dir, vp)
            if text is not None:
                pool.update(text.splitlines())
        rename_pool = pool or None

    # Index identities for every path in `remaining`: staged-scan widening and the staged-only check.
    try:
        index_identities = parse_index_identity(root, wanted=set(suspects))
    except (IndexParseError, _IndexV4ParseError):
        index_identities = {}

    diagnostics: List[str] = []
    head_absent_hit = False

    for path in suspects:
        head_text = _head_text(spine, common_dir, path)
        if head_text is not None:
            old_text = head_text
        elif vacated_paths:
            old_text = rename_pool
        else:
            old_text = None

        index_entry = index_identities.get(path)
        index_text: Optional[str] = None
        if index_entry is not None:
            result = read_object(common_dir, index_entry.sha)
            if result is not None:
                _otype, payload = result
                try:
                    index_text = payload.decode("utf-8")
                except UnicodeDecodeError:
                    index_text = None

        worktree_path = root / path
        worktree_text = worktree_texts[path]
        candidates: List[str] = []
        if worktree_path.exists():
            if worktree_text is not None:
                candidates.append(worktree_text)
            widen = path in prefer_staged_set or deliberate_stage
            if widen and index_text is not None and index_text != worktree_text:
                candidates.append(index_text)
        elif index_text is not None:
            # Worktree-missing but still staged: that blob is what commits, so scan it.
            candidates.append(index_text)
        # else: a genuine deletion -- no bytes to scan.

        for new_text in candidates:
            for match in scan_added_lines(new_text, old_text, path):
                head_absent_hit = head_absent_hit or head_text is None
                diagnostics.append(
                    f'{path}:{match.line_no}: adds reviewer attribution ("{match.text}")'
                )

    if not diagnostics:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])

    diagnostics.append(_ATTRIBUTION_GATE_REMEDY)
    if head_absent_hit:
        diagnostics.append(_ATTRIBUTION_GATE_MOVE_REMEDY)
    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


# `.coordinator-local/` is process residue (advisory), not never-commit: the engine force-tracks it.
_NEVER_COMMIT_PREFIXES = ("scratch/",)
_PROCESS_PREFIXES = ("archive/", "state/", "docs/plans/", ".coordinator-local/")
_DOE_SENTINEL = ".coordinator-dev-repo"
_RESIDUE_GATE_REMEDY = "unstage them; they are never committed."


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def is_never_commit(path: str) -> bool:
    """True when `path` (either separator) sits under a never-committed prefix such as `scratch/`."""
    return _norm(path).startswith(_NEVER_COMMIT_PREFIXES)


def residue_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
) -> GateOutcome:
    """Refuse a commit carrying `scratch/` paths (never committed anywhere).

    A path `.gitignore` already excludes is dropped by one batched `git check-ignore`; an
    unanswered check-ignore leaves it refused.
    """
    bad = [p for p in gate_paths if is_never_commit(p)]
    if bad:
        from coordinator_core.ops.ceremony.git_native import check_ignore, parse_check_ignore_stdin_z

        res = check_ignore(worktree_root, [_norm(p) for p in bad])
        if res.returncode in (0, 1):
            ignored = {_norm(m[3]) for m in parse_check_ignore_stdin_z(res.stdout)}
            bad = [p for p in bad if _norm(p) not in ignored]
    if not bad:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    diagnostics = [f"{p}: scratch in a commit" for p in bad[:5]]
    if len(bad) > 5:
        diagnostics.append(f"...and {len(bad) - 5} more")
    diagnostics.append(_RESIDUE_GATE_REMEDY)
    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


def split_process_paths(
    worktree_root: Union[str, Path],
    paths: Sequence[str],
) -> Tuple[List[str], List[str]]:
    """`(product, process)` partition of `paths` by `_PROCESS_PREFIXES`; a dev repo has no process class."""
    if (Path(worktree_root) / _DOE_SENTINEL).exists():
        return list(paths), []
    product: List[str] = []
    process: List[str] = []
    for p in paths:
        (process if _norm(p).startswith(_PROCESS_PREFIXES) else product).append(p)
    return product, process


_REGISTRY_MAP_RELPATH = "coordinator_core/ops/_registry_map.py"
_OP_SCOPES_RELPATH = "coordinator_core/op_scopes.py"
_OP_MODULE_MAP_VAR = "OP_MODULE_MAP"
_OP_KEY_SCOPE_VAR = "_OP_KEY_SCOPE"

_OP_SCOPE_GATE_REMEDY = (
    "Add each to _OP_KEY_SCOPE (coordinator_core/op_scopes.py) with a justified "
    "'none'/'common_dir'/'show_top' verdict -- never default to 'none' by omission."
)


class _MultipleModuleBindingsError(Exception):
    """Raised by `_extract_dict_str_keys` when `var_name` is bound more than once
    at module level.

    Purpose: the gate's established contract is "cannot evaluate -> refuse, never
    guess" (see that function's own docstring). A second module-level rebind of
    the target name is exactly the case `ast.walk`'s first-match-wins traversal
    used to resolve silently -- reading the FIRST binding and staying blind to a
    later, authoritative one (e.g. `VAR: Dict[str, str] = {}` followed by a real
    `VAR = {...}` rebind, never a `.update()`). Refusing here, rather than
    picking the last binding, keeps the gate consistent with its own no-guessing
    contract even though "return the last one" would happen to be right for that
    shape -- a guess that is right today and silently wrong for some other
    rebind order tomorrow is the dead-guard hazard this whole gate exists to
    close.
    """

    def __init__(self, var_name: str) -> None:
        super().__init__(var_name)
        self.var_name = var_name


def _extract_dict_str_keys(source: str, var_name: str, *, filename: str) -> Optional[Set[str]]:
    """Statically extract the string-literal keys of a module-level `<var_name> = {...}`
    dict literal, via `ast.parse` -- no import.

    Purpose: `op_scope_coverage_gate()` below needs the key sets of
    `_registry_map.OP_MODULE_MAP` and `op_scopes._OP_KEY_SCOPE` on a commit hot path.
    Importing either module to read them is not acceptable there -- an import runs
    arbitrary module-level code (both modules are otherwise side-effect-free today,
    but this gate must not depend on that staying true forever, and `_registry_map.py`'s
    own docstring states it must never import an op module itself) -- so this reads the
    literal dict AST instead, exactly as `write_surface_discovery._declares_write_surface`
    already does for a narrower "does this bind a name" question.

    Returns `None` (never an empty set as a substitute) when `var_name` is not bound to
    a dict literal anywhere at module level, or the source fails to parse -- both are
    "the predicate could not be evaluated", which the caller must treat as a refusal, not
    a silent zero-violations pass (a dead guard is the exact failure class this gate
    exists to prevent). Only `ast.Constant` string keys are collected; a non-literal key
    (an f-string, a variable) cannot be resolved statically and is simply not counted --
    today neither table uses one.

    Scoped deliberately to MODULE-LEVEL bindings only (`tree.body`, not
    `ast.walk(tree)`): a same-named local inside a function body is not a
    binding of the module attribute this gate cares about and must never
    count toward the multiplicity check below.

    Raises `_MultipleModuleBindingsError(var_name)` when more than one
    module-level `Assign`/`AnnAssign` binds `var_name` -- see that
    exception's own docstring for why refusing beats guessing which
    binding is authoritative.
    """
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return None

    def _keys_from_dict(dict_node: ast.expr) -> Optional[Set[str]]:
        if not isinstance(dict_node, ast.Dict):
            return None
        return {
            key.value
            for key in dict_node.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }

    bindings: List[Optional[ast.expr]] = []
    for node in tree.body:
        # `OP_MODULE_MAP: Dict[str, str] = {...}` and `_OP_KEY_SCOPE:
        # Dict[str, str] = {...}` are both type-annotated module-level
        # bindings (`ast.AnnAssign`), not bare `ast.Assign` -- both real
        # tables use this form, so this must check both node types (mirrors
        # `write_surface_discovery._declares_write_surface`'s own
        # `Assign`-then-`AnnAssign` pair for the same reason).
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == var_name:
                    bindings.append(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == var_name:
                bindings.append(node.value)

    if len(bindings) > 1:
        raise _MultipleModuleBindingsError(var_name)
    if not bindings:
        return None
    value = bindings[0]
    if value is None:
        return None
    return _keys_from_dict(value)


def op_scope_coverage_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Optional[Callable[[str], Optional[bytes]]] = None,
) -> GateOutcome:
    """Refuse a commit staging `_registry_map.py` that would register an op with no
    matching `_OP_KEY_SCOPE` entry.

    With `read_source` both tables are read from the tree the commit lands; without it,
    the worktree.

    Purpose: an op omitted from `op_scopes._OP_KEY_SCOPE` silently defaults to `"none"` scope;
    this makes `test_dispatch_message.py::test_op_key_scope_table_covers_all_registered_ops`
    unavoidable at commit time.

    One-way: only `OP_MODULE_MAP - _OP_KEY_SCOPE` is a violation.

    Scope filter: `skipped=True`, no file read at all, unless `_registry_map.py` is
    among `gate_paths` -- a commit that does not touch the registry has nothing for this
    gate to say, mirroring `carry_gate`'s own cheap-skip shape.

    Absence classes (the three cases a naive port of this predicate gets wrong):
      - `_registry_map.py` absent from the worktree (a staged deletion) -> SKIP, not a
        refusal -- there is no `OP_MODULE_MAP` left to check coverage for.
      - `op_scopes.py` absent, or its `_OP_KEY_SCOPE` dict literal cannot be located --
        REFUSE. `op_scopes.py` need not itself be staged (it is read from the worktree
        regardless, same as `_registry_map.py`); this gate cannot verify coverage
        without it and must not pass silently in that state.
      - Either file's target dict is not found by the AST walk (renamed, restructured,
        assigned via something other than a literal `{...}`, or the source fails to
        parse) -> REFUSE, naming which dict was not found. A gate that passes when its
        own predicate fails to evaluate is a dead guard -- the exact failure class the
        omission-default-to-"none" defect above already demonstrates once.
      - Either target name is bound MORE THAN ONCE at module level (e.g. a placeholder
        `VAR: Dict[str, str] = {}` followed by a later genuine `VAR = {...}` rebind) ->
        REFUSE, naming the variable and that it is bound more than once. Which binding is
        authoritative cannot be known statically without re-deriving Python's own
        execution order; guessing "last wins" would be right for that shape and silently
        wrong for some other rebind order -- refusing is consistent with every other
        "predicate could not be evaluated" case above. See `_extract_dict_str_keys`'s own
        docstring and `_MultipleModuleBindingsError`.

    Remedy: `_OP_SCOPE_GATE_REMEDY`.
    """
    gate_scope: Set[str] = set(gate_paths)
    if _REGISTRY_MAP_RELPATH not in gate_scope:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    root = Path(worktree_root)
    registry_path = root / _REGISTRY_MAP_RELPATH

    def _present(path: Path, rel: str) -> bool:
        if read_source is not None:
            return read_source(rel) is not None
        return path.exists()

    def _text(path: Path, rel: str) -> str:
        if read_source is not None:
            data = read_source(rel)
            if data is None:
                raise OSError(f"{rel} is absent from the post-commit tree")
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise OSError(str(exc)) from exc
        return path.read_text(encoding="utf-8")

    if not _present(registry_path, _REGISTRY_MAP_RELPATH):
        # Staged deletion of the registry map itself -- nothing left to check
        # coverage for; a legitimate skip, never a refusal.
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    try:
        registry_source = _text(registry_path, _REGISTRY_MAP_RELPATH)
    except OSError as exc:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: could not read {_REGISTRY_MAP_RELPATH} -- {exc}"
            ],
        )

    try:
        registered_ops = _extract_dict_str_keys(
            registry_source, _OP_MODULE_MAP_VAR, filename=str(registry_path)
        )
    except _MultipleModuleBindingsError as exc:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: `{exc.var_name}` is bound more than once at "
                f"module level in {_REGISTRY_MAP_RELPATH} -- refusing (cannot tell which "
                "binding is authoritative)"
            ],
        )
    if registered_ops is None:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: could not locate a `{_OP_MODULE_MAP_VAR} = {{...}}` "
                f"dict literal in {_REGISTRY_MAP_RELPATH} -- refusing (a parse failure must "
                "not read as \"no violations\")"
            ],
        )

    scopes_path = root / _OP_SCOPES_RELPATH
    if not _present(scopes_path, _OP_SCOPES_RELPATH):
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: {_OP_SCOPES_RELPATH} is absent from the worktree "
                "-- cannot verify op-scope coverage, refusing"
            ],
        )

    try:
        scopes_source = _text(scopes_path, _OP_SCOPES_RELPATH)
    except OSError as exc:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: could not read {_OP_SCOPES_RELPATH} -- {exc}"
            ],
        )

    try:
        scoped_ops = _extract_dict_str_keys(
            scopes_source, _OP_KEY_SCOPE_VAR, filename=str(scopes_path)
        )
    except _MultipleModuleBindingsError as exc:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: `{exc.var_name}` is bound more than once at "
                f"module level in {_OP_SCOPES_RELPATH} -- refusing (cannot tell which "
                "binding is authoritative)"
            ],
        )
    if scoped_ops is None:
        return GateOutcome(
            passed=False,
            skipped=False,
            diagnostics=[
                f"op_scope_coverage_gate: could not locate a `{_OP_KEY_SCOPE_VAR} = {{...}}` "
                f"dict literal in {_OP_SCOPES_RELPATH} -- refusing (a parse failure must not "
                "read as \"no violations\")"
            ],
        )

    unclassified = sorted(registered_ops - scoped_ops)
    if not unclassified:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])

    diagnostics: List[str] = [
        f"op_scope_coverage_gate: {len(unclassified)} op(s) registered in "
        f"{_REGISTRY_MAP_RELPATH} with no _OP_KEY_SCOPE entry:"
    ]
    diagnostics.extend(f"  {name}" for name in unclassified)
    diagnostics.append(_OP_SCOPE_GATE_REMEDY)
    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


def registration_quad_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Refuse a commit whose post-commit tree registers an op on fewer than all five surfaces.

    Filter-first: a commit touching no `coordinator_core/**.py` and no surface file skips
    with no read. Unreadable or ambiguous surface files refuse. A commit touching a surface
    or contract json also refuses when the committed registry names a module the committed
    tree (commit paths plus HEAD) cannot supply.
    """
    verdict = registration_violations(read_source, gate_paths)
    if verdict.outcome == "refuse":
        return GateOutcome(passed=False, skipped=False, diagnostics=[verdict.reason])
    registry_touched = any(
        p.replace("\\", "/") in SURFACE_PATHS or p.replace("\\", "/") in CONTRACT_JSON_PATHS
        for p in gate_paths
    )
    if registry_touched:
        absences = registry_module_absences(read_source, gate_paths)
        if absences:
            return GateOutcome(
                passed=False,
                skipped=False,
                diagnostics=[
                    "registry names module(s) absent from the committed tree: " + ", ".join(absences)
                ],
            )
        return GateOutcome(passed=True, skipped=False, diagnostics=[])
    if verdict.outcome == "skip":
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    return GateOutcome(passed=True, skipped=False, diagnostics=[])


def claude_md_budget_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Refuse a commit landing a governed CLAUDE.md-class surface over its hard limit or watermark.

    Soft-limit findings do not refuse; skips unless a path is a `.md` file."""
    if not any(p.endswith(".md") for p in gate_paths):
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    head_read: List[Callable[[str], Optional[bytes]]] = []

    def read_head(path: str) -> Optional[bytes]:
        if not head_read:
            from coordinator_core.ops.ceremony.commit_source import post_commit_reader

            head_read.append(
                post_commit_reader(
                    Path(worktree_root),
                    resolve_git_common_dir(Path(worktree_root)),
                    paths=(),
                    deleted_paths=(),
                )
            )
        return head_read[0](path)

    verdict = budget_verdict(worktree_root, list(gate_paths), read_source, read_head)
    if not verdict.hard:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])
    return GateOutcome(
        passed=False,
        skipped=False,
        diagnostics=[entry.strip() for entry in verdict.hard],
    )


def machine_path_leak_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Refuse a commit landing a settings.json that holds a machine-absolute path leaf.

    Filter-first on file name; a `tests/fixtures/` file is exempt only from the unparseable-JSON finding."""
    candidates = [p for p in gate_paths if machine_path_leak.is_settings_json(p)]
    if not candidates:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    diagnostics: List[str] = []
    for rel in candidates:
        data = read_source(rel)
        if data is None:
            continue
        detail = machine_path_leak.leak_detail(rel, data.decode("utf-8", errors="replace"))
        if detail and not machine_path_leak.fixture_suppressible(rel, detail):
            diagnostics.append(detail)
    if not diagnostics:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])
    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


_ABS_PATH_CHEAP_MARKERS = ("/Users/", "/home/", ":\\", "\\\\", "claude/machine-local", "claude/plugins")
_ABS_PATH_DRIVE_FWD_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:/")
_ABS_PATH_FIX = (
    "use a repo-relative path or a settings-home token, or mark the line "
    "`abs-path-ok: <reason>`"
)


def _is_abs_path_gated(path: str) -> bool:
    """True for a plan, brief or sizing document path."""
    p = _norm(path)
    if p.startswith("docs/plans/") or "/docs/plans/" in p:
        return p.endswith(".md")
    if p.startswith(record_homes.home_rel("sizings") + "/"):
        return p.endswith((".yaml", ".yml", ".md"))
    return "/briefs/" in p and p.endswith(".md")


_VERBATIM_QUOTE_KEY_RE = re.compile(r"^(\s*(?:-\s+)?)(intent|pm_verbatims|relayed_text|source_text)\s*:(.*)$")


def _is_sizing_yaml(path: str) -> bool:
    p = _norm(path)
    return p.startswith(record_homes.home_rel("sizings") + "/") and p.endswith((".yaml", ".yml"))


def _mask_verbatim_quote_fields(text: str) -> str:
    """`text` with every line of a verbatim PM quote field (intent, pm_verbatims, relayed_text, source_text) blanked.

    Line count is preserved so reported line numbers stay true. A field spans its key line plus the
    following blank or deeper-indented lines, and, for a block-list value, same-indent `- ` items."""
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        m = _VERBATIM_QUOTE_KEY_RE.match(lines[i])
        if not m:
            i += 1
            continue
        key_col = len(m.group(1))
        list_value = not m.group(3).strip()
        lines[i] = ""
        j = i + 1
        while j < len(lines):
            line = lines[j]
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if stripped and not (indent > key_col or (list_value and indent == key_col and stripped.startswith("- "))):
                break
            lines[j] = ""
            j += 1
        i = j
    return "\n".join(lines)


_SOURCE_ROOT_TOKEN = "DECLARED_SOURCE_ROOT"
_SOURCE_ROOT_MIN_SEGMENTS = 2
_HOME_PARENT_SEGMENTS = frozenset({"users", "home"})


def _declared_source_roots(text: str) -> List[str]:
    """The `local_source_identity.root` value of a plan's frontmatter or a sizing's top level; [] on any parse failure."""
    if "local_source_identity" not in text:
        return []
    try:
        import yaml

        body = text
        if text.lstrip().startswith("---"):
            parts = text.lstrip().split("---", 2)
            if len(parts) < 3:
                return []
            body = parts[1]
        data = yaml.safe_load(body)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    ident = data.get("local_source_identity")
    root = ident.get("root") if isinstance(ident, dict) else None
    return [root.strip()] if isinstance(root, str) and root.strip() else []


def _source_root_pattern(root: str) -> Optional["re.Pattern[str]"]:
    """A regex matching `root` in either separator spelling plus the path tail it prefixes; None for a root too shallow to honour."""
    lead = len(root) - len(root.lstrip("\\/"))
    segments = [s for s in re.split(r"[\\/]+", root) if s]
    named = segments[1:] if re.fullmatch(r"[A-Za-z]:", segments[0] if segments else "") else segments
    floor = _SOURCE_ROOT_MIN_SEGMENTS + (1 if named and named[0].lower() in _HOME_PARENT_SEGMENTS else 0)
    if len(segments) < _SOURCE_ROOT_MIN_SEGMENTS or len(named) < floor:
        return None
    first = re.escape(segments[0])
    if re.fullmatch(r"[A-Za-z]:", segments[0]):
        first = f"[{segments[0][0].lower()}{segments[0][0].upper()}]:"
    body = r"[\\/]+".join([first] + [re.escape(s) for s in segments[1:]])
    prefix = r"(?<![A-Za-z0-9_.\-\\/:])" + (r"[\\/]{%d}" % lead if lead else "")
    return re.compile(
        prefix + body + r"(?![A-Za-z0-9_\-])(?!\.[A-Za-z0-9])(?P<tail>(?:[\\/][^\s\"'`)\]>,;]*)?)"
    )


def _mask_declared_source_roots(text: str, roots: Sequence[str]) -> str:
    """`text` with each declared root and the path tail under it replaced by a neutral token; line count is preserved.

    A tail carrying a `..` segment is left unmasked so it still refuses."""
    for root in roots:
        pattern = _source_root_pattern(root)
        if pattern is None:
            continue

        def _sub(m: "re.Match[str]") -> str:
            if ".." in re.split(r"[\\/]+", m.group("tail")):
                return m.group(0)
            return _SOURCE_ROOT_TOKEN

        text = pattern.sub(_sub, text)
    return text


def merge_parent_identical_paths(
    worktree_root: Union[str, Path],
    paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> Set[str]:
    """The members of `paths` whose landed blob oid equals the blob at HEAD or at any parent named in MERGE_HEAD.

    MERGE_HEAD holds one sha per line (an octopus merge holds several). Empty when no MERGE_HEAD is live or any parent read fails (the gates then judge every path). Oid
    identity only, at any size; the landed bytes are hashed solely for a path a parent also holds."""
    import hashlib

    from coordinator_core.git.git_dir import resolve_git_dir
    from coordinator_core.git.git_state import read_commit

    try:
        merge_file = resolve_git_dir(worktree_root) / "MERGE_HEAD"
        if not merge_file.is_file():
            return set()
        merge_shas = merge_file.read_text(encoding="utf-8").split()
        if not merge_shas:
            return set()
        merge_commits = []
        for sha in merge_shas:
            commit = read_commit(worktree_root, sha)
            if commit is None:
                return set()
            merge_commits.append(commit)
        by_norm = {_norm(p): p for p in paths if p}
        rels = sorted(by_norm)
        parent_oids: Dict[str, Set[str]] = {}
        for rel, entry in head_blobs(worktree_root, rels).items():
            parent_oids.setdefault(rel, set()).add(entry[1])
        for merge_commit in merge_commits:
            spine = read_tree_spine(worktree_root, rels, root_tree_sha=merge_commit.tree)
            if spine is None:
                continue
            for rel in rels:
                head_dir, _, name = rel.rpartition("/")
                entry = spine.get(head_dir, {}).get(name)
                if entry is not None and entry[0] != 0o40000:
                    parent_oids.setdefault(rel, set()).add(entry[1])
        identical: Set[str] = set()
        for rel, oids in parent_oids.items():
            data = read_source(by_norm[rel])
            if data is None:
                continue
            if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() in oids:
                identical.add(by_norm[rel])
        return identical
    except Exception:  # noqa: BLE001 -- an unreadable parent exempts nothing
        return set()


def abs_path_citation_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Refuse a commit whose landed plan, brief or sizing blob ADDS an absolute machine path over its HEAD blob.

    Filter-first on path, then on a cheap substring pre-scan of the landed text; HEAD is read only for a
    path that passes both. On a merge commit a path whose blob is identical to a parent's is not judged.
    In-process: `new_violations` over `read_source` and the HEAD tree, no spawn."""
    candidates = [p for p in gate_paths if _is_abs_path_gated(p)]
    if candidates:
        unchanged = merge_parent_identical_paths(worktree_root, candidates, read_source)
        candidates = [p for p in candidates if p not in unchanged]
    if not candidates:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    hot: List[Tuple[str, str]] = []
    for rel in candidates:
        data = read_source(rel)
        if data is None or b"\0" in data:
            continue
        after = data.decode("utf-8", errors="replace")
        if _is_sizing_yaml(rel):
            after = _mask_verbatim_quote_fields(after)
        if any(m in after for m in _ABS_PATH_CHEAP_MARKERS):
            hot.append((rel, after))
    if not hot:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])

    from coordinator_core.ops.session.abs_path_carve_outs import CARVE_OUTS_FILENAME, load_carve_outs
    from coordinator_core.ops.session.guard_concrete_path_citations import new_violations

    root = Path(worktree_root)
    common_dir = resolve_git_common_dir(root)
    spine = read_tree_spine(root, [rel for rel, _ in hot])
    carve_outs = load_carve_outs(root)
    diagnostics: List[str] = []
    for rel, after in hot:
        if rel == CARVE_OUTS_FILENAME:
            continue
        before = _head_text(spine, common_dir, rel) or ""
        if _is_sizing_yaml(rel):
            before = _mask_verbatim_quote_fields(before)
        roots = _declared_source_roots(after)
        if roots:
            after = _mask_declared_source_roots(after, roots)
            before = _mask_declared_source_roots(before, roots)
        for f in new_violations(before, after, rel, carve_outs):
            diagnostics.append(f"{f.file}:{f.line} {f.rule} {f.matched} -- {_ABS_PATH_FIX}")
    if not diagnostics:
        return GateOutcome(passed=True, skipped=False, diagnostics=[])
    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


_MACHINE_LOCAL_TEMPLATE = Path(__file__).resolve().parents[3] / "coordinator" / "templates" / "bin" / "_machine_local.py"


@functools.lru_cache(maxsize=1)
def _machine_local_classifier():
    """The stdlib-only `_machine_local.py` template loaded by file path, or None when it is absent."""
    if not _MACHINE_LOCAL_TEMPLATE.is_file():
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("_machine_local_reparse_gate", _MACHINE_LOCAL_TEMPLATE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        return None
    return module


def reparse_advisory_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
) -> GateOutcome:
    """Advisory only, never refuses: one `reparse<TAB><path> -> <target>` diagnostic per unallowlisted
    junction or symlink among the ancestor directories of `gate_paths` below the worktree root.
    lstat of each distinct ancestor only: bounded by the commit, no whole-tree walk, no spawn."""
    ml = _machine_local_classifier()
    if ml is None or not gate_paths:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    root = Path(worktree_root)
    folded = os.sep == "\\"
    seen: Set[str] = set()
    for rel in gate_paths:
        parent = (rel.replace("\\", "/") if folded else rel).rpartition("/")[0]
        while parent and parent != "." and parent not in seen:
            seen.add(parent)
            parent = parent.rpartition("/")[0]
    ancestors = {a.replace("/", os.sep) for a in seen} if folded else seen
    hits: List[Tuple[str, str]] = []
    for rel in sorted(ancestors):
        path = str(root / rel)
        try:
            kind, target = ml._classify_stat(os.lstat(path), path)
        except OSError:
            continue
        if kind in ("junction", "symlink") and not ml._reparse_builtin_pass(path, kind, target):
            hits.append((path, target))
    if hits:
        try:
            allow = ml._reparse_allowlist(ml._build_resolution_layers(ml._registry_dir()))
        except Exception:
            # Unreadable registry: report every hit rather than hide one (advisory, never refuses).
            allow = set()
        hits = [(p, t) for p, t in hits if ml._norm_link(p) not in allow]
    diagnostics = [f"reparse\t{p} -> {t}" for p, t in hits]
    return GateOutcome(passed=True, skipped=False, diagnostics=diagnostics)


def scratch_input_advisory_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Advisory only, never refuses: at most one `[scratch-input]` diagnostic for the whole commit,
    over the landed bytes `read_source` returns (None for a deletion)."""
    try:
        from coordinator_core.scratch_reads import (
            advisory_line,
            configured_scratch_root,
            scannable,
            scratch_reads,
        )

        candidates = [p for p in gate_paths if scannable(p)]
        if not candidates:
            return GateOutcome(passed=True, skipped=True, diagnostics=[])
        root = os.fspath(worktree_root)
        scratch_root = configured_scratch_root() or ""
        hits = []
        for rel in candidates:
            data = read_source(rel)
            if data is None:
                continue
            text = data.decode("utf-8", "replace")
            found = scratch_reads(rel, text, repo_root=root, scratch_root=scratch_root)
            hits.extend((rel.replace("\\", "/"), read) for read in found)
        line = advisory_line(hits)
        return GateOutcome(passed=True, skipped=False, diagnostics=[line] if line else [])
    except Exception:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])


def scratch_citation_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Advisory only, never refuses: at most one diagnostic for the whole commit, joining the copy-call
    advisory of each landing handoff, decision record or PM flag that cites a scratch file. A deleted
    path is skipped; any error yields no diagnostic. No spawn."""
    try:
        from coordinator_core.session import scratch_citations

        root = Path(worktree_root)
        texts: List[str] = []
        for rel in gate_paths:
            if not scratch_citations.is_decision_record(rel):
                continue
            data = read_source(rel)
            if data is None:
                continue
            text = scratch_citations.advisory(rel, data.decode("utf-8", "replace"), root)
            if text:
                texts.append(text)
        return GateOutcome(passed=True, skipped=False, diagnostics=["\n".join(texts)] if texts else [])
    except Exception:  # noqa: BLE001 -- an advisory never stops a commit
        return GateOutcome(passed=True, skipped=True, diagnostics=[])


_IMPORT_ERROR_NAMES = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)


_TRY_NODES = (ast.Try, ast.TryStar)


def _guards_import_error(node: ast.Try) -> bool:
    """True when a handler of `node` would swallow a failed import (bare, or a named catch-all)."""
    for handler in node.handlers:
        caught = handler.type
        if caught is None:
            return True
        elts = caught.elts if isinstance(caught, ast.Tuple) else [caught]
        for elt in elts:
            tail = elt.attr if isinstance(elt, ast.Attribute) else getattr(elt, "id", None)
            if tail in _IMPORT_ERROR_NAMES:
                return True
    return False


def _unguarded_imports(tree: ast.AST) -> List[ast.stmt]:
    """Every `import` / `from ... import` outside a `try` that swallows ImportError."""
    found: List[ast.stmt] = []

    def visit(stmts: Sequence[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                found.append(node)
                continue
            if isinstance(node, _TRY_NODES):
                if not _guards_import_error(node):
                    visit(node.body)
                visit(node.orelse)
                visit(node.finalbody)
                for handler in node.handlers:
                    visit(handler.body)
                continue
            for field in ("body", "orelse"):
                inner = getattr(node, field, None)
                if isinstance(inner, list):
                    visit(inner)
            for case in getattr(node, "cases", ()):
                visit(case.body)

    visit(getattr(tree, "body", []))
    return found


@functools.lru_cache(maxsize=2048)
def _top_level_def(name: str) -> "re.Pattern[bytes]":
    n = re.escape(name.encode("utf-8"))
    return re.compile(rb"^(?:(?:async[ \t]+)?def|class)[ \t]+" + n + rb"\b|^" + n + rb"[ \t]*[:=][^=]", re.M)


def _target_names(target: ast.AST, out: Set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, ast.Starred):
        _target_names(target.value, out)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _target_names(elt, out)


def _module_bindings(tree: ast.Module) -> Tuple[Set[str], bool]:
    """(names bound at module level, open); `open` when a star import, `__getattr__` or `globals()` may supply more."""
    names: Set[str] = set()
    is_open = False

    def walk(stmts: Sequence[ast.stmt]) -> None:
        nonlocal is_open
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(st.name)
                if st.name == "__getattr__":
                    is_open = True
            elif isinstance(st, ast.Assign):
                for tgt in st.targets:
                    _target_names(tgt, names)
            elif isinstance(st, (ast.AnnAssign, ast.AugAssign)):
                _target_names(st.target, names)
            elif isinstance(st, ast.Import):
                for alias in st.names:
                    names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(st, ast.ImportFrom):
                for alias in st.names:
                    if alias.name == "*":
                        is_open = True
                    else:
                        names.add(alias.asname or alias.name)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                _target_names(st.target, names)
                walk(st.body)
                walk(st.orelse)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    if item.optional_vars is not None:
                        _target_names(item.optional_vars, names)
                walk(st.body)
            elif isinstance(st, (ast.If, ast.While)):
                walk(st.body)
                walk(st.orelse)
            elif type(st).__name__ == "TypeAlias":
                _target_names(st.name, names)
            elif type(st).__name__ == "Match":
                is_open = True
            elif isinstance(st, _TRY_NODES):
                walk(st.body)
                for handler in st.handlers:
                    walk(handler.body)
                walk(st.orelse)
                walk(st.finalbody)
            elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
                fn = st.value.func
                if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Call):
                    inner = fn.value.func
                    if getattr(inner, "id", None) == "globals":
                        is_open = True

    walk(tree.body)
    return names, is_open


def _module_parts(rel: str) -> Tuple[str, ...]:
    """Dotted-module parts a repo-relative `.py` path is imported as."""
    parts = rel[: -len(".py")].split("/")
    return tuple(parts[:-1] if parts[-1] == "__init__" else parts)


class _Parsed(NamedTuple):
    """One parsed `.py` blob: module-level `bindings`, `is_open`, and its unguarded `imports`.

    Each import is `(is_from, lineno, level, module, names)`; `bindings` is a frozenset shared across callers."""

    bindings: FrozenSet[str]
    is_open: bool
    imports: Tuple[Tuple[bool, int, int, Optional[str], Tuple[str, ...]], ...]


_PARSE_CACHE_MAX = 4096
_IMPORT_CLOSURE_DEADLINE_SECONDS = 20.0
_PARSE_MISS = object()
_parse_cache: "OrderedDict[str, Optional[_Parsed]]" = OrderedDict()
_parse_cache_lock = threading.Lock()


def _blob_sha(data: bytes) -> str:
    """Git's SHA-1 blob id of `data`, so worktree bytes and a HEAD tree entry share one cache key."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _parse_cached(sha: str, data: bytes) -> Optional[_Parsed]:
    """`data` parsed once per blob `sha` for the life of the process (LRU, bounded); None when it does not parse."""
    with _parse_cache_lock:
        hit = _parse_cache.get(sha, _PARSE_MISS)
        if hit is not _PARSE_MISS:
            _parse_cache.move_to_end(sha)
            return hit  # type: ignore[return-value]
    try:
        tree = ast.parse(data)
        bindings, is_open = _module_bindings(tree)
        imports = tuple(
            (isinstance(n, ast.ImportFrom), n.lineno, getattr(n, "level", 0) or 0, getattr(n, "module", None),
             tuple(a.name for a in n.names))
            for n in _unguarded_imports(tree)
        )
        parsed: Optional[_Parsed] = _Parsed(frozenset(bindings), is_open, imports)
    except (SyntaxError, ValueError, RecursionError):
        parsed = None
    with _parse_cache_lock:
        _parse_cache[sha] = parsed
        _parse_cache.move_to_end(sha)
        while len(_parse_cache) > _PARSE_CACHE_MAX:
            _parse_cache.popitem(last=False)
    return parsed


class _HeadReadError(Exception):
    """A read of HEAD's commit, tree or blobs failed; the message names the failure."""


def _literal_object_env() -> Dict[str, str]:
    """Process environment with Git replace refs suppressed, so HEAD reads see literal object IDs."""
    return {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}


_COMMIT_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _literal_head_commit(root: Union[str, Path]) -> Optional[str]:
    """HEAD's commit SHA, read once in-process (no spawn) so every HEAD read of one gate run sees one snapshot.

    Returns None for an unborn branch or a supplied tree with no Git metadata.
    Raises `_HeadReadError` for an unreadable repository HEAD."""
    try:
        sha = head_sha(root, fresh=True)
    except (OSError, ValueError):
        sha = None
    if sha and _COMMIT_SHA_RE.fullmatch(sha):
        return sha
    if sha is None:
        try:
            (Path(root) / ".git").lstat()
        except FileNotFoundError:
            return None
        branch = head_branch(root)
        if branch and branch != "HEAD" and not branch.startswith("refs/"):
            probe = run_git(["for-each-ref", "--format=%(refname)", "--", f"refs/heads/{branch}"], cwd=str(root))
            if probe.returncode == 0 and not probe.timed_out and not (probe.stdout or probe.stderr):
                return None
    raise _HeadReadError("HEAD does not resolve to a commit")


_IMPORT_GAPS = (b" import", b"  ", b" \t", b" \x0c", b" \\", b"\t", b"\x0c", b"\\")
_IN_PROCESS_READ_MAX = 32


def _head_py_matching(
    root: Union[str, Path], needles: Sequence[bytes], commit: str, *, pathspecs: Sequence[str] = ()
) -> List[str]:
    """Paths of `.py` files in `commit`'s tree (under literal `pathspecs`, if given) holding any of `needles`.

    Raises `_HeadReadError` when git fails (exit 1 is git's "no match" and returns `[]`) or its output is malformed."""
    specs = [f":(literal){spec}" for spec in pathspecs] or ["*.py"]
    proc = run_git(
        ["grep", "--threads=1", "-l", "-z", "-a", "-F", "-f", "-", commit, "--", *specs], cwd=str(root), binary=True,
        input=b"\n".join(needles) + b"\n", env=_literal_object_env(),
    )
    if proc.returncode not in (0, 1) or proc.timed_out or proc.stderr:
        raise _HeadReadError(f"`git grep -l HEAD` exited {proc.returncode}{' (timed out)' if proc.timed_out else ''}")
    out = proc.stdout_bytes
    if out and not out.endswith(b"\0"):
        raise _HeadReadError("`git grep -l HEAD` output was cut short")
    prefix = commit.encode("ascii") + b":"
    paths: List[str] = []
    for raw in out.split(b"\0")[:-1]:
        if not raw.startswith(prefix) or b"\n" in raw:
            raise _HeadReadError("`git grep -l HEAD` printed an unreadable path")
        paths.append(raw[len(prefix):].decode("utf-8", "surrogateescape"))
    return [path for path in paths if path.endswith(".py")]


def _spine_head_blobs(
    root: Union[str, Path], common: Path, tree_sha: str, paths: Sequence[str]
) -> Iterator[Tuple[str, str, bytes]]:
    """`(path, sha, bytes)` of each of `paths` under `tree_sha`, read in-process."""
    spine = read_tree_spine(root, paths, root_tree_sha=tree_sha) if paths else {}
    if spine is None:
        raise _HeadReadError("HEAD tree could not be enumerated")
    for path in paths:
        parent, _, leaf = path.rpartition("/")
        entry = spine.get(parent, {}).get(leaf)
        if entry is None or entry[0] in (0o40000, 0o160000):
            raise _HeadReadError(f"importer blob could not be read: {path}")
        obj = read_object(common, entry[1])
        if obj is None or obj[0] != "blob":
            raise _HeadReadError(f"importer blob could not be read: {path}")
        yield path, entry[1], obj[1]


def _batch_head_blobs(root: Union[str, Path], commit: str, paths: Sequence[str]) -> Iterator[Tuple[str, str, bytes]]:
    """`(path, sha, bytes)` of each of `paths` in `commit`, from one `git cat-file --batch`."""
    request = b"".join(f"{commit}:{path}\n".encode("utf-8", "surrogateescape") for path in paths)
    proc = run_git(["cat-file", "--batch"], cwd=str(root), binary=True, input=request, env=_literal_object_env())
    if proc.returncode != 0 or proc.timed_out or proc.stderr:
        raise _HeadReadError(f"`git cat-file --batch` exited {proc.returncode}{' (timed out)' if proc.timed_out else ''}")
    out, pos = proc.stdout_bytes, 0
    for path in paths:
        end = out.find(b"\n", pos)
        header = out[pos:end].split(b" ") if end >= 0 else []
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            raise _HeadReadError(f"importer blob could not be read: {path}")
        sha = header[0].decode("ascii", "replace")
        start, stop = end + 1, end + 1 + int(header[2])
        if not _COMMIT_SHA_RE.fullmatch(sha) or out[stop:stop + 1] != b"\n":
            raise _HeadReadError(f"importer blob could not be read: {path}")
        yield path, sha, out[start:stop]
        pos = stop + 1
    if pos != len(out):
        raise _HeadReadError("`git cat-file --batch` printed more replies than asked")


def _closure_advisory_deadline() -> str:
    return (f"import_closure_gate: advisory: deadline of {_IMPORT_CLOSURE_DEADLINE_SECONDS:g}s exceeded; names "
            f"removed by this commit were not fully checked against unchanged importers")


def _removed_names_dangling(
    worktree_root: Union[str, Path],
    candidates: Sequence[str],
    landed_bindings: Callable[[str], Optional[Tuple[AbstractSet[str], bool]]],
    is_submodule: Callable[[Sequence[str], str], bool],
    report: Callable[[str], None],
) -> Optional[str]:
    """Report each landed-tree `.py` outside `candidates` that imports a name a changed module drops at HEAD.

    Names bound at HEAD (`_module_bindings`) but absent from the landed bytes are removed. Importers are found
    by module, never by removed name (one `git grep -l`, plus one over the changed package dirs), and read
    in-process, or by one `git cat-file --batch` above `_IN_PROCESS_READ_MAX`.
    Returns an `import_closure_gate: advisory: ...` diagnostic when the check could not decide (a failed HEAD
    read, or `_IMPORT_CLOSURE_DEADLINE_SECONDS` exceeded after the search, reads or parses), else None."""
    deadline = time.monotonic() + _IMPORT_CLOSURE_DEADLINE_SECONDS
    try:
        commit = _literal_head_commit(worktree_root)
        if commit is None:
            return None
        common = resolve_git_common_dir(Path(worktree_root))
        head = read_object(common, commit)
        tree_line = head[1].partition(b"\n")[0] if head and head[0] == "commit" else b""
        tree_sha = tree_line.removeprefix(b"tree ").decode("ascii", "replace")
        if not tree_line.startswith(b"tree ") or not _COMMIT_SHA_RE.fullmatch(tree_sha):
            raise _HeadReadError("HEAD commit has no readable tree")
        spine = read_tree_spine(worktree_root, candidates, root_tree_sha=tree_sha)
        if spine is None:
            raise _HeadReadError("HEAD tree could not be enumerated")
        removed: Dict[Tuple[str, ...], Tuple[str, Set[str]]] = {}
        for rel in candidates:
            parent, _, leaf = rel.rpartition("/")
            entry = spine.get(parent, {}).get(leaf)
            if entry is None or entry[0] in (0o40000, 0o160000):
                continue
            landed = landed_bindings(rel)
            if landed is None or landed[1]:
                continue
            obj = read_object(common, entry[1])
            if obj is None or obj[0] != "blob":
                raise _HeadReadError(f"original blob could not be read: {rel}")
            parsed = _parse_cached(entry[1], obj[1])
            if parsed is None:
                continue
            gone = parsed.bindings - landed[0]
            if gone:
                removed[_module_parts(rel)] = (rel, gone)
        if not removed:
            return None
        skip = set(candidates)
        modules = [
            (parts[-1].encode("utf-8"), f"{'/'.join(parts)}/" if rel.endswith("/__init__.py") else None,
             tuple(n.encode("utf-8") for n in names))
            for parts, (rel, names) in removed.items() if parts
        ]
        needles = sorted({leaf + gap for leaf, _pkg, _names in modules for gap in _IMPORT_GAPS})
        found = set(_head_py_matching(worktree_root, needles, commit)) if needles else set()
        pkg_dirs = sorted({pkg for _leaf, pkg, _names in modules if pkg})
        if pkg_dirs:
            # `from . import n` names no module; every bare relative import ends its dots in one of these.
            dotted = [b"." + gap for gap in _IMPORT_GAPS] + [b".import"]
            found.update(_head_py_matching(worktree_root, dotted, commit, pathspecs=pkg_dirs))
        if time.monotonic() > deadline:
            return _closure_advisory_deadline()
        grepped = sorted(found - skip)
        if len(grepped) > _IN_PROCESS_READ_MAX:
            blobs = _batch_head_blobs(worktree_root, commit, grepped)
        else:
            blobs = _spine_head_blobs(worktree_root, common, tree_sha, grepped)
        importers: List[Tuple[str, str, bytes]] = []
        for path, sha, source in blobs:
            if time.monotonic() > deadline:
                return _closure_advisory_deadline()
            if b"import" not in source:
                continue
            # Without a literal removed name only identifier normalization or a non-UTF-8 encoding can spell it.
            opaque = not source.isascii() or b"coding" in source
            if any(
                (leaf in source or (pkg is not None and path.startswith(pkg)))
                and (opaque or any(n in source for n in names))
                for leaf, pkg, names in modules
            ):
                importers.append((path, sha, source))
    except (_HeadReadError, OSError, ValueError) as exc:
        return (f"import_closure_gate: advisory: HEAD could not be read ({exc}); names removed by this commit "
                f"were not checked against unchanged importers")
    for importer, sha, source in sorted(importers):
        if time.monotonic() > deadline:
            return _closure_advisory_deadline()
        parsed = _parse_cached(sha, source)
        if parsed is None:
            continue
        pkg = importer.split("/")[:-1]
        for is_from, lineno, level, module, imported in parsed.imports:
            if not is_from:
                continue
            if level:
                keep = len(pkg) - (level - 1)
                if keep < 0:
                    continue
                parts = pkg[:keep] + (module.split(".") if module else [])
            else:
                parts = module.split(".") if module else []
            hit = removed.get(tuple(parts))
            if hit is None:
                continue
            target, names = hit
            for name in imported:
                if name in names and not is_submodule(parts, name):
                    report(f"{importer}:{lineno}: `from {'.'.join(parts)} import {name}` -- "
                           f"`{name}` is removed from {target} by this commit while {importer} outside "
                           f"the commit still imports it; keep it there or land the importer's update with it")
    return None


def import_closure_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Refuse a changed `.py` whose intra-repo `import` / `from x import y` does not resolve in the landed tree,
    and a changed `.py` that drops a top-level name a landed-tree `.py` outside the commit still imports.

    Not covered: keyword arguments, dynamic imports, attribute access, third-party modules,
    `except ImportError`-guarded imports, importers outside the commit that import the module itself
    (`import pkg.x`), a deleted module's importers; dynamically provided names pass. A check that cannot
    decide (a failed HEAD read: git exits non-zero, a blob is missing or short; or the deadline exceeded)
    passes with one `import_closure_gate: advisory:` diagnostic; a genuine dangling import still refuses.
    """
    candidates = [p for p in gate_paths if p.endswith(".py")]
    if not candidates:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    source_cache: Dict[str, Optional[bytes]] = {}
    bindings_cache: Dict[str, Optional[Tuple[AbstractSet[str], bool]]] = {}
    top_cache: Dict[str, bool] = {}

    def read(rel: str) -> Optional[bytes]:
        if rel not in source_cache:
            source_cache[rel] = read_source(rel)
        return source_cache[rel]

    def module_file(parts: Sequence[str]) -> Optional[str]:
        if not parts:
            return None
        base = "/".join(parts)
        for rel in (base + ".py", base + "/__init__.py"):
            if read(rel) is not None:
                return rel
        return None

    def is_submodule(parts: Sequence[str], name: str) -> bool:
        return module_file(list(parts) + [name]) is not None or is_namespace_dir(list(parts) + [name])

    def is_namespace_dir(parts: Sequence[str]) -> bool:
        return (Path(worktree_root).joinpath(*parts)).is_dir()

    def top_in_tree(top: str) -> bool:
        if top not in top_cache:
            top_cache[top] = (read(top + "/__init__.py") is not None) or (read(top + ".py") is not None)
        return top_cache[top]

    def bindings_of(rel: str) -> Optional[Tuple[AbstractSet[str], bool]]:
        if rel not in bindings_cache:
            data = read(rel)
            result: Optional[Tuple[AbstractSet[str], bool]] = None
            if data is not None:
                parsed = _parse_cached(_blob_sha(data), data)
                result = (set(), True) if parsed is None else (parsed.bindings, parsed.is_open)
            bindings_cache[rel] = result
        return bindings_cache[rel]

    diagnostics: List[str] = []
    seen: Set[str] = set()

    def report(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            diagnostics.append(msg)

    def check_from(rel: str, lineno: int, parts: List[str], names: List[str]) -> None:
        shown = ".".join(parts) or "."
        target = module_file(parts)
        wanted = [n for n in names if n != "*"]
        if target is None:
            if is_namespace_dir(parts):
                return
            missing = [n for n in wanted if not is_submodule(parts, n)]
            if missing:
                path = "/".join(parts)
                add = f"{path}.py (or {path}/__init__.py)" if parts else "the package root"
                report(f"{rel}:{lineno}: `from {shown} import {', '.join(missing)}` -- "
                       f"module `{shown}` is not in the landed tree; add {add}")
            return
        blob = read(target)
        pending = [n for n in wanted if blob is None or not _top_level_def(n).search(blob)]
        if not pending:
            return
        info = bindings_of(target)
        if info is None or info[1]:
            return
        for name in pending:
            if name not in info[0] and not is_submodule(parts, name):
                report(f"{rel}:{lineno}: `from {shown} import {name}` -- `{name}` is not defined "
                       f"or re-exported by {target} in the landed tree; add it there")

    for rel in candidates:
        data = read(rel)
        if data is None or b"import" not in data:
            continue
        parsed = _parse_cached(_blob_sha(data), data)
        if parsed is None:
            continue
        pkg = rel.split("/")[:-1]
        for is_from, lineno, level, module, imported in parsed.imports:
            if not is_from:
                for dotted in imported:
                    parts = dotted.split(".")
                    if top_in_tree(parts[0]) and module_file(parts) is None and not is_namespace_dir(parts):
                        path = "/".join(parts)
                        report(f"{rel}:{lineno}: `import {dotted}` -- module is not in "
                               f"the landed tree; add {path}.py (or {path}/__init__.py)")
                continue
            if level:
                keep = len(pkg) - (level - 1)
                if keep < 0:
                    continue
                parts = pkg[:keep] + (module.split(".") if module else [])
            else:
                parts = module.split(".") if module else []
                if not parts or not top_in_tree(parts[0]):
                    continue
            check_from(rel, lineno, parts, list(imported))

    undecided = _removed_names_dangling(worktree_root, candidates, bindings_of, is_submodule, report)
    if not diagnostics:
        return GateOutcome(passed=True, skipped=False, diagnostics=[undecided] if undecided else [])
    return GateOutcome(passed=False, skipped=False, diagnostics=diagnostics)


def landed_names_gate(
    worktree_root: Union[str, Path],
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
) -> GateOutcome:
    """Refuse a changed `.py` naming (`alias.attr`, literal `getattr`) something only the worktree has.

    Wraps `landed_names.uncommitted_name_refusals` over the same landed reader as
    `import_closure_gate`. A checker that cannot decide passes with one diagnostic.
    """
    candidates = [p for p in gate_paths if p.endswith(".py")]
    if not candidates:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    from coordinator_core.ops.ceremony.landed_names import uncommitted_name_refusals

    refusals = uncommitted_name_refusals(Path(worktree_root), candidates, read_source)
    if refusals is None:
        return GateOutcome(
            passed=True, skipped=False,
            diagnostics=["landed_names_gate: could not run; landing allowed unverified"],
        )
    return GateOutcome(passed=not refusals, skipped=False, diagnostics=list(refusals))


_PROG_NAME = "check-workstream-complete-deletion-blocks.sh"


def _parse_cli_args(argv: Sequence[str]) -> Optional[tuple]:
    """Parse `<msg_file> [-- <pathspec>...]`; returns None on a usage error.

    Purpose: reproduces the bash original's argv shape byte-for-byte --
    a bare `--` with zero trailing paths is equivalent to omitting it
    (whole-index mode), matching the original's header comment.

    Pathspec separators are normalised here, once, for every caller: `gate_scope` is an exact-string
    set built from `git diff --cached --name-status` (forward slashes). Conditional on `os.name == "nt"`:
    on POSIX a backslash is a legal filename character and stripping it would drop the path from scope.
    """
    if len(argv) < 1:
        return None
    msg_file = argv[0]
    rest = list(argv[1:])
    pathspec: List[str] = []
    if rest and rest[0] == "--":
        pathspec = rest[1:]
    if os.name == "nt":
        pathspec = [p.replace("\\", "/") for p in pathspec]
    return (msg_file, pathspec)


def main(argv: Sequence[str]) -> int:
    """CLI entry point: validate a prepared commit message's Step-2.67 blocks.

    Purpose: a fail-loud gate -- callers rely on exit codes 0/1/2/3 exactly
    as the bash original defined them; see module docstring's Provenance note.

    Exit codes (reproduced verbatim from the bash original):
        0 -- all claims match staged reality (gate green; safe to commit)
        1 -- claim mismatch (fix commit body or re-stage)
        2 -- usage error (missing arg, msg_file unreadable)
        3 -- environment error (not in a git repo)
    """
    from coordinator_core.ops.ceremony.git_native import _git

    parsed = _parse_cli_args(argv)
    if parsed is None:
        print(
            f"usage: {_PROG_NAME} <prepared-commit-msg-file> [-- <pathspec>...]",
            file=sys.stderr,
        )
        return 2
    msg_file, pathspec = parsed

    try:
        with open(msg_file, "r", encoding="utf-8", errors="replace") as fh:
            msg_text = fh.read()
    except OSError:
        print(f"cannot read prepared commit message file: {msg_file}", file=sys.stderr)
        return 2

    cwd = os.getcwd()
    rev_parse = _git(["rev-parse", "--git-dir"], cwd=cwd)
    if not rev_parse.ok:
        print("not in a git repository (run from inside a repo)", file=sys.stderr)
        return 3

    # No pathspec at all (or `--` with zero trailing paths, per _parse_cli_args)
    # is whole-index mode -- must NOT trip deletion_block_gate()'s
    # skip-gate-when-empty shortcut (see that function's `whole_index` param
    # docstring for why an empty gate_paths means something different here
    # than it does for its other caller).
    outcome = deletion_block_gate(
        msg_text, gate_paths=pathspec, cwd=cwd, whole_index=not pathspec
    )

    if not outcome.passed:
        diagnostic = "\n".join(outcome.diagnostics)
        print(
            f"workstream-complete Step 2.67 block validation failed:\n{diagnostic}",
            file=sys.stderr,
        )
        print(
            "\nFix the commit body to match `git diff --cached` reality, then re-run.",
            file=sys.stderr,
        )
        return 1
    return 0
