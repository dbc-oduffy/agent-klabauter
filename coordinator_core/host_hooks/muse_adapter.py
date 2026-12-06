"""muse PreToolUse adapter: Claude-shaped payload -> HostEvent -> engine event, verdict -> muse answer.

Stdlib only. Payload keys and tool names are muse 1.4.25 as probed live: `bash` {command, workdir},
`write_file` {path, content}, `edit_file` {path, find, replace}, `apply_patch` {path, patch}. An advisory
(`hookSpecificOutput.additionalContext`) reaches the model and a deny blocks the call, the grok answer shape.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from coordinator_core.host_hooks.contract import HOST_MUSE, HostEvent
from coordinator_core.host_hooks.grok_adapter import GrokAdapter

#: invariant: equals `warm.hook_http.SERVED_EVENTS` (test-pinned); hook_http is not cold-start cheap to import.
SERVED_EVENTS = frozenset({"PreToolUse"})

_PATCH_FRAMING = "*** Begin Patch"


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
        return HostEvent(
            host=HOST_MUSE,
            event=str(event or payload.get("hook_event_name") or ""),
            session_id=str(payload.get("session_id") or ""),
            tool_name=tool_name,
            tool_input=tool_input,
            cwd=str(payload.get("cwd") or ""),
            metadata={},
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

    render = GrokAdapter.render
