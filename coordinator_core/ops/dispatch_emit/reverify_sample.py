"""Content-hash a run's own paths and name which changed since: `review.reverify.sample` and `review.reverify.changed_since`.

Hashing is in-process (hashlib over file bytes): no mtime, no git spawn, identical on every OS.
`review.reverify.sample` at default paths also returns the run's hook-recorded writes outside its declared scope.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import ask_contract, test_leg_freshness
from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths

SAMPLE_OP = "review.reverify.sample"
CHANGED_SINCE_OP = "review.reverify.changed_since"
_ABSENT = (FileNotFoundError, NotADirectoryError, IsADirectoryError)


def _safe_relative(rel: str) -> Optional[Path]:
    relative = Path(rel)
    if not rel or relative.is_absolute() or ".." in relative.parts:
        return None
    return relative


def _hash(repo_root: Path, rel: str) -> Optional[str]:
    relative = _safe_relative(rel)
    if relative is None:
        return None
    try:
        return hashlib.sha256((repo_root / relative).read_bytes()).hexdigest()
    except _ABSENT:
        return None


def own_paths(repo_root, run_id: str) -> list[str]:
    """The run's own repo-relative paths: manifest own-diff paths, then widened paths, deduplicated, first-seen order.

    An unreadable or absent manifest contributes none.
    """
    run_dir = ask_contract.record_dir(Path(repo_root), run_id)
    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    out: list[str] = []
    for rel in [*test_leg_freshness._own_diff_paths(manifest), *widened_paths(run_dir)]:
        if rel not in out:
            out.append(rel)
    return out


def sample(repo_root, paths: Sequence[str]) -> Dict[str, Optional[str]]:
    """`{path: sha256 hex of the file's bytes | None}`; None for an absent file, a directory or an unsafe path."""
    root = Path(repo_root)
    return {p: _hash(root, p) for p in paths}


def changed_since(repo_root, taken: Mapping[str, Optional[str]]) -> list[str]:
    """Sorted paths of `taken` whose current hash differs from the sampled one (deleted and created included)."""
    root = Path(repo_root)
    return sorted(p for p, digest in taken.items() if _hash(root, p) != digest)


def _worktree(repo_root: Optional[Path]) -> Path:
    if repo_root is None:
        raise ValueError("no repo root")
    from coordinator_core.lifecycle import main_worktree_root

    return Path(main_worktree_root(repo_root))


def _may_write(declared: Sequence[str], path: str) -> bool:
    """True when `path` is a declared path or sits under a declared directory (an entry may end in a slash)."""
    for entry in declared:
        base = entry.replace("\\", "/").rstrip("/")
        if base and (path == base or path.startswith(base + "/")):
            return True
    return False


def written_outside_scope(repo_root, run_id: str) -> Dict[str, Optional[str]]:
    """`{path: blob sha | None}` the hook recorded for `run_id`, less every path the run may write: the manifest's
    `review_declared_paths` (a directory covers its contents) and the widened paths.

    An absent `write_prints.json` is an empty map. Raises ValueError when the file is present but unreadable.
    """
    from coordinator_core.ops.dispatch_emit import run_write_prints

    root = Path(repo_root)
    if not run_write_prints._prints_path(root, run_id).exists():
        return {}
    prints = run_write_prints.read(root, run_id)
    if prints is None:
        raise ValueError(f"write_prints.json of run {run_id} is unreadable")
    run_dir = ask_contract.record_dir(root, run_id)
    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    declared = manifest.get("review_declared_paths") if isinstance(manifest, dict) else None
    allowed = [p for p in [*(declared if isinstance(declared, list) else ()), *widened_paths(run_dir)] if isinstance(p, str)]
    return {p: sha for p, sha in prints.items() if not _may_write(allowed, p)}


@register_op(SAMPLE_OP)
def _sample_handler(params: dict, repo_root: Path | None = None) -> Dict[str, Any]:
    """JSON-RPC "review.reverify.sample": params `run_id` (str) and optional `paths` (list[str], default the run's
    own paths); replies `{sample: {path: sha256 | null}, written: {path: blob sha | null}}`, or
    `{error, refused: "reverify-sample"}`. `written` is the run's hook-recorded writes outside its
    `review_declared_paths` and widened paths, empty when none were recorded; it is returned only when `paths` is
    omitted. A present but unreadable `write_prints.json` replies the error."""
    run_id, paths = params.get("run_id"), params.get("paths")
    if not isinstance(run_id, str) or not run_id:
        return {"error": "params.run_id (str) is required", "refused": "reverify-sample"}
    if paths is not None and not (isinstance(paths, list) and all(isinstance(p, str) for p in paths)):
        return {"error": "params.paths must be a list of str", "refused": "reverify-sample"}
    try:
        root = _worktree(repo_root)
        if paths is not None:
            return {"sample": sample(root, paths)}
        return {"sample": sample(root, own_paths(root, run_id)), "written": written_outside_scope(root, run_id)}
    except (OSError, ValueError) as exc:
        return {"error": str(exc), "refused": "reverify-sample"}


@register_op(CHANGED_SINCE_OP)
def _changed_since_handler(params: dict, repo_root: Path | None = None) -> Dict[str, Any]:
    """JSON-RPC "review.reverify.changed_since": params `sample` (the `review.reverify.sample` reply's map);
    replies `{changed: [paths]}`, or `{error, refused: "reverify-sample"}`."""
    taken = params.get("sample")
    if not isinstance(taken, dict) or not all(
        isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in taken.items()
    ):
        return {"error": "params.sample (map of path to sha256 or null) is required", "refused": "reverify-sample"}
    try:
        return {"changed": changed_since(_worktree(repo_root), taken)}
    except (OSError, ValueError) as exc:
        return {"error": str(exc), "refused": "reverify-sample"}
