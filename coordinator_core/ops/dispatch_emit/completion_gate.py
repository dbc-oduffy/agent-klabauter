"""Completion gate predicate: why a run's outcome may not be reported complete.

`completion_blockers` is pure (no subprocess, no corpus read). Its last blocker mirrors
`coordinator/bin/run-outcome-audit.py::_judge`, so a run the gate passes is green there.
"""

from __future__ import annotations

from typing import Optional, Sequence

from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED
from coordinator_core.ops.dispatch_emit.halted_run import STATUS_RESUMED
from coordinator_core.ops.dispatch_emit.requirements_ledger import ORIGIN_PM_VERBATIMS
from coordinator_core.verify_coverage.contract import RED_VERDICTS, VERDICTS

JUDGE_AGENT = "coordinator:exit-criterion-judge"
#: Sizes whose roadmap run closes on its fan-out record, with no verify leg in the run.
_ROADMAP_JUDGED_TSHIRTS = ("XL", "XXL")
PM_VERBATIM_ORIGIN = ORIGIN_PM_VERBATIMS

_STANDING = (STATUS_HALTED, STATUS_RESUMED)


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _clause_id(clause) -> str:
    if isinstance(clause, dict):
        return str(clause.get("id") or clause.get("clause") or clause)
    return str(clause)


def _coverage_blockers(criterion: dict) -> list:
    """A met criterion whose recorded coverage report is red; the report is `criterion.coverage`, else the judge's own."""
    if criterion.get("status") != "met":
        return []
    report = criterion.get("coverage")
    if not isinstance(report, dict):
        judge = criterion.get("judge_at_verification")
        report = judge.get("coverage") if isinstance(judge, dict) else None
    if not isinstance(report, dict):
        return ["coverage not reported"] if isinstance(criterion.get("judge_at_verification"), dict) else []
    verdict = report.get("verdict")
    if verdict not in VERDICTS:
        return ["coverage not reported"]
    if verdict not in RED_VERDICTS:
        return []
    missed = report.get("missed_sites")
    sites = ", ".join(str(s) for s in missed[:3]) if isinstance(missed, list) and missed else ""
    return [f"{verdict}: {sites}" if sites else str(verdict)]


def _ruling_blockers(review: dict, halt_marker: Optional[dict]) -> list:
    """Blockers for unresolved PM-ruling findings: `rulings_refused` or `citation_defects` on the review or
    its criterion, and a standing `pm_verbatim_protest` halt (the PM has not ratified it)."""
    criterion = review.get("criterion") if isinstance(review.get("criterion"), dict) else {}
    out: list = []
    for key in ("rulings_refused", "citation_defects"):
        found = review.get(key) or criterion.get(key)
        if found:
            count = len(found) if isinstance(found, (list, tuple, set, dict)) else 1
            out.append(f"unresolved {key.replace('_', ' ')}: {count}")
    if isinstance(halt_marker, dict) and halt_marker.get("halted") == "pm_verbatim_protest":
        if halt_marker.get("status") in _STANDING and not halt_marker.get("ratified_by_pm"):
            out.append("unratified pm_verbatim_protest")
    return out


def _observation_blockers(observations: Sequence) -> list:
    """One `observation open: <id>` blocker per undischarged observation (records from
    `post_commit_observation.open_observations`; a discharged one is skipped)."""
    out: list = []
    for obs in observations:
        if obs.status == "discharged":
            continue
        out.append(f"observation open: {obs.observation_id}")
    return out


def engine_run_summary(engine: Optional[dict]) -> Optional[dict]:
    """The landing reply's view of an `apply_engine_verdict` result: status, reason, exit code and
    output tail; None when no falsifier applied (no criterion, or `not_applicable`)."""
    if not isinstance(engine, dict) or engine.get("status") == "not_applicable":
        return None
    out = {k: engine.get(k) for k in ("status", "reason", "exit_code")}
    out["output_tail"] = str(engine.get("output") or "")[-800:]
    out.update({k: engine[k] for k in ("pending", "commit", "elapsed_secs") if k in engine})
    if engine.get("next"):
        out["next"] = engine["next"]
    return out


