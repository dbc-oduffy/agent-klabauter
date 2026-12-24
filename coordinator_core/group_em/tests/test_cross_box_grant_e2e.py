"""Cross-box ``group-em-grant`` end to end: two settings homes, a signed membership roster, the default
``tier-u-grant-cli`` argv (``group-em-grant`` / ``check`` / ``group-em-revoke``).

Box A (issuer, live verified holder) has no ``box.json`` row for box B: B is reached only through the
verified membership snapshot both homes hold. The injected runner executes B's relay modes in-process
under the forced-command peer A, so no ssh spawns; membership verification is a cache hit.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.group_em import (
    box_key,
    box_registry,
    box_transport,
    member_box,
    node_transport,
    nomination,
    relayed_grant_peer,
    session_registry,
    suite_grant,
)
from coordinator_core.session import grant as session_grant

pytestmark = [
    pytest.mark.complete,
    pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required"),
]

HOLDER, PEER = "sid-holder", "sid-peer"
BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
RELAY_KEY = "/keys/unimatrix"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cli():
    mod = _load("tier_u_grant_cli_e2e", "tier-u-grant-cli.py")
    mod._import_module = lambda: session_grant
    return mod


def _keygen(path: Path) -> tuple[Path, str]:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return path, Path(str(path) + ".pub").read_text().strip()


@pytest.fixture(scope="module")
def signed_membership(tmp_path_factory):
    """A template home holding a membership snapshot signed by a test ssh key and adopted (verified.json
    seeded), listing boxes ``box-aaaa0001`` and ``box-bbbb0002``; each test copies it into its homes."""
    root = tmp_path_factory.mktemp("membership-template")
    keys = {name: _keygen(root / name) for name in ("signer", "relay-a", "relay-b")}
    mem = member_box._membership()
    snap = None
    for box, pub in (("box-aaaa0001", keys["relay-a"][1]), ("box-bbbb0002", keys["relay-b"][1])):
        member = {"box": box, "host": f"{box}.local", "user": "tester", "relay_pub": pub, "from_cidrs": ["10.0.0.0/24"]}
        snap = mem.next_snapshot(snap, {"op": "join", "member": member})
    home = root / "home"
    mem.write_pin(home, keys["signer"][1])
    # trap: sign and adopt do `import lib` then `from cc_invoke import ...`: an ambient namespace `lib`
    # on sys.path would shadow coordinator/bin/lib, so bind the bin package around both.
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(BIN))
        mp.delitem(sys.modules, "lib", raising=False)
        sig = mem.FakeSigner(keys["signer"][0], environ={}).sign(mem.canonical_bytes(snap))
        mem.adopt(home, snap, sig, notifier=lambda *_: None)
    return mem.membership_dir(home)


class _Autolink:
    """Relay-key lookup stand-in: the real one reads the operator's machine-local key registry."""

    def machine_local_key(self, roster, alias, run=None):
        return None

    def ssh_identity_file(self, roster, alias, run=None):
        return None

    def resolve_key(self, roster, alias, local_fn=None, ssh_fn=None):
        return RELAY_KEY


