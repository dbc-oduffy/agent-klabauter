"""Behavior pins for the unimatrix Codex peer adapter against an in-process fake app-server."""
import asyncio
import base64
import hashlib
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
_spec = importlib.util.spec_from_file_location("unimatrix_peer_codex", BIN / "unimatrix-peer-codex.py")
pcx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pcx)

pytestmark = [pytest.mark.complete]
posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="asyncio unix-socket streams and sh shims are unavailable on Windows")

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


@pytest.mark.parametrize("route", ["local", "relay"])
@pytest.mark.parametrize("case", ["attended", "switched", "detached", "wrong-port",
                                  "expired", "ended", "wrong-binding", "wrong-daemon", "subagent",
                                  "invalid-origin", "alias"])
def test_addressed_daemon_send_requires_exact_attended_root(tmp_path, monkeypatch, case, route):
    spec = importlib.util.spec_from_file_location("unimatrix_daemon_test_router", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    target = "01234567-89ab-4def-8123-456789abcdef"
    name = "agent-klabauter-codex-test-126"
    peer = {"name": name, "target": target, "vendor": "codex", "provider": "codex",
            "schema_version": 1, "address_version": 1, "session_id": target, "box": "test",
            "codexPid": 10, "codexProcStart": "daemon start", "aliases": ["legacy"]}
    binding = {**peer, "role": "em", "pid": 10}
    if case == "wrong-binding":
        binding["name"] = "agent-klabauter-codex-test-127"
    if case == "ended":
        binding["ended_at"] = 1
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    (tmp_path / "host-sessions" / "codex").mkdir(parents=True)
    (tmp_path / "host-sessions" / "codex" / f"{target}.json").write_text(json.dumps(binding))
    monkeypatch.setattr(router.socket, "gethostname", lambda: "test")
    monkeypatch.setattr(router, "codex_thread_metadata", lambda *_: {
        target: {"source": "subagent" if case == "subagent" else "cli"}
    })
    proc = router._liveness()
    monkeypatch.setattr(proc, "codex_holder_live", lambda _: False)
    monkeypatch.setattr(proc, "codex_writer_daemon", lambda *_: None if case == "expired" else 10,
                        raising=False)
    sibling = router._sibling
    monkeypatch.setattr(router, "_sibling", lambda filename, module: pcx if filename == "unimatrix-peer-codex.py"
                        else sibling(filename, module))
    calls = []
    snapshots = []

    def tabs():
        snapshots.append(True)
        return (("/dev/ttys001", name + " · model"),)

    monkeypatch.setattr(proc, "codex_terminal_snapshot", tabs)
    monkeypatch.setattr(pcx, "RolloutTail", lambda *_: pytest.fail("native admission must not wait for a transcript"))

    class Daemon:
        writer = types.SimpleNamespace(close=lambda: None)

        async def call(self, method, params):
            calls.append((method, params))
            if method == "mcpServerStatus/list":
                return {"data": [{"name": "codex_tui", "runtimeStatus": "connected",
                                  "httpOrigin": 50717 if case == "invalid-origin" else "http://127.0.0.1:50717"}]}
            if method == "thread/queue/add":
                # A busy thread has accepted input but has not produced a correlated user turn.
                return {"queuedSubmission": {"id": "accepted",
                                             "clientUserMessageId": params["clientUserMessageId"]}}
            return {}

        async def send(self, _):
            pass

    async def connect(*_, **kwargs):
        assert kwargs == {"path": "/rpc"}
        return Daemon()

    monkeypatch.setattr(pcx.WsClient, "connect", connect)
    monkeypatch.setattr(pcx, "_unix_peer_pid", lambda _: 11 if case == "wrong-daemon" else 10)
    monkeypatch.setattr(proc, "codex_terminal_owns_listener", lambda alias, port, tabs=None:
                        alias == name and port == 50717 and case not in ("switched", "detached", "wrong-port"))

    dormant = case in ("switched", "detached", "wrong-port", "expired", "wrong-daemon", "invalid-origin")
    held = dormant or (case == "alias" and route == "local")

    async def send():
        service = router.Router([peer], sessions_dir=tmp_path, state_dir=tmp_path,
                                endpoint_dir=tmp_path, codex_locks_dir=tmp_path / "thread-writer-locks")
        service.dead_holders.add(name)
        await service._drop_dead_holders()
        assert not calls and not snapshots
        listing = await service._dispatch({"op": "list", "as": "cli"})
        assert len(snapshots) == (0 if case == "subagent" else 1)
        assert (name in listing["reachable"]) == (case in ("attended", "alias"))
        assert (name in listing["peers"]) == (case in ("attended", "alias"))
        if route == "relay":
            advertised = await service._dispatch({"op": "daemon-roster"})
            assert advertised.get("peers") == ([{"vendor": "codex", "target": target, "name": name,
                                                  "box": router._contract().local_box(),
                                                  **({"dormant": True} if dormant else {})}]
                                                if dormant or case in ("attended", "alias") else [])
            calls.clear()
            frame = {"from": "uds:/tmp/relay", "message": {"content":
                     '<cross-session-message from="claude.machine-a" from-name="claude" from-box="machine-a">C1 challenge</cross-session-message>'}}
            request = {"op": "daemon-inbound", "name": "legacy" if case == "alias" else name,
                       "frame": frame, "session_id": target, "router_pid": advertised["pid"]}
            assert advertised["pid"] == os.getpid()
            assert not (await service._dispatch({**request, "router_pid": os.getpid() + 1}))["ok"]
            assert not (await service._dispatch({**request, "session_id": "wrong"}))["ok"]
            assert not (await service._dispatch({**request, "frame": {"message": []}}))["ok"]
            return await asyncio.wait_for(service._dispatch(request), 0.5)
        calls.clear()
        return await asyncio.wait_for(service._dispatch({
            "op": "send", "to": "legacy" if case == "alias" else name, "as": "cli", "text": "C1 challenge",
        }), 0.5)

    response = asyncio.run(send())
    queued = [params["threadId"] for method, params in calls if method == "thread/queue/add"]
    assert queued == ([target] if case == "attended" else [])
    if case == "attended":
        message_id = next(params["clientUserMessageId"] for method, params in calls if method == "thread/queue/add")
        # invariant: deliver_when rides every receipt for a message that waits for a Codex turn, local send and relay alike.
        assert response == {"ok": True, "queued": True, "msg_id": message_id, "deliver_when": router.DELIVER_WHEN}
        if route == "relay":
            sent = next(params["input"][0]["text"] for method, params in calls if method == "thread/queue/add")
            assert sent.startswith("[claude] C1 challenge") and "--to claude.machine-a" in sent
    elif held:
        assert response["ok"] is True and response["held"] is True and response["hold_expires_at"]
    else:
        assert response["ok"] is False
    if case in ("switched", "detached", "wrong-port"):
        assert ("mcpServerStatus/list", {"threadId": target, "serverName": "codex_tui"}) in calls


def test_terminal_listener_checks_exact_title_foreground_and_owned_port(monkeypatch):
    sys.path.insert(0, str(BIN))
    try:
        from _unimatrix import proc, terminal_tabs
    finally:
        sys.path.pop(0)
    name = "agent-klabauter-codex-test-126"
    tabs = [("/dev/ttys001", name + " · model")]
    monkeypatch.setattr(terminal_tabs, "terminal_tab_snapshot", lambda: tabs)
    monkeypatch.setattr(proc, "os", types.SimpleNamespace(stat=lambda _: types.SimpleNamespace(st_rdev=5)))
    monkeypatch.setattr(proc, "_darwin_tty_pids", lambda device: [11, 12, 13] if device == 5 else [])
    monkeypatch.setattr(proc, "codex_cli_process", lambda pid: pid != 13)

    def bsdinfo(pid):
        data = bytearray(136)
        struct.pack_into("=4I", data, 100, pid, 0, 5, 11 if pid == 12 else pid)
        return data

    def process(pid):
        def connections(*, kind):
            assert kind == "tcp"
            return [types.SimpleNamespace(status="LISTEN", laddr=("127.0.0.1", 50706 + pid))]
        return types.SimpleNamespace(net_connections=connections)

    monkeypatch.setattr(proc, "_darwin_bsdinfo", bsdinfo)
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(
        Process=process, CONN_LISTEN="LISTEN", Error=RuntimeError,
    ))
    with monkeypatch.context() as host:
        host.setattr(sys, "platform", "darwin")
        assert proc.codex_terminal_owns_listener(name, 50717)
        assert not proc.codex_terminal_owns_listener(name, 50718)
        assert not proc.codex_terminal_owns_listener(name, 50719)
        assert not proc.codex_terminal_owns_listener(name + "7", 50717)
        tabs[:] = [("/dev/ttys001", name + "7 · model")]
        assert not proc.codex_terminal_owns_listener(name, 50717)
        host.setattr(sys, "platform", "linux")
        assert not proc.codex_terminal_owns_listener(name, 50717)


def test_terminal_snapshot_serializes_concurrent_callers_with_a_deadline(monkeypatch):
    from _unimatrix import terminal_tabs
    first_entered = threading.Event()
    release_first = threading.Event()
    second_waiting = threading.Event()
    lock = threading.Lock()
    caller_count = 0
    surveys = []

    def acquire(**kwargs):
        nonlocal caller_count
        caller_count += 1
        if caller_count == 2:
            second_waiting.set()
        return lock.acquire(**kwargs)

    def native_snapshot(_):
        surveys.append(len(surveys) + 1)
        current = surveys[-1]
        if current == 1:
            first_entered.set()
            assert release_first.wait(2)
        return (("/dev/ttys001", f"view {current}"),)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(terminal_tabs, "_in_flight", types.SimpleNamespace(acquire=acquire, release=lock.release))
    monkeypatch.setattr(terminal_tabs, "_snapshot", native_snapshot)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(terminal_tabs.terminal_tab_snapshot, 1)
        try:
            assert first_entered.wait(0.5)
            second = workers.submit(terminal_tabs.terminal_tab_snapshot, 1)
            assert second_waiting.wait(0.5)
            assert terminal_tabs.terminal_tab_snapshot(timeout=0.02) == ()
            assert surveys == [1]
        finally:
            release_first.set()
        assert first.result() == (("/dev/ttys001", "view 1"),)
        assert second.result() == (("/dev/ttys001", "view 2"),)


def frame(opcode, payload, fin=True):
    n = len(payload)
    b0 = (0x80 if fin else 0) | opcode
    if n < 126:
        return struct.pack("!BB", b0, n) + payload
    if n < 65536:
        return struct.pack("!BBH", b0, 126, n) + payload
    return struct.pack("!BBQ", b0, 127, n) + payload


async def read_client_frame(reader):
    b0, b1 = await reader.readexactly(2)
    assert b1 & 0x80, "client frames must be masked"
    n = b1 & 0x7F
    if n == 126:
        (n,) = struct.unpack("!H", await reader.readexactly(2))
    elif n == 127:
        (n,) = struct.unpack("!Q", await reader.readexactly(8))
    mask = await reader.readexactly(4)
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(await reader.readexactly(n)))
    return b0 & 0x0F, data


