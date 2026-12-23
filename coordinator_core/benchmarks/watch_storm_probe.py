"""Coverage and cost of `proc_storm.sample` under a known load of short-lived processes (Windows).

Run: `python coordinator_core/benchmarks/watch_storm_probe.py` measures; `--load-seconds N` only loads
the box. Exit 0 when every threshold holds, 1 when one fails, 3 off Windows.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pytest  # noqa: E402

from coordinator_core.benchmarks import declare_benchmark_origin  # noqa: E402
from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed  # noqa: E402
from coordinator_core.group_em import box_load, proc_storm  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

_IS_WINDOWS = os.name == "nt"
MIN_SEEN_RATIO = 0.8
MAX_PROBE_CPU_S = 0.5
MAX_AVG_CORE = 0.1
#: Shortest gap between two fires at the default tick count; the sample's cost averages over it.
CADENCE_S = 60.0
_DEFAULT_WORKERS = 4
_LOAD_WORKERS_PER_CORE = 1.25
_CHILD_LIFE_S = 0.2
_LOAD_CHILD_MAX_S = 60.0
_WARMUP_S = 1.0
#: Slack on the create-time match: the wall clock ticks in ~16 ms steps.
_CLOCK_SLACK_S = 0.05
_BURN = f"import time\nend = time.perf_counter() + {_CHILD_LIFE_S}\nwhile time.perf_counter() < end:\n    pass"


def _generate_load(workers: int, stop: threading.Event, deadline: float) -> list:
    """Run `workers` back-to-back short-lived process loops; returns `[pid, before, after]` per start.

    `before` and `after` are epoch seconds around the launch. Every child is gone on return,
    including on Ctrl-C.
    """
    starts: list = []
    live: set = set()
    lock = threading.Lock()

    def work() -> None:
        while not stop.is_set() and time.monotonic() < deadline:
            before = time.time()
            proc = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _BURN],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **no_console_creationflags(),
            )
            with lock:
                live.add(proc)
                starts.append([proc.pid, before, time.time()])
            proc.wait()
            with lock:
                live.discard(proc)

    threads = [threading.Thread(target=work, daemon=True) for _ in range(workers)]
    try:
        for thread in threads:
            thread.start()
        while not stop.wait(0.2) and time.monotonic() < deadline:
            pass
    finally:
        stop.set()
        with lock:
            for proc in live:
                proc.kill()
        for thread in threads:
            thread.join()
    return starts


def _load_child(workers: int) -> int:
    """The load process: prints `ready`, loads until stdin closes, then prints the starts as JSON."""
    stop = threading.Event()

    def watch_stdin() -> None:
        sys.stdin.read()
        stop.set()

    threading.Thread(target=watch_stdin, daemon=True).start()
    print("ready", flush=True)
    starts = _generate_load(workers, stop, time.monotonic() + _LOAD_CHILD_MAX_S)
    print(json.dumps(starts), flush=True)
    return 0


def _start_load(workers: int = _DEFAULT_WORKERS) -> Callable[[], list]:
    """Start the load process and return `finish() -> [[pid, before, after], ...]`, which stops it."""
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--load-child", str(workers)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        **no_console_creationflags(),
    )
    if child.stdout.readline().strip() != "ready":
        child.kill()
        child.wait()
        raise RuntimeError("load child did not start")
    time.sleep(_WARMUP_S)

    def finish() -> list:
        try:
            out, _ = child.communicate(timeout=_LOAD_CHILD_MAX_S)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        return json.loads(out)

    return finish


def _count_seen(starts: list, seen: list, begin: float, end: float) -> tuple:
    """`(known, seen)`: logged starts inside `[begin, end]`, and those the sampler reported by pid and time."""
    created: dict = {}
    for pid, create in seen:
        created.setdefault(pid, []).append(create)
    known = [s for s in starts if begin <= s[1] and s[2] <= end]
    hit = sum(
        1
        for pid, before, after in known
        if any(before - _CLOCK_SLACK_S <= c <= after + _CLOCK_SLACK_S for c in created.get(pid, ()))
    )
    return len(known), hit


def measure() -> dict:
    """One sample under the default load. Raises RuntimeError when the sampler returns no result."""
    finish = _start_load()
    seen: list = []
    try:
        with pytest.MonkeyPatch.context() as spawn_mp, _count_spawns_attributed(spawn_mp) as spawns:
            begin = time.time()
            result = proc_storm.sample(seen=seen)
    finally:
        starts = finish()
    if result is None:
        raise RuntimeError("proc_storm.sample returned None")
    known, hit = _count_seen(starts, seen, begin, begin + result["window_s"])
    return {
        "known_starts": known,
        "seen_starts": hit,
        "seen_ratio": hit / known if known else 0.0,
        "probe_cpu_s": result["probe_cpu_s"],
        "avg_core": result["probe_cpu_s"] / CADENCE_S,
        "spawns": len(spawns),
    }


def failed_thresholds(report: dict) -> list:
    """Names of the report fields outside their threshold."""
    failed = []
    if not report["seen_ratio"] >= MIN_SEEN_RATIO:
        failed.append("seen_ratio")
    if not report["probe_cpu_s"] < MAX_PROBE_CPU_S:
        failed.append("probe_cpu_s")
    if not report["avg_core"] < MAX_AVG_CORE:
        failed.append("avg_core")
    if report["spawns"] != 0:
        failed.append("spawns")
    return failed


def run_load(seconds: float) -> int:
    """Hold the box busy with short-lived processes for `seconds`, or until Ctrl-C."""
    workers = math.ceil(box_load.core_count() * _LOAD_WORKERS_PER_CORE)
    print(f"load: workers={workers} seconds={seconds:g}", flush=True)
    try:
        _generate_load(workers, threading.Event(), time.monotonic() + seconds)
    except KeyboardInterrupt:
        print("load: interrupted", flush=True)
    return 0


def main(argv: list | None = None) -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--load-seconds", type=float, help="only generate load for this long")
    ap.add_argument("--load-child", type=int, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if not _IS_WINDOWS:
        print("watch_storm_probe: Windows only", file=sys.stderr)
        return 3
    if args.load_child is not None:
        return _load_child(args.load_child)
    if args.load_seconds is not None:
        return run_load(args.load_seconds)
    try:
        report = measure()
    except RuntimeError as exc:
        print(f"watch_storm_probe: {exc}", file=sys.stderr)
        return 1
    print(
        "known_starts={known_starts} seen_starts={seen_starts} seen_ratio={seen_ratio:.3f} "
        "probe_cpu_s={probe_cpu_s:.3f} avg_core={avg_core:.4f} spawns={spawns}".format(**report)
    )
    failed = failed_thresholds(report)
    if failed:
        print(f"failed: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
