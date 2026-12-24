"""coordinator_core.hooks.event_dispatch — contract for `hooks.dispatch_event`: one op frame per
tool-call event, replacing one cold process per matching hook registration.

`EVENT_TABLE` rows are (event, matcher regex, ordered hook ops, advisory flag, leg class), one
per plugin registration an op serves, in the plugin manifest's order. A per-family aggregator stays
registered and is the body its row calls; no leg is re-folded here. `merge_envelopes` is the one merge rule, production's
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
from typing import Any, Callable, Iterable, Optional, Tuple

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

    `matcher` is a `re.fullmatch` regex over the event's matcher subject (`matcher_subject`); the
    empty string matches every subject, including none. `ops` run in order. `advisory` is True only when no op in the row
    can deny; `leg_class` is the row's strongest class.
    """

    event: str
    matcher: str
    ops: Tuple[str, ...]
    advisory: bool
    leg_class: str

    def matches(self, event: str, subject: Optional[str]) -> bool:
        if event != self.event:
            return False
        if not self.matcher:
            return True
        return re.fullmatch(self.matcher, subject or "") is not None


def _deny_row(event: str, matcher: str, *ops: str) -> EventRow:
    return EventRow(event, matcher, ops, False, BLOCKING)


def _advise_row(event: str, matcher: str, *ops: str) -> EventRow:
    return EventRow(event, matcher, ops, True, RECONSTRUCTABLE)


_ANY_START = "startup|resume|clear|compact|fork"
_RAG_TOOLS = "mcp__project-rag__.*"

