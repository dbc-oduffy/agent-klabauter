"""A rulings-gate refusal on the dispatch.emit ask path names each offending field, sentence, line and ruling."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_brief
from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

RULING_ID = "2026-12-04-extraction-300s-is-a-target-not-a-ceiling"
RESTATEMENT = "Extraction wall time must stay under 120s."
KEYS = {"source", "sentence", "line", "text", "ruling", "kind"}


@pytest.fixture()
def ruled(repo):  # noqa: F811
    (repo / ".git").mkdir(exist_ok=True)
    ruling = Ruling(
        id=RULING_ID,
        pm_turn="docs/decisions/2026-12-04-extraction-300s-is-a-target-not-a-ceiling.md 2026-12-04",
        scope=("extraction",),
        text="Extraction wall time stays under 300s for a pico-slice as the target.",
        recorded="2026-12-04",
    )
    assert store.append(repo, ruling)["applied"] == [RULING_ID]
    return repo


def _assert_location(loc: dict, source: str, line: int) -> None:
    assert set(loc) == KEYS
    assert loc["source"] == source
    assert loc["line"] == line
    assert loc["sentence"] == RESTATEMENT
    assert loc["ruling"] == RULING_ID
    assert loc["kind"] == "silent_override_value"


def test_em_brief_refusal_carries_and_names_its_location(ruled):
    with pytest.raises(ask_brief.EmBriefRefused) as caught:
        ask_brief.load_em_brief(ruled, brief=f"Context.\n{RESTATEMENT}", brief_file=None)
    _assert_location(caught.value.locations[0], "em_brief", 2)
    assert f'[em_brief line 2: "{RESTATEMENT}" -> {RULING_ID} (silent_override_value)]' in str(caught.value)


def test_em_brief_file_refusal_labels_the_file(ruled):
    (ruled / "brief.md").write_text(RESTATEMENT + "\n", encoding="utf-8")
    with pytest.raises(ask_brief.EmBriefRefused) as caught:
        ask_brief.load_em_brief(ruled, brief=None, brief_file="brief.md")
    _assert_location(caught.value.locations[0], "em_brief:brief.md", 1)


def test_em_brief_passing_text_raises_nothing(ruled):
    brief = ask_brief.load_em_brief(ruled, brief="Scoring overhead stays under 40s per query.", brief_file=None)
    assert brief is not None


def test_ruling_refusal_keeps_its_str_return_without_location_clauses(ruled):
    out = ask_brief.ruling_refusal(ruled, RESTATEMENT)
    assert isinstance(out, str) and "[em_brief" not in out
    assert ask_brief.ruling_refusal(ruled, "Scoring overhead stays under 40s per query.") is None
    text, locs = ask_brief.ruling_refusal_detail(ruled, RESTATEMENT, source="ask_text")
    assert locs[0]["source"] == "ask_text" and text.endswith(")]")


def test_exit_criterion_statement_refusal_reaches_the_sizing_fire_exception(ruled):
    _put(ruled, exit_criterion={"statement": RESTATEMENT, "accepted": None})
    with pytest.raises(SizingFireRefused) as caught:
        _gate_sizing_at_emit(ruled, REL, ["x.py"])
    exc = caught.value
    assert len(exc.locations) == 1
    _assert_location(exc.locations[0], "exit_criterion.statement", 1)
    assert f'[exit_criterion.statement line 1: "{RESTATEMENT}" -> {RULING_ID} (silent_override_value)]' in str(exc)


def test_each_sizing_field_is_labelled_alone(ruled):
    _put(
        ruled,
        intent=RESTATEMENT,
        premise={"provenance": "read", "evidence": f"tests/x.py:3\n{RESTATEMENT}"},
        exit_criterion={"statement": f"done\n{RESTATEMENT}", "accepted": None},
    )
    with pytest.raises(SizingFireRefused) as caught:
        _gate_sizing_at_emit(ruled, REL, ["x.py"])
    assert [(l["source"], l["line"]) for l in caught.value.locations] == [("intent", 1), ("exit_criterion.statement", 2)]


def test_a_sizing_that_restates_nothing_raises_no_locations(ruled):
    _put(ruled, exit_criterion={"statement": "Scoring overhead stays under 40s per query.", "accepted": None})
    try:
        _gate_sizing_at_emit(ruled, REL, ["x.py"])
    except SizingFireRefused as exc:
        assert exc.locations == []


def test_default_sizing_fire_refused_has_no_locations():
    assert SizingFireRefused(["x"]).locations == []
