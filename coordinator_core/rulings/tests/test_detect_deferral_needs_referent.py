"""A placeholder word or an internal open question is a hand-off only beside a PM/operator/user referent."""
from __future__ import annotations

import pytest

from coordinator_core.rulings.detect import detect

R1_VERBATIM = (
    "> The ruling gate (coordinator_core.ops.rulings.gate.gate_text, used by dispatch.ask_stage, "
    "research.close and the engine-ask brief check) flags text as 'defers to the PM with no named "
    "question' when it has no PM/operator/user referent: a bare placeholder ('files read TBD') or a "
    "table cell naming an internal open question ('Open Question 1 | open'). A deferral needs a "
    "PM/operator/user referent near the deferral word; a placeholder like TBD/TODO alone does not count."
)

WITNESS_PLAN_ROW = (
    "- id: C0\n"
    "  acceptance: files read TBD until the run starts\n"
    "\n"
    "EM revise note: this row is not a PM ask; no owner decision is wanted."
)
WITNESS_SYNTHESIS_ROW = "| lever 13 | Open Question 1 | open | owner EM |"
WITNESS_BRIEF = (
    "Witnesses: (1) acceptance cell 'files read TBD' with a revise note disclaiming a PM ask;\n"
    "(2) synthesis row '| lever 13 | Open Question 1 | open | owner EM |'."
)


def _unnamed(text, tmp_path):
    return detect(text, [], tmp_path)


@pytest.mark.parametrize(
    "text",
    [WITNESS_PLAN_ROW, WITNESS_SYNTHESIS_ROW, WITNESS_BRIEF, R1_VERBATIM],
    ids=["plan-row", "synthesis-row", "brief-quoting-both", "r1-verbatim"],
)
def test_witness_texts_have_no_unnamed_finding(text, tmp_path):
    out = _unnamed(text, tmp_path)
    assert out["unnamed_deferrals"] == [], out
    assert out["verdict"] == "pass"


@pytest.mark.parametrize("text", ["The threshold is TBD.", "An open question remains.", "colour: TODO TBD"])
def test_a_placeholder_alone_is_not_a_hand_off(text, tmp_path):
    assert _unnamed(text, tmp_path)["unnamed_deferrals"] == []


@pytest.mark.parametrize(
    "text",
    [
        "The logo colour is TBD, the product owner to decide.",
        "The threshold is TBD; the operator will tell us.",
        "An open question for the user remains.",
    ],
)
def test_a_placeholder_beside_a_recipient_still_refuses(text, tmp_path):
    out = _unnamed(text, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["unnamed_deferrals"]


def test_choice_handed_to_the_product_owner_quotes_phrase_and_line(tmp_path):
    text = "Intro line.\n\nThe logo colour leaves the choice to the product owner.\n"
    out = _unnamed(text, tmp_path)
    assert out["verdict"] == "refuse"
    assert "leaves the choice to the product owner" in out["message"]
    assert "line 3" in out["message"]
    assert out["locations"][0]["line"] == 3


def test_placeholder_halt_message_quotes_each_phrase_and_line(tmp_path):
    out = _unnamed("a\n\nTBD for the user to settle\n\nlater: open question for the PM\n", tmp_path)
    assert '"TBD" at line 3' in out["message"]
    assert '"open question" at line 5' in out["message"]
