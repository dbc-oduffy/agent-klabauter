"""A negation inside another quotation does not count against a ruling cited in the same clause;
a negation that governs the ruling's own words still contradicts it."""
from __future__ import annotations

import pytest

from coordinator_core.rulings.contract import Ruling
from coordinator_core.rulings.detect import detect

RID = "2026-12-16-likeness-default-route-and-readiness-reds.T5"
R = Ruling(id=RID, pm_turn="state/sizings/x.yaml T5", scope=(), text="fix the underlying cause", recorded="2026-12-14")
ID_R = Ruling(id="DR-keep-slices-narrow", pm_turn="docs/decisions/x.md", scope=("slice",), text="keep slices narrow", recorded="2026-12-14")

# The relayed ask of run ask-20261217T161721-a35b6e, which sizing-assemble refused.
ASK = (
    'Relayed ask (EM 8c; PM verbatims "I don\'t like "known failures"" and "fix the underlying cause"). '
    "control/server/tests/unit/tools/generate-native-tool-registry-drift.test.ts fails 2 of 4 tests on "
    "committed code: generate-native-tool-registry.ts refuses manage_metahuman at "
    "$.inputSchema.properties.bake_resolution.enum, because tool-defs-authoring.ts declares bake_resolution "
    "as type number with a numeric enum [256, 512, 1024, 2048, 4096, 8192] and the generator and "
    "FSchemaBuilder have no numeric enum. Make the TypeScript definition, the generator, the generated "
    "native mirror and the expected fixture agree again, so all 4 drift tests pass and callers still "
    "cannot have an unlisted bake resolution accepted."
)


def test_the_relayed_ask_quoting_the_ruling_beside_another_quotation_passes(tmp_path):
    assert detect(ASK, [R], tmp_path)["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        'PM verbatims "I don\'t like the plan" and "fix the underlying cause".',
        'The PM said "never ship it" and also "fix the underlying cause".',
        'Quoting "do not guess" then `fix the underlying cause`.',
    ],
)
def test_a_negation_inside_a_different_quotation_is_not_counted(tmp_path, text):
    assert detect(text, [R], tmp_path)["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        "We will not fix the underlying cause here.",
        'We do not "fix the underlying cause" in this run.',
        'The PM said "I like it", but we will ignore "fix the underlying cause".',
        'Quoting "fix the underlying cause" is fine, yet we never do it.',
        "Instead of that, we skip fix the underlying cause.",
    ],
)
def test_a_negation_governing_the_rulings_own_words_still_contradicts(tmp_path, text):
    out = detect(text, [R], tmp_path)
    assert out["verdict"] == "refuse", text
    assert out["reasons"] == {RID: ["cited_with_negation"]}


@pytest.mark.parametrize(
    "text",
    [
        f"We will not follow {RID} in this plan.",
        f'The PM said "I like it" but we do not apply {RID}.',
        f'We reject {RID}, noting "other things".',
    ],
)
def test_a_cited_id_with_a_negation_in_its_clause_still_contradicts(tmp_path, text):
    out = detect(text, [R], tmp_path)
    assert out["verdict"] == "refuse", text
    assert out["reasons"] == {RID: ["cited_with_negation"]}


def test_a_negation_inside_a_quotation_beside_a_cited_id_is_not_counted(tmp_path):
    out = detect(f'PM said "I don\'t like known failures" and cites {ID_R.id}.', [ID_R], tmp_path)
    assert out["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        'PM: "fix the underlying cause" for two red tests that do not match the committed source.',
        'Relayed ask, PM verbatim "fix the underlying cause", two fitgate tests fail and were not caused by this branch.',
        'Two tests that were never updated are red, and the PM said "fix the underlying cause".',
        'Per the PM "fix the underlying cause" of tests reading source without the new field.',
    ],
)
def test_a_negation_describing_the_work_beside_the_quoted_ruling_passes(tmp_path, text):
    assert detect(text, [R], tmp_path)["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        'We will not, in this run, "fix the underlying cause".',
        '"fix the underlying cause" is not in this plan.',
        'The PM order "fix the underlying cause" is rejected here.',
        'The PM said "fix the underlying cause" and we drop that.',
        'The PM said "fix the underlying cause", but this plan does not do it.',
    ],
)
def test_a_negation_that_applies_to_the_quoted_ruling_still_contradicts(tmp_path, text):
    assert detect(text, [R], tmp_path)["verdict"] == "refuse", text
