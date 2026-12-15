"""Warm-route `dispatch.ask_gate` process time: repeated calls served by one warm engine.

Two measurements over one fixture (the cold-route benchmark's: a routed-ready sizing, the incident run and
thousands of warp run dirs):

* `engine_calls` boots an isolated warm engine (`isolated_clone.booted_warm_engine`) and runs the real
  `coordinator-invoke dispatch.ask_gate` N times under the codex child env (the harness
  `codex_child_ask_gate_warm` pins). Each call is billed as client process tree
  (`process_time.single_invocation_tree_process_time`) plus the engine's own CPU for that call
  (`LiveTreeAccountant` delta on the engine pid, Windows only); `process_ms` is their sum, never wall clock.
  A call replying -32004 or answered cold is reported as such. The engine boot is a long-running leg.
* `phase_split` runs N back-to-back `ipc.dispatch_message` calls in ONE interpreter (what the engine does for
  each warm call, with imports and caches already paid) and splits each call into `lock_waits`
  (`ask_gate._clear_held_lock` plus `locked_write.locked_rmw`), `orphan_lookup` (`_bounded_orphan_lookup`),
  `op_body` (`_gate_body` minus those two) and `reply` (dispatch minus `_gate_body`). `dominant_phase` names
  the phase with the most process time in the slowest warm call; it locates the sink to cut.

`--enforce-bar` exits 2 when a gated engine call reaches `BAR_MS`, replies -32004 or was not answered warm.
Calls before `--warmup` are billed and reported but not gated.

Run: `python -m coordinator_core.benchmarks.ask_gate_warm_process_time [--dirs N] [--calls N] [--warmup N]
[--enforce-bar] [--skip-engine]`. Scratch lives in a managed temp dir this script removes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

#: The brightline process-time bar (CLAUDE.md § The brightline); DR-344.
BAR_MS = 500.0
DEFAULT_DIRS = 4000
DEFAULT_CALLS = 5
DEFAULT_WARMUP = 1
#: Phases of one warm call, in the order it spends them; `dominant_phase` is one of these.
PHASES = ("lock_waits", "orphan_lookup", "op_body", "reply")
#: The cold-await ceiling's reply code the incident died on.
HUNG_PAST_CEILING_CODE = -32004
_SESSION_ID = "11111111-2222-3333-4444-555555555555"
_CODE_RE = re.compile(r"-32004")


def dominant_phase(phases: dict) -> str:
    """The phase in `phases` (`{name: {"process_ms": float, ...}}`) with the most process time."""
    return max(PHASES, key=lambda n: phases[n]["process_ms"])


def error_code_of(text: str) -> int | None:
    """The JSON reply's integer `code` when present, else `-32004` when the bare text carries it, else None."""
    if not text:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        doc = None
    if isinstance(doc, dict):
        err = doc.get("error") if isinstance(doc.get("error"), dict) else doc
        code = err.get("code") if isinstance(err, dict) else None
        if isinstance(code, int):
            return code
    return HUNG_PAST_CEILING_CODE if _CODE_RE.search(text) else None


def gate_failures(engine_calls: list[dict], warmup: int = DEFAULT_WARMUP, bar_ms: float = BAR_MS) -> list[str]:
    """Reasons a gated call (index >= `warmup`) fails the bar: over `bar_ms`, replied -32004, or not answered warm."""
    out = []
    for i, call in enumerate(engine_calls):
        if i < warmup:
            continue
        if call["error_code"] == HUNG_PAST_CEILING_CODE:
            out.append(f"call {i}: replied {HUNG_PAST_CEILING_CODE}")
        elif call["error_code"] is not None:
            out.append(f"call {i}: replied error code {call['error_code']}")
        if call["process_ms"] >= bar_ms:
            out.append(f"call {i}: process_ms {call['process_ms']} >= {bar_ms:.0f}")
        if call["reply_source"] != "warm":
            out.append(f"call {i}: reply_source {call['reply_source']}, not warm")
    return out


