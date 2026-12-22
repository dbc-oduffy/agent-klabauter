"""coordinator_core.hooks.event_dispatch — contract for `hooks.dispatch_event`: one op frame per
tool-call event, replacing one cold process per matching hook registration.

`EVENT_TABLE` rows are (event, matcher regex, ordered hook ops, advisory flag, leg class). It is
seeded from the existing per-family aggregators, which stay registered and are the bodies a row
calls; no leg is re-folded here. `merge_envelopes` is the one merge rule, production's
`_inproc_dispatch._absorb`/`_compose`: contexts and systemMessages join with one newline and keep
their own stamps, the last `updatedInput` wins, and a deny ends the chain keeping what was gathered.

`dispatch_event` runs every matching op in-process, in table order, under one
`_preuse_phases.run_phased` frame, stops at the first deny, and merges the envelopes. Stdlib plus
the dependency-free envelope leaf at import; the op machinery loads lazily inside the chain.
"""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Tuple

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.ipc import register_op

OP_NAME = "hooks.dispatch_event"

#: Leg classes per docs/reference/warm-hook-migration.md: a Blocking leg answers a dead-engine
#: refusal on the cold path; a Reconstructable leg re-fires at the next boundary, so its miss is
#: a loud allow.
BLOCKING = "blocking"
RECONSTRUCTABLE = "reconstructable"


@dataclass(frozen=True)
class EventRow:
    """One hooks.json registration collapsed into the table.

    `matcher` is a `re.fullmatch` regex over the tool name; the empty string matches every tool
    (and an event with no tool). `ops` run in order. `advisory` is True only when no op in the row
    can deny; `leg_class` is the row's strongest class.
    """

    event: str
    matcher: str
    ops: Tuple[str, ...]
    advisory: bool
    leg_class: str

    def matches(self, event: str, tool_name: Optional[str]) -> bool:
        if event != self.event:
            return False
        if not self.matcher:
            return True
        return re.fullmatch(self.matcher, tool_name or "") is not None


EVENT_TABLE: Tuple[EventRow, ...] = (
    EventRow("PreToolUse", "Bash|PowerShell", ("hooks.preuse_bash_dispatch",), False, BLOCKING),
    EventRow("PreToolUse", "AskUserQuestion", ("hooks.nudge_autonomous_askuserquestion",), True, RECONSTRUCTABLE),
    EventRow("PreToolUse", "Agent", ("hooks.guard_agent_route_admission",), False, BLOCKING),
    EventRow("PreToolUse", "Agent|Workflow", ("hooks.guard_brief_prescribed_method",), False, BLOCKING),
    EventRow("PreToolUse", "Agent|Workflow", ("hooks.nudge_em_agent_dispatch",), True, RECONSTRUCTABLE),
    EventRow("PreToolUse", "Agent", ("hooks.preuse_agent_dispatch",), False, BLOCKING),
    EventRow("PreToolUse", "Read|Grep|Glob", ("hooks.preuse_search_dispatch",), False, BLOCKING),
    EventRow(
        "PreToolUse",
        "Read|Grep|Bash|Workflow",
        ("hooks.em_submit_injection",),
        True,
        RECONSTRUCTABLE,
    ),
    EventRow("PreToolUse", "Monitor", ("hooks.preuse_monitor_dispatch",), True, RECONSTRUCTABLE),
    EventRow("PreToolUse", "SendMessage", ("hooks.preuse_sendmessage_dispatch",), False, BLOCKING),
    EventRow(
        "PreToolUse",
        "SendMessage",
        ("hooks.block_group_em_agent_cap_grant", "hooks.rewrite_sendmessage_peer_name"),
        True,
        RECONSTRUCTABLE,
    ),
    EventRow("PreToolUse", "Skill", ("hooks.preuse_skill_dispatch",), True, RECONSTRUCTABLE),
    EventRow("PreToolUse", "Workflow", ("hooks.preuse_workflow_dispatch",), False, BLOCKING),
    EventRow(
        "PreToolUse",
        "Write|Edit|MultiEdit|NotebookEdit",
        ("hooks.preuse_write_dispatch",),
        False,
        BLOCKING,
    ),
    EventRow("PreToolUse", "Bash|PowerShell", ("hooks.preuse_bash_bulk_cpu_priority",), True, RECONSTRUCTABLE),
    EventRow(
        "PostToolUse",
        "Write|Edit|MultiEdit",
        ("hooks.postuse_stop_family_dispatch",),
        True,
        RECONSTRUCTABLE,
    ),
    EventRow("PostToolUse", "Agent", ("hooks.agent_postuse_dispatch",), True, RECONSTRUCTABLE),
    EventRow("PostToolUse", "ExitPlanMode", ("hooks.plan_persistence_check",), True, RECONSTRUCTABLE),
    EventRow(
        "PostToolUse",
        "Write|Edit|MultiEdit|NotebookEdit|Agent|Workflow",
        ("hooks.postuse_advisory_dispatch",),
        True,
        RECONSTRUCTABLE,
    ),
    EventRow("Stop", "", ("hooks.stop_dispatch",), False, BLOCKING),
)


