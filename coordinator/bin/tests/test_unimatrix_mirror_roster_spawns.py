"""Behavior pins for the vendored unimatrix mirror-all, roster and reshape scripts."""
import asyncio
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil
import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess
    from types import ModuleType

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parents[1]
NAMES = ("mirror-all", "roster", "reshape")
FAR_SOCK = "/tmp/cc-socks/4242.sock"


FAKE_DNS = {"farbox": "10.9.0.5", "other": "10.9.0.6"}


@pytest.fixture(autouse=True)
def stub_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in FAKE_DNS:
            raise OSError("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (FAKE_DNS[host], 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(autouse=True)
def near_box_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """This box sorts before every far box in these tests, so it owns the mirror unless a test says otherwise."""
    monkeypatch.setattr(socket, "gethostname", lambda: "aaa-near")


LIVE = {"a": {"pid": 11, "name": "a", "messagingSocketPath": "ep11"}}


def test_shared_outage_resumes_legacy_only_after_the_generation_exits(monkeypatch):
    spec = importlib.util.spec_from_file_location("outage_roster", BIN / "unimatrix-roster.py")
    roster = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(roster)
    generation = {"pid": 123, "procStart": "original"}
    cfg = type("Config", (), {"mirror_generation": generation})()
    bridges, current, rows, owner = {}, {"old": {}}, {"new": {}}, {}
    fallback = []
    live = True
    monkeypatch.setattr(roster, "sync_shared", lambda *args: False)
    monkeypatch.setattr(roster._liveness(), "supervisor_live", lambda record: record == generation and live)
    monkeypatch.setattr(roster, "sync", lambda *args: fallback.append(args[:2]))
    roster.reconcile_mirrors(bridges, current, rows, cfg, owner, print)
    assert not fallback and current == {"old": {}}
    live = False
    roster.reconcile_mirrors(bridges, current, rows, cfg, owner, print)
    assert fallback == [(bridges, rows)]
    assert current == {} and cfg.mirror_generation is None


@pytest.mark.parametrize("incumbent_gone", [False, True])
def test_shared_handoff_keeps_legacy_custody_and_routes_new_destinations(tmp_path, monkeypatch, incumbent_gone):
    spec = importlib.util.spec_from_file_location("handoff_test_router", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    roster = router._roster()
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    requests = []
    monkeypatch.setattr(roster, "request_stop", lambda *args, **kw: requests.append((args, kw)))

    async def run(endpoints, incumbent):
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        cfg = type("Config", (), {"remote": "farbox", "key": "test-key", "tunnel_remote": None})()
        owner = roster.supervisor_fields()
        monkeypatch.setattr(roster, "_mirror_control", lambda req: router.request_line(r.ctl, req, 3))
        rows = {name: {"entry": {"name": name, "sessionId": name, "pid": i, "messagingSocketPath": name}}
                for i, name in enumerate(("old", "new"), 1)}
        bridges, current = {"old": incumbent}, {}
        try:
            await r.start()
            assert incumbent.stdout.readline().strip() == "custody"
            for _ in range(3):
                assert await asyncio.to_thread(roster.sync_shared, bridges, current, rows, cfg, owner, print)
                assert bridges == {"old": incumbent} and set(current) == {"old", "new"}
            assert not requests
            incumbent.unimatrix_bridge_start = "incumbent-start"
            incumbent.unimatrix_retirement = None
            if incumbent_gone:
                rows.pop("old")
                current.clear()  # The far session quit before the first hub handoff.
            assert await asyncio.to_thread(roster.sync_shared, bridges, current, rows, cfg, owner, print)
            if incumbent_gone:
                assert not requests
            assert await asyncio.to_thread(roster.sync_shared, bridges, current, rows, cfg, owner, print)
            assert requests == [((incumbent.pid, "incumbent-start", "mirror-bridge", "farbox"),
                                 {"replacement": cfg.mirror_generation})]
            incumbent.stdin.write("old\n")
            incumbent.stdin.flush()
            assert incumbent.stdout.readline().strip() == "reply old"
            assert incumbent.wait(timeout=3) == 0
            assert await asyncio.to_thread(roster.sync_shared, bridges, current, rows, cfg, owner, print)
            assert not bridges and current == rows
        finally:
            await r.stop()

    code = ("import sys; print('custody', flush=True); "
            "print('reply ' + sys.stdin.readline().strip(), flush=True)")
    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                              start_new_session=os.name != "nt") as incumbent:
            try:
                asyncio.run(run(endpoints, incumbent))
            finally:
                if incumbent.poll() is None:
                    incumbent.terminate()


def test_roster_publishes_visible_and_ghost_routes_in_one_router(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("mirror_test_router", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    roster = router._roster()
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    relay = router._sibling("unimatrix-relay.py", "unimatrix_relay")
    monkeypatch.setattr(relay, "SESS", str(sessions))
    monkeypatch.setattr(roster, "spawn", lambda *a, **kw: pytest.fail("shared mirrors must not spawn"))

    async def run(endpoints):
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        process = psutil.Process()
        owner = roster.supervisor_fields()
        cfg = type("Config", (), {"remote": "farbox", "key": "test-key", "tunnel_remote": None})()
        monkeypatch.setattr(roster, "_mirror_control", lambda req: router.request_line(r.ctl, req, 5))
        rows = {f"remote-{i}": {"entry": {"pid": i + 1, "name": f"peer-{i}",
                                         "sessionId": f"session-{i}", "messagingSocketPath": f"remote-{i}",
                                         "vendor": "claude" if i % 2 == 0 else "transport"}}
                for i in range(50)}
        try:
            await r.start()
            current = {}
            for size, count in ((1, 1), (50, 50), (0, 50), (0, 0)):
                subset = dict(list(rows.items())[:size])
                children = {p.pid for p in process.children()}
                assert await asyncio.to_thread(roster.sync_shared, {}, current, subset, cfg, owner, print)
                assert {p.pid for p in process.children()} == children
                entries = r._session_rows()
                assert len(entries) == count and not r.faces
                assert {entry["pid"] for entry in entries} == ({os.getpid()} if count else set())
                assert sum(roster.mirror_ghost(entry, entries) for entry in entries) == count // 2
                assert {d["messagingSocketPath"] for _, d, _ in relay.entries()} == {
                    d["messagingSocketPath"] for d in entries}
                if size == 1:
                    request = roster.mirror_request(rows, cfg, owner, [])
                    bind = r._bind_mirror_route

                    async def fail_second(locator, *args):
                        if locator[1] == "remote-2":
                            raise OSError("address unavailable")
                        return await bind(locator, *args)

                    with monkeypatch.context() as patch:
                        patch.setattr(r, "_bind_mirror_route", fail_second)
                        answer = await asyncio.to_thread(router.request_line, r.ctl, request, 5)
                    assert not answer["ok"] and "address unavailable" in answer["error"]
                    assert r._session_rows() == entries
            subset = dict(list(rows.items())[:1])
            children = {p.pid for p in process.children()}
            assert await asyncio.to_thread(roster.sync_shared, {}, current, subset, cfg, owner, print)
            assert {p.pid for p in process.children()} == children
            entry, = r._session_rows()
            endpoint = entry["messagingSocketPath"]
            event = threading.Event()
            started = asyncio.Event()
            loop = asyncio.get_running_loop()
            bridge = router._sibling("unimatrix-bridge.py", "unimatrix_bridge")

            def long_delivery(raw, answer, route):
                assert route.entry["sessionId"] == "session-0"
                answer(None)
                loop.call_soon_threadsafe(started.set)
                assert event.wait(3)

            monkeypatch.setattr(bridge, "relay_payload", long_delivery)
            payload = json.dumps({"type": "user", "message": {"content": "drain me"}}).encode() + b"\n"
            bad = await asyncio.to_thread(router.request_line, endpoint, json.loads(payload), 2)
            assert bad["ok"] is False and "authentication" in bad["error"]
            try:
                await asyncio.to_thread(router.deliver, endpoint, payload, sessions)
                await asyncio.wait_for(started.wait(), 2)
                assert not await r.drain(timeout=0)
            finally:
                event.set()
            assert await r.drain(timeout=2)
        finally:
            await r.stop()
        assert not list(sessions.glob("*.key"))

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))


IPV4 = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
USER_AT_HOST = re.compile(r"\b[A-Za-z0-9_.-]+@[A-Za-z0-9][A-Za-z0-9.-]*\b")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM handler is POSIX-only")
@pytest.mark.parametrize("name", ["roster", "mirror-all"])
def test_a_sigterm_stop_is_logged_and_exits_nonzero(tmp_path: Path, name) -> None:
    # A clean 0 on SIGTERM dropped every mirror with no trace; the stop must say so and fail.
    log = tmp_path / "sup.log"
    p = subprocess.Popen([sys.executable, str(BIN / f"unimatrix-{name}.py"), str(log),
                          "--remote", "unreachable.invalid", "--key", str(tmp_path / "k")],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "UNIMATRIX_ROUTER_SUPERVISION": "off"})
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not log.exists():
            time.sleep(0.05)
        time.sleep(1)  # the handler is installed just after the log opens
        p.terminate()
        assert p.wait(timeout=10) == 143
        assert "stopped by signal 15" in log.read_text(encoding="utf-8")
    finally:
        # The supervisor polls forever: a failed or interrupted assertion must never leave it running.
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=10)
