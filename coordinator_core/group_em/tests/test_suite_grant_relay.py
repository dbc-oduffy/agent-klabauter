"""Two-box end-to-end: a Group EM on box A grants a session on box B through ``tier-u-grant-cli``;
box B verifies the relayed envelope against A's pinned key. Each leg runs under its own settings home.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.group_em import (
    box_key,
    box_registry,
    node_transport,
    nomination,
    session_registry,
    suite_grant,
)
from coordinator_core.ops import group_em_box_federation as op
from coordinator_core.session import grant as session_grant
from coordinator_core.session import suite_authority

HOLDER, PEER = "sid-holder", "sid-peer"
CLI = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "tier-u-grant-cli.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("tier_u_grant_cli_under_test", CLI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._import_module = lambda: session_grant
    return mod


@pytest.fixture
def two_boxes(tmp_path, monkeypatch):
    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    repo = tmp_path / "repo"
    repo.mkdir()
    id_a, id_b = box_registry.ensure_identity(home_a), box_registry.ensure_identity(home_b)
    dir_a, dir_b = home_a / "state" / "group-em", home_b / "state" / "group-em"
    box_registry.register(home_b, {"os": "linux"}, directory=dir_a, transport={"kind": "fs"})
    live = {HOLDER, PEER}
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})
    monkeypatch.setattr(
        nomination, "is_live", lambda rec: nomination.LivenessResult(rec.get("session_id") in live, "live")
    )
    monkeypatch.setattr(suite_grant, "session_live", lambda sid, cwd=None: sid in live)
    monkeypatch.setattr(suite_authority, "cloud_box_basis", lambda env=None: None)  # a cloud box needs no grant
    monkeypatch.setattr(
        session_registry,
        "read_rows",
        lambda directory=None: [
            session_registry.RegistryRow(session_id=PEER, name="peer", pid=1, cwd=str(repo), status="")
        ],
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home_a))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", HOLDER)
    dir_a.mkdir(parents=True, exist_ok=True)
    nomination.claim(str(repo), HOLDER, directory=dir_a, prompt_id="p-1")
    return {"home_a": home_a, "home_b": home_b, "ida": id_a, "idb": id_b, "mp": monkeypatch, "repo": repo}


def _as_box(boxes, which, session):
    boxes["mp"].setenv("COORDINATOR_SETTINGS_HOME", str(boxes[f"home_{which}"]))
    boxes["mp"].setenv("COORDINATOR_SESSION_ID", session)


def _pin_a_on_b(boxes):
    _as_box(boxes, "a", HOLDER)
    key_b64 = base64.b64encode(box_key.ensure_key(boxes["home_a"])).decode()
    _as_box(boxes, "b", PEER)
    return op._groupem_box_key_pin({"box_id": boxes["ida"], "key_b64": key_b64})


def _relayed_file(boxes):
    return boxes["home_b"] / "state" / "group-em" / "suite-grants" / "relayed" / f"{PEER}.json"


def test_grant_on_a_for_a_session_on_b_reads_basis_grant_on_b(two_boxes, capsys):
    cli = _load_cli()
    assert _pin_a_on_b(two_boxes) == {"pinned": True, "box_id": two_boxes["ida"]}

    _as_box(two_boxes, "a", HOLDER)
    assert cli.main(["group-em-grant", f"{two_boxes['idb']}:{PEER}", "ruling"]) == 0
    assert _relayed_file(two_boxes).is_file()
    assert not (two_boxes["home_a"] / "state" / "group-em" / "suite-grants" / HOLDER).exists()
    capsys.readouterr()

    _as_box(two_boxes, "b", PEER)
    assert cli.main(["check"]) == 0
    assert "basis: group-em-grant" in capsys.readouterr().out


def test_without_a_pinned_key_the_grant_is_refused_and_b_reads_ungranted(two_boxes, capsys):
    cli = _load_cli()
    _as_box(two_boxes, "a", HOLDER)
    assert cli.main(["group-em-grant", f"{two_boxes['idb']}:{PEER}", "ruling"]) != 0
    assert not _relayed_file(two_boxes).exists()
    capsys.readouterr()

    _as_box(two_boxes, "b", PEER)
    assert cli.main(["check"]) != 0
    assert "basis:" not in capsys.readouterr().out


def _valid_envelope(boxes):
    _as_box(boxes, "a", HOLDER)
    issued = suite_grant.time.time()
    record = {
        "schema_version": suite_grant.SCHEMA_VERSION,
        "kind": suite_grant.KIND,
        "issuer_session_id": HOLDER,
        "issuer_name": "",
        "issuer_box_id": boxes["ida"],
        "grantee_session_id": PEER,
        "grantee_box_id": boxes["idb"],
        "grantee_name": "",
        "issued_at": suite_grant._iso(issued),
        "expires_at": suite_grant._iso(issued + 600),
        "note": "ruling",
        "issuer_key_fp": box_key.own_fingerprint(boxes["home_a"]),
    }
    return box_key.sign(record, boxes["home_a"])


def test_unsigned_and_forged_envelopes_are_rejected_by_the_op_and_write_nothing(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = _valid_envelope(two_boxes)
    _as_box(two_boxes, "b", PEER)

    unsigned = {k: v for k, v in envelope.items() if k != "sig"}
    tampered = {**envelope, "note": "altered after signing"}
    wrong_key = box_key.sign({k: v for k, v in envelope.items() if k != "sig"}, two_boxes["home_b"])

    for bad in (unsigned, tampered, wrong_key):
        reply = suite_grant.receive_relayed_grant(bad)
        assert reply["ok"] is False and reply["reason"].startswith("bad_signature")
        assert not _relayed_file(two_boxes).exists()

    assert suite_grant.receive_relayed_grant(envelope) == {"ok": True, "reason": "received"}
    assert _relayed_file(two_boxes).is_file()


def test_planted_relayed_file_with_a_bad_tag_reads_ungranted_on_b(two_boxes, capsys):
    cli = _load_cli()
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    forged = {**_valid_envelope(two_boxes), "sig": "0" * 64}
    target = _relayed_file(two_boxes)
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"envelope": forged, "scope_root": str(two_boxes["repo"])}), encoding="utf-8")

    _as_box(two_boxes, "b", PEER)
    assert cli.main(["check"]) != 0
    assert "basis:" not in capsys.readouterr().out


def _signed(boxes, **override):
    base = {k: v for k, v in _valid_envelope(boxes).items() if k != "sig"}
    return box_key.sign({**base, **override}, boxes["home_a"])


_NOT_ABSOLUTE = suite_grant.SCOPE_ROOT_NOT_ABSOLUTE
_MSYS = "C:/Program Files/Git/Users/x/repo"  # abs-path-ok: MSYS fixture value


@pytest.mark.parametrize(
    "case",
    ["expired", "bad_ttl", "wrong_grantee_box", "grantee_not_live", "relative_root", "msys_root_on_posix"],
)
def test_receive_refuses_each_guard_reason_and_writes_nothing(two_boxes, case):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    if case in ("relative_root", "msys_root_on_posix"):
        two_boxes["mp"].setattr(suite_grant, "_path_flavour", lambda: suite_grant.PurePosixPath)
    now = suite_grant.time.time()
    iso = suite_grant._iso
    if case == "expired":
        envelope = _signed(two_boxes, issued_at=iso(now - 1200), expires_at=iso(now - 600))
    elif case == "bad_ttl":
        ceiling = suite_grant.TTL_CEILING_MINUTES * 60
        envelope = _signed(two_boxes, issued_at=iso(now), expires_at=iso(now + ceiling + 600))
    elif case == "wrong_grantee_box":
        envelope = _signed(two_boxes, grantee_box_id=two_boxes["ida"])
    elif case == "relative_root":
        envelope = _signed(two_boxes, scope_root="repo/sub")
    elif case == "msys_root_on_posix":
        envelope = _signed(two_boxes, scope_root=_MSYS)
    else:
        envelope = _signed(two_boxes, grantee_session_id="sid-not-live")
    expected = {
        "wrong_grantee_box": f"wrong_grantee_box:{two_boxes['idb']}",
        "grantee_not_live": suite_grant.GRANTEE_NOT_LIVE,
        "relative_root": _NOT_ABSOLUTE,
        "msys_root_on_posix": _NOT_ABSOLUTE,
    }.get(case, case)
    _as_box(two_boxes, "b", PEER)
    reply = suite_grant.receive_relayed_grant(envelope)
    assert reply == {"ok": False, "reason": expected}
    assert not _relayed_file(two_boxes).exists()
    if expected == _NOT_ABSOLUTE:
        assert _audit_lines(two_boxes)[-1]["outcome"] == "refused"


def test_receive_refuses_a_relative_root_under_the_windows_flavour(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    two_boxes["mp"].setattr(suite_grant, "_path_flavour", lambda: suite_grant.PureWindowsPath)
    envelope = _signed(two_boxes, scope_root="repo\\sub")
    _as_box(two_boxes, "b", PEER)
    assert suite_grant.receive_relayed_grant(envelope) == {"ok": False, "reason": _NOT_ABSOLUTE}
    assert not _relayed_file(two_boxes).exists()


def test_receive_accepts_a_drive_root_under_the_windows_flavour(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    two_boxes["mp"].setattr(suite_grant, "_path_flavour", lambda: suite_grant.PureWindowsPath)
    envelope = _signed(two_boxes, scope_root=_MSYS)
    _as_box(two_boxes, "b", PEER)
    assert suite_grant.receive_relayed_grant(envelope)["ok"] is True


def test_relayed_grant_outside_its_scope_root_reads_ungranted(two_boxes, capsys):
    cli = _load_cli()
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = _signed(two_boxes, scope_root=str(two_boxes["repo"] / "elsewhere"))
    target = _relayed_file(two_boxes)
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"envelope": envelope, "scope_root": str(two_boxes["repo"])}), encoding="utf-8")
    _as_box(two_boxes, "b", PEER)
    assert cli.main(["check"]) != 0
    assert "basis:" not in capsys.readouterr().out


def _audit_lines(boxes):
    """Parsed lines of the far box's relay audit file."""
    path = boxes["home_b"] / "state" / "group-em" / suite_grant.AUDIT_FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_far_box_audits_an_accepted_and_a_refused_arrival(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = _valid_envelope(two_boxes)
    _as_box(two_boxes, "b", PEER)
    assert suite_grant.receive_relayed_grant({**envelope, "note": "tampered"})["ok"] is False
    assert suite_grant.receive_relayed_grant(envelope)["ok"] is True
    refused, accepted = _audit_lines(two_boxes)
    assert refused["outcome"] == "refused"
    assert refused["reason"].startswith("bad_signature:tag_mismatch:")
    assert accepted["outcome"] == "accepted"
    assert accepted["issuer_box_id"] == two_boxes["ida"]
    assert accepted["issuer_session_id"] == HOLDER
    assert accepted["grantee_session_id"] == PEER
    assert accepted["expires_at"] == envelope["expires_at"]
    assert accepted["basis"] == "box-key-hmac"


def test_refused_arrival_audit_is_bounded_and_carries_no_basis(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = _valid_envelope(two_boxes)
    _as_box(two_boxes, "b", PEER)
    forged = {**envelope, "issuer_session_id": "x" * 5000, "note": {"nested": 1}}
    assert suite_grant.receive_relayed_grant(forged)["ok"] is False
    (refused,) = _audit_lines(two_boxes)
    assert refused["outcome"] == "refused"
    assert len(refused["issuer_session_id"]) == suite_grant.AUDIT_FIELD_MAX
    assert refused["reason"].startswith("bad_signature:tag_mismatch:")
    assert "basis" not in refused


def test_envless_relay_hop_grants_only_as_the_verified_live_holder(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    dir_a = two_boxes["home_a"] / "state" / "group-em"
    two_boxes["mp"].delenv("COORDINATOR_SESSION_ID", raising=False)
    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        two_boxes["mp"].delenv(var, raising=False)
    target = f"{two_boxes['idb']}:{PEER}"

    assert suite_grant.issue_suite_grant(target, "ruling", directory=dir_a).reason == suite_grant.ISSUER_UNRESOLVED
    non_holder = suite_grant.issue_suite_grant(target, "ruling", directory=dir_a, relay_issuer_sid=PEER)
    assert (non_holder.ok, non_holder.reason) == (False, suite_grant.NOT_GROUP_EM)
    local = suite_grant.issue_suite_grant(PEER, "ruling", directory=dir_a, relay_issuer_sid=HOLDER)
    assert local.reason == suite_grant.ISSUER_UNRESOLVED
    assert not _relayed_file(two_boxes).exists()

    ok = suite_grant.issue_suite_grant(target, "ruling", directory=dir_a, relay_issuer_sid=HOLDER)
    assert ok.ok is True
    assert _relayed_file(two_boxes).is_file()
    assert _audit_lines(two_boxes)[-1]["outcome"] == "accepted"


def test_relay_issuer_env_reaches_the_cli_path_and_keeps_the_holder_check(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    dir_a = two_boxes["home_a"] / "state" / "group-em"
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        two_boxes["mp"].delenv(var, raising=False)
    target = f"{two_boxes['idb']}:{PEER}"

    two_boxes["mp"].setenv(suite_grant.RELAY_ISSUER_ENV, PEER)
    refused = suite_grant.issue_suite_grant(target, "ruling", directory=dir_a)
    assert (refused.ok, refused.reason) == (False, suite_grant.NOT_GROUP_EM)
    assert not _relayed_file(two_boxes).exists()

    two_boxes["mp"].setenv(suite_grant.RELAY_ISSUER_ENV, HOLDER)
    assert suite_grant.issue_suite_grant(target, "ruling", directory=dir_a).ok is True
    assert _relayed_file(two_boxes).is_file()


RELAY_BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-relay.py"


@pytest.fixture
def relay_route(two_boxes):
    """Box A's registry row for B is an ssh row with a relay key; the runner plays B's forced command."""
    from coordinator_core.group_em import box_transport

    spec = importlib.util.spec_from_file_location("unimatrix_relay_under_test", RELAY_BIN)
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    dir_a = two_boxes["home_a"] / "state" / "group-em"
    box_registry.register(
        two_boxes["home_b"],
        {"os": "linux"},
        directory=dir_a,
        transport={"kind": "ssh", "host": "far-box", "relay_key": "/keys/unimatrix"},
    )
    box_transport._reset_limits()
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        two_boxes["mp"].delenv(var, raising=False)
    calls, members = [], []

    def runner(argv, timeout, stdin_text):
        calls.append(argv)
        verb = argv[-1].split(" ", 1)[0]
        if verb == "keypin":
            payload = json.loads(stdin_text)
            box_key.pin_peer_key(payload["box_id"], payload["key_b64"], two_boxes["home_b"])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "reason": "pinned"}) + "\n", "")
        if verb == "revoke":
            _relayed_file(two_boxes).unlink(missing_ok=True)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "reason": "revoked"}) + "\n", "")
        parsed = relay.parse_mode(argv[-1])
        assert parsed is not None and parsed[0] == "grant"
        reply = relay.grant(
            parsed[1],
            stdin_text,
            receive=lambda env, member: members.append(member)
            or suite_grant.receive_relayed_grant(env, home=two_boxes["home_b"]),
            peer=two_boxes["ida"],
        )
        return subprocess.CompletedProcess(
            argv, 0 if reply.get("ok") is True else 1, json.dumps(reply) + "\n", ""
        )

    two_boxes["mp"].setattr(node_transport.SshTransport, "__init__", lambda self, r=None, directory=None: setattr(self, "runner", runner))
    return {**two_boxes, "dir_a": dir_a, "calls": calls, "runner": runner, "members": members}


