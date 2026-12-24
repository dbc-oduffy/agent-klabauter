"""The code-reviewer prompts at all three sites tell the reviewer a gap-titled row is a gap to close;
other agents' prompts do not carry the sentence."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit.ask_contract import GAP_TITLE_PREFIX
from coordinator_core.ops.review_mint.execute_review import (
    _BRIEF_CONFORMANCE_CLAUSE,
    OperativeCriterion,
    compose_execute_review,
)
from coordinator_core.ops.review_mint.post_exec_tail import ReviewGroup
from coordinator_core.ops.review_mint.roster import parse_execute_review
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _ratio_review, _v5_fragment

_GROUPS = [ReviewGroup(index=0, rows=("C1",), paths=("a/one.py",), quiescence_rows=("C1",))]
_SENTENCE = _BRIEF_CONFORMANCE_CLAUSE[
    _BRIEF_CONFORMANCE_CLAUSE.index("names a gap to close") : _BRIEF_CONFORMANCE_CLAUSE.index("gap's")
]


def _blocks(**extra):
    review = parse_execute_review(_v5_fragment(), signals={"named": ["coordinator:staff-eng"]})
    kwargs = dict(
        stage_schemas=_STAGE_SCHEMAS,
        plan_path="docs/plans/example.md",
        run_base_sha="a" * 40,
        declared_paths=["a/one.py"],
        run_key="k",
        executor_rows=1,
        criterion=OperativeCriterion("s"),
    )
    kwargs.update(extra)
    return [block for _, block in compose_execute_review(review, **kwargs)]


def test_clause_carries_the_gap_sentence_and_prefix():
    assert GAP_TITLE_PREFIX in _BRIEF_CONFORMANCE_CLAUSE
    assert "asserts the gap's state is `unmet`" in _BRIEF_CONFORMANCE_CLAUSE


def test_sentence_rides_exactly_where_the_brief_conformance_clause_rides():
    for extra in ({}, {"review_groups": _GROUPS}):
        joined = "\n".join(_blocks(**extra))
        assert joined.count(_SENTENCE) > 0
        assert joined.count(_SENTENCE) == joined.count("Brief conformance:")
        assert joined.count(GAP_TITLE_PREFIX) >= joined.count(_SENTENCE)


def test_sentence_is_absent_from_non_code_reviewer_prompts():
    for block in _blocks():
        if "Brief conformance:" not in block:
            assert _SENTENCE not in block


_CAPPED_ROW = {
    "type": "object",
    "required": ["brief_item", "requirement", "file_line", "verified_how", "status"],
    "additionalProperties": False,
    "properties": {
        "brief_item": {"type": "string", "maxLength": 300},
        "requirement": {"type": "string", "maxLength": 200},
        "file_line": {"type": "string", "maxLength": 200},
        "verified_how": {"type": "string", "maxLength": 200},
        "status": {"type": "string", "enum": ["met", "partial", "unmet"]},
    },
}
_CAPPED_SCHEMAS = {
    **_STAGE_SCHEMAS,
    "brief-conformance-row": _CAPPED_ROW,
    "slice-review-result": {
        "type": "object",
        "properties": {
            "slice_id": {"type": "string"},
            "brief_conformance": {"type": "array", "items": {"$ref": "#/$defs/brief-conformance-row"}},
        },
    },
}


def _row(**over):
    return {"file_line": "a.py:1", "verified_how": "read", "status": "met", **over}


def _validator(schema_name="slice-review-result"):
    import jsonschema

    from coordinator_core.ops.review_mint.execute_review import _schema_literal

    return jsonschema.Draft202012Validator(json.loads(_schema_literal(schema_name, _CAPPED_SCHEMAS)))


def test_a_301_character_item_and_requirement_and_an_id_only_row_pass_the_composed_schema():
    validator = _validator()
    for rows in (
        [_row(brief_item="x" * 301, requirement="y" * 301)],
        [_row(requirement_id="R1")],
        [_row(brief_item="x" * 301, requirement_id="R1")],
    ):
        assert not list(validator.iter_errors({"slice_id": "s", "brief_conformance": rows}))


def test_a_row_naming_neither_the_item_nor_its_id_is_refused():
    errors = list(_validator().iter_errors({"slice_id": "s", "brief_conformance": [_row(requirement="r")]}))
    assert errors


def test_the_widened_schema_still_caps_fields_that_are_not_requirement_text():
    validator = _validator()
    for over in ({"file_line": "f" * 201}, {"verified_how": "v" * 201}, {"requirement_id": "R" * 101}, {"status": "x"}):
        errors = list(validator.iter_errors({"slice_id": "s", "brief_conformance": [{**_row(requirement_id="R1"), **over}]}))
        assert errors, over


def test_every_composed_reviewer_schema_embeds_the_widened_row_and_never_the_capped_one():
    capped = '"brief_item": ' + json.dumps(_CAPPED_ROW["properties"]["brief_item"], sort_keys=True)
    for extra in ({}, {"review_groups": _GROUPS}, {"prep_in_wave": True, "executor_rows": 4}):
        review = (
            _ratio_review() if extra.get("prep_in_wave")
            else parse_execute_review(_v5_fragment(), signals={"named": ["coordinator:staff-eng"]})
        )
        kwargs = dict(
            stage_schemas=_CAPPED_SCHEMAS, plan_path="docs/plans/example.md", run_base_sha="a" * 40,
            declared_paths=["a/one.py"], run_key="k", executor_rows=1, criterion=OperativeCriterion("s"),
        )
        kwargs.update(extra)
        text = "\n".join(b for _, b in compose_execute_review(review, **kwargs))
        assert '"requirement_id"' in text and capped not in text and '"maxLength": 300, "type": "string"}, "file_line"' not in text


def test_the_clause_cites_the_ledger_id_and_quotes_verbatim_otherwise():
    assert "requirement_id" in _BRIEF_CONFORMANCE_CLAUSE
    assert "ledger id" in _BRIEF_CONFORMANCE_CLAUSE and "verbatim" in _BRIEF_CONFORMANCE_CLAUSE
