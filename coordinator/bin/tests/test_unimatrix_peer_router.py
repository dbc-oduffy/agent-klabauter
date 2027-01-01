"""Behavior pins for the unimatrix per-box peer router (real faces, fake adapters)."""
import asyncio
import importlib.util
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import threading
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

pytestmark = [pytest.mark.complete]


def portable(fn):
    """Marks a socket-free pin that also runs on Windows."""
    fn._portable = True
    return fn


@pytest.fixture(autouse=True)
def _unix_sockets_only(request):
    """Every pin but the socket-free v2 routing ones needs unix sockets."""
    if os.name == "nt" and not getattr(request.function, "_portable", False):
        pytest.skip("unix sockets")


class _AnyRoot(dict):
    """State-DB stand-in in which every thread id is a sendable CLI root."""

    def get(self, key, default=None):
        return ROOT_ROW

    def __contains__(self, key):
        return True

    def __getitem__(self, key):
        return ROOT_ROW


def bind_codex(settings, monkeypatch, *targets):
    """Write the engine address binding discovery requires for each Codex thread; returns target -> name."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    directory = Path(settings) / "host-sessions" / "codex"
    directory.mkdir(parents=True, exist_ok=True)
    names = {}
    for n, target in enumerate(targets, 1):
        names[target] = f"w-codex-box-{n}"
        (directory / f"{target}.json").write_text(json.dumps({
            "schema_version": 1, "provider": "codex", "session_id": target, "address_version": 1,
            "name": names[target], "box": socket.gethostname()}), encoding="utf-8")
    return names


@pytest.fixture(autouse=True)
def _codex_state_db_reads_every_thread_as_a_root(monkeypatch):
    """Never read the box's real Codex state DB; tests needing other rows re-patch it."""
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: _AnyRoot())


@pytest.fixture
def dirs(tmp_path):
    for sub in ("sessions", "eps", "state"):
        (tmp_path / sub).mkdir()
    return tmp_path


@pytest.fixture(autouse=True)
def _isolated_mirror_markers(tmp_path, monkeypatch):
    # The class default reads the box's live /tmp/cc-socks; real markers there leak foreign rows into every roster.
    monkeypatch.setattr(pr.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))


@pytest.fixture(autouse=True)
def _isolated_vibe_home(tmp_path, monkeypatch):
    # trap: the real VIBE_HOME's live-session registry leaks every live fleet session on the box into
    # default-adapter discovery and into spawned send CLIs; an empty registry is the quiet-box baseline.
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe-home"))


@pytest.fixture
def box():
    d = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp"))  # AF_UNIX path limit
    (d / "sessions").mkdir()
    (d / "eps").mkdir()
    (d / "state").mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


class FakeSender:
    """A Claude-session stand-in: a unix socket that records every frame written to it."""

    def __init__(self, path):
        self.path = path
        self.frames = []
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(path)
        self.srv.listen(8)
        self.srv.settimeout(0.2)
        self.stop = False
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def run(self):
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            buf = b""
            while True:
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
            c.close()
            for line in buf.splitlines():
                self.frames.append(json.loads(line))

    def close(self):
        self.stop = True
        self.t.join(2)
        self.srv.close()

    def contents(self):
        return [f["message"]["content"] for f in self.frames]


def frame_to(box_dir, from_ep, from_name, text):
    return pr._contract().build_frame(from_ep, from_name, text)


def post_frame(endpoint, frame, sessions_dir=None):
    data = (json.dumps(frame) + "\n").encode()
    sdir = sessions_dir or (Path(endpoint).parent.parent / "sessions")
    if sdir.is_dir():
        data = pr._roster().authenticated_data(endpoint, data, sdir)
    s = socket.socket(socket.AF_UNIX)
    s.connect(endpoint)
    s.sendall(data)
    s.close()


async def until(pred, timeout=10):
    for _ in range(int(timeout / 0.05)):
        if pred():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


THR_1 = "01a1b6aa-0000-7000-8000-000000000001"
THR_2 = "01a1b6aa-0000-7000-8000-000000000003"
PEERS = [{"name": "codex-a", "vendor": "codex", "target": THR_1, "codexPid": os.getpid()},
         {"name": "agy-a", "vendor": "agy", "target": "conv-1"}]


def make_router(box, adapters, peers=PEERS):
    return pr.Router(peers, sessions_dir=box / "sessions", state_dir=box / "state",
                     endpoint_dir=box / "eps", adapters=adapters)


def run(coro):
    return asyncio.run(coro)


def _native_inbound_after_ack(router, peer, frame):
    """Dispatch a native-vendor inbound, drain the after-ack turn, return (ack, TURN-FAILED-AFTER-ACK log rows)."""
    failed = []
    router.log = lambda *a: failed.append(a) if a and a[0] == "TURN-FAILED-AFTER-ACK" else None

    async def go():
        ack = await router._dispatch({"op": "inbound", "peer": peer, "frame": frame})
        while router.tasks:
            await asyncio.gather(*list(router.tasks))
        return ack

    return run(go()), failed


def echo_adapters(log=None):
    async def codex(peer, text):
        if log is not None:
            log.append((peer["name"], text))
        return f"codex saw: {text}"

    async def agy(peer, text):
        if log is not None:
            log.append((peer["name"], text))
        return f"agy saw: {text}"
    return {"codex": codex, "agy": agy}


def test_registers_one_entry_per_peer_with_private_key_and_harness_shape(box):
    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            entries = [json.loads(p.read_text()) for p in (box / "sessions").glob("*.json")]
            assert sorted(e["name"] for e in entries) == ["agy-a", "codex-a"]
            assert {e["pid"] for e in entries} == {os.getpid()}
            for e in entries:
                assert "version" not in e
                assert e["pidDomain"] == pr._roster().pid_domain()
                assert e["pidDomain"] != "darwin" or os.uname().sysname == "Darwin"
                assert e["procStart"] == pr._roster().proc_start(e["pid"])
                key = box / "sessions" / pr._roster().key_name(e["pid"], e["messagingSocketPath"])
                assert stat.S_IMODE(key.stat().st_mode) == 0o600
                assert stat.S_IMODE(os.stat(e["messagingSocketPath"]).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(r.ctl).st_mode) == 0o600
        finally:
            await r.stop()
    run(go())


@pytest.mark.parametrize("count", [1, 50])
def test_native_routes_share_one_process_with_independent_credentials(box, count, monkeypatch):
    import psutil

    async def go():
        peers = [dict(PEERS[0])]
        for index in range(1, count):
            vendor = "agy" if index % 2 else "grok"
            peers.append({"name": f"{vendor}-{index}", "vendor": vendor, "target": f"root-{index}"})
        log = []
        adapters = echo_adapters(log)
        adapters["grok"] = adapters["agy"]
        router = make_router(box, adapters, peers)
        sender = FakeSender(str(box / "sender.sock"))
        process = psutil.Process()
        original = process.children()
        fd_count = process.num_fds()
        cpu = time.process_time()
        monkeypatch.setattr(pr._roster(), "spawn", lambda *a, **kw: pytest.fail("native face spawned a child"))
        try:
            await router.start()
            elapsed = 1000 * (time.process_time() - cpu)
            assert process.children() == original
            assert set(router.faces) == {peer["name"] for peer in peers}
            registrations = [face.reg for face in router.faces.values()]
            assert {reg.pid for reg in registrations} == {os.getpid()}
            assert len({reg.entry for reg in registrations}) == count
            assert len({reg.token for reg in registrations}) == count
            print(f"routes={count} children_added=0 fds_added={process.num_fds() - fd_count} "
                  f"start_process_ms={elapsed:.2f}")
            for peer in peers:
                post_frame(router.endpoint_of(peer["name"]), frame_to(box, sender.path, "em", peer["target"]))
            await until(lambda: len(sender.frames) == count - 1 and len(log) == count)
            assert {frame["from_name"] for frame in sender.frames} == set(router.faces) - {peers[0]["name"]}
            assert {name for name, text in log} == set(router.faces)
            if count > 1:
                face = registrations[0]
                prefix = (json.dumps({"type": "auth", "token": registrations[1].token}) + "\n").encode()
                denied = await asyncio.to_thread(pr.request_line, face.endpoint,
                                                {"op": "rotate", "grace_s": 0}, 2, prefix)
                assert not denied["ok"] and "auth" in denied["error"]
        finally:
            sender.close()
            await router.stop()
        assert list((box / "sessions").iterdir()) == []
    run(go())


def test_native_face_repair_preserves_a_replacement_listener(box):
    async def go():
        router = make_router(box, echo_adapters())
        await router.start()
        name = "codex-a"
        previous = router.faces[name].reg
        endpoint = previous.endpoint
        os.unlink(endpoint)
        replacement = FakeSender(endpoint)
        try:
            await router._repair_faces()
            assert name not in router.faces
            assert os.path.exists(endpoint) and not os.path.exists(previous.entry)
            assert router.faces["agy-a"].poll() is None
            post_frame(endpoint, {"probe": "replacement"})
            await until(lambda: replacement.frames == [{"probe": "replacement"}])
            replacement.close()
            os.unlink(endpoint)
            await router._repair_faces()
            restored = router.faces[name].reg
            assert restored.entry == previous.entry and not restored.accepts(previous.token)
        finally:
            if not replacement.stop:
                replacement.close()
            await router.stop()
    run(go())


def test_two_senders_two_peers_reply_labelled_to_each_sender(box):
    async def go():
        log = []
        r = make_router(box, echo_adapters(log))
        s1 = FakeSender(str(box / "s1.sock"))
        s2 = FakeSender(str(box / "s2.sock"))
        await r.start()
        try:
            for sender, name in ((s1, "em-one"), (s2, "em-two")):
                for peer in ("codex-a", "agy-a"):
                    post_frame(r.endpoint_of(peer), frame_to(box, sender.path, name, f"q-{name}-{peer}"))
            await until(lambda: len(s1.frames) == 1 and len(s2.frames) == 1 and len(log) == 4)
            await asyncio.sleep(0.3)
            for sender, name in ((s1, "em-one"), (s2, "em-two")):
                assert len(sender.frames) == 1
                contents = " ".join(sender.contents())
                assert "[reply] agy-a: " in contents and f"q-{name}-agy-a" in contents
                assert "[reply] codex-a: " not in contents
                for f in sender.frames:
                    assert f["provenance"]["vendor"] == "agy"
                    assert f["from"] == f"uds:{r.endpoint_of(f['provenance']['peer'])}"
            seen = " ".join(t for _, t in log)
            assert "[em-one] q-em-one-codex-a" in seen
            assert "From agent em-one, not the PM. " in seen
            assert "Reply to them with:" in seen
        finally:
            s1.close()
            s2.close()
            await r.stop()
    run(go())


def test_concurrent_turns_on_one_peer_serialise(box):
    state = {"active": 0, "max": 0, "calls": 0}

    async def slow(peer, text):
        state["active"] += 1
        state["calls"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.15)
        state["active"] -= 1
        return "done"

    async def go():
        r = make_router(box, {"codex": slow, "agy": slow})
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            for i in range(3):
                post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", f"m{i}"))
            await until(lambda: state["calls"] == 3 and state["active"] == 0)
            assert state["max"] == 1 and s.frames == []
        finally:
            s.close()
            await r.stop()
    run(go())


def test_different_peers_run_concurrently(box):
    state = {"active": 0, "max": 0}

    async def slow(peer, text):
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.3)
        state["active"] -= 1
        return "ok"

    async def go():
        r = make_router(box, {"codex": slow, "agy": slow})
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "x"))
            post_frame(r.endpoint_of("agy-a"), frame_to(box, s.path, "em", "y"))
            await until(lambda: state["max"] == 2)
            await until(lambda: state["active"] == 0)
        finally:
            s.close()
            await r.stop()
    run(go())


def test_adapter_failure_replies_not_handed_off_to_sender(box):
    async def boom(peer, text):
        raise RuntimeError("socket gone")

    async def go():
        r = make_router(box, {"codex": boom, "agy": boom})
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            post_frame(r.endpoint_of("agy-a"), frame_to(box, s.path, "em", "hi"))
            await until(lambda: len(s.frames) == 1)
            assert "[reply] agy-a: not handed off: socket gone" in s.contents()[0]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_peer_to_peer_send_to_codex_returns_no_reply_on_the_connection(box):
    async def go():
        log = []
        r = make_router(box, echo_adapters(log))
        await r.start()
        try:
            resp = await asyncio.to_thread(pr.request_line, r.ctl,
                                           {"op": "send", "as": "agy-a", "to": "codex-a", "text": "ping"})
            assert resp["ok"] is True
            assert "reply" not in resp
            assert "codex saw" not in json.dumps(resp)
            assert "[agy-a] ping" in log[0][1]
            bad = await asyncio.to_thread(pr.request_line, r.ctl, {"op": "send", "to": "nobody", "text": "x"})
            assert bad["ok"] is False and bad["peers"] == ["agy-a", "codex-a"]
        finally:
            await r.stop()
    run(go())


@pytest.mark.parametrize("status", ["written", "queued"])
def test_peer_to_agy_send_delivers_without_waiting_for_final_reply(box, status):
    async def go():
        seen = []

        async def agy(peer, text):
            seen.append((peer.get("deliver_only"), text))
            if peer.get("deliver_only"):
                return {status: True, "msg_id": "agy-msg-1"}
            return "full reply"

        async def codex(peer, text):
            return "codex reply"

        r = make_router(box, {"agy": agy, "codex": codex})
        await r.start()
        try:
            resp = await asyncio.to_thread(pr.request_line, r.ctl,
                                           {"op": "send", "as": "codex-a", "to": "agy-a", "text": "ping"})
            assert resp == {"ok": True, status: True, "msg_id": "agy-msg-1"}
            cli_resp = await asyncio.to_thread(pr.request_line, r.ctl,
                                               {"op": "send", "as": "cli", "to": "agy-a", "text": "cli ping"})
            assert cli_resp["ok"] is True and cli_resp["reply"] == "[agy-a] full reply"
            assert [flag for flag, _ in seen] == [True, None]
        finally:
            await r.stop()
    run(go())


def test_frame_from_a_registered_peer_gets_no_reply_back(box):
    async def go():
        log = []
        r = make_router(box, echo_adapters(log))
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            post_frame(r.endpoint_of("codex-a"), frame_to(box, r.endpoint_of("agy-a"), "agy-a", "from agy"))
            await until(lambda: len(log) == 1)
            post_frame(r.endpoint_of("agy-a"), frame_to(box, s.path, "em", "from claude"))
            await until(lambda: len(s.frames) == 1)
            assert len(log) == 2  # the peer-origin frame ran a turn but produced no echo loop
        finally:
            s.close()
            await r.stop()
    run(go())


def test_inbound_queued_agy_does_not_route_a_receipt_as_a_reply(box, monkeypatch):
    async def agy(peer, text):
        return {"queued": True, "msg_id": "pending-1"}

    async def go():
        router = make_router(box, {"agy": agy})
        events = []
        monkeypatch.setattr(router, "log", lambda *args: events.append(args))
        monkeypatch.setattr(router, "_deliver_as_peer", lambda *args: pytest.fail("routed queue receipt"))
        await router.start()
        try:
            await router.handle_inbound("agy-a", frame_to(box, str(box / "outside.sock"), "claude", "ping"))
            assert ("PENDING-QUEUED", "agy-a", "pending-1") in events
        finally:
            await router.stop()
    run(go())


def test_stop_leaves_no_entry_key_or_endpoint(box):
    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        assert list((box / "sessions").iterdir())
        await r.stop()
    run(go())
    assert list((box / "sessions").iterdir()) == []
    assert list((box / "eps").iterdir()) == []


def test_failed_start_cleans_up_partial_registration(box, monkeypatch):
    async def go():
        r = make_router(box, echo_adapters())
        write = pr.Registration.write

        def fail_second(reg):
            write(reg)
            if reg.data["name"] == "agy-a":
                raise OSError("registration failed")

        monkeypatch.setattr(pr.Registration, "write", fail_second)
        with pytest.raises(OSError, match="registration failed"):
            await r.start()
    run(go())
    assert list((box / "sessions").iterdir()) == []
    assert list((box / "eps").iterdir()) == []


def test_default_invocation_reads_settings_home_peers_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert pr.default_peers_file() == tmp_path / "unimatrix" / "peers.json"
    (tmp_path / "unimatrix").mkdir()
    (tmp_path / "unimatrix" / "peers.json").write_text("{not json")
    assert pr.main([]) == 2  # a malformed peers.json refuses with a message, serves nothing
    assert str(tmp_path / "unimatrix" / "peers.json") in capsys.readouterr().err


@pytest.fixture(autouse=True)
def _agy_state_under_tmp(tmp_path, monkeypatch):
    """No agy session probe reads the box's real presence dir or settings home."""
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


class _SpawnedLauncher:
    def wait(self):
        return 0


@pytest.fixture(autouse=True)
def pending_leg_spawns(monkeypatch):
    """Every launcher argv the router would spawn; no test starts a real leg."""
    argvs = []
    monkeypatch.setattr(pr._roster(), "spawn", lambda argv, **kw: argvs.append(argv) or _SpawnedLauncher())
    return argvs


def _start_request(argv):
    return json.loads(argv[argv.index("--request") + 1])


def write_leg(legs, conv, pid=None, proc_start="stamp", **extra):
    legs.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() if pid is None else pid
    rec = {"pid": pid, "conversation": conv, "endpoint": "x", "ls_address": "y", "agy_pid": os.getpid(), **extra}
    if proc_start == "stamp":
        try:
            rec["procStart"] = pr._roster().proc_start(pid)
        except (OSError, subprocess.CalledProcessError):  # a dead pid: no stamp to record
            pass
    elif proc_start is not None:
        rec["procStart"] = proc_start
    (legs / f"{conv}.json").write_text(json.dumps(rec))


def _leg_listeners_exist(box, monkeypatch, *convs):
    """POSIX readiness of an agy peer is `os.path.exists(leg_endpoint(target))`: point the endpoint at `box` and create it for `convs`."""
    m = pr._sibling("unimatrix-peer-agy.py", "unimatrix_peer_agy_ready")
    monkeypatch.setattr(m, "leg_endpoint", lambda conv, platform=None: str(box / f"agyleg-{conv}"))
    for conv in convs:
        (box / f"agyleg-{conv}").touch()


@portable
def test_leg_with_live_pid_and_mismatched_proc_start_is_skipped(tmp_path):
    write_leg(tmp_path, "conv-reused", proc_start="not-this-process-start")
    assert pr.load_leg_peers(tmp_path) == []


@portable
def test_leg_record_without_proc_start_is_skipped(tmp_path):
    write_leg(tmp_path, "conv-unstamped", proc_start=None)
    assert pr.load_leg_peers(tmp_path) == []
    write_leg(tmp_path, "conv-stamped")
    assert [p["target"] for p in pr.load_leg_peers(tmp_path)] == ["conv-stamped"]


