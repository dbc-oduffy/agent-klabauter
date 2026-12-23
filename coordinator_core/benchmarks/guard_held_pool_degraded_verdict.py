"""Guard hooks on a warm engine whose every guard pool worker is held: time-to-verdict, plus a fresh server's footprint.

Spawns a real warm server from a scratch engine root under `paths.scratch_root` (the production spawn seam,
`client.spawn_detached`), with a bench entry that swaps the pool-worker initializer for one that parks any op
carrying `params.bench_hold` in a kernel file-handle wait (POSIX FIFO `open`, Windows `ConnectNamedPipe`; the
holder of `hook_lane_full_pool`). Two phases on that one server:

  footprint  idle for `--footprint-secs` (60) after spawn; reports the server's peak thread count
             (`boot_threads`) and the server-plus-pool-children CPU-seconds at the window's end
             (`boot_cpu_s_60`). The only traffic is the readiness poll.
  held       holds every guard worker with a `ping` frame each (a light op whose own deadline outlasts the
             hook cut, so the holders are not overdue while measured), then fires `--probes` (20) guard hook
             frames at once (`hooks.preuse_bash_dispatch`, `hooks.guard_editor_python_direct`) through the
             client's own transport open (`client._open_pipe`, connect deadline `CONNECT_DEADLINE_SECS`).
             Per call: reply ms, whether a guard judged the question (DR-402's allow-and-say-so reply does not count), connect timeouts.

    python -m coordinator_core.benchmarks.guard_held_pool_degraded_verdict [--probes 20] [--footprint-secs 60]
        [--read-deadline-secs 8] [--json] [--strict]

Prints `verdict_ms_p100=<ms> connect_timeouts=<n> judged=<n>/<n> boot_threads=<n> boot_cpu_s_60=<s>`
and exits 0; `--strict` exits 1 when the verdict bar (<= 500 ms, no connect timeout, every question judged) fails.

TRAP: the holders' own deadline is ~28 s, after which each parked worker is overdue and the server answers
fast by a different path; the held phase must end well inside it, so it fires every probe at once.
TRAP: the scratch engine root is a copy, never hard links: an edit to the live tree mid-run would make the
server answer `engine skew` to the holder frames and leave a guard worker free.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.benchmarks import hook_lane_full_pool as _lane

HOLD_FLAG = "bench_hold"
HOLD_OP = "ping"
PROBE_OPS = ("hooks.preuse_bash_dispatch", "hooks.guard_editor_python_direct")
VERDICT_BAR_MS = 500.0
DEFAULT_PROBES = 20
DEFAULT_FOOTPRINT_SECS = 60.0
DEFAULT_READ_DEADLINE_SECS = 8.0
ENTRY_NAME = "guard_held_pool_entry.py"
NOT_RUN_MARKERS = ("guard did not run", "hook-held")
_SUN_PATH_BUDGET = 100
_SOCKET_TAIL_BYTES = len("/coordinator/warm//.sock") + 32
_READY_TIMEOUT_SECS = 120.0
_HOLD_TIMEOUT_SECS = 30.0
_HOLD_TOPUP_SECS = 3.0
_HOLDER_READ_SECS = 40.0
_SAMPLE_SECS = 0.5

_ENTRY_SOURCE = '''\
import sys


def _main():
    from coordinator_core.benchmarks import guard_held_pool_degraded_verdict as bench
    from coordinator_core.warm import server

    server._worker_process_init = bench.held_worker_init
    sys.exit(server._process_entry())


if __name__ == "__main__":
    _main()
'''


def held_worker_init(*args: Any, **kwargs: Any) -> None:
    """Pool-worker initializer: the engine's own init, then a body wrapper that parks a `HOLD_FLAG` frame
    in a kernel wait (a marker file says it got there) and runs every other op unchanged."""
    from coordinator_core.warm import server

    server._worker_process_init(*args, **kwargs)
    bench_dir = Path(os.environ[_lane.BENCH_DIR_ENV])
    real_body = server._pool_dispatch_worker_body

    def body(msg: Any, caller: Any) -> Any:
        if isinstance(msg, dict) and (msg.get("params") or {}).get(HOLD_FLAG):
            _lane._hold_in_file_io(bench_dir)
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"held": True}}
        return real_body(msg, caller)

    setattr(server, "_pool_dispatch_worker_body", body)


@dataclass
class Call:
    """One guard hook frame through the client door."""

    op: str
    outcome: str
    reply_ms: float
    judged: bool
    connect_timeout: bool
    detail: str = ""


@dataclass
class Report:
    """Everything one run measured."""

    calls: list = field(default_factory=list)
    guard_workers: int = 0
    held_workers: int = 0
    boot_threads: Optional[int] = None
    boot_cpu_s_60: Optional[float] = None
    footprint_secs: float = 0.0
    missing: list = field(default_factory=list)


def is_judged(reply: Any) -> bool:
    """True when a guard judged the question: a result, and not the DR-402 allow that says the guard did not run."""
    if not isinstance(reply, dict) or "result" not in reply:
        return False
    text = json.dumps(reply.get("result"), default=str).lower()
    return not any(marker in text for marker in NOT_RUN_MARKERS)


def is_connect_timeout(exc: BaseException) -> bool:
    """True for the door's connect-deadline expiry (POSIX `TimeoutError`) or Windows pipe-busy."""
    if isinstance(exc, TimeoutError):
        return True
    return getattr(exc, "winerror", None) == 231


