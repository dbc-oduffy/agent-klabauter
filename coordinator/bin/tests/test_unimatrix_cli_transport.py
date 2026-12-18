"""Claude/anonymous CLI callers can reach mirrored peers without claiming a vendor identity."""
import asyncio
import importlib.util
import json
import os
import re
import tempfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "cli_transport_router", Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)


def write_session(directory, filename, name, endpoint, **extra) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    mirrored = "macSocketPath" in extra
    stamps = {**router._roster().supervisor_fields(), **router._roster().far_seen_fields()} if mirrored else {}
    entry = {"pid": os.getpid(), "name": name, "messagingSocketPath": endpoint, **stamps, **extra}
    (directory / filename).write_text(json.dumps(entry))
    key = directory / router._roster().key_name(os.getpid(), endpoint)
    key.write_text(json.dumps({"peerToken": "a" * 32}))


@pytest.mark.skipif(os.name != "nt", reason="Checks the OS client PID on a real Windows pipe")
@pytest.mark.parametrize("source", ["cli", "group-em-09"])
def test_cli_with_no_vendor_peers_sends_to_mac_mirror_and_returns_named_replies(tmp_path: Path, source) -> None:
    import win32pipe

    async def run() -> None:
        received, returned, client_pids, held = [], [], [], []

        class Receiver(router.PipeServer):
            def _read(self, handle) -> None:
                client_pids.append(win32pipe.GetNamedPipeClientProcessId(handle))
                super()._read(handle)

        async def receive(reader, writer) -> None:
            received.append(json.loads(await reader.readline()))
            held.append(r._session_rows())
            writer.close()

        async def receive_return(reader, writer) -> None:
            returned.append(json.loads(await reader.readline()))
            writer.close()

        sessions = tmp_path / "sessions"
        target = router.endpoint_path("mac-mirror", tmp_path)
        caller = router.endpoint_path("local-caller", tmp_path)
        write_session(sessions, "mirror.json", "mac-peer", target,
                      macSocketPath="/tmp/cc-socks/mac-peer.sock", farPid=80954)
        if source != "cli":
            write_session(sessions, "caller.json", source, caller)
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
        receiver, return_receiver = Receiver(target, receive), Receiver(caller, receive_return)
        try:
            await r.start()
            reply = await asyncio.to_thread(router.request_line, r.ctl,
                {"op": "send", "as": source, "to": "mac-peer", "text": "coordinate across boxes"})
            assert reply["ok"], reply
            for _ in range(100):
                if received:
                    break
                await asyncio.sleep(0.01)
            assert len(received) == 1
            transport = reply["sender"]
            assert r.peers == {} and r.faces == {}
            assert transport not in r.session_names()
            registration = next(row for row in held[0]
                                if row.get("messagingSocketPath") == r.endpoint_of(transport))
            assert registration["unimatrixTransport"] is True and registration["vendor"] == "transport"
            assert client_pids[0] == registration["pid"] == os.getpid()
            assert received[0]["from"] == "uds:" + r.endpoint_of(transport)
            assert received[0]["provenance"]["vendor"] == "transport"
            assert source in received[0]["message"]["content"]
            if source != "cli":
                # The transport face is released once its send is delivered; the reply rebinds it.
                assert transport in r.transport_released and transport not in r.transport_servers
                answer = await asyncio.to_thread(router.request_line, r.ctl,
                    {"op": "send", "as": "mac-peer", "to": source, "text": "coordination reply"})
                assert answer["ok"] and answer["sender"] == transport, answer
                for _ in range(100):
                    if returned:
                        break
                    await asyncio.sleep(0.01)
                assert len(returned) == 1
                assert "coordination reply" in returned[0]["message"]["content"]
                assert client_pids[-1] == registration["pid"]
                # A follow-up from the original caller must travel back to Mac,
                # rather than being reflected into the caller's own conversation.
                follow = await asyncio.to_thread(router.request_line, r.ctl,
                    {"op": "send", "as": source, "to": "mac-peer", "text": "follow-up for Mac"})
                assert follow["ok"], follow
                for _ in range(100):
                    if len(received) == 2:
                        break
                    await asyncio.sleep(0.01)
                assert len(received) == 2 and len(returned) == 1
                assert "follow-up for Mac" in received[-1]["message"]["content"]
        finally:
            receiver.close()
            return_receiver.close()
            await r.stop()
    asyncio.run(run())


