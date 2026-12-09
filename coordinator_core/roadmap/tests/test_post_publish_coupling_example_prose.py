"""coupling_findings: only depends_on edges and explicit dependency phrasing couple a row; example prose does not."""

from __future__ import annotations

import pytest

from coordinator_core.roadmap.post_publish_coupling import coupling_findings

pytestmark = pytest.mark.complete


def _rows(acceptance: str) -> list:
    return [
        {"id": "C1", "acceptance": acceptance},
        {"id": "C3", "em_run": True, "title": "Post-publish witness"},
        {"id": "C5", "em_run": True, "title": "installed copy check"},
    ]


def test_example_prose_naming_row_ids_raises_no_finding():
    assert coupling_findings(_rows('the harness "lets C3/C5 start" once it is green')) == []


def test_bare_ids_in_prose_raise_no_finding():
    assert coupling_findings(_rows("mirrors the shape C3 uses; compare C5")) == []


def test_quoted_dependency_phrasing_is_example_prose():
    assert coupling_findings(_rows('a row saying "depends on C3" is flagged elsewhere; `after C5` too')) == []


@pytest.mark.parametrize("phrase,witness", [
    ("passes after C3 has run", "C3"),
    ("Depends on C5 for the installed check", "C5"),
    ("depend on C3", "C3"),
])
def test_explicit_dependency_phrasing_is_flagged(phrase, witness):
    assert [(f["row"], f["witness"]) for f in coupling_findings(_rows(phrase))] == [("C1", witness)]


def test_id_that_merely_prefixes_another_is_not_an_edge():
    assert coupling_findings(_rows("passes after C30 has run")) == []


def test_depends_on_edge_still_flags_without_any_acceptance_text():
    rows = _rows("")
    rows[0]["depends_on"] = [{"chunk": "C3"}]
    assert [(f["row"], f["witness"]) for f in coupling_findings(rows)] == [("C1", "C3")]
