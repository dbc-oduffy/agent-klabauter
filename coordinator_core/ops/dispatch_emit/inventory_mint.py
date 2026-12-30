"""
coordinator_core.ops.dispatch_emit.inventory_mint — mise-inventory record
-> plan-tasks spine.

Purpose: the `--inventory` mint leg coordinator-claude#47 names. A PURE
module deriving a schema-valid `` ```yaml plan-tasks `` spine (the same
fenced-block shape `spine_read.read_spine` consumes, DEFAULT_HEADING
"Tasks" / DEFAULT_INFO_STRING "yaml plan-tasks" —
`coordinator_core.frontmatter.body_blocks.locate_fenced_block`) from a
mise-inventory record's `## Chunk table`, and returning the spine's full
markdown TEXT plus the `<run-id>.spine.md` path it belongs beside — the
exact shape `state/mise-inventory/*.spine.md` prior art already
hand-authors (e.g. `state/mise-inventory/20260911T111541-8087eee2.spine.md`).

This module touches no disk of its own — `dispatch_emit.op` is the ONE
place in the dispatch-emit pipeline that writes (its own module docstring,
§ "this module composes their output ... and is the ONE place in this
pipeline that touches disk for a write"). "The mint leg writes spine
`body` text only" (S1-C4 row body): this module's own output is a plan-
tasks row's `body` field prose and the row dict around it: it does not
compose agent prompts -- `emit.py` still leads every emitted prompt with
`_BRIEF_PRECEDENCE_CLAUSE` because `emit_script` composes the prompt from
whatever spine (hand-authored or minted) `op.py` hands it, unchanged by
this module's existence.

Column mapping, applied per live Chunk-table row:
    id            -> row `id` (backtick-stripped).
    footprint     -> row `writes` / `writes_under` (comma-split, each cell
                     backtick-quoted), UNIONED with the source plan chunk's
                     own `writes` / `writes_under` for a plan-sourced
                     single-chunk row (`_plan_chunk_repairs`); a cell entry
                     beyond the chunk's declaration is kept. A malformed footprint cell -- one whose entries are
                     not cleanly backtick-quoted -- raises
                     `FootprintUnreadableError` naming the row and the raw
                     cell rather than silently emitting a broken `writes`
                     list).
    deps          -> row `depends_on`, one `{chunk, gate_kind:
                     "output-consumption-runtime"}` edge per comma-split
                     id (minus any edge whose target row is
                     closed-satisfied -- see `_resolve_dep_kinds`). A plain
                     id fans out onto EVERY minted chunk of that row (and
                     warns when one of them is blocked on another plan,
                     `depends_on_plan`); `<row>.<chunk>` targets exactly the
                     one minted id `<row>.<chunk>` of an earlier,
                     plan-expanded row, and refuses
                     (`DottedDependencyError`) an unknown chunk, a row that
                     did not expand, or a row not earlier in the table. PLUS
                     one edge per live `depends_on` target of the source
                     plan chunk the cell omits (a target absent from the
                     inventory and not `coded` in the plan refuses with
                     `PlanDependencyUnaccountedError`), PLUS
                     one such edge, added on top, to every earlier LIVE
                     row (table order) whose `writes` set intersects this
                     row's `writes` set and that isn't already named by
                     `deps` -- every write-overlap edge is kept, never
                     dropped: `pathspec`/`wave_map.py`'s own collision-
                     based sequencing is a separate mechanism from the
                     `depends_on` edges this spine carries, and a reader
                     of `depends_on` alone must see the edge too.
    summary       -> row `title` verbatim, and the body's second line.
    spec path     -> the body's `Spec: <path> (<id>)` first line.
    verification  -> the body's `Verification (this row is DONE only when
                     this holds): <text>` line.
    complexity    -> the body's `Complexity: <text>` line.
    fire context  -> optional; a non-empty cell appends one trailing
                     `Fire context: <text>` line to the body of the plain
                     row and of EVERY chunk a plan-sourced row expands into
                     (`Spec:` stays first). Carries run-time facts (e.g. a
                     box-slot grant ref) into the brief without touching the
                     plan file, so `mise_prepped_sha` is unaffected by
                     construction.
    disposition   -> LIVE/CLOSED classification (see `_is_live_disposition`)
                     -- only LIVE rows reach the minted spine at all; a
                     CLOSED row (`pending ...`, `routed out ...`, `dropped
                     ...`) is not yet, or no longer, dispatchable and is
                     silently excluded, matching `spine_read.read_spine`'s
                     own exclusion of non-dispatchable rows one layer up.
    change_kind   -> inferred from `writes`: every entry ending `.md`
                     yields `doc-edit` (matches the hand-authored prior
                     art -- e.g. `docs/research/*.md`-only rows), anything
                     else (including an empty `writes`, which never
                     reaches this point live -- see below) yields
                     `code-edit`, the wider default the plan-tasks
                     `change_kind` enum documents as the catch-all surface
                     token.
    (none)        -> `surface`, `writes[0]` when `writes` is non-empty
                     (schema requires `surface`; a LIVE row with an empty
                     `writes` -- footprint cell `—` -- is refused via
                     `FootprintUnreadableError` rather than left surfaceless,
                     since an EM-run/no-write row belongs in the inventory
                     record's own prose, not the emitted script -- see
                     `state/mise-inventory/20260918T140906-29c9094a.md`'s
                     `commit-C12` row, whose disposition text says exactly
                     this: "not in the emitted script, EM-executed at tail").

`deliverable_id` (row: "inherited from the Source baton, never minted"):
    the spine's OWN frontmatter, never a per-row field (plan-tasks.schema.json
    carries no row-level `deliverable_id` -- confirmed against its
    `properties` set). Read via the frontmatter's `source_baton` field (a
    path, resolved against the inventory record's own directory) naming
    the baton/handoff record this inventory run was claimed against; that
    baton's own `deliverable_id` frontmatter field is copied VERBATIM.
    `coordinator_core.ops.read_frontmatter_field.read_frontmatter_field`
    is reused for both reads -- no fresh frontmatter parser here. Absent
    `source_baton`, or an unreadable/deliverable_id-less baton, the spine
    simply carries NO `deliverable_id` key -- this module never calls
    `mint_deliverable_id.mint` or otherwise fabricates one; a phantom join
    key is worse than an absent one (same rationale `op.py ::
    _receipt_session_id` already documents for session identity).

Negative-spec:
  - Does NOT enumerate the tree, glob, or shell out -- the ONE file this
    module reads is the caller-supplied `inventory_path`, plus (at most)
    one more: the `source_baton` path its own frontmatter names.
  - Does NOT write `<run-id>.spine.md` to disk -- returns `(text, path)`;
    `op.py` performs the guarded write.
  - Does NOT re-validate the minted spine against `schema_validate.py` --
    the row shape this module builds is schema-valid by construction
    (every required field populated, `change_kind`/`gate_kind` drawn from
    closed enums), and `dispatch.emit`'s existing `run_checks` pass over
    the composed script is the fleet's one verification surface for a
    spine, minted or hand-authored alike.
  - Does NOT infer a `depends_on` edge beyond the Chunk table's `deps`
    column, the write-overlap edge, and the source plan chunk's own
    declared `depends_on` documented in the `deps` column mapping above
    -- no transitive closure, no same-spec-path grouping. A repaired edge
    is the source plan's own declaration, not an inference (the same
    argument that carries `execution_mode` and `deferred_until`).

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § S1-C4
(coordinator-claude#47).
"""

from __future__ import annotations

import json
import re
import warnings
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

import yaml

from coordinator_core.frontmatter.body_blocks import LocateStatus
from coordinator_core.ops.plan_tasks_render import load_rows
from coordinator_core.ops.spine_dump import assert_spine_parses, dump_spine_rows
from coordinator_core.session.output_tree_layout import is_month_dir
from coordinator_core.ops.read_frontmatter_field import read_frontmatter_field
from coordinator_core.ops.dispatch_emit.done_unlanded import DONE_LAND as _DONE_LAND
from coordinator_core.ops.dispatch_emit.done_unlanded import DONE_NOOP as _DONE_NOOP
from coordinator_core.ops.dispatch_emit.inventory_accounting import IN_ANOTHER_PART
from coordinator_core.ops.dispatch_emit.run_id_occupancy import family_spent_reason, next_tranche_number
from coordinator_core.ops.dispatch_emit.wave_map import transitive_dependents
from coordinator_core.ops.dispatch_emit.spine_read import (
    EM_OWNED_REASONS,
    FOREIGN_LANDED_REASON,
    NON_DISPATCHABLE_DISPOSITIONS,
    SpineReadError,
    _foreign_landed_in_plan,
    _has_uncleared_execution_gate,
    _repo_root_of,
    in_run_edge_key,
    load_rows_memo,
    read_spine,
    with_canonical_disposition,
)

#: Repo root the `os.path.isdir` rung in `_refuse_if_directory_shaped`
#: resolves a footprint entry against -- never the process cwd (issue
#: coordinator-klabauter#47 misfiled receipts this way). Same convention,
#: same directory depth, as `pathspec.py :: _REPO_ROOT`.
_REPO_ROOT = Path(__file__).resolve().parents[3]

_CHUNK_TABLE_HEADING_RE = re.compile(r"^## Chunk table\s*$", re.MULTILINE)
_NEXT_HEADING_RE = re.compile(r"^## \S", re.MULTILINE)
_BACKTICK_RE = re.compile(r"`([^`]+)`")
#: An unescaped `|` -- a pipe preceded by a backslash never splits a Chunk
#: table row (issue coordinator-klabauter#25 class 1). Applied to the row's
#: already-outer-pipe-trimmed text; each resulting cell has `\|` unescaped
#: back to a literal `|` before it reaches any downstream parsing.
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
#: The mise-en-place skill's own Phase 1 vocabulary for a LIVE row is
#: `pending`, `queued`, `in_progress` (issue coordinator-klabauter#45 class
#: A) -- this list must track that vocabulary, not the other way round, or
#: a scout writing the skill's documented word gets every row silently
#: classified CLOSED.
_LIVE_DISPOSITION_PREFIXES = ("in_progress", "queued", "pending")
#: A closed disposition starting with either of these texts BLOCKS every
#: row that depends on it -- see `mint_rows`'s dep-resolution docstring
#: (issue coordinator-klabauter#25 class 5). Both spellings are accepted
#: because the skill's own vocabulary is hyphenated (`routed-out`) while
#: the un-hyphenated `routed out` is what a scout naturally writes (issue
#: coordinator-klabauter#45 class A) -- a hyphenation drift here silently
#: flips a blocking edge into a SATISFIED one, which is the dangerous
#: direction #25 class 5 exists to prevent. Every OTHER closed disposition
#: (`already-fixed`, `landed`, `dropped ...`) means the dependency is
#: SATISFIED: the edge is simply dropped, never treated as blocking --
#: conflating the two was the exact trap the issue names ("routing out a
#: chunk whose only deps were already-fixed").
_BLOCKING_CLOSED_DISPOSITION_PREFIXES = ("routed-out", "routed out")
#: Trap: mise-en-place tells a scout to write `routed-out: <reason>` for ANY
#: deferral, so an in-set ordering deferral arrives spelled like a premise
#: withdrawal. A `next tranche` stamp is a deferral the engine now orders
#: itself (`depends_on_plan` sequencing), so it reads LIVE; every other
#: `routed-out` reason keeps blocking. Matched before the blocking prefixes.
_TRANCHE_DEFERRAL_PREFIXES = ("routed-out: next tranche", "routed out: next tranche")
#: The closed-but-satisfied vocabulary this module recognizes by name (see
#: module docstring's disposition column and `_resolve_dep_kinds`'s own
#: docstring for the free-text examples this set is drawn from). A
#: disposition matching none of LIVE, blocking, or this set is refused by
#: name at mint time (issue coordinator-klabauter#45 class A) rather than
#: silently falling through to CLOSED-SATISFIED -- the fallthrough is what
#: let a typo'd LIVE word (`in-progress`, `In Progress`) vanish a row with
#: no error.
_KNOWN_CLOSED_SATISFIED_DISPOSITION_PREFIXES = ("already-fixed", "landed", "dropped")
#: Glob metacharacters `scoped-git-commit`'s preflight refuses in a
#: pathspec (issue coordinator-klabauter#25 class 3) -- refused HERE, at
#: mint time, rather than left to fail after the emitted script's work is
#: already done.
_GLOB_CHARS = ("*", "?", "[")

#: git pathspec magic prefix that forces literal (non-glob) matching --
#: `git help glossary` § pathspec. Applied downstream (`as_git_pathspec`)
#: to a path this module accepted as literal despite carrying `[`/`]`/
#: `(`/`)`, so the commit stage's own pathspec parser (glob-shaped by
#: default for any bracket) agrees with the classification made here
#: rather than re-deriving it and disagreeing (klabauter#71 F24a).
_LITERAL_PATHSPEC_PREFIX = ":(literal)"


def _is_app_router_dynamic_segment(segment: str) -> bool:
    """True for a whole path segment shaped like Next.js App Router dynamic
    route syntax -- `[slug]`, `[...slug]`, or the optional-catch-all
    `[[...slug]]` -- where the bracket pair spans the ENTIRE segment and
    nothing inside it carries a further `[`/`]`. A segment merely
    CONTAINING a bracket (`a[b.py`, `x]y`) is not this shape and is left to
    read as a glob."""
    if segment.startswith("[[") and segment.endswith("]]"):
        inner = segment[2:-2]
    elif segment.startswith("[") and segment.endswith("]"):
        inner = segment[1:-1]
    else:
        return False
    return bool(inner) and "[" not in inner and "]" not in inner


def _is_route_group_segment(segment: str) -> bool:
    """True for a whole path segment shaped like a Next.js App Router route
    group -- `(main)`, `(auth)` -- one balanced `(...)` pair spanning the
    entire segment."""
    return (
        segment.startswith("(")
        and segment.endswith(")")
        and segment.count("(") == 1
        and segment.count(")") == 1
    )


def is_glob_pathspec(path: str) -> bool:
    """True if `path` is a glob pathspec `scoped-git-commit`'s commit
    preflight would refuse -- `*`/`?` anywhere, or a `[`/`]`/`(`/`)` not
    confined to a whole Next.js App Router dynamic-route segment
    (`[slug]`, `[...slug]`, `[[...slug]]`) or route-group segment
    (`(main)`) (klabauter#71 F24a).

    Before this fix, EVERY `[`/`]`/`(`/`)` character anywhere in the path
    forced the glob classification, so an App Router path like
    `src/app/(main)/players/[slug]/page.tsx` -- a concrete, single-file
    path with no glob semantics at all -- read as an unbounded pathspec
    and lost file-level collision detection, forcing the plan author onto
    the coarser `writes_under:` directory declaration instead.

    An explicit `:(literal)`-prefixed path is never a glob: the caller
    already declared it literal via git's own pathspec magic, and this
    function trusts that declaration without inspecting the rest of the
    string -- the escape hatch for a shape this segment-level rule does
    not (or should not) recognize.
    """
    if path.startswith(_LITERAL_PATHSPEC_PREFIX):
        return False
    if "*" in path or "?" in path:
        return True
    if not any(ch in path for ch in "[]()"):
        return False
    for segment in path.split("/"):
        if not segment or not any(ch in segment for ch in "[]()"):
            continue
        if _is_app_router_dynamic_segment(segment) or _is_route_group_segment(segment):
            continue
        return True
    return False


def as_git_pathspec(path: str) -> str:
    """`path`, prefixed with git's `:(literal)` pathspec magic when it
    carries a `[`/`]`/`(`/`)` character -- git's own pathspec parser reads
    any bracket as glob magic by default (`git help glossary` § pathspec),
    so a path this module accepted as literal (`is_glob_pathspec` false)
    must still be told, downstream, to match literally -- otherwise the
    commit/pathspec stages disagree with the classification made here
    (klabauter#71 F24a). Idempotent: a path already carrying pathspec
    magic (starts with `:(`) is returned unchanged. Never called on a path
    `is_glob_pathspec` accepted as a genuine glob -- those are refused
    before reaching here, not literalized.
    """
    if path.startswith(":("):
        return path
    if any(ch in path for ch in "[]()"):
        return f"{_LITERAL_PATHSPEC_PREFIX}{path}"
    return path


