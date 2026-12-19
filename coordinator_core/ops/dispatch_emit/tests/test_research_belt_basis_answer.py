"""auto_answer_from_basis: commissions the run corpus-basis covers are marked through the mark op; the rest stay open."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import research_belt_basis_answer as ba
from coordinator_core.ops.dispatch_emit import research_belt_commission_mark_op as op
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.ops.dispatch_emit.tests.test_research_belt_gate_op import _basis, _block
from coordinator_core.session import record_homes

RUN = "warp-2026-12-19-basis-aaaaaa"
PLAN = "docs/plans/p.md"
ROW = {"id": "plug/G1", "plugin": "plug", "question": "What is X?", "decision_id": "plug/D1"}


def _run_dir(root: Path) -> Path:
    return root / record_homes.home_rel("warp") / RUN


def _setup(root: Path, *, sources=True, method=True, rows=(ROW,), plan_text="a plan naming nothing\n") -> Path:
    run_dir = _run_dir(root)
    gate._record_issued(run_dir, list(rows))
    block = _block("low", gaps="thin", sources=sources, method=method)
    (run_dir / gate.BASIS_FILE).write_text(
        _basis(decisions=(("plug/D1", "low"),), commissions=(("plug/G1", "plug/D1"),), blocks={"plug/D1": block}),
        encoding="utf-8",
    )
    (root / PLAN).parent.mkdir(parents=True, exist_ok=True)
    (root / PLAN).write_text(plan_text, encoding="utf-8")
    return run_dir


def _call(root: Path, plan_path=PLAN, rows=(ROW,)) -> dict:
    return ba.auto_answer_from_basis(root, RUN, {"verdict": "research_leg", "commissions": list(rows)}, plan_path)


def _answer_path(run_dir: Path, row=ROW) -> Path:
    return run_dir / gate.ANSWERS_DIR / gate.BY_QUESTION_DIR / f"{gate._question_key(row)}.json"


def test_method_and_source_marks_answered_with_the_corpus_path_cites(tmp_path):
    run_dir = _setup(tmp_path)
    out = _call(tmp_path)
    assert out["open"] == [] and [(m["commission_id"], m["disposition"]) for m in out["marked"]] == [("plug/G1", "answered")]
    doc = json.loads(_answer_path(run_dir).read_text(encoding="utf-8"))
    assert doc["cites"] == ["corpus/knowledge/a.md"] and doc["answer"] == "do the thing"
    assert gate._answer_doc(_answer_path(run_dir).read_bytes(), ("plug/G1",)) is not None


def test_method_without_source_marks_not_needed_quoting_the_section(tmp_path):
    run_dir = _setup(tmp_path, sources=False)
    out = _call(tmp_path)
    assert [(m["commission_id"], m["disposition"]) for m in out["marked"]] == [("plug/G1", "not_needed")]
    rec = op.read_dispositions(run_dir)[gate._question_key(ROW)]
    assert rec["disposition"] == "not_needed" and "plug/D1" in rec["reason"] and rec["decision_id"] == "plug/D1"
    assert not _answer_path(run_dir).exists()


def test_blank_method_leaves_the_commission_open(tmp_path):
    run_dir = _setup(tmp_path, method=False)
    out = _call(tmp_path)
    assert out == {"marked": [], "open": ["plug/G1"]}
    assert not _answer_path(run_dir).exists() and op.read_dispositions(run_dir) == {}


def test_without_a_plan_path_nothing_is_marked_not_needed_but_answered_still_lands(tmp_path):
    run_dir = _setup(tmp_path, sources=False)
    assert _call(tmp_path, plan_path=None) == {"marked": [], "open": ["plug/G1"]}
    assert op.read_dispositions(run_dir) == {}
    _setup(tmp_path)
    assert [m["disposition"] for m in _call(tmp_path, plan_path=None)["marked"]] == ["answered"]


def test_a_plan_naming_the_commission_refuses_not_needed_and_it_stays_open(tmp_path):
    run_dir = _setup(tmp_path, sources=False, plan_text="Uses plug/D1 as its method.\n")
    assert _call(tmp_path) == {"marked": [], "open": ["plug/G1"]}
    assert op.read_dispositions(run_dir) == {}


def test_a_plan_naming_the_commission_does_not_block_an_answered_mark(tmp_path):
    _setup(tmp_path, plan_text="Uses plug/G1.\n")
    assert [m["disposition"] for m in _call(tmp_path)["marked"]] == ["answered"]


def test_unissued_commission_stays_open_and_covered_one_is_marked(tmp_path):
    other = {"id": "plug/G9", "plugin": "plug", "question": "Other?", "decision_id": "plug/D1"}
    _setup(tmp_path)
    out = _call(tmp_path, rows=(ROW, other))
    assert [m["commission_id"] for m in out["marked"]] == ["plug/G1"] and out["open"] == ["plug/G9"]


def test_a_commission_naming_no_decision_section_stays_open(tmp_path):
    row = {**ROW, "decision_id": "plug/D7"}
    _setup(tmp_path, rows=(row,))
    assert _call(tmp_path, rows=(row,)) == {"marked": [], "open": ["plug/G1"]}


def test_decision_id_falls_back_to_the_basis_commission_row(tmp_path):
    row = {"id": "plug/G1", "plugin": "plug", "question": "What is X?"}
    _setup(tmp_path, rows=(row,))
    assert [m["disposition"] for m in _call(tmp_path, rows=(row,))["marked"]] == ["answered"]


def test_missing_or_malformed_basis_and_bad_replies_never_raise(tmp_path):
    run_dir = _run_dir(tmp_path)
    gate._record_issued(run_dir, [ROW])
    assert _call(tmp_path) == {"marked": [], "open": ["plug/G1"]}
    (run_dir / gate.BASIS_FILE).write_text("not a basis", encoding="utf-8")
    assert _call(tmp_path) == {"marked": [], "open": ["plug/G1"]}
    for bad in (None, {}, {"commissions": "x"}, {"commissions": [None, {"no": "id"}]}):
        assert ba.auto_answer_from_basis(tmp_path, RUN, bad, PLAN) == {"marked": [], "open": []}
    assert ba.auto_answer_from_basis(tmp_path, "../bad", {"commissions": [ROW]}, PLAN) == {"marked": [], "open": ["plug/G1"]}
