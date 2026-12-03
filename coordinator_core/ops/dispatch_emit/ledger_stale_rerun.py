"""Rerun the scoped tests of a ledger row whose writes post-date the run's test leg, and record a green leg.

The record is the shape `test_leg_run.main` writes (`test-leg.json` beside `measured-rev.json`, stamped by
`test_leg_freshness`), so `ledger_test_freshness._leg_measured_at` reads it as an ordinary leg. A red,
errored, over-budget, unmeasured or zero-test run writes nothing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence

RERUN_BUDGET_S = 100.0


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
    cause = _unmeasured_cause(result)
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
    return {"green": True, "failing": [], "detail": f"{record['tests_run']} test(s) green over {', '.join(py)}"}