def _phase_child_main(repo: str, params_json: str, calls: int, out: str) -> int:
    """`calls` back-to-back dispatches in this one interpreter, each split into the warm phases; writes the report to `out`."""
    import asyncio

    from coordinator_core import ipc, locked_write
    from coordinator_core.ops.dispatch_emit import ask_gate

    legs: dict = {"lock_waits": [0.0, 0.0, 0], "orphan_lookup": [0.0, 0.0, 0], "gate_body": [0.0, 0.0, 0]}

    def timed(owner, attr: str, leg: str) -> None:
        real = getattr(owner, attr)

        def wrapper(*a, **k) -> object:
            c0, w0 = time.process_time(), time.perf_counter()
            try:
                return real(*a, **k)
            finally:
                legs[leg][0] += (time.process_time() - c0) * 1000.0
                legs[leg][1] += (time.perf_counter() - w0) * 1000.0
                legs[leg][2] += 1

        setattr(owner, attr, wrapper)

    ipc.allow_unstamped_dispatch()
    os.environ["COORDINATOR_SESSION_ID"] = _SESSION_ID
    os.environ.pop("DELIVERABLE_ID", None)
    timed(locked_write, "locked_rmw", "lock_waits")
    timed(ask_gate, "_clear_held_lock", "lock_waits")
    timed(ask_gate, "_bounded_orphan_lookup", "orphan_lookup")
    timed(ask_gate, "_gate_body", "gate_body")
    msg = {
        "jsonrpc": "2.0", "id": 1, "method": "dispatch.ask_gate", "params": json.loads(params_json),
        ipc._ORIGIN_WORKTREE_FIELD: repo,
    }
    reports = []
    for _ in range(calls):
        for v in legs.values():
            v[:] = [0.0, 0.0, 0]
        c0, w0 = time.process_time(), time.perf_counter()
        envelope = asyncio.run(ipc.dispatch_message(dict(msg)))
        dispatch = ((time.process_time() - c0) * 1000.0, (time.perf_counter() - w0) * 1000.0)
        lock, orphan, body = legs["lock_waits"], legs["orphan_lookup"], legs["gate_body"]
        error = envelope.get("error") if isinstance(envelope.get("error"), dict) else None
        reports.append({
            "phases": {
                "lock_waits": {"process_ms": lock[0], "wall_ms": lock[1], "calls": lock[2]},
                "orphan_lookup": {"process_ms": orphan[0], "wall_ms": orphan[1], "calls": orphan[2]},
                "op_body": {"process_ms": max(0.0, body[0] - lock[0] - orphan[0]), "wall_ms": max(0.0, body[1] - lock[1] - orphan[1])},
                "reply": {"process_ms": max(0.0, dispatch[0] - body[0]), "wall_ms": max(0.0, dispatch[1] - body[1])},
            },
            "dispatch_process_ms": dispatch[0],
            "error_code": error.get("code") if error else None,
        })
    Path(out).write_text(json.dumps({"calls": reports}, default=str), encoding="utf-8", newline="\n")
    return 0


def _round_phases(phases: dict) -> dict:
    return {n: {k: (round(v, 1) if isinstance(v, float) else v) for k, v in p.items()} for n, p in phases.items()}


def phase_split(root: Path, scratch: Path, sizing_rel: str, run_id: str, env: dict, calls: int) -> dict:
    """`calls` repeated in-interpreter dispatches billed as one child tree; per-call phases and the slowest call's `dominant_phase`."""
    from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time

    out = scratch / "phases.json"
    params = json.dumps({"sizing_path": sizing_rel, "run_id": run_id})
    cmd = [
        sys.executable, "-m", "coordinator_core.benchmarks.ask_gate_warm_process_time",
        "--phase-child", "--repo", str(root), "--params", params, "--calls", str(calls), "--out", str(out),
    ]
    tree = single_invocation_tree_process_time(
        cmd, env=env, cwd=str(root),
        stdout_path=str(scratch / "phases.stdout"), stderr_path=str(scratch / "phases.stderr"),
    )
    if tree["rc"] != 0 or not out.is_file():
        tail = (scratch / "phases.stderr").read_text(encoding="utf-8", errors="replace")[-1500:]
        raise RuntimeError(f"warm phase child failed (rc={tree['rc']}): {tail}")
    child = json.loads(out.read_text(encoding="utf-8"))
    rows = []
    for i, c in enumerate(child["calls"]):
        rows.append({
            "call": i,
            "dispatch_process_ms": round(c["dispatch_process_ms"], 1),
            "phases": _round_phases(c["phases"]),
            "dominant_phase": dominant_phase(c["phases"]),
            "error_code": c["error_code"],
        })
    raw = [float(c["dispatch_process_ms"]) for c in child["calls"]]
    warm = rows[1:] or rows
    slowest = max(warm, key=lambda r: r["dispatch_process_ms"])
    return {
        "calls": rows,
        "tree_process_ms": round(tree["process_time_ms"], 1),
        "warm_median_dispatch_ms": round(statistics.median(raw[1:] or raw), 1),
        "slowest_warm_call": slowest["call"],
        "dominant_phase": slowest["dominant_phase"],
    }


