"""Behavior pins for the signed-membership library: real ssh-keygen sign/verify, tmp settings homes."""
import importlib.util
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]

pytestmark = [
    pytest.mark.complete,
    pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required"),
]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = load("unimatrix-membership")


def keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True, capture_output=True)
    return path, Path(str(path) + ".pub").read_text()


@pytest.fixture
def keys(tmp_path):
    k = tmp_path / "keys"
    k.mkdir()
    return {"signer": keygen(k / "signer"), "other": keygen(k / "other"), "relay": keygen(k / "relay")}


def member(keys, box="alpha", host="alpha.local", cidrs=("192.168.1.0/24",)):
    return {"box": box, "host": host, "user": "me", "relay_pub": keys["relay"][1].strip(), "from_cidrs": list(cidrs)}


def signed(keys, prev, change, which="signer"):
    snap = M.next_snapshot(prev, change)
    return snap, M.FakeSigner(keys[which][0], environ={}).sign(M.canonical_bytes(snap))


def test_verify_accepts_pinned_signature_with_no_signer_constructed(keys, monkeypatch):
    snap, sig = signed(keys, None, {"op": "join", "member": member(keys)})
    monkeypatch.setattr(M, "FakeSigner", None)
    monkeypatch.setattr(M, "AgentSigner", None)
    members = M.verify_snapshot(snap, sig, keys["signer"][1])
    assert [m["box"] for m in members] == ["alpha"]


def test_verify_refuses_wrong_key(keys):
    snap, sig = signed(keys, None, {"op": "join", "member": member(keys)}, which="other")
    with pytest.raises(M.MembershipError, match="does not verify"):
        M.verify_snapshot(snap, sig, keys["signer"][1])


def test_verify_refuses_tampered_snapshot(keys):
    snap, sig = signed(keys, None, {"op": "join", "member": member(keys)})
    snap["members"][0]["host"] = "evil.local"
    with pytest.raises(M.MembershipError, match="does not verify"):
        M.verify_snapshot(snap, sig, keys["signer"][1])


def test_verify_refuses_replayed_epoch_and_accepts_next(keys):
    s1, g1 = signed(keys, None, {"op": "join", "member": member(keys)})
    s2, g2 = signed(keys, s1, {"op": "join", "member": member(keys, "beta", "beta.local")})
    pin = keys["signer"][1]
    with pytest.raises(M.MembershipError, match="replay"):
        M.verify_snapshot(s1, g1, pin, held=s1)
    with pytest.raises(M.MembershipError, match="replay"):
        M.verify_snapshot(s1, g1, pin, held=s2)
    assert len(M.verify_snapshot(s2, g2, pin, held=s1)) == 2


def test_verify_refuses_prev_digest_fork(keys):
    s1, _ = signed(keys, None, {"op": "join", "member": member(keys)})
    fork_base, _ = signed(keys, None, {"op": "join", "member": member(keys, "gamma", "gamma.local")})
    s2, g2 = signed(keys, fork_base, {"op": "join", "member": member(keys, "beta", "beta.local")})
    with pytest.raises(M.MembershipError, match="fork"):
        M.verify_snapshot(s2, g2, keys["signer"][1], held=s1)


def test_verify_accepts_epoch_gap_on_signature_alone(keys):
    s1, _ = signed(keys, None, {"op": "join", "member": member(keys)})
    s2, _ = signed(keys, s1, {"op": "join", "member": member(keys, "beta", "beta.local")})
    s3, g3 = signed(keys, s2, {"op": "join", "member": member(keys, "gamma", "gamma.local")})
    assert len(M.verify_snapshot(s3, g3, keys["signer"][1], held=s1)) == 3


@pytest.mark.parametrize("host", ["192.168.1.5", "::1", "[fe80::1]", "10.0.0.1"])
def test_ip_literal_host_refused_at_build_and_verify(keys, host):
    with pytest.raises(M.MembershipError, match="IP literal"):
        M.next_snapshot(None, {"op": "join", "member": member(keys, host=host)})
    snap, sig = signed(keys, None, {"op": "join", "member": member(keys)})
    snap["members"][0]["host"] = host
    with pytest.raises(M.MembershipError, match="IP literal"):
        M.verify_snapshot(snap, sig, keys["signer"][1])


