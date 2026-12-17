"""
coordinator_core.ops.dispatch_emit.plan_row_coding -- coding plan spine rows against landed commits.

``source_rows_by_plan`` maps committed chunk ids to the source-plan rows they close (a minted
inventory spine is never stamped); ``flip_rows_coded`` is the line-level ``open`` -> ``coded``
stamper; ``outside_landings`` / ``rows_landed_outside_executor`` find rows whose declared writes a
commit outside the run already landed, by an in-process first-parent walk (zero spawns).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.dispatch_emit.ask_contract import (
    _HALT_SUBJECT_RE,
    HALT_PLAN_TRAILER,
    SPINE_SUFFIX,
)
from coordinator_core.ops.dispatch_emit.checkpoint_stamp import (
    CHECKPOINT_PLAN_LINE,
    CHECKPOINT_SUBJECT,
    is_stamp_commit,
)
from coordinator_core.ops.dispatch_emit.worktree_snapshot import read_rel
from coordinator_core.ops.spine_dump import splice_spine

MINTED_SPINE_ORIGIN = "mise inventory record"

#: Commits a first-parent walk covers before it gives up.
REVIEW_WALK_CAP = 500

NOOP_DETAIL = (
    "resolved as a no-op: the row's files carry no change from this run "
    "(already landed, or a conditional no-change outcome); closed against the run's commit"
)


def yaml_load(text):
    """``yaml.safe_load`` on libyaml when present: same resolvers, same ``yaml.YAMLError``."""
    import yaml

    from coordinator_core.frontmatter.yaml_load import SAFE_LOADER

    return yaml.load(text, Loader=SAFE_LOADER)


def row_rank(row: dict) -> int:
    from coordinator_core.frontmatter.schema_validate import (
        _PLAN_TASKS_GROUPING_ORDER,
        _plan_tasks_row_grouping,
    )

    return _PLAN_TASKS_GROUPING_ORDER.index(_plan_tasks_row_grouping(row))


def spine_row_ids(plan_text: str) -> Optional[set]:
    import yaml

    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block

    located = locate_fenced_block(plan_text)
    if located.status != LocateStatus.LOCATED:
        return None
    try:
        rows = yaml_load(located.body) or []
    except yaml.YAMLError:
        return None
    if not isinstance(rows, list):
        return None
    return {str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")}


def inventory_record_rel(worktree_root: Path, spine_rel: str) -> Optional[tuple]:
    """``(inventory record rel, its text)`` for a minted spine, else None. A part spine
    (``-pN``) falls back to the unsplit record."""
    if not spine_rel.endswith(SPINE_SUFFIX):
        return None
    stem = spine_rel[: -len(SPINE_SUFFIX)]
    inventory_rel = stem + ".md"
    text = read_rel(worktree_root, inventory_rel)
    if text is None and re.search(r"-p\d+$", stem):
        inventory_rel = re.sub(r"-p\d+$", "", stem) + ".md"
        text = read_rel(worktree_root, inventory_rel)
    return None if text is None else (inventory_rel, text)


def source_rows_by_plan(
    worktree_root: Path, plan_path: Optional[str], chunk_ids: list
) -> dict:
    """Committed chunk ids -> ``{source plan (worktree-relative): {row id}}``.

    A plan-mode marker names the plan itself, and a chunk id IS its row id. An
    inventory-mode marker names the minted spine (``derived_from: mise
    inventory record``), which must never be stamped -- the next mint
    overwrites it; its rows map back through the sibling inventory record's
    Chunk table: ``<item>.<row>`` is row ``<row>`` of item's spec plan, and a
    bare ``<item>`` is a single-row reference only when it (or its
    prefix-stripped form) names a row of that plan -- a whole-plan item names
    no row, so nothing flips for it. Unresolvable pieces are skipped: the
    commit itself never fails over plan bookkeeping. A shaper-merged chunk id
    (``merged_pieces``) maps to every constituent's row.
    """
    if not plan_path or not chunk_ids:
        return {}
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter

    marker_text = read_rel(worktree_root, plan_path)
    if marker_text is None:
        return {}
    # Read-only parses below are LF-shaped; a CRLF checkout must map the same.
    marker_text = marker_text.replace("\r\n", "\n")
    split = split_frontmatter(marker_text)
    origin = read_fm_field_unquoted(split.fm_text, "derived_from") if split else None
    if origin != MINTED_SPINE_ORIGIN:
        spine_ids = spine_row_ids(marker_text)
        ids: set = set()
        for chunk_id in chunk_ids:
            pieces = None if spine_ids is None or chunk_id in spine_ids else merged_pieces(chunk_id, spine_ids.__contains__)
            ids.update(pieces or [chunk_id])
        return {plan_path: ids}

    from coordinator_core.ops.dispatch_emit.inventory_mint import (
        InventoryMintError,
        _bare_plan_row_id,
        _resolve_spec_plan_path,
        parse_chunk_table,
    )

    found = inventory_record_rel(worktree_root, plan_path)
    if found is None:
        return {}
    inventory_rel, inventory_text = found
    try:
        table = parse_chunk_table(inventory_text.replace("\r\n", "\n"))
    except InventoryMintError:
        return {}
    spec_by_item = {
        row.get("id", "").strip(): row.get("spec path", "").strip().strip("`")
        for row in table
    }

    out: dict = {}
    row_ids_cache: dict = {}

    def resolve(piece: str) -> Optional[tuple]:
        item, _, row = piece.partition(".")
        spec = spec_by_item.get(item)
        if not spec:
            return None
        abs_plan = _resolve_spec_plan_path(worktree_root / inventory_rel, spec)
        guarded = contained_path(abs_plan, [worktree_root])
        if guarded is None:
            return None
        rel = guarded.relative_to(worktree_root.resolve()).as_posix()
        if rel not in row_ids_cache:
            text = read_rel(worktree_root, rel)
            row_ids_cache[rel] = spine_row_ids(text.replace("\r\n", "\n")) if text is not None else None
        spine_ids = row_ids_cache[rel]
        if not spine_ids:
            return None
        if not row:
            row = item if item in spine_ids else _bare_plan_row_id(item)
        return (rel, row) if row in spine_ids else None

    for chunk_id in chunk_ids:
        hit = resolve(chunk_id)
        hits = [hit] if hit else [h for h in map(resolve, merged_pieces(chunk_id, lambda p: resolve(p) is not None) or ()) if h]
        for rel, row in hits:
            out.setdefault(rel, set()).add(row)
    return out


def merged_pieces(chunk_id: str, is_row) -> Optional[list]:
    """The constituent ids of a shaper-merged chunk id (``a+b`` renamed ``a-b`` at emit), else None.

    The merged id is the only trace the commit path holds, so the split is recovered from it:
    the first grouping of its ``-`` segments in which every group satisfies ``is_row``. A
    constituent id may itself carry ``-``, hence a search rather than a plain split.
    """
    parts = chunk_id.split("-")
    if len(parts) < 2:
        return None

    def walk(start: int) -> Optional[list]:
        if start == len(parts):
            return []
        for end in range(len(parts), start, -1):
            piece = "-".join(parts[start:end])
            if is_row(piece):
                rest = walk(end)
                if rest is not None:
                    return [piece, *rest]
        return None

    found = walk(0)
    return found if found and len(found) > 1 else None


def outside_landing_detail(shas: list) -> str:
    return (
        "resolved as a no-op: the row's declared writes landed outside this run's executor at "
        + ", ".join(s[:10] for s in shas)
        + "; the run's executor changed nothing"
    )


def advance_to_executing(plan_text: str) -> str:
    """Return ``plan_text`` with a draft/reviewed/approved ``status`` advanced to ``executing``.

    A plan whose rows are coded is executing; ``roadmap.plan_gate`` counts ``executing`` as
    plan-approved and stays header-only. Trap: a coded row on a reviewed plan otherwise re-offers
    the baton as ``needs_plan`` forever. Any other status, or no frontmatter, returns the same
    object. Pure text, LF input.
    """
    from coordinator_core.frontmatter.primitives import (
        read_fm_field_unquoted,
        rebuild,
        replace_fm_field,
        split_frontmatter,
    )
    from coordinator_core.ops.plan_status_transition import _FLIPPABLE_STATUSES_ORDER

    parts = split_frontmatter(plan_text)
    if parts is None:
        return plan_text
    if read_fm_field_unquoted(parts.fm_text, "status") not in _FLIPPABLE_STATUSES_ORDER[
        : _FLIPPABLE_STATUSES_ORDER.index("executing")
    ]:
        return plan_text
    return rebuild(parts, replace_fm_field(parts.fm_text, "status", "executing"))


def flip_rows_coded(plan_text: str, row_ids: set, sha: str, details: Optional[dict] = None) -> tuple:
    """Line-level ``open`` -> ``coded`` + ``disposition_ref: <sha>`` on
    ``row_ids`` (``row_spans._stamp_rows_in_body``), then a stable D5 re-sort
    of row spans (an open row may not follow a coded one).

    Never a YAML round-trip: every untouched line survives byte-identical except the
    frontmatter ``status`` line, which ``advance_to_executing`` may advance.
    ``details`` (row id -> ``disposition_detail`` prose) rides the same stamp.
    Only rows currently ``open`` flip; any other disposition is left alone.
    Returns ``(new_text, flipped_ids)``; ``flipped_ids`` empty means no edit.
    """
    import yaml

    from coordinator_core.execute_plan_assemble.row_spans import (
        _find_row_spans,
        _line_ending,
        _row_disposition,
        _stamp_rows_in_body,
    )

    # The row-span stamper matches LF lines only; a uniformly CRLF plan (any
    # Windows checkout) matched nothing and silently flipped no row.
    if "\r\n" in plan_text and "\n" not in plan_text.replace("\r\n", ""):
        new_text, flipped = flip_rows_coded(plan_text.replace("\r\n", "\n"), row_ids, sha, details)
        return (new_text.replace("\n", "\r\n"), flipped) if flipped else (plan_text, [])
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block

    located = locate_fenced_block(plan_text)
    if located.status != LocateStatus.LOCATED or located.span is None:
        return plan_text, []
    try:
        rows = yaml_load(located.body) or []
    except yaml.YAMLError:
        return plan_text, []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return plan_text, []
    row_by_id = {str(r.get("id")): r for r in rows}
    from coordinator_core.ops.dispatch_emit.memo_rows import _is_memo_send_row

    targets = {
        rid for rid in row_ids
        if rid in row_by_id and _row_disposition(row_by_id[rid]) == "open"
        and not _is_memo_send_row(row_by_id[rid])
    }
    if not targets:
        return plan_text, []

    start, end = located.span
    body = plan_text[start:end]
    stamped, err = _stamp_rows_in_body(
        body, {rid: sha for rid in targets},
        {rid: d for rid, d in (details or {}).items() if rid in targets},
    )
    if stamped is None:
        return plan_text, []
    ended_with_newline = stamped.endswith(("\n", "\r"))
    lines = stamped.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += _line_ending(lines[0])

    spans = _find_row_spans(lines)
    if spans:
        head = lines[: spans[0][0]]
        chunks = [(chunk_id, lines[s:e]) for s, e, chunk_id in spans]

        def rank(item: tuple) -> int:
            row = dict(row_by_id.get(item[0], {}))
            if item[0] in targets:
                row["disposition"] = "coded"
            return row_rank(row)

        chunks = sorted(chunks, key=rank)
        lines = head + [line for _cid, chunk in chunks for line in chunk]

    new_body = "".join(lines)
    if not ended_with_newline:
        new_body = new_body[:-2] if new_body.endswith("\r\n") else new_body[:-1]
    return advance_to_executing(splice_spine(plan_text, (start, end), new_body)), sorted(targets)


def close_memo_rows_delivered(plan_text: str, receipts: dict) -> tuple:
    """Line-level close of open memo-send rows as ``delivered_elsewhere`` via ``memo``.

    ``receipts`` maps row id -> ``(receipt_ref, receiver)``; each open row named there gets
    ``disposition_ref: <receipt_ref>``, ``delivered_via: memo`` and a ``disposition_detail``
    naming the receiver (the fields ``plan.tasks.mutate`` resolve writes). Untouched lines stay
    byte-identical. Returns ``(new_text, closed_ids)``; empty ``closed_ids`` means no edit.

    Trap: shares its row-span, indent, CRLF and re-rank walk with ``flip_rows_coded``; a fix to
    one walk belongs in both until they are extracted.
    """
    import yaml

    from coordinator_core.execute_plan_assemble.row_spans import (
        _find_row_spans,
        _line_ending,
        _measure_row_content_indent,
        _row_disposition,
        _row_key_line_indices,
    )
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
    from coordinator_core.ops.spine_dump import render_spine_scalar

    if "\r\n" in plan_text and "\n" not in plan_text.replace("\r\n", ""):
        new_text, closed = close_memo_rows_delivered(plan_text.replace("\r\n", "\n"), receipts)
        return (new_text.replace("\n", "\r\n"), closed) if closed else (plan_text, [])
    located = locate_fenced_block(plan_text)
    if located.status != LocateStatus.LOCATED or located.span is None:
        return plan_text, []
    try:
        rows = yaml_load(located.body) or []
    except yaml.YAMLError:
        return plan_text, []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return plan_text, []
    row_by_id = {str(r.get("id")): r for r in rows}
    targets = {
        rid for rid in receipts
        if rid in row_by_id and _row_disposition(row_by_id[rid]) == "open"
    }
    if not targets:
        return plan_text, []

    start, end = located.span
    body = plan_text[start:end]
    ended_with_newline = body.endswith(("\n", "\r"))
    lines = body.splitlines(keepends=True)
    for s, e, rid in sorted(_find_row_spans(lines), key=lambda t: t[0], reverse=True):
        if rid not in targets:
            continue
        ref, receiver = receipts[rid]
        newline = _line_ending(lines[s])
        dash_indent = len(lines[s]) - len(lines[s].lstrip(" \t"))
        pad = " " * _measure_row_content_indent(lines, s, e, dash_indent)
        keys = _row_key_line_indices(lines, s + 1, e, len(pad))
        wanted = {
            "disposition": "delivered_elsewhere",
            "delivered_via": "memo",
            "disposition_ref": render_spine_scalar(ref),
            "disposition_detail": render_spine_scalar(f"memo sent to {receiver}; receipt {ref}"),
        }
        fresh = []
        for key, value in wanted.items():
            line = f"{pad}{key}: {value}{newline}"
            if key in keys:
                lines[keys[key]] = line
            else:
                fresh.append(line)
        if fresh:
            at = keys["deferred"] + 1 if "deferred" in keys else e
            if at > 0 and not lines[at - 1].endswith(("\n", "\r\n")):
                lines[at - 1] += newline
            lines[at:at] = fresh
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += _line_ending(lines[0])

    spans = _find_row_spans(lines)
    if spans:
        head = lines[: spans[0][0]]
        chunks = [(cid, lines[s:e]) for s, e, cid in spans]

        def rank(item: tuple) -> int:
            row = dict(row_by_id.get(item[0], {}))
            if item[0] in targets:
                row["disposition"] = "delivered_elsewhere"
            return row_rank(row)

        lines = head + [line for _cid, chunk in sorted(chunks, key=rank) for line in chunk]
    new_body = "".join(lines)
    if not ended_with_newline:
        new_body = new_body[:-2] if new_body.endswith("\r\n") else new_body[:-1]
    return splice_spine(plan_text, (start, end), new_body), sorted(targets)


_HALT_PLAN_LINE = re.compile(rf"^{re.escape(HALT_PLAN_TRAILER)}:[ \t]*(?P<v>\S+)[ \t]*$", re.MULTILINE)


def _is_foreign_executor_commit(message: str, plan_path: str) -> bool:
    """True for another plan's checkpoint commit or a halt-record commit naming another plan."""
    subject = (message.splitlines() or [""])[0].strip()
    if CHECKPOINT_SUBJECT.match(subject):
        m = CHECKPOINT_PLAN_LINE.search(message)
        return m is not None and m.group("v") != plan_path
    if _HALT_SUBJECT_RE.match(subject):
        m = _HALT_PLAN_LINE.search(message)
        return m is not None and m.group("v") != plan_path
    return False