def make_server(thread_id, calls, big=False, fail_resume=False, hang=False, queue_result='ok', disconnect=False,
                turn_status="inProgress", steer_result="ok"):
    async def handle(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        key = [l.split(": ", 1)[1] for l in head.split("\r\n") if l.lower().startswith("sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())

        def send(obj):
            writer.write(frame(0x1, json.dumps(obj).encode()))

        try:
            while True:
                op, data = await read_client_frame(reader)
                if op == 0x8:
                    break
                if op == 0xA:  # pong answering the mid-turn ping
                    continue
                msg = json.loads(data)
                calls.append(msg)
                m = msg.get("method")
                if m == "initialize":
                    send({"id": msg["id"], "result": {}})
                elif m == "thread/queue/add":
                    if queue_result == "disconnect":
                        return
                    if queue_result == "unsupported":
                        send({"id": msg["id"], "error": {"code": -32601, "message": "method not found"}})
                    elif queue_result == "full":
                        send({"id": msg["id"], "error": {
                            "code": -32600, "message": "queue cannot contain more than 100 submissions"}})
                    else:
                        capture = msg["params"]["clientUserMessageId"] if queue_result == "ok" else "other"
                        send({"id": msg["id"], "result": {
                            "queuedSubmission": {"id": "submission", "clientUserMessageId": capture}}})
                elif m == "thread/turns/list":
                    turns = [] if turn_status is None else [{"id": "turn-live", "status": turn_status}]
                    send({"id": msg["id"], "result": {"data": turns, "nextCursor": None}})
                elif m == "turn/steer":
                    if steer_result == "unsupported":
                        send({"id": msg["id"], "error": {"code": -32601, "message": "method not found"}})
                    elif steer_result == "mismatch":
                        send({"id": msg["id"], "error": {"code": -32600, "message": "expectedTurnId mismatch"}})
                    else:
                        send({"id": msg["id"], "result": {"turnId": msg["params"]["expectedTurnId"]}})
                elif m == "thread/resume":
                    if fail_resume:
                        send({"id": msg["id"], "error": {"message": "no such thread"}})
                    else:
                        send({"id": msg["id"], "result": {}})
                elif m == "turn/start":
                    assert msg["params"]["threadId"] == thread_id
                    turn = {"id": "requested-turn", "status": "completed"}
                    scope = {"threadId": thread_id, "turnId": turn["id"]}
                    send({"id": msg["id"], "result": {"turn": turn}})
                    if disconnect:
                        await writer.drain()
                        return
                    if hang:
                        await writer.drain()
                        continue
                    writer.write(frame(0x9, b"hi"))  # ping mid-turn must be answered
                    send({"method": "item/agentMessage/delta", "params": {**scope, "delta": "par", "itemId": "answer"}})
                    reply = "R" * 70000 if big else "pong:" + msg["params"]["input"][0]["text"]
                    raw = json.dumps({"method": "item/completed", "params": {
                        **scope, "item": {"type": "agentMessage", "id": "answer", "text": reply}}}).encode()
                    half = len(raw) // 2  # fragmented message
                    writer.write(frame(0x1, raw[:half], fin=False) + frame(0x0, raw[half:]))
                    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": turn}})
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    return handle


def run_against(tmp_path, coro_factory, **server_kw):
    if sys.platform == "win32":
        pytest.skip("asyncio unix-socket streams are unavailable on Windows")
    calls = []
    # tmp_path overflows the ~104-byte AF_UNIX path limit on macOS, so the socket gets a short dir.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cx") as d:
        sock = d + "/s.sock"

        async def go():
            server = await asyncio.start_unix_server(make_server("thr-1", calls, **server_kw), path=sock)
            try:
                return await coro_factory(sock)
            finally:
                server.close()
                await server.wait_closed()

        return asyncio.run(go()), calls


@posix_only
@pytest.mark.parametrize("queue_result", ["ok", "unsupported", "disconnect", "mismatched"])
def test_held_queue_uses_only_a_correlated_native_enqueue_or_legacy_fallback(tmp_path, monkeypatch, queue_result):
    thread = "021a1241-4543-7400-bcb3-f2cd11345670"
    message = "literal queue payload"
    enqueued, spawned = [], []
    monkeypatch.setattr(pcx, "rollout_path", lambda _: None)
    monkeypatch.setattr(pcx, "codex_binary", lambda: "legacy-codex")
    def run_cli(argv, **kwargs):
        spawned.append(argv)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(pcx.subprocess, "run", run_cli)

    async def send(sock):
        monkeypatch.setenv("CODEX_APP_SERVER_SOCK", "/unrelated-endpoint")
        invoke = pcx.codex_turn(sock, thread, message, tui_held=True, on_queued=lambda: enqueued.append(thread))
        if queue_result in ("disconnect", "mismatched"):
            with pytest.raises(RuntimeError, match="uncertain"):
                await invoke
        else:
            assert await invoke == pcx.NO_REPLY

    _, calls = run_against(tmp_path, send, queue_result=queue_result)
    assert [row["method"] for row in calls] == ["initialize", "initialized", "thread/queue/add"]
    params = calls[-1]["params"]
    assert params["input"] == [{"type": "text", "text": message, "text_elements": []}]
    assert params["threadId"] == thread and pcx.uuid.UUID(params["clientUserMessageId"])
    assert enqueued == ([thread] if queue_result in ("ok", "unsupported") else [])
    assert len(spawned) == int(queue_result == "unsupported")
    if spawned:
        assert spawned[0][0:2] == ["legacy-codex", "--remote"]
        assert spawned[0][2].startswith("unix:///tmp/cx") and spawned[0][2].endswith("/s.sock")
        assert spawned[0][3:] == ["queue", "--thread", thread, "--message", message]


@posix_only
@pytest.mark.parametrize("state", ["active", "idle", "ambiguous"])
def test_local_codex_delivery_uses_the_recipient_private_socket(monkeypatch, state):
    calls = []
    enqueued = []
    closed = []

    class Socket:
        @classmethod
        async def connect(cls, endpoint, *, path):
            assert path == "/rpc"
            calls.append(("connect", endpoint))
            return cls()

        @property
        def writer(self):
            return self

        def close(self):
            closed.append(True)

        async def call(self, method, params):
            calls.append((method, params))
            if method == "thread/turns/list":
                return {"data": [] if state == "idle" else [{"id": "turn-1", "status": "inProgress"}]}
            if method == "turn/start":
                return {"turn": {"id": "turn-2"}}
            assert method == "turn/steer"
            return {"turnId": "other-turn" if state == "ambiguous" else "turn-1"}

        async def recv(self):
            return json.dumps({"method": "turn/completed", "params": {"threadId": "recipient",
                                                                       "turn": {"id": "turn-2", "status": "completed"}}})

    async def initialize(_socket):
        return None

    async def queue(thread_id, text, timeout, *, on_queued, on_echoed, sock):
        calls.append(("queue", (thread_id, text, sock)))
        on_queued()
        return pcx.NO_REPLY

    monkeypatch.setattr(pcx, "_native_sender_thread", lambda text: "local-sender")
    monkeypatch.setattr(pcx, "_private_session_socket", lambda thread_id: "/recipient")
    monkeypatch.setattr(pcx, "_initialize_native", initialize)
    monkeypatch.setattr(pcx, "WsClient", Socket)
    monkeypatch.setattr(pcx, "queue_turn", queue)

    def deliver():
        return asyncio.run(pcx.codex_turn(
            "/shared", "recipient", "probe", tui_held=True, on_queued=lambda: enqueued.append(True),
        ))

    if state == "ambiguous":
        with pytest.raises(RuntimeError, match="delivery is uncertain"):
            deliver()
    elif state == "idle":
        assert deliver() == pcx.NO_REPLY
        assert not any(call[0] == "queue" for call in calls)
        assert calls[-1] == ("turn/start", {
            "threadId": "recipient", "input": [{"type": "text", "text": "probe", "text_elements": []}],
        })
    else:
        assert "accepted by active turn turn-1" in deliver()
        assert calls[-1] == ("turn/steer", {
            "threadId": "recipient", "expectedTurnId": "turn-1",
            "input": [{"type": "text", "text": "probe"}],
        })
    assert calls[0] == ("connect", "/recipient")
    assert sum(method == "queue" for method, _ in calls) == 0
    assert closed == [True] * (2 if state == "idle" else 1) and len(enqueued) == int(state != "ambiguous")


@posix_only
def test_turn_returns_final_agent_message_and_follows_protocol_order(tmp_path):
    out, calls = run_against(tmp_path, lambda s: pcx.codex_turn(s, "thr-1", "ping"))
    assert out == "pong:ping"
    assert [c.get("method") for c in calls] == ["initialize", "initialized", "thread/resume", "turn/start"]
    assert calls[2]["params"] == {"threadId": "thr-1", "excludeTurns": True}


@posix_only
def test_turn_handles_extended_length_frames(tmp_path):
    out, _ = run_against(tmp_path, lambda s: pcx.codex_turn(s, "thr-1", "x" * 70000), big=True)
    assert out == "R" * 70000


@posix_only
def test_error_response_raises(tmp_path):
    with pytest.raises(RuntimeError, match="thread/resume"):
        run_against(tmp_path, lambda s: pcx.codex_turn(s, "thr-1", "x"), fail_resume=True)


@posix_only
def test_silent_server_times_out(tmp_path):
    with pytest.raises(asyncio.TimeoutError):
        run_against(tmp_path, lambda s: pcx.codex_turn(s, "thr-1", "x", timeout=0.3), hang=True)


@posix_only
@pytest.mark.parametrize("disconnect", [False, True])
def test_peer_cli_waits_on_the_established_socket(tmp_path, monkeypatch, capsys, disconnect):
    async def unexpected_wait_for(coro, *args, **kwargs):
        coro.close()
        pytest.fail("the established model turn should await the socket directly")

    monkeypatch.setattr(pcx.asyncio, "wait_for", unexpected_wait_for)

    async def invoke(sock):
        monkeypatch.setenv("CODEX_APP_SERVER_SOCK", sock)
        return await asyncio.to_thread(pcx.main, ["thr-1", "hello"])

    if disconnect:
        with pytest.raises(ConnectionError, match="websocket closed"):
            run_against(tmp_path, invoke, disconnect=True)
    else:
        result, calls = run_against(tmp_path, invoke)
        assert result == 0
        assert capsys.readouterr().out == "pong:hello\n"
        assert [msg["method"] for msg in calls] == ["initialize", "initialized", "thread/resume", "turn/start"]


def fake_codex(tmp_path, monkeypatch, exit_code=0, reply="queued-reply", phase="final_answer",
               prior_turn=None, echo=True):
    """CODEX_HOME in tmp_path with a rollout holding one old reply, and a fake `codex` that logs argv
    and appends a new assistant row to that rollout."""
    if sys.platform == "win32":
        pytest.skip("fixture uses a POSIX shell launcher")
    home = tmp_path / "home"
    day = home / "sessions" / "2026" / "11" / "04"
    day.mkdir(parents=True)
    rollout = day / "rollout-2026-11-04T00-00-00-thr-1.jsonl"

    def row(role, text, ph=None):
        kind = "input_text" if role == "user" else "output_text"
        p = {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}
        if ph:
            p["phase"] = ph
        return json.dumps({"type": "response_item", "payload": p}) + "\n"

    rollout.write_text(row("assistant", "OLD", "final_answer"))
    log = tmp_path / "argv.log"
    script = tmp_path / "fakecodex.py"
    script.write_text(
        "import sys, json\n"
        f"open({str(log)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
        + (f"open({str(rollout)!r}, 'a').write({row('assistant', prior_turn, 'final_answer')!r})\n" if prior_turn else "")
        + (f"user_row = json.loads({row('user', '')!r})\n"
           "user_row['payload']['content'][0]['text'] = sys.argv[-1]\n"
           f"open({str(rollout)!r}, 'a').write(json.dumps(user_row) + '\\n')\n" if echo else "")
        + f"open({str(rollout)!r}, 'a').write({row('assistant', reply, phase)!r})\n"
        f"sys.exit({exit_code})\n")
    shim = tmp_path / "codex"
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    shim.chmod(0o755)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_BIN", str(shim))
    return log


@posix_only
def test_missing_socket_queues_and_reads_reply_from_rollout(tmp_path, monkeypatch):
    log = fake_codex(tmp_path, monkeypatch)
    out = asyncio.run(pcx.codex_turn(str(tmp_path / "nope.sock"), "thr-1", "hello"))
    assert out == "queued-reply"
    assert log.read_text() == f"--remote unix://{tmp_path}/nope.sock queue --thread thr-1 --message hello"


@posix_only
def test_queue_ignores_rows_before_baseline_and_non_final_phases(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, phase="commentary")
    out = asyncio.run(pcx.queue_turn("thr-1", "x", timeout=0.3, interval=0.05))
    assert out == pcx.NO_REPLY


@posix_only
def test_queue_skips_in_flight_turn_before_the_echoed_user_row(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, prior_turn="EARLIER-ANSWER")
    out = asyncio.run(pcx.queue_turn("thr-1", "x", timeout=2, interval=0.05))
    assert out == "queued-reply"


@posix_only
def test_queue_without_echoed_user_row_yields_no_reply(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, echo=False)
    out = asyncio.run(pcx.queue_turn("thr-1", "x", timeout=0.3, interval=0.05))
    assert out == pcx.NO_REPLY


@posix_only
def test_queue_failure_raises_when_a_tui_holds_the_thread(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, exit_code=2)
    with pytest.raises(RuntimeError, match="codex queue failed"):
        asyncio.run(pcx.codex_turn(str(tmp_path / "nope.sock"), "thr-1", "x", tui_held=True))


@posix_only
def test_refused_upgrade_does_not_fall_back_to_queue(tmp_path, monkeypatch):
    log = fake_codex(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="thread/resume"):
        run_against(tmp_path, lambda s: pcx.codex_turn(s, "thr-1", "x"), fail_resume=True)
    assert not log.exists()


@posix_only
def test_tui_held_thread_queues_even_when_the_socket_connects(tmp_path, monkeypatch):
    log = fake_codex(tmp_path, monkeypatch)
    out, calls = run_against(tmp_path, lambda s: pcx.codex_turn(s, "thr-1", "hello", tui_held=True))
    assert out == "queued-reply" and calls == []
    assert log.read_text().startswith("--remote unix:///tmp/cx")
    assert log.read_text().endswith("/s.sock queue --thread thr-1 --message hello")


def stub_codex_run(monkeypatch, tmp_path, queue_rc=1, exec_rc=0, reply="exec-reply", with_rollout=False):
    """Stub the queue command and the headless exec child."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_BIN", "fake-codex")
    if with_rollout:
        day = tmp_path / "home" / "sessions" / "2026" / "11" / "21"
        day.mkdir(parents=True)
        (day / "rollout-2026-11-21T00-00-00-thr-1.jsonl").write_text("{}\n")
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        if "queue" in argv:
            return subprocess.CompletedProcess(argv, queue_rc, "", "no app-server")
        if "-o" in argv:
            Path(argv[argv.index("-o") + 1]).write_text(reply + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, exec_rc, "", "boom" if exec_rc else "")

    monkeypatch.setattr(pcx.subprocess, "run", fake_run)

    class FakePopen:
        def __init__(self, argv, **kw):
            assert "exec" in argv
            self.argv, self.kw = argv, kw
            self.returncode = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def communicate(self, input=None, **kw):
            result = fake_run(self.argv, input=input, **self.kw, **kw)
            self.returncode = result.returncode
            self.kw["stderr"].write(result.stderr)
            return None, None

        def kill(self):
            self.returncode = -1

    monkeypatch.setattr(pcx.subprocess, "Popen", FakePopen)
    from _unimatrix import spawn_admission

    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(True, "ADMIT %s" % key, key, peak))
    return calls


def test_a_held_admission_never_starts_the_headless_exec(tmp_path, monkeypatch):
    calls = stub_codex_run(monkeypatch, tmp_path)
    from _unimatrix import spawn_admission

    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(False, "HOLD %s: test" % key, key, peak))
    with pytest.raises(RuntimeError, match="not admitted: HOLD unimatrix-peer-codex-exec"):
        asyncio.run(pcx.exec_turn("thr-1", "hello"))
    assert [a for a, _ in calls if "exec" in a] == []


def test_no_live_app_server_falls_back_to_one_headless_exec(tmp_path, monkeypatch):
    calls = stub_codex_run(monkeypatch, tmp_path)
    monkeypatch.setattr(pcx.sys, "platform", "linux")

    async def no_socket(cls, sock, *a, **k):
        raise FileNotFoundError(sock)

    monkeypatch.setattr(pcx.WsClient, "connect", classmethod(no_socket))
    out = asyncio.run(pcx.codex_turn(str(tmp_path / "nope.sock"), "thr-1", "hello"))
    assert out == "exec-reply"
    execs = [(a, k) for a, k in calls if "exec" in a]
    assert len(execs) == 1
    argv, kw = execs[0]
    assert argv[0] == "fake-codex" and argv[1:3] == ["exec", "--skip-git-repo-check"]
    assert argv[-1] == "-" and kw["input"] == "hello"
    assert kw["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_legacy_queue_connection_loss_does_not_repeat_an_ambiguous_send(tmp_path, monkeypatch):
    monkeypatch.setattr(pcx, "codex_binary", lambda: "codex")
    commands = []
    def interrupted(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "connection closed before acknowledgement")
    monkeypatch.setattr(pcx.subprocess, "run", interrupted)
    with pytest.raises(RuntimeError, match="delivery is uncertain"):
        asyncio.run(pcx.queue_or_exec("legacy-name", "once", 1, sock=str(tmp_path / "offline.sock")))
    assert len(commands) == 1 and "queue" in commands[0]


def test_headless_exec_resumes_a_thread_with_a_rollout_else_runs_fresh(tmp_path, monkeypatch):
    calls = stub_codex_run(monkeypatch, tmp_path, with_rollout=True)
    asyncio.run(pcx.exec_turn("thr-1", "hi"))
    assert calls[0][0][1:3] == ["exec", "resume"] and calls[0][0][-2:] == ["thr-1", "-"]
    calls = stub_codex_run(monkeypatch, tmp_path / "other")
    asyncio.run(pcx.exec_turn("thr-2", "hi"))
    assert "resume" not in calls[0][0] and "thr-2" not in calls[0][0]


def test_headless_exec_failure_raises_and_timeout_yields_no_reply(tmp_path, monkeypatch):
    stub_codex_run(monkeypatch, tmp_path, exec_rc=3)
    with pytest.raises(RuntimeError, match=r"codex exec failed \(3\): boom"):
        asyncio.run(pcx.exec_turn("thr-1", "x"))

    class TimingOut(pcx.subprocess.Popen):
        def communicate(self, input=None, **kw):
            if "timeout" in kw:
                raise subprocess.TimeoutExpired(self.argv, kw["timeout"])
            assert self.returncode == -1
            return "", ""

    monkeypatch.setattr(pcx.subprocess, "Popen", TimingOut)
    assert asyncio.run(pcx.exec_turn("thr-1", "x", timeout=1)) == pcx.NO_REPLY


def test_a_live_queue_is_not_replaced_by_exec_and_a_tui_held_thread_never_execs(tmp_path, monkeypatch):
    calls = stub_codex_run(monkeypatch, tmp_path, queue_rc=0)
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx.shutil, "which", lambda *a, **k: None)  # 3.15 which() needs _winapi under win32
    monkeypatch.setattr(pcx, "RolloutTail", lambda thread_id: (_ for _ in ()).throw(ValueError("no baseline")))
    assert asyncio.run(pcx.codex_turn("s", "thr-1", "x")) == pcx.NO_REPLY
    assert [a for a, _ in calls if "exec" in a] == []
    stub_codex_run(monkeypatch, tmp_path)
    with pytest.raises(pcx.QueueFailed):
        asyncio.run(pcx.codex_turn("s", "thr-1", "x", tui_held=True))


def test_exec_env_strips_windowsapps_only_on_windows(monkeypatch):
    monkeypatch.setenv("PATH", os.pathsep.join([os.path.join("stub", "Microsoft", "WindowsApps"), "keep"]))
    path = pcx.exec_env()["PATH"]
    if os.name == "nt":
        assert "windowsapps" not in path.lower() and "keep" in path
    else:
        assert "WindowsApps" in path


def test_codex_home_defaults_to_home_dot_codex(monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert pcx.codex_home() == Path.home() / ".codex"


def _rollout(home, thread_id, first_row):
    day = home / "sessions" / "2026" / "11" / "08"
    day.mkdir(parents=True, exist_ok=True)
    (day / f"rollout-2026-11-08T00-00-00-{thread_id}.jsonl").write_text(
        (first_row if isinstance(first_row, str) else json.dumps(first_row)) + "\n{}\n")


def test_thread_addressable_needs_a_rollout_whose_source_is_not_subagent(tmp_path):
    ids = {n: f"01a1b600-0000-7000-8000-0000000000{i:02x}" for i, n in enumerate(
        ("cli", "sub", "str", "none", "torn", "other"))}
    _rollout(tmp_path, ids["cli"], {"type": "session_meta", "payload": {"source": "cli"}})
    _rollout(tmp_path, ids["sub"], {"type": "session_meta", "payload": {"source": {"subagent": {"x": 1}}}})
    _rollout(tmp_path, ids["str"], {"type": "session_meta", "payload": {"source": "subagent"}})
    _rollout(tmp_path, ids["torn"], '{"type": "session_m')
    _rollout(tmp_path, ids["other"], {"type": "event_msg", "payload": {}})
    index = pcx.rollout_index(tmp_path)
    got = {n: pcx.thread_addressable(t, tmp_path, index) for n, t in ids.items()}
    assert got == {"cli": True, "sub": False, "str": False, "none": False, "torn": False, "other": True}
    assert pcx.thread_addressable(ids["cli"], tmp_path) is True  # single-id caller, no index
    assert pcx.thread_addressable(ids["sub"], tmp_path) is False
    assert pcx.rollout_path(ids["cli"], tmp_path) == index[ids["cli"]]


def test_socket_path_env_override_and_default(monkeypatch):
    monkeypatch.setenv("CODEX_APP_SERVER_SOCK", "/x/y.sock")
    assert pcx.socket_path() == "/x/y.sock"
    monkeypatch.delenv("CODEX_APP_SERVER_SOCK")
    assert pcx.socket_path() == str(pcx.codex_home() / "app-server-control" / "app-server-control.sock")


def test_main_wrong_argc_exits_with_usage_and_prints_reply_on_two(monkeypatch, capsys):
    with pytest.raises(SystemExit) as e:
        pcx.main(["only-thread"])
    assert "usage" in str(e.value)

    async def fake_turn(sock, thread, text):
        return f"reply:{thread}:{text}"

    monkeypatch.setattr(pcx, "codex_turn", fake_turn)
    monkeypatch.setattr(pcx, "socket_path", lambda: "/x.sock")
    assert pcx.main(["t1", "hello"]) == 0
    assert capsys.readouterr().out.strip() == "reply:t1:hello"


@pytest.mark.parametrize("system,arch,triple,package,exe", [
    ("darwin", "arm64", "aarch64-apple-darwin", "darwin-arm64", "codex"),
    ("linux", "x86_64", "x86_64-unknown-linux-musl", "linux-x64", "codex"),
    ("win32", "AMD64", "x86_64-pc-windows-msvc", "win32-x64", "codex.exe"),
])
@pytest.mark.parametrize("layout", ["nested", "hoisted"])
def test_queue_resolves_package_native_with_stripped_path(
        tmp_path, monkeypatch, system, arch, triple, package, exe, layout):
    root = tmp_path / "node_modules" / "@openai" / "codex"
    wrapper = root / "bin" / "codex.js"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/usr/bin/env node\n")
    selected = tmp_path / "codex.cmd" if system == "win32" else wrapper
    if system == "win32":
        selected.touch()
    elif os.name != "nt":
        selected = tmp_path / "codex"
        selected.symlink_to(wrapper)
    package_parent = root / "node_modules" / "@openai" if layout == "nested" else root.parent
    native = package_parent / f"codex-{package}" / "vendor" / triple / "bin" / exe
    native.parent.mkdir(parents=True)
    native.write_text("native fixture")
    native.chmod(0o755)
    monkeypatch.setattr(pcx.sys, "platform", system)
    monkeypatch.setattr(pcx.platform, "machine", lambda: arch)
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(pcx, "recorded_binary", lambda: str(selected))
    monkeypatch.setattr(pcx, "rollout_path", lambda _: None)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return type("Result", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr(pcx.subprocess, "run", run)
    message = "space ; $(echo unsafe) & 'quoted'"
    assert asyncio.run(pcx.queue_turn("thread", message)) == pcx.NO_REPLY
    assert calls == [[str(native), "--remote", "unix://", "queue", "--thread", "thread", "--message", message]]
    native.unlink()
    with pytest.raises(RuntimeError, match="CODEX_BIN"):
        pcx.codex_binary()
    native.write_text("native fixture")
    native.chmod(0o755)
    other = root / "vendor" / triple / "bin" / exe
    other.parent.mkdir(parents=True)
    other.write_text("ambiguous")
    with pytest.raises(RuntimeError, match="CODEX_BIN"):
        pcx.codex_binary()
    monkeypatch.setenv("CODEX_BIN", str(native))
    assert pcx.codex_binary() == str(native)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fixture")
def test_queue_executes_packaged_native_without_node(tmp_path, monkeypatch):
    root = tmp_path / "node_modules" / "@openai" / "codex"
    wrapper = root / "bin" / "codex.js"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/usr/bin/env node\n")
    launcher = tmp_path / "codex"
    launcher.symlink_to(wrapper)
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(pcx, "recorded_binary", lambda: str(launcher))
    monkeypatch.setattr(pcx, "rollout_path", lambda _: None)
    arch = "aarch64" if pcx.platform.machine() == "arm64" else "x86_64"
    triple = f"{arch}-apple-darwin" if sys.platform == "darwin" else f"{arch}-unknown-linux-musl"
    native = root / "vendor" / triple / "bin" / "codex"
    native.parent.mkdir(parents=True)
    log = tmp_path / "args.json"
    native.write_text(f"#!{sys.executable}\nimport json,sys\nopen({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n")
    native.chmod(0o755)
    message = "hello ; $(nope) & spaces"
    assert asyncio.run(pcx.queue_turn("thread", message)) == pcx.NO_REPLY
    assert json.loads(log.read_text()) == ["--remote", "unix://", "queue", "--thread", "thread", "--message", message]


@pytest.mark.skipif(os.name == "nt", reason="POSIX execute permission")
def test_queue_rejects_nonexecutable_packaged_native(tmp_path, monkeypatch):
    root = tmp_path / "node_modules" / "@openai" / "codex"
    wrapper = root / "bin" / "codex.js"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/usr/bin/env node\n")
    native = root / "vendor" / "aarch64-apple-darwin" / "bin" / "codex"
    native.parent.mkdir(parents=True)
    native.write_text("not executable")
    native.chmod(0o644)
    monkeypatch.setattr(pcx.sys, "platform", "darwin")
    monkeypatch.setattr(pcx.platform, "machine", lambda: "arm64")
    monkeypatch.setenv("CODEX_BIN", str(wrapper))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(pcx, "rollout_path", lambda _: None)
    with pytest.raises(RuntimeError, match="not executable.*repair.*CODEX_BIN"):
        asyncio.run(pcx.queue_turn("thread", "message"))


@pytest.mark.parametrize("configured,on_path,recorded,expected", [
    ("explicit native", "explicit native", "recorded native", "explicit native"),
    ("explicit native", None, "recorded native", "explicit native"),
    (None, "path native", "recorded native", "path native"),
    (None, None, "recorded native", "recorded native"),
    (None, None, None, "codex"),
])
def test_codex_binary_preserves_selection_precedence(
        monkeypatch, configured, on_path, recorded, expected):
    if configured:
        monkeypatch.setenv("CODEX_BIN", configured)
    else:
        monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(pcx.shutil, "which", lambda _: on_path)
    monkeypatch.setattr(pcx, "recorded_binary", lambda: recorded)
    assert pcx.codex_binary() == expected


class FakeDaemon:
    """Stands in for WsClient over the daemon socket: records calls, answers like the app-server daemon."""
    instances = []

    def __init__(self, via):
        self.via, self.calls, self.sent, self.closed = via, [], [], False
        self.pending = ['{"method":"item/agentMessage/delta","params":{}}', '{"method":"turn/completed","params":{}}']
        FakeDaemon.instances.append(self)

    @classmethod
    async def connect(cls, sock):
        return cls(("connect", sock))

    proc = None

    @classmethod
    async def spawn(cls, cwd=None):
        d = cls(("spawn", cwd))
        d.proc = types.SimpleNamespace(pid=4242)
        return d

    async def call(self, method, params, timeout=None):
        if method == "turn/start":
            assert timeout is None
        self.calls.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "requested-turn"}}
        return {"thread": {"id": "thread-from-daemon"}} if method == "thread/start" else {}

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        return self.pending.pop(0)

    async def close(self):
        self.closed = True


@pytest.mark.parametrize("platform,via", [("linux", ("connect", "/d.sock")), ("win32", ("spawn", "/work"))])
def test_start_thread_runs_initialize_thread_start_and_priming_turn_on_the_daemon_socket(monkeypatch, platform, via):
    FakeDaemon.instances = []
    monkeypatch.setattr(pcx, "WsClient", FakeDaemon)
    monkeypatch.setattr(pcx, "StdioClient", FakeDaemon)
    monkeypatch.setattr(pcx.sys, "platform", platform)
    faces = []
    monkeypatch.setattr(pcx, "register_face", lambda tid, pid, launched=False: faces.append((tid, pid, launched)))
    assert asyncio.run(pcx.start_thread("/d.sock", cwd="/work")) == "thread-from-daemon"
    assert faces == ([("thread-from-daemon", 4242, True)] if platform == "win32" else [])
    d = FakeDaemon.instances[0]
    assert d.via == via and d.closed and d.pending == []
    assert [c[0] for c in d.calls] == ["initialize", "thread/start", "turn/start"]
    assert d.calls[1][1] == {"cwd": "/work"}
    assert d.calls[2][1]["threadId"] == "thread-from-daemon"
    assert d.sent == [{"method": "initialized"}]


def test_start_thread_refuses_when_the_daemon_is_unreachable(monkeypatch):
    class Gone(FakeDaemon):
        @classmethod
        async def connect(cls, sock):
            raise ConnectionError("no daemon")

    monkeypatch.setattr(pcx, "WsClient", Gone)
    monkeypatch.setattr(pcx.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="not reachable"):
        asyncio.run(pcx.start_thread("/d.sock"))


def test_main_start_face_prints_the_thread_id(monkeypatch, capsys):
    seen = {}

    async def fake_start(sock, cwd=None, on_ready=None, hold=False):
        seen.update(sock=sock, cwd=cwd, hold=hold)
        on_ready("tid-1")

    monkeypatch.setattr(pcx, "start_thread", fake_start)
    monkeypatch.setattr(pcx, "socket_path", lambda: "/x.sock")
    assert pcx.main(["--start-face", "/w"]) == 0
    assert capsys.readouterr().out.strip() == "tid-1" and seen == {"sock": "/x.sock", "cwd": "/w", "hold": True}
    with pytest.raises(SystemExit):
        pcx.main(["--start-face", "a", "b"])


def test_ws_call_returns_the_matching_result_and_raises_on_error():
    class Scripted(pcx.WsClient):
        def __init__(self, inbound):
            super().__init__(None, None)
            self.inbound, self.out = list(inbound), []

        async def send(self, text):
            self.out.append(json.loads(text))

        async def recv(self):
            return self.inbound.pop(0)

    ok = Scripted(['{"method":"note"}', '{"id":1,"result":{"a":1}}'])
    assert asyncio.run(ok.call("m", {"x": 1})) == {"a": 1} and ok.out[0]["method"] == "m"
    bad = Scripted(['{"id":1,"error":{"code":-1}}'])
    with pytest.raises(RuntimeError, match="m:"):
        asyncio.run(bad.call("m", {}))


class StdioDaemon(FakeDaemon):
    """FakeDaemon whose stream carries an agent reply, for stdio_turn."""

    async def call(self, method, params, timeout=0):
        result = await super().call(method, params, timeout)
        if method == "turn/start":
            scope = {"threadId": params["threadId"], "turnId": result["turn"]["id"]}
            self.pending = [
                json.dumps({"method": "item/completed", "params": {
                    **scope, "item": {"id": "answer", "type": "agentMessage", "text": "hi there"}}}),
                json.dumps({"method": "turn/completed", "params": {
                    "threadId": scope["threadId"], "turn": {"id": scope["turnId"], "status": "completed"}}}),
            ]
        return result


def test_windows_headless_turn_runs_on_a_stdio_child_that_registers_no_face_not_codex_exec(tmp_path, monkeypatch):
    calls = stub_codex_run(monkeypatch, tmp_path)
    FakeDaemon.instances = []
    monkeypatch.setattr(pcx, "StdioClient", StdioDaemon)
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx.shutil, "which", lambda *a, **k: None)  # 3.15 which() needs _winapi under win32
    faces = []
    monkeypatch.setattr(pcx, "register_face", lambda *a, **k: faces.append(a))
    assert asyncio.run(pcx.codex_turn(str(tmp_path / "nope.sock"), "thr-1", "hello")) == "hi there"
    assert [a for a, _ in calls if "exec" in a] == []
    d = FakeDaemon.instances[0]
    assert faces == []
    assert d.via == ("spawn", None) and d.closed
    assert [c[0] for c in d.calls] == ["initialize", "thread/start", "turn/start"]
    assert d.calls[2][1]["threadId"] == "thread-from-daemon"
    assert d.calls[2][1]["input"] == [{"type": "text", "text": "hello"}]


def test_windows_headless_turn_resumes_a_thread_that_has_a_rollout(tmp_path, monkeypatch):
    stub_codex_run(monkeypatch, tmp_path, with_rollout=True)
    FakeDaemon.instances = []
    monkeypatch.setattr(pcx, "StdioClient", StdioDaemon)
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx.shutil, "which", lambda *a, **k: None)  # 3.15 which() needs _winapi under win32
    asyncio.run(pcx.codex_turn(str(tmp_path / "nope.sock"), "thr-1", "hello"))
    d = FakeDaemon.instances[0]
    assert [c[0] for c in d.calls] == ["initialize", "thread/resume", "turn/start"]
    assert d.calls[1][1]["threadId"] == "thr-1" and d.calls[2][1]["threadId"] == "thr-1"


def test_stdio_client_frames_newline_delimited_json_and_closes_the_child():
    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(b'\n{"id":1,"result":{"a":1}}\n')

        class W:
            buf = b""
            def write(self, b): W.buf += b
            async def drain(self): pass
            def close(self): pass

        class P:
            returncode = None
            killed = False
            def kill(self): P.killed = True
            async def wait(self): pass

        c = pcx.StdioClient(reader, W())
        c.proc = P()
        assert await c.call("m", {"x": 1}) == {"a": 1}
        assert json.loads(W.buf) == {"id": 1, "method": "m", "params": {"x": 1}} and W.buf.endswith(b"\n")
        reader.feed_eof()
        with pytest.raises(ConnectionError):
            await c.recv()
        await c.close()
        assert P.killed

    asyncio.run(run())


def test_stdio_receive_ends_on_child_exit_even_if_stdout_stays_open():
    async def run():
        client = pcx.StdioClient(asyncio.StreamReader(), None)
        client.proc = types.SimpleNamespace(returncode=1)
        with pytest.raises(ConnectionError, match="child exited"):
            await asyncio.wait_for(client.recv(), 1)

    asyncio.run(run())


UUID = "0d6c7a52-2f0e-4c53-9f8d-3a1b5e7c9d10"


def bind_address(registry, thread=UUID):
    """Write the engine's Codex address binding for `thread` into `registry`."""
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{thread}.json").write_text(json.dumps({
        "schema_version": 1, "provider": "codex", "session_id": thread, "address_version": 1,
        "name": "machine-a-codex-face-1", "box": pcx.socket.gethostname()}), encoding="utf-8")


