"""coordinator_core.hooks.event_dispatch — contract for `hooks.dispatch_event`: one op frame per
tool-call event, replacing one cold process per matching hook registration.

`EVENT_TABLE` rows are (event, matcher regex, ordered hook ops, advisory flag, leg class), one
per plugin registration an op serves, in the plugin manifest's order. A per-family aggregator stays
registered and is the body its row calls; no leg is re-folded here. `merge_envelopes` is the one merge rule, production's
`_inproc_dispatch._absorb`/`_compose`: contexts and systemMessages join with one newline and keep
their own stamps, the last `updatedInput` wins, and a deny ends the chain keeping what was gathered.

`dispatch_event` runs every matching op in-process, in table order, under one
`_preuse_phases.run_phased` frame, stops at the first deny, and merges the envelopes. Advisory ops
ahead of the frame's last engine deny op share one time budget; past it an op's answer is dropped. A leg in
`_EVENT_LEGS` answers from the whole event in place of the op's registered handler. Stdlib plus
the dependency-free envelope leaf at import; the op machinery loads lazily inside the chain.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Tuple

from coordinator_core._hook_envelope import no_advisory, payload_of, plain_stdout
from coordinator_core.ipc import register_op
from coordinator_core.rag_servers import ANY_TOOL_MATCHER, REGISTERED_TOOL_MATCHER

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

#: Not rows, on purpose. The frame blocks the session, so the async legs
#: (`hooks.sessionstart_async_dispatch`, `hooks.session_start_codex_windowsapps_heal`) keep their
#: own async registration, `hook-run --stdin-hook hooks.<op>`. `hooks.claude_external_registry`
#: must run in a child of the session, so it stays a script.
#: On Stop, `hooks.stop_dispatch` already composes the tripwire and watchdog ops.
# Internal to this frame. There is no standalone op to advance another session's mailbox.
_MAILBOX = "agent_pipe.mailbox_advisory"
EVENT_TABLE: Tuple[EventRow, ...] = (
    _deny_row("PreToolUse", "Bash|PowerShell", "hooks.preuse_bash_dispatch"),
    _deny_row("PreToolUse", f"Bash|PowerShell|{ANY_TOOL_MATCHER}", "hooks.guard_engine_corpus_only"),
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
    _advise_row(
        "PreToolUse",
        f"WebSearch|WebFetch|Workflow|{ANY_TOOL_MATCHER}",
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
    # invariant: no engine op follows a plugin leg in its frame. A leg may wait to the hook deadline, so
    # it spends only what the engine's own checks left, and it is the one that may go unjudged.
    _deny_row("PreToolUse", "Bash|PowerShell", "hooks.plugin_leg_guard_runaway_spawn"),
    _deny_row("PreToolUse", "Bash|PowerShell", "hooks.plugin_leg_guard_family_stage_prompt_preamble"),
    _deny_row("PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "hooks.plugin_leg_preuse_write_dispatch"),
    _deny_row("PreToolUse", "Write|Edit|MultiEdit", "hooks.plugin_leg_pretooluse_config_abs_path_guard"),
    _advise_row("PreToolUse", "Write|Edit|MultiEdit", "hooks.plugin_leg_guard_python_syntax_on_write"),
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
    _advise_row("PostToolUse", REGISTERED_TOOL_MATCHER, "hooks.project_rag_abort_banner"),
    _advise_row("PostToolUse", "", _MAILBOX),
    # invariant: no row follows these in their event; one may wait to the hook deadline.
    _advise_row("PostToolUse", "Write|Edit|MultiEdit", "hooks.plugin_leg_postuse_split_readme_autosync"),
    _advise_row("PostToolUse", "SendMessage", "hooks.plugin_leg_postuse_sendmessage_unimatrix_route"),
    _advise_row("SessionStart", _ANY_START, "hooks.sessionstart_dispatch"),
    _advise_row("SessionStart", _ANY_START, "hooks.assert_em_role"),
    _advise_row("SessionStart", "startup|resume|clear", "hooks.session_start_group_em_autoenter"),
    _advise_row("SessionStart", "startup|resume|clear", "hooks.project_rag_detect"),
    _advise_row("SessionStart", "startup|resume|clear|fork", "hooks.session_start_thread_caps"),
    _deny_row("Stop", "", "hooks.stop_dispatch"),
    _deny_row("Stop", "", "hooks.guard_turn_intent"),
    _advise_row("SessionEnd", "", "hooks.sessionend_archive_session"),
    _advise_row("SubagentStart", "", "hooks.track_dispatched_agents", "hooks.cater_subagent_start"),
    _advise_row("SubagentStart", "", "hooks.subagent_start_unreal_training_notice"),
    _advise_row("SubagentStart", "", "hooks.workflow_step_dispatch"),
    _advise_row("SubagentStop", "", "hooks.subagent_zero_tool_use_detect"),
    _advise_row("SubagentStop", "", "hooks.workflow_step_dispatch"),
    _advise_row("UserPromptExpansion", "", "hooks.userpromptexpansion_dispatch"),
    _advise_row("UserPromptSubmit", "", "hooks.runtime_tripwire_em_check"),
    _advise_row("UserPromptSubmit", "", "hooks.em_engine_nag"),
    # Plugin hook hosts, started off the answer path so a tool call finds its host running.
    _advise_row("SessionStart", _ANY_START, "hooks.foreign_hook_warm"),
    _advise_row("UserPromptSubmit", "", "hooks.foreign_hook_warm"),
    _advise_row("PreCompact", "", "hooks.context_pressure_precompact"),
    _advise_row("PostToolUseFailure", "", "hooks.postusefailure_cross_repo_memo_remediate"),
    _advise_row("PostToolUseFailure", "", "hooks.postusefailure_path_fault_advisory"),
    _advise_row("PostToolUseFailure", REGISTERED_TOOL_MATCHER, "hooks.project_rag_abort_banner"),
    _advise_row("PostToolUseFailure", "SendMessage", "hooks.plugin_leg_postuse_sendmessage_unimatrix_route"),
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


def _deny_ops(event: dict) -> Tuple[str, ...]:
    """The ops of this PreToolUse call's frame that can deny it, in run order; empty for any other event."""
    if event.get("hook_event_name") != "PreToolUse":
        return ()
    can = {op for row in rows_for("PreToolUse", matcher_subject(event)) if not row.advisory for op in row.ops}
    return tuple(op for op in ops_for("PreToolUse", matcher_subject(event)) if op in can)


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