def call_row(op: str, reply: Any, reply_ms: float, error: Optional[BaseException]) -> Call:
    """One `Call` from what the frame got: a reply, or the exception its connect or read raised."""
    if error is not None:
        outcome = f"error:{type(error).__name__}"
        return Call(op, outcome, reply_ms, False, is_connect_timeout(error), repr(error)[:160])
    detail = json.dumps(reply, default=str)[:240]
    return Call(op, _lane._outcome(reply), reply_ms, is_judged(reply), False, detail)


def verdict_ms_p100(calls: Sequence[Call]) -> Optional[float]:
    """The slowest reply, ms; None when no call ran."""
    return max((c.reply_ms for c in calls), default=None)


def verdict(report: Report) -> list:
    """Reasons the held-pool contract fails: a verdict slower than the bar, a connect timeout, or a question
    no guard judged. Empty means every one was judged fast."""
    reasons = []
    calls = report.calls
    if not calls:
        return ["no guard hook frame ran"]
    p100 = verdict_ms_p100(calls)
    if p100 is None or p100 > VERDICT_BAR_MS:
        reasons.append(f"verdict_ms_p100 {p100} > {VERDICT_BAR_MS:.0f}")
    timeouts = sum(1 for c in calls if c.connect_timeout)
    if timeouts:
        reasons.append(f"{timeouts} connect timeouts")
    judged = sum(1 for c in calls if c.judged)
    if judged != len(calls):
        reasons.append(f"judged {judged}/{len(calls)}")
    if report.guard_workers and report.held_workers < report.guard_workers:
        reasons.append(f"only {report.held_workers} of {report.guard_workers} guard workers held")
    return reasons


def format_line(report: Report) -> str:
    """The one stdout result line."""
    calls = report.calls
    p100 = verdict_ms_p100(calls)
    cpu = report.boot_cpu_s_60
    return "verdict_ms_p100=%s connect_timeouts=%d judged=%d/%d boot_threads=%s boot_cpu_s_60=%s" % (
        "n/a" if p100 is None else "%.0f" % p100,
        sum(1 for c in calls if c.connect_timeout),
        sum(1 for c in calls if c.judged),
        len(calls),
        "n/a" if report.boot_threads is None else report.boot_threads,
        "n/a" if cpu is None else "%.2f" % cpu,
    )


def _frame(msg: dict, token: str) -> bytes:
    return (json.dumps({**msg, "_engine_token": token}) + "\n").encode("utf-8")


def send(endpoint: str, frame: bytes, read_deadline_secs: float) -> "tuple[Any, Optional[BaseException]]":
    """One request over the client's own transport open; `(reply, None)` or `(None, exception)`. The read
    runs on its own thread so a held reply cannot outlast `read_deadline_secs`."""
    from coordinator_core.warm import client

    out: dict = {}

    def run() -> None:
        try:
            fh = client._open_pipe(endpoint)
        except BaseException as exc:  # noqa: BLE001 -- the failure is the measurement
            out["error"] = exc
            return
        try:
            fh.write(frame)
            fh.flush()
            line = fh.readline()
            out["reply"] = json.loads(line) if line else None
            if not line:
                out["error"] = EOFError("empty reply")
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
        finally:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(read_deadline_secs)
    if thread.is_alive():
        return None, TimeoutError("no reply within the read deadline")
    return out.get("reply"), out.get("error")


def _wait_ready(endpoint: str, token: str, deadline: float) -> "tuple[bool, str]":
    """Poll `warm.request_status` until the server answers; `(ready, last answer or failure)`."""
    frame = _frame({"jsonrpc": "2.0", "id": 1, "method": "warm.request_status", "params": {}}, token)
    last = "no attempt"
    while time.monotonic() < deadline:
        reply, error = send(endpoint, frame, 5.0)
        if error is None and isinstance(reply, dict) and "error" not in reply:
            return True, "ok"
        last = repr(error) if error is not None else json.dumps(reply, default=str)[:300]
        time.sleep(0.1)
    return False, last


