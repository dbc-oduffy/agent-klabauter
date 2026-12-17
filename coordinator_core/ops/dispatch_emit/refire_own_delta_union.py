"""The union of a run's recorded writes across every attempt, each path imaged as HEAD plus only the run's change.

``own_delta_union`` reads, over the run and its ``resumed_from`` chain, the run's ``kept.json`` blobs,
``withheld-own-delta.json``, ``evicted.json`` blobs, write prints and own-edit journal, and images each named path
through ``own_delta_live.derive_own_delta`` so a peer's hunk never rides along. A path whose worktree file is
absent (evicted, not yet restored) is imaged from its recorded blob when HEAD does not track it, or from the
withheld delta blob when HEAD does. Never raises; reads only the chain's record files and the named paths.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SOURCE_KEPT = "kept"
SOURCE_WITHHELD = "withheld"
SOURCE_EVICTED = "evicted"
SOURCE_PRINT = "write-print"
SOURCE_JOURNAL = "journal"

_RANK = {SOURCE_KEPT: 0, SOURCE_WITHHELD: 1, SOURCE_EVICTED: 2, SOURCE_PRINT: 3, SOURCE_JOURNAL: 4}


@dataclass(frozen=True)
class UnionEntry:
    """One path of the union: ``image`` is HEAD's LF bytes plus only the run's change (None in ``Union.refused``,
    where ``reason`` names why); ``blob`` the recorded blob sha behind it, if any; ``source`` the record that named
    the path; ``run_id`` the attempt whose record holds it."""

    path: str
    image: Optional[bytes]
    blob: Optional[str]
    source: str
    run_id: str
    reason: str = ""


@dataclass
class Union:
    """``paths``: imaged entries; ``refused``: named paths with no image and a reason; ``unreadable``: present
    chain records (kept.json / evicted.json) that did not parse, which credit no path."""

    paths: Dict[str, UnionEntry] = field(default_factory=dict)
    refused: Dict[str, UnionEntry] = field(default_factory=dict)
    unreadable: List[str] = field(default_factory=list)


def _candidates(root: Path, run_ids: List[str], unreadable: List[str]) -> Dict[str, List[Tuple[int, int, str, str, Optional[str], Path]]]:
    """``{path: [(run index, source rank, source, run id, blob sha | None, record dir), ...]}``."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _evicted_blobs, _kept_blobs, _unreadable_record
    from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta
    from coordinator_core.ops.dispatch_emit.own_delta_live import _norm

    out: Dict[str, List[Tuple[int, int, str, str, Optional[str], Path]]] = {}
    seen_dirs: set = set()

    def add(index: int, source: str, rid: str, rel: object, blob: Optional[str], home: Path) -> None:
        path = _norm(rel)
        if path and not path.startswith("scratch/"):
            out.setdefault(path, []).append((index, _RANK[source], source, rid, blob, home))

    for index, rid in enumerate(run_ids):
        try:
            home = record_dir(root, rid)
        except ValueError:
            continue
        if home in seen_dirs:
            continue
        seen_dirs.add(home)
        bad = _unreadable_record(home)
        if bad is not None:
            unreadable.append(str(bad))
        else:
            for rel, blob in _kept_blobs(home).items():
                add(index, SOURCE_KEPT, rid, rel, blob, home)
            for rel, blob in _evicted_blobs(home).items():
                add(index, SOURCE_EVICTED, rid, rel, blob, home)
        for rel, blob in recorded_own_delta(root, rid).items():
            add(index, SOURCE_WITHHELD, rid, rel, blob, home)
        for rel, blob in (run_write_prints.read(root, rid) or {}).items():
            if blob:
                add(index, SOURCE_PRINT, rid, rel, blob, home)
        for rel in own_edit_journal.entries(home):
            add(index, SOURCE_JOURNAL, rid, rel, None, home)
    return out


