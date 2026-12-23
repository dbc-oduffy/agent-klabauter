"""
coordinator_core.ops.review_freeze_diff — freeze a caller-supplied range-diff
plus the freeze-time HEAD sha to
``state/review-trail/diffs/<slice-id>.{diff,head.sha}``, by name.

Purpose: registers ``review.freeze_diff``. coordinator:code-reviewer's Bash is
allowlist-confined by ``coordinator_core.bash_guards.block_reviewer_bash_outside_allowlist``
(fail-closed, no escape hatch, correctly so) — it cannot run `git diff` itself.
Five non-weekly coordinator-content-repo review-dispatch gates each grew a hand-written
``git diff <range> -- <paths> > state/review-trail/diffs/<slice-id>.diff``
fenced shell block to work around that — a command payload an EM reads out of
a markdown fence and retypes into a shell (unlintable, untestable, invisible
to the coverage gate, because a fence is not a file — PM ruling, 2026-07-22).
This op is the named entrypoint those five fences collapse into.

Same contract and on-disk shape as the pre-existing standalone CLI
``coordinator/bin/freeze-review-diff.py`` (landed 2026-07-23, commits
`2a592819`/`eebb9b48`, before this op existed) — that CLI now delegates its
git-diff-and-write algorithm to :func:`freeze_diff` below instead of running
its own subprocess calls, so the composing algorithm exists exactly once.
The CLI keeps its own argv parsing / exit-code contract (a JSON-RPC op has no
argv to parse); this module owns everything past "range + slice_id + paths
have been extracted from the caller".

Spec backlink: cross-repo/inbox/2026-07-23-claude-central-em-review-diff-freeze-op-wanted.md
Prior pattern: coordinator/skills/parallel-code-review/SKILL.md (coordinator-content-repo) — the
existing frozen-diff + head.sha shape this op generalizes to the other five
non-weekly review-dispatch gates.
Sibling op: coordinator_core.ops.ceremony.snapshot_diff_and_head
(``review.snapshot_diff_and_head``) — SHA-pair-named snapshot directory,
DEFAULTED base/head refs, built for the weekly ceremony's own idempotency
shape. This op is deliberately NOT a variant of that one: its range is
NEVER defaulted (see negative-spec) and its output is named by caller-chosen
``slice_id`` under a flat ``diffs/`` directory, matching the five gates'
pre-existing fence shape byte-for-byte rather than introducing a new one.

Negative-spec (hard-won — do NOT reintroduce):
    - Does NOT default ``range`` — not to ``origin/main...HEAD``, not to
      anything else. ``/workstream-complete`` resolves a *session-scoped*
      range (matching the ``Session-Id:`` git trailer) specifically so a
      shared ``work/*`` branch's concurrent-session commits are not swept
      into a review — the 2026-06-15 multi-EM-brightline-noise failure. A
      defaulted range here would silently reintroduce that trap at every
      caller. The caller owns range resolution; this op only owns freezing it.
    - Does NOT resolve or validate ``range`` beyond passing it to ``git diff``
      verbatim.
    - Does NOT shell to bash/sh — git only, via the Windows-safe
      ``ops.ceremony.git_native._git`` helper (CREATE_NO_WINDOW +
      stdin=DEVNULL; see that module's docstring).
    - Does NOT delete or rotate a prior freeze under the same slice_id — a
      second freeze under the same id overwrites the prior pair (same
      last-write-wins posture as ``review_trail.write``).
    - An UNRESTRICTED empty diff (``paths`` is ``None``/empty and the range
      nets to zero change) is a VALID outcome, not an error: both files are
      still written, and the returned envelope carries ``"empty": true`` for
      the caller to note — never a die-silent-on-zero-match gate.
      REVERSED for a restricted freeze (see next entry): the same "empty
      diff is valid" reasoning does not extend to a ``--paths`` entry that
      itself contributed nothing.
    - A ``--paths`` entry that matched NO change in the range is now a
      refusal, not silence. The frozen diff used to be able to come out
      narrower than the caller asked for with nothing saying so — a typo, a
      path the range never touched, or an edit that nets to zero all looked
      identical to "covered but boring" (K-101). ``_uncovered_paths``
      computes this in-process from the diff `freeze_diff` already holds (no
      added spawn) and the refusal fires BEFORE either output file is
      written, same posture as the zero-commit-range refusal below. The
      envelope carries ``uncovered_paths`` naming every unmatched entry:
      ``[]`` on success (including the valid unrestricted-empty case above),
      ``None`` on an unrelated error. There is no override flag; the remedy
      is to re-run without the dead entry.
    - Coverage matching is literal-or-directory-prefix ONLY — there is no
      fnmatch/wildmatch reimplementation. An entry containing a glob
      metacharacter (``*``, ``?``, ``[``) or starting with ``:`` (a magic
      pathspec) is excluded from the coverage check entirely and is NEVER
      reported as uncovered — it is not a path this op knows how to test for
      "matched no change", not a claim that it is always covered.
    - A rename or copy counts as covered if EITHER the old or the new path
      is in ``paths`` — read from the diff's own ``rename from``/``rename
      to``/``copy from``/``copy to`` header lines, not re-derived from the
      ``diff --git`` line (whose two sides differ for a rename, so the
      equal-halves split below does not apply to it).
    - Does NOT catch the moved-file case: a file moved out of the pathspec
      by a concurrent sweep shows up under ``git diff <range> -- <old-path>``
      as a plain deletion of the old path, which counts as a covered change
      (a deletion is a change). Seeing that the content actually moved
      outside the pathspec needs rename detection over the UNRESTRICTED
      diff — a second git spawn, which this op's spawn budget forbids (see
      "Cost:" below). The killed K-101 warning had the same blind spot, so
      this is not a regression against what was cut.
    - Worktree mode (``worktree=True``) does NOT touch ``.git/index``: no
      ``git add -N``, no staging of any kind. Untracked declared paths are
      read straight off disk and turned into a synthesized "new file" diff
      hunk in-process; the real index that `commit_paths` later commits
      through stays a private/scoped index the same way range mode's own
      commit leg already does (P157-C1) — nothing new here changes that.
    - Worktree mode spawns exactly ONE git process (`git diff <base> --
      <paths>`), same budget as range mode's own single spawn. It never
      probes per-path whether a path is tracked at base via a spawn —
      "tracked at base" is read from the already-in-process
      `parse_index_stat` (a plain `.git/index` file read, not a spawn),
      which is an approximation ("tracked in the current index") the
      caller accepts: this op's callers always pass a `base` that is HEAD
      or an ancestor of it with no intervening index surgery, so index and
      base tree agree for every declared path in practice.
    - Does NOT treat a zero-net-change diff over a >= 1-commit range as an
      error (see negative-spec entries above) — an unrestricted one stays a
      valid ``empty: true`` outcome. The ONLY refusal this op adds beyond
      the coverage refusal above is a diff-shaped ``range_`` (contains
      ``..``/``...``) that resolves to ZERO COMMITS via
      ``git rev-list --count`` — a range mangled en route (e.g. a Windows
      `.cmd` forwarder eating the caret in `<sha>^..<sha>`) collapsing to
      `<sha>..<sha>`. That refusal fires BEFORE either output file is
      written, mirroring ``review_trail_write._reject_empty_sha_range``
      (same discriminator, same ``git rev-list --count`` check) — see that
      function's docstring for the fuller incident history. Not copy-pasted
      into a second home: this op owns its own check because
      ``review_trail_write.py`` is a heavily peer-trafficked file whose own
      call sites this fix does not touch.

    - A non-UTF-8 file never refuses the freeze: its bytes become U+FFFD in the
      frozen diff (always valid UTF-8; every other file's section and every hunk
      line count is unchanged) and the reply's ``replaced_paths`` names it —
      ``[]`` when nothing was replaced, ``None`` on an error. Never silent.
    - A caller narrows a range with ``paths``; an exclusion such as
      ``':(exclude)state/'`` reaches git unchanged, for a single range and a batch.
    - A failed git spawn in the batch or worktree freeze raises ``FreezeGitError``
      carrying ``cause`` and ``returncode``; its message names both, with stderr
      or "(no stderr)" (a timeout has none).

Cost: pending — measured cold (one CLI freeze with ``--paths`` against one
    without, process time and procs via
    ``coordinator_core.benchmarks.process_time.batched_process_time_ms``) as
    part of P1b (`coordinator/bin/freeze-review-diff.py`'s test suite), which
    hands the numbers here through its run report (AC-P1-6). The coverage
    check itself adds no spawn: it parses the ``git diff`` output this op
    already holds.
"""


