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
