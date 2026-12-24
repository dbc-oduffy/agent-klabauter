"""An amended sizing criterion supersedes the plan body's exit-criteria list for the delivery verifier."""

import json

import pytest

from coordinator_core.ops.review_mint.execute_review import (
    OperativeCriterion,
    _criterion_clause,
    delivery_supersession_clause,
    resolve_operative_criterion,
)
from coordinator_core.roadmap.prep_gate import _prime_exit


def test_clause_names_operative_statement_and_supersession():
    clause = delivery_supersession_clause(OperativeCriterion("clause A; clause B", "old"))
    assert "SUPERSEDED" in clause and "clause A; clause B" in clause


def test_no_clause_without_amendment():
    assert delivery_supersession_clause(None) == ""
    assert delivery_supersession_clause(OperativeCriterion("same")) == ""


_KEPT = "The output passes every named check"
_TAIL = "Entry point: tool.run; Runnable check: pytest test_output.py"
_SIZING = "state/sizings/fixture.yaml"


def _input(root, statement, *, sizing="accepted", amendments=(), kept=_KEPT):
    if sizing is not None:
        path = root / _SIZING
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"exit_criterion": {
                "statement": kept + "; UNWIRED: pending",
                "accepted": {"source": "engine-size-rule"},
                "amendments": [{"statement": value} for value in amendments],
            }}) if sizing == "accepted" else "invalid: [",
            encoding="utf-8",
        )
    block = {"statement": statement, "derived_from": _SIZING}
    text = "---\n" + json.dumps({"prime_exit_criterion": block}) + "\n---\n"
    return text, block


def test_multiline_sizing_reaches_judge_on_one_line(tmp_path):
    text, _ = _input(tmp_path, _KEPT + ". " + _TAIL, kept=_KEPT.replace(" every", "\n  every"))
    criterion = resolve_operative_criterion(text, tmp_path)
    assert criterion == OperativeCriterion(_KEPT + ". " + _TAIL, inherited=_KEPT)


def test_semicolon_tail_uses_the_preparation_boundary(tmp_path):
    text, block = _input(tmp_path, _KEPT.replace(" passes", "  passes") + "; " + _TAIL)
    prepared = _prime_exit({"prime_exit_criterion": block}, tmp_path)
    assert prepared["status"] == "PASS", prepared
    criterion = resolve_operative_criterion(text, tmp_path)
    assert criterion == OperativeCriterion(_KEPT + "; " + _TAIL, inherited=_KEPT)


@pytest.mark.parametrize("addition", [
    "; and the old path is deleted",
    ". A live run on the installed engine shows it",
    "; UNWIRED: no entry point",
])
def test_appended_requirements_and_named_checks_reach_every_judge(tmp_path, addition):
    from coordinator_core.ops.dispatch_emit import falsifier_integrity_phase as integrity

    statement = _KEPT + addition + "; " + _TAIL
    _, block = _input(tmp_path, statement)
    block["falsifier"] = {"how": "manual", "baseline_output": "green today", "expected_when_true": "red"}
    doc = {"prime_exit_criterion": block}
    text = "---\n" + json.dumps(doc) + "\n---\n"
    plan = tmp_path / "fixture.md"
    plan.write_text(text, encoding="utf-8")
    criterion = resolve_operative_criterion(text, tmp_path)
    assert criterion.statement == statement
    assert criterion.inherited == _KEPT
    for prompt in (_criterion_clause(criterion), delivery_supersession_clause(criterion)):
        assert statement in prompt
        assert "take precedence only in a conflict" in prompt
        assert prompt.endswith(_KEPT)
    (review,) = integrity.review_inputs([plan.name], repo_root=tmp_path, report_dir=tmp_path / "reports")
    assert review.criterion == statement
    assert statement in integrity._prompt(review)


@pytest.mark.parametrize("statement", [_KEPT.lower() + "; " + _TAIL, _KEPT + " on retries; " + _TAIL])
def test_invalid_boundary_still_refuses_and_review_does_not_split(tmp_path, statement):
    text, block = _input(tmp_path, statement)
    prepared = _prime_exit({"prime_exit_criterion": block}, tmp_path)
    assert prepared["kind"] == "prime-exit-diverges-from-sizing"
    criterion = resolve_operative_criterion(text, tmp_path)
    assert criterion.statement == statement
    assert delivery_supersession_clause(criterion) == ""


def test_latest_amendment_wins_over_an_inherited_statement_with_wiring(tmp_path):
    original = _KEPT + "; " + _TAIL
    text, _ = _input(tmp_path, original, amendments=("first amendment", "latest amendment"))
    criterion = resolve_operative_criterion(text, tmp_path)
    assert criterion == OperativeCriterion("latest amendment", original)
    assert delivery_supersession_clause(criterion) == delivery_supersession_clause(
        OperativeCriterion("latest amendment", _KEPT),
    )


@pytest.mark.parametrize("sizing", [None, "invalid"])
def test_unreadable_or_absent_sizing_preserves_authored_statement(tmp_path, sizing):
    original = _KEPT + "; " + _TAIL
    text, _ = _input(tmp_path, original, sizing=sizing)
    assert resolve_operative_criterion(text, tmp_path) == OperativeCriterion(original)


def test_no_tail_preserves_whole_statement(tmp_path):
    text, _ = _input(tmp_path, _KEPT)
    assert resolve_operative_criterion(text, tmp_path) == OperativeCriterion(_KEPT)