def engine_run_blocker(engine: object) -> Optional[str]:
    """The blocker text when *engine* is not an `apply_engine_verdict` result, else None."""
    if isinstance(engine, dict) and _text(engine.get("status")):
        return None
    return "falsifier not run by the engine"


def recorded_engine_run(record: object) -> Optional[dict]:
    """A close-job record's engine result: its criterion's `falsifier.engine_run`, else `inputs.engine_run`."""
    record = record if isinstance(record, dict) else {}
    criterion, inputs = record.get("criterion"), record.get("inputs")
    falsifier = criterion.get("falsifier") if isinstance(criterion, dict) else None
    for found in (
        falsifier.get("engine_run") if isinstance(falsifier, dict) else None,
        inputs.get("engine_run") if isinstance(inputs, dict) else None,
    ):
        if engine_run_blocker(found) is None:
            return found
    return None


def engine_run_owed(record: object) -> bool:
    """True when a close-job record has no engine result, or one a later run may change (`fail`, `indeterminate`)."""
    engine = recorded_engine_run(record)
    return engine is None or engine["status"] in ("fail", "indeterminate")


def completion_blockers(
    *, inline_review: Optional[dict], halt_marker: Optional[dict], observations: Sequence = ()
) -> list:
    """Short blocker strings; empty only when the run is complete and judge-backed.

    `halt_marker` is the `halted.json` payload (status `halted`/`resumed` stands); `inline_review` is the
    run-outcome `inline_review` document (`criterion`, `tests`); `observations` are the run's open
    post-commit observations, each naming a blocker until discharged by a verified receipt.
    """
    blockers: list = []
    if isinstance(halt_marker, dict) and halt_marker.get("status") in _STANDING:
        reason = halt_marker.get("halted") or halt_marker.get("reason") or halt_marker.get("status")
        blockers.append(f"halt standing: {' '.join(str(reason).split())[:120]}")

    review = inline_review if isinstance(inline_review, dict) else {}
    criterion = review.get("criterion")
    criterion = criterion if isinstance(criterion, dict) else {}

    withheld = criterion.get("withheld_clauses")
    if withheld:
        ids = withheld if isinstance(withheld, (list, tuple, set)) else [withheld]
        blockers.append("withheld clause: " + ", ".join(_clause_id(c) for c in ids))
    if criterion.get("status") != "met":
        blockers.append("criterion not met")
    if criterion.get("authored_by") != JUDGE_AGENT:
        blockers.append("verdict not judge-authored")
    falsifier = criterion.get("falsifier")
    falsifier = falsifier if isinstance(falsifier, dict) else {}
    if not _text(falsifier.get("output")):
        blockers.append("no captured falsifier output")
    unrun = engine_run_blocker(falsifier.get("engine_run"))
    if unrun:
        blockers.append(unrun)

    blockers.extend(_coverage_blockers(criterion))
    blockers.extend(_ruling_blockers(review, halt_marker))
    blockers.extend(_observation_blockers(observations))

    tests = review.get("tests")
    tests = tests if isinstance(tests, dict) else {}
    run = tests.get("run")
    tests_ok = tests.get("status") == "pass" and isinstance(run, int) and not isinstance(run, bool) and run > 0
    if not _text(criterion.get("observation")) or not tests_ok:
        blockers.append("not backed")
    return blockers


def roadmap_gate(parent_sizing: object, inline_review: object) -> dict:
    """``{"completion_gate": {"blockers": [...]}}`` for a landed fan-out record whose parent sizing document is XL or
    XXL and whose prime criterion no judge has ruled met; ``{}`` otherwise. The fan-out itself stands: the plans it
    fires are what the judge will rule on."""
    estimate = parent_sizing.get("estimate") if isinstance(parent_sizing, dict) else None
    if not isinstance(estimate, dict) or estimate.get("tshirt") not in _ROADMAP_JUDGED_TSHIRTS:
        return {}
    blockers = completion_blockers(
        inline_review=inline_review if isinstance(inline_review, dict) else None, halt_marker=None
    )
    return {"completion_gate": {"blockers": blockers}} if blockers else {}
