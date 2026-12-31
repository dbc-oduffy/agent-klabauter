"""Cold process time of `plan.list_stale_executing`, held to the 500 ms bar.

Each sample is a fresh child interpreter making one handler call, measured as
the whole process tree, so the op's imports and any git child are counted.
Prints one JSON line. Exit 1 when `process_ms` is at or over the bar, 2 when a
sample's handler call failed and there is no figure to report.

    python3 -m coordinator_core.benchmarks.list_stale_executing_budget [--repo PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
from pathlib import Path

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time

OP = "plan.list_stale_executing"
BUDGET_MS = 500.0
SAMPLES = 5
THRESHOLD_DAYS = 3
_CHECKOUT = Path(__file__).resolve().parents[2]
_MODULE = "coordinator_core.benchmarks.list_stale_executing_budget"


def _one_call(repo: Path) -> int:
    """Child mode: run the op once and print the reply's paging fields."""
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.warm.entry_seam import OpUnavailableError, reentrant_dispatch

    try:
        reply = reentrant_dispatch(OP, {"threshold_days": THRESHOLD_DAYS}, repo_root=git_common_dir(repo))
    except OpUnavailableError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps({"total_executing": reply.get("total_executing"), "limit": reply.get("limit")}))
    return 0


def _sample(repo: Path, scratch: Path) -> dict:
    """One cold measured call; raises RuntimeError unless the child succeeded."""
    out, err = scratch / "stdout", scratch / "stderr"
    result = single_invocation_tree_process_time(
        [sys.executable, "-m", _MODULE, "--one-call", "--repo", str(repo)],
        cwd=str(_CHECKOUT),
        stdout_path=str(out),
        stderr_path=str(err),
    )
    if result["rc"] != 0:
        tail = err.read_text(encoding="utf-8", errors="replace")[-2000:]
        raise RuntimeError(f"handler call failed, rc={result['rc']}:\n{tail}")
    reply = json.loads(out.read_text(encoding="utf-8").strip().splitlines()[-1])
    return {**result, **reply}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=_CHECKOUT)
    parser.add_argument("--one-call", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = Path(os.path.abspath(args.repo))

    if args.one_call:
        return _one_call(repo)

    try:
        with tempfile.TemporaryDirectory(prefix="list-stale-budget-") as tmp:
            samples = [_sample(repo, Path(tmp)) for _ in range(SAMPLES)]
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 2

    first = samples[0]
    median_ms = statistics.median(s["process_time_ms"] for s in samples)
    process_ms = max(first["process_time_ms"], median_ms)
    print(json.dumps({
        "process_ms": process_ms,
        "wall_ms": max(first["wall_ms"], statistics.median(s["wall_ms"] for s in samples)),
        "first_sample_ms": first["process_time_ms"],
        "median_ms": median_ms,
        "total_executing": first["total_executing"],
        "limit": first["limit"],
    }))
    return 1 if process_ms >= BUDGET_MS else 0


if __name__ == "__main__":
    declare_benchmark_origin()
    sys.exit(main())
