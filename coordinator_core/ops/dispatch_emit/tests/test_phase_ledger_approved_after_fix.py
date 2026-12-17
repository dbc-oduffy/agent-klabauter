"""phase_ledger resume and the ask_gate readiness recheck treat an APPROVED_AFTER_FIX review as approval."""

from __future__ import annotations

import hashlib
import json

import pytest

from coordinator_core.ops import plan_readiness_verdict as op
from coordinator_core.ops.dispatch_emit import ask_gate, halted_run, kept_work
from coordinator_core.ops.dispatch_emit import phase_ledger as pl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan

RUN = "ask-20261001T000000-aaaaaa"
PASS = {"status": "PASS", "kind": None, "mechanical": False, "repair": None}
GATE = {"plan": PLAN_REL, "verdict": "PREPPED", "withheld_rows": [], "classes": {"C0": PASS}, "message": ""}
LEDGER = "reviews/rev.md"


def _ledger(repo, rows):
    path = repo / LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\nagent_type: coordinator:plan-reviewer\nfindings_ledger: {rows: 1}\n---\n# R\n\n"
        f"## Findings Ledger\n\n```json\n{json.dumps(rows)}\n```\n",
        encoding="utf-8",
    )


def _reviews(verdict):
    return [{"reviewer": "opus", "verdict": verdict, "ledger": LEDGER}]


def _halt_plan_gate(repo, reviews):
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, rows=[("C1", "coded"), ("C2", "open")])
    digest = hashlib.sha256((repo / PLAN_REL).read_bytes()).hexdigest()
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="plan_gate", sizing_rel=REL, plan_rel=PLAN_REL)
    gate_record = {"plan": PLAN_REL, "plan_sha256": digest, "reviews": reviews, "coverage": None}
    target = repo / "some" / "C2.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"print('c2')\n")
    kept_work.write(
        record, kept_work.kept_chunks(repo, {"some/C2.py": "C2"}, {"some/C2.py": "halt-record-only"}), gate_record
    )
    return gate_record


@pytest.fixture
def readiness_over_carried_reviews(monkeypatch):
    """The real verdict rule over the carried reviews, with the plan's own gate classes pinned to PASS."""

    def handler(params, repo_root=None):
        return op.readiness_verdict(GATE, params.get("coverage"), params["reviews"], repo_root)

    monkeypatch.setattr(op, "_handler", handler)


def test_derive_yields_plan_review_carrying_the_approved_after_fix_reviews(repo):  # noqa: F811
    _ledger(repo, [{"id": "F1", "verified": True, "status": "applied"}])
    gate_record = _halt_plan_gate(repo, _reviews("APPROVED_AFTER_FIX"))
    landed = pl.derive(repo, RUN)
    assert landed["plan_review"]["reviews"] == gate_record["reviews"]
    assert landed["plan_review"]["plan"] == PLAN_REL
    assert "plan" in landed and "plan_gate_rulings" in landed


def test_resume_recheck_is_ready_for_an_all_applied_ledger(repo, readiness_over_carried_reviews):  # noqa: F811
    _ledger(repo, [{"id": "F1", "verified": True, "status": "applied"}])
    _halt_plan_gate(repo, _reviews("APPROVED_AFTER_FIX"))
    assert ask_gate._plan_gate_resume_ready(repo, REL, PLAN_REL) is True


def test_resume_recheck_refuses_blocked_with_an_unapplied_ledger(repo, readiness_over_carried_reviews):  # noqa: F811
    _ledger(repo, [{"id": "F1", "verified": True, "status": "applied"}, {"id": "F2", "verified": False, "status": "open"}])
    _halt_plan_gate(repo, _reviews("BLOCKED"))
    assert ask_gate._plan_gate_resume_ready(repo, REL, PLAN_REL) is False


def test_resume_recheck_refuses_approved_after_fix_with_an_unapplied_ledger(repo, readiness_over_carried_reviews):  # noqa: F811
    _ledger(repo, [{"id": "F1", "verified": False, "status": "open"}])
    _halt_plan_gate(repo, _reviews("APPROVED_AFTER_FIX"))
    assert ask_gate._plan_gate_resume_ready(repo, REL, PLAN_REL) is False


def test_a_plan_gate_halt_reuses_plan_review_when_the_recheck_reads_ready(repo, readiness_over_carried_reviews, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    _ledger(repo, [{"id": "F1", "verified": True, "status": "applied"}])
    _halt_plan_gate(repo, _reviews("APPROVED_AFTER_FIX"))
    phases = ask_gate._handler({"sizing_path": REL, "run_id": "ask-20261002T000000-bbbbbb"}, repo_root=repo / ".git")[
        "resume_phases"
    ]
    assert {"plan", "plan_review"} <= set(phases["reuse"])
    assert "plan_review" not in phases["rerun"]