@pytest.fixture
def world(tmp_path, monkeypatch, signed_membership):
    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    repo = tmp_path / "repo"
    repo.mkdir()
    ids = {"a": "box-aaaa0001", "b": "box-bbbb0002"}
    for which, home in (("a", home_a), ("b", home_b)):
        box_registry._write(
            box_registry._identity_path(home), {"schema_version": 1, "box_id": ids[which], "minted_at": 0}
        )
        shutil.copytree(signed_membership, member_box._membership().membership_dir(home))
    dir_a = home_a / "state" / "group-em"
    live = {HOLDER, PEER}
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})
    monkeypatch.setattr(
        nomination, "is_live", lambda rec: nomination.LivenessResult(rec.get("session_id") in live, "live")
    )
    monkeypatch.setattr(suite_grant, "session_live", lambda sid, cwd=None: sid in live)
    monkeypatch.setattr(
        session_registry,
        "read_rows",
        lambda directory=None: [
            session_registry.RegistryRow(session_id=PEER, name="peer", pid=1, cwd=str(repo), status="")
        ],
    )
    monkeypatch.setattr(member_box, "_autolink", lambda: _Autolink())
    monkeypatch.setattr(member_box, "_roster", lambda: object())
    # trap: a member named like the machine running the tests would be taken for this box and granted locally.
    monkeypatch.setattr(socket, "gethostname", lambda: "e2e-issuer-host")
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home_a))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", HOLDER)
    dir_a.mkdir(parents=True, exist_ok=True)
    nomination.claim(str(repo), HOLDER, directory=dir_a, prompt_id="p-1")
    box_transport._reset_limits()

    relay = _load("unimatrix_relay_e2e", "unimatrix-relay.py")
    calls: list = []

    def runner(argv, timeout, stdin_text):
        """B's forced command: parse the mode and run it in-process under the pinned peer A."""
        calls.append(argv[-1])
        mode, arg = relay.parse_mode(argv[-1])
        if mode == "grant":
            reply = relay.grant(
                arg, stdin_text, peer=ids["a"],
                receive=lambda env, member: suite_grant.receive_relayed_grant(env, peer=member, home=home_b),
            )
        elif mode == "revoke":
            reply = relay.revoke(
                arg, stdin_text, peer=ids["a"],
                receive=lambda env, member: relayed_grant_peer.receive_relayed_revoke(env, home_b, member),
            )
        else:
            reply = relay.keypin(
                arg, stdin_text, peer=ids["a"],
                receive=lambda box, key, peer: relayed_grant_peer.receive_key_pin(box, key, peer, home_b),
            )
        return subprocess.CompletedProcess(argv, 0 if reply.get("ok") is True else 1, json.dumps(reply) + "\n", "")

    monkeypatch.setattr(
        node_transport.SshTransport, "__init__",
        lambda self, r=None, directory=None: setattr(self, "runner", runner) or setattr(self, "directory", directory),
    )
    return {
        "mp": monkeypatch, "home_a": home_a, "home_b": home_b, "ids": ids, "dir_a": dir_a,
        "calls": calls, "runner": runner, "cli": _cli(),
        "target": f"{ids['b']}:{PEER}",
    }


def _as(w, which, session):
    w["mp"].setenv("COORDINATOR_SETTINGS_HOME", str(w[f"home_{which}"]))
    w["mp"].setenv("COORDINATOR_SESSION_ID", session)


def _no_spawn(w):
    def refuse(*a, **k):
        raise AssertionError("subprocess spawned on the grant/check/revoke path")

    w["mp"].setattr(subprocess, "run", refuse)
    w["mp"].setattr(subprocess, "Popen", refuse)


def _relayed_file(w) -> Path:
    return w["home_b"] / "state" / "group-em" / "suite-grants" / "relayed" / f"{PEER}.json"


def _grant(w, capsys, target=None):
    _as(w, "a", HOLDER)
    code = w["cli"].main(["group-em-grant", target or w["target"], "ruling"])
    out = capsys.readouterr()
    return code, out.out + out.err


def _check(w, capsys):
    _as(w, "b", PEER)
    code = w["cli"].main(["check"])
    out = capsys.readouterr()
    return code, out.out + out.err


def _edit_relayed(w, edit):
    path = _relayed_file(w)
    body = json.loads(path.read_text(encoding="utf-8"))
    edit(body["envelope"])
    path.write_text(json.dumps(body), encoding="utf-8")


