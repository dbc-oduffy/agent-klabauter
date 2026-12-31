"""Compute-only verdicts the composed ask script asks of Python for an XS run: the review waiver and the verify fast path."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.xs_review_waiver import xs_falsifier_ran, xs_review_waived

OP_NAME = "dispatch.xs_verify_verdict"
_DEFAULT_COMMAND = "verify.host_test_leg"
#: Test-leg statuses that count as a pass; a skipped test is not a failure.
_PASS_STATUSES = ("pass", "pass-with-skips")
_JUDGE_REASON = "XS host test leg and review passed"
#: A code-touching XS run with no scoped test target: a refire re-derives the same empty target set.
NO_TARGET_WHY = "the XS run names no scoped test target (set test_targets in the run sizing)"
#: Recorded reason a run whose writes are all non-code owes no test leg.
NO_CODE_NA = "test leg not applicable: every write is non-code (no importable source), so no scoped test target is owed"


def _num(value: Any) -> float:
    """JS `Number(value)` for the shapes a test-leg reply carries; NaN when it is not a number."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except ValueError:
            return math.nan
    return math.nan


def _text(value: Any, default: str) -> str:
    """JS `String(value || default)`: a falsy value (None, empty, zero) takes the default."""
    return str(value) if value else default


def _str_list(value: Any) -> Optional[list[str]]:
    if value is None:
        return []
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    return None


def _waiver(params: dict) -> dict:
    code_paths = _str_list(params.get("review_code_paths"))
    targets = _str_list(params.get("test_targets"))
    if code_paths is None or targets is None:
        return {"error": f"{OP_NAME} waiver requires test_targets and review_code_paths: lists of strings"}
    leg = params.get("leg")
    lines = leg.get("xs_diff_lines") if isinstance(leg, dict) else None
    measured = (
        int(lines)
        if isinstance(lines, (int, float)) and not isinstance(lines, bool) and math.isfinite(lines)
        else None
    )
    ran = xs_falsifier_ran(leg, declares_falsifier=bool(params.get("declares_falsifier")))
    waived = xs_review_waived(
        declared_xs=params.get("arm") == "xs",
        changed_lines=measured,
        code_paths=code_paths,
        scoped_test_targets=bool(targets),
        falsifier_ran=ran,
        xs_tail=bool(params.get("xs_tail")),
    )
    return {"waived": waived, "xs_diff_lines": measured, "falsifier_ran": ran}


def _verify(params: dict) -> dict:
    if not params.get("is_xs_zero_doc") or params.get("fh_deferred"):
        return {"fast": False}
    owed = params.get("owed_ids")
    if not isinstance(owed, list):
        return {"error": f"{OP_NAME} verify requires owed_ids: a list"}
    tests = params.get("tests") if isinstance(params.get("tests"), dict) else None
    missing = params.get("missing")
    wanted = bool(params.get("test_wanted"))
    judged = bool(params.get("judged"))
    passed = bool(
        tests is not None
        and tests.get("status") in _PASS_STATUSES
        and _num(tests.get("tests_run")) > 0
        and _num(tests.get("tests_failed") or 0) == 0
    )
    verdict: dict[str, Any] = {"all_of_pm_ask": True, "conflicts": [], "late_rows": []}
    if tests is not None and not missing and wanted and passed and params.get("reverify_clean"):
        command = _text(tests.get("command"), _DEFAULT_COMMAND)
        summary = _text(tests.get("summary"), "pass")
        passed_text = _text(tests.get("summary"), f"{_DEFAULT_COMMAND} passed")
        verdict["test"] = tests
        verdict["items"] = [
            {
                "id": i,
                "status": "met",
                "wired": True,
                "command": command,
                "observed": summary,
                "evidence": passed_text,
            }
            for i in owed
        ]
        if judged:
            verdict["judge"] = {
                "status": "met",
                "differs_from_baseline": True,
                "observation": passed_text,
                "reason": _JUDGE_REASON,
                "sidecar_path": None,
                "observed": [{"kind": "command", "ref": command, "result": summary}],
                "falsifier": {
                    "present": True,
                    "ran": True,
                    "verdict": "pass",
                    "output": passed_text,
                    "output_anchor": passed_text,
                },
            }
        return {"fast": True, "verify": verdict}
    code_paths = params.get("review_code_paths")
    if not wanted and not missing and params.get("reverify_clean") and isinstance(code_paths, list) and not code_paths:
        verdict["items"] = [
            {"id": i, "status": "met", "wired": True, "command": _DEFAULT_COMMAND, "observed": NO_CODE_NA, "evidence": NO_CODE_NA}
            for i in owed
        ]
        if judged:
            verdict["judge"] = {
                "status": "met",
                "differs_from_baseline": True,
                "observation": NO_CODE_NA,
                "reason": NO_CODE_NA,
                "sidecar_path": None,
                "observed": [{"kind": "command", "ref": _DEFAULT_COMMAND, "result": NO_CODE_NA}],
                "falsifier": {
                    "present": False,
                    "ran": False,
                    "verdict": "not_present",
                    "output": NO_CODE_NA,
                    "output_anchor": NO_CODE_NA,
                },
            }
        return {"fast": True, "verify": verdict}
    if missing:
        why = f"verify artifact missing: {missing}"
    elif not wanted:
        why = NO_TARGET_WHY
    elif tests is None:
        why = "the scoped test leg returned no result"
    elif tests.get("status") not in _PASS_STATUSES:
        why = f"scoped tests {tests.get('status')}"
    elif not _num(tests.get("tests_run")) > 0:
        why = "scoped tests ran zero tests"
    elif _num(tests.get("tests_failed") or 0) != 0:
        why = f"scoped tests failed: {tests.get('tests_failed')}"
    else:
        why = "review left unapplied or failing findings"
    command = _text((tests or {}).get("command"), _DEFAULT_COMMAND)
    verdict["items"] = [
        {
            "id": i, "status": "not_met", "wired": False, "command": command,
            "observed": why, "evidence": why, "remaining": [why],
        }
        for i in owed
    ]
    if judged:
        verdict["judge"] = {
            "status": "not_met",
            "differs_from_baseline": None,
            "observation": why,
            "reason": why,
            "sidecar_path": None,
        }
    return {"fast": True, "verify": verdict}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.xs_verify_verdict": the retired XS review waiver (always unwaived) or the XS verify fast-path verdict, computed in process.

    Params `{mode: "waiver", arm, xs_tail, leg, declares_falsifier, test_targets, review_code_paths}` reply
    `{waived: false, xs_diff_lines, falsifier_ran}` (the review waiver is retired). Params `{mode: "verify", is_xs_zero_doc, missing, fh_deferred,
    test_wanted, tests, reverify_clean, owed_ids, judged, review_code_paths}` (an empty `review_code_paths` list with
    no test target meets every owed row as test-leg not applicable) reply `{fast: true, verify}` (a met or not_met verdict,
    with the judge object when `judged`) or `{fast: false}` when the verify agent path applies. Spawns no process
    and writes nothing; bad input replies `{error}`."""
    params = params if isinstance(params, dict) else {}
    mode = params.get("mode")
    if mode == "waiver":
        return _waiver(params)
    if mode == "verify":
        return _verify(params)
    return {"error": f"{OP_NAME} requires mode: 'waiver' or 'verify'"}
