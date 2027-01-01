"""coordinator_core.ops.dispatch_emit.stage_dirt_snapshot -- when the stage happened, on the file clock.

``write_snapshot`` records beside the run's manifest one number: ``marker_ns``, the filesystem's own
mtime clock at stage, plus ``pre_stage``: the blob of each manifest-declared file already dirty then
(one index lookup and one ``stat`` per declared path; never an index parse or tree walk, since
enumerating a 74k-entry index costs ~100ms, so stage-time enumeration cannot meet the 50ms bar).
Review prep passes the run's own recorded touches, so the review-time scan costs one index lookup and
one ``stat`` per touched path.
``undeclared_edits`` is the later question review prep asks: which tracked paths are dirty now, were
modified at or after the marker, and whose bytes are not the indexed blob, that no declared row
covers and no live peer holds. A path last modified before the marker is pre-stage dirt and stays
out; bytes are read only for a path modified at or after the marker, and the byte compare against the
indexed blob is the final word (a touch of a clean file is never an edit).

``negative_space`` is the converse: declared files the run did not touch since the marker.

Invariants: paths are repo-relative POSIX; the snapshot is write-once per run record (a refire keeps
the first stage's marker); every failure reads as "no snapshot" and adds nothing to review. Traps:
``undeclared_edits`` given the run's ``touched`` paths examines only those (an index byte-search and
one ``stat`` each, never a tracked-tree walk or a full index parse); without ``touched`` it stats
every tracked path. ``run_edits`` takes no ``touched`` set: it still stats every tracked path and
walks index-ancestor directories (O(tracked)). ``undeclared_edits`` lists no untracked file, while
``run_edits`` finds untracked-new files only in index-ancestor directories modified since the marker
(a file overwritten in place under an unmodified directory, or an untracked file older than the
marker, is not seen); a deletion has no mtime, so it is dated by its nearest existing ancestor
directory's mtime, and a pre-stage deletion in a directory touched since reads as after-stage; dirt
written within one filesystem clock tick before stage reads as after-stage (the peer-hold filter and
the byte compare bound the false positives).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Sequence

_LOG = logging.getLogger(__name__)

SNAPSHOT_FILE = "stage-dirt.json"
_SCHEMA = 3
_NON_PRODUCT_PREFIXES = ("scratch/", "state/", "archive/", "tasks/", "cross-repo/", ".coordinator-local/", ".git/")


_PARALLEL_FLOOR = 20_000
_STAT_WORKERS = 8
_view_lock = threading.Lock()
_view_cache: list = []  # [key, view] or empty


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _stat_dirty(root: Path) -> Optional[tuple]:
    """``({path: os.stat_result | None if deleted}, entries)`` for every index entry whose worktree
    stat differs from the index; ``None`` when the index cannot be parsed. No byte is read. Every
    tracked path is statted, so this is the O(tracked) fallback for a caller with no touched set."""
    from coordinator_core.git import git_index

    root = Path(root)
    try:
        entries, by_dir = _index_view(root)
    except (git_index.IndexParseError, OSError):
        return None
    items = list(by_dir.items())
    if len(entries) < _PARALLEL_FLOOR or not items:
        return _scan_dirs(root, items, entries), entries
    step = -(-len(items) // _STAT_WORKERS)
    slices = [items[i : i + step] for i in range(0, len(items), step)]
    out: Dict[str, Optional[os.stat_result]] = {}
    with ThreadPoolExecutor(max_workers=len(slices)) as pool:
        for part in pool.map(lambda s: _scan_dirs(root, s, entries), slices):
            out.update(part)
    return out, entries


def _stat_differs(entry, st: os.stat_result) -> bool:
    """True when ``st`` is not the stat identity the index recorded for ``entry``."""
    if entry.size == (st.st_size & 0xFFFFFFFF) and entry.mtime == int(st.st_mtime):
        if not entry.mtime_nsec or entry.mtime_nsec == st.st_mtime_ns % 1_000_000_000:
            return False
    return True


def _stat_touched(root: Path, touched: Sequence[str]) -> Optional[tuple]:
    """Like ``_stat_dirty`` but for the named ``touched`` paths only: one index lookup and one
    ``stat`` per path, no tracked-tree walk and no full index parse. An untracked path, a
    non-product path and a path outside the repo are absent from the result."""
    from coordinator_core.git import git_index

    root = Path(root)
    wanted = sorted({p for p in (t.replace("\\", "/").strip("/") for t in touched) if p and not p.startswith(_NON_PRODUCT_PREFIXES)})
    try:
        entries = git_index.locate_identities(root, wanted)
    except (git_index.IndexParseError, OSError):
        return None
    out: Dict[str, Optional[os.stat_result]] = {}
    for rel, entry in entries.items():
        try:
            st = os.stat(root / rel)
        except OSError:
            out[rel] = None
            continue
        if _stat_differs(entry, st):
            out[rel] = st
    return out, entries


def _scan_dirs(root: Path, items: Sequence, entries) -> Dict[str, Optional[os.stat_result]]:
    """The stat-dirty subset of ``items`` (``(parent, [(rel, name), ...])``) against ``entries``."""
    out: Dict[str, Optional[os.stat_result]] = {}
    for parent, members in items:
        listed = _listing(root, parent)
        for rel, name in members:
            hit = listed.get(name)
            try:
                st = hit.stat() if hit is not None else os.stat(root / rel)
            except OSError:
                out[rel] = None
                continue
            if _stat_differs(entries[rel], st):
                out[rel] = st
    return out


def _index_view(root: Path) -> tuple:
    """``(entries, {parent_dir: [(rel, name), ...]})`` for the index, reparsed only when the index
    file's identity (inode, mtime_ns, size, ctime_ns) changes; one slot, so a warm process holds at
    most one repo's view. Callers treat both as read-only. An index whose mtime is within
    ``git_state.RACY_WINDOW_NS`` of now is never stored, so a same-size in-place rewrite inside one
    timestamp tick is reparsed on every read."""
    import time

    from coordinator_core.git import git_index, git_state
    from coordinator_core.git.git_dir import resolve_git_dir

    index_path = resolve_git_dir(root) / "index"
    try:
        st = os.stat(index_path)
        key = (str(root), str(index_path), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        if st.st_mtime_ns >= time.time_ns() - git_state.RACY_WINDOW_NS:
            key = None
    except OSError:
        key = None
    with _view_lock:
        if key is not None and _view_cache and _view_cache[0] == key:
            return _view_cache[1]
    entries = git_index.parse_index_identity(root)
    by_dir: Dict[str, list] = {}
    for rel in entries:
        if not rel.startswith(_NON_PRODUCT_PREFIXES):
            parent, _, name = rel.rpartition("/")
            by_dir.setdefault(parent, []).append((rel, name))
    view = (entries, by_dir)
    if key is not None:
        with _view_lock:
            _view_cache[:] = [key, view]
    return view


def _listing(root: Path, parent: str) -> Dict[str, os.DirEntry]:
    """One ``scandir`` of ``root/parent`` as ``{name: DirEntry}``; empty when it cannot be listed.
    On Windows a DirEntry's stat comes with the listing, so a directory costs one syscall, not one
    per file. A name the listing lacks is re-stat'ed by the caller (case-insensitive filesystems)."""
    try:
        with os.scandir(root / parent if parent else root) as it:
            return {e.name: e for e in it}
    except OSError:
        return {}