def test_holder_grant_reaches_b_through_the_relay_grant_mode_and_b_audits_it(relay_route):
    assert _pin_a_on_b(relay_route)["pinned"] is True
    _as_box(relay_route, "a", HOLDER)
    target = f"{relay_route['idb']}:{PEER}"
    result = suite_grant.issue_suite_grant(target, "ruling", directory=relay_route["dir_a"])
    assert (result.ok, result.reason) == (True, "issued")
    (argv,) = relay_route["calls"]
    assert argv[:3] == ["ssh", "-i", "/keys/unimatrix"] and argv[-2] == "far-box"
    assert argv[-1].startswith(f"grant {target} ruling 120 ")
    assert relay_route["members"] == [relay_route["ida"]]
    assert _relayed_file(relay_route).is_file()
    (line,) = _audit_lines(relay_route)
    assert (line["outcome"], line["issuer_session_id"], line["basis"]) == ("accepted", HOLDER, "box-key-hmac")


def test_non_holder_never_reaches_the_relay(relay_route):
    assert _pin_a_on_b(relay_route)["pinned"] is True
    _as_box(relay_route, "a", PEER)
    target = f"{relay_route['idb']}:{PEER}"
    result = suite_grant.issue_suite_grant(target, "ruling", directory=relay_route["dir_a"])
    assert (result.ok, result.reason) == (False, suite_grant.NOT_GROUP_EM)
    assert relay_route["calls"] == []
    assert not _relayed_file(relay_route).exists()