def strip_literal_pathspec(path: str) -> str:
    """Inverse of `as_git_pathspec`: the bare repo-relative path, for a
    consumer that touches the filesystem or a tree rather than git's
    pathspec parser. A path with no `:(literal)` prefix is returned
    unchanged."""
    if path.startswith(_LITERAL_PATHSPEC_PREFIX):
        return path[len(_LITERAL_PATHSPEC_PREFIX):]
    return path

_REQUIRED_COLUMNS = (
    "id",
    "summary",
    "footprint",
    "deps",
    "verification",
    "disposition",
)

#: Columns a Chunk table may omit; an absent column or a blank/`—`/`-` cell
#: reads as `""` on every row dict.
_OPTIONAL_COLUMNS = ("spec path", "complexity", "fire context")
_ABSENT_CELLS = frozenset({"", "\u2014", "-"})


class InventoryMintError(ValueError):
    """Base class for every refusal this module raises."""


#: Rows one inventory emission may carry. Compose cost is superlinear in row
#: count (measured: 100 rows 0.19s process, 485 rows 4.1s on bare fixture rows,
#: ~33s on real ones); 100 keeps compose inside the brightline and the script far
#: under the runner byte cap. Callers split larger inventories into parts.
DEFAULT_MAX_INVENTORY_ROWS = 100


class InventoryTooLargeError(InventoryMintError):
    """The inventory mints more live rows than one emission may carry --
    refused before the spine is written or any script is composed."""


class ChunkTableAbsentError(InventoryMintError):
    """Raised when the inventory record carries no `## Chunk table` section,
    or the table has no parseable header/rows."""


class ChunkTableMalformedError(InventoryMintError):
    """Raised when a Chunk-table row's cell count disagrees with its header,
    or a required column is absent from the header."""


class FootprintUnreadableError(InventoryMintError):
    """Raised when a Chunk-table row's `footprint` cell carries no
    backtick-quoted path at all -- see module docstring. Trailing prose
    AFTER a backtick-quoted path (`` `a/b.py` (verify only) ``) is tolerated
    and discarded (issue coordinator-klabauter#25 class 2); this error fires
    only when a footprint entry has no backtick-quoted span to keep."""


class GlobFootprintError(InventoryMintError):
    """Raised when a footprint entry is a glob pathspec (`*`, `?`, `[`).
    `scoped-git-commit`'s preflight refuses an unbounded pathspec by design,
    so a glob entry would emit fine and then strand the wave's work
    uncommitted at commit time -- refused here instead (issue
    coordinator-klabauter#25 class 3)."""


class DirectoryShapedFootprintError(InventoryMintError):
    """Raised when a footprint entry is directory-shaped and is NOT marked
    `writes_under:` -- in EITHER spelling: a trailing `/`/`\\`, or (no
    trailing separator) an EXISTING directory on disk at mint time. The
    smaller note inside coordinator-klabauter#45 class B: the no-trailing-
    separator spelling (`cross-repo/outbox`) used to pass this rung and only
    die later, at the workflow's claimability preflight -- both spellings
    now refuse at the same stage, mint time. `scoped-git-commit` refuses a
    directory pathspec by design, same rule
    `dispatch_emit.pathspec.DirectoryShapedWriteError` already enforces at
    emit time -- refused here instead, at mint time, naming the rule rather
    than just the entry (issue coordinator-klabauter#25 class 4). A chunk
    whose deliverable filename is minted at runtime by the tool that
    produces it (a memo send, a baton mint) has a legal escape from this
    refusal: mark the entry `writes_under:` (see `_split_footprint`,
    issue coordinator-klabauter#45 class B) rather than naming the bare
    directory."""


class WritesUnderNotDirectoryError(InventoryMintError):
    """Raised when a footprint cell's `writes_under:`-marked entry does not
    end in `/` or `\\` -- `writes_under` is a directory PREFIX by contract
    (plan-tasks.schema.json's own `writes_under` item pattern), never a
    concrete file; a concrete file belongs in an ordinary backtick-quoted
    `writes:` entry instead (issue coordinator-klabauter#45 class B)."""


class PlanDependencyUnaccountedError(InventoryMintError):
    """A plan-sourced row's source chunk depends on a target that is neither
    a row of the inventory nor `coded` in the plan -- the row would fire
    ahead of its premise."""


class DottedDependencyError(InventoryMintError):
    """A `<row>.<chunk>` dep that cannot name exactly one minted chunk: the
    parent row did not expand into a plan's chunks, the chunk is not in the
    expansion, or the parent row does not appear earlier in the table."""


class UnrecognizedDispositionError(InventoryMintError):
    """Raised when one or more chunk-table rows carry a `disposition` text
    matching none of the LIVE prefixes, the blocking-closed prefixes, or
    the known closed-satisfied prefixes (issue coordinator-klabauter#45
    class A). Refusing by name, at mint time, replaces the prior silent
    fallthrough to CLOSED-SATISFIED that made a typo'd LIVE word
    (`in-progress`, `In Progress`) or a genuinely new disposition word
    vanish a row with no error and no row named -- exactly the
    "spine derives zero waves, naming no row" failure the issue reports."""


def _is_live_disposition(raw: str) -> bool:
    """LIVE iff the disposition text starts with `pending`, `queued`, or
    `in_progress` (case-insensitive) -- the mise-en-place skill's own Phase
    1 vocabulary (issue coordinator-klabauter#45 class A). `routed out ...`/
    `routed-out ...` and any other recognized closed-satisfied word is
    CLOSED. See module docstring's column-mapping table.

    An unrecognized disposition -- one matching neither this list, the
    blocking-closed prefixes, nor the known closed-satisfied prefixes --
    is no longer silently classified CLOSED: `_raw_disposition_kind`
    raises `UnrecognizedDispositionError` naming the row and its raw text
    instead, closing the vocabulary-drift hole this function's docstring
    used to flag as deliberate."""
    text = raw.strip().lower()
    return text.startswith(_LIVE_DISPOSITION_PREFIXES + _TRANCHE_DEFERRAL_PREFIXES)


def _strip_backtick(cell: str) -> str:
    cell = cell.strip()
    match = _BACKTICK_RE.fullmatch(cell)
    return match.group(1) if match else cell


def _split_id_list(cell: str) -> List[str]:
    """Comma-split a `deps`-shaped cell; `—`/`-`/empty means no entries."""
    cell = cell.strip()
    if cell in ("", "—", "-"):
        return []
    return [piece.strip() for piece in cell.split(",") if piece.strip()]


def _refuse_if_glob(row_id: str, path: str, raw_cell: str) -> None:
    """Refuse `path` when `is_glob_pathspec` classifies it a genuine glob.
    A bracket/paren-carrying path this classifier accepts as literal (an
    App Router dynamic segment or route group) passes through here
    unrefused -- see `is_glob_pathspec`'s docstring (klabauter#71 F24a)."""
    if is_glob_pathspec(path):
        raise GlobFootprintError(
            f"chunk table row {row_id!r}: footprint entry {path!r} is a "
            "glob pathspec (contains '*', '?', or an unbounded '['); "
            "scoped-git-commit's commit preflight refuses an unbounded "
            "pathspec, so this would only fail after the emitted work is "
            "done. A whole-segment App Router shape (`[slug]`, `(main)`) "
            "is not a glob and is accepted; an explicit `:(literal)` "
            f"prefix is also accepted (raw cell: {raw_cell!r})"
        )


def _refuse_if_directory_shaped(row_id: str, path: str, raw_cell: str) -> None:
    """Refuse `path` if it is directory-shaped, in either spelling: a
    trailing separator, OR (coordinator-klabauter#45's smaller Class B note)
    no trailing separator but an EXISTING directory on disk at mint time --
    `cross-repo/outbox` passed this rung, then died at the workflow's
    claimability preflight instead of here. `os.path.isdir` is resolved
    against `_REPO_ROOT`, never the process cwd (issue
    coordinator-klabauter#47), and a path that does not exist yet is never
    refused by this rung -- only an EXISTING directory is a directory."""
    if path.endswith("/") or path.endswith("\\") or (_REPO_ROOT / path).is_dir():
        raise DirectoryShapedFootprintError(
            f"chunk table row {row_id!r}: footprint entry {path!r} is "
            "directory-shaped (trailing separator, or an existing "
            "directory on disk); scoped-git-commit refuses a directory "
            "pathspec by design -- name a concrete file instead, or mark "
            "the entry `writes_under:` if the row's filenames are chosen "
            f"at run time (a memo send, a baton mint) (raw cell: {raw_cell!r})"
        )


#: Marks a footprint entry as a `writes_under:` directory PREFIX rather than
#: a concrete `writes:` file (issue coordinator-klabauter#45 class B) -- a
#: chunk whose deliverable filename is minted at runtime by the tool that
#: produces it (a `cross-repo-memo` send landing under `cross-repo/outbox/`,
#: a spin-off baton mint under `state/handoffs/`) has no legal `writes:`
#: value: it cannot name a file (the tool chooses the name) and `writes:`
#: refuses a directory. `writes_under:` is the schema's own escape
#: (plan-tasks.schema.json's `writes_under` property) -- this marker is how
#: a Chunk-table footprint cell reaches it.
_WRITES_UNDER_MARKER_RE = re.compile(r"writes_under\s*:\s*`([^`]+)`", re.IGNORECASE)


def _split_footprint(row_id: str, cell: str) -> Tuple[List[str], List[str]]:
    """Comma-split a `footprint`-shaped cell into `(writes, writes_under)`.

    `—`/`-`/empty means both lists are empty (a row this module never lets
    reach the minted spine live -- see `FootprintUnreadableError` below and
    the module docstring's `surface` note).

    A `writes_under:` `` `dir/` `` -marked entry (issue
    coordinator-klabauter#45 class B) is extracted first and separately --
    its path MUST be directory-shaped (`WritesUnderNotDirectoryError`
    otherwise) and is never subject to the plain-`writes:` directory-shape
    refusal, since a directory prefix is exactly what it is FOR. Every
    remaining backtick-quoted path is extracted directly out of what is
    left of the raw cell (`_BACKTICK_RE.findall`) rather than by a strict
    comma-split-then-fullmatch -- a comma-split breaks on trailing prose
    that itself contains a comma (`` `a/b.py` (verify only, no edit) ``),
    and this module's job is to keep the path and discard the prose, not
    parse it (issue coordinator-klabauter#25 class 2). A cell with no
    backtick-quoted path and no `writes_under:` marker at all still refuses
    (`FootprintUnreadableError`), naming that the cell must hold
    backtick-quoted paths.
    """
    cell = cell.strip()
    if cell in ("", "—", "-"):
        return [], []

    writes_under: List[str] = []
    for prefix in _WRITES_UNDER_MARKER_RE.findall(cell):
        if not (prefix.endswith("/") or prefix.endswith("\\")):
            raise WritesUnderNotDirectoryError(
                f"chunk table row {row_id!r}: writes_under entry {prefix!r} "
                "is not directory-shaped (no trailing separator) -- "
                "writes_under names a directory PREFIX, never a concrete "
                f"file (raw cell: {cell!r})"
            )
        writes_under.append(prefix)
    remaining = _WRITES_UNDER_MARKER_RE.sub("", cell).strip()

    matches = _BACKTICK_RE.findall(remaining)
    if not matches:
        if writes_under:
            return [], writes_under
        raise FootprintUnreadableError(
            f"chunk table row {row_id!r}: footprint cell holds no "
            f"backtick-quoted path (raw cell: {cell!r}) -- every footprint "
            "entry must be a backtick-quoted path, or marked "
            "`writes_under:` `` `dir/` `` for a runtime-minted deliverable; "
            "trailing prose after the closing backtick is fine and is "
            "discarded"
        )
    paths: List[str] = []
    for path in matches:
        _refuse_if_glob(row_id, path, cell)
        _refuse_if_directory_shaped(row_id, path, cell)
        paths.append(path)
    return paths, writes_under


def _parse_pipe_row(line: str) -> List[str]:
    """Split one Chunk-table pipe-row into cells, unescape-aware: a
    Markdown-escaped `\\|` inside a cell is a literal pipe, never a column
    separator (issue coordinator-klabauter#25 class 1)."""
    line = line.strip()
    while line.startswith("|"):
        line = line[1:]
    while line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [
        cell.strip().replace("\\|", "|")
        for cell in _UNESCAPED_PIPE_RE.split(line)
    ]


def parse_chunk_table(text: str) -> List[Dict[str, str]]:
    """Parse the `## Chunk table` markdown pipe-table into one dict per data
    row, keyed by the table's own header cells (verbatim, lower-cased by the
    source table already -- see module docstring's `_REQUIRED_COLUMNS`).

    Raises `ChunkTableAbsentError`/`ChunkTableMalformedError` -- see their
    docstrings.
    """
    heading_match = _CHUNK_TABLE_HEADING_RE.search(text)
    if heading_match is None:
        raise ChunkTableAbsentError(
            "inventory record carries no '## Chunk table' section"
        )
    rest = text[heading_match.end():]
    next_heading = _NEXT_HEADING_RE.search(rest)
    block = rest[: next_heading.start()] if next_heading else rest

    lines = [ln for ln in block.splitlines() if ln.strip().startswith("|")]
    if len(lines) < 2:
        raise ChunkTableAbsentError(
            "'## Chunk table' section carries no pipe-table header/rows"
        )

    header = [cell.lower() for cell in _parse_pipe_row(lines[0])]
    if "cx" in header and "complexity" not in header:
        header = ["complexity" if col == "cx" else col for col in header]
    missing = [col for col in _REQUIRED_COLUMNS if col not in header]
    if missing:
        raise ChunkTableMalformedError(
            f"Chunk table header missing required column(s): {missing!r} "
            f"(header: {header!r})"
        )

    rows: List[Dict[str, str]] = []
    for line in lines[2:]:  # lines[1] is the '|---|---|...' separator
        cells = _parse_pipe_row(line)
        if len(cells) != len(header):
            raise ChunkTableMalformedError(
                f"Chunk table row column count ({len(cells)}) disagrees "
                f"with header ({len(header)}): {line!r}"
            )
        row = dict(zip(header, cells))
        for col in _OPTIONAL_COLUMNS:
            cell = row.get(col, "").strip()
            row[col] = "" if cell in _ABSENT_CELLS else row[col]
        rows.append(row)
    return rows


def _infer_change_kind(writes: List[str]) -> str:
    if writes and all(path.endswith(".md") for path in writes):
        return "doc-edit"
    return "code-edit"


def _fire_context_line(fire_context: str) -> str:
    return f"Fire context: {fire_context}\n" if fire_context else ""


class _DeclaredOrder:
    """Reachability over a growing `minted` list's lowered `depends_on` edges.

    A write-overlap edge `target -> start` would close a cycle when `start`'s declared
    edges already reach `target`, so the declared order outranks it. Minted entries are
    only appended and point backward, so a node's reachable set is fixed once computed.
    """

    def __init__(self, minted: List[dict]) -> None:
        self._minted = minted
        self._deps: Dict[str, List[str]] = {}
        self._reach: Dict[str, set] = {}

    def orders_after(self, start_id: str, target_id: str) -> bool:
        """True when `start_id`'s `depends_on` edges already reach `target_id`."""
        for entry in self._minted[len(self._deps):]:
            self._deps[entry["id"]] = [d["chunk"] for d in entry.get("depends_on") or ()]
        reach = self._reach.get(start_id)
        if reach is None:
            reach = set()
            stack = [start_id]
            while stack:
                node = stack.pop()
                if node in reach:
                    continue
                reach.add(node)
                stack.extend(self._deps.get(node, ()))
            if start_id in self._deps:
                self._reach[start_id] = reach
        return target_id in reach


def _row_body(
    row_id: str,
    spec_path: str,
    summary: str,
    verification: str,
    complexity: str,
    fire_context: str = "",
) -> str:
    spec_line = f"Spec: {spec_path} ({row_id})\n" if spec_path else ""
    complexity_line = f"Complexity: {complexity}\n" if complexity else ""
    return (
        f"{spec_line}"
        f"{summary}\n"
        f"Verification (this row is DONE only when this holds): {verification}\n"
        f"{complexity_line}"
        f"{_fire_context_line(fire_context)}"
    )


