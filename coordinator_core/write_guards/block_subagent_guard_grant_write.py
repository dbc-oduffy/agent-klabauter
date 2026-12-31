"""coordinator_core.write_guards.block_subagent_guard_grant_write — deny a
dispatched subagent's Write/Edit/MultiEdit/NotebookEdit against EITHER
EM-guard-grant artifact: the durable record, or the DR-260 unlock sentinel
itself.

Use the grant filename and sentinel prefix from their writers. Check every
session directory under the resolved common directory and both temporary
roots used by ``guard_unlock_sentinel.sentinel_path``. The subagent may name
another session, so checking only the current id would miss those writes.

Collapse traversal before matching the record shape. Fold case on both
sides of the comparison. Keep the path and the grant mechanism out of the
subagent message.
invariant: Unexpected errors in check() must propagate. Never turn them into an allow.
"""

from __future__ import annotations

import posixpath
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from coordinator_core.bash_guards._helpers import operator_override_note
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.session.em_guard_grant import _GRANT_FILENAME
from coordinator_core.session.guard_unlock_sentinel import _SENTINEL_PREFIX
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.temp_layout import fleet_temp_root
from coordinator_core.write_guards._case_fold_path import casefold_path
from coordinator_core.write_guards._repo_root import resolve_repo_root

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]

PRIORITY = 47

_INTERCEPTED_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

_OVERRIDE_ENV_VAR = "COORDINATOR_OVERRIDE_SUBAGENT_GUARD_GRANT_WRITE"


def _normalize_path(file_path: str) -> str:
    normalized = file_path.replace("\\", "/")
    is_unc = normalized.startswith("//")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    if is_unc and not normalized.startswith("//"):
        normalized = "/" + normalized
    return normalized


def _collapse_traversal(abs_path: str) -> str:
    is_unc = abs_path.startswith("//")
    collapsed = posixpath.normpath(abs_path)
    if is_unc and not collapsed.startswith("//"):
        collapsed = "/" + collapsed
    return collapsed


def _extract_file_path(payload: Dict[str, Any]) -> str:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    return tool_input.get("file_path") or tool_input.get("notebook_path") or ""


def _resolve_git_common_dir(cwd: Optional[str]) -> Optional[str]:
    repo_root = resolve_repo_root(cwd)
    if not repo_root:
        return None
    return str(resolve_git_common_dir(Path(repo_root)))


def _resolve_abs_candidate(normalized_file_path: str, base_dir: str) -> str:
    if normalized_file_path.startswith("/") or (
        len(normalized_file_path) >= 2 and normalized_file_path[1] == ":"
    ):
        abs_candidate = normalized_file_path
    else:
        abs_candidate = _normalize_path(str(Path(base_dir) / normalized_file_path))
    return _collapse_traversal(abs_candidate)


def _is_grant_record_path(normalized_file_path: str, common_dir: str) -> bool:
    """Match a grant record in any session under the resolved common directory."""
    abs_candidate_cf = casefold_path(
        _resolve_abs_candidate(normalized_file_path, common_dir)
    )

    sessions_root = casefold_path(
        _normalize_path(str(hub_for_common(Path(common_dir)))).rstrip("/")
        + "/"
    )

    if not abs_candidate_cf.startswith(sessions_root):
        return False

    remainder = abs_candidate_cf[len(sessions_root):]
    parts = remainder.split("/")
    # <sid>/<_GRANT_FILENAME> -- exactly two remaining path segments.
    return (
        len(parts) == 2
        and parts[0] != ""
        and parts[1] == casefold_path(_GRANT_FILENAME)
    )


def _is_sentinel_path(normalized_file_path: str) -> bool:
    """``True`` iff ``normalized_file_path`` resolves to a file directly
    under the resolved platform temp directory whose basename starts with
    ``guard_unlock_sentinel._SENTINEL_PREFIX``.

    Deliberately matches the WHOLE sentinel-filename family, not one
    ``(session_id, guard_name)`` pair — see module docstring PATH-
    RESOLUTION aspect, leg (2). ``base_dir`` for a relative candidate is
    the resolved temp dir itself: an attacker-controlled ``cwd`` is not a
    plausible base for a sentinel drop (the real writer always resolves
    via ``tempfile.gettempdir()``, never a repo-relative path), so a
    relative candidate is resolved against the temp dir the same way an
    absolute one is compared against it.
    """
    base_dir = str(Path(tempfile.gettempdir()))
    homes = {
        casefold_path(_normalize_path(base_dir)).rstrip("/"),
        casefold_path(_normalize_path(str(fleet_temp_root()))).rstrip("/"),
    }
    abs_candidate = casefold_path(_resolve_abs_candidate(normalized_file_path, base_dir))

    parent, _, basename = abs_candidate.rpartition("/")
    if parent not in homes:
        return False
    return basename.startswith(_SENTINEL_PREFIX.casefold())


def _deny_reason(file_path: str, payload: Optional[Dict[str, Any]] = None) -> str:
    _note = operator_override_note(_OVERRIDE_ENV_VAR, payload=payload)
    return (
        "BLOCKED: this write is not available to a dispatched agent.\n\n"
        "Report BLOCKED to your EM instead:\n"
        f"  Target: `{file_path}`\n"
        "  Reason: this artifact is EM-managed, not subagent-writable."
        + ("\n\n" + _note if _note else "")
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tool_name = payload.get("tool_name") or ""
    if tool_name not in _INTERCEPTED_TOOLS:
        return None

    agent_id = payload.get("agent_id") or ""
    if not agent_id:
        return None

    file_path = _extract_file_path(payload)
    if not file_path:
        return None

    normalized = _normalize_path(file_path)

    if _is_sentinel_path(normalized):
        reason = _deny_reason(file_path, payload)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    cwd = payload.get("cwd")
    common_dir = _resolve_git_common_dir(cwd)
    if not common_dir:
        return None

    if not _is_grant_record_path(normalized, common_dir):
        return None

    reason = _deny_reason(file_path, payload)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