def test_member_box_absent_from_box_json_is_granted_and_b_checks_granted(world, capsys):
    w = world
    assert box_registry.read_boxes(w["dir_a"]) == []
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert w["calls"][0].startswith("grant ") and "keypin" in w["calls"][1]
    assert _relayed_file(w).is_file()
    stored = json.loads(_relayed_file(w).read_text(encoding="utf-8"))["envelope"]
    assert (stored["issuer_box_id"], stored["issuer_session_id"]) == (w["ids"]["a"], HOLDER)
    assert (stored["grantee_box_id"], stored["grantee_session_id"]) == (w["ids"]["b"], PEER)
    assert nomination.box_holder(w["home_b"] / "state" / "group-em") is None, "B has no live Group EM"
    assert nomination.box_holder(w["dir_a"]) is not None
    assert box_key.pinned_fingerprint(w["ids"]["a"], w["home_b"]) == box_key.own_fingerprint(w["home_a"])
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out


def test_non_member_box_is_box_unknown_and_nothing_is_delivered(world, capsys):
    w = world
    _no_spawn(w)
    code, out = _grant(w, capsys, target=f"box-ghost0003:{PEER}")
    assert code != 0 and "BOX_UNKNOWN" in out
    assert w["calls"] == [] and not _relayed_file(w).exists()
    assert box_registry.read_boxes(w["dir_a"]) == []


def test_expired_grant_reads_expired_on_b(world, capsys):
    w = world
    assert _grant(w, capsys)[0] == 0
    real = suite_grant.time.time
    w["mp"].setattr(suite_grant.time, "time", lambda: real() + (suite_grant.TTL_DEFAULT_MINUTES * 60) + 600)
    code, out = _check(w, capsys)
    assert code != 0 and "expired" in out and "basis:" not in out


def test_revoke_through_the_default_argv_reaches_b_and_check_reads_revoked(world, capsys):
    w = world
    assert _grant(w, capsys)[0] == 0
    _as(w, "a", HOLDER)
    assert w["cli"].main(["group-em-revoke", w["target"]]) == 0
    capsys.readouterr()
    assert w["calls"][-1] == f"revoke {w['target']}"
    assert not _relayed_file(w).exists()
    code, out = _check(w, capsys)
    assert code != 0 and "revoked" in out and "basis:" not in out


def test_unsigned_grant_is_refused_on_delivery_and_reads_unsigned_when_stored(world, capsys):
    w = world
    assert _grant(w, capsys)[0] == 0
    box = member_box.resolve_member_box(w["ids"]["b"], home=w["home_a"])["box"]
    _as(w, "a", HOLDER)
    good = json.loads(_relayed_file(w).read_text(encoding="utf-8"))["envelope"]
    unsigned = {k: v for k, v in good.items() if k != "sig"}
    reply = box_transport.deliver_grant(box, unsigned, runner=w["runner"])
    assert reply["ok"] is False and reply["reason"].startswith("bad_signature:unsigned")
    _edit_relayed(w, lambda env: env.pop("sig"))
    code, out = _check(w, capsys)
    assert code != 0 and "unsigned" in out and "basis:" not in out


def test_forged_tag_reads_forged_and_a_foreign_issuer_never_reaches_receive(world, capsys):
    w = world
    assert _grant(w, capsys)[0] == 0
    sig = json.loads(_relayed_file(w).read_text(encoding="utf-8"))["envelope"]["sig"]
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    _edit_relayed(w, lambda env: env.__setitem__("sig", flipped))
    code, out = _check(w, capsys)
    assert code != 0 and "forged" in out and "basis:" not in out

    box = member_box.resolve_member_box(w["ids"]["b"], home=w["home_a"])["box"]
    _relayed_file(w).unlink()
    _as(w, "a", HOLDER)
    issued = suite_grant.time.time()
    evil = box_key.sign(
        {
            "schema_version": suite_grant.SCHEMA_VERSION, "kind": suite_grant.KIND,
            "issuer_session_id": HOLDER, "issuer_name": "", "issuer_box_id": "box-evil0009",
            "grantee_session_id": PEER, "grantee_box_id": w["ids"]["b"], "grantee_name": "",
            "issued_at": suite_grant._iso(issued), "expires_at": suite_grant._iso(issued + 600),
            "note": "ruling", "issuer_key_fp": box_key.own_fingerprint(w["home_a"]),
        },
        w["home_a"],
    )
    reply = box_transport.deliver_grant(box, evil, runner=w["runner"])
    assert reply == {"ok": False, "reason": "issuer_not_peer"}
    assert not _relayed_file(w).exists()


