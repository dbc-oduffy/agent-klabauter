"""Rerun the scoped tests of a ledger row whose writes post-date the run's test leg, and record a green leg.

The record is the shape `test_leg_run.main` writes (`test-leg.json` beside `measured-rev.json`, stamped by
`test_leg_freshness`), so `ledger_test_freshness._leg_measured_at` reads it as an ordinary leg. A red,
errored, over-budget, unmeasured or zero-test run writes nothing.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence

RERUN_BUDGET_S = 100.0

#: Seconds a warm land waits on the detached rerun before answering "still running"; well inside the 30s op.
WARM_WAIT_S = 12.0

#: A detached rerun that left no result this long after it started is dead; a later land starts a fresh one.
PENDING_TTL_S = RERUN_BUDGET_S + 60.0

RESULT_NAME = "stale-rerun.json"
PENDING_NAME = "stale-rerun.pending.json"


def _python_writes(writes: Sequence[str]) -> list[str]:
    return sorted({str(w).replace("\\", "/") for w in writes if str(w).endswith(".py")})


def _refusal(detail: str, failing: Sequence[str] = ()) -> dict:
    return {"green": False, "failing": list(failing), "detail": detail}


def _unmeasured_cause(result: Mapping) -> Optional[str]:
    """Why `result` is not a green measured leg, None when it is one."""
    if result.get("over_budget"):
        return "the rerun went over budget"
    if result.get("status_after") not in ("pass", "pass-with-skips"):
        cause = result.get("zero_run_cause") or result.get("summary") or "the scoped tests did not pass"
        return f"the rerun is not green: {cause}"
    ran = result.get("tests_run")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0:
        return "the rerun collected zero tests"
    if result.get("failing"):
        return "the rerun names failing tests"
    return None


def _foreign_dependency(result: Mapping) -> Optional[dict]:
    """`{"peer_path": ...}` when `result` is a zero-run caused only by a peer's dirty file, else None."""
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import ZERO_RUN_FOREIGN_DEPENDENCY

    if result.get("zero_run_cause") != ZERO_RUN_FOREIGN_DEPENDENCY or result.get("over_budget"):
        return None
    split = result.get("foreign_split")
    peer = split.get("peer_path") if isinstance(split, Mapping) else None
    if not isinstance(peer, str) or not peer or result.get("failing"):
        return None
    return {"peer_path": peer}


def rerun_stale_tests(root: Path, run_dir: Path, run_id: str, writes: Sequence[str]) -> dict:
    """Run the tests scoped to `writes` and, when green, stamp a `test-leg.json` for `run_id`.

    Returns `{"green": bool, "failing": [node ids], "detail": str}`. Contract: only `.py` writes are tested
    (the touched tests and the direct importers of each touched module, in the shared-clone mirror with the
    run's own blobs overlaid); a row with no python write has nothing to run and is not green. The leg record
    lands at `measured_rev_record_path(root, run_id).parent`; `run_dir` names the run's working directory
    and is read only for the report. Never raises: any failure to measure is a not-green result.
    """
    from coordinator_core.ops import test_leg_run
    from coordinator_core.ops.dispatch_emit import landing_integrity, test_leg_freshness
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import TESTS_RAN_AT_KEY

    root = Path(root)
    py = _python_writes(writes)
    if not py:
        return _refusal("no python write to test: a non-python row has no scoped test to rerun")
    try:
        out = measured_rev_record_path(root, run_id).parent / landing_integrity.TEST_LEG_RECORD
        measured_at, head_at_start = test_leg_freshness.started_stamp(root, None)
        result = test_leg_run.run(
            [], base_sha="HEAD", head_sha=None, base_export_out=None, budget_s=RERUN_BUDGET_S,
            cwd=str(root), touched=py, run_id=run_id, declared_run=run_id,
        )
    except Exception as exc:  # noqa: BLE001 -- an unmeasurable rerun is a refusal, never a crash
        return _refusal(f"the rerun could not run: {type(exc).__name__}: {exc}"[:300])
    failing = [str(i) for i in result.get("failing") or []]
    foreign = _foreign_dependency(result)
    cause = None if foreign else _unmeasured_cause(result)
    if cause is not None:
        return _refusal(f"{cause} (run {run_id}, dir {run_dir})", failing)
    mirror = result.get("own_tree")
    mirror_at = mirror.get("at") if isinstance(mirror, dict) else None
    record = test_leg_freshness.stamp(dict(result), measured_at=measured_at, head_sha=mirror_at or head_at_start)
    record[TESTS_RAN_AT_KEY] = datetime.now(timezone.utc).isoformat()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record) + "\n", encoding="utf-8")
    except OSError as exc:
        return _refusal(f"the rerun was green but its leg record could not be written: {exc}"[:300])
    if foreign:
        return {"green": True, "failing": [], "foreign_dependency": foreign,
                "detail": f"no test ran: depends on a peer's uncommitted {foreign['peer_path']} (zero_run_cause {result.get('zero_run_cause')})"}
    return {"green": True, "failing": [], "detail": f"{record['tests_run']} test(s) green over {', '.join(py)}"}


