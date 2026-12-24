"""relayed_grant_peer: first-contact key pin anchored in verified membership, and signed revoke receipt."""

from __future__ import annotations

import base64
import json

import pytest

from coordinator_core.group_em import box_key, box_registry, member_box, relayed_grant_peer, suite_grant
from pathlib import Path

ISSUER = "box-issuer"


class _Mem:
    class MembershipError(Exception):
        pass

    def __init__(self, members=None, error=None) -> None:
        self.members, self.error = members or [], error

    def verified_members(self, home, run=None):
        if self.error:
            raise self.MembershipError(self.error)
        return list(self.members)


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    far, near = tmp_path / "far", tmp_path / "near"
    far_id = box_registry.ensure_identity(far)
    key_b64 = base64.b64encode(box_key.ensure_key(near)).decode()
    mem = _Mem([{"box": ISSUER, "host": "h", "user": "u"}])
    monkeypatch.setattr(member_box, "_membership", lambda: mem)
    return {"far": far, "far_id": far_id, "near": near, "key": key_b64, "mem": mem}


def test_pins_a_member_peer_with_no_pin(homes) -> None:
    out = relayed_grant_peer.receive_key_pin(ISSUER, homes["key"], ISSUER, homes["far"])
    assert out == {"ok": True, "reason": "pinned"}
    assert box_key.pinned_fingerprint(ISSUER, homes["far"]) == box_key.own_fingerprint(homes["near"])


def test_fold_equal_claim_and_peer_pin_the_key_under_the_verified_member_name(homes) -> None:
    out = relayed_grant_peer.receive_key_pin(ISSUER.upper(), homes["key"], ISSUER, homes["far"])
    assert out == {"ok": True, "reason": "pinned"}
    assert box_key.pinned_fingerprint(ISSUER, homes["far"]) == box_key.own_fingerprint(homes["near"])


@pytest.mark.parametrize(
    ("box_id", "peer", "reason"),
    [(ISSUER, None, "no_peer"), (ISSUER, "", "no_peer"), (ISSUER, "box-other", "issuer_not_peer"), ("../x", "../x", "bad_box")],
)
def test_refuses_unanchored_claims_and_writes_no_pin(homes, box_id, peer, reason) -> None:
    out = relayed_grant_peer.receive_key_pin(box_id, homes["key"], peer, homes["far"])
    assert (out["ok"], out["reason"]) == (False, reason)
    assert box_key.pinned_fingerprint(ISSUER, homes["far"]) is None


def test_refuses_a_box_absent_from_verified_membership_and_unverifiable_membership(homes) -> None:
    homes["mem"].members = [{"box": "box-else", "host": "h", "user": "u"}]
    assert relayed_grant_peer.receive_key_pin(ISSUER, homes["key"], ISSUER, homes["far"])["reason"] == "not_member"
    homes["mem"].members = []
    assert relayed_grant_peer.receive_key_pin(ISSUER, homes["key"], ISSUER, homes["far"])["reason"] == (
        "membership_unverified:no_snapshot"
    )
    homes["mem"].error = "bad signature"
    assert relayed_grant_peer.receive_key_pin(ISSUER, homes["key"], ISSUER, homes["far"])["reason"].startswith(
        "membership_unverified:"
    )
    assert box_key.pinned_fingerprint(ISSUER, homes["far"]) is None


def test_refuses_a_bad_key_and_never_overwrites_an_existing_pin(homes) -> None:
    assert relayed_grant_peer.receive_key_pin(ISSUER, "!!", ISSUER, homes["far"])["reason"] == "bad_key"
    box_key.pin_peer_key(ISSUER, base64.b64encode(b"o" * 32).decode(), homes["far"])
    before = box_key.pinned_fingerprint(ISSUER, homes["far"])
    out = relayed_grant_peer.receive_key_pin(ISSUER, homes["key"], ISSUER, homes["far"])
    assert (out["ok"], out["reason"]) == (False, "pin_exists")
    assert box_key.pinned_fingerprint(ISSUER, homes["far"]) == before