def test_a_pre_pinned_issuer_key_is_never_overwritten(world, capsys):
    w = world
    other = base64.b64encode(b"s" * 32).decode()
    box_key.pin_peer_key(w["ids"]["a"], other, w["home_b"])
    pinned = box_key.pinned_fingerprint(w["ids"]["a"], w["home_b"])
    code, out = _grant(w, capsys)
    assert code != 0 and "pin_mismatch" in out
    assert not any(c.startswith("keypin") for c in w["calls"])
    assert not _relayed_file(w).exists()
    a_key = base64.b64encode(box_key.ensure_key(w["home_a"])).decode()
    again = relayed_grant_peer.receive_key_pin(w["ids"]["a"], a_key, w["ids"]["a"], w["home_b"])
    assert again == {"ok": False, "reason": "pin_exists"}
    assert box_key.pinned_fingerprint(w["ids"]["a"], w["home_b"]) == pinned


def _pinned_world(w, peer, pin_key_of):
    """Rewire B's relay to run under `--peer <peer>`, pinned to the relay key of member `pin_key_of`."""
    relay = _load("unimatrix_relay_e2e_pinned", "unimatrix-relay.py")
    mem = relay.load_membership()
    row = next(m for m in mem.verified_members(w["home_b"]) if m["box"] == pin_key_of)
    keys = w["home_b"] / "authorized_keys"
    keys.write_text(
        f'restrict,command="python /x/unimatrix-relay.py --peer {peer}" ssh-ed25519 '
        f"{mem.member_key_bodies(row)[0]} unimatrix\n",
        encoding="utf-8",
    )
    w["mp"].setattr(relay, "effective_authorized_keys", lambda user_file, *a, **k: (keys, False))
    home_b, calls = w["home_b"], w["calls"]
    replies: list = []

    def runner(argv, timeout, stdin_text):
        calls.append(argv[-1])
        mode, arg = relay.parse_mode(argv[-1])
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("COORDINATOR_SETTINGS_HOME", str(home_b))
            if mode == "grant":
                reply = relay.grant(
                    arg, stdin_text, peer=peer,
                    receive=lambda env, member: suite_grant.receive_relayed_grant(env, peer=member, home=home_b),
                )
            elif mode == "revoke":
                reply = relay.revoke(
                    arg, stdin_text, peer=peer,
                    receive=lambda env, member: relayed_grant_peer.receive_relayed_revoke(env, home_b, member),
                )
            else:
                reply = relay.keypin(
                    arg, stdin_text, peer=peer,
                    receive=lambda box, key, p: relayed_grant_peer.receive_key_pin(box, key, p, home_b),
                )
        replies.append((mode, reply))
        return subprocess.CompletedProcess(argv, 0 if reply.get("ok") is True else 1, json.dumps(reply) + "\n", "")

    w["mp"].setattr(
        node_transport.SshTransport, "__init__",
        lambda self, r=None, directory=None: setattr(self, "runner", runner) or setattr(self, "directory", directory),
    )
    return replies


def test_a_pin_spelled_differently_from_the_issuer_box_id_is_accepted_and_b_checks_granted(world, capsys):
    w = world
    spelled = w["ids"]["a"].upper() + "-LAN"
    replies = _pinned_world(w, spelled, w["ids"]["a"])
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert [(m, r.get("ok")) for m, r in replies] == [("grant", False), ("keypin", True), ("grant", True)]
    assert _relayed_file(w).is_file()
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out


