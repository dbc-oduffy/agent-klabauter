"""Session-server companion: socket records, start/cleanup and root-thread registration against a fake app-server."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

from coordinator_core.codex_status import session_server

ROOT_ID = str(uuid.uuid4())
SESSION_ID = str(uuid.uuid4())
CHILD_ID = str(uuid.uuid4())

FAKE_SERVER = '''#!{python}
import asyncio, base64, hashlib, json, os, struct, sys

sock = sys.argv[-1].removeprefix("unix://")
fake_dir = os.environ["FAKE_DIR"]
with open(os.path.join(fake_dir, "env.json"), "w") as fh:
    json.dump({{k: v for k, v in os.environ.items() if k.startswith("COORDINATOR_")}}, fh)
with open(os.path.join(fake_dir, "argv.json"), "w") as fh:
    json.dump(sys.argv[1:], fh)
with open(os.path.join(fake_dir, "pids.json"), "w") as fh:
    json.dump({{"server": os.getpid(), "companion": os.getppid()}}, fh)


def threads():
    with open(os.path.join(fake_dir, "threads.json")) as fh:
        return json.load(fh)


def frame(text):
    data = text.encode()
    head = bytes([0x81, len(data)]) if len(data) < 126 else bytes([0x81, 126]) + struct.pack("!H", len(data))
    return head + data


async def handle(reader, writer):
    try:
        await reader.readuntil(b"\\r\\n\\r\\n")
        writer.write(b"HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\n\\r\\n")
        await writer.drain()
        while True:
            b0, b1 = await reader.readexactly(2)
            n = b1 & 0x7F
            if n == 126:
                (n,) = struct.unpack("!H", await reader.readexactly(2))
            mask = await reader.readexactly(4)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(await reader.readexactly(n)))
            if b0 & 0x0F == 8:
                break
            msg = json.loads(data)
            if "id" not in msg:
                continue
            method, params = msg["method"], msg.get("params") or {{}}
            if method == "thread/loaded/list":
                result = {{"data": list(threads())}}
            elif method == "thread/read":
                result = {{"thread": threads()[params["threadId"]]}}
            else:
                result = {{}}
            writer.write(frame(json.dumps({{"id": msg["id"], "result": result}})))
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        writer.close()


async def main():
    server = await asyncio.start_unix_server(handle, path=sock)
    async with server:
        await server.serve_forever()


asyncio.run(main())
'''


def _alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_until(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


needs_unix_socket = pytest.mark.skipif(os.name == "nt", reason="session_server.start needs a unix socket")


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = tmp_path / "settings"
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    (fake_dir / "threads.json").write_text("{}", encoding="utf-8")
    codex = tmp_path / "codex"
    codex.write_text(FAKE_SERVER.format(python=sys.executable), encoding="utf-8")
    codex.chmod(0o755)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("FAKE_DIR", str(fake_dir))
    made: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp
    if os.name == "nt":
        short_base = tmp_path / "s"
        short_base.mkdir()
    elif not os.path.isdir("/tmp"):
        pytest.skip("no short temp root for a unix socket path")
    else:
        short_base = Path(real_mkdtemp(prefix="cs", dir="/tmp"))
    monkeypatch.setattr(session_server.tempfile, "gettempdir", lambda: str(short_base))
    made.append(short_base)

    def recording_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        made.append(Path(path))
        return path

    monkeypatch.setattr(session_server.tempfile, "mkdtemp", recording_mkdtemp)
    hosts: list[subprocess.Popen] = []

    def host() -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        hosts.append(proc)
        return proc

    yield type("Box", (), {"codex": str(codex), "fake_dir": fake_dir, "made": made, "host": staticmethod(host),
                           "settings": settings, "short_base": short_base})
    for proc in hosts:
        proc.kill()
        proc.wait()
    for directory in made:
        shutil.rmtree(directory, ignore_errors=True)


def _threads(box, *, child: bool = True, path: str = "/nonexistent/rollout.jsonl") -> None:
    data = {ROOT_ID: {"id": ROOT_ID, "sessionId": SESSION_ID, "parentThreadId": None,
                      "cwd": "/work/repo", "path": path}}
    if child:
        data[CHILD_ID] = {"id": CHILD_ID, "sessionId": CHILD_ID, "parentThreadId": ROOT_ID, "cwd": "/work/repo"}
    (box.fake_dir / "threads.json").write_text(json.dumps(data), encoding="utf-8")


def test_a_deleted_session_folder_still_reaches_codexs_own_listener(box, monkeypatch) -> None:
    host = box.host()
    start = session_server._proc().proc_start(host.pid)
    gone = str(box.short_base / "gone" / "s")
    listener = str(box.short_base / "listener")
    asked = []
    monkeypatch.setattr(session_server, "_daemon_listener", lambda sock: asked.append(sock) or listener)
    session_server.write_record(SESSION_ID, gone, host.pid, start)
    assert session_server.read_record(SESSION_ID) == {
        "sock": listener, "host_pid": host.pid, "host_start": start, "relocated": True}
    assert asked == [gone]


def test_the_daemon_listener_is_named_by_the_requested_path_and_must_be_an_owned_socket(monkeypatch) -> None:
    import socket as socketlib

    requested = f"/nonexistent/{uuid.uuid4().hex}/s"
    folder = Path(f"/tmp/codex-daemon-{os.getuid()}")
    made_folder = not folder.exists()
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / hashlib.sha256(requested.encode()).hexdigest()
    assert session_server._daemon_listener(requested) is None
    try:
        path.write_text("", encoding="utf-8")
        assert session_server._daemon_listener(requested) is None
        path.unlink()
        with socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM) as server:
            server.bind(str(path))
            assert session_server._daemon_listener(requested) == str(path)
    finally:
        path.unlink(missing_ok=True)
        if made_folder:
            folder.rmdir()


def test_record_roundtrip_and_refusals(box) -> None:
    host = box.host()
    start = session_server._proc().proc_start(host.pid)
    sock = box.fake_dir / "sock"
    sock.write_text("", encoding="utf-8")
    session_server.write_record(SESSION_ID, str(sock), host.pid, start)
    assert session_server.read_record(SESSION_ID) == {"sock": str(sock), "host_pid": host.pid, "host_start": start}
    assert session_server.read_record("not-a-uuid") is None
    assert session_server.read_record(str(uuid.uuid4())) is None
    with pytest.raises(ValueError):
        session_server.write_record("not-a-uuid", str(sock), host.pid, start)

    session_server.write_record(SESSION_ID, str(sock), host.pid, start + "x")
    assert session_server.read_record(SESSION_ID) is None, "a reused pid with another start time is a dead host"

    session_server.write_record(SESSION_ID, str(box.fake_dir / "missing"), host.pid, start)
    assert session_server.read_record(SESSION_ID) is None, "a missing socket is no record"

    session_server.write_record(SESSION_ID, str(sock), host.pid, start)
    record_file = session_server._record_path(SESSION_ID)
    record_file.write_text("{not json", encoding="utf-8")
    assert session_server.read_record(SESSION_ID) is None

    session_server.write_record(SESSION_ID, str(sock), host.pid, start)
    host.kill()
    host.wait()
    assert session_server.read_record(SESSION_ID) is None, "a dead host is no record"


def test_drop_records_removes_only_the_named_socket(box) -> None:
    host = box.host()
    start = session_server._proc().proc_start(host.pid)
    mine, other = box.fake_dir / "mine", box.fake_dir / "other"
    mine.write_text("", encoding="utf-8")
    other.write_text("", encoding="utf-8")
    session_server.write_record(SESSION_ID, str(mine), host.pid, start)
    session_server.write_record(ROOT_ID, str(other), host.pid, start)
    session_server.drop_records(str(mine))
    assert session_server.read_record(SESSION_ID) is None
    assert session_server.read_record(ROOT_ID) is not None


@needs_unix_socket
def test_start_refuses_an_overlong_socket_path_and_leaves_nothing(box, monkeypatch: pytest.MonkeyPatch) -> None:
    long_base = Path(tempfile.mkdtemp(prefix="x" * 80))
    monkeypatch.setattr(session_server.tempfile, "gettempdir", lambda: str(long_base))
    try:
        with pytest.raises(RuntimeError, match="exceeds"):
            session_server.start(box.codex, box.host().pid, dict(os.environ), 5)
        assert [p for p in box.made if p.parent == long_base] and not any(p.exists() for p in box.made if p.parent == long_base)
    finally:
        long_base.rmdir()


@needs_unix_socket
def test_start_failure_stops_the_companion_and_removes_the_directory(box) -> None:
    with pytest.raises(RuntimeError):
        session_server.start("/usr/bin/false", box.host().pid, dict(os.environ), 5)
    made = [p for p in box.made if p.parent == box.short_base]
    assert made and not any(p.exists() for p in made)


@needs_unix_socket
def test_start_returns_a_live_socket_whose_server_inherits_the_launch_env_and_dies_with_the_host(box) -> None:
    host = box.host()
    env = {**os.environ, "COORDINATOR_CODEX_EXPECTED_MODEL": "gpt-test"}
    sock = session_server.start(box.codex, host.pid, env, 15)
    directory = Path(sock).parent
    assert oct(directory.stat().st_mode & 0o777) == "0o700"
    assert session_server._socket_accepts(sock)
    seen = json.loads((box.fake_dir / "env.json").read_text(encoding="utf-8"))
    assert seen["COORDINATOR_CODEX_EXPECTED_MODEL"] == "gpt-test"
    assert seen[session_server.SOCK_ENV] == sock
    assert seen[session_server.HOST_PID_ENV] == str(host.pid)
    pids = json.loads((box.fake_dir / "pids.json").read_text(encoding="utf-8"))

    host.kill()
    host.wait()
    assert _wait_until(lambda: not directory.exists()), "host death must remove the socket directory"
    assert _wait_until(lambda: not _alive(pids["server"]) and not _alive(pids["companion"]))


@pytest.mark.parametrize("concurrency, expected", [
    (None, "agents.max_concurrent_threads_per_session=8"),
    ("agents.max_concurrent_threads_per_session=3", "agents.max_concurrent_threads_per_session=3"),
])
@needs_unix_socket
def test_the_private_app_server_starts_with_the_concurrency_cap(box, concurrency, expected) -> None:
    sock = session_server.start(box.codex, box.host().pid, dict(os.environ), 15, concurrency=concurrency)
    argv = json.loads((box.fake_dir / "argv.json").read_text(encoding="utf-8"))
    assert argv == ["app-server", "-c", expected, "--listen", f"unix://{sock}"]


@needs_unix_socket
def test_a_launch_without_the_settings_home_variable_hands_the_resolved_one_down(box, monkeypatch) -> None:
    home = os.environ["COORDINATOR_SETTINGS_HOME"]
    monkeypatch.setattr(session_server, "settings_home", lambda: Path(home))
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
    session_server.start(box.codex, box.host().pid, env, 15)
    seen = json.loads((box.fake_dir / "env.json").read_text(encoding="utf-8"))
    assert seen["COORDINATOR_SETTINGS_HOME"] == home


@needs_unix_socket
def test_sigterm_to_the_companion_stops_its_server_and_removes_the_directory(box) -> None:
    sock = session_server.start(box.codex, box.host().pid, dict(os.environ), 15)
    pids = json.loads((box.fake_dir / "pids.json").read_text(encoding="utf-8"))
    os.kill(pids["companion"], signal.SIGTERM)
    assert _wait_until(lambda: not Path(sock).parent.exists())
    assert _wait_until(lambda: not _alive(pids["server"]))


def _run_main(box, host: subprocess.Popen, publisher):
    directory = Path(tempfile.mkdtemp(prefix="cs-", dir=box.short_base))
    sock = str(directory / "s")
    start = session_server._proc().proc_start(host.pid)
    result: dict = {}

    def target() -> None:
        result["code"] = session_server.main(
            ["--codex", box.codex, "--sock", sock, "--host-pid", str(host.pid), "--host-start", start],
            publisher=publisher)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, result, sock, directory


class Publisher:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[dict, dict]] = []
        self.called = threading.Event()
        self.fail = fail

    def bind_thread(self, payload: dict, holder: dict) -> None:
        self.calls.append((payload, holder))
        self.called.set()
        if self.fail:
            raise RuntimeError("bind refused")


@needs_unix_socket
def test_root_thread_is_registered_before_any_turn_with_both_ids_recorded(box) -> None:
    host = box.host()
    publisher = Publisher()
    thread, result, sock, directory = _run_main(box, host, publisher)
    time.sleep(0.8)
    assert not publisher.called.is_set(), "nothing is loaded yet: a resume picker loads late"
    _threads(box)
    assert publisher.called.wait(15)

    payload, holder = publisher.calls[0]
    assert payload == {"hook_event_name": "SessionStart", "source": "startup", "session_id": SESSION_ID,
                       "cwd": "/work/repo", "transcript_path": "/nonexistent/rollout.jsonl"}
    assert holder["codexPid"] == host.pid and holder["codexProcStart"]
    assert not Path(payload["transcript_path"]).exists()
    for sid in (SESSION_ID, ROOT_ID):
        assert session_server.read_record(sid)["sock"] == sock
    assert session_server.read_record(CHILD_ID) is None

    host.kill()
    host.wait()
    thread.join(15)
    assert result["code"] == 0
    assert not directory.exists()
    assert session_server.read_record(SESSION_ID) is None and session_server.read_record(ROOT_ID) is None


@needs_unix_socket
def test_a_registration_failure_is_recorded_and_the_server_keeps_running(box) -> None:
    host = box.host()
    publisher = Publisher(fail=True)
    _threads(box, child=False)
    thread, result, sock, directory = _run_main(box, host, publisher)
    assert publisher.called.wait(15)
    last = box.settings / "state" / "codex-status" / f"{SESSION_ID}.last-refresh.json"
    assert _wait_until(last.exists)
    entry = json.loads(last.read_text(encoding="utf-8"))
    assert entry["updated"] is False and "bind refused" in entry["reason"]
    assert thread.is_alive() and session_server.read_record(SESSION_ID) is not None

    host.kill()
    host.wait()
    thread.join(15)
    assert result["code"] == 0 and not directory.exists()


@needs_unix_socket
def test_host_exit_before_any_thread_loads_registers_nothing_and_cleans_up(box) -> None:
    host = box.host()
    publisher = Publisher()
    thread, result, sock, directory = _run_main(box, host, publisher)
    assert _wait_until(lambda: (box.fake_dir / "pids.json").exists())
    host.kill()
    host.wait()
    thread.join(15)
    assert result["code"] == 0 and not publisher.calls and not directory.exists()