def _subagent_start(event: dict) -> dict:
    """Bookkeeping, start text and code-search duty as one envelope."""
    from coordinator_core.hooks.subagent_start_leg import subagent_start_answer

    return subagent_start_answer(event, _code_search_duty(event))


def _code_search_duty(event: dict) -> str:
    """The code-search duty text; "" when building it raises, so the bookkeeping still runs."""
    try:
        from coordinator_core.hooks.subagent_start_leg import effective_type
        from coordinator_core.hooks.support.code_intel_push import code_intel_push
        from coordinator_core.warm.caller_context import resolve_caller_context

        cwd, agent_type = event.get("cwd"), event.get("agent_type")
        return code_intel_push(
            cwd if isinstance(cwd, str) else "",
            agent_type if isinstance(agent_type, str) else "",
            effective_type(event),
            resolve_caller_context(event).plugin_root,
        )
    except Exception as exc:  # noqa: BLE001 - the duty text is advice
        import sys

        print(f"[event_dispatch] code-search duty skipped (fail-open): {type(exc).__name__}", file=sys.stderr)
        return ""


def _mailbox(event: dict) -> dict:
    from coordinator_core._hook_envelope import post_advisory
    from coordinator_core.agent_pipe.mailbox_advisory import read_for_hook

    text, mark = read_for_hook(event, spool_text=event["_shown_advisory"])
    event["_mailbox_read"].append((text or event["_shown_advisory"], mark))
    return post_advisory(text) if text else no_advisory()


def _precompact(event: dict) -> dict:
    """The compaction steering line as plain stdout; {} when there is none."""
    import json

    from coordinator_core.hooks.context_pressure_precompact import run

    text = run(json.dumps(event))
    return plain_stdout(text) if text.strip() else no_advisory()


def _ran_with_first_of_row(event: dict) -> dict:
    return no_advisory()


