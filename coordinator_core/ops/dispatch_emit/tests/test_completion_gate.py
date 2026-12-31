"""completion_blockers: each blocker fires alone, and a backed outcome yields none."""

from coordinator_core.ops.dispatch_emit import completion_gate as cg
from coordinator_core.ops.dispatch_emit.requirements_ledger import ORIGIN_PM_VERBATIMS
from coordinator_core.verify_coverage.contract import RED_VERDICTS


def _review(**crit):
    criterion = {
        "status": "met",
        "authored_by": cg.JUDGE_AGENT,
        "observation": "wired end to end",
        "falsifier": {"output": "3 passed", "engine_run": {"status": "pass"}},
        "withheld_clauses": [],
    }
    criterion.update(crit)
    return {"criterion": criterion, "tests": {"status": "pass", "run": 3, "failed": 0}}


def test_backed_run_has_no_blockers():
    assert cg.completion_blockers(inline_review=_review(), halt_marker=None) == []


def test_engine_run_summary_shows_pending_commit_and_elapsed_when_present():
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_summary

    extra = {"pending": True, "commit": "c", "elapsed_secs": 21.0}
    assert extra.items() <= engine_run_summary({"status": "pass", **extra}).items()
    assert not set(extra) & set(engine_run_summary({"status": "pass"}))


def test_constants():
    assert cg.JUDGE_AGENT == "coordinator:exit-criterion-judge"
    assert cg.PM_VERBATIM_ORIGIN == ORIGIN_PM_VERBATIMS


def test_halt_standing_for_halted_and_resumed_not_landed():
    for status in ("halted", "resumed"):
        out = cg.completion_blockers(inline_review=_review(), halt_marker={"status": status, "halted": "gate red"})
        assert out == ["halt standing: gate red"]
    assert cg.completion_blockers(inline_review=_review(), halt_marker={"status": "landed"}) == []


def test_withheld_clause():
    out = cg.completion_blockers(inline_review=_review(withheld_clauses=["c1", "c2"]), halt_marker=None)
    assert out == ["withheld clause: c1, c2"]


def test_criterion_not_met():
    assert cg.completion_blockers(inline_review=_review(status="not_met"), halt_marker=None) == ["criterion not met"]


def test_not_judge_authored():
    out = cg.completion_blockers(inline_review=_review(authored_by="coordinator:executor"), halt_marker=None)
    assert out == ["verdict not judge-authored"]


def test_no_falsifier_output():
    ran = {"status": "pass"}
    for fals in ({"output": "  ", "engine_run": ran}, {"engine_run": ran}):
        out = cg.completion_blockers(inline_review=_review(falsifier=fals), halt_marker=None)
        assert out == ["no captured falsifier output"]
    out = cg.completion_blockers(inline_review=_review(falsifier=None), halt_marker=None)
    assert out == ["no captured falsifier output", "falsifier not run by the engine"]


def test_a_falsifier_the_engine_never_ran_blocks():
    for fals in ({"output": "3 passed"}, {"output": "3 passed", "engine_run": {}}, {"output": "3 passed", "engine_run": "pass"}):
        out = cg.completion_blockers(inline_review=_review(falsifier=fals), halt_marker=None)
        assert out == ["falsifier not run by the engine"]


def test_not_backed_blank_observation_or_tests():
    assert cg.completion_blockers(inline_review=_review(observation=" "), halt_marker=None) == ["not backed"]
    review = _review()
    review["tests"] = {"status": "pass", "run": 0}
    assert cg.completion_blockers(inline_review=review, halt_marker=None) == ["not backed"]
    review["tests"] = {"status": "fail", "run": 3}
    assert cg.completion_blockers(inline_review=review, halt_marker=None) == ["not backed"]


def test_met_over_a_red_coverage_report_blocks_for_every_red_verdict():
    for verdict in RED_VERDICTS:
        review = _review(coverage={"verdict": verdict, "missed_sites": ["tools/b/y.py", "tools/c.py"]})
        out = cg.completion_blockers(inline_review=review, halt_marker=None)
        assert out == [f"{verdict}: tools/b/y.py, tools/c.py"]
    assert cg.completion_blockers(inline_review=_review(coverage={"verdict": "SCOPE_SMALLER_THAN_REQUIREMENT"}), halt_marker=None) == [
        "SCOPE_SMALLER_THAN_REQUIREMENT"
    ]


def test_a_covered_or_absent_coverage_report_does_not_block():
    assert cg.completion_blockers(inline_review=_review(coverage={"verdict": "COVERED"}), halt_marker=None) == []
    assert cg.completion_blockers(inline_review=_review(coverage=None), halt_marker=None) == []


def test_the_judges_own_coverage_in_judge_at_verification_blocks_too():
    review = _review(judge_at_verification={"coverage": {"verdict": "REQUIREMENT_SCOPE_UNDECLARED"}})
    assert cg.completion_blockers(inline_review=review, halt_marker=None) == ["REQUIREMENT_SCOPE_UNDECLARED"]


def test_a_judge_result_that_omits_coverage_blocks_a_met_criterion():
    review = _review(judge_at_verification={"verdict": "met"})
    assert cg.completion_blockers(inline_review=review, halt_marker=None) == ["coverage not reported"]
    covered = _review(judge_at_verification={"coverage": {"verdict": "COVERED"}})
    assert cg.completion_blockers(inline_review=covered, halt_marker=None) == []


def test_a_coverage_report_without_a_known_verdict_blocks_a_met_criterion():
    for report in ({}, {"verdict": "MAYBE"}, {"verdict": None, "missed_sites": []}):
        out = cg.completion_blockers(inline_review=_review(coverage=report), halt_marker=None)
        assert out == ["coverage not reported"]


def test_a_not_met_criterion_with_red_coverage_adds_no_second_blocker():
    review = _review(status="not_met", coverage={"verdict": "SCOPE_SMALLER_THAN_REQUIREMENT"})
    assert cg.completion_blockers(inline_review=review, halt_marker=None) == ["criterion not met"]


def _obs(status="open", observation_id="run-1--C4-post-land-proof"):
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit.post_commit_observation import Observation

    return Observation(
        observation_id=observation_id, run_id="run-1", row_id="C4-post-land-proof",
        landed_sha="a" * 40, landed_tree="b" * 40, recheck="", status=status, path=Path("x.yaml"),
    )


def test_open_observation_blocks_completion():
    out = cg.completion_blockers(inline_review=_review(), halt_marker=None, observations=[_obs()])
    assert out == ["observation open: run-1--C4-post-land-proof"]


def test_discharged_observation_does_not_block():
    out = cg.completion_blockers(inline_review=_review(), halt_marker=None, observations=[_obs(status="discharged")])
    assert out == []


def test_observations_omitted_leaves_blockers_unchanged():
    assert cg.completion_blockers(inline_review=None, halt_marker=None) == cg.completion_blockers(
        inline_review=None, halt_marker=None, observations=()
    )


def test_missing_review_reports_every_review_blocker():
    out = cg.completion_blockers(inline_review=None, halt_marker=None)
    assert out == [
        "criterion not met",
        "verdict not judge-authored",
        "no captured falsifier output",
        "falsifier not run by the engine",
        "not backed",
    ]