def test_a_stale_pin_is_re_resolved_through_the_restored_membership_and_b_checks_granted(world, capsys):
    w = world
    replies = _pinned_world(w, "box-renamed0000", w["ids"]["a"])
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert [(m, r.get("ok")) for m, r in replies] == [("grant", False), ("keypin", True), ("grant", True)]
    assert _relayed_file(w).is_file()
    assert box_key.pinned_fingerprint(w["ids"]["a"], w["home_b"]) == box_key.own_fingerprint(w["home_a"])
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out


def test_a_stale_pin_whose_key_belongs_to_another_member_still_refuses_and_stores_nothing(world, capsys):
    w = world
    replies = _pinned_world(w, "box-renamed0000", w["ids"]["b"])
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code != 0, out
    assert replies and all(r.get("reason") == "issuer_not_peer" for _, r in replies)
    assert not _relayed_file(w).exists()
    assert box_key.pinned_fingerprint(w["ids"]["a"], w["home_b"]) is None


GIPSY_OPAQUE = "box-bbbb0002"


@pytest.fixture(scope="module")
def signing_keys(tmp_path_factory):
    root = tmp_path_factory.mktemp("opaque-keys")
    return {name: _keygen(root / name) for name in ("signer", "machine-a", "gipsy")}


def _install_membership(w, machine_a_box_id, gipsy_box_id, only=("machine-a", "gipsy")):
    """Replace both homes' verified membership with name-keyed rows `machine-a`/`gipsy` carrying the given signed `box_id`s
    (None: a row without one); `only` names the rows kept."""
    keys, mem = w["keys"], member_box._membership()
    snap = None
    for name, box_id in (("machine-a", machine_a_box_id), ("gipsy", gipsy_box_id)):
        if name not in only:
            continue
        member = {
            "box": name, "host": f"{name}.local", "user": "tester", "relay_pub": keys[name][1],
            "from_cidrs": ["10.0.0.0/24"],
        }
        if box_id is not None:
            member["box_id"] = box_id
        snap = mem.next_snapshot(snap, {"op": "join", "member": member})
    parent = w["home_a"].parent
    scratch = parent / f"membership-scratch-{len(list(parent.glob('membership-scratch-*')))}"
    mem.write_pin(scratch, keys["signer"][1])
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(BIN))
        mp.delitem(sys.modules, "lib", raising=False)
        sig = mem.FakeSigner(keys["signer"][0], environ={}).sign(mem.canonical_bytes(snap))
        mem.adopt(scratch, snap, sig, notifier=lambda *_: None)
    for home in (w["home_a"], w["home_b"]):
        target = mem.membership_dir(home)
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(mem.membership_dir(scratch), target)


@pytest.fixture
def opaque_world(world, signing_keys):
    """A issues under its real minted `box-<hex>` id; membership rows are keyed by name and bind that id."""
    w = world
    w["keys"] = signing_keys
    box_registry._identity_path(w["home_a"]).unlink()
    a_id = box_registry.ensure_identity(w["home_a"])
    assert a_id.startswith("box-") and a_id == box_registry.local_box_id(w["home_a"])
    box_registry._write(box_registry._identity_path(w["home_b"]), {"schema_version": 1, "box_id": "gipsy", "minted_at": 0})
    w["ids"] = {"a": a_id, "b": "gipsy"}
    w["target"] = f"gipsy:{PEER}"
    _install_membership(w, a_id, GIPSY_OPAQUE)
    return w


def test_opaque_issuer_box_id_under_a_name_pin_is_accepted_and_b_checks_granted(opaque_world, capsys):
    w = opaque_world
    replies = _pinned_world(w, "machine-a", "machine-a")
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert [(m, r.get("ok")) for m, r in replies] == [("grant", False), ("keypin", True), ("grant", True)]
    stored = json.loads(_relayed_file(w).read_text(encoding="utf-8"))["envelope"]
    assert stored["issuer_box_id"] == w["ids"]["a"] and stored["issuer_box_id"] != "machine-a"
    assert box_key.pinned_fingerprint("machine-a", w["home_b"]) == box_key.own_fingerprint(w["home_a"])
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out


