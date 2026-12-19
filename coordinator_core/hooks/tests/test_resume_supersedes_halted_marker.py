"""A resume that relaunches a halted run leaves halted.json `resumed` and run-stage.json stamped with the resume."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_refire_resume_script_token_lands_e2e import HALTED_ID, RESUME_REL, _stage
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import (  # noqa: F401 (seams is a fixture)
    SIZING_REL, _payload, seams,
)
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RESUMED_AT_FIELD, stamp_run_stage_at

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _rd(root: Path) -> Path:
    return root / RECORD_DIR_ROOT / HALTED_ID


def _halt_stage(rd: Path) -> None:
    stamp_run_stage_at(rd, "staged")
    stamp_run_stage_at(rd, "halted")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_stored_script_resume_supersedes_halted_marker_and_stamps_run_stage(tmp_path: Path, seams) -> None:
    root = _stage(tmp_path, stored=True)
    rd = _rd(root)
    _halt_stage(rd)
    assert _read(rd / "halted.json")["status"] == "halted" and _read(rd / "run-stage.json")["stage"] == "halted"

    env, result = mod._resume_route(root, SIZING_REL, _payload(root), {}, "s1", None)

    assert env is None and result["path"] == str(root / RESUME_REL)
    assert _read(rd / "halted.json")["status"] == "resumed"
    stage = _read(rd / "run-stage.json")
    assert stage["stage"] == "staged" and stage["phase"] == "executing" and stage[RESUMED_AT_FIELD]
    assert stage["last_activity_at"] == stage[RESUMED_AT_FIELD]


def test_a_recompose_launcher_resume_leaves_the_halt_until_its_fire_is_live(tmp_path: Path, seams) -> None:
    root = _stage(tmp_path, stored=False)
    rd = _rd(root)
    _halt_stage(rd)

    def launch(r, parent_id, children, session_id):
        script = r / "scratch" / "warp" / f"{parent_id}.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("// launcher\n", encoding="utf-8")
        return script

    env, result = mod._resume_route(root, SIZING_REL, _payload(root), {}, "s1", launch)

    assert result is None and env is not None
    assert _read(rd / "halted.json")["status"] == "halted"
    assert RESUMED_AT_FIELD not in _read(rd / "run-stage.json")


def test_a_denied_call_rolls_the_supersede_back(tmp_path: Path, seams) -> None:
    root = _stage(tmp_path, stored=True)
    rd = _rd(root)
    _halt_stage(rd)
    token = mod._CALL.set({"t0": time.monotonic()})
    try:
        mod._resume_route(root, SIZING_REL, _payload(root), {}, "s1", None)
        call = mod._CALL.get()
        mod._roll_back_denied_flips(call, _payload(root), mod._refuse("denied"))
    finally:
        mod._CALL.reset(token)

    assert _read(rd / "halted.json")["status"] == "halted"


def test_a_run_that_is_not_halted_is_not_stamped(tmp_path: Path) -> None:
    root = _stage(tmp_path, stored=False)
    rd = _rd(root)
    stamp_run_stage_at(rd, "staged")
    halted_run.mark_resumed(rd)
    before = _read(rd / "run-stage.json")

    assert halted_run.mark_resumed_executing(rd) is False
    assert _read(rd / "run-stage.json") == before