def test_static_agy_row_is_served_only_while_its_leg_is_live(box):
    async def go():
        legs = box / "legs"
        static = {"name": "agy-static", "vendor": "agy", "target": "conv-static"}
        r = pr.Router([static], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            assert "agy-static" in r.dead_holders and "agy-static" not in r.faces  # no leg record
            write_leg(legs, "conv-static", proc_start="stale-boot")
            await r.refresh_discovered()
            assert "agy-static" in r.dead_holders
            write_leg(legs, "conv-static")
            await r.refresh_discovered()
            assert "agy-static" not in r.dead_holders
            await r._repair_faces()
            assert "agy-static" in r.faces
            write_leg(legs, "conv-static", proc_start="stale-boot")
            await r.refresh_discovered()
            assert "agy-static" in r.dead_holders and "agy-static" not in r.faces
        finally:
            await r.stop()
    run(go())


def _static_router(box, legs, **row):
    static = {"name": "agy-static", "vendor": "agy", "target": "conv-static", **row}
    return pr.Router([static], sessions_dir=box / "sessions", state_dir=box / "state",
                     endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)


def test_a_leg_gone_agy_face_starts_one_pending_leg_under_its_name(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        r = _static_router(box, legs, cwd="/work/repo")
        await r.start()
        try:
            assert "agy-static" in r.dead_holders and len(pending_leg_spawns) == 1
            assert _start_request(pending_leg_spawns[0]) == {
                "conversationId": "conv-static", "name": "agy-static", "cwd": "/work/repo",
                "pending": True, "routerStarted": True}
            for _ in range(3):
                await r.refresh_discovered()
            assert len(pending_leg_spawns) == 1
            write_leg(legs, "conv-static")
            await r.refresh_discovered()
            write_leg(legs, "conv-static", proc_start="stale-boot")
            await r.refresh_discovered()
            assert len(pending_leg_spawns) == 2
        finally:
            await r.stop()
    run(go())


def test_one_router_life_starts_once_across_start_pending_demotion_and_pid_death(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        face = pr.readable_peer_name("agy", "conv-static")
        r = _static_router(box, legs, name=face)
        await r.start()
        try:
            assert len(pending_leg_spawns) == 1
            write_leg(legs, "conv-static", mode="pending", agy_pid=None, name=face)
            await r.refresh_discovered()
            assert face not in r.peers and face in r.pending_legs  # demoted through _demote_to_pending
            write_leg(legs, "conv-static", mode="pending", agy_pid=None, name=face, proc_start="stale-boot")
            for _ in range(3):
                await r.refresh_discovered()
            assert len(pending_leg_spawns) == 1
        finally:
            await r.stop()
    run(go())


def test_a_restarted_router_starts_nothing_while_a_live_pending_leg_holds_the_record(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        write_leg(legs, "conv-static", mode="pending", agy_pid=None)
        r = _static_router(box, legs)
        await r.start()
        try:
            assert not pending_leg_spawns
        finally:
            await r.stop()
    run(go())


def test_a_new_router_finding_no_live_leg_starts_one(box, pending_leg_spawns):
    async def go():
        for _ in range(2):
            r = _static_router(box, box / "legs")
            await r.start()
            await r.stop()
        assert len(pending_leg_spawns) == 2
    run(go())


def test_a_discovered_live_leg_whose_pid_dies_gets_one_start(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            write_leg(legs, "conv-disc")
            await r.refresh_discovered()
            name = pr.readable_peer_name("agy", "conv-disc")
            assert name in r.peers and not pending_leg_spawns
            write_leg(legs, "conv-disc", proc_start="stale-boot")
            for _ in range(3):
                await r.refresh_discovered()
            assert name not in r.peers and len(pending_leg_spawns) == 1
            assert _start_request(pending_leg_spawns[0])["name"] == name
        finally:
            await r.stop()
    run(go())


def test_a_discovered_leg_whose_agy_session_is_dead_gets_no_start(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            write_leg(legs, "conv-disc")
            await r.refresh_discovered()
            write_leg(legs, "conv-disc", agy_pid=DEAD_AGY_PID)
            await r.refresh_discovered()
            assert not pending_leg_spawns
        finally:
            await r.stop()
    run(go())


def test_a_presence_held_conversation_with_no_leg_record_gets_one_start_on_the_second_scan(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs,
                      presence_dir=pr.default_presence_dir())
        await r.start()
        held = _hold_presence("conv-pres")
        try:
            await r.refresh_discovered()
            assert not pending_leg_spawns
            for _ in range(3):
                await r.refresh_discovered()
            assert len(pending_leg_spawns) == 1
            assert _start_request(pending_leg_spawns[0])["conversationId"] == "conv-pres"
        finally:
            held.close()
            await r.stop()
    run(go())


def test_a_presence_held_conversation_with_a_leg_record_gets_no_start(box, pending_leg_spawns):
    async def go():
        legs = box / "legs"
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs,
                      presence_dir=pr.default_presence_dir())
        await r.start()
        held = _hold_presence("conv-pres")
        try:
            write_leg(legs, "conv-pres", mode="pending", agy_pid=None)
            for _ in range(4):
                await r.refresh_discovered()
            assert not pending_leg_spawns
        finally:
            held.close()
            await r.stop()
    run(go())


def test_a_cwd_named_pending_leg_keeps_its_face_name_through_the_next_scan(tmp_path):
    repo = tmp_path / "projrepo"
    (repo / ".git").mkdir(parents=True)
    face = pr.readable_peer_name("agy", "conv-named", str(repo))
    legs = tmp_path / "legs"
    write_leg(legs, "conv-named", mode="pending", agy_pid=None, name=face)  # the router-started leg: no cwd recorded
    pending = {}
    pr.load_leg_peers(legs, pending_out=pending)
    assert list(pending) == [face]
    write_leg(legs, "conv-other", mode="pending", agy_pid=None, name="agy-forged-name")
    pending = {}
    pr.load_leg_peers(legs, pending_out=pending)
    assert "agy-forged-name" not in pending  # only a name embedding this conversation's hash is kept


def test_leg_records_become_peers_and_peers_json_wins(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-new")
    write_leg(legs, "conv-1")  # already in peers.json by target
    write_leg(legs, "conv-dead", pid=2 ** 22 + 12345)
    (legs / "junk.json").write_text("{")
    got = pr.load_leg_peers(legs, {p["name"] for p in PEERS}, {p["target"] for p in PEERS})
    assert got == [{"name": pr.readable_peer_name("agy", "conv-new"), "vendor": "agy", "target": "conv-new"}]
    assert pr.load_leg_peers(tmp_path / "missing") == []


DEAD_AGY_PID = 2 ** 22 + 12345


def _past_grace_ms():
    return int((time.time() - pr._liveness().AGY_SESSION_GRACE_SECONDS - 30) * 1000)


def _hold_presence(conv):
    """Hold the conversation's agy presence lock the way agy does; returns the file to close."""
    path = Path(pr.default_presence_dir()) / f"{conv}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0")
    held = open(path, "r+b")
    assert pr._transport().lock_file(held)
    return held


@portable
def test_live_router_owned_agy_leg_survives_grace_but_dead_agy_pid_excludes_peer(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-leaked", agy_pid=DEAD_AGY_PID)
    write_leg(legs, "conv-no-agy-pid", agy_pid=None, startedAt=_past_grace_ms())
    assert [p["target"] for p in pr.load_leg_peers(legs)] == ["conv-no-agy-pid"]
    write_leg(legs, "conv-young", agy_pid=None, startedAt=int(time.time() * 1000))  # inside the grace: unknown
    write_leg(legs, "conv-live")
    assert sorted(p["target"] for p in pr.load_leg_peers(legs)) == ["conv-live", "conv-no-agy-pid", "conv-young"]


@portable
def test_leg_target_live_requires_the_agy_session_not_dead(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-orphan", agy_pid=DEAD_AGY_PID)  # leg pid live, agy app dead
    assert pr.leg_record_live(json.loads((legs / "conv-orphan.json").read_text()))
    assert not pr.leg_target_live(legs, "conv-orphan")
    write_leg(legs, "conv-orphan")
    assert pr.leg_target_live(legs, "conv-orphan")
    held = _hold_presence("conv-held")
    write_leg(legs, "conv-held", agy_pid=DEAD_AGY_PID)
    try:
        assert pr.leg_target_live(legs, "conv-held")
    finally:
        held.close()
    assert not pr.leg_target_live(legs, "conv-held")


def test_orphaned_leg_with_dead_agy_app_is_not_live_and_its_face_is_not_respawned(box):
    async def go():
        legs = box / "legs"
        static = {"name": "agy-orphan", "vendor": "agy", "target": "conv-orphan"}
        write_leg(legs, "conv-orphan", agy_pid=DEAD_AGY_PID)
        r = pr.Router([static], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            for _ in range(3):
                await r.refresh_discovered()
                await r._repair_faces()
                assert "agy-orphan" in r.dead_holders and "agy-orphan" not in r.faces
            write_leg(legs, "conv-orphan")  # a live agy app revives it
            assert pr.leg_target_live(legs, "conv-orphan")
        finally:
            await r.stop()
    run(go())


def test_router_restart_registers_no_face_for_a_row_whose_leg_and_agy_pids_are_both_dead(box):
    async def go():
        legs = box / "legs"
        static = {"name": "agy-both-dead", "vendor": "agy", "target": "conv-both-dead"}
        write_leg(legs, "conv-both-dead", pid=DEAD_AGY_PID, agy_pid=DEAD_AGY_PID)
        r = pr.Router([static], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            for _ in range(3):
                await r.refresh_discovered()
                await r._repair_faces()
            assert "agy-both-dead" in r.dead_holders and "agy-both-dead" not in r.faces
            assert list((box / "sessions").glob("*.json")) == []  # no registration, so no fresh startedAt
        finally:
            await r.stop()
    run(go())


@portable
def test_leg_with_a_dead_agy_pid_keeps_its_peer_while_the_presence_lock_is_held(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-held", agy_pid=DEAD_AGY_PID)
    held = _hold_presence("conv-held")
    try:
        assert [p["target"] for p in pr.load_leg_peers(legs)] == ["conv-held"]
    finally:
        held.close()
    assert pr.load_leg_peers(legs) == []


@portable
def test_pending_leg_gets_no_peer_and_is_not_target_live_but_live_or_absent_mode_is(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-pending", mode="pending")
    assert not pr.leg_record_live(json.loads((legs / "conv-pending.json").read_text()))
    assert pr.load_leg_peers(legs) == []
    assert not pr.leg_target_live(legs, "conv-pending")
    write_leg(legs, "conv-pending", mode="live")
    write_leg(legs, "conv-legacy")  # no mode field: reads live
    assert sorted(p["target"] for p in pr.load_leg_peers(legs)) == ["conv-legacy", "conv-pending"]
    assert pr.leg_target_live(legs, "conv-pending") and pr.leg_target_live(legs, "conv-legacy")


@portable
def test_pending_leg_with_a_live_process_fills_pending_out_never_the_peer_list(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-pend", mode="pending")
    write_leg(legs, "conv-pend-dead", pid=DEAD_AGY_PID, mode="pending")
    write_leg(legs, "conv-pend-reused", proc_start="not-this-process-start", mode="pending")
    write_leg(legs, "conv-live", mode="live")
    pending = {}
    assert [p["target"] for p in pr.load_leg_peers(legs, pending_out=pending)] == ["conv-live"]
    assert {p["target"] for p in pending.values()} == {"conv-pend"}
    assert [p["target"] for p in pr.load_leg_peers(legs)] == ["conv-live"]  # no pending_out: pending legs skipped as before


@portable
def test_a_leg_record_with_no_conversation_key_is_loaded_under_its_file_stem(tmp_path):
    """A record an older launch hook wrote has no `conversation`: its file name is the conversation."""
    legs = tmp_path / "legs"
    write_leg(legs, "conv-old-pend", mode="pending")
    write_leg(legs, "conv-old-live", mode="live")
    for conv in ("conv-old-pend", "conv-old-live"):
        path = legs / f"{conv}.json"
        rec = json.loads(path.read_text())
        del rec["conversation"]
        path.write_text(json.dumps(rec))
    pending = {}
    assert [p["target"] for p in pr.load_leg_peers(legs, pending_out=pending)] == ["conv-old-live"]
    assert {p["target"] for p in pending.values()} == {"conv-old-pend"}
    assert json.loads((legs / "conv-old-pend.json").read_text())["conversation"] == "conv-old-pend"


def test_list_reports_a_pending_agy_leg_pending_a_live_one_ready_and_a_send_answers_queued(box, capsys, monkeypatch):
    queued = "[unimatrix-peer-agy] queued: the agy leg is not live; the message is spooled"
    seen = []

    async def agy(peer, text):
        seen.append((peer["name"], peer.get("deliver_only")))
        return queued

    async def go():
        legs = box / "legs"
        write_leg(legs, "conv-pend", mode="pending")
        write_leg(legs, "conv-live", mode="live")
        write_leg(legs, "conv-gone", pid=DEAD_AGY_PID, mode="pending")
        _leg_listeners_exist(box, monkeypatch, "conv-live")
        r = pr.Router(PEERS[:1], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters={**echo_adapters(), "agy": agy}, legs_dir=legs)
        await r.start()
        try:
            resp = await r._dispatch({"op": "list"})
            pend, live = (pr.readable_peer_name("agy", c) for c in ("conv-pend", "conv-live"))
            assert pend in resp["reachable"] and pend not in resp["peers"] and pend not in resp["ready"]
            assert live in resp["reachable"] and live in resp["peers"]
            rows = {row["name"]: row for row in resp["agents"]}
            assert rows[pend]["leg_mode"] == "pending" and rows[pend]["vendor"] == "agy"
            assert "leg_mode" not in rows[live] and "leg_mode" not in rows["codex-a"]
            assert pr.readable_peer_name("agy", "conv-gone") not in resp["reachable"]
            sent = await r._dispatch({"op": "send", "to": pend, "text": "hello", "as": "cli"})
            assert sent["ok"] is True and "queued" in sent["reply"] and seen == [(pend, True)]
            m = _send_module()
            monkeypatch.setattr(m, "own_target", lambda: "")
            rc = await asyncio.to_thread(m.main, ["--endpoint-dir", str(box / "eps"), "--list"])
            return rc, pend, live
        finally:
            await r.stop()
    rc, pend, live = run(go())
    assert rc == 0
    cells = {line.split("\t")[0]: line.split("\t")[4] for line in capsys.readouterr().out.splitlines() if line.count("\t") >= 4}
    assert cells[pend] == "pending" and cells[live] == "ready" and cells["codex-a"] == "ready"


@portable
def test_a_pending_agy_leg_can_send_bound_from_its_leg_record(tmp_path):
    """A CLI agy session's leg stays pending (no credential handoff); its outbound send binds the sender
    from the leg record by conversation id, not from a live session row it never has."""
    legs = tmp_path / "legs"
    write_leg(legs, "conv-pend", mode="pending")
    (tmp_path / "sessions").mkdir()
    r = pr.Router(PEERS[:1], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                  adapters=echo_adapters(), legs_dir=legs)
    r._live_discovered()
    resp = run(r._dispatch({"op": "send", "to": "codex-a", "text": "reply from agy",
                            "as": "cli", "as_target": "conv-pend"}))
    assert resp.get("ok") is True, resp


@portable
def test_a_dead_holder_agy_peer_replies_through_a_transport_face_not_its_stopped_face(tmp_path):
    """An agy peer whose leg dropped to pending is a dead holder with its face stopped; its reply to a
    Claude session must not go through that missing face endpoint (WinError 2 on machine-a)."""
    (tmp_path / "sessions").mkdir()
    agy_peer = {"name": "agy-conv-g", "vendor": "agy", "target": "conv-g"}
    r = pr.Router([agy_peer], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                  adapters=echo_adapters())
    r.dead_holders.add("agy-conv-g")
    routes = []

    async def via_face(sender, to, text):
        routes.append("face")
        return {"ok": False, "error": "face gone"}

    async def via_transport(sender, to, text):
        routes.append(("transport", sender, to))
        return {"ok": True, "written": True}

    r._peer_send_to_session, r._transport_send_to_session = via_face, via_transport
    resp = run(r._dispatch({"op": "send", "to": "coordinator-content-repo-b9", "text": "reply from agy",
                            "as": "cli", "as_target": "conv-g"}))
    assert resp.get("ok") is True and routes == [("transport", "agy-conv-g", "coordinator-content-repo-b9")], (resp, routes)


@portable
def test_unstarted_router_lists_a_pending_leg_pending_and_a_send_to_it_answers_queued(tmp_path):
    queued = "[unimatrix-peer-agy] queued: the agy leg is not live; the message is spooled"
    seen = []

    async def agy(peer, text):
        seen.append((peer["name"], peer.get("deliver_only")))
        return queued

    legs = tmp_path / "legs"
    write_leg(legs, "conv-pend", mode="pending")
    write_leg(legs, "conv-live", mode="live")
    write_leg(legs, "conv-gone", pid=DEAD_AGY_PID, mode="pending")
    (tmp_path / "sessions").mkdir()
    r = pr.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                  adapters={**echo_adapters(), "agy": agy}, legs_dir=legs)
    live = r._live_discovered()
    pend, up, gone = (pr.readable_peer_name("agy", c) for c in ("conv-pend", "conv-live", "conv-gone"))
    assert list(live) == [up] and list(r.pending_legs) == [pend]
    r.peers.update(live)
    reachable, agents = r.roster_rows("cli", {up: True})
    rows = {row["name"]: row for row in agents}
    assert sorted(reachable) == sorted([pend, up]) and gone not in reachable
    assert rows[pend]["leg_mode"] == "pending" and "leg_mode" not in rows[up]
    sent = run(r._dispatch({"op": "send", "to": pend, "text": "hello", "as": "cli"}))
    assert sent["ok"] is True and "queued" in sent["reply"] and seen == [(pend, True)]
    assert run(r._dispatch({"op": "send", "to": pend, "text": "ok", "as": "cli"}))["ok"] is False  # an ack is never delivered


def test_a_pending_leg_that_goes_live_leaves_the_pending_map_and_joins_the_peers(box):
    async def go():
        legs = box / "legs"
        write_leg(legs, "conv-9", mode="pending")
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            name = pr.readable_peer_name("agy", "conv-9")
            assert name in r.pending_legs and name not in r.peers
            write_leg(legs, "conv-9", mode="live")
            await r.refresh_discovered()
            assert name in r.peers and name not in r.pending_legs
        finally:
            await r.stop()
    run(go())


def _face_entries(box, name):
    return [e for e in (json.loads(p.read_text()) for p in (box / "sessions").glob("*.json")) if e.get("name") == name]


def test_a_pending_leg_has_a_face_row_the_mirror_exports_until_it_goes_live_or_gone(box, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box))
    spec = importlib.util.spec_from_file_location("unimatrix_mirror_all_c0", BIN / "unimatrix-mirror-all.py")
    mirror_all = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mirror_all)

    async def go():
        legs = box / "legs"
        write_leg(legs, "conv-p", mode="pending")
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            name = pr.readable_peer_name("agy", "conv-p")
            (entry,) = _face_entries(box, name)
            assert entry["vendor"] == "agy" and entry["leg_mode"] == "pending"
            assert entry["messagingSocketPath"] == r.endpoint_of(name) and entry["pid"] == os.getpid()
            assert name not in r.peers and name in r.pending_legs and name in r.pending_faces
            assert name in mirror_all.live_sessions(set())
            reachable, rows = r.roster_rows("cli", {})
            assert reachable.count(name) == 1 and [x["name"] for x in rows].count(name) == 1
            assert [x for x in rows if x["name"] == name][0]["leg_mode"] == "pending"

            write_leg(legs, "conv-p", mode="live")  # promoted: the pending face yields its name and endpoint
            await r.refresh_discovered()
            (entry,) = _face_entries(box, name)
            assert name in r.peers and not r.pending_faces and "leg_mode" not in entry

            write_leg(legs, "conv-q", mode="pending")
            await r.refresh_discovered()
            other = pr.readable_peer_name("agy", "conv-q")
            assert len(_face_entries(box, other)) == 1
            write_leg(legs, "conv-q", pid=DEAD_AGY_PID, mode="pending")  # the leg is gone: its face retires
            await r.refresh_discovered()
            assert _face_entries(box, other) == [] and other not in r.faces
        finally:
            await r.stop()
    run(go())


def test_a_frame_at_a_pending_face_spools_through_the_leg_with_deliver_only(box):
    seen = []

    async def agy(peer, text):
        seen.append((peer["name"], peer.get("deliver_only"), text))
        return "[unimatrix-peer-agy] queued: the agy leg is not live; the message is spooled"

    async def go():
        legs = box / "legs"
        write_leg(legs, "conv-p", mode="pending")
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters={**echo_adapters([]), "agy": agy}, legs_dir=legs)
        await r.start()
        try:
            name = pr.readable_peer_name("agy", "conv-p")
            post_frame(r.endpoint_of(name), pr._contract().build_frame(str(box / "far.sock"), "far-claude", "hello pending"))
            await until(lambda: seen)
            assert seen[0][:2] == (name, True) and "far-claude" in seen[0][2] and "hello pending" in seen[0][2]
            assert name not in r.peers  # no live turn adapter path was opened for it
        finally:
            await r.stop()
    run(go())


def test_router_restart_re_registers_pending_and_live_legs_that_peers_json_rows_name_and_sweeps_a_dead_record(box, monkeypatch):
    async def go():
        legs = box / "legs"
        _leg_listeners_exist(box, monkeypatch, "conv-live")
        write_leg(legs, "conv-pend", mode="pending")
        write_leg(legs, "conv-live", mode="live")
        write_leg(legs, "conv-dead", pid=DEAD_AGY_PID, agy_pid=DEAD_AGY_PID, mode="live")
        (legs / "junk.json").write_text("{")
        fixed = [{"name": "agy-session-pend", "vendor": "agy", "target": "conv-pend"},
                 {"name": pr.readable_peer_name("agy", "conv-live"), "vendor": "agy", "target": "conv-live"},
                 {"name": "agy-session-dead", "vendor": "agy", "target": "conv-dead"}]
        r = pr.Router(fixed, sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            pend, live = pr.readable_peer_name("agy", "conv-pend"), pr.readable_peer_name("agy", "conv-live")
            assert pend in r.pending_legs and pend in r.pending_faces and "agy-session-pend" not in r.peers
            (entry,) = _face_entries(box, pend)
            assert entry["vendor"] == "agy" and entry["leg_mode"] == "pending"
            (entry,) = _face_entries(box, live)
            assert live in r.peers and live in r.faces and "leg_mode" not in entry
            reachable, rows = r.roster_rows("cli")
            assert pend in reachable and live in reachable
            assert [x for x in rows if x["name"] == pend][0]["leg_mode"] == "pending"
            assert "agy-session-dead" in r.dead_holders and _face_entries(box, "agy-session-dead") == []
            assert not (legs / "conv-dead.json").exists() and (legs / "junk.json").exists()
            assert (legs / "conv-pend.json").exists() and (legs / "conv-live.json").exists()
        finally:
            await r.stop()
    run(go())


def test_a_live_peers_json_agy_row_whose_leg_drops_to_pending_is_listed_pending_not_dropped(box):
    async def go():
        legs = box / "legs"
        name = pr.readable_peer_name("agy", "conv-flip")
        write_leg(legs, "conv-flip", mode="live")
        r = pr.Router([{"name": name, "vendor": "agy", "target": "conv-flip"}], sessions_dir=box / "sessions",
                      state_dir=box / "state", endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            assert name in r.peers and name in r.faces
            write_leg(legs, "conv-flip", mode="pending")
            await r.refresh_discovered()
            assert name not in r.peers and name in r.pending_legs and name in r.pending_faces
            assert name not in r.dead_holders
            (entry,) = _face_entries(box, name)
            assert entry["leg_mode"] == "pending"
            reachable, rows = r.roster_rows("cli", {})
            assert reachable.count(name) == 1 and [x["name"] for x in rows].count(name) == 1
            write_leg(legs, "conv-flip", mode="live")
            await r.refresh_discovered()
            assert name in r.peers and name not in r.pending_legs and not r.pending_faces
        finally:
            await r.stop()
    run(go())


@portable
def test_sweep_dead_leg_records_removes_only_records_whose_leg_pid_is_gone_or_replaced(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-live")
    write_leg(legs, "conv-unstamped", proc_start=None)  # a live pid still starting: kept
    write_leg(legs, "conv-gone", pid=DEAD_AGY_PID)
    write_leg(legs, "conv-reused", proc_start="not-this-process-start")
    (legs / "junk.json").write_text("{")
    assert sorted(pr.sweep_dead_leg_records(legs)) == ["conv-gone.json", "conv-reused.json"]
    assert sorted(p.name for p in legs.iterdir()) == ["conv-live.json", "conv-unstamped.json", "junk.json"]
    assert pr.sweep_dead_leg_records(tmp_path / "missing") == []


def test_sweep_removes_a_record_whose_pid_start_cannot_be_read(tmp_path, monkeypatch):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-zombie")
    write_leg(legs, "conv-unstamped", proc_start=None)

    def unreadable(pid):
        raise OSError("zombie")
    monkeypatch.setattr(pr._roster(), "proc_start", unreadable)
    assert pr.sweep_dead_leg_records(legs) == ["conv-zombie.json"]
    assert (legs / "conv-unstamped.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="unix-socket endpoint probe is POSIX-only")
def test_unstamped_pending_leg_holding_its_listener_gets_a_pending_face_on_router_start(box):
    async def go():
        legs = box / "legs"
        sock_path = str(box / "leg.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(sock_path)
        srv.listen(4)
        def drain():
            while True:
                try:
                    srv.accept()[0].close()
                except OSError:  # srv closed under accept(): macOS raises ECONNABORTED
                    return
        threading.Thread(target=drain, daemon=True).start()
        write_leg(legs, "conv-old", proc_start=None, mode="pending", endpoint=sock_path)
        write_leg(legs, "conv-nosock", proc_start=None, mode="pending", endpoint=sock_path + ".gone")
        fixed = [{"name": "agy-session-old", "vendor": "agy", "target": "conv-old"}]
        r = pr.Router(fixed, sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            old = pr.readable_peer_name("agy", "conv-old")
            assert old in r.pending_legs and old in r.pending_faces
            assert pr.readable_peer_name("agy", "conv-nosock") not in r.pending_legs
            (entry,) = _face_entries(box, old)
            assert entry["vendor"] == "agy" and entry["leg_mode"] == "pending"
        finally:
            await r.stop()
            srv.close()
    run(go())


@portable
def test_leg_target_pending_needs_pending_mode_a_matching_process_and_an_agy_session_not_dead(tmp_path):
    legs = tmp_path / "legs"
    write_leg(legs, "conv-p", mode="pending")
    write_leg(legs, "conv-l", mode="live")
    write_leg(legs, "conv-orphan", mode="pending", agy_pid=DEAD_AGY_PID)
    write_leg(legs, "conv-reused", mode="pending", proc_start="not-this-process-start")
    assert pr.leg_target_pending(legs, "conv-p")
    assert not pr.leg_target_pending(legs, "conv-l")
    assert not pr.leg_target_pending(legs, "conv-orphan")
    assert not pr.leg_target_pending(legs, "conv-reused")
    assert not pr.leg_target_pending(legs, "conv-absent")


@portable
def test_agy_lock_peers_exist_only_while_the_presence_lock_is_held(tmp_path):
    d = tmp_path / "presence"
    d.mkdir()
    (d / "conv-stale.lock").write_bytes(b"\0")
    assert pr.load_lock_peers(d, "agy") == []
    held = _hold_presence("conv-live")
    try:
        assert [p["target"] for p in pr.load_lock_peers(pr.default_presence_dir(), "agy")] == ["conv-live"]
    finally:
        held.close()
    assert pr.load_lock_peers(pr.default_presence_dir(), "agy") == []


@portable
def test_lock_held_is_the_liveness_presence_probe(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(pr._liveness(), "agy_presence_held",
                        lambda conv, presence_dir=None: seen.append((conv, presence_dir)) or True)
    assert pr.lock_held(tmp_path / "conv-x.lock") is True
    assert seen == [("conv-x", tmp_path)]


def test_router_retires_a_face_once_its_agy_session_goes_dead(box):
    async def go():
        legs = box / "legs"
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters([]), legs_dir=legs)
        await r.start()
        try:
            write_leg(legs, "conv-9")
            await r.refresh_discovered()
            name = pr.readable_peer_name("agy", "conv-9")
            assert name in r.peers and name in r.faces
            write_leg(legs, "conv-9", agy_pid=DEAD_AGY_PID)  # the leg leaked on; its agy session is gone
            await r.refresh_discovered()
            assert name not in r.peers and name not in r.faces and name not in r.discovered
            await r.refresh_discovered()
            assert name not in r.peers  # a rescan does not resurrect it
        finally:
            await r.stop()
    run(go())


def test_router_registers_a_leg_that_appears_after_start_without_peers_json(box):
    async def go():
        legs = box / "legs"
        log = []
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters(log), legs_dir=legs)
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            assert r.peers == {}
            write_leg(legs, "conv-9")
            await r.refresh_discovered()
            assert pr.readable_peer_name("agy", "conv-9") in r.peers
            post_frame(r.endpoint_of(pr.readable_peer_name("agy", "conv-9")), frame_to(box, s.path, "em", "hello"))
            await until(lambda: len(s.frames) == 1)
            assert log and log[0][0] == pr.readable_peer_name("agy", "conv-9")
            await r.refresh_discovered()  # idempotent
            assert list(r.peers) == [pr.readable_peer_name("agy", "conv-9")]
        finally:
            s.close()
            await r.stop()
    run(go())


def _queue_files(tmp_path, monkeypatch, **sessions):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    qdir = tmp_path / "unimatrix" / "queue"
    qdir.mkdir(parents=True)
    for sid, body in sessions.items():
        (qdir / f"{sid}.jsonl").write_text(body)
        (qdir / f"{sid}.drain.lock").write_text("")
    relay = pr._sibling("unimatrix-relay.py", "unimatrix_relay")
    monkeypatch.setattr(relay, "_relay_queue", lambda: type("Q", (), {"queue_dir": staticmethod(lambda: qdir)})(), raising=False)
    return relay


@portable
def test_queue_drain_runs_the_relay_drain_only_for_sessions_with_queued_lines(tmp_path, monkeypatch):
    relay = _queue_files(tmp_path, monkeypatch, sidfull='{"id": "1"}\n', sidempty="")
    drained = []
    monkeypatch.setattr(relay, "drain", lambda sid: drained.append(sid) or {"ok": True}, raising=False)
    assert pr._drain_queued_sessions() == []
    assert drained == ["sidfull"]


@portable
def test_queue_drain_error_for_one_session_never_skips_the_next(tmp_path, monkeypatch):
    relay = _queue_files(tmp_path, monkeypatch, sida='{"id": "1"}\n', sidb='{"id": "2"}\n')
    drained = []

    def drain(sid):
        drained.append(sid)
        if sid == "sida":
            raise OSError("boom")
        return {"ok": False, "error": "no unique live local session"}

    monkeypatch.setattr(relay, "drain", drain, raising=False)
    assert pr._drain_queued_sessions() == [("sida", "OSError: boom")]
    assert drained == ["sida", "sidb"]


@portable
def test_scan_tick_drains_queues_and_a_drain_fault_never_stops_the_scan(tmp_path, monkeypatch):
    async def go():
        r = pr.Router([], sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path, adapters=echo_adapters())
        monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.01)
        ticks = []

        async def noop(*a):
            return None

        def drain():
            ticks.append(1)
            if len(ticks) == 1:
                raise RuntimeError("first tick faults")
            return [("sidx", "OSError: x")]

        monkeypatch.setattr(pr, "_drain_queued_sessions", drain)
        for name in ("check_control_socket", "refresh_discovered", "_repair_faces"):
            monkeypatch.setattr(r, name, noop)
        task = asyncio.ensure_future(r._scan_discovered())
        await until(lambda: len(ticks) >= 3)
        task.cancel()
    run(go())


def hold(path):
    """Take the flock a Codex/agy process holds on its lock file; returns the fd to close."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


THR_LIVE = "01a1b600-0000-7000-8000-00000000000a"
THR_SUB = "01a1b62c-0000-7000-8000-00000000000b"
THR_NOROLL = "01a1b65b-0000-7000-8000-00000000000c"
THR_STALE = "01a1b6aa-0000-7000-8000-000000000002"
THR_7 = "01a1b6aa-0000-7000-8000-000000000007"
ROOT_ROW = {"cwd": "/w", "source": "cli", "thread_source": "user", "agent_path": None}


def write_rollout(home, thread_id, source):
    day = home / "sessions" / "2026" / "11" / "08"
    day.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "payload": {"id": thread_id, "source": source}}
    (day / f"rollout-2026-11-08T00-00-00-{thread_id}.jsonl").write_text(
        json.dumps(meta) + "\n" + json.dumps({"type": "event_msg", "payload": {}}) + "\n")


def test_lock_peers_need_a_held_lock_and_peers_json_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {
        t: ROOT_ROW for t in (THR_LIVE, THR_1, THR_STALE)})
    names = bind_codex(tmp_path / "settings", monkeypatch, THR_LIVE, THR_1)
    write_rollout(tmp_path, THR_LIVE, "cli")
    d = tmp_path / "locks"
    fds = [hold(d / f"{THR_LIVE}.lock"), hold(d / f"{THR_1}.lock"), hold(d / ".coordination.lock")]
    (d / f"{THR_STALE}.lock").write_text("")
    (d / "notes.txt").write_text("")
    try:
        got = pr.load_lock_peers(d, "codex", {p["name"] for p in PEERS}, {p["target"] for p in PEERS})
        assert [(p["name"], p["vendor"], p["target"], p["cwd"]) for p in got] == [
            (names[THR_LIVE], "codex", THR_LIVE, "/w")]
        assert pr.load_lock_peers(tmp_path / "missing", "codex") == []
    finally:
        for fd in fds:
            os.close(fd)
    assert pr.load_lock_peers(d, "codex") == []  # released locks are stale


def test_lock_peers_skip_rollout_subagents_and_threads_without_a_rollout(tmp_path, monkeypatch):
    pr._ROLLOUT_VERDICTS.clear()
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {
        t: ROOT_ROW for t in (THR_LIVE, THR_SUB, THR_NOROLL)})  # state DB reads root for all three
    bind_codex(tmp_path / "settings", monkeypatch, THR_LIVE, THR_SUB, THR_NOROLL)
    write_rollout(tmp_path, THR_LIVE, "cli")
    write_rollout(tmp_path, THR_SUB, {"subagent": {"thread_spawn": {"parent_thread_id": THR_LIVE}}})
    d = tmp_path / "locks"
    fds = [hold(d / f"{t}.lock") for t in (THR_LIVE, THR_SUB, THR_NOROLL)]
    try:
        got = pr.load_lock_peers(d, "codex")
        assert [p["target"] for p in got] == [THR_LIVE]
        write_rollout(tmp_path, THR_NOROLL, "cli")  # a rollout that appears later admits the thread
        assert sorted(p["target"] for p in pr.load_lock_peers(d, "codex")) == sorted([THR_LIVE, THR_NOROLL])
    finally:
        for fd in fds:
            os.close(fd)


def test_rollout_gate_walks_the_sessions_tree_once_per_scan(tmp_path, monkeypatch):
    pr._ROLLOUT_VERDICTS.clear()
    ids = [f"01a1b600-0000-7000-8000-0000000000{n:02x}" for n in range(5)]
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {t: ROOT_ROW for t in ids})
    bind_codex(tmp_path / "settings", monkeypatch, *ids)
    for t in ids:
        write_rollout(tmp_path, t, "cli")
    walks = []
    codex = pr._sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
    real = codex.rollout_index
    monkeypatch.setattr(codex, "rollout_index", lambda home=None: walks.append(1) or real(home))
    d = tmp_path / "locks"
    fds = [hold(d / f"{t}.lock") for t in ids]
    try:
        assert len(pr.load_lock_peers(d, "codex")) == 5
        assert len(walks) == 1
        pr.load_lock_peers(d, "codex")
        assert len(walks) == 1  # verdicts are cached
    finally:
        for fd in fds:
            os.close(fd)


def test_shared_mode_holder_reads_as_held_and_no_fcntl_reads_as_free(tmp_path, monkeypatch):
    import fcntl
    import sys
    path = tmp_path / "thr-sh.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    try:
        assert pr.lock_held(path) is True
        monkeypatch.setitem(sys.modules, "fcntl", None)
        assert pr.lock_held(path) is False
    finally:
        os.close(fd)


def test_default_lock_dirs_resolve_from_env_not_a_literal_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "ag" / "brain"))
    assert pr.default_codex_locks_dir() == tmp_path / "cx" / "thread-writer-locks"
    assert pr.default_presence_dir() == tmp_path / "ag" / "presence"


def test_router_with_no_peers_json_registers_locks_and_retires_them_when_released(box, monkeypatch):
    cxn = bind_codex(box / "settings", monkeypatch, THR_7)[THR_7]
    monkeypatch.setattr(pr, "codex_rollout_addressable", lambda *a: True)
    monkeypatch.setattr(pr._liveness(), "codex_thread_holder", lambda home, ident: {"codexPid": os.getpid()})

    async def go():
        cx, ag = box / "cx", box / "ag"
        log = []
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters(log),
                      codex_locks_dir=cx, presence_dir=ag)
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        fds = {}
        try:
            assert r.peers == {}
            fds["codex"] = hold(cx / f"{THR_7}.lock")
            fds["agy"] = hold(ag / "conv-7.lock")
            await r.refresh_discovered()
            assert sorted(r.peers) == sorted([pr.readable_peer_name("agy", "conv-7"), cxn])
            await r.refresh_discovered()  # idempotent
            assert sorted(r.faces) == [pr.readable_peer_name("agy", "conv-7"), cxn]
            post_frame(r.endpoint_of(cxn), frame_to(box, s.path, "em", "hello"))
            await until(lambda: r.outbox.get(cxn, {}).get("held"))  # a TUI thread's message is held for its hook
            assert log == []
            assert r.peers[cxn]["tui"] is True and "tui" not in r.peers[pr.readable_peer_name("agy", "conv-7")]
            ep, entry = r.endpoint_of(cxn), r.faces[cxn].reg.entry
            os.close(fds.pop("codex"))
            await r.refresh_discovered()
            assert sorted(r.peers) == [pr.readable_peer_name("agy", "conv-7")]
            assert cxn not in r.faces and cxn not in r.locks
            assert not os.path.exists(ep) and not os.path.exists(entry)
        finally:
            for fd in fds.values():
                os.close(fd)
            s.close()
            await r.stop()
    run(go())


def _box_slug():
    """The `-on-<box>` suffix: the hostname with every non-[A-Za-z0-9_-] run collapsed to '-', lowercased."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", pr._contract().box_id(socket.gethostname())).strip("-")


def _dead_pid():
    import subprocess
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


@pytest.fixture
def grok_root_env(monkeypatch):
    for key in ("COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)


def _grok_box_suffix() -> str:
    """The `.<box>` a grok peer name carries on this machine."""
    from _unimatrix.adapters import grok as grok_adapter
    return grok_adapter._box_suffix()


def _grok_root_rows(home, rows):
    """Write grok's registry plus, per live row, the summary.json an interactive root writes (no `session_kind`)."""
    from _unimatrix.adapters import grok as grok_adapter
    for row in rows:
        path = grok_adapter.session_updates_path(home, row["cwd"], row["session_id"]).with_name("summary.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"info": {"cwd": row["cwd"], "id": row["session_id"]}}), encoding="utf-8")
    (home / "active_sessions.json").write_text(json.dumps(rows), encoding="utf-8")


def test_grok_registry_lists_live_entry_as_peer_and_none_for_dead_pid(box, grok_root_env):
    async def go():
        home = box / "grok"
        home.mkdir()
        repo = box / "myrepo"
        (repo / ".git").mkdir(parents=True)
        sid = "0123abcd-1111-2222-3333-444455556666"
        rows = [{"session_id": sid, "cwd": str(repo), "pid": os.getpid()},
                {"session_id": "dead0000-1111", "cwd": str(repo), "pid": _dead_pid()}]
        _grok_root_rows(home, rows)
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters(), grok_home=home)
        await r.start()
        try:
            want = "grok-myrepo" + _grok_box_suffix()
            assert list(r.peers) == [want]
            assert r.peers[want]["vendor"] == "grok" and r.peers[want]["target"] == sid
            assert r.peers[want]["cwd"] == str(repo) and want in r.faces
            (home / "active_sessions.json").write_text("[]", encoding="utf-8")
            await r.refresh_discovered()
            assert r.peers == {}
        finally:
            await r.stop()
    run(go())


def test_live_discovered_scans_grok_registry(tmp_path, grok_root_env):
    home = tmp_path / "grok"
    home.mkdir()
    (tmp_path / "proj" / ".git").mkdir(parents=True)
    sid = "feedbeef-1111-2222-3333-444455556666"
    rows = [{"session_id": sid, "cwd": str(tmp_path / "proj"), "pid": os.getpid()},
            {"session_id": "dead0000-1111", "cwd": str(tmp_path / "proj"), "pid": _dead_pid()}]
    _grok_root_rows(home, rows)

    async def go():
        return pr.Router([], sessions_dir=tmp_path / "s", state_dir=tmp_path / "st",
                         endpoint_dir=tmp_path / "e", grok_home=home)._live_discovered()

    live = run(go())
    assert list(live) == ["grok-proj" + _grok_box_suffix()]
    peer = next(iter(live.values()))
    assert peer["vendor"] == "grok" and peer["target"] == sid and peer["cwd"] == str(tmp_path / "proj")


def test_grok_short_name_face_carries_target_and_legacy_alias_and_all_three_resolve(box):
    sid = "01a1c000-1111-2222-3333-444455556666"
    legacy = "grok-myrepo-01a1c000-on-box"
    peer = {"name": "grok-myrepo", "vendor": "grok", "target": sid, "aliases": [legacy]}

    async def go():
        async def grok(p, text):
            return "grok heard"
        r = pr.Router([peer], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters={**echo_adapters(), "grok": grok})
        await r.start()
        try:
            data = r.faces["grok-myrepo"].reg.data
            assert data["target"] == sid and data["aliases"] == [legacy]
            for address in ("grok-myrepo", legacy, sid):
                assert r.pick_peer(address) == "grok-myrepo", address
                resp = await r._dispatch({"op": "send", "as": "cli", "to": address, "text": "ping"})
                assert resp["ok"] is True and "grok heard" in resp["reply"], (address, resp)
        finally:
            await r.stop()
    run(go())


def test_grok_alias_refresh_projects_onto_held_peer_and_free_name_drops_taken_alias(box):
    sid = "01a1c000-1111-2222-3333-444455556666"
    held = {"name": "grok-myrepo", "vendor": "grok", "target": sid}
    r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                  adapters=echo_adapters())
    r.peers["grok-myrepo"] = held
    r.discovered.add("grok-myrepo")
    run(r._refresh_native_aliases("grok-myrepo", {**held, "aliases": ["grok-myrepo-01a1c000-on-box"]}))
    assert held["aliases"] == ["grok-myrepo-01a1c000-on-box"]
    other = {"name": "other", "vendor": "codex", "target": "t2", "aliases": ["grok-myrepo-2-alias"]}
    peer = {"name": "grok-myrepo-2", "vendor": "grok", "target": "sid2", "aliases": ["grok-myrepo-2-alias", "free"]}
    got = r._free_native_name(peer, [other], {}, lambda: set())
    assert got["name"] == "grok-myrepo-2" and got["aliases"] == ["free"]


def test_footer_snapshot_matches_routes_before_and_after_sibling_exit(box, grok_root_env, monkeypatch):
    from coordinator_core.tui_status import fields

    home = box / "grok"
    repo = box / "proj"
    home.mkdir()
    repo.mkdir()
    state_dir = box / "router"
    monkeypatch.setattr(fields, "peers_path", lambda: box / "peers.json")
    registry = home / "active_sessions.json"
    old, survivor = "01a1c000-sibling", "01a1c001-sibling"
    live_pids = {900001: 1, 900002: 2}
    _grok_root_rows(home, [
        {"session_id": sid, "cwd": str(repo), "pid": pid}
        for sid, pid in zip((old, survivor), live_pids)
    ])
    roster = pr._roster()
    real_alive = roster.pid_alive
    fake_pids = set(live_pids)
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid in live_pids if pid in fake_pids else real_alive(pid))
    grok = pr._sibling("unimatrix-peer-grok.py", "unimatrix_peer_grok")
    real_start = grok._proc().proc_start
    monkeypatch.setattr(grok._proc(), "proc_start",
                        lambda pid, *args: str(live_pids[pid]) if pid in fake_pids else real_start(pid, *args))

    def read():
        return tuple(fields.resolve_name("grok", [sid]) for sid in (old, survivor))

    assert read() == (None, None)
    real_write = roster.write_json_atomic
    previous = []

    def write(path, data):
        if Path(path) == state_dir / "footer-routes.json":
            reader = threading.Thread(target=lambda: previous.append(read()))
            reader.start()
            reader.join(timeout=2)
            assert not reader.is_alive()
        real_write(path, data)

    monkeypatch.setattr(roster, "write_json_atomic", write)

    async def go():
        received = []

        async def deliver(peer, body):
            received.append((peer["target"], body))
            return "received"

        async def cli(*args):
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(BIN / "unimatrix-send.py"), "--endpoint-dir", str(box / "eps"), *args,
                env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(box / "settings"),
                     "CLAUDE_CONFIG_DIR": str(box / "claude"), "CODEX_HOME": str(box / "codex"),
                     "GROK_HOME": str(home), "CODEX_THREAD_ID": THR_1},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            output, error = await process.communicate()
            assert process.returncode == 0, error.decode()
            return output.decode()

        def router():
            sender = {"name": "codex-fixture", "vendor": "codex", "target": THR_1, "codexPid": os.getpid()}
            return pr.Router([sender], sessions_dir=box / "sessions", state_dir=state_dir, endpoint_dir=box / "eps",
                             grok_home=home, adapters={**echo_adapters(), "grok": deliver})

        r = router()
        await r.start()
        try:
            sfx = _grok_box_suffix()
            assert read() == ("grok-proj" + sfx, "grok-proj-2" + sfx)
            listing = await cli("--list")
            assert f"grok-proj{sfx}\t" in listing and f"grok-proj-2{sfx}\t" in listing
            for address in ("grok-proj-2", r.peers[f"grok-proj-2{sfx}"]["aliases"][0]):
                assert "received" in await cli("--to", address, "proof-nonce")
            assert len(received) == 2 and all(sid == survivor and "proof-nonce" in body for sid, body in received)
            del live_pids[900001]
            await r.refresh_discovered()
            assert read() == (None, f"grok-proj-2{sfx}")
        finally:
            await r.stop()

        replacement = router()
        await replacement.start()
        try:
            assert read() == (None, f"grok-proj-2{sfx}")
            listing = await replacement._dispatch({"op": "list"})
            assert f"grok-proj-2{sfx}" in listing["reachable"]
            assert f"grok-proj{sfx}" not in listing["reachable"]
        finally:
            await replacement.stop()

    run(go())
    sfx = _grok_box_suffix()
    assert previous == [(None, None), (f"grok-proj{sfx}", f"grok-proj-2{sfx}"), (None, f"grok-proj-2{sfx}")]


def test_grok_send_keeps_the_pre_change_receipt_shape(box):
    async def go():
        home = box / "grok"
        home.mkdir()
        repo = box / "myrepo"
        (repo / ".git").mkdir(parents=True)
        sid = "0123abcd-1111-2222-3333-444455556666"
        _grok_root_rows(home, [{"session_id": sid, "cwd": str(repo), "pid": os.getpid()}])

        async def grok(peer, text):
            return "grok heard"
        s = FakeSender(str(box / "s.sock"))
        register_session(box, "em", s.path)
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters={**echo_adapters(), "grok": grok}, grok_home=home)
        await r.start()
        try:
            resp = await r._dispatch({"op": "send", "as": "em", "to": "grok-myrepo", "text": "hello"})
            assert resp["ok"] is True and "grok heard" in resp["reply"]
            assert not {"receipt", "delivered", "native"} & set(resp)
        finally:
            s.close()
            await r.stop()
    run(go())


def test_default_adapters_grok_delivers_to_the_agent_inbox(monkeypatch, tmp_path):
    assert "grok" in pr.default_adapters()

    argvs = []
    real = pr._load("unimatrix-peer-grok.py", "unimatrix_peer_grok_probe")
    real.mark_resumable(tmp_path, "sid-1", "/w/repo")
    inbox = real.AgentInbox(tmp_path, "sid-1")
    inbox.start()
    monkeypatch.setattr(real.subprocess, "run", lambda argv, **kw: argvs.append((argv, kw)) or (_ for _ in ()).throw(AssertionError("resume")))
    monkeypatch.setattr(pr, "_load", lambda filename, modname: real)
    peer = {"target": "sid-1", "cwd": "/w/repo", "grok_home": str(tmp_path)}
    try:
        reply = run(pr.default_adapters()["grok"](peer, "ping"))
    finally:
        inbox.stop()
    assert reply["written"] is True and reply["channel"] == "agent-inbox" and argvs == []
    assert inbox.lines == ["UNIMATRIX-AGENT-MAIL ping"]


@portable
def test_default_adapters_reload_an_adapter_whose_source_changed_and_keep_an_unchanged_one(monkeypatch, tmp_path):
    loads = []
    real = pr._load("unimatrix-peer-grok.py", "unimatrix_peer_grok_probe")

    class Proc:
        returncode = 0
        stdout = json.dumps({"text": "ok"})

    monkeypatch.setattr(real.subprocess, "run", lambda argv, **kw: Proc())
    monkeypatch.setattr(pr, "_load", lambda filename, modname: loads.append(filename) or real)
    grok = pr.default_adapters()["grok"]
    peer = {"target": "sid-1", "cwd": "/w/repo", "grok_home": str(tmp_path)}
    run(grok(peer, "a"))
    run(grok(peer, "b"))
    assert loads == ["unimatrix-peer-grok.py"]  # unchanged source: loaded once
    src = pr.here() / "unimatrix-peer-grok.py"
    real_stat = Path.stat

    def edited_stat(self, *a, **kw):
        st = real_stat(self, *a, **kw)
        if self == src:
            return types.SimpleNamespace(st_mtime_ns=st.st_mtime_ns + 5_000_000_000, st_size=st.st_size)
        return st

    monkeypatch.setattr(Path, "stat", edited_stat)
    run(grok(peer, "c"))
    assert loads == ["unimatrix-peer-grok.py"] * 2  # edited source: reloaded on the next send


def test_peers_json_entry_survives_its_lock_going_and_beats_a_discovered_clash(box):
    async def go():
        cx = box / "cx"
        r = pr.Router(PEERS, sessions_dir=box / "sessions", state_dir=box / "state",
                      endpoint_dir=box / "eps", adapters=echo_adapters(), codex_locks_dir=cx)
        await r.start()
        fd = hold(cx / f"{THR_1}.lock")  # same target as the peers.json codex-a
        try:
            await r.refresh_discovered()
            assert sorted(r.peers) == ["agy-a", "codex-a"] and r.discovered == set()
            os.close(fd)
            fd = None
            await r.refresh_discovered()
            assert sorted(r.peers) == ["agy-a", "codex-a"]
        finally:
            if fd is not None:
                os.close(fd)
            await r.stop()
    run(go())


def test_empty_and_ack_frames_are_not_delivered_or_answered(box):
    async def go():
        log = []
        r = make_router(box, echo_adapters(log))
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            for body in ("   ", "ok", "Thanks!", "Got it."):
                post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", body))
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "real question"))
            await until(lambda: len(log) == 1)
            await asyncio.sleep(0.3)
            assert [t for _, t in log] == [pr.wrap_inbound("em", "real question", vendor="codex")]
            assert (await r._dispatch({"op": "send", "to": "codex-a", "text": "ok"}))["ok"] is False
        finally:
            s.close()
            await r.stop()
    run(go())


def test_reply_labelled_frame_with_content_is_not_delivered_or_answered(box):
    async def go():
        log = []
        r = make_router(box, echo_adapters(log))
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "[reply] The answer is 42"))
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "real question"))
            await until(lambda: len(log) == 1)
            await asyncio.sleep(0.3)
            assert [t for _, t in log] == [pr.wrap_inbound("em", "real question", vendor="codex")]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_wrap_inbound_names_sender_and_absolute_send_command():
    w = pr.wrap_inbound("em-one", "build is red")
    first, trailer = w.split("\n\n")
    assert first == "[em-one] build is red"
    assert trailer.startswith("From agent em-one, not the PM. ")
    assert "Never answer them in plain text to the human at your keyboard." in trailer
    assert "Reply to them with: " in trailer
    assert str(pr.here() / "unimatrix-send.py") in trailer
    assert f"Reply to them with: {shlex.quote(sys.executable)} " in trailer
    assert trailer.endswith("--to em-one '<your reply>'")
    assert pr.label_prefix().sub("", first) == "build is red"


def test_wrapped_ack_and_reply_shapes_keep_the_no_auto_answer_guard():
    assert pr.is_ack(pr.wrap_inbound("em", "ok"))
    assert pr.is_ack(pr.wrap_inbound("em", "[reply] Got it."))
    assert not pr.is_ack(pr.wrap_inbound("em", "the build is red"))


def test_labelled_ack_and_reply_frames_are_acks_but_labelled_questions_are_not():
    for t in ("[reply]", "[codex-a] ok", "[reply] Got it.", "[agy-x]"):
        assert pr.is_ack(t), t
    for t in ("[codex-a] the build is red", "is it ok?"):
        assert not pr.is_ack(t), t


def test_empty_adapter_reply_is_not_delivered(box):
    async def go():
        async def silent(peer, text):
            return "  "
        r = make_router(box, {"codex": silent, "agy": silent})
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "question"))
            await asyncio.sleep(1)
            assert s.frames == []
        finally:
            s.close()
            await r.stop()
    run(go())


