"""prep_gate SPINE: a pre-land row gated on a post-publish witness row is flagged."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.post_publish_coupling import KIND, coupling_findings
from coordinator_core.roadmap.tests.test_prep_gate import _CLEAN_FM, _write_plan

pytestmark = pytest.mark.complete

_FIXTURE = Path(__file__).parent / "fixtures" / "post_publish_coupled_plan.md"
_EDGE = (
    "  depends_on:\n    - chunk: C5\n      gate_kind: output-consumption-runtime\n"
    "      note: needs the installed witness\n"
)


def _spine_class(tmp_path: Path, spine: str) -> dict:
    (tmp_path / "coordinator_core").mkdir(parents=True, exist_ok=True)
    plan = _write_plan(tmp_path, frontmatter=_CLEAN_FM, spine=spine)
    return pg.gate_plan(tmp_path, plan)["classes"]["SPINE"]


def test_a_pre_land_row_depending_on_a_post_publish_row_is_flagged(tmp_path):
    result = _spine_class(tmp_path, _FIXTURE.read_text(encoding="utf-8"))
    assert result["status"] == "DEFECT"
    assert result["kind"] == KIND
    assert "C1" in result["detail"] and "C5" in result["detail"]
    assert result["withheld"] == ["C1"]


def test_the_twin_without_the_edge_has_no_finding(tmp_path):
    spine = _FIXTURE.read_text(encoding="utf-8")
    assert _EDGE in spine
    result = _spine_class(tmp_path, spine.replace(_EDGE, ""))
    assert result["status"] == "PASS"


def test_a_transitive_edge_is_flagged():
    rows = [
        {"id": "C1", "disposition": "open", "depends_on": [{"chunk": "C2"}]},
        {"id": "C2", "disposition": "open", "depends_on": [{"chunk": "C3"}]},
        {"id": "C3", "em_run": True, "title": "Post-publish check"},
    ]
    assert [(f["row"], f["witness"]) for f in coupling_findings(rows)] == [
        ("C1", "C3"), ("C2", "C3"),
    ]


def test_acceptance_naming_the_post_publish_row_id_is_flagged():
    rows = [
        {"id": "C1", "acceptance": "passes after C5 has run"},
        {"id": "C5", "em_run": True, "body": "installed witness"},
    ]
    assert [f["row"] for f in coupling_findings(rows)] == ["C1"]


def test_an_em_run_row_without_the_witness_words_is_not_post_publish():
    rows = [
        {"id": "C1", "depends_on": [{"chunk": "C2"}]},
        {"id": "C2", "em_run": True, "title": "EM owed operator step"},
    ]
    assert coupling_findings(rows) == []


def test_a_non_em_row_with_the_witness_words_is_not_post_publish():
    rows = [
        {"id": "C1", "depends_on": [{"chunk": "C2"}]},
        {"id": "C2", "title": "Run installed checks after publish"},
    ]
    assert coupling_findings(rows) == []


def test_a_post_publish_row_depending_on_a_pre_land_row_is_not_flagged():
    rows = [
        {"id": "C1"},
        {"id": "C5", "em_run": True, "title": "installed", "depends_on": [{"chunk": "C1"}]},
    ]
    assert coupling_findings(rows) == []


def test_an_em_row_with_the_bare_word_installed_is_not_post_publish():
    rows = [
        {"id": "C1", "depends_on": [{"chunk": "C2"}]},
        {"id": "C2", "em_run": True, "title": "Verify nothing is already installed twice"},
    ]
    assert coupling_findings(rows) == []
