"""Accepted top-level param keys per op, one shard module per group of op families."""

from __future__ import annotations

import importlib
from typing import Optional

_SHARD_FAMILIES = {
    "dispatch": ("dispatch", "workflow"),
    "fleet": (
        "fleet", "groupem", "memo", "peer_notice", "agent_pipe", "agent_leg", "apm",
        "app_session",
    ),
    "planning": (
        "plan", "handoff", "sizing", "roadmap", "baton", "baton_assemble", "session_baton",
        "seam", "requirement_register", "deliverable",
    ),
    "hooks": ("hooks",),
}
_SHARD_BY_FAMILY = {
    family: shard for shard, families in _SHARD_FAMILIES.items() for family in families
}


def declared_param_keys(op: str) -> Optional[frozenset[str]]:
    """Return the keys op *op* declares, or None when it has no entry.

    Imports only the shard that owns the op's family.
    """
    if not isinstance(op, str):
        return None
    family = op.split(".", 1)[0]
    shard = _SHARD_BY_FAMILY.get(family) or ("core_a" if family[:1].lower() <= "m" else "core_b")
    return importlib.import_module(f"{__name__}.{shard}").PARAMS.get(op)
