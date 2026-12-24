"""Wave 3.2b: 401d6c workflow.revise deferred/emitted_root live-fire lookup and 69a656 em_only_act quoted-prose fix."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import (
    em_only_act,
    halted_run,
    requirements_ledger as rl,
    run_token,
    staged_stall,
)
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.session_hub_path import hub_for_common

RUN = "warp-2026-12-03-validate-held-out-stock-heads-401d6c-20261203T152445-d13cae"
REL = "state/sizings/2026-12-03-401d6c.yaml"
DEFER_SCRIPT = "scratch/warp/defer-20261203T152445-abc123.workflow.mjs"
RUN_SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
DEAD_PID = 2**22 + 54321


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object",
        "intent": "validate held out stock heads",
        "estimate": {"tshirt": "S", "provisional": True},
        "route": "plan",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "validate held out stock heads"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="validate held out stock heads")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    sessions = config / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{DEAD_PID}.json").write_text(json.dumps({"sessionId": "s1", "pid": DEAD_PID}), encoding="utf-8")
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1)
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: tmp_path / "managed")
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: tmp_path / "legacy" / name)
    run_token.mint(tmp_path, RUN, RUN_SCRIPT, session_id="s1", sizing_rel=REL)
    run_token.consume(tmp_path, RUN)
    return tmp_path


def _write_fire(root: Path, payload: dict) -> Path:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    path = registry / f"{payload['fire_id']}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_revise_and_staged_stall_match_emitted_root_on_deferred_fire(root: Path):
    _write_fire(
        root,
        {
            "fire_id": "3abd1802ce344d958d382d31fd01bf03",
            "state": "running",
            "pid": os.getpid(),
            "pid_birth": fire._pid_birth(os.getpid()),
            "script_path": DEFER_SCRIPT,
            "emitted_root": {"run_id": RUN, "script_path": RUN_SCRIPT},
        },
    )
    assert halted_run.fire_live(root, RUN) is True
    assert staged_stall.fire_in_flight(root, RUN, cutoff=10**18) is True
    assert len(staged_stall.fire_records_for_run(root, RUN)) == 1

    out = rl._handler({"run_id": RUN, "note": "R5 steer"}, repo_root=root)
    assert out["ok"] is True
    assert out["run_live"] is True


@pytest.mark.parametrize(
    "script_path",
    [
        f"/repo/scratch/warp/{RUN}.workflow.mjs",
        f"C:\\repo\\scratch\\warp\\{RUN}.workflow.mjs",
    ],
)
def test_fire_lookup_matches_script_path_basename_when_run_id_absent(root: Path, script_path: str):
    from coordinator_core.ops.workflow_fire.fire import _pid_birth

    _write_fire(
        root,
        {
            "fire_id": "f-basename",
            "state": "running",
            "pid": os.getpid(),
            "pid_birth": _pid_birth(os.getpid()),
            "script_path": script_path,
        },
    )
    assert halted_run.fire_live(root, RUN) is True
    assert len(staged_stall.fire_records_for_run(root, RUN)) == 1
    out = rl._handler({"run_id": RUN, "note": "R6 steer"}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is True


def test_emitted_root_dead_pid_or_exited_fire_is_not_live(root: Path):
    _write_fire(
        root,
        {
            "fire_id": "f-dead",
            "state": "running",
            "pid": DEAD_PID,
            "script_path": DEFER_SCRIPT,
            "emitted_root": {"run_id": RUN, "script_path": RUN_SCRIPT},
        },
    )
    assert halted_run.fire_live(root, RUN) is False
    out = rl._handler({"run_id": RUN, "note": "R7 steer"}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is False


def _code_row(acceptance: str) -> dict:
    return {
        "id": "C1",
        "writes": ["pkg/a.py"],
        "agent_type": "coordinator:executor",
        "acceptance": acceptance,
    }


@pytest.mark.parametrize(
    "acceptance",
    [
        'Fix parser so quoted doctrine prose "the EM runs pytest" does not owe a slot; `pytest tests/test_a.py` passes.',
        "Ensure single-quoted doctrine prose 'the EM performs the build' is ignored; `pytest tests/test_a.py` passes.",
        'Quote: "the EM runs x. the EM performs y." does not match; `pytest tests/test_a.py` passes.',
        "Reject 'EM slot run' inside prose quotes while preserving EM's contractions.",
    ],
)
def test_em_run_acceptance_half_ignores_quoted_doctrine_prose(acceptance: str):
    assert em_only_act.em_run_acceptance_half(_code_row(acceptance)) is None


def test_em_run_acceptance_half_keeps_unquoted_em_run_and_backticked_quotes():
    assert (
        em_only_act.em_run_acceptance_half(
            _code_row('EM slot run: `pwsh -Command "Write-Host ok"` passes.')
        )
        == 'pwsh -Command "Write-Host ok"'
    )
    assert (
        em_only_act.em_run_acceptance_half(
            _code_row("Ignore 'the EM runs' in prose; the EM runs `pwsh scripts/slot.ps1` after land.")
        )
        == "pwsh scripts/slot.ps1"
    )
