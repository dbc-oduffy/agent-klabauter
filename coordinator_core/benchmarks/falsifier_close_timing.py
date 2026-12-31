"""Time a recorded falsifier, or the landing and no-script close around one; one JSON object per measurement.

    python coordinator_core/benchmarks/falsifier_close_timing.py --falsifier <script> --tree <checkout> [--python <exe>]
    python coordinator_core/benchmarks/falsifier_close_timing.py --close
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home

FALSIFIER_LIMIT_S = 3600.0
SLOW_SLEEP_S = 25
_INSTRUMENT_ERROR_EXIT = 2
VARIANTS = ("slow", "instant")


def _emit(row: dict) -> None:
    print(json.dumps(row), flush=True)


def measure_falsifier(script: Path, tree: Path, python: str) -> dict:
    """Run `<script> <tree>` as a recorded falsifier. `timing` is False when it did not exit by itself or exited 2."""
    from coordinator_core.execute_plan_assemble.falsifier_run import run_recorded_falsifier

    how = f"`{shlex.join([Path(python).as_posix(), script.as_posix(), tree.as_posix()])}`"
    started = time.perf_counter()
    observed = run_recorded_falsifier(how, repo_root=tree, timeout_s=FALSIFIER_LIMIT_S)
    wall = time.perf_counter() - started
    lines = [line for line in observed.output.splitlines() if line.strip()]
    return {
        "name": script.name,
        "wall_seconds": round(wall, 3),
        "exit_code": observed.exit_code,
        "last_line": lines[-1] if lines else "",
        "timing": observed.ran and observed.exit_code != _INSTRUMENT_ERROR_EXIT,
    }


def _timed_op(name: str, variant: str, params: dict, repo_root: Path) -> tuple[dict, dict]:
    """(measurement row, op reply) of one `dispatch.terminal_commit` call in this process."""
    from coordinator_core.warm.entry_seam import op_available, reentrant_dispatch

    op = "dispatch.terminal_commit"
    if not op_available(op):  # also imports the op, so the clock below does not
        raise RuntimeError(f"{op} is not served")
    before = os.times()
    cpu = time.process_time()
    started = time.perf_counter()
    out = reentrant_dispatch(op, params, repo_root=repo_root)
    wall = time.perf_counter() - started
    own = time.process_time() - cpu
    after = os.times()
    children = (after.children_user + after.children_system) - (before.children_user + before.children_system)
    engine = out.get("engine_falsifier") or {}
    row = {
        "name": name,
        "falsifier": variant,
        "wall_seconds": round(wall, 3),
        "process_seconds": round(own, 3),
        # Windows reports no child CPU time.
        "children_process_seconds": None if os.name == "nt" else round(children, 3),
        # A landed commit that also reports an `error` still landed.
        "exit_code": 1 if out.get("error") and not out.get("committed") else 0,
        "error": out.get("error"),
        "engine_status": engine.get("status"),
        "plan_status": out.get("plan_status"),
        "review_stamp": out.get("review_stamp"),
        "nothing_to_commit": bool(out.get("nothing_to_commit")),
        "host": platform.node(),
        "process": "warm",
    }
    return row, out


def _prepare_run(repo: Path, old_script: str, how: str) -> str:
    """Record the criterion falsifier on an unstaged ask run, then stage it; returns the script's repo path."""
    from coordinator_core.benchmarks import terminal_commit_full_path as driver
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        ASK_MANIFEST_MARKER,
        RECORD_DIR_ROOT,
        RUN_DIR_ROOT,
        StageManifest,
    )
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    run_id = driver.ASK_RUN
    (repo / old_script).unlink()
    shutil.rmtree(repo / RUN_DIR_ROOT / run_id)
    (repo / RECORD_DIR_ROOT / run_id).mkdir(parents=True, exist_ok=True)
    rl.start(repo, run_id, all_of_pm_ask=False)
    rl.bind(repo, run_id, driver.ASK_SIZING_REL)

    record = reentrant_dispatch(
        "dispatch.record_falsifier",
        {"run_id": run_id, "authored_by": "bench", "kind": "criterion", "how": how, "expected_when_true": "exit 0"},
        repo_root=repo,
    )
    if not record.get("recorded"):
        raise RuntimeError(f"falsifier not recorded: {record!r}")

    run_rel = f"{RUN_DIR_ROOT}/{run_id}"
    marker_rel = f"{run_rel}/commit-request.txt"
    request = CommitRequest(
        chunks=(ChunkCommit(id="C3", title="t3", paths=("a.py",)),),
        deliverable_id=driver.ASK_DLV,
        plan_path=driver.ASK_PLAN_REL,
    )
    (repo / run_rel).mkdir(parents=True, exist_ok=True)
    (repo / marker_rel).write_text(render_marker(request) + "\n", encoding="utf-8")
    manifest = StageManifest(run_dir=run_rel, rows=(), review_declared_paths=(), marker_path=marker_rel)
    manifest_rel = f"{RECORD_DIR_ROOT}/{run_id}/manifest.json"
    (repo / manifest_rel).write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    script = f"{run_id}.workflow.mjs"
    (repo / script).write_text(f"{ASK_MANIFEST_MARKER}{manifest_rel}\n", encoding="utf-8")
    return script


