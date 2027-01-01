"""Falsifier for the router wedge: a send during a discovery cycle over thousands of records, a folded live name at relay, and a shutdown mid-cycle."""
import asyncio
import importlib.util
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_wedge_under_test", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

pytestmark = [pytest.mark.complete]

RECORDS = 6000
SEND_BOUND_SECONDS = 2.0
SHUTDOWN_BOUND_SECONDS = 10.0


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {})
    monkeypatch.setattr(pr.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe-home"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.05)


@pytest.fixture
def root():
    d = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp" if os.name != "nt" else None))
    for sub in ("sessions", "eps", "state", "grok"):
        (d / sub).mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _seed_sessions(sessions: Path, count: int) -> None:
    """`count` live-looking Claude session records, each carrying the bulk a real registry row has."""
    for n in range(count):
        (sessions / f"seed-{n}.json").write_text(json.dumps({
            "name": f"seed-{n}-machine-a", "pid": os.getpid(), "sessionId": f"sid-seed-{n}",
            "messagingSocketPath": f"/s/seed-{n}.sock", "cwd": f"/w/seed-{n}", "repo": f"seed-{n}",
            "notes": "x" * 1500}), encoding="utf-8")


def _live_session(sessions: Path, name: str, endpoint: str) -> None:
    (sessions / f"{name}.json").write_text(json.dumps(
        {"name": name, "pid": os.getpid(), "messagingSocketPath": endpoint, "sessionId": f"sid-{name}"}),
        encoding="utf-8")


def _router(root: Path) -> "pr.Router":
    # grok_home makes every discovery cycle list the whole session registry, as the live router's did.
    return pr.Router([], sessions_dir=root / "sessions", state_dir=root / "state", endpoint_dir=root / "eps",
                     adapters={}, grok_home=str(root / "grok"))


async def _until(pred, timeout=60):
    for _ in range(int(timeout / 0.02)):
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


def _watch_cycles(router: "pr.Router", entered=None):
    """Wraps `refresh_discovered` so a test learns when the scanner (not `start`) has entered a cycle."""
    entered = [] if entered is None else entered
    original = router.refresh_discovered

    async def watched():
        if router.scanner is not None:
            entered.append(time.monotonic())
        await original()

    router.refresh_discovered = watched
    return entered


@pytest.mark.deliberate_wall_clock(reason="a discovery cycle is running; the send must not wait for its end")
def test_send_is_served_during_a_discovery_cycle_over_thousands_of_records(root):
    _seed_sessions(root / "sessions", RECORDS)
    _live_session(root / "sessions", "target-machine-a", str(root / "target.sock"))

    async def go():
        r = _router(root)
        entered = _watch_cycles(r)
        served = asyncio.create_task(pr.serve(r))
        try:
            await _until(lambda: entered)
            started = time.monotonic()
            resp = await asyncio.wait_for(asyncio.to_thread(
                pr.request_line, r.ctl, {"op": "send", "as": "cli", "to": "target-machine-a", "text": "ping"}, 60), 90)
            elapsed = time.monotonic() - started
            assert isinstance(resp, dict)
            assert elapsed < SEND_BOUND_SECONDS, f"send took {elapsed:.1f}s during a discovery cycle over {RECORDS} records"
        finally:
            r.stop_requested.set()
            await asyncio.wait_for(served, 120)
    asyncio.run(go())


def test_relay_to_a_live_session_by_a_folded_name_is_never_refused(root):
    _live_session(root / "sessions", "Foo-machine-a", str(root / "foo.sock"))
    logged = []

    async def go():
        r = _router(root)
        r.log = lambda *a: logged.append(" ".join(str(x) for x in a))
        try:
            await r._transport_send_to_session("cli", "foo-machine-a", "hello")
        except Exception:  # noqa: BLE001 - past the refusal the fake endpoint may fail; only the refusal is pinned
            pass
    asyncio.run(go())
    refused = [line for line in logged if line.startswith("RELAY-REFUSED")]
    assert not refused, refused


def test_shutdown_op_during_a_slow_cycle_returns_serve_within_the_bound(root, monkeypatch):
    _seed_sessions(root / "sessions", RECORDS)

    marks = {}
    entered = []
    real_load = pr.json.load

    def cold_load(stream, *args, **kwargs):
        if entered:
            time.sleep(0.003)  # a cold-disk record read once the scanner's cycle is under way; releases the GIL
        return real_load(stream, *args, **kwargs)

    monkeypatch.setattr(pr.json, "load", cold_load)

    async def go():
        r = _router(root)
        _watch_cycles(r, entered)
        served = asyncio.create_task(pr.serve(r))
        try:
            await _until(lambda: entered)
            marks["asked"] = time.monotonic()
            resp = await asyncio.to_thread(pr.request_line, r.ctl, {"op": "shutdown"}, 120)
            assert isinstance(resp, dict) and resp.get("ok") is True
            await asyncio.wait_for(served, 120)
            marks["served"] = time.monotonic()
        finally:
            r.stop_requested.set()
            await asyncio.wait_for(served, 120)

    asyncio.run(go())  # asyncio.run joins the default executor, so a still-running discovery worker delays this return
    exited = time.monotonic() - marks["asked"]
    assert exited < SHUTDOWN_BOUND_SECONDS, (
        f"process-level exit took {exited:.1f}s after the shutdown op (serve returned at {marks['served'] - marks['asked']:.1f}s)")