def rows_for(event: str, tool_name: Optional[str] = None) -> Tuple[EventRow, ...]:
    """The table rows matching this event and tool, in table order."""
    return tuple(row for row in EVENT_TABLE if row.matches(event, tool_name))


def ops_for(event: str, tool_name: Optional[str] = None) -> Tuple[str, ...]:
    """The ordered, de-duplicated ops one frame runs for this event and tool."""
    seen: dict[str, None] = {}
    for row in rows_for(event, tool_name):
        for op in row.ops:
            seen.setdefault(op, None)
    return tuple(seen)


def _hso(envelope: Any) -> dict:
    hso = envelope.get("hookSpecificOutput") if isinstance(envelope, dict) else None
    return hso if isinstance(hso, dict) else {}


def _is_deny(envelope: Any) -> bool:
    if not isinstance(envelope, dict):
        return False
    return _hso(envelope).get("permissionDecision") == "deny" or envelope.get("decision") == "block"


_SHAPED_EVENTS = frozenset({"PreToolUse", "PostToolUse"})

#: The one op whose `updatedInput` carries `allow` through shaping (supplied when the op answers
#: none: a rewrite without a decision is denied in auto mode). Any other `allow` would override the
#: user's permission settings.
_ALLOW_KEEPING_OP = "hooks.preuse_agent_dispatch"

_DECISION_KEYS = ("permissionDecision", "permissionDecisionReason")


def _is_allowed_rewrite(hso: dict) -> bool:
    return hso.get("permissionDecision") == "allow" and isinstance(hso.get("updatedInput"), dict)


class _Gathered:
    """What the ops before this one contributed, as production's `_Merge` holds it."""

    def __init__(self) -> None:
        self.contexts: list[str] = []
        self.messages: list[str] = []
        self.top: dict = {}
        self.specific: dict = {}

    def absorb(self, envelope: dict) -> None:
        hso = _hso(envelope)
        for key, value in hso.items():
            if key == "additionalContext":
                if value:
                    self.contexts.append(str(value))
            elif key == "hookEventName":
                continue
            elif key in _DECISION_KEYS:
                if _is_allowed_rewrite(hso):
                    self.specific[key] = value
            elif key == "updatedInput":
                self.specific[key] = value
            else:
                self.specific.setdefault(key, value)
        for key, value in envelope.items():
            if key == "hookSpecificOutput":
                continue
            if key == "systemMessage":
                if value:
                    self.messages.append(str(value))
            else:
                self.top.setdefault(key, value)

    def empty(self) -> bool:
        return not (self.contexts or self.messages or self.top or self.specific)

    def compose(self, event: str, deny: Optional[dict] = None) -> dict:
        out: dict = dict(self.top)
        if self.messages:
            out["systemMessage"] = "\n".join(self.messages)
        specific = dict(self.specific)
        if deny is not None:
            for key in _DECISION_KEYS:
                specific.pop(key, None)
            deny_hso = _hso(deny)
            if deny_hso.get("permissionDecision"):
                specific["permissionDecision"] = deny_hso["permissionDecision"]
                if deny_hso.get("permissionDecisionReason"):
                    specific["permissionDecisionReason"] = deny_hso["permissionDecisionReason"]
        if self.contexts:
            specific["additionalContext"] = "\n".join(self.contexts)
        if specific:
            out["hookSpecificOutput"] = {"hookEventName": event, **specific}
        return out


