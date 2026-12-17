"""SessionStart late-response falsifier: the Codex hook bridge under concurrent warm load.

Run: `python -m coordinator_core.benchmarks.host_session_late_response_bench --load 6 --trials 10`.
Prints one JSON object: p50_ms, p95_ms, max_ms, late_response_count, trials, handle_process_ms_p95, plus the
load shape and the degrade classes seen.

PATH. Each trial spawns `coordinator/bin/coordinator-host-session.py --event SessionStart` as a
subprocess, the way Codex does, with a top-level SessionStart payload (no agent_id) on stdin, and a
`late-response` is the bridge's own `degraded: late-response` text on stdout. Endpoint resolution is the
bridge's own, so the run is OS-neutral. The bridge runs under a process named `codex` (a copy of the
platform shell) so `host_session_registry.register_current` finds an observed Codex ancestor and performs the
registry write a real SessionStart performs; with no such ancestor the op would skip that write.

ENGINE. An isolated warm engine booted from a hardlink clone of this tree, with a throwaway settings home,
so bench sessions never reach the box's registry and the ~50 peers on the live engine never queue behind
the load. The bridge is handed that clone as its own `--engine-root`.

LOAD. `--load N` threads keep N warm ops in flight for the whole run: even threads a hook-lane op
(`session.whoami_live`), odd threads a git-touching op (`git_branch.list_unmerged_work` against this repo).
Both names are in the output under `load_ops`; a load op that errors is counted in `load_errors`, never
silently dropped, so a load that did not load reads as such.

AXES. `wall_ms` per trial includes the bridge interpreter start and names the deadline miss only;
`handle_process_ms_p95` is the engine's own `process_ms` for `host_session.handle` from its op-latency
rows (DR-344: process time is the governing measure); `handle_first_ms` (the first handled op after the
engine boots, where a per-process registry scan lands) and `handle_after_first_p95` split that cost cold
versus warm. A run whose trials all degraded for another reason
(`service-absent`, `token-skew`) reports `non_late_degrade_count` and `meets_budget: false`.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Generator, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from coordinator_core.benchmarks import declare_benchmark_origin  # noqa: E402
from coordinator_core.telemetry.op_latency import BENCHMARK as _BENCH_ORIGIN, ORIGIN_ENV as _ORIGIN_ENV  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

BRIDGE_REL = Path("coordinator") / "bin" / "coordinator-host-session.py"
EVENT = "SessionStart"
DEADLINE_MS = 1500.0
HANDLE_PROCESS_BAR_MS = 200.0
LATE_MARK = "degraded: late-response"
DEGRADE_MARK = "degraded:"
HANDLE_OP = "host_session.handle"
HOOK_LANE_OP = "session.whoami_live"
GIT_OP = "git_branch.list_unmerged_work"
DEFAULT_LOAD = 6
DEFAULT_TRIALS = 10
DEFAULT_WARMUP = 2
DEFAULT_SEED_ROWS = 2800
_TRIAL_TIMEOUT_S = 30.0
_LOAD_STOP_JOIN_S = 5.0
_SINK_TAIL_BYTES = 64 * 1024 * 1024
_SETTLE_ROWS_S = 2.0

#: Spawns one bridge process: (argv or command string, env, cwd, stdin text, timeout) -> object with
#: `.stdout`, `.returncode`. `subprocess.run` shaped; tests stub it.
Runner = Callable[..., Any]


def pct(values: "list[float]", q: float) -> Optional[float]:
    """Upper-rank percentile `q` (0..1) of `values`: the sorted item at index `int(q * n)` clamped, rounded to 0.1; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 1)


def classify_output(stdout: str) -> dict:
    """`{"late_response": bool, "degraded": bool}` read from one bridge stdout."""
    return {"late_response": LATE_MARK in stdout, "degraded": DEGRADE_MARK in stdout}


def session_start_payload(cwd: Path) -> dict:
    """A synthetic top-level SessionStart payload: a fresh session id and no `agent_id`."""
    return {
        "session_id": f"bench-{uuid.uuid4().hex}",
        "cwd": str(cwd),
        "hook_event_name": EVENT,
        "model": "bench",
        "source": "startup",
    }


def bridge_argv(repo_root: Path, engine_root: Path) -> "list[str]":
    """The Codex hook command: the bridge script with `--event SessionStart` and its own `--engine-root`."""
    return [sys.executable, str(repo_root / BRIDGE_REL), "--event", EVENT, "--engine-root", str(engine_root)]