def _matches_index(path: Path, sha: str) -> bool:
    """True when the file's bytes are the indexed blob (LF-normalised CRLF counts)."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return _blob_sha(data) == sha or (b"\r\n" in data and _blob_sha(data.replace(b"\r\n", b"\n")) == sha)


def _body(marker_ns: Optional[int], pre_stage: Optional[Dict[str, str]] = None, failed: Sequence[str] = ()) -> bytes:
    return json.dumps(
        {
            **({"capture_failed": sorted(failed)} if failed else {}),
            "schema": _SCHEMA,
            "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "marker_ns": marker_ns,
            "pre_stage": pre_stage or {},
        },
        indent=1,
        sort_keys=True,
    ).encode("utf-8")


PRE_STAGE_BLOB_DIR = "stage-dirt-blobs"


def _manifest_declared(record: Path) -> list:
    """Sorted declared paths of the run manifest beside ``record``; empty when it is absent or unreadable."""
    try:
        from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc
        from coordinator_core.ops.dispatch_emit.stranded_sibling import _declared_paths

        return sorted(_declared_paths(_manifest_doc(Path(record))))
    except Exception:  # noqa: BLE001 -- no declared set: nothing is recorded as pre-stage
        _LOG.debug("manifest declared set unreadable beside %s", record, exc_info=True)
        return []


def _pre_stage_capture(root: Path, record: Path, failed: Optional[set] = None) -> Dict[str, str]:
    """``{path: blob sha}`` of each manifest-declared tracked file whose stat differs from the index and
    whose bytes are not the indexed blob, each file's bytes kept under ``<record>/stage-dirt-blobs/<sha>``.
    Examines only the declared paths (an index byte-search and one ``stat`` each); a deletion, a
    non-regular file and any unreadable path are skipped. ``failed`` receives each dirty path not captured,
    or ``"*"`` when the capture as a whole failed. Never raises."""
    failed = set() if failed is None else failed
    declared = _manifest_declared(record)
    if not declared:
        manifest = Path(record) / "manifest.json"
        if manifest.exists():
            try:
                json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                failed.add("*")
        return {}
    try:
        scanned = _stat_touched(root, declared)
        if scanned is None:
            failed.add("*")
            return {}
        dirty, entries = scanned
        from coordinator_core.atomic_replace import atomic_write_bytes

        out: Dict[str, str] = {}
        blobs = Path(record) / PRE_STAGE_BLOB_DIR
        for rel, st in sorted(dirty.items()):
            if st is None or not stat.S_ISREG(st.st_mode):
                failed.add(rel)
                continue
            if _matches_index(Path(root) / rel, entries[rel].sha):
                continue
            try:
                data = (Path(root) / rel).read_bytes()
                sha = _blob_sha(data)
                blobs.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(blobs / sha, data)
            except OSError:
                failed.add(rel)
                continue
            out[rel] = sha
        return out
    except Exception:  # noqa: BLE001 -- a failed capture reads as a legacy snapshot
        _LOG.debug("pre-stage capture failed for %s", record, exc_info=True)
        failed.add("*")
        return {}


def write_snapshot(root: Path, record: Path) -> Optional[Path]:
    """Write ``<record>/stage-dirt.json`` unless one exists; the path written, or ``None`` when
    present or unwritable. Never raises. The marker is the record file's own mtime, read back after a
    first write so it is on the clock the tree's files carry. ``pre_stage`` maps each declared tracked
    path already dirty at stage to its blob sha (``pre_stage_blobs``); it is empty when the record holds
    no manifest, so a call with none stays O(1)."""
    target = Path(record) / SNAPSHOT_FILE
    if target.exists():
        return None
    try:
        from coordinator_core.atomic_replace import atomic_write_bytes
        from coordinator_core.session.declared_writes import declare_write

        target.parent.mkdir(parents=True, exist_ok=True)
        failed: set = set()
        pre = _pre_stage_capture(root, record, failed)
        atomic_write_bytes(target, _body(None, pre, failed))
        marker = target.stat().st_mtime_ns
        atomic_write_bytes(target, _body(marker, pre, failed))
        declare_write(target)
    except OSError:
        return None
    return target


def pre_stage_blobs(record: Path) -> Dict[str, str]:
    """``{path: blob sha}`` of the declared paths that were dirty before the stage; empty when the
    snapshot is absent, malformed or predates the field."""
    try:
        data = json.loads((Path(record) / SNAPSHOT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pre = data.get("pre_stage") if isinstance(data, dict) and data.get("schema") == _SCHEMA else None
    if not isinstance(pre, dict):
        return {}
    return {p: s for p, s in pre.items() if isinstance(p, str) and isinstance(s, str)}


def clean_at_stage(record: Path, path: str) -> Optional[bool]:
    """Whether ``path`` is absent from the snapshot's dirty-at-stage list; ``None`` (unknown) when the
    snapshot is absent, malformed or lacks ``pre_stage``; False also when its capture failed (not shown
    clean). Trap: a path declared after the stage is absent from the list, so True needs a
    ``write_baseline`` check beside it."""
    try:
        data = json.loads((Path(record) / SNAPSHOT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pre = data.get("pre_stage") if isinstance(data, dict) and data.get("schema") == _SCHEMA else None
    if not isinstance(pre, dict):
        return None
    rel = path.replace("\\", "/")
    failed = data.get("capture_failed") or ()
    return rel not in pre and "*" not in failed and rel not in failed


def pre_stage_bytes(record: Path, sha: str) -> Optional[bytes]:
    """The worktree bytes recorded for ``sha``, or ``None`` when absent or not hashing to ``sha``."""
    try:
        data = (Path(record) / PRE_STAGE_BLOB_DIR / sha).read_bytes()
    except OSError:
        return None
    return data if _blob_sha(data) == sha else None


def read_snapshot(record: Path) -> Optional[int]:
    """The recorded ``marker_ns``, or ``None`` when absent or malformed."""
    try:
        data = json.loads((Path(record) / SNAPSHOT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA:
        return None
    marker = data.get("marker_ns")
    return marker if isinstance(marker, int) and not isinstance(marker, bool) else None


def _covered(path: str, declared: Sequence[str]) -> bool:
    for d in declared:
        d = d.replace("\\", "/").rstrip("/")
        if d and (path == d or path.startswith(d + "/")):
            return True
    return False


def _deleted_after(root: Path, rel: str, marker: int) -> bool:
    """True when the nearest existing ancestor directory of ``rel`` changed at or after ``marker``."""
    parent = (root / rel).parent
    while True:
        try:
            return os.stat(parent).st_mtime_ns >= marker
        except OSError:
            if parent == root or parent == parent.parent:
                return False
            parent = parent.parent


def _tracked_edits(
    root: Path, marker: int, declared: Sequence[str], touched: Optional[Sequence[str]] = None
) -> Optional[tuple]:
    """``(sorted tracked edited paths, index entries)`` or ``None`` when the index cannot be parsed.
    With ``touched`` only those paths are examined (O(len(touched))); without it every tracked path is."""
    scanned = _stat_dirty(root) if touched is None else _stat_touched(root, touched)
    if scanned is None:
        return None
    now, entries = scanned
    root = Path(root)
    out = []
    for p, st in now.items():
        if _covered(p, declared):
            continue
        if st is None:
            if _deleted_after(root, p, marker):
                out.append(p)
            continue
        if st.st_mtime_ns < marker or _matches_index(root / p, entries[p].sha):
            continue
        out.append(p)
    return sorted(out), entries


def undeclared_edits(
    root: Path, record: Path, declared: Sequence[str], touched: Optional[Sequence[str]] = None
) -> list:
    """Sorted paths dirty now, modified at or after the stage marker, whose bytes are not the indexed
    blob, that no ``declared`` entry names or contains. Empty when there is no snapshot or no index.
    ``touched``, the run's own recorded touches, bounds the work to those paths (cost scales with
    ``len(touched)``, an in-place rewrite of one is seen); ``None`` examines every tracked path.
    Peer holds are the caller's filter."""
    marker = read_snapshot(record)
    if marker is None:
        return []
    scanned = _tracked_edits(root, marker, declared, touched)
    return [] if scanned is None else scanned[0]


