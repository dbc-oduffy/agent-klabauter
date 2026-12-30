"""Mint or carry the scoped ceremony grant a measured test leg needs at worker admission."""

from __future__ import annotations

from typing import List, Optional, Sequence

from coordinator_core.session.grant import (
    read_tier_u_grant,
    revoke_tier_u_grant,
    write_tier_u_grant,
)
from coordinator_core.session.grant_scope import revoke_tier_u_grant_scope, write_tier_u_grant_scope
from coordinator_core.session.suite_authority import BASIS_CLOUD, BASIS_GRANT, suite_authority

GENERATES: List[str] = []

CEREMONY = "measured-test-leg"


def release_measured_test_grant(
    *, session_id: Optional[str] = None, cwd: Optional[str] = None
) -> bool:
    """Hand back a grant this module minted; a PM or other ceremony grant stays. Never raises."""
    try:
        record = read_tier_u_grant(cwd, session_id=session_id)
        if not isinstance(record, dict) or record.get("granted_by") != "ceremony" or record.get("ceremony") != CEREMONY:
            return False
        revoked = bool(revoke_tier_u_grant(cwd, session_id=session_id, only_ceremony=CEREMONY))
        if revoked:
            revoke_tier_u_grant_scope(cwd, session_id=session_id)
        return revoked
    except Exception:  # noqa: BLE001 - contract: never raises
        return False


def carry_measured_test_grant(
    scope: Sequence[str],
    note: str,
    *,
    session_id: Optional[str] = None,
    cwd: Optional[str] = None,
) -> dict:
    """Return ``{"granted": True, "carried": bool}`` or ``{"granted": False, "reason": str}``.

    A live grant is carried untouched (never narrowed, nothing written).
    Otherwise a ceremony grant is minted and narrowed to ``scope``; if the
    narrowing fails the minted grant is handed back so no unbounded grant
    survives. Never raises.
    """
    try:
        basis = suite_authority(cwd, session_id=session_id).basis
        if basis in (BASIS_GRANT, BASIS_CLOUD):
            return {"granted": True, "carried": True}

        if not write_tier_u_grant(
            "ceremony", note, ceremony=CEREMONY, session_id=session_id, cwd=cwd
        ):
            return {"granted": False, "reason": "grant-write-failed"}

        if not write_tier_u_grant_scope(scope, note, session_id=session_id, cwd=cwd):
            revoke_tier_u_grant(cwd, session_id=session_id, only_ceremony=CEREMONY)
            return {"granted": False, "reason": "scope-write-failed"}
        return {"granted": True, "carried": False}
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        try:
            revoke_tier_u_grant(cwd, session_id=session_id, only_ceremony=CEREMONY)
        except Exception:  # noqa: BLE001
            pass
        return {"granted": False, "reason": "%s: %s" % (type(exc).__name__, exc)}
