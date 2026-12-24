"""A Codex session that sends under a new pid re-binds its peers row and stays addressable by from-name."""
import asyncio
import importlib.util
import inspect
import json
import os
import shutil
import tempfile
import weakref
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
SCRIPT = BIN / "unimatrix-peer-router.py"
spec = importlib.util.spec_from_file_location("rebind_on_send_router", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

NAME = "agent-klabauter-codex-machine-b-lo-126"
THREAD = "019a0000-1260-7000-8000-000000000126"
OTHER_THREAD = "019a0000-9999-7000-8000-000000000999"
CWD = "C:/dev/agent-klabauter"
OLD_PID, NEW_PID = 424226, 535337
OLD_START, NEW_START = "start-old", "start-new"


class Box:
    """A tmp_path router with one Codex EM row whose recorded holder is dead; a pid is live only if in `alive`."""

    def __init__(self, tmp_path, monkeypatch, role="em"):
        for key in ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME", "CODEX_HOME", "GROK_HOME", "AGY_BRAIN_DIR"):
            monkeypatch.setenv(key, str(tmp_path / key))
        self.alive = {}
        self.sessions = tmp_path / "sessions"
        self.sessions.mkdir()
        self.peers_file = tmp_path / "peers.json"
        self.row = {"name": NAME, "vendor": "codex", "target": THREAD, "cwd": CWD, "role": role,
                    "codexPid": OLD_PID, "codexProcStart": OLD_START}
        self.peers_file.write_text(json.dumps([self.row]), encoding="utf-8")
        monkeypatch.setattr(router, "codex_thread_metadata", lambda home, targets=None: {THREAD: {}})
        monkeypatch.setattr(router, "codex_is_sendable_root", lambda row: True)
        self._patch_liveness(monkeypatch)
        self.tmp_path = tmp_path
        # trap: a unix socket path is capped near 104 bytes, which tmp_path alone exceeds on macOS.
        self.endpoints = tempfile.mkdtemp(prefix="ux-", dir=None if os.name == "nt" else "/tmp")
        weakref.finalize(self, shutil.rmtree, self.endpoints, True)

    def _patch_liveness(self, monkeypatch):
        alive = self.alive

        def holder_live(row, *a, **k):
            pid = row.get("codexPid")
            if type(pid) is not int:
                return None
            return pid in alive and alive[pid] == row.get("codexProcStart")

        fakes = {
            "pid_alive": lambda pid: pid in alive or pid == os.getpid(),
            "proc_start": lambda pid: alive.get(pid),
            "entry_live": lambda d: isinstance(d, dict) and d.get("pid") == os.getpid(),
            "codex_holder_live": holder_live,
            "codex_holders_live": lambda peers: {n: holder_live(p) for n, p in peers.items()},
            "codex_face_holder": lambda d, home=None, peers=False: "live" if holder_live(
                {"codexPid": d.get("codexPid"), "codexProcStart": d.get("codexProcStart")}) else "dead",
            "_process_argv": lambda pid: ["codex"],
            "agy_presence_held": lambda conversation, presence_dir=None: False,
            "lock_holder_pids": lambda path: [],
        }
        for module in (router._liveness(), router._roster()._liveness(), router._roster()):
            for attr, fake in fakes.items():
                monkeypatch.setattr(module, attr, fake, raising=False)

    def router(self):
        return router.Router([dict(self.row)], sessions_dir=self.sessions, state_dir=self.tmp_path / "state",
                             endpoint_dir=self.endpoints, peers_file=self.peers_file)

    def persisted(self):
        return [r for r in json.loads(self.peers_file.read_text(encoding="utf-8")) if r["name"] == NAME]


async def _stale_router(box):
    """A started router whose Codex row's recorded holder is dead and which has marked the name dead."""
    r = box.router()
    await r.start()
    await r._drop_dead_holders()
    assert NAME in r.dead_holders
    return r


async def _rebind(r, pid=NEW_PID, proc_start=NEW_START):
    result = r.rebind_codex_sender(NAME, pid, proc_start)
    return await result if inspect.isawaitable(result) else result


def _run(tmp_path, monkeypatch, scenario, role="em"):
    box = Box(tmp_path, monkeypatch, role=role)

    async def go():
        r = await _stale_router(box)
        try:
            return await scenario(box, r)
        finally:
            await r.stop()

    try:
        return asyncio.run(go())
    finally:
        shutil.rmtree(box.endpoints, ignore_errors=True)


def test_the_interface_is_pinned():
    assert router.Router.CODEX_RECENT_SENDER_WINDOW_S == 600
    assert isinstance(router.Router.CODEX_RECENT_SENDER_WINDOW_S, int)
    assert callable(router.Router.rebind_codex_sender)


def test_a_live_new_pid_rebinds_the_row_and_the_name_resolves(tmp_path, monkeypatch):
    async def scenario(box, r):
        assert not r.resolve_send_target(NAME)["ok"]
        box.alive[NEW_PID] = NEW_START
        assert await _rebind(r) is True
        assert r.resolve_send_target(NAME)["ok"] is True
        assert r.peers[NAME]["codexPid"] == NEW_PID and r.peers[NAME]["codexProcStart"] == NEW_START
        assert NAME not in r.dead_holders
        persisted = box.persisted()
        assert len(persisted) == 1 and persisted[0]["codexPid"] == NEW_PID
        assert persisted[0]["codexProcStart"] == NEW_START
        assert [n for n in r.peers if n == NAME] == [NAME] and len(r.peers) == 1

    _run(tmp_path, monkeypatch, scenario)


def test_one_holder_scan_after_the_rebind_does_not_re_mark_the_name_dead(tmp_path, monkeypatch):
    async def scenario(box, r):
        box.alive[NEW_PID] = NEW_START
        assert await _rebind(r) is True
        await r._drop_dead_holders()
        assert NAME not in r.dead_holders
        assert r.peers[NAME]["codexPid"] == NEW_PID
        assert r.resolve_send_target(NAME)["ok"] is True

    _run(tmp_path, monkeypatch, scenario)


def test_a_message_queued_while_stale_is_released_after_the_rebind(tmp_path, monkeypatch):
    async def scenario(box, r):
        flushed = asyncio.Event()
        msg = {"id": "held-1", "sender": "peer", "received": time.time() - 30, "text": "queued while stale",
               "flushed": flushed}
        r.outbox[NAME] = {"inflight": None, "held": [msg], "failed": [], "p": r.peers[NAME], "orphans": []}
        box.alive[NEW_PID] = NEW_START
        assert await _rebind(r) is True
        released = flushed.is_set() or msg not in r.outbox.get(NAME, {}).get("held", [msg])
        assert released, "a message queued for the stale name must not stay held behind the dead holder"

    _run(tmp_path, monkeypatch, scenario)


def test_a_recycled_pid_with_a_mismatched_proc_start_is_never_rebound(tmp_path, monkeypatch):
    async def scenario(box, r):
        box.alive[NEW_PID] = "start-recycled"
        assert await _rebind(r, NEW_PID, NEW_START) is False
        assert r.peers[NAME]["codexPid"] == OLD_PID
        assert NAME in r.dead_holders
        assert box.persisted()[0]["codexPid"] == OLD_PID
        assert not r.resolve_send_target(NAME)["ok"]

    _run(tmp_path, monkeypatch, scenario)


def test_a_dead_pid_is_never_rebound(tmp_path, monkeypatch):
    async def scenario(box, r):
        assert await _rebind(r, NEW_PID, NEW_START) is False
        assert NAME in r.dead_holders and r.peers[NAME]["codexPid"] == OLD_PID

    _run(tmp_path, monkeypatch, scenario)


def test_a_sender_older_than_the_window_is_not_resolved_by_the_fallback(tmp_path, monkeypatch):
    async def scenario(box, r):
        window = router.Router.CODEX_RECENT_SENDER_WINDOW_S
        box.alive[NEW_PID] = NEW_START
        r.outbox[NAME] = {"inflight": None, "held": [], "failed": [], "p": r.peers[NAME], "orphans": [],
                          "last_send_at": time.time() - window - 60}
        assert not r.resolve_send_target(NAME)["ok"]
        assert NAME in r.dead_holders and r.peers[NAME]["codexPid"] == OLD_PID

    _run(tmp_path, monkeypatch, scenario)


def test_an_em_codex_row_keeps_its_role_after_the_rebind(tmp_path, monkeypatch):
    async def scenario(box, r):
        box.alive[NEW_PID] = NEW_START
        assert await _rebind(r) is True
        assert router._is_em_row(r.peers[NAME], legacy=False) and r.peers[NAME].get("role") == "em"
        assert router._is_em_row(box.persisted()[0]) and box.persisted()[0].get("role") == "em"

    _run(tmp_path, monkeypatch, scenario)


def test_a_send_naming_the_matching_session_id_rebinds_the_row_through_dispatch(tmp_path, monkeypatch):
    async def scenario(box, r):
        box.alive[NEW_PID] = NEW_START
        r.codex_locks_dir = str(tmp_path / "locks")
        seen = []

        def holders(path):
            seen.append(path)
            return [NEW_PID]

        for module in (router._liveness(), router._roster()._liveness(), router._roster()):
            monkeypatch.setattr(module, "lock_holder_pids", holders, raising=False)
        assert not r.resolve_send_target(NAME)["ok"]
        await r._dispatch({"op": "send", "as": NAME, "as_target": THREAD, "to": "nobody", "text": "hi"})
        assert seen and seen[0].endswith(f"{THREAD}.lock")
        assert r.peers[NAME]["codexPid"] == NEW_PID and r.peers[NAME]["codexProcStart"] == NEW_START
        assert NAME not in r.dead_holders
        assert box.persisted()[0]["codexPid"] == NEW_PID
        assert r.resolve_send_target(NAME)["ok"] is True

    _run(tmp_path, monkeypatch, scenario)


def test_a_send_naming_a_different_session_id_does_not_rebind_the_row(tmp_path, monkeypatch):
    async def scenario(box, r):
        box.alive[NEW_PID] = NEW_START
        calls = []
        real = r.rebind_codex_sender

        def spy(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)

        monkeypatch.setattr(r, "rebind_codex_sender", spy, raising=False)
        await r._dispatch({"op": "send", "as": NAME, "as_target": OTHER_THREAD, "to": "nobody", "text": "hi"})
        assert calls == []
        assert r.peers[NAME]["codexPid"] == OLD_PID and NAME in r.dead_holders
        assert box.persisted()[0]["codexPid"] == OLD_PID

    _run(tmp_path, monkeypatch, scenario)