def engine_calls(root: Path, scratch: Path, calls: int) -> list[dict]:
    """Boot an isolated warm engine and bill `calls` real `dispatch.ask_gate` invocations against it."""
    from coordinator_core.benchmarks import codex_child_ask_gate_warm as warm_bench
    from coordinator_core.benchmarks.isolated_clone import _link_tree, booted_warm_engine
    from coordinator_core.benchmarks.process_time import IS_WINDOWS, LiveTreeAccountant, single_invocation_tree_process_time

    repo_root = warm_bench._REPO
    params = json.dumps({"sizing_path": _sizing_rel(), "run_id": _run_id()})
    rows: list[dict] = []
    with booted_warm_engine(
        repo_root, prefix="askwarm", entrypoint=warm_bench.ENTRYPOINT, label="ask-gate-warm-process-time"
    ) as (clone, engine_pid, _clone_env):
        _link_tree(repo_root / "coordinator" / "lib" / "resolve-agent-klabauter",
                   clone / "coordinator" / "lib" / "resolve-agent-klabauter", skip_dirs=("__pycache__", "tests"))
        script = clone / "coordinator" / "bin" / f"{warm_bench.ENTRYPOINT}.py"
        accountant = LiveTreeAccountant(engine_pid) if IS_WINDOWS else None
        try:
            for i in range(calls):
                record_path = scratch / f"call{i}.record.json"
                env = warm_bench.child_env(clone, record_path)
                before = accountant.snapshot()["process_time_ms"] if accountant else None
                tree = single_invocation_tree_process_time(
                    [sys.executable, "-c", warm_bench._CHILD_PROGRAM, str(script), warm_bench.OP, params, "--repo", str(root)],
                    env=env, cwd=str(root),
                    stdout_path=str(scratch / f"call{i}.stdout"), stderr_path=str(scratch / f"call{i}.stderr"),
                )
                engine_ms = (accountant.snapshot()["process_time_ms"] - before) if accountant else None
                try:
                    record = json.loads(record_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    record = {}
                text = (scratch / f"call{i}.stdout").read_text(encoding="utf-8", errors="replace") + (
                    scratch / f"call{i}.stderr"
                ).read_text(encoding="utf-8", errors="replace")
                rows.append({
                    "call": i,
                    "process_ms": round(tree["process_time_ms"] + (engine_ms or 0.0), 1),
                    "client_ms": round(tree["process_time_ms"], 1),
                    "engine_ms": None if engine_ms is None else round(engine_ms, 1),
                    "wall_ms": round(tree["wall_ms"], 1),
                    "reply_source": warm_bench.reply_source(record),
                    "error_code": error_code_of(text),
                    "child_rc": tree["rc"],
                    "child_error": record.get("error"),
                })
        finally:
            if accountant:
                accountant.close()
    return rows


def _sizing_rel() -> str:
    from coordinator_core.benchmarks import ask_gate_cold_route_second_call as cold

    return f"state/sizings/{cold.SIZING_STEM}.yaml"


def _run_id() -> str:
    from coordinator_core.benchmarks import ask_gate_cold_route_second_call as cold

    return cold.RUN_ID


def measure(dirs: int = DEFAULT_DIRS, calls: int = DEFAULT_CALLS, warmup: int = DEFAULT_WARMUP, skip_engine: bool = False) -> dict:
    """Build the fixture, split the warm phases, then (unless `skip_engine`) bill the real warm engine's calls."""
    from coordinator_core.benchmarks import ask_gate_cold_route_second_call as cold
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.temp_layout import make_managed_temp_dir

    scratch = make_managed_temp_dir(prefix="ask-gate-warm-")
    try:
        root = scratch / "repo"
        root.mkdir()
        with fixture_settings_home(scratch):
            sizing_rel = cold.build_fixture(root, dirs)
            engine_root = str(Path(__file__).resolve().parents[2])
            env = dict(os.environ)
            env["PYTHONPATH"] = engine_root + os.pathsep + env.get("PYTHONPATH", "")
            report: dict = {"dirs": dirs, "bar_ms": BAR_MS, "warmup": warmup}
            report["phase_split"] = phase_split(root, scratch, sizing_rel, cold.RUN_ID, env, calls)
            report["dominant_phase"] = report["phase_split"]["dominant_phase"]
            if not skip_engine:
                report["engine_calls"] = engine_calls(root, scratch, calls)
                report["failures"] = gate_failures(report["engine_calls"], warmup)
            return report
    finally:
        rmtree_or_raise(scratch, label="ask-gate-warm-bench")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dirs", type=int, default=DEFAULT_DIRS)
    ap.add_argument("--calls", type=int, default=DEFAULT_CALLS)
    ap.add_argument("--warmup", type=int, default=DEFAULT_WARMUP, help="leading engine calls billed but not gated")
    ap.add_argument("--enforce-bar", action="store_true", help=f"exit 2 when a gated call's process ms >= {BAR_MS:.0f}, replies -32004 or is not warm")
    ap.add_argument("--skip-engine", action="store_true", help="phase split only; no engine boot")
    ap.add_argument("--phase-child", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--repo", help=argparse.SUPPRESS)
    ap.add_argument("--params", help=argparse.SUPPRESS)
    ap.add_argument("--out", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.phase_child:
        return _phase_child_main(args.repo, args.params, args.calls, args.out)
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    report = measure(args.dirs, args.calls, args.warmup, args.skip_engine)
    print(json.dumps(report, indent=2, default=str))
    return 2 if args.enforce_bar and report.get("failures") else 0


if __name__ == "__main__":
    sys.exit(main())
