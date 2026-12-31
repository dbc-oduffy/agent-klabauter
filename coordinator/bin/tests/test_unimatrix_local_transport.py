"""Native local transport checks run on Windows named pipes and POSIX sockets alike."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import uuid

import pytest


BIN = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("size", [1, 150000])
def test_native_control_roundtrip_without_eof_or_size_loss(size):
    router = load("unimatrix-peer-router")
    tmp = tempfile.mkdtemp(prefix="um-", dir=None if os.name == "nt" else "/tmp")

    async def go():
        endpoint = router.endpoint_path(f"transport-test-{uuid.uuid4().hex}", tmp)

        async def answer(reader, writer):
            request = json.loads(await reader.readline())
            writer.write((json.dumps({"ok": True, "size": len(request["text"])}) + "\n").encode())
            await writer.drain()
            writer.close()

        server = await router._transport().start_server(answer, endpoint, router.FRAME_LIMIT)
        try:
            reply = await asyncio.to_thread(router.request_line, endpoint, {"text": "x" * size}, 2)
            assert reply == {"ok": True, "size": size}
        finally:
            server.close()

    try:
        asyncio.run(go())
    finally:
        shutil.rmtree(tmp)


def test_50_proactor_listeners_allocate_one_accept_each_and_no_threads(monkeypatch):
    transport = load("unimatrix-peer-router")._transport()

    class Handle:
        def __init__(self, first):
            self.first = first
            self.closed = False

        def close(self):
            self.closed = True

    async def go():
        loop = asyncio.get_running_loop()
        handles = []
        accepted = []
        class Proactor:
            def accept_pipe(self, handle):
                handles.append(handle)
                return loop.create_future()
        with monkeypatch.context() as patch:
            patch.setattr(loop, "_proactor", Proactor(), raising=False)
            patch.setattr(loop, "_make_duplex_pipe_transport",
                                lambda handle, protocol: accepted.append(handle), raising=False)
            patch.setattr(transport.PipeServer, "_security", staticmethod(lambda: object()))
            patch.setattr(transport.PipeServer, "_overlapped_handle", lambda _, first: Handle(first))
            patch.setattr(transport.threading.Thread, "start", lambda *_: pytest.fail("allocated a thread"))
            servers = [await transport.start_server(routing_noop, r"\\.\pipe\fixture" + str(n), 256)
                       for n in range(50)]
            assert len(handles) == 50 and all(handle.first for handle in handles)
            servers[0].accepting.set_result(handles[0])
            await asyncio.sleep(0)
            assert accepted == [handles[0]] and len(handles) == 51 and not handles[-1].first
            for server in servers:
                server.close()
            await asyncio.sleep(0)
            assert all(handle.closed for handle in handles[1:]) and not accepted[0].closed

    async def routing_noop(reader, writer):
        writer.close()
    asyncio.run(go())


@pytest.mark.parametrize("chunks, expected", [
    ([b'{"type":"auth",', b'"token":"test"}\n', b'{"op":', b'"send"}\n'], ("test", b'{"op":"send"}\n')),
    ([b'{"op":"list"}\n'], (None, b'{"op":"list"}\n')),
    ([b'bad-json\n'], None),
    ([b'{"type":"auth","token":"test"}\n', b"x" * 40], None),
])
def test_proactor_reader_bounds_messages_and_preserves_auth(chunks, expected):
    server = object.__new__(load("unimatrix-peer-router").PipeServer)
    server.limit = 64
    class Stream:
        async def read(self, limit):
            return chunks.pop(0) if chunks else b""
    class Writer:
        closed = False
        def close(self):
            self.closed = True
    seen = []
    async def receive(reader, writer):
        seen.append((reader.auth_token, await reader.read()))
    server.handler = receive
    writer = Writer()
    asyncio.run(server._serve_stream(Stream(), writer))
    assert writer.closed
    assert seen == ([] if expected is None else [expected])


@pytest.mark.skipif(os.name != "nt", reason="Windows IOCP and named pipe peer PID")
def test_windows_50_private_listeners_share_iocp_and_preserve_native_client_pid():
    import threading
    import pywintypes
    import win32pipe
    transport = load("unimatrix-peer-router")._transport()

    async def go():
        servers = []
        threads = set(threading.enumerate())
        group = uuid.uuid4().hex
        async def receive(reader, writer):
            pipe = writer.get_extra_info("pipe")
            client = win32pipe.GetNamedPipeClientProcessId(pipe.fileno())
            msg = json.loads(await reader.read())
            writer.write((json.dumps([client, reader.auth_token, msg]) + "\n").encode())
            await writer.drain()
        try:
            for index in range(50):
                name = rf"\\.\pipe\LOCAL\unimatrix-iocp-{group}-{index}"
                servers.append(await transport.start_server(receive, name, 4096))
            assert set(threading.enumerate()) == threads
            with pytest.raises((OSError, pywintypes.error)):
                await transport.start_server(receive, servers[0].endpoint, 4096)
            async def send(index, server):
                data = (json.dumps({"type": "auth", "token": str(index)}) + "\n"
                        + json.dumps({"route": index}) + "\n").encode()
                answer = await transport._pipe_exchange(server.endpoint, data, 2, 2)
                assert json.loads(answer) == [os.getpid(), str(index), {"route": index}]
            await asyncio.gather(*(send(i, s) for i, s in enumerate(servers)))
            assert set(threading.enumerate()) == threads
        finally:
            for server in servers:
                server.close()
        replacement = await transport.start_server(receive, servers[0].endpoint, 4096)
        replacement.close()
    asyncio.run(go())


def test_router_list_uses_native_transport_on_this_os(tmp_path):
    router = load("unimatrix-peer-router")
    short = tempfile.mkdtemp(prefix="ur-", dir=None if os.name == "nt" else "/tmp")

    async def go():
        instance = router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                                 endpoint_dir=short, adapters={"codex": None})
        await instance.start()
        try:
            result = await asyncio.to_thread(router.request_line, instance.ctl, {"op": "list"}, 2)
            assert result["ok"] is True and result["peers"] == [] and result["reachable"] == []
            assert router._transport().is_pipe(instance.ctl) == (sys.platform == "win32")
        finally:
            await instance.stop()

    try:
        asyncio.run(go())
    finally:
        shutil.rmtree(short)


def test_second_router_cannot_replace_a_live_listener(tmp_path):
    router = load("unimatrix-peer-router")
    short = tempfile.mkdtemp(prefix="ul-", dir=None if os.name == "nt" else "/tmp")

    async def go():
        kwargs = dict(sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                      endpoint_dir=short, adapters={"codex": None})
        first, second = router.Router([], **kwargs), router.Router([], **kwargs)
        await first.start()
        try:
            with pytest.raises(RuntimeError, match="already owns"):
                await second.start()
            assert (await asyncio.to_thread(router.request_line, first.ctl, {"op": "list"}, 2))["ok"]
        finally:
            await first.stop()
        await second.start()
        try:
            assert (await asyncio.to_thread(router.request_line, second.ctl, {"op": "list"}, 2))["ok"]
        finally:
            await second.stop()

    try:
        asyncio.run(go())
    finally:
        shutil.rmtree(short)


@pytest.mark.parametrize("error,expected", [(None, True), (2, False), (121, True), (231, True), (5, False)])
def test_pipe_probe_does_not_open_or_write(monkeypatch, error, expected):
    from types import SimpleNamespace
    transport = load("unimatrix-local-transport")
    calls = []

    def wait(endpoint, timeout):
        calls.append((endpoint, timeout))
        if error is not None:
            exc = OSError("pipe status")
            exc.winerror = error
            raise exc

    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(WaitNamedPipe=wait))
    endpoint = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "a" * 32
    assert transport.endpoint_exists(endpoint) is expected
    assert calls == [(endpoint, 1)]


def test_windows_lock_uses_nonblocking_range_at_zero(monkeypatch, tmp_path):
    from types import SimpleNamespace
    transport = load("unimatrix-local-transport")
    calls = []
    fake = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=lambda fd, mode, count: calls.append((mode, count)))
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    with (tmp_path / "lock").open("a+b") as file:
        assert transport.lock_file(file, windows=True)
        transport.unlock_file(file, windows=True)
    assert calls == [(2, 1), (0, 1)]


def test_native_writer_lock_is_live_only_while_held(tmp_path):
    router = load("unimatrix-peer-router")
    path = tmp_path / "writer.lock"
    with path.open("a+b") as held:
        held.write(b"0")
        held.flush()
        assert router.lock_held(path) is False
        assert router._transport().lock_file(held)
        try:
            assert router.lock_held(path) is True
        finally:
            router._transport().unlock_file(held)
        assert router.lock_held(path) is False


@pytest.mark.parametrize("held_for, starts", [(0.3, True), (None, False)])
def test_a_router_waits_out_a_probe_that_holds_its_lease_for_a_moment(tmp_path, monkeypatch, held_for, starts) -> None:
    """`router_lock_held` takes the lease to look at it; a router that starts just then must not give up."""
    router = load("unimatrix-peer-router")
    monkeypatch.setattr(router, "LEASE_WAIT_SECONDS", 5 if starts else 0.2)
    state = tmp_path / "state"
    state.mkdir()
    r = router.Router([], str(tmp_path / "sessions"), str(state), str(tmp_path / "endpoints"))

    class Leased(Exception):
        """The router got past its lease."""

    def leased() -> None:
        raise Leased

    monkeypatch.setattr(router, "code_digest", leased)

    async def run() -> None:
        with (state / "router.lock").open("a+b") as probe:
            assert router._transport().lock_file(probe)
            if held_for is not None:
                asyncio.get_running_loop().call_later(held_for, router._transport().unlock_file, probe)
            with pytest.raises(Leased if starts else RuntimeError):
                await r.start()

    asyncio.run(run())


def test_windows_main_dispatches_router_instead_of_declining(monkeypatch):
    router = load("unimatrix-peer-router")
    monkeypatch.setattr(router.sys, "platform", "win32")
    monkeypatch.setattr(router, "cmd_serve", lambda argv: (argv == ["--peers", "p.json"]) and 0)
    assert router.main(["--peers", "p.json"]) == 0


def test_refused_named_pipe_delivery_is_not_reported_as_sent(monkeypatch):
    router = load("unimatrix-peer-router")
    monkeypatch.setattr(router._transport(), "pipe_exchange", lambda *args: b'{"ok":false,"error":"ENOINBOX"}\n')
    with pytest.raises(RuntimeError, match="ENOINBOX"):
        router.deliver("\\\\.\\pipe\\LOCAL\\cc-msg-" + "a" * 32, b'{}\n')


@pytest.mark.skipif(os.name == "nt", reason="Unix socket/file preservation")
def test_socket_helper_preserves_regular_file_and_live_listener(tmp_path):
    transport = load("unimatrix-local-transport")
    short = tempfile.mkdtemp(prefix="up-", dir="/tmp")

    async def go():
        endpoint = str(Path(short) / "endpoint.sock")
        Path(endpoint).write_text("must survive")
        with pytest.raises(FileExistsError, match="not a socket"):
            await transport.start_server(None, endpoint, 65536)
        assert Path(endpoint).read_text() == "must survive"
        Path(endpoint).unlink()

        async def reply(reader, writer):
            if await reader.readline():
                writer.write(b'{"ok":true}\n')
                await writer.drain()
            writer.close()

        server = await transport.start_server(reply, endpoint, 65536)
        try:
            with pytest.raises(FileExistsError, match="already has a listener"):
                await transport.start_server(reply, endpoint, 65536)
            router = load("unimatrix-peer-router")
            assert await asyncio.to_thread(router.request_line, endpoint, {"op": "list"}, 1) == {"ok": True}
        finally:
            server.close()

    try:
        asyncio.run(go())
    finally:
        shutil.rmtree(short)


@pytest.mark.skipif(os.name == "nt", reason="Unix relative socket and stale socket reuse")
def test_relative_socket_and_stale_socket_are_supported(tmp_path, monkeypatch):
    import socket
    transport = load("unimatrix-local-transport")
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind("relative.sock")

    async def go():
        server = await transport.start_server(lambda reader, writer: writer.close(), "relative.sock", 65536)
        assert Path("relative.sock").exists()
        server.close()

    asyncio.run(go())


def test_windows_reply_command_is_executable_in_powershell(monkeypatch):
    from pathlib import PureWindowsPath
    router = load("unimatrix-peer-router")
    monkeypatch.setattr(router.sys, "platform", "win32")
    monkeypatch.setattr(router.sys, "executable", r"C:\Program Files\Python\python.exe")
    monkeypatch.setattr(router, "here", lambda: PureWindowsPath(r"C:\agent tools"))
    text = router.wrap_inbound("peer's-name", "question")
    assert "Reply to them with: & 'C:\\Program Files\\Python\\python.exe' 'C:\\agent tools\\unimatrix-send.py'" in text
    assert "--to 'peer''s-name' '<your reply>'" in text


def test_windows_codex_uses_persistent_queue_without_unix_socket(monkeypatch):
    codex = load("unimatrix-peer-codex")
    calls = []

    async def queue(thread, text, timeout, **callbacks):
        calls.append((thread, text, timeout))
        return "answer"

    monkeypatch.setattr(codex.sys, "platform", "win32")
    monkeypatch.setattr(codex, "queue_turn", queue)
    monkeypatch.setattr(codex.WsClient, "connect", lambda *args: pytest.fail("used Unix transport"))
    assert asyncio.run(codex.codex_turn("ignored.sock", "t1", "question", timeout=2)) == "answer"
    assert calls == [("t1", "question", 2)]


def test_rollout_tail_does_not_reread_history_and_keeps_a_torn_row(tmp_path):
    codex = load("unimatrix-peer-codex")
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(b'{"old":1}\n')
    offset = path.stat().st_size
    with path.open("ab") as file:
        file.write(b'{"new":2}\n{"partial":')
    rows, offset = codex.appended_rows(path, offset)
    assert rows == [{"new": 2}]
    with path.open("ab") as file:
        file.write(b'3}\n')
    assert codex.appended_rows(path, offset)[0] == [{"partial": 3}]


def test_face_health_repairs_only_exited_children(tmp_path, monkeypatch):
    from types import SimpleNamespace
    mod = load("unimatrix-peer-router")
    router = mod.Router([], sessions_dir=str(tmp_path), state_dir=str(tmp_path))
    router.faces = {"live": SimpleNamespace(poll=lambda: None), "dead": SimpleNamespace(poll=lambda: 1)}
    router.peers = {name: {} for name in router.faces}
    repaired = []
    async def restart(name):
        repaired.append(name)
    monkeypatch.setattr(router, "restart_face", restart)
    asyncio.run(router._repair_faces())
    assert repaired == ["dead"]


@pytest.mark.parametrize("case", ["orphan", "owner-live", "recycled-face", "unstamped", "foreign-endpoint", "foreign-domain"])
def test_orphan_reconciliation_requires_local_ownership_and_birth(tmp_path, monkeypatch, case):
    mod = load("unimatrix-peer-router")
    router = mod.Router([], sessions_dir=str(tmp_path), state_dir=str(tmp_path), endpoint_dir=str(tmp_path))
    roster = mod._roster()
    entry = {"pid": 1234, "name": "test", "sessionId": "peer-test-1234", "pidDomain": "test-domain",
             "procStart": "face-birth", "unimatrixRouterPid": 1235, "unimatrixRouterStart": "owner-birth",
             "messagingSocketPath": router.endpoint_of("test")}
    if case == "unstamped":
        entry.pop("unimatrixRouterStart")
    if case == "foreign-endpoint":
        entry["messagingSocketPath"] = "other"
    if case == "foreign-domain":
        entry["pidDomain"] = "other"
    (tmp_path / "1234.json").write_text(json.dumps(entry))
    killed = []
    monkeypatch.setattr(roster, "pid_domain", lambda: "test-domain")
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid == 1234 or case == "owner-live")
    monkeypatch.setattr(roster, "proc_start", lambda pid: "owner-birth" if pid == 1235 else
                        "recycled" if case == "recycled-face" else "face-birth")
    monkeypatch.setattr(roster, "tree_kill", killed.append)
    router._reconcile_orphan_faces()
    assert killed == ([1234] if case == "orphan" else [])
    assert (tmp_path / "1234.json").exists() == (case != "orphan")


def test_dead_hub_reaps_each_endpoint_and_key_sharing_its_pid(tmp_path, monkeypatch):
    import hashlib
    import socket
    mod = load("unimatrix-peer-router")
    router = mod.Router([], sessions_dir=str(tmp_path), state_dir=str(tmp_path), endpoint_dir=str(tmp_path))
    roster = mod._roster()
    monkeypatch.setattr(roster, "pid_alive", lambda pid: False)
    if os.name != "nt":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(router, "endpoint_of", lambda name: name + ".sock")
    files = []
    for name in ("first", "second"):
        pid = 1234
        endpoint = router.endpoint_of(name)
        tag = hashlib.sha256(name.encode()).hexdigest()[:16]
        entry = tmp_path / f"{pid}.{tag}.json"
        key = tmp_path / roster.key_name(pid, endpoint)
        entry.write_text(json.dumps({"name": name, "pid": pid, "sessionId": f"peer-{name}-{pid}",
                                    "procStart": "dead", "pidDomain": roster.pid_domain(),
                                    "unimatrixRouterPid": pid, "unimatrixRouterStart": "dead",
                                    "messagingSocketPath": endpoint}))
        key.touch()
        files.extend([entry, key])
        if os.name != "nt":
            if name == "first":
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(endpoint)
                files.append(Path(endpoint))
            else:
                Path(endpoint).write_text("replacement")
    router._reconcile_orphan_faces()
    assert all(not path.exists() for path in files)
    if os.name != "nt":
        assert Path(router.endpoint_of("second")).read_text() == "replacement"


def test_face_health_retries_missing_face_after_failed_restart(tmp_path, monkeypatch):
    mod = load("unimatrix-peer-router")
    router = mod.Router([], sessions_dir=str(tmp_path), state_dir=str(tmp_path))
    router.peers = {"missing": {}}
    spawned = []
    async def spawn(name):
        spawned.append(name)
    monkeypatch.setattr(router, "_spawn_face", spawn)
    asyncio.run(router._repair_faces())
    assert spawned == ["missing"]


@pytest.mark.skipif(os.name == "nt", reason="Windows endpoints are named pipes, not files")
def test_failed_face_bind_stop_preserves_unowned_endpoint(tmp_path):
    mod = load("unimatrix-peer-router")
    router = mod.Router([], sessions_dir=str(tmp_path), state_dir=str(tmp_path), endpoint_dir=str(tmp_path))
    endpoint = Path(router.endpoint_of("existing"))
    endpoint.write_text("unowned")
    router.peers["existing"] = {"name": "existing", "vendor": "agy", "target": "configured"}
    router.lease = object()
    router.owner_start = "generation"
    async def go():
        with pytest.raises(FileExistsError, match="not a socket"):
            await router._spawn_face("existing")
        assert "existing" not in router.faces
        router.lease = None
        await router.stop()
    asyncio.run(go())
    assert endpoint.read_text() == "unowned"
