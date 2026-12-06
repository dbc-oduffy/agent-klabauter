"""Process-global wall ceiling for a git spawn on a dispatch pool worker; None off the pool."""
from __future__ import annotations

from typing import Optional

pool_hold_secs: Optional[float] = None


def ceiling() -> Optional[float]:
    """Seconds a git spawn on this process may wait before the pool hold lapses; None off the pool."""
    return pool_hold_secs


def set_ceiling(secs: Optional[float]) -> None:
    """Set the ceiling for this process; None clears it."""
    global pool_hold_secs
    pool_hold_secs = None if secs is None else float(secs)
