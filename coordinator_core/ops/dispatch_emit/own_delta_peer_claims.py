"""Line spans of a worktree image that other live or halted runs attribute to themselves.

``peer_claims`` names, for one path, every place in the worktree image where a peer run's journaled edit text,
write-print addition or recorded own-delta addition sits, so ``own_delta_live`` can subtract those hunks before
it names a run's own image. Spans are ``(start_line, end_line, run_id)``: 0-based first line, exclusive end
line. A block that occurs more than once in the image is claimed at every occurrence, so an ambiguous peer
block overlaps whatever it sits near instead of being guessed at. A peer record that cannot be read lands the
run id in ``unreadable``. A peer journal edit that deleted text still absent from the image lands the run id in
``deleted``: a deletion has no span to subtract, so callers refuse. Reads only in process; never raises.
"""
from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PEER_LISTING = "<peer-listing>"
CLAIMS_FAILED = "<peer-claims>"


@dataclass(frozen=True)
class PeerClaims:
    """``spans``: ``(start_line, end_line, run_id)`` of each peer-attributed block in the worktree image;
    ``unreadable``: run ids whose records could not be read (a peer's claim is then unknown);
    ``deleted``: run ids whose journal deleted text that the image still lacks."""

    spans: Tuple[Tuple[int, int, str], ...] = ()
    unreadable: Tuple[str, ...] = ()
    deleted: Tuple[str, ...] = ()


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


class _Records:
    """One peer's three claim records, read once: journal new-texts, print blob, recorded blob (per path)."""

    def __init__(self) -> None:
        self.journal: Dict[str, List[bytes]] = {}
        self.deletions: Dict[str, List[bytes]] = {}
        self.edits: Dict[str, List[Tuple[bytes, bytes]]] = {}
        self.prints: Dict[str, Optional[bytes]] = {}
        self.recorded: Dict[str, Optional[bytes]] = {}


def _read_journal(rdir: Path, out: _Records) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    try:
        raw = own_edit_journal.journal_path(rdir).read_bytes()
    except FileNotFoundError:
        return
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise ValueError("journal line is not JSON") from exc
        if not own_edit_journal._valid(record):
            raise ValueError("journal line is malformed")
        new = _lf(record["new"].encode("utf-8"))
        key = own_edit_journal.norm_path(record["path"])
        out.journal.setdefault(key, []).append(new)
        if new and record["old"]:
            out.edits.setdefault(key, []).append((_lf(record["old"].encode("utf-8")), new))
        if not new and record["old"]:
            out.deletions.setdefault(key, []).append(_lf(record["old"].encode("utf-8")))


def _blob(common: Path, sha: object) -> bytes:
    from coordinator_core.git.git_objects import read_object

    got = read_object(common, sha) if isinstance(sha, str) and sha else None
    if got is None or got[0] != "blob":
        raise ValueError("blob unreadable")
    return _lf(got[1])


def _read_prints(root: Path, rid: str, rdir: Path, common: Path, out: _Records) -> None:
    from coordinator_core.ops.dispatch_emit import run_write_prints

    if not (rdir / run_write_prints.PRINTS_FILE).exists():
        return
    data = run_write_prints.read(root, rid)
    if data is None:
        raise ValueError("prints unreadable")
    for rel, sha in data.items():
        try:
            out.prints[rel] = _blob(common, sha)
        except ValueError:
            out.prints[rel] = None