#: `_resolve_dep_kind`'s three outcomes. `"live"` reaches the minted spine;
#: `"closed-satisfied"` means the edge naming it is dropped (the dependency
#: is already done); `"routed-out"` means every row depending on it,
#: transitively, is excluded from the minted spine too; `"unknown"` means
#: the id names no row in this table at all -- left as a literal edge, same
#: as before this fix, so a truly missing id still surfaces as
#: `read_spine`'s own "depends_on unresolvable chunk" refusal downstream,
#: which is a different failure than anything this issue's class 5 covers.
_DEP_KIND_UNKNOWN = "unknown"
_DEP_KIND_LIVE = "live"
_DEP_KIND_CLOSED_SATISFIED = "closed-satisfied"
_DEP_KIND_ROUTED_OUT = "routed-out"


def _raw_disposition_kind(row_id: str, raw: str) -> str:
    """`raw` (a Chunk-table row's `disposition` cell) -> one of
    `_DEP_KIND_LIVE` / `_DEP_KIND_ROUTED_OUT` / `_DEP_KIND_CLOSED_SATISFIED`.

    Raises `UnrecognizedDispositionError`, naming `row_id` and `raw`
    verbatim, when the text matches none of the LIVE prefixes, the
    blocking-closed prefixes, or the known closed-satisfied prefixes (issue
    coordinator-klabauter#45 class A) -- replacing the prior silent
    fallthrough to CLOSED-SATISFIED for anything unrecognized."""
    text = raw.strip().lower()
    if _is_live_disposition(raw):
        return _DEP_KIND_LIVE
    if text.startswith(_BLOCKING_CLOSED_DISPOSITION_PREFIXES):
        return _DEP_KIND_ROUTED_OUT
    if text.startswith(_KNOWN_CLOSED_SATISFIED_DISPOSITION_PREFIXES):
        return _DEP_KIND_CLOSED_SATISFIED
    raise UnrecognizedDispositionError(
        f"chunk table row {row_id!r}: disposition {raw!r} matches none of "
        "the LIVE vocabulary (pending/queued/in_progress), the blocking-"
        "closed vocabulary (routed-out/routed out), or the known "
        "closed-satisfied vocabulary (already-fixed/landed/dropped) -- "
        "refusing rather than silently classifying it CLOSED"
    )


def _dotted_dep_parent(dep_id: str, known_ids) -> Optional[Tuple[str, str]]:
    """`<row>.<chunk>` -> `(row, chunk)` when `dep_id` is not itself a row id
    and some dot-split prefix of it is one; else `None` (a plain id)."""
    if dep_id in known_ids:
        return None
    for index, char in enumerate(dep_id):
        if char == "." and dep_id[:index] in known_ids:
            return dep_id[:index], dep_id[index + 1:]
    return None


def _resolve_dep_kinds(chunk_rows: List[Dict[str, str]]) -> Dict[str, str]:
    """Every row id in `chunk_rows` -> its FINAL kind, after transitively
    routing out any row whose dep chain reaches a `routed out ...` row
    (issue coordinator-klabauter#25 class 5).

    A row's own disposition decides its kind UNLESS it is live and depends,
    directly or transitively, on a `routed-out` row -- that dependency
    BLOCKS it (the premise it names moved out from under it), so it is
    routed out too, and a `UserWarning` reports which dependency did it. A
    dep on any OTHER closed row (`already-fixed`, `landed`, `pending ...`,
    `dropped ...`) is SATISFIED, never blocking -- see
    `_BLOCKING_CLOSED_DISPOSITION_PREFIX`'s own docstring for why
    conflating the two is the exact trap the issue names.
    """
    kinds: Dict[str, str] = {}
    for row in chunk_rows:
        row_id = _strip_backtick(row["id"])
        kinds[row_id] = _raw_disposition_kind(row_id, row["disposition"])

    rows_by_id = {_strip_backtick(row["id"]): row for row in chunk_rows}
    resolved: Dict[str, str] = {}

    def resolve(row_id: str, stack: set) -> str:
        if row_id in resolved:
            return resolved[row_id]
        kind = kinds.get(row_id, _DEP_KIND_UNKNOWN)
        if kind != _DEP_KIND_LIVE or row_id in stack:
            resolved[row_id] = kind
            return kind
        stack = stack | {row_id}
        for dep_id in _split_id_list(rows_by_id[row_id]["deps"]):
            dotted = _dotted_dep_parent(dep_id, kinds)
            if resolve(dotted[0] if dotted else dep_id, stack) == _DEP_KIND_ROUTED_OUT:
                warnings.warn(
                    f"chunk table row {row_id!r} routed out: its dependency "
                    f"{dep_id!r} was routed out, and a row cannot outlive "
                    "the premise it depends on",
                    stacklevel=2,
                )
                resolved[row_id] = _DEP_KIND_ROUTED_OUT
                return _DEP_KIND_ROUTED_OUT
        resolved[row_id] = _DEP_KIND_LIVE
        return _DEP_KIND_LIVE

    for row_id in kinds:
        resolve(row_id, set())
    return resolved


def _bare_plan_row_id(chunk_id: str) -> str:
    """Chunk-table `id` (`P144-C6`, `P156-C1b`) -> the plan spine row id
    (`C6`, `C1b`) it names: the suffix after the first `-`, when the id
    carries a plan-prefix at all. An id with no `-` is already a bare plan
    row id (the prefix is optional -- module contract)."""
    if "-" in chunk_id:
        return chunk_id.split("-", 1)[1]
    return chunk_id


def record_repo_root(inventory_path: Path) -> Path:
    """The repo root of a record at `<repo>/state/mise-inventory/[<YYYY-MM>/]<file>`.
    A shallower path mis-roots."""
    resolved = inventory_path.resolve()
    return resolved.parents[3 if is_month_dir(resolved.parent.name) else 2]


def _resolve_spec_plan_path(inventory_path: Path, spec_path: str) -> Path:
    """A Chunk-table `spec path` cell -> an absolute filesystem path.

    A relative `spec_path` resolves against the REPO ROOT the inventory
    record lives in (`record_repo_root`), never the process cwd nor this
    module's own `_REPO_ROOT` (a different repo when the inventory being
    minted belongs to a sibling checkout)."""
    path = Path(spec_path)
    if path.is_absolute():
        return path
    return record_repo_root(inventory_path) / path


def _plan_row_execution_mode(
    inventory_path: Optional[Path],
    spec_path: str,
    chunk_id: str,
    plan_cache: Dict[Path, Dict[str, dict]],
) -> Optional[str]:
    """The plan spine row `chunk_id` (or its id-prefix-stripped form, see
    `_bare_plan_row_id`) names in `spec_path`'s `` ```yaml plan-tasks ``
    block -> that row's raw `execution_mode` value, or `None`.

    Reuses `plan_tasks_render.load_rows` -- the exact tolerant fenced-block
    reader `spine_read.read_spine` itself wraps -- rather than a second YAML
    parser. `None` covers every non-plan-sourced shape alike, by design: no
    `inventory_path` (a standalone `mint_rows` call, e.g. this module's own
    unit tests), a `spec_path` that is not a readable file, a file with no
    LOCATED plan-tasks block, or a block with no row matching either id
    form -- an inventory row is not always plan-sourced, and none of these
    is a refusal.

    `plan_cache` is keyed by resolved plan path so a `spec_path` shared by
    many Chunk-table rows is read and parsed from disk once per mint, not
    once per row."""
    if inventory_path is None:
        return None
    rows_by_id = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
    row = rows_by_id.get(chunk_id)
    if row is None:
        row = rows_by_id.get(_bare_plan_row_id(chunk_id))
    return row.get("execution_mode") if row is not None else None


def _open_rows(
    inventory_path: Optional[Path], spec_path: str, plan_cache: Dict[Path, Dict[str, dict]]
) -> int:
    """Rows of `spec_path`'s plan not yet closed; 1 for an item naming no plan."""
    if inventory_path is None or not spec_path:
        return 1
    rows = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
    return sum(1 for r in rows.values() if r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS) or 1


def _plan_raw_rows_by_id(
    inventory_path: Path, spec_path: str, plan_cache: Dict[Path, Dict[str, dict]]
) -> Dict[str, dict]:
    """`spec_path`'s plan-tasks spine -> ``{row id: raw row dict}``, EVERY row
    the plan's own file declares -- unlike `read_spine`, never filtered to
    the dispatchable subset. Used to tell a single-chunk-reference item id
    (matches one row here) apart from a whole-plan-reference item id
    (matches none) BEFORE any dispatchability filtering narrows the id
    space -- an item id naming an `execution_mode: operator`-excluded row
    (present here, absent from `read_spine`'s output) must still read as a
    single-chunk reference, not a whole-plan expansion of whatever remains.

    Populates and reuses `plan_cache`, the SAME cache `_plan_row_execution_
    mode` keys by resolved plan path -- one read/parse per plan per mint,
    shared by both callers.
    """
    plan_path = _resolve_spec_plan_path(inventory_path, spec_path)
    if plan_path not in plan_cache:
        try:
            text = plan_path.read_text(encoding="utf-8")
        except OSError:
            plan_cache[plan_path] = {}
        else:
            result = load_rows_memo(text)
            if result.status is not LocateStatus.LOCATED:
                plan_cache[plan_path] = {}
            else:
                plan_cache[plan_path] = {
                    raw["id"]: raw
                    for raw in result.rows
                    if isinstance(raw.get("id"), str) and raw["id"]
                }
    return plan_cache[plan_path]


_WRITABLE_GATE_KINDS = ("output-consumption-runtime", "epistemic-premise")


def _plan_row_skip_reason(named: dict, skip_landed: bool) -> Optional[str]:
    """Why a single-chunk-reference item mints no row, from its source plan row's
    disposition; `None` when it mints. `coded` skips only under `skip_landed`;
    every other `NON_DISPATCHABLE_DISPOSITIONS` value (`delivered_elsewhere`,
    `spun_off`, ...) skips always -- the plan row is the one home of a disposition."""
    disposition = with_canonical_disposition(named).get("disposition")
    if disposition == "coded":
        return "coded in its plan (skip_landed)" if skip_landed else None
    if disposition in NON_DISPATCHABLE_DISPOSITIONS:
        return f"disposition {disposition} in its plan"
    return None


def _plan_chunk_repairs(
    chunk_rows: List[Dict[str, str]],
    inventory_path: Path,
    plan_cache: Dict[Path, Dict[str, dict]],
    skip_landed: bool,
) -> Tuple[List[Dict[str, str]], Dict[str, dict]]:
    """Pre-pass over the single-chunk-reference rows: `(chunk_rows with each
    row's `deps` cell gaining its chunk's live edges, {row id: repair})`.

    A repair carries the chunk's `writes`/`writes_under`/`deferred_until`,
    the dep ids added to the cell, and the gate kind each added edge keeps.
    Reads only `plan_cache`; a row with no spec path, or naming no plan
    row, is untouched. Raises `PlanDependencyUnaccountedError` for a chunk
    edge whose target is neither an inventory row nor `coded` in the plan."""
    inventory_ids = {_strip_backtick(row["id"]) for row in chunk_rows}
    repairs: Dict[str, dict] = {}
    out_rows: List[Dict[str, str]] = []
    for row in chunk_rows:
        row_id = _strip_backtick(row["id"])
        spec_path = _strip_backtick(row.get("spec path", ""))
        out_rows.append(row)
        if not spec_path:
            continue
        raw_rows = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
        named = raw_rows.get(row_id) or raw_rows.get(_bare_plan_row_id(row_id))
        if named is None:
            continue
        if _raw_disposition_kind(row_id, row["disposition"]) != _DEP_KIND_LIVE:
            continue
        if _plan_row_skip_reason(named, skip_landed) is not None:
            continue
        prefix = row_id.split("-", 1)[0] if "-" in row_id else None
        cell_deps = _split_id_list(row["deps"])
        added: List[str] = []
        gate_kinds: Dict[str, str] = {}
        for edge in named.get("depends_on") or []:
            if not isinstance(edge, dict) or not isinstance(edge.get("chunk"), str):
                continue
            target = edge["chunk"]
            inv_id = next(
                (
                    cand
                    for cand in (target, f"{prefix}-{target}" if prefix else None)
                    if cand and cand in inventory_ids
                ),
                None,
            )
            if inv_id is None:
                plan_target = raw_rows.get(target)
                if (
                    plan_target is not None
                    and with_canonical_disposition(plan_target).get("disposition") == "coded"
                ):
                    continue
                raise PlanDependencyUnaccountedError(
                    f"chunk table row {row_id!r}: its source chunk depends on "
                    f"{target!r}, which is not a row of this inventory and is "
                    f"not coded in {spec_path!r}; the row would fire ahead of "
                    "its premise -- add the target to the inventory or land it"
                )
            if inv_id == row_id or inv_id in cell_deps or inv_id in added:
                continue
            added.append(inv_id)
            kind = edge.get("gate_kind")
            gate_kinds[inv_id] = (
                kind if kind in _WRITABLE_GATE_KINDS else "output-consumption-runtime"
            )
        repairs[row_id] = {
            "writes": [w for w in (named.get("writes") or []) if isinstance(w, str)],
            "writes_under": [
                w for w in (named.get("writes_under") or []) if isinstance(w, str)
            ],
            "deferred_until": named.get("deferred_until") or None,
            "added_deps": added,
            "gate_kinds": gate_kinds,
        }
        if added:
            out_rows[-1] = dict(row, deps=", ".join(cell_deps + added))
    return out_rows, repairs


_WITHHELD_HEADING_RE = re.compile(r"^## Withheld / routed out\s*$", re.MULTILINE)
_WITHHELD_CHUNK_RE = re.compile(r"`?([\w./-]+):([A-Za-z][A-Za-z0-9_]*)`?")


def _withheld_plan_chunks(inventory_path: Optional[Path]) -> List[Tuple[str, str]]:
    """`(plan ref, chunk id)` for each `plan:chunk` token in the inventory's
    `## Withheld / routed out` section. A plan ref is a Chunk-table row id or
    the stem of a row's spec path; `mint_rows` matches it against each row."""
    if inventory_path is None:
        return []
    try:
        text = inventory_path.read_text(encoding="utf-8")
    except OSError:
        return []
    heading = _WITHHELD_HEADING_RE.search(text)
    if heading is None:
        return []
    rest = text[heading.end():]
    nxt = _NEXT_HEADING_RE.search(rest)
    block = rest[: nxt.start()] if nxt else rest
    return [(m.group(1), m.group(2)) for m in _WITHHELD_CHUNK_RE.finditer(block)]


def _single_row_withheld(row_id: str, spec_path: str, withheld: List[Tuple[str, str]]) -> bool:
    """True when a Chunk-table row that is one plan chunk (`P144-C6`, not a whole-plan
    expansion) is listed in the `## Withheld / routed out` section as `plan:chunk`."""
    bare = _bare_plan_row_id(row_id)
    refs = {row_id, row_id.split("-", 1)[0]}
    if spec_path:
        refs |= {Path(spec_path).stem, Path(spec_path).as_posix()}
    return any(
        ref.replace("\\", "/") in refs and chunk in (row_id, bare) for ref, chunk in withheld
    )


def _chunks_naming_member(id_map: Dict[str, str], member: str) -> List[str]:
    """Chunk ids of `id_map` that are `member` or a `-`-joined merged id (`C3-C4`,
    `a.C3-b.C4`) with `member` as one whole part, bare or after its `<item>.` prefix."""
    out = []
    for chunk_id in id_map:
        parts = chunk_id.split("-")
        if chunk_id == member or member in parts or member in (p.rsplit(".", 1)[-1] for p in parts):
            out.append(chunk_id)
    return out


class _WithheldSpine(NamedTuple):
    """A plan whose spine has live rows, every one withheld (uncleared
    `depends_on_plan`, gate, deferral). Not "no spine": flattening it into
    one whole-plan executor unions every row's edges and manufactures cycles."""

    detail: str
    #: `(row id, reason)` of each held row the EM or an operator owes (`_EM_OWED_REASONS`).
    owed: Tuple[Tuple[str, str], ...] = ()


#: Hold reasons the EM must act on: the `spine_read` owned vocabulary plus an uncleared gate.
_EM_OWED_REASONS = EM_OWNED_REASONS | {"external_gate"}


