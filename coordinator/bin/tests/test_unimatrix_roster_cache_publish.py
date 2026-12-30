"""The router publishes its roster listing from the discovery scan, and `unimatrix-send.py --list` serves it."""
import asyncio
import importlib.util
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_publish", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)


@pytest.fixture
def router(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg"), ("CODEX_HOME", "codex"), ("GROK_HOME", "grok")):
        monkeypatch.setenv(key, str(tmp_path / sub))
    sessions = tmp_path / "claude" / "sessions"
    sessions.mkdir(parents=True)
    state = pr._core_module("paths").state_dir() / "router"
    state.mkdir(parents=True)
    r = pr.Router([], sessions_dir=sessions, state_dir=state, endpoint_dir=tmp_path / "eps",
                  adapters={}, legs_dir=None)
    r.grok_home = None
    return r


def _cache(router) -> Path:
    return Path(router.state_dir) / "roster-list.json"


def _stub_scan(router, monkeypatch: pytest.MonkeyPatch, *, changing: bool) -> None:
    async def nothing(*args) -> None:
        return None

    for phase in ("check_control_socket", "refresh_discovered", "_prune_gone_peers", "_repair_faces",
                  "_reconcile_transports"):
        monkeypatch.setattr(router, phase, nothing)
    ticks = itertools.count()
    monkeypatch.setattr(router, "_discovery_fingerprint", lambda: (next(ticks),) if changing else ())
    monkeypatch.setattr(pr, "_drain_queued_sessions", lambda: [])
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.001)


def _scan(router, cycles: int = 4, publishes: int = 0) -> None:
    async def go() -> None:
        task = asyncio.create_task(router._scan_discovered())
        try:
            for _ in range(2000):
                if len(router.discovery_cycles) >= cycles and _published(router) >= publishes:
                    if router.roster_publish is not None:
                        await router.roster_publish
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("the scan did not cycle")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())


def _published(router) -> int:
    return sum("publish_roster" in cycle["phases"] for cycle in router.discovery_cycles)


def test_a_full_cycle_writes_the_file_and_a_skipped_one_does_not(router, monkeypatch) -> None:
    _stub_scan(router, monkeypatch, changing=False)
    monkeypatch.setattr(pr, "ROSTER_PUBLISH_MIN_SECONDS", 0)
    router.lease = object()
    _scan(router, publishes=1)
    assert _cache(router).is_file()
    assert [c["skipped"] for c in router.discovery_cycles][:2] == [False, True]
    assert _published(router) == 1


@pytest.mark.parametrize("gap, once", [(10, True), (0, False)])
def test_full_cycles_inside_the_gap_publish_once(router, monkeypatch, gap, once) -> None:
    _stub_scan(router, monkeypatch, changing=True)
    monkeypatch.setattr(pr, "ROSTER_PUBLISH_MIN_SECONDS", gap)
    router.lease = object()
    _scan(router, publishes=1 if once else 2)
    assert (_published(router) == 1) is once
    assert _cache(router).is_file()


def test_a_slow_publish_neither_holds_the_scan_nor_runs_twice_and_stop_cancels_it(router, monkeypatch) -> None:
    _stub_scan(router, monkeypatch, changing=True)
    monkeypatch.setattr(pr, "ROSTER_PUBLISH_MIN_SECONDS", 0)
    started = []

    async def stuck(sender):
        started.append(sender)
        await asyncio.Event().wait()

    monkeypatch.setattr(router, "_list_reply", stuck)
    router.lease = object()

    async def go() -> None:
        router.scanner = asyncio.create_task(router._scan_discovered())
        for _ in range(2000):
            if len(router.discovery_cycles) >= 4:
                break
            await asyncio.sleep(0.01)
        assert len(router.discovery_cycles) >= 4
        assert all("queue_drain" in cycle["phases"] for cycle in router.discovery_cycles)
        task = router.roster_publish
        router.lease = None
        await router.stop()
        assert task.cancelled() and router.roster_publish is None

    asyncio.run(go())
    assert started == ["cli"]
    assert not _cache(router).exists()


def test_a_router_without_the_lease_publishes_nothing(router, monkeypatch) -> None:
    _stub_scan(router, monkeypatch, changing=True)
    _scan(router)
    assert not _cache(router).exists()
    assert _published(router) == 0


def test_a_failing_builder_is_logged_and_the_scan_goes_on(router, monkeypatch) -> None:
    _stub_scan(router, monkeypatch, changing=True)
    monkeypatch.setattr(pr, "ROSTER_PUBLISH_MIN_SECONDS", 0)

    def boom(resp):
        raise RuntimeError("no listing")

    send = pr._sibling("unimatrix-send.py", "unimatrix_send_for_router")
    monkeypatch.setattr(send, "listing_rows", boom)
    logged = []
    router.log = lambda *args: logged.append(args)
    router.lease = object()
    _scan(router)
    assert [a for a in logged if a[0] == "ROSTER-PUBLISH-FAILED"]
    assert not [a for a in logged if a[0] == "DISCOVER-SCAN-FAILED"]
    assert not _cache(router).exists()


def test_a_shutdown_during_the_build_is_not_logged_as_a_fault(router, monkeypatch) -> None:
    async def aborted(sender):
        raise pr._ScanAborted()

    monkeypatch.setattr(router, "_list_reply", aborted)
    logged = []
    router.log = lambda *args: logged.append(args)
    router.lease = object()
    with pytest.raises(pr._ScanAborted):
        asyncio.run(router._publish_roster({}))
    assert logged == []


def test_stop_removes_the_file_only_while_holding_the_lease(router) -> None:
    _cache(router).write_text("{}", encoding="utf-8")
    asyncio.run(router.stop())
    assert _cache(router).is_file()
    router.lease = open(os.path.join(router.state_dir, "router.lock"), "a+b")
    assert pr._transport().lock_file(router.lease)
    asyncio.run(router.stop())
    assert not _cache(router).exists()


def test_send_list_serves_what_the_router_published(router, monkeypatch) -> None:
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda endpoint: True)
    owner = os.getppid()  # not this process: it is the router here, and a router pid is never a session's holder
    entry = {"name": "local-one", "pid": owner, "procStart": pr._liveness().proc_start(owner),
             "sessionId": "local-sid", "pidDomain": pr._roster().pid_domain(),
             "messagingSocketPath": str(Path(router.state_dir) / "local-one.sock")}
    (Path(router.sessions_dir) / f"{owner}.json").write_text(json.dumps(entry), encoding="utf-8")
    router.lease = object()
    phases = {}
    asyncio.run(router._publish_roster(phases))
    assert "publish_roster" in phases
    out = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--list"], capture_output=True,
                         text=True, encoding="utf-8", timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    cells = [line.split("\t") for line in out.stdout.splitlines() if line.startswith("local-one")]
    assert len(cells) == 1, out.stdout
    assert cells[0][2] == "yes" and cells[0][4] != "unverified", out.stdout
    assert "cached listing, " in out.stdout