_DELIVERABLE_TRAILER = re.compile(r"^Deliverable-Id:[ \t]*(?P<v>\S+)[ \t]*$", re.MULTILINE)
_PLAN_DELIVERABLE = re.compile(r"^deliverable_id:[ \t]*[\"']?(?P<v>[^\"'\s#]+)", re.MULTILINE)


def _plan_deliverable_id(worktree_root: Path, plan_path: str) -> Optional[str]:
    """The ``deliverable_id`` of the plan's frontmatter, None when the plan has none."""
    text = read_rel(worktree_root, plan_path) or ""
    head = text.split("\n---", 1)[0] if text.startswith("---") else ""
    m = _PLAN_DELIVERABLE.search(head)
    return m.group("v") if m else None


def _carries_foreign_identity(message: str, deliverable_id: Optional[str]) -> bool:
    """True when the commit names deliverables and none is this plan's: another deliverable's work."""
    named = {m.group("v") for m in _DELIVERABLE_TRAILER.finditer(message)}
    return bool(named) and (deliverable_id is None or deliverable_id not in named)


_WITHHELD_LINE = re.compile(r"^Checkpoint-Withheld:[ \t]*(?P<v>\S.*?)[ \t]*$", re.MULTILINE)


def _withheld_paths(message: str) -> frozenset:
    """Forward-slash path of every ``Checkpoint-Withheld:`` line: writes a checkpoint commit held back."""
    return frozenset(m.group("v").replace("\\", "/").removeprefix("./") for m in _WITHHELD_LINE.finditer(message or ""))