def negative_space(
    root: Path, record: Path, declared: Sequence[str], touched: Optional[Sequence[str]] = None
) -> list:
    """Sorted ``declared`` file paths the run did not touch since the stage marker: an existing file
    whose mtime is before it, or a path that does not exist and is not in the index. A tracked path that
    is gone counts as touched (deleted), and so does a path named in ``touched`` (the run's recorded
    touches), which is not statted. Directory entries are skipped; cost is one ``stat`` per
    declared entry plus one index lookup per missing one, never a tree walk. Empty when there is no snapshot or index."""
    marker = read_snapshot(record)
    if marker is None:
        return []
    root = Path(root)
    recorded = {t.replace("\\", "/").strip("/") for t in touched or ()}
    out = set()
    missing = []
    for d in declared:
        rel = d.replace("\\", "/").strip("/")
        if not rel or d.endswith(("/", "\\")) or rel in recorded:
            continue
        try:
            st = os.stat(root / rel)
        except OSError:
            missing.append(rel)
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        if st.st_mtime_ns < marker:
            out.add(rel)
    if missing:
        from coordinator_core.git import git_index

        try:
            tracked = git_index.locate_identities(root, missing)
        except (git_index.IndexParseError, OSError):
            return []
        out.update(rel for rel in missing if rel not in tracked)
    return sorted(out)