def test_register_face_writes_a_peers_row_with_the_address_and_live_holder(tmp_path, monkeypatch):
    for var in ("COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER"):
        monkeypatch.delenv(var, raising=False)
    bind_address(tmp_path / "reg")
    peers = tmp_path / "peers.json"
    assert pcx.register_face(UUID, os.getpid(), peers_file=peers, registry_dir=tmp_path / "reg", launched=True) == "added"
    row = json.loads(peers.read_text(encoding="utf-8"))[0]
    assert (row["name"], row["vendor"], row["target"], row["codexPid"]) == ("machine-a-codex-face-1", "codex", UUID, os.getpid())
    assert row["role"] == "em"
    assert pcx.register_face(UUID, os.getpid(), peers_file=peers, registry_dir=tmp_path / "reg", launched=True) == "present"


def test_register_face_refuses_a_thread_the_engine_has_not_bound(tmp_path, monkeypatch):
    for var in ("COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER"):
        monkeypatch.delenv(var, raising=False)
    peers = tmp_path / "peers.json"
    with pytest.raises(RuntimeError, match="unbound"):
        pcx.register_face(UUID, os.getpid(), peers_file=peers, registry_dir=tmp_path / "reg", launched=True)
    assert not peers.exists()


def test_windows_headless_turn_still_replies_when_the_thread_is_unbound(tmp_path, monkeypatch):
    stub_codex_run(monkeypatch, tmp_path)
    monkeypatch.setattr(pcx, "StdioClient", StdioDaemon)
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx.shutil, "which", lambda *a, **k: None)  # 3.15 which() needs _winapi under win32

    def unbound(*a, **k):
        raise RuntimeError("unbound")

    monkeypatch.setattr(pcx, "register_face", unbound)
    assert asyncio.run(pcx.codex_turn(str(tmp_path / "nope.sock"), "thr-1", "hello")) == "hi there"


