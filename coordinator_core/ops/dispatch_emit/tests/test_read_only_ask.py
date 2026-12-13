"""Tests for the read-only ask predicate."""

import pytest

from coordinator_core.ops.dispatch_emit.read_only_ask import (
    rules_out_builds,
    sizing_rules_out_builds,
)

WITNESS_R1 = (
    "A PM ask that orders read-only work (critique or review, explicitly no builds "
    "or launches) was split by sizing into research plus build children."
)


@pytest.mark.parametrize(
    "text",
    [
        "No builds or launches for this critique.",
        WITNESS_R1,
        "Please do not build anything.",
        "Don't launch the editor.",
        "Review it without building.",
        "without launching",
        "Zero builds please.",
        "This is read-only work, with no build step.",
        "READ-ONLY critique; WITHOUT launches",
        "no launch",
        "Read-only review of the net, no builds.",
        "Read-only critique, done without launching anything.",
        "This is a read-only pass and there must be no build.",
        "DON'T BUILD it",
        "Don’t launch it",
    ],
)
def test_negations_rule_out_builds(text):
    assert rules_out_builds(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Build the review tool",
        "Launch the new service and add builds to CI.",
        "We build and launch nightly.",
        "read-only mode flag; build the cache",
        "",
        "Fixes the no-build cache bug.",
        "The nightly launches no builds of X today.",
        "A read-only flag. Build the cache afterwards.",
        "Do build the tool and launch it.",
    ],
)
def test_positive_mentions_stay_false(text):
    assert rules_out_builds(text) is False


def test_non_string_is_false():
    assert rules_out_builds(None) is False  # type: ignore[arg-type]


def test_sizing_intent_checked():
    assert sizing_rules_out_builds({"intent": "No builds or launches."}) is True


def test_sizing_register_rows_checked():
    sizing = {
        "intent": "critique the net",
        "requirement_register": {"rows": [{"source_text": "x"}, {"source_text": WITNESS_R1}]},
    }
    assert sizing_rules_out_builds(sizing) is True


def test_sizing_without_negation_false():
    sizing = {
        "intent": "Build the review tool",
        "requirement_register": {"rows": [{"source_text": "Build it"}]},
    }
    assert sizing_rules_out_builds(sizing) is False


def test_sizing_malformed_false():
    assert sizing_rules_out_builds({}) is False
    assert sizing_rules_out_builds({"requirement_register": {"rows": None}}) is False