def _verbs(boxes):
    return [c[-1].split(" ", 1)[0] for c in boxes["calls"]]


def test_unpinned_issuer_is_pinned_over_keypin_then_delivered_once(relay_route):
    _as_box(relay_route, "a", HOLDER)
    target = f"{relay_route['idb']}:{PEER}"
    result = suite_grant.issue_suite_grant(target, "ruling", directory=relay_route["dir_a"])
    assert (result.ok, result.reason) == (True, "issued")
    assert _verbs(relay_route) == ["grant", "keypin", "grant"]
    assert box_key.pinned_fingerprint(relay_route["ida"], relay_route["home_b"]) == box_key.own_fingerprint(
        relay_route["home_a"]
    )
    assert _relayed_file(relay_route).is_file()
    assert [line["outcome"] for line in _audit_lines(relay_route)] == ["refused", "accepted"]


def test_a_refused_keypin_ends_the_issue_without_a_second_delivery(relay_route):
    inner = relay_route["runner"]

    def refusing(argv, timeout, stdin_text):
        if argv[-1].startswith("keypin"):
            relay_route["calls"].append(argv)
            return subprocess.CompletedProcess(argv, 1, json.dumps({"ok": False, "reason": "not_member"}) + "\n", "")
        return inner(argv, timeout, stdin_text)

    relay_route["mp"].setattr(
        node_transport.SshTransport, "__init__", lambda self, r=None, directory=None: setattr(self, "runner", refusing)
    )
    _as_box(relay_route, "a", HOLDER)
    result = suite_grant.issue_suite_grant(f"{relay_route['idb']}:{PEER}", "ruling", directory=relay_route["dir_a"])
    assert result.ok is False and result.reason.endswith("keypin_refused:not_member")
    assert _verbs(relay_route) == ["grant", "keypin"]
    assert not _relayed_file(relay_route).exists()


