"""coordinator_core.write_guards.block_disarm_marker_sentinel_write --
hard-deny guard closing the file-write leg of the blanket-disarm marker's
un-creatable-by-agent boundary.

The marker basename comes from ``_blanket_disarm.MARKER_BASENAME``. Match
it in any directory so an alternate settings home gets the same check.
Keep the basename out of the refusal. Only writes are in scope.
invariant: Unexpected errors in check() must propagate. Never turn them into an allow.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from coordinator_core.write_guards._sentinel_write_guard import (
    extract_target_path,
    sentinel_write_denial,
)
from coordinator_core.bash_guards._blanket_disarm import MARKER_BASENAME

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 130

_SENTINEL_NAME = MARKER_BASENAME

_DENY_REASON = (
    "[disarm-marker guard] BLOCKED: this file disarms the guard suite; no "
    "self-grant.\n"
    "If a disarm is warranted, say so in your report.\n"
    "Read/remove stays allowed -- removal re-arms."
)


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None

    target = extract_target_path(tool_input)
    if not target:
        return None

    return sentinel_write_denial(target, _SENTINEL_NAME, _DENY_REASON, payload=payload)
