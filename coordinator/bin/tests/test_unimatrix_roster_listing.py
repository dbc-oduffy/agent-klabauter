"""One listing predicate: ghost Codex, transport and same-box duplicate rows are unlisted; send follows the listing.

Interface pinned for the fix: `unimatrix-roster.py::listed_row(row, rows=())` answers whether a session
entry is a live peer shown once (`rows` is every session entry the listing covers, for the same-box
duplicate collapse), and `Router.resolve_send_target(name)` in `unimatrix-peer-router.py` answers
`{"ok": False, "error": <names the target>}` for a name the listing does not show.
"""
import asyncio
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
FAR_SOCK = "/tmp/cc-socks/cc-msg-086bf13a2ac11a310327603bcc2288c5.sock"
GRACE_MS = 600 * 1000


def load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = load("unimatrix-roster.py", "unimatrix_roster_listing")
    sess = tmp_path / "sessions"
    sess.mkdir()
    monkeypatch.setattr(mod, "sessions_dir", lambda: str(sess))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    mod.sess = sess
    return mod


def now_ms():
    return int(time.time() * 1000)


def mirror_row(roster, name, vendor, remote, far_sock=FAR_SOCK, **extra):
    """A bridged far-session mirror on this box: live bridge pid, live roster supervisor, far row seen just now."""
    me = os.getpid()
    row = {"name": name, "vendor": vendor, "pid": me, "procStart": roster.proc_start(me),
           "macSocketPath": far_sock, "unimatrixRemote": remote,
           "unimatrixRosterPid": me, "unimatrixRosterProcStart": roster.proc_start(me),
           **roster.far_seen_fields()}
    row.update(extra)
    return row


def local_claude_row(roster, name):
    me = os.getpid()
    return {"name": name, "vendor": "claude", "pid": me, "procStart": roster.proc_start(me),
            "messagingSocketPath": f"/tmp/cc-socks/{name}.sock", "startedAt": now_ms()}


def test_far_codex_row_from_a_box_reporting_no_holder_is_unlisted_past_grace(roster) -> None:
    old = now_ms() - 2 * GRACE_MS
    ghost = mirror_row(roster, "codex-agent-klabauter.machine-b", "codex", "me@machine-b", startedAt=old)
    assert "codexHolder" not in ghost
    assert not roster.listed_row(ghost, [ghost])


def test_far_codex_row_is_listed_while_fresh_or_while_its_holder_is_live(roster) -> None:
    fresh = mirror_row(roster, "codex-example-retrieval-repo.machine-b", "codex", "me@machine-b", startedAt=now_ms())
    held = mirror_row(roster, "codex-example-game-workbench-repo.machine-b", "codex", "me@machine-b",
                      startedAt=now_ms() - 2 * GRACE_MS, codexHolder="live")
    assert roster.listed_row(fresh, [fresh])
    assert roster.listed_row(held, [held])


@pytest.mark.parametrize("holder", ["dead", "unknown"])
def test_far_codex_row_with_a_dead_or_unproven_holder_is_unlisted_past_grace(roster, holder) -> None:
    ghost = mirror_row(roster, "codex-example-retrieval-repo.macmini", "codex", "me@macmini",
                       startedAt=now_ms() - 2 * GRACE_MS, codexHolder=holder)
    assert not roster.listed_row(ghost, [ghost])


def test_transport_vendor_row_is_never_listed(roster) -> None:
    me = os.getpid()
    face = {"name": "unimatrix-transport-on-machine-b", "vendor": "transport", "unimatrixTransport": True,
            "pid": me, "procStart": roster.proc_start(me), "messagingSocketPath": "/tmp/cc-socks/t.sock",
            "startedAt": now_ms()}
    assert not roster.listed_row(face, [face])


def test_one_far_session_under_two_aliases_of_one_box_is_listed_once(roster) -> None:
    low = mirror_row(roster, "x.Machine-b.local", "claude", "me@Machine-b.local")
    high = mirror_row(roster, "x.machine-b", "claude", "me@machine-b")
    rows = [high, low]
    assert [r["unimatrixRemote"] for r in rows if roster.listed_row(r, rows)] == ["me@Machine-b.local"]


