#!/usr/bin/env python3
"""
coordinator.bin.measure-hot-op-process-time -- falsifier for "hot ops answer in under 500ms".

Invokes `groupem.fleet_capacity` and every registered guard op through the door
(`coordinator-invoke.py <op> '{}'`, default params), one child at a time, and prints one row per op:
process CPU ms of the door child, spawn count (descendants seen while it ran), server-side dispatch
wait ms, rc. A final stamp row compares the engine sha a stall dump stamps
(`resolve_engine_source_head().engine_head`, the value `server.py` hands `_arm_stall_dump`'s breadcrumb
as `server_sha`) with the latest publish source-head (`dest_refresh._SOURCE_HEAD_STAMP` / the
publish trailers) read from the engine checkout's own history.

Exit 0 only when every op row is under `--limit-ms` on process time AND dispatch wait, no op answered
`warm dispatch indeterminate`, and the stamp row matches; exit 1 otherwise.

Guard ops come from the op registry (`ipc._REGISTRY`) filtered by the warm server's hook-lane prefixes
plus the guard name shapes; never a hand list.

Traps:
  - A guard op parked in a pool-result wait burns near-zero CPU, so process time alone reads it fast.
    Each row therefore also carries `wait_ms`: the server's own `queue_wait_ms` from
    `request-telemetry.jsonl` when the request was flushed there, else the door child's off-CPU time
    (wall minus CPU). The row fails on either figure.
  - Windows: only the door child's own CPU is counted (no `resource`); POSIX counts it with its
    waited-for descendants. Spawn count needs psutil and reads `None` without it.

Usage:
    python coordinator/bin/measure-hot-op-process-time.py
    python coordinator/bin/measure-hot-op-process-time.py --json --limit-ms 500
    python coordinator/bin/measure-hot-op-process-time.py --ops groupem.fleet_capacity
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence

_ENGINE_ROOT = Path(__file__).resolve().parents[2]
_BIN_DIR = Path(__file__).resolve().parent
_DOOR = _BIN_DIR / "coordinator-invoke.py"

FLEET_CAPACITY_OP = "groupem.fleet_capacity"
LIMIT_MS = 500.0
OP_TIMEOUT_S = 60.0
_POLL_S = 0.005
_GUARD_NAME_PREFIXES = ("hooks.guard_", "hooks.preuse_", "warm_guard.", "bash_guards.")
_INDETERMINATE_MARKER = "warm dispatch indeterminate"
_PUBLISH_SCAN_COMMITS = 64


@dataclass
class OpRow:
    """One op's measurement. `process_ms` is door-child CPU; `wait_ms` is dispatch wait
    (`wait_source` names where it came from); `spawn_count` is None when psutil is absent."""

    op: str
    rc: Optional[int]
    process_ms: Optional[float]
    wall_ms: float
    wait_ms: Optional[float]
    wait_source: str
    spawn_count: Optional[int]
    indeterminate: bool
    timed_out: bool
    failures: List[str]

    @property
    def ok(self) -> bool:
        return not self.failures


@dataclass
class StampRow:
    """Engine sha a stall dump would stamp vs the latest publish source-head."""

    engine_sha: Optional[str]
    publish_source_head: Optional[str]
    match: bool


def _bootstrap_paths() -> None:
    for path in (_ENGINE_ROOT, _ENGINE_ROOT / "coordinator" / "lib"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def is_guard_op(name: str, hook_lane_prefixes: Sequence[str]) -> bool:
    """True for a registered op the warm server treats as hook-class AND that is a guard by name."""
    return name.startswith(tuple(hook_lane_prefixes)) and name.startswith(_GUARD_NAME_PREFIXES)


def enumerate_ops() -> List[str]:
    """`groupem.fleet_capacity` first, then every registered guard op, sorted. Reads the live
    registry after the eager op import; the hook-lane prefixes come from the warm server itself."""
    _bootstrap_paths()
    import coordinator_core.ops as ops_pkg
    from coordinator_core import ipc
    from coordinator_core.warm import server

    ops_pkg._eager_import_all()
    prefixes = server._HOOK_LANE_PREFIXES
    guards = sorted(n for n in ipc._REGISTRY if is_guard_op(n, prefixes))
    return [FLEET_CAPACITY_OP, *guards]


def shas_match(a: Optional[str], b: Optional[str]) -> bool:
    """Prefix-equal on at least 7 hex digits; either side None never matches."""
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return n >= 7 and a[:n].lower() == b[:n].lower()


def read_publish_source_head(root: Path, limit: int = _PUBLISH_SCAN_COMMITS) -> Optional[str]:
    """Latest publish source-head in `root`'s first-parent history, spawn-free: the publish trailers
    first, else the subject's `[source-head <sha>]` stamp."""
    _bootstrap_paths()
    from coordinator_core.git.git_state import head_sha, published_stamp, read_commit
    from percolate.dest_refresh import _SOURCE_HEAD_STAMP

    sha = head_sha(root)
    for _ in range(limit):
        if not sha:
            return None
        info = read_commit(root, sha)
        if info is None:
            return None
        stamp = published_stamp(info.message)
        if stamp is not None:
            return stamp.source_head
        match = _SOURCE_HEAD_STAMP.search(info.message.split("\n", 1)[0])
        if match is not None:
            return match.group(1)
        sha = info.parents[0] if info.parents else None
    return None