def _read_blob(root: Path, blob: Optional[str], home: Path) -> Optional[bytes]:
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _recorded_bytes

    return _recorded_bytes(root, blob, home) if blob else None


def _fallback(root: Path, path: str, cands: list, head, delta_reason: str) -> Tuple[Optional[bytes], Optional[str], str]:
    """``(image, blob, reason)`` for a path ``derive_own_delta`` could not image: an absent worktree file takes its
    recorded blob (HEAD-absent path) or its withheld delta blob (HEAD-tracked path); a present, HEAD-absent file
    that is byte-equal to the recorded blob is the run's own whole file."""
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    in_head = head.entry(path) is not None
    head_raw = head.head_bytes(path) if in_head else None
    try:
        worktree: Optional[bytes] = (root / path).read_bytes()
    except OSError:
        worktree = None
    if in_head and head_raw is None:
        return None, None, "HEAD's blob is unreadable"
    ordered = sorted(cands, key=lambda c: (c[0], -c[1]))
    if in_head:
        pool = [c for c in ordered if c[2] == SOURCE_WITHHELD and c[4]]
        if worktree is not None or not pool:
            return None, None, delta_reason or "the path is tracked at HEAD, absent from the worktree and has no withheld delta blob"
    else:
        pool = [c for c in ordered if c[4]]
        if not pool:
            return None, None, delta_reason or "no recorded blob names the path's bytes"
    for _idx, _rank, _source, _rid, blob, home in pool:
        raw = _read_blob(root, blob, home)
        image = _image_form(root, path, raw, head_raw) if raw is not None else None
        if image is None:
            continue
        if worktree is not None:
            live = _image_form(root, path, worktree, head_raw)
            if live != image:
                continue
        return image, blob, ""
    return None, None, delta_reason or "no recorded blob is readable as an LF image"


def own_delta_union(root: Path, run_id: str) -> Union:
    """The run's recorded writes over its chain, each imaged as HEAD plus only the run's change.

    ``paths`` holds an image per path; ``refused`` names a path no image could be derived for (a peer hunk
    overlapping the run's, an unreadable base) with its reason; ``unreadable`` names a present chain record that
    did not parse. Precedence of the recorded source, newest first: journal / write prints, evicted, withheld, kept;
    the run's own record outranks a predecessor's. Never raises."""
    result = Union()
    try:
        root = Path(root)
        if not run_id:
            return result
        from coordinator_core.authoring_leaks import HeadView
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain
        from coordinator_core.ops.dispatch_emit.own_delta_live import derive_own_delta

        run_ids = [run_id, *(p for p in _resumed_chain(root, run_id) if safe_id(p))]
        cands = _candidates(root, run_ids, result.unreadable)
        chosen: Dict[str, tuple] = {path: min(items, key=lambda c: (c[0], -c[1])) for path, items in cands.items()}
        by_run: Dict[str, List[str]] = {}
        for path, pick in chosen.items():
            by_run.setdefault(pick[3], []).append(path)
        head = HeadView(root, list(chosen))
        for rid, paths in by_run.items():
            derived = derive_own_delta(root, rid, paths)
            for path in paths:
                _idx, _rank, source, _rid, blob, _home = chosen[path]
                delta = derived.get(path)
                if delta is not None and delta.image is not None:
                    result.paths[path] = UnionEntry(path, delta.image, blob, source, rid)
                    continue
                reason = delta.reason if delta is not None else "own delta unavailable"
                image, got_blob, why = _fallback(root, path, cands[path], head, reason)
                if image is not None:
                    result.paths[path] = UnionEntry(path, image, got_blob or blob, source, rid)
                else:
                    result.refused[path] = UnionEntry(path, None, blob, source, rid, why)
    except Exception as exc:  # noqa: BLE001 -- an unreadable chain names no own delta
        result.unreadable.append(f"own delta union unavailable: {type(exc).__name__}: {exc}")
    return result
