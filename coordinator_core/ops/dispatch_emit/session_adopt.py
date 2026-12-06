"""Which dirty-at-baseline paths are the submitting session's own, unclaimed by any live peer.

Spawn-free: one own-stream touch-record walk, in-process hashing, one batched peer-contest read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional


def session_owned(root: Path, session_id: Optional[str], paths: Iterable[str]) -> list[str]:
    """The subset of `paths` (input order) whose current content hash equals `session_id`'s newest
    recorded touch hash and that no live peer session claims.

    Fails closed: a falsy `session_id`, an unreadable own stream, or a contest read that raises or
    does not return a mapping adopts nothing. A claim owned by `session_id` itself never vetoes.
    """
    if not session_id:
        return []
    wanted = list(dict.fromkeys(p for p in paths if isinstance(p, str) and p))
    if not wanted:
        return []
    try:
        from coordinator_core.session import touch_record

        recorded = touch_record.last_seen_hashes(session_id, wanted, root)
        candidates = []
        for p in wanted:
            seen = recorded.get(p)
            if seen is not None and seen == touch_record.compute_content_hash(Path(root) / p):
                candidates.append(p)
    except Exception:
        return []
    if not candidates:
        return []
    try:
        from coordinator_core.session import scope

        contested = scope.contested_by_live_peers(candidates, session_id, cwd=str(root))
    except Exception:
        return []
    if not isinstance(contested, dict):
        return []
    return [p for p in candidates if not contested.get(p)]