def em_owed_report(
    holds: Dict[str, List[Tuple[str, str]]],
    stalled_by: Dict[str, str],
    item_order: List[str],
) -> List[dict]:
    """The EM-owed list: one `{"plan", "holds": [{"row", "reason"}], "stalls": [plan, ...]}`
    per fully-withheld plan with an EM-owed hold. `stalls` is every withheld plan reached through
    `stalled_by` (`{dependent: the withheld item it waits on}`) from that plan, transitively, in
    `item_order`. A plan waiting only on an ordinary predecessor is never listed."""
    children: Dict[str, List[str]] = {}
    for dependent, parent in stalled_by.items():
        children.setdefault(parent, []).append(dependent)
    out: List[dict] = []
    for plan in item_order:
        if plan not in holds:
            continue
        reached: set = set()
        frontier = [plan]
        while frontier:
            for child in children.get(frontier.pop(), ()):
                if child not in reached:
                    reached.add(child)
                    frontier.append(child)
        out.append(
            {
                "plan": plan,
                "holds": [{"row": r, "reason": why} for r, why in holds[plan]],
                "stalls": [i for i in item_order if i in reached],
            }
        )
    return out


class _LandedSpine:
    """A plan whose every chunk is already closed (`coded`, abandoned, ...):
    zero live rows. Not "no spine" -- minting it as one whole-plan executor
    would re-run landed work."""


def _family_landed_map(
    chunk_rows: List[Dict[str, str]], inventory_path: Optional[Path]
) -> Dict[Tuple[str, str], str]:
    """`{(source plan rel, chunk id): checkpoint sha}` for chunks that checkpoints of this
    inventory's family landed since the base record's `start_sha`: one in-process walk per mint.
    Empty without an `inventory_path`, a git HEAD, or any plan-sourced item."""
    if inventory_path is None:
        return {}
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import inventory_family_landed

    resolved = inventory_path.resolve()
    root = record_repo_root(inventory_path)
    item_rows: Dict[str, Tuple[str, str]] = {}
    for row in chunk_rows:
        spec_path = _strip_backtick(row["spec path"])
        if not spec_path:
            continue
        try:
            rel = _resolve_spec_plan_path(inventory_path, spec_path).resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        row_id = _strip_backtick(row["id"])
        item_rows[row_id] = (rel, _bare_plan_row_id(row_id))
    if not item_rows:
        return {}
    family_base = inventory_family_base(inventory_path)
    base_record = resolved.parent / f"{family_base}.md"
    stop_sha = None
    if base_record.is_file():
        stop_sha = read_frontmatter_field(str(base_record), "start_sha") or None
    return inventory_family_landed(
        root, resolved.parent.relative_to(root).as_posix(), family_base, item_rows, stop_sha
    )


def _plan_sub_rows(
    inventory_path: Optional[Path],
    spec_path: str,
    spine_cache: Dict[Path, object],
    in_run: frozenset = frozenset(),
    landed: Optional[Dict[Tuple[str, str], str]] = None,
    keep_coded: frozenset = frozenset(),
) -> object:
    """`spec_path` (a Chunk-table row's spec cell) -> the LIST of dispatchable
    ``EmitterRow`` objects `spine_read.read_spine` derives from it, or
    `None` when `spec_path` is not a plan carrying its own `` ```yaml
    plan-tasks `` spine at all (coordinator-claude#72 F25b).

    Reuses `spine_read.read_spine` -- the exact `--plan` spine reader --
    rather than a second parser: a Chunk-table row whose spec IS a
    multi-chunk plan gets that plan's own chunk DAG, not a re-derivation of
    it. A spine whose every live row is withheld returns `_WithheldSpine`, never
    `None`. `inventory_path` omitted (the default `mint_rows` signature) means
    no expansion is ever attempted -- every existing standalone
    `mint_rows(rows)` call keeps its prior, single-row-per-item behaviour
    unchanged (module docstring's own contract for `inventory_path`).

    `spine_cache` memoises by resolved plan path so a spec path shared by
    many Chunk-table rows -- or read once for `_plan_row_execution_mode`'s
    OWN cache -- is still only read and parsed once per mint, per cache.

    An unreadable file, or one with no LOCATED plan-tasks block, is not an
    expansion candidate -- `read_spine` raises `OSError`/`SpineReadError`
    for either, caught here and folded into `None` (falls back to the
    existing single-row-per-item mint below) rather than sinking the whole
    inventory mint over an item whose spec is an ordinary doc, not a plan.
    """
    if inventory_path is None:
        return None
    plan_path = _resolve_spec_plan_path(inventory_path, spec_path)
    if plan_path not in spine_cache:
        exclusions: list = []
        try:
            rows = read_spine(
                plan_path, exclusions=exclusions, in_run_plan_chunks=in_run, landed_plan_chunks=landed,
                keep_coded=keep_coded,
            )
        except (OSError, SpineReadError):
            rows = None
        held = [
            e for e in exclusions if e.get("reason") not in ("disposition", "checkpoint-landed", FOREIGN_LANDED_REASON)
        ]
        if rows == [] and exclusions and not held:
            spine_cache[plan_path] = _LandedSpine()
        elif rows == [] and held:
            shown = "; ".join(f"{e.get('id')}: {e.get('reason')}" for e in held[:3])
            more = f" (+{len(held) - 3} more)" if len(held) > 3 else ""
            owed = tuple(
                (str(e.get("id")), str(e.get("reason"))) for e in held if e.get("reason") in _EM_OWED_REASONS
            )
            spine_cache[plan_path] = _WithheldSpine(shown + more, owed)
        else:
            spine_cache[plan_path] = rows or None
    return spine_cache[plan_path]


def _in_run_plan_chunks(
    live: List[Tuple[str, Dict[str, str], List[str]]],
    inventory_path: Optional[Path],
    plan_cache: Dict[Path, Dict[str, dict]],
    landed: Optional[Dict[Tuple[str, str], str]] = None,
) -> Dict[Tuple[str, str], str]:
    """`{(repo-relative plan path, chunk id): minted id}` for every open,
    dispatchable chunk of a whole-plan item in this run -- what a same-run
    `depends_on_plan` edge resolves to. A row-id reference (one specific chunk)
    is not a whole-plan item and contributes nothing. `(plan path, "*")` maps
    to the item id: the key a status-form edge onto the whole plan resolves
    through."""
    if inventory_path is None:
        return {}
    root = record_repo_root(inventory_path)
    out: Dict[Tuple[str, str], str] = {}
    seen: set = set()
    for row_id, row, _writes in live:
        spec_path = _strip_backtick(row["spec path"])
        if not spec_path:
            continue
        plan_path = _resolve_spec_plan_path(inventory_path, spec_path)
        try:
            rel = plan_path.resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        raw_rows = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
        if rel in seen or not raw_rows or row_id in raw_rows or _bare_plan_row_id(row_id) in raw_rows:
            continue
        seen.add(rel)
        out[(rel, "*")] = row_id
        foreign = _foreign_landed_chunk_ids(inventory_path, spec_path, plan_cache)
        for chunk, raw in raw_rows.items():
            if (rel, chunk) in (landed or {}) or not _chunk_open_dispatchable(raw, foreign):
                continue
            out[(rel, chunk)] = f"{row_id}.{chunk}"
    return out


def _foreign_landed_chunk_ids(
    inventory_path: Path, spec_path: str, plan_cache: Dict[Path, Dict[str, dict]]
) -> frozenset:
    """Ids of the plan's rows that stand for another repo's already-landed work
    (`spine_read.foreign_landed_owners`); empty when the plan is unreadable or sits outside a repo."""
    rows = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
    plan_path = _resolve_spec_plan_path(inventory_path, spec_path)
    try:
        text = plan_path.read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(_foreign_landed_in_plan(text, list(rows.values()), _repo_root_of(plan_path)))


def _chunk_open_dispatchable(raw: dict, foreign_landed: frozenset = frozenset()) -> bool:
    """True for a plan row this mint may dispatch: open, not deferred, not operator-run, gates clear,
    and not a foreign-landed row (its id in `foreign_landed`: it counts as landed, never minted)."""
    return not (
        raw.get("id") in foreign_landed
        or
        with_canonical_disposition(raw).get("disposition") in NON_DISPATCHABLE_DISPOSITIONS
        or raw.get("deferred") is True
        or raw.get("deferred_until")
        or raw.get("execution_mode") == "operator"
        or _has_uncleared_execution_gate(raw)
    )


def _account_done_item(
    row_id: str,
    entries: List[dict],
    inventory_path: Optional[Path],
    spec_path: str,
    plan_cache: Dict[Path, Dict[str, dict]],
    withheld_items: Dict[str, str],
    withheld_rows_out: Optional[Dict[str, int]],
    accounting_out: Optional[Dict[str, str]],
    landed_out: Optional[Dict[str, str]],
) -> None:
    """Account for an item whose every open chunk is DONE-unlanded: discharged when all are
    `no-op`, withheld (its dependents wait) when any is `land`."""
    lands = [e["id"] for e in entries if e["class"] == _DONE_LAND and not e.get("hand_landed")]
    reviews = [e["id"] for e in entries if e["class"] == _DONE_LAND and e.get("hand_landed")]
    if lands or reviews:
        reason = f"done, unlanded: land {', '.join(lands)} first" if lands else ""
        if reviews:
            ids = ",".join(reviews)
            reason = (
                f"{reason}; " if reason else ""
            ) + f"done, hand-landed: review with --review-only --rows {ids} --run-base <sha>"
        withheld_items[row_id] = reason
        if withheld_rows_out is not None:
            withheld_rows_out[row_id] = _open_rows(inventory_path, spec_path, plan_cache)
    else:
        reason = f"every open chunk done, unlanded: no-op {', '.join(e['id'] for e in entries)}"
        if landed_out is not None:
            landed_out[row_id] = reason
    if accounting_out is not None:
        accounting_out[row_id] = reason


def _plan_rel(inventory_path: Path, spec_path: str) -> str:
    """Repo-relative posix path of `spec_path`'s plan, `""` when it lies outside the repo."""
    try:
        return (
            _resolve_spec_plan_path(inventory_path, spec_path)
            .resolve()
            .relative_to(record_repo_root(inventory_path))
            .as_posix()
        )
    except ValueError:
        return ""


def _classify_done_unlanded(
    live: List[Tuple[str, Dict[str, str], List[str]]],
    inventory_path: Path,
    plan_cache: Dict[Path, Dict[str, dict]],
    family_landed: Dict[Tuple[str, str], str],
    writes_by_id: Dict[str, set],
    writes_under_by_id: Dict[str, List[str]],
) -> Tuple[Dict[str, dict], set]:
    """`({minted id: done_unlanded entry}, {(plan rel, chunk) of each classified expanded chunk})`.

    Candidates are the open dispatchable chunks of each whole-plan item (minus checkpoint-landed
    ones) and each non-expanded item; those whose newest family report reads DONE are
    classified with one batched dirty check. Empty without a DONE report: no git spawn."""
    # Lazy: only reached when an inventory path is given; DONE_* constants are imported at module level.
    from coordinator_core.ops.dispatch_emit.done_unlanded import classify_done, family_done_reports

    declared: Dict[str, List[str]] = {}
    origin: Dict[str, Tuple[str, str]] = {}
    expanded: set = set()
    for row_id, row, _writes in live:
        spec_path = _strip_backtick(row["spec path"])
        rel = _plan_rel(inventory_path, spec_path) if spec_path else ""
        raw_rows = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache) if spec_path else {}
        bare = _bare_plan_row_id(row_id)
        if rel and raw_rows and row_id not in raw_rows and bare not in raw_rows:
            foreign = _foreign_landed_chunk_ids(inventory_path, spec_path, plan_cache)
            for chunk, raw in raw_rows.items():
                if (rel, chunk) in family_landed or not _chunk_open_dispatchable(raw, foreign):
                    continue
                mid = f"{row_id}.{chunk}"
                paths = [
                    *(w for w in (raw.get("writes") or []) if isinstance(w, str)),
                    *(w for w in (raw.get("writes_under") or []) if isinstance(w, str)),
                ]
                if not paths and isinstance(raw.get("surface"), str):
                    paths = [raw["surface"]]
                declared[mid] = paths
                origin[mid] = (rel, chunk)
                expanded.add(mid)
        else:
            named = raw_rows.get(row_id) or raw_rows.get(bare)
            declared[row_id] = sorted(writes_by_id[row_id]) + list(writes_under_by_id[row_id])
            origin[row_id] = (rel, named["id"]) if named is not None and rel else ("", "")
    root = record_repo_root(inventory_path)
    done = family_done_reports(root, inventory_family_base(inventory_path), declared)
    if not done:
        return {}, set()
    classified = classify_done(
        root,
        done,
        {mid: declared[mid] for mid in done},
        inventory_path.resolve().parent.relative_to(root).as_posix(),
    )
    for mid, entry in classified.items():
        entry["plan"], entry["chunk"] = origin[mid]
    return classified, {origin[mid] for mid in classified if mid in expanded}


#: Plan-row keys `spine_read`'s memo-send check reads; a minted row that drops
#: them is refused as a memo-send row naming no topic.
_MEMO_KEYS = ("receipt", "memo_to", "memo_kind", "kind", "performer", "disposition_ref")


def _carry_memo_keys(entry: dict, raw: Optional[dict]) -> None:
    """Copy the plan row's declared memo keys onto ``entry``; absent or null keys are left off."""
    if not raw:
        return
    for key in _MEMO_KEYS:
        value = raw.get(key)
        if value is not None:
            entry[key] = value


