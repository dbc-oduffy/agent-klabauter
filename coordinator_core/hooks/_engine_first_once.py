"""coordinator_core.hooks._engine_first_once — once-per-session claim for engine-first advisories.

Purpose: `claim_once(session_id, key)` answers True exactly once per (session, key) so an
advisory emitter can speak a single time per session and stay silent after. The claim is an
exclusive-create sentinel file under the managed Temp dir, the same root as the
first-Agent-dispatch sentinel. Every failure answers False: silence is the safe side.
"""

from __future__ import annotations

import hashlib
import os
import re

_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


def _sentinel_root() -> str:
    """Directory holding the claim sentinels; tests repoint this one seam."""
    from coordinator_core.hooks.postuse_advisory_dispatch import _managed_tmpdir

    return _managed_tmpdir()


def _sentinel_path(root: str, session_id: str, key: str) -> str:
    sid = _UNSAFE.sub("_", session_id)
    k = _UNSAFE.sub("_", key)
    digest = hashlib.sha256(f"{session_id}\0{key}".encode("utf-8")).hexdigest()[:12]
    return os.path.join(root, f"engine-first-once-{k}-{sid}-{digest}")


def claim_once(session_id: str, key: str) -> bool:
    """True the first time (session_id, key) is claimed, False on every later call.

    An empty session_id or key, or any I/O error, answers False (silence).
    """
    if not session_id or not key:
        return False
    try:
        root = _sentinel_root()
        os.makedirs(root, exist_ok=True)
        with open(_sentinel_path(root, session_id, key), "x", encoding="utf-8"):
            pass
    except Exception:
        return False
    return True
