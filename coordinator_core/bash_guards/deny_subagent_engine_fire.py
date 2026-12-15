"""coordinator_core.bash_guards.deny_subagent_engine_fire -- PreToolUse(Bash|PowerShell) hard-deny: a
Claude subagent never runs `coordinator-invoke` on a new-run fire op (`engine_ask.submit`,
`dispatch.emit`, `workflow.fire`).

A subagent shares its EM's environment, so the op cannot see it; the payload's `agent_id` is the only
place the identity exists. The refusal text and the op set come from
`coordinator_core.session.engine_fire_caller`, the one predicate every fire seam shares.

DETECTION IS COMMAND POSITION. A segment that runs a `coordinator-invoke` launcher and carries a fire op
as a later argument is a fire; the same text in a grep pattern, `echo` or heredoc body is a mention and
allows. KNOWN GAPS (fail open): a launcher reached through a variable, `eval`, `xargs` or a
concatenated name. SCOPED TO SUBAGENTS: any non-empty `agent_id` string; the main loop is never denied.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
GENERATES: List[str] = []

GUARD_NAME = "deny-subagent-engine-fire"
_LAUNCHER_MARKERS = ("coordinator-invoke", "coordinator_invoke")


def _fire_op(cmd: str) -> Optional[str]:
    """The fire op a `coordinator-invoke` segment of `cmd` names, else None."""
    from coordinator_core.bash_guards._command_tokenizer import _strip_heredocs
    from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import _segments
    from coordinator_core.session.engine_fire_caller import FIRE_OPS

    for tokens in _segments(_strip_heredocs(cmd)):
        lowered = [t.lower() for t in tokens]
        for i, tok in enumerate(lowered):
            base = tok.replace("\\", "/").rsplit("/", 1)[-1]
            if not any(base.startswith(m) for m in _LAUNCHER_MARKERS):
                continue
            for later in tokens[i + 1:]:
                if later in FIRE_OPS:
                    return later
    return None


def check(
    payload: dict,
    resolve_wiki_citation: Optional[Callable[[str], str]] = None,
) -> Any:
    """`None` (allow) or the hard-deny record. `resolve_wiki_citation` is accepted for the chain's
    call signature and unused. Fails open on a malformed payload or any exception."""
    del resolve_wiki_citation
    try:
        if not isinstance(payload, dict) or payload.get("tool_name") not in MATCHERS:
            return None
        agent_id = payload.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            return None
        tool_input = payload.get("tool_input")
        cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(cmd, str) or "invoke" not in cmd.lower():
            return None
        op = _fire_op(cmd)
        if op is None:
            return None
        from coordinator_core.session.engine_fire_caller import engine_fire_refusal

        reason = engine_fire_refusal(op, {}, payload)
        if not reason:
            return None
    except Exception:
        return None
    from coordinator_core.bash_guards._rewrite_support import _deny_record
    from coordinator_core.guard_messages.alternative_record import EscalationRoute

    return _deny_record(
        GUARD_NAME,
        "BLOCKED: " + reason,
        (
            EscalationRoute(
                report_what="the engine-run submission you need fired",
                authorize_what="the main EM session firing it",
            ),
        ),
    )
