"""
coordinator_core.ops.group_em_capacity_release -- JSON-RPC "groupem.capacity_release".

Purpose: remove one box and GO id's capacity grant at once (a withdraw before START, or an END
whose pids are gone) and return the box's remaining reservations in the same reply.

Negative-spec:
    - Never raises: an invalid param is `{"error": ...}`; a refusal is a reply with `ok` False.
    - The caller is the session the engine attributes the call to; a session param is refused, never trusted.
    - Registration in `op_scopes.py`, `authz/classification.py` and the spawn audit is owned outside this module.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.ipc import register_op

_SESSION_KEYS = ("caller_sid", "session_id", "sid", "session", "requester_sid", "owner_sid")
_KNOWN = {"box_id", "run", "event", "pids"}


@register_op("groupem.capacity_release")
def _groupem_capacity_release(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.capacity_release" handler: withdraw or end one box and GO id's capacity grant.

    Params:
        box_id (str), run (str) -- required; the GO id and the box, named by its id or a host alias
            (the transport host, an FQDN or this machine's hostname).
        event (str, optional) -- "withdraw" (default, before START; placer or live Group EM only) or "end"
            (every pid gone; the placer, the live Group EM, or the slot-bound START executor, whose START
            line has slot_id == run and names pids).
        pids (list of positive int, optional) -- pids of the ended run.

    Returns:
        {ok, released, box_id, run, event, reason, ledgers, remaining, totals} from
        ``capacity_release.release`` (``remaining`` is the box's unexpired reservations re-read after
        the write; a repeat is ``ok`` True, ``released`` False, ``reason`` ``already_absent``),
        or {"error": str}. Mutates the grant ledger(s) of the target box.
    """
    p = params if isinstance(params, dict) else {}
    for key in _SESSION_KEYS:
        if key in p:
            return {"error": f"{key} is not a parameter: the caller is the attributed session"}
    unknown = sorted(set(p) - _KNOWN)
    if unknown:
        return {"error": f"unknown param(s): {', '.join(unknown)}"}
    box_id, run = p.get("box_id"), p.get("run")
    if not isinstance(box_id, str) or not box_id.strip():
        return {"error": "box_id (non-empty str) is required"}
    if not isinstance(run, str) or not run.strip():
        return {"error": "run (non-empty str) is required"}
    event = p.get("event", "withdraw")
    if event not in ("withdraw", "end"):
        return {"error": "event must be 'withdraw' or 'end'"}
    pids = p.get("pids", [])
    if not isinstance(pids, list) or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in pids):
        return {"error": "pids must be a list of positive ints"}
    try:
        from coordinator_core.group_em import capacity_release
        from coordinator_core.session import core

        return capacity_release.release(
            run, box_id, event=event, pids=pids, caller_sid=core.attributable_session_id(), home=settings_home()
        )
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise
        return {"error": f"{type(exc).__name__}: {exc}"}
