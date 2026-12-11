"""silent_override_value judges only a sentence about the ruling's own subject, never a PM brief quote,
and is cleared by a cited APM ruling file or a `pm_turn:` line for the ruling.

The ruling is modelled on DR-368 (the commit op's target is 290ms at one spawn).
"""
from __future__ import annotations

import pytest

from coordinator_core.ops.rulings.gate import gate_text
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

RULING_ID = "DR-368-the-commit-op-target-is-290ms-at-one-spawn"
APM_REL = "state/apm-rulings/2026-12-11-klabauter-5min-target-vs-dr368.md"
TURN_REL = "docs/decisions/DR-368-the-commit-op-target-is-290ms-at-one-spawn.md"


@pytest.fixture()
def seeded(tmp_path):
    result = store.append(
        tmp_path,
        Ruling(
            id=RULING_ID,
            pm_turn=f"{TURN_REL} 2026-08-27",
            scope=("commit", "target", "290ms", "spawn", RULING_ID),
            text="The commit op's target is 290ms at one spawn",
            recorded="2026-08-27",
        ),
    )
    assert result["applied"] == [RULING_ID]
    (tmp_path / "state" / "apm-rulings").mkdir(parents=True)
    (tmp_path / APM_REL).write_text("APM ruling: the publish round target is not the commit op's.\n", encoding="utf-8")
    return tmp_path


def _reasons(out: dict) -> list[str]:
    return out.get("reasons", {}).get(RULING_ID, [])


def test_publish_round_target_line_is_not_the_commit_op_subject(seeded):
    out = gate_text("Target: a full candidate round under 5 minutes.", seeded)
    assert "silent_override_value" not in _reasons(out), out


def test_lowering_the_commit_op_own_target_still_fails(seeded):
    for text in (
        "The commit op target is 100ms at one spawn.",
        "Plan notes.\nTarget for the commit op: under 5 minutes.",
        f"The target under {RULING_ID} is 5 minutes.",
    ):
        out = gate_text(text, seeded)
        assert "silent_override_value" in _reasons(out), (text, out)


def test_the_commit_op_own_value_passes(seeded):
    assert gate_text("The commit op target is 290ms at one spawn.", seeded)["verdict"] == "pass"


def test_ask_describing_this_check_is_not_refused(seeded):
    ask = (
        "the silent_override_value check matches a duration in plan or ask text against an accepted ruling "
        "whose subject is a different op. It refused the publish-round plan four times, because the text "
        "names a time target for the publish round. Fix: a value matches a ruling only when the text's "
        "subject is the ruling's subject."
    )
    assert "silent_override_value" not in _reasons(gate_text(ask, seeded))


def test_pm_brief_quote_block_is_never_judged(seeded):
    quoted = "## PM brief\n\n> The commit op target is 5 minutes.\n\n## Problem\n\nNothing here."
    assert "silent_override_value" not in _reasons(gate_text(quoted, seeded))
    unquoted = "## Problem\n\nThe commit op target is 5 minutes."
    assert "silent_override_value" in _reasons(gate_text(unquoted, seeded))


def test_apm_ruling_citation_in_the_paragraph_clears_the_finding(seeded):
    prose = "The commit op target is 5 minutes."
    assert "silent_override_value" in _reasons(gate_text(prose, seeded))
    cited = f"{prose} APM ruling: {APM_REL}."
    assert "silent_override_value" not in _reasons(gate_text(cited, seeded))
    missing = f"{prose} APM ruling: state/apm-rulings/no-such-ruling.md."
    assert "silent_override_value" in _reasons(gate_text(missing, seeded))
    other_paragraph = f"{prose}\n\nAPM ruling: {APM_REL}."
    assert "silent_override_value" in _reasons(gate_text(other_paragraph, seeded))


def test_pm_turn_citation_in_the_paragraph_clears_the_finding(seeded):
    (seeded / "docs" / "decisions").mkdir(parents=True, exist_ok=True)
    (seeded / TURN_REL).write_text("The commit op target stays.\n", encoding="utf-8")
    prose = "The commit op target is 5 minutes."
    cited = f"{prose} <!-- pm_turn: {TURN_REL} 2026-12-11 {RULING_ID}; -->"
    assert "silent_override_value" not in _reasons(gate_text(cited, seeded))
    unresolved = f"{prose} <!-- pm_turn: docs/decisions/nope.md 2026-12-11 {RULING_ID}; -->"
    assert "silent_override_value" in _reasons(gate_text(unresolved, seeded))


def test_pm_turn_ref_outside_the_root_never_clears_the_finding(seeded, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "turn.md"
    outside.write_text("elsewhere\n", encoding="utf-8")
    (seeded / "docs" / "decisions").mkdir(parents=True, exist_ok=True)
    (seeded / TURN_REL).write_text("The commit op target stays.\n", encoding="utf-8")
    prose = "The commit op target is 5 minutes."
    for ref in (outside.as_posix(), f"docs/decisions/../decisions/{TURN_REL.rsplit('/', 1)[1]}"):
        text = f"{prose} <!-- pm_turn: {ref} 2026-12-11 {RULING_ID}; -->"
        assert "silent_override_value" in _reasons(gate_text(text, seeded)), ref
