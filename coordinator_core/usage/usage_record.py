"""Emptiness contract for a run's ``usage.json``: names each piece a populated record lacks."""

from __future__ import annotations

from coordinator_core.usage.price_table import TOKEN_FIELDS


def _has_token(container: dict, field: str) -> bool:
    value = container.get(field)
    return isinstance(value, int) and not isinstance(value, bool)


def defects(body: dict) -> list[str]:
    """Return one string per missing piece of ``body``; an empty list means the record is populated.

    Pieces: no agents; an agent without ``model``; an agent missing any of ``TOKEN_FIELDS``;
    no ``run_total``; a ``run_total`` missing any of ``TOKEN_FIELDS``. A non-dict body is wholly bare.
    """
    if not isinstance(body, dict):
        return ["no agents", "no run_total"]
    found: list[str] = []
    agents = body.get("agents")
    if not isinstance(agents, list) or not agents:
        found.append("no agents")
    else:
        for index, agent in enumerate(agents):
            if not isinstance(agent, dict):
                found.append(f"agent[{index}] is not an object")
                continue
            ident = agent.get("agent_id") or index
            if not agent.get("model"):
                found.append(f"agent {ident} has no model")
            for field in TOKEN_FIELDS:
                if not _has_token(agent, field):
                    found.append(f"agent {ident} missing {field}")
    total = body.get("run_total")
    if not isinstance(total, dict) or not total:
        found.append("no run_total")
    else:
        for field in TOKEN_FIELDS:
            if not _has_token(total, field):
                found.append(f"run_total missing {field}")
    return found