#: Not rows, on purpose. The frame blocks the session, so the async legs
#: (`hooks.sessionstart_async_dispatch`, `hooks.session_start_codex_windowsapps_heal`) keep their
#: own async registration, `hook-run --stdin-hook hooks.<op>`. `hooks.claude_external_registry`
#: must run in a child of the session, so it stays a script.
#: `hooks.guard_manufactured_blocker`, and on Stop the tripwire and watchdog ops, are composed by
#: `hooks.stop_dispatch`; a row for any of them would run a leg twice.
EVENT_TABLE: Tuple[EventRow, ...] = (
    _deny_row("PreToolUse", "Bash|PowerShell", "hooks.preuse_bash_dispatch"),
    _advise_row("PreToolUse", "Bash|PowerShell", "hooks.guard_git_merge_dirty_tree"),
    _deny_row("PreToolUse", "Agent", "hooks.guard_agent_route_admission"),
    _advise_row("PreToolUse", "Agent", "hooks.guard_ue_specialist_advisory"),
    _deny_row("PreToolUse", "Agent|Workflow", "hooks.guard_brief_prescribed_method"),
    _advise_row("PreToolUse", "Agent|Workflow", "hooks.nudge_em_agent_dispatch"),
    # The op gates itself on the route table's tool names, so any MCP tool may reach it.
    _advise_row("PreToolUse", "Bash|mcp__.*", "hooks.guard_editor_python_direct"),
    _deny_row("PreToolUse", "Read|Grep|Glob", "hooks.preuse_search_dispatch"),
    _advise_row(
        "PreToolUse",
        "Read|Grep|Glob|Bash|PowerShell|Workflow|Write|Edit|MultiEdit|NotebookEdit",
        "hooks.em_presubmit_advisory",
    ),
    _advise_row("PreToolUse", "Read|Grep|Bash|Workflow|Skill", "hooks.em_submit_injection"),
    _advise_row(
        "PreToolUse",
        f"WebSearch|WebFetch|Workflow|{_RAG_TOOLS}|mcp__example_retrieval_repo__.*",
        "hooks.guard_corpus_first",
    ),
    _deny_row("PreToolUse", "Agent", "hooks.preuse_agent_dispatch"),
    _advise_row("PreToolUse", "Monitor", "hooks.preuse_monitor_dispatch"),
    _deny_row("PreToolUse", "SendMessage", "hooks.preuse_sendmessage_dispatch"),
    _advise_row(
        "PreToolUse",
        "SendMessage",
        "hooks.block_group_em_agent_cap_grant",
        "hooks.rewrite_sendmessage_peer_name",
    ),
    _advise_row("PreToolUse", "Agent", "hooks.nudge_named_agent_report_delivery"),
    _advise_row("PreToolUse", "Skill", "hooks.preuse_skill_dispatch"),
    _deny_row("PreToolUse", "Workflow", "hooks.preuse_workflow_dispatch"),
    _deny_row("PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "hooks.preuse_write_dispatch"),
    _deny_row("PreToolUse", "EnterWorktree|ExitWorktree", "hooks.block_worktree_tool"),
    _advise_row("PreToolUse", "AskUserQuestion", "hooks.nudge_autonomous_askuserquestion"),
    _advise_row(
        "PreToolUse",
        "TaskList|TaskGet|TaskOutput|ListAgents|ReadNotifications",
        "hooks.flag_em_poll_in_flight",
    ),
    _advise_row("PreToolUse", "TaskStop", "hooks.taskstop_reaper"),
    # Thread caps before priority: the priority op must see the capped command.
    _advise_row("PreToolUse", "Bash|PowerShell", "hooks.preuse_python_thread_caps"),
    _advise_row("PreToolUse", "Bash|PowerShell", "hooks.preuse_bash_bulk_cpu_priority"),
    _advise_row("PostToolUse", "", "hooks.postuse_subagent_compaction_warning"),
    _advise_row(
        "PostToolUse", "Write|Edit|MultiEdit|Bash|PowerShell", "hooks.postuse_stop_family_dispatch"
    ),
    _advise_row("PostToolUse", "Write|Edit|MultiEdit", "hooks.postuse_declaration_gate"),
    _advise_row("PostToolUse", "Bash|PowerShell", "hooks.taskstop_launch_recorder"),
    _advise_row("PostToolUse", "AskUserQuestion", "hooks.record_askuserquestion_answer"),
    _advise_row("PostToolUse", "ExitPlanMode", "hooks.plan_persistence_check"),
    _advise_row("PostToolUse", "Agent", "hooks.agent_postuse_dispatch"),
    _advise_row("PostToolUse", "Agent", "hooks.runtime_tripwire_em_check"),
    _advise_row(
        "PostToolUse",
        "Write|Edit|MultiEdit|NotebookEdit|Agent|Workflow",
        "hooks.postuse_advisory_dispatch",
    ),
    _advise_row("PostToolUse", "Skill|Agent|Workflow", "hooks.watchdog_undischarged_next_move"),
    _advise_row("PostToolUse", _RAG_TOOLS, "hooks.example_retrieval_repo_abort_banner"),
    _advise_row("SessionStart", _ANY_START, "hooks.sessionstart_dispatch"),
    _advise_row("SessionStart", _ANY_START, "hooks.assert_em_role"),
    _advise_row("SessionStart", "startup|resume|clear", "hooks.session_start_group_em_autoenter"),
    _advise_row("SessionStart", "startup|resume|clear", "hooks.example_retrieval_repo_detect"),
    _advise_row("SessionStart", "startup|resume|clear|fork", "hooks.session_start_thread_caps"),
    _deny_row("Stop", "", "hooks.stop_dispatch"),
    _deny_row("Stop", "", "hooks.guard_turn_intent"),
    _advise_row("SessionEnd", "", "hooks.sessionend_archive_session"),
    _advise_row("SubagentStart", "", "hooks.track_dispatched_agents"),
    _advise_row("SubagentStart", "", "hooks.subagent_start_unreal_training_notice"),
    _advise_row("SubagentStart", "", "hooks.workflow_step_dispatch"),
    _advise_row("SubagentStop", "", "hooks.subagent_zero_tool_use_detect"),
    _advise_row("SubagentStop", "", "hooks.workflow_step_dispatch"),
    _advise_row("UserPromptExpansion", "", "hooks.userpromptexpansion_dispatch"),
    _advise_row("UserPromptSubmit", "", "hooks.runtime_tripwire_em_check"),
    _advise_row("UserPromptSubmit", "", "hooks.em_engine_nag"),
    _advise_row("UserPromptSubmit", "", "hooks.em_submit_injection"),
    # Plugin hook hosts, started off the answer path so a tool call finds its host running.
    _advise_row("SessionStart", _ANY_START, "hooks.foreign_hook_warm"),
    _advise_row("UserPromptSubmit", "", "hooks.foreign_hook_warm"),
    _advise_row("PreCompact", "", "hooks.context_pressure_precompact"),
    _advise_row("PostToolUseFailure", "", "hooks.postusefailure_cross_repo_memo_remediate"),
    _advise_row("PostToolUseFailure", "", "hooks.postusefailure_path_fault_advisory"),
    _advise_row("PostToolUseFailure", _RAG_TOOLS, "hooks.example_retrieval_repo_abort_banner"),
    _advise_row("CwdChanged", "", "hooks.nudge_cross_repo_cwd_boundary"),
    _advise_row("ConfigChange", "", "hooks.guard_config_change_hookstack_selfdefence"),
)


def matcher_subject(event: dict) -> str:
    """The payload field a row's matcher is tested against: `source` for SessionStart, else
    `tool_name`."""
    key = "source" if event.get("hook_event_name") == "SessionStart" else "tool_name"
    return event.get(key) or ""


def rows_for(event: str, subject: Optional[str] = None) -> Tuple[EventRow, ...]:
    """The table rows matching this event and matcher subject, in table order."""
    return tuple(row for row in EVENT_TABLE if row.matches(event, subject))


def ops_for(event: str, subject: Optional[str] = None) -> Tuple[str, ...]:
    """The ordered, de-duplicated ops one frame runs for this event and matcher subject."""
    seen: dict[str, None] = {}
    for row in rows_for(event, subject):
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


#: Once it answered, the command is judged: a later op running late is no missing verdict.
_SHELL_GUARDS = "hooks.preuse_bash_dispatch"


def _broken_shell_guards(event: dict, late: bool = True) -> dict:
    """The answer when the bash dispatcher itself does not import: that of its own import-failure leg."""
    from coordinator_core._hook_envelope import context_only, deny
    from coordinator_core.hooks._irreversible_shapes import _irreversible_on_import_failure
    from coordinator_core.hooks._preuse_phases import log_unjudged

    tool_input = event.get("tool_input")
    matched = _irreversible_on_import_failure(tool_input.get("command") if isinstance(tool_input, dict) else None)
    refusal = f"`{matched}` denied: bash guard chain failed to import." if matched else None
    if not refusal:
        try:
            from coordinator_core.protected_rm_target import native_refusal

            refusal = native_refusal(event)
        except Exception:  # noqa: BLE001 -- broken as well: the notice below still says that nothing ran
            pass
    log_unjudged(event, "the shell guards failed to import", bool(refusal))
    if refusal:
        return deny("PreToolUse", refusal)
    message = "coordinator: the shell guards failed to import; allowed, not evaluated."
    return {"systemMessage": message, **context_only("PreToolUse", message)}


def _shell_no_verdict(event: dict) -> Optional[Callable[..., dict]]:
    """What answers a PreToolUse shell call its guards gave no verdict on, else None. Loaded before the chain starts:
    once the deadline is spent, an import still held by the chain thread would block the answer."""
    if event.get("hook_event_name") != "PreToolUse" or event.get("tool_name") not in ("Bash", "PowerShell"):
        return None
    try:
        from coordinator_core.hooks.preuse_bash_dispatch import no_verdict
    except Exception:  # noqa: BLE001
        return _broken_shell_guards
    return no_verdict


def _chain(event: dict) -> dict:
    from coordinator_core.bash_guards.leg_attribution import leg
    from coordinator_core.hooks._preuse_phases import check_deadline, hold_verdict

    name = event.get("hook_event_name") or ""
    envelopes: list[Any] = []
    for op in ops_for(name, matcher_subject(event)):
        check_deadline(op)
        with leg(op):
            raw = _call_op(op, event)
            crashed = _shell_no_verdict(event) if raw is None and op == _SHELL_GUARDS else None
            out = crashed(event, late=False) if crashed else _shape(name, raw, op)
        envelopes.append(out)
        if _is_deny(out) or op == _SHELL_GUARDS:
            hold_verdict(merge_envelopes(name, envelopes))
        if _is_deny(out):
            break
        updated = _hso(out).get("updatedInput")
        if isinstance(updated, dict):
            event = {**event, "tool_input": updated}
    return merge_envelopes(name, envelopes)


def dispatch_event(event: dict) -> dict:
    """Contract: `event` is the flat hook payload (`hook_event_name`, `tool_name`, ...); returns the
    merged envelope of every op `ops_for(hook_event_name, matcher_subject(event))` names, run in
    table order under one `run_phased` frame and stopping at the first deny. A deadline stop answers
    the held verdict, else `_shell_no_verdict`'s answer, else `no_advisory()`."""
    from coordinator_core.hooks._preuse_phases import run_phased

    if not isinstance(event, dict) or not ops_for(event.get("hook_event_name") or "", matcher_subject(event)):
        return no_advisory()
    return run_phased(OP_NAME, event, _chain, _shell_no_verdict(event))


@register_op(OP_NAME)
def _handler(params: dict, repo_root=None) -> dict:
    return dispatch_event(payload_of(params))