def test_transport_churn_reclaims_unreplyable_faces_and_protects_inflight(tmp_path, monkeypatch):
    import psutil
    import threading

    async def run(endpoint_dir):
        r = router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state", endpoint_dir=endpoint_dir)
        monkeypatch.setattr(router, "MAX_TRANSPORT_LISTENERS", 4)
        await r.start()
        try:
            process = psutil.Process()
            count = process.num_handles if os.name == "nt" else process.num_fds
            baseline = count()
            threads = threading.active_count()
            first = await r._transport_face("cli", "first")
            r.transport_sending[first] = 1
            for i in range(100):
                await r._transport_face("cli", f"receiver-{i}")
            assert first in r.transport_servers
            assert len(r.transport_servers) == len(r.transport_sources) == len(r.transport_targets) == 4
            assert len(list((tmp_path / "sessions").glob("*.json"))) == 4
            assert not r.transport_origins
            assert threading.active_count() == threads
            if os.name != "nt":
                assert count() <= baseline + 4
            r.transport_sending.update(dict.fromkeys(r.transport_servers, 1))
            with pytest.raises(RuntimeError, match="capacity"):
                await r._transport_face("cli", "another")
            assert await r._transport_face("cli", "first") == first
        finally:
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))


def test_transport_routes_share_the_router_pid_and_keep_independent_keys(tmp_path, monkeypatch, capsys):
    async def run(endpoint_dir):
        sessions = tmp_path / "sessions"
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoint_dir)
        roster = router._roster()
        relay = router._sibling("unimatrix-relay.py", "unimatrix_relay")
        monkeypatch.setattr(relay, "SESS", str(sessions))
        monkeypatch.setattr(relay, "SOCKS", endpoint_dir)
        monkeypatch.setattr(relay, "engine_fields", lambda: {})
        monkeypatch.setattr(relay, "_router_resolve", lambda name: r.resolve_relay_target(name))

        def unexpected_spawn(*args, **kwargs):
            pytest.fail("transport routes must not spawn a process")

        monkeypatch.setattr(roster, "spawn", unexpected_spawn)
        try:
            await r.start()
            names = [await r._transport_face("unregistered-cli", f"peer-{i}") for i in range(50)]
            assert len(set(names)) == 50
            assert not r.faces
            entries = {row["name"]: row for row in r._session_rows()
                       if row.get("unimatrixTransport")}
            assert set(entries) == set(names)
            assert {row["pid"] for row in entries.values()} == {os.getpid()}
            endpoints = [entries[name]["messagingSocketPath"] for name in names]
            relay.roster()
            exported = [json.loads(line)["entry"] for line in capsys.readouterr().out.splitlines()]
            assert {row["messagingSocketPath"] for row in exported} == set(endpoints)
            selected = entries[names[1]]
            args = os.getpid(), relay.socket_digest(endpoints[1]), relay.name_digest(names[1])
            assert relay._session_path(*args, selected["sessionId"]) == endpoints[1]
            monkeypatch.setattr(relay, "record_delivery", lambda *args: None)
            with pytest.raises(SystemExit, match="target mismatch"):
                relay._session_path(*args, entries[names[0]]["sessionId"])
            tokens = [roster.recipient_token(endpoint, sessions) for endpoint in endpoints]
            assert None not in tokens and len(set(tokens)) == 50
            auth = (json.dumps({"type": "auth", "token": tokens[0]}) + "\n").encode()
            request = {"type": "user", "message": {"content": "probe"}}
            refused = await asyncio.to_thread(router.request_line, endpoints[1], request, 2, auth)
            accepted = await asyncio.to_thread(router.request_line, endpoints[0], request, 2, auth)
            assert refused["ok"] is False and "auth" in refused["error"]
            assert accepted["ok"] is True
        finally:
            await r.stop()
        assert not list(sessions.glob("*.json"))
        assert not list(sessions.glob("*.key"))

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))


