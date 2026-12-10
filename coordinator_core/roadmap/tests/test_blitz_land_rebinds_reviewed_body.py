"""approve_ready rebinds an already-approved plan whose body an approving review covered."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.frontmatter.primitives import (
    APPROVED_BODY_OK,
    check_approved_body,
    stamp_approved_body_sha,
)
from coordinator_core.ops.plan_reapprove_reviewed_body import record_review_pins
from coordinator_core.roadmap import blitz_land as bl


@pytest.fixture(autouse=True)
def _no_history(monkeypatch):
    monkeypatch.setattr(bl, "shipped_in_refusals", lambda root, shas: {})
    monkeypatch.setattr(bl, "_link_baton_to_plan", lambda *a, **k: False)


def _fixture(tmp_path: Path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    baton = tmp_path / "state" / "handoffs" / "b-1.md"
    baton.parent.mkdir(parents=True)
    baton.write_text(
        "---\nkind: roadmap-baton\ntitle: b-1\nstub_id: b-1\nstatus: open\n"
        "deployment_state: ready_to_fire\nbaton_role: work\n---\n\nbody\n",
        encoding="utf-8",
    )
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "---\ntitle: p\nstatus: approved\ncapabilities: []\n---\n\noriginal body\n",
        encoding="utf-8",
    )
    plan.write_text(stamp_approved_body_sha(plan.read_text(encoding="utf-8")), encoding="utf-8")
    sidecar = tmp_path / "state" / "reviews" / "r-1.md"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text("---\nkind: review\nreview_receipt:\n  agent_type: coordinator:code-reviewer\n---\n\nAPPROVED\n", encoding="utf-8")
    return "state/handoffs/b-1.md", "docs/plans/p.md", plan, "state/reviews/r-1.md"


def _edit_body(plan: Path, suffix: str = "review-applied edit\n") -> None:
    plan.write_text(plan.read_text(encoding="utf-8") + suffix, encoding="utf-8")


def _pin(root: Path, plan: Path, sidecar: str, verdict: str = "APPROVED") -> None:
    record_review_pins(
        root,
        "docs/plans/p.md",
        plan.read_text(encoding="utf-8"),
        [{"ledger": sidecar, "verdict": verdict, "reviewer": "rev"}],
    )


def _ok(plan: Path) -> bool:
    return check_approved_body(plan.read_text(encoding="utf-8"))[0] == APPROVED_BODY_OK


def test_an_approving_pin_over_the_live_body_rebinds_the_row(tmp_path):
    baton, plan_rel, plan, sidecar = _fixture(tmp_path)
    _edit_body(plan)
    _pin(tmp_path, plan, sidecar)
    assert not _ok(plan)

    row = bl.approve_ready(tmp_path, baton, plan_rel, {}, review_sidecar=sidecar)

    assert row["stamped"] is True
    assert row["already_in_state"] is False
    assert row["reviewed_body_rebind"]["outcome"] == "rebound"
    assert _ok(plan)
    assert (tmp_path / "state" / "plan-approval-rebinds.jsonl").is_file()


def test_the_newest_pin_is_found_when_no_sidecar_is_passed(tmp_path):
    baton, plan_rel, plan, sidecar = _fixture(tmp_path)
    _edit_body(plan)
    _pin(tmp_path, plan, sidecar)

    row = bl.approve_ready(tmp_path, baton, plan_rel, {})

    assert row["reviewed_body_rebind"]["outcome"] == "rebound"
    assert _ok(plan)


def test_no_pin_keeps_the_noop_and_writes_nothing(tmp_path):
    baton, plan_rel, plan, _ = _fixture(tmp_path)
    _edit_body(plan)
    before = plan.read_text(encoding="utf-8")

    row = bl.approve_ready(tmp_path, baton, plan_rel, {})

    assert row["stamped"] is False
    assert row["already_in_state"] is True
    assert row["reviewed_body_rebind"]["outcome"] == "refused"
    assert plan.read_text(encoding="utf-8") == before


def test_a_body_edited_after_the_pin_is_refused(tmp_path):
    baton, plan_rel, plan, sidecar = _fixture(tmp_path)
    _edit_body(plan)
    _pin(tmp_path, plan, sidecar)
    _edit_body(plan, "late edit\n")
    before = plan.read_text(encoding="utf-8")

    row = bl.approve_ready(tmp_path, baton, plan_rel, {}, review_sidecar=sidecar)

    assert row["stamped"] is False
    assert row["already_in_state"] is True
    assert "body changed after" in row["reviewed_body_rebind"]["message"]
    assert plan.read_text(encoding="utf-8") == before


def test_a_non_approving_pin_is_refused(tmp_path):
    baton, plan_rel, plan, sidecar = _fixture(tmp_path)
    _edit_body(plan)
    _pin(tmp_path, plan, sidecar, verdict="NEEDS_REVISION")

    row = bl.approve_ready(tmp_path, baton, plan_rel, {})

    assert row["stamped"] is False
    assert "reviewed_body_rebind" in row
    assert not _ok(plan)


def test_an_intact_stamp_does_not_call_the_op(tmp_path):
    baton, plan_rel, plan, _ = _fixture(tmp_path)

    row = bl.approve_ready(tmp_path, baton, plan_rel, {})

    assert row["stamped"] is False
    assert row["already_in_state"] is True
    assert "reviewed_body_rebind" not in row