@pytest.mark.parametrize("cls", ["fake", "agent"])
def test_any_signer_refuses_when_service_token_set(keys, cls):
    calls = []
    run = lambda *a, **k: calls.append(a) or pytest.fail("signer spawned despite service token")
    env = {"OP_SERVICE_ACCOUNT_TOKEN": "ops_x"}
    s = (M.FakeSigner(keys["signer"][0], environ=env, run=run) if cls == "fake"
         else M.AgentSigner(keys["signer"][0], environ=env, run=run))
    with pytest.raises(M.MembershipError, match="OP_SERVICE_ACCOUNT_TOKEN"):
        s.sign(b"x")
    assert not calls


def test_agent_signer_passes_namespace_pin_and_socket(keys):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return subprocess.CompletedProcess(cmd, 0, b"SIG", b"")

    out = M.AgentSigner("/p/signer.pub", sock="/s/agent.sock", environ={}, run=run).sign(b"payload")
    assert out == b"SIG"
    assert seen["cmd"][:5] == ["ssh-keygen", "-Y", "sign", "-n", "unimatrix-membership"]
    assert seen["cmd"][-1] == "/p/signer.pub" and seen["env"]["SSH_AUTH_SOCK"] == "/s/agent.sock"


def test_signer_refusal_raises(keys):
    run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b"", b"agent refused")
    with pytest.raises(M.MembershipError, match="refused"):
        M.AgentSigner("/p.pub", environ={}, run=run).sign(b"x")


def test_next_snapshot_chain_and_revoke(keys):
    s1 = M.next_snapshot(None, {"op": "join", "member": member(keys), "collective": "fleet"})
    assert (s1["epoch"], s1["prev_digest"], s1["collective"]) == (1, M.GENESIS_DIGEST, "fleet")
    s2 = M.next_snapshot(s1, {"op": "join", "member": member(keys, "beta", "beta.local")})
    assert (s2["epoch"], s2["prev_digest"]) == (2, M.digest(s1))
    s3 = M.next_snapshot(s2, {"op": "revoke", "box": "alpha"})
    assert [m["box"] for m in s3["members"]] == ["beta"] and s3["epoch"] == 3
    with pytest.raises(M.MembershipError, match="already a member"):
        M.next_snapshot(s2, {"op": "join", "member": member(keys)})
    with pytest.raises(M.MembershipError, match="not a member"):
        M.next_snapshot(s2, {"op": "revoke", "box": "nobody"})


def test_canonical_bytes_independent_of_key_order(keys):
    snap = M.next_snapshot(None, {"op": "join", "member": member(keys)})
    reordered = dict(reversed(list(snap.items())))
    assert M.canonical_bytes(snap) == M.canonical_bytes(reordered)


def test_pin_written_once_and_fingerprint_matches_ssh_keygen(tmp_path, keys):
    pub = keys["signer"][1]
    fp = M.write_pin(tmp_path, pub)
    expect = subprocess.run(["ssh-keygen", "-lf", str(keys["signer"][0]) + ".pub"], capture_output=True, text=True).stdout.split()[1]
    assert fp == expect
    before = M.pin_path(tmp_path).read_text()
    with pytest.raises(M.MembershipError, match="already exists"):
        M.write_pin(tmp_path, keys["other"][1])
    assert M.pin_path(tmp_path).read_text() == before


def test_adopt_writes_logs_and_gates_epoch(tmp_path, keys):
    M.write_pin(tmp_path, keys["signer"][1])
    events = []
    note = lambda home, ev: events.append(ev)
    s1, g1 = signed(keys, None, {"op": "join", "member": member(keys)})
    M.adopt(tmp_path, s1, g1, notifier=note)
    snap, sig = M.load_snapshot(tmp_path)
    assert snap == s1 and sig == g1
    assert events == [{"kind": "join", "box": "alpha", "epoch": 1}]
    with pytest.raises(M.MembershipError, match="replay"):
        M.adopt(tmp_path, s1, g1, notifier=note)
    assert events[-1]["kind"] == "refused"
    s2, g2 = signed(keys, s1, {"op": "revoke", "box": "alpha"})
    M.adopt(tmp_path, s2, g2, notifier=note)
    assert events[-1] == {"kind": "revoke", "box": "alpha", "epoch": 2}
    assert M.load_snapshot(tmp_path)[0]["epoch"] == 2