_LANDS_CHUNKS_LINE = re.compile(r"^Lands-Chunks:[ \t]*(?P<v>.+?)[ \t]*$", re.MULTILINE)


def _lands_chunks(message: str) -> Optional[frozenset]:
    """Ids named by the message's ``Lands-Chunks:`` trailers, None when it carries none."""
    found = [m.group("v") for m in _LANDS_CHUNKS_LINE.finditer(message or "")]
    if not found:
        return None
    return frozenset(i for v in found for i in re.split(r"[,\s]+", v) if i)


def _carries_row_evidence(message: str, deliverable_id: Optional[str], plan_path: str) -> bool:
    """True when the commit names this plan: its ``Deliverable-Id`` trailer or a ``Halt-Plan`` line."""
    if deliverable_id is not None and deliverable_id in {m.group("v") for m in _DELIVERABLE_TRAILER.finditer(message)}:
        return True
    m = _HALT_PLAN_LINE.search(message)
    return m is not None and m.group("v") == plan_path


def _tree_entry(common_dir: Path, tree_sha: str, name: str, absent):
    """``(mode, sha)`` of the ``name`` entry of one tree, ``absent`` when it has none, None if unreadable."""
    from coordinator_core.git.git_objects import read_object

    obj = read_object(common_dir, tree_sha)
    if obj is None or obj[0] != "tree":
        return None
    # Whole entries are consumed up to the wanted one, so a name inside another entry or a sha never matches.
    pattern = rb"(?:\d+ [^\0]*\0.{20})*?(\d+) " + re.escape(name.encode("utf-8", "surrogateescape")) + rb"\0(.{20})"
    m = re.match(pattern, obj[1], re.S)
    return absent if m is None else (int(m.group(1), 8), m.group(2).hex())