from __future__ import annotations

MUTATES = [  # slice_id-keyed, data-dependent set
    "state/review-trail/diffs/*.diff",
    "state/review-trail/diffs/*.head.sha",
    ".coordinator-local/review-freeze/*.uncovered.txt",
]

import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from coordinator_core.git.commit import (
    CommitRefused,
    FilterUnsupported,
    NothingToCommit,
    commit_paths,
    hash_worktree_blobs_via_spawn,
)
from coordinator_core.git.commit_trailers import apply_missing_trailers
from coordinator_core.git.literal_pathspec import git_pathspec, is_magic_pathspec
from coordinator_core.git.git_index import IndexParseError, parse_index_stat
from coordinator_core.git.index_write import IndexStaleAfterCommit, IndexWriteError
from coordinator_core.ipc import register_op
from coordinator_core import dispatch_abandon
from coordinator_core.git.run import GitResult, run_git
from coordinator_core.ops.review_findings_ledger import LedgerError, targets_add
from coordinator_core.session.core import resolve_session_id
from coordinator_core.session.declared_writes import declare_write


_INDEX_SNAPSHOT: ContextVar[Optional[Tuple[tuple, Dict[str, object]]]] = ContextVar(
    "review_freeze_diff_index_snapshot", default=None
)


def _index_stat_snapshot(repo_root: Path) -> Dict[str, object]:
    """`parse_index_stat(repo_root)` memoised on the index file's
    (path, st_ino, st_size, st_mtime_ns): git replaces `.git/index` by rename,
    so any rewrite changes the key. `IndexParseError` reads as `{}`. An
    unstattable index (gitfile worktree, missing) bypasses the memo.
    """
    try:
        st = (repo_root / ".git" / "index").stat()
        key: Optional[tuple] = (str(repo_root), st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        key = None
    held = _INDEX_SNAPSHOT.get()
    if key is not None and held is not None and held[0] == key:
        return held[1]
    try:
        snap: Dict[str, object] = parse_index_stat(repo_root)  # type: ignore[assignment]
    except IndexParseError:
        snap = {}
    if key is not None:
        _INDEX_SNAPSHOT.set((key, snap))
    return snap


def _validate_slice_id(slice_id: str) -> Optional[str]:
    """Return an error message if slice_id is not a bare filename component,
    else None. A slice-id is a filename component, not a path — reject any
    path separator or a `..` traversal segment (mirrors freeze-review-diff.py's
    original validation, now the single copy both the op and the CLI share)."""
    if not slice_id:
        return "slice_id is required"
    if "/" in slice_id or "\\" in slice_id:
        return f"slice_id must not contain a path separator: {slice_id!r}"
    if ".." in slice_id:
        return f"slice_id must not contain '..': {slice_id!r}"
    return None


_UNCOVERED_SAMPLE = 5


def _uncovered_refusal(repo_root: Path, slice_id: str, uncovered: List[str]) -> str:
    """The coverage refusal. Past `_UNCOVERED_SAMPLE` entries it prints a sample and writes the full
    list, one path per line, under `.coordinator-local/review-freeze/`; never raises on a failed write."""
    lead = "--paths entries matched no change in the range: "
    if len(uncovered) <= _UNCOVERED_SAMPLE:
        return f"{lead}{', '.join(uncovered)} — re-run without them."
    rel = Path(".coordinator-local") / "review-freeze" / f"{slice_id}.uncovered.txt"
    try:
        target = repo_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(f"{p}\n" for p in uncovered), encoding="utf-8", newline="\n")
        declare_write(target)
        where = f"full list: {rel.as_posix()}"
    except OSError:
        where = "full list: the result's `uncovered_paths`"
    sample = ", ".join(uncovered[:_UNCOVERED_SAMPLE])
    return f"{lead}{len(uncovered)} entries, first {_UNCOVERED_SAMPLE}: {sample}; {where} — re-run without them."


def _error(message: str, uncovered_paths: Optional[List[str]] = None) -> dict:
    """Structured-error envelope: contract fields present, values None, plus "error"."""
    return {
        "diff_path": None,
        "head_sha_path": None,
        "head_sha": None,
        "empty": None,
        "uncovered_paths": uncovered_paths,
        "replaced_paths": None,
        "error": message,
        "committed": False,
        "commit_sha": None,
        "commit_error": None,
    }


_is_magic_pathspec = is_magic_pathspec
_git_pathspec = git_pathspec

# Windows CreateProcess caps a command line at 32767 chars; a 646-path worktree freeze
# overran it and git "exited -1" with no stderr. Budget well under the cap for the prefix.
_ARGV_CHAR_BUDGET = 24000


def _pathspec_chunks(specs: List[str], budget: int = _ARGV_CHAR_BUDGET) -> List[List[str]]:
    """Split pathspecs into argv chunks whose joined length (one space each) stays within budget."""
    chunks: List[List[str]] = []
    cur: List[str] = []
    size = 0
    for spec in specs:
        cost = len(spec) + 3  # separator plus worst-case quoting
        if cur and size + cost > budget:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(spec)
        size += cost
    if cur:
        chunks.append(cur)
    return chunks


def _c_unquote(token: str) -> str:
    """Reverse git's C-style quoting of a path (``core.quotePath``, on by
    default): a ``"``-wrapped token with ``\\NNN`` octal byte escapes for
    non-ASCII/unusual bytes, plus ``\\\\``/``\\"``/``\\n``/``\\t``/``\\r``.
    A token that is not quoted is returned unchanged."""
    if len(token) < 2 or token[0] != '"' or token[-1] != '"':
        return token
    inner = token[1:-1]
    out = bytearray()
    i = 0
    simple = {"n": b"\n", "t": b"\t", "r": b"\r", "\\": b"\\", '"': b'"'}
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in "01234567":
                j = i + 1
                digits = ""
                while j < len(inner) and inner[j] in "01234567" and len(digits) < 3:
                    digits += inner[j]
                    j += 1
                out.append(int(digits, 8) & 0xFF)
                i = j
                continue
            if nxt in simple:
                out.extend(simple[nxt])
                i += 2
                continue
            out.extend(nxt.encode("utf-8"))
            i += 2
            continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="surrogateescape")