def measure_close_variant(parent: Path, variant: str) -> tuple[dict, dict]:
    """Land an ask-run fixture built under `parent`, then close it with no script; returns both rows.

    `variant` "slow" makes the recorded falsifier sleep `SLOW_SLEEP_S` at both calls; "instant" does not.
    """
    from coordinator_core.benchmarks import terminal_commit_full_path as driver
    from coordinator_core.ops.ceremony import close_background
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached
    from coordinator_core.ops.dispatch_emit import process_artifact_policy, terminal_commit
    from coordinator_core.session import claims

    parent = Path(parent).resolve()
    engine = Path(__file__).resolve().parents[2]
    outbox = parent / "lessons-outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    noop = parent / "close_job_noop.py"
    noop.write_text("pass\n", encoding="utf-8")

    def launch_noop(ctx) -> bool:
        return spawn_detached(str(engine), str(noop), [ctx.run_id], site_free=True)

    def fixture_claims(sid, cwd=None, *, classes=None) -> tuple:
        return ([("handoff-claims", "b.md")] if sid == driver.SESSION_ID else []), []

    how_code = (
        "import pathlib,sys,time; "
        f"pathlib.Path('scratch/slow').exists() and time.sleep({SLOW_SLEEP_S}); "
        "sys.exit(0 if pathlib.Path('scratch/fixed').exists() else 1)"
    )
    how = f"`{shlex.join([Path(sys.executable).as_posix(), '-c', how_code])}`"
    env = {"LESSON_PROMOTE_OUTBOX_ROOT": str(outbox), "COORDINATOR_SESSION_ID": driver.SESSION_ID}
    # Trap: without the onboarded patch the landing refuses the fixture's delivery note.
    with fixture_settings_home(parent), mock.patch.dict(os.environ, env), \
            mock.patch.object(process_artifact_policy, "hosts_coordinator_state", lambda root: True), \
            mock.patch.object(terminal_commit, "CLOSE_JOB_SCRIPT", str(noop)), \
            mock.patch.object(close_background, "_launch_continuation", launch_noop), \
            mock.patch.object(close_background, "_launch_close_review", lambda ctx: True), \
            mock.patch.object(claims, "list_claims_by_session_checked", fixture_claims):
        repo, old_script = driver.build_ask_fixture(parent)
        (repo / "scratch").mkdir(exist_ok=True)
        script = _prepare_run(repo, old_script, how)
        (repo / "scratch" / "fixed").write_text("", encoding="utf-8")
        if variant == "slow":
            (repo / "scratch" / "slow").write_text("", encoding="utf-8")
        review = copy.deepcopy(driver.INLINE_REVIEW)
        review["criterion"]["register_rows"] = []
        ledger = {"items": [{
            "id": "R1", "status": "met", "wired": True, "command": "wc -l a.py", "observed": "1 a.py",
            "evidence": "the landed file is on disk",
        }]}
        landing, out = _timed_op("landing", variant, {
            "script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
            "inline_review": review, "ledger_verdict": ledger,
        }, repo / ".git")
        if out.get("committed") is not True:
            raise RuntimeError(f"fixture run did not land: {out!r}")
        run_id = (out.get("close") or {}).get("run_id")
        if not run_id:
            raise RuntimeError(f"landing left no close job: {out!r}")
        close, _ = _timed_op("close", variant, {
            "plan_path": driver.ASK_PLAN_REL, "run_id": run_id, "session_id": driver.SESSION_ID,
        }, repo / ".git")
    return landing, close


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--falsifier", type=Path, help="falsifier script, run as `<script> <tree>`")
    mode.add_argument("--close", action="store_true", help="time the landing and the no-script close")
    parser.add_argument("--tree", type=Path, help="existing checkout the falsifier judges")
    parser.add_argument("--python", default=sys.executable, help="interpreter for the falsifier script")
    args = parser.parse_args(argv)

    if args.falsifier is not None:
        if args.tree is None:
            parser.error("--falsifier needs --tree")
        script, tree = args.falsifier.expanduser().resolve(), args.tree.expanduser().resolve()
        if not script.is_file() or not tree.is_dir():
            parser.error("--falsifier must be a file and --tree a directory")
        row = measure_falsifier(script, tree, args.python)
        _emit(row)
        return 0 if row["timing"] else 1

    if args.tree is not None:
        parser.error("--close takes no --tree")
    from coordinator_core.benchmarks.isolated_clone import _rmtree_clearing_readonly

    failed = 0
    for variant in VARIANTS:
        parent = Path(tempfile.mkdtemp(prefix="falsifier-close-"))
        try:
            for row in measure_close_variant(parent, variant):
                _emit(row)
                failed |= row["exit_code"]
        finally:
            try:
                _rmtree_clearing_readonly(parent)
            except OSError:
                pass
    return failed


if __name__ == "__main__":
    declare_benchmark_origin()
    sys.exit(main(sys.argv[1:]))
