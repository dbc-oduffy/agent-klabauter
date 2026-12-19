"""Set a dead session's uncommitted tracked edits aside as a recoverable record.

The push sweeper's merge recovery uses this when `read-tree -m -u` refuses a
tracked path a dead session left dirty: attribute the blocking paths, write a
blob+diff record under the git common dir, restore the paths to the old tip,
and later 3-way-restore the edit. Nothing here commits, stashes or deletes a
record.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, TypedDict

from coordinator_core.lifecycle import git_common_dir
from coordinator_core.ops.ceremony import git_native

#: Session id the sweeper presents when asking who else holds a path.
_SWEEPER_SID = "push-sweeper"
#: Holder name for a path no session can be shown to hold.
UNATTRIBUTED = "unattributed"
_RECORD_FILE = "record.json"


class Holding(TypedDict):
    """Who holds one path and whether every holder is provably dead."""

    holders: List[str]
    dead: bool


def _literal(paths) -> List[str]:
    return [f":(literal){p}" for p in paths]


def _nul_paths(stdout: str) -> List[str]:
    return [p for p in stdout.split("\0") if p]


def blocking_dirty_paths(worktree_root, old_sha: str, new_sha: str) -> List[str]:
    """Tracked paths changed `old_sha`->`new_sha` that are also dirty against `old_sha`.

    Returns [] when either git probe fails (the caller then declines as before).
    """
    changed = git_native._git(
        ["diff-tree", "-r", "--name-only", "-z", "--diff-filter=MD", old_sha, new_sha],
        cwd=worktree_root,
    )
    if not changed.ok:
        return []
    candidates = _nul_paths(changed.stdout)
    if not candidates:
        return []
    dirty: List[str] = []
    for chunk in git_native._chunk_paths(candidates):
        probe = git_native._git(
            ["diff-index", "--name-only", "-z", old_sha, "--", *_literal(chunk)],
            cwd=worktree_root,
        )
        if not probe.ok:
            return []
        dirty.extend(_nul_paths(probe.stdout))
    return dirty


def attribute(worktree_root, paths) -> Dict[str, Holding]:
    """Holders of each path, `dead` only when every holder is provably dead.

    Dead needs at least one write-kind claimant, no live claimant, and
    `contested_by_live_peers` answering `{}` for the path. Any exception,
    `None` or `UNANSWERABLE` fails closed (`dead` False).
    """
    paths = list(paths)
    unknown = {p: Holding(holders=[UNATTRIBUTED], dead=False) for p in paths}
    if not paths:
        return {}
    try:
        from coordinator_core.session import claim_index, touch_record
        from coordinator_core.session.scope import contested_by_live_peers

        cwd = str(worktree_root)
        found = claim_index.lookup(sorted(paths), cwd=cwd)
        kinds_by_path = getattr(found, "recorded_kind", None) or {}
        contest = contested_by_live_peers(paths, _SWEEPER_SID, cwd)
        live: Dict[str, bool] = {}
        out: Dict[str, Holding] = {}
        for path in paths:
            claimants = list(found.get(path, []))
            if claim_index.UNANSWERABLE in claimants:
                out[path] = Holding(holders=[UNATTRIBUTED], dead=False)
                continue
            kinds = kinds_by_path.get(path, {})
            owners = sorted(
                {o for o in claimants if touch_record.kind_blocks_a_peer_commit(kinds.get(o))}
            )
            if not owners:
                out[path] = Holding(holders=[UNATTRIBUTED], dead=False)
                continue
            for owner in owners:
                if owner not in live:
                    live[owner] = bool(touch_record.session_live(owner, cwd))
            owner_live = [o for o in owners if live[o]]
            contested = contest is None or bool(contest.get(path))
            if owner_live:
                out[path] = Holding(holders=owner_live, dead=False)
            else:
                out[path] = Holding(holders=owners, dead=contest is not None and not contested)
            if contest is not None and contest.get(path):
                merged = sorted(set(out[path]["holders"]) | set(contest[path]))
                out[path] = Holding(holders=merged, dead=False)
        return out
    except Exception:
        return unknown


def _records_root(worktree_root) -> Path:
    return git_common_dir(Path(worktree_root)) / "coordinator" / "dirt-aside"


def _write_record(record_dir: Path, record: dict) -> None:
    record_dir.mkdir(parents=True, exist_ok=True)
    tmp = record_dir / f"{_RECORD_FILE}.tmp"
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, record_dir / _RECORD_FILE)


def set_aside(worktree_root, paths, old_sha: str, holders: Optional[Dict[str, List[str]]] = None) -> str:
    """Record `paths`' worktree edits (blob + diff), then restore them to `old_sha`.

    The record is written before any path is restored; any failure before that
    raises `RuntimeError` and leaves every path as it was. Returns the record id.
    """
    paths = list(paths)
    root = Path(worktree_root)
    holders = holders or {}
    present = [p for p in paths if (root / p).is_file()]
    blobs: Dict[str, Optional[str]] = {p: None for p in paths}
    if present:
        hashed = git_native._git(["hash-object", "-w", "--", *present], cwd=root)
        shas = hashed.stdout.split()
        if not hashed.ok or len(shas) != len(present):
            raise RuntimeError(f"dirt-aside hash-object failed: {hashed.stderr.strip()}")
        blobs.update(dict(zip(present, shas)))
    diff = git_native._git(
        ["diff", "--binary", old_sha, "--", *_literal(paths)], cwd=root, timeout=120.0
    )
    if not diff.ok:
        raise RuntimeError(f"dirt-aside diff failed: {diff.stderr.strip()}")
    record_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
    record = {
        "record_id": record_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "old_sha": old_sha,
        "paths": {p: {"blob": blobs[p], "holders": list(holders.get(p, []))} for p in paths},
        "diff": diff.stdout,
        "restored": False,
    }
    _write_record(_records_root(root) / record_id, record)
    reset = git_native._git(
        ["restore", f"--source={old_sha}", "--staged", "--worktree", "--", *_literal(paths)],
        cwd=root,
    )
    if not reset.ok:
        raise RuntimeError(f"dirt-aside restore to {old_sha} failed: {reset.stderr.strip()}")
    return record_id


def _load(worktree_root, record_id: str) -> dict:
    return json.loads((_records_root(worktree_root) / record_id / _RECORD_FILE).read_text(encoding="utf-8"))


def restore(worktree_root, record_id: str) -> Dict[str, List[str]]:
    """3-way-apply a record's diff as unstaged worktree dirt.

    Returns `{restored, conflicted}`. A conflicting path is returned to HEAD
    and listed; the record is kept, and marked restored once nothing conflicts.
    """
    root = Path(worktree_root)
    record = _load(root, record_id)
    paths = list(record["paths"])
    applied = git_native._git(
        ["apply", "--3way", "--binary", "-"], cwd=root, input_data=record["diff"], timeout=120.0
    )
    unmerged = git_native._git(["ls-files", "-u", "-z"], cwd=root)
    conflicted: List[str] = []
    if unmerged.ok:
        unmerged_names = {e.split("\t", 1)[1] for e in unmerged.stdout.split("\0") if "\t" in e}
        conflicted = [p for p in paths if p in unmerged_names]
    if not applied.ok and not conflicted:
        conflicted = paths
    if conflicted:
        git_native._git(
            ["restore", "--source=HEAD", "--staged", "--worktree", "--", *_literal(conflicted)],
            cwd=root,
        )
    restored = [p for p in paths if p not in conflicted]
    if restored:
        git_native._git(["restore", "--staged", "--", *_literal(restored)], cwd=root)
    if not conflicted:
        record["restored"] = True
        _write_record(_records_root(root) / record_id, record)
    return {"restored": restored, "conflicted": conflicted}


def list_records(worktree_root) -> List[dict]:
    """Every readable record (newest last), the diff text omitted."""
    base = _records_root(worktree_root)
    if not base.is_dir():
        return []
    out: List[dict] = []
    for entry in sorted(base.iterdir()):
        try:
            record = json.loads((entry / _RECORD_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        record.pop("diff", None)
        out.append(record)
    return out