def measure_stamp(root: Path = _ENGINE_ROOT) -> StampRow:
    """The stamp row for the engine checkout at `root`."""
    _bootstrap_paths()
    from coordinator_core.engine_version import resolve_engine_source_head

    engine_sha = resolve_engine_source_head(root).engine_head
    published = read_publish_source_head(root)
    return StampRow(
        engine_sha=engine_sha,
        publish_source_head=published,
        match=shas_match(engine_sha, published),
    )


def classify_row(
    process_ms: Optional[float],
    wait_ms: Optional[float],
    rc: Optional[int],
    indeterminate: bool,
    timed_out: bool,
    limit_ms: float,
) -> List[str]:
    """Failure reasons for one op row; empty means the row passes."""
    failures: List[str] = []
    if timed_out:
        failures.append("timed-out")
    if indeterminate:
        failures.append("warm-dispatch-indeterminate")
    if rc not in (0, None) and not timed_out and not indeterminate:
        failures.append(f"rc={rc}")
    if process_ms is not None and process_ms >= limit_ms:
        failures.append(f"process-time>={limit_ms:g}ms")
    if wait_ms is not None and wait_ms >= limit_ms:
        failures.append(f"dispatch-wait>={limit_ms:g}ms")
    return failures


def read_queue_wait_ms(op: str, since_ts: float, telemetry_path: Optional[Path] = None) -> Optional[float]:
    """The server's `queue_wait_ms` for the newest flushed request of `op` ending at or after
    `since_ts`; None when no such row was flushed (a fast request is never flushed on its own)."""
    try:
        if telemetry_path is None:
            _bootstrap_paths()
            from coordinator_core.warm import telemetry

            telemetry_path = telemetry.request_telemetry_path()
        text = Path(telemetry_path).read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 -- absent or unreadable telemetry is "unknown", not a failure
        return None
    found: Optional[float] = None
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("op") != op or row.get("end_ts", 0) < since_ts:
            continue
        wait = row.get("queue_wait_ms")
        if isinstance(wait, (int, float)):
            found = float(wait)
    return found


def _children_cpu_ms_posix() -> float:
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) * 1000.0


def _process_cpu_ms_windows(proc: "subprocess.Popen") -> Optional[float]:
    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    created, exited, kernel, user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    ok = ctypes.windll.kernel32.GetProcessTimes(  # type: ignore[attr-defined]
        wintypes.HANDLE(int(proc._handle)),  # type: ignore[attr-defined]
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    )
    if not ok:
        return None
    ticks = lambda ft: (ft.hi << 32) | ft.lo  # noqa: E731 -- 100ns units
    return (ticks(kernel) + ticks(user)) / 10_000.0


def _descendant_pids(pid: int) -> set:
    try:
        import psutil

        return {c.pid for c in psutil.Process(pid).children(recursive=True)}
    except Exception:  # noqa: BLE001 -- psutil absent or the child already gone
        return set()