def register_session(box, name, sock_path):
    (box / "sessions" / f"{name}.json").write_text(json.dumps(
        {"name": name, "pid": os.getpid(), "messagingSocketPath": sock_path, "startedAt": 1}))


def test_harvested_reply_reaches_the_sender_framed_reply_peer_text(box):
    async def go():
        r = make_router(box, echo_adapters())
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            for peer in ("codex-a", "agy-a"):
                post_frame(r.endpoint_of(peer), frame_to(box, s.path, "em", "question"))
            await until(lambda: len(s.frames) == 1)
            await asyncio.sleep(0.3)
            assert len(s.frames) == 1
            assert sum("\n[reply] agy-a: " in c for c in s.contents()) == 1
            assert sum("\n[reply] codex-a: " in c for c in s.contents()) == 0
        finally:
            s.close()
            await r.stop()
    run(go())


def test_peer_addressed_send_during_the_turn_suppresses_the_harvested_reply(box):
    async def go():
        s = FakeSender(str(box / "s.sock"))
        register_session(box, "em", s.path)
        holder = {}

        async def sends(peer, text):
            resp = await holder["r"]._dispatch({"op": "send", "as": peer["name"], "to": "em", "text": "direct answer"})
            assert resp["ok"] is True
            return "final answer printed to the human"
        r = make_router(box, {"codex": sends, "agy": sends})
        holder["r"] = r
        await r.start()
        try:
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "question"))
            await until(lambda: len(s.frames) == 1)
            await asyncio.sleep(0.7)  # a duplicate would land by now
            assert len(s.contents()) == 1 and "\n[codex-a] direct answer\n" in s.contents()[0]
            assert "final answer" not in s.contents()[0]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_peer_send_frame_is_stamped_with_sender_name_and_box(box):
    async def go():
        s = FakeSender(str(box / "s.sock"))
        register_session(box, "em", s.path)
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            resp = await r._dispatch({"op": "send", "as": "codex-a", "to": "em", "text": "stamp me"})
            assert resp["ok"] is True
            await until(lambda: len(s.frames) == 1)
            here = pr._contract().local_box()
            assert f'from-name="codex-a" from-box="{here}"' in s.contents()[0]
            assert s.frames[0]["provenance"]["box"] == here and s.frames[0]["from_name"] == "codex-a"
        finally:
            s.close()
            await r.stop()
    run(go())


def _frames_sent_to(dirs, monkeypatch, row, sender, expect_ok=True):
    """The frames a send from `sender` to the session `em` writes, delivery captured (no sockets)."""
    sent = []
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": str(dirs / "em.sock"), "startedAt": 1,
         **({"unimatrixFarSeen": int(time.time() * 1000)} if row else {}), **row}))
    r = pr.Router([{"name": "codex-a", "vendor": "agy", "target": "conv-1"}], sessions_dir=dirs / "sessions",
                  state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})

    async def capture(peer, endpoint, frame):
        sent.append(frame)
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    resp = run(r._dispatch({"op": "send", "as": sender, "to": "em", "text": "hello"}))
    assert resp["ok"] is expect_ok, resp
    return (r, sent, resp) if not expect_ok else (r, sent)


FAR_ROW = {"unimatrixRemote": "user@far-box", "unimatrixFarName": "em"}


@portable
def test_peer_send_to_a_far_session_carries_the_peer_name_as_the_reply_address(dirs, monkeypatch):
    r, sent = _frames_sent_to(dirs, monkeypatch, FAR_ROW, "codex-a")
    listed = pr._roster().labelled("codex-a", socket.gethostname())
    assert sent[0]["message"]["content"].startswith(f'<cross-session-message from="{listed}" from-name="codex-a"')
    assert sent[0]["from"] == f"uds:{r.endpoint_of('codex-a')}"


@portable
def test_reply_to_a_far_sender_carries_the_peer_name_as_the_reply_address_and_targets_that_sender(dirs, monkeypatch):
    sent = []
    em_sock = str(dirs / "em.sock")
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": em_sock, "startedAt": 1, **FAR_ROW}))
    r = pr.Router([{"name": "codex-a", "vendor": "agy", "target": "conv-1"}], sessions_dir=dirs / "sessions",
                  state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})

    async def capture(peer, endpoint, frame):
        sent.append((endpoint, frame))

    async def turn(peer, text, addressed=None, source_name=None):
        assert source_name == "em"
        return "answer"
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    monkeypatch.setattr(r, "turn", turn)
    inbound = pr._contract().build_frame(str(dirs / "stale.sock"), "em", "question")
    run(r.handle_inbound("codex-a", inbound))
    assert len(sent) == 1
    endpoint, frame = sent[0]
    assert endpoint == em_sock
    listed = pr._roster().labelled("codex-a", socket.gethostname())
    assert frame["message"]["content"].startswith(f'<cross-session-message from="{listed}" from-name="codex-a"')


@portable
def test_peer_send_to_a_local_session_from_a_codex_peer_carries_the_registered_name_as_the_reply_address(dirs, monkeypatch):
    r, sent = _frames_sent_to(dirs, monkeypatch, {}, "codex-a")
    listed = pr._roster().labelled("codex-a", socket.gethostname())
    assert sent[0]["message"]["content"].startswith(f'<cross-session-message from="{listed}" from-name="codex-a"')
    assert sent[0]["from"] == f"uds:{r.endpoint_of('codex-a')}"  # the frame from stays the authenticated face


@portable
def test_transport_send_from_an_unregistered_name_is_refused_not_stamped_with_an_unreplyable_face(dirs, monkeypatch):
    # trap: a bare `cli` sender is the bare_cli carve-out and is stamped with its face; any other unregistered name refuses.
    r, sent, resp = _frames_sent_to(dirs, monkeypatch, FAR_ROW, "ghost", expect_ok=False)
    assert sent == [] and "not a registered session" in resp["error"]


def _engine_notice_send(dirs, monkeypatch, **req):
    """(response, delivered frames) for a send to the local session `em` with `req` merged over an engine notice."""
    sent = []
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": str(dirs / "em.sock"), "startedAt": 1}))
    r = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps",
                  adapters={})

    async def capture(peer, endpoint, frame):
        sent.append(frame)
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    resp = run(r._dispatch({"op": "send", "to": "em", "text": "probe", **req}))
    return resp, sent, r


@portable
def test_an_engine_notice_from_agent_klabauter_engine_is_delivered_stamped_agent_klabauter_engine_with_an_unbound_face(dirs, monkeypatch):
    resp, sent, r = _engine_notice_send(dirs, monkeypatch, **{"as": "agent-klabauter-engine", "engine_notice": True})
    assert resp["ok"] is True and len(sent) == 1, resp
    assert "not a registered session" not in str(resp)
    content = sent[0]["message"]["content"]
    assert 'from-name="agent-klabauter-engine"' in content and "probe" in content and "via Unimatrix transport" not in content
    assert r.transport_sources.get("transport-x", "") == ""  # no session is bound to reply through the face


@portable
@pytest.mark.parametrize("sender", ["cli", "em", "someone-else"])
def test_an_engine_notice_from_any_other_sender_is_refused(dirs, monkeypatch, sender):
    resp, sent, _r = _engine_notice_send(dirs, monkeypatch, **{"as": sender, "engine_notice": True})
    assert resp["ok"] is False and "engine notices require the fixed agent-klabauter-engine sender" in resp["error"]
    assert sent == []


@portable
@pytest.mark.parametrize("extra", [{"as_target": "t1"}, {"as_session": "em"}, {"as_session_explicit": True}])
def test_an_engine_notice_carrying_a_session_binding_is_refused(dirs, monkeypatch, extra):
    resp, sent, _r = _engine_notice_send(dirs, monkeypatch, **{"as": "agent-klabauter-engine", "engine_notice": True, **extra})
    assert resp["ok"] is False and "fixed agent-klabauter-engine sender" in resp["error"] and sent == []


@portable
def test_a_non_notice_send_from_agent_klabauter_engine_is_still_refused(dirs, monkeypatch):
    resp, sent, _r = _engine_notice_send(dirs, monkeypatch, **{"as": "agent-klabauter-engine"})
    assert resp["ok"] is False and "not a registered session" in resp["error"] and sent == []


def _roll_call_home(tmp_path, monkeypatch, **opened):
    """Point the roll-call record home at tmp_path and open each `{id: now}` record there."""
    from coordinator_core.group_em import gem_home, roll_call
    home = tmp_path / "gem-home"
    monkeypatch.setattr(gem_home, "resolve_home", lambda: home)
    for rid, now in opened.items():
        roll_call.open_roll_call(rid, {}, "ask", deadline_minutes=60, now=now, home=home)
    return home


@portable
def test_a_send_as_a_roll_call_party_is_delivered_for_an_open_id_stamped_with_the_party(dirs, tmp_path, monkeypatch):
    _roll_call_home(tmp_path, monkeypatch, **{"rc-open": time.time()})
    resp, sent, _r = _engine_notice_send(dirs, monkeypatch, **{"as": "roll-call-rc-open", "roll_call_id": "rc-open"})
    assert resp["ok"] is True and len(sent) == 1, resp
    content = sent[0]["message"]["content"]
    assert 'from-name="roll-call-rc-open"' in content and "probe" in content and "via Unimatrix transport" not in content


@portable
@pytest.mark.parametrize("opened", [{}, {"rc-old": 1.0}])
def test_a_send_as_a_roll_call_party_is_refused_for_an_unknown_or_closed_id(dirs, tmp_path, monkeypatch, opened):
    _roll_call_home(tmp_path, monkeypatch, **opened)
    rid = "rc-old" if opened else "rc-none"
    resp, sent, _r = _engine_notice_send(dirs, monkeypatch, **{"as": f"roll-call-{rid}", "roll_call_id": rid})
    assert resp["ok"] is False and rid in resp["error"] and sent == []


@portable
@pytest.mark.parametrize("req", [
    {"as": "roll-call-rc-open"},
    {"as": "roll-call-rc-open", "roll_call_id": ""},
    {"as": "em", "roll_call_id": "rc-open"},
    {"as": "roll-call-rc-other", "roll_call_id": "rc-open"},
    {"as": "roll-call-rc-open", "roll_call_id": "rc-open", "engine_notice": True},
    {"as": "roll-call-rc-open", "roll_call_id": "rc-open", "as_target": "t1"},
])
def test_a_roll_call_sender_without_its_own_open_roll_call_id_is_refused(dirs, tmp_path, monkeypatch, req):
    _roll_call_home(tmp_path, monkeypatch, **{"rc-open": time.time()})
    resp, sent, _r = _engine_notice_send(dirs, monkeypatch, **req)
    assert resp["ok"] is False and sent == []


@portable
def test_an_inbound_far_message_from_a_roll_call_party_is_routed_without_a_local_record(dirs, tmp_path, monkeypatch):
    _roll_call_home(tmp_path, monkeypatch)
    r = pr.Router([{"name": "codex-a", "vendor": "agy", "target": "conv-1"}], sessions_dir=dirs / "sessions",
                  state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})
    seen = []

    async def turn(peer, text, addressed=None, source_name=None):
        seen.append((peer, source_name, text))
        return "NO_REPLY_YET"
    monkeypatch.setattr(r, "turn", turn)
    frame = pr._contract().build_frame(str(dirs / "far.sock"), "roll-call-rc-far", "check-in", from_box="far-box")
    run(r.handle_inbound("codex-a", frame))
    assert [(p, s) for p, s, _t in seen] == [("codex-a", "roll-call-rc-far")]


def _transport_router(dirs, monkeypatch):
    """A router with transport `t` bridging source session `em` and destination `other`; deliveries captured."""
    sent = []
    em_sock = str(dirs / "em.sock")
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": em_sock, "startedAt": 1}))
    (dirs / "sessions" / "other.json").write_text(json.dumps(
        {"name": "other", "pid": os.getpid(), "messagingSocketPath": str(dirs / "other.sock"), "startedAt": 1}))
    r = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps",
                  adapters={})
    r.transport_sources["t"], r.transport_targets["t"] = "em", "other"

    async def capture(peer, endpoint, frame):
        sent.append((endpoint, frame))
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    return r, sent, em_sock


@portable
def test_transport_return_forwards_a_reply_once_and_drops_a_twice_wrapped_loop(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    other = str(dirs / "other.sock")
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", "hello")))
    assert [e for e, _ in sent] == [em_sock]
    looped = "[forwarded message from a] [forwarded message from b] hello"
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", looped)))
    assert len(sent) == 1


@portable
def test_transport_return_drops_a_frame_that_would_go_back_to_its_own_sender(dirs, monkeypatch):
    r, sent, _ = _transport_router(dirs, monkeypatch)
    run(r.handle_transport_inbound("t", pr._contract().build_frame(str(dirs / "stale.sock"), "em", "echo")))
    assert sent == []


@portable
def test_transport_return_drops_a_body_already_relayed_by_its_destination(dirs, monkeypatch):
    r, sent, _ = _transport_router(dirs, monkeypatch)
    other = str(dirs / "other.sock")
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", "[em via Unimatrix transport] hello")))
    assert sent == []
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", "[x via Unimatrix transport] hello")))
    assert len(sent) == 1


def _reply_via_peer(r, em_sock, text):
    r.peers["codex-a"] = {"name": "codex-a", "vendor": "codex", "target": THR_1}
    origin_id = r._transport_identity("em")
    run(r._route_peer_reply("codex-a", text, em_sock, "em", "em", None, origin_id, set()))


@portable
def test_a_reply_delivered_directly_is_not_forwarded_again_by_the_transport_face(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    other = str(dirs / "other.sock")
    _reply_via_peer(r, em_sock, "answer")
    assert [e for e, _ in sent] == [em_sock]
    body = "[reply] codex-a: answer"
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", body)))
    assert len(sent) == 1
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", body)))
    assert len(sent) == 2, "a repeat of the reply is a new delivery, not the already-delivered one"


@portable
def test_a_direct_reply_noted_with_surrounding_whitespace_still_matches_its_transport_copy(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    r._note_direct_reply("  [reply] codex-a: answer \n", "ep")
    assert r._seen_direct_reply("[reply] codex-a: answer", "ep") is True
    assert r._seen_direct_reply("[reply] codex-a: answer", "ep") is False


@portable
def test_a_transport_reply_never_delivered_directly_and_a_plain_message_still_forward(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    other = str(dirs / "other.sock")
    _reply_via_peer(r, em_sock, "answer")
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", "[reply] codex-a: different")))
    run(r.handle_transport_inbound("t", pr._contract().build_frame(other, "other", "hello")))
    assert len(sent) == 3


@portable
def test_hop_chain_names_the_leading_relays_outermost_first():
    assert pr.hop_chain("[forwarded message from a] [b via Unimatrix transport] x") == ["a", "b"]
    assert pr.hop_chain("x [forwarded message from a]") == []


@portable
def test_hop_count_counts_only_leading_relay_markers():
    assert pr.hop_count("[forwarded message from a] [b via Unimatrix transport] x") == 2
    assert pr.hop_count("x [forwarded message from a]") == 0


@portable
def test_send_receipt_names_the_session_reached_and_its_box(dirs, monkeypatch):
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": str(dirs / "em.sock"), "startedAt": 1,
         "unimatrixFarSeen": int(time.time() * 1000), **FAR_ROW}))
    r = pr.Router([{"name": "codex-a", "vendor": "agy", "target": "conv-1"}], sessions_dir=dirs / "sessions",
                  state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})

    async def capture(peer, endpoint, frame):
        return None
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    (dirs / "sessions" / "me.json").write_text(json.dumps(
        {"name": "me", "pid": os.getpid(), "messagingSocketPath": str(dirs / "me.sock"), "startedAt": 1}))
    resp = run(r._dispatch({"op": "send", "as": "me", "to": "em", "text": "hello"}))
    assert resp["ok"] is True and resp["reached"] == "em" and resp["reached_box"]


@portable
def test_transport_send_to_an_unknown_name_is_refused_not_routed_elsewhere(dirs, monkeypatch):
    r, sent, _ = _transport_router(dirs, monkeypatch)
    resp = run(r._dispatch({"op": "send", "as": "cli", "to": "nobody", "text": "hello"}))
    assert resp["ok"] is False and "reached" not in resp and sent == []


@portable
def test_a_reply_to_a_transport_face_name_resolves_to_its_origin_session(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    routed = []

    async def via_transport(sender, to, text):
        routed.append((sender, to))
        return {"ok": True, "written": True}
    monkeypatch.setattr(r, "_transport_send_to_session", via_transport)
    resp = run(r._dispatch({"op": "send", "as": "other", "to": "t", "text": "reply"}))
    assert resp["ok"] is True and routed == [("other", "em")], (resp, routed)


@portable
def test_a_transport_face_whose_origin_has_no_registered_session_is_refused_naming_the_origin(dirs, monkeypatch):
    r, sent, _ = _transport_router(dirs, monkeypatch)
    r.transport_sources["u"], r.transport_origins["u"] = None, "cli"
    resp = run(r._dispatch({"op": "send", "as": "other", "to": "u", "text": "reply"}))
    assert resp["ok"] is False and "cli" in resp["error"] and "transport face" in resp["error"] and sent == []


@portable
def test_reply_name_aliases_a_transport_face_to_its_owning_session_and_refuses_a_sourceless_one(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    r.transport_sources["u"], r.transport_origins["u"] = None, "cli"
    rows = r._session_rows()
    assert r._reply_name("t", None, rows) == "em"
    assert r._reply_name("u", None, rows) == ""
    assert r._reply_name("nobody", None, rows) == ""
    assert r._reply_name("nobody", "no-such-target", rows) == ""


@portable
def test_reply_name_send_as_a_transport_face_is_stamped_with_the_owning_session_and_replies_back(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    resp = run(r._dispatch({"op": "send", "as": "t", "to": "other", "text": "question"}))
    assert resp["ok"] is True, resp
    stamped = sent[0][1]["message"]["content"].split('from="', 1)[1].split('"', 1)[0]
    name = stamped.split(".")[0]
    assert name == "em" and r.resolve_sender(name)
    back = run(r._dispatch({"op": "send", "as": "other", "to": name, "text": "answer"}))
    assert back["ok"] is True, back


@portable
def test_reply_name_cli_bound_by_as_target_to_a_live_row_is_stamped_with_that_rows_name(dirs, monkeypatch):
    r, sent, _ = _transport_router(dirs, monkeypatch)
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": str(dirs / "em.sock"), "startedAt": 1,
         "sessionId": "sid-em"}))
    assert r._reply_name("cli", "sid-em", r._session_rows()) == "em"
    assert r._reply_name("cli", "sid-other", r._session_rows()) == ""


@portable
def test_reply_name_codex_subagent_is_stamped_with_its_root_parents_registered_name(dirs, monkeypatch):
    async def go():
        log = []
        r = v2_router(dirs, monkeypatch, log)
        resp = await r._dispatch({"op": "send", "as_target": THR_V2, "as": "cli", "to": "agy-a", "text": "status?"})
        assert resp["ok"] is True
        assert log[0][1].startswith("[codex-root] status?") and f"codex-{THR_V2}" not in log[0][1]
        assert r.peers["codex-root"]["target"] == THR_ROOT
        r.peer_stale = lambda name: False
        back = await r._dispatch({"op": "send", "as": "agy-a", "to": "codex-root", "text": "answer"})
        assert back["ok"] is True, back
    run(go())


@portable
def test_reply_name_codex_subagent_whose_root_is_not_a_registered_session_is_refused(dirs, monkeypatch):
    async def go():
        log = []
        r = v2_router(dirs, monkeypatch, log)
        del r.peers["codex-root"]
        resp = await r._dispatch({"op": "send", "as_target": THR_V2, "as": "cli", "to": "agy-a", "text": "status?"})
        assert resp["ok"] is False and "not a registered session" in resp["error"] and log == []
    run(go())


@portable
def test_dead_face_source_with_no_live_process_does_not_send_and_opens_no_face(dirs, monkeypatch):
    r, sent, _ = _transport_router(dirs, monkeypatch)
    (dirs / "sessions" / "ghost.json").write_text(json.dumps(
        {"name": "ghost", "pid": DEAD_AGY_PID, "messagingSocketPath": str(dirs / "ghost.sock"), "startedAt": 1}))
    opened = []

    async def face(source, destination):
        opened.append(source)
        return "transport-x"
    monkeypatch.setattr(r, "_transport_face", face)
    resp = run(r._dispatch({"op": "send", "as": "ghost", "to": "other", "text": "hello"}))
    assert resp["ok"] is False and "ghost has no live process; not sent" in resp["error"]
    assert sent == [] and opened == []
    live = run(r._dispatch({"op": "send", "as": "em", "to": "other", "text": "hello"}))
    assert live["ok"] is True and len(sent) == 1 and opened == ["em"]


@pytest.mark.parametrize("limit", [1, 64])
def test_physical_and_named_transport_returns_survive_restart_at_capacity(box, monkeypatch, limit):
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", limit)

    async def go():
        a, b = FakeSender(str(box / "a.sock")), FakeSender(str(box / "b.sock"))
        register_session(box, "alpha", a.path)
        register_session(box, "beta", b.path)
        r = make_router(box, {}, peers=[])

        async def send(source, destination, text):
            return await asyncio.to_thread(pr.request_line, r.ctl,
                                           {"op": "send", "as": source, "to": destination, "text": text})

        try:
            await r.start()
            first = await send("alpha", "beta", "question")
            assert first["ok"], first
            face = first["sender"]
            endpoint = r.endpoint_of(face)
            assert face in r.transport_servers and face in r.transport_origins
            before = await send("beta", face, "first return")
            assert before["ok"] and before["sender"] == face
            await until(lambda: len(a.frames) == 1)
            await r.stop()
            r = make_router(box, {}, peers=[])
            await r.start()
            assert set(r.transport_servers) == {face}
            old_token = pr._roster().recipient_token(endpoint, r.sessions_dir)
            await r.stop()
            r = make_router(box, {}, peers=[])
            await r.start()
            assert set(r.transport_servers) == {face}
            token = pr._roster().recipient_token(endpoint, r.sessions_dir)
            assert token and old_token and token != old_token
            stale_auth = (json.dumps({"type": "auth", "token": old_token}) + "\n").encode()
            frame = frame_to(box, b.path, "beta", "physical return")
            refusal = await asyncio.to_thread(pr.request_line, endpoint, frame, 2, stale_auth)
            assert not refusal["ok"]
            post_frame(endpoint, frame)
            await until(lambda: len(a.frames) == 2)
            assert "physical return" in a.contents()[-1]
            repeat = await send("alpha", face, "next question")
            assert repeat["ok"] and repeat["sender"] == face
            await until(lambda: len(b.frames) == 2)
            assert "next question" in b.contents()[-1]
            path = box / "sessions" / "beta.json"
            row = json.loads(path.read_text())
            path.write_text(json.dumps({**row, "sessionId": "replacement"}))
            assert not (await send("beta", face, "wrong sender"))["ok"]
            assert not (await send("alpha", face, "wrong receiver"))["ok"]
            await r.handle_transport_inbound(face, frame)
            assert len(a.frames) == len(b.frames) == 2
            assert face not in r.transport_released and face in r.transport_origins
        finally:
            await r.stop()
            a.close()
            b.close()
    run(go())


@portable
def test_a_reply_to_a_transport_face_name_still_resolves_after_a_router_restart(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r, "_stop_face", lambda name: asyncio.sleep(0))
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    face = run(r._transport_face("em", "other"))
    (dirs / "state").mkdir(exist_ok=True)
    assert face != "t" and r.transport_origins[face]["source"] == "em"
    reborn = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps",
                       adapters={})
    assert face not in reborn.transport_sources and face not in reborn.transport_origins
    reborn._load_transport_origins()
    routed = []

    async def via_transport(sender, to, text):
        routed.append((sender, to))
        return {"ok": True, "written": True}
    monkeypatch.setattr(reborn, "_transport_send_to_session", via_transport)
    resp = run(reborn._dispatch({"op": "send", "as": "other", "to": face, "text": "reply"}))
    assert resp["ok"] is True and routed == [("other", "em")], (resp, routed)
    source_path = dirs / "sessions" / "em.json"
    replacement = json.loads(source_path.read_text())
    replacement["sessionId"] = "replacement"
    source_path.write_text(json.dumps(replacement))
    resp = run(reborn._dispatch({"op": "send", "as": "other", "to": face, "text": "reply"}))
    assert resp["ok"] is False and routed == [("other", "em")]
    reborn.transport_origins[face] = "gone-session"
    resp = run(reborn._dispatch({"op": "send", "as": "other", "to": face, "text": "reply"}))
    assert resp["ok"] is False and "gone-session" in resp["error"] and routed == [("other", "em")]


