"""Windows directory-watch nomination of a session's fire receipts (interface; the watcher is not built yet).

Speculative: no caller in the tree consumes `supported`/`owner_fires` yet."""
from __future__ import annotations

import os
from pathlib import Path


def supported() -> bool:
    """True on hosts where the receipt-directory watch applies (Windows only)."""
    return os.name == "nt"


def owner_fires(registry: Path, session_id: str, generation: str | None) -> list[str] | None:
    """Fire ids in `registry` that may be owned by `session_id`, or None when the watch cannot vouch.

    None means the caller must take the authoritative registry scan; a list is a nomination only,
    never an ownership verdict: the caller re-reads each receipt."""
    return None
