"""Named router delivery and exact-session replies for Vibe and Muse."""
import asyncio
import importlib.util
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import proc, protocol, transport  # noqa: E402
from _unimatrix.adapters import muse, vibe  # noqa: E402
from _unimatrix.adapters.base import HostAdapter  # noqa: E402

ROUTER_SPEC = importlib.util.spec_from_file_location("vibe_muse_router", BIN / "unimatrix-peer-router.py")
router_module = importlib.util.module_from_spec(ROUTER_SPEC)
ROUTER_SPEC.loader.exec_module(router_module)

TARGET = "5e55105a-0000-7000-8000-000000000001"
NEIGHBOR = "5e55105a-0000-7000-8000-000000000002"
ORIGIN = "claude-origin"


def _write_row(path, **row):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row), encoding="utf-8")


@pytest.fixture(params=["mistral", "muse"])
def native_roster(request, tmp_path, monkeypatch):
    vendor = request.param
    home = tmp_path / "settings"
    vibe_home = tmp_path / "vibe"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    pid = os.getpid()
    names = {}
    queues = {}
    retire = {}
    with ExitStack() as locks:
        for sid, label in ((TARGET, "target"), (NEIGHBOR, "neighbor")):
            if vendor == "mistral":
                active = vibe_home / "logs" / "session" / "active"
                _write_row(active / f"{sid}.lock.json", session_id=sid, process_id=pid)
                lock = locks.enter_context((active / f"{sid}.lock").open("a+b"))
                assert transport.lock_file(lock)
                names[sid] = f"repo-mistral-{label}"
                _write_row(home / "host-sessions" / "mistral" / f"{sid}.json",
                           provider=vendor, session_id=sid, name=names[sid])
                queues[sid] = vibe.spool_path(sid)
                retire[sid] = lock.close
            else:
                record = tmp_path / "data" / "muse" / "runtime" / "muse" / "sessions" / f"{sid}.json"
                _write_row(record, schema_version=1, session_id=sid, target_eligibility="message_capable",
                           process_generation_hint=f"pid={pid}")
                legs = home / "unimatrix" / "muse-legs"
                _write_row(legs / f"{sid}.json", session_id=sid, pid=pid, proc_start=proc.proc_start(pid),
                           native_record=str(record))
                names[sid] = f"repo-muse-{label}"
                _write_row(home / "host-sessions" / "muse" / f"{sid}.json",
                           provider=vendor, session_id=sid, name=names[sid])
                queues[sid] = legs / f"{sid}.queue"
                retire[sid] = record.unlink

        sessions = tmp_path / "roster"
        endpoints = {}
        for name in (ORIGIN, "claude-neighbor"):
            endpoints[name] = str(tmp_path / f"{name}.sock")
            _write_row(sessions / f"{name}.json", name=name, pid=pid,
                       messagingSocketPath=endpoints[name], startedAt=1)
        monkeypatch.setattr(router_module._transport(), "endpoint_exists", lambda ep: ep in endpoints.values())
        router = router_module.Router([], sessions_dir=sessions, state_dir=tmp_path / "state",
                                      endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")

        async def skip_listen(_name):
            pass

        monkeypatch.setattr(router, "_spawn_face", skip_listen)
        asyncio.run(router.refresh_discovered())
        prefix = "vibe" if vendor == "mistral" else "muse"
        assert router.peers == {
            name: {"name": name, "vendor": vendor, "target": sid, "aliases": [f"{prefix}-{sid}"]}
            for sid, name in names.items()
        }
        yield vendor, router, names, queues, retire, endpoints


def test_vibe_uses_the_mistral_vendor():
    assert "mistral" in protocol.VENDORS
    adapter = vibe.VibeAdapter()
    assert isinstance(adapter, HostAdapter) and adapter.vendor == "mistral"
    assert "muse" in protocol.VENDORS


def test_named_send_and_reply_keep_the_exact_session(native_roster, monkeypatch):
    vendor, router, names, queues, _, endpoints = native_roster
    reply_frames = []

    async def capture_frame(peer, endpoint, frame):
        reply_frames.append((peer, endpoint, frame))

    monkeypatch.setattr(router, "_deliver_as_peer", capture_frame)
    nonce = "request-for-exact-session"
    accepted = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                             "to": names[TARGET], "text": nonce}))
    assert accepted["ok"] and accepted["queued"] and accepted["msg_id"]
    assert not queues[NEIGHBOR].exists()
    if vendor == "mistral":
        (message,) = vibe.drain(TARGET)
        sender, content = message["from"], message["text"]
        assert vibe.drain(TARGET) == []
    else:
        (line,) = queues[TARGET].read_text(encoding="utf-8").splitlines()
        assert json.loads(line)["id"] == accepted["msg_id"]
        monkeypatch.setenv("MUSE_SESSION_ID", TARGET)
        monkeypatch.setenv("MUSE_THREAD_ID", TARGET)
        output = []
        muse.handle_hook({"hook_event_name": "UserPromptSubmit", "session_id": TARGET}, output.append)
        (message,) = output
        context = message["hookSpecificOutput"]["additionalContext"]
        sender, content = context.removeprefix("[unimatrix from ").split("] ", 1)
        assert not queues[TARGET].exists()
    assert sender == ORIGIN
    request_line, reply_prompt = content.split("\n\n", 1)
    assert request_line == f"[{ORIGIN}] {nonce}"
    assert reply_prompt.endswith(f" --to {ORIGIN} '<your reply>'")

    replied = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_target": TARGET, "to": sender,
                                          "text": f"echo {nonce}"}))
    assert replied["ok"] and replied["written"]
    ((reply_peer, reply_endpoint, frame),) = reply_frames
    assert (reply_peer, reply_endpoint) == (names[TARGET], endpoints[ORIGIN])
    assert replied["msg_id"] == frame["msg_id"]
    provenance = frame["provenance"]
    assert (provenance["peer"], provenance["vendor"], provenance["target"]) == (
        names[TARGET], vendor, TARGET,
    )
    _, stamped_sender, body = router_module._contract().parse_inbound(frame)
    assert stamped_sender == names[TARGET]
    assert f"[{names[TARGET]}] echo {nonce}" in body