@portable
def test_transport_capacity_preserves_existing_verified_returns(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    monkeypatch.setattr(pr, "MAX_TRANSPORT_ORIGINS", 1)
    face = run(r._transport_face("em", "other"))
    assert run(r._transport_face("em", "other")) == face
    assert run(r._transport_face("other", "em")) == face
    with pytest.raises(RuntimeError, match="capacity"):
        run(r._transport_face("other", "third"))
    assert r.transport_origins[face]["source"] == "em"


def _live_sessions(dirs, *names):
    for name in names:
        (dirs / "sessions" / f"{name}.json").write_text(json.dumps(
            {"name": name, "pid": os.getpid(), "messagingSocketPath": str(dirs / f"{name}.sock"), "startedAt": 1}))


@portable
def test_transport_listener_cap_evicts_the_least_recently_used_idle_face_and_its_reply_still_routes(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    _live_sessions(dirs, "s1", "s2")
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", 2)
    del r.transport_sources["t"], r.transport_targets["t"]
    oldest = run(r._transport_face("em", "other"))
    second = run(r._transport_face("em", "s1"))
    assert run(r._transport_face("em", "other")) == oldest
    third = run(r._transport_face("em", "s2"))
    assert set(r.transport_sources) == {oldest, third} and second not in r.transport_sources
    assert second in r.transport_origins
    routed = []

    async def via_transport(sender, to, text):
        routed.append((sender, to))
        return {"ok": True, "written": True}
    monkeypatch.setattr(r, "_transport_send_to_session", via_transport)
    resp = run(r._dispatch({"op": "send", "as": "s1", "to": second, "text": "reply"}))
    assert resp["ok"] is True and routed == [("s1", "em")], (resp, routed)


@portable
def test_transport_listener_cap_never_evicts_a_face_with_a_send_in_flight(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    _live_sessions(dirs, "s1", "s2")
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", 2)
    del r.transport_sources["t"], r.transport_targets["t"]
    busy = run(r._transport_face("em", "other"))
    idle = run(r._transport_face("em", "s1"))
    r.transport_sending[busy] = 1
    third = run(r._transport_face("em", "s2"))
    assert set(r.transport_sources) == {busy, third} and idle not in r.transport_sources
    r.transport_sending[third] = 1
    with pytest.raises(RuntimeError, match="capacity"):
        run(r._transport_face("s1", "s2"))
    assert set(r.transport_sources) == {busy, third}


def _fill_transport_listeners(r, count, *, sending=False):
    names = [f"unimatrix-transport-fill{i}-on-box" for i in range(count)]
    for name in names:
        r.transport_sources[name], r.transport_targets[name] = "em", "other"
        r._transport_touch(name)
        if sending:
            r.transport_sending[name] = 1
    return names


def _local_binding(local_box, session):
    return {"source": "em", "destination": "other",
            "source_id": ["claude", local_box, session], "destination_id": ["claude", local_box, session + "-d"]}


@portable
def test_transport_64_idle_listeners_plus_one_send_evicts_the_lru_idle_one_and_delivers(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    del r.transport_sources["t"], r.transport_targets["t"]
    names = _fill_transport_listeners(r, pr.MAX_TRANSPORT_LISTENERS)
    assert pr.MAX_TRANSPORT_LISTENERS == 64 and len(r.transport_sources) == 64
    face = run(r._transport_face("em", "other"))
    assert face not in names and face in r.transport_sources
    assert names[0] not in r.transport_sources and all(n in r.transport_sources for n in names[1:])
    assert len(r.transport_sources) == pr.MAX_TRANSPORT_LISTENERS


@portable
def test_transport_tick_reaps_dead_origin_listeners_but_spares_live_and_busy_ones(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    local = pr._contract().local_box()
    bindings = {s: _local_binding(local, s) for s in ("dead", "live", "busy")}
    names = {s: r._transport_name(b) for s, b in bindings.items()}
    for s, b in bindings.items():
        r.transport_origins[names[s]] = b
        r.transport_sources[names[s]], r.transport_targets[names[s]] = b["source"], b["destination"]
        r._transport_touch(names[s])
    r.transport_sending[names["busy"]] = 1

    def witness(wanted):
        return {tuple(i) for s in ("live", "busy") for i in (bindings[s]["source_id"], bindings[s]["destination_id"])}
    monkeypatch.setattr(r, "_live_transport_identities", witness)
    run(r._reconcile_transports())
    assert names["dead"] not in r.transport_sources and names["dead"] not in r.transport_origins
    assert names["live"] in r.transport_sources and names["busy"] in r.transport_sources


@portable
def test_transport_tick_keeps_idle_listeners_below_the_keep_limit_and_expires_returns_bound_or_not(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    local = pr._contract().local_box()
    bindings = {s: _local_binding(local, s) for s in ("idle", "old-bound", "old", "busy")}
    names = {s: r._transport_name(b) for s, b in bindings.items()}
    receipts = dirs / "state" / "transport-origins"
    receipts.mkdir(parents=True)
    for s, b in bindings.items():
        r.transport_origins[names[s]] = b
        r._transport_touch(names[s])
        (receipts / (names[s] + ".json")).write_text(json.dumps(b))
    for s in ("idle", "old-bound", "busy"):
        r.transport_sources[names[s]], r.transport_targets[names[s]] = "em", "other"
    r.transport_sending[names["busy"]] = 1
    now = time.monotonic()
    r.transport_used_at[names["idle"]] = now - pr.TRANSPORT_RETURN_WINDOW_SECONDS + 60
    for s in ("old-bound", "old", "busy"):
        r.transport_used_at[names[s]] = now - pr.TRANSPORT_RETURN_WINDOW_SECONDS - 1
    monkeypatch.setattr(r, "_live_transport_identities",
                        lambda wanted: {tuple(i) for b in bindings.values() for i in (b["source_id"], b["destination_id"])})
    run(r._reconcile_transports())
    assert names["idle"] in r.transport_sources and names["idle"] not in r.transport_released
    assert names["busy"] in r.transport_sources and names["busy"] in r.transport_origins
    for s in ("old-bound", "old"):
        assert names[s] not in r.transport_sources and names[s] not in r.transport_origins
        assert not (receipts / (names[s] + ".json")).exists()


def _bound_sessions(r, sessions):
    """Saved, bound, idle conversations in least-recently-used order, all with live endpoints."""
    local = pr._contract().local_box()
    bindings = {s: _local_binding(local, s) for s in sessions}
    names = {s: r._transport_name(b) for s, b in bindings.items()}
    for s, b in bindings.items():
        r.transport_origins[names[s]] = b
        r.transport_sources[names[s]], r.transport_targets[names[s]] = b["source"], b["destination"]
        r._transport_touch(names[s])
    return names, {tuple(i) for b in bindings.values() for i in (b["source_id"], b["destination_id"])}


@portable
def test_transport_tick_releases_the_oldest_idle_listeners_down_to_the_keep_limit_and_never_rebinds_them(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", 4)
    names, live = _bound_sessions(r, ["s0", "s1", "s2", "s3"])
    monkeypatch.setattr(r, "_live_transport_identities", lambda wanted: live)
    bound = []
    monkeypatch.setattr(r, "_bind_transport_face", lambda name: asyncio.sleep(0, bound.append(name)))
    r._transport_touch(names["s0"])
    run(r._reconcile_transports())
    assert set(r.transport_sources) == {names["s0"], names["s2"], names["s3"]}
    assert names["s1"] in r.transport_released and names["s1"] in r.transport_origins
    r._release_transport(names["s2"], forget=True)
    run(r._reconcile_transports())
    assert names["s1"] not in r.transport_sources and bound == []


@portable
def test_transport_tick_stops_releasing_when_the_rest_have_a_send_in_flight(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", 2)
    names, live = _bound_sessions(r, ["s0", "s1", "s2"])
    monkeypatch.setattr(r, "_live_transport_identities", lambda wanted: live)
    r.transport_sending.update({names["s0"]: 1, names["s1"]: 1})
    run(r._reconcile_transports())
    assert set(r.transport_sources) == {names["s0"], names["s1"]}


@portable
def test_transport_tick_restores_saved_listeners_only_up_to_the_keep_limit(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", 4)
    _, live = _bound_sessions(r, ["s0", "s1", "s2", "s3"])
    r.transport_sources.clear()
    r.transport_targets.clear()
    monkeypatch.setattr(r, "_live_transport_identities", lambda wanted: live)
    monkeypatch.setattr(r, "_bind_transport_face", lambda name: asyncio.sleep(0))
    run(r._reconcile_transports())
    assert len(r.transport_sources) == 3


@portable
@pytest.mark.parametrize("path", ["capacity", "fd-budget"])
def test_a_listener_released_for_room_keeps_its_return_and_is_not_rebound_by_the_tick(dirs, monkeypatch, path):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    names, live = _bound_sessions(r, ["s0"])
    monkeypatch.setattr(r, "_live_transport_identities", lambda wanted: live)
    bound = []
    monkeypatch.setattr(r, "_bind_transport_face", lambda name: asyncio.sleep(0, bound.append(name)))
    if path == "capacity":
        r._reclaim_transport_listener()
    else:
        r.fd_budget.admit("transport", names["s0"])
        run(r._fd_evict(names["s0"]))
    assert names["s0"] in r.transport_released and names["s0"] in r.transport_origins
    run(r._reconcile_transports())
    assert not r.transport_sources and bound == []


@portable
def test_rebinding_a_released_reverse_face_at_the_cap_takes_a_slot_first(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    del r.transport_sources["t"], r.transport_targets["t"]
    monkeypatch.setattr(pr, "MAX_TRANSPORT_LISTENERS", 1)
    monkeypatch.setattr(r, "_bind_transport_face", lambda name: asyncio.sleep(0))
    names, _ = _bound_sessions(r, ["s0", "s1"])
    r._release_listener_for_room(names["s0"])
    b = r.transport_origins[names["s0"]]
    monkeypatch.setattr(r, "_transport_binding", lambda source, destination, rows: {
        "source": b["destination"], "destination": b["source"],
        "source_id": b["destination_id"], "destination_id": b["source_id"]})
    assert run(r._transport_face("other", "em")) == names["s0"]
    assert set(r.transport_sources) == {names["s0"]} and names["s1"] in r.transport_released

    r._release_listener_for_room(names["s0"])
    r.transport_sources[names["s1"]] = "s1"
    r.transport_sending[names["s1"]] = 1
    with pytest.raises(RuntimeError, match="capacity"):
        run(r._transport_face("other", "em"))
    assert set(r.transport_sources) == {names["s1"]} and names["s0"] in r.transport_released


@portable
def test_a_used_transport_listener_is_not_the_first_the_fd_budget_evicts(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r.fd_budget, "_clock", iter(range(10)).__next__)
    r.fd_budget.admit("transport", "first-bound")
    r.fd_budget.admit("transport", "second-bound")
    r._transport_touch("first-bound")
    assert r.fd_budget.lru_idle(("transport",)) == "second-bound"


@portable
def test_transport_refusal_at_a_cap_of_all_busy_listeners_names_its_holders(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    del r.transport_sources["t"], r.transport_targets["t"]
    names = _fill_transport_listeners(r, pr.MAX_TRANSPORT_LISTENERS, sending=True)
    for i, name in enumerate(names[:3]):
        r.transport_origins[name] = {"source": "em", "destination": "other",
                                     "source_id": ["claude", "machine-a", f"s{i}"], "destination_id": None}
    with pytest.raises(RuntimeError) as err:
        run(r._transport_face("em", "other"))
    text = str(err.value)
    assert "capacity" in text and "listener cap 64" in text and "64 open, 64 with a send in flight" in text
    assert "machine-a=3" in text and "oldest idle listener: none" in text
    assert len(r.transport_sources) == 64


@portable
def test_transport_origin_cap_forgets_the_least_recently_used_unbound_origin_and_its_receipt(dirs, monkeypatch):
    r, _, _ = _transport_router(dirs, monkeypatch)
    _live_sessions(dirs, "s1", "s2")
    monkeypatch.setattr(r, "_spawn_face", lambda name: asyncio.sleep(0))
    monkeypatch.setattr(pr, "MAX_TRANSPORT_ORIGINS", 2)
    del r.transport_sources["t"], r.transport_targets["t"]
    oldest = run(r._transport_face("em", "other"))
    second = run(r._transport_face("em", "s1"))
    receipt = dirs / "state" / "transport-origins" / (oldest + ".json")
    assert receipt.exists()
    r._release_transport(oldest, forget=False)
    r._release_transport(second, forget=False)
    third = run(r._transport_face("em", "s2"))
    assert set(r.transport_origins) == {second, third}
    assert not receipt.exists() and oldest not in r.transport_used


@portable
def test_a_transport_face_is_never_a_delivery_target(dirs, monkeypatch):
    r, sent, em_sock = _transport_router(dirs, monkeypatch)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    resp = run(r._dispatch({"op": "send", "as": "other", "to": "t", "text": "reply"}))
    assert resp.get("ok") is True and sent and all(ep == em_sock for ep, _ in sent), (resp, sent)
    assert r.endpoint_of("t") not in [ep for ep, _ in sent], sent


@portable
def test_routable_from_swaps_only_the_wrapper_address_and_keeps_frame_from():
    frame = pr._contract().build_frame(r"\\.\pipe\LOCAL\cc-msg-x", "codex-a", 'body from="uds:keep"')
    out = pr.routable_from(frame, 'na"me')
    assert out["from"] == frame["from"]
    assert out["message"]["content"].startswith('<cross-session-message from="na\'me" from-name="codex-a"')
    assert 'body from="uds:keep"' in out["message"]["content"]
    assert frame["message"]["content"].startswith('<cross-session-message from="uds:')  # input frame untouched


def test_peer_send_to_unknown_session_fails_and_other_senders_turn_still_replies(box):
    async def go():
        r = make_router(box, echo_adapters())
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            bad = await r._dispatch({"op": "send", "as": "codex-a", "to": "nobody", "text": "hi"})
            assert bad["ok"] is False
            self_send = await r._dispatch({"op": "send", "as": "codex-a", "to": "codex-a", "text": "hi"})
            assert self_send["ok"] is False and "cannot send to self" in self_send["error"]
            post_frame(r.endpoint_of("agy-a"), frame_to(box, s.path, "em", "question"))
            await until(lambda: len(s.frames) == 1)
            assert "\n[reply] agy-a: " in s.contents()[0]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_peers_json_codex_thread_held_by_a_tui_routes_to_the_queue_not_the_daemon(box):
    """Daemon socket up (not consulted) + a held writer lock: a TUI thread's message is held for the hook with tui=True; a free lock leaves it unset."""
    async def go(second_pid):
        seen = []

        async def codex(peer, text):
            seen.append((peer["target"], peer.get("tui")))
            return "ok"
        locks = box / "cx"
        fd = hold(locks / f"{THR_1}.lock")
        (locks / f"{THR_2}.lock").write_text("")
        peers = PEERS + [{"name": "codex-b", "vendor": "codex", "target": THR_2, "codexPid": second_pid}]
        sender = FakeSender(str(box / "s.sock"))
        register_session(box, "em", sender.path)
        r = pr.Router(peers, sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters={"codex": codex, "agy": codex}, codex_locks_dir=locks)
        await r.start()
        try:
            for peer in ("codex-a", "codex-b"):
                await r._dispatch({"op": "send", "as": "em", "to": peer, "text": "hi"})
            await until(lambda: r.outbox.get("codex-a", {}).get("held") and seen)
            held_peer = r.outbox["codex-a"]["p"]
        finally:
            sender.close()
            os.close(fd)
            await r.stop()
        assert held_peer["target"] == THR_1 and held_peer.get("tui") is True
        assert seen == [(THR_2, None)]
        assert "tui" not in r.peers["codex-a"]
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as holder:
        try:
            run(go(holder.pid))
        finally:
            holder.stdin.close()


def test_list_op_names_peers_and_live_sessions_but_not_the_router_faces(box, monkeypatch):
    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        s = FakeSender(str(box / "s.sock"))
        try:
            register_session(box, "em", s.path)
            checked = []
            original = r.external_codex_sendable

            def check(entry, **kw):
                checked.append(entry["name"])
                return original(entry, **kw)

            monkeypatch.setattr(r, "external_codex_sendable", check)
            resp = await r._dispatch({"op": "list"})
            assert checked.count("em") == 1
            assert resp["ok"] is True
            assert resp["peers"] == ["agy-a", "codex-a"] and resp["sessions"] == ["em"]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_footer_snapshot_uses_the_listed_local_codex_route_with_a_native_session_id(box, monkeypatch):
    from coordinator_core.tui_status import fields

    r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "router", endpoint_dir=box / "eps",
                  adapters=echo_adapters())
    monkeypatch.setattr(fields, "peers_path", lambda: box / "peers.json")
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda endpoint: endpoint == "live-endpoint")
    rows = [{"name": "codex-native", "vendor": "codex", "session_id": THR_1,
             "pid": os.getpid(), "messagingSocketPath": "live-endpoint"},
            {"name": "codex-unreachable", "vendor": "codex", "session_id": THR_2,
             "pid": os.getpid(), "messagingSocketPath": "closed-endpoint"}]
    monkeypatch.setattr(r, "_session_rows", lambda: rows)

    async def go():
        assert fields.resolve_name("codex", [THR_1]) is None
        await r.start()
        try:
            listing = await r._dispatch({"op": "list"})
            assert listing["reachable"] == ["codex-native"]
            assert fields.resolve_name("codex", [THR_1]) == "codex-native"
            assert fields.resolve_name("codex", [THR_2]) is None
        finally:
            await r.stop()

    run(go())


def _listed(name, box=None):
    """The roster name of a Claude row: `<name>-<box slug>`, the slug being the first dot label of the box (default: the patched local host)."""
    label = (box or pr._contract().box_id(socket.gethostname())).split(".")[0].lower()
    return f"{name}-{re.sub(r'[^a-z0-9]+', '-', label).strip('-')[:12].rstrip('-')}"


def _write_claude_row(box, sid, name, source, endpoint):
    row = {"name": name, "nameSource": source, "sessionId": sid, "cwd": "/work/agent-klabauter",
           "pid": os.getpid(), "messagingSocketPath": endpoint}
    (box / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(row), encoding="utf-8")
    return row


def test_a_retitled_claude_session_keeps_its_minted_roster_name_and_sender_stamp(box, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "testbox.local")
    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    title = "Recovery project agent-klabauter handoff pickup"
    r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "router", endpoint_dir=box / "eps",
                  adapters=echo_adapters())
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda endpoint: endpoint == "bg-endpoint")
    _write_claude_row(box, sid, "agent-klabauter-1d", "derived", "bg-endpoint")
    assert [row["name"] for row in r.roster_rows("cli")[1]] == [_listed("agent-klabauter-1d")]
    registry = _write_claude_row(box, sid, title, "auto", "bg-endpoint")

    _, rows = r.roster_rows("cli")
    assert [row["name"] for row in rows] == [_listed("agent-klabauter-1d")]
    assert rows[0]["title"] == title
    assert r.resolve_send_target("agent-klabauter-1d")["endpoint"] == "bg-endpoint"
    assert r.resolve_send_target("agent-klabauter-2cb8")["endpoint"] == "bg-endpoint"
    assert not r.resolve_send_target(title)["ok"]
    frame = {"from": title, "sender": "bg-endpoint", "text": "hi"}
    monkeypatch.setattr(pr._contract(), "parse_inbound",
                        lambda frame, with_reply_to=False: ("bg-endpoint", title, "hi", ""), raising=True)
    assert r._inbound_origin(frame)[1] == "agent-klabauter-1d"
    assert json.loads((box / "sessions" / f"{os.getpid()}.json").read_text(encoding="utf-8")) == registry


def test_a_retitled_session_without_a_memo_lists_under_the_folder_hex_projection(box, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "testbox.local")
    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "router", endpoint_dir=box / "eps",
                  adapters=echo_adapters())
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda endpoint: endpoint == "bg-endpoint")
    _write_claude_row(box, sid, "Some other title", "user", "bg-endpoint")
    assert [row["name"] for row in r.roster_rows("cli")[1]] == [_listed("agent-klabauter-2cb8")]


def test_a_bg_session_auto_title_gets_an_address_shaped_footer_name_that_reaches_it(box, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "testbox.local")
    from coordinator_core.tui_status import fields

    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "router", endpoint_dir=box / "eps",
                  adapters=echo_adapters())
    monkeypatch.setattr(fields, "peers_path", lambda: box / "peers.json")
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda endpoint: endpoint == "bg-endpoint")
    rows = [{"name": "Recovery project agent-klabauter handoff pickup", "nameSource": "auto", "kind": "bg",
             "sessionId": sid, "cwd": "/Users/x/X/agent-klabauter", "pid": os.getpid(),
             "messagingSocketPath": "bg-endpoint"}]
    monkeypatch.setattr(r, "_session_rows", lambda *a, **k: rows)

    async def go():
        await r.start()
        try:
            await r._publish_footer_routes()
            assert fields.resolve_name("claude", [sid]) == _listed("agent-klabauter-2cb8")
            assert r.resolve_send_target("agent-klabauter-2cb8", rows=rows)["endpoint"] == "bg-endpoint"
        finally:
            await r.stop()

    run(go())


def test_face_entries_carry_their_peers_vendor(box):
    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            stamped = {}
            for f in (box / "sessions").glob("*.json"):
                e = json.loads(f.read_text())
                stamped[e["name"]] = e.get("vendor")
            assert stamped == {"codex-a": "codex", "agy-a": "agy"}
        finally:
            await r.stop()
    run(go())


SPELLINGS = ["Machine-b.local", "machine-b", "Machine-b", "machine-b-lan.local"]


@pytest.mark.parametrize("host", SPELLINGS)
def test_box_identity_is_one_value_across_hostname_spellings(box, monkeypatch, host):
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    assert pr.readable_peer_name("agy", "conv-1", "/x/repo").endswith("-on-machine-b")
    peer = {"name": "x", "vendor": "codex", "target": THR_1}
    reg = pr.Registration("x", str(box / "eps" / "x.sock"), str(box / "sessions"), vendor="codex", peer=peer)
    assert reg.data["box"] == "machine-b"

    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            resp = await r._dispatch({"op": "list"})
            assert {d["box"] for n, d in resp["details"].items() if n in ("agy-a", "codex-a")} == {"machine-b"}
        finally:
            await r.stop()
    run(go())


@pytest.mark.parametrize("far_box,local,expected", [
    ("Machine-b.local", "machine-b", False),
    ("machine-b-lan", "Machine-b.local", False),
    ("mac-mini.local", "Machine-b.local", True),
])
def test_far_row_check_compares_box_ids_not_raw_hostnames(box, monkeypatch, far_box, local, expected):
    monkeypatch.setattr(socket, "gethostname", lambda: local)
    roster = pr._roster()
    entry = {"name": "far", "vendor": "codex", "unimatrixRemote": "me@far", "macSocketPath": "uds:/x.sock",
             "box": far_box, "pid": os.getpid(), "farPid": 812, "procStart": roster.proc_start(os.getpid()),
             "pidDomain": roster.pid_domain(), "messagingSocketPath": "ep"}
    r = make_router(box, echo_adapters())
    assert pr.Router.external_codex_sendable(r, entry) is expected


def test_registration_without_a_vendor_writes_no_vendor_field(box):
    reg = pr.Registration("x", str(box / "eps" / "x.sock"), str(box / "sessions"))
    assert reg.data["vendor"] == "unknown"
    peer = {"name": "x", "vendor": "codex", "target": THR_1}
    assert pr.Registration("x", "e", str(box / "sessions"), vendor="codex", peer=peer).data["vendor"] == "codex"
    with pytest.raises(ValueError):
        pr.Registration("x", "e", str(box / "sessions"), vendor="codex")


def test_list_agents_has_one_row_per_reachable_name_with_box_and_vendor(box, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "testbox.local")
    em = _listed("em")

    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        s = FakeSender(str(box / "s.sock"))
        try:
            register_session(box, "em", s.path)
            (box / "sessions" / "far.json").write_text(json.dumps(
                {"name": "far-codex", "pid": os.getpid(), "messagingSocketPath": s.path,
                 "unimatrixBox": "machine-b", "unimatrixVendor": "codex"}))
            resp = await r._dispatch({"op": "list", "as": "cli"})
            rows = {a["name"]: a for a in resp["agents"]}
            assert sorted(rows) == sorted(["codex-a", em, "far-codex"])
            assert resp["reachable"] == ["codex-a", "em", "far-codex"]
            here = r.roster_rows("cli")[1][0]["box"]
            assert rows["codex-a"] == {"name": "codex-a", "box": here, "vendor": "codex", "this_box": True}
            assert rows[em] == {"name": em, "box": here, "vendor": "claude", "this_box": True}
            assert rows["far-codex"] == {"name": "far-codex", "box": "machine-b", "vendor": "codex",
                                         "this_box": "machine-b" == here}
            assert resp["peers"] and resp["sessions"] == ["em", "far-codex"] and "ready" in resp
        finally:
            s.close()
            await r.stop()
    run(go())


def test_list_agents_carries_a_mistral_peer_target_and_no_other_vendor_target(box):
    sid = "11111111-2222-3333-4444-555555555555"
    peers = [{"name": "vibe-row", "vendor": "mistral", "target": sid},
             {"name": "codex-a", "vendor": "codex", "target": THR_1}]
    r = make_router(box, echo_adapters(), peers=peers)
    _, rows = r.roster_rows("cli", {"vibe-row": True, "codex-a": True})
    by = {a["name"]: a for a in rows}
    assert by["vibe-row"]["target"] == sid
    assert "target" not in by["codex-a"]


class ReplyServer:
    """A session-socket stand-in that reads one frame, then writes `reply` (or nothing)."""

    def __init__(self, path, reply=b""):
        self.frames = []
        self.reply = reply
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(path)
        self.srv.listen(4)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if buf:
                self.frames.append(json.loads(buf.splitlines()[0]))
            if self.reply:
                c.sendall(self.reply)
            c.close()

    def close(self):
        self.srv.close()


def test_reachable_is_ready_peers_plus_sessions_with_an_existing_endpoint(box):
    async def go():
        r = make_router(box, echo_adapters())
        s = FakeSender(str(box / "s.sock"))
        try:
            register_session(box, "em", s.path)
            register_session(box, "stale", str(box / "gone.sock"))
            assert r.roster_rows("cli")[0] == ["codex-a", "em"]  # agy-a has no leg; stale has no socket
            assert r.roster_rows("em")[0] == ["codex-a"]
            resp = await r._dispatch({"op": "list", "as": "cli"})
            assert resp["reachable"] == ["codex-a", "em"] and "stale" not in resp["reachable"]
        finally:
            s.close()
    run(go())


def _mirror_row(box, file, name, sock_path, **extra):
    """A bridge mirror (far-socket or remote field) is listed only with a fresh far-seen stamp."""
    seen = {"unimatrixFarSeen": int(time.time() * 1000)} if extra.get("macSocketPath") or extra.get("unimatrixRemote") else {}
    if extra.get("macSocketPath"):
        # A roster-made mirror names its live supervisor, else `mirror_orphaned` hides it from every listing.
        seen.update(unimatrixRosterPid=os.getpid(), unimatrixRosterProcStart=pr._roster().proc_start(os.getpid()))
    (box / "sessions" / f"{file}.json").write_text(json.dumps(
        {"name": name, "pid": os.getpid(), "messagingSocketPath": sock_path, "startedAt": 1, **seen, **extra}))


def test_a_relay_pushed_mirror_with_no_bridge_is_listed_mirror_only_and_a_bridged_one_is_not(box):
    async def go():
        r = make_router(box, echo_adapters())
        s1, s2 = FakeSender(str(box / "s1.sock")), FakeSender(str(box / "s2.sock"))
        try:
            _mirror_row(box, "push", "g-em.lan-a", s1.path, unimatrixMirror=True, unimatrixBox="boxa")
            _mirror_row(box, "bridge", "g-em.lan-b", s2.path, unimatrixMirror=True, unimatrixBox="boxb",
                        unimatrixRemote="me@boxb", macSocketPath="/far.sock")
            rows = {a["name"]: a for a in (await r._dispatch({"op": "list", "as": "cli"}))["agents"]}
            assert rows[_listed("g-em.lan-a", "boxa")]["mirror_only"] is True
            assert "mirror_only" not in rows[_listed("g-em.lan-b", "boxb")] and "mirror_only" not in rows["codex-a"]
        finally:
            s1.close()
            s2.close()
    run(go())


def _list_states(box, monkeypatch, capsys, resp):
    spec = importlib.util.spec_from_file_location("unimatrix_send_far_live", BIN / "unimatrix-send.py")
    us = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(us)

    class _Router:
        ROUTER_ENDPOINT_SEED = "x"

        def endpoint_path(self, seed, d=None):
            return "ctl"

        def request_line(self, ctl, req):
            return resp

    entries = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((box / "sessions").glob("*.json"))]
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "_router", lambda: _Router())
    assert us.main(["--list"]) == 0
    rows = [ln.split("\t") for ln in capsys.readouterr().out.strip().split("\n")[1:] if "\t" in ln]
    return {cols[0]: cols[4] for cols in rows}


def test_a_push_only_mirror_with_a_fresh_far_liveness_stamp_lists_as_a_session_and_an_expired_one_stays_mirror_only(box, monkeypatch, capsys):
    async def go():
        r = make_router(box, echo_adapters())
        s1, s2 = FakeSender(str(box / "s1.sock")), FakeSender(str(box / "s2.sock"))
        try:
            now = time.time()
            _mirror_row(box, "fresh", "g-em.machine-a", s1.path, unimatrixMirror=True, unimatrixBox="machine-a",
                        unimatrixFarLiveAt=now - 30)
            _mirror_row(box, "stale", "old.machine-a", s2.path, unimatrixMirror=True, unimatrixBox="machine-a",
                        unimatrixFarLiveAt=now - 3600)
            resp = await r._dispatch({"op": "list", "as": "cli"})
            rows = {a["name"]: a for a in resp["agents"]}
            fresh_name, stale_name = _listed("g-em", "machine-a"), _listed("old", "machine-a")
            assert "mirror_only" not in rows[fresh_name]
            assert rows[stale_name]["mirror_only"] is True
            states = _list_states(box, monkeypatch, capsys, resp)
            assert states[fresh_name] == "session" and states[stale_name] == "mirror-only"
        finally:
            s1.close()
            s2.close()
    run(go())


def test_a_name_with_a_bridge_row_beside_a_push_row_is_not_mirror_only(box, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "testbox.local")

    async def go():
        r = make_router(box, echo_adapters())
        s1, s2 = FakeSender(str(box / "s1.sock")), FakeSender(str(box / "s2.sock"))
        try:
            _mirror_row(box, "push", "g-em.lan", s1.path, unimatrixMirror=True)
            _mirror_row(box, "bridge", "g-em.lan", s2.path, unimatrixRemote="me@far", macSocketPath="/far.sock")
            rows = {a["name"]: a for a in r.roster_rows("cli")[1]}
            assert "mirror_only" not in rows[_listed("g-em.lan")]
        finally:
            s1.close()
            s2.close()
    run(go())


def test_cli_send_to_a_session_name_writes_the_frame_and_reports_written(box):
    async def go():
        s = ReplyServer(str(box / "s.sock"))
        register_session(box, "em", str(box / "s.sock"))
        register_session(box, "cli", str(box / "cli.sock"))
        r = make_router(box, echo_adapters(), peers=[])
        try:
            await r.start()
            resp = await r._dispatch({"op": "send", "as": "cli", "to": "em", "text": "hello"})
            assert resp["ok"] is True and resp["written"] is True and resp["msg_id"]
            await until(lambda: len(s.frames) == 1)
            f = s.frames[0]
            assert "[cli via Unimatrix transport] hello" in f["message"]["content"]
            assert f["provenance"]["vendor"] == "transport"
        finally:
            s.close()
            await r.stop()
    run(go())


def test_send_to_a_session_that_refuses_or_resets_or_is_gone_fails_naming_the_reason(box):
    async def go():
        register_session(box, "em", str(box / "s.sock"))
        register_session(box, "cli", str(box / "cli.sock"))
        r = make_router(box, echo_adapters(), peers=[])
        send = {"op": "send", "as": "cli", "to": "em", "text": "hello"}
        await r.start()
        try:
            s = ReplyServer(str(box / "s.sock"), reply=b"ENOINBOX: no-key\n")
            try:
                bad = await r._dispatch(send)
                assert bad["ok"] is False and "transport delivery to em failed" in bad["error"] and "ENOINBOX" in bad["error"]
                assert "written" not in bad
            finally:
                s.close()
            os.unlink(str(box / "s.sock"))
            gone = await r._dispatch(send)
            assert gone["ok"] is False and "transport delivery to em failed" in gone["error"]
            unknown = await r._dispatch({**send, "to": "nobody"})
            assert unknown["ok"] is False and "no session is registered under the name nobody" in unknown["error"]
        finally:
            await r.stop()
    run(go())


def test_deliver_raises_when_the_peer_resets_before_close(monkeypatch):
    """macOS unix streams never surface a reset on a real socket, so the reset is injected."""
    class Resetting:
        def __init__(self, *a):
            pass

        def settimeout(self, t):
            pass

        def connect(self, ep):
            pass

        def sendall(self, d):
            pass

        def shutdown(self, how):
            pass

        def recv(self, n):
            raise ConnectionResetError(54, "Connection reset by peer")

        def close(self):
            pass
    monkeypatch.setattr(pr.socket, "socket", Resetting)
    with pytest.raises(ConnectionResetError):
        pr.deliver("/nowhere", b"x\n")

    class ClosedFirst(Resetting):
        def shutdown(self, how):
            raise OSError(pr.errno.ENOTCONN, "Transport endpoint is not connected")

        def recv(self, n):
            return b""
    monkeypatch.setattr(pr.socket, "socket", ClosedFirst)
    pr.deliver("/nowhere", b"x\n")  # the peer read the whole frame and closed before the half-close


def test_deliver_accepts_silence_and_ok_reply_and_raises_on_a_refusal_line(box):
    path = str(box / "d.sock")
    data = b'{"x":1}\n'
    for reply, accepted in ((b"", True), (b'{"ok":true}\n', True), (b'{"ok":false,"error":"no"}\n', False),
                            (b"ENOINBOX: no-key\n", False)):
        s = ReplyServer(path, reply=reply)
        try:
            if accepted:
                pr.deliver(path, data)
            else:
                with pytest.raises(RuntimeError, match="refused"):
                    pr.deliver(path, data)
        finally:
            s.close()
            os.unlink(path)


def test_peer_send_identifies_itself_by_thread_id_not_name(box):
    """unimatrix-send passes the shell's CODEX_THREAD_ID / ANTIGRAVITY_CONVERSATION_ID; the router maps it to the peer."""
    async def go():
        s = FakeSender(str(box / "s.sock"))
        register_session(box, "em", s.path)
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            resp = await r._dispatch({"op": "send", "as_target": "conv-1", "as": "cli", "to": "em", "text": "answer"})
            assert resp["ok"] is True
            await until(lambda: len(s.frames) == 1)
            assert "\n[agy-a] answer\n" in s.contents()[0]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_grok_explicit_send_is_stamped_with_its_roster_name_and_replies_route_back(box, grok_root_env):
    """A send whose as_target is a Grok session id arrives as the grok peer name, not a transport face."""
    async def go():
        home = box / "grok"
        home.mkdir()
        repo = box / "myrepo"
        (repo / ".git").mkdir(parents=True)
        sid = "0123abcd-1111-2222-3333-444455556666"
        _grok_root_rows(home, [{"session_id": sid, "cwd": str(repo), "pid": os.getpid()}])
        seen = []

        async def grok(peer, text):
            seen.append(text)
            return "grok heard"
        s = FakeSender(str(box / "s.sock"))
        register_session(box, "em", s.path)
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters={**echo_adapters(), "grok": grok}, grok_home=home)
        await r.start()
        try:
            want = "grok-myrepo" + _grok_box_suffix()
            resp = await r._dispatch({"op": "send", "as_target": sid, "as": "cli", "to": "em", "text": "answer"})
            assert resp["ok"] is True and resp["written"] is True
            await until(lambda: len(s.frames) == 1)
            assert f"[{want}] answer" in s.contents()[0]
            assert "via Unimatrix transport" not in s.contents()[0] and "transport" not in resp.get("sender", "")
            back = await r._dispatch({"op": "send", "as": "em", "to": want, "text": "please continue"})
            assert back["ok"] is True and "grok heard" in back["reply"] and any("please continue" in t for t in seen)
        finally:
            s.close()
            await r.stop()
    run(go())