def _strip_ab_prefix(token: str) -> str:
    """Strip the pinned ``a/``/``b/`` prefix (`freeze_diff` always spawns
    ``git diff`` with ``--src-prefix=a/ --dst-prefix=b/``, so no other
    prefix is ever seen here)."""
    if token.startswith("a/") or token.startswith("b/"):
        return token[2:]
    return token


def _read_quoted_token(s: str) -> tuple[str, str]:
    """Read one C-quoted token (``s`` starts with ``"``) and return
    ``(token_including_quotes, remainder_after_token_and_one_space)``."""
    i = 1
    n = len(s)
    while i < n:
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == '"':
            break
        i += 1
    token = s[: i + 1]
    rest = s[i + 1 :]
    if rest.startswith(" "):
        rest = rest[1:]
    return token, rest


class FreezeGitError(ValueError):
    """A freeze's git spawn failed. `cause` is "timeout" | "spawn" | "killed" | "exit"
    (`GitResult.cause`); `returncode` is git's raw status."""

    def __init__(self, message: str, *, cause: str, returncode: int) -> None:
        super().__init__(message)
        self.cause = cause
        self.returncode = returncode


def _git(args, *, cwd, input_data=None) -> GitResult:
    """Run git and return its stdout as valid UTF-8 text with CR folded. A non-UTF-8 byte
    becomes U+FFFD (never refuses); `stdout_bytes` keeps git's raw bytes so a caller can
    name the files that changed (`_replaced_paths`)."""
    result = run_git(
        args, cwd=str(cwd), binary=True, wall_cap=dispatch_abandon.remaining(),
        input=input_data.encode("utf-8") if input_data is not None else None,
    )
    if not result.ok:
        return result
    text = result.stdout_bytes.decode("utf-8", errors="replace")
    return result._replace(stdout=text.replace("\r\n", "\n").replace("\r", "\n"))


#: A file section starts at a line beginning `diff --git `; every hunk line in git's raw bytes carries a
#: prefix character, so this never matches file content.
_DIFF_SECTION_START = re.compile(rb"^(?=diff --git )", re.MULTILINE)
_REPLACED_FALLBACK_NAME = "(diff section with unparsed path)"


def _printable_path(path: str) -> str:
    """`path` safe to encode as UTF-8: a surrogate-escaped byte (from `_c_unquote`) prints as `\\xNN`."""
    return path.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="backslashreplace")


def _replaced_paths(raw: bytes) -> List[str]:
    """Repo-relative paths of the file sections in git's raw diff `raw` that are not valid UTF-8
    (so `_git` replaced their bytes), in diff order. `[]` when all of `raw` is valid UTF-8, so a
    file whose real content is U+FFFD is never named."""
    try:
        raw.decode("utf-8")
        return []
    except UnicodeDecodeError:
        pass
    names: List[str] = []
    for section in _DIFF_SECTION_START.split(raw):
        try:
            section.decode("utf-8")
            continue
        except UnicodeDecodeError:
            pass
        found = sorted(_covered_paths_from_diff(section.decode("utf-8", errors="replace")) - {"/dev/null"})
        for name in [_printable_path(p) for p in found] or [_REPLACED_FALLBACK_NAME]:
            if name not in names:
                names.append(name)
    return names


def _git_error(what: str, result: GitResult) -> FreezeGitError:
    """The typed refusal for a failed git spawn. Trap: git can exit non-zero with empty stderr
    (a timeout always does), so the cause and exit status are the only facts left."""
    cause = getattr(result, "cause", "exit")  # the ceremony `GitResult` double carries no `cause`
    return FreezeGitError(
        f"{what}: cause {cause}, exit {result.returncode}: {result.stderr.strip() or '(no stderr)'}",
        cause=cause,
        returncode=result.returncode,
    )


def _parse_diff_git_header(rest: str) -> tuple[Optional[str], Optional[str]]:
    """Parse the text after ``diff --git `` into ``(a_path, b_path)``, both
    with the ``a/``/``b/`` prefix and any C-quoting stripped.

    For a non-rename header the a/ and b/ halves are the SAME path (pinned
    ``--src-prefix``/``--dst-prefix``), so an unquoted line splits
    deterministically around its middle space even when the path itself
    contains spaces. A quoted line is read token-by-token instead, which
    has no such ambiguity. A rename/copy header's two sides differ and are
    NOT parsed here — `_covered_paths_from_diff` reads those from the
    dedicated ``rename from``/``rename to``/``copy from``/``copy to``
    lines instead. Returns ``(None, None)`` when the line does not fit
    either shape (a rename/copy diff --git line, unquoted)."""
    if rest.startswith('"'):
        a_tok, remainder = _read_quoted_token(rest)
        a_path = _strip_ab_prefix(_c_unquote(a_tok))
        if remainder.startswith('"'):
            b_tok, _ = _read_quoted_token(remainder)
            b_path = _strip_ab_prefix(_c_unquote(b_tok))
        else:
            b_path = _strip_ab_prefix(remainder)
        return a_path, b_path

    n = len(rest)
    mid = n // 2
    if n % 2 == 1 and rest[mid] == " ":
        a_tok, b_tok = rest[:mid], rest[mid + 1 :]
        a_path, b_path = _strip_ab_prefix(a_tok), _strip_ab_prefix(b_tok)
        if a_path == b_path:
            return a_path, b_path
    return None, None


def _covered_paths_from_diff(diff_text: str) -> set:
    """Every path this diff touches: both sides of each ``diff --git``
    header (same path, for a non-rename), plus both sides of every
    rename/copy header — so either side of a rename counts as covered."""
    covered: set = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            a_path, b_path = _parse_diff_git_header(line[len("diff --git ") :])
            if a_path is not None:
                covered.add(a_path)
            if b_path is not None:
                covered.add(b_path)
        elif line.startswith("rename from "):
            covered.add(_c_unquote(line[len("rename from ") :]))
        elif line.startswith("rename to "):
            covered.add(_c_unquote(line[len("rename to ") :]))
        elif line.startswith("copy from "):
            covered.add(_c_unquote(line[len("copy from ") :]))
        elif line.startswith("copy to "):
            covered.add(_c_unquote(line[len("copy to ") :]))
    return covered


def _entry_covered(entry: str, covered_paths: set) -> bool:
    """True iff `entry` matches a covered path by equality or as a
    directory prefix of it (matching is literal-or-directory-prefix ONLY,
    see module negative-spec)."""
    entry_norm = entry.rstrip("/")
    for cp in covered_paths:
        if cp == entry_norm or cp.startswith(entry_norm + "/"):
            return True
    return False


def _uncovered_paths(diff_text: str, paths: Optional[List[str]]) -> List[str]:
    """Every entry in `paths` that matched NO change in `diff_text`,
    computed in-process over the diff `freeze_diff` already holds (adds no
    spawn). A glob/magic-pathspec entry is excluded from the check and never
    reported (see module negative-spec). `paths` of `None`/empty returns
    `[]` — an unrestricted freeze has nothing to be narrower than."""
    if not paths:
        return []
    covered_paths = _covered_paths_from_diff(diff_text)
    return [
        p
        for p in paths
        if not _is_magic_pathspec(p) and not _entry_covered(p, covered_paths)
    ]


