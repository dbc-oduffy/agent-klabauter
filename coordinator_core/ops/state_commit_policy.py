"""State commit policy: the one cross-box allowlist, blob thresholds and retention window for `state/`.

Every writer (git pre-commit CLI, `commit_v2` gates, halt/land commits) and the retention prune read
these constants and call `state_blob_violations`; no second check body exists.
"""
from __future__ import annotations

from pathlib import PurePosixPath
from typing import Callable, Iterable, Optional

from coordinator_core.session.record_homes import home_rel

#: Top-level files of `state/warp/<run_id>/` that are committed because another box needs them.
CROSS_BOX_RECORD_FILES = frozenset({"halted.json", "kept.json"})
#: A committed `state/` blob larger than this many bytes is refused.
STATE_BLOB_MAX_BYTES = 262144
#: An uncommitted `state/warp/<run_id>/` dir idle longer than this many seconds is prunable.
STATE_RUN_RETENTION_SECONDS = 14 * 86400

STATE_PREFIX = "state/"
_BINARY_SNIFF_BYTES = 8000


def _norm(rel: str) -> str:
    return str(rel).replace("\\", "/").lstrip("/")


def is_cross_box_record(rel: str) -> bool:
    """True when `rel` is a top-level allowlisted file of `state/warp/<run_id>/` (never a nested one)."""
    parts = PurePosixPath(_norm(rel)).parts
    root = PurePosixPath(home_rel("warp")).parts
    if len(parts) != len(root) + 2 or parts[: len(root)] != root:
        return False
    return parts[-1] in CROSS_BOX_RECORD_FILES


def state_blob_violations(
    paths: Iterable[str], read_bytes: Callable[[str], Optional[bytes]]
) -> list[str]:
    """Refusal lines for `paths` under `state/` that are binary (NUL in the first 8000 bytes) or oversize.

    `read_bytes(path)` returns the blob's bytes, or None when unreadable (skipped, fail-open).
    Spawns nothing; paths are normalised to posix and non-`state/` paths are ignored.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        path = _norm(raw)
        if not path.startswith(STATE_PREFIX) or path in seen:
            continue
        seen.add(path)
        data = read_bytes(path)
        if data is None:
            continue
        if b"\x00" in data[:_BINARY_SNIFF_BYTES]:
            out.append(f"{path}: binary")
        elif len(data) > STATE_BLOB_MAX_BYTES:
            out.append(f"{path}: {len(data)} bytes > STATE_BLOB_MAX_BYTES")
    return out
