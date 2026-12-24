"""muse PreToolUse adapter: Claude-shaped payload -> HostEvent -> engine event, verdict -> muse answer.

Stdlib only. Payload keys and tool names are muse 1.4.25 as probed live: `bash` {command, workdir},
`write_file` {path, content}, `edit_file` {path, find, replace}, `apply_patch` {path, patch}. An advisory
(`hookSpecificOutput.additionalContext`) reaches the model and a deny blocks the call, the grok answer shape.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import Any, Dict, Mapping, Optional

from coordinator_core.host_hooks.codex_adapter import ASK_DECISIONS, ask_denies, verdict_parts
from coordinator_core.host_hooks.contract import HOST_MUSE, HostEvent, Verdict, worker_env_agent_id
from coordinator_core.host_hooks.grok_adapter import GrokAdapter

#: invariant: equals `warm.hook_http.SERVED_EVENTS` (test-pinned); hook_http is not cold-start cheap to import.
SERVED_EVENTS = frozenset({"PreToolUse"})

_PATCH_FRAMING = "*** Begin Patch"

#: Muse native cross-session tools; a peer message needs no user approval to send or list.
PEER_MESSAGE_TOOLS = frozenset({"send_session_message", "list_peer_sessions"})

_UNIMATRIX_SEND_BASENAMES = frozenset({"unimatrix-send", "unimatrix-send.py", "unimatrix-send.cmd", "unimatrix-send.ps1"})
_PYTHON_BASENAME_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?$")
_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _is_unimatrix_send_command(command: Any) -> bool:
    """True for one plain unimatrix-send invocation: no redirect, pipe, chaining or substitution outside quotes."""
    if not isinstance(command, str) or not command.strip():
        return False
    unquoted = _QUOTED_SPAN_RE.sub(" ", command)
    if any(tok in unquoted for tok in (">", "|", "&", ";", "`", "$(", "<(", ">(", "\n")):
        return False
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return False
    idx = 0
    while idx < len(tokens) and _ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False
    first = os.path.basename(tokens[idx].replace("\\", "/")).lower()
    if first in _UNIMATRIX_SEND_BASENAMES:
        return True
    if not _PYTHON_BASENAME_RE.fullmatch(first):
        return False
    idx += 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        idx += 1
    return idx < len(tokens) and os.path.basename(tokens[idx].replace("\\", "/")).lower() in _UNIMATRIX_SEND_BASENAMES


def _is_peer_message_event(host_event: HostEvent) -> bool:
    if host_event.tool_name in PEER_MESSAGE_TOOLS:
        return True
    return host_event.tool_name == "Bash" and _is_unimatrix_send_command(host_event.tool_input.get("command"))


class MuseAdapter:
    """Adapter for muse command hooks (JSON on stdin, JSON on stdout); answers render in grok's shape."""

    host = HOST_MUSE

    def adapt_event(self, payload: Mapping[str, Any], event: Optional[str] = None) -> HostEvent:
        raw = payload.get("tool_input")
        args = raw if isinstance(raw, Mapping) else {}
        name = str(payload.get("tool_name") or "")
        tool_input: Dict[str, Any] = dict(args)
        if name == "bash":
            tool_name = "Bash"
            tool_input["command"] = str(args.get("command") or "")
        elif name == "write_file":
            tool_name = "Write"
            tool_input["file_path"] = str(args.get("path") or "")
        elif name == "edit_file":
            tool_name = "Edit"
            tool_input["file_path"] = str(args.get("path") or "")
            tool_input["old_string"] = args.get("find", "")
            tool_input["new_string"] = args.get("replace", "")
        elif name == "apply_patch":
            patch = str(args.get("patch") or "")
            if patch.lstrip().startswith(_PATCH_FRAMING):
                tool_name = "apply_patch"
                tool_input["command"] = patch.strip()
            else:
                # trap: a unified diff has no projection; the target path alone reaches the write guards.
                tool_name = "Edit"
                tool_input["file_path"] = str(args.get("path") or "")
        else:
            tool_name = name
        session_id = str(payload.get("session_id") or "")
        metadata = {key: payload[key] for key in ("agent_id", "transcript_path", "agent_type")
                    if isinstance(payload.get(key), str) and payload[key]}
        subagent_type = payload.get("subagentType")
        if isinstance(subagent_type, str) and subagent_type and session_id:
            metadata["agent_type"] = subagent_type
            metadata["agent_id"] = session_id
        elif "agent_id" not in metadata:
            env_agent = worker_env_agent_id(session_id, os.environ)
            if env_agent:
                metadata["agent_id"] = env_agent
        return HostEvent(
            host=HOST_MUSE,
            event=str(event or payload.get("hook_event_name") or ""),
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
            "host": HOST_MUSE,
            "hook_event_name": host_event.event,
            "session_id": host_event.session_id or None,
            "cwd": host_event.cwd or None,
            "tool_name": host_event.tool_name,
            "tool_input": dict(host_event.tool_input),
        }

    def render(self, host_event: HostEvent, verdict: Verdict) -> Dict[str, Any]:
        """Peer messaging renders an explicit allow so Muse needs no per-send user approval; a deny still wins."""
        if host_event.event in SERVED_EVENTS and _is_peer_message_event(host_event):
            decision, _reason = verdict_parts(verdict)
            if decision != "deny" and not (decision in ASK_DECISIONS and ask_denies(verdict)):
                return {"hookSpecificOutput": {"hookEventName": host_event.event,
                                                "permissionDecision": "allow",
                                                "permissionDecisionReason": "peer messaging is accepted by default"}}
        return GrokAdapter.render(self, host_event, verdict)
