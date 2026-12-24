"""The far relay hosts mirror names on named pipes when the endpoint family is a pipe, and on sockets otherwise."""
import asyncio
import base64
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("relay_pipe_mirror_host_t", BIN / "unimatrix-relay.py")
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

PROC_START = "133800000000000000"
RAW = {"name": "coordinator-content-repo-da", "messagingSocketPath": "/tmp/cc-socks/far.sock", "sessionId": "s-1"}


class FakePipeServer:
    """Stands in for _unimatrix.transport.PipeServer: records the endpoint and handler, never touches Win32."""

    instances = []

    def __init__(self, endpoint, handler, limit=1 << 22):
        self.endpoint, self.handler, self.closed = endpoint, handler, False
        FakePipeServer.instances.append(self)

    def close(self):
        self.closed = True


class Out:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    def flush(self):
        pass

    def frames(self):
        return [json.loads(x) for x in self.data.splitlines() if x]


@pytest.fixture
def pipe_host(tmp_path, monkeypatch):
    FakePipeServer.instances = []
    sess = tmp_path / "sess"
    sess.mkdir()
    monkeypatch.setattr(relay, "SESS", str(sess))
    monkeypatch.setattr(relay, "SOCKS", str(tmp_path / "socks"))
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: "pipe")
    monkeypatch.setattr(relay, "client_address", lambda: "10.0.0.9")
    monkeypatch.setattr(relay, "proc_start", lambda pid: PROC_START)
    monkeypatch.setattr(relay, "record_delivery", lambda *a, **k: None)
    core = relay._core_module
    monkeypatch.setattr(relay, "_core_module",
                        lambda sub: types.SimpleNamespace(PipeServer=FakePipeServer) if sub == "transport" else core(sub))
    return sess


def entry_files(sess):
    return sorted(p.name for p in sess.iterdir())


def test_capabilities_advertise_inbox_pipe():
    assert "inbox-pipe" in relay.CAPABILITIES


def test_pipe_register_name_writes_a_pipe_entry_the_windows_harness_reads(pipe_host):
    m = relay.register_name("coordinator-content-repo-da", dict(RAW), "KEY", mux=True)
    entry = json.loads(Path(m.entry_path).read_text())
    assert entry["messagingSocketPath"].startswith(relay.PIPE_PREFIX)
    assert "cc-msg-" in entry["messagingSocketPath"]
    assert entry["messagingSocketPath"] == FakePipeServer.instances[0].endpoint
    assert entry["procStart"] == PROC_START and entry["pidDomain"].startswith("win32:")
    assert entry["unimatrixMirror"] is True and "unimatrixSocketIno" not in entry
    assert m.our_ino is None
    key = json.loads(Path(m.key_path).read_text())
    assert key["procStartFt"] == PROC_START
    assert Path(m.key_path).name == Path(m.key_path).name.lower()


def test_pipe_delivery_reaches_emit_with_the_consumed_auth_header_restored(pipe_host):
    got = []
    relay.register_name("coordinator-content-repo-da", dict(RAW), "KEY", mux=True, emit=got.append)
    handler = FakePipeServer.instances[0].handler

    async def deliver():
        reader = asyncio.StreamReader()
        reader.auth_token = "tok"
        reader.feed_data(b'{"type":"msg","text":"hi"}\n')
        reader.feed_eof()
        await handler(reader, None)

    asyncio.run(deliver())
    lines = got[0].splitlines()
    assert json.loads(lines[0]) == {"type": "auth", "token": "tok"}
    assert json.loads(lines[1])["text"] == "hi"


def test_pipe_retire_closes_the_server_and_removes_only_the_registry_files(pipe_host):
    m = relay.register_name("coordinator-content-repo-da", dict(RAW), "KEY", mux=True)
    assert len(entry_files(pipe_host)) == 2
    m.retire()
    assert FakePipeServer.instances[0].closed is True
    assert entry_files(pipe_host) == []


def test_pipe_mux_loop_adds_a_name_from_a_frame_and_retires_it_at_stdin_eof(pipe_host):
    frames = [json.dumps({"op": "add", "name": "coordinator-content-repo-da", "entry": RAW, "key": "KEY"}).encode() + b"\n"]
    seen = {}

    def read(fd, n):
        if frames:
            return frames.pop(0)
        for _ in range(200):  # the loop applies the add on the event-loop thread; EOF must follow it
            if entry_files(pipe_host):
                break
            time.sleep(0.01)
        seen["files"] = entry_files(pipe_host)
        return b""

    out = Out()
    asyncio.run(relay.serve_mux_pipe(0, out, read=read))
    assert len(seen["files"]) == 2
    assert entry_files(pipe_host) == []
    assert FakePipeServer.instances[0].closed is True
    assert out.frames() == []


