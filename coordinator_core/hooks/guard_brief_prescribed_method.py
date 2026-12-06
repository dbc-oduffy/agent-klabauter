"""coordinator_core.hooks.guard_brief_prescribed_method -- PreToolUse (Agent, Workflow) op.

Lints a dispatch brief against the consumer repo's `brief_lint.prescribed_method_patterns`
(`.claude/route-table.json`, read through `agent_route.load_route_table`): a brief that prescribes
the method ("run ue_build_job.py") takes the choice of method from the routed agent, which is the
agent that assesses the work. The brief is `tool_input.prompt` for Agent and `tool_input.script`
for Workflow; a `scriptPath` is the engine's emitted script and is not linted.

Second leg, independent of the route table: an Agent call that resolves to `general-purpose`
(omitted, blank or named) and a Workflow `agent()` call with no literal `agentType` (or
`general-purpose`) start an all-tools worker. It draws a warn-only advisory naming the narrow
types this box has (`support.narrow_agent_type`); never a deny, never a rewrite. A Workflow
`scriptPath` is read (cwd-relative, 1 MB cap) unless an engine receipt `<script>.emitted.json`
sits beside it.

Forwarder contract. `evaluate(payload, env=None, repo_root=None) -> dict` is the one body behind the
registered op and the seam a thin external hook script forwards to. Table level `warn` returns an
allow + additionalContext advisory; `strict` returns a deny resolved through `apply_guard_level`
(guard name `guard-brief-prescribed-method`). A method deny stands unchanged; a method advisory
gains the type text; the type text alone is `context_only`. No table, no `brief_lint`, no match,
or any internal error returns `{}` for that leg; each leg fails open on its own. No subprocess.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Optional

from coordinator_core._hook_envelope import allow_advisory, context_only, deny, no_advisory, payload_of
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level

GUARD_NAME = "guard-brief-prescribed-method"

_SPAN_MAX = 80


def _brief_of(tool_name: object, tool_input: Mapping) -> Optional[str]:
    key = {"Agent": "prompt", "Workflow": "script"}.get(tool_name)  # type: ignore[arg-type]
    if key is None:
        return None
    if key == "script" and tool_input.get("scriptPath"):
        return None
    brief = tool_input.get(key)
    return brief if isinstance(brief, str) and brief.strip() else None


def _message(span: str) -> str:
    span = " ".join(span.split())
    if len(span) > _SPAN_MAX:
        span = span[: _SPAN_MAX - 3] + "..."
    return (
        f"Brief prescribes a method: '{span}'.\n\n"
        "State the outcome; the routed agent chooses the method."
    )


def evaluate(
    payload: dict,
    env: "Optional[Mapping[str, str]]" = None,
    repo_root=None,
) -> dict:
    """Single-call forwarder seam -- see module docstring "Forwarder contract"."""
    try:
        return _evaluate(dict(payload_of(payload)), repo_root)
    except Exception:
        return no_advisory()


_SCRIPT_READ_CAP = 1_000_000
_TYPE_ROLE = {
    "Explore": "search",
    "Plan": "design",
    "coordinator:executor": "edits",
    "coordinator:op-relay": "one op",
}


def _workflow_script(params: dict, tool_input: Mapping) -> str:
    script = tool_input.get("script")
    if isinstance(script, str) and script.strip():
        return script
    raw = tool_input.get("scriptPath")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    path = Path(raw)
    cwd = params.get("cwd")
    if not path.is_absolute() and isinstance(cwd, str) and cwd:
        path = Path(cwd) / path
    if path.with_name(path.name + ".emitted.json").exists():
        return ""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read(_SCRIPT_READ_CAP)


def _all_tools_count(params: dict, tool_input: Mapping) -> int:
    from coordinator_core.hooks.support import narrow_agent_type

    tool = params.get("tool_name")
    if tool == "Agent":
        return 1 if narrow_agent_type.all_tools_agent_call(tool_input) else 0
    if tool == "Workflow":
        script = _workflow_script(params, tool_input)
        return narrow_agent_type.untyped_agent_calls(script) if script else 0
    return 0


def _type_advisory(params: dict, tool_input: Mapping) -> str:
    try:
        count = _all_tools_count(params, tool_input)
        if not count:
            return ""
        from coordinator_core.hooks.support import narrow_agent_type

        types = ", ".join(
            f"{name} ({_TYPE_ROLE[name]})" if name in _TYPE_ROLE else name
            for name in narrow_agent_type.narrow_types()
        )
    except Exception:
        return ""
    noun = "dispatch" if count == 1 else "dispatches"
    return f"{count} all-tools {noun} (no type or general-purpose). Name a narrow type: {types}."


def _compose(method: dict, type_text: str) -> dict:
    if not type_text:
        return method
    hso = method.get("hookSpecificOutput") if isinstance(method, dict) else None
    if not isinstance(hso, dict):
        return context_only("PreToolUse", type_text)
    if hso.get("permissionDecision") == "deny":
        return method
    merged = dict(method)
    merged["hookSpecificOutput"] = {
        **hso,
        "additionalContext": f"{hso.get('additionalContext', '')}\n\n{type_text}",
    }
    return merged


def evaluate_method_lint(payload: dict, repo_root=None) -> dict:
    """The route-table method lint alone, for a host whose spawn carries no Claude agent type."""
    try:
        params = dict(payload_of(payload))
        tool_input = params.get("tool_input")
        if not isinstance(tool_input, Mapping):
            return no_advisory()
        return _method_lint(params, tool_input, repo_root)
    except Exception:
        return no_advisory()


def _evaluate(params: dict, repo_root) -> dict:
    tool_input = params.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return no_advisory()
    type_text = _type_advisory(params, tool_input)
    try:
        method = _method_lint(params, tool_input, repo_root)
    except Exception:
        method = no_advisory()
    return _compose(method, type_text)


def _method_lint(params: dict, tool_input: Mapping, repo_root) -> dict:
    brief = _brief_of(params.get("tool_name"), tool_input)
    if brief is None:
        return no_advisory()

    from coordinator_core.ops.dispatch_emit import agent_route

    root = repo_root if repo_root else agent_route.repo_root_of(params.get("cwd"))
    if not root:
        return no_advisory()
    table = agent_route.load_route_table(root)
    if table is None or table.brief_lint is None:
        return no_advisory()

    for pattern in table.brief_lint.patterns:
        found = pattern.search(brief)
        if found is None:
            continue
        text = _message(found.group(0))
        if table.brief_lint.level == "strict":
            return apply_guard_level(GUARD_NAME, deny("PreToolUse", text)) or no_advisory()
        return allow_advisory("PreToolUse", text)
    return no_advisory()


@register_op("hooks.guard_brief_prescribed_method")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    env = payload.get("env")
    return evaluate(payload, env if isinstance(env, Mapping) else {}, repo_root)
