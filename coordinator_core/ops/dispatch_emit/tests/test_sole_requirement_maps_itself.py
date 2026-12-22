"""A research sizing with one recorded requirement needs no hand-written question mapping; two still do."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import op, requirements_ledger

QUESTIONS = ["Which mechanisms explain the failures?", "What remains unmeasured?"]


def _cover(tmp_path, monkeypatch, rows, notes=(), kept=QUESTIONS):
    monkeypatch.setattr(requirements_ledger, "_run_of_sizing", lambda p, r: ({"run_id": "r"}, None))
    monkeypatch.setattr(requirements_ledger, "carried_notes", lambda root, rid: list(notes))
    sizing = {"requirement_register": {"rows": rows}}
    return op._requirement_coverage(
        tmp_path, "state/sizings/x.yaml", sizing, {}, QUESTIONS, [{"text": q} for q in kept], False
    )


R1 = {"id": "R1", "source_text": "research the remaining failures", "anchor": "ask"}


def test_a_sole_requirement_is_owned_by_the_first_emitted_question(tmp_path, monkeypatch):
    assert "- R1 | - | question 1 |" in _cover(tmp_path, monkeypatch, [R1])
    assert "- R1 | - | question 2 |" in _cover(tmp_path, monkeypatch, [R1], kept=QUESTIONS[1:])


def test_two_requirements_still_need_a_mapping(tmp_path, monkeypatch):
    with pytest.raises(op.PipelineEmitRefused):
        _cover(tmp_path, monkeypatch, [R1, {"id": "R2", "source_text": "and the cost", "anchor": "ask"}])


def test_a_later_question_revision_still_needs_a_mapping_and_a_note_does_not(tmp_path, monkeypatch):
    note = {"id": "N1", "note": "also the cost", "at": "2026-12-17T00:00:00Z", "run": "r", "retracted": None}
    with pytest.raises(op.PipelineEmitRefused):
        _cover(tmp_path, monkeypatch, [R1], notes=[{**note, "kind": "question"}])
    assert "- r:N1 | r:N1 | question - |" in _cover(tmp_path, monkeypatch, [R1], notes=[note])