def run_door(op: str, timeout_s: float = OP_TIMEOUT_S, python: Optional[str] = None) -> dict:
    """Run `coordinator-invoke.py <op> '{}'` once. Returns rc, cpu_ms, wall_ms, spawn_count, output, timed_out."""
    argv = [python or sys.executable, str(_DOOR), op, "{}"]
    _bootstrap_paths()
    from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn, register_spawn, release_spawn

    admission = admit_before_spawn("measure-hot-op-door", 0.5)
    if not admission.admitted:
        return {"rc": None, "cpu_ms": None, "wall_ms": 0.0, "spawn_count": None,
                "output": f"not admitted: {admission.reason}", "timed_out": False}
    posix = os.name != "nt"
    before = _children_cpu_ms_posix() if posix else 0.0
    kwargs: dict = {}
    if not posix:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    seen: set = set()
    timed_out = False
    with tempfile.TemporaryFile() as out:
        started = time.perf_counter()
        proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kwargs)
        register_spawn(admission.key, admission.peak_gib, proc.pid)
        while proc.poll() is None:
            seen |= _descendant_pids(proc.pid)
            if time.perf_counter() - started > timeout_s:
                timed_out = True
                proc.kill()
                proc.wait()
                break
            time.sleep(_POLL_S)
        release_spawn(admission.key, proc.pid)
        wall_ms = (time.perf_counter() - started) * 1000.0
        cpu_ms = _children_cpu_ms_posix() - before if posix else _process_cpu_ms_windows(proc)
        out.seek(0)
        output = out.read().decode("utf-8", errors="replace")
    try:
        import psutil  # noqa: F401

        spawn_count: Optional[int] = len(seen)
    except ImportError:
        spawn_count = None
    return {
        "rc": None if timed_out else proc.returncode,
        "cpu_ms": cpu_ms,
        "wall_ms": wall_ms,
        "spawn_count": spawn_count,
        "output": output,
        "timed_out": timed_out,
    }


def measure_op(
    op: str,
    limit_ms: float = LIMIT_MS,
    runner: Callable[..., dict] = run_door,
    wait_reader: Callable[[str, float], Optional[float]] = read_queue_wait_ms,
) -> OpRow:
    """One op through the door: process time, spawn count and dispatch wait, with the verdict."""
    since = time.time() - 1.0
    result = runner(op)
    cpu_ms = result["cpu_ms"]
    wall_ms = result["wall_ms"]
    wait_ms = wait_reader(op, since)
    source = "server-telemetry"
    if wait_ms is None and cpu_ms is not None:
        wait_ms, source = max(0.0, wall_ms - cpu_ms), "off-cpu"
    elif wait_ms is None:
        source = "unknown"
    indeterminate = _INDETERMINATE_MARKER in result["output"].lower()
    failures = classify_row(cpu_ms, wait_ms, result["rc"], indeterminate, result["timed_out"], limit_ms)
    return OpRow(
        op=op,
        rc=result["rc"],
        process_ms=None if cpu_ms is None else round(cpu_ms, 1),
        wall_ms=round(wall_ms, 1),
        wait_ms=None if wait_ms is None else round(wait_ms, 1),
        wait_source=source,
        spawn_count=result["spawn_count"],
        indeterminate=indeterminate,
        timed_out=result["timed_out"],
        failures=failures,
    )


def render(rows: Iterable[OpRow], stamp: StampRow, limit_ms: float) -> str:
    lines = [f"{'op':58} {'proc_ms':>8} {'wait_ms':>8} {'wall_ms':>8} {'spawns':>6} {'rc':>4}  verdict"]
    for r in rows:
        verdict = "ok" if r.ok else "FAIL " + ",".join(r.failures)
        lines.append(
            f"{r.op:58} {_fmt(r.process_ms):>8} {_fmt(r.wait_ms):>8} {r.wall_ms:>8.1f} "
            f"{_fmt(r.spawn_count):>6} {_fmt(r.rc):>4}  {verdict}"
        )
    lines.append(
        f"stamp: engine_sha={stamp.engine_sha} publish_source_head={stamp.publish_source_head} "
        f"-> {'match' if stamp.match else 'MISMATCH'}  (limit {limit_ms:g}ms)"
    )
    return "\n".join(lines)


def _fmt(value: object) -> str:
    return "n/a" if value is None else (f"{value:.1f}" if isinstance(value, float) else str(value))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--limit-ms", type=float, default=LIMIT_MS)
    parser.add_argument("--ops", nargs="*", help="measure only these ops (default: fleet_capacity + every guard op)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    ops = list(args.ops) if args.ops else enumerate_ops()
    rows = [measure_op(op, args.limit_ms) for op in ops]
    stamp = measure_stamp()
    if args.json:
        print(json.dumps({"rows": [asdict(r) for r in rows], "stamp": asdict(stamp), "limit_ms": args.limit_ms}))
    else:
        print(render(rows, stamp, args.limit_ms))
    return 0 if all(r.ok for r in rows) and stamp.match else 1


if __name__ == "__main__":
    sys.exit(main())
