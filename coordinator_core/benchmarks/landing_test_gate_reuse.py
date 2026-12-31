"""Bench: the landing test gate's process time and pytest spawns on a run whose credited leg already tested the tree.

The fixture is a throwaway git repo that declares one repo-wide invariant node over `src/*.py`, a landed
edit under that glob, and a credited `test-leg.json` whose `tested_blobs` equal the tree (test file and
landed path). The timed leg is exactly what `land_run` calls: `landing_integrity.landing_test_gate(root,
params, run_id, live, collect_unrun=True)` then `run_unrun_owed`. `process_time_s` is `time.process_time`
around that leg, never wall clock; `pytest_spawns` counts `subprocess.Popen` constructions whose argv names
the detached `retest_targeted` child (the pytest launcher), and `child_spawns` counts every construction in
the leg. The retest child is replaced by an inert stand-in, so no pytest ever runs. Fixture spawns (git
setup) are outside the counted window.

Run: `python coordinator_core/benchmarks/landing_test_gate_reuse.py --repo-root .`
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

RUN_ID = "warp-bench-landing-gate-reuse-20260101T000000-000000"
TEST_FILE = "t/test_inv.py"
NODE = f"{TEST_FILE}::test_invariant"
PRODUCT = "src/a.py"
RETEST_CHILD_MARK = "retest_targeted"

if __name__ == "__main__":
    _root_arg = None
    for _i, _a in enumerate(sys.argv):
        if _a == "--repo-root" and _i + 1 < len(sys.argv):
            _root_arg = sys.argv[_i + 1]
        elif _a.startswith("--repo-root="):
            _root_arg = _a.split("=", 1)[1]
    sys.path.insert(0, str(Path(_root_arg).resolve()) if _root_arg else str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.win_portability import no_console_creationflags


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True, **no_console_creationflags(),
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def build_fixture(root: Path) -> List[str]:
    """Build the run fixture under `root`; returns the landed paths. The credited leg record's
    `tested_blobs` equal the tree for the test file and the landed path."""
    from coordinator_core.git import commit
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.invariant_measured_paths import DECLARATION_FILE
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path

    _git(root, "init", "-q")
    _write(root, DECLARATION_FILE, json.dumps({NODE: ["src/*.py"]}))
    _write(root, TEST_FILE, "def test_invariant():\n    assert True\n")
    _write(root, PRODUCT, "VALUE = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _write(root, PRODUCT, "VALUE = 2\n")

    paths = [TEST_FILE, PRODUCT]
    blobs = {rel: commit.checkin_blob_sha(root, rel) for rel in paths}
    assert all(blobs.values()), blobs
    leg = {
        "run_id": RUN_ID,
        "status": "pass",
        "status_after": "pass",
        "tests_run": 1,
        "failing": [],
        "tests_ran_at": "2999-01-01T00:00:00+00:00",
        "covered_writes": paths,
        "tested_blobs": blobs,
        "tested_targets": [TEST_FILE],
    }
    rdir = record_dir(root, RUN_ID)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "test-leg.json").write_text(json.dumps(leg), encoding="utf-8")
    params = params_path(root, RUN_ID)
    assert params is not None
    params.parent.mkdir(parents=True, exist_ok=True)
    params.write_text(json.dumps({"run_id": RUN_ID, "script_path": ""}), encoding="utf-8")
    return [PRODUCT]


class _InertChild:
    """Stand-in for a launched child: `Popen` returns it so the detached retest never runs."""

    pid = 0

    def poll(self) -> int:
        return 0


def measure(root: Path, landed: List[str], clock: Callable[[], float] = time.process_time) -> Dict[str, Any]:
    """Time `landing_test_gate` + `run_unrun_owed` as `land_run` calls them, counting `Popen` constructions."""
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    real_popen = subprocess.Popen
    child_spawns = 0
    pytest_spawns = 0

    def counting_popen(*args: Any, **kwargs: Any) -> Any:
        nonlocal child_spawns, pytest_spawns
        child_spawns += 1
        argv = args[0] if args else kwargs.get("args")
        text = " ".join(map(str, argv)) if isinstance(argv, (list, tuple)) else str(argv)
        if RETEST_CHILD_MARK in text:
            pytest_spawns += 1
            return _InertChild()
        return real_popen(*args, **kwargs)

    params: dict = {}
    setattr(subprocess, "Popen", counting_popen)
    try:
        began = clock()
        tested, check = li.landing_test_gate(root, params, RUN_ID, landed, collect_unrun=True)
        tested = li.run_unrun_owed(root, params, RUN_ID, tested)
        took = clock() - began
    finally:
        setattr(subprocess, "Popen", real_popen)
    return {
        "process_time_s": took,
        "pytest_spawns": pytest_spawns,
        "child_spawns": child_spawns,
        "check": check,
        "findings": [f"{f.reason}: {f.detail}" for f in tested],
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", default=".", help="the engine checkout whose coordinator_core is measured")
    parser.add_argument("--keep", action="store_true", help="leave the fixture directory in place")
    args = parser.parse_args(argv)

    work = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="landing-gate-reuse-")
    root = work / "repo"
    root.mkdir()
    try:
        with fixture_settings_home(work):
            landed = build_fixture(root)
            result = measure(root, landed)
    finally:
        if not args.keep:
            rmtree_or_raise(work, label="landing-gate-reuse")
    print(
        f"process_time_s={result['process_time_s']:.4f} pytest_spawns={result['pytest_spawns']} "
        f"child_spawns={result['child_spawns']} check={result['check']}"
    )
    for line in result["findings"]:
        print(f"  finding: {line}")
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