OPAQUE = "box-931c698e"


def test_opaque_issuer_id_of_the_pinned_member_pins_under_the_member_name(homes) -> None:
    homes["mem"].members = [{"box": "machine-a", "box_id": OPAQUE, "host": "h", "user": "u"}]
    out = relayed_grant_peer.receive_key_pin(OPAQUE, homes["key"], "machine-a", homes["far"])
    assert out == {"ok": True, "reason": "pinned"}
    assert box_key.pinned_fingerprint("machine-a", homes["far"]) == box_key.own_fingerprint(homes["near"])


@pytest.mark.parametrize("peer", ["gipsy", "box-evil"])
def test_opaque_issuer_id_of_another_member_is_not_the_peer(homes, peer) -> None:
    homes["mem"].members = [
        {"box": "machine-a", "box_id": OPAQUE, "host": "h", "user": "u"},
        {"box": "gipsy", "box_id": "box-11111111", "host": "h", "user": "u"},
    ]
    out = relayed_grant_peer.receive_key_pin(OPAQUE, homes["key"], peer, homes["far"])
    assert (out["ok"], out["reason"]) == (False, "issuer_not_peer")
    assert box_key.pinned_fingerprint("machine-a", homes["far"]) is None


def test_unlisted_opaque_issuer_id_is_refused(homes) -> None:
    homes["mem"].members = [{"box": "machine-a", "host": "h", "user": "u"}]
    out = relayed_grant_peer.receive_key_pin(OPAQUE, homes["key"], "machine-a", homes["far"])
    assert (out["ok"], out["reason"]) == (False, "issuer_not_peer")


def test_revoke_with_opaque_issuer_id_verifies_under_the_member_name_pin(homes) -> None:
    homes["mem"].members = [{"box": "machine-a", "box_id": OPAQUE, "host": "h", "user": "u"}]
    path = _stored(homes, issuer_box_id=OPAQUE)
    box_key.pin_peer_key("machine-a", homes["key"], homes["far"])
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes, issuer_box_id=OPAQUE), homes["far"])
    assert out == {"ok": True, "reason": "revoked"}
    assert not path.exists()


def test_revoke_with_opaque_issuer_id_verifies_under_a_pin_held_only_by_the_opaque_id(homes) -> None:
    homes["mem"].members = [{"box": "machine-a", "box_id": OPAQUE, "host": "h", "user": "u"}]
    path = _stored(homes, issuer_box_id=OPAQUE)
    box_key.pin_peer_key(OPAQUE, homes["key"], homes["far"])
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes, issuer_box_id=OPAQUE), homes["far"])
    assert out == {"ok": True, "reason": "revoked"}
    assert not path.exists()


def test_revoke_with_unlisted_opaque_issuer_id_is_refused(homes) -> None:
    path = _stored(homes, issuer_box_id=OPAQUE)
    box_key.pin_peer_key("machine-a", homes["key"], homes["far"])
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes, issuer_box_id=OPAQUE), homes["far"])
    assert out["reason"].startswith("bad_signature:")
    assert path.exists()


def _stored(homes, **over) -> Path:
    env = {
        "kind": suite_grant.KIND,
        "issuer_box_id": ISSUER,
        "issuer_session_id": "iss",
        "grantee_session_id": "sess1",
        "grantee_box_id": homes["far_id"],
        "issued_at": "2026-11-13T10:00:00Z",
        "expires_at": "2026-11-13T11:00:00Z",
        **over,
    }
    path = suite_grant._relayed_path("sess1", None, homes["far"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"envelope": env, "scope_root": "/r"}), encoding="utf-8")
    return path


def _revoke(homes, **over):
    return box_key.sign(
        {
            "kind": suite_grant.REVOKE_KIND,
            "issuer_box_id": ISSUER,
            "issuer_session_id": "iss",
            "grantee_session_id": "sess1",
            "grantee_box_id": homes["far_id"],
            "revoked_at": "2026-11-13T10:30:00Z",
            **over,
        },
        homes["near"],
    )


