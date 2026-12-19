"""A halt carrying `refire_futile` finalises to a revise exit, never the refire that reproduces it."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.ops.dispatch_emit.xs_verify_verdict import NO_TARGET_WHY
from coordinator_core.win_portability import no_console_creationflags

_REFIRE_CALL = "Workflow({ script: 'engine-ask s.yaml' })"

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.skipif(shutil.which("node") is None, reason="node absent")]


def _finalise(halted: dict) -> dict:
    js = hr.refire_next_action_js(json.dumps(_REFIRE_CALL), "_halted.next_action", "_halted.halted", "'why'")
    script = (
        "let _runId='r1', _sizingRel='s.yaml';\n"
        f"let _halted={json.dumps(halted)};\n" + js + "\n_refireNextAction();"
        "\nconst a=JSON.stringify(_halted.next_action); _refireNextAction();"
        "\nconsole.log(JSON.stringify([_halted.next_action, JSON.stringify(_halted.next_action)===a]));"
    )
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout
    action, idempotent = json.loads(out.splitlines()[-1])
    assert idempotent
    return action


def test_futile_ledger_check_halt_names_a_revise_exit() -> None:
    action = _finalise({"halted": "ledger-check", "next_action": "Ledger rows R1 block", hr.REFIRE_FUTILE_KEY: NO_TARGET_WHY})
    assert hr.is_exit_next_action(action) and action["route"] == hr.ROUTE_REVISE
    assert action["call"] != _REFIRE_CALL and "workflow.revise" not in action["call"]
    assert "test_targets" in action["call"] and "s.yaml" in action["call"]
    assert "test_targets" in action["reason"] and "workflow.revise" not in action["reason"]
    assert action["reason"].count(NO_TARGET_WHY) == 1


def test_ledger_check_halt_without_the_marker_still_names_the_refire() -> None:
    action = _finalise({"halted": "ledger-check", "next_action": "Ledger rows R1 block"})
    assert hr.is_refire_next_action(action) and action["call"] == _REFIRE_CALL