def test_pipe_mux_loop_reports_a_name_that_cannot_bind_and_keeps_serving(pipe_host, monkeypatch):
    def refuse(endpoint, handler, limit=1 << 22):
        raise OSError(5, "access denied")
    monkeypatch.setattr(FakePipeServer, "__init__", lambda self, e, h, limit=0: refuse(e, h))
    frames = [json.dumps({"op": "add", "name": "coordinator-content-repo-da", "entry": RAW, "key": "KEY"}).encode() + b"\n"]
    out = Out()
    asyncio.run(relay.serve_mux_pipe(0, out, read=lambda fd, n: frames.pop(0) if frames else b""))
    assert out.frames()[0]["name"] == "coordinator-content-repo-da" and "access denied" in out.frames()[0]["error"]


class Due:
    def due(self):
        return True


ADD = json.dumps({"op": "add", "name": "coordinator-content-repo-da", "entry": RAW, "key": "KEY"}).encode() + b"\n"
PING = b'{"op":"ping"}\n'


def scripted(chunks, sess, asked):
    """A stdin `read` that yields `chunks`, waiting for the first add to be applied before the second."""
    def read(fd, n):
        asked.append(len(chunks))
        if len(asked) > 1:
            for _ in range(200):
                if entry_files(sess):
                    break
                time.sleep(0.01)
        return chunks.pop(0) if chunks else b""
    return read


def test_pipe_mux_handover_retires_the_names_and_returns_their_add_frames(pipe_host):
    asked, partial = [], b'{"op":"dr'
    handover = types.SimpleNamespace(due=lambda: len(asked) > 1)
    read = scripted([ADD + partial, PING], pipe_host, asked)
    state = asyncio.run(relay.serve_mux_pipe(0, Out(), read=read, handover=handover))
    assert base64.b64decode(state["pending"]) == partial + PING and state["armed"] is False
    assert state["mirrors"] == [{"name": "coordinator-content-repo-da", "entry": RAW, "key": "KEY"}]
    assert entry_files(pipe_host) == [] and FakePipeServer.instances[0].closed is True
    time.sleep(0.05)
    assert len(asked) == 2

    seen = {}

    def eof(fd, n):
        seen["files"] = entry_files(pipe_host)
        return b""

    assert asyncio.run(relay.serve_mux_pipe(0, Out(), read=eof, state=json.loads(json.dumps(state)))) is None
    assert len(seen["files"]) == 2 and entry_files(pipe_host) == []


def test_pipe_inbox_handover_registers_again_from_the_saved_frame(pipe_host):
    name = "coordinator-content-repo-da"
    state = asyncio.run(relay.serve_inbox_pipe(name, dict(RAW), "KEY", 0, Out(), read=lambda fd, n: PING,
                                               handover=Due()))
    assert entry_files(pipe_host) == [] and state["mirrors"][0]["key"] == "KEY"
    seen = {}

    def eof(fd, n):
        seen["files"] = entry_files(pipe_host)
        return b""

    assert asyncio.run(relay.serve_inbox_pipe(name, None, None, 0, Out(), read=eof, state=state)) is None
    assert len(seen["files"]) == 2 and entry_files(pipe_host) == []


def test_retiring_for_handover_lets_an_accepted_delivery_finish(pipe_host):
    got = []

    async def run():
        m = relay.register_name("coordinator-content-repo-da", dict(RAW), "KEY", mux=True, emit=got.append)

        async def slow():
            await asyncio.sleep(0.2)
            got.append("delivered")

        task = asyncio.ensure_future(slow())
        await relay._retire_for_handover([m])
        assert task.done()

    asyncio.run(run())
    assert got == ["delivered"] and entry_files(pipe_host) == []


def test_a_pipe_endpoint_without_pywin32_still_refuses_with_the_unsupported_rc(monkeypatch, capsys):
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: "pipe")
    monkeypatch.setattr(relay, "pipe_host_ready", lambda: False)
    with pytest.raises(SystemExit) as exc:
        relay.check_inbox_host("inbox-mux")
    assert exc.value.code == relay.UNSUPPORTED_HOST_RC
    assert "pywin32" in capsys.readouterr().err


def test_a_pipe_endpoint_with_pywin32_hosts(monkeypatch):
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: "pipe")
    monkeypatch.setattr(relay, "pipe_host_ready", lambda: True)
    relay.check_inbox_host("inbox-mux")


def test_a_socket_endpoint_hosts_without_probing_pywin32(monkeypatch):
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: "socket")
    monkeypatch.setattr(relay, "pipe_host_ready", lambda: (_ for _ in ()).throw(AssertionError("probed")))
    relay.check_inbox_host("inbox-mux")


def test_pipe_host_ready_is_false_when_pywin32_is_absent(monkeypatch):
    for mod in ("win32api", "win32file", "win32pipe", "win32security"):
        monkeypatch.setitem(sys.modules, mod, None)
    assert relay.pipe_host_ready() is False


def test_release_never_stats_a_pipe_path_without_an_inode(tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    victim.write_text("x")
    with monkeypatch.context() as m:
        m.setattr(relay.os, "stat", lambda p: (_ for _ in ()).throw(AssertionError("stat")))
        relay.release(r"\\.\pipe\LOCAL\cc-msg-x", None, [str(victim)])
    assert not victim.exists()
