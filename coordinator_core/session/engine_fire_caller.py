"""Shared predicate: is the caller of an engine-run fire a subagent or an engine child. Reads env and payload only."""
from __future__ import annotations

from coordinator_core.session.agent_role import ROLE_ENV, WORKER_MARKER_ENV, explicit_worker_marker

FIRE_OPS = frozenset({"engine_ask.submit", "dispatch.emit", "workflow.fire"})
PARENT_SESSION_ENV = "COORDINATOR_PARENT_SESSION_ID"
WORKFLOW_AGENT_ROLE = "workflow-agent"


def _worker_flag(env) -> bool:
    return str((env or {}).get(WORKER_MARKER_ENV, "")).lower() in ("1", "true", "yes")


def workflow_agent_emit_exempt(op, env, payload=None) -> bool:
    """True when `op` is `dispatch.emit` from a plain workflow-agent role with no worker flag. A payload `agent_id`
    (a Codex workflow agent's emit carries one) does not change this. `engine_fire_refusal` lets such a call through;
    the caller binds it to the agent's own run by the own-run chain proof. `payload` is accepted for call-site
    compatibility and is not read."""
    env = env or {}
    return op == "dispatch.emit" and env.get(ROLE_ENV) == WORKFLOW_AGENT_ROLE and not _worker_flag(env)


def engine_fire_refused_message(op, marker) -> str:
    """The one `engine-fire-refused:` wording for `op` refused on `marker` (a `NAME=value` string)."""
    return (f"engine-fire-refused: {op} fires an engine run and is refused from a subagent or engine child "
            f"({marker}); the main EM session fires engine runs itself.")


def explicit_worker_marker_text(env) -> str | None:
    """The `NAME=value` marker text when `explicit_worker_marker(env)` holds, else None."""
    env = env or {}
    if not explicit_worker_marker(env):
        return None
    if _worker_flag(env):
        return f"{WORKER_MARKER_ENV}={env.get(WORKER_MARKER_ENV)}"
    return f"{ROLE_ENV}={env.get(ROLE_ENV)}"


def engine_fire_refusal(op, env, payload=None) -> str | None:
    """Return an `engine-fire-refused:` message naming the marker found when `op` is a new-run fire
    (`FIRE_OPS`) issued by a subagent or engine child, else None. No I/O, no spawn."""
    if op not in FIRE_OPS:
        return None
    env = env or {}
    if workflow_agent_emit_exempt(op, env, payload):
        return None
    marker = None
    if explicit_worker_marker(env):
        marker = explicit_worker_marker_text(env)
    elif env.get(PARENT_SESSION_ENV):
        marker = f"{PARENT_SESSION_ENV} set"
    elif isinstance(payload, dict) and payload.get("agent_id"):
        marker = "payload agent_id set"
    if marker is None:
        return None
    return engine_fire_refused_message(op, marker)
