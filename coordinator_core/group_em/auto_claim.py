"""
coordinator_core.group_em.auto_claim -- session-start seat claim for a session named for the
Group EM seat (`grok-group-em`, `group-em-<token>`).

A harness without Claude's `/group-em` prompt hook (Grok) calls `claim_if_seat_name` once at
session start with its roster peer name. The claim is a home-start claim whose evidence
`human_entry` verifies from the harness's own session record; this module never raises and never
claims for a non-seat name or a teammate name.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.group_em import human_entry, nomination

GENERATES = []


def is_seat_name(peer_name: object) -> bool:
    """True when `peer_name` is a Group EM seat name and not a teammate's registry name."""
    if not isinstance(peer_name, str) or not peer_name:
        return False
    if peer_name.lower() in nomination._TEAMMATE_NAMES:
        return False
    return bool(nomination._GEM_SESSION_NAME.match(peer_name))


def claim_if_seat_name(
    peer_name: Optional[str],
    session_id: str,
    repo_root: str,
    *,
    directory: Optional[Path] = None,
) -> dict:
    """Claim the Group EM seat for `session_id` with `peer_name` when the name is a seat name.

    Returns `{claimed: bool, reason: str}`; `reason` is `claimed`, `already-held`, `not-seat-name`,
    `bad-session-id`, `pending` (an incumbent stands and the start entry has not landed yet) or
    `refused: <detail>`. Never raises: a refused or failed claim is a reason, not an error."""
    if not is_seat_name(peer_name):
        return {"claimed": False, "reason": "not-seat-name"}
    if not human_entry.valid_session_id(session_id):
        return {"claimed": False, "reason": "bad-session-id"}
    try:
        result = nomination.claim(
            repo_root,
            session_id,
            peer_name=peer_name,
            nominated_by="session-start",
            entry_kind=human_entry.HOME_START,
            directory=directory,
        )
    except Exception as exc:  # noqa: BLE001 - a session-start hook must never fail the session
        return {"claimed": False, "reason": f"refused: {type(exc).__name__}: {exc}"}
    if result.get("claimed"):
        return {"claimed": True, "reason": "already-held" if result.get("already_held") else "claimed"}
    return {"claimed": False, "reason": result.get("entry_status") or "not-claimed"}