#: (event, op) -> the answer for that leg, taking the event itself: these ops' registered handlers
#: read other field names and need a repo, which `_call_op`'s bare call does not give them.
_EVENT_LEGS: dict[Tuple[str, str], Callable[[dict], Any]] = {
    ("SubagentStart", "hooks.track_dispatched_agents"): _subagent_start,
    ("SubagentStart", "hooks.cater_subagent_start"): _ran_with_first_of_row,
    ("PreCompact", "hooks.context_pressure_precompact"): _precompact,
    ("PostToolUse", _MAILBOX): _mailbox,
}


#: What `_call_op` answers for an op that raised or is not registered; an op with nothing to say answers None or `{}`.
_BROKEN = object()


def _call_op(op: str, event: dict, leg_fn: Optional[Callable[[dict], Any]] = None) -> Any:
    """Run `leg_fn`, else the op's registered handler, in-process; one that raises (bar a deadline
    stop) answers `_BROKEN`, so one broken leg never blanks the frame."""
    from coordinator_core.hooks._preuse_phases import DeadlineStop
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    try:
        return leg_fn(event) if leg_fn else reentrant_dispatch(op, event)
    except DeadlineStop:
        raise
    except Exception as exc:  # noqa: BLE001 - per-leg fail-open
        import sys

        print(f"[event_dispatch] {op} skipped (fail-open): {type(exc).__name__}", file=sys.stderr)
        return _BROKEN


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


def _no_verdict_for(event: dict) -> Optional[Callable[..., dict]]:
    """What answers this call when its guards gave no verdict; None when no op of its frame can deny it."""
    from coordinator_core.hooks._preuse_phases import told_unjudged

    return _shell_no_verdict(event) or (told_unjudged if _deny_ops(event) else None)


def _told_beside(name: str, gathered: Tuple[Any, ...], event: dict) -> Callable[[], dict]:
    """What answers a frame stopped at a plugin leg that can deny: `gathered` plus the notice. A shell command
    here has its guards' verdict already, so the leg's silence is told and never refused."""
    from coordinator_core.hooks._preuse_phases import told_unjudged

    return lambda: merge_envelopes(name, [*gathered, told_unjudged(event)])


_ADVISORY_BUDGET_S = 0.5
#: Ops that run a plugin's own script. They judge the call as the caller sent it, never an earlier
#: op's rewrite of it, because the plugin's own row does.
_PLUGIN_LEG_PREFIX = "hooks.plugin_leg_"


def _capped_ops(name: str, subject: str) -> frozenset[str]:
    """The advisory ops that run ahead of this frame's last engine deny op."""
    ops = [op for op in ops_for(name, subject) if not op.startswith(_PLUGIN_LEG_PREFIX)]
    denying = {op for row in rows_for(name, subject) if not row.advisory for op in row.ops}
    last = max((i for i, op in enumerate(ops) if op in denying), default=0)
    return frozenset(op for op in ops[:last] if op not in denying)


def _call_within(seconds: float, op: str, event: dict, leg_fn: Optional[Callable[[dict], Any]]) -> Tuple[bool, Any]:
    """(finished, answer) of `_call_op` run in a daemon thread and waited on for `seconds`. A thread
    still running is left behind: it can hold no verdict for the frame. Re-raises what it raised."""
    import contextvars
    import threading

    from coordinator_core.hooks import _preuse_phases

    box: dict[str, Any] = {}
    done = threading.Event()

    def work() -> None:
        _preuse_phases._HELD.set(None)
        try:
            box["value"] = _call_op(op, event, *((leg_fn,) if leg_fn else ()))
        except BaseException as exc:  # noqa: BLE001 - relayed to the chain thread
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True).start()
    if not done.wait(seconds):
        return False, None
    if "error" in box:
        raise box["error"]
    return True, box["value"]