class _Done:
    returncode, stderr = 0, ""


def _scripted_tail(monkeypatch, polls):
    """queue_turn against a fake rollout: each poll of the tail yields the next list of rows."""
    batches = iter(polls)

    class Tail:
        def __init__(self, thread_id):
            pass

        def rows(self):
            return iter(next(batches, []))

    monkeypatch.setattr(pcx, "codex_binary", lambda: "codex")
    monkeypatch.setattr(pcx, "RolloutTail", Tail)
    monkeypatch.setattr(pcx.subprocess, "run", lambda *a, **k: _Done())


def _user(text):
    return {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                 "content": [{"type": "input_text", "text": text}]}}


def _final(text):
    return {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                                                 "content": [{"type": "output_text", "text": text}]}}


def _event(kind):
    return {"type": "event_msg", "payload": {"type": kind}}


def test_queue_turn_signals_on_echoed_once_when_the_queued_text_starts(monkeypatch):
    _scripted_tail(monkeypatch, [[_event("task_complete")], [_user("m"), _final("done")]])
    echoed = []
    out = asyncio.run(pcx.queue_turn("thr-1", "m", interval=0, on_echoed=lambda: echoed.append(1)))
    assert out == "done" and echoed == [1]


def test_legacy_queue_keeps_waiting_after_an_unrelated_turn_ends(monkeypatch):
    _scripted_tail(monkeypatch, [[_event("turn_aborted")], [], [_user("m"), _final("done")]])
    echoed = []
    out = asyncio.run(asyncio.wait_for(
        pcx.queue_turn("thr-1", "m", interval=0, on_echoed=lambda: echoed.append(1)), 1))
    assert out == "done" and echoed == [1]


