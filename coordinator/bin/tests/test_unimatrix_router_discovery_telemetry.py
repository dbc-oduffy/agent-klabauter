"""Per-cycle phase attribution of the unimatrix peer router discovery loop, read through its control endpoint and CLI verb."""
import asyncio
import importlib.util
import json
import sys
import tempfile
import shutil
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("router_discovery_telemetry", _BIN / "unimatrix-peer-router.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

PHASES = ("check_control_socket", "refresh_discovered", "prune_gone_peers", "repair_faces",
          "expire_mirror_routes", "reconcile_transports", "queue_drain")


@pytest.fixture
def box():
    d = Path(tempfile.mkdtemp(prefix="prt-", dir="/tmp" if sys.platform != "win32" else None))
    for sub in ("sessions", "eps", "state"):
        (d / sub).mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


async def _adapter(peer, text):
    return text


def _router(box):
    return R.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                    adapters={"codex": _adapter, "agy": _adapter}, legs_dir=box / "legs")


async def _wait_cycles(router, count, limit=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while len(router.discovery_cycles) < count and loop.time() < deadline:
        await asyncio.sleep(0.02)


def test_started_router_reports_every_phase_through_the_control_endpoint(box, monkeypatch):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.05)

    async def run():
        router = _router(box)
        await router.start()
        try:
            await _wait_cycles(router, 2)
            ctl = R.endpoint_path(R.ROUTER_ENDPOINT_SEED, box / "eps")
            return await asyncio.to_thread(R.request_line, ctl, {"op": "discovery-stats"})
        finally:
            await router.stop()

    reply = asyncio.run(run())
    assert reply["ok"] is True
    assert len(reply["cycles"]) >= 1
    cycle = reply["cycles"][0]
    assert cycle["skipped"] is False
    # The roster is published by a task beside the cycle: its phase is there or not when the reply is written.
    assert tuple(p for p in cycle["phases"] if p != "publish_roster") == PHASES
    for name in PHASES:
        phase = cycle["phases"][name]
        assert phase["cpu_ms"] >= 0 and phase["files"] >= 0
        assert phase["bytes"] is None or phase["bytes"] >= 0
    assert cycle["bytes_kind"] == ("disk" if sys.platform == "darwin" else "syscall")
    assert cycle["files"] >= sum(cycle["phases"][n]["files"] for n in PHASES)


def test_ring_keeps_only_the_last_64_cycles(box):
    router = _router(box)
    for _ in range(R.DISCOVERY_CYCLE_RING + 10):
        router._record_discovery_cycle(R._discovery_probe(), {})
    assert len(router.discovery_cycles) == 64


def test_cli_verb_prints_the_reply_and_fails_when_no_router_listens(box, monkeypatch, capsys):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.05)
    assert R.main(["discovery-stats", "--endpoint-dir", str(box / "eps")]) == 1
    assert "not reachable" in capsys.readouterr().err

    async def run():
        router = _router(box)
        await router.start()
        try:
            await _wait_cycles(router, 1)
            return await asyncio.to_thread(R.main, ["discovery-stats", "--endpoint-dir", str(box / "eps")])
        finally:
            await router.stop()

    assert asyncio.run(run()) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True and printed["cycles"]


def test_file_counter_counts_open_and_sqlite_connect(box):
    import sqlite3

    R._install_file_counter()
    start = R._discovery_probe()
    (box / "a.txt").write_text("x")
    sqlite3.connect(str(box / "db.sqlite")).close()
    delta = R._probe_delta(start, R._discovery_probe())
    assert delta["files"] >= 2


def test_bytes_read_counter_advances_when_a_file_is_read(box):
    blob = box / "blob.bin"
    blob.write_bytes(b"z" * 4_000_000)
    first, kind, reason = R._cumulative_bytes_read()
    assert kind == ("disk" if sys.platform == "darwin" else "syscall")
    assert first is not None, reason
    blob.read_bytes()
    second, _, _ = R._cumulative_bytes_read()
    if sys.platform != "darwin":
        assert second - first >= 4_000_000
    else:
        assert second >= first


def test_a_failed_byte_counter_reports_null_with_a_reason(monkeypatch):
    monkeypatch.setattr(R, "_cumulative_bytes_read", lambda: (None, "syscall", "boom"))
    start = R._discovery_probe()
    delta = R._probe_delta(start, R._discovery_probe())
    assert delta["bytes"] is None and delta["bytes_reason"] == "boom"