def _zero_commit_range_error(range_: str, repo_root: Path) -> Optional[str]:
    """Return an error message iff `range_` is diff-shaped (contains ``..``
    or ``...``) and resolves to ZERO commits via ``git rev-list --count`` in
    `repo_root`, else None (not diff-shaped, resolves to >= 1 commit, or
    `git rev-list` itself fails to run — a resolution failure is a different
    problem than "zero commits" and is left to `git diff` itself to surface
    normally, same as `review_trail_write._reject_empty_sha_range`'s sibling
    check treats an unresolvable range as its own distinct failure).

    Mirrors `review_trail_write._reject_empty_sha_range`'s discriminator
    (same `..`/`...` diff-shape test, same `git rev-list --count` check) —
    see that function's docstring for the fuller incident history this
    guards against. Not shared code: that module is heavily peer-trafficked
    and its own call sites are out of scope for this fix.
    """
    sep = "..." if "..." in range_ else (".." if ".." in range_ else None)
    if sep is None:
        return None
    result = _git(["rev-list", "--count", range_], cwd=repo_root)
    if not result.ok:
        return None
    try:
        count = int(result.stdout.strip())
    except ValueError:
        return None
    if count != 0:
        return None
    return (
        f"range {range_!r} resolves to ZERO commits — refusing to freeze a "
        "diff for a range that names no commits. This is the exact shape a "
        "caret-eating shell/shim produces from a legitimate per-commit "
        "'<sha>^..<sha>' request (e.g. a Windows .cmd forwarder collapsing "
        "it to '<sha>..<sha>'). Verify the range was constructed correctly."
    )


def freeze_diff(
    repo_root: Path,
    range_: str,
    slice_id: str,
    paths: Optional[List[str]] = None,
    *,
    worktree: bool = False,
) -> dict:
    """Core algorithm: freeze `range_`'s diff (optionally restricted to `paths`)
    plus the freeze-time HEAD sha to
    `<repo_root>/state/review-trail/diffs/<slice_id>.{diff,head.sha}`.

    A THIN CASE OF `freeze_diffs_batch` (one-element `requests` list) — see that
    function's docstring for the shared algorithm and the batch/single-path
    parity guarantee this delegation exists to hold. Both the `review.freeze_diff`
    JSON-RPC handler below and `coordinator/bin/freeze-review-diff.py`'s CLI call
    this function; neither re-derives the git-diff-and-write sequence, and this
    function itself no longer re-derives it either. `worktree=True` is the one
    exception: it does NOT delegate to `freeze_diffs_batch` (see
    `_freeze_diff_worktree`'s own docstring for why range mode's batching
    machinery does not fit a base-to-worktree freeze).

    Params:
        repo_root — the git worktree root the freeze runs against.
        range_    — caller-supplied git diff range (e.g. "abc123..def456" or
                    "origin/main...HEAD"). REQUIRED; never defaulted (see
                    module negative-spec) — an empty string is a structured
                    error, not a fallback trigger. In worktree mode this
                    parameter carries a single BASE rev instead of a range
                    (there is no second endpoint — the other side is
                    whatever is on disk right now).
        slice_id  — filename component used to name the two output files.
                    REQUIRED; rejected if it contains a path separator or
                    '..' (see `_validate_slice_id`).
        paths     — optional pathspec list restricting the diff; None/empty
                    means "no restriction" (matches the CLI's `--paths` with
                    zero values behaving identically to omitting the flag).
                    In worktree mode `paths` is REQUIRED and non-empty (see
                    `_freeze_diff_worktree`) — an unrestricted worktree
                    freeze has no bounded "declared paths" set to read
                    untracked additions from.
        worktree  — when True, freeze `range_` (read as a single base rev)
                    against the current worktree instead of a second commit
                    (§ Design D7, docs/plans/2026-09-27-emitter-dag-
                    terminal-commit-wake-digest.md). See
                    `_freeze_diff_worktree` for the full contract.

    Negative-spec: does NOT overwrite an existing frozen diff whose content
    differs. A slice id is a filename, so a generic one (`ceremony-artifacts`,
    `slice-1`) collides with whatever peer froze it first — and on a shared
    worktree that peer's file is often tracked, so an unconditional write
    destroys their frozen evidence with nothing erroring and nothing logged.
    A colliding freeze is a structured error naming both the id and the path;
    a re-freeze producing byte-identical content is idempotent and allowed.

    Also refuses, BEFORE writing either file, when `paths` carries an entry
    that matched no change in the range (see `_uncovered_paths` and the
    module negative-spec) — computed in-process from the diff already held,
    no added spawn.

    Returns:
        On success: {"diff_path": str, "head_sha_path": str, "head_sha": str,
                     "empty": bool, "uncovered_paths": [],
                     "replaced_paths": list[str], "error": None,
                     "committed": bool, "commit_sha": str | None,
                     "commit_error": str | None}
                    (`replaced_paths` names each file of THIS request whose
                    non-UTF-8 bytes the frozen diff carries as U+FFFD; `[]` if none.)
        On failure: {"diff_path": None, "head_sha_path": None, "head_sha": None,
                     "empty": None, "uncovered_paths": list[str] | None,
                     "replaced_paths": None, "error": str,
                     "committed": False, "commit_sha": None, "commit_error": None}
                    (`uncovered_paths` is the unmatched entries on a coverage
                    refusal, `None` on any other error.)

        The commit outcome: `committed` is `True` once the write lands
        durably in history OR the pair was already at HEAD (`NothingToCommit`
        — a byte-identical re-freeze), and `False` when the write succeeded
        but the commit itself was refused (`commit_error` names why). A
        commit refusal never turns a written freeze into a failed one — see
        `freeze_diffs_batch`'s own docstring for the batching and the
        re-freeze rule that keeps `head_sha` pinned to freeze-time HEAD.
        In worktree mode `head_sha` carries `"<base> worktree"` instead of a
        resolved sha (`.head.sha`'s recorded content — see § Design D7's
        freeze bullet), since there is no second commit endpoint to pin.
    """
    if worktree:
        return _freeze_diff_worktree(repo_root, range_, slice_id, paths or [])
    return freeze_diffs_batch(
        repo_root, [{"slice_id": slice_id, "range": range_, "paths": paths}]
    )[0]


_BINARY_NULL_SNIFF = b"\x00"


def _is_binary_bytes(data: bytes) -> bool:
    """Git's own default binary-content heuristic: a NUL byte anywhere in the
    blob. Close enough for a synthesized new-file hunk — the op only needs
    to pick between a text hunk and git's "Binary files differ" stanza, the
    same choice `git diff` itself makes on this content."""
    return _BINARY_NULL_SNIFF in data


