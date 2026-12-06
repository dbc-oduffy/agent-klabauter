"""A Codex face whose recorded CLI holder is dead lives on a codex CLI/TUI writer-lock holder, never an app-server's."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
THREAD = "01a1fab0-66ce-7073-b564-27f8c32fc2a7"
NAME = "coordinator-content-repo-codex-machine-b-lo-25"
ROOT_ROW = {"cwd": "/w", "source": "cli", "thread_source": "user", "agent_path": None}


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def _hold(path: Path):
    """Take the nonblocking process lock a Codex process holds on its thread lock file; returns the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0")
    file = open(path, "r+b")
    if sys.platform == "win32":
        import msvcrt
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return file


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    roster = _load("unimatrix-roster.py", "unimatrix_roster_app_server_lock")
    router = _load("unimatrix-peer-router.py", "unimatrix_router_app_server_lock")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    home = tmp_path / "home"
    (home / "unimatrix").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    peer = {"name": NAME, "vendor": "codex", "target": THREAD, "codexPid": _dead_pid(), "codexProcStart": "gone"}
    (home / "unimatrix" / "peers.json").write_text(json.dumps([peer]), encoding="utf-8")
    lock = _hold(codex_home / "thread-writer-locks" / f"{THREAD}.lock")

    def classify(is_cli: bool) -> None:
        for mod in (roster._liveness(), router._liveness()):
            monkeypatch.setattr(mod, "lock_holder_pids", lambda path: [os.getpid()])
            monkeypatch.setattr(mod, "codex_cli_process", lambda pid: is_cli)

    face = {"pid": os.getpid(), "procStart": roster.proc_start(os.getpid()), "name": NAME, "vendor": "codex",
            "sessionId": f"peer-{NAME}-9", "target": THREAD, "cwd": "work",
            "startedAt": int((time.time() - 5000) * 1000)}
    (sessions / f"{NAME}.json").write_text(json.dumps(face), encoding="utf-8")
    yield {"roster": roster, "router": router, "peer": peer, "face": face, "tmp": tmp_path, "classify": classify}
    lock.close()


def _drive_router(box, monkeypatch):
    router = box["router"]
    tmp = box["tmp"]
    monkeypatch.setattr(router, "codex_thread_metadata", lambda home, targets=None: {THREAD: ROOT_ROW})
    monkeypatch.setattr(router, "codex_rollout_addressable", lambda *a: True)
    r = router.Router([dict(box["peer"])], sessions_dir=tmp / "sessions", state_dir=tmp / "state",
                      endpoint_dir=tmp / "eps", adapters={})
    stopped = []

    async def stop_face(name):
        stopped.append(name)
        r.faces.pop(name, None)

    monkeypatch.setattr(r, "_stop_face", stop_face)
    r.faces[NAME] = object()
    asyncio.run(r._drop_dead_holders())
    return r, stopped


def _listed(box) -> bool:
    roster = box["roster"]
    face = json.loads((box["tmp"] / "sessions" / f"{NAME}.json").read_text(encoding="utf-8"))
    return bool(roster.listed_row(face, [face]))


def test_an_app_server_holding_the_lock_of_a_dead_holder_face_stops_it_and_unlists_it(box, monkeypatch) -> None:
    box["classify"](False)
    r, stopped = _drive_router(box, monkeypatch)
    assert stopped == [NAME] and NAME in r.dead_holders and NAME not in r.faces
    assert not _listed(box)
    assert box["roster"]._liveness().codex_face_holder(box["face"]) == "dead"


def test_a_codex_cli_holding_the_lock_of_a_dead_holder_face_keeps_it_and_lists_it(box, monkeypatch) -> None:
    box["classify"](True)
    r, stopped = _drive_router(box, monkeypatch)
    assert stopped == [] and NAME not in r.dead_holders and NAME in r.faces
    assert _listed(box)
    assert box["roster"]._liveness().codex_face_holder(box["face"]) == "live"


