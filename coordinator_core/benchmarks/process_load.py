"""Process-load meter: the box-wide storm reading, per-unit job-object counts, and the unit budget.

`short_lived_pct` is the CPU of the short-lived processes only, not the service work their starts
cause. `services` shows that CPU, and `estimated_with_services_pct` adds a measured cost per start.
Only unit process counts can turn red; box-wide figures, the estimate included, are evidence. Exit
codes: 0 green or reading taken, 1 red, 3 unmeasured.
"""

from __future__ import annotations

import argparse
import fnmatch
import functools
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.benchmarks import process_load_workload as workload
from coordinator_core.benchmarks.process_time import batched_process_time_ms
from coordinator_core.group_em import box_load, proc_storm

_IS_WINDOWS = os.name == "nt"
_REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTER_PATH = _REPO_ROOT / "docs" / "reference" / "process-load-sources.yaml"
BUDGET_PATH = Path(__file__).resolve().parent / "baselines" / "process-load-budget.json"
_EXIT = {"green": 0, "red": 1, "unmeasured": 3}
_DELTA_KEYS = (
    "starts", "starts_per_s", "short_lived_starts", "short_lived_starts_per_s",
    "starts_per_s_per_session", "short_lived_pct", "short_lived_of_busy_pct", "unattributed_pct",
    "estimated_with_services_pct",
)
_SERVICES = ("Defender", "InventorySvc", "WMI", "System", "csrss")
_SAMPLER_CPU_S_PER_3S = 0.3
# `subprocess.call` with no flags shares the parent's console, so this adds one process and no conhost.
_WRAP = "import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:]))"