def _read_recorded(rdir: Path, common: Path, out: _Records) -> None:
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    try:
        text = (rdir / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    doc = json.loads(text)
    specs = doc.get("paths") if isinstance(doc, dict) else None
    if not isinstance(specs, dict):
        raise ValueError("recorded own delta is malformed")
    for rel, spec in specs.items():
        blob = spec.get("blob") if isinstance(spec, dict) else None
        if not isinstance(rel, str):
            continue
        try:
            out.recorded[_norm(rel)] = _blob(common, blob)
        except ValueError:
            out.recorded[_norm(rel)] = None


def _records(root: Path, rid: str, common: Path, cache: dict) -> Optional[_Records]:
    """The peer's records, or None when a record file exists but cannot be read."""
    key = ("records", str(root), rid)
    if key in cache:
        return cache[key]
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    out: Optional[_Records] = _Records()
    try:
        rdir = record_dir(root, rid)
        _read_journal(rdir, out)
        _read_prints(root, rid, rdir, common, out)
        _read_recorded(rdir, common, out)
    except (OSError, ValueError, TypeError, AttributeError):
        out = None
    cache[key] = out
    return out


def _peers(root: Path, run_id: str, path: str) -> List[str]:
    """Peer run ids naming ``path``."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    return sorted(set(co_tenant_owner.peer_hunk_runs(root, path, exclude_run_id=run_id)) - {run_id})


def _locate_parted(worktree: bytes, head: bytes, old: bytes, new: bytes, later, rid: str, found: set) -> None:
    """The lines a peer inserted that another run's insert at the same place parted from their anchor. A line one of
    the peer's ``later`` edits took out again is no longer its line."""
    from coordinator_core.ops.dispatch_emit import parted_inserts

    tree, tip = worktree.splitlines(keepends=True), head.splitlines(keepends=True)
    for block, before, after in parted_inserts.inserted(old, new):
        at = parted_inserts.places(tree, block)
        if len(at) != 1 or parted_inserts.places(tip, block):
            continue
        if parted_inserts.beside(tree, at[0], at[0] + len(block), before, after) is None:
            continue
        text = b"".join(block)
        if not any(text in gone and text not in put for gone, put in later):
            found.add((at[0], at[0] + len(block), rid))


def _added_blocks(head_image: bytes, blob: bytes) -> List[bytes]:
    old_lines = head_image.splitlines(keepends=True)
    new_lines = blob.splitlines(keepends=True)
    blocks = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag in ("insert", "replace") and j2 > j1:
            blocks.append(b"".join(new_lines[j1:j2]))
    return blocks


def occurrence_spans(image: bytes, block: bytes) -> List[Tuple[int, int]]:
    """``(start_line, end_line)`` (0-based, end exclusive) of every occurrence of ``block`` in ``image``."""
    spans: List[Tuple[int, int]] = []
    if not block:
        return spans
    at = image.find(block)
    while at != -1:
        spans.append((image.count(b"\n", 0, at), image.count(b"\n", 0, at + len(block) - 1) + 1))
        at = image.find(block, at + len(block))
    return spans


def _locate(image: bytes, block: bytes, rid: str, out: set) -> None:
    for start, end in occurrence_spans(image, block):
        out.add((start, end, rid))


def peer_claims(root, run_id: str, path: str, head_image: bytes, worktree_image: bytes, *, cache: Optional[dict] = None) -> PeerClaims:
    """Spans of ``worktree_image`` (LF form) that peer runs attribute to themselves for ``path``.

    Peers are the runs ``co_tenant_owner.peer_hunk_runs`` names (live, resumed and halted runs), minus
    ``run_id``. ``head_image`` is HEAD's LF image of the path (b"" for a path absent at HEAD). ``cache``,
    when given, memoises each peer's records across calls of one derive. Never raises: an unreadable peer
    record is named in ``unreadable``.
    """
    try:
        root = Path(root)
        path = _norm(path)
        cache = cache if cache is not None else {}
        from coordinator_core.git.git_dir import resolve_git_common_dir

        common = resolve_git_common_dir(root)
        try:
            peers = _peers(root, run_id, path)
        except Exception:
            return PeerClaims((), (PEER_LISTING,))
        unreadable: List[str] = []
        found: set = set()
        deleted: set = set()
        for rid in peers:
            recs = _records(root, rid, common, cache)
            if recs is None:
                unreadable.append(rid)
                continue
            for new in recs.journal.get(path, ()):
                _locate(worktree_image, new, rid, found)
            edits = recs.edits.get(path, ())
            for n, (old, new) in enumerate(edits):
                if new not in worktree_image:
                    _locate_parted(worktree_image, head_image, old, new, edits[n + 1:], rid, found)
            if any(old not in worktree_image for old in recs.deletions.get(path, ())):
                deleted.add(rid)
            for table in (recs.prints, recs.recorded):
                if path not in table:
                    continue
                blob = table[path]
                if blob is None:
                    unreadable.append(rid)
                    continue
                for block in _added_blocks(head_image, blob):
                    _locate(worktree_image, block, rid, found)
        return PeerClaims(tuple(sorted(found)), tuple(sorted(set(unreadable))), tuple(sorted(deleted)))
    except Exception:
        return PeerClaims((), (CLAIMS_FAILED,))