def codex_host_command(scratch: Path, argv: "list[str]") -> "tuple[Any, bool]":
    """`(command, hosted)`: `argv` run beneath a process named `codex`, a copy of the platform shell.

    `hosted` is False when the copy could not be made and `argv` runs bare, in which case the op's
    registry write is skipped for want of a Codex ancestor and the run is not a faithful SessionStart.
    """
    try:
        scratch.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            host = scratch / "codex.exe"
            shutil.copy2(os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe", host)
            return f'"{host}" /d /s /c "{subprocess.list2cmdline(argv)}"', True
        host = scratch / "codex"
        shutil.copy2("/bin/sh", host)
        quoted = " ".join("'" + a.replace("'", "'\\''") + "'" for a in argv)
        return [str(host), "-c", f"{quoted}; exit $?"], True
    except OSError:
        return argv, False


def run_trial(command: Any, payload: dict, env: dict, cwd: Path, runner: Runner = subprocess.run) -> dict:
    """One bridge round trip: `{"wall_ms", "late_response", "degraded", "rc"}`; a hung bridge reads as degraded."""
    started = time.perf_counter()
    try:
        done = runner(
            command, input=json.dumps(payload), env=env, cwd=str(cwd), capture_output=True, text=True,
            timeout=_TRIAL_TIMEOUT_S, **no_console_creationflags(),
        )
        stdout, rc = done.stdout or "", done.returncode
        verdict = classify_output(stdout)
    except subprocess.TimeoutExpired:
        stdout, rc = "", None
        verdict = {"late_response": False, "degraded": True}
    wall_ms = (time.perf_counter() - started) * 1000.0
    return {"wall_ms": round(wall_ms, 1), "rc": rc, "late_response": verdict["late_response"],
            "degraded": verdict["degraded"], "stdout_head": stdout[:160]}


def summarize(trials: "list[dict]", handle_process_ms: "list[float]") -> dict:
    """The falsifier's JSON block over per-trial dicts from `run_trial` and the engine's `process_ms` rows."""
    walls = [t["wall_ms"] for t in trials]
    late = sum(1 for t in trials if t["late_response"])
    other = sum(1 for t in trials if t["degraded"] and not t["late_response"])
    handle_p95 = pct(handle_process_ms, 0.95)
    max_ms = round(max(walls), 1) if walls else None
    return {
        "p50_ms": pct(walls, 0.5),
        "p95_ms": pct(walls, 0.95),
        "max_ms": max_ms,
        "late_response_count": late,
        "non_late_degrade_count": other,
        "trials": len(trials),
        "handle_process_ms_p95": handle_p95,
        "handle_rows": len(handle_process_ms),
        "handle_first_ms": round(handle_process_ms[0], 1) if handle_process_ms else None,
        "handle_after_first_p95": pct(handle_process_ms[1:], 0.95),
        "handle_process_ms_max": round(max(handle_process_ms), 1) if handle_process_ms else None,
        "deadline_ms": DEADLINE_MS,
        "meets_budget": bool(
            trials and late == 0 and other == 0 and max_ms is not None and max_ms < DEADLINE_MS
            and handle_p95 is not None and handle_p95 <= HANDLE_PROCESS_BAR_MS
        ),
        "trial_wall_ms": walls,
    }


def _load_bridge(repo_root: Path) -> Any:
    spec = importlib.util.spec_from_file_location("_bench_host_session_bridge", repo_root / BRIDGE_REL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the bridge at {repo_root / BRIDGE_REL}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WarmLoad:
    """`n` threads, each keeping one warm op in flight until `stop()`; even threads hook-lane, odd git-touching.

    `send(op, params, seq)` performs one op and raises on a failed one; it is the only seam to the engine.
    """

    def __init__(self, n: int, send: Callable[[str, dict, int], Any], repo_root: Path) -> None:
        self._n, self._send, self._repo = n, send, repo_root
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.completed = {HOOK_LANE_OP: 0, GIT_OP: 0}
        self.errors: "list[str]" = []
        self._threads = [threading.Thread(target=self._run, args=(i,), daemon=True, name=f"warm-load-{i}") for i in range(n)]

    def _run(self, index: int) -> None:
        op, params = (HOOK_LANE_OP, {}) if index % 2 == 0 else (GIT_OP, {"repo_root": str(self._repo), "machine": "bench", "main_ref": "main"})
        seq = 0
        while not self._stop.is_set():
            seq += 1
            try:
                self._send(op, params, index * 1_000_000 + seq)
                with self._lock:
                    self.completed[op] += 1
            except Exception as exc:  # noqa: BLE001 -- a load op that fails is data, counted below
                with self._lock:
                    self.errors.append(f"{op}: {type(exc).__name__}: {str(exc)[:120]}")
                self._stop.wait(0.05)

    def __enter__(self) -> "WarmLoad":
        for thread in self._threads:
            thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(_LOAD_STOP_JOIN_S)

    def report(self) -> dict:
        with self._lock:
            return {
                "load": self._n,
                "load_ops": {"hook_lane": HOOK_LANE_OP, "git_touching": GIT_OP},
                "load_completed": dict(self.completed),
                "load_errors": len(self.errors),
                "load_error_sample": sorted(set(self.errors))[:3],
            }


def _bridge_sender(bridge, engine_root: Path, repo_root: Path) -> Callable[[str, dict, int], Any]:
    def send(op: str, params: dict, seq: int) -> Any:
        request = {"jsonrpc": "2.0", "id": seq, "method": op, "params": params,
                   "_caller": {"cwd": str(repo_root), "pid": os.getpid()}, "_origin_worktree": str(repo_root),
                   "_dispatch_key": f"{os.getpid()}-{seq}-{time.monotonic_ns()}"}
        response = bridge._round_trip(engine_root, request)
        if isinstance(response, dict) and response.get("error"):
            raise RuntimeError(str(response["error"])[:160])
        return response

    return send


def handle_sink_path(repo_root: Path) -> Optional[Path]:
    """The op-latency sink the handled ops write to: the hub of `repo_root`'s git common dir; None outside git."""
    from coordinator_core.benchmarks.warm_saturation_measure import _common_dir
    from coordinator_core.session_hub_path import hub_for_common

    common = _common_dir(repo_root)
    return None if common is None else hub_for_common(common) / "logs" / "op-latency.jsonl"


def handle_process_ms_rows(repo_root: Path, since_epoch: float) -> "list[float]":
    """`process_ms` of every benchmark-origin `host_session.handle` per-op process row since `since_epoch`.

    The clone engine writes into the repo's own hub, beside the live engine's rows; only rows the clone
    stamped with the benchmark origin (set in its boot env) are the run's own.
    """
    from coordinator_core.benchmarks.warm_saturation_measure import _read_rows

    sink = handle_sink_path(repo_root)
    if sink is None:
        return []
    rows = _read_rows(sink, since_epoch, _SINK_TAIL_BYTES)
    return [
        float(r["process_ms"]) for r in rows
        if r.get("op") == HANDLE_OP and r.get("kind") == "process_time" and r.get("process_ms") is not None
        and r.get("measurement_scope") != "per_op_handler"
        and r.get("origin") == _BENCH_ORIGIN
    ]


def seed_alias_rows(settings: Path, count: int) -> int:
    """Write `count` codex registry rows under `settings`, so the alias scan meets a live-sized directory."""
    directory = settings / "host-sessions" / "codex"
    directory.mkdir(parents=True, exist_ok=True)
    for i in range(1, count + 1):
        (directory / f"seed-{i}.json").write_text(
            json.dumps({"name": f"seed-codex-bench-{i}", "session_id": f"seed-{i}"}), encoding="utf-8")
    return count


@contextlib.contextmanager
def isolated_engine(source_root: Path, seed_rows: int = 0) -> Generator[Any, None, None]:
    """Boot a warm engine from a hardlink clone of `source_root` with a throwaway settings home.

    Yields `(engine_root, env, scratch_dir)`. The clone gets an `_engine_source_head` of its own when the
    source tree carries none, because the bridge and the server both derive their token from it.
    """
    from coordinator_core.benchmarks import engine_op_overhead as eoo
    from coordinator_core.benchmarks import isolated_clone as ic
    from coordinator_core.warm import breadcrumb

    tmp_parent = ic.mkdtemp_for_clone(source_root, prefix="host-session-late-response-")
    root = tmp_parent / "clone"
    settings = tmp_parent / "settings-home"
    proc = job = None
    try:
        eoo._clone_engine(source_root, root, [])
        head = root / "coordinator_core" / "_engine_source_head"
        if not head.exists():
            head.write_text(f"sha:late-response-bench-{time.time_ns()}\n", encoding="utf-8")
        settings.mkdir(parents=True, exist_ok=True)
        seed_alias_rows(settings, seed_rows)
        env = eoo._boot_env(root)
        env["COORDINATOR_SETTINGS_HOME"] = str(settings)
        env[_ORIGIN_ENV] = _BENCH_ORIGIN
        proc, job = ic.spawn_clone_server(root, env)
        deadline = time.time() + eoo._BOOT_WAIT_SECS
        crumb = None
        while time.time() < deadline:
            crumb = breadcrumb.read_breadcrumb(engine_root=root)
            if crumb and crumb.get("pid"):
                break
            if proc.poll() is not None:
                raise RuntimeError(f"isolated warm engine exited rc={proc.returncode} before its breadcrumb")
            time.sleep(0.2)
        if not (crumb and crumb.get("pid")):
            raise RuntimeError(f"isolated warm engine did not boot within {eoo._BOOT_WAIT_SECS}s")
        yield root, env, tmp_parent / "host"
    finally:
        crumb = breadcrumb.read_breadcrumb(engine_root=root)
        if crumb and crumb.get("pid"):
            eoo._terminate_engine(int(crumb["pid"]))
        elif proc is not None and proc.poll() is None:
            proc.terminate()
        if proc is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        ic.close_clone_job(job)
        reaped = ic.reap_processes_under(tmp_parent)
        shutil.rmtree(breadcrumb.svc_dir(engine_root=root), ignore_errors=True)
        ic.rmtree_or_raise(tmp_parent, label="host_session_late_response_bench", reaped=reaped)


def measure(load: int = DEFAULT_LOAD, trials: int = DEFAULT_TRIALS, warmup: int = DEFAULT_WARMUP,
            repo_root: Path = _REPO_ROOT, seed_rows: int = DEFAULT_SEED_ROWS) -> dict:
    """Boot the isolated engine, hold `load` warm ops in flight, run `trials` bridge SessionStarts, return the JSON block."""
    bridge = _load_bridge(repo_root)
    since = time.time()
    with isolated_engine(repo_root, seed_rows) as (engine_root, env, host_dir):
        command, hosted = codex_host_command(host_dir, bridge_argv(repo_root, engine_root))
        for _ in range(warmup):
            run_trial(command, session_start_payload(repo_root), env, repo_root)
        results: "list[dict]" = []
        with WarmLoad(load, _bridge_sender(bridge, engine_root, repo_root), repo_root) as warm_load:
            for _ in range(trials):
                results.append(run_trial(command, session_start_payload(repo_root), env, repo_root))
            report = warm_load.report()
        time.sleep(_SETTLE_ROWS_S)
        rows = handle_process_ms_rows(repo_root, since)
    sink = handle_sink_path(repo_root)
    out = summarize(results, rows)
    out.update(report)
    out.update({
        "warmup": warmup,
        "codex_host": hosted,
        "engine": "isolated-clone",
        "settings_home": "isolated",
        "seed_rows": seed_rows,
        "handle_sink": str(sink) if sink else None,
        "handle_sink_exists": bool(sink and sink.exists()),
        "first_trial_stdout": results[0]["stdout_head"] if results else None,
        "platform": sys.platform,
    })
    return out


def main(argv: "list[str] | None" = None) -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--load", type=int, default=DEFAULT_LOAD, help="warm ops kept in flight (hook-lane and git-touching, alternating)")
    ap.add_argument("--trials", type=int, default=DEFAULT_TRIALS, help="SessionStart bridge round trips measured under the load")
    ap.add_argument("--warmup", type=int, default=DEFAULT_WARMUP, help="unmeasured bridge round trips before the load starts")
    ap.add_argument("--seed-rows", type=int, default=DEFAULT_SEED_ROWS, help="registry rows seeded into the isolated settings home before boot")
    args = ap.parse_args(argv)
    if args.load < 0 or args.trials < 1 or args.warmup < 0 or args.seed_rows < 0:
        ap.error("--load, --warmup and --seed-rows must be >= 0 and --trials >= 1")
    print(json.dumps(measure(args.load, args.trials, args.warmup, seed_rows=args.seed_rows), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
