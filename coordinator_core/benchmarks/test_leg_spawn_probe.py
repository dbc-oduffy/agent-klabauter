"""Test-leg spawn probe: which phase of the test leg eats the budget before pytest spawns.

For a recorded run (`--run-id`) it drives the two production test-leg paths against the live tree as it
stands (nothing is cleaned, stashed or written into the run directory) and prints one JSON line per path:

  dispatch_test_leg  the `dispatch.test_leg` measurement: `test_leg_run` at its `_subprocess_leg` argv shape
                     (no `--measured`), with `ipc._timeout_for("dispatch.test_leg")` reported next to the
                     elapsed time as `op_ceiling_s` / `exceeds_op_ceiling`
  measured_rev       the measured-rev leg: `test_leg_run --measured --run-id <run>`

Each path runs in its own worker process (this module with `--worker`), bounded at budget + 60s, so a hang
is reported (`timed_out`, `stuck_in`) and never inherited. The worker wraps, never edits, the test_leg_run
phase functions and logs spans to an events file as they start, so the phase a hang sits in is known.

    python -m coordinator_core.benchmarks.test_leg_spawn_probe --run-id <run-id>
        [--repo-root PATH] [--budget-s N] [--path dispatch_test_leg|measured_rev]
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

PATHS = ("dispatch_test_leg", "measured_rev")
GRACE_S = 60.0
SPAWN_ARGV_CHARS = 160
SLOWEST = 5


def _events(path: Path) -> list[dict]:
    """The events file's rows, tolerating a torn final line from a killed worker."""
    rows: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return rows


def summarize(rows: list[dict]) -> dict:
    """Per-phase wall time from span rows: `closure_s`, `export_s`, `pytest_spawned_at`, the open span a hang
    sits in (`stuck_in`) and the slowest subprocess spawns."""
    open_spans: dict[int, dict] = {}
    totals: dict[str, float] = {}
    calls: dict[str, int] = {}
    pytest_at: Optional[float] = None
    spawns: list[dict] = []
    for row in rows:
        kind, name = row.get("kind"), row.get("name")
        if kind == "start":
            open_spans[row["id"]] = row
            if name == "pytest" and pytest_at is None:
                pytest_at = row["t"]
        elif kind == "end":
            open_spans.pop(row["id"], None)
            totals[name] = totals.get(name, 0.0) + row["dur"]
            calls[name] = calls.get(name, 0) + 1
            if name == "subprocess":
                spawns.append({"argv": row.get("argv"), "dur": round(row["dur"], 3)})
    spawn_total = len(spawns)
    spawns.sort(key=lambda s: s["dur"], reverse=True)
    inflight = [r for r in open_spans.values() if r.get("name") != "subprocess"]
    stuck = sorted(inflight, key=lambda r: r["t"])[-1]["name"] if inflight else None
    hung_spawn = next((r.get("argv") for r in open_spans.values() if r.get("name") == "subprocess"), None)
    return {
        "closure_s": round(totals.get("dirty_closure", 0.0), 3),
        "export_s": round(totals.get("export_prepare", 0.0), 3),
        "pytest_spawned_at": None if pytest_at is None else round(pytest_at, 3),
        "phases_s": {k: round(v, 3) for k, v in sorted(totals.items()) if k != "subprocess"},
        "phase_calls": {k: v for k, v in sorted(calls.items()) if k != "subprocess"},
        "subprocess_spawns": spawn_total + (1 if hung_spawn else 0),
        "slowest_spawns": spawns[:SLOWEST],
        "stuck_in": stuck,
        "stuck_spawn": hung_spawn,
    }


class _Recorder:
    """Appends span start/end rows (flushed per row) to the events file."""

    def __init__(self, path: Path) -> None:
        self._fh = path.open("a", encoding="utf-8")
        self._t0 = time.monotonic()
        self._next = 0

    def now(self) -> float:
        return time.monotonic() - self._t0

    def start(self, name: str, argv: Optional[str] = None) -> int:
        self._next += 1
        row: dict[str, Any] = {"kind": "start", "id": self._next, "name": name, "t": round(self.now(), 4)}
        if argv is not None:
            row["argv"] = argv
        self._fh.write(json.dumps(row) + "\n")
        self._fh.flush()
        return self._next

    def end(self, span: int, name: str, began: float, argv: Optional[str] = None) -> None:
        row: dict[str, Any] = {"kind": "end", "id": span, "name": name, "dur": round(time.monotonic() - began, 4)}
        if argv is not None:
            row["argv"] = argv
        self._fh.write(json.dumps(row) + "\n")
        self._fh.flush()

    def wrap(self, name: str, fn: Callable) -> Callable:
        def timed(*args, **kwargs):
            span, began = self.start(name), time.monotonic()
            try:
                return fn(*args, **kwargs)
            finally:
                self.end(span, name, began)

        return timed