def measure_footprint(proc: Any, t0: float, secs: float, report: Report) -> None:
    """Idle `proc` until `secs` after spawn (`t0`); record its peak thread count and the tree CPU-seconds."""
    import psutil

    from coordinator_core.benchmarks import warm_pair_boot_process_time as boot

    peak = 0
    cpu_ms = 0.0
    while True:
        try:
            peak = max(peak, proc.num_threads())
            cpu_ms = boot.snapshot(proc, t0).tree_ms
        except psutil.Error:
            report.missing.append("server exited during the footprint window")
            break
        if time.monotonic() - t0 >= secs:
            break
        time.sleep(_SAMPLE_SECS)
    report.footprint_secs = secs
    report.boot_threads = peak or None
    report.boot_cpu_s_60 = round(cpu_ms / 1000.0, 2) if peak else None


def hold_guard_workers(
    endpoint: str, token: str, bench_dir: Path, workers: int, early: Optional[list] = None
) -> int:
    """Park every guard worker: one `HOLD_OP` frame per worker, each on its own thread. Returns the number
    of workers that reported parked within `_HOLD_TIMEOUT_SECS`. A holder frame answered before the hold
    ends was not parked; its reply or error is appended to `early`."""
    sent = 0

    def hold_one(frame: bytes) -> None:
        reply, error = send(endpoint, frame, _HOLDER_READ_SECS)
        if early is not None:
            early.append(repr(error) if error is not None else json.dumps(reply, default=str)[:200])

    def send_holders(count: int) -> None:
        nonlocal sent
        for _ in range(count):
            frame = _frame(
                {"jsonrpc": "2.0", "id": 9000 + sent, "method": HOLD_OP, "params": {HOLD_FLAG: True}}, token
            )
            sent += 1
            threading.Thread(target=hold_one, args=(frame,), daemon=True).start()

    send_holders(workers)
    started = time.monotonic()
    topped_up = False
    while time.monotonic() - started < _HOLD_TIMEOUT_SECS:
        parked = len(list(bench_dir.glob("held-*")))
        if parked >= workers:
            return parked
        if not topped_up and time.monotonic() - started >= _HOLD_TOPUP_SECS:
            send_holders(workers - parked)
            topped_up = True
        time.sleep(0.05)
    return len(list(bench_dir.glob("held-*")))


def fire_probes(endpoint: str, token: str, repo: Path, probes: int, read_deadline_secs: float) -> list:
    """`probes` guard hook frames at once, alternating `PROBE_OPS`; one `Call` each, in frame order."""
    rig = object.__new__(_lane._Rig)  # only the frame builder is wanted, never the rig's own pool
    rig.repo = repo
    rows: list = [None] * probes

    def one(index: int) -> None:
        op = PROBE_OPS[index % len(PROBE_OPS)]
        msg = rig.hook_message(op, 100 + index)
        msg["params"]["payload"]["hook_event_name"] = "PreToolUse"
        t0 = time.perf_counter()
        reply, error = send(endpoint, _frame(msg, token), read_deadline_secs)
        rows[index] = call_row(op, reply, (time.perf_counter() - t0) * 1000.0, error)

    threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(probes)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(read_deadline_secs + 5.0)
    return [row for row in rows if row is not None]


def _tail(path: Path, limit: int = 600) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:].strip()
    except OSError:
        return "(no server stderr)"