def test_a_pin_mismatch_is_never_auto_repinned(relay_route):
    _as_box(relay_route, "b", PEER)
    op._groupem_box_key_pin({"box_id": relay_route["ida"], "key_b64": base64.b64encode(b"s" * 32).decode()})
    _as_box(relay_route, "a", HOLDER)
    result = suite_grant.issue_suite_grant(f"{relay_route['idb']}:{PEER}", "ruling", directory=relay_route["dir_a"])
    assert result.ok is False and ":bad_signature:pin_mismatch:" in result.reason
    assert _verbs(relay_route) == ["grant"]


def test_member_box_fallback_resolves_a_box_absent_from_box_json(relay_route, monkeypatch):
    row = {"box_id": relay_route["idb"], "transport": {"kind": "ssh", "host": "far-box", "relay_key": "/keys/unimatrix"}}
    seen = []
    monkeypatch.setattr(
        suite_grant.member_box,
        "resolve_member_box",
        lambda token, home=None, run=None: seen.append(token) or {"ok": True, "box": row},
    )
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [row] if seen else [])
    assert _pin_a_on_b(relay_route)["pinned"] is True
    _as_box(relay_route, "a", HOLDER)
    result = suite_grant.issue_suite_grant(f"{relay_route['idb']}:{PEER}", "ruling", directory=relay_route["dir_a"])
    assert seen == [relay_route["idb"]] and result.ok is True


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [
        ({"ok": False, "reason": "BOX_UNKNOWN"}, "BOX_UNKNOWN"),
        ({"ok": False, "reason": "membership_unverified:no_snapshot"}, "BOX_UNKNOWN:membership_unverified:no_snapshot"),
    ],
)
def test_box_unknown_only_when_membership_also_fails(two_boxes, monkeypatch, resolved, expected):
    monkeypatch.setattr(suite_grant.member_box, "resolve_member_box", lambda token, home=None, run=None: resolved)
    result = suite_grant.issue_suite_grant(
        f"ghost-box:{PEER}", "ruling", directory=two_boxes["home_a"] / "state" / "group-em"
    )
    assert (result.ok, result.reason) == (False, expected)


