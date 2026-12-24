"""One warm-server idle tick over 200 unresolved asks stays under a process-time budget.

Fixture: a bare repo (`.git` dir only) under `paths.scratch_root` holding 200 asks that ended without
landing and name no readable sizing, the minted-never-launched shape: half carry a `halted.json`, half sit
quiet at a non-terminal stage past `abandoned_runs.TOKENLESS_QUIET_SECONDS`, each owned by its own session.
Ticks run until every ask has its notice; the measured tick is the one that finds every notice due again.
The Windows lock-holder enumeration `harness_registry.snapshot` runs per Codex face is modelled as
`SNAPSHOT_COST_MS` of CPU burned per snapshot build. The measured `stranded_wait.on_idle_tick` is timed with
`time.process_time`; snapshot builds, baton index loads and spawns are counted.

Run: `python -m coordinator_core.benchmarks.idle_tick_unlanded_ask_budget`.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional
from unittest import mock

BUDGET_MS = 200.0
ASKS = 200
SNAPSHOT_COST_MS = 30.0
_QUIET_AGE_S = 3 * 24 * 3600
_SNAPSHOT_CACHE_ATTRS = ("_registry_snapshot_cache", "_registry_snapshot_cache_at")


@dataclass
class Row:
    tick_process_ms: float
    snapshot_builds: int
    baton_loads: int
    spawns: int
    notices: int


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def build_fixture(root: Path, now: float, asks: int = ASKS, writer_box: str = "box-benchmark") -> list:
    """`asks` unresolved asks under `root`, sizing-less: even indexes halted by `writer_box`, odd ones quiet. Returns
    their run ids. The sweep announces a halt only when this box wrote it."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (root / ".git").mkdir(parents=True, exist_ok=True)
    run_ids = []
    for i in range(asks):
        run_id = f"ask-20261103T120000-{i:06x}"
        directory = record_dir(root, run_id)
        stamp = _iso(now - _QUIET_AGE_S)
        owner = str(uuid.uuid5(uuid.NAMESPACE_URL, f"idle-tick-owner-{i}"))
        stage = {"stage": "executor", "session_id": owner, "last_activity_at": stamp, "started_at": stamp}
        _write(directory / "run-stage.json", json.dumps(stage))
        if i % 2 == 0:
            marker = {"status": halted_run.STATUS_HALTED, "halted": "commit", "reason": "commit did not complete",
                      halted_run.HALT_WRITER_FIELD: writer_box}
            _write(directory / "halted.json", json.dumps(marker))
        run_ids.append(run_id)
    return run_ids


def _burn(ms: float) -> None:
    end = time.process_time() + ms / 1000.0
    while time.process_time() < end:
        pass


def _drop_snapshot_cache() -> None:
    from coordinator_core.session import liveness

    for name in _SNAPSHOT_CACHE_ATTRS:
        if hasattr(liveness, name):
            setattr(liveness, name, None)


@contextlib.contextmanager
def windows_shaped_environment(scratch: Path, counters: dict) -> Iterator[None]:
    """Settings home in `scratch`; every registry snapshot build is billed `SNAPSHOT_COST_MS` and counted, and so
    is every baton index load and process spawn."""
    from coordinator_core import baton_index
    from coordinator_core.session import harness_registry

    real_load = baton_index.load
    real_popen = subprocess.Popen

    def snapshot() -> dict:
        counters["snapshot_builds"] += 1
        _burn(SNAPSHOT_COST_MS)
        return {}

    def load(*args: object, **kwargs: object) -> object:
        counters["baton_loads"] += 1
        return real_load(*args, **kwargs)

    def popen(*args: object, **kwargs: object) -> subprocess.Popen:
        counters["spawns"] += 1
        return real_popen(*args, **kwargs)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {"COORDINATOR_SETTINGS_HOME": str(scratch / "settings")}))
        stack.enter_context(mock.patch.object(harness_registry, "snapshot", snapshot))
        stack.enter_context(mock.patch.object(baton_index, "load", load))
        stack.enter_context(mock.patch.object(subprocess, "Popen", popen))
        yield


def _tick_until_noticed(root: Path, start: float, asks: int) -> float:
    """Tick `root` every `TICK_INTERVAL_S` until each ask has been scanned and noticed; the next tick's `now`."""
    from coordinator_core.ops.dispatch_emit import stranded_wait, unlanded_ask

    moment = start
    for _ in range(math.ceil(asks / unlanded_ask.SCAN_BUDGET) + 2):
        stranded_wait.on_idle_tick([root], moment)
        moment += unlanded_ask.TICK_INTERVAL_S
    return moment


def _reset_caches() -> None:
    from coordinator_core.ops.dispatch_emit import stranded_wait, unlanded_ask

    unlanded_ask.reset()
    stranded_wait._RECORDS.clear()
    _drop_snapshot_cache()


def measure(base: Path, asks: int = ASKS) -> Row:
    """Seed `asks` unresolved asks under `base`, tick until each has a notice, then time one `on_idle_tick`
    at the moment every notice is due for its reminder. Imports are paid by a two-ask repo first: the engine is warm."""
    from coordinator_core.group_em import box_registry
    from coordinator_core.ops.dispatch_emit import stranded_wait, unlanded_ask

    now = time.time()
    counters = {"snapshot_builds": 0, "baton_loads": 0, "spawns": 0}
    with windows_shaped_environment(base, counters):
        writer = box_registry.ensure_identity()
        warm = base / "warm"
        build_fixture(warm, now, 2, writer)
        _tick_until_noticed(warm, now, 2)
        _reset_caches()

        root = base / "repo"
        build_fixture(root, now, asks, writer)
        moment = _tick_until_noticed(root, now, asks)
        due = moment + unlanded_ask.REMIND_EVERY_S + unlanded_ask.TICK_INTERVAL_S
        _drop_snapshot_cache()
        for key in counters:
            counters[key] = 0
        start = time.process_time()
        stranded_wait.on_idle_tick([root], due)
        elapsed = (time.process_time() - start) * 1000.0
        notices = len(unlanded_ask._repos[str(root)].notified)
    return Row(round(elapsed, 1), counters["snapshot_builds"], counters["baton_loads"], counters["spawns"], notices)


def run_benchmark(base: Optional[Path] = None, asks: int = ASKS) -> Row:
    """`measure` under `base`, else a fresh directory under `paths.scratch_root` that is removed after."""
    owned = base is None
    if owned:
        from coordinator_core.temp_layout import scratch_root

        base = scratch_root() / f"idle-tick-budget-{os.getpid()}"
        from coordinator_core.run_scratch import ensure_root_entry

        ensure_root_entry(base, "benchmarks.idle_tick_unlanded_ask_budget", process_bound=True)
    try:
        return measure(Path(base), asks)
    finally:
        if owned:
            shutil.rmtree(base)


def main() -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    row = run_benchmark()
    over = row.tick_process_ms > BUDGET_MS
    print(
        f"tick_process_ms={row.tick_process_ms} snapshot_builds={row.snapshot_builds} "
        f"baton_loads={row.baton_loads} spawns={row.spawns} notices={row.notices} "
        f"budget_ms={BUDGET_MS} {'OVER' if over else 'ok'}"
    )
    return 1 if over else 0


if __name__ == "__main__":
    raise SystemExit(main())