def test_same_far_socket_on_another_box_and_other_sessions_of_one_box_stay_listed(roster) -> None:
    a = mirror_row(roster, "x.machine-b", "claude", "me@machine-b")
    other_box = mirror_row(roster, "x.macmini", "claude", "me@macmini")
    other_sock = mirror_row(roster, "y.Machine-b.local", "claude", "me@Machine-b.local",
                            far_sock="/tmp/cc-socks/cc-msg-ffffffffffffffffffffffffffffffff.sock")
    rows = [a, other_box, other_sock]
    assert all(roster.listed_row(r, rows) for r in rows)


def test_a_live_claude_row_is_listed_once_beside_other_rows(roster) -> None:
    mine = local_claude_row(roster, "group-em-54")
    peer = mirror_row(roster, "example-retrieval-repo.machine-b", "claude", "me@machine-b")
    ghost = mirror_row(roster, "codex-example-retrieval-repo.macmini", "codex", "me@macmini",
                       startedAt=now_ms() - 2 * GRACE_MS)
    rows = [mine, peer, ghost]
    assert [r["name"] for r in rows if roster.listed_row(r, rows)] == ["group-em-54", "example-retrieval-repo.machine-b"]


@pytest.mark.skipif(os.name == "nt", reason="argv witness is read from a posix child")
def test_registration_on_a_reused_pid_is_unlisted_and_the_real_session_pid_stays_listed(roster, tmp_path) -> None:
    import subprocess
    import sys
    sock = tmp_path / "cc.sock"
    sock.write_text("")
    base = {"vendor": "claude", "sessionId": "0b0b0b0b-1111-4222-8333-444444444444",
            "messagingSocketPath": str(sock), "startedAt": now_ms()}
    reused = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    real = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "claude"])
    try:
        time.sleep(0.3)
        ghost = {**base, "name": "agent-klabauter-a5", "pid": reused.pid}
        live = {**base, "name": "agent-klabauter-a6", "pid": real.pid}
        assert not roster.listed_row(ghost, [ghost])
        assert roster.listed_row(live, [live])
        os.unlink(sock)
        assert not roster.listed_row(live, [live])
    finally:
        reused.kill()
        real.kill()
        reused.wait()
        real.wait()


def agy_face(roster, tmp_path: Path, monkeypatch, **leg_fields) -> dict:
    """A router-owned agy face whose peers.json row and leg record sit under the settings home."""
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    base = tmp_path / "home" / "unimatrix"
    (base / "agy-legs").mkdir(parents=True)
    name = "agy-conv-1"
    (base / "peers.json").write_text(json.dumps([{"name": name, "vendor": "agy", "target": "conv-1"}]))
    (base / "agy-legs" / "conv-1.json").write_text(json.dumps({"conversation": "conv-1", **leg_fields}))
    me = os.getpid()
    return {"name": name, "vendor": "agy", "pid": me, "procStart": roster.proc_start(me), "unimatrixRouterPid": me,
            "messagingSocketPath": "/tmp/cc-socks/agy.sock", "startedAt": now_ms()}


@pytest.mark.parametrize("fields", [
    {"agy_pid": 2 ** 22 + 12345},
    {"agy_pid": None, "startedAt": now_ms() - 2 * GRACE_MS},
])
def test_agy_face_with_no_live_agy_session_is_unlisted(roster, tmp_path, monkeypatch, fields) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, **fields)
    assert not roster.entry_listed(face)


def test_agy_face_is_listed_while_its_agy_process_lives(roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, agy_pid=os.getpid())
    assert roster.entry_listed(face)


def _agy_base(tmp_path: Path) -> Path:
    return tmp_path / "home" / "unimatrix"


def test_agy_face_with_a_pid_less_spooled_pending_record_is_unlisted(roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, mode="pending", spooled=True)
    assert not roster.entry_listed(face)
    face["leg_mode"] = "pending"
    assert not roster.entry_listed(face)


def test_agy_face_with_no_leg_record_is_unlisted(roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, agy_pid=os.getpid())
    (_agy_base(tmp_path) / "agy-legs" / "conv-1.json").unlink()
    assert not roster.entry_listed(face)


@pytest.mark.parametrize("rows", [
    [],
    [{"name": "someone-else", "vendor": "agy", "target": "conv-1"}],
    [{"name": "agy-conv-1", "vendor": "agy"}],
    [{"name": "agy-conv-1", "vendor": "agy", "target": ""}],
    [{"name": "agy-conv-1", "vendor": "agy", "target": "../conv-1"}],
])
def test_agy_face_whose_peers_row_names_no_usable_conversation_is_unlisted(
        roster, tmp_path, monkeypatch, rows) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, agy_pid=os.getpid())
    (_agy_base(tmp_path) / "peers.json").write_text(json.dumps(rows))
    assert not roster.entry_listed(face)