def _synthesize_new_file_hunk(path: str, content: bytes) -> Tuple[str, bool]:
    """`(stanza, replaced)`: one `diff --git` stanza for a path untracked at base and present in
    the worktree, shaped to match `git diff`'s own "new file" output (mode
    pinned to 100644 — this op never reads an executable bit) so a
    synthesized hunk composes byte-for-byte with a tracked-diff prefix in
    reviewer tooling that already parses one. `replaced` is True when `content` is not
    valid UTF-8 and its bad bytes became U+FFFD."""
    header = (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..0000000\n"
    )
    if _is_binary_bytes(content):
        return header + f"Binary files /dev/null and b/{path} differ\n", False
    try:
        text = content.decode("utf-8")
        replaced = False
    except UnicodeDecodeError:
        text = content.decode("utf-8", errors="replace")
        replaced = True
    trailing_newline = text.endswith("\n")
    lines = text.split("\n")
    if trailing_newline:
        lines = lines[:-1]
    body_parts = [f"+{ln}\n" for ln in lines]
    if not trailing_newline and body_parts:
        body_parts[-1] = body_parts[-1].rstrip("\n") + "\n\\ No newline at end of file\n"
    return (
        header
        + "--- /dev/null\n"
        + f"+++ b/{path}\n"
        + f"@@ -0,0 +1,{len(lines)} @@\n"
        + "".join(body_parts)
    ), replaced


#: `execute_review.prep_slice_id_for` ends every run-keyed prep slice id with `-prep`; a split prep adds `-N`.
_PREP_SLICE_RE = re.compile(r"-prep(?:-\d+)?$")


def _is_run_keyed_prep_id(slice_id: str) -> bool:
    """True for `<run-key>-prep` and its split slices `<run-key>-prep-N`: ids unique to one run."""
    return _PREP_SLICE_RE.search(slice_id) is not None


def _shelve_prior_attempt(diff_path: Path, sha_path: Path) -> None:
    """Rename an earlier attempt's frozen pair to the first free `<id>.attemptN.*`."""
    stem = diff_path.name[: -len(".diff")]
    n = 1
    while (diff_path.parent / f"{stem}.attempt{n}.diff").exists():
        n += 1
    diff_path.rename(diff_path.parent / f"{stem}.attempt{n}.diff")
    if sha_path.exists():
        sha_path.rename(sha_path.parent / f"{stem}.attempt{n}.head.sha")


def _freeze_diff_worktree(
    repo_root: Path,
    base: str,
    slice_id: str,
    paths: List[str],
) -> dict:
    """Worktree-mode freeze: `base` -> the current worktree, restricted to
    declared `paths` (§ Design D7's freeze bullet). Does NOT delegate to
    `freeze_diffs_batch`: that function's shared algorithm resolves TWO
    commit endpoints via `git rev-parse` and diffs them via `git diff-tree
    --stdin`, neither of which can express "diff a commit against whatever
    is on disk right now" — `git diff-tree` only ever compares trees, and
    the working tree is not one. Range mode's own spawn shape does not fit
    here either.

    Tracked changes come from ONE `git diff <base> -- <paths>` spawn — the
    same single-spawn budget range mode holds. A declared path this diff
    does not cover AND that is not present in `parse_index_stat`'s reading
    of `.git/index` (an in-process file read, no spawn — see module
    negative-spec's worktree-mode bullet for the "tracked at base" caveat)
    AND that exists on disk is untracked-and-new: it is synthesized as a
    "new file" hunk via `_synthesize_new_file_hunk`, appended to the tracked
    diff text, and never staged — `.git/index` is READ here (via
    `parse_index_stat`) and never written by this function.

    A path that is neither covered by the tracked diff nor synthesizable
    (absent everywhere, or tracked-and-unmodified) is reported in
    `uncovered_paths` and never refused: the declared set is the footprint
    CEILING of a run, and a row that left a declared file untouched is normal.
    Refusing here pushed a prep agent to narrow `--paths` to an undeclared
    file and report zero product files for a run that had edited 23.

    UNLIKE range mode (post-P157-C1), this function does NOT commit its
    writes: worktree mode exists for a review read that must not land a
    mid-run commit (§ Design D7 — "without a mid-run commit"), so
    `committed`/`commit_sha`/`commit_error` are always `False`/`None`/`None`
    and `.git/index` stays byte-identical end to end (AC7). Same collision
    (a differently-shaped existing freeze under this `slice_id`) contract as
    `freeze_diffs_batch`'s per-request tail; a byte-identical re-freeze is
    idempotent (the write is skip-equivalent, the on-disk pair is
    unchanged) — not re-derived from `freeze_diffs_batch` because worktree
    mode never batches and has no commit leg to share.
    """
    slice_err = _validate_slice_id(slice_id)
    if slice_err is not None:
        return _error(slice_err)
    if not base:
        return _error(
            "worktree mode requires a single base rev in 'range_' — never "
            "defaulted, same posture as range mode's own 'range' param."
        )
    if not paths:
        return _error(
            "worktree mode requires a non-empty 'paths' list — an "
            "unrestricted worktree freeze has no bounded set to read "
            "untracked additions from."
        )

    # `git diff` has no --pathspec-from-file (add/commit/reset/restore/rm/checkout/stash only), so the argv
    # stays bounded by batching: each spawn carries at most _ARGV_CHAR_BUDGET chars of pathspecs.
    diff_prefix = ["--no-optional-locks", "diff", "--src-prefix=a/", "--dst-prefix=b/", base, "--"]
    diff_parts: List[str] = []
    replaced: List[str] = []
    for chunk in _pathspec_chunks([_git_pathspec(p) for p in paths]):
        dr = _git([*diff_prefix, *chunk], cwd=repo_root)
        if not dr.ok:
            raise _git_error(
                f"git diff failed while freezing worktree base {base!r} over {len(paths)} path(s)", dr
            )
        if "\ufffd" in dr.stdout:
            replaced.extend(n for n in _replaced_paths(dr.stdout_bytes) if n not in replaced)
        diff_parts.append(dr.stdout)
    # Per-file diff sections are independent, so chunk outputs concatenate into one valid diff.
    diff_text = "".join(diff_parts)

    tracked_covered = _covered_paths_from_diff(diff_text)
    index_stat = _index_stat_snapshot(repo_root)

    synthesized: List[str] = []
    for p in paths:
        if _is_magic_pathspec(p):
            continue
        if _entry_covered(p, tracked_covered):
            continue
        if p in index_stat:
            continue  # tracked at base (by proxy) and unmodified -- nothing to freeze
        data = _read_worktree_path_bytes(repo_root, p)
        if data is None:
            continue  # absent everywhere -- _uncovered_paths reports it below
        hunk, hunk_replaced = _synthesize_new_file_hunk(p, data)
        synthesized.append(hunk)
        if hunk_replaced and _printable_path(p) not in replaced:
            replaced.append(_printable_path(p))

    if synthesized:
        diff_text = diff_text + "".join(synthesized)

    uncovered = _uncovered_paths(diff_text, paths)

    diffs_dir = repo_root / "state" / "review-trail" / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    diff_path = diffs_dir / f"{slice_id}.diff"
    sha_path = diffs_dir / f"{slice_id}.head.sha"
    sha_content = f"{base} worktree"

    diff_unchanged = diff_path.exists() and diff_path.read_bytes().decode("utf-8") == diff_text
    if diff_path.exists() and not diff_unchanged:
        if not _is_run_keyed_prep_id(slice_id):
            return _error(
                f"slice_id '{slice_id}' already names a frozen diff at {diff_path} with "
                "different content — a slice id is a filename, and a generic one collides "
                "with whatever peer froze it first. Re-freeze under a slice id that names "
                "this range."
            )
        # A prep id carries its run's unique key, so the occupant is this run's own earlier
        # attempt over a worktree that has since moved (a re-fire). Keep it as evidence.
        _shelve_prior_attempt(diff_path, sha_path)

    # No commit leg here (unlike range mode's post-P157-C1 behaviour):
    # worktree mode exists specifically for a review read that must NOT
    # land a mid-run commit (§ Design D7 — "without a mid-run commit"), so
    # `.git/index` is read (parse_index_stat, above) but never written by
    # this function at all — the two output files are plain untracked
    # writes, matching AC7's "leaves .git/index byte-identical".
    diff_path.write_text(diff_text, encoding="utf-8", newline="\n")
    declare_write(diff_path)
    sha_path.write_text(sha_content + "\n", encoding="utf-8", newline="\n")
    declare_write(sha_path)
    register_diff_targets(repo_root, diff_text)

    return {
        "diff_path": str(diff_path),
        "head_sha_path": str(sha_path),
        "head_sha": sha_content,
        "empty": not diff_text.strip(),
        "uncovered_paths": uncovered,
        "replaced_paths": replaced,
        "error": None,
        "committed": False,
        "commit_sha": None,
        "commit_error": None,
    }


