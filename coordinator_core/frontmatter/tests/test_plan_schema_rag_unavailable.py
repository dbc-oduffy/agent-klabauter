"""plan.schema.json admits the optional `rag_unavailable` {reason, tools_missing} flag and refuses malformed shapes."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.frontmatter.schema_validate import validate_frontmatter

_PLAN_SCHEMA = Path(__file__).parent.parent / "schemas" / "plan.schema.json"


def _plan(**overrides) -> dict:
    base = {"title": "T", "created": "2026-12-17", "author": "a", "status": "draft"}
    base.update(overrides)
    return base


def test_plan_without_the_flag_is_valid() -> None:
    assert validate_frontmatter(_plan(), _PLAN_SCHEMA) == []


def test_flag_object_is_admitted() -> None:
    fm = _plan(rag_unavailable={"reason": "no tools exposed", "tools_missing": ["project_symbol"]})
    assert validate_frontmatter(fm, _PLAN_SCHEMA) == []


def test_flag_with_reason_only_is_admitted() -> None:
    assert validate_frontmatter(_plan(rag_unavailable={"reason": "timeout"}), _PLAN_SCHEMA) == []


def test_non_object_flag_is_refused() -> None:
    assert validate_frontmatter(_plan(rag_unavailable="yes"), _PLAN_SCHEMA) != []


def test_flag_without_reason_is_refused() -> None:
    assert validate_frontmatter(_plan(rag_unavailable={"tools_missing": []}), _PLAN_SCHEMA) != []


def test_flag_with_unknown_key_is_refused() -> None:
    assert validate_frontmatter(_plan(rag_unavailable={"reason": "x", "extra": 1}), _PLAN_SCHEMA) != []