def test_a_remote_tui_face_whose_thread_lock_its_app_server_holds_is_not_pruned_while_the_tui_lives(box) -> None:
    box["classify"](False)
    peer = {**box["peer"], "codexPid": os.getpid(), "codexProcStart": box["roster"].proc_start(os.getpid())}
    router = box["router"]
    reg = router.Registration(NAME, str(box["tmp"] / "f.sock"), str(box["tmp"] / "sessions"), vendor="codex",
                              peer=peer, owner_start="s")
    reg.data.update(unimatrixRouterPid=reg.pid)
    gone = router._core_module("registry_liveness").peer_gone
    assert gone(reg.data, live_router_pids={reg.pid}) is False


def test_an_unheld_lock_never_keeps_a_dead_holder_face_live_even_for_a_cli_classification(box, monkeypatch) -> None:
    box["classify"](True)
    for mod in (box["roster"]._liveness(), box["router"]._liveness()):
        monkeypatch.setattr(mod, "agy_presence_held", lambda target, presence_dir=None: False)
    r, stopped = _drive_router(box, monkeypatch)
    assert stopped == [NAME] and not _listed(box)


def _proc():
    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    import importlib
    return importlib.import_module("_unimatrix.proc")


_LIVE_ROW = {"vendor": "codex", "target": THREAD, "codexPid": 4242, "codexProcStart": "s"}


def _holder_live(argv, lock_held, lock_cli):
    return _proc().codex_holder_live(
        _LIVE_ROW, pid_alive_fn=lambda pid: True, proc_start_fn=lambda pid: "s",
        presence_held_fn=lambda target, presence_dir=None: lock_held,
        lock_pids_fn=lambda path: [4242], cli_fn=lambda pid: lock_cli, argv_fn=lambda pid: argv)


def test_a_live_recorded_app_server_holder_does_not_keep_the_face_live() -> None:
    assert _holder_live(["codex", "app-server", "--listen", "unix://"], True, False) is False


def test_a_live_recorded_cli_holder_keeps_the_face_live() -> None:
    assert _holder_live(["codex", "resume"], True, False) is True


def test_a_live_recorded_holder_with_unreadable_argv_keeps_the_face_live() -> None:
    assert _holder_live(None, False, False) is True


def test_a_live_recorded_app_server_holder_defers_to_a_cli_lock_holder() -> None:
    assert _holder_live(["codex", "app-server"], True, True) is True


_PIDLESS_ROW = {"name": NAME, "vendor": "codex", "target": THREAD}


def _pidless_live(lock_held, lock_cli, row=_PIDLESS_ROW):
    return _proc().codex_holder_live(
        row, presence_held_fn=lambda target, presence_dir=None: lock_held,
        lock_pids_fn=lambda path: [4242], cli_fn=lambda pid: lock_cli)


def test_a_pidless_row_with_no_cli_lock_holder_is_not_live() -> None:
    assert _pidless_live(False, False) is False
    assert _pidless_live(True, False) is False


def test_a_pidless_row_whose_lock_a_codex_cli_holds_is_live() -> None:
    assert _pidless_live(True, True) is True


def test_a_pidless_row_with_no_target_or_vendor_stays_unknown() -> None:
    assert _pidless_live(True, True, {"name": NAME, "vendor": "codex"}) is None
    assert _pidless_live(True, True, {"name": NAME, "target": THREAD}) is None


def _pidless_face(started=None):
    face = {"sessionId": f"peer-{NAME}-9", "name": NAME, "vendor": "codex", "target": THREAD}
    if started is not None:
        face["startedAt"] = started
    return face


def test_a_pidless_legacy_face_without_a_cli_lock_holder_is_unbacked_past_grace_or_without_started_at(
        box) -> None:
    (box["tmp"] / "home" / "unimatrix" / "peers.json").write_text(json.dumps([_PIDLESS_ROW]), encoding="utf-8")
    box["classify"](False)
    lv = box["roster"]._liveness()
    old = int((time.time() - 2 * lv.CODEX_FACE_GRACE_SECONDS) * 1000)
    for face in (_pidless_face(), _pidless_face(old)):
        assert lv.codex_face_holder(face) == "lockless"
        assert lv.codex_face_unbacked(face) is True
    assert lv.codex_face_unbacked(_pidless_face(int(time.time() * 1000))) is False