def test_transport_send_reports_written_when_delivered(box):
    async def go():
        s = FakeSender(str(box / "s.sock"))
        register_session(box, "em", s.path)
        register_session(box, "cli", str(box / "cli.sock"))
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            resp = await r._dispatch({"op": "send", "as": "cli", "to": "em", "text": "hello there"})
            assert resp["ok"] is True and resp["written"] is True and resp["msg_id"]
        finally:
            s.close()
            await r.stop()
    run(go())


def test_send_cli_resolves_own_target_from_host_env(tmp_path):
    import importlib.util as iu
    spec = iu.spec_from_file_location("unimatrix_send", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
    m = iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    # trap: own_target's env argument replaces os.environ wholesale, so each dict pins VIBE_HOME itself —
    # otherwise the box's live registry owns the test shell and wins over every native id asserted here.
    home = {"VIBE_HOME": str(tmp_path / "vibe")}
    assert m.own_target({**home, "CODEX_THREAD_ID": "thr-9"}) == "thr-9"
    assert m.own_target({**home, "ANTIGRAVITY_CONVERSATION_ID": "conv-9"}) == "conv-9"
    with pytest.raises(ValueError, match="no verified Muse root"):
        m.own_target({**home, "MUSE_SESSION_ID": "unverified", "CODEX_THREAD_ID": "neighbor"})
    assert m.own_target(dict(home)) == ""
    live = "f10c0dde-1111-4222-8333-444455556666"
    active = tmp_path / "vibe" / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{live}.lock.json").write_text(json.dumps({"session_id": live, "process_id": os.getpid()}),
                                              encoding="utf-8")
    held = (active / f"{live}.lock").open("a+b")
    try:
        assert pr._core_module("transport").lock_file(held)
        with pytest.raises(ValueError, match="no matching live Vibe root"):
            m.own_target({**home, "VIBE_SESSION_ID": "vibe-9"})
    finally:
        held.close()


@pytest.mark.parametrize("vendor", ["mistral", "muse"])
def test_host_router_addressed_send_and_correlated_reply(box, monkeypatch, vendor, request):
    target = "937387b3-0000-4000-8000-000000000001"
    neighbor = "937387b3-0000-4000-8000-000000000002"
    home = box / "vibe"
    helper = pr._core_module("adapters.vibe")
    monkeypatch.setenv("VIBE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(box))
    monkeypatch.setenv("XDG_DATA_HOME", str(box / "data"))
    if vendor == "mistral":
        active = home / "logs" / "session" / "active"
        active.mkdir(parents=True)
        invalid_pid = "937387b3-0000-4000-8000-000000000004"
        (active / f"{invalid_pid}.lock.json").write_text(json.dumps({
            "session_id": invalid_pid, "process_id": 1 << 80,
        }), encoding="utf-8")
        for sid in (target, neighbor, "child-not-a-root"):
            (active / f"{sid}.lock.json").write_text(json.dumps({
                "session_id": sid, "process_id": os.getpid(),
            }), encoding="utf-8")
        assert list(helper._live_roots()) == []
        for sid in (target, neighbor):
            held = (active / f"{sid}.lock").open("a+b")
            request.addfinalizer(held.close)
            assert pr._core_module("transport").lock_file(held)
        assert helper.live_sender(parent_of=lambda _: None) is None  # both roots share the fixture PID
        (active / f"{neighbor}.lock.json").write_text(json.dumps({
            "session_id": neighbor, "process_id": os.getppid(),
        }), encoding="utf-8")
        binding = box / "host-sessions" / "mistral" / f"{target}.json"
        binding.parent.mkdir(parents=True)
        binding.write_text(json.dumps({"provider": "mistral", "session_id": target,
                                       "name": "repo-mistral-box-7"}), encoding="utf-8")
    else:
        muse = pr._core_module("adapters.muse")
        native = box / "data" / "muse" / "runtime" / "muse" / "sessions"
        leases = box / "unimatrix" / "muse-legs"
        native.mkdir(parents=True)
        leases.mkdir(parents=True)
        for sid, pid in ((target, os.getpid()), (neighbor, os.getppid())):
            record = native / f"{sid}.json"
            record.write_text(json.dumps({"schema_version": 1, "session_id": sid,
                                          "target_eligibility": "message_capable",
                                          "process_generation_hint": f"pid={pid}"}))
            (leases / f"{sid}.json").write_text(json.dumps({
                "session_id": sid, "pid": pid, "proc_start": pr._liveness().proc_start(pid),
                "native_record": str(record),
            }))

    async def go():
        sender = FakeSender(str(box / "origin.sock"))
        register_session(box, "origin", sender.path)
        router = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                           endpoint_dir=box / "eps")
        await router.start()
        try:
            names = {p["target"]: name for name, p in router.peers.items() if p["vendor"] == vendor}
            assert set(names) == {target, neighbor}
            nonce = "round-trip-9f41"
            accepted = await router._dispatch({"op": "send", "as": "origin", "to": target, "text": nonce})
            assert accepted["ok"] and accepted["msg_id"] and "reply" not in accepted
            if vendor == "mistral":
                assert names[target] == "repo-mistral-box-7"
                hook = pr._load("unimatrix-vibe-hook-preagent-drain.py", "vibe_drain_test")
                assert hook.drain_for_payload(json.dumps({"session_id": neighbor})) is None
                output = json.loads(hook.drain_for_payload(json.dumps({"session_id": target})))
                body = output["hook_specific_output"]["additional_context"]
                assert body.startswith("[unimatrix from origin]")
            else:
                assert accepted["queued"] and accepted.get("written") is not True
                monkeypatch.setenv("MUSE_SESSION_ID", target)
                monkeypatch.setenv("MUSE_THREAD_ID", target)
                emissions = []
                muse.handle_hook({"hook_event_name": "UserPromptSubmit", "session_id": target}, emissions.append)
                body = emissions[0]["hookSpecificOutput"]["additionalContext"]
            assert nonce in body and "--to origin" in body

            send_cli = pr._load("unimatrix-send.py", "unimatrix_send_host_roundtrip")
            monkeypatch.setattr(send_cli, "_mirror_name", lambda _: "")
            for key in ("MUSE_SESSION_ID", "VIBE_SESSION_ID", "CODEX_THREAD_ID",
                        "ANTIGRAVITY_CONVERSATION_ID", "UNIMATRIX_GROK_SESSION_ID", "CLAUDE_SESSION_ID",
                        "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID"):
                monkeypatch.delenv(key, raising=False)
            if vendor == "muse":
                monkeypatch.setenv("MUSE_SESSION_ID", target)
                monkeypatch.setenv("MUSE_THREAD_ID", target)
            monkeypatch.setenv("CODEX_THREAD_ID", neighbor)
            assert await asyncio.to_thread(
                send_cli.main, ["--endpoint-dir", str(box / "eps"), "--to", "origin", f"echo {nonce}"],
            ) == 0
            await until(lambda: len(sender.frames) == 1)
            assert sender.frames[0]["provenance"]["target"] == target
            assert f"[{names[target]}] echo {nonce}" in sender.contents()[0]
        finally:
            sender.close()
            await router.stop()

    run(go())


@portable
@pytest.mark.parametrize("target", ["invalid-target", "937387b3-0000-4000-8000-000000000001"])
def test_unenrolled_muse_root_returns_refusal_through_its_face(tmp_path, monkeypatch, target):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    r = pr.Router([{"name": "muse-root", "vendor": "muse", "target": target}], sessions_dir=tmp_path,
                  state_dir=tmp_path / "state")
    frame = pr._contract().build_frame("/origin", "external", "challenge")
    reply, failed = _native_inbound_after_ack(r, "muse-root", frame)
    assert reply == {"ok": True}
    assert len(failed) == 1 and pr.not_handed(failed[0][-1])
    assert not (tmp_path / "unimatrix" / "muse-legs" / f"{target}.queue").exists()


@portable
@pytest.mark.parametrize("binding", ["live", "missing", "ambiguous", "stale"])
def test_claude_shell_binding_is_verified_before_naming_reply_address(dirs, monkeypatch, binding):
    row = {"name": "claude-em", "sessionId": "native-session", "pid": os.getpid(),
           "messagingSocketPath": "/s/em.sock", "vendor": "claude"}
    if binding != "missing":
        (dirs / "sessions" / "one.json").write_text(json.dumps(row))
    if binding == "ambiguous":
        (dirs / "sessions" / "two.json").write_text(json.dumps({**row, "messagingSocketPath": "/s/other.sock"}))
    if binding == "stale":
        monkeypatch.setattr(pr._liveness(), "entry_live", lambda row: False)
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": "native-session",
                              "to": "codex-a", "text": "nonce-shell"}))
    if binding == "live":
        assert result["ok"]
        assert "[claude-em] nonce-shell" in seen[0][1]
        assert "--to claude-em" in seen[0][1]
    else:
        assert not result["ok"]
        assert "sender" in result["error"]
        assert seen == []


@pytest.mark.parametrize("address,expected", [
    ("claude-em", "--to claude-em "),
    ("it's em", "--to 'it''s em' "),
    ("-x", "--to '-x' "),
    ("@x", "--to '@x' "),
])
def test_win32_reply_trailer_quotes_the_address_only_when_unsafe(monkeypatch, address, expected):
    monkeypatch.setattr(pr.sys, "platform", "win32")
    trailer = pr.wrap_inbound("codex-a", "body", reply_to=address)
    assert expected in trailer
    assert f"& '{pr.sys.executable}'" in trailer


@portable
def test_unbound_cli_does_not_advertise_a_reply_address(dirs):
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    result = run(r._dispatch({"op": "send", "as": "cli", "to": "codex-a", "text": "nonce"}))
    assert result["ok"]
    assert "--to cli" not in seen[0][1]
    assert "No verified reply address" in seen[0][1]


def _bound_session(dirs, name="claude-em", sid="native-session"):
    row = {"name": name, "sessionId": sid, "pid": os.getpid(), "messagingSocketPath": "/s/em.sock", "vendor": "claude"}
    (dirs / "sessions" / f"{name}.json").write_text(json.dumps(row))


@portable
def test_explicit_from_bound_to_the_caller_stamps_a_replyable_sender_and_the_name_resolves(dirs):
    _bound_session(dirs)
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": "native-session", "as_session": "claude-em",
                              "as_session_explicit": True, "to": "codex-a", "text": "probe"}))
    assert result["ok"], result
    assert "[claude-em] probe" in seen[0][1] and "--to claude-em" in seen[0][1]
    assert "No verified reply address" not in seen[0][1]
    assert r.resolve_send_target("claude-em").get("endpoint")


@portable
@pytest.mark.parametrize("as_target", ["someone-else", "", None])
def test_explicit_from_not_bound_to_the_caller_is_refused_never_impersonated(dirs, as_target):
    _bound_session(dirs)
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    req = {"op": "send", "as": "cli", "as_session": "claude-em", "as_session_explicit": True,
           "to": "codex-a", "text": "probe"}
    if as_target is not None:
        req["as_target"] = as_target
    result = run(r._dispatch(req))
    assert result["ok"] is False and "claude-em" in result["error"]
    assert seen == []


@portable
def test_implicit_unbound_as_session_keeps_the_unreplyable_cli_sender(dirs):
    _bound_session(dirs)
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_session": "ghost-session",
                              "to": "codex-a", "text": "probe"}))
    assert result["ok"], result
    assert "No verified reply address" in seen[0][1]


def test_claude_shell_recipient_can_reply_to_verified_identity(box):
    async def go():
        receiver = FakeSender(str(box / "claude.sock"))
        row = {"name": "claude-em", "sessionId": "native-session", "pid": os.getpid(),
               "messagingSocketPath": receiver.path, "vendor": "claude"}
        (box / "sessions" / "claude.json").write_text(json.dumps(row))
        seen = []
        r = make_router(box, echo_adapters(seen))
        await r.start()
        try:
            result = await r._dispatch({"op": "send", "as": "cli", "as_target": "native-session",
                                        "to": "agy-a", "text": "nonce-shell"})
            assert result["ok"] and "--to claude-em" in seen[0][1]
            reply = await r._dispatch({"op": "send", "as_target": "conv-1", "as": "cli",
                                       "to": "claude-em", "text": "reply-nonce-shell"})
            assert reply["ok"] and reply["written"]
            await until(lambda: receiver.frames)
            assert "reply-nonce-shell" in receiver.contents()[0]
            assert "agy-a" in json.dumps(receiver.frames[0])
        finally:
            receiver.close()
            await r.stop()
    run(go())


@portable
def test_router_send_cli_carries_claude_session_binding(monkeypatch):
    import types
    requests = []
    monkeypatch.delenv("UNIMATRIX_PEER_NAME", raising=False)
    sibling = pr._sibling
    monkeypatch.setattr(pr, "_sibling", lambda filename, modname:
                        types.SimpleNamespace(own_target=lambda: "native-session")
                        if filename == "unimatrix-send.py" else sibling(filename, modname))
    monkeypatch.setattr(pr, "request_line", lambda endpoint, request:
                        (requests.append(request) or {"ok": True, "reply": "delivered"}))
    assert pr.cmd_send(["agy-a", "nonce"]) == 0
    assert requests[0]["as_target"] == "native-session"


def test_duplicate_rows_of_one_live_session_bind_the_endpoint_that_exists(box):
    async def go():
        receiver = FakeSender(str(box / "claude.sock"))
        row = {"name": "example-game-repo-92", "sessionId": "native-session", "pid": os.getpid(), "vendor": "claude"}
        (box / "sessions" / "live.json").write_text(json.dumps({**row, "messagingSocketPath": receiver.path}))
        (box / "sessions" / "old.json").write_text(json.dumps({**row, "messagingSocketPath": str(box / "gone.sock")}))
        seen = []
        r = make_router(box, echo_adapters(seen))
        await r.start()
        try:
            result = await r._dispatch({"op": "send", "as": "cli", "as_target": "native-session",
                                        "to": "agy-a", "text": "nonce-dup"})
            assert result["ok"] and "--to example-game-repo-92" in seen[0][1]
        finally:
            receiver.close()
            await r.stop()
    run(go())


def test_ambiguous_sender_refusal_names_every_candidate_and_the_fix(dirs):
    row = {"name": "example-game-repo-92", "sessionId": "native-session", "pid": os.getpid(), "vendor": "claude"}
    (dirs / "sessions" / "one.json").write_text(json.dumps({**row, "messagingSocketPath": "/s/a.sock"}))
    (dirs / "sessions" / "two.json").write_text(json.dumps({**row, "messagingSocketPath": "/s/b.sock"}))
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": "native-session",
                              "to": "codex-a", "text": "nonce"}))
    assert not result["ok"] and seen == []
    assert "example-game-repo-92@/s/a.sock" in result["error"] and "example-game-repo-92@/s/b.sock" in result["error"]
    assert "SendMessage" in result["error"] and result["error"] != "no unique live sender binding; use native SendMessage"


def test_unmatched_sender_refusal_names_live_sessions_and_the_fix(dirs):
    other = {"name": "claude-em", "sessionId": "someone-else", "pid": os.getpid(),
             "messagingSocketPath": "/s/em.sock", "vendor": "claude"}
    (dirs / "sessions" / "em.json").write_text(json.dumps(other))
    r = make_router(dirs, echo_adapters([]))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": "native-session",
                              "to": "codex-a", "text": "nonce"}))
    assert not result["ok"]
    assert "native-session" in result["error"] and "claude-em" in result["error"]
    assert "restart the session" in result["error"]


def test_unmatched_sender_refusal_caps_the_live_session_names(dirs):
    for i in range(11):
        row = {"name": f"claude-{i:02d}", "sessionId": f"other-{i}", "pid": os.getpid(),
               "messagingSocketPath": f"/s/{i}.sock", "vendor": "claude"}
        (dirs / "sessions" / f"s{i:02d}.json").write_text(json.dumps(row))
    r = make_router(dirs, echo_adapters([]))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": "native-session",
                              "to": "codex-a", "text": "nonce"}))
    assert not result["ok"]
    assert "claude-09" in result["error"] and "claude-10" not in result["error"]


def test_detached_codex_turn_acks_at_the_echo_and_delivers_the_late_reply(box):
    async def go():
        echoed, finish = asyncio.Event(), asyncio.Event()

        async def codex(peer, text):
            peer["on_echoed"]()
            echoed.set()
            await finish.wait()
            return "late reply"

        r = make_router(box, {**echo_adapters(), "codex": codex})
        await r.start()
        try:
            late, addressed = [], {}
            r.addressed["codex-a"] = [addressed]
            item = {"msgs": [{"id": "m1", "received": time.time(), "sender": "s", "text": "t"}],
                    "text": "t", "echoed": False}
            r.outbox.setdefault("codex-a", {"inflight": None, "held": [], "failed": [], "p": r.peers["codex-a"]})
            r.outbox["codex-a"]["inflight"] = item

            async def on_reply(reply):
                late.append(reply)

            ack = await r._run_detached("codex-a", item, lambda: None, on_reply, addressed)
            assert ack == {"injected": True, "msg_id": "m1", "detached": True}
            assert late == [] and r.addressed.get("codex-a") == [addressed]
            finish.set()
            await until(lambda: late)
            assert late == ["late reply"]
            await until(lambda: "codex-a" not in r.addressed)
        finally:
            await r.stop()
    run(go())


def test_codex_timeout_marker_is_not_forwarded_as_a_reply(box):
    async def go():
        async def busy(peer, text):
            return "[unimatrix-peer-codex] no reply before timeout"
        r = make_router(box, {"codex": busy, "agy": busy})
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            post_frame(r.endpoint_of("codex-a"), frame_to(box, s.path, "em", "question"))
            await asyncio.sleep(0.7)
            assert s.frames == []
        finally:
            s.close()
            await r.stop()
    run(go())


def _send_module():
    import importlib.util as iu
    spec = iu.spec_from_file_location("unimatrix_send_c1", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
    m = iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_not_delivered_send_exits_nonzero_with_reason_and_delivered_exits_zero(box, capsys, monkeypatch):
    no_leg = ("[unimatrix-peer-agy] not handed off: this agy conversation has no leg endpoint.")

    async def agy(peer, text):
        return no_leg

    async def go():
        ad = {**echo_adapters(), "agy": agy}
        r = make_router(box, ad)
        await r.start()
        try:
            resp = await r._dispatch({"op": "send", "to": "agy-a", "text": "hello"})
            assert resp["ok"] is False and "not handed off" in resp["error"]
            m = _send_module()
            monkeypatch.setattr(m, "own_target", lambda: "")
            base = ["--endpoint-dir", str(box / "eps")]
            bad = await asyncio.to_thread(m.main, base + ["--to", "agy-a", "hello"])
            good = await asyncio.to_thread(m.main, base + ["--to", "codex-a", "hello"])
            return bad, good
        finally:
            await r.stop()
    bad, good = run(go())
    out = capsys.readouterr()
    assert bad == 1 and "not handed off" in out.err
    assert good == 0 and "sent to codex-a" in out.out and "codex saw" not in out.out


def test_list_shows_per_peer_readiness_leg_present_or_not(box, capsys, monkeypatch):
    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            resp = await r._dispatch({"op": "list"})
            assert resp["ready"] == {"agy-a": False, "codex-a": True}
            m = _send_module()
            return await asyncio.to_thread(m.main, ["--endpoint-dir", str(box / "eps"), "--list"])
        finally:
            await r.stop()
    assert run(go()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert not any(line.startswith("agy-a\t") for line in lines)  # no leg: not reachable, so not listed
    rows = [line.split("\t") for line in lines if line.count("\t") >= 4]
    assert any([r[0], r[3], r[4]] == ["codex-a", "codex", "ready"] for r in rows)


def test_scanner_repair_respawns_missing_face_and_restarts_exited_face_only(box):
    class Proc:
        def __init__(self, rc):
            self.rc = rc

        def poll(self):
            return self.rc

    async def go():
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps")
        r.peers = {"alive": {}, "dead": {}, "missing": {}}
        r.faces = {"alive": Proc(None), "dead": Proc(1)}
        calls = []

        async def spawn(name):
            calls.append(("spawn", name))

        async def restart(name):
            calls.append(("restart", name))

        r._spawn_face, r.restart_face = spawn, restart
        await r._repair_faces()
        assert sorted(calls) == [("restart", "dead"), ("spawn", "missing")]

    asyncio.run(go())


def test_pipe_delivery_peeks_for_a_refusal_within_the_hot_path_budget(monkeypatch):
    seen = []
    monkeypatch.setattr(pr._transport(), "pipe_exchange", lambda *a: seen.append(a) or b"")
    pr.deliver("\\\\.\\pipe\\LOCAL\\cc-msg-" + "a" * 32, b"{}\n")
    assert seen and seen[0][3] <= 0.1


THR_HELD = "01a1b600-0000-7000-8000-0000000000a1"
THR_OTHER = "01a1b600-0000-7000-8000-0000000000a2"


def holder_router(box, monkeypatch, peers, locks=None):
    """A router whose Codex threads read as sendable roots with an addressable rollout."""
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {
        t: ROOT_ROW for t in (THR_HELD, THR_OTHER)})
    monkeypatch.setattr(pr, "codex_rollout_addressable", lambda *a: True)
    return pr.Router(peers, sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                     adapters=echo_adapters(), codex_locks_dir=locks)


def face_reply(endpoint, frame, sessions_dir=None):
    data = (json.dumps(frame) + "\n").encode()
    sdir = sessions_dir or (Path(endpoint).parent.parent / "sessions")
    if sdir.is_dir():
        data = pr._roster().authenticated_data(endpoint, data, sdir)
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(10)
    s.connect(endpoint)
    s.sendall(data)
    s.shutdown(socket.SHUT_WR)
    buf = b""
    while chunk := s.recv(65536):
        buf += chunk
    s.close()
    return buf


@pytest.mark.parametrize("replace_at_start", [False, True])
def test_dead_holder_row_gets_no_face_even_with_its_lock_held_and_is_not_listed(box, monkeypatch, replace_at_start):
    async def go():
        cx = box / "cx"
        peers = [{"name": "codex-dead", "vendor": "codex", "target": THR_HELD, "codexPid": _dead_pid()},
                 {"name": "codex-live", "vendor": "codex", "target": THR_OTHER, "codexPid": os.getpid()}]
        fd = hold(cx / f"{THR_HELD}.lock")
        r = holder_router(box, monkeypatch, peers, cx)
        if replace_at_start:
            registry = box / "peers.json"
            registry.write_text(json.dumps([
                {**peers[0], "codexPid": os.getpid()},
                {**peers[1], "codexPid": _dead_pid()},
            ]), encoding="utf-8")
            r.peers_file = registry
        await r.start()
        try:
            await r.refresh_discovered()
            live_name = "codex-dead" if replace_at_start else "codex-live"
            dead_name = "codex-live" if replace_at_start else "codex-dead"
            assert sorted(r.faces) == [live_name] and r.discovered == set()
            resp = await r._dispatch({"op": "list"})
            assert resp["peers"] == [live_name] and dead_name not in resp["ready"]
            assert [a["name"] for a in resp["agents"]] == [live_name] and "stale" not in resp["agents"][0]
            bad = await r._dispatch({"op": "send", "to": dead_name, "text": "hello there"})
            assert bad["ok"] is False
            good = await r._dispatch({"op": "send", "to": live_name, "text": "hello there"})
            assert good["ok"] is True
        finally:
            os.close(fd)
            await r.stop()
    run(go())


def test_holder_dying_after_start_stops_the_face_on_the_next_refresh(box, monkeypatch):
    import subprocess

    async def go():
        cx = box / "cx"
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        peers = [{"name": "codex-a", "vendor": "codex", "target": THR_HELD, "codexPid": holder.pid}]
        registry = box / "peers.json"
        registry.write_text(json.dumps(peers), encoding="utf-8")
        fd = hold(cx / f"{THR_HELD}.lock")
        r = holder_router(box, monkeypatch, peers, cx)
        r.peers_file = registry
        await r.start()
        try:
            assert "codex-a" in r.faces
            ep, entry = r.endpoint_of("codex-a"), r.faces["codex-a"].reg.entry
            holder.kill()
            holder.wait()
            await r.refresh_discovered()
            assert "codex-a" not in r.faces and r.discovered == set()
            assert not os.path.exists(ep) and not os.path.exists(entry)
            await r._repair_faces()
            assert "codex-a" not in r.faces
            assert (await r._dispatch({"op": "list"}))["peers"] == []
            registry.write_text(json.dumps([{**peers[0], "codexPid": os.getpid()}]), encoding="utf-8")
            await r.refresh_discovered()
            assert r.endpoint_of("codex-a") == ep and os.path.exists(ep)
            assert "codex-a" in r.faces and "codex-a" not in r.dead_holders
            assert (await r._dispatch({"op": "send", "to": "codex-a", "text": "collaborate"}))["ok"]
        finally:
            holder.kill()
            os.close(fd)
            await r.stop()
    run(go())


def test_lock_only_codex_thread_is_listed_live_while_its_lock_is_held_and_accepts_sends(box, monkeypatch):
    async def go():
        monkeypatch.setenv("CODEX_HOME", str(box / "codex"))
        cx = box / "codex" / "thread-writer-locks"
        monkeypatch.setattr(pr._liveness(), "lock_holder_pids", lambda path: [os.getpid()])
        monkeypatch.setattr(pr._liveness(), "codex_cli_process", lambda pid: pid == os.getpid())
        name = bind_codex(box / "settings", monkeypatch, THR_HELD)[THR_HELD]
        fd = hold(cx / f"{THR_HELD}.lock")
        r = holder_router(box, monkeypatch, [], cx)
        await r.start()
        try:
            await r.refresh_discovered()
            assert list(r.peers) == [name] and name in r.faces
            resp = await r._dispatch({"op": "list"})
            assert resp["agents"] == [{"name": name, "box": pr._contract().local_box(), "vendor": "codex",
                                       "this_box": True}]
            ok = await r._dispatch({"op": "send", "to": name, "text": "hello there"})
            assert ok["ok"] is True
            monkeypatch.setattr(pr._liveness(), "codex_cli_process", lambda pid: False)
            assert r.peer_stale(name)
            rejected = await r._dispatch({"op": "send", "to": name, "text": "hello there"})
            assert rejected["ok"] is False
        finally:
            os.close(fd)
            await r.stop()
    run(go())


def test_peers_file_codex_row_without_a_holder_has_no_face_or_send_route(box, monkeypatch):
    async def go():
        monkeypatch.setenv("CODEX_HOME", str(box / "empty-profile"))
        peers = [{"name": "codex-a", "vendor": "codex", "target": THR_HELD}]
        r = holder_router(box, monkeypatch, peers)
        await r.start()
        try:
            assert "codex-a" not in r.faces and r.peer_stale("codex-a")
            resp = await r._dispatch({"op": "list"})
            assert resp["peers"] == [] and resp["agents"] == []
            assert (await r._dispatch({"op": "send", "to": "codex-a", "text": "hello there"}))["ok"] is False
        finally:
            await r.stop()
    run(go())


@portable
@pytest.mark.parametrize("initial_live", [False, True])
def test_fixed_codex_holder_refresh_recovers_default_send(tmp_path, monkeypatch, initial_live):
    async def go():
        registry = tmp_path / "peers.json"
        peer = {"name": "codex-a", "vendor": "codex", "target": THR_HELD, "role": "em",
                "codexPid": os.getpid() if initial_live else 99999999,
                "codexProcStart": "old-start"}
        registry.write_text(json.dumps([peer]), encoding="utf-8")
        live_birth = ["old-start" if initial_live else "new-start"]
        monkeypatch.setattr(pr._liveness(), "codex_holder_live", lambda row:
                            None if "codexPid" not in row else row["codexPid"] == os.getpid()
                            and row.get("codexProcStart") == live_birth[0])
        r = pr.Router([dict(peer)], sessions_dir=tmp_path / "sessions", peers_file=registry)
        spawned, stopped, turns = [], [], []

        async def spawn(name):
            spawned.append(name)
            r.faces[name] = object()

        async def stop(name):
            stopped.append(name)
            r.faces.pop(name, None)

        async def turn(name, text, **_kw):
            turns.append((name, text))
            return "collaboration received"

        monkeypatch.setattr(r, "_spawn_face", spawn)
        monkeypatch.setattr(r, "_stop_face", stop)
        monkeypatch.setattr(r, "turn", turn)
        endpoint = r.endpoint_of("codex-a")
        r.faces["codex-a"] = object()
        await r.refresh_discovered()
        assert stopped == ([] if initial_live else ["codex-a"])
        assert r.peer_stale("codex-a") is (not initial_live)
        assert (await r._dispatch({"op": "send", "to": "codex-a", "text": "collaborate"}))["ok"] is initial_live

        fresh = {**peer, "codexPid": os.getpid(), "codexProcStart": "new-start"}
        live_birth[0] = "new-start"
        registry.write_text(json.dumps([fresh]), encoding="utf-8")
        await r.refresh_discovered()
        assert not r.peer_stale("codex-a") and "codex-a" not in r.dead_holders
        assert spawned == ["codex-a"]
        assert r.endpoint_of("codex-a") == endpoint
        assert r.discovered == set() and r.peers["codex-a"]["target"] == THR_HELD
        assert (await r._dispatch({"op": "send", "to": "codex-a", "text": "collaborate"}))["ok"]
        assert len(turns) == 1 + int(initial_live)
        await r.refresh_discovered()
        assert spawned == ["codex-a"]
        registry.write_text("{", encoding="utf-8")
        await r.refresh_discovered()
        assert not r.peer_stale("codex-a")

        registry.write_text("[]", encoding="utf-8")
        await r.refresh_discovered()
        assert r.peer_stale("codex-a")
        assert "codexPid" not in r.peers["codex-a"]
        assert not (await r._dispatch({"op": "send", "to": "codex-a", "text": "absent"}))["ok"]
        registry.write_text(json.dumps([fresh]), encoding="utf-8")
        await r.refresh_discovered()
        assert not r.peer_stale("codex-a")
        assert r.endpoint_of("codex-a") == endpoint
        assert spawned == ["codex-a", "codex-a"]
        assert registry.read_text(encoding="utf-8") == json.dumps([fresh])

        seen_stamps = []
        for row in ({**fresh, "target": THR_OTHER},
                    {k: v for k, v in fresh.items() if not k.startswith("codex")},
                    {**fresh, "codexPid": 99999999}):
            registry.write_text(json.dumps([row]), encoding="utf-8")
            stamp_ns = registry.stat().st_mtime_ns + 1_000_000_000 * (1 + len(seen_stamps))
            os.utime(registry, ns=(stamp_ns, stamp_ns))
            seen_stamps.append(stamp_ns)
            await r.refresh_discovered()
            assert r.peer_stale("codex-a")
            assert not (await r._dispatch({"op": "send", "to": "codex-a", "text": "collaborate"}))["ok"]
        assert len(turns) == 1 + int(initial_live)
    run(go())


@portable
@pytest.mark.parametrize("custom", [False, True])
def test_serve_retains_its_peers_registry_for_holder_refresh(tmp_path, monkeypatch, custom):
    registry = tmp_path / "peers.json"
    registry.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(pr, "default_peers_file", lambda: registry)
    seen = []
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(pr._core_module("singleton"), "_held", [])

    async def serve(router, box_lock=None):
        seen.append(Path(router.peers_file))

    monkeypatch.setattr(pr, "serve", serve)
    assert pr.cmd_serve(["--peers", str(registry)] if custom else []) == 0
    assert seen == [registry]



def test_user_frame_to_a_live_holder_face_gets_no_reply_line(box, monkeypatch):
    async def go():
        log = []
        peers = [{"name": "codex-a", "vendor": "codex", "target": THR_HELD, "codexPid": os.getpid()}]
        r = holder_router(box, monkeypatch, peers)
        r.adapters = echo_adapters(log)
        s = FakeSender(str(box / "s.sock"))
        await r.start()
        try:
            raw = await asyncio.to_thread(face_reply, r.endpoint_of("codex-a"),
                                          frame_to(box, s.path, "em", "hello there"))
            # Exactly one line, the router's own answer: the relay reads it before it replies ok to its sender.
            lines = raw.splitlines()
            assert len(lines) == 1 and json.loads(lines[0]).get("ok") is True, raw
            await until(lambda: log)
        finally:
            s.close()
            await r.stop()
    run(go())


THR_ROOT = "01a1b629-0934-71f1-aba9-95987bbc9c6b"
THR_V2 = "01a1b62b-c998-7eb1-90fe-a2d18963d8d7"
THR_V2_ORPHAN = "01a1b62b-0000-7000-8000-0000000000ff"
REPLY_TO_ROOT = r"--to '?codex-root'? '<your reply>'$"


def v2_router(dirs, monkeypatch, log):
    spawn = lambda parent: {"cwd": "/w", "source": json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent}}}),
                            "thread_source": "subagent", "agent_path": "/root/worker"}
    rows = {THR_ROOT: ROOT_ROW, THR_V2: spawn(THR_ROOT),
            THR_V2_ORPHAN: {"cwd": "/w", "source": "subagent", "thread_source": "subagent", "agent_path": "/root/x"}}
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: rows)
    return make_router(dirs, echo_adapters(log), [{"name": "codex-root", "vendor": "codex", "target": THR_ROOT},
                                                 {"name": "agy-a", "vendor": "agy", "target": "conv-1"}])


