"""Contract tests for phase_ledger."""

from __future__ import annotations

import json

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
    contract = {
        "halt_class": "refusal", "blocker": {"kind": "test_id", "ref": node},
        "evidence": {"sha": "a" * 40, "locator": node}, "reproduction": ["pytest", node],
        "clearing_action": "fix test_x", "owner_session": "s-owner",
        "resume_trigger": {"kind": "nodes_green", "ref": node},
    }
    record = repo / RECORD_DIR_ROOT / "ask-20261001T000000-aaaaaa"
    halted_run.write_halt_marker(record, halted="test_infra_failure", sizing_rel=REL, plan_rel=PLAN_REL, contract=contract)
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
