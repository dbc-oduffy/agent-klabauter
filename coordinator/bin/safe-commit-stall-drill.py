#!/usr/bin/env python3
"""Live drill: a scoped `coordinator-safe-commit` of one declared path in a repo with a large dirty
tree outside it, through the warm pool, read back with a fresh `warm.request_status`.

    python coordinator/bin/safe-commit-stall-drill.py --json [--dirty N] [--engine-root PATH]

The scratch repo lives under the `paths.scratch_root` machine-local key (an unset key is a refusal
naming it) and holds `--dirty` untracked files outside the one declared path (default 100000). Nothing
commits outside that repo. `COORDINATOR_WARM` is removed from the child environment so the op takes the
warm pool. `--json` prints one object:

  wall_secs            wrapper start to wrapper exit
  op_secs              dispatch claim appearing to the HEAD move (the op's own time), None if no commit
  process_ms           wrapper process CPU time (user+system, sampled; a lower bound)
  porcelain_records    record count of the wrapper's `porcelain_records` report
  porcelain_outside    records not under the declared path (0 once status is scoped)
  request_status       {outcome, verdict, sha} from `warm.request_status` for the dispatch key
  committed            HEAD moved
  stalled              wall_secs past `--budget` (the 30s invoke budget by default)

Exit 0 when the commit landed, the request settled to `committed`, no unscoped record was reported and
the run stayed inside the budget; 1 otherwise; 2 on a refused precondition.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DECLARED = "declared/target.txt"
_DEFAULT_DIRTY = 100_000
_FILES_PER_DIR = 500
_INVOKE_BUDGET_SECS = 30.0
_CPU_SAMPLE_SECS = 0.02


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def _kill_drill() -> Any:
    """The sibling kill drill, loaded by path (its filename is not an importable module name)."""
    spec = importlib.util.spec_from_file_location("safe_commit_kill_drill", _HERE / "safe-commit-kill-drill.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("safe-commit-kill-drill.py is not loadable beside this drill")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def scratch_base(kill) -> Path:
    """`<paths.scratch_root>/safe-commit-stall-drill`; refuses naming the key when it is unset."""
    return kill.scratch_base().parent / "safe-commit-stall-drill"


def make_repo(base: Path, kill, dirty: int) -> Path:
    """A scratch repo: one committed declared file edited since, plus `dirty` untracked files outside it."""
    root = base / f"stall-{uuid.uuid4().hex[:8]}"
    (root / "declared").mkdir(parents=True)
    kill._git(root, "init", "-q")
    kill._git(root, "config", "user.email", "drill@example.invalid")
    kill._git(root, "config", "user.name", "stall-drill")
    kill._git(root, "config", "core.autocrlf", "false")
    (root / _DECLARED).write_text("v1\n", encoding="utf-8", newline="\n")
    kill._git(root, "add", "--", _DECLARED)
    kill._git(root, "commit", "-q", "-m", "seed")
    (root / _DECLARED).write_text("v2\n", encoding="utf-8", newline="\n")
    for i in range(dirty):
        folder = root / "noise" / f"d{i // _FILES_PER_DIR:05d}"
        if i % _FILES_PER_DIR == 0:
            folder.mkdir(parents=True, exist_ok=True)
        (folder / f"f{i}.txt").write_bytes(b"x\n")
    return root


def run_wrapper(root: Path, kill, claims: Path, claim_timeout: float) -> dict:
    """Run the official wrapper on `_DECLARED`; time it, sample its CPU, and note the op's own window."""
    import psutil

    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_WARM"}
    env.update(kill._THREAD_CAPS)
    env["COORDINATOR_SESSION_ID"] = str(uuid.uuid4())
    argv = [_python(), str(_REPO_ROOT / "coordinator" / "bin" / "coordinator-safe-commit.py"), "stall drill commit", "--", _DECLARED]
    head0 = kill._head(root)
    before = kill._claims(claims)
    started = time.monotonic()
    # Output goes to files: the wrapper's report can exceed a pipe buffer while this loop only polls.
    out_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    err_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(argv, cwd=str(root), env=env, stdout=out_file, stderr=err_file, text=True, creationflags=_NO_WINDOW)
    ps = psutil.Process(proc.pid)
    cpu = 0.0
    key: Optional[str] = None
    claim_at: Optional[float] = None
    moved_at: Optional[float] = None
    while proc.poll() is None:
        try:
            t = ps.cpu_times()
            cpu = max(cpu, t.user + t.system)
        except psutil.Error:
            pass
        if key is None:
            fresh = [k for k in kill._claims(claims) if k not in before]
            if fresh:
                key, claim_at = fresh[0], time.monotonic()
        elif moved_at is None and kill._head(root) != head0:
            moved_at = time.monotonic()
        time.sleep(_CPU_SAMPLE_SECS)
    out_file.seek(0)
    err_file.seek(0)
    out, err = out_file.read(), err_file.read()
    out_file.close()
    err_file.close()
    wall = time.monotonic() - started
    if moved_at is None and kill._head(root) != head0:
        moved_at = time.monotonic()
    return {
        "key": key,
        "wall_secs": round(wall, 3),
        "op_secs": round(moved_at - claim_at, 3) if (moved_at and claim_at) else None,
        "process_ms": round(cpu * 1000.0, 1),
        "returncode": proc.returncode,
        "committed": kill._head(root) != head0,
        "stdout_tail": out[-300:],
        "stderr": err,
    }


