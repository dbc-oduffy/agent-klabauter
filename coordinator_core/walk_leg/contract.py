"""walk_leg contract: walk-row and hosted-row classification, verdicts, lease and setting interfaces.

Pure module, no I/O.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Literal, Optional, Protocol, runtime_checkable

from coordinator_core.ops.dispatch_emit.em_only_act import code_deliverable, row_is_em_performed

WalkVerdict = Literal["PASS", "FAIL", "BLOCKED"]

_WALK_ID = re.compile(r"^(CLICK|V\d|capture)")
_HOSTED_CAPABILITY = re.compile(r"production|\bprod\b|vendor|hosted|\blive\b", re.IGNORECASE)


def is_hosted_row(raw: Dict[str, Any]) -> bool:
    """True when the row needs a real external vendor or production: `hosted: true`,
    `live_vendor: true`, or a `blocked_on.capability` naming production or a vendor.

    Fail closed: a hosted row is BLOCKED, never PASS, and wins over `is_walk_row`.
    """
    if raw.get("hosted") is True or raw.get("live_vendor") is True:
        return True
    blocked_on = raw.get("blocked_on")
    if isinstance(blocked_on, dict):
        capability = blocked_on.get("capability")
        if isinstance(capability, str) and _HOSTED_CAPABILITY.search(capability):
            return True
    return False


def is_walk_row(raw: Dict[str, Any]) -> bool:
    """True for a click-through row: `walk: true`, or an em-performed row whose id matches
    `^(CLICK|V\\d|capture)`. Never true for a memo-send or code_deliverable row.

    INVARIANT: `row_is_em_performed` stays True for walk rows; only the spine reclassifies them.
    """
    if raw.get("memo_send") or code_deliverable(raw):
        return False
    if raw.get("walk") is True:
        return True
    row_id = raw.get("id")
    return isinstance(row_id, str) and bool(_WALK_ID.match(row_id)) and row_is_em_performed(raw)


@runtime_checkable
class WalkLeaseLike(Protocol):
    """A box-wide lease serializing walks on one shared dev server; usable as a context manager."""

    def acquire(self, timeout: Optional[float] = None) -> bool:
        """Take the lease, waiting up to `timeout` seconds; False when not obtained."""
        ...

    def release(self) -> None:
        """Release a held lease."""
        ...

    def __enter__(self) -> "WalkLeaseLike": ...

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...


class WalkSettingMissing(KeyError):
    """A declared repo walk setting (e.g. the debug-login command) is absent; `.key` names it."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key