def test_onboard_box_admits_a_box_absent_from_the_snapshot_in_one_call(tmp_path, keys):
    M.write_pin(tmp_path, keys["signer"][1])
    signer = M.FakeSigner(keys["signer"][0], environ={})
    events = []
    note = lambda home, ev: events.append(ev)
    s1, _ = M.onboard_box(tmp_path, member(keys), signer, notifier=note)
    assert s1["epoch"] == 1 and [m["box"] for m in M.verified_members(tmp_path)] == ["alpha"]
    s2, members = M.onboard_box(tmp_path, member(keys, "beta", "beta.local"), signer, notifier=note)
    assert s2["epoch"] == 2 and s2["prev_digest"] == M.digest(s1)
    assert [m["box"] for m in members] == ["alpha", "beta"]
    assert M.load_snapshot(tmp_path)[0] == s2
    assert {"kind": "join", "box": "beta", "epoch": 2} in events


def test_onboard_box_is_idempotent_updates_a_changed_record_and_refuses_a_bad_signer(tmp_path, keys):
    M.write_pin(tmp_path, keys["signer"][1])
    signer = M.FakeSigner(keys["signer"][0], environ={})
    M.onboard_box(tmp_path, member(keys), signer, notifier=lambda h, e: None)
    again, _ = M.onboard_box(tmp_path, member(keys), signer, notifier=lambda h, e: None)
    assert again["epoch"] == 1
    moved, members = M.onboard_box(tmp_path, member(keys, host="alpha2.local"), signer, notifier=lambda h, e: None)
    assert moved["epoch"] == 2 and members[0]["host"] == "alpha2.local"
    wrong = M.FakeSigner(keys["other"][0], environ={})
    with pytest.raises(M.MembershipError):
        M.onboard_box(tmp_path, member(keys, "gamma", "gamma.local"), wrong, notifier=lambda h, e: None)
    assert M.load_snapshot(tmp_path)[0]["epoch"] == 2


def test_cli_onboard_list_updates_several_members_under_one_signature(tmp_path, keys):
    real = M.FakeSigner(keys["signer"][0], environ={})

    class Counting:
        calls = 0

        def sign(self, payload):
            Counting.calls += 1
            return real.sign(payload)

    M.write_pin(tmp_path, keys["signer"][1])
    names = ("alpha", "beta", "gamma")
    for name in names:
        M.onboard_box(tmp_path, member(keys, name, f"{name}.local"), real, notifier=lambda h, e: None)
    held, _ = M.load_snapshot(tmp_path)
    rows = [{**member(keys, n, f"{n}.local"), "box_id": f"box-{i}"} for i, n in enumerate(names[:2])]
    rec = tmp_path / "rows.json"
    rec.write_text(json.dumps(rows), encoding="utf-8")
    out = io.StringIO()
    assert M.main(["onboard", str(rec)], home=tmp_path, signer=Counting(), out=out, environ={}) == 0
    assert "alpha, beta updated; epoch 4" in out.getvalue() and Counting.calls == 1
    snap, _ = M.load_snapshot(tmp_path)
    assert snap["epoch"] == held["epoch"] + 1 and snap["prev_digest"] == M.digest(held)
    assert [m.get("box_id") for m in M.verified_members(tmp_path)] == ["box-0", "box-1", None]
    assert M.main(["onboard", str(rec)], home=tmp_path, signer=Counting(), out=out, environ={}) == 0
    assert Counting.calls == 1
    for bad in ([], [rows[0], rows[0]], [member(keys, "delta", "delta.local")]):
        rec.write_text(json.dumps(bad), encoding="utf-8")
        assert M.main(["onboard", str(rec)], home=tmp_path, signer=Counting(), err=io.StringIO(), environ={}) == 1
    assert Counting.calls == 1 and M.load_snapshot(tmp_path)[0] == snap


def test_adopt_refuses_forged_snapshot_without_changing_state(tmp_path, keys):
    M.write_pin(tmp_path, keys["signer"][1])
    s1, g1 = signed(keys, None, {"op": "join", "member": member(keys)})
    M.adopt(tmp_path, s1, g1, notifier=lambda h, e: None)
    before = [(tmp_path / "unimatrix/membership" / n).read_bytes() for n in ("snapshot.json", "snapshot.sig")]
    events = []
    s2, g2 = signed(keys, s1, {"op": "join", "member": member(keys, "evil", "evil.local")}, which="other")
    with pytest.raises(M.MembershipError):
        M.adopt(tmp_path, s2, g2, notifier=lambda h, e: events.append(e))
    after = [(tmp_path / "unimatrix/membership" / n).read_bytes() for n in ("snapshot.json", "snapshot.sig")]
    assert before == after and events[0]["kind"] == "refused"


