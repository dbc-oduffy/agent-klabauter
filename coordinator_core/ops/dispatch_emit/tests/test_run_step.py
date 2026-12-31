"""The step mapping, and the dispatch stamp that records each step on the run-stage record."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ledger_recovery, run_step
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RUN_PHASES,
    RUN_STAGE_FILE,
    stamp_agent_dispatch_at,
    write_run_stage_at,
)
from coordinator_core.ops.dispatch_emit.commit_stage_halt import COMMIT_STAGE_LABELS
from coordinator_core.ops.dispatch_emit.run_step import phase_for_op, phase_for_step
from coordinator_core.ops.dispatch_emit.work_label import WORK_LABEL_PREFIX

OLD = "2020-01-01T00:00:00Z"
TAIL = ("testing", "verifying", "committing")


@pytest.mark.parametrize(
    "label,step",
    [
        (ask_compose.VERIFY_TESTS_LABEL, "testing"),
        (ask_compose._VERIFY_SIDECAR_READ_LABEL, "testing"),
        ("verify:wave-2", "testing"),
        ("test:terminal", "testing"),
        ("test:terminal-falsifier", "testing"),
        ("verify", "verifying"),
        (ask_compose.VERIFY_ACCEPTANCE_LABEL, "verifying"),
        (ask_compose.OVERLAY_VERIFY_LABEL, "verifying"),
        (ledger_recovery.LEDGER_REVERIFY_LABEL, "verifying"),
        (ledger_recovery.REMNANT_REVERIFY_LABEL, "verifying"),
        (ledger_recovery.REMNANT_REJUDGE_LABEL, "verifying"),
        *[(name, "committing") for name in sorted(COMMIT_STAGE_LABELS)],
        ("commit:wave-1", "committing"),
        (WORK_LABEL_PREFIX + "C1", "executing"),
        (WORK_LABEL_PREFIX + "review-row", "executing"),
        ("plan-review", "review"),
        ("plan", "plan-author"),
        ("plan-revise", "plan-author"),
        ("plan-patch", "plan-author"),
        ("plan-prep-repair", "plan-author"),
        ("size", ""),
    ],
)
def test_a_label_names_its_step(label: str, step: str) -> None:
    assert phase_for_step(None, label) == step


@pytest.mark.parametrize(
    "title,label,step",
    [
        ("Execute", None, "executing"),
        ("Review", None, "review"),
        ("Verify", None, "verifying"),
        ("VERIFY", "other", "verifying"),
        ("Commit", "other", "committing"),
        ("Verify", ask_compose.VERIFY_TESTS_LABEL, "testing"),
        ("plan", None, ""),
        (None, None, ""),
    ],
)
def test_the_label_decides_before_the_title(title, label, step: str) -> None:
    assert phase_for_step(title, label) == step


def test_a_host_op_names_its_step() -> None:
    assert phase_for_op("verify.host_test_leg") == "testing"
    assert phase_for_op("verify.host_overlay") == "verifying"
    for op in ("dispatch.host_land_run", "dispatch.land_run", "dispatch.terminal_commit"):
        assert phase_for_op(op) == "committing"
    assert phase_for_op("dispatch.ask_stage") == ""
    assert phase_for_op(None) == ""


def test_every_mapped_step_is_a_run_phase() -> None:
    assert set(TAIL) | {"executing", "plan-author", "review"} == set(RUN_PHASES)
    assert set(run_step._TITLE_STEPS.values()) | set(run_step._OP_STEPS.values()) <= set(RUN_PHASES)


def _seed(d: Path, stage: str, **extra) -> None:
    (d / RUN_STAGE_FILE).write_text(
        json.dumps({"stage": stage, "last_activity_at": OLD, "session_id": "s", **extra}), encoding="utf-8"
    )


def _read(d: Path) -> dict:
    return json.loads((d / RUN_STAGE_FILE).read_text(encoding="utf-8"))


def test_a_staged_run_records_each_tail_step_with_a_fresh_stamp(tmp_path: Path) -> None:
    _seed(tmp_path, "staged")
    floor = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for step in TAIL:
        _seed(tmp_path, "staged", phase=_read(tmp_path).get("phase", "executing"))
        assert stamp_agent_dispatch_at(tmp_path, step) is True
        data = _read(tmp_path)
        assert data["phase"] == step and data["stage"] == "staged"
        assert data["last_activity_at"] >= floor


@pytest.mark.parametrize("step", ("executing", *TAIL))
def test_a_minted_run_takes_a_heartbeat_but_no_execution_step(tmp_path: Path, step: str) -> None:
    _seed(tmp_path, "minted")
    assert stamp_agent_dispatch_at(tmp_path, step) is True
    data = _read(tmp_path)
    assert "phase" not in data and data["last_activity_at"] > OLD


def test_a_minted_run_still_takes_its_planning_steps(tmp_path: Path) -> None:
    _seed(tmp_path, "minted")
    assert stamp_agent_dispatch_at(tmp_path, "plan-author") is True
    assert _read(tmp_path)["phase"] == "plan-author"


@pytest.mark.parametrize("stage", ["halted", "landed"])
def test_a_terminal_run_takes_no_step(tmp_path: Path, stage: str) -> None:
    _seed(tmp_path, stage)
    before = (tmp_path / RUN_STAGE_FILE).read_bytes()
    for step in TAIL:
        assert stamp_agent_dispatch_at(tmp_path, step) is False
    assert (tmp_path / RUN_STAGE_FILE).read_bytes() == before


@pytest.mark.parametrize("stage", ["minted", "staged"])
@pytest.mark.parametrize("step", TAIL)
def test_a_resume_drops_the_halted_attempts_tail_step(tmp_path: Path, stage: str, step: str) -> None:
    _seed(tmp_path, "halted", phase=step)
    write_run_stage_at(tmp_path, stage)
    assert _read(tmp_path)["phase"] == "executing"


def test_a_resume_keeps_a_planning_step_and_a_restage_keeps_a_tail_step(tmp_path: Path) -> None:
    _seed(tmp_path, "halted", phase="review")
    write_run_stage_at(tmp_path, "minted")
    assert _read(tmp_path)["phase"] == "review"
    _seed(tmp_path, "staged", phase="verifying")
    write_run_stage_at(tmp_path, "staged")
    assert _read(tmp_path)["phase"] == "verifying"
