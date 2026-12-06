"""Hook ops through the installed door while engine-ask submits run concurrently: process time, dispatch wait, fail-open.

Fires `--submits` concurrent dry engine-ask submits (a Workflow call the hook refuses before it emits, so no run is minted;
cwd is a scratch dir) through the installed `hook-run` door, and while they run invokes `hooks.taskstop_launch_recorder`,
`hooks.guard_editor_python_direct` and `hooks.preuse_bash_dispatch` through the same door, `--rounds` times each. Per op it
prints process ms (door CPU where the OS reports it, plus the server-side op CPU from the engine's request telemetry),
dispatch wait ms (server-side `end_ts - enqueue_ts` minus CPU, from the same telemetry), the reply code, and every
`door-fail-open.log` row appended in the window.

Trap: a hook parked on a pool-result wait burns near-zero CPU, so process ms alone cannot catch it; the dispatch-wait column
does. A hook op with no telemetry row in the window has an unmeasured wait and fails the run, never passes it.

The op names, hook payloads, fixture and bar are `hook_ops_process_time`'s; the door spawn, door CPU and installed-door
lookup are `submit_ask_hook_to_reply_legs`'s.

Exit 0 only when every hook op answered, stayed under `PROCESS_BUDGET_MS` and `WAIT_BUDGET_MS`, returned no -32004 and no
new fail-open row appeared; 2 otherwise; 3 when no installed door exists.

Usage: python -m coordinator_core.benchmarks.hook_ops_under_submit_load [--submits N] [--rounds N] [--door PATH] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.benchmarks.hook_ops_process_time import (
    BAR_MS,
    OP_GUARD_EDITOR,
    OP_PREUSE_BASH,
    OP_TASKSTOP,
    _build_fixture,
    _payloads,
    _write_route_table,
)
from coordinator_core.benchmarks.submit_ask_hook_to_reply_legs import (
    _WATCHDOG_S,
    _door_call,
    _door_cpu_ms,
    installed_door,
)
from coordinator_core.win_portability import no_console_creationflags

BENCH_OPS = (OP_TASKSTOP, OP_GUARD_EDITOR, OP_PREUSE_BASH)
PROCESS_BUDGET_MS = BAR_MS
WAIT_BUDGET_MS = 500.0
DEFAULT_SUBMITS = 8
DEFAULT_ROUNDS = 5
FLUSH_SETTLE_SECS = 4.0
INDETERMINATE_CODE = "-32004"
FAIL_OPEN_MARKERS = ("guard not evaluated", "guard did not run")


def fail_open_log_path() -> Path:
    """`<settings home>/state/door-fail-open.log`, resolved through the settings-home key and the door's own log name."""
    from coordinator_core._settings_home import settings_home
    from coordinator_core.warm.hook_http import FAILURE_LOG_NAME

    return settings_home() / "state" / FAILURE_LOG_NAME


def log_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def lines_since(path: Path, offset: int) -> List[str]:
    """Lines appended to `path` after byte `offset`; empty when the file is absent."""
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def dry_submit_payload(cwd: Path, n: int) -> Dict[str, Any]:
    """A Workflow submission the hook refuses on an unknown `args` key before it emits: it mints no run."""
    return {
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "session_id": "hook-ops-under-submit-load",
        "cwd": str(cwd), "tool_use_id": f"toolu_dry_submit_{n}",
        "tool_input": {"name": "coordinator:engine-ask",
                       "args": {"ask": "benchmark dry submit", "bench_dry_refuse": True}},
    }


def reply_code(stdout: str, returncode: int) -> str:
    """`-32004` for the over-budget indeterminate answer, `fail_open` for the door's engine-failure allow, `empty` for
    no stdout, else `ok`."""
    if INDETERMINATE_CODE in stdout:
        return INDETERMINATE_CODE
    if any(m in stdout for m in FAIL_OPEN_MARKERS):
        return "fail_open"
    if not stdout.strip() or returncode != 0:
        return "empty"
    return "ok"