def test_a_pidless_legacy_face_whose_lock_a_codex_cli_holds_stays_live_and_backed(box) -> None:
    (box["tmp"] / "home" / "unimatrix" / "peers.json").write_text(json.dumps([_PIDLESS_ROW]), encoding="utf-8")
    box["classify"](True)
    lv = box["roster"]._liveness()
    face = _pidless_face()
    assert lv.codex_face_holder(face) == "live"
    assert lv.codex_face_unbacked(face) is False


def _log_writer(box, thread, pid) -> None:
    import sqlite3
    from contextlib import closing
    codex_home = box["tmp"] / "codex"
    codex_home.mkdir(exist_ok=True)
    with closing(sqlite3.connect(codex_home / "logs_1.sqlite")) as conn:
        conn.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, "
                     "ts_nanos INTEGER NOT NULL, thread_id TEXT, process_uuid TEXT)")
        conn.execute("INSERT INTO logs (ts, ts_nanos, thread_id, process_uuid) VALUES (?,?,?,?)",
                     (int(time.time()), 0, thread, f"pid:{pid}:x"))
        conn.commit()


def _logged_cli(box, monkeypatch, is_cli=True):
    lv = box["roster"]._liveness()
    monkeypatch.setattr(lv, "lock_holder_pids", lambda path: [])
    monkeypatch.setattr(lv, "codex_cli_process", lambda pid: is_cli)
    monkeypatch.setattr(lv, "_process_argv", lambda pid: ["codex"])
    _log_writer(box, THREAD, os.getpid())
    return lv


def test_a_dead_recorded_holder_recovers_to_live_when_the_logs_name_a_live_codex_cli(box, monkeypatch) -> None:
    lv = _logged_cli(box, monkeypatch)
    assert lv.codex_face_holder(box["face"]) == "live"


def test_a_dead_recorded_holder_stays_dead_when_the_logged_writer_is_not_a_codex_cli(box, monkeypatch) -> None:
    lv = _logged_cli(box, monkeypatch, is_cli=False)
    assert lv.codex_face_holder(box["face"]) == "dead"


def test_a_dead_recorded_holder_stays_dead_when_the_logged_writer_is_dead(box, monkeypatch) -> None:
    lv = _logged_cli(box, monkeypatch)
    monkeypatch.setattr(lv, "pid_alive", lambda pid: False)
    assert lv.codex_face_holder(box["face"]) == "dead"


def test_the_recovery_declines_a_thread_another_row_names_under_the_same_codex_pid(box, monkeypatch) -> None:
    lv = _logged_cli(box, monkeypatch)
    cleared = {"name": "other-codex", "vendor": "codex", "target": "019a0000-0000-7000-8000-00000000cafe",
               "codexPid": os.getpid(), "codexProcStart": "x"}
    (box["tmp"] / "home" / "unimatrix" / "peers.json").write_text(
        json.dumps([box["peer"], cleared]), encoding="utf-8")
    assert lv.codex_face_holder(box["face"]) == "dead"


def test_a_pidless_row_recovers_to_live_when_the_logs_name_a_live_codex_cli(box, monkeypatch) -> None:
    lv = _logged_cli(box, monkeypatch)
    (box["tmp"] / "home" / "unimatrix" / "peers.json").write_text(json.dumps([_PIDLESS_ROW]), encoding="utf-8")
    assert lv.codex_face_holder(_pidless_face()) == "live"


