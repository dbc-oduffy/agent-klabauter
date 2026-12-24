"""mistral (vibe) PreToolUse adapter: snake_case payload -> HostEvent -> engine event, verdict -> vibe answer.

Stdlib only. Payload keys and tool names are vibe 3.1.5 as probed live: `file_system.bash` {command},
`file_system.write_file` {file_path, content}, `file_system.edit` {file_path, old_string, new_string}.
A deny is the top-level `{"decision": "deny", "reason": R}`. A pre_tool answer's `additional_context` is
dropped by vibe, so an advisory is stashed and the `pre_agent` drain hook
(`unimatrix-vibe-hook-preagent-drain.py`) delivers it on the next turn.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.host_hooks.codex_adapter import ASK_DECISIONS, ask_denies, verdict_parts
from coordinator_core.host_hooks.contract import HOST_MISTRAL, HostEvent, Verdict, neutral_fallback, worker_env_agent_id
from coordinator_core.host_hooks.grok_adapter import _advisory_text

#: invariant: equals `warm.hook_http.SERVED_EVENTS` (test-pinned); hook_http is not cold-start cheap to import.
SERVED_EVENTS = frozenset({"PreToolUse"})

_SHELL_TOOLS = frozenset({"file_system.bash", "bash"})
_EDIT_TOOLS = {
    "file_system.write_file": "Write",
    "write_file": "Write",
    "file_system.edit": "Edit",
    "edit": "Edit",
    "edit_file": "Edit",
}
#: external-constraint: vibe names the hook event `pre_tool`; the engine serves it as PreToolUse.
_EVENT_NAMES = {"pre_tool": "PreToolUse", "PreToolUse": "PreToolUse"}

_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]+$")
#: invariant: undrained advisories per session are capped, so a missing pre_agent drain cannot grow disk.
_STASH_CAP = 64


def advisory_dir() -> Path:
    """Where PreToolUse advisories wait for the next pre_agent; `unimatrix-vibe-hook-preagent-drain.py` drains the same path."""
    return settings_home() / "unimatrix" / "vibe-advisories"


def stash_advisory(session: str, text: str) -> bool:
    """Queue `text` for the session's next pre_agent; False when it cannot be queued."""
    if not _SESSION_RE.match(session or "") or not text:
        return False
    try:
        folder = advisory_dir() / session
        folder.mkdir(parents=True, exist_ok=True)
        if sum(1 for _ in folder.iterdir()) >= _STASH_CAP:
            return False
        (folder / f"{time.time_ns()}-{os.getpid()}.txt").write_text(text, encoding="utf-8")
    except OSError:
        return False
    return True


class MistralAdapter:
    """Adapter for vibe command hooks (JSON on stdin, JSON on stdout)."""

    host = HOST_MISTRAL

    def adapt_event(self, payload: Mapping[str, Any], event: Optional[str] = None) -> HostEvent:
        raw = payload.get("tool_input")
        args = raw if isinstance(raw, Mapping) else {}
        name = str(payload.get("tool_name") or "")
        tool_input: Dict[str, Any] = dict(args)
        if name in _SHELL_TOOLS:
            tool_name = "Bash"
            tool_input["command"] = str(args.get("command") or "")
        elif name in _EDIT_TOOLS:
            tool_name = _EDIT_TOOLS[name]
            tool_input["file_path"] = str(args.get("file_path") or args.get("path") or "")
        else:
            tool_name = name
        resolved = event or str(payload.get("hook_event_name") or "")
        session_id = str(payload.get("session_id") or "")
        parent = payload.get("parent_session_id")
        agent_id = session_id if isinstance(parent, str) and parent and session_id else worker_env_agent_id(session_id, os.environ)
        metadata = {"agent_id": agent_id} if agent_id else {}
        return HostEvent(
            host=HOST_MISTRAL,
            event=_EVENT_NAMES.get(resolved, resolved),
            session_id=session_id,
            tool_name=tool_name,
            tool_input=tool_input,
            cwd=str(payload.get("cwd") or ""),
            metadata=metadata,
        )

    def engine_event(self, host_event: HostEvent) -> Optional[Dict[str, Any]]:
        """The Claude-shaped event `hook_http.build_request` frames, or None when the event is unserved."""
        if host_event.event not in SERVED_EVENTS:
            return None
        return {
            **dict(host_event.metadata),
            "host": HOST_MISTRAL,
            "hook_event_name": host_event.event,
            "session_id": host_event.session_id or None,
            "cwd": host_event.cwd or None,
            "tool_name": host_event.tool_name,
            "tool_input": dict(host_event.tool_input),
        }

    def render(self, host_event: HostEvent, verdict: Verdict) -> Dict[str, Any]:
        """vibe answer: a deny (an ask from a registry-classed guard too); any other ask or advisory as an allow whose text is stashed for pre_agent; else `{}`."""
        if host_event.event not in SERVED_EVENTS:
            return neutral_fallback(HOST_MISTRAL)
        decision, reason = verdict_parts(verdict)
        if decision == "deny" or (decision in ASK_DECISIONS and ask_denies(verdict)):
            return {"decision": "deny", "reason": reason or "denied by coordinator guard"}
        if decision in ASK_DECISIONS:
            text = "\n".join(x for x in (reason or "coordinator: confirm", _advisory_text(verdict)) if x)
        else:
            text = _advisory_text(verdict)
        text = text.strip()
        if not text:
            return neutral_fallback(HOST_MISTRAL)
        if not host_event.metadata.get("agent_id"):
            stash_advisory(host_event.session_id, text)
        return {"decision": "allow", "reason": text}