def op_call(door: Path, op: str, payload: Dict[str, Any], cwd: Path) -> Dict[str, Any]:
    """One hook-mode call of `op` through the door: wall ms, door CPU ms, reply code, stdout."""
    env = {"COORDINATOR_AGENT_TYPE_HOST": "coordinator", **os.environ, "COORDINATOR_DOOR_STDIN_MODE": "hook"}
    started = time.monotonic()
    proc = subprocess.Popen(
        [str(door), op], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=env, cwd=str(cwd), **no_console_creationflags(),
    )
    watchdog = threading.Timer(_WATCHDOG_S, proc.kill)
    watchdog.start()
    try:
        out = proc.communicate(json.dumps(payload).encode("utf-8"))[0]
    finally:
        watchdog.cancel()
    text = out.decode("utf-8", "replace")
    return {"op": op, "wall_ms": (time.monotonic() - started) * 1000.0, "door_cpu_ms": _door_cpu_ms(proc),
            "code": reply_code(text, proc.returncode), "stdout": text}


def request_telemetry_rows(offset: int) -> List[Dict[str, Any]]:
    """Request-telemetry rows the engine flushed after byte `offset` of its request-telemetry file."""
    from coordinator_core.warm.telemetry import request_telemetry_path

    rows: List[Dict[str, Any]] = []
    for line in lines_since(request_telemetry_path(), offset):
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def telemetry_size() -> int:
    from coordinator_core.warm.telemetry import request_telemetry_path

    return log_size(request_telemetry_path())


def dispatch_wait_ms(row: Dict[str, Any]) -> Optional[float]:
    """Server-side time the request spent not computing: `end_ts - enqueue_ts` less its CPU, ms; None without the stamps."""
    enq, end = row.get("enqueue_ts"), row.get("end_ts")
    if enq is None or end is None:
        return None
    return max(0.0, (end - enq) * 1000.0 - float(row.get("cpu_ms") or 0.0))