@portable
def test_v2_subagent_sender_trailer_replies_to_its_root_parent(dirs, monkeypatch):
    async def go():
        log = []
        r = v2_router(dirs, monkeypatch, log)
        resp = await r._dispatch({"op": "send", "as_target": THR_V2, "as": "cli", "to": "agy-a", "text": "status?"})
        assert resp["ok"] is True
        trailer = log[0][1].split("\n\n")[1]
        assert re.search(REPLY_TO_ROOT, trailer)
        assert THR_V2 not in trailer.split("Reply to them with:")[1]
        assert log[0][1].startswith("[codex-root] status?")
        plain = await r._dispatch({"op": "send", "as_target": THR_ROOT, "to": "agy-a", "text": "root asks"})
        assert plain["ok"] is True and re.search(REPLY_TO_ROOT, log[1][1])
    run(go())


@portable
def test_send_to_a_v2_subagent_id_is_delivered_to_its_root_parent(dirs, monkeypatch):
    async def go():
        log = []
        r = v2_router(dirs, monkeypatch, log)
        r.peer_stale = lambda name: False
        for address in (THR_V2, f"codex-{THR_V2}"):
            resp = await r._dispatch({"op": "send", "as": "agy-a", "to": address, "text": "please look"})
            assert resp["ok"] is True
        assert [name for name, _ in log] == ["codex-root", "codex-root"]
    run(go())


@portable
def test_v2_subagent_without_a_resolvable_parent_is_refused_both_ways(dirs, monkeypatch):
    async def go():
        log = []
        r = v2_router(dirs, monkeypatch, log)
        as_sender = await r._dispatch({"op": "send", "as_target": THR_V2_ORPHAN, "to": "agy-a", "text": "hi there"})
        to_sub = await r._dispatch({"op": "send", "as": "agy-a", "to": THR_V2_ORPHAN, "text": "hi there"})
        unknown = await r._dispatch({"op": "send", "as": "agy-a", "to": "codex-unknown", "text": "hi there"})
        assert as_sender["ok"] is False and "no resolvable sendable root parent" in as_sender["error"]
        assert to_sub["ok"] is False and "no resolvable sendable root parent" in to_sub["error"]
        assert unknown["ok"] is False and "no resolvable" not in unknown["error"]
        assert log == []
    run(go())


@portable
def test_codex_root_parent_walks_chain_and_stops_on_cycles():
    sub = lambda parent: {"source": {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}}
    rows = {"a": sub("b"), "b": sub("c"), "c": ROOT_ROW, "x": sub("y"), "y": sub("x")}
    assert pr.codex_root_parent("a", rows.get) == "c"
    assert pr.codex_root_parent("x", rows.get) is None
    assert pr.codex_root_parent("c", rows.get) is None


def test_lock_peer_records_the_logging_codex_process_as_holder(tmp_path, monkeypatch):
    import sqlite3
    pr._ROLLOUT_VERDICTS.clear()
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR_LIVE: ROOT_ROW})
    bind_codex(tmp_path / "settings", monkeypatch, THR_LIVE)
    write_rollout(tmp_path, THR_LIVE, "cli")
    conn =sqlite3.connect(tmp_path / "logs_1.sqlite")
    conn.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, "
                 "ts_nanos INTEGER NOT NULL, thread_id TEXT, process_uuid TEXT)")
    conn.execute("INSERT INTO logs (ts, ts_nanos, thread_id, process_uuid) VALUES (1, 0, ?, ?)",
                 (THR_LIVE, f"pid:{os.getpid()}:u"))
    conn.commit()
    conn.close()
    d = tmp_path / "locks"
    fd = hold(d / f"{THR_LIVE}.lock")
    try:
        (peer,) = pr.load_lock_peers(d, "codex")
    finally:
        os.close(fd)
    assert peer["codexPid"] == os.getpid()
    assert pr._liveness().codex_holder_live(peer) is True


@portable
@pytest.mark.parametrize("resp,shown", [
    ({"ok": True, "msg_id": "m1", "sender": "transport"}, "delivery unconfirmed for coordinator-content-repo-50: m1 (sender=transport)"),
    ({"ok": True}, "delivery unconfirmed for coordinator-content-repo-50: no msg_id"),
])
def test_cmd_send_reply_without_reply_field_reports_delivery_and_version_mismatch(monkeypatch, capsys, resp, shown):
    monkeypatch.setattr(pr, "request_line", lambda *a, **k: resp)
    assert pr.cmd_send(["coordinator-content-repo-50", "hello"]) == 0
    out, err = capsys.readouterr()
    assert shown in out
    assert "router-version mismatch" in err and "restart the router" in err


@portable
def test_cmd_send_with_reply_field_prints_it_without_mismatch_notice(monkeypatch, capsys):
    monkeypatch.setattr(pr, "request_line", lambda *a, **k: {"ok": True, "reply": "pong"})
    assert pr.cmd_send(["peer", "hi"]) == 0
    out, err = capsys.readouterr()
    assert out.strip() == "pong" and "mismatch" not in err


@portable
def test_shutdown_op_replies_then_serve_returns_with_lease_free_and_files_gone():
    root = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp" if os.name != "nt" else None))
    for sub in ("sessions", "eps", "state"):
        (root / sub).mkdir()
    state = root / "state"
    try:
        async def go():
            r = pr.Router([], sessions_dir=root / "sessions", state_dir=state, endpoint_dir=root / "eps")
            served = asyncio.create_task(pr.serve(r))
            await until(lambda: (state / "router.pid.json").exists() and r.server is not None)
            rec = json.loads((state / "router.pid.json").read_text())
            assert rec == {"pid": os.getpid(), "procStart": pr._roster().proc_start(os.getpid()),
                           "codeDigest": pr.code_digest()}
            resp = await asyncio.to_thread(pr.request_line, r.ctl, {"op": "shutdown"})
            assert resp == {"ok": True, "pid": os.getpid(), "stopping": True}
            await asyncio.wait_for(served, 10)
            assert not (state / "router.pid.json").exists()
            probe = open(state / "router.lock", "a+b")
            try:
                assert pr._transport().lock_file(probe)
            finally:
                pr._transport().unlock_file(probe)
                probe.close()
            assert r.server is None and r.lease is None
            if os.name != "nt":
                assert list((root / "eps").iterdir()) == []
        run(go())
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_losing_the_lease_leaves_the_owners_pid_file(box):
    async def go():
        r = make_router(box, echo_adapters())
        await r.start()
        try:
            held = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps")
            with pytest.raises(RuntimeError):
                await held.start()
            assert (box / "state" / "router.pid.json").exists()  # the owner's record survives the loser's stop
            assert not r.stop_requested.is_set()
        finally:
            await r.stop()
        assert not (box / "state" / "router.pid.json").exists()
    run(go())


def _live_session(sessions, name, endpoint):
    (sessions / f"{name}.json").write_text(json.dumps(
        {"name": name, "pid": os.getpid(), "messagingSocketPath": endpoint, "sessionId": f"sid-{name}"}))


def _relay_router(tmp_path, *rows):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    for name, ep in rows:
        _live_session(sessions, name, ep)
    return pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps",
                     adapters={}), tmp_path / "state" / "unimatrix-peer-router.log"


@portable
def test_relay_target_resolves_the_named_session_not_another_live_one(tmp_path):
    r, log = _relay_router(tmp_path, ("example-game-workbench-repo-66", "/s/h66.sock"), ("agent-klabauter-a1", "/s/a1.sock"))
    out = r.resolve_relay_target("example-game-workbench-repo-66")
    assert out["ok"] and out["endpoint"] == "/s/h66.sock" and out["name"] == "example-game-workbench-repo-66"
    assert "RELAY-TARGET" in log.read_text()


@portable
def test_relay_target_unknown_name_is_refused_and_recorded_never_a_fallback(tmp_path):
    r, log = _relay_router(tmp_path, ("agent-klabauter-a1", "/s/a1.sock"))
    out = r.resolve_relay_target("example-game-workbench-repo-66")
    assert out["ok"] is False and out["recorded"] is True and "endpoint" not in out
    assert "RELAY-REFUSED example-game-workbench-repo-66" in log.read_text()
    assert out["error"] == "no session is registered under the name example-game-workbench-repo-66"
    assert "no unique" not in out["error"]
    assert r.resolve_relay_target("")["ok"] is False


@portable
def test_unique_near_miss_send_and_relay_say_did_you_mean_and_never_route(tmp_path):
    r, _ = _relay_router(tmp_path, ("claude-unreal-holo-codex-machine-a-193", "/s/h.sock"), ("agent-klabauter-a1", "/s/a1.sock"))
    typed = "example-game-workbench-repo-codex-machine-a-193"
    send = r.resolve_send_target(typed)
    assert send["ok"] is False and send["miss"] is True and "endpoint" not in send
    assert "did you mean claude-unreal-holo-codex-machine-a-193" in send["error"]
    relay = r.resolve_relay_target(typed)
    assert relay["ok"] is False and "endpoint" not in relay
    assert "did you mean claude-unreal-holo-codex-machine-a-193" in relay["error"]


@portable
def test_ambiguous_near_miss_send_and_relay_give_no_single_suggestion(tmp_path):
    r, _ = _relay_router(tmp_path, ("claude-unreal-holo-codex-machine-a-193", "/s/h.sock"),
                         ("claude-unreal-hol-codex-machine-a-193", "/s/g.sock"))
    typed = "example-game-workbench-repo-codex-machine-a-193"
    for out in (r.resolve_send_target(typed), r.resolve_relay_target(typed)):
        assert out["ok"] is False and "did you mean" not in out["error"] and "no session is registered" in out["error"]


@portable
def test_folded_send_miss_keeps_did_you_mean_alongside_an_unrelated_roster_failure(tmp_path):
    r, _ = _relay_router(tmp_path, ("claude-unreal-holo-codex-machine-a-193", "/s/h.sock"))
    r._roster_failures = lambda: [{"box": "mac-mini", "verb": "roster", "rc": 255}]
    out = run(r._dispatch_folded({"op": "send", "to": "example-game-workbench-repo-codex-machine-a-193", "as": "cli",
                                    "text": "please review the near-miss routing change"}))
    assert out["ok"] is False and "endpoint" not in out
    assert "did you mean claude-unreal-holo-codex-machine-a-193" in out["error"]
    assert "; roster failed for mac-mini (verb=roster rc=255)" in out["error"]


@portable
def test_relay_target_ambiguous_name_is_refused(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    for n, ep in enumerate(("/s/x.sock", "/s/y.sock")):
        (sessions / f"{n}.json").write_text(json.dumps({"name": "dup", "pid": os.getpid(), "messagingSocketPath": ep}))
    r = pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps", adapters={})
    out = r.resolve_relay_target("dup")
    assert out["ok"] is False and "ambiguous" in out["error"]


@portable
def test_resolve_op_answers_through_dispatch(tmp_path):
    r, _ = _relay_router(tmp_path, ("example-game-workbench-repo-66", "/s/h66.sock"))
    assert run(r._dispatch({"op": "resolve", "name": "example-game-workbench-repo-66"}))["endpoint"] == "/s/h66.sock"
    assert run(r._dispatch({"op": "resolve", "name": "nope"}))["ok"] is False


def _inode_router(box):
    return pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                     adapters={})


def _answers_on(path):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(2)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def test_router_rebinds_its_control_socket_after_the_path_is_deleted(box):
    async def go():
        r = _inode_router(box)
        await r.start()
        try:
            os.unlink(r.ctl)
            assert not os.path.exists(r.ctl)
            await r.check_control_socket()
            assert os.path.exists(r.ctl)
            assert _answers_on(r.ctl)
            assert not r.stop_requested.is_set()
        finally:
            await r.stop()
    asyncio.run(go())


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_router_rebinds_when_the_path_holds_a_different_inode(box):
    async def go():
        r = _inode_router(box)
        await r.start()
        try:
            os.unlink(r.ctl)
            open(r.ctl, "w").close()  # a plain file now owns the path
            await r.check_control_socket()
            assert _answers_on(r.ctl)
            assert os.stat(r.ctl).st_ino == r.ctl_ino
        finally:
            await r.stop()
    asyncio.run(go())


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_router_leaves_an_unchanged_control_socket_alone(box):
    async def go():
        r = _inode_router(box)
        await r.start()
        try:
            server, ino = r.server, r.ctl_ino
            await r.check_control_socket()
            assert r.server is server and r.ctl_ino == ino
            assert _answers_on(r.ctl)
        finally:
            await r.stop()
    asyncio.run(go())


@portable
def test_send_to_an_unbacked_mirror_row_is_refused_before_any_bridge_write(dirs, monkeypatch):
    (dirs / "sessions" / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": str(dirs / "em.sock"), "startedAt": 1, **FAR_ROW}))
    r = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})
    sent = []

    async def capture(peer, endpoint, frame):
        sent.append(frame)
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    resp = run(r._dispatch({"op": "send", "as": "cli", "to": "em", "text": "hello"}))
    assert resp["ok"] is False and "em" in resp["error"] and not sent


def _two_null_target_rows_on_one_endpoint(tmp_path, sid_a, sid_b):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    for n, sid in enumerate((sid_a, sid_b)):
        (sessions / f"{n}.json").write_text(json.dumps(
            {"name": "dup", "pid": os.getpid(), "messagingSocketPath": "/s/one.sock", "sessionId": sid, "target": None}))
    return pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps", adapters={})


@portable
def test_two_null_target_rows_for_different_sessions_on_one_endpoint_are_ambiguous_never_resolved(tmp_path):
    r = _two_null_target_rows_on_one_endpoint(tmp_path, "sid-live", "sid-stale")
    assert r.resolve_sender("dup") == ""
    assert r.last_refusal.startswith("ambiguous")
    out = r.resolve_relay_target("dup")
    assert out["ok"] is False and "ambiguous" in out["error"] and "endpoint" not in out


@portable
def test_short_machine_a_alias_resolves_current_mirror_and_refuses_collision(dirs):
    row = {
        **FAR_ROW, "name": "agent-a.machine-a.local", "unimatrixFarName": "agent-a",
        "unimatrixRemote": "machine-a.local", "pid": os.getpid(),
        "messagingSocketPath": "/s/machine-a.sock", "sessionId": "first",
    }
    (dirs / "sessions" / "far.json").write_text(json.dumps(row))
    router = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})
    assert router.resolve_sender("agent-a.machine-a") == "/s/machine-a.sock"
    local = {"name": "agent-a.machine-a", "pid": os.getpid(), "messagingSocketPath": "/s/other.sock", "sessionId": "second"}
    (dirs / "sessions" / "local.json").write_text(json.dumps(local))
    assert router.resolve_sender("agent-a.machine-a") == ""
    assert "ambiguous" in router.last_refusal


@portable
def test_name_dot_box_id_resolves_a_mirror_labelled_by_address_and_stays_ambiguous_on_collision(dirs):
    row = {"name": "agent-a.machine-a", "unimatrixBox": "Machine-a", "unimatrixRemote": "machine-a.local",
           "pid": os.getpid(), "messagingSocketPath": "/s/machine-a.sock", "sessionId": "first"}
    (dirs / "sessions" / "far.json").write_text(json.dumps(row))
    router = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})
    assert router.resolve_sender("agent-a.machine-a") == "/s/machine-a.sock"
    assert router.resolve_sender("agent-a.Machine-a") == "/s/machine-a.sock"
    assert router.resolve_sender("agent-a.otherbox") == ""
    second = {**row, "name": "agent-a.machine-a", "messagingSocketPath": "/s/other.sock", "sessionId": "second"}
    (dirs / "sessions" / "far2.json").write_text(json.dumps(second))
    assert router.resolve_sender("agent-a.machine-a") == ""
    assert "ambiguous" in router.last_refusal


@portable
def test_name_dot_box_name_resolves_an_ip_keyed_row_and_its_cased_spellings_exactly(dirs):
    row = {"name": "agent-a.192-168-0-144", "unimatrixBox": "gipsy", "unimatrixRemote": "192.168.0.144",
           "pid": os.getpid(), "messagingSocketPath": "/s/gipsy.sock", "sessionId": "first"}
    (dirs / "sessions" / "far.json").write_text(json.dumps(row))
    router = pr.Router([], sessions_dir=dirs / "sessions", state_dir=dirs / "state", endpoint_dir=dirs / "eps", adapters={})
    assert router.resolve_sender("agent-a.gipsy") == "/s/gipsy.sock"
    for spelled in ("agent-a.Gipsy", "agent-a.GIPSY"):
        assert router.resolve_sender(spelled) == "/s/gipsy.sock"
    assert router.resolve_sender("agent-a.machine-a") == ""


@portable
def test_two_null_target_rows_for_one_session_on_one_endpoint_still_resolve(tmp_path):
    r = _two_null_target_rows_on_one_endpoint(tmp_path, "sid-live", "sid-live")
    assert r.resolve_sender("dup") == "/s/one.sock"


@portable
def test_owned_alias_colliding_with_another_sessions_exact_name_is_refused_never_resolved(tmp_path):
    tid = "11111111-2222-3333-4444-555555555555"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    owned = {"name": "box-codex-abc-1", "pid": os.getpid(), "messagingSocketPath": "/s/codex.sock", "vendor": "codex",
             "target": tid, "sessionId": tid, "session_id": tid, "schema_version": 1, "provider": "codex",
             "address_version": 1, "box": "box", "aliases": ["shared"]}
    other = {"name": "shared", "pid": os.getpid(), "messagingSocketPath": "/s/other.sock", "sessionId": "sid-other"}
    for n, row in enumerate((owned, other)):
        (sessions / f"{n}.json").write_text(json.dumps(row))
    r = pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps", adapters={})
    assert "shared" in pr._contract().projected_addresses(owned)
    assert r.resolve_sender("shared") == ""
    assert r.last_refusal == "ambiguous: owned alias collides with another target"


class _LiveFace:
    def poll(self):
        return None


@portable
def test_relay_target_resolves_a_codex_peer_face_like_a_claude_session(tmp_path):
    # An inbound cross-box relay must reach a local Codex peer; resolve_sender skips router faces.
    r, log = _relay_router(tmp_path)
    r.peers["codex-x-1"] = {"name": "codex-x-1", "vendor": "codex", "target": "t1"}
    r.faces["codex-x-1"] = _LiveFace()
    r.peer_stale = lambda name: False
    out = r.resolve_relay_target("codex-x-1")
    assert out["ok"] and out["endpoint"] == r.endpoint_of("codex-x-1") and out["name"] == "codex-x-1"
    assert "RELAY-TARGET" in log.read_text()


@portable
def test_relay_target_refuses_a_stale_or_faceless_codex_peer(tmp_path):
    r, _ = _relay_router(tmp_path)
    r.peers["codex-x-1"] = {"name": "codex-x-1", "vendor": "codex", "target": "t1"}
    r.peer_stale = lambda name: True
    assert r.resolve_relay_target("codex-x-1")["ok"] is False
    r.peer_stale = lambda name: False
    assert r.resolve_relay_target("codex-x-1")["ok"] is False  # no live face process


@portable
def test_daemon_started_thread_metadata_is_a_sendable_root_and_children_still_are_not():
    # Observed state_5.sqlite row for a thread/start over the app-server daemon: source vscode, thread_source NULL, agent_path NULL.
    daemon_row = {"source": "vscode", "thread_source": None, "agent_path": None}
    assert pr.codex_is_sendable_root(daemon_row) is True
    assert pr.codex_is_sendable_root({**daemon_row, "agent_path": "/root/child"}) is False
    assert pr.codex_is_sendable_root({**daemon_row, "thread_source": "subagent"}) is False


@portable
def test_daemon_started_thread_with_a_held_lock_and_rollout_is_listed_as_a_codex_face(tmp_path, monkeypatch):
    from types import SimpleNamespace
    tid = "01a1fecd-d5e2-7c92-b750-72e20f6dc978"
    locks = tmp_path / "thread-writer-locks"
    locks.mkdir()
    (locks / f"{tid}.lock").write_text("held by the daemon")
    rollout = tmp_path / "sessions" / f"rollout-2026-11-21T15-51-05-{tid}.jsonl"
    rollout.parent.mkdir()
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"source": "vscode"}}) + "\n")
    row = {"id": tid, "cwd": str(tmp_path), "source": "vscode", "thread_source": None, "agent_path": None}
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {tid: row})
    monkeypatch.setattr(pr, "lock_held", lambda path: True)
    monkeypatch.setattr(pr, "_contract", lambda: SimpleNamespace(
        read_codex_address=lambda home, ident, box: {"name": "codex-daemon-face", "box": box},
        safe_alias=lambda a: True, local_box=lambda: "fixture-box", box_id=lambda b: b))
    monkeypatch.setattr(pr, "_roster", lambda: SimpleNamespace(delivery_settings_home=lambda: tmp_path))
    monkeypatch.setattr(pr, "_liveness", lambda: SimpleNamespace(codex_thread_holder=lambda home, ident: {}))
    got = pr.load_lock_peers(locks, "codex")
    assert [(p["name"], p["target"]) for p in got] == [("codex-daemon-face", tid)]


