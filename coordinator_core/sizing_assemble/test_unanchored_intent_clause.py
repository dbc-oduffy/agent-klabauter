"""The sizer flags an intent clause that traces to no PM, relayed or EM row."""

from __future__ import annotations

from coordinator_core.sizing_assemble import unanchored_intent_clauses

_ASK = "Fix the sizer so every requirement clause traces to a row anchor."
_INJECTOR = "loads a domain's accepted rulings at session start"


def _doc(intent: str, **extra):
    return {
        "intent": intent,
        "requirement_register": {"rows": [{"id": "R1", "anchor": "ask", "source_text": _ASK}]},
        **extra,
    }


def test_engine_composed_clause_with_no_anchoring_row_is_flagged() -> None:
    flagged = unanchored_intent_clauses(_doc(f"Fix the sizer so every requirement clause traces, and {_INJECTOR}"))
    assert flagged == [_INJECTOR]


def test_anchored_intent_is_not_flagged() -> None:
    assert unanchored_intent_clauses(_doc("Fix the sizer so every requirement clause traces")) == []


def test_an_em_revision_row_anchors_the_clause() -> None:
    doc = _doc(f"Fix the sizer, and {_INJECTOR}")
    doc["requirement_register"]["rows"].append(
        {"id": "A1", "anchor": "revision@2026-12-11T00:00:00Z from em-1", "source_text": _INJECTOR}
    )
    assert unanchored_intent_clauses(doc) == []


def test_a_clause_already_in_the_prior_intent_is_not_an_addition() -> None:
    doc = _doc(f"Fix the sizer, and {_INJECTOR}")
    assert unanchored_intent_clauses(doc, prior_intent=f"Fix the sizer, and {_INJECTOR}") == []
    assert unanchored_intent_clauses(doc, prior_intent="PLACEHOLDER intent") == [_INJECTOR]


def test_a_sizing_with_no_anchoring_source_has_nothing_to_trace_to() -> None:
    assert unanchored_intent_clauses({"intent": _INJECTOR}) == []
