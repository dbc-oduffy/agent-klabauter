"""A free-text no-slices halt refires at the review phase and reuses execute, for both recorded incidents."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.ops.dispatch_emit import phase_ledger as pl
from coordinator_core.win_portability import no_console_creationflags

FIXTURES = (
    Path(__file__).resolve().parents[2] / "review_mint" / "tests" / "fixtures" / "review_prep_incidents"
)
INCIDENTS = ("run_3624d3", "run_68f93d")
CALL = 'Workflow({script: "x"})'


def _halted(name: str) -> str:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["halted"]


def _env(halted: str) -> dict:
    return hr.refire_next_action(call=CALL, run_id="r1", sizing="s", halted=halted, host="none")


def test_halt_phase_literal_pinned() -> None:
    assert pl.REVIEW_NO_SLICES_HALT == "review_no_slices"
    assert pl.HALT_PHASE["review_no_slices"] == "review"
    assert hr.NO_SLICES_HALT_PREFIX == pl.NO_SLICES_HALT_PREFIX == "review prep returned no slices"


def test_halt_kind_of_maps_prefix_only() -> None:
    assert pl.halt_kind_of("review prep returned no slices (x)") == "review_no_slices"
    assert pl.halt_kind_of("review_blocked") == "review_blocked"
    assert pl.halt_kind_of("a review prep returned no slices") == "a review prep returned no slices"
    assert pl.halt_kind_of(None) is None


@pytest.mark.parametrize("name", INCIDENTS)
def test_incident_refire_resumes_at_review(name: str) -> None:
    halted = _halted(name)
    assert halted.startswith(pl.NO_SLICES_HALT_PREFIX)
    env = _env(halted)
    assert env["resume"]["phase"] == "review"
    assert env["resume"]["halted"] == halted
    assert env["applied"][0].endswith(" at phase review")
    assert "as a full pass" not in env["applied"][0]
    assert hr.is_refire_next_action(env)


@pytest.mark.parametrize("name", INCIDENTS)
def test_incident_halt_reuses_execute(name: str) -> None:
    halted = _halted(name)
    out = pl.invalidated(halted)
    assert out == {"review", "test", "criterion", "commit"}
    assert "execute" not in out
    assert pl.past_plan_gate(halted)
    phases = pl.resume_phases({"execute": {"ok": 1}}, halted)
    assert phases["reuse"] == ["execute"]


def test_unmapped_text_still_full_pass() -> None:
    assert pl.invalidated("some other free text halt") == frozenset(pl.PHASES)
    assert "phase" not in _env("some other free text halt")["resume"]


def test_test_leg_refused_halt_stays_unmapped() -> None:
    assert "test_leg_refused" not in pl.HALT_PHASE


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.parametrize("name", INCIDENTS)
def test_js_twin_carries_review_phase(tmp_path: Path, name: str) -> None:
    js = hr.refire_next_action_js("'CALL'", "'why'", "_halted.halted", "'d'")
    script = (
        "let _runId='r', _sizingRel='s';\nlet _halted;\n"
        + js
        + f"\n_halted={{halted:{json.dumps(_halted(name))}}}; _refireNextAction();"
        "console.log(JSON.stringify(_halted.next_action));"
    )
    f = tmp_path / "t.js"
    f.write_text(script, encoding="utf-8")
    out = subprocess.run(
        ["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout
    action = json.loads(out)
    assert action["resume"]["phase"] == "review"
    assert action["resume"]["halted"] == _halted(name)
    assert action["applied"][0].endswith(" at phase review")