def mint_rows(
    chunk_rows: List[Dict[str, str]],
    inventory_path: Optional[Path] = None,
    skip_landed: bool = False,
    skipped_out: Optional[List[str]] = None,
    withheld_out: Optional[Dict[str, str]] = None,
    landed_out: Optional[Dict[str, str]] = None,
    withheld_rows_out: Optional[Dict[str, int]] = None,
    accounting_out: Optional[Dict[str, str]] = None,
    bound_out: Optional[Dict[str, set]] = None,
    landed_chunks_out: Optional[Dict[str, str]] = None,
    done_unlanded_out: Optional[Dict[str, dict]] = None,
    review_rows: frozenset = frozenset(),
    em_owed_out: Optional[Dict[str, List[Tuple[str, str]]]] = None,
    stalled_by_out: Optional[Dict[str, str]] = None,
) -> List[dict]:
    """`## Chunk table` rows (as `parse_chunk_table` returns) -> a list of
    schema-valid plan-tasks row dicts, LIVE rows only. See module docstring's
    column-mapping table for the full field-by-field rule.

    Dep resolution (issue coordinator-klabauter#25 class 5): see
    `_resolve_dep_kinds`. A dep naming a `closed-satisfied` row has its edge
    dropped (the dependency is already discharged); a dep naming a
    `routed-out` row is never reachable from a LIVE row here, because that
    row was itself routed out by `_resolve_dep_kinds` first.

    `inventory_path`, when given, is used to resolve each row's `spec path`
    against its plan and carry a `execution_mode: operator` row from that
    plan's own spine onto the minted row (see `_plan_row_execution_mode`) --
    `read_spine`'s own exclusion, one layer up, then drops that row from
    dispatch and reports it via its `exclusions` out-parameter (module
    docstring's negative-spec: this module infers no dep the inventory
    table doesn't name, but a value the SOURCE PLAN already declares for the
    same row is not an inference). Omitted (the default), this carries
    nothing -- every existing standalone `mint_rows(rows)` call keeps its
    prior behaviour unchanged.

    `withheld_out`, when given, is filled `{item id: reason}` for every item
    left out because its plan's live rows are all withheld, or because it
    depends on such an item (transitively, in table order). `landed_out` is
    filled `{item id: note}` for plan items whose chunks are all closed: they
    mint nothing and discharge (never withhold) their dependents.
    `withheld_rows_out` is filled `{item id: open plan rows}` for the same
    withheld items -- what is still owed behind them, not what this mint
    dispatches.

    `bound_out`, when given, is filled `{dependent item id: {predecessor item
    ids}}` for every `depends_on_plan` edge (chunk or status form) resolved
    in-run: what `select_tranche` binds into one tranche unit.

    `landed_chunks_out`, when given, is filled `{<item>.<chunk>: "checkpoint-landed
    (<sha10>)"}` for each open plan chunk a checkpoint of this inventory's family
    landed: done for emission, minted nowhere, never holding a dependent.

    `done_unlanded_out`, when given, is filled `{<item>.<chunk>, or <item>: entry}` (the
    `done_unlanded.classify_done` shape plus `plan`/`chunk`) for each chunk whose newest family
    report reads DONE and that no checkpoint landed. Such a chunk mints no row. A `no-op` one is
    discharged (edges onto it dropped); a `land` one holds its transitive in-plan dependents, listed
    in `held_behind`. An item left with no rows is accounted for, and withheld when any entry is
    `land`. Runs only with an `inventory_path`.

    `accounting_out`, when given, is filled `{item id: reason}` for EVERY item
    that mints no row: routed out (its own disposition text, or `dependency X
    routed out`), closed-satisfied (its disposition text), coded under
    `skip_landed`, landed, or withheld. An item absent from it owns a minted row.

    `em_owed_out` is filled `{item id: [(row id, reason)]}` for each fully-withheld plan holding
    an EM-owed row; `stalled_by_out` `{item id: the withheld item it waits on}` for each item
    withheld behind another. Reporting only: neither changes what mints.
    """
    plan_cache: Dict[Path, Dict[str, dict]] = {}
    repairs: Dict[str, dict] = {}
    if inventory_path is not None:
        chunk_rows, repairs = _plan_chunk_repairs(
            chunk_rows, inventory_path, plan_cache, skip_landed
        )
    dep_kinds = _resolve_dep_kinds(chunk_rows)
    if accounting_out is not None:
        for row in chunk_rows:
            row_id = _strip_backtick(row["id"])
            if dep_kinds[row_id] == _DEP_KIND_LIVE:
                continue
            blocker = None
            if _raw_disposition_kind(row_id, row["disposition"]) == _DEP_KIND_LIVE:
                for dep_id in _split_id_list(row["deps"]):
                    dotted = _dotted_dep_parent(dep_id, dep_kinds)
                    if dep_kinds.get(dotted[0] if dotted else dep_id) == _DEP_KIND_ROUTED_OUT:
                        blocker = dotted[0] if dotted else dep_id
                        break
            accounting_out[row_id] = (
                f"dependency {blocker} routed out" if blocker else row["disposition"].strip()
            )
    if inventory_path is not None:
        for row in chunk_rows:
            row_id = _strip_backtick(row["id"])
            if dep_kinds[row_id] != _DEP_KIND_LIVE or not _strip_backtick(row["spec path"]):
                continue
            raw_rows = _plan_raw_rows_by_id(
                inventory_path, _strip_backtick(row["spec path"]), plan_cache
            )
            named = raw_rows.get(row_id) or raw_rows.get(_bare_plan_row_id(row_id))
            reason = _plan_row_skip_reason(named, skip_landed) if named is not None else None
            if reason is not None:
                dep_kinds[row_id] = _DEP_KIND_CLOSED_SATISFIED
                if skipped_out is not None and with_canonical_disposition(named).get("disposition") == "coded":
                    skipped_out.append(row_id)
                if accounting_out is not None:
                    accounting_out[row_id] = reason
    live: List[Tuple[str, Dict[str, str], List[str]]] = []
    writes_by_id: Dict[str, set] = {}
    writes_under_by_id: Dict[str, List[str]] = {}

    for row in chunk_rows:
        row_id = _strip_backtick(row["id"])
        if dep_kinds[row_id] != _DEP_KIND_LIVE:
            continue
        writes, writes_under = _split_footprint(row_id, row["footprint"])
        repair = repairs.get(row_id)
        if repair is not None:
            add_writes = [w for w in repair["writes"] if w not in writes]
            add_under = [w for w in repair["writes_under"] if w not in writes_under]
            writes = writes + add_writes
            writes_under = writes_under + add_under
            added_all = add_writes + add_under + repair["added_deps"]
            if added_all:
                warnings.warn(
                    f"chunk table row {row_id!r} repaired from its source plan "
                    f"chunk: added {added_all!r}",
                    stacklevel=2,
                )
        if not writes and not writes_under:
            raise FootprintUnreadableError(
                f"chunk table row {row_id!r} is LIVE ({row['disposition']!r}) "
                "but its footprint is empty -- an EM-run/no-write row does "
                "not belong in an emitted script (see module docstring's "
                "commit-C12 precedent)"
            )
        writes_by_id[row_id] = set(writes)
        writes_under_by_id[row_id] = writes_under
        live.append((row_id, row, writes))

    spine_cache: Dict[Path, object] = {}
    family_landed = _family_landed_map(chunk_rows, inventory_path)
    done_classes: Dict[str, dict] = {}
    if inventory_path is not None and live:
        done_classes, done_keys = _classify_done_unlanded(
            live, inventory_path, plan_cache, family_landed, writes_by_id, writes_under_by_id
        )
        # Trap: `landed` here is only a key set; read_spine still gets checkpoint-landed alone.
        in_run_map = _in_run_plan_chunks(
            live, inventory_path, plan_cache, {**family_landed, **dict.fromkeys(done_keys, "")}
        )
    else:
        in_run_map = _in_run_plan_chunks(live, inventory_path, plan_cache, family_landed)
    withheld_plan_chunks = _withheld_plan_chunks(inventory_path)
    withheld_items: Dict[str, str] = {}
    minted: List[dict] = []
    declared_order = _DeclaredOrder(minted)
    preceding_ids: set = set()
    #: Item id -> every minted id it expanded into (one entry for a
    #: non-plan-sourced item, N for a plan-sourced expansion) -- what an
    #: inter-item `deps` edge fans out onto, per row (coordinator-claude#72
    #: F25b: "a dependent plan's roots wait on every chunk of the plan it
    #: depends on").
    item_all_ids: Dict[str, List[str]] = {}
    #: Expanded item id -> {plan chunk id: minted id}; what a `<row>.<chunk>`
    #: dep resolves against. Absent for a non-expanded item.
    item_chunks: Dict[str, Dict[str, str]] = {}
    #: Expanded item id -> chunk ids whose plan row carries `depends_on_plan`.
    item_blocked: Dict[str, List[str]] = {}
    #: Minted id -> `_DONE_NOOP` | `_DONE_LAND` for a chunk (or one held behind it, or withheld by the inventory) that mints no row. `_DONE_LAND` makes a dotted dependent withheld.
    item_dropped: Dict[str, str] = {}

    for row_id, row, writes in live:
        spec_path = _strip_backtick(row["spec path"])
        summary = row["summary"].strip()
        verification = row["verification"].strip()
        complexity = row["complexity"].strip()
        fire_context = row.get("fire context", "").strip()

        explicit_dep_ids: set = set()
        dotted_targets: List[str] = []
        repair_added = set(repairs.get(row_id, {}).get("added_deps", []))
        withheld_dep: Optional[str] = None
        for dep_id in _split_id_list(row["deps"]):
            dotted = _dotted_dep_parent(dep_id, dep_kinds)
            dep_kind = dep_kinds.get(dotted[0] if dotted else dep_id, _DEP_KIND_UNKNOWN)
            if dep_kind == _DEP_KIND_CLOSED_SATISFIED:
                continue  # satisfied -- the dependency is already discharged
            if (dotted[0] if dotted else dep_id) in withheld_items:
                withheld_dep = dotted[0] if dotted else dep_id
                continue
            if dotted is not None:
                parent, chunk = dotted
                if parent not in item_all_ids:
                    raise DottedDependencyError(
                        f"chunk table row {row_id!r}: dep {dep_id!r} names "
                        f"row {parent!r}, which does not appear earlier in "
                        "the table as a minted row"
                    )
                if parent not in item_chunks:
                    raise DottedDependencyError(
                        f"chunk table row {row_id!r}: dep {dep_id!r} names a "
                        f"chunk of row {parent!r}, which did not expand into "
                        "a plan's chunks -- use the plain id"
                    )
                if chunk not in item_chunks[parent]:
                    raise DottedDependencyError(
                        f"chunk table row {row_id!r}: dep {dep_id!r}: row "
                        f"{parent!r} has no chunk {chunk!r} (expanded "
                        f"chunks: {sorted(item_chunks[parent])!r})"
                    )
                dropped = item_dropped.get(item_chunks[parent][chunk])
                if dropped == _DONE_LAND:
                    withheld_dep = dep_id
                elif dropped is None:
                    dotted_targets.append(item_chunks[parent][chunk])
                continue
            explicit_dep_ids.add(dep_id)
            if dep_id not in repair_added:
                for blocked in item_blocked.get(dep_id, []):
                    warnings.warn(
                        f"chunk table row {row_id!r} depends on whole row "
                        f"{dep_id!r}, whose chunk {blocked!r} is blocked on "
                        "another plan (depends_on_plan); use "
                        f"'{dep_id}.<chunk>' to depend on a specific chunk",
                        stacklevel=2,
                    )
        if withheld_dep is not None:
            withheld_items[row_id] = f"depends on withheld item {withheld_dep}"
            if stalled_by_out is not None:
                dotted_parent = _dotted_dep_parent(withheld_dep, dep_kinds)
                stalled_by_out[row_id] = dotted_parent[0] if dotted_parent else withheld_dep
            if withheld_rows_out is not None:
                withheld_rows_out[row_id] = _open_rows(inventory_path, spec_path, plan_cache)
            if accounting_out is not None:
                accounting_out[row_id] = withheld_items[row_id]
            continue

        # Every minted id an inter-item `deps` edge from this row must fan
        # out onto -- the WHOLE dependency item's chunk set, not just its
        # roots: a dependent's root(s) may consume any of its output.
        repair_gates = repairs.get(row_id, {}).get("gate_kinds", {})
        inter_item_targets: List[dict] = [
            {
                "chunk": target,
                "gate_kind": repair_gates.get(dep_id, "output-consumption-runtime"),
            }
            for dep_id in sorted(explicit_dep_ids)
            for target in item_all_ids.get(dep_id, [dep_id])
        ] + [
            {"chunk": target, "gate_kind": "output-consumption-runtime"}
            for target in dotted_targets
        ]

        sub_rows = (
            _plan_sub_rows(
                inventory_path, spec_path, spine_cache, frozenset(in_run_map), family_landed,
                keep_coded=frozenset(r.split(".", 1)[1] for r in review_rows if r.startswith(f"{row_id}.")),
            )
            if spec_path
            else None
        )
        if family_landed and landed_chunks_out is not None and spec_path and sub_rows is not None:
            raw_ids = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            if row_id not in raw_ids and _bare_plan_row_id(row_id) not in raw_ids:
                try:
                    plan_rel = (
                        _resolve_spec_plan_path(inventory_path, spec_path)
                        .resolve()
                        .relative_to(record_repo_root(inventory_path))
                        .as_posix()
                    )
                except ValueError:
                    plan_rel = ""
                for chunk, raw in raw_ids.items():
                    sha = family_landed.get((plan_rel, chunk))
                    if sha and with_canonical_disposition(raw).get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS:
                        landed_chunks_out[f"{row_id}.{chunk}"] = f"checkpoint-landed ({sha[:10]})"
        if isinstance(sub_rows, _LandedSpine):
            raw_ids = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            if row_id in raw_ids or _bare_plan_row_id(row_id) in raw_ids:
                sub_rows = None  # a single-chunk reference mints as before
            else:
                if landed_out is not None:
                    landed_out[row_id] = "no live rows (every plan chunk is closed)"
                if accounting_out is not None:
                    accounting_out[row_id] = "no live rows (every plan chunk is closed)"
                item_all_ids[row_id] = []
                continue
        if isinstance(sub_rows, _WithheldSpine):
            raw_ids = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            if row_id in raw_ids or _bare_plan_row_id(row_id) in raw_ids:
                sub_rows = None  # a single-chunk reference mints as before
            else:
                withheld_items[row_id] = f"plan spine fully withheld ({sub_rows.detail})"
                if em_owed_out is not None and sub_rows.owed:
                    em_owed_out[row_id] = list(sub_rows.owed)
                if withheld_rows_out is not None:
                    withheld_rows_out[row_id] = _open_rows(inventory_path, spec_path, plan_cache)
                if accounting_out is not None:
                    accounting_out[row_id] = withheld_items[row_id]
                continue
        if sub_rows:
            # An item id (or its plan-prefix-stripped form) that already
            # names ONE specific row in the target plan's spine -- checked
            # against EVERY row the plan declares, not just the dispatchable
            # subset `sub_rows` carries, so an `execution_mode: operator`
            # single-chunk reference (excluded from `read_spine`'s output)
            # still reads as one -- is the pre-existing single-chunk-
            # reference convention (`_plan_row_execution_mode`'s own bare-id
            # match): a scout hand-authored one Chunk-table row per plan
            # chunk, and that authoring intent must be left exactly as it
            # was, no expansion, just the single-row mint below. Only an
            # item id matching NO row in the plan at all is a whole-plan
            # reference to expand (coordinator-claude#72 F25b).
            bare_id = _bare_plan_row_id(row_id)
            raw_ids = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            if row_id in raw_ids or bare_id in raw_ids:
                sub_rows = None

        if sub_rows:
            # Plan-sourced expansion: this Chunk-table row's spec IS a plan
            # carrying its own `` ```yaml plan-tasks `` spine -- reuse that
            # spine's own dispatchable rows/depends_on graph verbatim,
            # namespaced `<item-id>.<chunk-id>` so ids can't collide across
            # items (coordinator-claude#72 F25b), rather than flattening the
            # whole plan into one agent.
            id_map = {r.id: f"{row_id}.{r.id}" for r in sub_rows}
            plan_raw_rows = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            entry_ids: List[str] = []
            done_here = {mid: done_classes[mid] for mid in id_map.values() if mid in done_classes}
            noop_ids = {mid for mid, e in done_here.items() if e["class"] == _DONE_NOOP}
            held_ids: set = set()
            for chunk_id, mid in id_map.items():
                if mid in done_here and done_here[mid]["class"] == _DONE_LAND:
                    blocked = transitive_dependents(sub_rows, {chunk_id})
                    done_here[mid]["held_behind"] = sorted(
                        id_map[c] for c in blocked if id_map[c] not in done_here
                    )
                    held_ids.update(done_here[mid]["held_behind"])
            if done_unlanded_out is not None:
                done_unlanded_out.update(done_here)
            review_minted = {mid for mid in id_map.values() if mid in review_rows}
            plan_refs = {row_id, Path(spec_path).stem, Path(spec_path).as_posix()}
            withheld_chunk_ids: set = set()
            for ref, withheld_chunk in withheld_plan_chunks:
                if ref.replace("\\", "/") not in plan_refs:
                    continue
                for chunk_id in _chunks_naming_member(id_map, withheld_chunk):
                    withheld_chunk_ids.add(id_map[chunk_id])
                    withheld_chunk_ids.update(
                        id_map[c] for c in transitive_dependents(sub_rows, {chunk_id})
                    )
            held_ids.update(withheld_chunk_ids - set(done_here))
            unminted = (set(done_here) | held_ids) - (review_minted - withheld_chunk_ids)
            for r in sub_rows:
                minted_id = id_map[r.id]
                if minted_id in unminted:
                    continue
                sub_depends_on = [
                    {
                        "chunk": id_map[edge.get("chunk")],
                        "gate_kind": edge.get("gate_kind") or "output-consumption-runtime",
                    }
                    for edge in r.depends_on
                    if isinstance(edge, dict)
                    and edge.get("chunk") in id_map
                    and id_map[edge.get("chunk")] not in noop_ids | unminted
                ]
                is_root = not sub_depends_on
                depends_on = list(sub_depends_on)
                if is_root:
                    # Only a root chunk gates on another plan's whole chunk
                    # set -- an interior chunk already orders after its own
                    # plan's predecessors, which order after the dependency
                    # transitively via those predecessors' own roots.
                    depends_on.extend(inter_item_targets)
                for plan_edge in (plan_raw_rows.get(r.id) or {}).get("depends_on_plan") or []:
                    edge_key = in_run_edge_key(plan_edge)
                    target = in_run_map.get(edge_key)
                    if target is None:
                        continue
                    if edge_key[1] == "*":
                        pred_item = target
                        targets = [
                            v for (p, c), v in in_run_map.items() if p == edge_key[0] and c != "*"
                        ]
                    else:
                        pred_item = target.split(".", 1)[0]
                        targets = [target]
                    if pred_item == row_id or not targets:
                        continue
                    if bound_out is not None:
                        bound_out.setdefault(row_id, set()).add(pred_item)
                    for chunk_target in targets:
                        if not any(e["chunk"] == chunk_target for e in depends_on):
                            depends_on.append(
                                {
                                    "chunk": chunk_target,
                                    "gate_kind": plan_edge.get("gate_kind")
                                    or "output-consumption-runtime",
                                }
                            )

                r_writes = r.writes if isinstance(r.writes, list) else []
                writes_set = set(r_writes)
                for earlier_id, earlier_writes in writes_by_id.items():
                    if earlier_id == minted_id or earlier_id.startswith(f"{row_id}."):
                        continue
                    if earlier_id not in preceding_ids:
                        continue
                    if any(edge["chunk"] == earlier_id for edge in depends_on):
                        continue
                    if writes_set & earlier_writes and not declared_order.orders_after(
                        earlier_id, minted_id
                    ):
                        depends_on.append(
                            {"chunk": earlier_id, "gate_kind": "output-consumption-runtime"}
                        )
                writes_by_id[minted_id] = writes_set

                entry: dict = {
                    "id": minted_id,
                    "title": r.title or summary,
                    "change_kind": r.change_kind or _infer_change_kind(r_writes),
                    "surface": (r_writes[0] if r_writes else r.surface) or summary,
                    # The leading `Spec: <plan> (<id>)` line is what emit's
                    # `_row_source_plan` keys `_rowPlan` on; without it a
                    # plan-scoped stop rule halts every plan in the run.
                    "body": (
                        f"Spec: {spec_path} ({minted_id})\n{r.body}"
                        + ("" if r.body.endswith("\n") or not fire_context else "\n")
                        + _fire_context_line(fire_context)
                        if r.body
                        else _row_body(
                            minted_id, spec_path, r.title or summary, verification, complexity, fire_context
                        )
                    ),
                    "writes": r_writes,
                }
                # The spine's read/prefix sets carry through verbatim: the
                # emit derives intra-plan read-after-write edges from
                # `consumes`, and the executor footprint from `writes_under`;
                # dropping either runs a consumer beside its producer.
                if r.reads:
                    entry["consumes"] = list(r.reads)
                if r.reads_at_head:
                    entry["reads_at_head"] = list(r.reads_at_head)
                if r.appends:
                    entry["appends"] = list(r.appends)
                if r.writes_under:
                    entry["writes_under"] = list(r.writes_under)
                _carry_memo_keys(entry, plan_raw_rows.get(r.id))
                if depends_on:
                    entry["depends_on"] = depends_on
                minted.append(entry)
                preceding_ids.add(minted_id)
                entry_ids.append(minted_id)

            if not entry_ids and done_here:
                _account_done_item(
                    row_id, list(done_here.values()), inventory_path, spec_path, plan_cache,
                    withheld_items, withheld_rows_out, accounting_out, landed_out,
                )
            if not entry_ids and withheld_chunk_ids and accounting_out is not None:
                accounting_out.setdefault(row_id, "every plan chunk withheld by the inventory")
            item_all_ids[row_id] = entry_ids
            item_chunks[row_id] = dict(id_map)
            item_dropped.update({mid: e["class"] for mid, e in done_here.items()})
            item_dropped.update(dict.fromkeys(held_ids, _DONE_LAND))
            plan_raw = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            item_blocked[row_id] = [
                chunk
                for chunk in id_map
                if (plan_raw.get(chunk) or {}).get("depends_on_plan")
            ]
            continue

        if _single_row_withheld(row_id, spec_path, withheld_plan_chunks):
            withheld_items[row_id] = "withheld by the inventory"
            if withheld_rows_out is not None:
                withheld_rows_out[row_id] = _open_rows(inventory_path, spec_path, plan_cache)
            if accounting_out is not None:
                accounting_out[row_id] = withheld_items[row_id]
            item_all_ids[row_id] = []
            continue

        done_entry = done_classes.get(row_id)
        if done_entry is not None:
            if done_unlanded_out is not None:
                done_unlanded_out[row_id] = done_entry
            _account_done_item(
                row_id, [done_entry], inventory_path, spec_path, plan_cache,
                withheld_items, withheld_rows_out, accounting_out, landed_out,
            )
            item_all_ids[row_id] = []
            continue

        # Plain, non-plan-sourced row: unchanged single-executor mint.
        depends_on = list(inter_item_targets)

        # Write-overlap edge, added on top where none exists: an EARLIER
        # live row (table order) whose writes intersect this row's writes
        # is a real scheduling dependency, not one already implied
        # "structurally" -- pathspec/wave_map sequencing is a separate
        # mechanism from the depends_on edges this spine carries, and
        # dropping the edge here left it invisible to any consumer that
        # reads depends_on directly (module docstring's `deps` section, as
        # amended). Every edge named by `deps`, plus this one, is kept --
        # none is dropped for overlap.
        for earlier_id, earlier_writes in writes_by_id.items():
            if earlier_id == row_id or earlier_id in explicit_dep_ids:
                continue
            if earlier_id not in preceding_ids:
                continue
            if any(edge["chunk"] == earlier_id for edge in depends_on):
                continue
            if set(writes) & earlier_writes and not declared_order.orders_after(
                earlier_id, row_id
            ):
                depends_on.append(
                    {"chunk": earlier_id, "gate_kind": "output-consumption-runtime"}
                )

        writes_under = writes_under_by_id[row_id]
        entry = {
            "id": row_id,
            "title": summary,
            "change_kind": _infer_change_kind(writes or writes_under),
            "surface": (writes or writes_under)[0],
            "body": _row_body(row_id, spec_path, summary, verification, complexity, fire_context),
            "writes": writes,
        }
        if writes_under:
            entry["writes_under"] = writes_under
        execution_mode = (
            _plan_row_execution_mode(inventory_path, spec_path, row_id, plan_cache)
            if spec_path
            else None
        )
        if execution_mode == "operator":
            entry["execution_mode"] = execution_mode
        deferred_until = repairs.get(row_id, {}).get("deferred_until")
        if deferred_until:
            entry["deferred_until"] = deferred_until
        if spec_path and inventory_path is not None:
            single_raw = _plan_raw_rows_by_id(inventory_path, spec_path, plan_cache)
            _carry_memo_keys(entry, single_raw.get(row_id) or single_raw.get(_bare_plan_row_id(row_id)))
        if depends_on:
            entry["depends_on"] = depends_on
        minted.append(entry)
        preceding_ids.add(row_id)
        item_all_ids[row_id] = [row_id]

    if withheld_out is not None:
        withheld_out.update(withheld_items)
    return minted


