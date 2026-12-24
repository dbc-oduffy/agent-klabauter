#!/usr/bin/env python3
"""group-em-watch-tick-bench.py — cost of one group-em-watch tick on a fixture roster.

Builds a temp repo root, a temp settings home and a temp Claude config dir holding N
`sessions/*.json` records, then drives the same `watch.tick_once` and `watch.until_event`
the live `group-em-watch --until-event` runs. Prints:

    tick_cpu_ms=<n> idle_cpu_pct=<n> spawns=<n> snapshots=<n>
    engine=<path of the measured watch module>

tick_cpu_ms is process CPU of one tick_once. idle_cpu_pct is process CPU inside the
until_event sleep chunks over the wall time of those chunks (tick CPU never counts).
spawns counts subprocess.Popen calls and snapshots counts HostPrimitives.snapshot calls
during the one profiled tick. Orphan reaping is stubbed so the bench never terminates a
live process, and the low-disk fan-out so it never messages one; the kick_* threads stay
live in the idle measurement.
"""

from __future__ import annotations

import argparse
import contextlib
import cProfile
import io
import json
import os
import pstats
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

_bin_dir = os.path.dirname(os.path.abspath(__file__))
if _bin_dir not in sys.path:
    sys.path.insert(0, _bin_dir)
import lib  # noqa: E402,F401 — bootstraps coordinator/bin/lib onto sys.path
from cc_invoke import require_dispatch_engine_on_path  # noqa: E402
import engine_failure  # noqa: E402

_TOP_FRAMES = 15  # frames printed by --profile


def build_fixture(root: Path, sessions: int) -> dict[str, str]:
    """Write a temp repo, settings home and `sessions` registry records under `root`; return the env to apply."""
    import psutil

    repo = root / "repo"
    (repo / ".git").mkdir(parents=True)
    cfg = root / "claude"
    (cfg / "sessions").mkdir(parents=True)
    home = root / "settings-home"
    home.mkdir()
    pid = os.getpid()
    proc_start = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(psutil.Process(pid).create_time()))
    for i in range(sessions):
        cwd = repo if i % 2 == 0 else root / f"other-{i % 7}"
        cwd.mkdir(parents=True, exist_ok=True)
        record = {
            "sessionId": f"bench-session-{i:04d}",
            "pid": pid,
            "procStart": proc_start,
            "cwd": str(cwd),
            "name": f"bench-{i:04d}",
            "status": "idle" if i % 3 else "busy",
        }
        (cfg / "sessions" / f"{i}.json").write_text(json.dumps(record), encoding="utf-8")
    return {
        "CLAUDE_CONFIG_DIR": str(cfg),
        "COORDINATOR_SETTINGS_HOME": str(home),
        "CODEX_HOME": str(root / "codex"),
    }


class _Counters:
    def __init__(self) -> None:
        self.spawns = 0
        self.snapshots = 0


@contextlib.contextmanager
def _counting(counters: _Counters) -> Iterator[None]:
    """Count Popen constructions and HostPrimitives.snapshot calls while active."""
    from coordinator_core.bash_guards._host_probe import HostPrimitives

    real_popen_init = subprocess.Popen.__init__
    real_snapshot = HostPrimitives.__dict__["snapshot"]
    real_snapshot_fn = real_snapshot.__func__

    def popen_init(self: Any, *a: Any, **k: Any) -> None:
        counters.spawns += 1
        return real_popen_init(self, *a, **k)

    def snapshot(*a: Any, **k: Any) -> Any:
        counters.snapshots += 1
        return real_snapshot_fn(*a, **k)

    subprocess.Popen.__init__ = popen_init
    HostPrimitives.snapshot = staticmethod(snapshot)
    try:
        yield
    finally:
        subprocess.Popen.__init__ = real_popen_init
        HostPrimitives.snapshot = real_snapshot


def measure(sessions: int, idle_seconds: float, profile: bool) -> dict:
    """Run the fixture tick and the idle measurement; return the numbers and, when `profile`, the profile text."""
    require_dispatch_engine_on_path()
    from coordinator_core.temp_layout import managed_tempdir  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="gem-tick-bench-", dir=managed_tempdir()) as tmp:
        root = Path(tmp)
        env = build_fixture(root, sessions)
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            return _run(str(root / "repo"), idle_seconds, profile)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _run(repo_root: str, idle_seconds: float, profile: bool) -> dict:
    from coordinator_core.group_em import low_disk, watch

    watch._reap_orphans = lambda: []
    low_disk.fan_out = lambda *a, **k: None  # a bench run never messages live sessions
    counters = _Counters()
    sink = io.StringIO()
    profiler = cProfile.Profile() if profile else None
    with _counting(counters):
        cpu0 = time.process_time()
        if profiler is not None:
            profiler.enable()
        watch.tick_once(repo_root, caller_session_id="bench-caller", group_em_session_id="bench-gem", stream=sink)
        if profiler is not None:
            profiler.disable()
        tick_cpu_ms = (time.process_time() - cpu0) * 1000.0
    spawns, snapshots = counters.spawns, counters.snapshots

    chunk_cpu = 0.0
    chunk_wall = 0.0

    def timed_sleep(seconds: float) -> None:
        nonlocal chunk_cpu, chunk_wall
        c0, w0 = time.process_time(), time.monotonic()
        time.sleep(seconds)
        chunk_cpu += time.process_time() - c0
        chunk_wall += time.monotonic() - w0

    watch.until_event(
        repo_root,
        caller_session_id="bench-caller",
        group_em_session_id="bench-gem",
        stream=io.StringIO(),
        tick_interval_seconds=idle_seconds,
        sleep_fn=timed_sleep,
        max_iterations=2,
    )
    idle_cpu_pct = (chunk_cpu / chunk_wall * 100.0) if chunk_wall > 0 else 0.0

    result = {
        "tick_cpu_ms": tick_cpu_ms,
        "idle_cpu_pct": idle_cpu_pct,
        "spawns": spawns,
        "snapshots": snapshots,
        "profile": None,
        "engine": watch.__file__,
    }
    if profiler is not None:
        out = io.StringIO()
        pstats.Stats(profiler, stream=out).sort_stats("cumulative").print_stats(_TOP_FRAMES)
        result["profile"] = out.getvalue()
    return result


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="Measure one group-em-watch tick on a fixture roster.")
    parser.add_argument("--sessions", type=int, default=250, help="fixture roster size (default 250)")
    parser.add_argument("--idle-seconds", type=float, default=30.0, help="until_event tick interval and idle window (default 30)")
    parser.add_argument("--profile", action="store_true", help="print the top 15 frames by cumulative time")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        result = measure(args.sessions, args.idle_seconds, args.profile)
    except (RuntimeError, ImportError) as exc:
        if engine_failure.is_engine_failure(exc):
            text = engine_failure.message("group-em-watch-tick-bench", exc, effect=engine_failure.EFFECT_NOT_RUN)
            print(text, file=sys.stderr)
        else:
            print(f"group-em-watch-tick-bench: {exc}", file=sys.stderr)
        return 1
    print(
        f"tick_cpu_ms={result['tick_cpu_ms']:.1f} idle_cpu_pct={result['idle_cpu_pct']:.2f} "
        f"spawns={result['spawns']} snapshots={result['snapshots']}"
    )
    print(f"engine={result['engine']}")
    if result["profile"]:
        print(result["profile"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
