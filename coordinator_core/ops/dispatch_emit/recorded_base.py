"""The run's recorded base bytes of a path, and a rebase of the run's own delta onto HEAD."""

from __future__ import annotations

from pathlib import Path
from typing import Optional


def recorded_base_image(root: Path, rdir: Optional[Path], path: str) -> Optional[bytes]:
    """Bytes of ``path`` as the run saw it before its own edits, or ``None`` (caller falls back to HEAD).

    The stage-dirt snapshot's pre-stage blob wins; else the blob at the run's base commit
    (``_chain_run_base``); else ``None``. Never raises.
    """
    if rdir is None:
        return None
    try:
        from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

        sha = stage_dirt_snapshot.pre_stage_blobs(rdir).get(path)
        if sha:
            raw = stage_dirt_snapshot.pre_stage_bytes(rdir, sha)
            if raw is not None:
                return raw
        return _run_base_bytes(root, rdir, path)
    except Exception:  # noqa: BLE001 -- an unreadable record answers "no recorded base"
        return None


def _run_base_bytes(root: Path, rdir: Path, path: str) -> Optional[bytes]:
    from coordinator_core.git import rollback_check
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import land_run

    base = land_run._chain_run_base(rdir)
    if base is None:
        return None
    common = resolve_git_common_dir(root)
    blob = rollback_check._blob_at_commit(common, base, path)
    if not isinstance(blob, str):
        return None
    obj = read_object(common, blob)
    if obj is None or obj[0] != "blob":
        return None
    return obj[1]


def rebase_onto_head(base_lf: bytes, image_lf: bytes, head_lf: bytes) -> Optional[bytes]:
    """The base->image delta applied onto ``head_lf``; ``None`` when a hunk collides with HEAD.

    An unchanged HEAD (``base == head``) yields ``image`` unchanged. Never raises.
    """
    try:
        if base_lf == head_lf:
            return image_lf
        from coordinator_core.git import own_delta_merge

        return own_delta_merge.apply_own_delta(base_lf, image_lf, head_lf)
    except Exception:  # noqa: BLE001
        return None