def _argv_text(args: Any) -> str:
    text = " ".join(str(a) for a in args) if isinstance(args, (list, tuple)) else str(args)
    return text[:SPAWN_ARGV_CHARS]


def _manifest(root: Path, run_id: str) -> tuple[Path, dict]:
    for base in (root / "state" / "warp" / run_id, root / "scratch" / "warp" / run_id):
        path = base / "manifest.json"
        if path.is_file():
            return path, json.loads(path.read_text(encoding="utf-8"))
    raise SystemExit(f"test_leg_spawn_probe: no manifest.json for run {run_id!r} under state/warp or scratch/warp")


def _targets(manifest: dict) -> list[str]:
    for key in ("declared_test_targets", "test_targets"):
        held = manifest.get(key)
        if isinstance(held, list) and held:
            return [t for t in held if isinstance(t, str) and t]
    return []


def _install_probes(rec: _Recorder) -> None:
    """Wrap the test_leg_run phases and the subprocess door in this process; disable result reuse so the
    leg always measures and never writes a record into the run directory."""
    from coordinator_core.ops import test_leg_run as tlr
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.ops.dispatch_emit import test_result_reuse

    test_result_reuse.lookup = lambda *a, **k: None
    test_result_reuse.record = lambda *a, **k: None
    tlr._dirty_closure = rec.wrap("dirty_closure", tlr._dirty_closure)
    tlr._prepare_live = rec.wrap("prepare_live", tlr._prepare_live)
    tlr._own_tree = rec.wrap("own_tree", tlr._own_tree)
    tlr._foreign_untracked_found = rec.wrap("foreign_untracked", tlr._foreign_untracked_found)
    tlr._read_or_produce_measured_rev = rec.wrap("measured_rev_read", tlr._read_or_produce_measured_rev)
    tlr._run_once = rec.wrap("run_once", tlr._run_once)
    tlr._pytest = rec.wrap("pytest", tlr._pytest)
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, test_leg_freshness

    tlr._prior_record = rec.wrap("prior_record", tlr._prior_record)
    tlr._declared_writes = rec.wrap("declared_writes", tlr._declared_writes)
    tlr._flag_fixture_edits = rec.wrap("flag_fixture_edits", tlr._flag_fixture_edits)
    test_leg_freshness.started_stamp = rec.wrap("started_stamp", test_leg_freshness.started_stamp)
    test_result_reuse.key_for = rec.wrap("reuse_key", test_result_reuse.key_for)
    for name in ("_claim_index", "_live_footprints", "_own_claims", "_all_resumed_footprints", "holder_liveness"):
        setattr(co_tenant_owner, name, rec.wrap(f"co_tenant{name}", getattr(co_tenant_owner, name)))
    cov._prepare = rec.wrap("export_prepare", cov._prepare)
    cov._prepare_guarded = rec.wrap("export_prepare_guarded", cov._prepare_guarded)

    real_run = subprocess.run

    def timed_run(args, *a, **k):
        text = _argv_text(args)
        span, began = rec.start("subprocess", text), time.monotonic()
        try:
            return real_run(args, *a, **k)
        finally:
            rec.end(span, "subprocess", began, text)

    subprocess.run = timed_run


