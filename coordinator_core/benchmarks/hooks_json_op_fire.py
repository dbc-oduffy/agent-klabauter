"""Fire every op of `hooks_json_op_map.json` through `hook-run` and report process time and spawn count.

Run: `python coordinator_core/benchmarks/hooks_json_op_fire.py [--map PATH] [--image PATH] [--op NAME ...]
[--fires N] [--budget-ms MS] [--out PATH]`. `--image` defaults to `coordinator/bin/hook-run.py` run under
this interpreter; pass the installed `hook-run` executable to measure the registered door. Each op gets its
first committed parity golden event, else a synthetic event from its map row. Process time is the tree CPU
of the job object (Windows) or session (Linux); `procs_seen` is a polled lower bound. A fire counts only
when the door exits 0 and writes a JSON envelope that is not the engine-unreachable pass. Writes nothing
under `state/`; exit 1 when a measured op exceeds the budget, 2 for an unreadable map.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import declare_benchmark_origin

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAP = REPO_ROOT / "coordinator_core" / "hooks" / "hooks_json_op_map.json"
DEFAULT_IMAGE = REPO_ROOT / "coordinator" / "bin" / "hook-run.py"
GOLDEN_DIR = REPO_ROOT / "coordinator_core" / "hooks" / "tests" / "fixtures" / "doe_parity"
DEFAULT_FIRES = 3
DEFAULT_BUDGET_MS = 500.0
_FIRE_TIMEOUT_S = 30
_UNREACHABLE = "guard did not run"
_SOURCE_EVENTS = {"SessionStart": "startup", "SessionEnd": "other"}


def op_rows(doc: dict) -> dict[str, dict]:
    """First map row per unique op, in map order."""
    rows: dict[str, dict] = {}
    for row in doc["rows"]:
        rows.setdefault(row["op"], row)
    return rows


def event_for(row: dict, cwd: str) -> dict:
    """The row script's first committed golden event, else a synthetic event of the row's hook event."""
    stem = row["script"][:-3] if row["script"].endswith(".py") else row["script"]
    for path in sorted(GOLDEN_DIR.glob(f"{stem}.*.json")):
        return json.loads(path.read_text(encoding="utf-8"))["event"]
    matcher = (row["matcher"] or "").split("|")[0]
    event = {
        "hook_event_name": row["event"],
        "session_id": "bench-" + row["op"][len("hooks."):],
        "cwd": cwd,
        "tool_name": matcher if matcher.isalnum() else "Bash",
        "tool_input": {},
    }
    if row["event"] in _SOURCE_EVENTS:
        event["source"] = _SOURCE_EVENTS[row["event"]]
    return event


def _argv(image: Path, op: str) -> list[str]:
    head = [sys.executable, str(image)] if image.suffix == ".py" else [str(image)]
    return [*head, "--stdin-hook", op]


def fire_once(argv: list[str], event: dict, cwd: str) -> dict:
    """One fire inside a capped job: `{ok, process_time_ms, procs_seen, rc, detail}`."""
    from coordinator_core.diagnostics.contained_run import spawn_in_capped_job

    env = {**os.environ, "COORDINATOR_HOOK_CONTEXT": "1"}
    with tempfile.TemporaryFile() as stdin_file, tempfile.TemporaryFile() as stdout_file:
        stdin_file.write(json.dumps(event).encode("utf-8"))
        stdin_file.seek(0)
        proc, close = spawn_in_capped_job(
            argv,
            popen_kwargs={"stdin": stdin_file, "stdout": stdout_file, "stderr": subprocess.DEVNULL,"env": env, "cwd": cwd},
        )
        seen = 1
        try:
            import psutil

            deadline = time.monotonic() + _FIRE_TIMEOUT_S
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    seen = max(seen, 1 + len(psutil.Process(proc.pid).children(recursive=True)))
                except psutil.Error:
                    pass
                time.sleep(0.005)
        except ImportError:
            proc.wait(timeout=_FIRE_TIMEOUT_S)
        try:
            proc.wait(timeout=_FIRE_TIMEOUT_S)
            cpu_s = close.tree_cpu_s()
        finally:
            close()
        stdout_file.seek(0)
        text = stdout_file.read().decode("utf-8", "replace").strip()
    verdict = "ok"
    if proc.returncode != 0:
        verdict = f"rc={proc.returncode}"
    elif cpu_s is None:
        verdict = "no-cpu-accounting"
    else:
        try:
            envelope = json.loads(text) if text else {}
        except ValueError:
            verdict = "non-json-stdout"
        else:
            if _UNREACHABLE in text or not isinstance(envelope, dict):
                verdict = "engine-unreachable-pass"
    return {
        "ok": verdict == "ok",
        "detail": verdict,
        "rc": proc.returncode,
        "process_time_ms": round((cpu_s or 0.0) * 1000, 1),
        "procs_seen": seen,
    }


def measure(op: str, row: dict, image: Path, fires: int, cwd: str) -> dict:
    """Median-of-`fires` result for one op; `ok` only when every fire succeeded."""
    event = event_for(row, cwd)
    results = [fire_once(_argv(image, op), event, cwd) for _ in range(fires)]
    times = sorted(r["process_time_ms"] for r in results)
    return {
        "op": op,
        "status": row["status"],
        "ok": all(r["ok"] for r in results),
        "detail": next((r["detail"] for r in results if not r["ok"]), "ok"),
        "process_time_ms": times[len(times) // 2],
        "procs_seen": max(r["procs_seen"] for r in results),
    }


def render(results: list[dict], budget_ms: float) -> str:
    lines = [f"{'op':<58} {'status':<15} {'ms':>8} {'procs>=':>7}  verdict"]
    for r in results:
        over = r["ok"] and r["process_time_ms"] > budget_ms
        verdict = "OVER BUDGET" if over else r["detail"]
        lines.append(f"{r['op']:<58} {r['status']:<15} {r['process_time_ms']:>8.1f} {r['procs_seen']:>7}  {verdict}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--map", type=Path, default=DEFAULT_MAP)
    parser.add_argument("--image", type=Path, default=DEFAULT_IMAGE)
    parser.add_argument("--op", action="append", default=[])
    parser.add_argument("--fires", type=int, default=DEFAULT_FIRES)
    parser.add_argument("--budget-ms", type=float, default=DEFAULT_BUDGET_MS)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        rows = op_rows(json.loads(args.map.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError) as exc:
        sys.stderr.write(f"hooks_json_op_fire: unreadable map {args.map}: {exc}\n")
        return 2
    unknown = [o for o in args.op if o not in rows]
    if unknown:
        sys.stderr.write(f"hooks_json_op_fire: --op not in the map: {unknown}\n")
        return 2
    declare_benchmark_origin()
    with tempfile.TemporaryDirectory(prefix="hooks-json-op-fire-") as scratch:
        results = [measure(op, rows[op], args.image, args.fires, scratch) for op in (args.op or sorted(rows))]
    sys.stdout.write(render(results, args.budget_ms) + "\n")
    if args.out:
        args.out.write_text(json.dumps({"budget_ms": args.budget_ms, "results": results}, indent=1) + "\n", encoding="utf-8")
    measured = [r for r in results if r["ok"]]
    sys.stdout.write(
        f"measured {len(measured)}/{len(results)}; max {max((r['process_time_ms'] for r in measured), default=0.0):.1f} ms\n"
    )
    return 1 if any(r["process_time_ms"] > args.budget_ms for r in measured) else 0


if __name__ == "__main__":
    sys.exit(main())