def test_verified_members_cache_skips_spawn_and_reverifies_on_change(tmp_path, keys):
    M.write_pin(tmp_path, keys["signer"][1])
    s1, g1 = signed(keys, None, {"op": "join", "member": member(keys)})
    M.adopt(tmp_path, s1, g1, notifier=lambda h, e: None)
    boom = lambda *a, **k: pytest.fail("spawned on a cached snapshot")
    assert [m["box"] for m in M.verified_members(tmp_path, run=boom)] == ["alpha"]
    d = tmp_path / "unimatrix/membership"
    (d / "verified.json").unlink()
    assert [m["box"] for m in M.verified_members(tmp_path)] == ["alpha"]
    forged = json.loads((d / "snapshot.json").read_text())
    forged["members"][0]["user"] = "root"
    (d / "snapshot.json").write_bytes(M.canonical_bytes(forged))
    with pytest.raises(M.MembershipError):
        M.verified_members(tmp_path)


def test_verified_members_empty_without_snapshot(tmp_path):
    assert M.verified_members(tmp_path) == []


def test_notify_appends_log_line_and_survives_notifier_failure(tmp_path):
    seen = []
    M.notify(tmp_path, {"kind": "join", "box": "alpha", "epoch": 3}, desktop=lambda t, m: seen.append(m))
    M.notify(tmp_path, {"kind": "revoke", "box": "alpha", "epoch": 4}, desktop=lambda t, m: 1 / 0)
    lines = (tmp_path / "unimatrix/membership/events.log").read_text().splitlines()
    assert [json.loads(ln)["kind"] for ln in lines] == ["join", "revoke"]
    assert seen == ["join alpha 3"]


def test_desktop_notify_without_notifier_is_log_only(monkeypatch):
    monkeypatch.setattr(M.shutil, "which", lambda n: None)
    assert M._desktop_notify("t", "m", run=lambda *a, **k: pytest.fail("spawned")) is False


def test_desktop_notify_on_windows_never_spawns_a_shell(monkeypatch):
    monkeypatch.setattr(M.sys, "platform", "win32")
    monkeypatch.setattr(M.shutil, "which", lambda n: "/x/" + n)
    assert M._desktop_notify("t", "m", run=lambda *a, **k: pytest.fail("spawned")) is False


def test_authorized_keys_lines_prefix_from_pin(keys):
    relay = lambda body, box: f'restrict,command="python3 relay.py --peer {box}" ssh-ed25519 {body} unimatrix'
    lines = M.authorized_keys_lines([member(keys, cidrs=["10.0.0.0/8", "192.168.1.0/24"]), member(keys, "beta", "beta.local", cidrs=[])], relay)
    body = keys["relay"][1].split()[1]
    assert lines[0] == f'from="10.0.0.0/8,192.168.1.0/24",restrict,command="python3 relay.py --peer alpha" ssh-ed25519 {body} unimatrix'
    assert lines[1].startswith('restrict,command="python3 relay.py --peer beta"')
    bad = member(keys)
    bad["from_cidrs"] = ['1.2.3.4",command="x']
    with pytest.raises(M.MembershipError, match="from_cidr"):
        M.authorized_keys_lines([bad], relay)


PAIR_A = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIpairkeyAxxxxxxxxxxxxxx"
PAIR_B = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIpairkeyBxxxxxxxxxxxxxx"


