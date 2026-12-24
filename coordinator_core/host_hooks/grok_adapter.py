"""grok PreToolUse adapter: Claude-shaped payload -> HostEvent -> engine event, verdict -> grok answer.

Stdlib only. grok sends `tool_name`, `tool_input`, `session_id` and `cwd` as Claude Code does; only tool names and
argument keys differ, and the tables below hold them. The shell tool name and answer shape are build defaults recorded in
`docs/research/grok-unimatrix/2026-11-13-grok-hook-surface/synthesis.md`.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional

from coordinator_core.host_hooks.codex_adapter import ASK_DECISIONS, ask_denies, verdict_parts
from coordinator_core.host_hooks.contract import HOST_GROK, HostEvent, Verdict, neutral_fallback, worker_env_agent_id

#: Pinned equal to `warm.hook_http.SERVED_EVENTS` by test; not imported (hook_http is not cold-start cheap).
SERVED_EVENTS = frozenset({"PreToolUse"})

_SHELL_TOOLS = frozenset({"Bash", "bash", "shell", "run_command", "run_shell_command",
                          "run_terminal_command", "run_terminal_cmd", "Shell"})
_COMMAND_KEYS = ("command", "cmd")

#: grok edit tools -> the Claude-shaped write-guard tool names `tool_policy.evaluate` routes to `write_guards.engine`.
_EDIT_TOOLS = {
    "Edit": "Edit",
    "edit_file": "Edit",
    "MultiEdit": "MultiEdit",
    "Write": "Write",
    "write_file": "Write",
    "NotebookEdit": "NotebookEdit",
    "search_replace": "Edit",
    "hashline_edit": "Edit",
    "StrReplace": "Edit",
    "Delete": "Edit",
    "write": "Write",
    "EditNotebook": "NotebookEdit",
}
#: Arg keys a grok edit tool may carry its target path under; the first non-empty one becomes `file_path`.
_PATH_KEYS = ("file_path", "path", "Path", "target_notebook")


class GrokAdapter:
    """Adapter for grok command hooks (JSON on stdin, JSON on stdout)."""

    host = HOST_GROK

    def adapt_event(self, payload: Mapping[str, Any], event: Optional[str] = None) -> HostEvent:
        raw = payload.get("tool_input")
        args = raw if isinstance(raw, Mapping) else {}
        name = str(payload.get("tool_name") or "")
        if name in _SHELL_TOOLS:
            tool_name = "Bash"
            tool_input: Dict[str, Any] = dict(args)
            tool_input["command"] = next((str(args[k]) for k in _COMMAND_KEYS if args.get(k)), "")
        elif name in _EDIT_TOOLS:
            tool_name = _EDIT_TOOLS[name]
            tool_input = dict(args)
            tool_input["file_path"] = next((str(args[k]) for k in _PATH_KEYS if args.get(k)), "")
        else:
            tool_name = name
            tool_input = dict(args)
        session_id = str(payload.get("session_id") or "")
        metadata = {key: payload[key] for key in ("agent_id", "transcript_path", "agent_type")
                    if isinstance(payload.get(key), str) and payload[key]}
        # A grok subagent's payload carries camelCase `subagentType` and no agent_id; its own session_id is the child id.
        subagent_type = payload.get("subagentType")
        if isinstance(subagent_type, str) and subagent_type and session_id:
            metadata["agent_type"] = subagent_type
            metadata["agent_id"] = session_id
        elif "agent_id" not in metadata:
            env_agent = worker_env_agent_id(session_id, os.environ)
            if env_agent:
                metadata["agent_id"] = env_agent
        return HostEvent(
            host=HOST_GROK,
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
            "host": HOST_GROK,
            "hook_event_name": host_event.event,
            "session_id": host_event.session_id or None,
            "cwd": host_event.cwd or None,
            "tool_name": host_event.tool_name,
            "tool_input": dict(host_event.tool_input),
        }

    def render(self, host_event: HostEvent, verdict: Verdict) -> Dict[str, Any]:
        """Claude-shaped `hookSpecificOutput`: deny, an ask from a registry-classed guard as deny, any other ask or advisory as an allow carrying `additionalContext`; else `{}`."""
        if host_event.event not in SERVED_EVENTS:
            return neutral_fallback(HOST_GROK)
        decision, reason = verdict_parts(verdict)
        context = _advisory_text(verdict)
        if decision == "deny":
            return _decision(host_event, "deny", reason or "denied by coordinator guard")
        if decision in ASK_DECISIONS:
            if ask_denies(verdict):
                return _decision(host_event, "deny", reason or "denied by coordinator guard")
            # grok -p has no human to answer an ask: a non-registry ask is an allow whose reason and
            # advisory reach the model as context.
            text = "\n".join(x for x in (reason or "coordinator: confirm", context) if x)
            return _decision(host_event, "allow", reason, text)
        # An advisory with no decision (the DIY nag, warm or cold) is an allow that carries the advisory.
        if decision in ("", "allow") and context:
            return _decision(host_event, "allow", reason, context)
        return neutral_fallback(HOST_GROK)


def _advisory_text(verdict: Optional[Mapping[str, Any]]) -> str:
    """The `additionalContext` of a flat or `hookSpecificOutput`-nested verdict, or ""."""
    if not isinstance(verdict, Mapping):
        return ""
    nested = verdict.get("hookSpecificOutput")
    inner = nested.get("additionalContext") if isinstance(nested, Mapping) else None
    context = inner or verdict.get("additionalContext")
    return context if isinstance(context, str) else ""


def _decision(host_event: HostEvent, decision: str, reason: str, context: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "hookEventName": host_event.event,
        "permissionDecision": decision,
    }
    if reason:
        out["permissionDecisionReason"] = reason
    if context:
        out["additionalContext"] = context
    return {"hookSpecificOutput": out}
