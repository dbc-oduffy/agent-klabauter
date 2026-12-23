"""hooks.em_submit_injection: door op that puts the literal engine-ask submit call first.

UserPromptSubmit: for a main-thread EM session, attended or not, with no live run, the turn's
first instruction is the ready-to-run `Workflow({name: 'coordinator:engine-ask', ...})` call
carrying the prompt verbatim. PreToolUse: every Read/Grep/Glob/Bash before a submission is denied
with that literal (deny_registry `em-submit-injection`, DISRUPTIVE, PM ruling: the EM puts the ask
into the engine before it builds context). A submit Workflow call only stamps the marker and returns
no advisory; submit_engine_ask carries the launch instruction. State is one per-turn marker beside
the session's `em-turns.json`. Every error returns no advisory.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import uuid
from pathlib import Path
from typing import Optional

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.hooks._payload import field
from coordinator_core.ipc import register_op
from coordinator_core.warp_fire import is_submit_name

GENERATES: list = []

#: The workflow skill an EM session submits an ask through.
SUBMIT_SKILL = "coordinator:engine-ask"

#: Per-turn marker file, stored beside `em_turn_count.state_path(root, sid)`; fields: turn_id, prompt, submitted.
MARKER_NAME = "em-submit-injection.json"

_KILL_SWITCH = "COORDINATOR_HOOK_EM_SUBMIT_INJECTION_DISABLED"
_ROLE = "COORDINATOR_AGENT_ROLE"
_PROBE_TOOLS = frozenset({"Read", "Grep", "Glob", "Bash"})
_CLI_SUBMIT_MARKS = ("engine_ask.submit", "workflow.fire")
_INERT_WORDS = frozenset({"grep", "egrep", "fgrep", "rg", "cat", "echo", "printf", "head", "tail", "sed", "less", "ls", "man"})
_FOLLOW_UP = "Run this call first; read or edit only after it returns."
_MAX_SUBMIT_LITERAL_BYTES = 300
_VERBATIM_SUBMIT = "Call the engine-ask workflow with the current user prompt verbatim."


def submit_call_literal(prompt: str) -> str:
    """Return a bounded submit instruction without truncating the ask."""
    literal = (
        "Workflow({name: '" + SUBMIT_SKILL + "', args: {ask: "
        + json.dumps(prompt, ensure_ascii=False)
        + "}})"
    )
    if len(literal.encode("utf-8")) > _MAX_SUBMIT_LITERAL_BYTES:
        return _VERBATIM_SUBMIT
    return literal


def _env_value(payload: dict, key: str) -> str:
    """`key` from the payload env first, then the process environment; "" when unset."""
    env = payload.get("env")
    if isinstance(env, dict) and env.get(key):
        return str(env[key])
    return os.environ.get(key) or ""


def _marker_path(root, sid: str) -> Path:
    from coordinator_core.session import em_turn_count as etc

    return etc.state_path(root, sid).with_name(MARKER_NAME)


def _read_marker(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_marker(path: Path, marker: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _cli_submit(command: str) -> bool:
    """True when a shell segment runs a submit mark as a command word, not as text a reader prints."""
    for segment in re.split(r"[;&|\n]+", command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if not words or os.path.basename(words[0]) in _INERT_WORDS:
            continue
        if any(word in _CLI_SUBMIT_MARKS for word in words):
            return True
    return False


def _tool_input(payload: dict) -> dict:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return {}
    return tool_input if isinstance(tool_input, dict) else {}


def _on_prompt(payload: dict, root: str, sid: str) -> dict:
    from coordinator_core.session import engine_route_state as ers

    prompt = field(payload, "prompt")
    if not prompt.strip() or "WORKER ROLE" in prompt:
        return no_advisory()
    from coordinator_core.session import skill_engine_role as ser

    if not ser.is_harness_block(prompt) and ser.prompt_invokes_engine_free_skill(prompt):
        _marker_path(root, sid).unlink(missing_ok=True)
        return no_advisory()
    if prompt.lstrip().startswith(("/", "<")):
        return no_advisory()
    role = _env_value(payload, _ROLE)
    if role and role != "em":
        return no_advisory()
    if ers.session_route_phase(root, sid) != ers.PHASE_UNFIRED:
        return no_advisory()
    path = _marker_path(root, sid)
    _write_marker(
        path,
        {"turn_id": uuid.uuid4().hex, "prompt": prompt, "submitted": False},
    )
    return context_only("UserPromptSubmit", submit_call_literal(prompt) + "\n" + _FOLLOW_UP)


def _on_tool(payload: dict, root: str, sid: str) -> dict:
    from coordinator_core.session import skill_engine_role as ser

    tool = field(payload, "tool_name")
    if tool == "Skill":
        if ser.is_engine_free_skill(_tool_input(payload).get("skill")):
            _marker_path(root, sid).unlink(missing_ok=True)
        return no_advisory()
    if tool != "Workflow" and tool not in _PROBE_TOOLS:
        return no_advisory()
    path = _marker_path(root, sid)
    marker = _read_marker(path)
    tool_input = _tool_input(payload)
    if tool == "Workflow":
        if not is_submit_name(tool_input.get("name")):
            return no_advisory()
        if marker is not None and not marker.get("submitted"):
            marker["submitted"] = True
            _write_marker(path, marker)
        return no_advisory()
    if marker is None or marker.get("submitted"):
        return no_advisory()
    if tool == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and _cli_submit(command):
            marker["submitted"] = True
            _write_marker(path, marker)
            return no_advisory()
    # A Skill load the op never saw shows only in the transcript.
    if ser.engine_free_in_force(root, sid, field(payload, "transcript_path") or None):
        path.unlink(missing_ok=True)
        return no_advisory()
    from coordinator_core.hooks import _em_post_fire as epf

    text = "Pre-submit probe: submit first. " + submit_call_literal(str(marker.get("prompt") or ""))
    envelope = epf.apply_guard_level(
        epf.PREFIRE_GUARD_NAME, epf.deny("PreToolUse", text), session_id=sid, cwd=field(payload, "cwd") or None
    )
    return envelope or no_advisory()


def _evaluate(params: dict) -> dict:
    from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root

    payload = payload_of(params)
    if field(payload, "agent_id") or _env_value(payload, _KILL_SWITCH) == "1":
        return no_advisory()
    sid = field(payload, "session_id")
    root = _repo_root(payload)
    if not sid or root is None:
        return no_advisory()
    event = field(payload, "hook_event_name")
    if event == "UserPromptSubmit":
        return _on_prompt(payload, root, sid)
    if event == "PreToolUse":
        return _on_tool(payload, root, sid)
    return no_advisory()


@register_op("hooks.em_submit_injection")
async def _handler(params: dict, repo_root=None) -> dict:
    try:
        return await asyncio.to_thread(_evaluate, params)
    except Exception:
        return no_advisory()