def test_opaque_issuer_box_id_revoke_under_a_name_pin_reaches_b_and_check_reads_revoked(opaque_world, capsys):
    w = opaque_world
    replies = _pinned_world(w, "machine-a", "machine-a")
    _no_spawn(w)
    assert _grant(w, capsys)[0] == 0
    _as(w, "a", HOLDER)
    assert w["cli"].main(["group-em-revoke", w["target"]]) == 0
    capsys.readouterr()
    assert replies[-1][0] == "revoke" and replies[-1][1].get("ok") is True
    assert not _relayed_file(w).exists()
    code, out = _check(w, capsys)
    assert code != 0 and "revoked" in out and "basis:" not in out


@pytest.mark.parametrize("bind", ["unbound", "bound_to_another_member"])
def test_opaque_issuer_box_id_not_bound_to_the_pinned_member_is_issuer_not_peer(opaque_world, capsys, bind):
    w = opaque_world
    a_id = w["ids"]["a"]
    if bind == "unbound":
        _install_membership(w, "box-0000dead", GIPSY_OPAQUE)
    else:
        _install_membership(w, GIPSY_OPAQUE, a_id)
    replies = _pinned_world(w, "machine-a", "machine-a")
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code != 0, out
    assert replies and all(r.get("reason") == "issuer_not_peer" for _, r in replies)
    assert not _relayed_file(w).exists()
    assert box_key.pinned_fingerprint("machine-a", w["home_b"]) is None
    assert box_key.pinned_fingerprint(a_id, w["home_b"]) is None


def test_an_issuer_that_cannot_find_its_own_name_is_accepted_under_its_login_and_can_revoke(opaque_world, capsys):
    """The issuer's relay key is not in the signed list, so it signs with its opaque id, which no row binds."""
    w = opaque_world
    _install_membership(w, None, None)
    assert member_box.own_member_name(w["home_a"]) is None
    replies = _pinned_world(w, "machine-a", "machine-a")
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert [(m, r.get("ok")) for m, r in replies] == [("grant", False), ("keypin", True), ("grant", True)]
    stored = json.loads(_relayed_file(w).read_text(encoding="utf-8"))
    assert (stored["envelope"]["issuer_box_id"], stored["issuer_member"]) == (w["ids"]["a"], "machine-a")
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out
    _as(w, "a", HOLDER)
    assert w["cli"].main(["group-em-revoke", w["target"]]) == 0
    assert replies[-1] == ("revoke", {"ok": True, "reason": "revoked"})
    assert not _relayed_file(w).exists()


def test_neither_resolver_takes_the_engine_identity_alias():
    mini = [{"box": "mac-mini"}]
    assert member_box.member_name_for_issuer(mini, "box-65fdb5b0") is None
    assert member_box._membership().member_for_box_id(mini, "box-65fdb5b0") is None


@pytest.fixture
def unsigned_world(opaque_world):
    """Both boxes have an opaque id that no signed row carries; each holds its own member's relay key."""
    w = opaque_world
    box_registry._identity_path(w["home_b"]).unlink()
    b_id = box_registry.ensure_identity(w["home_b"])
    assert b_id.startswith("box-") and b_id != w["ids"]["a"]
    _install_membership(w, None, None)
    bodies = {str(w["home_a"]): w["keys"]["machine-a"][1].split()[1], str(w["home_b"]): w["keys"]["gipsy"][1].split()[1]}
    w["mp"].setattr(member_box, "_own_relay_bodies", lambda: {bodies[os.environ["COORDINATOR_SETTINGS_HOME"]]})
    return w