def _late_router(tmp_path, monkeypatch, peers=(), with_locks=False):
    """A router with a peers file and stubbed faces: adoption, staleness and delivery, no sockets."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx-home"))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR_HELD: ROOT_ROW, THR_OTHER: ROOT_ROW})
    (tmp_path / "sessions").mkdir(exist_ok=True)
    r = pr.Router(peers, sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                  endpoint_dir=tmp_path / "eps", adapters=echo_adapters(),
                  codex_locks_dir=(tmp_path / "cx" if with_locks else None), peers_file=tmp_path / "peers.json")

    async def spawn(name):
        r.faces[name] = object()

    async def stop(name):
        r.faces.pop(name)
    r._spawn_face, r._stop_face = spawn, stop
    return r


def _write_peers(tmp_path, *rows):
    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"peers": list(rows)}), encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # a rewrite inside one mtime tick still changes the stamp
    return path


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@portable
def test_warm_holder_survey_reuses_registry_snapshot_across_scans(tmp_path, monkeypatch):
    async def go():
        row = dict(name="codex-fixed", vendor="codex", target=THR_HELD, codexPid=101)
        hub = _late_router(tmp_path, monkeypatch, peers=[dict(row)])
        path = _write_peers(tmp_path, row)
        load = pr._contract().load_peers
        reads, holder_checks = [], []

        def count_read(filename, **kwargs):
            reads.append(filename)
            return load(filename, **kwargs)

        def check(peers):
            holder_checks.append(peers["codex-fixed"].get("codexPid"))
            return {"codex-fixed": len(holder_checks) != 2}

        monkeypatch.setattr(pr._contract(), "load_peers", count_read)
        monkeypatch.setattr(pr._liveness(), "codex_holders_live", check)
        await hub.refresh_discovered()
        await hub.refresh_discovered()
        assert len(reads) == 1 and hub.dead_holders == {"codex-fixed"}
        await hub.refresh_discovered()
        assert len(reads) == 1 and not hub.dead_holders

        before = path.stat()
        replaced = path.with_suffix(".new")
        replaced.write_bytes(path.read_bytes().replace(b"101", b"202"))
        os.utime(replaced, ns=(before.st_atime_ns, before.st_mtime_ns))
        replaced.replace(path)
        await hub.refresh_discovered()
        assert len(reads) == 2

        path.write_text("invalid json")
        await hub.refresh_discovered()
        await hub.refresh_discovered()
        assert len(reads) == 3
        path.unlink()
        await hub.refresh_discovered()
        assert len(reads) == 3
        _write_peers(tmp_path)
        await hub.refresh_discovered()
        assert len(reads) == 4
        assert holder_checks == [101, 101, 101, 202, 202, 202, 202, None]

    run(go())


@portable
def test_a_peers_row_written_after_start_is_adopted_and_delivered_to(tmp_path, monkeypatch):
    async def go():
        r = _late_router(tmp_path, monkeypatch)
        await r.refresh_discovered()
        assert r.peers == {}
        _write_peers(tmp_path, {"name": "codex-face", "vendor": "codex", "role": "em", "target": THR_HELD, "codexPid": os.getpid()})
        await r.refresh_discovered()
        assert "codex-face" in r.faces and "tui" not in r.peers["codex-face"]
        assert r.peers["codex-face"]["codexPid"] == os.getpid() and r.discovered == set()
        assert not r.peer_stale("codex-face")
        assert await r.turn("codex-face", "hello") == "codex saw: hello"
    run(go())


@portable
def test_a_lock_discovered_codex_peer_is_not_stale_while_its_lock_is_held(tmp_path, monkeypatch):
    async def go():
        r = _late_router(tmp_path, monkeypatch, with_locks=True)
        held = {"on": True}
        monkeypatch.setattr(pr, "lock_held", lambda path: held["on"])
        monkeypatch.setattr(pr._liveness(), "agy_presence_held", lambda target, presence_dir: held["on"] and target == THR_HELD)
        monkeypatch.setattr(pr._liveness(), "lock_holder_pids", lambda path: [42])
        monkeypatch.setattr(pr._liveness(), "codex_cli_process", lambda pid: pid == 42)
        r._live_discovered = lambda: {"codex-lock": {"name": "codex-lock", "vendor": "codex", "target": THR_HELD}}
        await r.refresh_discovered()
        assert r.discovered == {"codex-lock"} and not r.peer_stale("codex-lock")
        assert await r.turn("codex-lock", "hi") == pr.HELD_REPLY
        held["on"] = False
        assert r.peer_stale("codex-lock")
        assert (await r.turn("codex-lock", "hi")).startswith("not handed off")
    run(go())


@portable
def test_a_peers_row_whose_recorded_holder_is_dead_stays_stale_until_the_row_changes(tmp_path, monkeypatch):
    async def go():
        r = _late_router(tmp_path, monkeypatch)
        _write_peers(tmp_path, {"name": "codex-face", "vendor": "codex", "role": "em", "target": THR_HELD, "codexPid": _dead_pid()})
        await r.refresh_discovered()
        assert "codex-face" in r.dead_holders and "codex-face" not in r.faces and r.peer_stale("codex-face")
        assert (await r.turn("codex-face", "hi")).startswith("not handed off")
        _write_peers(tmp_path, {"name": "codex-face", "vendor": "codex", "role": "em", "target": THR_HELD, "codexPid": os.getpid()})
        await r.refresh_discovered()
        assert "codex-face" not in r.dead_holders and "codex-face" in r.faces and not r.peer_stale("codex-face")
    run(go())


@portable
def test_an_adopted_row_replaces_the_lock_discovered_peer_of_its_thread_and_carries_no_tui(tmp_path, monkeypatch):
    async def go():
        r = _late_router(tmp_path, monkeypatch, with_locks=True)
        monkeypatch.setattr(pr, "lock_held", lambda path: True)
        r._live_discovered = lambda: {"codex-lock": {"name": "codex-lock", "vendor": "codex", "target": THR_HELD}}
        await r.refresh_discovered()
        assert r.peers["codex-lock"]["tui"] is True
        _write_peers(tmp_path, {"name": "codex-face", "vendor": "codex", "role": "em", "target": THR_HELD, "codexPid": os.getpid()})
        r._live_discovered = lambda: {}
        await r.refresh_discovered()
        assert list(r.peers) == ["codex-face"] and r.discovered == set() and list(r.faces) == ["codex-face"]
        assert "tui" not in r.peers["codex-face"] and not r.peer_stale("codex-face")
    run(go())


@portable
def test_an_unreadable_peers_file_adopts_nothing_and_keeps_existing_peers(tmp_path, monkeypatch):
    async def go():
        row = {"name": "codex-a", "vendor": "codex", "target": THR_HELD, "codexPid": os.getpid()}
        r = _late_router(tmp_path, monkeypatch, peers=[row])
        (tmp_path / "peers.json").write_text("{not json", encoding="utf-8")
        await r.refresh_discovered()
        assert list(r.peers) == ["codex-a"]
    run(go())


def test_shutdown_drains_an_in_flight_send_before_the_router_stops(box):
    release = asyncio.Event()

    async def slow_codex(peer, text):
        await release.wait()
        return "late reply"

    async def go():
        register_session(box, "cli", str(box / "cli.sock"))
        r = make_router(box, {"codex": slow_codex, "agy": echo_adapters()["agy"]})
        served = asyncio.create_task(pr.serve(r))
        await until(lambda: r.server is not None and (box / "state" / "router.pid.json").exists())
        send = asyncio.create_task(asyncio.to_thread(
            pr.request_line, r.ctl, {"op": "send", "as": "cli", "to": "codex-a", "text": "hello"}))
        await until(lambda: r.inflight > 0)
        stop = await asyncio.to_thread(pr.request_line, r.ctl, {"op": "shutdown"})
        assert stop["ok"] is True
        await asyncio.sleep(0.3)
        assert not served.done() and not send.done()
        release.set()
        resp = await asyncio.wait_for(send, 10)
        await asyncio.wait_for(served, 10)
        return resp
    resp = run(go())
    assert resp["ok"] is True and "reply" not in resp and "late reply" not in json.dumps(resp)


def test_restart_verb_refreshes_installed_copies_from_the_stamp_then_restarts(tmp_path, capsys):
    stamp, dest = tmp_path / "stamp", tmp_path / "dest"
    stamp.mkdir()
    (stamp / "unimatrix-peer-router.py").write_text("# stamp router bytes\n", encoding="utf-8")
    (stamp / "unimatrix-install.py").write_text(
        "import shutil\n"
        "def install_scripts(src, dest):\n"
        "    dest.mkdir(parents=True, exist_ok=True)\n"
        "    shutil.copy2(src / 'unimatrix-peer-router.py', dest / 'unimatrix-peer-router.py')\n"
        "    return ['unimatrix-peer-router.py']\n"
        "def restart_installed_router(dest, say):\n"
        "    assert (dest / 'unimatrix-peer-router.py').read_bytes() == (dest.parent / 'stamp' / 'unimatrix-peer-router.py').read_bytes()\n"
        "    return {'stopped': 'handshake', 'old_pid': 1, 'new_pid': 2}\n", encoding="utf-8")
    assert pr.main(["--restart", "--from", str(stamp), "--dest", str(dest)]) == 0
    assert "old pid 1 new pid 2" in capsys.readouterr().out
    assert (dest / "unimatrix-peer-router.py").read_bytes() == (stamp / "unimatrix-peer-router.py").read_bytes()


def test_restart_verb_without_an_installer_beside_it_refuses_and_names_from(tmp_path, capsys):
    assert pr.main(["--restart", "--from", str(tmp_path)]) == 2
    assert "--from" in capsys.readouterr().err


@portable
def test_serve_waits_for_a_pending_delivery_task_after_shutdown():
    root = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp" if os.name != "nt" else None))
    for sub in ("sessions", "eps", "state"):
        (root / sub).mkdir()
    try:
        async def go():
            r = pr.Router([], sessions_dir=root / "sessions", state_dir=root / "state", endpoint_dir=root / "eps")
            served = asyncio.create_task(pr.serve(r))
            await until(lambda: r.server is not None and (root / "state" / "router.pid.json").exists())
            release = asyncio.Event()
            t = asyncio.create_task(release.wait())
            r.tasks.add(t)
            t.add_done_callback(r.tasks.discard)
            await asyncio.to_thread(pr.request_line, r.ctl, {"op": "shutdown"})
            await asyncio.sleep(0.3)
            assert not served.done() and not t.done()
            release.set()
            await asyncio.wait_for(served, 10)
            assert t.done() and not t.cancelled()
        run(go())
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _liveness_fixture(tmp_path, monkeypatch):
    """A settings home with a dead and a live agy row, a CODEX_HOME, and a router over those peers plus two Codex peers."""
    settings, codex_home = tmp_path / "settings", tmp_path / "codex"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    (codex_home / "thread-writer-locks").mkdir(parents=True)
    state = settings / "unimatrix"
    state.mkdir(parents=True)
    agy_dead = {"name": "agy-dead", "vendor": "agy", "target": "conv-dead"}
    agy_live = {"name": "agy-live", "vendor": "agy", "target": "conv-live"}
    (state / "peers.json").write_text(json.dumps([agy_dead, agy_live]))
    write_leg(state / "agy-legs", "conv-live")
    write_leg(state / "agy-legs", "conv-dead", pid=DEAD_AGY_PID, proc_start=None, agy_pid=DEAD_AGY_PID)
    cx_dead = {"name": "codex-dead", "vendor": "codex", "target": THR_2, "codexPid": DEAD_AGY_PID}
    cx_live = {"name": "codex-live", "vendor": "codex", "target": THR_1, "codexPid": os.getpid()}
    (tmp_path / "sessions").mkdir()
    endpoint = tmp_path / "leg.sock"
    endpoint.write_bytes(b"")
    real_sibling = pr._sibling
    monkeypatch.setattr(pr, "_sibling", lambda f, m, *a, **k: types.SimpleNamespace(leg_endpoint=lambda target: str(endpoint)) if m == "unimatrix_peer_agy_ready" else real_sibling(f, m))
    return pr.Router([agy_dead, agy_live, cx_dead, cx_live], sessions_dir=tmp_path / "sessions",
                     state_dir=tmp_path / "state", adapters={})


@portable
def test_roster_rows_drop_an_orphaned_agy_peer_and_a_dead_holder_codex_peer(tmp_path, monkeypatch):
    r = _liveness_fixture(tmp_path, monkeypatch)
    assert r.peer_readiness() == {"agy-dead": False, "agy-live": True, "codex-dead": False, "codex-live": True}
    reachable, rows = r.roster_rows("cli")
    assert reachable == ["agy-live", "codex-live"]
    assert sorted(row["name"] for row in rows) == ["agy-live", "codex-live"]


@portable
def test_roster_ready_for_live_agy_but_not_holderless_codex(tmp_path, monkeypatch):
    r = _liveness_fixture(tmp_path, monkeypatch)
    r.peers["codex-new"] = {"name": "codex-new", "vendor": "codex", "target": THR_1}
    held = _hold_presence("conv-dead")
    try:
        ready = r.peer_readiness()
    finally:
        held.close()
    assert ready["agy-dead"] is True and ready["codex-new"] is False and ready["codex-dead"] is False


def test_mistral_peer_is_ready_only_for_a_live_vibe_root(tmp_path, monkeypatch, request):
    live, dead = "937387b3-0000-4000-8000-0000000000a1", "937387b3-0000-4000-8000-0000000000a2"
    active = tmp_path / "vibe" / "logs" / "session" / "active"
    active.mkdir(parents=True)
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for sid, pid in ((live, os.getpid()), (dead, DEAD_AGY_PID)):
        (active / f"{sid}.lock.json").write_text(json.dumps({"session_id": sid, "process_id": pid}), encoding="utf-8")
    held = (active / f"{live}.lock").open("a+b")
    request.addfinalizer(held.close)
    assert pr._core_module("transport").lock_file(held)
    peers = [{"name": "vibe-live", "vendor": "mistral", "target": live},
             {"name": "vibe-dead", "vendor": "mistral", "target": dead},
             {"name": "loc-leg", "vendor": "mistral", "target": "loc-leg-1"}]
    (tmp_path / "sessions").mkdir()
    r = pr.Router(peers, sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state", adapters={})
    assert r.peer_readiness() == {"vibe-live": True, "vibe-dead": False, "loc-leg": False}


def test_code_digest_equals_the_installers_router_closure_digest():
    installer = pr._sibling("unimatrix-install.py", "unimatrix_install")
    assert pr.code_digest() == installer.router_closure_digest(pr.here())


def _face_run(box, monkeypatch, owner_pid, owner_start, observe):
    """Run a real in-process face owned by `owner_pid`; `observe(ep, pid_file)` runs while it is up and
    returns whether the face should be asked to stop; returns (face exited on its own, ep, pid_file)."""
    monkeypatch.setattr(pr, "OWNER_WATCH_S", 0.1)
    ep = str(box / "eps" / "face-owner.sock")
    pid_file = box / "sessions" / f"{os.getpid()}.json"

    async def go():
        task = asyncio.ensure_future(pr.run_face("face-owner", ep, str(box / "ctl.sock"), str(box / "sessions"),
                                                 owner_pid=owner_pid, owner_start=owner_start))
        await until(lambda: pid_file.exists() and os.path.exists(ep))
        stop_it = await observe(task)
        if stop_it:
            os.kill(os.getpid(), __import__("signal").SIGTERM)
        await asyncio.wait_for(task, 5)
        return not stop_it

    return run(go()), ep, pid_file


def test_a_face_exits_and_cleans_up_when_its_owner_process_dies(box, monkeypatch):
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        start = pr._roster().proc_start(owner.pid)

        async def observe(task):
            await asyncio.sleep(0.4)
            assert not task.done()  # live owner: still up
            owner.kill()
            owner.wait()
            return False

        exited, ep, pid_file = _face_run(box, monkeypatch, owner.pid, start, observe)
    finally:
        owner.kill()
    assert exited and not pid_file.exists() and not os.path.exists(ep)


def test_a_face_exits_when_its_owner_pid_is_alive_with_a_different_start(box, monkeypatch):
    async def observe(task):
        return False

    exited, ep, pid_file = _face_run(box, monkeypatch, os.getpid(), "not-the-real-start", observe)
    assert exited and not pid_file.exists() and not os.path.exists(ep)


@pytest.mark.skipif(os.name == "nt", reason="os.kill(SIGTERM) on Windows terminates the test process itself")
def test_a_face_whose_owner_is_alive_with_matching_start_stays_up(box, monkeypatch):
    async def observe(task):
        await asyncio.sleep(0.6)
        assert not task.done() and pid_alive_file()
        return True

    def pid_alive_file():
        return (box / "sessions" / f"{os.getpid()}.json").exists()

    exited, ep, pid_file = _face_run(box, monkeypatch, os.getpid(), pr._roster().proc_start(os.getpid()), observe)
    assert not exited and not pid_file.exists()  # only the stop signal ended it


@portable
@pytest.mark.parametrize("still_live", [True, False])
def test_suppressed_codex_alias_reopens_only_after_the_winner_leaves(tmp_path, monkeypatch, still_live):
    async def go():
        r = _late_router(tmp_path, monkeypatch)
        r.peers_file = None
        for name in ("codex-a", "codex-b"):
            r.peers[name] = dict(name=name, vendor="codex", target=THR_HELD, codexPid=123)
        monkeypatch.setattr(pr._liveness(), "codex_holders_live", lambda peers: dict.fromkeys(peers, True))
        await r._drop_dead_holders()
        calls = []

        async def spawn(name):
            calls.append(name)
            r.faces[name] = object()

        r._spawn_face = spawn
        await r._drop_dead_holders()
        assert calls == [] and r.dead_holders == {"codex-b"}
        monkeypatch.setattr(pr._liveness(), "codex_holders_live", lambda peers: dict.fromkeys(peers, still_live))
        del r.peers["codex-a"]
        await r._drop_dead_holders()
        await r._repair_faces()
        assert calls == (["codex-b"] if still_live else [])
        assert r.dead_holders == (set() if still_live else {"codex-b"})

    run(go())


@portable
@pytest.mark.parametrize("same_name", [True, False])
def test_live_router_adopts_bound_address_for_existing_legacy_thread(tmp_path, monkeypatch, same_name):
    async def go():
        name = "repo-codex-box-42"
        legacy = dict(name=name if same_name else "aaa-legacy", vendor="codex", role="em", target=THR_HELD, codexPid=os.getpid())
        bound = dict(legacy, name=name, address_version=1, schema_version=1, provider="codex",
                     session_id=THR_HELD, box="box")
        r = _late_router(tmp_path, monkeypatch)
        _write_peers(tmp_path, legacy)
        await r.refresh_discovered()
        _write_peers(tmp_path, bound)
        await r.refresh_discovered()
        assert r.peers[name]["session_id"] == THR_HELD
        assert set(r.faces) == {name}
        assert await r.turn(name, "after registration") == "codex saw: after registration"
    run(go())


@pytest.mark.parametrize("legacy_first", [True, False])
def test_cli_uses_bound_codex_name_for_both_legs_after_registration(box, legacy_first):
    async def go():
        name = "repo-codex-box-42"
        bound = dict(name=name, vendor="codex", target=THR_1, codexPid=os.getpid())
        legacy = dict(bound, name="aaa-legacy")
        other = dict(bound, name="repo-codex-box-43", target=THR_2, session_id=THR_2,
                     provider="codex", box="box", schema_version=1, address_version=1)
        rows = [legacy, bound] if legacy_first else [bound, legacy]
        seen = []
        r = make_router(box, echo_adapters(seen), [*rows, other])
        r.peers_file = str(box / "peers.json")
        await r.start()
        try:
            registered = dict(bound, session_id=THR_1, provider="codex", box="box", schema_version=1, address_version=1,
                              role="em")
            rows = [registered if row is bound else row for row in rows]
            _write_peers(box, *rows, other)
            await r.refresh_discovered()

            async def cli(target, *args):
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(Path(pr.__file__).with_name("unimatrix-send.py")),
                    "--endpoint-dir", str(box / "eps"), *args,
                    env=dict(os.environ, CODEX_THREAD_ID=target, COORDINATOR_SETTINGS_HOME=str(box / "settings"),
                             CLAUDE_CONFIG_DIR=str(box / "claude"), CODEX_HOME=str(box / "codex")),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await proc.communicate()
                assert proc.returncode == 0, err.decode()
                return out.decode()

            roster = await cli(THR_2, "--list")
            assert name + "\t" in roster and legacy["name"] + "\t" not in roster
            routes = json.loads((Path(r.state_dir) / "footer-routes.json").read_text(encoding="utf-8"))
            assert routes["codex"] == {THR_1: name, THR_2: other["name"]}
            assert "sent to" in await cli(THR_1, "--to", other["name"], "outbound proof")
            assert "sent to" in await cli(THR_2, "--to", THR_1, "return proof")
            assert any(f"[{name}] outbound proof" in text for _, text in seen)
            assert any("return proof" in text for _, text in seen)
        finally:
            await r.stop()
    run(go())


@portable
@pytest.mark.parametrize("vendor", ["muse", "mistral"])
@pytest.mark.parametrize("adapter_result", [
    "not handed off: native refused", {"written": True}, {"ok": False, "written": True, "msg_id": "forged"},
    {"queued": True, "msg_id": "native-id"},
])
def test_native_host_control_and_inbound_require_a_confirmed_receipt(tmp_path, vendor, adapter_result):
    calls = []
    async def adapter(peer, text):
        calls.append((peer["target"], text))
        return adapter_result

    r = pr.Router([{"name": "destination", "vendor": vendor, "target": "session-id"}],
                  sessions_dir=tmp_path, state_dir=tmp_path / "state", adapters={vendor: adapter})
    frame = pr._contract().build_frame("/origin", "external", "hello")
    confirmed = isinstance(adapter_result, dict) and adapter_result.get("queued")
    result = run(r._dispatch({"op": "send", "to": "destination", "text": "hello"}))
    if confirmed:
        assert result == {"ok": True, "queued": True, "msg_id": "native-id"}
    else:
        assert result["ok"] is False and result["error"]
    ack, failed = _native_inbound_after_ack(r, "destination", frame)
    assert ack == {"ok": True}
    assert len(failed) == (0 if confirmed else 1)
    assert len(calls) == 2 and all(sid == "session-id" and "hello" in text for sid, text in calls)


@portable
@pytest.mark.parametrize("accepted", [True, False])
def test_relayed_inbound_to_a_muse_whose_cli_accepts_returns_a_delivered_native_row(tmp_path, monkeypatch, accepted):
    # Preserve the historical node IDs for both hypothetical native CLI outcomes.
    sid = "01a2319b-0000-4000-8000-000000000001"
    muse = pr._core_module("adapters.muse")
    status = pr._core_module("message_status")
    observed = pr._core_module("observed_state")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID",
                "MUSE_SESSION_ID", "MUSE_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    pid = os.getpid()
    birth = pr._core_module("proc").proc_start(pid)
    generation = f"pid={pid};start={birth}"
    record = muse._native_record(sid)
    record.parent.mkdir(parents=True)
    native = {"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
              "process_generation_hint": f"pid={pid}"}
    legs = tmp_path / "unimatrix" / "muse-legs"
    legs.mkdir(parents=True)
    leg = legs / f"{sid}.json"
    owner = {"session_id": sid, "pid": pid, "proc_start": birth, "native_record": str(record)}
    queue = legs / f"{sid}.queue"
    calls = []

    def native_send(peer, text):
        calls.append((peer, text))
        return {"written": True, "delivery_state": "delivered-native"} if accepted else "native send refused"

    monkeypatch.setattr(muse, "_native_send", native_send)
    sender, box = "group-em-7", "synthetic-far"
    endpoint = str(tmp_path / "origin.sock")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "origin.json").write_text(json.dumps({
        "name": f"{sender}.{box}", "unimatrixFarName": sender, "sessionId": "far-session",
        "macSocketPath": endpoint, "unimatrixRemote": box, "unimatrixBox": box,
        "unimatrixSenderRole": "group-em", "unimatrixFarSeen": int(time.time() * 1000),
    }), encoding="utf-8")
    r = pr.Router([{"name": "muse-root", "vendor": "muse", "target": sid}], sessions_dir=sessions,
                  state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps",
                  codex_locks_dir=tmp_path / "codex" / "locks")

    def ingress():
        frame = pr._contract().build_frame(endpoint, sender, "ping", from_box=box)
        frame = pr.routable_from(frame, f"{sender}.{box}")
        frame = pr._sender_role().annotate(frame, {"role": "group-em", "status": "verified", "box": box})
        ack, failed = _native_inbound_after_ack(r, "muse-root", frame)
        assert ack == {"ok": True}
        assert not calls
        mid = frame["msg_id"]
        journal = status.after_ack_outcomes_path()
        entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        entry, = [entry for entry in entries if entry["msg_id"] == mid]
        assert (entry["peer"], entry["vendor"], entry["target"]) == ("muse-root", "muse", sid)
        assert not observed.seen_rows(mid)
        return mid, failed, entry

    # An unenrolled native root and an enrolled leg whose receiver is missing both refuse.
    if accepted:
        record.write_text(json.dumps(native), encoding="utf-8")
        reason = "Muse root is not enrolled"
    else:
        leg.write_text(json.dumps(owner), encoding="utf-8")
        reason = "Muse root is not live and enrolled"
    mid, failed, entry = ingress()
    error = f"not handed off: not-receiving: {reason}"
    assert entry["event"] == "turn-failed" and entry["error"] == error
    assert failed == [("TURN-FAILED-AFTER-ACK", "msg_id", mid, "peer", "muse-root", "error", error)]
    assert status.delivery_verdict(mid)[0] == "lost"
    assert not queue.exists() and not list((legs / "custody").glob("*"))
    assert not observed.seen_path().exists()

    record.write_text(json.dumps(native), encoding="utf-8")
    leg.write_text(json.dumps(owner), encoding="utf-8")
    wire_id, failed, entry = ingress()
    assert not failed and entry["event"] == "turn-ok" and "error" not in entry
    message, = [json.loads(line) for line in queue.read_text(encoding="utf-8").splitlines()]
    receiver_id = message["id"]
    assert pr._core_module("protocol").canonical_session_uuid(receiver_id)
    assert receiver_id not in (mid, wire_id)
    assert (message["session"], message["pid"], message["proc_start"], message["generation"]) == (sid, pid, birth, generation)
    assert message["from"] == sender
    assert message["text"].startswith(f"[Unimatrix sender role: group-em, verified]\n[{sender}] ping\n")
    custody = status.muse_custody(receiver_id)
    assert custody["state"] == "queued" and json.loads(Path(custody["path"]).read_text(encoding="utf-8")) == message
    assert status.muse_custody(wire_id) is None and not observed.seen_rows(receiver_id)
    assert status.delivery_verdict(wire_id)[0] == status.delivery_verdict(receiver_id)[0] == "pending"

    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    emissions = []
    payload = {"hook_event_name": "PostToolUse", "session_id": sid}
    muse.handle_hook(payload, emissions.append)
    muse.handle_hook(payload, emissions.append)
    emission, = emissions
    assert emission["hookSpecificOutput"]["additionalContext"] == (
        f"[unimatrix receipt {receiver_id} {generation}]\n[unimatrix from {sender}] {message['text']}")
    assert not queue.exists() and not calls
    receipt, = observed.seen_rows(receiver_id)
    assert (receipt["msg_id"], receipt["session"], receipt["generation"], receipt["stage"]) == (
        receiver_id, sid, generation, observed.MUSE_HANDED_TO_ADAPTER)
    assert not observed.seen_rows(wire_id) and not observed.seen_rows(mid)
    assert status.delivery_verdict(wire_id)[0] == status.delivery_verdict(receiver_id)[0] == "pending"


@portable
def test_conflicting_host_sender_targets_never_stamp_another_root(tmp_path):
    sid = "937387b3-0000-4000-8000-000000000001"
    peers = [{"vendor": v, "name": f"{v}-root", "target": sid} for v in ("mistral", "muse")]
    router = pr.Router(peers, sessions_dir=tmp_path, state_dir=tmp_path / "state")
    result = run(router._dispatch({"op": "send", "as_target": sid, "to": "external", "text": "reply"}))
    assert result == {"ok": False, "error": "sender session ID belongs to multiple registered hosts"}


def test_failed_pending_leg_launch_is_logged_and_frees_the_target_for_retry():
    r = pr.Router.__new__(pr.Router)
    logged = []
    r.log = lambda *a: logged.append(a)
    r.leg_started = {"conv-a", "conv-b"}

    class Child:
        def __init__(self, code):
            self.returncode = code

        def wait(self):
            return self.returncode

    r._reap_leg_start("face-a", "conv-a", Child(1))
    r._reap_leg_start("face-b", "conv-b", Child(0))
    assert r.leg_started == {"conv-b"}
    assert logged == [("PENDING-LEG-START-FAILED", "face-a", "launcher-exit", 1)]


PROMOTE_CONV = "6a1f0000-aaaa-4bbb-9ccc-0123456789ab"


class _FakeLeg:
    """A listener on the leg endpoint answering each {"text"} line with the live leg's ok reply."""

    def __init__(self, endpoint):
        self.texts = []
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(endpoint)
        self.srv.listen(4)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if buf:
                    self.texts.append(json.loads(buf)["text"])
                    conn.sendall(b'{"ok": true, "status": 200, "body": ""}\n')


class _SidecarLaunch:
    """The launcher a sidecar hub starts legs through: writes the live record and binds a fake leg."""

    CONV_RE = re.compile(r"^[A-Za-z0-9_-]+$")

    def __init__(self, endpoint):
        self.endpoint, self.legs, self.started = endpoint, [], []

    def start(self, req, roster, state):
        self.started.append(req)
        self.legs.append(_FakeLeg(self.endpoint(req["conversationId"])))
        rec = {"pid": os.getpid(), "procStart": roster.proc_start(os.getpid()), "conversation": req["conversationId"],
               "endpoint": self.endpoint(req["conversationId"]), "ls_address": "127.0.0.1:1", "mode": "live",
               "agy_pid": req["agyPid"], "agy_proc_start": req["agyProcStart"], "cwd": req.get("cwd")}
        (state / f"{req['conversationId']}.json").write_text(json.dumps(rec))


def _promotion_box(box, tmp_path, monkeypatch, record, sidecar_up):
    """A router over one pending agy leg record owned by this process; with `sidecar_up`, a real sidecar serve loop answers its handoff."""
    monkeypatch.setenv("UNIMATRIX_LOOPBACK_SOCKS", str(box / "socks"))
    (box / "socks").mkdir()
    legs = pr.default_legs_dir()
    legs.mkdir(parents=True)
    me, roster = os.getpid(), pr._roster()
    stamp = roster.proc_start(me)
    base = {"mode": "pending", "conversation": PROMOTE_CONV, "agy_pid": me, "agy_proc_start": stamp}
    (legs / f"{PROMOTE_CONV}.json").write_text(json.dumps({**base, **record(roster, stamp)}))
    launch = None
    if sidecar_up:
        spec = importlib.util.spec_from_file_location("unimatrix_agy_sidecar_promote", BIN / "unimatrix-agy-sidecar.py")
        sidecar = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sidecar)
        fresh = importlib.util.spec_from_file_location("unimatrix_roster_promote", BIN / "unimatrix-roster.py")
        leg_roster = importlib.util.module_from_spec(fresh)
        fresh.loader.exec_module(leg_roster)
        launch = _SidecarLaunch(lambda conv: leg_roster.local_endpoint(f"agy-leg-{conv}"))
        hub = sidecar.Hub(launch, roster, me, "nonce-promote")
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        records = sidecar.record_dir(roster.settings_home())
        records.mkdir(parents=True, exist_ok=True)
        sidecar.write_private_json(records / f"{me}.json",
                                   {"pid": me, "agy_pid": me, "port": srv.getsockname()[1], "nonce": "nonce-promote"})
        threading.Thread(target=sidecar.serve, args=(hub, srv, lambda pid: True), daemon=True).start()
    return legs, launch


PENDING_SHAPES = {
    "processless": lambda roster, stamp: {"spooled": True},
    "leg-process": lambda roster, stamp: {"pid": os.getpid(), "procStart": stamp, "endpoint": "x"},
}


@pytest.mark.parametrize("shape", sorted(PENDING_SHAPES))
def test_a_send_to_a_live_agy_session_with_a_pending_leg_is_promoted_and_delivered_into_the_live_leg(box, tmp_path, monkeypatch, shape):
    legs, launch = _promotion_box(box, tmp_path, monkeypatch, PENDING_SHAPES[shape], sidecar_up=True)
    name = pr.readable_peer_name("agy", PROMOTE_CONV)

    async def go():
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters=pr.default_adapters(), legs_dir=legs)
        await r.start()
        try:
            assert name in r.pending_legs and name not in r.peers
            return await r._dispatch({"op": "send", "to": name, "text": "hello live agy", "as": "cli"})
        finally:
            await r.stop()

    result = run(go())
    assert result["ok"] is True and result.get("written") is True and "queued" not in result
    assert len(launch.started) == 1 and launch.started[0]["conversationId"] == PROMOTE_CONV
    assert any("hello live agy" in t for t in launch.legs[0].texts)
    assert json.loads((legs / f"{PROMOTE_CONV}.json").read_text())["mode"] == "live"
    assert not (legs / f"{PROMOTE_CONV}.queue.jsonl").exists()


def test_a_send_to_a_pending_leg_whose_agy_process_has_no_sidecar_is_still_spooled_not_promoted(box, tmp_path, monkeypatch):
    legs, _ = _promotion_box(box, tmp_path, monkeypatch, PENDING_SHAPES["processless"], sidecar_up=False)
    name = pr.readable_peer_name("agy", PROMOTE_CONV)

    async def go():
        r = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters=pr.default_adapters(), legs_dir=legs)
        await r.start()
        try:
            return await r._dispatch({"op": "send", "to": name, "text": "hello spool", "as": "cli"})
        finally:
            await r.stop()

    result = run(go())
    assert result["ok"] is True and result["queued"] is True and "written" not in result
    assert json.loads((legs / f"{PROMOTE_CONV}.json").read_text())["mode"] == "pending"
    assert "hello spool" in (legs / f"{PROMOTE_CONV}.queue.jsonl").read_text()


@pytest.mark.parametrize("far_name", [
    "muse-fleet-4f2a9c1b7d-on-gipsy",
    "refactor-pass",
    "muse-123e4567-e89b-42d3-a456-426614174000",
])
def test_a_remote_muse_session_row_is_listed_and_addressable_on_this_box(box, far_name):
    """A Muse a far box enrolled arrives as a bridge mirror stamped vendor muse; --list serves it."""
    async def go():
        r = make_router(box, echo_adapters())
        s = FakeSender(str(box / "muse.sock"))
        try:
            mirror = f"{far_name}.gipsy"
            _mirror_row(box, "muse", mirror, s.path, unimatrixMirror=True, unimatrixBox="gipsy",
                        unimatrixRemote="me@gipsy", macSocketPath="/far-muse.sock", unimatrixFarName=far_name,
                        vendor="muse", target="123e4567-e89b-42d3-a456-426614174000")
            reachable, rows = r.roster_rows("cli", {})
            listed = {row["name"]: row for row in rows}
            assert mirror in reachable and listed[mirror]["vendor"] == "muse"
            assert "mirror_only" not in listed[mirror]
            assert r.resolve_sender(mirror) == s.path
            resp = await r._dispatch({"op": "list", "as": "cli"})
            assert mirror in resp["reachable"]
        finally:
            s.close()
    run(go())


@pytest.fixture(scope="module")
def dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _grok_peer(name, host_pid):
    return {"name": name, "vendor": "grok", "target": f"{name}-t", "pid": host_pid, "cwd": "/tmp"}


@pytest.fixture
def host_process():
    children = []

    def spawn():
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        children.append(child)
        return child
    yield spawn
    for child in children:
        child.kill()
        child.wait()


def test_gone_peer_face_is_retired_and_its_record_unlinked_in_one_scan(box, host_process, monkeypatch):
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.05)

    async def go():
        r = make_router(box, {}, peers=[])
        doomed = host_process()
        gone, live = _grok_peer("grok-gone", doomed.pid), _grok_peer("grok-live", os.getpid())
        r._live_discovered = lambda: {p["name"]: p for p in (gone, live)}
        await r.start()
        try:
            await until(lambda: "grok-gone" in r.faces and "grok-live" in r.faces)
            entry = r.faces["grok-gone"].reg.entry
            assert os.path.exists(entry)
            doomed.kill()
            doomed.wait()
            await until(lambda: "grok-gone" not in r.faces)
            assert not os.path.exists(entry)
            assert "grok-gone" in r.pruned and "grok-gone" not in r.peers and "grok-gone" not in r.discovered
            assert os.path.exists(r.faces["grok-live"].reg.entry)
            await asyncio.sleep(0.3)
            assert "grok-gone" not in r.faces and "grok-live" in r.faces
        finally:
            await r.stop()
    run(go())


def test_pruned_peer_is_adopted_again_once_discovery_drops_and_relists_it(box, host_process):
    async def go():
        r = make_router(box, {}, peers=[])
        doomed = host_process()
        peer = _grok_peer("grok-gone", doomed.pid)
        listed = {peer["name"]: peer}
        r._live_discovered = lambda: dict(listed)
        await r.start()
        try:
            await r.refresh_discovered()
            assert "grok-gone" in r.faces, open(r.log_path).read()
            await r._prune_gone_peers()
            assert "grok-gone" in r.faces and "grok-gone" not in r.pruned
            doomed.kill()
            doomed.wait()
            await r._prune_gone_peers()
            assert "grok-gone" not in r.faces and "grok-gone" in r.pruned
            await r.refresh_discovered()
            assert "grok-gone" not in r.faces
            listed.clear()
            await r.refresh_discovered()
            assert "grok-gone" not in r.pruned
            listed[peer["name"]] = _grok_peer("grok-gone", os.getpid())
            await r.refresh_discovered()
            assert "grok-gone" in r.faces
        finally:
            await r.stop()
    run(go())


def test_a_reply_written_to_the_relay_address_after_thirty_idle_minutes_reaches_the_sender(box):
    async def go():
        a, b = FakeSender(str(box / "a.sock")), FakeSender(str(box / "b.sock"))
        register_session(box, "alpha", a.path)
        register_session(box, "beta", b.path)
        r = make_router(box, {}, peers=[])

        async def send(source, destination, text):
            return await asyncio.to_thread(pr.request_line, r.ctl,
                                           {"op": "send", "as": source, "to": destination, "text": text})
        try:
            await r.start()
            first = await send("alpha", "beta", "question")
            assert first["ok"], first
            face = first["sender"]
            await until(lambda: len(b.frames) == 1)
            assert not r.transport_sending
            assert face in r.transport_servers and face not in r.transport_released
            r.transport_used_at[face] -= 31 * 60
            await r._reconcile_transports()
            assert face in r.transport_servers
            post_frame(r.endpoint_of(face), frame_to(box, b.path, "beta", "late answer"))
            await until(lambda: len(a.frames) == 1)
            assert "late answer" in a.contents()[-1]
            reply = await send("beta", "alpha", "answer")
            assert reply["ok"] and reply["sender"] == face
            assert face in r.transport_servers
        finally:
            a.close()
            b.close()
            await r.stop()
    run(go())


@pytest.mark.parametrize("source", [None, "alpha"])
def test_a_finished_send_unbinds_only_a_listener_with_no_registered_caller(box, source):
    async def go():
        r = make_router(box, {}, peers=[])
        await r.start()
        try:
            name = "unimatrix-transport-held-on-box"
            r.transport_sources[name] = source
            r.transport_targets[name] = "beta"
            await r._bind_transport_face(name)
            r._transport_started(name)
            r._transport_started(name)
            r._transport_done(name)
            assert name in r.transport_servers
            r._transport_done(name)
            assert (name in r.transport_servers) is (source is not None)
            assert (name in r.transport_released) is (source is None)
        finally:
            await r.stop()
    run(go())


def test_transport_face_of_a_gone_peer_is_released_and_its_origin_forgotten(box):
    async def go():
        a, b = FakeSender(str(box / "a.sock")), FakeSender(str(box / "b.sock"))
        register_session(box, "alpha", a.path)
        register_session(box, "beta", b.path)
        r = make_router(box, {}, peers=[])
        try:
            await r.start()
            first = await asyncio.to_thread(pr.request_line, r.ctl,
                                            {"op": "send", "as": "alpha", "to": "beta", "text": "question"})
            face = first["sender"]
            await r._prune_gone_peers()
            assert face in r.transport_servers
            (box / "sessions" / "beta.json").write_text(json.dumps(
                {"name": "beta", "pid": 2 ** 22 + 1, "messagingSocketPath": b.path, "startedAt": 1}))
            await r._prune_gone_peers()
            assert face not in r.transport_servers and face not in r.transport_origins
        finally:
            a.close()
            b.close()
            await r.stop()
    run(go())


def test_start_reaps_records_of_a_dead_router_whatever_its_endpoint_dir(box, dead_pid):
    tag = pr.hashlib.sha256(b"ghost").hexdigest()[:16]
    entry = box / "sessions" / f"{dead_pid}.{tag}.json"
    foreign = str(box / "other-eps" / "ghost.sock")
    entry.write_text(json.dumps({
        "pid": dead_pid, "sessionId": f"peer-ghost-{dead_pid}", "name": "ghost", "vendor": "grok",
        "messagingSocketPath": foreign, "pidDomain": pr._roster().pid_domain(), "procStart": "s",
        "unimatrixRouterPid": dead_pid, "unimatrixRouterStart": "s"}))
    live = box / "sessions" / f"{os.getpid()}.json"
    live.write_text(json.dumps({"pid": os.getpid(), "name": "real", "messagingSocketPath": foreign}))

    async def go():
        r = make_router(box, {}, peers=[])
        await r.start()
        await r.stop()
    run(go())
    assert not entry.exists() and live.exists()


def test_serve_releases_the_box_lock_before_the_router_lease():
    order = []

    class Lock:
        def close(self):
            order.append("box-lock")

    class StubRouter:
        def __init__(self):
            self.stop_requested = asyncio.Event()

        async def start(self):
            self.stop_requested.set()

        async def drain(self):
            order.append("drain")

        async def stop(self):
            order.append("lease")

    run(pr.serve(StubRouter(), Lock()))
    assert order == ["drain", "box-lock", "lease"]


def test_second_router_with_another_state_dir_exits_held_rc_already_running(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    singleton = pr._core_module("singleton")
    monkeypatch.setattr(singleton, "_held", [])
    handle = singleton.hold("peer-router", pr._contract().local_box())
    try:
        res = subprocess.run(
            [sys.executable, str(BIN / "unimatrix-peer-router.py"), "--state-dir", str(tmp_path / "other-state"),
             "--peers", str(tmp_path / "missing-peers.json")],
            capture_output=True, text=True, timeout=60, env=dict(os.environ, COORDINATOR_SETTINGS_HOME=str(tmp_path)))
    finally:
        handle.close()
    assert res.returncode == singleton.HELD_RC == 75
    assert "already running" in res.stderr
    assert not (tmp_path / "other-state").exists()


WORKER_THREAD = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def attributed(dirs, monkeypatch):
    """A temp settings home plus a writer for the (run, row) attribution record the runner leaves, pid defaulting to this live process."""
    home = dirs / "settings"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    records = pr._core_module("worker_records")

    def write(thread_id=None, pid=None, parent="parent-native", run="runabcdef12", row="C1"):
        records.write_attribution(thread_id, run, row, parent, pid=os.getpid() if pid is None else pid)

    return write


def _worker_send(dirs, **extra):
    seen = []
    r = make_router(dirs, echo_adapters(seen))
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": WORKER_THREAD, "to": "codex-a",
                              "text": "nonce-worker", "run": "runabcdef12", "row": "C1", **extra}))
    return result, seen


@portable
def test_attributed_worker_send_is_bound_and_replies_to_the_live_parent(dirs, attributed):
    parent = {"name": "claude-em", "sessionId": "parent-native", "pid": os.getpid(),
              "messagingSocketPath": "/s/em.sock", "vendor": "claude"}
    (dirs / "sessions" / "em.json").write_text(json.dumps(parent))
    attributed()
    result, seen = _worker_send(dirs)
    assert result["ok"]
    assert "[worker-runabcde-C1] nonce-worker" in seen[0][1]
    assert "--to claude-em" in seen[0][1]


@portable
def test_attributed_worker_with_headless_parent_states_the_reply_is_unroutable(dirs, attributed):
    attributed()
    result, seen = _worker_send(dirs)
    assert result["ok"]
    assert "[worker-runabcde-C1] nonce-worker" in seen[0][1]
    assert "No verified reply address" in seen[0][1] and "--to worker-" not in seen[0][1]


