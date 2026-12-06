"""The terminal criterion judge is told to read the recorded PM words, hunt a whole-tree counterexample and return a coverage report."""

import json

from coordinator_core.ops.requirement_register import JudgeEvidence
from coordinator_core.ops.review_mint.execute_review import COVERAGE_KEY, criterion_judge_brief, criterion_judge_parts
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _judge_review
from coordinator_core.verify_coverage.contract import VERDICTS

_SCHEMAS = {**_STAGE_SCHEMAS, "judge-result": {"type": "object"}}
_BASE = dict(plan_path="docs/plans/example.md", run_base_sha="a" * 40)


def test_default_prompt_names_the_ask_files_the_whole_tree_search_and_the_coverage_report():
    parts = criterion_judge_parts(
        _judge_review(),
        stage_schemas=_SCHEMAS,
        evidence=JudgeEvidence(uncovered_turns=[(5, "unrelated session chatter")]),
        **_BASE,
    )
    assert parts is not None
    for needle in (
        "pm-intent.md",
        "relayed-ask.md",
        "requirements.md",
        "Search the whole tree",
        "SCOPE_SMALLER_THAN_REQUIREMENT",
        "REQUIREMENT_SCOPE_UNDECLARED",
        "coverage_report: none handed in",
    ):
        assert needle in parts.prompt, needle
    assert "baton.pm_turns" not in parts.prompt
    assert "PM turns no register row covers:" not in parts.prompt


def test_a_handed_in_coverage_report_is_inlined_verbatim():
    report = {"verdict": "SCOPE_SMALLER_THAN_REQUIREMENT", "missed_sites": ["tools/b/y.py"]}
    parts = criterion_judge_parts(_judge_review(), stage_schemas=_SCHEMAS, coverage_report=report, **_BASE)
    assert f"coverage_report: {json.dumps(report, sort_keys=True)}" in parts.prompt
    assert "none handed in" not in parts.prompt


def test_the_brief_and_the_parts_render_the_same_pm_words_prompt():
    review = _judge_review()
    report = {"verdict": "COVERED"}
    prompt, schema = criterion_judge_brief(review, stage_schemas=_SCHEMAS, coverage_report=report, **_BASE)
    parts = criterion_judge_parts(review, stage_schemas=_SCHEMAS, coverage_report=report, **_BASE)
    assert prompt == parts.prompt
    assert schema == parts.schema


def test_the_result_schema_carries_a_coverage_object_with_the_four_verdicts():
    parts = criterion_judge_parts(_judge_review(), stage_schemas=_SCHEMAS, **_BASE)
    coverage = parts.schema["properties"][COVERAGE_KEY]
    assert coverage["required"] == ["verdict"]
    assert coverage["properties"]["verdict"]["enum"] == list(VERDICTS)
    assert COVERAGE_KEY not in parts.schema["required"]


def test_every_recorded_pm_verbatim_is_carried_inline_unparaphrased():
    verbatims = [("pm_turn 3", "pfft, I outrank the APM."), ("pm_turn 7", "we publish.")]
    parts = criterion_judge_parts(_judge_review(), stage_schemas=_SCHEMAS, pm_verbatims=verbatims, **_BASE)
    for label, text in verbatims:
        assert f"PM verbatim ({label}):\n{text}" in parts.prompt
    bare = criterion_judge_parts(_judge_review(), stage_schemas=_SCHEMAS, **_BASE)
    assert "PM verbatim (" not in bare.prompt
