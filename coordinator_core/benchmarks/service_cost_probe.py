"""Service CPU one process start causes: Defender, InventorySvc, WMI, System and csrss (Windows).

Run: `python -m coordinator_core.benchmarks.service_cost_probe [--rounds N] [--write]`. Each round is a
20 s control window and a 20 s window under a load of short Python processes. Prints JSON. Exit 0 with
a cost, 1 with the reason none could be given, 3 off Windows. `--write` puts the cost in the
process-load budget file.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from coordinator_core.benchmarks import declare_benchmark_origin, watch_storm_probe
from coordinator_core.benchmarks.process_load import BUDGET_PATH
from coordinator_core.group_em import box_load, proc_storm

_IS_WINDOWS = os.name == "nt"
_SERVICES = ("Defender", "InventorySvc", "WMI", "System", "csrss")
_WINDOW_S = 20.0
_CPU_BUDGET_S = 2.0
_DEFAULT_ROUNDS = 5


class _Refused(Exception):
    """No cost can be given; the message is the reason."""


def _window(label: str) -> dict:
    """One sample with every service measured, or `_Refused`."""
    result = proc_storm.sample(_WINDOW_S, cpu_budget_s=_CPU_BUDGET_S, services=True)
    if result is None:
        raise _Refused(f"{label} window: the sampler returned no result")
    rows = result.get("services") or {}
    for name in _SERVICES:
        row = rows.get(name) or {"unmeasured": "no row"}
        if "cpu_s" not in row:
            raise _Refused(f"{label} window: {name} unmeasured: {row.get('unmeasured')}")
    return result


def _round() -> dict:
    control = _window("control")
    finish = watch_storm_probe._start_load()
    try:
        begin = time.time()
        loaded = _window("loaded")
    finally:
        logged = finish()
    end = begin + loaded["window_s"]
    starts = sum(1 for _pid, before, after in logged if begin <= before and after <= end)
    if not starts:
        raise _Refused("loaded window: no load starts inside it")
    services = {}
    for name in _SERVICES:
        base = control["services"][name]["cpu_s"]
        busy = loaded["services"][name]["cpu_s"]
        extra = busy / loaded["window_s"] - base / control["window_s"]
        services[name] = {
            "control_cpu_s": base,
            "loaded_cpu_s": busy,
            "cpu_s_per_start": extra * loaded["window_s"] / starts,
        }
    return {
        "control_window_s": control["window_s"],
        "loaded_window_s": loaded["window_s"],
        "load_starts": starts,
        "cpu_s_per_start": sum(row["cpu_s_per_start"] for row in services.values()),
        "services": services,
    }


def measure(rounds: int) -> dict:
    """`{"rounds": [...], "cpu_s": median}`, or `cpu_s` None with `refused` naming why."""
    done: list = []
    try:
        for number in range(1, rounds + 1):
            try:
                done.append({"round": number, **_round()})
            except (_Refused, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                done.append({"round": number, "refused": str(exc)})
                raise _Refused(f"round {number}: {exc}") from exc
        costs = [row["cpu_s_per_start"] for row in done]
        median = statistics.median(costs)
        if median <= 0:
            raise _Refused("the median is not positive: other sessions' work hides the load's")
        low = sum(1 for cost in costs if cost <= 0)
        if low > 1:
            raise _Refused(f"{low} rounds are not positive: other sessions' work hides the load's")
    except _Refused as exc:
        return {"rounds": done, "cpu_s": None, "refused": str(exc)}
    return {"rounds": done, "cpu_s": median}


def _source(report: dict) -> str:
    costs = [row["cpu_s_per_start"] for row in report["rounds"]]
    return (
        f"service_cost_probe on {socket.gethostname()}, {datetime.date.today().isoformat()}, "
        f"{len(costs)} rounds, lowest {min(costs):.4g} and highest {max(costs):.4g} CPU s per start, "
        f"{box_load.core_count()} cores; the started process was a short Python; "
        "the figure depends on this box's Defender exclusions"
    )


def write_budget(report: dict) -> Path:
    """Set `windows.service_cost_per_start` in the budget file the meter reads; keeps every other key."""
    path = Path(os.environ.get("COORDINATOR_PROCESS_LOAD_BUDGET") or BUDGET_PATH)
    text = path.read_bytes().decode("utf-8")
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.setdefault("windows", {}), dict):
        raise ValueError("no `windows` object")
    data["windows"]["service_cost_per_start"] = {"cpu_s": round(report["cpu_s"], 6), "source": _source(report)}
    out = json.dumps(data, indent=1, ensure_ascii=False) + ("\n" if text.endswith("\n") else "")
    path.write_bytes(out.encode("utf-8"))
    return path


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: Optional[list] = None) -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rounds", type=_positive, default=_DEFAULT_ROUNDS)
    ap.add_argument("--write", action="store_true", help="put the cost in the process-load budget file")
    args = ap.parse_args(argv)
    if not _IS_WINDOWS:
        print("service_cost_probe: Windows only", file=sys.stderr)
        return 3
    report = measure(args.rounds)
    if args.write and report["cpu_s"] is not None:
        try:
            write_budget(report)
        except (OSError, ValueError) as exc:
            report["refused"] = f"the budget file could not be updated: {exc}"
    print(json.dumps(report, indent=1))
    if "refused" in report:
        print(f"service_cost_probe: {report['refused']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