def test_slow_cycle_logs_one_discover_cycle_line(box):
    router = _router(box)
    now = R._discovery_probe()
    start = (now[0] - 1.0, now[1], now[2], now[3], now[4])
    router._record_discovery_cycle(start, {"refresh_discovered": {"cpu_ms": 80.0}})
    log = Path(router.log_path).read_text()
    assert log.count("DISCOVER-CYCLE") == 1
    fast = R._discovery_probe()
    router._record_discovery_cycle(fast, {})
    assert Path(router.log_path).read_text().count("DISCOVER-CYCLE") == 1


HEAVY = ("refresh_discovered", "prune_gone_peers", "repair_faces", "reconcile_transports")


def _count_calls(router, name):
    calls = [0]
    original = getattr(router, name)

    async def counted(*args, **kwargs):
        calls[0] += 1
        return await original(*args, **kwargs)

    setattr(router, name, counted)
    return calls


async def _wait_skips(router, count, limit=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while router.discovery_skipped < count and loop.time() < deadline:
        await asyncio.sleep(0.02)


async def _wait_until(predicate, limit=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not predicate() and loop.time() < deadline:
        await asyncio.sleep(0.02)
    return predicate()


def test_unchanged_window_skips_the_heavy_phases_and_counts_the_skips(box, monkeypatch):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.05)
    monkeypatch.setattr(R, "DISCOVERY_FLOOR_SECONDS", 1000)

    async def run():
        router = _router(box)
        await router.start()
        try:
            refresh = _count_calls(router, "refresh_discovered")
            await _wait_skips(router, 5)
            settled = refresh[0]
            await _wait_skips(router, router.discovery_skipped + 5)
            return router.discovery_skipped, settled, refresh[0], list(router.discovery_cycles)
        finally:
            await router.stop()

    skipped, settled, after, cycles = asyncio.run(run())
    assert skipped >= 10
    assert after == settled
    idle = [c for c in cycles if c["skipped"]]
    assert idle
    for cycle in idle[-5:]:
        assert not set(cycle["phases"]) & set(HEAVY)


def test_a_new_sessions_row_is_seen_within_one_base_interval(box, monkeypatch):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.05)
    monkeypatch.setattr(R, "DISCOVERY_FLOOR_SECONDS", 1000)

    async def run():
        router = _router(box)
        await router.start()
        try:
            refresh = _count_calls(router, "refresh_discovered")
            await _wait_skips(router, 5)
            before = refresh[0]
            (box / "sessions" / "9999.json").write_text("{}")
            return await _wait_until(lambda: refresh[0] > before, limit=1.0)
        finally:
            await router.stop()

    assert asyncio.run(run()) is True


def test_a_control_request_forces_the_next_cycle_to_run_in_full(box, monkeypatch):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.2)
    monkeypatch.setattr(R, "DISCOVERY_FLOOR_SECONDS", 1000)

    async def run():
        router = _router(box)
        await router.start()
        try:
            refresh = _count_calls(router, "refresh_discovered")
            await _wait_skips(router, 3)
            before = refresh[0]
            ctl = R.endpoint_path(R.ROUTER_ENDPOINT_SEED, box / "eps")
            await asyncio.to_thread(R.request_line, ctl, {"op": "ping"})
            return await _wait_until(lambda: refresh[0] > before, limit=2.0)
        finally:
            await router.stop()

    assert asyncio.run(run()) is True


def test_the_liveness_floor_refreshes_discovered_peers_on_an_unchanged_tree(box, monkeypatch):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.05)
    monkeypatch.setattr(R, "DISCOVERY_FLOOR_SECONDS", 0.2)

    async def run():
        router = _router(box)
        await router.start()
        try:
            refresh = _count_calls(router, "refresh_discovered")
            await _wait_skips(router, 3)
            base = refresh[0]
            await _wait_until(lambda: refresh[0] - base >= 2, limit=5.0)
            return refresh[0] - base, router.discovery_skipped
        finally:
            await router.stop()

    refreshed, skipped = asyncio.run(run())
    assert refreshed >= 2 and skipped >= 3


def test_fingerprint_follows_the_newest_state_db_and_its_wal_sibling(box):
    home = box / "codex"
    (home / "locks").mkdir(parents=True)
    router = R.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters={"codex": _adapter}, codex_locks_dir=home / "locks")
    empty = router._discovery_fingerprint()
    (home / "state_5.sqlite").write_bytes(b"a")
    with_db = router._discovery_fingerprint()
    assert with_db != empty
    (home / "state_5.sqlite-wal").write_bytes(b"w" * 10)
    with_wal = router._discovery_fingerprint()
    assert with_wal != with_db
    (home / "state_5.sqlite-wal").write_bytes(b"w" * 20)
    assert router._discovery_fingerprint() != with_wal
    assert router._discovery_fingerprint() == router._discovery_fingerprint()