def test_relay_pubs_is_optional_validated_and_expands_to_one_line_per_distinct_key(keys):
    relay = lambda body, box: f"relay {box} {body}"
    plain = member(keys, cidrs=())
    default = plain["relay_pub"].split()[1]
    M._validate_member(plain)
    assert M.member_key_bodies(plain) == [default] and M.pair_key_for(plain, "beta") == plain["relay_pub"]
    paired = {**plain, "relay_pubs": {"beta": PAIR_A, "gamma": PAIR_B, "delta": plain["relay_pub"]}}
    M._validate_member(paired)
    assert M.member_key_bodies(paired) == [default, PAIR_A.split()[1], PAIR_B.split()[1]]
    assert M.pair_key_for(paired, "beta") == PAIR_A and M.pair_key_for(paired, "unlisted") == plain["relay_pub"]
    assert [l.split()[2] for l in M.authorized_keys_lines([paired], relay)] == M.member_key_bodies(paired)
    withfile = {**paired, "file_pub": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIfilekeybodyxxxxxxxxxxxx"}
    assert [l.split()[0] for l in M.authorized_keys_lines([withfile], relay, lambda b, x: f"file {x} {b}")] == ["relay"] * 3 + ["file"]


@pytest.mark.parametrize("bad", [
    {}, [], {"beta": "ssh-rsa AAAA"}, {"beta": 7}, {"bad box!": PAIR_A},
    {"beta": PAIR_A, "gamma": PAIR_A},
    {"beta": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIfilekeybodyxxxxxxxxxxxx"},
])
def test_relay_pubs_refuses_empty_non_ed25519_duplicate_or_file_pub_clash(keys, bad):
    base = {**member(keys, cidrs=()), "file_pub": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIfilekeybodyxxxxxxxxxxxx"}
    with pytest.raises(M.MembershipError):
        M._validate_member({**base, "relay_pubs": bad})


def test_update_replaces_relay_pubs_in_one_epoch(keys):
    s1 = M.next_snapshot(None, {"op": "join", "member": member(keys)})
    updated = {**member(keys), "relay_pubs": {"beta": PAIR_A}}
    s2 = M.next_snapshot(s1, {"op": "update", "member": updated})
    assert s2["epoch"] == s1["epoch"] + 1 and s2["prev_digest"] == M.digest(s1)
    assert s2["members"] == [updated]
    s3 = M.next_snapshot(s2, {"op": "update", "member": {**updated, "relay_pubs": {"beta": PAIR_B}}})
    assert s3["members"][0]["relay_pubs"] == {"beta": PAIR_B}


def test_update_refuses_unknown_box_noop_and_invalid_member(keys):
    s1 = M.next_snapshot(None, {"op": "join", "member": member(keys)})
    with pytest.raises(M.MembershipError, match="not a member"):
        M.next_snapshot(s1, {"op": "update", "member": member(keys, box="ghost")})
    with pytest.raises(M.MembershipError, match="no-op"):
        M.next_snapshot(s1, {"op": "update", "member": member(keys)})
    with pytest.raises(M.MembershipError):
        M.next_snapshot(s1, {"op": "update", "member": {**member(keys), "relay_pubs": {}}})
    with pytest.raises(M.MembershipError):
        M.next_snapshot(None, {"op": "update", "member": member(keys)})


def test_box_id_is_optional_validated_unique_and_resolves(keys):
    a = {**member(keys, cidrs=()), "box_id": "box-931c698e"}
    b = member(keys, box="beta", cidrs=())
    M._validate_member(a)
    for bad in ("", "bad id!", 7, None):
        with pytest.raises(M.MembershipError):
            M._validate_member({**a, "box_id": bad})
    snap = lambda ms: {"collective": "c", "epoch": 1, "prev_digest": M.GENESIS_DIGEST, "members": ms}
    M._validate_shape(snap([a, b]))
    with pytest.raises(M.MembershipError, match="duplicate box_id"):
        M._validate_shape(snap([a, {**b, "box_id": "BOX-931C698E-lan"}]))
    for box_id in ("ALPHA-lan", "Beta-lan"):
        with pytest.raises(M.MembershipError, match="collides with a member box name"):
            M._validate_shape(snap([a, {**b, "box_id": box_id}]))
    assert M.member_for_box_id([a, b], "box-931c698e") is a
    assert M.member_for_box_id([a, b], "BOX-931C698E") is a
    assert M.member_for_box_id([a, b], "beta") is b
    assert M.member_for_box_id([a, b], "box-evil") is None
    assert M.member_for_box_id([b], "box-931c698e") is None
    assert "box_id" not in M.canonical_bytes(snap([b])).decode()


@pytest.mark.parametrize("box_id", ["_opaque", "-opaque", "échange", "x" * 64])
def test_signed_snapshot_accepts_registry_box_ids(keys, box_id):
    row = {**member(keys), "box_id": box_id}
    snap, sig = signed(keys, None, {"op": "join", "member": row})
    assert M.verify_snapshot(snap, sig, keys["signer"][1]) == [row]


FOLD_SAMPLES = [
    "Alpha", "alpha.local", "ALPHA.LOCAL", "alpha-lan", "alpha.local-lan", ".local", "-lan",
    "box-931C698E", "box-931c698e.local", "box-931c698e-lan", "x.local.local", "",
]


def test_inlined_folds_equal_box_registry_fold():
    from coordinator_core.group_em import box_registry
    relay = load("unimatrix-relay")
    for name in FOLD_SAMPLES:
        assert M._fold(name) == box_registry.fold_box_id(name)
        assert relay.fold_box_id(name) == box_registry.fold_box_id(name)


def test_file_pub_is_optional_must_be_a_distinct_ed25519_key_and_gets_its_own_line(keys):
    relay = lambda body, box: f"relay {box} {body}"
    file_ = lambda body, box: f"file {box} {body}"
    plain = member(keys, cidrs=())
    M._validate_member(plain)
    withfile = {**plain, "file_pub": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIfilekeybodyxxxxxxxxxxxx"}
    M._validate_member(withfile)
    assert M.authorized_keys_lines([plain], relay, file_) == [f"relay alpha {plain['relay_pub'].split()[1]}"]
    assert [l.split()[0] for l in M.authorized_keys_lines([withfile], relay, file_)] == ["relay", "file"]
    assert M.authorized_keys_lines([withfile], relay) == [f"relay alpha {plain['relay_pub'].split()[1]}"]
    for bad in ({**plain, "file_pub": "ssh-rsa AAAA"}, {**plain, "file_pub": plain["relay_pub"]}, {**plain, "extra": "x"}):
        with pytest.raises(M.MembershipError):
            M._validate_member(bad)


def test_verify_runs_from_an_installed_copy_with_no_lib_dir(keys, tmp_path, monkeypatch):
    import sys
    installed = tmp_path / "installed"
    installed.mkdir()
    shutil.copy(BIN / "unimatrix-membership.py", installed / "unimatrix-membership.py")
    monkeypatch.setattr(sys, "path", [p for p in sys.path if Path(p or ".").resolve() != BIN / "lib"])
    monkeypatch.delitem(sys.modules, "cli_shared", raising=False)
    spec = importlib.util.spec_from_file_location("unimatrix_membership_installed", installed / "unimatrix-membership.py")
    inst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst)
    snap, sig = signed(keys, None, {"op": "join", "member": member(keys)})
    assert [m["box"] for m in inst.verify_snapshot(snap, sig, keys["signer"][1])] == ["alpha"]
    assert not (installed / "lib").exists() and "cli_shared" not in sys.modules
    with pytest.raises(inst.MembershipError, match="does not verify"):
        inst.verify_snapshot(snap, sig, keys["other"][1])


def test_desktop_notify_skips_osascript_under_ssh_or_no_notify_env(monkeypatch):
    import sys

    calls = []
    monkeypatch.setattr(M.shutil, "which", lambda cmd: "/usr/bin/osascript" if cmd == "osascript" else None)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(M.subprocess, "run", lambda *a, **k: calls.append(a))

    monkeypatch.setenv("SSH_CONNECTION", "192.168.0.1 12345 192.168.0.2 22")
    monkeypatch.delenv("COORDINATOR_NO_DESKTOP_NOTIFY", raising=False)
    assert M._desktop_notify("title", "msg", run=lambda *a, **k: calls.append(a)) is False
    assert calls == []

    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("COORDINATOR_NO_DESKTOP_NOTIFY", "1")
    assert M._desktop_notify("title", "msg", run=lambda *a, **k: calls.append(a)) is False
    assert calls == []


def test_cli_onboard_runs_onboard_box_and_refuses_unpinned_or_bad_records(tmp_path, keys):
    import io

    rec = tmp_path / "rec.json"
    rec.write_text(json.dumps(member(keys)))
    signer = M.FakeSigner(keys["signer"][0], environ={})
    err = io.StringIO()
    assert M.main(["onboard", str(rec)], home=tmp_path, signer=signer, err=err, environ={}) == 1
    assert "no signer pin" in err.getvalue() and M.load_snapshot(tmp_path)[0] is None
    M.write_pin(tmp_path, keys["signer"][1])
    out = io.StringIO()
    assert M.main(["onboard", str(rec)], home=tmp_path, signer=signer, out=out, environ={}) == 0
    assert "alpha onboarded; epoch 1" in out.getvalue()
    assert [m["box"] for m in M.verified_members(tmp_path)] == ["alpha"]
    err = io.StringIO()
    bad = io.StringIO('{"box": "x"}')
    assert M.main(["onboard", "-"], home=tmp_path, signer=signer, stdin=bad, err=err, environ={}) == 1
    assert M.load_snapshot(tmp_path)[0]["epoch"] == 1
