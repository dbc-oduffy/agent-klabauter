"""The gate accepts an accepted rule quoted verbatim and a heading cross-reference to "Open questions"."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.rulings.contract import Ruling
from coordinator_core.rulings.detect import detect

FIXTURE = Path(__file__).parent / "fixtures" / "quoted_rule_and_crossref.md"

T11_TEXT = (
    "Hair photos: accept every readable hair photo at varied angles, not only frontal ones. The hair guards must not "
    "reject a photo for angle; every production run records the hair angle it saw, renders run on whatever angle arrives, "
    "and a photo is flagged only when it is unreadable."
)
T11 = Ruling(
    id="2026-12-11-hair-accepts-every-angle-dr-da1000.T11",
    pm_turn="state/sizings/x.yaml R1",
    scope=("hair", "hair photos", "hair angle"),
    text=T11_TEXT,
    recorded="2026-12-11",
)


def _run(text, tmp_path):
    return detect(text, [T11], tmp_path)


def _clean(out):
    return out["verdict"] == "pass" and out["unnamed_deferrals"] == [] and out["contradicted"] == []


def test_the_fixture_passes(tmp_path):
    out = _run(FIXTURE.read_text(encoding="utf-8"), tmp_path)
    assert _clean(out), out


@pytest.mark.parametrize(
    "form",
    [
        T11_TEXT + "\n",
        "> " + T11_TEXT + "\n",
        "“" + T11_TEXT + "”\n",
        '"' + T11_TEXT + '"\n',
    ],
    ids=["plain", "blockquote", "curly-quoted", "double-quoted"],
)
def test_the_rule_quoted_exactly_is_not_its_negation(form, tmp_path):
    assert _clean(_run(form, tmp_path)), _run(form, tmp_path)


@pytest.mark.parametrize(
    "line",
    [
        "R1 | covered | see ## Open questions\n",
        "Covered under the Open Questions heading.\n",
        "Covered in the open questions section.\n",
        "Covered under § Open questions.\n",
    ],
)
def test_a_heading_cross_reference_is_not_an_unnamed_deferral(line, tmp_path):
    out = _run(line, tmp_path)
    assert out["unnamed_deferrals"] == [], out
    assert out["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        "Prior doc said:\n\n> Open questions for the PM\n> 1. which backend\n",
        "Prior doc:\n\n```\nOpen questions for the PM\n1. which backend\n```\n",
        "Prior doc:\n\n```\nintro\n\nOpen questions for the PM\n```\n",
        "The earlier document's Open Questions for the PM heading maps to DR-309.\n",
        'The heading "Open questions for the PM" is quoted.\n',
    ],
    ids=["blockquote", "code-fence", "fence-across-blank-line", "prose-named", "quotation-marks"],
)
def test_a_quoted_fenced_or_named_open_questions_heading_is_not_an_unnamed_deferral(text, tmp_path):
    out = _run(text, tmp_path)
    assert out["unnamed_deferrals"] == [], out
    assert out["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        "Open questions for the PM: which backend wins.\n",
        "```\nquoted\n```\n\nOpen questions for the PM: which backend wins.\n",
        "> quoted\n\nOpen questions for the PM: which backend wins.\n",
    ],
    ids=["live", "after-fence", "after-blockquote"],
)
def test_a_live_open_questions_ask_beside_quoted_material_still_refuses(text, tmp_path):
    out = _run(text, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["unnamed_deferrals"]


@pytest.mark.parametrize(
    "text",
    [
        "The synthesis documents ... under **Limitations** and **Open Questions**, for the PM. "
        "Those findings are present in the synthesis.\n",
        "Findings sit in **Open Questions** of the synthesis, for the PM.\n",
        "Covered under Limitations and Open Questions, for the PM.\n",
    ],
    ids=["exact-sentence", "emphasised", "list-of-names"],
)
def test_naming_an_open_questions_section_is_no_deferral(text, tmp_path):
    out = _run(text, tmp_path)
    assert out["unnamed_deferrals"] == [], out
    assert out["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        "Open questions: which backend wins, for the PM.\n",
        "**Open Questions**: which backend wins, for the PM.\n",
        "**Open Questions:** which backend wins, for the PM.\n",
        "An open question remains for the PM.\n",
    ],
)
def test_a_live_open_questions_ask_is_still_unnamed(text, tmp_path):
    out = _run(text, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["unnamed_deferrals"]


def test_open_questions_as_a_deferral_still_refuses(tmp_path):
    out = _run("Open questions: which backend wins, for the PM.\n", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["unnamed_deferrals"]


def test_an_inverted_rule_still_flags_silent_override_negation(tmp_path):
    inverted = T11_TEXT.replace("must not reject", "reject") + "\n"
    out = _run(inverted, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["reasons"][T11.id] == ["silent_override_negation"]
