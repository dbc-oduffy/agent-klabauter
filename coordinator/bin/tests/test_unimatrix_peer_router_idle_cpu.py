"""Idle-CPU pin for the unimatrix peer router: a router with a populated session registry must idle near zero CPU."""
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
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_idle_cpu", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

pytestmark = [pytest.mark.complete]

IDLE_CPU_BOUND = 0.05
SESSION_ROWS = 500
IDLE_WINDOW_S = 6.0


@pytest.fixture
def box():
    d = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp"))
    for sub in ("sessions", "eps", "state"):
        (d / sub).mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _populate_sessions(sessions: Path, count: int) -> None:
    roster = pr._roster()
    start = roster.proc_start(os.getpid())
    for i in range(count):
        row = {"name": f"mirror-{i}", "pid": os.getpid(), "procStart": start, "sessionId": f"s-{i}",
               "pidDomain": roster.pid_domain(), "vendor": "codex", "unimatrixRemote": "far-box",
               "macSocketPath": f"/far/{i}.sock", "box": "far-box-id", "farPid": 4000 + i}
        (sessions / f"{os.getpid()}.{i}.json").write_text(json.dumps(row))


async def _idle_cpu_per_second(box: Path, window: float) -> float:
    async def adapter(peer, text):
        return text

    router = pr.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                       adapters={"codex": adapter, "agy": adapter}, legs_dir=box / "legs")
    await router.start()
    try:
        await asyncio.sleep(0.5)
        before_cpu, before_wall = time.process_time(), time.monotonic()
        await asyncio.sleep(window)
        return (time.process_time() - before_cpu) / (time.monotonic() - before_wall)
    finally:
        await router.stop()


def test_idle_router_with_a_populated_session_registry_burns_near_zero_cpu(box):
    _populate_sessions(box / "sessions", SESSION_ROWS)
    used = asyncio.run(_idle_cpu_per_second(box, IDLE_WINDOW_S))
    assert used <= IDLE_CPU_BOUND, (
        f"idle router used {used:.3f} CPU-seconds per second with {SESSION_ROWS} session rows "
        f"(bound {IDLE_CPU_BOUND})")


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="libproc is the darwin start-stamp path")
def test_repeated_darwin_proc_start_loads_libproc_once(monkeypatch):
    import ctypes

    proc = pr._roster()._liveness()
    proc._darwin_libproc.cache_clear()
    loads = []
    real_cdll = ctypes.CDLL

    def counting_cdll(*args, **kwargs):
        loads.append(args)
        return real_cdll(*args, **kwargs)

    monkeypatch.setattr(ctypes, "CDLL", counting_cdll)
    stamps = {proc.proc_start(os.getpid(), "darwin") for _ in range(50)}
    assert len(stamps) == 1
    assert len(loads) <= 1, f"libproc was loaded {len(loads)} times for 50 proc_start calls"
