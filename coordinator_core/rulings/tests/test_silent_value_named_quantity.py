"""silent_override_value fires only when a body sentence names the ruling's quantity phrase.

The ruling is modelled on example-retrieval-repo-ue-addon docs/decisions/2026-12-04-extraction-300s-is-a-target-not-a-ceiling.md
at that repo's HEAD 560945cdee (status accepted; the 300s wall-time bar for a pico-slice extraction).
"""
from __future__ import annotations

import pytest

from coordinator_core.ops.rulings.gate import gate_text
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling, Target
from coordinator_core.rulings.detect import _named_quantity, _NUMBER_RE

RULING_ID = "2026-12-04-extraction-300s-is-a-target-not-a-ceiling"
RULING_TEXT = (
    "Extraction wall time stays under 300s for a pico-slice as the target. "
    "It is not a ceiling that blocks a go when it cannot be reached."
)


def _ruling(**kw) -> Ruling:
    return Ruling(
        id=RULING_ID,
        pm_turn="docs/decisions/2026-12-04-extraction-300s-is-a-target-not-a-ceiling.md 2026-12-04",
        scope=("extraction", "pico-slice"),
        text=RULING_TEXT,
        recorded="2026-12-04",
        **kw,
    )


@pytest.fixture()
def seeded(tmp_path):
    assert store.append(tmp_path, _ruling())["applied"] == [RULING_ID]
    return tmp_path


def test_named_quantity_pins_the_extraction_wall_sentence():
    sentence = "extraction wall time stays under 300s"
    span = _NUMBER_RE.search(sentence).span()
    assert _named_quantity(sentence, span) == "extraction wall time"


@pytest.mark.parametrize(
    "sentence, phrase",
    [
        ("The probe budget is 500 ms per op.", "probe budget"),
        ("Scoring overhead must stay below 40s per query.", "Scoring overhead"),
        ("Gate tolerance <= 1 mm.", "Gate tolerance"),
        ("Wall time is at most 90 s.", "Wall time"),
        ("It takes 300s.", None),
        ("300s is the bar.", None),
    ],
)
def test_named_quantity_stops_at_the_comparator_span(sentence, phrase):
    assert _named_quantity(sentence, _NUMBER_RE.search(sentence).span()) == phrase


def test_scoring_overhead_time_is_not_a_restatement_of_the_extraction_wall(seeded):
    for text in (
        "Scoring overhead stays under 40s per query.",
        "Extraction work is reported below. Scoring overhead stays under 40s per query.",
    ):
        out = gate_text(text, seeded)
        assert out["verdict"] != "refuse", out


def test_extraction_wall_restatement_at_another_ceiling_refuses_with_its_line(seeded):
    out = gate_text("Plan notes.\nExtraction wall time must stay under 120s.", seeded)
    assert out["verdict"] == "refuse"
    assert out["contradicted"] == [RULING_ID]
    assert out["reasons"][RULING_ID] == ["silent_override_value"]
    hit = out["locations"][0]
    assert hit["reason"] == "silent_override_value"
    assert hit["line"] == 2
    assert "Extraction wall time must stay under 120s." in hit["phrase"]


def test_the_ruling_own_value_still_passes(seeded):
    assert gate_text("Extraction wall time stays under 300s.", seeded)["verdict"] == "pass"


def test_fact_without_a_named_quantity_is_skipped(tmp_path):
    store.append(
        tmp_path,
        Ruling(
            id="bare-fact", pm_turn="state/sizings/x.yaml R1", scope=("extraction",),
            text="300s is the bar for extraction.", recorded="2026-12-04",
        ),
    )
    assert gate_text("Extraction wall time must stay under 120s.", tmp_path)["verdict"] == "pass"


def test_ruling_with_targets_matches_on_the_target_quantity_for_other_dimensions(tmp_path):
    store.append(
        tmp_path,
        Ruling(
            id="gate-and-time", pm_turn="state/sizings/x.yaml R2", scope=("gate",),
            text="The gate tolerance is 1 mm. The gate warmup is 5 s.", recorded="2026-12-04",
            targets=(Target(quantity="gate tolerance", value=1, unit="mm", comparator="<="),),
        ),
    )
    assert gate_text("The gate tolerance warmup is 9 s.", tmp_path)["verdict"] == "refuse"
    assert gate_text("The gate retries every 9 s.", tmp_path)["verdict"] == "pass"
