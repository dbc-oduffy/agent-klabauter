"""Node starts of the same test files with the shared node host off, then on.

Runs one pytest command twice (COORDINATOR_NODE_HOST=count, then unset), merges the per-worker
reports `testing.node_starts` writes, and prints `before`, `after`, `same_outcomes` and `verdict`
as JSON. `processes` is the job-object count: Windows only, null elsewhere. Exit codes: 0 green,
1 red, 3 unmeasured. Test paths are resolved against the repo root.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

from coordinator_core.benchmarks import declare_benchmark_origin, process_load
from coordinator_core.benchmarks import process_load_workload as workload
from coordinator_core.testing import node_starts
from coordinator_core.testing.nested_session_guard import guarded_child_env

__all__ = ["DEFAULT_FILES", "measure", "main"]

DEFAULT_FILES = (
    "coordinator_core/ops/dispatch_emit/tests/test_fan_launcher.py",
    "coordinator_core/ops/dispatch_emit/tests/test_grind_stages.py",
    "coordinator_core/ops/review_mint/tests/test_execute_review.py",
)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_TIMEOUT_S = 3600.0
_EXIT = {"green": 0, "red": 1, "unmeasured": 3}
_OK_RCS = (0, 1)  # a failing test is still a reading
_SUMMED = ("hosts", "native", "served")
_COUNTED = ("native_by_file", "native_by_product", "scripts_by_test")
_SHOWN = 5


def _run_command(argv: list, env: dict, cwd: str) -> dict:
    """`{"processes": int | None}` for one finished run, or `{"unmeasured": reason}`."""
    if os.name != "nt":
        rc = subprocess.run(argv, env=env, cwd=cwd, stdout=subprocess.DEVNULL, check=False).returncode
        return {"processes": None} if rc in _OK_RCS else {"unmeasured": f"pytest exited {rc}"}
    command = workload.Command(argv=tuple(argv), cwd=cwd, env=env, ok_rcs=_OK_RCS, timeout_s=_TIMEOUT_S)
    return process_load.run_unit(workload.Unit(name="node-start-count", commands=(command,), needs_warm=False))


def _merge(reports: list, processes: Optional[int]) -> dict:
    """One run's worker reports as totals; `over` holds what exceeds a per-worker limit."""
    merged: dict = {key: sum(report[key] for report in reports) for key in _SUMMED}
    for key in _COUNTED:
        total: Counter = Counter()
        for report in reports:
            total.update(report[key])
        merged[key] = dict(total)
    merged["outcomes"] = {test: outcome for report in reports for test, outcome in report["outcomes"].items()}
    merged["processes"] = processes
    over = [
        f"{name} started node natively {count} times in one worker (limit {node_starts.LIMIT})"
        for report in reports
        for name, count in report["native_by_file"].items()
        if count > node_starts.LIMIT
    ]
    over += [f"one worker started {report['hosts']} node hosts" for report in reports if report["hosts"] > 1]
    merged["over"] = over
    return merged


def _run_once(mode: Optional[str], argv: list, directory: Path, run: Callable) -> tuple:
    """`(merged, None)` for one pytest run in `mode`, or `(None, reason)`."""
    env = guarded_child_env(os.environ, _REPO_ROOT)
    for name in (node_starts.MODE_VAR, node_starts._DEPTH_VAR):
        env.pop(name, None)
    if mode:
        env[node_starts.MODE_VAR] = mode
    env[node_starts.REPORT_VAR] = str(directory)
    result = run(argv, env, str(_REPO_ROOT))
    if "unmeasured" in result:
        return None, result["unmeasured"]
    try:
        reports = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("node-starts-*.json"))]
        if not reports:
            return None, "no report"
        merged = _merge(reports, result["processes"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        return None, f"unreadable report: {type(error).__name__}"
    return (merged, None) if merged["outcomes"] else (None, "no tests collected")


def _differences(label: str, before: dict, after: dict) -> list:
    tests = sorted(test for test in {*before, *after} if before.get(test) != after.get(test))
    reasons = [f"{label} differ for {test}: {before.get(test)} -> {after.get(test)}" for test in tests[:_SHOWN]]
    if len(tests) > _SHOWN:
        reasons.append(f"{label} differ for {len(tests) - _SHOWN} more tests")
    return reasons


def measure(files: tuple, run: Callable = _run_command) -> dict:
    """`{"before", "after", "same_outcomes", "verdict", "reasons"}` for two pytest runs of `files`.

    A side with no reading is null and makes the verdict unmeasured.
    """
    sides: dict = {}
    reasons: list = []
    with tempfile.TemporaryDirectory(prefix="node-start-count-", ignore_cleanup_errors=True) as scratch:
        arguments = Path(scratch) / "files.txt"
        arguments.write_text("\n".join(files) + "\n", encoding="utf-8")
        argv = [sys.executable, "-m", "pytest", "-q", f"@{arguments}"]
        for side, mode in (("before", "count"), ("after", None)):
            directory = Path(scratch) / side
            directory.mkdir()
            sides[side], reason = _run_once(mode, argv, directory, run)
            if reason:
                reasons.append(f"{side}: {reason}")
    before, after = sides["before"], sides["after"]
    same = None
    if before and after:
        differences = _differences("outcomes", before["outcomes"], after["outcomes"])
        differences += _differences("script counts", before["scripts_by_test"], after["scripts_by_test"])
        same = not differences
        reasons += differences + after["over"]
        verdict = "red" if differences or after["over"] else "green"
    else:
        verdict = "unmeasured"
    shown = (*_SUMMED, "native_by_file", "native_by_product", "processes")
    return {
        **{side: {key: reading[key] for key in shown} if reading else None for side, reading in sides.items()},
        "same_outcomes": same,
        "verdict": verdict,
        "reasons": reasons,
    }


def main(argv: Optional[list] = None, run: Callable = _run_command) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="test files; default: the three node-heavy ones")
    args = parser.parse_args(argv)
    result = measure(tuple(args.files) or DEFAULT_FILES, run=run)
    print(json.dumps(result, indent=2))
    return _EXIT[result["verdict"]]


if __name__ == "__main__":
    declare_benchmark_origin()
    sys.exit(main())
