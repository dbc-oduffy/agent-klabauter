"""
coordinator_core.ops.session_peer_roster — JSON-RPC "session.peer_roster".

Purpose: expose `coordinator_core.session.peer_roster.build_roster` through
the op registry, mirroring `coordinator_core.ops.session_resolve_address`'s
own registration convention exactly — EMs and dispatched agents alike reach
the live peer-roster read the same way they reach the resolver.

Self-registration: importing this module calls
register_op("session.peer_roster", _session_peer_roster) as a side-effect.
Registered in `coordinator_core/ops/__init__.py`'s `_EAGER_OP_MODULES`,
`coordinator_core/ops/_registry_map.py`'s `OP_MODULE_MAP`, and
`coordinator_core/op_scopes.py` (scope "none", same resolution story as
`session.resolve_address` — the harness peer registry is machine-global, not
per-worktree, and is never keyed off `repo_root`).

Spec backlink: `state/handoffs/2026-08-13-live-peer-roster.md` §§ 1-2, 4.

Negative-spec:
    - Never falls back to a guessed/unfiltered roster on any failure path --
      `peer_roster.build_roster` already degrades to an empty list on any
      internal failure per its own docstring; this veneer does not add a
      second try/except around it.
    - `repo_root` param, when present, is used VERBATIM as the filter root
      -- no path resolution, no git-root walk, no existence check. A
      missing/non-string `repo_root` param lists this box box-wide.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.session import peer_roster

_ACCEPTED_PARAMS = ("repo_root",)
_SCHEMA = {
    "type": "object",
    "properties": {"repo_root": {"type": "string"}},
    "additionalProperties": False,
}
SCOPE = "this box, local sessions only"
_JOINED_FIELDS = (
    ("repo", None),
    ("provider", "claude"),
    ("box", None),
    ("unimatrix_address", None),
    ("ready", False),
)


def _row_to_dict(row: "peer_roster.PeerRow") -> Dict[str, Any]:
    return {
        "session_id": row.session_id,
        "address": row.address,
        "name": row.name,
        "ref": row.ref,
        "cwd": row.cwd,
        "status": row.status,
        "running_seconds": row.running_seconds,
        "is_self": row.is_self,
        "self_determination": row.self_determination,
        "messaging_available": row.messaging_available,
        "kind": row.kind,
        "pid": row.pid,
        "send_via": row.send_via,
        **{name: getattr(row, name, default) for name, default in _JOINED_FIELDS},
    }


@register_op("session.peer_roster", params_schema=_SCHEMA)
def _session_peer_roster(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "session.peer_roster" handler.

    Params:
        repo_root (str, optional) -- filter the roster to sessions whose
            `cwd` is this path or a subdirectory of it. Omitted: this box,
            every vendor, no cwd filter -- pass a sibling repo's absolute path
            for the "who is in repo X" view (e.g. the cross-repo memo case).

    Any other param (e.g. `box`) is refused with a CallerFacingValidationError
    naming it; this op never lists another box's sessions.

    Returns:
        {"scope": "this box, local sessions only",
         "rows": [{"session_id", "address", "name", "ref", "cwd", "status",
                    "running_seconds", "is_self", "self_determination",
                    "messaging_available", "kind", "pid", "send_via", "repo",
                    "provider", "box", "unimatrix_address", "ready"}, ...]}

    `unimatrix_address` is the exact `unimatrix-send.py --to` name for the
    session (joined on native session id, box-suffixed when foreign; null
    when none is registered or the name is shared by two live local
    sessions), `ready` is whether its endpoint exists now, `box` the
    Unimatrix box id, `provider` the session's vendor, and `repo` the git
    root of its registry cwd (null with no registry record).

    Discovery roster: local sessions of every vendor, each with the address
    to send to and `send_via` naming the send command (`SendMessage` for a
    Claude row, `unimatrix-send` for a router-addressed one). `messaging_available`
    is per row and equals `address is not None`; a null address means the
    session cannot be messaged from here.

    Scope "none" (op_scopes.py): this op's own `repo_root` engine kwarg is
    never resolved/injected for a "none"-scoped op -- the `repo_root` WIRE
    PARAM above (read from `params`, not this function's kwarg) is the only
    way a caller narrows the filter target. The unused kwarg itself mirrors
    `session_resolve_address.py`'s `_session_resolve_address` signature
    exactly (same dead `repo_root: Optional[Path] = None` param) -- kept for
    registration-shape consistency across the two ops, not vestigial
    copy-paste (Review: code-reviewer -- P3, confirmed against the sibling).
    """
    unknown = sorted(set(params) - set(_ACCEPTED_PARAMS)) if isinstance(params, dict) else []
    if unknown:
        raise CallerFacingValidationError(
            f"session.peer_roster: unsupported param(s) {unknown}; accepted: {list(_ACCEPTED_PARAMS)}. "
            f"This op lists {SCOPE}; it cannot select another box."
        )
    override = params.get("repo_root") if isinstance(params, dict) else None
    target_root = override if isinstance(override, str) and override else None

    rows = peer_roster.build_roster(target_root, discovery=True, roles=False)

    return {"scope": SCOPE, "rows": [_row_to_dict(row) for row in rows]}
