"""The engine's answer to a SubagentStart event: bookkeeping, then the start text, as the production
`track-dispatched-agents.py` script gives it. Never sets process environment; the policy path travels in
the call."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Optional, Tuple

from coordinator_core.session_hub_path import hub_for_common

_PLACEHOLDER_TYPE = "unknown"
_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,}$")


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _git_root(cwd: str) -> Optional[Path]:
    start = Path(cwd).resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _recorded_type(git_root: Path, agent_id: str) -> str:
    """The type the dispatch record holds for the raw `agent_id` (last matching row wins), else "".

    Deliberately not the sandbox engine's reader: the id is not canonicalized and duplicates are not refused.
    """
    if "/" in agent_id or "\\" in agent_id or ".." in agent_id:
        return ""
    git_dir = git_root / ".git"
    for hub in (hub_for_common(git_dir), git_dir / "coordinator-sessions"):
        try:
            pointer = (hub / ".agents" / agent_id / "em-session-id.txt").read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001 -- unreadable link, try the next root
            continue
        lines = pointer.splitlines()
        em_sid = lines[0].strip() if lines else ""
        if not _SESSION_ID_RE.match(em_sid):
            return ""
        rows = (hub / em_sid / "dispatched-agents.txt").read_text(encoding="utf-8").splitlines()
        resolved = ""
        for row in rows:
            fields = row.split("\t")
            if len(fields) >= 3 and fields[0] == agent_id:
                resolved = fields[2]
        return resolved
    return ""


def effective_type(event: dict) -> str:
    """The subagent's real type: the dispatch record's when it names one, else the payload `agent_type`
    (a named dispatch's payload carries its name). Never raises; "" when neither is known."""
    fallback = ""
    try:
        fallback = _text(event.get("agent_type"))
        agent_id = _text(event.get("agent_id"))
        cwd = _text(event.get("cwd"))
        root = _git_root(cwd) if agent_id and cwd else None
        if root is None:
            return fallback
        resolved = _recorded_type(root, agent_id)
        return resolved if resolved and resolved != _PLACEHOLDER_TYPE else fallback
    except Exception:  # noqa: BLE001 -- an unreadable record is no answer
        return fallback


def _policy_rows(policy_file: Optional[str], subagent_type: str) -> Tuple[list, str]:
    """`(contract_blocks, report_type)` the plugin's policy file maps `subagent_type` to; empty on any miss."""
    blocks: list = []
    report_type = ""
    try:
        if not policy_file or not Path(policy_file).is_file():
            return blocks, report_type
        import yaml

        policy = yaml.safe_load(Path(policy_file).read_text(encoding="utf-8"))
        names = (policy.get("contract_blocks") or {}).get(subagent_type)
        if isinstance(names, list):
            blocks = [name for name in names if isinstance(name, str)]
        report_type = _text((policy.get("report_type_map") or {}).get(subagent_type))
    except Exception:  # noqa: BLE001 -- a malformed policy caters nothing
        pass
    return blocks, report_type


def _engine_text(event: dict, agent_id: str) -> list:
    """Run the bookkeeping op then the catering op; return their non-empty additionalContext texts."""
    from coordinator_core.hooks import cater_subagent_start as _cater  # noqa: F401 -- registers the op
    from coordinator_core.hooks import track_dispatched_agents as _track  # noqa: F401 -- registers the op
    from coordinator_core.hooks._guard_policy_inputs import policy_file_for
    from coordinator_core.hooks.support.plan_path_bridge import read_plan_path
    from coordinator_core.ipc import HookDispatchError, dispatch_ops_from_hook
    from coordinator_core.warm.caller_context import resolve_caller_context

    session_id = _text(event.get("session_id"))
    agent_type = _text(event.get("agent_type"))
    cwd = _text(event.get("cwd"))
    params = {
        "session_id": session_id,
        "dispatched_agent_id": agent_id,
        "dispatched_agent_id_snake": "",
        "dispatched_model": _PLACEHOLDER_TYPE,
        "subagent_type": agent_type or _PLACEHOLDER_TYPE,
    }

    resolved_type = effective_type(event) or _PLACEHOLDER_TYPE
    policy_file = policy_file_for(event)
    contract_blocks, report_type = _policy_rows(policy_file, resolved_type)
    catering = {
        "session_id": session_id,
        "agent_id": agent_id,
        "agent_type": agent_type,
        "cwd": cwd,
        "contract_blocks": contract_blocks,
    }
    if policy_file:
        catering["policy_file"] = policy_file
    plugin_root = resolve_caller_context(event).plugin_root
    if plugin_root:
        catering["plugin_root"] = plugin_root
    if report_type:
        catering["type"] = report_type
    plan_path = read_plan_path(session_id, resolved_type, cwd) if cwd else None
    if plan_path:
        catering["plan_path"] = plan_path

    results = dispatch_ops_from_hook(
        [("hooks.track_dispatched_agents", params), ("hooks.cater_subagent_start", catering)],
        origin_worktree=cwd or None,
    )
    parts = []
    for result in results:
        if isinstance(result, HookDispatchError):
            print(f"track-dispatched-agents: {result}", file=sys.stderr)
            continue
        output = result.get("hookSpecificOutput") if isinstance(result, dict) else None
        note = output.get("additionalContext") if isinstance(output, dict) else None
        if isinstance(note, str) and note:
            parts.append(note)
    return parts


def subagent_start_answer(event: dict, code_intel_text: str = "") -> dict:
    """The SubagentStart additionalContext envelope (engine start text, then `code_intel_text`, joined by a
    blank line), or {} when there is nothing to say. Records the dispatch first. Never raises."""
    parts: list = []
    try:
        agent_id = _text(event.get("agent_id"))
        if agent_id:
            parts = _engine_text(event, agent_id)
    except Exception as exc:  # noqa: BLE001 -- a spawn is never blocked on the engine leg
        print(f"track-dispatched-agents: {type(exc).__name__}: {exc}", file=sys.stderr)
    if code_intel_text:
        parts.append(code_intel_text)
    if not parts:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": "\n\n".join(parts),
        }
    }