_TARGET_BATCH: ContextVar[Optional[Tuple[Path, List[List[str]]]]] = ContextVar(
    "review_freeze_diff_target_batch", default=None
)


def register_diff_targets(repo_root: Path, diff_text: str) -> None:
    """Register every file the frozen diff touches as the calling session's
    review targets, so a confined reviewer may Edit exactly the reviewed files
    (declared directory/glob pathspecs and widened test files included) and no
    others. No session id or an unregistrable path registers nothing. Inside
    `diff_targets_batch` for the same root the registration is queued and
    written once, in call order, when the scope exits."""
    held = _TARGET_BATCH.get()
    if held is not None and held[0] == repo_root:
        held[1].append(sorted(_covered_paths_from_diff(diff_text) - {"/dev/null"}))
        return
    session_id = resolve_session_id()
    if not session_id:
        return
    try:
        targets_add(repo_root, session_id, sorted(_covered_paths_from_diff(diff_text) - {"/dev/null"}))
    except (LedgerError, OSError):
        pass


@contextmanager
def diff_targets_batch(repo_root: Path):
    """Queue every `register_diff_targets(repo_root, ...)` made in the body and write them in one
    `targets_add` on exit (also on an exception): one targets-file rewrite per call, not per slice.
    A nested scope joins the outer one."""
    if _TARGET_BATCH.get() is not None:
        yield
        return
    queued: List[List[str]] = []
    token = _TARGET_BATCH.set((repo_root, queued))
    try:
        yield
    finally:
        _TARGET_BATCH.reset(token)
        merged = [p for paths in queued for p in paths]
        session_id = resolve_session_id() if merged else ""
        if session_id:
            try:
                targets_add(repo_root, session_id, merged)
            except (LedgerError, OSError):
                for paths in queued:  # one unregistrable path costs only its own slice, as unbatched
                    try:
                        targets_add(repo_root, session_id, paths)
                    except (LedgerError, OSError):
                        pass


def _read_worktree_path_bytes(repo_root: Path, path: str) -> Optional[bytes]:
    """Bytes of `<repo_root>/<path>` if it is a regular file, else None
    (absent, a directory, or otherwise unreadable as a plain file)."""
    from coordinator_core.git import call_io_scope

    p = repo_root / path
    try:
        # One read per file per call scope: review.prep's content hash re-reads these paths. A directory raises, as not-a-file.
        return call_io_scope.read_bytes(p)
    except (IsADirectoryError, PermissionError):
        return None


def _range_shape(range_: str) -> Optional[int]:
    """Number of `git rev-parse` output lines a range of this shape produces:
    3 for a three-dot symmetric range (`A...B` -> `B`, `A`, `^mergebase`), 2 for
    a two-dot range (`A..B` -> `B`, `^A`), `None` when `range_` carries neither
    separator — a bare single ref, which `freeze_diffs_batch` does not support
    (see that function's docstring). Checked by substring, not regex: `..`/`...`
    inside a ref name is not a real-world shape this module's callers produce
    (matches `_zero_commit_range_error`'s own `sep` detection)."""
    if "..." in range_:
        return 3
    if ".." in range_:
        return 2
    return None