def _stored(w):
    return json.loads(_relayed_file(w).read_text(encoding="utf-8"))


def test_unsigned_ids_on_both_boxes_need_no_signature_to_grant_check_and_revoke(unsigned_world, capsys):
    w = unsigned_world
    replies = _pinned_world(w, "machine-a", "machine-a")
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert [(m, r.get("ok")) for m, r in replies] == [("grant", False), ("keypin", True), ("grant", True)]
    body = _stored(w)
    assert (body["issuer_member"], body["envelope"]["issuer_box_id"]) == ("machine-a", "machine-a")
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out
    _as(w, "a", HOLDER)
    assert w["cli"].main(["group-em-revoke", w["target"]]) == 0
    capsys.readouterr()
    code, out = _check(w, capsys)
    assert code != 0 and "revoked" in out


def test_a_grant_stamped_with_another_members_name_is_wrong_grantee_box(unsigned_world, capsys):
    w = unsigned_world
    _pinned_world(w, "machine-a", "machine-a")
    assert _grant(w, capsys)[0] == 0
    env = {k: v for k, v in _stored(w)["envelope"].items() if k != "sig"}
    resigned = box_key.sign({**env, "grantee_box_id": "machine-a"}, w["home_a"])
    _as(w, "b", PEER)
    reply = suite_grant.receive_relayed_grant(resigned, peer="machine-a", home=w["home_b"])
    assert reply == {"ok": False, "reason": f"wrong_grantee_box:{box_registry.local_box_id(w['home_b'])}"}


def test_a_box_whose_key_is_in_no_signed_row_is_granted_under_the_id_it_reports(unsigned_world, capsys):
    w = unsigned_world
    b_id = box_registry.local_box_id(w["home_b"])
    machine_a = w["keys"]["machine-a"][1].split()[1]
    held = {str(w["home_a"]): {machine_a}, str(w["home_b"]): {"AAAAinNoRow"}}
    w["mp"].setattr(member_box, "_own_relay_bodies", lambda: held[os.environ["COORDINATOR_SETTINGS_HOME"]])
    replies = _pinned_world(w, "machine-a", "machine-a")
    _no_spawn(w)
    code, out = _grant(w, capsys)
    assert code == 0, out
    assert [m for m, _ in replies] == ["grant", "keypin", "grant", "grant"]
    assert replies[2][1]["reason"] == f"wrong_grantee_box:{b_id}"
    assert _stored(w)["envelope"]["grantee_box_id"] == b_id
    code, out = _check(w, capsys)
    assert code == 0 and "basis: group-em-grant" in out
    _as(w, "a", HOLDER)
    assert w["cli"].main(["group-em-revoke", w["target"]]) == 0
    capsys.readouterr()
    code, out = _check(w, capsys)
    assert code != 0 and "revoked" in out


def test_a_member_cannot_use_a_key_pinned_for_another_member(unsigned_world, capsys):
    """The tag is symmetric: gipsy holds machine-a's key, so only the proven member name tells them apart."""
    w = unsigned_world
    _pinned_world(w, "machine-a", "machine-a")
    assert _grant(w, capsys)[0] == 0
    good, a_id = _stored(w)["envelope"], w["ids"]["a"]
    box_key.pin_peer_key(a_id, base64.b64encode(box_key.ensure_key(w["home_a"])).decode(), w["home_b"])
    _relayed_file(w).unlink()
    _as(w, "b", PEER)
    for claimed in ("machine-a", a_id):
        env = box_key.sign({**{k: v for k, v in good.items() if k != "sig"}, "issuer_box_id": claimed}, w["home_a"])
        reply = suite_grant.receive_relayed_grant(env, peer="gipsy", home=w["home_b"])
        assert reply["ok"] is False and reply["reason"].startswith("bad_signature:no_pin")
        assert not _relayed_file(w).exists()


