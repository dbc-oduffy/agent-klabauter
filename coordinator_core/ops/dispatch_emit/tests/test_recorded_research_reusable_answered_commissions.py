"""A refire by sizing reuses a predecessor's answered research commissions with no plan on disk and no resume id."""
import json

from coordinator_core.ops.dispatch_emit import ask_compose as ac

SIZING = "state/sizings/2026-12/2026-12-10-demo-20dfe8.yaml"
PRIOR = "warp-2026-12-10-demo-20dfe8-20261210T191416-98ffaa"
FRESH = "warp-2026-12-10-demo-20dfe8-20261210T192742-9c6f5a"


def _put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _answered_prior(root):
    run = root / ac._emit.record_homes.home_rel("warp") / PRIOR
    _put(run / "run.json", {"sizing_rel": SIZING})
    _put(run / "pre-planning" / "game-dev" / "research-found-material.json", {"sizing": SIZING})
    _put(run / "pre-planning" / "research-leg" / "issued.json", {"game-dev/G1": "q1"})
    _put(
        run / "pre-planning" / "research-leg" / "by-question" / "q1.json",
        {"schema": "research-answer", "commission_id": "game-dev/G1", "answer": "ok", "cites": ["x"]},
    )


def test_answered_commissions_reuse_without_a_plan_or_resume_id(tmp_path):
    _answered_prior(tmp_path)
    assert ac.recorded_research_reusable(str(tmp_path), FRESH, [], SIZING, None) is True
    assert ac.recorded_research_reusable(str(tmp_path), FRESH, [PRIOR], SIZING, None) is True


def test_unanswered_commission_still_runs_the_belt(tmp_path):
    _answered_prior(tmp_path)
    run = tmp_path / ac._emit.record_homes.home_rel("warp") / PRIOR / "pre-planning" / "research-leg"
    (run / "by-question" / "q1.json").unlink()
    assert ac.recorded_research_reusable(str(tmp_path), FRESH, [], SIZING, None) is False


def test_other_sizing_predecessor_is_not_reused(tmp_path):
    _answered_prior(tmp_path)
    run = tmp_path / ac._emit.record_homes.home_rel("warp") / PRIOR
    _put(run / "run.json", {"sizing_rel": "state/sizings/2026-12/other.yaml"})
    assert ac.recorded_research_reusable(str(tmp_path), FRESH, [], SIZING, None) is False
