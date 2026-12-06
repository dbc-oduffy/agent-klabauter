"""coordinator_core.hooks.support.narrow_agent_type -- which dispatches start an all-tools worker.

An Agent call whose resolved type is `general-purpose` (omitted, blank or named) and a Workflow
`agent()` call with no literal `agentType` (or `general-purpose`) start a worker with every tool
and skill list. `narrow_types()` answers which narrow types this box can name,
`all_tools_agent_call(tool_input)` classifies an Agent call, `untyped_agent_calls(script)` counts
the all-tools `agent()` calls in a Workflow script. Pure string handling, no subprocess; every
function answers "not all-tools" / empty when uncertain.
"""

from __future__ import annotations

import re
from typing import Any, List, Mapping

_GENERAL_PURPOSE = "general-purpose"
_PREFERRED = ("Explore", "coordinator:executor", "coordinator:op-relay")
_FALLBACK = ("Explore", "Plan")

_AGENT_TYPE_WORD = re.compile(r"(?<![\w$])agentType(?![\w$])")
_AGENT_TYPE_NULLISH = re.compile(r"(?<![\w$.])agentType\s*:\s*(?:undefined|null)\s*(?=[,}]|$)")
_COMPUTED_KEY = re.compile(r"[{,]\s*\[")


def narrow_types() -> List[str]:
    """Narrow types this box can name, best first; harness built-ins only when the roster is unresolved."""
    from coordinator_core.hooks.block_unenumerated_agent_type import resolve_roster

    try:
        roster, _reason = resolve_roster()
    except Exception:
        roster = None
    if not roster:
        return list(_FALLBACK)
    return [name for name in _PREFERRED if name in roster] or list(_FALLBACK)


def all_tools_agent_call(tool_input: Mapping[str, Any]) -> bool:
    """True when an Agent call's resolved `subagent_type` is `general-purpose`."""
    from coordinator_core.hooks.block_unenumerated_agent_type import resolve_subagent_type

    return resolve_subagent_type(dict(tool_input)) == _GENERAL_PURPOSE


def _call_starts(buf: str, mask: bytearray, closes: List[int]) -> List[int]:
    """Start index of each scanned `agent(` call: the first live occurrence after the previous call closed."""
    from coordinator_core.hooks.block_workflow_unmodeled_agent import _IDENTIFIER_CHARS

    starts: List[int] = []
    cursor = 0
    for close in closes:
        pos = buf.find("agent(", cursor)
        while pos != -1 and (mask[pos] or (pos > 0 and buf[pos - 1] in _IDENTIFIER_CHARS)):
            pos = buf.find("agent(", pos + 1)
        starts.append(pos)
        cursor = close + 1
    return starts


def _all_tools_options(buf: str, mask: bytearray, rec: dict) -> bool:
    """Whether the options object of a call with an options argument names no narrow type."""
    literal = rec["agent_type"]
    if literal is not None:
        return literal.strip() == _GENERAL_PURPOSE
    first = rec["options_open"]
    span = buf[first:rec["close"]]
    masked = "".join(" " if mask[first + i] else c for i, c in enumerate(span))
    if _AGENT_TYPE_WORD.search(span):
        return bool(_AGENT_TYPE_NULLISH.search(masked))
    return "..." not in masked and not _COMPUTED_KEY.search(masked)


def untyped_agent_calls(script: str) -> int:
    """Count of `agent()` calls with no `agentType`, a null/undefined one, or `'general-purpose'`."""
    from coordinator_core.hooks import block_workflow_unmodeled_agent as scanner

    buf = scanner._strip_comments(script)
    mask = scanner._string_mask(buf)
    records = scanner._scan_agent_call_options(buf, mask)
    starts = _call_starts(buf, mask, [rec["close"] for rec in records])
    count = 0
    for rec, start in zip(records, starts):
        if start == -1 or buf[start + 6:rec["close"]].lstrip().startswith("{"):
            continue
        if rec["options_open"] is None:
            count += 0 if rec["other_second_arg"] else 1
        elif _all_tools_options(buf, mask, rec):
            count += 1
    return count