def outside_landings(
    worktree_root: Path, terminal_sha: str, plan_path: Optional[str], chunks: list, *,
    include_start: bool = False, after_creation: bool = False, skip_foreign_runs: bool = False,
    require_evidence: bool = False,
) -> dict:
    """Chunk id -> landing shas (newest first) of commits outside this run that landed every declared write.

    One in-process first-parent walk (zero spawns) from the terminal commit's parent,
    stepping over stamp commits and checkpoint commits of ``plan_path``. It stops at
    ``REVIEW_WALK_CAP`` or at the first commit without the plan file, so nothing older
    than the plan counts. A commit lands a path when its blob differs from its first
    parent's. A chunk is present only when every entry of ``paths`` has a landing commit.
    ``skip_foreign_runs`` also steps over another plan's checkpoint and a halt-record commit naming another plan.
    A merge commit and a commit whose ``Deliverable-Id`` trailers exclude the plan's deliverable are always
    stepped over: a touch of a shared file by someone else's work is not this row's landing.
    ``require_evidence`` also steps over every commit that does not name this plan (its ``Deliverable-Id``
    or a ``Halt-Plan`` line), so a bare file touch is never credit. It also denies a chunk the credit of a
    commit whose ``Lands-Chunks:`` trailer omits it: the run's own landing touched a shared write of a
    row it left open.
    """
    from coordinator_core.git.commit_walk import commit_meta as _commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.rollback_check import ABSENT, _TREE_MODE

    wanted = [c for c in chunks if c.paths]
    if not wanted or not plan_path:
        return {}
    blobs: dict = {}  # (sha, path) -> blob; scoped to this call so it never outlives the walk
    steps: dict = {}  # (tree, name) -> entry; one raw-byte scan per tree entry, not a full tree parse
    metas: dict = {}  # sha -> commit meta; each commit object is read once per call

    def commit_meta(cdir, csha):
        if csha not in metas:
            metas[csha] = _commit_meta(cdir, csha)
        return metas[csha]

    trailer_facts: dict = {}  # Parse candidate evidence once even when rows share a write.

    def _eligible(csha, chunk_id, paths):
        if csha not in trailer_facts:
            message = (commit_meta(common_dir, csha) or {}).get("message") or ""
            trailer_facts[csha] = (
                _lands_chunks(message) if require_evidence else None,
                _withheld_paths(message),
            )
        named, withheld = trailer_facts[csha]
        return (named is None or chunk_id in named) and withheld.isdisjoint(paths)

    def _step(cdir, tree, name):
        key = (tree, name)
        if key not in steps:
            steps[key] = _tree_entry(cdir, tree, name, ABSENT)
        return steps[key]

    def _blob_at_commit(cdir, csha, path):
        key = (csha, path)
        if key not in blobs:
            meta_ = commit_meta(cdir, csha)
            cur = (meta_ or {}).get("tree")
            parts = path.split("/")
            result = None
            for i, part in enumerate(parts):
                if not cur:
                    break
                entry = _step(cdir, cur, part)
                if entry is None:
                    break
                if entry is ABSENT or (i < len(parts) - 1 and entry[0] != _TREE_MODE):
                    result = ABSENT
                    break
                if i == len(parts) - 1:
                    result = entry[1]
                cur = entry[1]
            blobs[key] = result
        return blobs[key]

    deliverable_id = _plan_deliverable_id(worktree_root, plan_path)
    common_dir = resolve_git_common_dir(worktree_root)
    meta = commit_meta(common_dir, terminal_sha)
    parents = (meta or {}).get("parents") or []
    sha = terminal_sha if include_start else (parents[0] if parents else None)
    walked: list = []  # newest first: (sha, first parent or None)
    for _ in range(REVIEW_WALK_CAP):
        meta = commit_meta(common_dir, sha) if sha else None
        if meta is None:
            break
        blob = _blob_at_commit(common_dir, sha, plan_path)
        if blob is None or blob is ABSENT:
            break
        message = meta.get("message") or ""
        parent = (meta.get("parents") or [None])[0]
        if after_creation:
            parent_blob = _blob_at_commit(common_dir, parent, plan_path) if parent else ABSENT
            if parent_blob is None or parent_blob is ABSENT:
                break
        stepped_over = is_stamp_commit(message) or (
            CHECKPOINT_SUBJECT.match((message.splitlines() or [""])[0].strip())
            and (m := CHECKPOINT_PLAN_LINE.search(message)) is not None and m.group("v") == plan_path
        )
        if skip_foreign_runs and _is_foreign_executor_commit(message, plan_path):
            stepped_over = True
        if len(meta.get("parents") or []) > 1 or _carries_foreign_identity(message, deliverable_id):
            stepped_over = True
        if require_evidence and not _carries_row_evidence(message, deliverable_id, plan_path):
            stepped_over = True
        if not stepped_over:
            walked.append((sha, parent))
        if parent is None:
            break
        sha = parent
    positions = {sha: index for index, (sha, _) in enumerate(walked)}
    out: dict = {}
    for chunk in wanted:
        chunk_paths = frozenset(chunk.paths)
        shas: list = []
        for path in chunk.paths:
            hit = next(
                (
                    csha for csha, parent in walked
                    if _eligible(csha, chunk.id, chunk_paths)
                    and _blob_at_commit(common_dir, csha, path)
                    != (_blob_at_commit(common_dir, parent, path) if parent else ABSENT)
                ),
                None,
            )
            if hit is None:
                break
            shas.append(hit)
        else:
            out[chunk.id] = sorted(set(shas), key=positions.__getitem__)
    return out