def _chain(event: dict, mailbox_read=None) -> dict:
    import time

    from coordinator_core.bash_guards.leg_attribution import leg
    from coordinator_core.hooks._preuse_phases import (
        DeadlineStop, check_deadline, hold_verdict, past_deadline, told_unjudged,
    )
    from coordinator_core.telemetry import op_row_fields

    name = event.get("hook_event_name") or ""
    subject = matcher_subject(event)
    capped = _capped_ops(name, subject)
    budget = _ADVISORY_BUDGET_S
    sent = event
    over: list[str] = []
    envelopes: list[Any] = []
    denying = _deny_ops(event)
    shown = ""
    for op in ops_for(name, subject):
        is_plugin_leg = op.startswith(_PLUGIN_LEG_PREFIX)
        if is_plugin_leg:
            # A leg that runs to the deadline must not drop what the engine's own ops answered; one that
            # could have denied is told as well, once, by whoever answers for the stopped chain.
            told = _told_beside(name, tuple(envelopes), sent) if op in denying else None
            hold_verdict(merge_envelopes(name, envelopes), latest=True, unfinished=told)
        if op == _MAILBOX:
            if past_deadline():
                continue
        else:
            check_deadline(op)
        leg_fn = _EVENT_LEGS.get((name, op))
        seen = sent if op.startswith(_PLUGIN_LEG_PREFIX) else event
        if op == _MAILBOX:
            seen = {**sent, "_shown_advisory": shown, "_mailbox_read": mailbox_read}
        with leg(op):
            # Two arguments unless the op has its own leg: in-test doubles take (op, event).
            leg_args = (leg_fn,) if leg_fn else ()
            if op in capped:
                started = time.monotonic()
                finished, answer = _call_within(max(0.0, budget), op, seen, leg_fn)
                budget -= time.monotonic() - started
                if not finished:
                    over.append(op)
                    op_row_fields.attach(advisory_over_budget=",".join(over))
            else:
                answer = _call_op(op, seen, *leg_args)
            broken = answer is _BROKEN or getattr(answer, "unanswered", False)
            crashed = _shell_no_verdict(event) if op == _SHELL_GUARDS and (answer is None or broken) else None
            if crashed:
                out = crashed(event, late=False)
            elif broken and op in denying:
                if past_deadline():
                    raise DeadlineStop(op)
                out = told_unjudged(sent, "crashed")
            else:
                out = _shape(name, answer, op)
        envelopes.append(out)
        if name == "Stop" and op == "hooks.guard_turn_intent" and mailbox_read is not None:
            from coordinator_core.agent_pipe.mailbox_advisory import StopReply

            if isinstance(out, StopReply):
                mailbox_read.append(out)
        if op == "hooks.postuse_advisory_dispatch":
            shown = _hso(out).get("additionalContext") or ""
        # The shell guards, or every op that can deny, have answered: a later advisory op running late is no
        # missing verdict.
        if _is_deny(out) or op == _SHELL_GUARDS or op == (denying or (None,))[-1]:
            hold_verdict(merge_envelopes(name, envelopes), latest=True)
        if _is_deny(out):
            break
        if name == "SubagentStart" and out:
            # Its bookkeeping is done: a deadline stop at a later row must not drop the report path.
            hold_verdict(merge_envelopes(name, envelopes))
        updated = _hso(out).get("updatedInput")
        if isinstance(updated, dict):
            event = {**event, "tool_input": updated}
    return merge_envelopes(name, envelopes)


def dispatch_event(event: dict) -> dict:
    """Contract: `event` is the flat hook payload (`hook_event_name`, `tool_name`, ...); returns the
    merged envelope of every op `ops_for(hook_event_name, matcher_subject(event))` names, run in
    table order under one `run_phased` frame and stopping at the first deny. Advisory ops ahead of
    the last engine deny op share `_ADVISORY_BUDGET_S`; one that overruns answers nothing and is named in
    `advisory_over_budget` on the request row. A deadline stop answers the held verdict, what the engine
    ops answered before a plugin leg that ran out the frame (with a notice where that leg can deny), or the
    first SubagentStart text, else `_no_verdict_for`'s answer, else `no_advisory()`."""
    from coordinator_core.hooks._preuse_phases import run_phased

    if not isinstance(event, dict) or not ops_for(event.get("hook_event_name") or "", matcher_subject(event)):
        return no_advisory()
    if event.get("hook_event_name") not in ("PostToolUse", "Stop"):
        return run_phased(OP_NAME, event, _chain, _no_verdict_for(event))

    mailbox_read = []
    answer = run_phased(OP_NAME, event, lambda row: _chain(row, mailbox_read), _no_verdict_for(event))
    if event.get("hook_event_name") == "Stop":
        return mailbox_read[0].include_mail(answer) if mailbox_read else answer
    for text, mark in mailbox_read:
        if text in (_hso(answer).get("additionalContext") or ""):
            mark()
    return answer


@register_op(OP_NAME)
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return dispatch_event(payload)