_PRUNED_DIRS = frozenset({"__pycache__", ".pytest_cache", ".git"})


def _skipped(rel: str) -> bool:
    """True for a path in a non-product prefix or under a pruned directory."""
    return (rel + "/").startswith(_NON_PRODUCT_PREFIXES) or any(part in _PRUNED_DIRS for part in rel.split("/"))


def _untracked_new(root: Path, marker: int, entries, record_rel: Optional[str]) -> list:
    """Files absent from the index with mtime at or after ``marker``, found only in index-ancestor
    directories whose own mtime is at or after it, plus the full contents of directories new since it."""
    ancestors = {""}
    for rel in entries:
        if rel.startswith(_NON_PRODUCT_PREFIXES):
            continue
        parts = rel.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            ancestors.add("/".join(parts[:i]))
    out = []

    def _new_tree(rel_dir: str) -> None:
        for name, entry in _listing(root, rel_dir).items():
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if _skipped(rel) or (record_rel and (rel + "/").startswith(record_rel + "/")):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.stat(follow_symlinks=False).st_mtime_ns >= marker:
                        _new_tree(rel)
                elif rel not in entries and entry.stat(follow_symlinks=False).st_mtime_ns >= marker:
                    out.append(rel)
            except OSError:
                continue

    for rel_dir in ancestors:
        try:
            if os.stat(root / rel_dir if rel_dir else root).st_mtime_ns < marker:
                continue
        except OSError:
            continue
        for name, entry in _listing(root, rel_dir).items():
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if _skipped(rel) or (record_rel and (rel + "/").startswith(record_rel + "/")):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    # An indexed-ancestor directory is examined in its own right; any other is new or untracked-only.
                    if rel not in ancestors and entry.stat(follow_symlinks=False).st_mtime_ns >= marker:
                        _new_tree(rel)
                elif rel not in entries and entry.stat(follow_symlinks=False).st_mtime_ns >= marker:
                    out.append(rel)
            except OSError:
                continue
    return out


def run_edits(root: Path, record: Path, declared: Sequence[str] = ()) -> list:
    """Sorted repo-relative paths the run edited since the stage marker: tracked paths changed from
    the indexed blob (deletions included) and untracked-new files, with no ``declared`` exclusion
    (``declared`` is accepted for call-site symmetry with ``undeclared_edits`` and ignored). Skips
    non-product prefixes, the record dir and anything under ``__pycache__``/``.pytest_cache``/``.git``.
    Empty when there is no snapshot or no index. No git spawn; ignore filtering and peer holds are
    the caller's."""
    marker = read_snapshot(record)
    if marker is None:
        return []
    scanned = _tracked_edits(root, marker, ())
    if scanned is None:
        return []
    tracked, entries = scanned
    root = Path(root)
    record_rel = None
    try:
        record_rel = Path(record).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        pass
    found = {p for p in tracked if not _skipped(p)}
    found.update(_untracked_new(root, marker, entries, record_rel))
    return sorted(found)
