"""prep_gate SPINE: a code-edit row with no writes needs a direct epistemic-premise edge."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.tests.test_prep_gate import _CLEAN_FM, _write_plan

pytestmark = pytest.mark.complete

_PREMISE = """- id: C1
  title: Decide the premise
  body: Record whether the premise holds and which files the dependent edits.
  change_kind: verification
  surface: coordinator_core/roadmap/prep_gate.py
  writes: []
  queue_scope: project
  disposition: open
"""


def _row(row_id: str, edge: str, extra: str = "") -> str:
    return (
        f"- id: {row_id}\n  title: Edit {row_id}\n"
        "  body: Change the predicate and pin it with a failing-first test.\n"
        "  change_kind: code-edit\n  surface: coordinator_core/roadmap/prep_gate.py\n"
        f"  queue_scope: project\n  disposition: open\n{edge}{extra}"
    )


_PREMISE_EDGE = "  depends_on:\n    - chunk: C1\n      gate_kind: epistemic-premise\n"


def _spine_class(tmp_path: Path, spine: str) -> dict:
    (tmp_path / "coordinator_core").mkdir(parents=True, exist_ok=True)
    plan = _write_plan(tmp_path, frontmatter=_CLEAN_FM, spine=spine)
    return pg.gate_plan(tmp_path, plan)["classes"]["SPINE"]


def test_a_held_code_edit_row_with_a_direct_premise_edge_passes(tmp_path):
    spine = _PREMISE + _row("C2", _PREMISE_EDGE)
    assert _spine_class(tmp_path, spine)["status"] == "PASS"


def test_a_transitively_held_code_edit_row_with_no_direct_premise_edge_is_refused(tmp_path):
    spine = (
        _PREMISE
        + _row("C2", _PREMISE_EDGE)
        + _row("C3", "  depends_on:\n    - chunk: C2\n      gate_kind: output-consumption-runtime\n")
    )
    result = _spine_class(tmp_path, spine)
    assert result["kind"] == "code-edit-writes-undeclared"
    assert "C3" in result["detail"]
    assert "C2" not in result["detail"].split("(")[0]


def test_declared_writes_and_writes_under_still_pass_without_an_edge(tmp_path):
    spine = _PREMISE + _row("C2", _PREMISE_EDGE) + _row(
        "C3",
        "  depends_on:\n    - chunk: C2\n      gate_kind: output-consumption-runtime\n",
        "  writes: [coordinator_core/roadmap/prep_gate.py]\n",
    )
    assert _spine_class(tmp_path, spine)["status"] == "PASS"


def test_a_transitively_held_row_with_writes_under_passes(tmp_path):
    spine = _PREMISE + _row("C2", _PREMISE_EDGE) + _row(
        "C3",
        "  depends_on:\n    - chunk: C2\n      gate_kind: output-consumption-runtime\n",
        "  writes_under: [coordinator_core/roadmap/]\n",
    )
    assert _spine_class(tmp_path, spine)["status"] == "PASS"


def test_a_non_code_edit_held_row_with_no_edge_is_not_refused_by_this_check(tmp_path):
    spine = (
        _PREMISE
        + _row("C2", _PREMISE_EDGE)
        + _row(
            "C3",
            "  depends_on:\n    - chunk: C2\n      gate_kind: output-consumption-runtime\n",
        ).replace("code-edit", "doc-edit")
    )
    assert _spine_class(tmp_path, spine).get("kind") != "code-edit-writes-undeclared"