@pytest.mark.parametrize("address", ["swift-auriga", f"muse-{TARGET}", "repo-muse-target"])
def test_a_muse_session_is_reachable_by_its_own_index_name_and_both_former_addresses(native_roster, monkeypatch, address):
    import sqlite3
    vendor, router, names, queues, _, _ = native_roster
    if vendor != "muse":
        pytest.skip("muse index naming")
    db = muse._data_home() / "muse" / "session-index.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (session_id, session_name, logged_session_name)")
    conn.execute("INSERT INTO sessions VALUES (?, NULL, 'swift-auriga')", (TARGET,))
    conn.commit()
    conn.close()
    asyncio.run(router.refresh_discovered())
    assert "swift-auriga" not in router.peers
    assert router.peers["repo-muse-target"]["target"] == TARGET
    assert "swift-auriga" in router.peers["repo-muse-target"]["aliases"]
    assert muse.sid_for_name("swift-auriga") == TARGET
    accepted = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                             "to": address, "text": "by-name"}))
    assert accepted["ok"] and accepted["queued"]
    (line,) = queues[TARGET].read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["id"] == accepted["msg_id"]
    assert not queues[NEIGHBOR].exists()


def test_the_raw_session_address_still_reaches_the_session_named_by_the_registry(native_roster):
    vendor, router, names, queues, _, _ = native_roster
    prefix = "vibe" if vendor == "mistral" else "muse"
    accepted = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                             "to": f"{prefix}-{TARGET}", "text": "by raw address"}))
    assert accepted["ok"] and accepted["queued"]
    assert queues[TARGET].exists() and not queues[NEIGHBOR].exists()


@pytest.mark.parametrize("destination", ["unknown", "stale"])
def test_unavailable_name_does_not_enqueue_to_either_session(native_roster, destination):
    _, router, names, queues, retire, _ = native_roster
    name = "unknown-peer"
    if destination == "stale":
        retire[TARGET]()
        name = names[TARGET]
        assert name in router.peers

    async def assert_refused():
        refused = await router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                          "to": name, "text": "must not arrive"})
        assert refused["ok"] is False and refused["error"]
        assert all(not queue.exists() for queue in queues.values())

    async def check_delivery():
        await assert_refused()
        if destination == "stale":
            await router.refresh_discovered()
            assert set(router.peers) == {names[NEIGHBOR]}
            await assert_refused()

    asyncio.run(check_delivery())


def _native_row(vendor, name, aliases=None, target=TARGET, **extra):
    row = {"name": name, "vendor": vendor, "target": target, **extra}
    if aliases is not None:
        row["aliases"] = aliases
    return row


@pytest.mark.parametrize("vendor", ["mistral", "muse"])
def test_a_native_row_projects_its_aliases_and_canonical_target(vendor):
    row = _native_row(vendor, "swift-auriga", ["muse-" + TARGET, "old-name"])
    short = ["muse-" + TARGET[:protocol.MUSE_ID_PREFIX_LEN]] if vendor == "muse" else []
    assert protocol.projected_addresses(row) == [TARGET, "muse-" + TARGET, "old-name", *short]
    assert protocol.projected_addresses(_native_row(vendor, "swift-auriga")) == [TARGET, *short]


