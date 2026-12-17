"""Tests for `dispatch.research_belt_commission_mark`: issued-id gate, answered writes, not_needed dependence refusal."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import research_belt_commission_mark_op as op
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.session import record_homes

RUN = "warp-test-run"
CID = "plug/G1"
ROW = {"id": CID, "plugin": "plug", "question": "What is X?"}


def _setup(tmp_path: Path) -> Path:
    run_dir = tmp_path / record_homes.home_rel("warp") / RUN
    gate._record_issued(run_dir, [ROW])
    return run_dir


def _call(tmp_path: Path, **params) -> dict:
    return op._handler({"run_id": RUN, "commission_id": CID, **params}, tmp_path)


def test_unissued_id_refused(tmp_path: Path) -> None:
    _setup(tmp_path)
    out = _call(tmp_path, commission_id="plug/G9", disposition="not_needed", reason="r")
    assert out["ok"] is False and out["cause"] == "commission_unissued"


def test_answered_without_cites_refused_and_with_cites_written(tmp_path: Path) -> None:
    run_dir = _setup(tmp_path)
    bad = _call(tmp_path, disposition="answered", answer="a", cites=[])
    assert bad["ok"] is False
    good = _call(tmp_path, disposition="answered", answer="a", cites=["src.md"])
    assert good["ok"] is True
    path = run_dir / gate.ANSWERS_DIR / gate.BY_QUESTION_DIR / f"{gate._question_key(ROW)}.json"
    assert gate._answer_doc(path.read_bytes(), None) is not None


def test_not_needed_recorded_by_question_key(tmp_path: Path) -> None:
    run_dir = _setup(tmp_path)
    out = _call(tmp_path, disposition="not_needed", reason="unused")
    assert out["ok"] is True
    rec = op.read_dispositions(run_dir)[gate._question_key(ROW)]
    assert rec["disposition"] == "not_needed" and rec["commission_id"] == CID


def test_not_needed_refused_when_plan_names_id_both_sides(tmp_path: Path) -> None:
    run_dir = _setup(tmp_path)
    plan = tmp_path / "plan.md"
    plan.write_text("This plan cites G1 from another run and nothing else.\n", encoding="utf-8")
    ok = _call(tmp_path, disposition="not_needed", reason="r", plan_path="plan.md")
    assert ok["ok"] is True
    plan.write_text(f"Depends on {CID} answer.\n", encoding="utf-8")
    refused = _call(tmp_path, disposition="not_needed", reason="r", plan_path="plan.md")
    assert refused["ok"] is False and refused["cause"] == ac.COMMISSION_DEPENDED_ON
    assert gate._question_key(ROW) in op.read_dispositions(run_dir)


def test_plan_names_commission_word_bounded() -> None:
    assert op.plan_names_commission("see plug/G1.", "plug/G1", "")
    assert not op.plan_names_commission("see plug/G10", "plug/G1", "")
    assert op.plan_names_commission("uses D3 here", "plug/G1", "D3")
    assert not op.plan_names_commission("uses G1 here", "plug/G1", "")


def test_read_dispositions_absent_is_empty(tmp_path: Path) -> None:
    assert op.read_dispositions(tmp_path) == {}
    (tmp_path / gate.ANSWERS_DIR).mkdir(parents=True)
    (tmp_path / gate.ANSWERS_DIR / op.DISPOSITIONS_FILE).write_text(json.dumps({"k": {"a": 1}, "j": 2}), encoding="utf-8")
    assert op.read_dispositions(tmp_path) == {"k": {"a": 1}}