def test_ambiguous_names_are_refused_and_old_far_aliases_resolve_only_when_unique(tmp_path: Path) -> None:
    write_session(tmp_path, "one.json", "readable-mac-peer", "one", unimatrixFarName="old-opaque-peer")
    r = router.Router([], sessions_dir=tmp_path, state_dir=tmp_path / "state")
    assert r.resolve_sender("old-opaque-peer") == "one"
    write_session(tmp_path, "two.json", "other-readable-peer", "two", unimatrixFarName="old-opaque-peer")
    assert r.resolve_sender("old-opaque-peer", "fallback") == ""
    response = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": "old-opaque-peer", "text": "message"}))
    assert not response["ok"] and "unique" in response["error"]
    assert r.faces == {}



def test_cli_sender_is_the_inherited_codex_target_never_a_hand_signed_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location(
        "cli_send_override", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    requests = []
    fake = SimpleNamespace(
        ROUTER_ENDPOINT_SEED="seed", endpoint_path=lambda *a: "ctl",
        request_line=lambda endpoint, request: requests.append(request) or {"ok": True, "written": True})
    monkeypatch.setattr(send, "_router", lambda: fake)
    monkeypatch.setenv("CODEX_THREAD_ID", "inherited-thread")
    monkeypatch.delenv("UNIMATRIX_PEER_NAME", raising=False)
    monkeypatch.setenv("UNIMATRIX_PEER_NAME", "group-em-09")
    assert send.main(["--to", "mac-peer", "message"]) == 0
    assert requests[-1]["as_target"] == "inherited-thread" and requests[-1]["as"] == "cli"


def test_cli_send_from_a_session_stamps_its_routable_name_on_a_mirror_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The delivered `from` is `<session>.<box>` (replyable), never the face name or the bare `cli`."""
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    write_session(sessions, "mirror.json", "mac-peer", router.endpoint_path("mac-mirror", tmp_path),
                  macSocketPath="/tmp/cc-socks/mac-peer.sock", farPid=80954)
    write_session(sessions, "caller.json", "coordinator-content-repo-3b", router.endpoint_path("caller", tmp_path))
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    delivered = []

    async def face(source, to):
        return "unimatrix-transport-abc-on-box"

    async def deliver(peer, endpoint, frame):
        delivered.append(frame)

    r._transport_face, r._deliver_as_peer = face, deliver
    r.endpoint_of = lambda name: "/tmp/face.sock"
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "as_session": "coordinator-content-repo-3b",
                                     "to": "mac-peer", "text": "hello"}))
    assert reply["ok"], reply
    content = delivered[0]["message"]["content"]
    contract = router._contract()
    stamped = re.search(r'\sfrom="coordinator-content-repo-3b\.([^"]+)"', content)
    assert stamped and contract.box_id(stamped[1]) == contract.local_box(), content
    assert "[coordinator-content-repo-3b via Unimatrix transport]" in content


def test_cli_send_with_no_registered_session_stamps_the_transport_face_never_cli_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare CLI has no `cli.<box>` row: the stamped `from` is the face that carries the frame."""
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    write_session(sessions, "mirror.json", "mac-peer", router.endpoint_path("mac-mirror", tmp_path),
                  macSocketPath="/tmp/cc-socks/mac-peer.sock", farPid=80954)
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    delivered = []

    async def face(source, to):
        return "unimatrix-transport-abc-on-box"

    async def deliver(peer, endpoint, frame):
        delivered.append(frame)

    r._transport_face, r._deliver_as_peer = face, deliver
    r.endpoint_of = lambda name: "/tmp/face.sock"
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": "mac-peer", "text": "hello"}))
    assert reply["ok"], reply
    content = delivered[0]["message"]["content"]
    assert 'from="unimatrix-transport-abc-on-box"' in content
    assert 'from="cli.' not in content


def test_send_as_an_unregistered_name_other_than_cli_still_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the bare `cli` default skips the registered-source check; any other unregistered name is refused."""
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    write_session(sessions, "mirror.json", "mac-peer", router.endpoint_path("mac-mirror", tmp_path),
                  macSocketPath="/tmp/cc-socks/mac-peer.sock", farPid=80954)
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    delivered = []

    async def face(source, to):
        return "unimatrix-transport-abc-on-box"

    async def deliver(peer, endpoint, frame):
        delivered.append(frame)

    r._transport_face, r._deliver_as_peer = face, deliver
    r.endpoint_of = lambda name: "/tmp/face.sock"
    reply = asyncio.run(r._dispatch({"op": "send", "as": "ghost", "to": "mac-peer", "text": "hello"}))
    assert not reply["ok"] and "not sent" in reply["error"], reply
    assert delivered == []


def _vibe_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str, registered: bool, request):
    """A live Vibe root whose process is this shell's parent; returns the loaded unimatrix-send module."""
    spec = importlib.util.spec_from_file_location(
        "cli_send_vibe_route", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for var in ("MUSE_SESSION_ID", "MUSE_THREAD_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                "UNIMATRIX_GROK_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    active = tmp_path / "vibe" / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{sid}.lock.json").write_text(
        json.dumps({"session_id": sid, "process_id": os.getppid()}), encoding="utf-8")
    held = (active / f"{sid}.lock").open("a+b")
    request.addfinalizer(held.close)
    assert send._core_module("transport").lock_file(held)
    if registered:
        binding = tmp_path / "host-sessions" / "mistral" / f"{sid}.json"
        binding.parent.mkdir(parents=True)
        binding.write_text(json.dumps({"provider": "mistral", "session_id": sid,
                                       "name": "machine-b-mistral-box-7"}), encoding="utf-8")
    monkeypatch.setattr(send, "own_session_name", lambda *a, **k: "")
    return send


@pytest.mark.parametrize("env_set", [True, False])
@pytest.mark.parametrize("registered", [True, False])
def test_a_send_from_a_live_vibe_root_stamps_its_route_name_never_the_transport_face(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request, env_set, registered) -> None:
    from types import SimpleNamespace
    sid = "937387b3-0000-4000-8000-000000000001"
    send = _vibe_shell(tmp_path, monkeypatch, sid, registered, request)
    if env_set:
        monkeypatch.setenv("VIBE_SESSION_ID", sid)
    else:
        monkeypatch.delenv("VIBE_SESSION_ID", raising=False)
    requests = []
    fake = SimpleNamespace(ROUTER_ENDPOINT_SEED="seed", endpoint_path=lambda *a: "ctl",
                           request_line=lambda endpoint, req: requests.append(req) or {"ok": True, "written": True})
    monkeypatch.setattr(send, "_router", lambda: fake)
    assert send.main(["--to", "mac-peer", "memo"]) == 0
    route = "machine-b-mistral-box-7" if registered else f"vibe-{sid}"
    assert requests[-1]["as_target"] == sid and requests[-1]["as_session"] == route
    assert not requests[-1]["as_session"].startswith("unimatrix-transport-")


def test_sibling_sessions_on_one_vibe_process_resolve_only_to_the_one_the_shell_names(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request) -> None:
    from types import SimpleNamespace
    sid = "937387b3-0000-4000-8000-000000000001"
    sibling = "937387b3-0000-4000-8000-000000000002"
    stranger = "937387b3-0000-4000-8000-000000000003"
    send = _vibe_shell(tmp_path, monkeypatch, sid, True, request)
    active = tmp_path / "vibe" / "logs" / "session" / "active"
    (active / f"{sibling}.lock.json").write_text(
        json.dumps({"session_id": sibling, "process_id": os.getppid()}), encoding="utf-8")
    held = (active / f"{sibling}.lock").open("a+b")
    request.addfinalizer(held.close)
    assert send._core_module("transport").lock_file(held)
    vibe = send._core_module("adapters.vibe")
    home = {"VIBE_HOME": str(tmp_path / "vibe")}
    assert vibe.live_sender({**home, "VIBE_SESSION_ID": sid}) == sid
    assert vibe.live_sender({**home, "VIBE_SESSION_ID": sibling}) == sibling
    assert vibe.live_sender(home) is None
    assert vibe.live_sender({**home, "VIBE_SESSION_ID": stranger}) is None
    requests = []
    fake = SimpleNamespace(ROUTER_ENDPOINT_SEED="seed", endpoint_path=lambda *a: "ctl",
                           request_line=lambda endpoint, req: requests.append(req) or {"ok": True, "written": True})
    monkeypatch.setattr(send, "_router", lambda: fake)
    monkeypatch.setenv("VIBE_SESSION_ID", sid)
    assert send.main(["--to", "mac-peer", "memo"]) == 0
    assert requests[-1]["as_target"] == sid and requests[-1]["as_session"] == "machine-b-mistral-box-7"
    monkeypatch.setenv("VIBE_SESSION_ID", stranger)
    assert send.main(["--to", "mac-peer", "memo"]) == 1
    assert len(requests) == 1
