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

A launcher-child chain emit (`dispatch.emit` whose params carry `launcher_child: true` and a
`chain_parent` run with a record dir and no chained child yet) is the engine's own M+ hand-off and passes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
GENERATES: List[str] = []

GUARD_NAME = "deny-subagent-engine-fire"
_LAUNCHER_MARKERS = ("coordinator-invoke", "coordinator_invoke")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _fire_op(cmd: str) -> Optional[Tuple[str, List[str]]]:
    """The fire op a `coordinator-invoke` segment of `cmd` names and the tokens after it, else None."""
    from coordinator_core.bash_guards._command_tokenizer import _strip_heredocs
    from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import _segments
    from coordinator_core.session.engine_fire_caller import FIRE_OPS

    for tokens in _segments(_strip_heredocs(cmd)):
        lowered = [t.lower() for t in tokens]
        for i, tok in enumerate(lowered):
            base = tok.replace("\\", "/").rsplit("/", 1)[-1]
            if not any(base.startswith(m) for m in _LAUNCHER_MARKERS):
                continue
            for j in range(i + 1, len(tokens)):
                if tokens[j] in FIRE_OPS:
                    return tokens[j], tokens[j + 1:]
    return None


def _emit_params(args: List[str], cwd: Path) -> Optional[dict]:
    """The `dispatch.emit` params from `--params-file <path>` or an inline JSON argument, else None."""
    for k, tok in enumerate(args):
        if tok == "--params-file" and k + 1 < len(args):
            path = Path(args[k + 1])
            text = (path if path.is_absolute() else cwd / path).read_text(encoding="utf-8")
        elif tok.startswith("{"):
            text = tok
        else:
            continue
        params = json.loads(text)
        return params if isinstance(params, dict) else None
    return None


def _is_unchained_chain_emit(args: List[str], cwd: Path) -> bool:
    """True when the emit hands off from an existing run (record dir present) that has no chained child yet."""
    from coordinator_core.ops.dispatch_emit.minted_run import RECORD_DIR_ROOT, chained_child

    params = _emit_params(args, cwd)
    parent = params.get("chain_parent") if params else None
    if params is None or params.get("launcher_child") is not True or not isinstance(parent, str) or not _RUN_ID.fullmatch(parent):
        return False
    for root in (cwd, *cwd.parents):
        if (root / RECORD_DIR_ROOT / parent).is_dir():
            return chained_child(root, parent) is None
    return False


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
        found = _fire_op(cmd)
        if found is None:
            return None
        op, args = found
        if op == "dispatch.emit" and _is_unchained_chain_emit(args, Path(str(payload.get("cwd") or ".")).resolve()):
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
