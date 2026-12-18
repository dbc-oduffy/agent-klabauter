"""Pre-planning is reused for a markerless run whose commissions are settled: answered or marked not_needed, with an absolute-sizing found file and an existing plan."""
import json

from coordinator_core.ops.dispatch_emit import ask_compose as ac
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

SIZING = "state/sizings/2026-12/2026-12-10-demo-20dfe8.yaml"
RUN = "warp-2026-12-10-demo-20dfe8-20261210T191416-98ffaa"
FRESH = "warp-2026-12-10-demo-20dfe8-20261210T192742-9c6f5a"
ANSWER = {"schema": "research-answer", "commission_id": "game-dev/G1", "answer": "ok", "cites": ["x"]}


def _put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _run(root, *, second_sizing=None, answered=True, not_needed=False):
    run = root / ac._emit.record_homes.home_rel("warp") / RUN
    _put(run / "run.json", {"sizing_rel": SIZING})
    _put(run / "pre-planning" / "game-dev" / "research-found-material.json", {"sizing": SIZING})
    if second_sizing:
        _put(run / "pre-planning" / "ue-addon" / "research-found-material.json", {"sizing": second_sizing})
    leg = run / "pre-planning" / "research-leg"
    _put(leg / "issued.json", {"game-dev/G1": "q1", "game-dev/G2": "q2"})
    _put(leg / "by-question" / "q1.json", ANSWER)
    if answered:
        _put(leg / "by-question" / "q2.json", {**ANSWER, "commission_id": "game-dev/G2"})
    if not_needed:
        _put(leg / "dispositions.json", {"q2": {"commission_id": "game-dev/G2", "disposition": "not_needed", "reason": "r"}})
    return run


def test_no_marker_answered_commissions_and_an_existing_plan_reuse_pre_planning(tmp_path):
    _run(tmp_path)
    plan = tmp_path / "docs" / "plans" / "p.md"
    _put(plan, {})
    assert not (tmp_path / ac._emit.record_homes.home_rel("warp") / RUN / "halted.json").exists()
    assert ac.recorded_research_reusable(str(tmp_path), RUN, [], SIZING, None) is True


def test_a_found_file_recording_an_absolute_sizing_path_still_matches(tmp_path):
    _run(tmp_path, second_sizing=(tmp_path / SIZING).as_posix())
    assert ac.recorded_research_reusable(str(tmp_path), RUN, [], SIZING, None) is True


def test_a_found_file_recording_another_sizing_does_not_match(tmp_path):
    _run(tmp_path, second_sizing=(tmp_path / "state/sizings/other.yaml").as_posix())
    assert ac.recorded_research_reusable(str(tmp_path), RUN, [], SIZING, None) is False


def test_a_not_needed_commission_counts_as_settled(tmp_path):
    run = _run(tmp_path, answered=False, not_needed=True)
    assert gate.issued_commissions_answered(run, tmp_path, SIZING) is True
    assert ac.recorded_research_reusable(str(tmp_path), RUN, [], SIZING, None) is True


def test_an_unanswered_unmarked_commission_is_not_settled(tmp_path):
    run = _run(tmp_path, answered=False)
    assert gate.issued_commissions_answered(run, tmp_path, SIZING) is False