def test_agy_face_with_no_peers_file_is_unlisted(roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, agy_pid=os.getpid())
    (_agy_base(tmp_path) / "peers.json").unlink()
    assert not roster.entry_listed(face)


def test_agy_face_with_an_unreadable_peers_file_stays_listed(roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, agy_pid=os.getpid())
    (_agy_base(tmp_path) / "peers.json").write_text("{not json")
    assert roster.entry_listed(face)


def test_agy_face_served_by_a_router_started_pending_leg_stays_listed(roster, tmp_path, monkeypatch) -> None:
    me = os.getpid()
    face = agy_face(roster, tmp_path, monkeypatch, mode="pending", pid=me, procStart=roster.proc_start(me),
                    startedAt=now_ms() - 2 * GRACE_MS)
    assert roster.entry_listed(face)


def test_agy_face_whose_router_started_pending_leg_is_dead_is_unlisted(roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, mode="pending", pid=2 ** 22 + 12345, procStart="gone",
                    startedAt=now_ms() - 2 * GRACE_MS)
    assert not roster.entry_listed(face)


def test_agy_row_without_a_router_pid_or_a_mirror_is_never_judged_by_the_leg_record(
        roster, tmp_path, monkeypatch) -> None:
    face = agy_face(roster, tmp_path, monkeypatch, mode="pending", spooled=True)
    mirror = {**face, "unimatrixMirror": True}
    bare = {k: v for k, v in face.items() if k != "unimatrixRouterPid"}
    assert roster.entry_listed(mirror) and roster.entry_listed(bare)


def test_a_dead_pid_row_is_unlisted(roster) -> None:
    row = local_claude_row(roster, "gone")
    row["pid"], row["procStart"] = 2 ** 22 + 12345, "gone"
    assert not roster.listed_row(row, [row])


@pytest.fixture
def router(tmp_path: Path):
    pr = load("unimatrix-peer-router.py", "unimatrix_peer_router_listing")
    base = tmp_path / "router"
    for sub in ("sessions", "state", "eps"):
        (base / sub).mkdir(parents=True)
    r = pr.Router([], sessions_dir=base / "sessions", state_dir=base / "state",
                  endpoint_dir=base / "eps", adapters={"codex": None, "agy": None})
    r.pr = pr
    return r


def put_session(router, row) -> None:
    (Path(router.sessions_dir) / f"{row['name']}.json").write_text(json.dumps(row), encoding="utf-8")