def _state_dir(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    return measured_rev_record_path(Path(root), run_id).parent


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: Mapping) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _usable_result(root: Path, run_id: str, py: Sequence[str]) -> Optional[dict]:
    """The detached rerun's finished result when it covers `py` and no write was edited after it started."""
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import last_edit_at, _parse_aware

    data = _read_json(_state_dir(root, run_id) / RESULT_NAME)
    if not data or sorted(data.get("writes") or []) != list(py):
        return None
    started = _parse_aware(data.get("started_at"))
    edited = last_edit_at(root, py)
    if started is None or (edited is not None and edited > started):
        return None
    return {"green": bool(data.get("green")), "failing": list(data.get("failing") or []), "detail": str(data.get("detail") or "")}


def _pending_live(root: Path, run_id: str, py: Sequence[str]) -> bool:
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import _parse_aware

    data = _read_json(_state_dir(root, run_id) / PENDING_NAME)
    if not data or sorted(data.get("writes") or []) != list(py):
        return False
    started = _parse_aware(data.get("started_at"))
    return started is not None and (datetime.now(timezone.utc) - started).total_seconds() < PENDING_TTL_S


def _spawn_detached(root: Path, run_dir: Path, run_id: str, py: Sequence[str]) -> bool:
    """One detached child running `main`; False when it could not be launched. Never raises."""
    import subprocess

    from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn, register_spawn
    from coordinator_core.ops.ceremony import detached_spawn as ds

    try:
        exe = ds._resolve_python_exe()
        if not exe:
            return False
        admission = admit_before_spawn("ledger-stale-rerun-pytest", 0.9)
        if not admission.admitted:
            return False
        kwargs: dict = {"start_new_session": True} if hasattr(os, "fork") else {"creationflags": ds._windows_detached_flags()}
        argv = [exe, "-m", __name__, "--root", str(root), "--run-dir", str(run_dir), "--run-id", run_id, "--writes", *py]
        child = subprocess.Popen(
            argv, cwd=str(root), env=ds._child_env(str(root), None),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **kwargs,
        )
    except Exception:  # noqa: BLE001 -- an unlaunchable rerun is a not-green answer, never a crash
        return False
    try:
        register_spawn(admission.key, admission.peak_gib, child.pid)
    except Exception:  # noqa: BLE001 -- the child is already running; a failed reservation never reports it unlaunched
        pass
    return True


def rerun_deferred(
    root: Path, run_dir: Path, run_id: str, writes: Sequence[str], wait_s: float = WARM_WAIT_S,
) -> dict:
    """`rerun_stale_tests` run by a detached child so no pytest occupies the calling op.

    Reuses a finished result no write post-dates, else starts one child (none when a live one covers the same
    writes) and waits at most `wait_s` for its result. Returns `rerun_stale_tests`'s shape plus
    `pending: True` when the child is still running: a later call reads its result without a new run.
    """
    root = Path(root)
    py = _python_writes(writes)
    if not py:
        return _refusal("no python write to test: a non-python row has no scoped test to rerun")
    try:
        found = _usable_result(root, run_id, py)
        if found is not None:
            return found
        if not _pending_live(root, run_id, py):
            state = _state_dir(root, run_id)
            (state / RESULT_NAME).unlink(missing_ok=True)
            _write_json(state / PENDING_NAME, {"writes": py, "started_at": datetime.now(timezone.utc).isoformat()})
            if not _spawn_detached(root, Path(run_dir), run_id, py):
                (state / PENDING_NAME).unlink(missing_ok=True)
                return _refusal("the rerun could not be started in the background")
        deadline = time.monotonic() + max(wait_s, 0.0)
        while True:
            found = _usable_result(root, run_id, py)
            if found is not None:
                return found
            if time.monotonic() >= deadline:
                return {**_refusal("the engine rerun is still running in the background"), "pending": True}
            time.sleep(0.25)
    except OSError as exc:
        return _refusal(f"the background rerun state could not be read or written: {exc}"[:300])


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Detached child entry: run the scoped tests and leave `stale-rerun.json` beside the leg record."""
    import argparse

    ap = argparse.ArgumentParser(prog="ledger_stale_rerun")
    ap.add_argument("--root", required=True)
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--writes", nargs="+", required=True)
    args = ap.parse_args(argv)
    root = Path(args.root)
    pending = _read_json(_state_dir(root, args.run_id) / PENDING_NAME) or {}
    started_at = pending.get("started_at") or datetime.now(timezone.utc).isoformat()
    result = rerun_stale_tests(root, Path(args.run_dir), args.run_id, args.writes)
    _write_json(
        _state_dir(root, args.run_id) / RESULT_NAME,
        {**result, "writes": _python_writes(args.writes), "started_at": started_at,
         "finished_at": datetime.now(timezone.utc).isoformat()},
    )
    (_state_dir(root, args.run_id) / PENDING_NAME).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
