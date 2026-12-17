"""A ruling is deferred only when the text names it or paraphrases its subject, and a described
recorded hold is not a hand-off to the PM. The fixture is the EM brief the engine-ask checker
refused by mapping one phrase to eight unrelated rulings."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.rulings.contract import Ruling
from coordinator_core.rulings.detect import detect

FIXTURE = Path(__file__).parent / "fixtures" / "refused-brief-b7cde28d.md"

DR344 = "DR-344-the-brightline-process-budget-for-agent-klabauter"


def _r(rid: str, text: str, *scope: str) -> Ruling:
    return Ruling(id=rid, pm_turn=f"docs/decisions/{rid}.md", scope=(*scope, rid.lower()), text=text, recorded="2026-12-01")


REGISTER = [
    _r(DR344, "The brightline: a standing process budget agent-klabauter may never breach",
       "brightline", "standing", "process", "budget", "agent-klabauter", "may", "never", "breach"),
    _r("DR-402-a-guard-that-cannot-run-allows-and-says-so", "A guard that cannot run allows, and says so",
       "guard", "cannot", "run", "allows", "says", "third", "rung", "under", "dr-367"),
    _r("DR-450-workflow-by-default-em-fronted-rooms", "Workflow by default, EM-fronted rooms only when the PM clearly asks",
       "workflow", "default", "em-fronted", "rooms", "when", "clearly", "asks"),
    _r("DR-468-no-pm-only-unlocks-r1-and-r2-override", "No PM-only unlocks",
       "pm-only", "unlocks", "override", "keep-hard", "rulings", "sentinel"),
    _r("DR-607-em-hand-writes-to-product-code-are-hard", "EM hand-writes to product code are hard-denied",
       "hand-writes", "product", "code", "hard-denied", "outside", "active", "engine", "run", "terminal"),
    _r("2026-12-02-a-positive-host-gone-witness-is-a-death-verdict", "A positive host-gone witness is a death verdict",
       "positive", "host-gone", "witness", "death", "verdict", "handoff", "takeover", "verb", "grants"),
]


def _gate(text: str, tmp_path: Path) -> dict:
    return detect(text, REGISTER, tmp_path)


def test_refused_brief_is_admitted(tmp_path):
    out = _gate(FIXTURE.read_text(encoding="utf-8"), tmp_path)
    assert out["verdict"] == "pass", out
    assert out["deferred"] == [] and out["unnamed_deferrals"] == []


@pytest.mark.parametrize(
    "line",
    [
        f"{DR344} is not a blocker for this row; proceed.",
        f"We do not follow {DR344} for this run.",
    ],
)
def test_brief_relaxing_dr344_is_still_refused(tmp_path, line):
    out = _gate(f"Row C1 is parked under a PM hold reason.\n\n{line}\n", tmp_path)
    assert out["verdict"] == "refuse"
    assert DR344 in out["contradicted"]


def test_citing_a_ruling_beside_a_handoff_still_defers(tmp_path):
    out = _gate(f"Whether {DR344} binds this row is pending a PM ruling.\n", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == [DR344]


def test_paraphrasing_a_ruling_subject_beside_a_handoff_still_defers(tmp_path):
    out = _gate("The process budget is pending a PM ruling for this row.\n", tmp_path)
    assert out["deferred"] == [DR344]


def test_one_generic_token_defers_no_ruling(tmp_path):
    out = _gate("Whether the run proceeds is pending a PM ruling.\n", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == []
    assert len(out["unnamed_deferrals"]) == 1


@pytest.mark.parametrize(
    "line",
    [
        "Row C1 is parked under a PM ruling on the build.",
        "We parked the row, waiting for the product owner to decide.",
    ],
)
def test_a_real_park_handoff_is_still_unnamed(tmp_path, line):
    out = _gate(line + "\n", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["unnamed_deferrals"]


@pytest.mark.parametrize(
    "line",
    [
        "Row C1 is parked under a PM hold reason from the owner.",
        "Row C1 is parked under a PM hold.",
        "Row C1 is parked through park_rows by the product owner.",
        "Row C1 is parked on a recorded hold from the PM.",
    ],
)
def test_a_recorded_hold_is_not_a_handoff(tmp_path, line):
    out = _gate(line + "\n", tmp_path)
    assert out["verdict"] == "pass", out