def test_remote_revoke_sends_a_signed_envelope_and_the_far_grant_is_removed(relay_route):
    assert _pin_a_on_b(relay_route)["pinned"] is True
    _as_box(relay_route, "a", HOLDER)
    target = f"{relay_route['idb']}:{PEER}"
    assert suite_grant.issue_suite_grant(target, "ruling", directory=relay_route["dir_a"]).ok is True
    assert _relayed_file(relay_route).is_file()
    result = suite_grant.revoke_suite_grant(target, directory=relay_route["dir_a"])
    assert (result.ok, result.reason) == (True, "revoked")
    assert relay_route["calls"][-1][-1] == f"revoke {target}"
    env = result.record
    assert env["kind"] == suite_grant.REVOKE_KIND and env["grantee_session_id"] == PEER
    assert {"issuer_box_id", "issuer_session_id", "grantee_box_id", "revoked_at", "sig"} <= set(env)
    assert box_key.verify(env, relay_route["ida"], relay_route["home_b"]) is True
    assert not _relayed_file(relay_route).exists()


def test_remote_revoke_far_refusal_is_a_named_relay_failure(relay_route):
    relay_route["mp"].setattr(
        node_transport.SshTransport,
        "__init__",
        lambda self, r=None, directory=None: setattr(
            self,
            "runner",
            lambda argv, timeout, stdin: subprocess.CompletedProcess(
                argv, 1, json.dumps({"ok": False, "reason": "issuer_mismatch"}) + "\n", ""
            ),
        ),
    )
    _as_box(relay_route, "a", HOLDER)
    result = suite_grant.revoke_suite_grant(f"{relay_route['idb']}:{PEER}", directory=relay_route["dir_a"])
    assert (result.ok, result.reason) == (False, f"{suite_grant.RELAY_FAILED}:issuer_mismatch")


def test_machine_a_to_mini_repin_drift_names_both_fingerprints_and_the_remedy(relay_route):
    """Box B holds a stale pin of A's key (A's key rotated): refused with both fingerprints, then
    accepted once B re-pins."""
    stale = base64.b64encode(b"s" * 32).decode()
    _as_box(relay_route, "b", PEER)
    op._groupem_box_key_pin({"box_id": relay_route["ida"], "key_b64": stale})
    _as_box(relay_route, "a", HOLDER)
    target = f"{relay_route['idb']}:{PEER}"
    result = suite_grant.issue_suite_grant(target, "ruling", directory=relay_route["dir_a"])
    stale_fp = box_key.key_fingerprint(b"s" * 32)
    own_fp = box_key.own_fingerprint(relay_route["home_a"])
    assert result.ok is False
    assert f":bad_signature:pin_mismatch:expected={stale_fp}:got={own_fp}:" in result.reason
    assert "groupem.box_key_pin" in result.reason
    assert stale not in result.reason
    assert not _relayed_file(relay_route).exists()
    assert _audit_lines(relay_route)[-1]["reason"].startswith("bad_signature:pin_mismatch:")

    assert _pin_a_on_b(relay_route)["pinned"] is True
    _as_box(relay_route, "a", HOLDER)
    assert suite_grant.issue_suite_grant(target, "ruling", directory=relay_route["dir_a"]).ok is True


