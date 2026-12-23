"""coordinator_core.hooks.guard_grep_tool_scope -- deny a Grep tool call whose target is box poison.

``evaluate(params)`` returns a deny envelope or None. The target is ``tool_input.path``, else the
event cwd; the one classifier is ``guard_recursive_grep_repo_root._classify_search_target``, and any
class other than ``scoped`` is denied. Fail-open: any failure or a missing input returns None.
"""

from __future__ import annotations

import os
from typing import Optional

from coordinator_core._hook_envelope import payload_of
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core import request_cwd

GUARD_NAME = "guard-grep-tool-scope"

# invariant: production's exact text; the "[guard]" prefix is not the "[coordinator]" stamp
# `_hook_envelope.deny` adds, so the envelope is built here.
_DENY_TEXT = (
    "[guard] DENY-GREP-TOOL-SCOPE: non-scoped Grep target ({cls}) is box poison. "
    "Use the project index (`project_symbol`, `project_semantic_search`) for discovery or supply a scoped file or subpath. "
    "A file-type glob does not lift this denial."
)


def evaluate(params: dict) -> Optional[dict]:
    """The deny envelope for a non-scoped Grep target, else None (any failure is None)."""
    try:
        params = payload_of(params)
        if params.get("tool_name") != "Grep":
            return None
        tool_input = params.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            cwd = request_cwd.current()
        target = tool_input.get("path")
        if not isinstance(target, str) or not target:
            target = cwd

        from coordinator_core.bash_guards.guard_recursive_grep_repo_root import _classify_search_target

        cls = _classify_search_target(target, cwd)
        if cls == "scoped":
            return None
        agent_id = params.get("agent_id")
        session_id = params.get("session_id")
        envelope = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": _DENY_TEXT.format(cls=cls),
            }
        }
        return apply_guard_level(
            GUARD_NAME,
            envelope,
            subagent=isinstance(agent_id, str) and bool(agent_id),
            session_id=session_id if isinstance(session_id, str) else "",
            cwd=cwd,
        )
    except Exception:  # noqa: BLE001 -- a guard that cannot judge stays silent
        return None