def freeze_diffs_batch(
    repo_root: Path,
    requests: List[dict],
) -> List[dict]:
    """Freeze many `(slice_id, range[, paths])` requests to the same
    `state/review-trail/diffs/<slice_id>.{diff,head.sha}` shape `freeze_diff`
    writes, in a bounded number of git spawns — ONE `git rev-parse` (resolving
    every request's diff endpoints AND the batch's shared freeze-time HEAD in
    one call) plus, only when at least one request survives structural
    validation, ONE `git diff-tree --stdin -p` (producing every surviving
    request's diff in one call) — regardless of how many requests are given.
    `freeze_diff` is a thin one-element case of this function (see its own
    docstring); the two cannot drift because there is only one algorithm.

    Each request is a dict: `{"slice_id": str REQUIRED, "range": str REQUIRED,
    "paths": Optional[List[str]]}`. Returns a list of result dicts, one per
    request, SAME ORDER, SAME SHAPE as `freeze_diff`'s return value (a
    structured `_error(...)` dict on that request's own failure — never an
    exception for a per-request precondition, matching `freeze_diff`'s own

    After the per-request write loop, every file pair WRITTEN in this call
    (i.e. every request whose result is not an `_error(...)`) is committed
    in exactly ONE `commit_paths` call, fail-soft: a commit refusal reports
    `committed: False`/`commit_error: str(exc)` on every successful result
    without raising, since the files are already on disk and the freeze
    itself succeeded (see the plan's Result contract). `commit_paths` is
    not called at all when every request in the batch failed. See
    `freeze_diff`'s own docstring for the full contract shape, and the
    module-level re-freeze rule for why a byte-identical, already-tracked
    pair skips the `.head.sha` rewrite before reaching this commit step.
    fail-soft-per-call contract).

    Every request must share the SAME `paths` restriction (or all omit it) —
    `git diff-tree --stdin` applies one pathspec to the whole stdin batch, not
    per line; a batch mixing different `paths` values across requests raises
    `ValueError` (a caller-composition bug, not a per-request data problem,
    so it is not folded into any one request's `_error(...)` result).

    Range shape: EITHER a two-dot (`A..B`) OR three-dot (`A...B`) range (see
    `_range_shape`) — the two shapes this module's own negative-spec names as
    examples, and the only shapes any existing caller/test passes. A bare
    single ref with neither separator is NOT batchable: unlike a commit-vs-
    commit freeze, `git diff <ref>` diffs that ref against the *working tree*,
    a different operation `git diff-tree` cannot express — that request's
    result is a structured `_error(...)`, not a raised exception, since it is
    a per-request data shape rather than a caller-composition bug.

    Diff endpoints: for a two-dot range, `git rev-parse "A..B"` prints `B`
    (unprefixed, the diff's "new" side) then `^A` (prefixed, the "old" side)
    — the pair fed to `diff-tree` is `(A, B)`. For a three-dot range,
    `git rev-parse "A...B"` prints `B`, then `A`, then `^mergebase(A,B)` — the
    pair fed to `diff-tree` is `(mergebase, B)`, matching `git diff A...B`'s
    own documented translation to `git diff $(git merge-base A B) B`. Measured
    live against this repo's own history (both shapes) before landing this
    function — see the op's own tests for the fixture proving byte-identical
    output against the single-range path.

    Zero-commit refusal (mirrors `_zero_commit_range_error`, single-spawn
    simplification): a request refuses iff its two RESOLVED diff endpoints
    are the identical commit — the exact shape the caret-eating incident this
    check guards against produces (see this module's own negative-spec),
    decided from the same `rev-parse` call with no extra spawn. This is a
    NARROWER refusal than the single-path original's `git rev-list --count`-
    based check, which also refuses a two-dot range whose head is a strict
    ancestor of its base even when the two endpoints are NOT identical — that
    narrower case now freezes an (empty) diff here instead of refusing it.
    Every existing caller/test range is either non-empty or the identical-
    endpoint case, so this narrowing is not observed today; documented rather
    than silently accepted, per this module's fail-loud-never-silent posture.
    """
    if not requests:
        return []

    normalized: List[dict] = [
        {
            "slice_id": req.get("slice_id") or "",
            "range": req.get("range") or "",
            "paths": req.get("paths") or None,
        }
        for req in requests
    ]

    paths_values = {
        tuple(req["paths"]) if req["paths"] else None for req in normalized
    }
    if len(paths_values) > 1:
        raise ValueError(
            "freeze_diffs_batch: requests carry different 'paths' pathspecs — "
            "git diff-tree --stdin applies one pathspec to the whole batch, "
            "never per request; split into separate batch calls per distinct "
            "pathspec instead"
        )
    shared_paths = next(iter(paths_values)) if paths_values else None
    shared_paths_list = list(shared_paths) if shared_paths else None

    results: List[Optional[dict]] = [None] * len(normalized)
    shapes: Dict[int, int] = {}
    for i, req in enumerate(normalized):
        if not req["range"]:
            results[i] = _error(
                "range is required and is never defaulted — the caller owns range "
                "resolution (e.g. a session-id-scoped range); pass it explicitly."
            )
            continue
        slice_err = _validate_slice_id(req["slice_id"])
        if slice_err is not None:
            results[i] = _error(slice_err)
            continue
        shape = _range_shape(req["range"])
        if shape is None:
            results[i] = _error(
                f"range {req['range']!r} carries neither '..' nor '...' — a bare "
                "single ref is not batchable (it diffs against the working tree, "
                "not another commit, which git diff-tree cannot express)"
            )
            continue
        shapes[i] = shape

    pending_idx = [i for i in range(len(normalized)) if results[i] is None]
    if not pending_idx:
        return results  # type: ignore[return-value]

    rev_parse_args = [normalized[i]["range"] for i in pending_idx] + ["HEAD"]
    rp = _git(["rev-parse", *rev_parse_args], cwd=repo_root)
    if not rp.ok:
        raise _git_error("git rev-parse failed while resolving freeze batch endpoints", rp)
    lines = [ln.strip() for ln in rp.stdout.splitlines() if ln.strip()]

    cursor = 0
    endpoints: Dict[int, Tuple[str, str]] = {}
    for i in pending_idx:
        shape = shapes[i]
        chunk = lines[cursor : cursor + shape]
        cursor += shape
        if len(chunk) != shape:
            raise ValueError(
                "git rev-parse produced fewer lines than expected while resolving "
                "the freeze batch — endpoint resolution and HEAD sha are out of sync"
            )
        if shape == 2:
            b_sha, a_sha = chunk[0], chunk[1].lstrip("^")
        else:
            b_sha, a_sha = chunk[0], chunk[2].lstrip("^")
        endpoints[i] = (a_sha, b_sha)
    if cursor >= len(lines):
        raise ValueError(
            "git rev-parse produced no HEAD line for the freeze batch — endpoint "
            "resolution and HEAD sha are out of sync"
        )
    head_sha = lines[cursor]

    zero_commit_idx = {i for i, (a_sha, b_sha) in endpoints.items() if a_sha == b_sha}
    diff_pending_idx = [i for i in pending_idx if i not in zero_commit_idx]

    per_pair_diff: Dict[int, str] = {}
    per_pair_replaced: Dict[int, List[str]] = {}
    if diff_pending_idx:
        # `diff-tree --stdin` reads each line as `<commit> <parent>` and diffs
        # parent -> commit, so the NEW end (B) goes first: `A B` would print
        # `git diff B A`, the whole range inverted.
        stdin_payload = "".join(f"{endpoints[i][1]} {endpoints[i][0]}\n" for i in diff_pending_idx)
        diff_argv = ["diff-tree", "--stdin", "-p"]
        if shared_paths_list:
            diff_argv += ["--", *(_git_pathspec(p) for p in shared_paths_list)]
        dt = _git(diff_argv, cwd=repo_root, input_data=stdin_payload)
        if not dt.ok:
            raise _git_error("git diff-tree --stdin failed for the freeze batch", dt)
        pair_shas = [endpoints[i][1] for i in diff_pending_idx]
        diff_texts = _split_diff_tree_stdin_output(dt.stdout, pair_shas)
        per_pair_diff = dict(zip(diff_pending_idx, diff_texts))
        if "\ufffd" in dt.stdout:
            raw_pairs = _split_diff_tree_stdin_output(dt.stdout_bytes, pair_shas)
            per_pair_replaced = {i: _replaced_paths(raw) for i, raw in zip(diff_pending_idx, raw_pairs)}

    diffs_dir = repo_root / "state" / "review-trail" / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)

    written_pairs: Dict[int, Tuple[Path, Path]] = {}

    # Lazy index read, paid only when some request hits the byte-identical
    # branch below; `_index_stat_snapshot` memoises it across calls.
    def _lazy_index_stat() -> Dict[str, object]:
        return _index_stat_snapshot(repo_root)

    for i in pending_idx:
        slice_id = normalized[i]["slice_id"]
        range_ = normalized[i]["range"]
        if i in zero_commit_idx:
            results[i] = _error(
                f"range {range_!r} resolves to ZERO commits — refusing to freeze a "
                "diff for a range that names no commits. This is the exact shape a "
                "caret-eating shell/shim produces from a legitimate per-commit "
                "'<sha>^..<sha>' request (e.g. a Windows .cmd forwarder collapsing "
                "it to '<sha>..<sha>'). Verify the range was constructed correctly."
            )
            continue

        diff_text = per_pair_diff[i]
        uncovered = _uncovered_paths(diff_text, normalized[i]["paths"])
        if uncovered:
            results[i] = _error(
                _uncovered_refusal(repo_root, slice_id, uncovered),
                uncovered_paths=uncovered,
            )
            continue
        diff_path = diffs_dir / f"{slice_id}.diff"
        sha_path = diffs_dir / f"{slice_id}.head.sha"

        diff_unchanged = diff_path.exists() and diff_path.read_bytes().decode("utf-8") == diff_text
        if diff_path.exists() and not diff_unchanged:
            if not _is_run_keyed_prep_id(slice_id):
                results[i] = _error(
                    f"slice_id '{slice_id}' already names a frozen diff at {diff_path} with "
                    "different content — a slice id is a filename, and a generic one collides "
                    "with whatever peer froze it first. Re-freeze under a slice id that names "
                    "this range."
                )
                continue
            _shelve_prior_attempt(diff_path, sha_path)

        # Re-freeze rule: a byte-identical, already-committed pair must not
        # have its .head.sha rewritten to this call's HEAD -- once the batch
        # commits, a later re-freeze's HEAD resolves to the freeze's OWN
        # commit, and an unconditional rewrite would re-point head.sha at it
        # and fire a spurious new commit. Both files must be tracked for this
        # to apply: a byte-identical pair written but never committed
        # (untracked) still rewrites and heals as an orphan (see module docstring).
        result_head_sha = head_sha
        skip_sha_rewrite = False
        if diff_unchanged:
            index_stat = _lazy_index_stat()
            diff_key = diff_path.relative_to(repo_root).as_posix()
            sha_key = sha_path.relative_to(repo_root).as_posix()
            if diff_key in index_stat and sha_key in index_stat:
                skip_sha_rewrite = True
                result_head_sha = sha_path.read_text(encoding="utf-8").strip()

        diff_path.write_text(diff_text, encoding="utf-8", newline="\n")
        declare_write(diff_path)
        if not skip_sha_rewrite:
            sha_path.write_text(head_sha + "\n", encoding="utf-8", newline="\n")
            declare_write(sha_path)

        written_pairs[i] = (diff_path, sha_path)
        results[i] = {
            "diff_path": str(diff_path),
            "head_sha_path": str(sha_path),
            "head_sha": result_head_sha,
            "empty": not diff_text.strip(),
            "uncovered_paths": [],
            "replaced_paths": per_pair_replaced.get(i, []),
            "error": None,
            "committed": False,
            "commit_sha": None,
            "commit_error": None,
        }

    if written_pairs:
        commit_paths_list: List[str] = []
        for diff_path, sha_path in written_pairs.values():
            commit_paths_list.append(diff_path.relative_to(repo_root).as_posix())
            commit_paths_list.append(sha_path.relative_to(repo_root).as_posix())
        slice_ids = [normalized[i]["slice_id"] for i in written_pairs]
        message = apply_missing_trailers(
            f"review.freeze_diff: freeze {', '.join(slice_ids)}\n", repo_root, commit_paths_list,
        )
        committed = False
        commit_sha: Optional[str] = None
        commit_error: Optional[str] = None
        try:
            outcome = commit_paths(
                repo_root,
                commit_paths_list,
                message,
                blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=repo_root),
            )
            committed = True
            commit_sha = outcome.sha
        except IndexStaleAfterCommit as exc:
            # THE COMMIT LANDED; only the index is stale (see memo_send.py's
            # sender-commit template, which this mirrors). This clause MUST
            # precede the `IndexWriteError` clause below, since it is that
            # class's own subclass and reaching the wrong clause would report
            # a landed commit as uncommitted.
            landed = getattr(exc, "outcome", None)
            committed = True
            commit_sha = getattr(landed, "sha", None)
        except NothingToCommit:
            # The pair was already committed and at HEAD -- a byte-identical
            # re-freeze whose files are tracked. This is `CommitRefused`'s own
            # subclass and MUST be caught here, before the general
            # `CommitRefused` tuple below, or it would be reported as a
            # refusal instead of the already-committed success it is.
            committed = True
            commit_sha = None
        except (CommitRefused, FilterUnsupported, IndexWriteError) as exc:
            committed = False
            commit_sha = None
            commit_error = str(exc)

        for i in written_pairs:
            results[i]["committed"] = committed
            results[i]["commit_sha"] = commit_sha
            results[i]["commit_error"] = commit_error

    return results  # type: ignore[return-value]