@pytest.mark.parametrize("vendor", ["mistral", "muse"])
@pytest.mark.parametrize("bad", [
    {"aliases": ["fine", "bad name"]}, {"aliases": "muse-x"}, {"aliases": ["a..b"]}, {"target": "not-a-uuid"},
    {"target": TARGET.upper()}, {"target": None},
])
def test_an_invalid_native_shape_projects_nothing(vendor, bad):
    row = {**_native_row(vendor, "swift-auriga", ["fine"]), **bad}
    assert protocol.projected_addresses(row) == []


def test_a_non_native_vendor_without_the_codex_projection_still_projects_nothing():
    assert protocol.projected_addresses(_native_row("grok", "x", ["y"])) == []
    assert protocol.projected_addresses(None) == []


@pytest.mark.parametrize("vendor", ["mistral", "muse"])
def test_the_face_registration_publishes_target_and_safe_aliases(tmp_path, vendor):
    peer = _native_row(vendor, "swift-auriga", ["muse-" + TARGET, "bad name", "swift-auriga"])
    reg = router_module.Registration(peer["name"], str(tmp_path / "ep.sock"), tmp_path, vendor=vendor, peer=peer)
    assert reg.data["target"] == TARGET and reg.data["aliases"] == ["muse-" + TARGET]
    short = ["muse-" + TARGET[:protocol.MUSE_ID_PREFIX_LEN]] if vendor == "muse" else []
    assert protocol.projected_addresses(reg.data) == [TARGET, "muse-" + TARGET, *short]