def test_router_list_omits_transport_mirrors(router, roster, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(router, "mirror_stale_dir", str(tmp_path / "stale"))
    cases = [
        {"name": "unimatrix-transport-test"},
        {"unimatrixMirrorName": "unimatrix-transport-test"},
        {"sessionId": "peer-unimatrix-transport-test"},
        {"session_id": "peer-unimatrix-transport-test"},
        {"vendor": "transport"},
        {"unimatrixTransport": True},
        {},
    ]
    for index, fields in enumerate(cases):
        endpoint = tmp_path / f"near-{index}.sock"
        endpoint.touch()
        row = mirror_row(roster, f"candidate-{index}", "claude", "farbox",
                         far_sock=str(tmp_path / f"far-{index}.sock"),
                         messagingSocketPath=str(endpoint))
        put_session(router, {**row, **fields})

    response = asyncio.run(router._dispatch({"op": "list"}))
    assert response["ok"]
    assert response["reachable"] == ["candidate-6"]
    assert response["sessions"] == ["candidate-6"]
    assert set(response["details"]) == {"candidate-6"}
    contract = router.pr._contract()
    expected_agent = contract.agent_row(row, contract.local_box())
    assert [agent["name"] for agent in response["agents"]] == [expected_agent["name"]]


def test_send_to_a_ghost_or_unknown_name_fails_naming_it_and_a_listed_name_resolves(router, roster) -> None:
    me = os.getpid()
    live = local_claude_row(roster, "group-em-54")
    ghost = mirror_row(roster, "codex-agent-klabauter.machine-b", "codex", "me@machine-b",
                       startedAt=now_ms() - 2 * GRACE_MS, farPid=me, box="farbox",
                       pidDomain=roster.pid_domain(), messagingSocketPath="/tmp/cc-socks/ghost.sock")
    put_session(router, live)
    put_session(router, ghost)
    ok = router.resolve_send_target("group-em-54")
    assert ok["ok"] is True and ok["endpoint"] == live["messagingSocketPath"]
    for dead in (ghost["name"], "never-existed"):
        refused = router.resolve_send_target(dead)
        assert refused["ok"] is False and dead in refused["error"]


def test_listed_row_refuses_a_stampless_mistral_mirror_and_keeps_other_vendors():
    ro = load("unimatrix-roster.py", "listing_mistral_roster")
    base = {"pid": os.getpid(), "name": "m", "unimatrixMirror": True, "unimatrixClient": "far-relay"}
    assert ro._contract().origin_unverified({**base, "vendor": "mistral"}) is True
    assert ro._contract().origin_unverified({**base, "vendor": "claude"}) is False
    assert ro._contract().origin_unverified({**base, "vendor": "mistral", "unimatrixFarLiveAt": time.time()}) is False


def _codex_router(tmp_path, monkeypatch, rows):
    """A Router over `rows` whose Codex threads all read as sendable roots with live holders."""
    pr = load("unimatrix-peer-router.py", "unimatrix_peer_router_em_rows")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(pr, "codex_thread_metadata",
                        lambda *_: {r["target"]: {"source": "cli", "thread_source": "user"} for r in rows})
    monkeypatch.setattr(pr._liveness(), "codex_holders_live", lambda peers: {n: True for n in peers})
    base = tmp_path / "router"
    for sub in ("sessions", "state", "eps", "locks"):
        (base / sub).mkdir(parents=True)
    r = pr.Router(rows, sessions_dir=base / "sessions", state_dir=base / "state", endpoint_dir=base / "eps",
                  codex_locks_dir=base / "locks", adapters={"codex": None, "agy": None})
    r.codex_subagent_root = lambda ident: None
    r.pr = pr
    return r


def _em(name, target):
    return {"name": name, "vendor": "codex", "target": target, "role": "em"}


def _agent(name, target):
    return {"name": name, "vendor": "codex", "target": target, "role": "agent"}


def test_a_role_agent_row_is_absent_from_the_list_and_a_send_to_it_is_refused(tmp_path, monkeypatch) -> None:
    r = _codex_router(tmp_path, monkeypatch, [_em("em-face", "t1"), _agent("sub-face", "t2")])
    assert sorted(r.peers) == ["em-face"]
    assert r.pick_peer("sub-face") is None and r.pick_peer("t2") is None
    assert r.pick_peer("em-face") == "em-face"
    refused = asyncio.run(r._dispatch({"op": "send", "to": "sub-face", "as": "cli", "text": "hi"}))
    assert refused["ok"] is False


def test_a_non_em_row_already_in_memory_is_neither_ready_listed_nor_addressable(tmp_path, monkeypatch) -> None:
    r = _codex_router(tmp_path, monkeypatch, [_em("em-face", "t1")])
    r.peers["sub-face"] = _agent("sub-face", "t2")
    assert r.peer_readiness() == {"em-face": True}
    names = [row["name"] for row in r.roster_rows("cli", r.peer_readiness())[1]]
    assert "em-face" in names and "sub-face" not in names
    assert r.pick_peer("sub-face") is None and r.pick_peer("t2") is None


def test_is_em_row_applies_the_legacy_rule_to_a_role_less_row(tmp_path, monkeypatch) -> None:
    r = _codex_router(tmp_path, monkeypatch, [])
    legacy = {"name": "old", "vendor": "codex", "target": "t9"}
    assert r.pr._is_em_row(_em("a", "t1")) and not r.pr._is_em_row(_agent("b", "t2"))
    assert not r.pr._is_em_row(legacy) and r.pr._is_em_row(legacy, legacy=False)
    record = tmp_path / "home" / "host-sessions" / "codex"
    record.mkdir(parents=True)
    (record / "t9.json").write_text(json.dumps({"role": "em"}), encoding="utf-8")
    assert r.pr._is_em_row(legacy)
    (record / "t9.json").write_text(json.dumps({"role": "em", "agent_id": "a1"}), encoding="utf-8")
    assert not r.pr._is_em_row(legacy)
