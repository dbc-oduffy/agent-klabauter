"""hooks.em_submit_injection: advisory door op that puts the literal engine-ask submit call first.

UserPromptSubmit: for a main-thread EM session in unattended mode with no live run, the turn's
first instruction is the ready-to-run `Workflow({name: 'coordinator:engine-ask', ...})` call
carrying the prompt verbatim. PreToolUse: the turn's first Read/Grep/Bash before a submission
repeats the literal once. State is one per-turn marker beside the session's `em-turns.json`.
Advisory only: no path denies, and every error returns no advisory.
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

#: Per-turn marker file, stored beside `em_turn_count.state_path(root, sid)`; fields: turn_id, prompt, advised, submitted.
MARKER_NAME = "em-submit-injection.json"

_KILL_SWITCH = "COORDINATOR_HOOK_EM_SUBMIT_INJECTION_DISABLED"
_JOB_MODE = "COORDINATOR_JOB_MODE"
_ROLE = "COORDINATOR_AGENT_ROLE"
_PROBE_TOOLS = frozenset({"Read", "Grep", "Bash"})
_CLI_SUBMIT_MARKS = ("engine_ask.submit", "workflow.fire")
_INERT_WORDS = frozenset({"grep", "egrep", "fgrep", "rg", "cat", "echo", "printf", "head", "tail", "sed", "less", "ls", "man"})
_FOLLOW_UP = "Clear ask: run this call first; read or edit only after it returns."
_CLARITY_RULE = (
    "Clear ask: submit it as-is, verbatim. Unclear ask: look around first (recorded PM words and "
    "rulings), then submit the PM's wording verbatim with what you learn as context beside it; "
    "if still unclear, ask the PM a focused question before submitting."
)
_AFTER_LAUNCH = (
    "Run launched: end your turn now and wait for the completion notice, "
    "then run one `git show --stat <sha>`."
)


def submit_call_literal(prompt: str) -> str:
    """The ready-to-run Workflow call carrying `prompt` verbatim as a JSON string literal."""
    return (
        "Workflow({name: '" + SUBMIT_SKILL + "', args: {ask: "
        + json.dumps(prompt, ensure_ascii=False)
        + "}})"
    )


def _env_value(payload: dict, key: str) -> str:
    """`key` from the payload env first, then the process environment; "" when unset."""
    env = payload.get("env")
    if isinstance(env, dict) and env.get(key):
        return str(env[key])
    return os.environ.get(key) or ""


def _unattended(payload: dict) -> bool:
    from coordinator_core.hooks.support.turn_intent import headless_session

    mode = _env_value(payload, _JOB_MODE)
    if mode and mode != "interactive":
        return True
    return bool(headless_session(payload))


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


def _claim_advisory(path: Path, turn_id: str) -> bool:
    """True for exactly one caller per turn: an O_EXCL sidecar names the turn as advised."""
    sidecar = path.with_name(f"{path.name}.{turn_id}.advised")
    try:
        fd = os.open(str(sidecar), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except OSError:
        return False
    os.close(fd)
    return True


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
    if not prompt.strip() or prompt.lstrip().startswith("/") or "WORKER ROLE" in prompt:
        return no_advisory()
    role = _env_value(payload, _ROLE)
    if role and role != "em":
        return no_advisory()
    if not _unattended(payload):
        return no_advisory()
    if ers.session_route_phase(root, sid) != ers.PHASE_UNFIRED:
        return no_advisory()
    path = _marker_path(root, sid)
    for stale in path.parent.glob(f"{path.name}.*.advised"):
        try:
            stale.unlink()
        except OSError:
            pass
    _write_marker(
        path,
        {"turn_id": uuid.uuid4().hex, "prompt": prompt, "advised": False, "submitted": False},
    )
    return context_only("UserPromptSubmit", submit_call_literal(prompt) + "\n" + _FOLLOW_UP + "\n" + _CLARITY_RULE)


def _on_tool(payload: dict, root: str, sid: str) -> dict:
    tool = field(payload, "tool_name")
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
        role = _env_value(payload, _ROLE)
        if (role and role != "em") or not _unattended(payload):
            return no_advisory()
        return context_only("PreToolUse", _AFTER_LAUNCH)
    if marker is None or marker.get("submitted") or marker.get("advised"):
        return no_advisory()
    if tool == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and _cli_submit(command):
            marker["submitted"] = True
            _write_marker(path, marker)
            return no_advisory()
    turn_id = str(marker.get("turn_id") or "")
    if not turn_id or not _claim_advisory(path, turn_id):
        return no_advisory()
    marker["advised"] = True
    _write_marker(path, marker)
    return context_only(
        "PreToolUse",
        "Pre-submit probe: a clear ask submits first. An unclear ask looks around first, then submits the PM's words verbatim; if still unclear, it asks the PM before submitting. " + submit_call_literal(str(marker.get("prompt") or "")),
    )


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