def _no_row_identity(box, monkeypatch, logged_pid=None, is_cli=True):
    lv = box["roster"]._liveness()
    monkeypatch.setattr(lv, "lock_holder_pids", lambda path: [])
    monkeypatch.setattr(lv, "codex_cli_process", lambda pid: is_cli)
    monkeypatch.setattr(lv, "_process_argv", lambda pid: ["codex"])
    if logged_pid is not None:
        _log_writer(box, THREAD, logged_pid)
    (box["tmp"] / "home" / "unimatrix" / "peers.json").write_text("[]", encoding="utf-8")
    return box["roster"].session_identity(_pidless_face(int(time.time() * 1000) - 7_200_000))


def test_session_identity_stamps_codex_holder_live_for_a_live_face_with_no_peers_row(box, monkeypatch) -> None:
    assert _no_row_identity(box, monkeypatch, logged_pid=os.getpid()).get("codexHolder") == "live"


def test_session_identity_stamps_nothing_for_a_dead_face_with_no_peers_row(box, monkeypatch) -> None:
    lv = box["roster"]._liveness()
    monkeypatch.setattr(lv, "pid_alive", lambda pid: False)
    assert "codexHolder" not in _no_row_identity(box, monkeypatch, logged_pid=os.getpid())


def test_session_identity_stamps_nothing_for_an_unlogged_face_with_no_peers_row(box, monkeypatch) -> None:
    assert "codexHolder" not in _no_row_identity(box, monkeypatch)