def load_budget(path: Optional[Path] = None) -> Optional[dict]:
    """The budget file, or None when absent or unreadable.

    `path` defaults to COORDINATOR_PROCESS_LOAD_BUDGET when set, else the committed budget.
    """
    path = path or Path(os.environ.get("COORDINATOR_PROCESS_LOAD_BUDGET") or BUDGET_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def judge(units: dict, budget: Optional[dict]) -> dict:
    """`{"verdict", "red", "unmeasured"}` for unit readings against `{windows: {units: {name: max}}}`.

    Red when any measured unit is over its budget; else unmeasured when any unit has no reading or
    no budget, or there are no units; else green.
    """
    limits = ((budget or {}).get("windows") or {}).get("units") or {}
    red, unmeasured = [], []
    for name, reading in units.items():
        if "processes" not in reading or name not in limits:
            unmeasured.append(name)
        elif reading["processes"] > limits[name]:
            red.append(name)
    verdict = "red" if red else "unmeasured" if unmeasured or not units else "green"
    return {"verdict": verdict, "red": red, "unmeasured": unmeasured}


def run_unit(unit: workload.Unit, *, extra_child: bool = False, runner: Callable = batched_process_time_ms) -> dict:
    """One run of `unit`: `{"processes", "cpu_s", "commands"}` from job accounting, or
    `{"unmeasured": reason}`.

    `commands` holds per command `scripts` (basenames; the program's when it names no script),
    `processes`, `cpu_s`, and `event` for a hook. An unmeasured reading carries `cpu_s` when any
    command had spent CPU. A unit with no commands is unmeasured, never 0 processes.

    `extra_child` routes the first command through one more process (the red proof).
    """
    processes, cpu_ms = 0, 0.0
    commands: list = []

    def unmeasured(reason: str) -> dict:
        return {"unmeasured": reason, **({"cpu_s": round(cpu_ms / 1000.0, 3)} if cpu_ms else {})}

    if not unit.commands:
        return unmeasured("no commands")
    for index, command in enumerate(unit.commands):
        argv = list(command.argv)
        if extra_child and index == 0:
            argv = [getattr(sys, "_base_executable", sys.executable), "-c", _WRAP, *argv]
        try:
            result = runner(
                argv, k=1, env=command.env, cwd=command.cwd, stdin=command.stdin, timeout_s=command.timeout_s)
        except Exception as exc:
            cpu_ms += getattr(exc, "process_time_ms", 0.0)
            return unmeasured(type(exc).__name__)
        cpu_ms += result["process_time_ms"]
        if result["rc"] not in command.ok_rcs:
            return unmeasured(f"command {index} exited {result['rc']}")
        processes += round(result["procs_per_call"])
        commands.append({
            "scripts": workload.script_names(command.argv) or [os.path.basename(command.argv[0])],
            **({"event": command.event} if command.event else {}),
            "processes": round(result["procs_per_call"]),
            "cpu_s": round(result["process_time_ms"] / 1000.0, 3),
        })
    return {"processes": processes, "cpu_s": round(cpu_ms / 1000.0, 3), "commands": commands}


def measure_units(
    units: Sequence[workload.Unit],
    *,
    extra_child: Optional[str] = None,
    warm: Callable = workload.engine_is_warm,
    runner: Callable = batched_process_time_ms,
) -> dict:
    """`{name: reading}`; a unit needing the warm engine is not started without it."""
    out = {}
    is_warm = None
    for unit in units:
        if unit.needs_warm:
            is_warm = warm() if is_warm is None else is_warm
            if not is_warm:
                out[unit.name] = {"unmeasured": "warm engine not running"}
                continue
        out[unit.name] = run_unit(unit, extra_child=extra_child == unit.name, runner=runner)
    return out


def check(
    names: Optional[Sequence[str]] = None,
    *,
    extra_child: Optional[str] = None,
    budget: Optional[dict] = None,
    units_from: Callable = workload.units,
    warm: Callable = workload.engine_is_warm,
    runner: Callable = batched_process_time_ms,
    isolated: bool = False,
) -> dict:
    """Judge the cheap units (or `names`) against the budget, re-running a red unit once.

    Returns `{"verdict", "red", "unmeasured", "units", "process_s", "runs"}`; `process_s` is the
    check's own CPU plus its units', `runs` the most times any one unit ran. `isolated` builds the
    units away from the real box and adds `excluded`, `session_id` and `scratch`. Never raises.
    """
    start = time.process_time()
    spent = 0.0
    runs = 1
    extra: dict = {}
    budget = load_budget() if budget is None else budget
    if isolated:
        units_from = functools.partial(units_from, isolated=True)

    def total() -> float:
        return round(time.process_time() - start + spent, 3)

    def refused(reason: str) -> dict:
        return {"verdict": "unmeasured", "red": [], "unmeasured": [], "units": {}, "reason": reason,
                "process_s": total(), "runs": runs}

    if not _IS_WINDOWS:
        return refused("not windows")
    try:
        with units_from(tuple(names or workload.CHEAP_UNITS)) as units:
            extra = dict(getattr(units, "isolation", {}))
            readings = measure_units(units, extra_child=extra_child, warm=warm, runner=runner)
            spent += sum(r.get("cpu_s", 0.0) for r in readings.values())
            for name in judge(readings, budget)["red"]:
                unit = next(u for u in units if u.name == name)
                runs = 2
                readings.update(measure_units([unit], extra_child=extra_child, warm=warm, runner=runner))
                spent += readings[name].get("cpu_s", 0.0)
    except workload.WorkloadRefusal as exc:
        return refused(f"missing {exc.piece}")
    except Exception as exc:
        return refused(type(exc).__name__)
    return {**judge(readings, budget), **extra, "units": readings, "process_s": total(), "runs": runs}


def live_sessions() -> int:
    """Session records whose process is running now."""
    records = box_load.read_sessions()
    try:
        return len(records.keys() & proc_storm.live_pids())
    except Exception:
        return len(records)


def unregistered(kinds: list, starts: int, register: Optional[dict]) -> list:
    """Kind names at or over the register's `share_floor_pct` of starts with no entry glob matching.

    A missing register leaves every kind unregistered.
    """
    if register is None:
        return [k["kind"] for k in kinds]
    floor = float(register.get("share_floor_pct", 0.0))
    globs = [g for entry in register.get("entries") or [] for g in entry.get("kinds") or []]
    return [
        k["kind"] for k in kinds
        if starts and 100.0 * k["count"] / starts >= floor
        and not any(fnmatch.fnmatchcase(k["kind"], g) for g in globs)
    ]


def load_register(path: Path = REGISTER_PATH) -> Optional[dict]:
    """The source register, or None when absent or unreadable."""
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def attributed_group(kind: str, register: Optional[dict]) -> Optional[str]:
    """Id of the first register entry with `attribute_parents: true` matching `kind`, else None."""
    for entry in (register or {}).get("entries") or []:
        if entry.get("attribute_parents") is True and any(
                fnmatch.fnmatchcase(kind, g) for g in entry.get("kinds") or []):
            return entry["id"]
    return None


def _service_cores(samples: list, window: float) -> dict:
    out = {}
    for name in _SERVICES:
        rows = [(s.get("services") or {}).get(name) or {"unmeasured": "the sample has no service reading"}
                for s in samples]
        reason = next((row["unmeasured"] for row in rows if "unmeasured" in row), None)
        out[name] = (
            {"cores": round(sum(float(row["cpu_s"]) for row in rows) / window, 3)} if reason is None
            else {"unmeasured": reason})
    return out


def _valid_cost(cost: object) -> Optional[dict]:
    if not isinstance(cost, dict):
        return None
    cpu_s, source = cost.get("cpu_s"), cost.get("source")
    if isinstance(cpu_s, bool) or not isinstance(cpu_s, (int, float)) or not 0 < cpu_s < float("inf"):
        return None
    if not isinstance(source, str) or not source:
        return None
    return {"cpu_s": cpu_s, "source": source}


def reading(samples: list, sessions: int, register: Optional[dict], cost: Optional[dict] = None) -> dict:
    """One publishable reading over `proc_storm.sample` results: kinds merged by name, no session or repo.

    `callers` is the samples' parent chains summed by group, kind and chain, largest first;
    `callers_total` is the chain-counted starts of every attributed group, 0 for one with none.

    `services` is the CPU cores each service used. `cost` is the budget's `service_cost_per_start`
    (`cpu_s`, `source`); without a valid one `estimated_with_services_pct` is None and
    `estimate_unmeasured` says why.
    """
    window = sum(s["window_s"] for s in samples)

    def weighted(key: str) -> float:
        return round(sum(s[key] * s["window_s"] for s in samples) / window, 1)

    merged: dict = {}
    for sample in samples:
        for row in sample["kinds"]:
            slot = merged.setdefault(row["kind"], [0, 0.0])
            slot[0] += row["count"]
            slot[1] += row["cpu_pct"] * sample["window_s"]
    kinds = sorted(
        ({"kind": name, "count": count, "cpu_pct": round(cpu / window, 1)} for name, (count, cpu) in merged.items()),
        key=lambda k: (k["cpu_pct"], k["count"]), reverse=True)
    totals = {
        entry["id"]: 0 for entry in (register or {}).get("entries") or []
        if entry.get("attribute_parents") is True
    }
    callers: dict = {}
    for sample in samples:
        for row in sample.get("chains") or []:
            group = attributed_group(row["kind"], register)
            if group is None:
                continue
            key = (group, row["kind"], tuple(row["chain"]))
            callers[key] = callers.get(key, 0) + row["count"]
            totals[group] += row["count"]
    starts = sum(s["starts"] for s in samples)
    short_starts = sum(s["short_lived_starts"] for s in samples)
    short_pct, busy_pct = weighted("short_lived_pct"), weighted("busy_pct")
    per_start = _valid_cost(cost)
    estimate = None
    if per_start is not None:
        estimate = round(short_pct + 100.0 * short_starts * per_start["cpu_s"] / (box_load.core_count() * window), 1)
    return {
        "services": _service_cores(samples, window),
        "estimated_with_services_pct": estimate,
        "service_cost_per_start": per_start,
        **({} if per_start is not None else
           {"estimate_unmeasured": "the budget has no valid windows.service_cost_per_start (cpu_s and source)"}),
        "window_s": round(window, 2),
        "starts": starts,
        "starts_per_s": round(starts / window, 1),
        "short_lived_starts": short_starts,
        "short_lived_starts_per_s": round(short_starts / window, 1),
        "starts_per_s_per_session": round(starts / window / sessions, 2) if sessions else None,
        "short_lived_pct": short_pct,
        "busy_pct": busy_pct,
        "short_lived_of_busy_pct": round(100.0 * short_pct / busy_pct, 1) if busy_pct else None,
        "kernel_pct": weighted("kernel_pct"),
        "unattributed_pct": weighted("unattributed_pct"),
        "probe_cpu_s": round(sum(s["probe_cpu_s"] for s in samples), 3),
        "polls": sum(s["polls"] for s in samples),
        "sessions": sessions,
        "kinds": kinds,
        "unregistered": unregistered(kinds, starts, register),
        "callers": [
            {"group": group, "kind": kind, "chain": list(chain), "count": count}
            for (group, kind, chain), count in sorted(callers.items(), key=lambda row: row[1], reverse=True)
        ],
        "callers_total": totals,
    }


def _storm(window_s: float, register: Optional[dict]) -> dict:
    def attributed(kind: str) -> bool:
        return attributed_group(kind, register) is not None

    # The CPU budget scales with the window so polling does not stop early.
    out = proc_storm.sample(
        window_s, cpu_budget_s=_SAMPLER_CPU_S_PER_3S * max(window_s, 3.0) / 3.0, kinds_max=None,
        chains=attributed, services=True)
    if out is None:
        raise RuntimeError("storm sampler returned no reading")
    return out


def _drive(units: Sequence[workload.Unit], stop: threading.Event) -> None:
    """Run the units' commands in turn until `stop`; readings are discarded."""
    while not stop.is_set():
        for unit in units:
            for command in unit.commands:
                if stop.is_set():
                    return
                run_unit(workload.Unit(unit.name, (command,)))
        stop.wait(0.05)


def _workload_arms(seconds: float, units: Sequence[workload.Unit], register: Optional[dict]) -> tuple:
    """Alternate equal control and workload windows; `(control samples, workload samples)`.

    Each workload window restarts the unit list, so a unit listed after one that outlasts the window
    is not sampled.
    """
    rounds = max(1, int(seconds // 20))
    window = seconds / rounds
    control, loaded = [], []
    for _ in range(rounds):
        control.append(_storm(window, register))
        stop = threading.Event()
        driver = threading.Thread(target=_drive, args=(units, stop), daemon=True)
        driver.start()
        try:
            loaded.append(_storm(window, register))
        finally:
            stop.set()
            driver.join()  # a unit still running would land in the next control window
    return control, loaded


def meter(seconds: float, *, with_workload: bool, with_units: bool, extra_child: Optional[str]) -> dict:
    """The reading the CLI prints. Raises when the storm or the workload cannot be measured.

    `meter_cpu_s` is this process's whole CPU, imports included; `meter_cpu_s_per_min` is that over
    the sampled time, both arms with `with_workload`.
    """
    register = load_register()
    budget = load_budget()
    cost = ((budget or {}).get("windows") or {}).get("service_cost_per_start")

    def with_own_cpu(out: dict) -> dict:
        sampled = out["window_s"] + out.get("control", {}).get("window_s", 0.0)
        cpu_s = time.process_time()
        out["meter_cpu_s"] = round(cpu_s, 3)
        out["meter_cpu_s_per_min"] = round(60.0 * cpu_s / sampled, 3)
        return out

    if not (with_workload or with_units):
        return with_own_cpu(reading([_storm(seconds, register)], live_sessions(), register, cost))
    with workload.units() as units:
        if with_workload:
            runnable = units if workload.engine_is_warm() else [u for u in units if not u.needs_warm]
            control, loaded = _workload_arms(seconds, runnable, register)
            sessions = live_sessions()
            out = reading(loaded, sessions, register, cost)
            out["control"] = reading(control, sessions, register, cost)
            out["delta"] = {
                key: None if out[key] is None or out["control"][key] is None
                else round(out[key] - out["control"][key], 2)
                for key in _DELTA_KEYS
            }
        else:
            out = reading([_storm(seconds, register)], live_sessions(), register, cost)
        out["units"] = measure_units(units, extra_child=extra_child)
    out.update(judge(out["units"], budget))
    return with_own_cpu(out)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--workload", action="store_true", help="run the units while sampling; implies --units")
    parser.add_argument("--units", action="store_true", help="count each unit in a job object")
    parser.add_argument("--check", action="store_true", help="cheap units against the budget only")
    parser.add_argument("--isolated", action="store_true", help="with --check: units write no real state")
    parser.add_argument("--extra-child", choices=workload.UNIT_NAMES, help="that unit starts one more process")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.check and args.extra_child and args.extra_child not in workload.CHEAP_UNITS:
        parser.error(f"--check runs only {', '.join(workload.CHEAP_UNITS)}")

    if args.check:
        result = check(extra_child=args.extra_child, isolated=args.isolated)
        code = _EXIT[result["verdict"]]
    elif not _IS_WINDOWS:
        result, code = {"verdict": "unmeasured", "reason": "not windows"}, 3
    else:
        try:
            result = meter(
                args.seconds, with_workload=args.workload,
                with_units=args.units or args.extra_child is not None, extra_child=args.extra_child)
            code = 0
        except workload.WorkloadRefusal as exc:
            result, code = {"verdict": "unmeasured", "reason": f"missing {exc.piece}"}, 3
        except Exception as exc:
            result, code = {"verdict": "unmeasured", "reason": type(exc).__name__}, 3

    text = json.dumps(result)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8", newline="\n")
    print(text)
    return code


if __name__ == "__main__":
    declare_benchmark_origin()
    sys.exit(main())