def _dump_rows(rows: List[dict]) -> str:
    """Delegate to the one spine dumper (`spine_dump.dump_spine_rows`)."""
    return dump_spine_rows(rows)


def _inherited_deliverable_id(inventory_path: Path, record_text: str) -> Optional[str]:
    """`deliverable_id` inherited from the Source baton -- never minted. See
    module docstring's `deliverable_id` section."""
    baton_ref = read_frontmatter_field(str(inventory_path), "source_baton")
    if not baton_ref:
        return None
    baton_path = Path(baton_ref)
    if not baton_path.is_absolute():
        baton_path = inventory_path.parent / baton_path
    deliverable_id = read_frontmatter_field(str(baton_path), "deliverable_id")
    return deliverable_id or None


def spine_path_for(inventory_path: Path, run_id: str) -> Path:
    """`<run-id>.spine.md`, beside the inventory record -- the naming prior
    art (`state/mise-inventory/*.spine.md`) already establishes."""
    return inventory_path.parent / f"{run_id}.spine.md"


class NothingUnlandedError(InventoryMintError):
    """`skip_landed` left no live row: every plan row the inventory names has landed."""


class InventoryPartError(InventoryMintError):
    """An inventory cannot be cut into parts: a cycle between plan items, no
    placeable item, or a single plan item whose part composes over the byte cap."""


def _row_item_ids(rows: List[dict], item_ids: List[str]) -> List[str]:
    """Each minted row's owning Chunk-table item: the longest item id equal to
    the row id or a `<item>.` prefix of it (plan-sourced expansion)."""
    ordered = sorted(item_ids, key=len, reverse=True)
    owners: List[str] = []
    for row in rows:
        rid = row["id"]
        owners.append(next(i for i in ordered if rid == i or rid.startswith(i + ".")))
    return owners


def part_run_id(run_id: str, index: int) -> str:
    """The run id of part ``index`` (1-based) of an over-cap inventory: the sole
    source of the ``-pN`` suffix on the part's spine run id and its script name."""
    return f"{run_id}-p{index}"


def part_script_name(run_id: str, index: int) -> str:
    """The script file name of part ``index``: its spine's run id plus the script suffix,
    so a part's spine, script and Workflow run label share one stem."""
    return f"{part_run_id(run_id, index)}.workflow.mjs"


# Trap: process-global slot; a value from an earlier call in-process outlives it.
_LAST_MINTED_SPINE: List[Path] = []


def last_minted_spine() -> Optional[Path]:
    """The spine path the latest `mint_spine` call in this process returned, else None."""
    return _LAST_MINTED_SPINE[-1] if _LAST_MINTED_SPINE else None


def inventory_family_base(inventory_path: Path) -> str:
    """The run id every tranche (`-tN`) and part (`-pN`) of one inventory hangs off."""
    run_id = read_frontmatter_field(str(inventory_path), "run_id") or inventory_path.stem
    return _TRANCHE_SUFFIX_RE.sub("", run_id)


def earlier_outputs(inventory_path: Path) -> Tuple[List[Path], List[Path]]:
    """`(derived, tranche_records)` of this inventory's run id beside the record.

    `derived` are the regenerable `.spine.md` / `.workflow.mjs` files of the base, its
    tranches and its parts; `tranche_records` are the `<base>-tN.md` inventory inputs.
    Only names that are exactly this run id plus those suffixes match."""
    base = re.escape(inventory_family_base(inventory_path))
    derived_re = re.compile(rf"^{base}(-t\d+)?(-p\d+)?\.(spine\.md|spine\.workflow\.mjs|workflow\.mjs)$")
    record_re = re.compile(rf"^{base}-t\d+\.md$")
    derived: List[Path] = []
    records: List[Path] = []
    for child in sorted(inventory_path.parent.iterdir()):
        if derived_re.match(child.name):
            derived.append(child)
        elif record_re.match(child.name):
            records.append(child)
    return derived, records


def _order_part_items(
    rows: List[dict], owners: List[str], items: List[str], item_ids: List[str]
) -> Tuple[List[str], Dict[str, str]]:
    """`(order, excluded)` for the whole-set cut: `order` is the cuttable plan items with every
    in-set predecessor ahead of its dependent (stable on table order); `excluded` is
    `{item: reason}` for an item waiting on a chunk no row emits, and on the transitive
    dependents of one. A cycle between items raises `InventoryPartError`."""
    owner_of = {row["id"]: o for row, o in zip(rows, owners)}
    prereqs: Dict[str, set] = {item: set() for item in items}
    excluded: Dict[str, str] = {}
    for row, owner in zip(rows, owners):
        for edge in row.get("depends_on", []):
            chunk = edge["chunk"]
            target = owner_of.get(chunk)
            if target is None:
                waits_on = _unemitted_chunk_item(chunk, item_ids)
                if waits_on is not None and waits_on != owner:
                    excluded.setdefault(owner, f"waits on {chunk}, which no row emits")
            elif target != owner:
                prereqs[owner].add(target)
    grew = True
    while grew:
        grew = False
        for item in items:
            blocker = next((p for p in sorted(prereqs[item]) if p in excluded), None)
            if item not in excluded and blocker is not None:
                excluded[item] = f"depends on withheld item {blocker}"
                grew = True
    order: List[str] = []
    placed: set = set()
    pending = [i for i in items if i not in excluded]
    while pending:
        ready = next((i for i in pending if prereqs[i] <= placed), None)
        if ready is None:
            raise InventoryPartError(
                "plan items depend on each other in a cycle: " + ", ".join(pending)
            )
        pending.remove(ready)
        order.append(ready)
        placed.add(ready)
    return order, excluded


def _order_part_rows(
    rows: List[dict], row_ids: List[str], item_ids: List[str]
) -> Tuple[List[str], Dict[str, str]]:
    """`(order, excluded)` of the row-level cut: `_order_part_items` with each row its own
    unit. A later row writing a path an earlier row writes is ordered after it, unless a
    declared dependency makes that a cycle, in which case the declared edges alone order."""
    items = list(row_ids)
    last_writer: Dict[str, str] = {}
    shared: List[dict] = []
    for row in rows:
        edges = list(row.get("depends_on", []))
        have = {e["chunk"] for e in edges}
        for path in row.get("writes", []) or []:
            prior = last_writer.get(path)
            if prior is not None and prior != row["id"] and prior not in have:
                edges.append({"chunk": prior})
                have.add(prior)
            last_writer[path] = row["id"]
        shared.append({**row, "depends_on": edges})
    try:
        return _order_part_items(shared, row_ids, items, item_ids)
    except InventoryPartError:
        return _order_part_items(rows, row_ids, items, item_ids)


def select_part(
    rows: List[dict],
    item_ids: List[str],
    index: int,
    count: int,
    excluded_out: Optional[Dict[str, str]] = None,
    by_row: bool = False,
    count_out: Optional[List[int]] = None,
) -> List[dict]:
    """The rows of part `index` (1-based) of `count`: whole plan items ordered so
    every in-set predecessor sits in the same or an EARLIER part, balanced by row
    count. An edge onto a row in an earlier part is dropped (the part's wave
    commit discharges it before this part runs). Items waiting on a chunk no row
    emits, and their dependents, are in no part and land in `excluded_out`. Only
    a cycle between plan items raises `InventoryPartError`.

    `by_row` cuts a plan item's own rows apart: each row is its own unit, in
    dependency order, and rows writing one path keep table order when no
    declared dependency forbids it. `excluded_out` stays keyed by plan item."""
    item_owners = _row_item_ids(rows, item_ids)
    if by_row:
        owners = [row["id"] for row in rows]
        order, excluded_rows = _order_part_rows(rows, owners, item_ids)
        excluded = {}
        for owner, item in zip(owners, item_owners):
            if owner in excluded_rows:
                excluded.setdefault(item, excluded_rows[owner])
    else:
        owners = item_owners
        items = list(dict.fromkeys(owners))
        order, excluded = _order_part_items(rows, owners, items, item_ids)
    if excluded_out is not None:
        excluded_out.update(excluded)
    if not order:
        raise InventoryPartError("no plan item is placeable into a part")
    count = min(count, len(order))
    if count_out is not None:
        count_out.append(count)
    size = {item: owners.count(item) for item in order}
    total = sum(size.values())
    part_of_item: Dict[str, int] = {}
    seen = 0
    prev = 0
    for position, item in enumerate(order):
        part = min(count, int((seen + size[item] / 2) / total * count) + 1)
        # Never leave a part empty: step at most one part per item, and reserve
        # one item for each part still ahead.
        part = max(min(part, prev + 1), count - (len(order) - 1 - position), prev)
        part_of_item[item] = prev = part
        seen += size[item]
    part_of_row = {row["id"]: part_of_item[o] for row, o in zip(rows, owners) if o in part_of_item}
    selected: List[dict] = []
    for row in rows:
        if part_of_row.get(row["id"]) != index:
            continue
        kept = []
        for edge in row.get("depends_on", []):
            target_part = part_of_row.get(edge["chunk"])
            if target_part is None or target_part == index:
                kept.append(edge)
        entry = dict(row)
        entry.pop("depends_on", None)
        if kept:
            entry["depends_on"] = kept
        selected.append(entry)
    if not selected:
        raise InventoryPartError(f"part {index} of {count} holds no rows")
    return selected


