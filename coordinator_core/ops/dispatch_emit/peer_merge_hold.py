"""Peer-merge hold: probe for a MERGE_HEAD another run owns, and the halt-commit deferral record.

A halt landing or run start cannot commit while a peer's merge is open. The deferral record lives at
`<RECORD_DIR_ROOT>/<run_id>/halt-commit-deferred.json` so a later drain can retry the halt commit.
Every read is a file read; no git spawn.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional, Union

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PEER_MERGE_HELD = "peer-merge-open"
HALT_DEFERRED_ON_PEER_MERGE = "halt-deferred-on-peer-merge"
DEFERRAL_NAME = "halt-commit-deferred.json"
PEER_MERGE_RETRY_AFTER_S = 30
UNKNOWN_OWNER = "unknown"
_SCHEMA = 1

RepoRoot = Union[str, Path]


def peer_merge_open(root: RepoRoot, run_id: str) -> Optional[str]:
    """The owning run id of an open merge this run does not own ("unknown" when the merge has no
    valid owner record); None when no merge is open or the open merge is `run_id`'s own."""
    from coordinator_core.git import merge_owner
    from coordinator_core.git.git_dir import resolve_git_dir

    if not (resolve_git_dir(root) / "MERGE_HEAD").exists():
        return None
    owner = merge_owner.owner(root)
    if owner == run_id:
        return None
    return owner or UNKNOWN_OWNER


def _deferral_path(root: RepoRoot, run_id: str) -> Path:
    if not isinstance(run_id, str) or not safe_id(run_id):
        raise ValueError(f"unsafe run id for a halt deferral: {run_id!r}")
    return Path(root) / RECORD_DIR_ROOT / run_id / DEFERRAL_NAME


def write_deferral(root: RepoRoot, run_id: str, params: dict) -> Path:
    """Atomically record the halt-commit params to retry once the peer merge clears. Returns the
    record path; ValueError on an unsafe run id."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    target = _deferral_path(root, run_id)
    payload = {"schema": _SCHEMA, "run_id": run_id, "params": params}
    atomic_write_bytes(target, (json.dumps(payload, indent=2, default=str) + "\n").encode("utf-8"), preserve_mode=False)
    return target


def _deferrals_in(root: RepoRoot) -> list[tuple[str, dict]]:
    base = Path(root) / RECORD_DIR_ROOT
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    found: list[tuple[str, dict]] = []
    for name in names:
        if not safe_id(name):
            continue
        try:
            data = json.loads((base / name / DEFERRAL_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        params = data.get("params")
        if data.get("schema") == _SCHEMA and data.get("run_id") == name and isinstance(params, dict):
            found.append((name, params))
    return found


def pending_deferral_sites(roots: list[RepoRoot]) -> list[tuple[Path, str, dict]]:
    """Every readable deferral across `roots` as (record_root, run_id, params), the first root's records
    first and each run id listed once (the earliest root wins). Never raises."""
    found: list[tuple[Path, str, dict]] = []
    seen: set[str] = set()
    for root in roots:
        for run_id, params in _deferrals_in(root):
            if run_id not in seen:
                seen.add(run_id)
                found.append((Path(root), run_id, params))
    return found


def pending_deferrals(root: RepoRoot, *more_roots: RepoRoot) -> list[tuple[str, dict]]:
    """Every readable deferral under `root` and any `more_roots` (e.g. the main checkout beside a
    linked worktree) as (run_id, params). An unreadable or malformed record is skipped. Never raises."""
    return [(run_id, params) for _, run_id, params in pending_deferral_sites([root, *more_roots])]


def clear_deferral(root: RepoRoot, run_id: str) -> bool:
    """Remove the run's deferral record. True when it is gone (absent counts); False when an
    OS error left it in place. Never raises."""
    try:
        _deferral_path(root, run_id).unlink()
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return True
