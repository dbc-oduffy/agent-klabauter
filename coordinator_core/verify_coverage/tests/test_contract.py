"""Pins RequirementScope parsing and the plan-schema requirement_scope key."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

from coordinator_core.verify_coverage import contract

SCHEMA = Path(__file__).resolve().parents[2] / "frontmatter" / "schemas" / "plan.schema.json"

GOOD = {
    "sites_command": "git grep -n 'Status.FAILED' -- '*.py'",
    "roots": ["mcp_server", "tools"],
    "match": r"def \w+_judge",
}


def _falsifier_schema() -> dict:
    doc = json.loads(SCHEMA.read_text(encoding="utf-8"))
    return doc["properties"]["prime_exit_criterion"]["properties"]["falsifier"]


def _falsifier(**extra) -> dict:
    return {
        "how": "h",
        "baseline_output": "b",
        "baseline_ref": "abc",
        "expected_when_true": "e",
        **extra,
    }


def test_red_names_are_distinct_module_constants() -> None:
    assert len(set(contract.VERDICTS)) == 4
    assert contract.COVERED not in contract.RED_VERDICTS
    assert set(contract.RED_VERDICTS) == set(contract.VERDICTS) - {contract.COVERED}


def test_scope_round_trips() -> None:
    scope = contract.RequirementScope.from_dict(GOOD)
    assert scope.roots == ("mcp_server", "tools")
    assert scope.to_dict() == GOOD


def test_match_may_be_null() -> None:
    assert contract.RequirementScope.from_dict({**GOOD, "match": None}).match is None


@pytest.mark.parametrize(
    "bad",
    [
        {**GOOD, "sites_command": "git grep -n x > out.txt"},
        {**GOOD, "sites_command": "for f in a b; do echo $f; done"},
        {**GOOD, "sites_command": ""},
        {**GOOD, "roots": []},
        {**GOOD, "roots": ["/abs/path"]},
        {**GOOD, "roots": ["../escape"]},
        {**GOOD, "match": "(unclosed"},
        {**GOOD, "extra": 1},
    ],
)
def test_scope_refuses(bad: dict) -> None:
    with pytest.raises(ValueError):
        contract.RequirementScope.from_dict(bad)


def test_schema_admits_requirement_scope() -> None:
    jsonschema.validate(_falsifier(requirement_scope=GOOD), _falsifier_schema())
    jsonschema.validate(_falsifier(requirement_scope={**GOOD, "match": None}), _falsifier_schema())
    jsonschema.validate(_falsifier(), _falsifier_schema())


def test_schema_refuses_unknown_subkey_and_missing_required() -> None:
    schema = _falsifier_schema()
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_falsifier(requirement_scope={**GOOD, "extra": 1}), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_falsifier(requirement_scope={"roots": ["a"]}), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_falsifier(requirement_scope={**GOOD, "roots": []}), schema)


def test_nested_quantifier_match_is_refused_and_a_plain_one_still_parses() -> None:
    with pytest.raises(ValueError, match="nested quantifier"):
        contract.RequirementScope.from_dict({**GOOD, "match": "(a+)+$"})
    with pytest.raises(ValueError, match="nested quantifier"):
        contract.RequirementScope.from_dict({**GOOD, "match": "(a|aa)+$"})
    assert contract.RequirementScope.from_dict({**GOOD, "match": r"(judge|rate)_\w+"}).match == r"(judge|rate)_\w+"
