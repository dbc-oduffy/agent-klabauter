"""Contract tests for phase_ledger."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import phase_ledger as pl
from pathlib import Path

from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo  # noqa: F401


def test_review_blocked_invalidates_review_and_dependents_only() -> None:
    out = pl.invalidated("review_blocked", revised=())
    assert out == {"review", "test", "criterion", "commit"}
    assert not out & {"gate", "size", "plan", "plan_review", "plan_gate_rulings"}


def test_review_floor_resumes_at_review_and_old_spelling_is_full_pass() -> None:
    out = pl.invalidated("review_floor")
    assert out == pl.invalidated("review_blocked")
    assert "execute" not in out
    assert pl.invalidated("review-floor") == frozenset(pl.PHASES)


def test_test_infra_failure_resumes_at_test_leg_and_reuses_plan_and_execute() -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import TEST_INFRA_CAUSE

    out = pl.invalidated(TEST_INFRA_CAUSE)
    assert out == {"test", "criterion", "commit"}
    assert not out & {"plan", "plan_review", "plan_gate_rulings", "execute", "review"}
    assert pl.invalidated("test_infra") == frozenset(pl.PHASES)


def test_test_infra_failure_refire_reuses_plan_and_execute_through_resume_phases(repo, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_gate, halted_run, kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put
    from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan

    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    monkeypatch.setattr(ask_gate, "_plan_gate_resume_ready", lambda *a: True)
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, rows=[("C1", "coded"), ("C2", "open"), ("C3", "open")])
    node = "tests/test_diag.py::test_x"
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_diag.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    record = repo / RECORD_DIR_ROOT / "ask-20261001T000000-aaaaaa"
    halted_run.write_halt_marker(record, halted="test_infra_failure", sizing_rel=REL, plan_rel=PLAN_REL)
    target = repo / "some" / "C2.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"print('c2')\n")
    plan_gate = {"plan": PLAN_REL, "plan_sha256": "0" * 64, "reviews": [], "coverage": None}
    kept_work.write(record, kept_work.kept_chunks(repo, {"some/C2.py": "C2"}, {"some/C2.py": "halt-record-only"}), plan_gate)
    reply = ask_gate._handler({"sizing_path": REL, "run_id": "ask-20261002T000000-bbbbbb"}, repo_root=repo / ".git")
    phases = reply["resume_phases"]
    assert {"plan", "plan_review", "execute"} <= set(phases["reuse"])
    assert not set(phases["rerun"]) & {"plan", "plan_review", "execute"}
    assert {"test", "criterion", "commit"} <= set(phases["rerun"])


def test_test_infra_failure_refire_envelope_resumes_at_test_phase() -> None:
    from coordinator_core.ops.dispatch_emit.halt_refire import RESUME_PHASE_KEY, refire_next_action

    env = refire_next_action(call="engine-ask", run_id="ask-1", sizing="s.md", halted="test_infra_failure", host="claude")
    assert env["resume"][RESUME_PHASE_KEY] == "test"
    assert "phase test" in env["applied"][0]
    unmapped = refire_next_action(call="engine-ask", run_id="ask-1", sizing="s.md", halted="test_infra", host="claude")
    assert RESUME_PHASE_KEY not in unmapped["resume"]


def test_ruling_halt_maps_to_plan_gate_rulings() -> None:
    out = pl.invalidated("plan_gate")
    assert "plan_gate_rulings" in out and "plan_review" not in out and "commit" in out


def test_revise_plan_input_invalidates_plan_review_downstream() -> None:
    out = pl.invalidated(None, ["plan"])
    assert out == set(pl.PHASES) - {"gate", "size", "plan"}


def test_revise_requirement_note_invalidates_only_criterion_commit() -> None:
    assert pl.invalidated(None, ["requirement"]) == {"criterion", "commit"}


def test_unknown_halt_kind_or_input_is_full_pass() -> None:
    assert pl.invalidated("mystery") == frozenset(pl.PHASES)
    assert pl.invalidated(None, ["mystery"]) == frozenset(pl.PHASES)


def test_orphaned_kinds_resume_at_named_phase_and_bare_orphaned_is_full_pass() -> None:
    assert pl.HALT_PHASE["orphaned_staged"] == "execute"
    assert pl.HALT_PHASE["orphaned_planned"] == "plan_review"
    assert "orphaned" not in pl.HALT_PHASE
    assert pl.invalidated("orphaned", revised=()) == frozenset(pl.PHASES)
    assert "plan_review" in pl.invalidated("orphaned_planned", revised=())
    assert "plan_review" not in pl.invalidated("orphaned_staged", revised=())


def test_dag_is_closed_over_phases() -> None:
    assert set(pl.DEPENDS) == set(pl.PHASES)
    assert all(d in pl.PHASES for deps in pl.DEPENDS.values() for d in deps)
    assert set(pl.HALT_PHASE.values()) <= set(pl.PHASES)


def test_unsafe_run_id_reads_empty(tmp_path: Path) -> None:
    assert pl.derive(tmp_path, "../x") == {}
    assert pl.derive(tmp_path, "") == {}
    assert pl.derive(tmp_path, "absent-run") == {}


def test_derive_reads_kept_json(tmp_path: Path) -> None:
    d = tmp_path / "scratch" / "warp" / "run-1"
    d.mkdir(parents=True)
    kept = {"chunks": {"C1": {"paths": {}}}, "plan_gate": {"plan": "p.md", "plan_sha256": "ab", "reviews": [1]}}
    (d / "kept.json").write_text(json.dumps(kept), encoding="utf-8")
    got = pl.derive(tmp_path, "run-1")
    assert set(got) == {"plan", "plan_review", "plan_gate_rulings", "execute"}
    assert got["execute"] == {"chunks": ["C1"]}
    assert got["plan_gate_rulings"] == {"plan": "p.md", "coverage": None}


def test_derive_without_reviews_lands_no_rulings(tmp_path: Path) -> None:
    d = tmp_path / "scratch" / "warp" / "run-1"
    d.mkdir(parents=True)
    (d / "kept.json").write_text(json.dumps({"plan_gate": {"plan": "p.md"}}), encoding="utf-8")
    assert set(pl.derive(tmp_path, "run-1")) == {"plan"}


def test_cleared_plan_gate_rulings_is_reused_and_execute_onward_reruns() -> None:
    landed = {"plan": {}, "plan_review": {}, "plan_gate_rulings": {"c": 1}, "execute": {"x": 1}}
    out = pl.resume_phases(landed, "plan_gate", cleared=("plan_gate_rulings",))
    assert out["reuse"] == ["plan", "plan_review", "plan_gate_rulings"]
    assert "execute" in out["rerun"] and "commit" in out["rerun"]
    held = pl.resume_phases(landed, "plan_gate")
    assert "plan_gate_rulings" in held["rerun"] and "plan_gate_rulings" not in held["reuse"]


def test_cleared_names_only_the_halted_phase() -> None:
    landed = {"plan": {}, "plan_review": {}, "plan_gate_rulings": {}, "execute": {"x": 1}}
    out = pl.resume_phases(landed, "plan_gate", cleared=("execute",))
    assert "plan_gate_rulings" in out["rerun"]
    assert "review" in out["rerun"] and "commit" in out["rerun"]


def test_halt_phase_keeps_no_refusal_key() -> None:
    assert "refusal" not in pl.HALT_PHASE
    assert pl.invalidated("refusal") == frozenset(pl.PHASES)


def test_derive_malformed_is_empty(tmp_path: Path) -> None:
    d = tmp_path / "scratch" / "warp" / "run-1"
    d.mkdir(parents=True)
    (d / "kept.json").write_text("[1", encoding="utf-8")
    assert pl.derive(tmp_path, "run-1") == {}


def test_resume_phases_shape_reuses_valid_and_reruns_invalid() -> None:
    landed = {"plan": {"a": 1}, "plan_review": {"b": 2}, "execute": {"c": 3}}
    out = pl.resume_phases(landed, "review_blocked")
    assert out["reuse"] == ["plan", "plan_review", "execute"]
    assert out["rerun"] == ["gate", "size", "plan_gate_rulings", "review", "test", "criterion", "commit"]
    assert out["verdicts"] == landed
    revised = pl.resume_phases(landed, None, ["plan"])
    assert revised["reuse"] == ["plan"] and "execute" in revised["rerun"]
    assert pl.RESUME_PHASES_FIELD == "resume_phases"


def _writer_constants() -> dict:
    from coordinator_core.ops.dispatch_emit import ask_compose, commit_stage_halt, failed_fire_halt, sizing_fire, staged_stall

    return {
        sizing_fire.COMMIT_HALT_KIND: "commit",
        commit_stage_halt.HALT_COMMIT_STAGE: "commit",
        ask_compose.HALT_STAGE_AGENT_REFUSED: "execute",
        failed_fire_halt.HALT_STAGE_PENDING_UNRESOLVED: "execute",
        staged_stall.HALT_STAGED_STALL: "execute",
        ask_compose.TEST_INDETERMINATE_HALT: "test",
        ask_compose.TEST_LEG_OVER_BUDGET_HALT: "test",
        ask_compose.HALT_TESTS_NOT_RUN: "test",
        ask_compose.HALT_EXACT_TESTS_DRIFT: "test",
        ask_compose.HALT_TEST_RUNNER_UNDECLARED: "test",
        ask_compose.HALT_TEST_RELAY_INVALID: "test",
        ask_compose.HALT_TEST_RELAY_HOOK_DENIED: "test",
        ask_compose.FOREIGN_DEPENDENCY_HALT: "test",
        ask_compose.RUN_OWNED_COLLECTION_HALT: "test",
        ask_compose.GUARD_REFUSED_HALT: "test",
        ask_compose.CO_TENANT_WAIT_HALT: "test",
        ask_compose.CO_TENANT_CYCLE_CAUSE: "test",
        ask_compose.CO_TENANT_UNOWNED_CAUSE: "test",
    }


def test_post_approval_halt_kinds_equal_their_writers_constants() -> None:
    for kind, phase in _writer_constants().items():
        assert pl.HALT_PHASE[kind] == phase, kind
    for kind, phase in {
        "test_verdict_empty": "test",
        "verify_reply_missing": "criterion",
        "completion-gate": "commit",
        "ledger-check": "criterion",
        "all-landed": "criterion",
        "unclaimed-rows": "criterion",
    }.items():
        assert pl.HALT_PHASE[kind] == phase, kind


def test_past_plan_gate_is_true_for_every_post_approval_class() -> None:
    kinds = [*_writer_constants(), "test_verdict_empty", "verify_reply_missing", "completion-gate",
             pl.LEDGER_HALT_KIND, pl.ALL_LANDED_HALT_KIND, pl.UNCLAIMED_ROWS_HALT_KIND,
             "footprint_gap", "criterion_not_met", "orphaned_staged", "review_blocked", "refusal_after_execute"]
    for kind in kinds:
        assert pl.past_plan_gate(kind) is True, kind


def test_past_plan_gate_is_false_before_approval_and_for_unknown_kinds() -> None:
    for kind in ("plan_gate", "plan_gate_ruling", "ruling", "rulings", "orphaned_planned",
                 "premise_widened", "outside_footprint", "mystery", "refusal", "toString", "", None):
        assert pl.past_plan_gate(kind) is False, kind


def test_commit_and_ledger_check_narrow_the_rerun_to_their_phase_and_dependents() -> None:
    assert pl.invalidated("commit") == {"commit"}
    assert pl.invalidated("ledger-check") == {"criterion", "commit"}
    landed = {"plan": {}, "plan_review": {}, "plan_gate_rulings": {}, "execute": {"x": 1}}
    out = pl.resume_phases(landed, "commit")
    assert {"plan", "plan_review", "execute"} <= set(out["reuse"]) and "commit" in out["rerun"]
    assert pl.invalidated("mystery") == frozenset(pl.PHASES)


def test_verdict_pin_stale_resumes_at_review_and_reuses_execute() -> None:
    assert pl.HALT_PHASE[pl.VERDICT_PIN_STALE_HALT] == "review"
    assert "execute" not in pl.invalidated(pl.VERDICT_PIN_STALE_HALT)
    assert {"review", "test", "criterion", "commit"} <= pl.invalidated(pl.VERDICT_PIN_STALE_HALT)
    out = pl.resume_phases({"plan": {}, "execute": {"chunks": ["C1"]}}, pl.VERDICT_PIN_STALE_HALT)
    assert out["reuse"] == ["plan", "execute"] and "review" in out["rerun"]
    assert pl.invalidated("commit") == {"commit"}  # a plain commit halt stays commit-only


_PIN_REASON = "verdict-pin-stale: review verdict judged other bytes than the tree carries for 2 file(s); re-review only: "


def test_verdict_pin_stale_paths_reads_the_refusal_reason() -> None:
    marker = {"halted": "commit", "reason": _PIN_REASON + "a/x.py, b/y.py"}
    assert pl.verdict_pin_stale_paths(marker) == ["a/x.py", "b/y.py"]


def test_verdict_pin_stale_paths_prefers_the_structured_refusal() -> None:
    marker = {"halted": "commit", "refused": "verdict-pin-stale", "refused_paths": [{"path": "z.py"}], "reason": "x"}
    assert pl.verdict_pin_stale_paths(marker) == ["z.py"]


def test_verdict_pin_stale_paths_is_none_for_any_other_commit_halt() -> None:
    assert pl.verdict_pin_stale_paths({"halted": "commit", "reason": "commit refused: dirty tree"}) is None
    assert pl.verdict_pin_stale_paths({"halted": "commit"}) is None
    assert pl.verdict_pin_stale_paths(None) is None


def test_verdict_pin_stale_paths_fails_closed_to_empty_when_unreadable() -> None:
    assert pl.verdict_pin_stale_paths({"reason": _PIN_REASON + "a.py, b.py ..."}) == []  # truncated list
    assert pl.verdict_pin_stale_paths({"reason": "verdict-pin-stale: no marker text"}) == []
    assert pl.verdict_pin_stale_paths({"reason": _PIN_REASON + "a.py, , b.py"}) == []


@pytest.mark.parametrize("test_written", [False, True])
def test_indeterminate_halt_reruns_execute_only_while_a_slot_row_test_is_unwritten(
    repo, monkeypatch, test_written  # noqa: F811
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate, halted_run, kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put
    from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan

    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    monkeypatch.setattr(ask_gate, "_plan_gate_resume_ready", lambda *a: True)
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, rows=[("C1", "coded"), ("C2", "open")])
    plan = repo / PLAN_REL
    text = plan.read_text(encoding="utf-8")
    assert "- id: C2\n" in text
    plan.write_text(
        text.replace("- id: C2\n", "- id: C9\n  title: t\n  change_kind: code-edit\n  surface: tests/test_late.py\n"
                     "  writes:\n    - tests/test_late.py\n  needs_slot: true\n- id: C2\n"),
        encoding="utf-8",
    )
    if test_written:
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests" / "test_late.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    record = repo / RECORD_DIR_ROOT / "ask-20261001T000000-aaaaaa"
    halted_run.write_halt_marker(record, halted="test_indeterminate", sizing_rel=REL, plan_rel=PLAN_REL)
    target = repo / "some" / "C1.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"print('c1')\n")
    plan_gate = {"plan": PLAN_REL, "plan_sha256": "0" * 64, "reviews": [], "coverage": None}
    kept_work.write(record, kept_work.kept_chunks(repo, {"some/C1.py": "C1"}, {"some/C1.py": "halt-record-only"}), plan_gate)
    reply = ask_gate._handler({"sizing_path": REL, "run_id": "ask-20261002T000000-bbbbbb"}, repo_root=repo / ".git")
    phases = reply["resume_phases"]
    assert ("execute" in phases["reuse"]) is test_written
    assert ("execute" in phases["rerun"]) is not test_written