@pytest.mark.spawns_process
@pytest.mark.skipif(os.name == "nt", reason="isolated daemon control uses a Unix socket")
def test_disconnected_root_is_unavailable_even_when_daemon_retains_it(tmp_path, monkeypatch):
    import shutil
    import tempfile
    from contextlib import asynccontextmanager

    binary = shutil.which("codex")
    if binary is None:
        pytest.skip("requires the installed Codex app-server")
    adapter = _load("unimatrix-peer-codex.py", "codex_daemon_detach_adapter")
    protocol = _load("unimatrix-peer-router.py", "codex_daemon_detach_router")._contract()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))

    @asynccontextmanager
    async def client(endpoint):
        connection = await adapter.WsClient.connect(endpoint)
        try:
            await connection.call("initialize", {
                "clientInfo": {"name": "codex-tui", "version": "1"},
                "capabilities": {"experimentalApi": True},
            })
            await connection.send(json.dumps({"method": "initialized"}))
            yield connection
        finally:
            await connection.close()

    async def exercise(endpoint, server):
        while not endpoint.exists():
            assert server.poll() is None, "isolated daemon exited before binding"
            await asyncio.sleep(0.02)
        async with client(endpoint) as observer:
            directory = tmp_path / "settings" / "host-sessions" / "codex"
            directory.mkdir(parents=True)
            peers = {}
            second_name = "coordinator-content-repo-codex-machine-b-lo-26"
            for name in (NAME, second_name):
                async with client(endpoint) as owner:
                    result = await owner.call("thread/start", {"cwd": str(tmp_path), "threadSource": "user"})
                    target = result["thread"]["id"]
                thread = (await observer.call("thread/read", {"threadId": target, "includeTurns": False}))["thread"]
                assert thread["id"] == target and thread["parentThreadId"] is None
                bound = {"schema_version": 1, "address_version": 1, "name": name, "provider": "codex",
                         "box": protocol.local_box(), "session_id": target}
                (directory / f"{target}.json").write_text(json.dumps({**bound, "role": "em", "cwd": str(tmp_path),
                                                                       "pid": server.pid}), encoding="utf-8")
                peers[name] = {**bound, "vendor": "codex", "target": target, "codexPid": server.pid,
                               "codexProcStart": _proc().proc_start(server.pid)}
            assert peers[NAME]["target"] != peers[second_name]["target"]
            registry = tmp_path / "peers.json"
            registry.write_text(json.dumps(list(peers.values())), encoding="utf-8")
            peers = {row["name"]: row for row in protocol.load_peers(registry)}
            assert set(peers) == {NAME, second_name}
            locks = tmp_path / "thread-writer-locks"
            for row in peers.values():
                target = row["target"]
                assert _proc().agy_presence_held(target, presence_dir=locks)
                assert server.pid in (_proc().lock_holder_pids(locks / f"{target}.lock") or ())
            assert _proc().codex_holders_live(peers) == dict.fromkeys(peers, False)
            for row in peers.values():
                assert _proc().codex_holder_live(row) is False

    # external-constraint: macOS Unix socket paths are limited to 103 bytes.
    with tempfile.TemporaryDirectory(dir="/tmp") as short_dir:
        endpoint = Path(short_dir) / "daemon.sock"
        with subprocess.Popen([binary, "app-server", "--listen", f"unix://{endpoint}"], cwd=tmp_path,
                              env={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
            try:
                asyncio.run(asyncio.wait_for(exercise(endpoint, server), timeout=10))
            finally:
                server.kill()


@pytest.mark.spawns_process
@pytest.mark.skipif(os.name == "nt", reason="isolated daemon control uses a Unix socket")
def test_a_thread_without_a_tui_has_no_native_slot_and_the_queue_is_the_native_receipt(tmp_path):
    """The native-route preconditions measured by the C2 investigation, pinned against the live binary.

    send_message_to_thread is a codex_tui MCP tool, not an app-server method; without a TUI
    attached to the sending thread there is no registration to delegate through, and the
    native same-app-server slot for queued text is thread/queue/add with its receipt.
    """
    import shutil
    import tempfile

    binary = shutil.which("codex")
    if binary is None:
        pytest.skip("requires the installed Codex app-server")
    adapter = _load("unimatrix-peer-codex.py", "codex_native_slot_probe_adapter")

    async def exercise(endpoint, server):
        while not endpoint.exists():
            assert server.poll() is None, "isolated daemon exited before binding"
            await asyncio.sleep(0.02)
        ws = await adapter.WsClient.connect(str(endpoint), path="/rpc")
        try:
            await adapter._initialize_native(ws)
            src = (await ws.call("thread/start", {"cwd": str(tmp_path), "threadSource": "user"}, 5))["thread"]["id"]
            recv = (await ws.call("thread/start", {"cwd": str(tmp_path), "threadSource": "user"}, 5))["thread"]["id"]
            status = await ws.call("mcpServerStatus/list", {"threadId": src, "serverName": "codex_tui"}, 5)
            assert status.get("data") == []  # no TUI attached: no codex_tui registration to delegate through
            with pytest.raises(adapter.RpcError) as refusal:
                await ws.call("mcpServer/tool/call", {"threadId": src, "server": "codex_tui",
                                                      "tool": "send_message_to_thread",
                                                      "arguments": {"threadId": recv, "prompt": "probe"}}, 5)
            assert refusal.value.code == -32603  # unknown MCP server 'codex_tui'
            with pytest.raises(adapter.RpcError) as not_a_method:
                await ws.call("send_message_to_thread", {"threadId": recv, "prompt": "probe"}, 5)
            assert not_a_method.value.code == -32600 and "send_message_to_thread" in str(not_a_method.value)
            receipt = await ws.call("thread/queue/add", {
                "threadId": recv, "input": [{"type": "text", "text": "probe", "text_elements": []}],
                "clientUserMessageId": "probe-1", "responsesapiClientMetadata": None}, 5)
            assert receipt["queuedSubmission"]["clientUserMessageId"] == "probe-1"  # the native queued-text slot
        finally:
            await ws.close()

    # external-constraint: macOS Unix socket paths are limited to 103 bytes.
    with tempfile.TemporaryDirectory(dir="/tmp") as short_dir:
        endpoint = Path(short_dir) / "daemon.sock"
        with subprocess.Popen([binary, "app-server", "--listen", f"unix://{endpoint}"], cwd=str(tmp_path),
                              env={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
            try:
                asyncio.run(asyncio.wait_for(exercise(endpoint, server), timeout=20))
            finally:
                server.kill()
