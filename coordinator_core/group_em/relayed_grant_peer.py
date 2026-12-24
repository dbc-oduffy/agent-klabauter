"""Far-box receivers for the cross-box grant legs that need a peer anchor: key pin and revoke.

``receive_key_pin`` pins an issuer box's key on this box, trusting signed Unimatrix membership as the
anchor: only when the claimed box is the relay's pinned ``--peer``, is listed in this box's verified
membership, and has no pin yet. ``receive_relayed_revoke`` verifies a signed ``suite-grant-revoke``
under the pinned issuer key, removes the relayed grant and leaves a tombstone. Both return
``{"ok": True, "reason"}`` or ``{"ok": False, "reason"}`` and never raise.

NEGATIVE SPEC:
  - An existing pin is never overwritten: a rotated key is ``pin_exists``, an operator act.
  - A revoke older than the stored grant's ``issued_at`` is ``stale_revoke``: a replayed revoke cannot
    withdraw a re-issued grant.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import box_key, box_registry, member_box, suite_grant

TOMBSTONE_SUFFIX = ".revoked.json"


def _refuse(reason: str) -> dict:
    return {"ok": False, "reason": reason}


def _member_box(box_id: object, home: Path) -> tuple[Optional[str], Optional[str]]:
    """``(member box name, None)`` when ``box_id`` fold-equals a verified member, else ``(None, refusal reason)``."""
    mem = member_box._membership()
    try:
        members = mem.verified_members(home)
    except mem.MembershipError as exc:
        return None, f"membership_unverified:{str(exc)[:120]}"
    if not members:
        return None, "membership_unverified:no_snapshot"
    found = member_box.member_name_for_issuer(members, box_id)
    return (found, None) if found else (None, "not_member")


def receive_key_pin(box_id: object, key_b64: object, peer: object, home: Optional[Path] = None) -> dict:
    """Pin ``box_id``'s key on this box, or refuse with a named reason.

    Box names compare under ``box_registry.fold_box_id``; the key is pinned under the verified member's
    box name. Refusals: ``no_peer`` (no forced-command peer), ``issuer_not_peer`` (claimed box is not the peer),
    ``bad_box``, ``bad_key``, ``not_member`` / ``membership_unverified:<why>``, ``pin_exists``.
    """
    try:
        if not isinstance(peer, str) or not peer:
            return _refuse("no_peer")
        home_path = Path(home) if home is not None else box_registry.settings_home()
        named_peer = box_registry.same_box(box_id, peer)
        if not box_registry._valid_id(box_id):
            return _refuse("bad_box" if named_peer else "issuer_not_peer")
        if not isinstance(key_b64, str) or box_key._decode_key(key_b64) is None:
            return _refuse("bad_key" if named_peer else "issuer_not_peer")
        member, why = _member_box(box_id, home_path)
        if member is None:
            return _refuse(why or "not_member") if named_peer else _refuse("issuer_not_peer")
        if not box_registry.same_box(member, peer):
            return _refuse("issuer_not_peer")
        if not box_registry._valid_id(member):
            return _refuse("bad_box")
        if box_key.pinned_fingerprint(member, home_path) is not None:
            return _refuse("pin_exists")
        box_key.pin_peer_key(member, key_b64, home_path)
        return {"ok": True, "reason": "pinned"}
    except Exception as exc:  # noqa: BLE001 -- the receive contract is never-raise
        return _refuse(f"keypin_failed:{type(exc).__name__}")


def _revoke_checks(envelope: dict, home: Path, member: Optional[str]) -> Optional[str]:
    issuer_box = envelope.get("issuer_box_id")
    if not box_registry._valid_id(issuer_box):
        return "bad_issuer_box"
    why = box_key.diagnose(envelope, member or member_box.issuer_pin_name(issuer_box, home), home)
    if why is not None:
        return suite_grant._bad_signature_reason(why)
    if (
        envelope.get("kind") != suite_grant.REVOKE_KIND
        or not suite_grant._safe_sid(envelope.get("grantee_session_id"))
        or not suite_grant._safe_sid(envelope.get("issuer_session_id"))
    ):
        return "bad_record"
    if not suite_grant.names_this_box(envelope.get("grantee_box_id"), home):
        return suite_grant.wrong_box_reason(home)
    return None


def _same_issuer(body: dict, stored: dict, envelope: dict, member: Optional[str], home: Path) -> bool:
    """True when the stored grant came from the box revoking it: the same proven member, or without one the same
    ``issuer_box_id``. A grant stored before ``issuer_member`` existed resolves its id through the signed membership."""
    if member is None:
        return stored.get("issuer_box_id") == envelope["issuer_box_id"]
    held = body.get("issuer_member") or member_box.member_for_issuer(stored.get("issuer_box_id"), home)
    return box_registry.same_box(held, member)


def receive_relayed_revoke(envelope: object, home: Optional[Path] = None, peer: Optional[str] = None) -> dict:
    """Withdraw the relayed grant a signed ``suite-grant-revoke`` names; ``{"ok": True, "reason": "revoked"}``.

    ``peer`` is the member the relay proved, as in ``suite_grant.receive_relayed_grant``. The tag must verify
    under that member's pinned key (without ``peer``: the issuer box's) and the stored grant must be that issuer's
    (``issuer_mismatch``); none stored is ``no_grant``. The grant file is replaced by
    ``relayed/<sid>.revoked.json``.
    """
    try:
        if not isinstance(envelope, dict):
            return _refuse("bad_envelope")
        home_path = Path(home) if home is not None else box_registry.settings_home()
        member = None
        if peer is not None:
            member, unproven = member_box.peer_member(peer, home_path)
            if member is None:
                return _refuse(unproven or "not_member")
        bad = _revoke_checks(envelope, home_path, member)
        if bad is not None:
            return _refuse(bad)
        sid = envelope["grantee_session_id"]
        grant_path = suite_grant._relayed_path(sid, None, home_path)
        try:
            body = json.loads(grant_path.read_text(encoding="utf-8"))
            stored = body.get("envelope")
        except (OSError, ValueError, AttributeError):
            return _refuse("no_grant")
        if not isinstance(stored, dict):
            return _refuse("no_grant")
        if (
            not _same_issuer(body, stored, envelope, member, home_path)
            or stored.get("issuer_session_id") != envelope["issuer_session_id"]
        ):
            return _refuse("issuer_mismatch")
        revoked = suite_grant._parse_iso(envelope.get("revoked_at"))
        issued = suite_grant._parse_iso(stored.get("issued_at"))
        if revoked is None or issued is None:
            return _refuse("bad_record")
        if revoked + suite_grant.CLOCK_SKEW_S < issued:
            return _refuse("stale_revoke")
        tombstone = grant_path.with_name(f"{sid}{TOMBSTONE_SUFFIX}")
        record = {"revoke": envelope, "grant": stored, "recorded_at": suite_grant._iso(time.time())}
        atomic_write_bytes(tombstone, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
        grant_path.unlink(missing_ok=True)
        return {"ok": True, "reason": "revoked"}
    except Exception as exc:  # noqa: BLE001 -- the receive contract is never-raise
        return _refuse(f"revoke_failed:{type(exc).__name__}")