@portable
def test_attributed_worker_whose_thread_id_matches_is_bound(dirs, attributed):
    attributed(thread_id=WORKER_THREAD)
    result, _ = _worker_send(dirs)
    assert result["ok"]


@portable
@pytest.mark.parametrize("case", ["no-record", "other-thread", "dead-pid", "no-run-row"])
def test_attributed_worker_send_is_still_refused_when_the_record_does_not_hold(dirs, attributed, case):
    if case == "other-thread":
        attributed(thread_id="22222222-2222-4222-8222-222222222222")
    elif case == "dead-pid":
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        attributed(pid=child.pid)
    elif case == "no-run-row":
        attributed()
    result, seen = _worker_send(dirs, **({"run": None, "row": None} if case == "no-run-row" else {}))
    assert not result["ok"]
    assert "no unique live sender binding" in result["error"]
    assert seen == []


@portable
@pytest.mark.parametrize("extra", [{"row": "C2"}, {"run": "otherrun9999"}])
def test_attributed_worker_send_naming_another_run_or_row_is_refused(dirs, attributed, extra):
    attributed(thread_id=WORKER_THREAD)
    result, seen = _worker_send(dirs, **extra)
    assert not result["ok"] and seen == []


@portable
def test_attributed_worker_with_unfilled_thread_binds_on_run_row_and_live_pid(dirs, attributed):
    attributed(thread_id=None)
    result, seen = _worker_send(dirs)
    assert result["ok"] and "[worker-runabcde-C1]" in seen[0][1]


def _roster_worker_router(dirs, monkeypatch, *, parent_registered, mock_transport=True):
    """A router whose worker send targets the roster session `em` (not a listed peer); shell binding of the parent never resolves."""
    rows = [{"name": "em", "sessionId": "em-native", "pid": os.getpid(), "messagingSocketPath": "/s/em.sock", "vendor": "claude"}]
    if parent_registered:
        rows.append({"name": "claude-em", "sessionId": "parent-native", "pid": os.getpid(),
                     "messagingSocketPath": "/s/parent.sock", "vendor": "claude"})
    for row in rows:
        (dirs / "sessions" / f"{row['name']}.json").write_text(json.dumps(row))
    r = make_router(dirs, echo_adapters([]))
    monkeypatch.setattr(r, "shell_sender_binding", lambda session_id: ("", "no unique live sender binding"))
    routed = []

    async def via_transport(sender, to, text, **kw):
        routed.append((sender, to, text))
        return {"ok": True, "written": True, "msg_id": f"m{len(routed)}"}
    if mock_transport:
        monkeypatch.setattr(r, "_transport_send_to_session", via_transport)
    return r, routed


def _roster_worker_send(r, **extra):
    return run(r._dispatch({"op": "send", "as": "cli", "as_target": WORKER_THREAD, "to": "em",
                            "text": "nonce-worker", "run": "runabcdef12", "row": "C1", **extra}))


@portable
def test_attributed_worker_sends_through_the_registered_originating_em_once_per_message(dirs, attributed, monkeypatch):
    attributed()
    r, routed = _roster_worker_router(dirs, monkeypatch, parent_registered=True)
    first, second = _roster_worker_send(r), _roster_worker_send(r)
    assert first["ok"] and "deduplicated" not in first
    assert second["ok"] and second["deduplicated"] is True and second["msg_id"] == first["msg_id"]
    assert routed == [("claude-em", "em", "[worker-runabcde-C1] nonce-worker")]
    assert run(r._dispatch({"op": "send", "as": "cli", "as_target": WORKER_THREAD, "to": "em",
                            "text": "other", "run": "runabcdef12", "row": "C1"}))["ok"]
    assert len(routed) == 2


@portable
def test_concurrent_identical_worker_sends_deliver_once(dirs, attributed, monkeypatch):
    attributed()
    r, routed = _roster_worker_router(dirs, monkeypatch, parent_registered=True, mock_transport=False)

    async def slow_transport(sender, to, text, **kw):
        routed.append((sender, to, text))
        await asyncio.sleep(0.05)
        return {"ok": True, "written": True, "msg_id": "m1"}
    monkeypatch.setattr(r, "_transport_send_to_session", slow_transport)

    async def both():
        req = {"op": "send", "as": "cli", "as_target": WORKER_THREAD, "to": "em",
               "text": "nonce-worker", "run": "runabcdef12", "row": "C1"}
        return await asyncio.gather(r._dispatch(dict(req)), r._dispatch(dict(req)))
    first, second = run(both())
    assert len(routed) == 1
    assert first["ok"] and second["ok"]
    assert [bool(first.get("deduplicated")), bool(second.get("deduplicated"))].count(True) == 1
    assert not r.worker_sends_inflight


@portable
def test_attributed_worker_with_no_registered_em_returns_an_em_send_action_instead_of_failing(dirs, attributed, monkeypatch):
    attributed()
    r, routed = _roster_worker_router(dirs, monkeypatch, parent_registered=False)
    result = _roster_worker_send(r)
    assert result["ok"] and result["delivered"] is False and routed == []
    assert result["em_send_action"] == {"to": "em", "text": "[worker-runabcde-C1] nonce-worker"}


@portable
def test_an_unattributed_unregistered_sender_is_still_refused_on_the_roster_path(dirs, monkeypatch):
    r, _ = _roster_worker_router(dirs, monkeypatch, parent_registered=False, mock_transport=False)
    result = run(r._dispatch({"op": "send", "as": "ghost-worker", "to": "em", "text": "x"}))
    assert not result["ok"] and "em_send_action" not in result


@pytest.mark.parametrize("runs, names", [
    (("ask-20261216T160114-6e3a8d", "ask-20261216T170000-aaaaaa"), ("worker-6e3a8d-C1", "worker-aaaaaa-C1")),
    (("runabcdef12",), ("worker-runabcde-C1",)),
])
@portable
def test_worker_names_carry_a_unique_run_suffix(dirs, attributed, runs, names):
    r = make_router(dirs, echo_adapters([]))
    for run_id, name in zip(runs, names):
        attributed(run=run_id)
        assert r.attributed_worker_binding({"run": run_id, "row": "C1"}, WORKER_THREAD)[0] == name


PIPELINE_RUN = "pipeline-run"
PIPELINE_ROW = "N"


def _pipeline_worker_router(dirs, monkeypatch, parent_rows):
    """A router with a live attribution record for worker-pipeline-N whose parent native id `parent-native` is carried only by `parent_rows` (real shell binding, no name match)."""
    records = pr._core_module("worker_records")
    records.write_attribution(None, PIPELINE_RUN, PIPELINE_ROW, "parent-native", pid=os.getpid())
    rows = [{"name": "em", "sessionId": "em-native", "pid": os.getpid(), "messagingSocketPath": "/s/em.sock", "vendor": "claude"}]
    rows += parent_rows
    for n, row in enumerate(rows):
        (dirs / "sessions" / f"{n}-{row['name']}.json").write_text(json.dumps(row))
    r = make_router(dirs, echo_adapters(routed := []))

    async def via_transport(sender, to, text, **kw):
        routed.append((to, text))
        return {"ok": True, "written": True, "msg_id": f"m{len(routed)}"}
    monkeypatch.setattr(r, "_transport_send_to_session", via_transport)
    return r, routed


def _pipeline_worker_send(r, to):
    return run(r._dispatch({"op": "send", "as": "cli", "as_target": WORKER_THREAD, "to": to, "text": "blocked: need input",
                            "run": PIPELINE_RUN, "row": PIPELINE_ROW}))


def _parent_row(**extra):
    return {"name": "claude-em", "sessionId": "parent-native", "pid": os.getpid(),
            "messagingSocketPath": "/s/parent.sock", "vendor": "claude", **extra}


def _never_the_unregistered_refusal(result):
    assert "is not a registered session" not in str(result.get("error", ""))
    assert result.get("ok") is True, result


@portable
@pytest.mark.parametrize("to", ["codex-a", "em"])
def test_pipeline_worker_send_with_a_parent_matched_only_by_session_id_is_never_refused(dirs, attributed, monkeypatch, to):
    r, routed = _pipeline_worker_router(dirs, monkeypatch, [_parent_row()])
    result = _pipeline_worker_send(r, to)
    _never_the_unregistered_refusal(result)
    sent = [t for _, t in routed] or [result.get("em_send_action", {}).get("text", "")]
    assert any("[worker-pipeline-N] blocked: need input" in t for t in sent)


@portable
@pytest.mark.parametrize("to", ["codex-a", "em"])
def test_pipeline_worker_send_with_a_parent_carried_by_two_roster_rows_is_never_refused(dirs, attributed, monkeypatch, to):
    r, routed = _pipeline_worker_router(dirs, monkeypatch, [_parent_row(), _parent_row(name="claude-em-2", messagingSocketPath="/s/parent2.sock")])
    _never_the_unregistered_refusal(_pipeline_worker_send(r, to))


@portable
@pytest.mark.parametrize("to", ["codex-a", "em"])
def test_pipeline_worker_send_under_a_pipeline_run_id_is_named_by_its_hex_tail_and_never_refused(dirs, attributed, monkeypatch, to):
    run_id = "pipeline-research-20261216T192615-d43260"
    records = pr._core_module("worker_records")
    records.write_attribution(None, run_id, "10", "parent-native", pid=os.getpid())
    (dirs / "sessions" / "parent.json").write_text(json.dumps(_parent_row()))
    r = make_router(dirs, echo_adapters(seen := []))

    async def via_transport(sender, to_, text, **kw):
        seen.append((to_, text))
        return {"ok": True, "written": True, "msg_id": "m1"}
    monkeypatch.setattr(r, "_transport_send_to_session", via_transport)
    result = run(r._dispatch({"op": "send", "as": "cli", "as_target": WORKER_THREAD, "to": to, "text": "blocked",
                              "run": run_id, "row": "10"}))
    _never_the_unregistered_refusal(result)
    assert any("[worker-d43260-10] blocked" in t for _, t in seen)
    assert not any("worker-pipeline-10" in t for _, t in seen)


@portable
@pytest.mark.parametrize("to", ["codex-a", "em"])
def test_pipeline_worker_send_with_an_unresolvable_parent_is_relayed_not_refused(dirs, attributed, monkeypatch, to):
    r, routed = _pipeline_worker_router(dirs, monkeypatch, [])
    result = _pipeline_worker_send(r, to)
    _never_the_unregistered_refusal(result)
    assert routed == [] or result.get("delivered") is not False


@pytest.mark.parametrize("reply", [
    "[unimatrix-peer-agy] not delivered: x", "[unimatrix-peer-agy] delivery failed: x", "delivery failed: x",
    "[unimatrix-peer-agy] not handed off: x", "not handed off: x",
])
def test_not_handed_recognises_current_and_older_peer_refusal_prefixes(reply):
    assert pr.not_handed(reply)


@pytest.mark.parametrize("reply", ["ok", "", None, "[unimatrix-peer-agy] handed off", "queued item stranded"])
def test_not_handed_does_not_claim_an_ordinary_reply(reply):
    assert not pr.not_handed(reply)


@portable
@pytest.mark.parametrize("reply", [{"queue_full": True, "depth": 100},
                                   "[unimatrix-peer-codex] not handed off: queue-full (100)"])
def test_queue_full_reply_is_a_refusal_with_state_depth_and_fallback(reply):
    assert pr._native_receipt("codex-a", reply) == {
        "ok": False, "error": "not handed off: queue-full (100)", "state": "queue-full", "depth": 100,
        "fallback": "unimatrix-inbox memo to codex-a"}


@portable
@pytest.mark.parametrize("reply", [{"queued": True, "msg_id": "m1"}, "not handed off: stale", {"queue_full": False}])
def test_non_queue_full_reply_keeps_its_receipt(reply):
    assert pr._queue_full_depth(reply) is None
    assert "state" not in pr._native_receipt("codex-a", reply)


def _queue_full_codex(monkeypatch, states, enqueue=None):
    seen = []

    async def ready(endpoint, daemon, candidates, owns):
        seen.append(dict(candidates))
        return set(candidates)

    fake = types.SimpleNamespace(
        queue_full_state=lambda thread: states.get(thread), daemon_ready_names=ready, _QUEUE_FULL=states,
        daemon_enqueue=enqueue, CONTROL_SOCKET="control.sock", QueueFull=type("QueueFull", (RuntimeError,), {}))
    real = pr._sibling
    monkeypatch.setattr(pr, "_sibling", lambda f, m, *a, **k: fake if m == "unimatrix_peer_codex" else real(f, m))
    return fake, seen


def _daemon_peer_router(tmp_path, monkeypatch):
    r = _late_router(tmp_path, monkeypatch)
    r.peers["codex-a"] = dict(name="codex-a", vendor="codex", target=THR_HELD, address_version=1)
    r.dead_holders.add("codex-a")
    r.locks["codex-a"] = asyncio.Lock()
    r._daemon_binding = lambda p: "daemon-1"
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr, "_liveness", lambda: types.SimpleNamespace(
        codex_terminal_snapshot=lambda: [(1, "codex-a · x")], codex_terminal_owns_listener=lambda *a: True))
    return r


@portable
@pytest.mark.parametrize("full", [True, False])
def test_queue_full_thread_is_not_advertised_ready_but_carries_depth(tmp_path, monkeypatch, full):
    async def go():
        states = {THR_HELD: {"state": "queue-full", "depth": 100, "at": 0}} if full else {}
        _, seen = _queue_full_codex(monkeypatch, states)
        r = _daemon_peer_router(tmp_path, monkeypatch)
        ready = await r._daemon_list_ready()
        assert ready == (set() if full else {"codex-a"})
        assert r.daemon_queue_full == ({"codex-a": 100} if full else {})
        assert seen == [{} if full else {"codex-a": THR_HELD}]
        row = r._queue_full_pending("codex-a", {"pending": 0})
        assert row == ({"pending": 100, "state": "queue-full"} if full else {"pending": 0})

    run(go())


def _reconcile_router(tmp_path, monkeypatch, remaining, replies, reconcile_error=None):
    fake, _ = _queue_full_codex(monkeypatch, {})
    fake.QueueFull.cap = 100
    fake.QUEUE_FULL_TTL_S = 60
    fake.socket_path = lambda: "adapter.sock"
    fake.reconciled = []
    sends = []

    async def reconcile(endpoint, thread):
        fake.reconciled.append((endpoint, thread))
        if reconcile_error:
            raise reconcile_error
        return {"thread_id": thread, "queued": 100, "removed": [], "failed": [], "remaining": remaining}

    fake.reconcile_native = reconcile
    r = _daemon_peer_router(tmp_path, monkeypatch)

    async def turn(peer, text, **kwargs):
        sends.append(text)
        return replies[min(len(sends), len(replies)) - 1]

    r.turn = turn
    return r, fake, sends


FULL = {"queue_full": True, "depth": 100}


@portable
def test_queue_full_reconcile_that_leaves_it_full_returns_named_refusal_after_one_reconcile(tmp_path, monkeypatch):
    async def go():
        r, fake, sends = _reconcile_router(tmp_path, monkeypatch, 100, [FULL])
        reply = await r._reconcile_queue_full("codex-a", FULL, lambda: r.turn("codex-a", "t"), r._daemon_endpoint)
        assert reply == FULL and fake.reconciled == [(r._daemon_endpoint(fake), THR_HELD)]
        assert sends == []
        again = await r._reconcile_queue_full("codex-a", FULL, lambda: r.turn("codex-a", "t"), r._daemon_endpoint)
        assert again == FULL and len(fake.reconciled) == 1
        assert pr._native_receipt("codex-a", again) == {
            "ok": False, "error": "not handed off: queue-full (100)", "state": "queue-full", "depth": 100,
            "fallback": "unimatrix-inbox memo to codex-a"}

    run(go())


@portable
def test_queue_full_reconcile_that_frees_room_resends_exactly_once(tmp_path, monkeypatch):
    async def go():
        r, fake, sends = _reconcile_router(tmp_path, monkeypatch, 99, [{"queued": True, "msg_id": "m1"}])
        reply = await r._reconcile_queue_full("codex-a", FULL, lambda: r.turn("codex-a", "t"), r._daemon_endpoint)
        assert reply == {"queued": True, "msg_id": "m1"} and sends == ["t"] and len(fake.reconciled) == 1

    run(go())


@portable
def test_queue_full_again_after_resend_is_the_refusal_and_does_not_loop(tmp_path, monkeypatch):
    async def go():
        r, fake, sends = _reconcile_router(tmp_path, monkeypatch, 99, [FULL])
        reply = await r._reconcile_queue_full("codex-a", FULL, lambda: r.turn("codex-a", "t"), r._daemon_endpoint)
        assert reply == FULL and sends == ["t"] and len(fake.reconciled) == 1

    run(go())


@portable
def test_queue_full_reconcile_error_keeps_the_refusal_without_resend(tmp_path, monkeypatch):
    async def go():
        r, fake, sends = _reconcile_router(tmp_path, monkeypatch, 0, [FULL], reconcile_error=OSError("no socket"))
        reply = await r._reconcile_queue_full("codex-a", FULL, lambda: r.turn("codex-a", "t"), r._daemon_endpoint)
        assert reply == FULL and sends == []

    run(go())


@portable
def test_send_to_full_codex_peer_reconciles_with_adapter_socket_then_refuses(tmp_path, monkeypatch):
    async def go():
        r, fake, sends = _reconcile_router(tmp_path, monkeypatch, 100, [FULL])
        r.peers["codex-a"].pop("address_version")
        r.peer_stale = lambda peer: False
        r.peers["codex-b"] = dict(name="codex-b", vendor="agy", target="x")
        reply = await r._dispatch_once({"op": "send", "to": "codex-a", "from": "codex-b", "text": "hello"})
        assert reply["state"] == "queue-full" and reply["fallback"] == "unimatrix-inbox memo to codex-a"
        assert fake.reconciled == [("adapter.sock", THR_HELD)] and len(sends) == 1

    run(go())


@portable
def test_turn_surfaces_queue_full_without_retry(tmp_path, monkeypatch):
    async def go():
        calls = []
        fake, _ = _queue_full_codex(monkeypatch, {})

        async def enqueue(*args):
            calls.append(args)
            raise fake.QueueFull()

        fake.daemon_enqueue = enqueue
        fake.QueueFull.cap = 100
        r = _daemon_peer_router(tmp_path, monkeypatch)
        reply = await r.turn("codex-a", "hello", daemon_address=True)
        assert reply == {"queue_full": True, "depth": 100} and len(calls) == 1

    run(go())


@portable
@pytest.mark.parametrize("peer_extra, want_cwd", [({"cwd": "/work/repo"}, "/work/repo"), ({}, None)])
def test_codex_adapter_passes_the_peer_row_cwd_to_codex_turn_and_none_without_one(monkeypatch, peer_extra, want_cwd):
    import contextvars
    seen = {}

    async def codex_turn(sock, target, text, **kw):
        seen.update(target=target, text=text, **kw)
        return "reply"

    fake = types.SimpleNamespace(
        CLIENT_ID_SINK=contextvars.ContextVar("cid", default=None),
        TURN_BOUNDARY_SINK=contextvars.ContextVar("tb", default=None),
        codex_turn=codex_turn, socket_path=lambda: "sock")
    monkeypatch.setattr(pr, "_load", lambda filename, modname: fake)
    codex = pr.default_adapters()["codex"]
    got = asyncio.run(codex({"name": "c", "vendor": "codex", "target": "thr-1", **peer_extra}, "hi"))
    assert got == "reply" and seen["target"] == "thr-1" and "cwd" in seen and seen["cwd"] == want_cwd


_HOOK_THR = "01a1b6aa-0000-7000-8000-0000000000dd"


class _HookFake:
    """Fake Codex adapters: `steer` returns `steer_result`; `adapter` holds the first queued turn open until `release`."""

    def __init__(self, steer_result=None):
        self.steer_result, self.steers, self.queued = steer_result, [], []
        self.release = None

    async def steer(self, peer, text):
        self.steers.append(text)
        return self.steer_result

    async def adapter(self, peer, text):
        self.queued.append(text)
        if peer.get("on_queued"):
            peer["on_queued"]()
        self.release = self.release or asyncio.get_running_loop().create_future()
        await self.release
        return "reply"


def _hook_router(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {_HOOK_THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    row = {"name": "codex-hook", "vendor": "codex", "target": _HOOK_THR, "codexPid": 1, "tui": True}
    r = pr.Router([row], sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _hook_send(r, text="mid-turn probe"):
    return r._dispatch({"op": "send", "to": "codex-hook", "text": text, "as": "g-em"})


def _hook_events(msg_id):
    path = pr._core_module("message_status").codex_outcomes_path()
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row["event"] for row in rows if row.get("msg_id") == msg_id]


async def _hook_busy(r, fake):
    """A first send that stays inflight, so the next send for the peer meets a turn in progress.

    A TUI peer with nothing inflight holds its first message for the hook, so the hook's unclaimed hold is flushed to the queue."""
    first = asyncio.create_task(_hook_send(r, "one"))
    for _ in range(200):
        if r.outbox.get("codex-hook", {}).get("held"):
            r._flush_held("codex-hook")
        if fake.queued:
            break
        await asyncio.sleep(0.01)
    assert fake.queued
    return first


async def _hook_stop(r, fake, first):
    fake.release.set_result(None)
    for t in list(r.tasks):
        t.cancel()
    await asyncio.gather(first, *r.tasks, return_exceptions=True)


@portable
def test_a_tui_peer_message_is_steered_into_the_running_turn_first(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result="turn-1")
        r = _hook_router(tmp_path, monkeypatch, fake)
        resp = await _hook_send(r)
        assert resp["ok"] and resp["steered"] is True and fake.queued == []
        await r._journal_flush()
        assert _hook_events(resp["msg_id"]) == ["enqueued", "injected"]

    asyncio.run(go())


@portable
def test_a_steer_miss_mid_turn_holds_into_the_spool_and_a_hook_claim_is_journaled_delivered_hook(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result=None)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 0.05)
        r = _hook_router(tmp_path, monkeypatch, fake)
        first = await _hook_busy(r, fake)
        resp = await _hook_send(r)
        mid = resp["msg_id"]
        assert resp["held"] is True and len(fake.queued) == 1
        spool = tmp_path / "held-spool"
        spooled = json.loads((spool / f"{mid}.json").read_text(encoding="utf-8"))
        assert spooled["peer"] == "codex-hook" and spooled["thread_id"] == _HOOK_THR and "mid-turn probe" in spooled["text"]
        await r._journal_flush()
        assert _hook_events(mid) == ["enqueued", "held"]
        (spool / f"{mid}.json").rename(spool / f"{mid}.hooked")
        for _ in range(100):
            if r.outbox["codex-hook"]["held"] == []:
                break
            await asyncio.sleep(0.05)
        assert r.outbox["codex-hook"]["held"] == []
        await r._journal_flush()
        assert _hook_events(mid) == ["enqueued", "held", "delivered-hook"]
        assert not (spool / f"{mid}.hooked").exists()
        await _hook_stop(r, fake, first)
        assert len(fake.queued) == 1  # the claimed id is never queued afterwards

    asyncio.run(go())


@portable
def test_a_tui_hold_past_the_hold_bound_is_not_steered_and_a_later_hook_claim_is_still_taken(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result=None)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.1)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 0.03)
        monkeypatch.setattr(pr, "HOOK_POLL_S", 0.03)
        r = _hook_router(tmp_path, monkeypatch, fake)
        first = await _hook_busy(r, fake)
        resp = await _hook_send(r)
        mid = resp["msg_id"]
        assert resp["held"] is True
        steers_before = len(fake.steers)
        await asyncio.sleep(0.4)
        assert len(fake.steers) == steers_before  # no steer after the bound
        assert [m["id"] for m in r.outbox["codex-hook"]["held"]] == [mid]
        spool = tmp_path / "held-spool"
        (spool / f"{mid}.json").rename(spool / f"{mid}.hooked")
        for _ in range(100):
            if r.outbox["codex-hook"]["held"] == []:
                break
            await asyncio.sleep(0.03)
        assert r.outbox["codex-hook"]["held"] == []
        await r._journal_flush()
        assert _hook_events(mid) == ["enqueued", "held", "delivered-hook"]
        await _hook_stop(r, fake, first)
        assert len(fake.queued) == 1

    asyncio.run(go())


@portable
def test_flushing_held_messages_removes_their_spool_rows_so_a_hook_cannot_claim_them(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result=None)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 5.0)
        r = _hook_router(tmp_path, monkeypatch, fake)
        first = await _hook_busy(r, fake)
        resp = await _hook_send(r)
        mid = resp["msg_id"]
        spool = tmp_path / "held-spool"
        assert (spool / f"{mid}.json").exists()
        box = r.outbox["codex-hook"]
        box["inflight"] = None
        r._flush_held("codex-hook")
        assert box["held"] == []
        assert not (spool / f"{mid}.json").exists() and not (spool / f"{mid}.hooked").exists()
        await _hook_stop(r, fake, first)

    asyncio.run(go())


@portable
def test_a_flush_leaves_a_message_a_hook_has_claimed_but_not_settled(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result=None)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 5.0)
        r = _hook_router(tmp_path, monkeypatch, fake)
        first = await _hook_busy(r, fake)
        mid = (await _hook_send(r))["msg_id"]
        spool = tmp_path / "held-spool"
        (spool / f"{mid}.json").rename(spool / f"{mid}.claimed")
        box = r.outbox["codex-hook"]
        box["inflight"] = None
        queued_before = len(fake.queued)
        r._flush_held("codex-hook")
        assert [m["id"] for m in box["held"]] == [mid]
        assert len(fake.queued) == queued_before and box["inflight"] is None
        (spool / f"{mid}.claimed").rename(spool / f"{mid}.hooked")
        r._flush_held("codex-hook")
        assert box["held"] == [] and box["inflight"] is None
        await _hook_stop(r, fake, first)

    asyncio.run(go())


@portable
def test_a_stale_claim_is_released_and_flushed_but_a_fresh_one_is_not(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result=None)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 5.0)
        r = _hook_router(tmp_path, monkeypatch, fake)
        first = await _hook_busy(r, fake)
        mid = (await _hook_send(r))["msg_id"]
        spool = tmp_path / "held-spool"
        (spool / f"{mid}.json").rename(spool / f"{mid}.claimed")
        old = time.time() - pr.HELD_CLAIM_STALE_S - 5
        os.utime(spool / f"{mid}.claimed", (old, old))
        box = r.outbox["codex-hook"]
        box["inflight"] = None
        r._flush_held("codex-hook")
        assert box["held"] == [] and box["inflight"] is not None
        assert not (spool / f"{mid}.claimed").exists()
        await _hook_stop(r, fake, first)

    asyncio.run(go())


@portable
def test_an_unclaimed_hold_still_reaches_the_queue_at_the_hold_bound(tmp_path, monkeypatch):
    async def go():
        fake = _HookFake(steer_result=None)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.2)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 0.05)
        r = _hook_router(tmp_path, monkeypatch, fake)
        first = await _hook_busy(r, fake)
        resp = await _hook_send(r)
        assert resp["held"] is True
        for _ in range(100):
            if r.outbox["codex-hook"]["held"] == [] or len(fake.queued) > 1:
                break
            await asyncio.sleep(0.05)
        await r._journal_flush()
        assert "delivered-hook" not in _hook_events(resp["msg_id"])
        await _hook_stop(r, fake, first)

    asyncio.run(go())


def _registry_router(tmp_path, monkeypatch, *names):
    """A router over a tmp session registry holding a live row for each of `names`."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (tmp_path / "sessions").mkdir()
    (tmp_path / "state").mkdir()
    for index, name in enumerate(names):  # file names stay distinct on a case-insensitive filesystem
        (tmp_path / "sessions" / f"row-{index}.json").write_text(json.dumps(
            {"name": name, "pid": os.getpid(), "messagingSocketPath": str(tmp_path / f"{name}.sock"),
             "sessionId": f"sid-{name}"}))
    router = pr.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                       endpoint_dir=tmp_path / "eps", adapters={})
    router.logged = []
    router.log = lambda *a: router.logged.append(" ".join(str(x) for x in a))
    return router


def _fold_send(router, to, who="relay"):
    async def go():
        if who == "relay":
            return await router._transport_send_to_session("cli", to, "hello")
        router.peers["codex-a"] = {"name": "codex-a", "vendor": "codex", "target": THR_1}
        return await router._peer_send_to_session("codex-a", to, "hello")
    return run(go())


@portable
@pytest.mark.parametrize("who", ["relay", "peer"])
def test_a_send_folds_a_case_only_miss_before_it_refuses(tmp_path, monkeypatch, who):
    r = _registry_router(tmp_path, monkeypatch, "Foo-machine-a")
    out = _fold_send(r, "foo-machine-a", who)
    assert not [line for line in r.logged if line.startswith("RELAY-REFUSED")]
    assert any(line.startswith("NAME-FOLDED foo-machine-a -> Foo-machine-a") for line in r.logged)
    assert "no session is registered" not in str(out.get("error"))
    assert out.get("resolved_to") in (None, "Foo-machine-a")


@portable
@pytest.mark.parametrize("who", ["relay", "peer"])
def test_a_send_to_a_name_no_live_name_matches_is_still_refused(tmp_path, monkeypatch, who):
    r = _registry_router(tmp_path, monkeypatch, "Foo-machine-a")
    out = _fold_send(r, "bar-machine-a", who)
    assert out["ok"] is False and "no session is registered" in out["error"]
    assert any(line.startswith("RELAY-REFUSED bar-machine-a") for line in r.logged)


@portable
@pytest.mark.parametrize("who", ["relay", "peer"])
def test_a_folded_send_to_a_dead_inbox_is_undelivered_not_sent(tmp_path, monkeypatch, who):
    r = _registry_router(tmp_path, monkeypatch, "Foo-machine-a")
    monkeypatch.setattr(r, "_folded_inbox_refusal", lambda canonical: "no live inbox")
    out = _fold_send(r, "foo-machine-a", who)
    assert out["ok"] is False and out["error"].startswith("undelivered") and out["resolved_to"] == "Foo-machine-a"
    assert out["msg_id"]
    assert any(line.startswith("FOLDED-UNDELIVERED foo-machine-a -> Foo-machine-a") for line in r.logged)


@portable
@pytest.mark.parametrize("who", ["relay", "peer"])
def test_a_send_to_an_address_two_live_names_share_ignoring_case_is_refused_with_the_list(tmp_path, monkeypatch, who):
    r = _registry_router(tmp_path, monkeypatch, "Foo-machine-a", "FOO-machine-a")
    out = _fold_send(r, "foo-machine-a", who)
    assert out["ok"] is False and out["error"].startswith("ambiguous")
    assert sorted(out["matches"]) == ["FOO-machine-a", "Foo-machine-a"]


@portable
def test_a_scan_read_stops_at_shutdown_and_a_send_read_does_not(tmp_path, monkeypatch):
    r = _registry_router(tmp_path, monkeypatch, "a-one", "a-two", "a-three")
    r.stop_requested.set()
    assert len(r._session_rows()) == 3  # a send reads the whole registry however late shutdown is requested

    async def scan_read():
        r._scan_abortable.set(True)
        with pytest.raises(pr._ScanAborted):
            await asyncio.to_thread(r._session_rows, strict=True)
        with pytest.raises(pr._ScanAborted):
            await asyncio.to_thread(r._gone_peer_names, [("face", {})], [], {})

    run(scan_read())


@portable
def test_an_aborted_scan_cycle_logs_no_failure_and_retires_nothing(tmp_path, monkeypatch):
    r = _registry_router(tmp_path, monkeypatch, "a-one")
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.01)
    r.peers["disc"] = {"name": "disc", "vendor": "grok", "target": "t1"}
    r.discovered.add("disc")
    retired = []

    async def retire(name):
        retired.append(name)

    r._retire = retire

    async def go():
        r.stop_requested.set()
        scan = asyncio.create_task(r._scan_discovered())
        await asyncio.sleep(0.3)
        scan.cancel()
        await asyncio.gather(scan, return_exceptions=True)

    run(go())
    assert not [line for line in r.logged if line.startswith("DISCOVER-SCAN-FAILED")]
    assert retired == []


@portable
def test_a_discovery_cycle_reads_the_registry_once_and_again_only_after_the_shape_changed(tmp_path, monkeypatch):
    r = _registry_router(tmp_path, monkeypatch, "a-one", "a-two")
    listings = []
    real = os.listdir
    monkeypatch.setattr(pr.os, "listdir", lambda path=".": (listings.append(str(path)), real(path))[1])

    async def go():
        await r._take_scan_rows()
        names = [row["name"] for row in r._cycle_rows()]
        r._cycle_rows()[0]["name"] = "mutated"  # a caller's copy never reaches the snapshot
        assert [row["name"] for row in r._cycle_rows()] == names
        await r._refresh_scan_rows()
        assert len(listings) == 1
        (tmp_path / "sessions" / "a-three.json").write_text(json.dumps(
            {"name": "a-three", "pid": os.getpid(), "messagingSocketPath": "/s/x", "sessionId": "sid-3"}))
        await r._refresh_scan_rows()  # nothing registered by this router changed, so the snapshot stands
        assert len(listings) == 1
        r.faces["new-face"] = object()
        await r._refresh_scan_rows()
        assert len(listings) == 2 and len(r._cycle_rows()) == 3

    run(go())
    assert len(r._cycle_rows()) == 3  # outside the scan task there is no snapshot: a fresh read
    assert len(listings) == 3