@pytest.fixture
def scripted_router(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sessions = tmp_path / "roster"
    router = router_module.Router([], sessions_dir=sessions, state_dir=tmp_path / "state",
                                  endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")
    found = {"muse": [], "mistral": []}
    monkeypatch.setattr(muse, "discover_peers", lambda: [dict(p) for p in found["muse"]])
    monkeypatch.setattr(vibe.VibeAdapter, "discover_peers", lambda self: [dict(p) for p in found["mistral"]])
    spawned = []

    async def record_spawn(name):
        spawned.append(name)

    monkeypatch.setattr(router, "_spawn_face", record_spawn)
    return router, found, spawned, sessions


def test_two_sessions_with_one_name_both_stay_listed_under_free_names(scripted_router):
    router, found, _, _ = scripted_router
    raw_a, raw_b = f"muse-{TARGET}", f"muse-{NEIGHBOR}"
    found["muse"] = [_native_row("muse", "shared", [raw_a, "also-a"]),
                     _native_row("muse", "shared", [raw_b], target=NEIGHBOR)]
    asyncio.run(router.refresh_discovered())
    assert {n: p["target"] for n, p in router.peers.items()} == {"shared": TARGET, raw_b: NEIGHBOR}
    assert router.peers[raw_b].get("aliases", []) == []


def test_a_name_with_no_free_alias_is_still_skipped(scripted_router):
    router, found, _, _ = scripted_router
    found["muse"] = [_native_row("muse", "shared"), _native_row("muse", "shared", target=NEIGHBOR)]
    asyncio.run(router.refresh_discovered())
    assert {p["target"] for p in router.peers.values()} == {TARGET}


def test_a_live_claude_session_name_counts_as_taken(scripted_router):
    router, found, _, sessions = scripted_router
    _write_row(sessions / "claude-a.json", name="swift-auriga", pid=os.getpid(),
               messagingSocketPath=str(sessions / "a.sock"), startedAt=1)
    found["muse"] = [_native_row("muse", "swift-auriga", [f"muse-{TARGET}"])]
    asyncio.run(router.refresh_discovered())
    assert list(router.peers) == [f"muse-{TARGET}"]


def test_a_mirror_row_with_the_same_name_does_not_displace_a_native_session(scripted_router):
    router, found, _, sessions = scripted_router
    _write_row(sessions / "mirror.json", name="swift-auriga", pid=os.getpid(), unimatrixRemote="far",
               messagingSocketPath=str(sessions / "m.sock"), startedAt=1)
    found["muse"] = [_native_row("muse", "swift-auriga", [f"muse-{TARGET}"])]
    asyncio.run(router.refresh_discovered())
    assert list(router.peers) == ["swift-auriga"]


def test_an_alias_another_peer_holds_is_dropped_and_a_name_equal_to_a_target_is_taken(scripted_router):
    router, found, _, _ = scripted_router
    found["muse"] = [_native_row("muse", "first", ["shared-alias", "own-alias"]),
                     _native_row("muse", NEIGHBOR + "-x", ["shared-alias", "second-alias"], target=NEIGHBOR),
                     _native_row("muse", TARGET, ["third-alias"], target="5e55105a-0000-7000-8000-000000000003")]
    asyncio.run(router.refresh_discovered())
    assert router.peers["first"]["aliases"] == ["shared-alias", "own-alias"]
    assert router.peers[NEIGHBOR + "-x"]["aliases"] == ["second-alias"]
    assert "third-alias" in router.peers and TARGET not in router.peers


def test_changed_aliases_refresh_the_peer_and_its_face_without_a_respawn(scripted_router):
    router, found, spawned, _ = scripted_router
    found["muse"] = [_native_row("muse", "swift-auriga", [f"muse-{TARGET}"])]
    asyncio.run(router.refresh_discovered())
    assert spawned == ["swift-auriga"]
    written = []
    reg = SimpleNamespace(data={}, write=lambda: written.append(dict(reg.data)))
    router.faces["swift-auriga"] = SimpleNamespace(reg=reg)
    found["muse"] = [_native_row("muse", "swift-auriga", [f"muse-{TARGET}", "renamed-from"])]
    asyncio.run(router.refresh_discovered())
    assert spawned == ["swift-auriga"]
    assert router.peers["swift-auriga"]["aliases"] == [f"muse-{TARGET}", "renamed-from"]
    assert written == [{"target": TARGET, "aliases": [f"muse-{TARGET}", "renamed-from"]}]
    found["muse"] = [_native_row("muse", "swift-auriga")]
    asyncio.run(router.refresh_discovered())
    assert "aliases" not in router.peers["swift-auriga"] and written[-1]["aliases"] == []


def test_a_far_mirror_resolves_through_the_projected_alias(scripted_router, monkeypatch):
    router, _, _, sessions = scripted_router
    monkeypatch.setattr(router_module._transport(), "endpoint_exists", lambda ep: True)
    row = {"name": "swift-auriga.mac-mini", "unimatrixFarName": "swift-auriga", "vendor": "muse",
           "target": TARGET, "aliases": [f"muse-{TARGET}"], "unimatrixRemote": "mac-mini", "farPid": 7,
           "pid": os.getpid(), "messagingSocketPath": str(sessions / "m.sock"), "startedAt": 1,
           **router_module._roster().far_seen_fields()}
    _write_row(sessions / "mirror.json", **row)
    candidates, _, _ = router._fold_inputs("x")
    addresses = {address for address, _, _ in candidates}
    assert {TARGET, f"muse-{TARGET}", "swift-auriga"} <= addresses


@pytest.fixture
def roster_module(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("vibe_muse_roster", BIN / "unimatrix-roster.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(module, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(module.socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(OSError("no host")))
    return module, sessions


def _far_entry(**extra):
    return {"pid": 7, "name": "swift-auriga", "vendor": "muse", "messagingSocketPath": "/tmp/cc-socks/4242.sock",
            "pidDomain": "darwin", **extra}


def test_a_mirror_carries_target_and_aliases_and_refreshes_and_clears_them(roster_module, monkeypatch):
    roster, sessions = roster_module
    cfg = roster.parse_args(["bridge.log", "--remote", "nowhere", "--key", "k"])
    entry = _far_entry(target=TARGET, aliases=[f"muse-{TARGET}"])
    record = roster.mirror_record({"entry": entry, "key": "K"}, cfg, [], {}, None)
    assert record["target"] == TARGET and record["aliases"] == [f"muse-{TARGET}"]
    path = sessions / "60.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    changed = _far_entry(target=TARGET, aliases=[f"muse-{TARGET}", "renamed-from"])
    roster.rename_live_mirror(60, entry["messagingSocketPath"], {"entry": changed}, cfg, lambda m: None, [])
    assert json.loads(path.read_text())["aliases"] == [f"muse-{TARGET}", "renamed-from"]
    roster.rename_live_mirror(60, entry["messagingSocketPath"], {"entry": _far_entry()}, cfg, lambda m: None, [])
    after = json.loads(path.read_text())
    assert "aliases" not in after and "target" not in after


def test_a_crossed_mirror_keeps_its_target_and_aliases_untouched(roster_module):
    roster, sessions = roster_module
    cfg = roster.parse_args(["bridge.log", "--remote", "nowhere", "--key", "k"])
    entry = _far_entry(target=TARGET, aliases=["old-alias"], sessionId="sid-a")
    record = roster.mirror_record({"entry": entry, "key": "K"}, cfg, [], {}, None)
    path = sessions / "60.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    other = _far_entry(name="someone-else", target=NEIGHBOR, aliases=["other-alias"], sessionId="sid-b")
    roster.rename_live_mirror(60, entry["messagingSocketPath"], {"entry": other}, cfg, lambda m: None, [])
    after = json.loads(path.read_text())
    assert after["target"] == TARGET and after["aliases"] == ["old-alias"]