def test_acknowledged_native_enqueue_is_never_retried_on_an_unrelated_turn_boundary(monkeypatch):
    async def enqueue(*args):
        return "accepted-id"

    monkeypatch.setattr(pcx, "enqueue_native", enqueue)
    _scripted_tail(monkeypatch, [[_event("turn_aborted")]])
    assert asyncio.run(pcx.queue_turn("thread", "m", timeout=.01, interval=.001)) == pcx.NO_REPLY


def test_queue_turn_behind_a_long_turn_is_not_stranded(monkeypatch):
    _scripted_tail(monkeypatch, [[_final("working")], [], []])  # no turn boundary: still queued behind the turn
    out = asyncio.run(pcx.queue_turn("thr-1", "m", timeout=0.05, interval=0.01))
    assert out == pcx.NO_REPLY


def test_a_foreign_turn_after_the_boundary_defers_the_strand_verdict(monkeypatch):
    _scripted_tail(monkeypatch, [[_event("task_complete"), _user("pm typed this")], [], []])
    out = asyncio.run(pcx.queue_turn("thr-1", "m", timeout=0.05, interval=0.01))
    assert out == pcx.NO_REPLY


@pytest.mark.parametrize("after", [
    [_user("other"), _final("foreign")],
    [_event("turn_aborted"), _user("m"), _final("later")],
    [_event("task_complete"), _final("later")],
    [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "later"}}, _final("later")],
])
def test_echo_does_not_own_a_subsequent_turn(monkeypatch, after):
    _scripted_tail(monkeypatch, [[_user("m"), *after]])
    assert asyncio.run(pcx.queue_turn("thr-1", "m", timeout=.02, interval=0)) == pcx.NO_REPLY


def test_short_prompt_never_claims_longer_concurrent_echo(monkeypatch):
    _scripted_tail(monkeypatch, [[_user("ping twice"), _final("wrong"), _user("ping"), _final("right")]])
    assert asyncio.run(pcx.queue_turn("thr-1", "ping", timeout=.02, interval=0)) == "right"


def test_native_queued_echo_uses_client_id_even_for_identical_text(monkeypatch):
    def consumed(client, turn):
        return {"type": "event_msg", "payload": {"type": "item_completed", "thread_id": "thr-1", "turn_id": turn,
                "item": {"type": "UserMessage", "id": "vendor-item", "client_id": client,
                         "content": [{"type": "text", "text": "same", "text_elements": []}]}}}

    async def enqueue(*args):
        return "mine"

    def final(text, turn):
        row = _final(text)
        row["payload"]["internal_chat_message_metadata_passthrough"] = {"turn_id": turn}
        return row

    _scripted_tail(monkeypatch, [[_user("same"), consumed("theirs", "one"), final("wrong", "one"),
                                 _event("task_complete"), _user("same"), consumed("mine", "two"),
                                 _final("unattributed"), final("foreign", "one"), final("right", "two")]])
    monkeypatch.setattr(pcx, "enqueue_native", enqueue)
    assert asyncio.run(pcx.queue_turn("thr-1", "same", timeout=.02, interval=0)) == "right"


@pytest.mark.parametrize("status, expected", [("completed", "mine"), ("interrupted", pcx.NO_REPLY)])
def test_stream_accepts_only_its_started_thread_and_turn(status, expected):
    class Stream:
        async def call(self, *args):
            return {"turn": {"id": "mine-turn"}}

        async def recv(self):
            return json.dumps(next(self.events))

    def completed(thread, turn, status="completed"):
        return {"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": turn, "status": status}}}

    def item(thread, turn, text, phase="final_answer"):
        return {"method": "item/completed", "params": {"threadId": thread, "turnId": turn,
                "item": {"id": "answer", "type": "agentMessage", "text": text, "phase": phase}}}

    ws = Stream()
    ws.events = iter([completed("foreign", "mine-turn"), item("mine-thread", "other", "wrong"),
                      completed("mine-thread", "other"), item("mine-thread", "mine-turn", "mine"),
                      item("mine-thread", "mine-turn", "comment", phase="commentary"),
                      item("foreign", "mine-turn", "wrong"), completed("mine-thread", "mine-turn", status)])
    assert asyncio.run(pcx.turn_reply(ws, "mine-thread", "ask", 1)) == expected