def _worker(args: argparse.Namespace) -> int:
    """Run one path in-process, then write the result object to `--result`."""
    root = Path(args.repo_root)
    manifest_path, manifest = _manifest(root, args.run_id)
    rec = _Recorder(Path(args.events))
    _install_probes(rec)
    from coordinator_core.ops import test_leg_run as tlr

    out_dir = Path(tempfile.mkdtemp(prefix="test-leg-spawn-probe-"))
    out = out_dir / "test-leg.measure.json"
    extra: dict[str, Any] = {}
    if args.path == "dispatch_test_leg":
        from coordinator_core import ipc
        from coordinator_core.ops import dispatch_test_leg as dtl

        targets = dtl._plan_test_targets(manifest_path, root)
        extra = {"op_ceiling_s": ipc._timeout_for("dispatch.test_leg"), "dispatch_leg_timeout_s": dtl.LEG_TIMEOUT_S}
        argv = ["--repo-root", str(root), "--out", str(out), "--budget-s", str(args.budget_s), "--", *targets]
    else:
        targets = _targets(manifest)
        argv = ["--measured", "--run-id", args.run_id, "--repo-root", str(root), "--out", str(out),
                "--budget-s", str(args.budget_s), "--", *targets]
    extra["targets"] = targets
    began = time.monotonic()
    with contextlib.redirect_stdout(io.StringIO()):
        rc = tlr.main(argv)
    elapsed = round(time.monotonic() - began, 3)
    try:
        result = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = {}
    verdict = result.get("status_after", result.get("status"))
    extra.update(
        exit_code=rc, elapsed_s=elapsed, tests_run=result.get("tests_run"), verdict=verdict,
        zero_run_cause=result.get("zero_run_cause"), over_budget=result.get("over_budget"),
        export_failed=result.get(tlr.EXPORT_FAILED_KEY), summary=str(result.get("summary") or "")[:300] or None)
    Path(args.result).write_text(json.dumps(extra), encoding="utf-8")
    return 0


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def probe(run_id: str, path: str, root: Path, budget_s: float) -> dict:
    """Run `path` for `run_id` in a bounded worker; the probe's own bound is `budget_s` + 60s."""
    bound = budget_s + GRACE_S
    with tempfile.TemporaryDirectory(prefix="test-leg-spawn-probe-run-") as tmp:
        events, result_file = Path(tmp) / "events.jsonl", Path(tmp) / "result.json"
        cmd = [sys.executable, "-m", "coordinator_core.benchmarks.test_leg_spawn_probe", "--worker", "--run-id", run_id,
               "--path", path, "--repo-root", str(root), "--budget-s", str(budget_s), "--events", str(events),
               "--result", str(result_file)]
        kwargs: dict[str, Any] = dict(no_console_creationflags())
        if os.name == "posix":
            kwargs["start_new_session"] = True
        began = time.monotonic()
        proc = subprocess.Popen(cmd, cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, **kwargs)
        timed_out = False
        stderr = ""
        try:
            _, stderr = proc.communicate(timeout=bound)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(proc)
            try:
                _, stderr = proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):
                stderr = ""
        wall = round(time.monotonic() - began, 3)
        try:
            held = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = {}
        phases = summarize(_events(events))
    line: dict[str, Any] = {
        "run_id": run_id, "path": path, "closure_s": phases["closure_s"], "export_s": phases["export_s"],
        "pytest_spawned_at": phases["pytest_spawned_at"], "tests_run": held.get("tests_run"),
        "verdict": held.get("verdict") if held else ("probe-timeout" if timed_out else "probe-worker-failed"),
        "timed_out": timed_out, "probe_bound_s": bound, "wall_s": wall,
    }
    for key in ("op_ceiling_s", "dispatch_leg_timeout_s", "elapsed_s", "exit_code", "zero_run_cause", "over_budget",
                "export_failed", "summary"):
        if held.get(key) is not None:
            line[key] = held[key]
    if "op_ceiling_s" in held:
        spawned = phases["pytest_spawned_at"]
        line["exceeds_op_ceiling"] = bool(timed_out or wall > held["op_ceiling_s"])
        line["pytest_after_op_ceiling"] = None if spawned is None else spawned > held["op_ceiling_s"]
    line.update(phases_s=phases["phases_s"], phase_calls=phases["phase_calls"], subprocess_spawns=phases["subprocess_spawns"],
                slowest_spawns=phases["slowest_spawns"], stuck_in=phases["stuck_in"], stuck_spawn=phases["stuck_spawn"],
                target_count=len(held.get("targets") or []))
    if not held and stderr.strip():
        line["worker_stderr_tail"] = stderr.strip()[-600:]
    return line


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="test_leg_spawn_probe")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repo-root", default=str(_REPO))
    parser.add_argument("--budget-s", type=float, default=None)
    parser.add_argument("--path", choices=PATHS)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--events")
    parser.add_argument("--result")
    args = parser.parse_args(argv)
    if args.budget_s is None:
        from coordinator_core.ops.test_leg_run import TEST_LEG_MINUTES_BUDGET

        args.budget_s = TEST_LEG_MINUTES_BUDGET * 60.0
    if args.worker:
        if not (args.path and args.events and args.result):
            parser.error("--worker needs --path, --events and --result")
        return _worker(args)
    declare_benchmark_origin()
    for path in ([args.path] if args.path else PATHS):
        print(json.dumps(probe(args.run_id, path, Path(args.repo_root), args.budget_s)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
