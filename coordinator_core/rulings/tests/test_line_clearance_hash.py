"""An APM clearance is keyed to the judged paragraph's text hash, so a cleared sentence stays cleared when lines move."""

from __future__ import annotations

import pytest

from coordinator_core.ops import apm_consult
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.rulings.contract import Ruling
from coordinator_core.rulings.detect import detect

BUILD_GATE = Ruling(
    id="2026-12-01-build-gate",
    pm_turn="state/sizings/s.yaml R1",
    scope=("build", "gate"),
    text="The build gate must run before every merge; never skip the build gate.",
    recorded="2026-12-01",
)
SENTENCE = "K1 build gate before merge: confirm with the PM that the build gate must run before every merge?\n"
PLAN = "docs/plans/2026-12/x.md"


def _refusal(text, root):
    out = detect(text, [BUILD_GATE], root, path=PLAN)
    assert out["verdict"] == "refuse"
    return out["citation_defects"][0]


def _kinds(text, root):
    return [d["kind"] for d in detect(text, [BUILD_GATE], root, path=PLAN).get("citation_defects", [])]


def _record(root, sha, ruling, *, does_not_rewrite=True, consult_id="apm-0123456789ab"):
    request = {
        "consult_id": consult_id, "question": "does this line rewrite the ruling?", "family": "claude",
        "clears": [{"text_sha256": sha, "ruling": ruling}],
    }
    value = {"verdict": "it does not", "rationale": "because", "does_not_rewrite": does_not_rewrite}
    return apm_consult._write_ruling(root, request, "m", value)


def test_a_cleared_sentence_moved_n_lines_stays_cleared(tmp_path):
    defect = _refusal(SENTENCE, tmp_path)
    sha = defect["clearance_sha256"]
    assert sha in defect["question"] and defect["record"] == BUILD_GATE.id
    _record(tmp_path, sha, BUILD_GATE.id)
    assert _kinds(SENTENCE, tmp_path) == []
    moved = "Intro line.\n\nAnother paragraph.\n\nYet another one.\n\n" + SENTENCE
    assert _kinds(moved, tmp_path) == []


def test_the_hash_ignores_the_line_number_and_whitespace(tmp_path):
    first = _refusal(SENTENCE, tmp_path)["clearance_sha256"]
    moved = _refusal("Intro.\n\n" * 7 + SENTENCE.replace(" ", "   "), tmp_path)
    assert moved["line"] > 3 and moved["clearance_sha256"] == first


def test_a_reworded_sentence_is_refused_again(tmp_path):
    _record(tmp_path, _refusal(SENTENCE, tmp_path)["clearance_sha256"], BUILD_GATE.id)
    reworded = SENTENCE.replace("confirm with the PM", "ask the PM to confirm")
    assert _kinds(reworded, tmp_path) == ["k_decision_rewrite"]


def test_a_clearance_for_one_ruling_does_not_clear_another(tmp_path):
    _record(tmp_path, _refusal(SENTENCE, tmp_path)["clearance_sha256"], "2026-12-01-other-ruling")
    assert _kinds(SENTENCE, tmp_path) == ["k_decision_rewrite"]


def test_a_verdict_that_does_not_clear_writes_no_clearance(tmp_path):
    ref = _record(tmp_path, _refusal(SENTENCE, tmp_path)["clearance_sha256"], BUILD_GATE.id, does_not_rewrite=False)
    assert "clears:" not in (tmp_path / ref).read_text(encoding="utf-8")
    assert _kinds(SENTENCE, tmp_path) == ["k_decision_rewrite"]


def test_a_pm_turn_cleared_kind_is_not_cleared_by_a_text_hash(tmp_path):
    text = "lesson_id: 2026-12-01-no-such-lesson\n"
    out = detect(text, [BUILD_GATE], tmp_path, path=PLAN)
    assert out["citation_defects"][0]["kind"] == "missing_lesson"
    assert "clearance_sha256" not in out["citation_defects"][0]


def test_the_clearance_memo_is_written_by_the_producer_with_frontmatter(tmp_path):
    sha = "a" * 64
    ref = _record(tmp_path, sha, BUILD_GATE.id)
    text = (tmp_path / ref).read_text(encoding="utf-8")
    assert text.startswith("---\nclears: ") and sha in text and "# APM ruling" in text


@pytest.mark.parametrize("clears", [
    "nope", [{"text_sha256": "abc", "ruling": "r"}], [{"text_sha256": "a" * 64, "ruling": " "}], [{"text_sha256": "a" * 64}],
])
def test_submit_refuses_malformed_clears(clears):
    with pytest.raises(CallerFacingValidationError):
        apm_consult._clears({"clears": clears})


def test_submit_accepts_well_formed_clears():
    good = [{"text_sha256": "a" * 64, "ruling": "r1"}]
    assert apm_consult._clears({"clears": good}) == good and apm_consult._clears({}) == []
