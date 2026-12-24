"""The terminal criterion judge is told to read the recorded PM words, hunt a whole-tree counterexample and return a coverage report."""

import json
import re

import pytest

from coordinator_core import ipc
from coordinator_core.ops.plan_tasks_mutate import read_criterion_evidence

from coordinator_core.ops.requirement_register import JudgeEvidence
from coordinator_core.ops.review_mint.execute_review import COVERAGE_KEY, criterion_judge_brief, criterion_judge_parts
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _judge_review
from coordinator_core.verify_coverage.contract import (
    COVERED,
    REQUIREMENT_SCOPE_UNDECLARED,
    REQUIREMENT_SCOPE_UNDECLARED_REMEDY,
    SCOPE_SMALLER_THAN_REQUIREMENT,
    UNCHECKABLE,
    VERDICTS,
)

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


@pytest.mark.parametrize(
    ("verdict", "missed_sites"),
    [
        (SCOPE_SMALLER_THAN_REQUIREMENT, ["tools/b/y.py", "tools/c/z.py"]),
        (REQUIREMENT_SCOPE_UNDECLARED, []),
        (UNCHECKABLE, []),
        (COVERED, []),
        (None, []),
    ],
)
def test_brief_leads_with_effective_red_coverage(verdict, missed_sites):
    report = {"verdict": verdict, "missed_sites": missed_sites} if verdict else None
    head = "Judge this reviewed revision."
    verbatim = "Check the entire tree.\nInclude its tools."
    prompt, _ = criterion_judge_brief(
        _judge_review(), stage_schemas=_SCHEMAS, prompt_head=head, coverage_report=report,
        pm_verbatims=[("pm_turn 3", verbatim)], **_BASE,
    )
    lead = prompt.split(head, 1)[0]
    if verdict in (SCOPE_SMALLER_THAN_REQUIREMENT, REQUIREMENT_SCOPE_UNDECLARED):
        assert lead.startswith(f"Red PM coverage: {verdict}")
        assert "not_met" in lead
        assert f"missed_sites: {json.dumps(missed_sites)}" in lead
        if verdict == REQUIREMENT_SCOPE_UNDECLARED:
            assert REQUIREMENT_SCOPE_UNDECLARED_REMEDY in lead
        else:
            assert "roots or match rule" in lead
    else:
        assert lead == ""
    assert f"PM verbatim (pm_turn 3):\n{verbatim}" in prompt
    if report is None:
        assert "coverage_report: none handed in" in prompt
    else:
        assert f"coverage_report: {json.dumps(report, sort_keys=True)}" in prompt


def test_brief_record_example_round_trips_through_registered_op(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path.parent)
    prompt, _ = criterion_judge_brief(
        _judge_review(), stage_schemas=_SCHEMAS, repo_root=tmp_path, **_BASE,
    )
    example = re.search(r"`coordinator-invoke (criterion_evidence\.record) '([^']+)'`", prompt)
    assert example is not None
    op, payload = example.groups()
    params = json.loads(payload)
    (tmp_path / ".git").mkdir()
    plan = tmp_path / params["plan_path"]
    output = tmp_path / params["output_path"]
    assert plan.resolve().is_relative_to(tmp_path)
    assert output.resolve().is_relative_to(tmp_path)
    plan.parent.mkdir(parents=True)
    plan.write_text("---\nplan_id: example\n---\n", encoding="utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"3 passed\n")

    record = ipc.get_op_handler(op)
    missing_exit_code = {key: value for key, value in params.items() if key != "exit_code"}
    assert "exit_code" in record(missing_exit_code, repo_root=tmp_path / ".git")["error"]
    assert not read_criterion_evidence(plan)

    result = record(params, repo_root=tmp_path / ".git")
    assert result["recorded"] is True, result
    (entry,) = read_criterion_evidence(plan)
    assert type(params["exit_code"]) is int
    assert entry["exit_code"] == params["exit_code"]
    assert entry["clause"] == params["clause"]
    assert entry["command"] == params["command"]
    assert entry["output_path"] == params["output_path"]
    assert entry["output_tail"] == "3 passed\n"
    assert entry["output_sha256"] == result["output_sha256"]
