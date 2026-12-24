"""agy PreToolUse adapter: camelCase protojson payload -> HostEvent -> engine event, verdict -> agy decision.

Stdlib only. Host shapes: coordinator-content-repo 856b1d1f46, `docs/research/2026-11-04-peer-hook-surfaces/agy.md`.
agy fails closed on `{}`, so every non-deny answer is an explicit decision.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.host_hooks.codex_adapter import ASK_DECISIONS, ask_denies, verdict_parts
from coordinator_core.host_hooks.contract import HOST_AGY, HostEvent, Verdict, neutral_fallback, worker_env_agent_id

#: Pinned equal to `warm.hook_http.SERVED_EVENTS` by test; not imported (hook_http is not cold-start cheap).
SERVED_EVENTS = frozenset({"PreToolUse"})

# agy's shell tool reaches the Claude-shaped bash guards as `Bash`; its `CommandLine` arg is the command.
_SHELL_TOOL = "run_command"

#: agy edit tools -> the Claude-shaped write-guard tool names `tool_policy.evaluate` routes to `write_guards.engine`.
_EDIT_TOOLS = {
    "write_file": "Write",
    "write_to_file": "Write",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "sed_file": "Edit",
    "multi_replace_file_content": "MultiEdit",
    "notebook_edit": "NotebookEdit",
}
#: Lowercase arg keys an agy edit tool may carry its target path under (matched case-insensitively, so `Path`
#: from 1.5.9 write_file/edit_file counts); the first non-empty one becomes `file_path`.
_PATH_KEYS = ("targetfile", "absolutepath", "filepath", "file_path", "path")
#: Whole-file writers: their `Content` arg is the body the content-reading write guards expect as lowercase `content`.
_CONTENT_TOOLS = frozenset({"write_file", "write_to_file"})
#: Payload keys naming the calling subagent (protojson `agentId`, or snake_case); the engine event carries it
#: as `agent_id`, which the shim's cold chain and the guards read as "subagent". An EM payload carries neither.
_AGENT_ID_KEYS = ("agentId", "agent_id")


def _edit_pair(lowered: Mapping[str, Any]) -> Optional[tuple]:
    """(old, new) from lowercase-keyed `Target`/`TargetContent` and `Replacement`/`ReplacementContent`, or None unless both are strings."""
    old = next((lowered[k] for k in ("target", "targetcontent") if isinstance(lowered.get(k), str)), None)
    new = next((lowered[k] for k in ("replacement", "replacementcontent") if isinstance(lowered.get(k), str)), None)
    return (old, new) if old is not None and new is not None else None


def _project_edits(edits: Any) -> list:
    """`[{old_string, new_string}]` from agy's `Edits` list; entries that are not a Target/Replacement dict are skipped."""
    if not isinstance(edits, (list, tuple)):
        return []
    out = []
    for entry in edits:
        pair = _edit_pair({str(k).lower(): v for k, v in entry.items()}) if isinstance(entry, Mapping) else None
        if pair:
            out.append({"old_string": pair[0], "new_string": pair[1]})
    return out


def conversations_dir() -> Path:
    """Where agy keeps one sqlite file per conversation (`<conversationId>.db`)."""
    return Path.home() / ".gemini" / "antigravity-cli" / "conversations"


def is_subagent_conversation(conversation: str) -> bool:
    """True when agy's own store names a parent for `conversation`.

    agy hooks fire for `invoke_subagent` child calls but the payload carries no `agentId`; the child is a
    conversation of its own whose first `gen_metadata` row records `parent_cascade_id`. Any read failure
    answers False (EM), so a missing or locked store never denies.
    """
    if not _CONV_RE.match(conversation or ""):
        return False
    db = conversations_dir() / f"{conversation}.db"
    if not db.is_file():
        return False
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.25)
        try:
            row = con.execute("SELECT data FROM gen_metadata ORDER BY idx LIMIT 1").fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        record_read_failure(conversation, exc)
        return False
    return bool(row and isinstance(row[0], bytes) and b"parent_cascade_id" in row[0])


#: Past this size the failure log stops growing; a stuck-failing store cannot fill disk.
_READ_FAILURE_LOG_CAP = 1_000_000


def read_failure_log() -> Path:
    """The JSONL where an unreadable conversation db is recorded (beside the advisory stash)."""
    return advisory_dir().parent / "agy-read-failures.jsonl"


def record_read_failure(conversation: str, error: BaseException) -> None:
    """Append one `{"at", "conversation", "error"}` line; never raises, never changes a verdict.

    The EM fallback in `is_subagent_conversation` is what keeps a locked store from denying an EM, so this
    line is the only trace if a rising read-failure rate is quietly reopening the subagent hole.
    """
    try:
        path = read_failure_log()
        if path.is_file() and path.stat().st_size >= _READ_FAILURE_LOG_CAP:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "conversation": conversation,
                "error": f"{type(error).__name__}: {error}",
            }
        )
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        return


