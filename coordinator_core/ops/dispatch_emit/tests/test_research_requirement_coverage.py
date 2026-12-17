"""Unit tests for the research requirement map: recorded requirements, question mapping, coverage block."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import research_requirement_map as m

pytestmark = pytest.mark.complete

_QUESTIONS = ["What does alpha do?", "How is beta wired?", "Where does gamma log?"]
_SIZING = {
    "requirement_register": {
        "rows": [
            {"id": "R1", "source_text": "pure register ask", "anchor": "relayed"},
            {"id": "R2", "source_text": "added during sizing", "anchor": "revision@2026-12-16T14:00:00Z from peer-1"},
        ]
    }
}


def _note(note_id="N1", text="added after dispatch", retracted=None, run="ask-1"):
    return {"id": note_id, "note": text, "at": "2026-12-16T15:00:00Z", "run": run, "retracted": retracted}


def test_map_recorded_requirements_carries_register_rows_and_origins() -> None:
    rows = m.recorded_requirements(_SIZING, [])
    assert rows == [
        {"id": "R1", "origin": "sizing", "revision_id": "", "text": "pure register ask"},
        {"id": "R2", "origin": "workflow.revise", "revision_id": "2026-12-16T14:00:00Z", "text": "added during sizing"},
    ]


def test_map_recorded_requirements_adds_live_notes_not_already_rows() -> None:
    notes = [_note(), _note("N2", "pure register ask"), _note("N3", "withdrawn", retracted={"reason": "x"})]
    rows = m.recorded_requirements(_SIZING, notes)
    assert [r["id"] for r in rows] == ["R1", "R2", "ask-1:N1"]
    assert rows[-1] == {"id": "ask-1:N1", "origin": "workflow.revise", "revision_id": "ask-1:N1", "text": "added after dispatch"}


def test_map_recorded_requirements_without_a_register_yields_only_notes() -> None:
    assert m.recorded_requirements({}, [_note()])[0]["id"] == "ask-1:N1"
    assert m.recorded_requirements({}, []) == []


def test_map_requirements_assigns_owner_slug_and_leaves_unnamed_rows_unassigned() -> None:
    rows = m.recorded_requirements(_SIZING, [_note()])
    mapping = m.map_requirements(rows, _QUESTIONS, [{"question": 2, "requirements": ["R2"]}])
    assert mapping["R2"] == {"question": 2, "owner": "how-is-beta-wired"}
    assert mapping["R1"] == {"question": None, "owner": None}
    assert m.unassigned(mapping) == ["R1", "ask-1:N1"]


def test_map_requirements_does_not_match_text_to_questions() -> None:
    rows = [{"id": "R9", "origin": "sizing", "revision_id": "", "text": "What does alpha do?"}]
    assert m.unassigned(m.map_requirements(rows, _QUESTIONS, None)) == ["R9"]


def test_map_requirements_first_question_wins_for_a_repeated_row() -> None:
    rows = m.recorded_requirements(_SIZING, [])
    mapping = m.map_requirements(
        rows, _QUESTIONS, [{"question": 3, "requirements": ["R1"]}, {"question": 1, "requirements": ["R1"]}]
    )
    assert mapping["R1"]["question"] == 3


@pytest.mark.parametrize(
    "entry,fragment",
    [
        ({"question": 4, "requirements": ["R1"]}, "not one of the 3 emitted questions"),
        ({"question": 0, "requirements": ["R1"]}, "not one of the 3 emitted questions"),
        ({"question": 1, "requirements": ["R404"]}, "no recorded requirement"),
    ],
)
def test_map_requirements_refuses_a_dangling_reference(entry, fragment) -> None:
    rows = m.recorded_requirements(_SIZING, [])
    with pytest.raises(ValueError, match=fragment):
        m.map_requirements(rows, _QUESTIONS, [entry])


def test_map_coverage_block_lists_each_row_with_revision_question_owner_and_gap() -> None:
    rows = m.recorded_requirements(_SIZING, [_note()])
    mapping = m.map_requirements(rows, _QUESTIONS, [{"question": 2, "requirements": ["R2"]}])
    block = m.coverage_block(rows, mapping)
    lines = block.splitlines()
    assert lines[0] == "## Requirement coverage"
    assert "- R2 | 2026-12-16T14:00:00Z | question 2 | how-is-beta-wired | finding: pending | gap: none" in lines
    assert "- R1 | - | question - | - | finding: pending | gap: no question" in lines
    assert "- ask-1:N1 | ask-1:N1 | question - | - | finding: pending | gap: no question" in lines