def _shared_path_groups(
    rows: List[dict], owners: List[str], items: List[str]
) -> Tuple[List[List[str]], Dict[str, str]]:
    """Plan items partitioned into groups that write one path (table order).

    A path every writer only lists under `appends:` joins nothing: appenders
    commute, so a hub file never glues plans together. A `writes_under` prefix
    covering a path makes that path an ordinary write. The second return value
    names one shared path per multi-item group (its first member's key).
    """
    from coordinator_core.ops.dispatch_emit.wave_map import _is_ancestor, _normalize_path as _norm

    def _normalize_path(path: str) -> str:
        return _norm(path.replace("\\", "/"))

    in_place: set = set()
    appended: set = set()
    prefixes: set = set()
    for row in rows:
        declared = {_normalize_path(p) for p in row.get("appends", ())}
        for path in row.get("writes", ()):
            norm = _normalize_path(path)
            (appended if norm in declared else in_place).add(norm)
        prefixes.update(_normalize_path(p) for p in row.get("writes_under", ()))
    exempt = {
        path
        for path in appended - in_place
        if not any(path == pre or _is_ancestor(pre, path) for pre in prefixes)
    }
    paths_of: Dict[str, set] = {item: set() for item in items}
    under_of: Dict[str, set] = {item: set() for item in items}
    for row, owner in zip(rows, owners):
        paths_of[owner].update(_normalize_path(p) for p in row.get("writes", ()))
        under_of[owner].update(_normalize_path(p) for p in row.get("writes_under", ()))
    parent = {item: item for item in items}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    first_path: Dict[str, str] = {}
    by_path: Dict[str, str] = {}
    for item in items:
        for path in sorted(paths_of[item] - exempt):
            other = by_path.setdefault(path, item)
            if other != item:
                parent[find(item)] = find(other)
                first_path.setdefault(other, path)
                first_path.setdefault(item, path)
    for item in items:
        for pre in under_of[item]:
            for other in items:
                if other == item:
                    continue
                hit = next(
                    (
                        q
                        for q in (paths_of[other] - exempt) | under_of[other]
                        if q == pre or _is_ancestor(pre, q) or _is_ancestor(q, pre)
                    ),
                    None,
                )
                if hit is not None:
                    parent[find(item)] = find(other)
                    first_path.setdefault(item, pre)
                    first_path.setdefault(other, pre)
    grouped: Dict[str, List[str]] = {}
    for item in items:
        grouped.setdefault(find(item), []).append(item)
    groups = list(grouped.values())
    shared = {
        g[0]: next((first_path[i] for i in g if i in first_path), "") for g in groups if len(g) > 1
    }
    return groups, shared


def _merge_unit_cycles(
    units: List[Tuple[List[str], str]],
    size: Dict[str, int],
    prereqs: Dict[str, set],
    row_budget: int,
    unmerged: Optional[Dict[str, set]] = None,
) -> List[Tuple[List[str], str]]:
    """Units whose prerequisites run in a cycle, as one unit, in table order.
    A prerequisite listed in `unmerged` (an edge onto a chunk no row owns) never
    closes a cycle: it holds the dependent but merges nothing.

    A unit is admitted only once every prerequisite outside it is taken, so two
    shared-path groups each holding the other's prerequisite were never admitted
    at any budget. The plans themselves are ordered; only the grouping cycles.
    A merged unit that fits is taken whole (the emitter orders writers within a
    tranche); one over the budget is split into single plans, which place by
    their own prerequisites across sequential tranches."""
    unit_of = {i: n for n, (group, _) in enumerate(units) for i in group}
    succ = [
        sorted(
            {unit_of[p] for i in group for p in prereqs[i] - (unmerged or {}).get(i, set()) if p in unit_of}
            - {n}
        )
        for n, (group, _) in enumerate(units)
    ]
    index: Dict[int, int] = {}
    low: Dict[int, int] = {}
    stack: List[int] = []
    on_stack: set = set()
    comps: List[List[int]] = []
    for root in range(len(units)):
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            node, edge = work.pop()
            if edge == 0:
                index[node] = low[node] = len(index)
                stack.append(node)
                on_stack.add(node)
            if edge < len(succ[node]):
                work.append((node, edge + 1))
                nxt = succ[node][edge]
                if nxt not in index:
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            if low[node] == index[node]:
                comp = []
                while True:
                    top = stack.pop()
                    on_stack.discard(top)
                    comp.append(top)
                    if top == node:
                        break
                comps.append(sorted(comp))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    merged: Dict[int, Tuple[List[str], str]] = {}
    for comp in comps:
        if len(comp) == 1:
            merged[comp[0]] = units[comp[0]]
            continue
        members = [i for n in comp for i in units[n][0]]
        label = f"plans {', '.join(members)} hold each other's prerequisites across shared-path groups; "
        if sum(size[i] for i in members) <= row_budget:
            merged[comp[0]] = (members, label)
        else:
            for k, i in enumerate(members):
                merged[(comp[0], k)] = ([i], label + "split across tranches; ")
    return [merged[k] for k in sorted(merged, key=lambda k: k if isinstance(k, tuple) else (k, -1))]


