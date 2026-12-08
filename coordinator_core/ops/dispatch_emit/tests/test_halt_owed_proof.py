"""`halt_owed_proof.owed_proof_only` qualifies a halt only when its blocking rows are served solely by
installed-build em_run proof rows (or by done code rows) and the review and test legs are green."""

from __future__ import annotations

from types import SimpleNamespace

from coordinator_core.ops.dispatch_emit.halt_owed_proof import owed_proof_only
from coordinator_core.ops.review_test_blocker import TEST_BLOCKER

RECHECK = "coordinator-invoke dispatch.verify_installed '{}'"
GREEN = {"inline_review": {"verdict": "pass"}, "incomplete_chunks": []}


def _plan(code_registers: str = "[R1]") -> str:
    return (
        "---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        f"- id: C1\n  title: code\n  writes: [a.py]\n  register_rows: {code_registers}\n  disposition: open\n  body: |\n    b\n"
        "- id: C9\n  title: live proof\n  surface: bin/proof.py\n  writes: []\n  em_run: true\n  register_rows: [R1]\n"
        "  disposition: open\n  acceptance: |\n    after reinstall on the installed build, run:\n"
        f"    {RECHECK}\n  body: |\n    run it\n```\n"
    )


def _halt(**over) -> dict:
    return {"halted": "criterion_not_met", "plan": "p.md", "items": [{"id": "R1", "status": "not_met"}], **over}


def test_only_proof_rows_blocking_returns_proofs() -> None:
    assert owed_proof_only(_halt(), _plan(), GREEN, frozenset({"C1"})) == [{"id": "C9", "recheck": RECHECK}]


def test_ledger_check_halt_qualifies_and_attribute_outcome_works() -> None:
    outcome = SimpleNamespace(inline_review={"verdict": "pass"}, incomplete_chunks=[])
    assert owed_proof_only(_halt(halted="ledger-check"), _plan(), outcome, frozenset({"C1"})) == [
        {"id": "C9", "recheck": RECHECK}
    ]


def test_register_id_served_by_unfinished_code_row_returns_none() -> None:
    assert owed_proof_only(_halt(), _plan(), GREEN, frozenset()) is None


def test_extra_blocking_id_not_served_by_a_proof_row_returns_none() -> None:
    halted = _halt(items=[{"id": "R1"}, {"id": "R2"}])
    assert owed_proof_only(halted, _plan(), GREEN, frozenset({"C1"})) is None


def test_red_review_or_unrun_test_leg_returns_none() -> None:
    done = frozenset({"C1"})
    for outcome in (
        {"inline_review": {"verdict": "blocked"}, "incomplete_chunks": []},
        {"inline_review": {"verdict": "pass", "blockers": ["x"]}, "incomplete_chunks": []},
        {"inline_review": {"verdict": "pass", "wave_not_run": [{"agent_type": "dispatch.test_leg", "reason": "r"}]},
         "incomplete_chunks": []},
        {"inline_review": {"verdict": "pass"}, "incomplete_chunks": ["C2"]},
        {"inline_review": None, "incomplete_chunks": []},
        None,
    ):
        assert owed_proof_only(_halt(), _plan(), outcome, done) is None


def test_test_blocker_halt_returns_none() -> None:
    assert owed_proof_only(_halt(blocker=TEST_BLOCKER), _plan(), GREEN, frozenset({"C1"})) is None


def test_unreadable_plan_returns_none() -> None:
    done = frozenset({"C1"})
    assert owed_proof_only(_halt(), None, GREEN, done) is None
    assert owed_proof_only(_halt(), "no spine here", GREEN, done) is None


def test_other_halt_kind_returns_none() -> None:
    assert owed_proof_only(_halt(halted="commit"), _plan(), GREEN, frozenset({"C1"})) is None
    assert owed_proof_only(_halt(halted="review_blocked"), _plan(), GREEN, frozenset({"C1"})) is None


def test_no_blocking_items_returns_none() -> None:
    assert owed_proof_only(_halt(items=[]), _plan(), GREEN, frozenset({"C1"})) is None