def test_a_member_cannot_revoke_another_members_grant(unsigned_world, capsys):
    w = unsigned_world
    _pinned_world(w, "machine-a", "machine-a")
    assert _grant(w, capsys)[0] == 0
    box_key.pin_peer_key("gipsy", base64.b64encode(b"g" * 32).decode(), w["home_b"])
    key = box_key._key_path(w["home_a"])
    key.write_bytes(base64.b64encode(b"g" * 32))
    env = box_key.sign(
        {
            "kind": suite_grant.REVOKE_KIND, "issuer_box_id": "machine-a", "issuer_session_id": HOLDER,
            "grantee_session_id": PEER, "grantee_box_id": "gipsy", "revoked_at": suite_grant._iso(suite_grant.time.time()),
        },
        w["home_a"],
    )
    _as(w, "b", PEER)
    out = relayed_grant_peer.receive_relayed_revoke(env, w["home_b"], "gipsy")
    assert out == {"ok": False, "reason": "issuer_mismatch"} and _relayed_file(w).is_file()


def test_a_stored_grant_stops_counting_when_its_issuer_leaves_the_membership(unsigned_world, capsys):
    w = unsigned_world
    _pinned_world(w, "machine-a", "machine-a")
    assert _grant(w, capsys)[0] == 0
    assert _check(w, capsys)[0] == 0
    _install_membership(w, None, None, only=("gipsy",))
    code, out = _check(w, capsys)
    assert code != 0 and "not_member" in out and "basis:" not in out


def test_a_grant_stored_before_the_member_was_recorded_still_checks_and_can_be_revoked(opaque_world, capsys):
    """Stored by the earlier engine: the signed opaque id on the envelope and no `issuer_member`."""
    w = opaque_world
    _pinned_world(w, "machine-a", "machine-a")
    assert _grant(w, capsys)[0] == 0
    body = _stored(w)
    assert body.pop("issuer_member") == "machine-a" and body["envelope"]["issuer_box_id"] == w["ids"]["a"]
    _relayed_file(w).write_text(json.dumps(body), encoding="utf-8")
    assert _check(w, capsys)[0] == 0
    w["mp"].setattr(member_box, "_own_relay_bodies", lambda: {w["keys"]["machine-a"][1].split()[1]})
    _as(w, "a", HOLDER)
    assert w["cli"].main(["group-em-revoke", w["target"]]) == 0
    capsys.readouterr()
    code, out = _check(w, capsys)
    assert code != 0 and "revoked" in out


@pytest.mark.parametrize("why", ["not_member", "membership_unverified"])
def test_an_unproven_peer_is_refused_even_when_the_payload_names_a_pinned_member(unsigned_world, capsys, why):
    """Nothing falls back to the payload's issuer id once a peer was given."""
    w = unsigned_world
    _pinned_world(w, "machine-a", "machine-a")
    assert _grant(w, capsys)[0] == 0
    grant = _stored(w)["envelope"]
    revoke = box_key.sign(
        {
            "kind": suite_grant.REVOKE_KIND, "issuer_box_id": "machine-a", "issuer_session_id": HOLDER,
            "grantee_session_id": PEER, "grantee_box_id": "gipsy", "revoked_at": suite_grant._iso(suite_grant.time.time()),
        },
        w["home_a"],
    )
    _as(w, "b", PEER)
    peer = "ghost"
    if why == "membership_unverified":
        peer = "machine-a"
        shutil.rmtree(member_box._membership().membership_dir(w["home_b"]))
    out = relayed_grant_peer.receive_relayed_revoke(revoke, w["home_b"], peer)
    assert out["ok"] is False and out["reason"].startswith(why) and _relayed_file(w).is_file()
    _relayed_file(w).unlink()
    out = suite_grant.receive_relayed_grant(grant, peer=peer, home=w["home_b"])
    assert out["ok"] is False and out["reason"].startswith(why) and not _relayed_file(w).exists()