def merge_envelopes(event: str, envelopes: Iterable[Any]) -> dict:
    """Fold per-op envelopes, in table order, into the one envelope the harness reads.

    Contexts join with one newline and keep their own stamps; systemMessages stay top-level, joined
    with one newline; the last `updatedInput` wins. A deny ends the fold and keeps what was
    gathered before it; a deny with nothing before it is returned unchanged. Non-dict and empty
    envelopes contribute nothing; nothing at all is `no_advisory()`.
    """
    gathered = _Gathered()
    for envelope in envelopes:
        if not isinstance(envelope, dict):
            continue
        if _is_deny(envelope):
            if gathered.empty():
                return envelope
            gathered.absorb(envelope)
            return gathered.compose(event, deny=envelope)
        gathered.absorb(envelope)
    return gathered.compose(event)


def _shape(event_name: str, out: Any, op: str = "") -> Any:
    """Narrow one op answer the way production's door does: drop `guardLevel`, an explicit `allow`
    and the like, except the Agent dispatch op's `allow` beside its `updatedInput`; an answer left
    with only `hookEventName` contributes nothing. A non-dict answer is `{}`; a shaping failure
    answers `{}` so one malformed answer never blanks the frame."""
    if not isinstance(out, dict):
        return {}
    if event_name not in _SHAPED_EVENTS:
        return out
    try:
        from coordinator_core.warm.hook_http import _decision_to_response

        shaped = _decision_to_response(event_name, out)
    except Exception as exc:  # noqa: BLE001 - per-leg fail-open
        import sys

        print(f"[event_dispatch] shaping skipped (fail-open): {type(exc).__name__}", file=sys.stderr)
        return {}
    if not isinstance(shaped, dict):
        return {}
    if set(shaped) == {"hookSpecificOutput"} and set(_hso(shaped)) <= {"hookEventName"}:
        return {}
    raw = _hso(out)
    if op == _ALLOW_KEEPING_OP and isinstance(raw.get("updatedInput"), dict) and not _is_deny(out):
        kept = {key: raw[key] for key in _DECISION_KEYS if raw.get(key) is not None}
        kept.setdefault("permissionDecision", "allow")
        shaped = {**shaped, "hookSpecificOutput": {**_hso(shaped), **kept}}
    return shaped


def _call_op(op: str, event: dict) -> Any:
    """Run one op's registered handler in-process; an op that raises (bar a deadline stop) answers
    nothing, so one broken leg never blanks the frame."""
    from coordinator_core.hooks._preuse_phases import DeadlineStop
    from coordinator_core.ipc import get_op_handler

    try:
        handler = get_op_handler(op)
        if handler is None:
            return None
        out = handler(event)
        if inspect.isawaitable(out):
            import asyncio

            out = asyncio.run(_await(out))
        return out
    except DeadlineStop:
        raise
    except Exception as exc:  # noqa: BLE001 - per-leg fail-open
        import sys

        print(f"[event_dispatch] {op} skipped (fail-open): {type(exc).__name__}", file=sys.stderr)
        return None


async def _await(awaitable: Any) -> Any:
    return await awaitable


def _chain(event: dict) -> dict:
    from coordinator_core.bash_guards.leg_attribution import leg
    from coordinator_core.hooks._preuse_phases import check_deadline, hold_verdict

    name = event.get("hook_event_name") or ""
    envelopes: list[Any] = []
    for op in ops_for(name, event.get("tool_name")):
        check_deadline(op)
        with leg(op):
            out = _shape(name, _call_op(op, event), op)
        envelopes.append(out)
        if _is_deny(out):
            hold_verdict(merge_envelopes(name, envelopes))
            break
        updated = _hso(out).get("updatedInput")
        if isinstance(updated, dict):
            event = {**event, "tool_input": updated}
    return merge_envelopes(name, envelopes)


def dispatch_event(event: dict) -> dict:
    """Contract: `event` is the flat hook payload (`hook_event_name`, `tool_name`, ...); returns the
    merged envelope of every op `ops_for(hook_event_name, tool_name)` names, run in table order under
    one `run_phased` frame and stopping at the first deny. A deadline stop answers the held deny,
    else `no_advisory()`."""
    from coordinator_core.hooks._preuse_phases import run_phased

    if not isinstance(event, dict) or not ops_for(event.get("hook_event_name") or "", event.get("tool_name")):
        return no_advisory()
    return run_phased(OP_NAME, event, _chain)


@register_op(OP_NAME)
def _handler(params: dict, repo_root=None) -> dict:
    return dispatch_event(payload_of(params))