def test_tampered_envelope_under_the_matching_key_reads_tag_mismatch(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = {**_valid_envelope(two_boxes), "note": "edited"}
    _as_box(two_boxes, "b", PEER)
    reason = suite_grant.receive_relayed_grant(envelope)["reason"]
    fp = box_key.own_fingerprint(two_boxes["home_a"])
    assert reason.startswith(f"bad_signature:tag_mismatch:expected={fp}:got={fp}:")


def test_relay_transport_failure_and_unregistered_key_are_not_acceptances(relay_route):
    from coordinator_core.group_em import box_transport

    _as_box(relay_route, "a", HOLDER)
    box = next(b for b in box_registry.read_boxes(relay_route["dir_a"]) if b["box_id"] == relay_route["idb"])
    envelope = _valid_envelope(relay_route)
    down = box_transport.deliver_grant(
        box, envelope, runner=lambda argv, timeout, stdin: subprocess.CompletedProcess(argv, 255, "", "denied")
    )
    assert (down["ok"], down["reason"]) == (False, "ssh_exit_255")
    junk = box_transport.deliver_grant(
        box, envelope, runner=lambda argv, timeout, stdin: subprocess.CompletedProcess(argv, 0, "not json", "")
    )
    assert (junk["ok"], junk["reason"]) == (False, "bad_reply")
    forged_row = {**box, "transport": {**box["transport"], "relay_key": "/keys/other"}}
    assert box_transport.deliver_grant(forged_row, envelope, runner=relay_route["runner"])["reason"] == "box_not_registered"
    assert relay_route["calls"] == []


def test_harness_issuer_sid_reads_the_harness_ancestor_session_file(tmp_path, monkeypatch):
    import os

    from coordinator_core.session import core

    monkeypatch.setattr(core, "_is_harness_process", lambda name: True)
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"sessionId": HOLDER}), encoding="utf-8"
    )
    assert suite_grant.harness_issuer_sid(config_dir=tmp_path) == HOLDER
    (tmp_path / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"sessionId": "../evil"}), encoding="utf-8"
    )
    assert suite_grant.harness_issuer_sid(config_dir=tmp_path) == ""


def test_cli_names_the_harness_session_as_relay_issuer_and_holder_check_still_refuses(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    _as_box(two_boxes, "a", HOLDER)
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        two_boxes["mp"].delenv(var, raising=False)
    two_boxes["mp"].setenv(suite_grant.RELAY_ISSUER_ENV, "")
    cli = _load_cli()
    target = f"{two_boxes['idb']}:{PEER}"

    two_boxes["mp"].setattr(suite_grant, "harness_issuer_sid", lambda *a, **k: PEER)
    assert cli.main(["group-em-grant", target, "ruling"]) != 0
    assert not _relayed_file(two_boxes).exists()

    two_boxes["mp"].setattr(suite_grant, "harness_issuer_sid", lambda *a, **k: HOLDER)
    assert cli.main(["group-em-grant", target, "ruling"]) == 0
    assert _relayed_file(two_boxes).is_file()


def test_harness_issuer_sid_is_empty_with_no_harness_ancestor(tmp_path, monkeypatch):
    from coordinator_core.session import core

    monkeypatch.setattr(core, "_is_harness_process", lambda name: False)
    assert suite_grant.harness_issuer_sid(start_pid=1, config_dir=tmp_path) == ""


def _plant(boxes, envelope):
    target = _relayed_file(boxes)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"envelope": envelope, "scope_root": str(boxes["repo"])}), encoding="utf-8")


def _denied_reason_on_b(boxes, capsys):
    _as_box(boxes, "b", PEER)
    assert _load_cli().main(["check"]) != 0
    captured = capsys.readouterr()
    assert "basis:" not in captured.out
    return captured.err


def test_check_names_unsigned_for_a_planted_envelope_without_a_sig(two_boxes, capsys):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    _plant(two_boxes, {k: v for k, v in _valid_envelope(two_boxes).items() if k != "sig"})
    assert "unsigned:" in _denied_reason_on_b(two_boxes, capsys)


def test_check_names_forged_for_a_bad_tag_and_for_a_foreign_signing_key(two_boxes, capsys):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = _valid_envelope(two_boxes)
    _plant(two_boxes, {**envelope, "sig": "0" * 64})
    assert "forged:" in _denied_reason_on_b(two_boxes, capsys)
    body = {k: v for k, v in envelope.items() if k != "sig"}
    _plant(two_boxes, box_key.sign(body, two_boxes["home_b"]))
    assert "forged:" in _denied_reason_on_b(two_boxes, capsys)


