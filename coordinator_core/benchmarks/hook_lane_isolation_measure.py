"""Hook-lane isolation falsifier: `warm_guard.evaluate` process time (axis A) and lane delay (axis B).

Run as `python -m coordinator_core.benchmarks.hook_lane_isolation_measure [--check] [--live]`.

Axis A calls `warm_guard_evaluate._warm_guard_evaluate` in-process over a pinned Bash payload set in
a tmp git repo (warm-up 3, then N) and reports process-CPU p50/p95 (`time.process_time`, every
thread of this process; a spawned child's CPU is not in it) plus the guard legs ranked by thread CPU
from `leg_attribution` (one traced pass of the same chain).

Axis B builds a `_ServerContext` shaped like `test_long_op_lane_keeps_dispatch_pool_free.py`, holds
every connection worker with sleeping long-op and dispatch ops, admits one `warm_guard.evaluate`
frame and reports its queue wait (`start_ts - enqueue_ts` of the telemetry row) and the lane it ran on.

`--live` dials the installed engine through the door for axis A and reads `process_ms` from the
op-latency rows (`warm_saturation_measure` reader), and reads lane and queue wait of
`warm_guard.evaluate` rows from the engine's request-telemetry file. `_guard_pool_applies` and the
guard-pool overdue set live in the engine process; the lane counts name which lane served each call.

`--check` exits 1 unless axis A p50 and axis B queue wait are both under `BAR_MS`.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from collections.abc import Generator
from typing import Any

BAR_MS = 50.0
WARMUP = 3
DEFAULT_N = 50
GUARD_OP = "warm_guard.evaluate"
HOLD_LONG_OP = "review.reverify"
HOLD_DISPATCH_OP = "dispatch.ask_stage"

PAYLOAD_COMMANDS: dict[str, str] = {
    "git_status": "git status",
    "git_commit": "git commit -m measure",
    "rg": "rg needle src",
    "pytest": "python -m pytest tests/test_x.py",
    "write_redirect": "echo hello > out.txt",
}


def _no_console() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    v = sorted(vals)
    return round(v[min(len(v) - 1, int(q * len(v)))], 2)


def build_payload(command: str, cwd: str) -> dict[str, Any]:
    """The per-call payload `hook_http.payload_from_event` hands the op for one Bash PreToolUse event."""
    return {
        "session_id": "hook-lane-isolation-measure",
        "cwd": cwd,
        "hook_event_name": "PreToolUse",
        "permission_mode": "default",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "env": {},
        "plugin_root": None,
    }


@contextlib.contextmanager
def _fixture_parent(prefix: str) -> Generator[Path]:
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    parent = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix=prefix)
    try:
        yield parent
    finally:
        rmtree_or_raise(parent, label=prefix.rstrip("-"))


def make_tmp_repo(parent: Path) -> Path:
    """An initialised git repo under `parent` holding a `src/` dir and a `tests/` dir."""
    repo = parent / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "a.py").write_text("needle = 1\n", encoding="utf-8")
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q", str(repo)], check=True, capture_output=True, creationflags=_no_console()
    )
    return repo


def _legs_pass(payloads: dict[str, dict], policy_file_for, resolution_class) -> dict[str, dict]:
    """One traced pass per payload: the leg collector rows, aggregated across payloads by leg name."""
    from coordinator_core.bash_guards import leg_attribution
    from coordinator_core.bash_guards.dispatch import evaluate_payload_json

    agg: dict[str, list[float]] = {}
    for payload in payloads.values():
        raw = json.dumps(payload)
        token = leg_attribution.begin()
        try:
            evaluate_payload_json(raw, policy_file=policy_file_for(payload), resolution_class=resolution_class)
            rows = leg_attribution.summary(top=1 << 20, floor_ms=0.0) or []
        finally:
            leg_attribution.end(token)
        for r in rows:
            a = agg.setdefault(r["name"], [0.0, 0.0, 0])
            a[0] += r["cpu_ms"]
            a[1] += r["wall_ms"]
            a[2] += 1
    return {k: {"cpu_ms_total": round(v[0], 1), "wall_ms_total": round(v[1], 1), "calls": v[2]} for k, v in agg.items()}


def measure_axis_a(n: int = DEFAULT_N, warmup: int = WARMUP) -> dict[str, Any]:
    """In-process process-CPU of `_warm_guard_evaluate` over the pinned payload set; see module docstring."""
    from coordinator_core.ops import warm_guard_evaluate as wge

    with _fixture_parent("hook-lane-isolation-") as tmp:
        repo = make_tmp_repo(tmp)
        payloads = {name: build_payload(cmd, str(repo)) for name, cmd in PAYLOAD_COMMANDS.items()}

        async def _drive() -> dict[str, dict[str, list[float]]]:
            out: dict[str, dict[str, list[float]]] = {}
            for name, payload in payloads.items():
                for _ in range(warmup):
                    await wge._warm_guard_evaluate({"payload": payload})
                cpu: list[float] = []
                wall: list[float] = []
                for _ in range(n):
                    c0, w0 = time.process_time(), time.perf_counter()
                    await wge._warm_guard_evaluate({"payload": payload})
                    cpu.append((time.process_time() - c0) * 1000.0)
                    wall.append((time.perf_counter() - w0) * 1000.0)
                out[name] = {"cpu": cpu, "wall": wall}
            return out

        samples = asyncio.run(_drive())
        legs = _legs_pass(payloads, wge._policy_file_for, wge._engine_resolution_class())

    all_cpu = [v for s in samples.values() for v in s["cpu"]]
    top = sorted(legs.items(), key=lambda kv: -kv[1]["cpu_ms_total"])[:10]
    return {
        "n_per_payload": n,
        "warmup": warmup,
        "process_ms": {"p50": _pct(all_cpu, 0.5), "p95": _pct(all_cpu, 0.95), "mean": round(statistics.fmean(all_cpu), 2)},
        "per_payload": {
            name: {
                "process_ms_p50": _pct(s["cpu"], 0.5),
                "process_ms_p95": _pct(s["cpu"], 0.95),
                "wall_ms_p50_secondary": _pct(s["wall"], 0.5),
            }
            for name, s in samples.items()
        },
        "top_legs_by_cpu": [{"leg": k, **v} for k, v in top],
        "note": "process_time counts every thread of this process; a child process's CPU is not in it",
    }


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


class _FakeIO:
    def __init__(self, method: str, request_id: int) -> None:
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}, "_engine_token": "t"}
        self._lines = [(json.dumps(frame) + "\n").encode("utf-8")]
        self.written: list = []

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def _wait(predicate, secs: float) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


@contextlib.contextmanager
def _patched(obj: Any, name: str, value: Any) -> Generator[None]:
    sentinel = object()
    prior = obj.__dict__.get(name, sentinel)
    setattr(obj, name, value)
    try:
        yield
    finally:
        if prior is sentinel:
            delattr(obj, name)
        else:
            setattr(obj, name, prior)


def measure_axis_b(hold_secs: float = 2.0) -> dict[str, Any]:
    """Queue wait of one `warm_guard.evaluate` frame admitted while every connection worker is held.

    Every long-op worker is held by a sleeping `review.reverify`, every other connection worker by a
    sleeping `dispatch.ask_stage`; the guard frame's own body returns at once, so its
    `start_ts - enqueue_ts` is lane delay only.
    """
    import concurrent.futures

    from coordinator_core import _engine_landing
    from coordinator_core.warm import server, telemetry

    release = threading.Event()

    def _body(msg: dict, caller: Any) -> dict:
        if msg["method"] in (HOLD_LONG_OP, HOLD_DISPATCH_OP) and msg["id"] < server.WORKER_POOL_SIZE:
            release.wait(hold_secs)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": msg["method"]}}

    with tempfile.TemporaryDirectory(prefix="hook-lane-isolation-b-") as tmp:
        root = Path(tmp)
        with contextlib.ExitStack() as stack:
            stack.enter_context(_patched(_engine_landing, "_import_identity", None))
            stack.enter_context(_patched(server, "_pool_dispatch_worker_body", _body))
            stack.enter_context(_patched(server, "_journal_landed", lambda *_a, **_k: None))
            stack.enter_context(_patched(telemetry, "flush_requests", lambda *_a, **_k: None))
            telemetry._REQUESTS.clear()
            ctx = server._ServerContext(
                name="pipe-lane-b", sid="sid-lane-b", version_state=_VersionState(), engine_root=root  # type: ignore
            )
            ctx._claim_dir = root / "claims"
            ctx._claim_dir.mkdir()
            dispatch_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=server.WORKER_POOL_SIZE + server._LIGHT_RESERVE_WORKERS
            )
            long_workers = server._long_op_pool_workers()
            long_pool = concurrent.futures.ThreadPoolExecutor(max_workers=long_workers)
            ctx._dispatch_pool = dispatch_pool  # type: ignore  # thread-backed stand-in, as the lane tests inject
            ctx._long_op_pool = long_pool  # type: ignore  # thread-backed stand-in, as the lane tests inject
            ctx._start_worker_pool(pool_size=server.WORKER_POOL_SIZE)
            result: dict[str, Any] = {"hold_secs": hold_secs, "held_long_op": long_workers}
            try:
                for i in range(server.WORKER_POOL_SIZE):
                    op = HOLD_LONG_OP if i < long_workers else HOLD_DISPATCH_OP
                    ctx._enqueue_connection(_FakeIO(op, i), admitted=False)
                held = _wait(lambda: ctx._busy_workers() == server.WORKER_POOL_SIZE, 10.0)
                result["all_workers_held"] = held
                guard_io = _FakeIO(GUARD_OP, 10_000)
                ctx._enqueue_connection(guard_io, admitted=False)
                _wait(lambda: bool(guard_io.written), hold_secs + 3.0)
                release.set()
                _wait(lambda: any(r.get("op") == GUARD_OP for r in telemetry.request_samples()), 5.0)
                rows = [r for r in telemetry.request_samples() if r.get("op") == GUARD_OP]
                if rows and rows[-1].get("enqueue_ts") is not None:
                    row = rows[-1]
                    result.update(
                        queue_wait_ms=round((row["start_ts"] - row["enqueue_ts"]) * 1000.0, 2),
                        lane=row.get("lane"),
                        outcome=row.get("outcome"),
                    )
                else:
                    result.update(queue_wait_ms=None, lane=None, outcome="no telemetry row")
            finally:
                release.set()
                _wait(lambda: ctx._busy_workers() == 0 and ctx.drain_outstanding() == 0, 10.0)
                dispatch_pool.shutdown(wait=True, cancel_futures=True)
                long_pool.shutdown(wait=True, cancel_futures=True)
                telemetry._REQUESTS.clear()
    return result


def _read_request_rows(cutoff: float, engine_root: Path | None) -> list[dict]:
    from coordinator_core.warm import telemetry

    rows: list[dict] = []
    try:
        path = telemetry.request_telemetry_path(engine_root)
        with path.open("rb") as fh:
            for line in fh.readlines()[-20000:]:
                if GUARD_OP.encode() not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("op") == GUARD_OP and (r.get("enqueue_ts") or 0) >= cutoff:
                    rows.append(r)
    except OSError:
        pass
    return rows


def measure_live(n: int, repos: list[Path], engine_root: Path | None) -> dict[str, Any]:
    """Dial the installed engine `n` times per payload; read `process_ms` and lane rows back."""
    from coordinator_core.benchmarks import warm_saturation_measure as wsm

    if engine_root is not None:
        sys.path.insert(0, str(engine_root))
    from coordinator_core.warm import client

    start = time.time()
    hits = 0
    errors: collections.Counter = collections.Counter()
    with _fixture_parent("hook-lane-isolation-live-") as tmp:
        repo = make_tmp_repo(tmp)
        req_id = 0
        for cmd in PAYLOAD_COMMANDS.values():
            for _ in range(n):
                req_id += 1
                msg = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": GUARD_OP,
                    "params": {"payload": build_payload(cmd, str(repo))},
                }
                resp = client.try_warm_dispatch(msg, read_deadline_secs=8.0, hook_path=True)
                if resp is None:
                    errors["no_warm_response"] += 1
                elif isinstance(resp, dict) and resp.get("error"):
                    errors[str((resp["error"] or {}).get("code"))] += 1
                else:
                    hits += 1
    time.sleep(1.0)
    rows: list[dict] = []
    for sink in wsm._sinks(repos or [Path.cwd()], None):
        rows += wsm._read_rows(sink, start - 1.0, 16 * 1024 * 1024)
    table = {k: v for k, v in wsm._op_table(rows).items() if k.startswith(GUARD_OP)}
    req = _read_request_rows(start - 1.0, engine_root)
    waits = [(r["start_ts"] - r["enqueue_ts"]) * 1000.0 for r in req if r.get("start_ts") and r.get("enqueue_ts")]
    return {
        "dials": n * len(PAYLOAD_COMMANDS),
        "hits": hits,
        "errors": dict(errors),
        "op_latency": table,
        "request_rows": len(req),
        "lane_counts": dict(collections.Counter(str(r.get("lane")) for r in req)),
        "queue_wait_ms": {"p50": _pct(waits, 0.5), "p95": _pct(waits, 0.95), "max": round(max(waits), 2) if waits else None},
        "note": "_guard_pool_applies and the guard-pool overdue set are engine-process state; lane_counts names the lane each call took",
    }


def verdict(axis_a: dict[str, Any], axis_b: dict[str, Any]) -> dict[str, Any]:
    """Both axes against `BAR_MS`; an unmeasured axis fails."""
    a = (axis_a.get("process_ms") or {}).get("p50")
    b = axis_b.get("queue_wait_ms")
    a_ok = a is not None and a < BAR_MS
    b_ok = b is not None and b < BAR_MS
    return {"axis_a_p50_ms": a, "axis_b_queue_wait_ms": b, "bar_ms": BAR_MS, "axis_a_ok": a_ok, "axis_b_ok": b_ok, "ok": a_ok and b_ok}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n", type=int, default=DEFAULT_N, help="measured calls per payload (default 50)")
    ap.add_argument("--hold-secs", type=float, default=2.0, help="how long axis B holds the workers")
    ap.add_argument("--check", action="store_true", help="exit 1 unless axis A p50 and axis B queue wait are both < 50ms")
    ap.add_argument("--live", action="store_true", help="also dial the installed engine and read its op-latency and request rows")
    ap.add_argument("--live-n", type=int, default=10, help="live dials per payload")
    ap.add_argument("--repos", nargs="*", default=[], help="repo roots whose op-latency sinks --live reads (default cwd)")
    ap.add_argument("--engine-root", help="engine checkout --live imports (the dir holding coordinator_core)")
    a = ap.parse_args(argv)

    axis_a = measure_axis_a(n=a.n)
    axis_b = measure_axis_b(hold_secs=a.hold_secs)
    report: dict[str, Any] = {"schema": "hook-lane-isolation/1", "axis_a": axis_a, "axis_b": axis_b, "verdict": verdict(axis_a, axis_b)}
    if a.live:
        report["live"] = measure_live(a.live_n, [Path(r) for r in a.repos], Path(a.engine_root) if a.engine_root else None)

    top = ", ".join(f"{r['leg']}={r['cpu_ms_total']}ms" for r in axis_a["top_legs_by_cpu"][:5])
    print(f"axis A p50 {axis_a['process_ms']['p50']} ms p95 {axis_a['process_ms']['p95']} ms; top legs by CPU: {top}")
    print(f"axis B queue wait {axis_b.get('queue_wait_ms')} ms on lane {axis_b.get('lane')}")
    print(json.dumps(report, indent=1))
    return 1 if (a.check and not report["verdict"]["ok"]) else 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