def _scripted_queue(monkeypatch, tmp_path, platform, queue_stderrs, start_rc=0):
    """Drive queue_turn with `codex queue` failing per queue_stderrs (the last one repeats); record argv."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(pcx.sys, "platform", platform)
    monkeypatch.setattr(pcx, "codex_binary", lambda: "codex")
    monkeypatch.setattr(pcx, "RolloutTail", lambda thread_id: (_ for _ in ()).throw(OSError("no rollout")))

    async def no_native(*args):
        return None

    monkeypatch.setattr(pcx, "enqueue_native", no_native)
    queued = iter(queue_stderrs)
    last = [queue_stderrs[-1]]
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv[1:])
        if "queue" in argv:
            last[0] = next(queued, last[0])
            return subprocess.CompletedProcess(argv, 1, "", last[0])
        return subprocess.CompletedProcess(argv, start_rc, "", "")

    monkeypatch.setattr(pcx.subprocess, "run", fake_run)
    return calls


_WIN_SOCK = "\\".join(["C:", "Users", "x", ".codex", "app-server-control", "app-server-control.sock"])
_OTHER_SOCK = "/".join(["C:", "other.sock"])
_POSIX_SOCK = "/".join(["", "h" + "ome", "x", ".codex", "app-server-control", "app-server-control.sock"])

DEAD_SOCKET_REASONS = [
    f"Error: connect to unix://{_WIN_SOCK} refused (os error 10061)",
    f"error: connect to unix://{_POSIX_SOCK}: Connection refused (os error 111)",
    f"error: connect to unix://{_POSIX_SOCK}: No such file or directory (os error 2)",
]


@pytest.mark.parametrize("platform", ["win32", "darwin"])
@pytest.mark.parametrize("reason", DEAD_SOCKET_REASONS)
def test_refused_socket_starts_the_daemon_once_and_requeues_once(tmp_path, monkeypatch, platform, reason):
    calls = _scripted_queue(monkeypatch, tmp_path, platform, [reason, reason], start_rc=1)
    with pytest.raises(pcx.QueueFailed, match="no live Codex app-server") as raised:
        asyncio.run(pcx.queue_turn("thr-1", "hi"))
    assert reason in str(raised.value) and "delivery is uncertain" not in str(raised.value)
    assert [c[0] if c[0] != "--remote" else "queue" for c in calls] == ["queue", "app-server", "queue"]
    assert calls[1] == ["app-server", "daemon", "start"]


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_stale_socket_recovers_when_the_started_daemon_accepts_the_requeue(tmp_path, monkeypatch, platform):
    calls = _scripted_queue(monkeypatch, tmp_path, platform, [DEAD_SOCKET_REASONS[0], ""], start_rc=1)

    def accepted(argv, **kw):
        calls.append(argv[1:])
        if "queue" in argv:
            dead = sum(1 for c in calls if "queue" in c) == 1
            return subprocess.CompletedProcess(argv, 1 if dead else 0, "", DEAD_SOCKET_REASONS[0] if dead else "")
        return subprocess.CompletedProcess(argv, 1, "", "already running")

    monkeypatch.setattr(pcx.subprocess, "run", accepted)
    assert asyncio.run(pcx.queue_turn("thr-1", "hi")) == pcx.NO_REPLY
    assert [c[0] for c in calls].count("app-server") == 1 and len(calls) == 3


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_missing_file_without_a_connect_failure_starts_no_daemon(tmp_path, monkeypatch, platform):
    calls = _scripted_queue(monkeypatch, tmp_path, platform, ["error: rollout: No such file or directory (os error 2)"])
    with pytest.raises(RuntimeError, match="delivery is uncertain"):
        asyncio.run(pcx.queue_turn("thr-1", "hi"))
    assert len(calls) == 1 and not any("app-server" in c for c in calls)


def test_no_turn_path_carries_a_wall_deadline_by_default():
    import inspect

    assert not hasattr(pcx, "TURN_TIMEOUT")
    for fn in (pcx.codex_turn, pcx.queue_turn, pcx.exec_turn, pcx.stdio_turn, pcx.WsClient.call):
        assert inspect.signature(fn).parameters["timeout"].default is None, fn.__name__


def test_headless_exec_runs_without_a_wall_timeout(tmp_path, monkeypatch):
    calls = stub_codex_run(monkeypatch, tmp_path)
    assert asyncio.run(pcx.exec_turn("thr-1", "hi")) == "exec-reply"
    assert "timeout" not in calls[0][1]


def test_a_slow_reply_is_awaited_without_a_deadline():
    class Slow(pcx.WsClient):
        async def send(self, text):
            pass

        async def recv(self):
            await asyncio.sleep(0.2)
            return json.dumps({"id": 1, "result": {"ok": True}})

    assert asyncio.run(Slow(None, None).call("m", {})) == {"ok": True}


def test_queue_turn_ends_when_the_enqueued_app_server_stops_listening(monkeypatch):
    async def enqueue(*args):
        return "accepted-id"

    async def gone(endpoint):
        return True

    monkeypatch.setattr(pcx, "enqueue_native", enqueue)
    monkeypatch.setattr(pcx, "_endpoint_gone", gone)
    monkeypatch.setattr(pcx, "ENDPOINT_PROBE_SECONDS", 0)
    _scripted_tail(monkeypatch, [])
    assert asyncio.run(asyncio.wait_for(pcx.queue_turn("thr-1", "m", interval=0.001), 5)) == pcx.NO_REPLY


def test_queue_turn_keeps_waiting_while_the_app_server_listens(monkeypatch):
    async def enqueue(*args):
        return "accepted-id"

    async def alive(endpoint):
        return False

    monkeypatch.setattr(pcx, "enqueue_native", enqueue)
    monkeypatch.setattr(pcx, "_endpoint_gone", alive)
    monkeypatch.setattr(pcx, "ENDPOINT_PROBE_SECONDS", 0)
    echo = {"type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": "thr-1", "turn_id": "t1",
        "item": {"type": "UserMessage", "client_id": "accepted-id"}}}
    final = _final("done")
    final["payload"]["turn_id"] = "t1"
    _scripted_tail(monkeypatch, [[]] * 20 + [[echo, final]])
    assert asyncio.run(asyncio.wait_for(pcx.queue_turn("thr-1", "m", interval=0.001), 5)) == "done"


@pytest.mark.parametrize("reply_at_exit", [False, True])
def test_legacy_queue_waits_for_an_observed_host_to_go_away(monkeypatch, reply_at_exit):
    async def legacy(*args):
        return None

    probes = iter([True, None, False, True])

    async def gone(endpoint):
        return next(probes)

    monkeypatch.setattr(pcx, "enqueue_native", legacy)
    monkeypatch.setattr(pcx, "_endpoint_gone", gone)
    monkeypatch.setattr(pcx, "ENDPOINT_PROBE_SECONDS", 0)
    final_poll = [_user("m"), _final("done")] if reply_at_exit else []
    _scripted_tail(monkeypatch, [[], [], [], [], final_poll])
    reply = asyncio.run(asyncio.wait_for(pcx.queue_turn("thr-1", "m", interval=0), 1))
    assert reply == ("done" if reply_at_exit else pcx.NO_REPLY)
    assert next(probes, "exhausted") == "exhausted"


def test_legacy_queue_with_inconclusive_probes_waits_unbounded_until_the_reply(monkeypatch):
    async def legacy(*args):
        return None

    async def inconclusive(endpoint):
        return None

    monkeypatch.setattr(pcx, "enqueue_native", legacy)
    monkeypatch.setattr(pcx, "_endpoint_gone", inconclusive)
    monkeypatch.setattr(pcx, "ENDPOINT_PROBE_SECONDS", 0)
    _scripted_tail(monkeypatch, [[]] * 50 + [[_user("m"), _final("late")]])
    assert asyncio.run(asyncio.wait_for(pcx.queue_turn("thr-1", "m", interval=0), 5)) == "late"


def test_legacy_queue_with_inconclusive_probes_never_self_terminates(monkeypatch):
    async def legacy(*args):
        return None

    async def inconclusive(endpoint):
        return None

    monkeypatch.setattr(pcx, "enqueue_native", legacy)
    monkeypatch.setattr(pcx, "_endpoint_gone", inconclusive)
    monkeypatch.setattr(pcx, "ENDPOINT_PROBE_SECONDS", 0)
    _scripted_tail(monkeypatch, [])
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(pcx.queue_turn("thr-1", "m", interval=0.001), 0.3))


@posix_only
def test_endpoint_gone_distinguishes_a_missing_socket_from_a_listening_one():
    async def go():
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="cx") as d:
            sock = d + "/s.sock"
            assert await pcx._endpoint_gone(sock) is True
            server = await asyncio.start_unix_server(lambda r, w: w.close(), path=sock)
            try:
                assert await pcx._endpoint_gone(sock) is False
            finally:
                server.close()
                await server.wait_closed()

    asyncio.run(go())


STEER_THREAD = "021a1241-4543-7400-bcb3-f2cd11345670"


@posix_only
def test_steer_native_sends_turn_steer_with_the_running_turn_id(tmp_path):
    async def go(sock):
        return await pcx.steer_native(sock, STEER_THREAD, "mid-turn text")

    turn_id, calls = run_against(tmp_path, go)
    assert turn_id == "turn-live"
    assert [row["method"] for row in calls] == ["initialize", "initialized", "thread/turns/list", "turn/steer"]
    assert calls[2]["params"]["threadId"] == STEER_THREAD
    params = calls[-1]["params"]
    assert params["threadId"] == STEER_THREAD and params["expectedTurnId"] == "turn-live"
    assert params["input"] == [{"type": "text", "text": "mid-turn text", "text_elements": []}]
    assert pcx.uuid.UUID(params["clientUserMessageId"])


@posix_only
@pytest.mark.parametrize("server_kw,steers", [
    ({"turn_status": None}, False),
    ({"turn_status": "completed"}, False),
    ({"steer_result": "unsupported"}, True),
    ({"steer_result": "mismatch"}, True),
])
def test_steer_native_refusal_returns_none_instead_of_raising(tmp_path, server_kw, steers):
    async def go(sock):
        return await pcx.steer_native(sock, STEER_THREAD, "text")

    result, calls = run_against(tmp_path, go, **server_kw)
    assert result is None
    assert any(row.get("method") == "turn/steer" for row in calls) is steers


@posix_only
def test_steer_native_without_a_socket_or_with_a_bad_thread_id_returns_none(tmp_path):
    async def go(_sock):
        assert await pcx.steer_native(str(tmp_path / "missing.sock"), STEER_THREAD, "t") is None
        assert await pcx.steer_native(_sock, "not-a-uuid", "t") is None

    _, calls = run_against(tmp_path, go)
    assert calls == []


def test_steer_native_on_windows_connects_to_the_control_socket_instead_of_refusing(monkeypatch):
    seen = []

    async def refuse(endpoint, path="/"):
        seen.append(endpoint)
        raise OSError("no listener")

    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx.WsClient, "connect", staticmethod(refuse))
    assert asyncio.run(pcx.steer_native(pcx.socket_path(), STEER_THREAD, "t")) is None
    assert seen == [str(pcx.codex_home() / pcx.CONTROL_SOCKET)]


class _ScriptedQueueWs:
    """Daemon connection stand-in whose thread/queue/add answers with a scripted error or a receipt."""

    def __init__(self, error=None):
        self.error, self.calls = error, []

    async def call(self, method, params, timeout=None):
        self.calls.append(method)
        if method == "mcpServerStatus/list":
            return {"data": [{"name": "codex_tui", "runtimeStatus": "connected",
                              "httpOrigin": "http://127.0.0.1:9"}]}
        if self.error:
            raise pcx.RpcError(method, self.error)
        return {"queuedSubmission": {"id": "s", "clientUserMessageId": params["clientUserMessageId"]}}


def _daemon_with(monkeypatch, ws):
    class Daemon:
        def __init__(self, endpoint, daemon):
            pass

        async def __aenter__(self):
            return ws

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(pcx, "_verified_daemon", Daemon)
    pcx._QUEUE_FULL.clear()


_FULL = {"code": -32600, "message": "queue cannot contain more than 100 submissions"}


def test_queue_full_daemon_enqueue_raises_queue_full_with_cap_and_never_retries(monkeypatch):
    ws = _ScriptedQueueWs(_FULL)
    _daemon_with(monkeypatch, ws)
    with pytest.raises(pcx.QueueFull) as raised:
        asyncio.run(pcx.daemon_enqueue("/d.sock", "thr-1", "peer", 1, lambda *_: True, "hello"))
    assert raised.value.cap == 100 and raised.value.thread_id == "thr-1"
    assert isinstance(raised.value, pcx.QueueFailed)
    assert ws.calls.count("thread/queue/add") == 1
    state = pcx.queue_full_state("thr-1")
    assert state["state"] == "queue-full" and state["depth"] == 100


def test_queue_full_state_expires_after_the_ttl_and_clears_on_an_accepted_send(monkeypatch):
    _daemon_with(monkeypatch, _ScriptedQueueWs(_FULL))
    with pytest.raises(pcx.QueueFull):
        asyncio.run(pcx.daemon_enqueue("/d.sock", "thr-1", "peer", 1, lambda *_: True, "x"))
    assert pcx.queue_full_state("thr-1") is not None
    pcx._QUEUE_FULL["thr-1"]["at"] -= pcx.QUEUE_FULL_TTL_S
    assert pcx.queue_full_state("thr-1") is None and "thr-1" not in pcx._QUEUE_FULL
    _daemon_with(monkeypatch, _ScriptedQueueWs())
    pcx._QUEUE_FULL["thr-1"] = {"state": "queue-full", "depth": 100, "at": pcx.time.monotonic()}
    asyncio.run(pcx.daemon_enqueue("/d.sock", "thr-1", "peer", 1, lambda *_: True, "x"))
    assert pcx.queue_full_state("thr-1") is None


@pytest.mark.parametrize("error", [
    {"code": -32600, "message": "expectedTurnId mismatch"},
    {"code": -32602, "message": "queue cannot contain more than 100 submissions"},
    {"code": -32600, "message": None},
])
def test_queue_full_requires_code_32600_and_the_queue_cap_wording(monkeypatch, error):
    _daemon_with(monkeypatch, _ScriptedQueueWs(error))
    with pytest.raises(pcx.RpcError) as raised:
        asyncio.run(pcx.daemon_enqueue("/d.sock", "thr-1", "peer", 1, lambda *_: True, "x"))
    assert not isinstance(raised.value, pcx.QueueFull)
    assert pcx.queue_full_state("thr-1") is None


class _ReconcileWs:
    """Queue stand-in with list/delete; records every method so a clear can be ruled out."""

    def __init__(self, ids, delete_fails=()):
        self.queue = [{"id": f"sub-{i}", "clientUserMessageId": i} for i in ids]
        self.calls, self.delete_fails = [], set(delete_fails)

    async def call(self, method, params, timeout=None):
        self.calls.append(method)
        if method == "thread/queue/list":
            return {"data": list(self.queue), "nextCursor": None}
        if method == "thread/queue/delete":
            if params["queuedSubmissionId"] in self.delete_fails:
                raise pcx.RpcError(method, {"code": -32603, "message": "boom"})
            self.queue = [s for s in self.queue if s["id"] != params["queuedSubmissionId"]]
            return {"deleted": True}
        raise AssertionError(method)


def _consumed_row(thread, client):
    return {"type": "event_msg", "payload": {"type": "item_completed", "thread_id": thread, "turn_id": "t",
            "item": {"type": "UserMessage", "id": "v", "client_id": client, "content": []}}}


def test_reconcile_removes_only_delivered_submissions_and_never_clears(monkeypatch):
    ws = _ReconcileWs(["a", "b", "c"])
    pcx._QUEUE_FULL["thr-1"] = {"state": "queue-full", "depth": 3, "at": pcx.time.monotonic()}
    rows = [_consumed_row("thr-1", "a"), _consumed_row("thr-1", "c"), _consumed_row("other", "b"),
            _user("a")]
    summary = asyncio.run(pcx.reconcile_queue(ws, "thr-1", rows))
    assert [s["clientUserMessageId"] for s in ws.queue] == ["b"]
    assert summary["removed"] == ["sub-a", "sub-c"] and summary["remaining"] == 1 and summary["failed"] == []
    assert ws.calls == ["thread/queue/list", "thread/queue/delete", "thread/queue/delete"]
    assert pcx.queue_full_state("thr-1") is None


def test_reconcile_with_nothing_delivered_touches_nothing_and_keeps_queue_full(monkeypatch):
    ws = _ReconcileWs(["a", "b"])
    pcx._QUEUE_FULL["thr-1"] = {"state": "queue-full", "depth": 2, "at": pcx.time.monotonic()}
    summary = asyncio.run(pcx.reconcile_queue(ws, "thr-1", []))
    assert summary["removed"] == [] and len(ws.queue) == 2 and ws.calls == ["thread/queue/list"]
    assert pcx.queue_full_state("thr-1") is not None


def test_reconcile_failed_delete_leaves_the_submission_and_continues():
    ws = _ReconcileWs(["a", "b"], delete_fails=["sub-a"])
    summary = asyncio.run(pcx.reconcile_queue(ws, "thr-1", [_consumed_row("thr-1", "a"), _consumed_row("thr-1", "b")]))
    assert summary["failed"] == ["sub-a"] and summary["removed"] == ["sub-b"]
    assert [s["id"] for s in ws.queue] == ["sub-a"]


def test_main_reconcile_subcommand_prints_the_summary(monkeypatch, capsys):
    async def fake(endpoint, thread):
        return {"thread_id": thread, "removed": []}

    monkeypatch.setattr(pcx, "reconcile_native", fake)
    monkeypatch.setattr(pcx, "socket_path", lambda: "/x.sock")
    assert pcx.main(["reconcile", "thr-9"]) == 0
    assert json.loads(capsys.readouterr().out) == {"thread_id": "thr-9", "removed": []}


@posix_only
def test_queue_full_adapter_path_replies_not_handed_off_without_retry_or_exec(tmp_path, monkeypatch):
    thread = "021a1241-4543-7400-bcb3-f2cd11345670"
    spawned, enqueued = [], []
    pcx._QUEUE_FULL.clear()
    monkeypatch.setattr(pcx, "rollout_path", lambda _: None)
    monkeypatch.setattr(pcx.subprocess, "run", lambda argv, **kw: spawned.append(argv))

    async def send(sock):
        return await pcx.codex_turn(sock, thread, "m", tui_held=True, on_queued=lambda: enqueued.append(1))

    reply, calls = run_against(tmp_path, send, queue_result="full")
    assert pcx.QUEUE_FULL_REPLY_RE.search(reply).group(1) == "100"
    assert [row["method"] for row in calls] == ["initialize", "initialized", "thread/queue/add"]
    assert spawned == [] and enqueued == []
    assert pcx.queue_full_state(thread)["depth"] == 100


async def _loopback_daemon(paths, calls, running):
    """A loopback ws daemon that upgrades only at "/" (like the TUI's ws app-server) and answers steer/start."""
    async def handle(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        paths.append(head.split(" ", 2)[1])
        if paths[-1] != "/":
            writer.write(b"HTTP/1.1 404 Not Found\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        key = [l.split(": ", 1)[1] for l in head.split("\r\n") if l.lower().startswith("sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())

        def send(obj):
            writer.write(frame(0x1, json.dumps(obj).encode()))

        try:
            while True:
                op, data = await read_client_frame(reader)
                if op == 0x8:
                    break
                msg = json.loads(data)
                method = msg.get("method")
                calls.append(msg)
                if method == "thread/turns/list":
                    turns = [{"id": "turn-live", "status": "inProgress"}] if running else []
                    send({"id": msg["id"], "result": {"data": turns, "nextCursor": None}})
                elif method == "turn/steer":
                    send({"id": msg["id"], "result": {"turnId": msg["params"]["expectedTurnId"]}})
                elif method == "turn/start":
                    turn = {"id": "turn-new", "status": "completed"}
                    scope = {"threadId": "thr-1", "turnId": "turn-new"}
                    send({"id": msg["id"], "result": {"turn": turn}})
                    send({"method": "item/completed", "params": {
                        **scope, "item": {"type": "agentMessage", "id": "a", "text": "started-reply"}}})
                    send({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": turn}})
                elif "id" in msg:
                    send({"id": msg["id"], "result": {}})
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


def _win32_tui(monkeypatch, port, queued):
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx, "_session_server_module", lambda: types.SimpleNamespace(
        read_directory_port=lambda cwd: port if cwd == "/work" else None))

    async def queue(thread_id, text, timeout, *, on_queued, on_echoed, sock):
        assert sock == "/shared"
        queued.append((thread_id, text))
        return pcx.NO_REPLY

    monkeypatch.setattr(pcx, "queue_turn", queue)


@pytest.mark.parametrize("running", [True, False])
def test_win32_tui_steers_or_starts_through_the_loopback_ws_daemon(monkeypatch, running):
    paths, calls, queued = [], [], []

    async def go():
        server = await _loopback_daemon(paths, calls, running)
        try:
            _win32_tui(monkeypatch, server.sockets[0].getsockname()[1], queued)
            return await pcx.codex_turn("/shared", "thr-1", "ping", tui_held=True, cwd="/work")
        finally:
            server.close()
            await server.wait_closed()

    out = asyncio.run(go())
    assert queued == [] and set(paths) == {"/"}
    methods = [c.get("method") for c in calls]
    if running:
        assert "accepted by active turn turn-live" in out and "turn/steer" in methods and "turn/start" not in methods
    else:
        assert out == "started-reply" and "turn/start" in methods and "turn/steer" not in methods


@pytest.mark.parametrize("case", ["no-port", "unconnectable", "no-cwd"])
def test_win32_tui_without_a_reachable_daemon_keeps_the_queue_route(monkeypatch, case):
    queued = []
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
    _win32_tui(monkeypatch, None if case == "no-port" else dead_port, queued)
    cwd = None if case == "no-cwd" else "/work"
    assert asyncio.run(pcx.codex_turn("/shared", "thr-1", "ping", tui_held=True, cwd=cwd)) == pcx.NO_REPLY
    assert queued == [("thr-1", "ping")]


def test_endpoint_path_is_slash_for_ws_daemons_and_rpc_for_unix_sockets():
    assert pcx._endpoint_path("ws://127.0.0.1:5000") == "/"
    assert pcx._endpoint_path("/run/private.sock") == "/rpc"


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_reconcile_native_connects_over_the_control_socket_and_reads_the_rollout_off_the_loop(
        tmp_path, monkeypatch, platform):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_APP_SERVER_SOCK", raising=False)
    monkeypatch.setattr(pcx.sys, "platform", platform)
    monkeypatch.setattr(pcx.shutil, "which", lambda *a, **k: None)
    ws = _ReconcileWs(["a", "b"])
    ws.writer = types.SimpleNamespace(close=lambda: None)
    seen = {}

    async def connect(endpoint, **kw):
        seen["endpoint"] = endpoint
        return ws

    async def initialize(_ws):
        seen["initialized"] = True

    def read_rows(path):
        seen["thread"] = threading.current_thread()
        return [_consumed_row("thr-1", "a")]

    monkeypatch.setattr(pcx.WsClient, "connect", connect)
    monkeypatch.setattr(pcx, "_initialize_native", initialize)
    monkeypatch.setattr(pcx, "rollout_path", lambda thread_id: "rollout")
    monkeypatch.setattr(pcx, "rollout_rows", read_rows)

    async def go():
        return await pcx.reconcile_native(pcx.socket_path(), "thr-1"), threading.current_thread()

    summary, loop_thread = asyncio.run(go())
    assert seen["endpoint"] == str(tmp_path / pcx.CONTROL_SOCKET) and seen["initialized"]
    assert seen["thread"] is not loop_thread
    assert summary["removed"] == ["sub-a"] and summary["remaining"] == 1


def test_reconcile_native_on_win32_keeps_an_explicit_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setattr(pcx.shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(pcx, "rollout_path", lambda thread_id: None)
    monkeypatch.setattr(pcx, "rollout_rows", lambda path: [])
    seen = []

    async def connect(endpoint, **kw):
        seen.append(endpoint)
        raise OSError("refused")

    monkeypatch.setattr(pcx.WsClient, "connect", connect)
    with pytest.raises(OSError):
        asyncio.run(pcx.reconcile_native(_OTHER_SOCK, "thr-1"))
    assert seen == [_OTHER_SOCK]


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_cli_fallback_queue_full_returns_the_named_reply_and_never_retries(tmp_path, monkeypatch, platform):
    pcx._QUEUE_FULL.clear()
    calls = _scripted_queue(monkeypatch, tmp_path, platform,
                            ["Error: queue cannot contain more than 100 submissions"])
    queued = []
    reply = asyncio.run(pcx.queue_turn("thr-1", "hi", on_queued=lambda: queued.append(1)))
    assert pcx.QUEUE_FULL_REPLY_RE.search(reply).group(1) == "100"
    assert len(calls) == 1 and queued == []
    assert pcx.queue_full_state("thr-1")["depth"] == 100


def test_cli_fallback_other_failure_still_reads_delivery_uncertain(tmp_path, monkeypatch):
    pcx._QUEUE_FULL.clear()
    _scripted_queue(monkeypatch, tmp_path, "win32", ["error: something else broke"])
    with pytest.raises(RuntimeError, match="delivery is uncertain"):
        asyncio.run(pcx.queue_turn("thr-1", "hi"))
    assert pcx.queue_full_state("thr-1") is None


THREAD = "021a1241-4543-7400-bcb3-f2cd11345670"


class _Ws:
    """A scripted app-server connection: `script` maps a method to a result, an exception to raise, or a callable of the params."""

    def __init__(self, script):
        self.script, self.calls = dict(script), []
        self.writer = types.SimpleNamespace(close=lambda: None)

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        out = self.script.get(method, {})
        out = out(params) if callable(out) else out
        if isinstance(out, Exception):
            raise out
        return out

    async def send(self, text):
        return None


def _connect_to(monkeypatch, by_endpoint):
    seen = []

    async def connect(endpoint, host="localhost", path="/"):
        seen.append(endpoint)
        ws = by_endpoint.get(endpoint)
        if ws is None:
            raise OSError("no server")
        return ws

    monkeypatch.setattr(pcx.WsClient, "connect", connect)
    return seen


def _add_ws():
    return _Ws({"thread/queue/add": lambda p: {"queuedSubmission": {"id": "s", "clientUserMessageId": p["clientUserMessageId"]}}})


def test_a_win32_enqueue_gets_a_client_id_through_the_control_socket_and_falls_back_to_the_cli_when_it_is_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(pcx.sys, "platform", "win32")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_APP_SERVER_SOCK", "elsewhere.sock")
    control = str(tmp_path / pcx.CONTROL_SOCKET)
    seen = _connect_to(monkeypatch, {control: _add_ws()})
    client_id = asyncio.run(pcx.enqueue_native(pcx.socket_path(), THREAD, "hello"))
    assert pcx.uuid.UUID(client_id) and seen == [control]
    seen = _connect_to(monkeypatch, {})
    assert asyncio.run(pcx.enqueue_native(pcx.socket_path(), THREAD, "hello")) is None  # the CLI path takes it
    assert seen == [control]


def _write_rollout(tmp_path, rows):
    path = tmp_path / "rollout.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _stamped(row, at):
    return {**row, "timestamp": pcx.datetime.fromtimestamp(at, pcx.datetime.now().astimezone().tzinfo).isoformat()}


def test_withdraw_reports_delivered_withdrawn_absent_and_unknown_with_one_listing(monkeypatch, tmp_path):
    ws = _ReconcileWs(["wd", "stuck", "ran"])
    ws.writer = types.SimpleNamespace(close=lambda: None)
    real_call = ws.call

    async def call(method, params, timeout=None):
        if method == "initialize":
            return {}
        if method == "thread/queue/delete" and params["queuedSubmissionId"] == "sub-stuck":
            return {"deleted": False}
        return await real_call(method, params, timeout)

    ws.call = call
    ws.send = lambda text: asyncio.sleep(0)
    _connect_to(monkeypatch, {"ep": ws})
    monkeypatch.setattr(pcx, "rollout_path", lambda _t: _write_rollout(tmp_path, [_consumed_row(THREAD, "ran")]))
    out = asyncio.run(pcx.withdraw_native("ep", THREAD, ["wd", "stuck", "ran", "gone"]))
    assert out == {"wd": "withdrawn", "stuck": "unknown", "ran": "delivered", "gone": "absent"}
    assert ws.calls.count("thread/queue/list") == 1
    _connect_to(monkeypatch, {})
    assert asyncio.run(pcx.withdraw_native("ep", THREAD, ["wd", "ran"])) == {"wd": "unknown", "ran": "unknown"}


def test_an_echo_older_than_a_fixed_size_tail_still_reads_delivered(monkeypatch, tmp_path):
    old = _stamped(_consumed_row(THREAD, "old"), 1_000.0)
    filler = [_stamped({"type": "response_item", "payload": {"type": "message", "pad": "x" * 200}}, 5_000.0) for _ in range(4000)]
    path = _write_rollout(tmp_path, [old, *filler])
    assert path.stat().st_size > 3 * pcx.ROLLOUT_CHUNK_BYTES
    assert pcx.rollout_delivered_since(path, THREAD, None) == {"old"}
    assert pcx.rollout_delivered_since(path, THREAD, 900.0) == {"old"}
    monkeypatch.setattr(pcx, "rollout_path", lambda _t: path)
    _connect_to(monkeypatch, {"ep": _Ws({"thread/queue/list": {"data": []}})})
    assert asyncio.run(pcx.withdraw_native("ep", THREAD, ["old"], since=900.0)) == {"old": "delivered"}


def test_a_skipped_steer_names_why(monkeypatch):
    running = {"data": [{"id": "turn-1", "status": "inProgress"}]}
    idle = {"data": [{"id": "turn-1", "status": "completed"}]}
    cases = {
        "no-endpoint": (None, ""),
        "connect-failed": ({}, "ep"),
        "no-running-turn": ({"ep": _Ws({"thread/turns/list": idle})}, "ep"),
        "steer-refused": ({"ep": _Ws({"thread/turns/list": running, "turn/steer": pcx.RpcError("turn/steer", {"code": -32600, "message": "no"})})}, "ep"),
    }
    for reason, (servers, endpoint) in cases.items():
        _connect_to(monkeypatch, servers or {})
        outcome = {}
        assert asyncio.run(pcx.steer_native(endpoint, THREAD, "hi", outcome)) is None
        assert outcome["reason"] == reason and bool(outcome.get("sent")) is (reason == "steer-refused")


def test_a_steer_finds_the_turn_on_the_tuis_own_server_and_never_steers_twice_after_a_lost_reply(monkeypatch):
    running = {"data": [{"id": "turn-1", "status": "inProgress"}]}
    tui = _Ws({"thread/turns/list": running, "turn/steer": {"turnId": "turn-1"}})
    control = _Ws({"thread/turns/list": {"data": []}})
    seen = _connect_to(monkeypatch, {"tui": tui, "control": control})
    assert asyncio.run(pcx.steer_thread(["tui", "control"], THREAD, "hi")) == "turn-1" and seen == ["tui"]
    lost = _Ws({"thread/turns/list": running, "turn/steer": pcx.RpcError("turn/steer", {"code": -32603, "message": "lost"})})
    seen = _connect_to(monkeypatch, {"tui": lost, "control": _Ws({"thread/turns/list": running, "turn/steer": {"turnId": "turn-1"}})})
    outcome = {}
    assert asyncio.run(pcx.steer_thread(["tui", "control"], THREAD, "hi", outcome)) is None
    assert seen == ["tui"] and outcome["reason"] == "steer-refused"
    seen = _connect_to(monkeypatch, {"control": _Ws({"thread/turns/list": running, "turn/steer": {"turnId": "turn-1"}})})
    assert asyncio.run(pcx.steer_thread(["tui", "control"], THREAD, "hi")) == "turn-1" and seen == ["tui", "control"]


def test_turn_running_asks_the_tuis_server_then_the_control_socket_then_the_rollout(monkeypatch, tmp_path):
    running = {"data": [{"id": "turn-1", "status": "inProgress"}]}
    _connect_to(monkeypatch, {"tui": _Ws({"thread/turns/list": running}), "ctl": _Ws({"thread/turns/list": {"data": []}})})
    assert asyncio.run(pcx.turn_running("ctl", THREAD, private="tui")) is True
    assert asyncio.run(pcx.turn_running("ctl", THREAD)) is False
    _connect_to(monkeypatch, {})
    started = {"type": "event_msg", "payload": {"type": "task_started"}}
    ended = {"type": "event_msg", "payload": {"type": "task_complete"}}
    for rows, expect in (([started], True), ([started, ended], False), ([{"type": "turn_context"}], None)):
        monkeypatch.setattr(pcx, "rollout_path", lambda _t, rows=rows: _write_rollout(tmp_path, rows))
        assert asyncio.run(pcx.turn_running("ctl", THREAD, private="tui")) is expect
