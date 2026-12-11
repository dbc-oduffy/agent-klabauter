"""coordinator_core.orientation.read_cache — on-demand read of the orientation cache.

READ op: returns the per-repo ``state/orientation_cache.md`` text and its age. An
absent or unreadable cache is a typed refusal naming the regenerate CLI, never an
empty success.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.orientation.regenerate_cache import resolve_cache_file

REGENERATE_CLI = "coordinator/bin/regenerate-orientation-cache"

_GENERATED_AT_RE = re.compile(r"^generated_at:\s*(\S+)\s*$", re.MULTILINE)


def _refusal(reason: str, cache_file: Optional[Path], detail: str) -> dict:
    return {
        "ok": False,
        "error": reason,
        "cache_file": str(cache_file) if cache_file else None,
        "detail": detail,
        "remedy": f"run {REGENERATE_CLI} (or op orientation.regenerate_cache) to build the cache",
    }


def _age_seconds(text: str, cache_file: Path) -> Optional[int]:
    m = _GENERATED_AT_RE.search(text[:2048])
    if m:
        try:
            stamp = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            return max(0, int(time.time() - stamp.timestamp()))
        except ValueError:
            pass
    try:
        return max(0, int(time.time() - cache_file.stat().st_mtime))
    except OSError:
        return None


def read_cache(repo_root: Path) -> dict:
    """Return ``{"ok": True, "text", "cache_file", "age_seconds"}`` for *repo_root*'s
    orientation cache, or a typed refusal dict (``ok`` False, ``error``, ``remedy``)
    when the cache is absent, unreadable or empty."""
    try:
        cache_file = resolve_cache_file(Path(repo_root))
    except RuntimeError as exc:
        return _refusal("orientation_cache_unresolvable", None, str(exc))
    if not cache_file.is_file():
        return _refusal("orientation_cache_absent", cache_file, "no cache file at this path")
    try:
        text = cache_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return _refusal("orientation_cache_unreadable", cache_file, str(exc))
    if not text.strip():
        return _refusal("orientation_cache_empty", cache_file, "cache file is empty")
    return {
        "ok": True,
        "text": text,
        "cache_file": str(cache_file),
        "age_seconds": _age_seconds(text, cache_file),
    }


@register_op("orientation.read_cache")
async def _orientation_read_cache(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC 'orientation.read_cache' handler.

    READ-only: returns the per-repo state/orientation_cache.md text and age, or a
    typed refusal naming the regenerate CLI when no cache exists.

    repo_root is the per-request resolved repo root; fails loud when None.
    """
    if repo_root is None:
        raise ValueError(
            "orientation.read_cache requires a per-repo dispatch key (_origin_worktree); "
            "repo_root is None."
        )
    return read_cache(Path(repo_root))