_RAW_LINE = re.compile(rb"[^\n]*\n|[^\n]+")


def _split_diff_tree_stdin_output(stdout, header_shas: List[str]) -> list:
    """Split `git diff-tree --stdin -p`'s combined output back into one diff
    per pair, returned in the same order as `header_shas` (the order the pairs
    were fed on stdin). `--stdin` fed two explicit tree-ish per line prints a
    PAIR HEADER line — the FIRST tree-ish on that stdin line (the new end, B),
    alone on its own line — immediately before that pair's diff, with no blank-line
    separator between one pair's last diff line and the next pair's header
    (measured live against this repo's own history before landing this
    function). The header line itself is stripped — `git diff <range>` never
    prints one, and this function's whole purpose is byte-identical parity
    with that output.

    Matches on the KNOWN `header_shas` value for each pair, in order, rather than
    "any bare 40-hex-char line" — a diff body line is vanishingly unlikely to
    collide with a caller-supplied sha, but matching the caller's own known
    values is exact where a generic hex-line pattern would only be probable.
    """
    raw = isinstance(stdout, bytes)
    # Raw git bytes split on `\n` only, so a stray CR or a non-UTF-8 byte never moves a boundary.
    lines = _RAW_LINE.findall(stdout) if raw else stdout.splitlines(keepends=True)
    nl, empty = (b"\n", b"") if raw else ("\n", "")
    shas = [s.encode("ascii") for s in header_shas] if raw else header_shas
    segments: list = [[] for _ in header_shas]
    current = -1
    for line in lines:
        if current + 1 < len(shas) and line.rstrip(nl) == shas[current + 1]:
            current += 1
            continue
        if current >= 0:
            segments[current].append(line)
    return [empty.join(chunk) for chunk in segments]


@register_op("review.freeze_diff")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "review.freeze_diff" handler — read-mostly, sync.

    Sync (not async): the only I/O is subprocess.run (via `run_git`)
    plus two plain file writes; ipc.py offloads sync handlers via
    `asyncio.to_thread`.

    Params:
        range    (str, REQUIRED) — see `freeze_diff`'s `range_` — never
                                    defaulted; an absent/empty value is a
                                    structured error, not a silent fallback.
                                    In worktree mode this carries the single
                                    base rev.
        slice_id (str, required) — see `freeze_diff`.
        paths    (list[str], optional) — see `freeze_diff`. REQUIRED and
                                    non-empty when `worktree` is true.
        worktree (bool, optional) — see `freeze_diff`'s `worktree` param;
                                    defaults to False (range mode, unchanged).

    Returns: see `freeze_diff`'s Returns section.

    Keying scope: show_top — `git diff`/`rev-parse` read the CALLER's checked
    out worktree tip, which differs per linked worktree (same reasoning as
    the sibling `review.snapshot_diff_and_head` op).
    """
    if repo_root is None:
        return _error(
            "review.freeze_diff requires a show_top-keyed dispatch; "
            "repo_root (worktree top-level) was not supplied"
        )

    range_raw = params.get("range")
    range_ = range_raw if isinstance(range_raw, str) else ""

    slice_id_raw = params.get("slice_id")
    slice_id = slice_id_raw if isinstance(slice_id_raw, str) else ""

    paths_raw = params.get("paths")
    if paths_raw is not None and not isinstance(paths_raw, list):
        return _error("params.paths must be a list of strings when provided")
    paths = paths_raw or None

    worktree = bool(params.get("worktree"))

    return freeze_diff(repo_root, range_, slice_id, paths, worktree=worktree)
