"""Pre-pass before a landing's worktree sync: reclaim a superseded run's uncommitted draft.

A worktree path whose bytes are the `run` blob an ENDED run recorded in `touched-blobs.json`, and which
differs from the landed blob, is that run's stale draft. `reclaim` copies the draft into the run's record
dir (`superseded-drafts/<path>` plus the `superseded-drafts.json` index), verifies the copy byte-equal, and
only then brings the worktree to the landed blob. Every other path stays in the returned plan for the
existing sync. Zero git spawns; never raises.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional, Tuple

from coordinator_core.git import checkin_attrs
from coordinator_core.git.worktree_sync import _EXEC_MODE, _SPECIAL_MODES, Entry, _blob, _read_ours
from coordinator_core.ops.dispatch_emit import stranded_sibling
from coordinator_core.ops.dispatch_emit.kept_work import fingerprint
from coordinator_core.session.record_homes import home_dir

DRAFTS_DIR = "superseded-drafts"
INDEX_FILE = "superseded-drafts.json"
_HALTED_FILE = "halted.json"


def _ended(run_dir: Path, cache: dict) -> bool:
    """True when the run's `halted.json` status is an ended one; a `resumed` marker is not (a successor
    may hold the same bytes as its own draft)."""
    from coordinator_core import warp_live

    if run_dir not in cache:
        marker = warp_live._read_json(run_dir / _HALTED_FILE)
        cache[run_dir] = bool(marker) and marker.get("status") in warp_live._ENDED_STATUSES
    return cache[run_dir]


def _draft_home(records: list, rel: str, wt_sha: str, ended_cache: dict) -> Optional[Path]:
    """Record dir of the newest ended run whose own entry for `rel` has `run == wt_sha`."""
    best: Optional[Tuple[float, Path]] = None
    for _run_id, run_dir, mtime, rec in records:
        entry = rec.get(rel)
        if not isinstance(entry, Mapping) or entry.get("run") != wt_sha:
            continue
        if not _ended(run_dir, ended_cache):
            continue
        if best is None or mtime > best[0]:
            best = (mtime, run_dir)
    return best[1] if best else None


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.draft.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _record_draft(run_dir: Path, rel: str, data: bytes, landed: Entry) -> bool:
    """Copy `data` to `<run_dir>/superseded-drafts/<rel>`, verify it, then append the index row."""
    dest = run_dir / DRAFTS_DIR / rel
    _write_atomic(dest, data)
    if dest.read_bytes() != data:
        return False
    index = run_dir / INDEX_FILE
    rows: dict = {}
    if index.exists():
        loaded = json.loads(index.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return False
        rows = loaded
    rows[rel] = {
        "draft": f"{DRAFTS_DIR}/{rel}",
        "landed": landed[1] if landed else None,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    _write_atomic(index, (json.dumps(rows, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return json.loads(index.read_text(encoding="utf-8")).get(rel) == rows[rel]


def _replace_worktree(root: Path, rel: str, data: bytes, ours: bytes, theirs: bytes, landed: Entry) -> bool:
    """Bring `root/rel` to the landed blob (`theirs`, check-in form) with `_sync_one`'s CRLF, exec-bit and
    re-read guards; False leaves the worktree untouched."""
    payload: Optional[bytes] = theirs
    if landed is None:
        payload = None
    elif data != ours:
        if b"\r" in theirs or ours.replace(b"\n", b"\r\n") != data:
            return False
        payload = theirs.replace(b"\n", b"\r\n")
    target = root / rel
    if payload is None:
        if _read_ours(root, rel) != (data, ours):
            return False
        target.unlink()
        return True
    tmp = target.with_name(f".{target.name}.{os.getpid()}.sync.tmp")
    try:
        tmp.write_bytes(payload)
        if os.name != "nt":
            perm = target.stat().st_mode & 0o777
            os.chmod(tmp, (perm | 0o111) if landed[0] == _EXEC_MODE else (perm & ~0o111))
        if _read_ours(root, rel) != (data, ours):
            return False
        os.replace(tmp, target)
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _reclaim_one(root: Path, common: Path, rel: str, landed: Entry, records: list, ended_cache: dict) -> bool:
    pure = PurePosixPath(rel)
    if pure.is_absolute() or ".." in pure.parts or not rel:
        return False
    if landed is not None and landed[0] in _SPECIAL_MODES:
        return False
    wt_sha = fingerprint(root, rel)
    if wt_sha is None or (landed is not None and wt_sha == landed[1]):
        return False
    run_dir = _draft_home(records, rel, wt_sha, ended_cache)
    if run_dir is None:
        return False
    if checkin_attrs.clean_filter_may_apply(root, rel) is not None:
        return False
    seen = _read_ours(root, rel)
    if seen is None or seen[0] is None:
        return False
    data, ours = seen
    theirs = _blob(common, landed)
    if theirs is None:
        return False
    if not _record_draft(run_dir, rel, data, landed):
        return False
    return _replace_worktree(root, rel, data, ours, theirs, landed)


def reclaim(root: Path, common: Path, plan: Mapping[str, Tuple[Entry, Entry]]) -> Tuple[dict, list]:
    """`(remaining plan, reclaimed paths)`. A plan path whose worktree blob is the `run` blob an ended
    run recorded for that same path, and differs from the landed blob, has its bytes kept under that
    run's `superseded-drafts/` and its worktree brought to the landed blob. A live or `resumed` run, an
    unmatched blob, or any failure leaves the path in the remaining plan, worktree untouched."""
    remaining = dict(plan)
    reclaimed: list = []
    if not remaining:  # invariant: an empty plan never lists the warp home (~45ms over 10k run dirs)
        return remaining, reclaimed
    try:
        root, common = Path(root), Path(common)
        records = stranded_sibling.read_records(Path(home_dir(str(root), "warp")))
        if not records:
            return remaining, reclaimed
        ended_cache: dict = {}
        for rel, (_parent, landed) in plan.items():
            try:
                if _reclaim_one(root, common, rel, landed, records, ended_cache):
                    reclaimed.append(rel)
                    del remaining[rel]
            except Exception:
                continue
    except Exception:
        pass
    return remaining, reclaimed
