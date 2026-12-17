#!/usr/bin/env python3
"""Sample transient process churn by diffing psutil.pids() at a short interval.

Reports new processes per second and breaks them down by image name and by
parent image name. A process that exits before its name can be read is
counted in ``gone_before_read``. Requires psutil; without it the CLI exits 2
with a typed refusal naming the package.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter

from typing import Any

psutil: Any
try:
    import psutil
except ImportError:  # typed refusal in main()
    psutil = None

MISSING_PSUTIL_EXIT = 2


def _read_new(pid: int, counts_image: Counter, counts_parent: Counter) -> bool:
    """Record one new pid; return False when it vanished before it could be read."""
    try:
        proc = psutil.Process(pid)
        name = (proc.name() or "?").lower()
        try:
            parent = proc.parent()
            parent_name = (parent.name() if parent else "?").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            parent_name = "?"
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    counts_image[name] += 1
    counts_parent[f"{parent_name}->{name}"] += 1
    return True


def sample(seconds: float = 20.0, interval_ms: float = 10.0, *, clock=time.monotonic, sleep=time.sleep) -> dict:
    """Poll pids for ``seconds`` and return the churn summary.

    Keys: seconds, interval_ms, new_processes, gone_before_read, spawns_per_s,
    by_image, by_parent_image (parent->child image pairs).
    """
    by_image: Counter = Counter()
    by_parent: Counter = Counter()
    gone = 0
    new_total = 0
    seen = set(psutil.pids())
    start = clock()
    deadline = start + seconds
    while True:
        sleep(interval_ms / 1000.0)
        now_pids = set(psutil.pids())
        for pid in now_pids - seen:
            new_total += 1
            if not _read_new(pid, by_image, by_parent):
                gone += 1
        seen = now_pids
        if clock() >= deadline:
            break
    elapsed = max(clock() - start, 1e-9)
    return {
        "seconds": round(elapsed, 3),
        "interval_ms": interval_ms,
        "new_processes": new_total,
        "gone_before_read": gone,
        "spawns_per_s": round(new_total / elapsed, 2),
        "by_image": dict(by_image.most_common()),
        "by_parent_image": dict(by_parent.most_common()),
    }


def _format_table(result: dict) -> str:
    lines = [
        f"seconds={result['seconds']} new_processes={result['new_processes']} "
        f"spawns_per_s={result['spawns_per_s']} gone_before_read={result['gone_before_read']}",
        "",
        "by_image:",
    ]
    lines += [f"  {n:6d}  {k}" for k, n in result["by_image"].items()]
    lines += ["", "by_parent_image:"]
    lines += [f"  {n:6d}  {k}" for k, n in result["by_parent_image"].items()]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--interval-ms", type=float, default=10.0)
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    args = parser.parse_args(argv)
    if psutil is None:
        print("process-churn-sample: refused: required package 'psutil' is not installed", file=sys.stderr)
        return MISSING_PSUTIL_EXIT
    result = sample(args.seconds, args.interval_ms)
    print(json.dumps(result, indent=2) if args.json else _format_table(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
