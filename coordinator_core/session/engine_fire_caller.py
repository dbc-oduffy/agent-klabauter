"""Shared predicate: is the caller of an engine-run fire a subagent or an engine child. Reads env and payload only."""
from __future__ import annotations

from coordinator_core.session.agent_role import ROLE_ENV, WORKER_MARKER_ENV, explicit_worker_marker

FIRE_OPS = frozenset({"engine_ask.submit", "dispatch.emit", "workflow.fire"})
PARENT_SESSION_ENV = "COORDINATOR_PARENT_SESSION_ID"


def engine_fire_refusal(op, env, payload=None) -> str | None:
    """Return an `engine-fire-refused:` message naming the marker found when `op` is a new-run fire
    (`FIRE_OPS`) issued by a subagent or engine child, else None. No I/O, no spawn."""
    if op not in FIRE_OPS:
        return None
    env = env or {}
    marker = None
    if explicit_worker_marker(env):
        if str(env.get(WORKER_MARKER_ENV, "")).lower() in ("1", "true", "yes"):
            marker = f"{WORKER_MARKER_ENV}={env.get(WORKER_MARKER_ENV)}"
        else:
            marker = f"{ROLE_ENV}={env.get(ROLE_ENV)}"
    elif env.get(PARENT_SESSION_ENV):
        marker = f"{PARENT_SESSION_ENV} set"
    elif isinstance(payload, dict) and payload.get("agent_id"):
        marker = "payload agent_id set"
    if marker is None:
        return None
    return (f"engine-fire-refused: {op} fires an engine run and is refused from a subagent or engine child "
            f"({marker}); the main EM session fires engine runs itself.")