def run(
    probes: int = DEFAULT_PROBES,
    footprint_secs: float = DEFAULT_FOOTPRINT_SECS,
    read_deadline_secs: float = DEFAULT_READ_DEADLINE_SECS,
    source_root: Optional[Path] = None,
) -> Report:
    """Boot a scratch server from `source_root` (default: this checkout), measure its idle footprint, hold
    every guard worker, fire the probes. This module is copied into the scratch engine root, so a tree that
    predates it (a base export) still boots with the held-worker initializer."""
    import psutil

    from coordinator_core import temp_layout
    from coordinator_core.benchmarks import warm_pair_boot_process_time as boot
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.warm import client, skew
    from coordinator_core.warm.telemetry import SPAWN_EPOCH_ENV

    report = Report()
    source = Path(source_root) if source_root is not None else Path(__file__).resolve().parents[2]
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    scratch = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="g-")
    base = temp_layout.scratch_root()
    base.mkdir(parents=True, exist_ok=True)
    runtime = temp_layout.mkdtemp_in("gr-", base)
    proc = None
    saved_home = os.environ.get("COORDINATOR_SETTINGS_HOME")
    try:
        bench_dir = scratch / "bench"
        repo = scratch / "repo"
        bench_dir.mkdir()
        (repo / ".git").mkdir(parents=True)
        (scratch / "home").mkdir()
        os.environ["COORDINATOR_SETTINGS_HOME"] = str(scratch / "home")
        engine = boot.build_engine_root(scratch / "engine", source, fresh_copy=True)
        (engine / "coordinator_core" / skew.ENGINE_SOURCE_HEAD_FILENAME).write_text(
            "sha:guard-held-pool\n", encoding="utf-8", newline="\n"
        )
        bench_copy = engine / "coordinator_core" / "benchmarks" / Path(__file__).name
        bench_copy.unlink(missing_ok=True)
        shutil.copyfile(Path(__file__).resolve(), bench_copy)
        (engine / ENTRY_NAME).write_text(_ENTRY_SOURCE, encoding="utf-8", newline="\n")
        from coordinator_core.warm import server

        report.guard_workers = server._guard_pool_workers()
        stderr_log = scratch / "server.err"
        if sys.platform != "win32" and len(str(runtime)) + _SOCKET_TAIL_BYTES > _SUN_PATH_BUDGET:
            report.missing.append(
                f"scratch root too deep for a unix socket ({len(str(runtime)) + _SOCKET_TAIL_BYTES} > "
                f"{_SUN_PATH_BUDGET} bytes): set a shorter paths.scratch_root"
            )
            return report
        with boot.isolated_runtime(runtime):
            token = skew.compute_client_token(engine)
            t0 = time.monotonic()
            spawned = client.spawn_detached(
                str(engine),
                ENTRY_NAME,
                # trap: an inherited COORDINATOR_ENGINE_ROOT (set by a test leg or a peer's shell) makes the
                # server refuse to boot against this scratch engine; pin it to the engine under test.
                env_extra={
                    SPAWN_EPOCH_ENV: repr(time.time()),
                    _lane.BENCH_DIR_ENV: str(bench_dir),
                    "COORDINATOR_ENGINE_ROOT": str(engine),
                },
                stderr_path=str(stderr_log),
            )
            if not spawned:
                report.missing.append("spawn")
                return report
            crumb = boot._wait_for_crumb(engine, time.monotonic() + _READY_TIMEOUT_SECS)
            if crumb is None:
                report.missing.append("listener: " + _tail(stderr_log))
                return report
            proc = psutil.Process(crumb["pid"])
            endpoint = crumb["pipe"]
            ready, answer = _wait_ready(endpoint, token, time.monotonic() + _READY_TIMEOUT_SECS)
            if not ready:
                report.missing.append(
                    f"ready: last answer {answer}; server alive={proc.is_running()} breadcrumb={crumb}; "
                    f"server stderr: {_tail(stderr_log)}"
                )
                return report
            measure_footprint(proc, t0, footprint_secs, report)
            early: list = []
            report.held_workers = hold_guard_workers(endpoint, token, bench_dir, report.guard_workers, early)
            if report.held_workers < report.guard_workers:
                report.missing.append("holder frames answered before the hold ended: " + "; ".join(early))
            report.calls = fire_probes(endpoint, token, repo, probes, read_deadline_secs)
        return report
    finally:
        if proc is not None:
            boot.stop_engine_root(engine)
            boot.kill_tree(proc)
        if saved_home is None:
            os.environ.pop("COORDINATOR_SETTINGS_HOME", None)
        else:
            os.environ["COORDINATOR_SETTINGS_HOME"] = saved_home
        try:
            rmtree_or_raise(scratch, label="guard-held-pool-degraded-verdict")
        finally:
            rmtree_or_raise(runtime, label="guard-held-pool-degraded-verdict-runtime")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probes", type=int, default=DEFAULT_PROBES)
    parser.add_argument("--footprint-secs", type=float, default=DEFAULT_FOOTPRINT_SECS)
    parser.add_argument("--read-deadline-secs", type=float, default=DEFAULT_READ_DEADLINE_SECS)
    parser.add_argument("--source-root", type=Path, default=None, help="engine tree to boot (default: this checkout)")
    parser.add_argument("--json", action="store_true", help="also print the per-call rows as JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the verdict bar fails")
    args = parser.parse_args(argv)
    declare_benchmark_origin()
    report = run(args.probes, args.footprint_secs, args.read_deadline_secs, args.source_root)
    print(format_line(report))
    if args.json:
        print(json.dumps(asdict(report), indent=2, default=str))
    failures = verdict(report)
    for reason in failures + [f"missing: {m}" for m in report.missing]:
        print(f"  - {reason}", file=sys.stderr)
    return 1 if args.strict and failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
