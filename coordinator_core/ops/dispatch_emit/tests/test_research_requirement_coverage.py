"""Unit tests for the research requirement map: recorded requirements, question mapping, coverage block."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import pipeline_run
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
        {"id": "R1", "origin": "sizing", "revision_id": "", "text": "pure register ask", "kind": "question"},
        {
            "id": "R2", "origin": "workflow.revise", "revision_id": "2026-12-16T14:00:00Z",
            "text": "added during sizing", "kind": "note",
        },
    ]


def test_map_recorded_requirements_adds_live_notes_not_already_rows() -> None:
    notes = [_note(), _note("N2", "pure register ask"), _note("N3", "withdrawn", retracted={"reason": "x"})]
    rows = m.recorded_requirements(_SIZING, notes)
    assert [r["id"] for r in rows] == ["R1", "R2", "ask-1:N1"]
    assert rows[-1] == {
        "id": "ask-1:N1", "origin": "workflow.revise", "revision_id": "ask-1:N1", "text": "added after dispatch",
        "kind": "note",
    }


def test_revision_kind_round_trips_and_unmarked_blocks_read_note(tmp_path) -> None:
    pipeline_run.append_revision(tmp_path, "pipeline-a", "is it wired?", "em", "note", revision_kind="question")
    pipeline_run.append_revision(tmp_path, "pipeline-a", "legacy steer", "em (x)", "verbatim")
    text = (tmp_path / pipeline_run.revisions_rel("pipeline-a")).read_text(encoding="utf-8")
    assert "from em (note; kind: question)\n" in text
    assert "from em (x) (verbatim)\n" in text
    entries = pipeline_run.revision_entries(tmp_path, "pipeline-a")
    assert [(e["id"], e["kind"]) for e in entries] == [("revision-1", "question"), ("revision-2", "note")]


def test_append_revision_refuses_an_unknown_kind_and_writes_nothing(tmp_path) -> None:
    with pytest.raises(ValueError, match="question, note, constraint, direction"):
        pipeline_run.append_revision(tmp_path, "pipeline-a", "x", "em", "note", revision_kind="maybe")
    assert not (tmp_path / pipeline_run.revisions_rel("pipeline-a")).exists()


def test_a_carried_revision_block_keeps_its_kind(tmp_path, monkeypatch) -> None:
    pipeline_run.append_revision(tmp_path, "pipeline-a", "bound it", "em", "note", revision_kind="constraint")
    monkeypatch.setattr(pipeline_run, "carry_sources", lambda root, sizing: ["pipeline-a"])
    pipeline_run.carry_halted_revisions(str(tmp_path), "state/sizings/s.yaml", "pipeline-b")
    [entry] = pipeline_run.revision_entries(tmp_path, "pipeline-b")
    assert (entry["run"], entry["kind"]) == ("pipeline-a", "constraint")


@pytest.mark.parametrize("text", ["pure register ask", "added during sizing"])
def test_a_question_revision_mirrored_into_the_register_leaves_the_row_a_question(text) -> None:
    rows = m.recorded_requirements(_SIZING, [{**_note("N1", text), "kind": "question"}])
    assert [r["kind"] for r in rows if r["text"] == text] == ["question"]
    assert [r["id"] for r in rows] == ["R1", "R2"]


def test_a_mirrored_note_revision_does_not_demote_a_sizing_question() -> None:
    rows = m.recorded_requirements(_SIZING, [{**_note("N1", "pure register ask"), "kind": "note"}])
    assert rows[0]["kind"] == "question"


def test_an_explicit_register_row_kind_wins_and_revision_entry_kinds_are_copied() -> None:
    sizing = {"requirement_register": {"rows": [{"id": "R1", "source_text": "scope", "kind": "direction"}]}}
    rows = m.recorded_requirements(sizing, [{**_note(), "kind": "question"}, {**_note("N2", "scope"), "kind": "question"}])
    assert [r["kind"] for r in rows] == ["direction", "question"]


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