def _pick_groups(
    groups: List[List[str]],
    size: Dict[str, int],
    prereqs: Dict[str, set],
    shared: Dict[str, str],
    row_budget: int,
    binding: Optional[Dict[str, str]] = None,
    unmerged: Optional[Dict[str, set]] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Greedy fill in table order: `(taken items, {item: why deferred})`. A
    group is taken only when every prerequisite outside it is already taken,
    and only if all of it fits; passes repeat so a group whose prerequisite
    sits later in the table still lands.

    A multi-plan group (shared-path, depends_on_plan-bound, or both) with a
    member whose own outside prerequisite is untaken, while another member is
    unblocked, splits into single plans: the blocked member defers and the
    rest are taken. A bound member's in-group predecessor is already one of
    its `prereqs`, so a split member lands only after that predecessor.

    A shared-path group over the budget is exploded into single-plan units,
    packed plan-by-plan in dependency order across sequential tranches. That is
    safe because tranches fire strictly in sequence: two writers of one path in
    different tranches never overlap, edge or no edge, and writers that land in
    the same tranche are ordered or withheld by the emitter. Only a single plan
    whose own rows exceed the budget can never be placed."""
    units: List[Tuple[List[str], str]] = []
    splittable: set = set()
    for group in groups:
        total = sum(size[i] for i in group)
        label = ""
        if len(group) > 1:
            note = next((binding[i] for i in group if binding and i in binding), "")
            if shared.get(group[0]):
                label = f"plans {', '.join(group)} write the same path {shared[group[0]]}; "
                if note:
                    label += f"bound by depends_on_plan {note}; "
            else:
                label = f"plans {', '.join(group)} are bound by depends_on_plan {note}".rstrip() + "; "
            splittable.add(id(group))
        if len(group) > 1 and total > row_budget:
            units.extend(
                ([i], f"{label}{total} rows exceed row_budget {row_budget}, split across tranches; ")
                for i in group
            )
        else:
            units.append((group, label))
    units = _merge_unit_cycles(units, size, prereqs, row_budget, unmerged)
    taken: List[str] = []
    used = 0
    undecided = list(units)
    reasons: Dict[str, str] = {}
    progress = True
    while progress:
        progress = False
        for unit in list(undecided):
            group, label = unit
            members = set(group)
            external = set().union(*(prereqs[i] for i in group)) - members
            blocking = sorted(p for p in external if p not in taken)
            total = sum(size[i] for i in group)
            if blocking and id(group) in splittable and any(
                not (prereqs[i] - members) - set(taken) for i in group
            ):
                # The blocked members defer alone; unblocked ones are taken.
                at = undecided.index(unit)
                undecided[at : at + 1] = [
                    ([i], f"{label}split so blocked members defer alone; ") for i in group
                ]
                progress = True
                continue
            if blocking:
                why = f"{label}prerequisite {', '.join(blocking)} not in this tranche"
            elif total > row_budget:
                why = f"{label}{total} rows exceed row_budget {row_budget} alone"
                undecided.remove(unit)
            elif used + total > row_budget:
                why = f"{label}{total} rows do not fit the remaining {row_budget - used} of row_budget {row_budget}"
            else:
                taken.extend(group)
                used += total
                undecided.remove(unit)
                progress = True
                continue
            for i in group:
                reasons[i] = why
    for group, _ in undecided:
        for i in group:
            reasons.setdefault(i, "prerequisite not in this tranche")
    return taken, {i: r for i, r in reasons.items() if i not in taken}


def _bind_groups(
    groups: List[List[str]], shared: Dict[str, str], bound: Dict[str, set]
) -> Tuple[List[List[str]], Dict[str, str], Dict[str, str]]:
    """`groups` with each bound dependent/predecessor pair merged into one
    group (first-appearance table order inside and across groups). A merged
    group's first member keys its shared path in `shared` and, when a binding
    joined it, the binding's text in the third return value."""
    index = {i: n for n, g in enumerate(groups) for i in g}
    parent = list(range(len(groups)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    reason: Dict[int, str] = {}
    for dependent, preds in bound.items():
        for pred in preds:
            if dependent in index and pred in index:
                a, b = find(index[dependent]), find(index[pred])
                if a != b:
                    lo, hi = min(a, b), max(a, b)
                    parent[hi] = lo
                    reason.setdefault(lo, f"{pred} (depends_on_plan of {dependent})")
    merged: Dict[int, List[str]] = {}
    for n, g in enumerate(groups):
        merged.setdefault(find(n), []).extend(g)
    out: List[List[str]] = []
    out_shared: Dict[str, str] = {}
    binding: Dict[str, str] = {}
    for root in sorted(merged):
        members = merged[root]
        out.append(members)
        if len(members) > 1:
            path = next((shared[g[0]] for g in groups if g[0] in shared and g[0] in members), "")
            out_shared[members[0]] = path
            if root in reason:
                binding[members[0]] = reason[root]
    return out, out_shared, binding


def _edge_prerequisite_item(
    chunk: str, owner_of: Dict[str, str], item_ids: List[str]
) -> Optional[str]:
    """The inventory item a `depends_on` edge waits on. A chunk some minted row
    owns names its owner. A chunk no row owns but whose `<item>.` prefix is an
    inventory item (the item's chunk was withheld or not emitted) names that
    item, which then defers the dependent. Any other chunk is `None`: left for
    `read_spine` to refuse as unresolvable."""
    owner = owner_of.get(chunk)
    if owner is not None:
        return owner
    return _unemitted_chunk_item(chunk, item_ids)


def _unemitted_chunk_item(chunk: str, item_ids: List[str]) -> Optional[str]:
    """The inventory item named by `chunk`'s `<item>.` prefix, else `None`. For a
    chunk no minted row owns, the chunk is not in the emitted set even when its
    item is: such an edge defers the dependent rather than reaching `read_spine`."""
    item = chunk.split(".", 1)[0] if "." in chunk else None
    return item if item in item_ids else None


def _nothing_taken_message(
    groups: List[List[str]],
    size: Dict[str, int],
    prereqs: Dict[str, set],
    deferred: Dict[str, str],
    row_budget: int,
    reasons: Dict[str, str],
) -> str:
    """The refusal when `_pick_groups` takes nothing: each deferred group with
    its row count after binding, then each member's size and the prerequisite
    or reason holding it (a prerequisite with no minted rows carries why)."""
    lines = [f"no plan item is dispatchable at row_budget {row_budget}; every group is deferred:"]
    for group in groups:
        lines.append(f"  group {', '.join(group)} ({sum(size[i] for i in group)} rows after binding)")
        for item in group:
            why = deferred.get(item, "prerequisite not in this tranche").rsplit("; ", 1)[-1]
            absent = sorted(p for p in prereqs[item] - set(group) if p not in size and p in reasons)
            if absent:
                why += " [" + "; ".join(f"{p}: {reasons[p]}" for p in absent) + "]"
            lines.append(f"    {item} ({size[item]} rows): {why}")
    lines.append("raise --row-budget only for a group over it; otherwise land or release the named prerequisite")
    return "\n".join(lines)


def select_tranche(
    rows: List[dict],
    item_ids: List[str],
    row_budget: int,
    withheld: Optional[Dict[str, str]] = None,
    dispositions: Optional[Dict[str, str]] = None,
    landed: Optional[Dict[str, str]] = None,
    withheld_rows: Optional[Dict[str, int]] = None,
    reasons: Optional[Dict[str, str]] = None,
    bound: Optional[Dict[str, set]] = None,
    em_owed: Optional[List[dict]] = None,
    held: Optional[Dict[str, str]] = None,
) -> Tuple[List[dict], dict]:
    """The next tranche of `rows`: whole plan items, in table order, whose
    rows sum to <= `row_budget`, plus a report `{"row_budget", "rows",
    "plans", "deferred": [{"plan", "rows", "reason"}], "skipped": [{"plan",
    "reason"}], "remaining": {"passes_remaining", "rows_remaining"}}`.

    An item is taken only when every item it has an edge onto is already in
    the tranche; an edge onto a landed item was dropped at mint (and a
    `depends_on_plan` predecessor already `coded` never withholds a row), so
    what remains is a live prerequisite. Items whose rows write one path
    (`_shared_path_groups`) are taken or deferred together while the group
    fits the budget; an oversize group is split plan-by-plan across sequential
    tranches (`_pick_groups`). `bound` (`{dependent: {predecessors}}`, mint's
    `bound_out`) joins an item with each in-run `depends_on_plan` predecessor
    into one such unit, so the emitter orders the dependent in a later wave of
    the same tranche. Only a single plan over the budget is
    `unplaceable`. A plan is never split; later
    items that fit are still taken. Every table item with no minted rows
    (withheld, routed out, closed, fully landed) is `skipped`, never counted;
    `reasons` (mint's `accounting_out`) names why. `remaining`
    simulates further tranches at the same budget over the deferred set,
    assuming each lands; withheld plans cannot be simulated (they unblock only
    when a predecessor lands) and are counted in `withheld_not_counted`.
    `held` (`{row id: reason}`, the family's last tranche hold) takes every item
    whose rows are all held out of the budget as an untaken prerequisite: its
    dependents defer naming the hold. When the pass would take only held items,
    the report carries `stall: {"rows", "held_by"}`, no rows are selected and
    `passes_remaining` is 0.
    Raises `InventoryTooLargeError` when nothing fits and nothing is held.
    """
    owners = _row_item_ids(rows, item_ids)
    items: List[str] = list(dict.fromkeys(owners))
    size = {item: owners.count(item) for item in items}
    owner_of = {row["id"]: o for row, o in zip(rows, owners)}
    prereqs: Dict[str, set] = {item: set() for item in items}
    emitted_edge: Dict[str, set] = {item: set() for item in items}
    unemitted_edge: Dict[str, set] = {item: set() for item in items}
    for row, owner in zip(rows, owners):
        for edge in row.get("depends_on", []):
            chunk = edge["chunk"]
            target = _edge_prerequisite_item(chunk, owner_of, item_ids)
            if target is None or target == owner:
                continue
            prereqs[owner].add(target)
            if chunk in owner_of:
                emitted_edge[owner].add(target)
            else:
                # The chunk is in no emitted row: the dependent waits on it, and a
                # `depends_on_plan` binding onto its item would place both together.
                prereqs[owner].add(chunk)
                unemitted_edge[owner].add(target)
    groups, shared = _shared_path_groups(rows, owners, items)
    binding: Dict[str, str] = {}
    if bound:
        bound = {
            dep: preds - (unemitted_edge.get(dep, set()) - emitted_edge.get(dep, set()))
            for dep, preds in bound.items()
        }
        groups, shared, binding = _bind_groups(groups, shared, bound)
    unmerged = {i: unemitted_edge[i] - emitted_edge[i] for i in items}
    held_by_item: Dict[str, str] = {}
    if held:
        held_ids = set(held)
        for item in items:
            ids = [r["id"] for r, o in zip(rows, owners) if o == item]
            if ids and all(i in held_ids for i in ids):
                held_by_item[item] = held[ids[0]]
    if held_by_item:
        for dep, preds in (bound or {}).items():
            if dep in prereqs:
                prereqs[dep] |= preds & set(held_by_item)
        held_groups, shared_full, binding_full = groups, shared, binding
        groups, shared, binding = [], {}, {}
        for old in held_groups:
            kept = [i for i in old if i not in held_by_item]
            if not kept:
                continue
            groups.append(kept)
            if old[0] in shared_full:
                shared[kept[0]] = shared_full[old[0]]
            if old[0] in binding_full:
                binding[kept[0]] = binding_full[old[0]]
    taken, deferred = _pick_groups(groups, size, prereqs, shared, row_budget, binding, unmerged)
    stall: Optional[dict] = None
    if not taken:
        if held_by_item:
            would_take, _ = _pick_groups(held_groups, size, prereqs, shared_full, row_budget, binding_full, unmerged)
            stalled = {i for i in would_take if i in held_by_item}
            if stalled:
                stall_rows = [r["id"] for r, o in zip(rows, owners) if o in stalled]
                stall = {"rows": stall_rows, "held_by": {r: held[r] for r in stall_rows}}
        if stall is None:
            raise InventoryTooLargeError(
                _nothing_taken_message(groups, size, prereqs, deferred, row_budget, reasons or {})
            )
    for item, reason in held_by_item.items():
        deferred[item] = f"held by the family's last tranche: {reason}"
    for item in items:
        on_hold = sorted(p for p in prereqs[item] if p in held_by_item)
        if on_hold and item in deferred:
            deferred[item] += "; waits on held " + ", ".join(f"{p} ({held_by_item[p]})" for p in on_hold)
    taken_set = set(taken)
    left = [i for i in items if i not in taken_set]
    passes = 0
    pending = set() if stall else set(left)
    while pending:
        sub_groups = [[i for i in g if i in pending] for g in groups]
        sub_groups = [g for g in sub_groups if g]
        sub_prereqs = {i: prereqs[i] & pending for i in pending}
        got, _ = _pick_groups(sub_groups, size, sub_prereqs, shared, row_budget, binding, unmerged)
        if not got:
            break
        pending -= set(got)
        passes += 1
    remaining = {"passes_remaining": passes, "rows_remaining": sum(size[i] for i in left)}
    if pending:
        stuck = [i for i in left if i in pending]
        remaining["unplaceable"] = [i for i in stuck if size[i] > row_budget]
        blocked = [i for i in stuck if size[i] <= row_budget]
        if blocked:
            remaining["blocked_by_unplaceable"] = blocked
    if withheld:
        # Not in `rows_remaining`: they are not dispatchable until a
        # predecessor lands, but they are owed -- a zero there is not done.
        remaining["withheld_not_counted"] = len(withheld)
        remaining["rows_waiting_on_predecessors"] = sum((withheld_rows or {}).get(i, 0) for i in withheld)
        remaining["waiting_on_predecessors"] = [
            {"plan": i, "rows": (withheld_rows or {}).get(i), "reason": r} for i, r in withheld.items()
        ]
    present = set(items)
    skipped = [
        {
            "plan": item,
            "reason": (withheld or {}).get(item)
            or (landed or {}).get(item)
            or f"no live rows ({(reasons or {}).get(item) or (dispositions or {}).get(item, 'none minted')})",
        }
        for item in dict.fromkeys(item_ids)
        if item not in present
    ]
    selected = [row for row, owner in zip(rows, owners) if owner in taken_set]
    report = {
        "row_budget": row_budget,
        "rows": len(selected),
        "plans": [i for i in items if i in taken_set],
        "deferred": [
            {"plan": item, "rows": size[item], "reason": deferred[item]} for item in left
        ],
        "skipped": skipped,
        "remaining": remaining,
    }
    if em_owed:
        report["em_owed"] = em_owed
    if stall:
        report["stall"] = stall
    return selected, report


_HOLD_RECEIPT_RE = r"^{base}(?:-t(\d+))?(?:-p\d+)?\.workflow\.mjs\.emitted\.json$"


def family_hold(inventory_path: Path) -> Dict[str, str]:
    """`{row id: reason}` the newest tranche receipt of this inventory's family holds
    (`hold.rows` / `hold.reason`), else `{}`. One directory listing and one file read."""
    pattern = re.compile(_HOLD_RECEIPT_RE.format(base=re.escape(inventory_family_base(inventory_path))))
    newest: Optional[Tuple[Tuple[int, float], Path]] = None
    try:
        for child in inventory_path.parent.iterdir():
            match = pattern.match(child.name)
            if match:
                try:
                    key = (int(match.group(1) or 0), child.stat().st_mtime)
                except OSError:
                    continue
                if newest is None or key > newest[0]:
                    newest = (key, child)
    except OSError:
        return {}
    if newest is None:
        return {}
    try:
        hold = json.loads(newest[1].read_text(encoding="utf-8")).get("hold")
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(hold, dict):
        return {}
    rows = hold.get("rows")
    reason = str(hold.get("reason") or "held")
    return {str(r): reason for r in rows} if isinstance(rows, list) else {}


_TRANCHE_SUFFIX_RE = re.compile(r"-t\d+$")


def _tranche_inventory(
    path: Path, text: str, chunk_rows: List[Dict[str, str]], keep: set, run_id: str
) -> Tuple[Path, str, str]:
    """`(path, text, run_id)` of the next unused `<base>-t<N>.md` tranche record:
    `text` with `run_id`/`start_sha` rewritten and the Chunk-table rows of live
    items outside `keep` dropped (closed rows stay: a kept row's dep may name them)."""
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.git.repo_root import _walk_for_repo

    base_stem = _TRANCHE_SUFFIX_RE.sub("", path.stem)
    base_run = _TRANCHE_SUFFIX_RE.sub("", run_id)
    n = next_tranche_number(path.parent, base_stem, base_run)
    new_run = f"{base_run}-t{n}"
    drop = {
        _strip_backtick(r["id"])
        for r in chunk_rows
        if _is_live_disposition(r["disposition"]) and _strip_backtick(r["id"]) not in keep
    }
    lines = text.splitlines(keepends=True)
    heading = _CHUNK_TABLE_HEADING_RE.search(text)
    table_start = text.count("\n", 0, heading.start()) if heading else len(lines)
    table_end = next(
        (i for i in range(table_start + 1, len(lines)) if _NEXT_HEADING_RE.match(lines[i])),
        len(lines),
    )
    try:
        found = _walk_for_repo(path.resolve().parent)
        sha = (head_sha(found[1]) if found else None) or "HEAD"
    except OSError:
        sha = "HEAD"
    out: List[str] = []
    pipe_lines = 0
    in_front = bool(lines) and lines[0].strip() == "---"
    wrote_sha = wrote_run = False
    for idx, line in enumerate(lines):
        if in_front and idx > 0:
            if line.strip() == "---":
                if not wrote_run:
                    out.append(f"run_id: {new_run}\n")
                if not wrote_sha:
                    out.append(f"start_sha: {sha}\n")
                in_front = False
            elif line.startswith("run_id:"):
                line = f"run_id: {new_run}\n"
                wrote_run = True
            elif line.startswith("start_sha:"):
                line = f"start_sha: {sha}\n"
                wrote_sha = True
        elif table_start < idx < table_end and line.strip().startswith("|"):
            pipe_lines += 1
            if pipe_lines >= 3 and _strip_backtick(chunk_rows[pipe_lines - 3]["id"]) in drop:
                continue
        out.append(line)
    return path.parent / f"{base_stem}-t{n}.md", "".join(out), new_run


def mint_spine(
    inventory_path: str,
    max_rows: Optional[int] = None,
    part: Optional[Tuple[int, ...]] = None,
    skip_landed: bool = False,
    skipped_out: Optional[List[str]] = None,
    row_budget: Optional[int] = None,
    tranche_out: Optional[dict] = None,
    withheld_out: Optional[Dict[str, str]] = None,
    tranche_inventory_out: Optional[dict] = None,
    part_items_out: Optional[List[str]] = None,
    accounting_out: Optional[Dict[str, str]] = None,
    done_unlanded_out: Optional[Dict[str, dict]] = None,
    review_rows: frozenset = frozenset(),
) -> Tuple[str, Path]:
    """The `--inventory` mint leg's one entry point.

    Reads `inventory_path` (a mise-inventory record), derives a
    schema-valid plan-tasks spine from its `## Chunk table`, and returns
    `(spine_markdown_text, spine_output_path)` -- text only, no write (see
    module docstring's negative-spec).

    `row_budget` switches to tranche mode (`select_tranche`): the spine holds
    the next whole plans fitting the budget, the rest are reported deferred
    through `tranche_out`, and `max_rows` no longer refuses. `withheld_out`
    receives `{item id: reason}` for plans left out as fully withheld.
    In tranche mode `tranche_inventory_out` receives `{"path", "text"}` of the
    tranche's own inventory record (`_tranche_inventory`); the caller writes it,
    and the returned spine path sits beside it under the tranche run id.
    `accounting_out` receives `{item id: reason}` for every Chunk-table item the
    returned spine holds no row for (mint, tranche deferral, other parts); an
    item absent from it owns a row in the spine. `done_unlanded_out` receives mint_rows'
    DONE-unlanded entries (see `mint_rows`).

    Raises `ChunkTableAbsentError` / `ChunkTableMalformedError` /
    `FootprintUnreadableError` -- see their docstrings. An unreadable
    `inventory_path` itself raises `OSError`, uncaught -- the same
    fail-loud contract every other read in this pipeline (`spine_read.py`,
    `emit.py`) already keeps.
    """
    path = Path(inventory_path)
    text = path.read_text(encoding="utf-8")

    run_id = read_frontmatter_field(str(path), "run_id") or path.stem
    deliverable_id = _inherited_deliverable_id(path, text)

    chunk_rows = parse_chunk_table(text)
    landed: Dict[str, str] = {}
    withheld_rows: Dict[str, int] = {}
    ledger: Dict[str, str] = {}
    bound: Dict[str, set] = {}
    owed_holds: Dict[str, List[Tuple[str, str]]] = {}
    stalled_by: Dict[str, str] = {}
    rows = mint_rows(
        chunk_rows,
        inventory_path=path,
        skip_landed=skip_landed,
        skipped_out=skipped_out,
        withheld_out=withheld_out,
        landed_out=landed,
        withheld_rows_out=withheld_rows,
        accounting_out=ledger,
        bound_out=bound,
        done_unlanded_out=done_unlanded_out,
        review_rows=review_rows,
        em_owed_out=owed_holds,
        stalled_by_out=stalled_by,
    )
    if accounting_out is not None:
        accounting_out.update(ledger)
    if skip_landed and not rows:
        raise NothingUnlandedError(f"inventory {path.name}: every row has already landed")
    if row_budget is not None:
        if not rows:
            raise NothingUnlandedError(f"inventory {path.name}: no dispatchable rows to tranche")
        rows, report = select_tranche(
            rows,
            [_strip_backtick(r["id"]) for r in chunk_rows],
            row_budget,
            withheld=withheld_out,
            landed=landed,
            dispositions={_strip_backtick(r["id"]): r["disposition"] for r in chunk_rows},
            withheld_rows=withheld_rows,
            reasons=ledger,
            bound=bound,
            em_owed=em_owed_report(owed_holds, stalled_by, [_strip_backtick(r["id"]) for r in chunk_rows]),
            held=family_hold(path),
        )
        if accounting_out is not None:
            for entry in report["deferred"]:
                accounting_out[entry["plan"]] = f"deferred to a later tranche: {entry['reason']}"
        planned = set(report["plans"])
        binding = any(
            _is_live_disposition(r["disposition"]) and _strip_backtick(r["id"]) not in planned
            for r in chunk_rows
        )
        is_tranche_record = bool(_TRANCHE_SUFFIX_RE.search(path.stem))
        spent_tranche = (
            not binding
            and part is None
            and family_spent_reason(path.parent, run_id) is not None
        )
        if "stall" in report:
            # Nothing is emitted: no tranche record is spent on a held-only pass.
            tranche_text = None
        elif spent_tranche:
            # The record's own run id (base or tranche) has run or landed: continue the family at the next N.
            tranche_path, tranche_text, run_id = _tranche_inventory(
                path, text, chunk_rows, set(report["plans"]), run_id
            )
            path = tranche_path
        elif not binding or (part is not None and is_tranche_record):
            # Budget not binding, or already a tranche record (its parts share its N):
            # no tranche record is minted. A part of a spent tranche record keeps the spent
            # run id; the emit's overwrite refusal (op._refuse_spent_overwrite) stops it
            # rather than renumbering.
            tranche_text = None
        else:
            tranche_path, tranche_text, run_id = _tranche_inventory(
                path, text, chunk_rows, set(report["plans"]), run_id
            )
            path = tranche_path
        report["run_id"] = run_id
        report["inventory"] = str(path)
        if tranche_inventory_out is not None and tranche_text is not None:
            tranche_inventory_out.update(path=path, text=tranche_text)
        if tranche_out is not None:
            tranche_out.update(report)
    if part is not None:
        index, count, *cut_flags = part
        all_ids = [_strip_backtick(r["id"]) for r in chunk_rows]
        before = set(_row_item_ids(rows, all_ids))
        held_back: Dict[str, str] = {}
        cut_count: List[int] = []
        rows = select_part(
            rows, all_ids, index, count, excluded_out=held_back, by_row=bool(cut_flags and cut_flags[0]),
            count_out=cut_count,
        )
        run_id = part_run_id(run_id, index)
        in_part = list(dict.fromkeys(_row_item_ids(rows, all_ids)))
        if part_items_out is not None:
            part_items_out.extend(in_part)
        if accounting_out is not None:
            for item in before.difference(in_part):
                accounting_out[item] = held_back.get(item) or IN_ANOTHER_PART
    if row_budget is None and max_rows is not None and len(rows) > max_rows:
        raise InventoryTooLargeError(
            f"inventory {path.name} mints {len(rows)} live rows, over max_rows "
            f"{max_rows} -- pass --row-budget N (alias --tranche) to emit the next "
            f"whole plans fitting N rows, or raise --max-rows"
        )

    frontmatter_lines = [f"run_id: {run_id}", "derived_from: mise inventory record"]
    if deliverable_id:
        frontmatter_lines.append(f"deliverable_id: {deliverable_id}")
    if part is not None:
        frontmatter_lines += [f"part_index: {part[0]}", f"part_count: {cut_count[0]}"]

    spine_body = _dump_rows(rows)
    assert_spine_parses(spine_body)

    spine_text = (
        "---\n"
        + "\n".join(frontmatter_lines)
        + "\n---\n\n"
        + f"# Minted dispatch spine — {run_id}\n\n"
        + f"Derived from `{path}` by `dispatch.emit --inventory`.\n"
        + "**Do not hand-edit** — the next mint overwrites this file in place.\n"
        + "Coordination facts belong in the inventory record.\n\n"
        + "## Tasks\n\n"
        + "```yaml plan-tasks\n"
        + spine_body
        + "```\n"
    )

    spine_path = spine_path_for(path, run_id)
    _LAST_MINTED_SPINE.append(spine_path)
    del _LAST_MINTED_SPINE[:-1]
    return spine_text, spine_path


def whole_set_part_count(
    inventory_path: str, max_rows: int, row_budget: int, skip_landed: bool = False
) -> Optional[int]:
    """How many `-pN` parts cut the whole live set into runs of about `row_budget` rows,
    or None when the set fits `max_rows` or cannot be cut into two parts. Counts only the
    items `select_part` would place, so a held-back item never inflates the count."""
    path = Path(inventory_path)
    chunk_rows = parse_chunk_table(path.read_text(encoding="utf-8"))
    rows = mint_rows(chunk_rows, inventory_path=path, skip_landed=skip_landed)
    if len(rows) <= max_rows:
        return None
    all_ids = [_strip_backtick(r["id"]) for r in chunk_rows]
    owners = _row_item_ids(rows, all_ids)
    order, excluded = _order_part_items(rows, owners, list(dict.fromkeys(owners)), all_ids)
    placed_rows = sum(1 for o in owners if o not in excluded)
    count = min(-(-placed_rows // max(1, row_budget)), len(order))
    return count if count >= 2 else None


def placeable_items(inventory_path: str, skip_landed: bool = False) -> List[str]:
    """The plan items `select_part` places, in part order: the ceiling on a part count,
    since one item per part is the finest cut."""
    path = Path(inventory_path)
    chunk_rows = parse_chunk_table(path.read_text(encoding="utf-8"))
    rows = mint_rows(chunk_rows, inventory_path=path, skip_landed=skip_landed)
    all_ids = [_strip_backtick(r["id"]) for r in chunk_rows]
    owners = _row_item_ids(rows, all_ids)
    order, _ = _order_part_items(rows, owners, list(dict.fromkeys(owners)), all_ids)
    return order


def placeable_rows(inventory_path: str, skip_landed: bool = False) -> List[str]:
    """The row ids `select_part(..., by_row=True)` places, in part order: the ceiling on a
    row-level part count, since one row per part is the finest cut. `len` is the row total."""
    path = Path(inventory_path)
    chunk_rows = parse_chunk_table(path.read_text(encoding="utf-8"))
    rows = mint_rows(chunk_rows, inventory_path=path, skip_landed=skip_landed)
    all_ids = [_strip_backtick(r["id"]) for r in chunk_rows]
    order, _ = _order_part_rows(rows, [row["id"] for row in rows], all_ids)
    return order