def porcelain_counts(stderr: str) -> "tuple[Optional[int], Optional[int]]":
    """`(records, records outside the declared path)` from the wrapper's `porcelain_records` JSON line."""
    for line in reversed(stderr.splitlines()):
        line = line.strip()
        if not line.startswith("{") or "porcelain_records" not in line:
            continue
        try:
            records = json.loads(line).get("porcelain_records")
        except ValueError:
            continue
        if records is None:
            return None, None
        outside = [r for r in records if _DECLARED not in r]
        return len(records), len(outside)
    return None, None


def request_status(root: Path, kill, key: Optional[str], settle: float) -> dict:
    """`{outcome, verdict, sha}` from a fresh `warm.request_status` process; `no_key` when none was claimed."""
    if not key:
        return {"outcome": "no_key", "verdict": None, "sha": None}
    answer = kill.poll_status(root, key, settle)
    land = answer.get("land_record") or {}
    return {
        "outcome": land.get("verdict") or answer.get("state") or "unresolved",
        "verdict": land.get("verdict"),
        "sha": land.get("sha"),
    }


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="safe-commit-stall-drill", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="print the result object as JSON")
    parser.add_argument("--dirty", type=int, default=_DEFAULT_DIRTY, help="untracked files outside the declared path")
    parser.add_argument("--engine-root", type=Path, default=None, help="engine clone whose dispatch-claims dir to watch (default: this clone)")
    parser.add_argument("--budget", type=float, default=_INVOKE_BUDGET_SECS, help="invoke budget seconds a run must stay inside")
    parser.add_argument("--claim-timeout", type=float, default=60.0)
    parser.add_argument("--settle", type=float, default=30.0, help="seconds to re-poll warm.request_status for a verdict")
    parser.add_argument("--keep", action="store_true", help="keep the scratch repo")
    args = parser.parse_args(argv)
    kill = _kill_drill()
    try:
        base = scratch_base(kill)
        claims = kill.claim_dir(args.engine_root)
    except kill.DrillRefusal as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    kill.ensure_root_entry(base, "safe-commit-stall-drill")
    root = None
    try:
        root = make_repo(base, kill, args.dirty)
        run = run_wrapper(root, kill, claims, args.claim_timeout)
        records, outside = porcelain_counts(run.pop("stderr"))
        status = request_status(root, kill, run["key"], args.settle)
        result = {
            "dirty_outside": args.dirty,
            "wall_secs": run["wall_secs"],
            "op_secs": run["op_secs"],
            "process_ms": run["process_ms"],
            "porcelain_records": records,
            "porcelain_outside": outside,
            "request_status": status,
            "committed": run["committed"],
            "returncode": run["returncode"],
            "stalled": run["wall_secs"] > args.budget,
        }
    finally:
        if root is not None and not args.keep:
            shutil.rmtree(base, ignore_errors=True)
    print(json.dumps(result, indent=None if args.json else 2))
    ok = (
        result["committed"]
        and status["outcome"] == "committed"
        and bool(status["sha"])
        and result["porcelain_outside"] == 0
        and not result["stalled"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
