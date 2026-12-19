"""One-line scan report for the engine's export checks: what was read, what it needs, and the child's priority."""

from __future__ import annotations

import os
import sys
from typing import Optional, Sequence

LIST_CAP = 20


def read_priority(pid: int) -> str:
    """The live child's CPU priority (``nice N``, or the Windows class name), read back; ``unknown`` when unreadable."""
    try:
        if sys.platform == "win32":
            import psutil

            names = {
                psutil.IDLE_PRIORITY_CLASS: "Idle",
                psutil.BELOW_NORMAL_PRIORITY_CLASS: "BelowNormal",
                psutil.NORMAL_PRIORITY_CLASS: "Normal",
                psutil.ABOVE_NORMAL_PRIORITY_CLASS: "AboveNormal",
                psutil.HIGH_PRIORITY_CLASS: "High",
                psutil.REALTIME_PRIORITY_CLASS: "Realtime",
            }
            value = psutil.Process(pid).nice()
            return names.get(value, f"class {int(value)}")
        return f"nice {os.getpriority(os.PRIO_PROCESS, pid)}"
    except Exception:  # noqa: BLE001 -- an exited or foreign child reads as unknown
        return "unknown"


def _listing(items: Sequence[str]) -> str:
    shown = list(items)[:LIST_CAP]
    return f"{len(items)} [{', '.join(shown)}]"


def render(
    check: str,
    scanned: Sequence[str],
    needs: Sequence[str],
    whole_tree_reason: Optional[str],
    priority: Optional[str],
) -> str:
    """``<check>: scanned=<n> [..] needs=<n> [..] whole_tree=no|<reason> priority=<read_priority string|none>``.

    A list longer than LIST_CAP prints its count and the first LIST_CAP entries."""
    tree = whole_tree_reason.strip() if whole_tree_reason and whole_tree_reason.strip() else "no"
    prio = priority if priority else "none"
    return f"{check}: scanned={_listing(scanned)} needs={_listing(needs)} whole_tree={tree} priority={prio}"