def outside_landing_attribution(
    worktree_root: Path, terminal_sha: str, plan_path: Optional[str], chunks: list,
) -> dict:
    """Chunk id -> newest sha of the commit outside this run that landed its declared writes."""
    return {
        cid: shas[0] for cid, shas in outside_landings(worktree_root, terminal_sha, plan_path, chunks).items()
    }


def rows_landed_outside_executor(
    worktree_root: Path, plan_path: str, rows: list, *, budget_secs: Optional[float] = None
) -> dict:
    """Row id -> newest landing sha for each ``open`` row of ``plan_path`` whose every declared write
    a commit at or before HEAD already landed. The walk is in-process (zero spawns) and bounded by the
    plan file's creation commit, itself excluded, so a write at or before the plan never counts. A row with no ``writes`` is absent.

    Trap: another plan's checkpoint or another run's halt-record commit landing a shared file is that
    plan's work, not this row's, so such commits are never credited (``skip_foreign_runs``). Merge
    commits and commits not naming this plan (``Deliverable-Id`` or ``Halt-Plan``) are never credited either.

    ``budget_secs`` (opt-in) runs the walk under one absolute read deadline with no retry wall; a
    stall past it returns ``{}`` so the open rows are dispatched rather than credited. Without it a
    stall retries once, then raises: callers reading an empty map as "nothing landed" need the raise."""
    from types import SimpleNamespace

    from coordinator_core.git.git_state import head_sha

    chunks = [
        SimpleNamespace(id=r["id"], paths=[w for w in r["writes"] if isinstance(w, str) and w])
        for r in rows
        if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("writes"), list)
    ]
    head = head_sha(worktree_root)
    if not head or not chunks:
        return {}
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import PackReadDeadline, read_budget, retry_past_stall

    def _walk() -> dict:
        return outside_landings(
            worktree_root, head, plan_path, chunks, include_start=True, after_creation=True,
            skip_foreign_runs=True, require_evidence=True,
        )

    if budget_secs is None:
        landings = retry_past_stall(resolve_git_common_dir(worktree_root), _walk)
    else:
        try:
            with read_budget(budget_secs):
                landings = _walk()
        except PackReadDeadline as exc:
            # Trap: debug, never warning. Uncredited rows still dispatch, so this is no failure, but a
            # warning reaches the gate CLI's stderr and the relaying worker reads it as a refusal halt
            # (example-game-repo d00e39 fire f0924e29).
            logging.getLogger(__name__).debug(
                "outside-landing walk exceeded %.3fs; open rows dispatch uncredited: %s", budget_secs, exc
            )
            return {}
    return {cid: shas[0] for cid, shas in landings.items()}
