"""Refuse a handoff write that claims a Codex session child is still running.

A Write, Edit, or MultiEdit under ``state/handoffs/`` whose new text contains
the literal ``job is running`` is denied when any
``detached_job_pids`` entry is a Codex session child, or when that list is
absent or empty and this process is one. A list that is present but not
integers is denied. Every listed pid being ``NOT-A-CHILD`` allows the write.

``COORDINATOR_CUSTODY_FORCE_REFUSED=1`` makes every pid ``REFUSED session-child``.
trap: the variable cannot allow a write.
"""

from __future__ import annotations

import importlib.util
import os
import posixpath
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit"]
PRIORITY = 63

PHRASE = "job is running"
DENY_REASON = "running job is a child of this Codex session"
_FORCE_REFUSED = "COORDINATOR_CUSTODY_FORCE_REFUSED"
_NOT_A_CHILD = "NOT-A-CHILD"
_REFUSED = "REFUSED session-child"

HANDOFF_PATH_RE = re.compile(r"(^|/)state/handoffs/[^/].*$", re.IGNORECASE)
_FM_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*$", re.M | re.S)
_PID_KEY_RE = re.compile(r"(?m)^detached_job_pids[ \t]*:[ \t]*(.*)$")
_PID_ITEM_RE = re.compile(r"^[ \t]*-[ \t]*(\d+)[ \t]*$")


class _UnparseablePids:
    """``detached_job_pids`` was present and not a list of integers."""


_UNPARSEABLE_PIDS = _UnparseablePids()


def _as_ints(tokens: List[str]):
    try:
        return [int(token) for token in tokens]
    except ValueError:
        return _UNPARSEABLE_PIDS


def normalize(file_path: str) -> str:
    normalized = file_path.replace("\\", "/")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def resolve_against_cwd(file_path: str, cwd: Optional[str]) -> str:
    """Resolve a possibly-relative path against the payload's cwd."""
    normalized = normalize(file_path)
    absolute = normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":")
    if not absolute:
        normalized = normalize(str(Path(cwd or ".") / normalized))
    return posixpath.normpath(normalized)


def _session_detach():
    """coordinator/bin/lib/session_detach.py, loaded by path once."""
    mod = sys.modules.get("session_detach")
    if mod is not None and hasattr(mod, "custody_verdict"):
        return mod
    path = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "lib" / "session_detach.py"
    spec = importlib.util.spec_from_file_location("session_detach", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load session_detach from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return mod


def _verdict(pid: int) -> str:
    if os.environ.get(_FORCE_REFUSED) == "1":
        return _REFUSED
    try:
        return _session_detach().custody_verdict(int(pid))
    except Exception:
        return _NOT_A_CHILD


def _is_handoff(file_path: str, cwd: Optional[str]) -> bool:
    if HANDOFF_PATH_RE.search(normalize(file_path)) is None:
        return False
    return HANDOFF_PATH_RE.search(resolve_against_cwd(file_path, cwd)) is not None


def _incoming_text(tool_input: Dict[str, Any]) -> str:
    parts: List[str] = []
    content = tool_input.get("content")
    if isinstance(content, str):
        parts.append(content)
    new_string = tool_input.get("new_string")
    if isinstance(new_string, str):
        parts.append(new_string)
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if isinstance(edit, dict) and isinstance(edit.get("new_string"), str):
                parts.append(edit["new_string"])
    return "\n".join(parts)


def _frontmatter(text: str) -> Optional[str]:
    match = _FM_RE.search(text)
    return match.group(1) if match else None


def _parse_pids(frontmatter: str) -> Optional[List[int]]:
    """``None`` when ``detached_job_pids`` is absent. An empty list is present and empty."""
    match = _PID_KEY_RE.search(frontmatter)
    if match is None:
        return None
    rest = match.group(1).strip()
    if rest.startswith("["):
        end = rest.find("]")
        inner = rest[1:end if end >= 0 else None].strip()
        if not inner:
            return []
        return _as_ints([part.strip() for part in inner.split(",") if part.strip()])
    if rest:
        token = rest.split()[0].rstrip(",")
        return [] if token == "[]" else _as_ints([token])
    pids: List[int] = []
    for line in frontmatter[match.end():].splitlines():
        item = _PID_ITEM_RE.match(line)
        if item:
            pids.append(int(item.group(1)))
            continue
        if re.match(r"^[ \t]*-[ \t]*\S", line):
            return _UNPARSEABLE_PIDS
        if line.strip():
            break
    return pids


def _pids_in(text: str) -> Optional[List[int]]:
    frontmatter = _frontmatter(text)
    if frontmatter is None:
        return None
    return _parse_pids(frontmatter)


def _listed_pids(tool_name: str, tool_input: Dict[str, Any], resolved: str) -> Optional[List[int]]:
    found = _pids_in(_incoming_text(tool_input))
    if found is not None or tool_name == "Write":
        return found
    if resolved and os.path.isfile(resolved):
        try:
            return _pids_in(Path(resolved).read_text(encoding="utf-8"))
        except OSError:
            return None
    return None


def _deny() -> Dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": DENY_REASON,
        }
    }


def _should_deny(pids: Optional[List[int]], verdict: Callable[[int], str]) -> bool:
    if pids is _UNPARSEABLE_PIDS:
        return True
    if pids:
        results = [verdict(pid) for pid in pids]
        if all(result == _NOT_A_CHILD for result in results):
            return False
        return any(result == _REFUSED for result in results)
    return verdict(os.getpid()) == _REFUSED


def check(payload: Dict[str, Any], verdict: Optional[Callable[[int], str]] = None) -> Optional[Dict[str, Any]]:
    """Deny when the new handoff text claims a running Codex session child.

    ``verdict`` replaces the live custody read. It receives a pid and returns
    ``NOT-A-CHILD`` or ``REFUSED session-child``.
    """
    try:
        if (payload.get("tool_name") or "") not in MATCHERS:
            return None
        tool_input = payload.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            return None
        file_path = tool_input.get("file_path") or ""
        if not file_path or not _is_handoff(file_path, payload.get("cwd")):
            return None
        if PHRASE not in _incoming_text(tool_input):
            return None
        resolved = resolve_against_cwd(file_path, payload.get("cwd"))
        pids = _listed_pids(payload.get("tool_name") or "", tool_input, resolved)
        decide = verdict if verdict is not None else _verdict
        if _should_deny(pids, decide):
            return _deny()
        return None
    except Exception:
        return None
