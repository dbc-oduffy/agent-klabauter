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
`chain_parent` run with a record dir and no pending chained child: a halted or abandoned child is not pending) is the engine's own M+ hand-off and passes; so does a `launcher_child` emit with no `chain_parent` that names an existing run as `reserved_run_id` or `resume_run_id`.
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


def _own_launcher_child_failure(params: dict, cwd: Path) -> Optional[str]:
    """None when a `launcher_child` emit without `chain_parent` names a `reserved_run_id` or `resume_run_id`
    whose record dir exists (the op verifies the live token and launcher fire), else the failed condition."""
    from coordinator_core.ops.dispatch_emit.minted_run import RECORD_DIR_ROOT

    run_id = params.get("reserved_run_id") or params.get("resume_run_id")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        return "params carry no valid chain_parent run id and no reserved_run_id or resume_run_id"
    for root in (cwd, *cwd.parents):
        if (root / RECORD_DIR_ROOT / run_id).is_dir():
            return None
    return f"launcher child run {run_id} has no record dir under {cwd} or its parents"


def _chain_emit_failure(args: List[str], cwd: Path) -> Optional[str]:
    """None when the emit hands off from an existing run (record dir present) with no pending chained child
    (live or minted-only; a halted or abandoned one does not count), else the exemption condition that failed."""
    from coordinator_core.ops.dispatch_emit.minted_run import RECORD_DIR_ROOT, pending_chained_child

    params = _emit_params(args, cwd)
    if params is None:
        return "emit params unreadable (no --params-file or inline JSON object)"
    if params.get("launcher_child") is not True:
        return "params lack launcher_child: true"
    parent = params.get("chain_parent")
    if parent is None:
        return _own_launcher_child_failure(params, cwd)
    if not isinstance(parent, str) or not _RUN_ID.fullmatch(parent):
        return "params carry no valid chain_parent run id"
    for root in (cwd, *cwd.parents):
        if (root / RECORD_DIR_ROOT / parent).is_dir():
            child = pending_chained_child(root, parent)
            return None if child is None else f"chain_parent {parent} already has a pending chained child {child}"
    return f"chain_parent {parent} has no record dir under {cwd} or its parents"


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
        failed = None
        if op == "dispatch.emit":
            failed = _chain_emit_failure(args, Path(str(payload.get("cwd") or ".")).resolve())
            if failed is None:
                return None
        from coordinator_core.session.engine_fire_caller import engine_fire_refusal

        reason = engine_fire_refusal(op, {}, payload)
        if not reason:
            return None
        if failed:
            reason += f" Chain-emit exemption not met: {failed}."
    except Exception:
        return None
    from coordinator_core.bash_guards._rewrite_support import _deny_record
    from coordinator_core.guard_messages.alternative_record import EscalationRoute

    return _deny_record(
        GUARD_NAME,
        reason,
        (
            EscalationRoute(
                report_what="the run",
                authorize_what="the EM firing it",
            ),
        ),
    )