class AgyAdapter:
    """Adapter for agy command hooks (JSON on stdin, JSON on stdout)."""

    host = HOST_AGY

    def adapt_event(self, payload: Mapping[str, Any], event: Optional[str] = None) -> HostEvent:
        """`event` is the registered event when the shim knows it; agy payloads carry no event name,
        so absent that, a payload with a `toolCall` and no `error` is a PreToolUse."""
        call = payload.get("toolCall")
        call = call if isinstance(call, Mapping) else {}
        args = call.get("args")
        args = args if isinstance(args, Mapping) else {}
        name = str(call.get("name") or "")
        if name == _SHELL_TOOL:
            tool_name = "Bash"
            tool_input: Dict[str, Any] = {"command": str(args.get("CommandLine") or "")}
        elif name in _EDIT_TOOLS:
            tool_name = _EDIT_TOOLS[name]
            tool_input = dict(args)
            lowered = {str(k).lower(): v for k, v in args.items()}
            tool_input["file_path"] = next((str(lowered[k]) for k in _PATH_KEYS if lowered.get(k)), "")
            if name in _CONTENT_TOOLS:
                body = next((lowered[k] for k in ("content", "codecontent") if isinstance(lowered.get(k), str)), None)
                if body is not None:
                    tool_input["content"] = body
            if name not in _CONTENT_TOOLS:
                projected = _project_edits(lowered.get("edits"))
                if projected:
                    tool_name = "MultiEdit"
                    tool_input["edits"] = projected
                else:
                    pair = _edit_pair(lowered)
                    if pair:
                        tool_input["old_string"], tool_input["new_string"] = pair
        else:
            tool_name = name
            tool_input = dict(args)
        resolved = event or payload.get("hookEventName") or payload.get("hook_event_name")
        if not resolved and call and "error" not in payload:
            resolved = "PreToolUse"
        workspaces = payload.get("workspacePaths")
        cwd = str(workspaces[0]) if isinstance(workspaces, (list, tuple)) and workspaces else ""
        if not cwd and isinstance(payload.get("cwd"), str):
            cwd = payload["cwd"]
        agent_id = next((payload[k] for k in _AGENT_ID_KEYS if isinstance(payload.get(k), str) and payload[k]), "")
        conversation = str(payload.get("conversationId") or "")
        if not agent_id:
            agent_id = worker_env_agent_id(conversation, os.environ)
        if not agent_id and call and is_subagent_conversation(conversation):
            agent_id = conversation
        return HostEvent(
            host=HOST_AGY,
            event=str(resolved or ""),
            session_id=str(payload.get("conversationId") or ""),
            tool_name=tool_name,
            tool_input=tool_input,
            cwd=cwd,
            metadata={"agent_id": agent_id} if agent_id else {},
        )

    def engine_event(self, host_event: HostEvent) -> Optional[Dict[str, Any]]:
        """The Claude-shaped event `hook_http.build_request` frames, or None when the event is unserved."""
        if host_event.event not in SERVED_EVENTS:
            return None
        return {
            **dict(host_event.metadata),
            "host": HOST_AGY,
            "hook_event_name": host_event.event,
            "session_id": host_event.session_id or None,
            "cwd": host_event.cwd or None,
            "tool_name": host_event.tool_name,
            "tool_input": dict(host_event.tool_input),
        }

    def render(self, host_event: HostEvent, verdict: Verdict) -> Dict[str, Any]:
        """agy response: deny; an ask or advisory as an allow whose text is stashed for the next PreInvocation; unserved events get the `ask` fallback."""
        if host_event.event not in SERVED_EVENTS:
            return neutral_fallback(HOST_AGY)
        decision, reason = verdict_parts(verdict)
        if decision == "deny":
            return {"decision": "deny", "reason": reason or "denied by coordinator guard"}
        if decision in ASK_DECISIONS:
            if ask_denies(verdict):
                return {"decision": "deny", "reason": reason or "denied by coordinator guard"}
            return _model_visible(
                host_event.session_id,
                reason or "coordinator: confirm",
                agent_id=str(host_event.metadata.get("agent_id") or ""),
            )
        advisory = _advisory_text(verdict)
        if advisory:
            return _model_visible(
                host_event.session_id,
                advisory,
                agent_id=str(host_event.metadata.get("agent_id") or ""),
            )
        return {"decision": "allow"}


_CONV_RE = re.compile(r"^[A-Za-z0-9_-]+$")
#: Undrained advisories kept per conversation; past it the stash refuses so a missing PreInvocation drain cannot grow disk without bound.
_STASH_CAP = 64


def advisory_dir() -> Path:
    """Where PreToolUse advisories wait for the next PreInvocation; `unimatrix-agy-hook-pretool.py` drains the same path."""
    return settings_home() / "unimatrix" / "agy-advisories"


def stash_advisory(conversation: str, text: str) -> bool:
    """Queue `text` for the conversation's next PreInvocation `injectSteps`; False when it cannot be queued."""
    if not _CONV_RE.match(conversation or "") or not text:
        return False
    try:
        folder = advisory_dir() / conversation
        folder.mkdir(parents=True, exist_ok=True)
        if sum(1 for _ in folder.iterdir()) >= _STASH_CAP:
            return False
        (folder / f"{time.time_ns()}-{os.getpid()}.txt").write_text(text, encoding="utf-8")
    except OSError:
        return False
    return True


def _model_visible(conversation: str, text: str, *, agent_id: str = "") -> Dict[str, Any]:
    """An explicit allow whose advisory reaches the model at the next PreInvocation for top-level sessions.

    Subagent conversations (`agent_id` non-empty) never run a parent PreInvocation drain, so stashing to disk
    is skipped for them to avoid leaking undrained advisory files.
    """
    if not agent_id:
        stash_advisory(conversation, text)
    return {"decision": "allow", "reason": text}


def _advisory_text(verdict: Optional[Mapping[str, Any]]) -> str:
    """The `additionalContext` of a flat or `hookSpecificOutput`-nested non-deny verdict, or ""."""
    if not isinstance(verdict, Mapping):
        return ""
    nested = verdict.get("hookSpecificOutput")
    if "updatedInput" in verdict or (
        isinstance(nested, Mapping) and "updatedInput" in nested
    ):
        return ""
    context = (nested.get("additionalContext") if isinstance(nested, Mapping) else None) or verdict.get("additionalContext")
    return context.strip() if isinstance(context, str) else ""