def test_check_names_no_pin_when_the_issuer_key_is_not_pinned(two_boxes, capsys):
    _plant(two_boxes, _valid_envelope(two_boxes))
    assert "no_pin:" in _denied_reason_on_b(two_boxes, capsys)


def test_check_names_expired_for_a_lapsed_signed_grant(two_boxes, capsys):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    issued = suite_grant.time.time() - 1200
    body = {k: v for k, v in _valid_envelope(two_boxes).items() if k != "sig"}
    body.update(issued_at=suite_grant._iso(issued), expires_at=suite_grant._iso(issued + 600))
    _plant(two_boxes, box_key.sign(body, two_boxes["home_a"]))
    assert "expired:" in _denied_reason_on_b(two_boxes, capsys)


def test_check_names_revoked_when_only_the_tombstone_remains(two_boxes, capsys):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    _plant(two_boxes, _valid_envelope(two_boxes))
    _relayed_file(two_boxes).unlink()
    _relayed_file(two_boxes).with_name(f"{PEER}.revoked.json").write_text("{}", encoding="utf-8")
    assert "revoked:" in _denied_reason_on_b(two_boxes, capsys)


class _OpaqueMembership:
    class MembershipError(Exception):
        pass

    def __init__(self, members) -> None:
        self.members = members

    def verified_members(self, home, run=None):
        return list(self.members)


def _bind_opaque_issuer(boxes, name="machine-a"):
    mem = _OpaqueMembership([{"box": name, "box_id": boxes["ida"], "host": "h", "user": "u"}])
    boxes["mp"].setattr(suite_grant.member_box, "_membership", lambda: mem)
    _as_box(boxes, "a", HOLDER)
    key_b64 = base64.b64encode(box_key.ensure_key(boxes["home_a"])).decode()
    box_key.pin_peer_key(name, key_b64, boxes["home_b"])


def test_receive_and_check_accept_an_opaque_issuer_id_over_a_name_keyed_pin(two_boxes, capsys):
    _bind_opaque_issuer(two_boxes)
    envelope = _valid_envelope(two_boxes)
    assert envelope["issuer_box_id"] == two_boxes["ida"]

    _as_box(two_boxes, "b", PEER)
    assert suite_grant.receive_relayed_grant(envelope)["ok"] is True
    assert _relayed_file(two_boxes).is_file()
    assert _load_cli().main(["check"]) == 0
    assert "basis: group-em-grant" in capsys.readouterr().out


def test_receive_refuses_an_opaque_issuer_id_bound_to_no_member_and_not_pinned(two_boxes):
    _bind_opaque_issuer(two_boxes)
    envelope = _signed(two_boxes, issuer_box_id="box-deadbeef")
    _as_box(two_boxes, "b", PEER)
    reply = suite_grant.receive_relayed_grant(envelope)
    assert reply["ok"] is False and reply["reason"].startswith("bad_signature")
    assert not _relayed_file(two_boxes).exists()


def test_check_still_grants_a_valid_relayed_grant_and_stays_spawn_free(two_boxes, capsys):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    _plant(two_boxes, _valid_envelope(two_boxes))
    _as_box(two_boxes, "b", PEER)

    def _no_spawn(*a, **k):
        raise AssertionError("check path spawned a process")

    two_boxes["mp"].setattr(subprocess, "run", _no_spawn)
    two_boxes["mp"].setattr(subprocess, "Popen", _no_spawn)
    assert _load_cli().main(["check"]) == 0
    assert "basis: group-em-grant" in capsys.readouterr().out


def test_remote_grant_to_the_issuers_own_sid_is_refused_self_issued_and_delivers_nothing(two_boxes):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    dir_a = two_boxes["home_a"] / "state" / "group-em"
    _as_box(two_boxes, "a", HOLDER)
    result = suite_grant.issue_suite_grant(f"{two_boxes['idb']}:{HOLDER}", "ruling", directory=dir_a)
    assert (result.ok, result.reason) == (False, suite_grant.SELF_ISSUED)
    assert not _relayed_file(two_boxes).exists()
    other = suite_grant.issue_suite_grant(f"{two_boxes['idb']}:{PEER}", "ruling", directory=dir_a)
    assert other.ok is True


def test_receive_refuses_a_self_issued_envelope_and_check_denies_a_planted_one(two_boxes, capsys):
    assert _pin_a_on_b(two_boxes)["pinned"] is True
    envelope = _signed(two_boxes, issuer_session_id=PEER)
    _as_box(two_boxes, "b", PEER)
    reply = suite_grant.receive_relayed_grant(envelope)
    assert reply == {"ok": False, "reason": suite_grant.SELF_ISSUED}
    assert not _relayed_file(two_boxes).exists()
    _plant(two_boxes, envelope)
    assert "basis:" not in _denied_reason_on_b(two_boxes, capsys)