def _name_far(homes, box_id: str) -> None:
    """Both identity files: the second copy decides."""
    for path in (box_registry._identity_path, box_registry._identity_copy_path):
        box_registry._write(path(homes["far"]), {"schema_version": 1, "box_id": box_id, "minted_at": 0})


def _pin_issuer(homes) -> None:
    box_key.pin_peer_key(ISSUER, homes["key"], homes["far"])


def test_revoke_removes_the_grant_and_leaves_a_tombstone(homes) -> None:
    path = _stored(homes)
    _pin_issuer(homes)
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes), homes["far"])
    assert out == {"ok": True, "reason": "revoked"}
    assert not path.exists()
    tomb = json.loads(path.with_name("sess1.revoked.json").read_text(encoding="utf-8"))
    assert tomb["revoke"]["grantee_session_id"] == "sess1" and tomb["grant"]["issuer_session_id"] == "iss"


@pytest.mark.parametrize("spelling", ["Machine-b", "machine-b", "Machine-b.local", "machine-b-lan", "MACHINE-B-LAN.local"])
def test_revoke_accepts_every_spelling_of_this_box(homes, spelling) -> None:
    _name_far(homes, "Machine-b")
    path = _stored(homes, grantee_box_id=spelling)
    _pin_issuer(homes)
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes, grantee_box_id=spelling), homes["far"])
    assert out == {"ok": True, "reason": "revoked"}
    assert not path.exists()


@pytest.mark.parametrize("other", ["mac-mini", "Machineb2", "machine-b-lan2"])
def test_revoke_naming_a_different_box_is_refused(homes, other) -> None:
    _name_far(homes, "Machine-b")
    path = _stored(homes)
    _pin_issuer(homes)
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes, grantee_box_id=other), homes["far"])
    assert (out["ok"], out["reason"]) == (False, "wrong_grantee_box:Machine-b")
    assert path.exists()


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"issuer_session_id": "someone-else"}, "issuer_mismatch"),
        ({"revoked_at": "2026-11-13T09:00:00Z"}, "stale_revoke"),
        ({"grantee_box_id": "box-not-me"}, "wrong_grantee_box"),
        ({"kind": "other"}, "bad_record"),
    ],
)
def test_revoke_refusals_leave_the_grant_in_place(homes, over, reason) -> None:
    path = _stored(homes)
    _pin_issuer(homes)
    out = relayed_grant_peer.receive_relayed_revoke(_revoke(homes, **over), homes["far"])
    if reason == "wrong_grantee_box":
        reason = f"{reason}:{homes['far_id']}"
    assert (out["ok"], out["reason"]) == (False, reason)
    assert path.exists() and not path.with_name("sess1.revoked.json").exists()


def test_revoke_refuses_unsigned_forged_unpinned_and_absent_grant(homes) -> None:
    path = _stored(homes)
    unsigned = {k: v for k, v in _revoke(homes).items() if k != "sig"}
    assert relayed_grant_peer.receive_relayed_revoke(_revoke(homes), homes["far"])["reason"].startswith(
        "bad_signature:no_pin"
    )
    _pin_issuer(homes)
    assert relayed_grant_peer.receive_relayed_revoke(unsigned, homes["far"])["reason"].startswith(
        "bad_signature:unsigned"
    )
    forged = {**_revoke(homes), "revoked_at": "2026-11-13T10:31:00Z"}
    refused = relayed_grant_peer.receive_relayed_revoke(forged, homes["far"])
    assert refused["ok"] is False and refused["reason"].startswith("bad_signature:")
    assert relayed_grant_peer.receive_relayed_revoke("junk", homes["far"])["reason"] == "bad_envelope"
    assert path.exists()
    path.unlink()
    assert relayed_grant_peer.receive_relayed_revoke(_revoke(homes), homes["far"])["reason"] == "no_grant"
