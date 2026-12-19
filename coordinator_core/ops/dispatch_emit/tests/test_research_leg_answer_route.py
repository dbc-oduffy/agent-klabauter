"""research_leg_answer_route: answer-route envelope and answers fingerprint."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.ops.dispatch_emit import research_leg_answer_route as r
from coordinator_core.session import record_homes

RUN = "warp-2026-12-10-route-aaaaaa"
ROWS = [
    {"id": "plug/G1", "plugin": "plug", "question": "What is X?"},
    {"id": "G2", "plugin": "plug", "question": "What is Y?"},
]


def _adir(tmp_path: Path) -> Path:
    d = tmp_path / record_homes.home_rel("warp") / RUN / r.ANSWERS_DIR
    d.mkdir(parents=True)
    return d


def test_constants_match_gate():
    assert r.ANSWERS_DIR == gate.ANSWERS_DIR
    assert r.ANSWER_SCHEMA == gate.ANSWER_SCHEMA
    assert r.ISSUED_FILE == gate.ISSUED_FILE
    assert r.BY_QUESTION_DIR == gate.BY_QUESTION_DIR
    from coordinator_core.ops.dispatch_emit import research_belt_commission_mark_op as mark

    assert r.MARK_OP == mark.OP_NAME and r.DISPOSITIONS_FILE == mark.DISPOSITIONS_FILE


def test_route_files_use_gate_answer_path(tmp_path):
    route = r.answer_route(tmp_path, RUN, ROWS, sizing_rel="state/sizings/s.yaml")
    assert route["kind"] == "answer-route"
    run_dir = tmp_path / record_homes.home_rel("warp") / RUN
    for f, row in zip(route["files"], ROWS):
        assert tmp_path / f["path"] == gate._answer_path(run_dir, row["id"])
        assert f["commission_id"] == row["id"] and f["question"] == row["question"]
    assert route["files"][0]["path"].endswith("plug__G1.json")


def test_shape_is_a_valid_answer_once_filled(tmp_path):
    shape = r.answer_route(tmp_path, RUN, ROWS)["files"][0]["shape"]
    assert gate._answer_doc(json.dumps(shape).encode(), ("plug/G1",)) is not None
    filled = {**shape, "answer": "a", "cites": ["c"]}
    assert gate._answer_doc(json.dumps(filled).encode(), ("plug/G1",)) is not None
    assert gate._answer_doc(json.dumps({**filled, "commission_id": "other"}).encode(), ("plug/G1",)) is None


def test_resume_prefers_plan_path_else_sizing_path(tmp_path):
    sz = r.answer_route(tmp_path, RUN, ROWS, sizing_rel="s.yaml")["resume"]
    assert sz == {"op": "dispatch.ask_stage", "params": {"run_id": RUN, "sizing_path": "s.yaml", "research_belt_answers": True}}
    pl = r.answer_route(tmp_path, RUN, ROWS, plan_rel="p.md")["resume"]["params"]
    assert pl == {"run_id": RUN, "plan_path": "p.md", "research_belt_answers": True}
    assert "sizing_path" not in pl


def test_unsafe_id_has_no_path(tmp_path):
    route = r.answer_route(tmp_path, RUN, [{"id": "a b", "question": "q"}])
    assert route["files"][0]["path"] is None


def test_fingerprint_empty_dir_is_stable(tmp_path):
    missing = tmp_path / "none"
    assert r.answers_fingerprint(missing) == r.answers_fingerprint(missing)
    run_dir = tmp_path / "run"
    (run_dir / r.ANSWERS_DIR).mkdir(parents=True)
    assert r.answers_fingerprint(run_dir) == r.answers_fingerprint(missing)


def test_fingerprint_tracks_marks_not_issued_or_route(tmp_path):
    run_dir = tmp_path / "run"
    d = run_dir / r.ANSWERS_DIR
    d.mkdir(parents=True)
    (d / "issued.json").write_text('{"a": "1"}')
    base = r.answers_fingerprint(run_dir)
    (d / "route.json").write_text("{}")
    (d / "issued.json").write_text('{"a": "2"}')
    assert r.answers_fingerprint(run_dir) == base
    (d / "by-question").mkdir()
    (d / "by-question" / "k1.json").write_text("{}")
    answered = r.answers_fingerprint(run_dir)
    assert answered != base
    (d / "by-question" / "k1.json").write_text('{"x": 1}')
    assert r.answers_fingerprint(run_dir) != answered
    with_edit = r.answers_fingerprint(run_dir)
    (d / "dispositions.json").write_text('{"k2": {}}')
    with_disp = r.answers_fingerprint(run_dir)
    assert with_disp != with_edit
    (d / "plug__G1.json").write_text("{}")
    assert r.answers_fingerprint(run_dir) != with_disp
    (d / "note.txt").write_text("ignored")
    before = r.answers_fingerprint(run_dir)
    (d / "note.txt").write_text("changed")
    assert r.answers_fingerprint(run_dir) == before


def test_route_names_the_mark_op(tmp_path):
    route = r.answer_route(tmp_path, RUN, ROWS)
    assert r.MARK_OP == "dispatch.research_belt_commission_mark"
    assert route["mark"]["op"] == r.MARK_OP
    assert route["mark"]["answered"]["cites"] and route["mark"]["not_needed"]["reason"]
    assert r.MARK_OP in route["detail"]


def _belt(*ids, verdict="research_leg"):
    return {"verdict": verdict, "commissions": [{"id": i, "question": "q"} for i in ids]}


def test_halt_fields_open_commissions(tmp_path):
    f = r.belt_halt_fields(_belt("a/G1", "G2", "a/G1"), run_id=RUN, run_dir=tmp_path, prior_halt=None)
    assert f["belt_commissions_open"] is True
    assert f["open_commission_ids"] == ["a/G1", "G2"]
    assert f["answers_fingerprint"] == r.answers_fingerprint(tmp_path)
    assert r.MARK_OP in f["next_action"]["call"] and f["next_action"]["kind"] == "exit"
    assert "refire_futile" not in f


@pytest.mark.parametrize("belt", [_belt("G1", verdict="thin"), _belt(), {"verdict": "research_leg"}, None, "x"])
def test_halt_fields_non_open_belt_is_false(tmp_path, belt):
    assert r.belt_halt_fields(belt, run_id=RUN, run_dir=tmp_path, prior_halt=None) == {"belt_commissions_open": False}


def test_halt_fields_read_unanswered_rows_like_the_refusal_reply(tmp_path):
    belt = {"verdict": "research_leg", "unanswered": [{"id": "G1"}]}
    f = r.belt_halt_fields(belt, run_id=RUN, run_dir=tmp_path, prior_halt=None)
    assert f["belt_commissions_open"] is True and f["open_commission_ids"] == ["G1"]
    other = {"verdict": "thin", "unanswered": [{"id": "G1"}]}
    assert r.belt_halt_fields(other, run_id=RUN, run_dir=tmp_path, prior_halt=None) == {"belt_commissions_open": False}


def test_halt_fields_futile_only_when_nothing_changed(tmp_path):
    belt = _belt("a/G1", "G2")
    first = r.belt_halt_fields(belt, run_id=RUN, run_dir=tmp_path, prior_halt=None)
    again = r.belt_halt_fields(belt, run_id=RUN, run_dir=tmp_path, prior_halt=first)
    assert "a/G1" in again["refire_futile"] and "G2" in again["refire_futile"] and r.MARK_OP in again["refire_futile"]
    marked = tmp_path / r.ANSWERS_DIR / "by-question"
    marked.mkdir(parents=True)
    (marked / "k.json").write_text("{}")
    assert "refire_futile" not in r.belt_halt_fields(belt, run_id=RUN, run_dir=tmp_path, prior_halt=first)
    fewer = r.belt_halt_fields(_belt("G2"), run_id=RUN, run_dir=tmp_path, prior_halt=again)
    assert "refire_futile" not in fewer
    assert "refire_futile" not in r.belt_halt_fields(belt, run_id=RUN, run_dir=tmp_path, prior_halt="junk")