def test_not_group_em_on_a_box_with_a_remote_fleet_holder_names_that_box_and_the_route(two_boxes):
    dir_a = two_boxes["home_a"] / "state" / "group-em"
    fleet = {"session_id": "sid-gem", "peer_name": "group-em-1f", "live": True, "box_id": "machine-a", "remote": True}
    two_boxes["mp"].setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: fleet)
    target = f"{two_boxes['idb']}:{PEER}"
    _as_box(two_boxes, "a", PEER)
    refused = suite_grant.issue_suite_grant(target, "ruling", directory=dir_a)
    assert refused.ok is False
    assert refused.reason.startswith(suite_grant.NOT_GROUP_EM)
    assert "machine-a" in refused.reason and "<this box_id>:<grantee sid>" in refused.reason
    two_boxes["mp"].delenv("COORDINATOR_SESSION_ID", raising=False)
    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        two_boxes["mp"].delenv(var, raising=False)
    unresolved = suite_grant.issue_suite_grant(target, "ruling", directory=dir_a)
    assert unresolved.reason.startswith(suite_grant.ISSUER_UNRESOLVED) and "machine-a" in unresolved.reason


def test_not_group_em_with_a_local_fleet_holder_stays_bare(two_boxes):
    dir_a = two_boxes["home_a"] / "state" / "group-em"
    _as_box(two_boxes, "a", PEER)
    refused = suite_grant.issue_suite_grant(f"{two_boxes['idb']}:{PEER}", "ruling", directory=dir_a)
    assert refused.reason == suite_grant.NOT_GROUP_EM


@pytest.mark.parametrize(
    ("transport", "relayed"), [({"kind": "fs"}, False), ({"kind": "ssh", "host": "h"}, False), ({"kind": "ssh", "host": "h", "relay_key": "/k"}, True)]
)
def test_only_a_relay_box_is_told_the_member_name(monkeypatch, tmp_path, transport, relayed):
    monkeypatch.setattr(suite_grant.member_box, "own_member_name", lambda home=None: "machine-a")
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "box-00000001")
    assert suite_grant._issuer_name({"transport": transport}, tmp_path) == ("machine-a" if relayed else "box-00000001")


@pytest.mark.parametrize(
    ("reason", "signed_for"),
    [
        ("wrong_grantee_box:box-0000cafe", "box-0000cafe"),
        ("wrong_grantee_box:box-0000beef", "box-0000beef"),  # signed for the member that was addressed
        ("wrong_grantee_box:box-0000dead", None),  # signed for another member
        ("wrong_grantee_box:machine-a", None),
        ("wrong_grantee_box:GIPSY.local", None),
        ("wrong_grantee_box:gipsy", None),  # nothing new to sign
        ("wrong_grantee_box:box-00000001", None),  # the issuer itself
        ("wrong_grantee_box:local", None),
        ("wrong_grantee_box:", None),
        ("wrong_grantee_box", None),  # an engine that reports no id
        ("expired:box-0000cafe", None),
    ],
)
def test_the_issuer_signs_again_only_for_the_id_of_the_box_it_reached(monkeypatch, tmp_path, reason, signed_for):
    members = [{"box": "gipsy", "box_id": "box-0000beef"}, {"box": "machine-a", "box_id": "box-0000dead"}]
    monkeypatch.setattr(suite_grant.member_box, "member_for_issuer",
                        lambda far, home=None: suite_grant.member_box.member_name_for_issuer(members, far))
    monkeypatch.setattr(suite_grant.member_box, "own_member_name", lambda home=None: None)
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "box-00000001")
    assert suite_grant._reported_box({"ok": False, "reason": reason}, "gipsy", tmp_path) == signed_for
    assert suite_grant._reported_box({"ok": True, "reason": reason}, "gipsy", tmp_path) is None


@pytest.mark.parametrize(
    ("first", "sent", "ok"),
    [("issuer_mismatch", ["machine-a", "box-00000001"], True), ("stale_revoke", ["machine-a"], False), (None, ["machine-a"], True)],
)
def test_a_revoke_is_repeated_under_the_box_id_only_after_issuer_mismatch(monkeypatch, tmp_path, first, sent, ok):
    seen = []

    class Far:
        def deliver_revoke(self, box, envelope):
            seen.append(envelope["issuer_box_id"])
            return {"ok": False, "reason": first} if first and len(seen) == 1 else {"ok": True}

    monkeypatch.setattr(suite_grant.member_box, "own_member_name", lambda home=None: "machine-a")
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "box-00000001")
    row = {"box_id": "gipsy", "transport": {"kind": "ssh", "host": "h", "relay_key": "/k"}}
    monkeypatch.setattr(suite_grant, "_far_box", lambda *a: (row, ""))
    monkeypatch.setattr(node_transport, "select", lambda box, directory=None: Far())
    out = suite_grant._revoke_remote(HOLDER, f"gipsy:{PEER}", None, tmp_path, None)
    assert (out.ok, seen) == (ok, sent)