def summarise(calls: List[Dict[str, Any]], telemetry: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per bench op: calls, median process ms (door CPU + server CPU), worst dispatch wait, reply codes."""
    out = []
    for op in BENCH_OPS:
        mine = [c for c in calls if c["op"] == op]
        trows = [r for r in telemetry if r.get("op") == op]
        waits = [w for w in (dispatch_wait_ms(r) for r in trows) if w is not None]
        server_cpu = [float(r["cpu_ms"]) for r in trows if r.get("cpu_ms") is not None]
        door_cpu = [c["door_cpu_ms"] for c in mine if c["door_cpu_ms"] is not None]
        process = None
        if server_cpu or door_cpu:
            process = round((statistics.median(server_cpu) if server_cpu else 0.0)
                            + (statistics.median(door_cpu) if door_cpu else 0.0), 1)
        codes: Dict[str, int] = {}
        for c in mine:
            codes[c["code"]] = codes.get(c["code"], 0) + 1
        out.append({
            "op": op, "calls": len(mine), "process_ms": process,
            "dispatch_wait_ms": round(max(waits), 1) if waits else None,
            "wall_ms_max": round(max((c["wall_ms"] for c in mine), default=0.0), 1),
            "codes": codes, "telemetry_rows": len(trows),
        })
    return out


def verdict(rows: List[Dict[str, Any]], fail_open_lines: List[str]) -> List[str]:
    """The reasons the run is red; an empty list is green."""
    reasons: List[str] = []
    for r in rows:
        op = r["op"]
        if r["calls"] == 0:
            reasons.append(f"{op}: no call made")
        for code, n in r["codes"].items():
            if code != "ok":
                reasons.append(f"{op}: {n} call(s) replied {code}")
        if r["process_ms"] is not None and r["process_ms"] >= PROCESS_BUDGET_MS:
            reasons.append(f"{op}: process {r['process_ms']}ms >= {PROCESS_BUDGET_MS:.0f}ms")
        if r["dispatch_wait_ms"] is None:
            reasons.append(f"{op}: dispatch wait unmeasured (no engine telemetry row in the window)")
        elif r["dispatch_wait_ms"] >= WAIT_BUDGET_MS:
            reasons.append(f"{op}: dispatch wait {r['dispatch_wait_ms']}ms >= {WAIT_BUDGET_MS:.0f}ms")
    if fail_open_lines:
        reasons.append(f"{len(fail_open_lines)} new door-fail-open.log row(s)")
    return reasons


def _submit_loop(door: Path, cwd: Path, stop: threading.Event, counter: List[int], done: List[int]) -> None:
    env = dict(os.environ)
    while not stop.is_set():
        counter[0] += 1
        try:
            _door_call(door, env, cwd, dry_submit_payload(cwd, counter[0]))
        except Exception:  # noqa: BLE001 -- a failed submit is load that did not land; the hook rows are the verdict
            pass
        done[0] += 1


def run(door: Path, submits: int = DEFAULT_SUBMITS, rounds: int = DEFAULT_ROUNDS) -> Dict[str, Any]:
    """Submit load on, `rounds` rounds of the three hook ops, then the telemetry and fail-open deltas."""
    from coordinator_core.temp_layout import managed_temp_dir

    log = fail_open_log_path()
    log_before, tele_before = log_size(log), telemetry_size()
    calls: List[Dict[str, Any]] = []
    stop = threading.Event()
    counter, done = [0], [0]
    with managed_temp_dir(prefix="hook-ops-submit-load-") as td:
        root = Path(td).resolve() / "repo"
        root.mkdir()
        fx = _build_fixture(root)
        _write_route_table(root)
        payloads = _payloads(fx)
        threads = [threading.Thread(target=_submit_loop, args=(door, root, stop, counter, done), daemon=True)
                   for _ in range(submits)]
        for t in threads:
            t.start()
        try:
            time.sleep(0.5)
            for _ in range(rounds):
                for op in BENCH_OPS:
                    calls.append(op_call(door, op, payloads[op], root))
        finally:
            stop.set()
            for t in threads:
                t.join(timeout=_WATCHDOG_S)
    time.sleep(FLUSH_SETTLE_SECS)
    fail_open = lines_since(log, log_before)
    rows = summarise(calls, request_telemetry_rows(tele_before))
    return {"door": str(door), "submits": submits, "rounds": rounds, "submits_fired": counter[0],
            "process_budget_ms": PROCESS_BUDGET_MS, "wait_budget_ms": WAIT_BUDGET_MS,
            "ops": rows, "fail_open_log": str(log), "fail_open_rows": fail_open,
            "reasons": verdict(rows, fail_open)}


def format_report(result: Dict[str, Any]) -> str:
    lines = [
        f"door={result['door']} submits={result['submits']} (fired {result['submits_fired']}) rounds={result['rounds']} "
        f"process_budget={result['process_budget_ms']:.0f}ms wait_budget={result['wait_budget_ms']:.0f}ms",
        "%-34s %6s %11s %16s %12s %s" % ("op", "calls", "process_ms", "dispatch_wait_ms", "wall_max_ms", "codes"),
    ]
    for r in result["ops"]:
        lines.append("%-34s %6d %11s %16s %12.1f %s" % (
            r["op"], r["calls"], r["process_ms"], r["dispatch_wait_ms"], r["wall_ms_max"], json.dumps(r["codes"])))
    lines.append(f"new {result['fail_open_log']} rows: {len(result['fail_open_rows'])}")
    lines.extend(f"  {row}" for row in result["fail_open_rows"])
    lines.append("RED: " + "; ".join(result["reasons"]) if result["reasons"] else "GREEN")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--submits", type=int, default=DEFAULT_SUBMITS)
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    parser.add_argument("--door", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    door = args.door or installed_door()
    if door is None:
        print("no installed hook-run door under the settings home", file=sys.stderr)
        return 3
    result = run(door, submits=args.submits, rounds=args.rounds)
    print(json.dumps(result, indent=2) if args.json else format_report(result))
    return 2 if result["reasons"] else 0


if __name__ == "__main__":
    sys.exit(main())
