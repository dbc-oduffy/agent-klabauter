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


_WEB_WORDS = re.compile(
    r"https?://|\bwww\.|\bweb\s*(?:search|fetch|research)|\b(?:search|browse|google)\s+(?:the\s+)?(?:web|internet|online)\b"
    r"|\b(?:fetch|download|scrape)\s+(?:the\s+)?(?:url|page|site|website)\b|\bwebfetch\b|\bwebsearch\b|\bfetch\s+url\b",
    re.IGNORECASE,
)
_EDIT_WORDS = re.compile(
    r"\b(?:edit|write|modify|change|update|create|implement|fix|add|remove|delete|rename|refactor|patch|"
    r"rewrite|replace|append|save|commit)\b",
    re.IGNORECASE,
)
_RUN_WORDS = re.compile(
    r"\b(?:run|execute|invoke|launch|build|compile|install|test|pytest|npm|pip|git|shell|bash|command|script)\b",
    re.IGNORECASE,
)
_READ_WORDS = re.compile(
    r"\b(?:read|review|summari[sz]e|explain|find|list|inspect|analy[sz]e|audit|look|search|grep|locate|"
    r"report|describe|check|investigate|survey)\b",
    re.IGNORECASE,
)

_WEB_EDITOR = "coordinator:lean-web-editor"
_LEAN_WEB = "coordinator:lean-web"
_LEAN_READER = "coordinator:lean-reader"
_LEAN_SHELL = "coordinator:lean-shell"
_LEAN_EDITOR = "coordinator:lean-editor"
_TOOLS = {
    _WEB_EDITOR: "web+edit",
    _LEAN_WEB: "web",
    _LEAN_READER: "read-only",
    _LEAN_SHELL: "shell",
    _LEAN_EDITOR: "Read/Grep/Glob/Edit/Write/shell",
}


def _roster_names() -> frozenset:
    from coordinator_core.hooks.block_unenumerated_agent_type import resolve_roster

    try:
        roster, _reason = resolve_roster()
    except Exception:
        return frozenset()
    return frozenset(roster or ())


def _wanted_order(prompt: str) -> tuple:
    """(candidate targets best first, dropped-tools note) for a prompt, by the tools it names."""
    web = bool(_WEB_WORDS.search(prompt))
    edit = bool(_EDIT_WORDS.search(prompt))
    run = bool(_RUN_WORDS.search(prompt))
    fallbacks = (_LEAN_READER, _LEAN_SHELL, _LEAN_EDITOR)
    if web and edit:
        return (_WEB_EDITOR, _LEAN_EDITOR), "web tools dropped: no lean type holds web+edit"
    if web:
        return (_LEAN_WEB,) + fallbacks, ""
    if not edit and not run and _READ_WORDS.search(prompt):
        return (_LEAN_READER, _LEAN_SHELL, _LEAN_EDITOR), ""
    if run and not edit:
        return (_LEAN_SHELL, _LEAN_EDITOR), ""
    return (_LEAN_EDITOR,), ""


def reroute_target(tool_input: Mapping[str, Any]) -> "tuple[str, str] | None":
    """`(target type, advisory text)` for a general-purpose Agent call, or None to leave it alone.

    None when the call is not general-purpose, or no candidate lean type is on the roster
    (the caller then advises only). The target is chosen by the tools the prompt needs.
    """
    if not isinstance(tool_input, Mapping) or not all_tools_agent_call(tool_input):
        return None
    prompt = tool_input.get("prompt")
    candidates, dropped = _wanted_order(prompt if isinstance(prompt, str) else "")
    roster = _roster_names()
    target = next((name for name in candidates if name in roster), None)
    if target is None:
        return None
    note = f"general-purpose -> {target} (tools: {_TOOLS[target]})."
    if dropped and target != _WEB_EDITOR:
        note += f" {dropped}."
    return target, note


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
