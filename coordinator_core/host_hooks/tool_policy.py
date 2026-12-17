"""Native Codex tool policy routing, reusing shared engine guard bodies.

No Claude permission/model rewrites are applied to native tool arguments.
Unknown local tools remain neutral, rather than pretending a shell policy covers
their semantics. Hosted/specialized tools absent from PreToolUse are out of scope.
"""
from __future__ import annotations

import json
from typing import Any

from coordinator_core.host_hooks.codex_tools import patch_events


#: invariant: vibe's native child spawn is `agents.spawn` (mistral-vibe 3.1.5, `task` retired); muse's name is unverified, so the host family keys the steer.
_NATIVE_SPAWN_TOOLS = frozenset({
    "spawn_agent", "spawn_subagent", "Agent", "agents.spawn", "invoke_subagent", "Task", "Subagent",
})
_STEERED_HOSTS = frozenset({"claude", "codex", "agy", "grok", "mistral", "muse"})
_BRIEF_KEYS = ("message", "prompt", "Prompt", "task", "brief")


def _engine_steer(payload: dict[str, Any], args: Any) -> list[str]:
    """Advisory lines steering an EM's native spawn to the engine and a worker-tier model; none for a worker payload or a PM-directed spawn."""
    host = payload.get("host")
    if host not in _STEERED_HOSTS:
        return []
    from coordinator_core.hooks import nudge_em_agent_dispatch
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    if is_non_em_worker_payload(payload):
        return []
    door = nudge_em_agent_dispatch.evaluate(payload)
    hso = door.get("hookSpecificOutput") if isinstance(door, dict) else None
    text = hso.get("additionalContext") if isinstance(hso, dict) else None
    if not isinstance(text, str) or not text:
        return []
    from coordinator_core.agent_pipe import model_tiers

    has_model = isinstance(args, dict) and bool(args.get("model"))
    if not has_model:
        try:
            text += f" This spawn sets no model; pass model `{model_tiers.model_for_agent(host, 'coordinator:executor')}` (worker tier) so the child does not inherit the EM's."
        except model_tiers.ModelSlotBlocked:
            pass
    return [text]


def _merge(outputs: list[Any], warnings: list[str]) -> dict[str, Any]:
    contexts = list(warnings)
    for output in outputs:
        if isinstance(output, list):
            nested = _merge(output, [])
            output = nested
        if not isinstance(output, dict):
            continue
        hso = output.get("hookSpecificOutput")
        hso = hso if isinstance(hso, dict) else output
        decision = hso.get("permissionDecision") or hso.get("decision")
        if decision == "deny":
            return {"permissionDecision": "deny", "permissionDecisionReason":
                    hso.get("permissionDecisionReason") or hso.get("reason") or "denied by coordinator guard"}
        # A flat verdict carries no updatedInput: the advisory of a rewrite never reaches a host that cannot apply it.
        rewrites = "updatedInput" in hso or "updatedInput" in output
        for source, key in ((hso, "additionalContext"), (output, "systemMessage")):
            if rewrites and key == "additionalContext":
                continue
            value = source.get(key)
            if isinstance(value, str) and value and value not in contexts:
                contexts.append(value)
    return {"additionalContext": "\n".join(contexts)} if contexts else {}


def evaluate(payload: dict[str, Any], *, policy_file: str | None = None,
             resolution_class: str | None = None) -> dict[str, Any]:
    """Evaluate a caller-owned payload without reading daemon identity/environment."""
    tool = payload.get("tool_name") or ""
    if tool in {"Bash", "PowerShell", "exec_command", "shell"}:
        from coordinator_core.bash_guards.dispatch import evaluate_payload_json
        return _merge([evaluate_payload_json(json.dumps(payload), policy_file=policy_file,
                                            resolution_class=resolution_class)], [])
    if tool == "apply_patch":
        from coordinator_core.write_guards.engine import evaluate as write_evaluate
        events, warnings = patch_events(payload)
        return _merge([write_evaluate(event, cwd=payload.get("cwd"), aggregate=True)
                       for event in events], warnings)
    if tool in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
        from coordinator_core.write_guards.engine import evaluate as write_evaluate
        return _merge([write_evaluate(payload, cwd=payload.get("cwd"), aggregate=True)], [])
    if tool in _NATIVE_SPAWN_TOOLS:
        from coordinator_core.hooks.guard_brief_prescribed_method import evaluate_method_lint
        args = payload.get("tool_input") or {}
        # Native message is a brief; native agent_type is a Codex profile, not
        # a Claude roster/model/mode. Only the portable brief rule is reused.
        message = next((args[k] for k in _BRIEF_KEYS if isinstance(args, dict) and isinstance(args.get(k), str)), None)
        event = dict(payload, tool_name="Agent", tool_input={"prompt": message or ""})
        return _merge([evaluate_method_lint(event)], _engine_steer(payload, args))
    if isinstance(tool, str) and tool.startswith("mcp__"):
        from coordinator_core.bash_guards import block_perforce_submit
        record = block_perforce_submit.check_mcp(payload)
        if record:
            from coordinator_core.host_hooks.backstop import _reason
            return {"permissionDecision": "deny", "permissionDecisionReason":
                    _reason(record, "block-perforce-submit")}
        from coordinator_core.hooks.guard_editor_python_direct import evaluate as editor_evaluate
        return _merge([editor_evaluate(payload, env=payload.get("env"))], [])
    return {}
