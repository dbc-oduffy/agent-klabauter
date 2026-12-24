"""A halted run refired from its sizing runs its resume script with a token `land_run_halt.land` admits
for that script's own path, on the stored-script branch and on the launcher branch."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.testing import git_setup
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import (
    HALTED_ID, PLAN_REL, SIZING_REL, _payload, seams,  # noqa: F401 (seams is a fixture)
)
from coordinator_core.ops.dispatch_emit import halt_resume_build, land_run_halt, run_token
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RESUME_REL = f"{RECORD_DIR_ROOT}/{HALTED_ID}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"
SCRATCH_REL = f"{RUN_DIR_ROOT}/{HALTED_ID}.workflow.mjs"
LEDGER = {"halted": "ledger-check", "reason": "row R1 open"}


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=str(root), check=True, capture_output=True, **no_console_creationflags())


def _stage(root: Path, *, stored: bool) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t.example")
    _git(root, "config", "user.name", "t")
    for rel, text in ((SIZING_REL, "schema: sizing-object\n"), (PLAN_REL, "# plan\n"), (RESUME_REL, "// stored\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    rd = root / RECORD_DIR_ROOT / HALTED_ID
    write_halt_marker(rd, halted="ledger-check", sizing_rel=SIZING_REL, plan_rel=PLAN_REL, run_base_sha="a" * 40)
    if stored:
        fp = hrr.fingerprint_for_run(root, rd, SIZING_REL, PLAN_REL)
        hrr.write(
            rd,
            hrr.build_record(
                composed_script_rel=RESUME_REL, hoisted_fragments=[], gate_verdict=None,
                landed_state_sha=None, fingerprint=fp, resume_plan_rel=PLAN_REL,
            ),
        )
    return root


def _land(root: Path, token: str, script_path: str) -> dict:
    params = {"script_path": script_path, "run_id": HALTED_ID, HALTED_RECORD_PARAM: LEDGER, "run_token": token}
    return land_run_halt.land(root, root, params)


def test_stored_script_refire_token_lands_for_the_resume_script_it_launches(tmp_path: Path, seams) -> None:
    root = _stage(tmp_path, stored=True)
    env, result = mod._resume_route(root, SIZING_REL, _payload(root), {}, "s1", None)
    assert env is None and result["path"] == str(root / RESUME_REL)
    token = result["fire_args"]["runToken"]

    out = _land(root, token, RESUME_REL)

    assert out.get("refused") != "run-token", out
    assert _land(root, "0" * 32, RESUME_REL).get("refused") == "run-token"
    assert _land(root, token, "scratch/warp/other.workflow.mjs").get("refused") == "run-token"


def test_launcher_refire_token_lands_for_the_resume_script_its_child_runs(tmp_path: Path, seams) -> None:
    root = _stage(tmp_path, stored=False)

    def launch(r, parent_id, children, session_id):
        token = run_token.mint(r, HALTED_ID, SCRATCH_REL, carry_prior=True)
        run_token.escrow(r, HALTED_ID, token)
        return r / "scratch" / "launcher.workflow.mjs"

    env, result = mod._resume_route(root, SIZING_REL, _payload(root), {}, "s1", launch)
    assert result is None and env is not None
    token = run_token.escrowed(root, HALTED_ID)
    assert token is not None

    out = _land(root, token, RESUME_REL)

    assert out.get("refused") != "run-token", out
    assert _land(root, "0" * 32, RESUME_REL).get("refused") == "run-token"
