"""A run whose legs left artifacts is not judged never-fired while its owner session is alive."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import (
    ask_contract, blocker_check, co_tenant_owner, own_edit_journal, run_token, run_write_prints, stage_wait,
)

HOLDER = "warp-b-20261222T162222-ee61a2"
WAITER = "warp-a-20261222T163609-67271c"
ARTIFACTS = (own_edit_journal.JOURNAL_FILE, run_write_prints.PRINTS_FILE, run_write_prints.AGENT_RUNS_FILE)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: False)
    blocker_check._VERDICTS.clear()
    return root


def _holder(root: Path, artifact: str | None) -> None:
    run_token.mint(root, HOLDER, "scratch/warp/b.mjs", marker=True, session_id="s-owner", sizing_rel="state/sizings/b.yaml")
    path = run_token._record_path(root, HOLDER)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - 21 * 60
    path.write_text(json.dumps(record), encoding="utf-8")
    ask_contract.write_run_stage(root, HOLDER, "staged")
    stage_path = ask_contract.record_dir(root, HOLDER) / "run-stage.json"
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    stage["last_activity_at"] = (datetime.now(timezone.utc) - timedelta(seconds=609)).isoformat()
    stage_path.write_text(json.dumps(stage), encoding="utf-8")
    if artifact:
        target = ask_contract.record_dir(root, HOLDER) / artifact
        target.write_text("{}\n", encoding="utf-8")
        old = time.time() - co_tenant_owner._HEARTBEAT_WINDOW_S - 60
        os.utime(target, (old, old))


def _verdict(root: Path) -> blocker_check.Verdict:
    return blocker_check.evaluate(root, {"kind": "run_end", "ref": HOLDER})


@pytest.mark.parametrize("artifact", ARTIFACTS)
def test_a_worked_run_with_a_live_owner_stays_live_and_wakes_no_waiter(repo, artifact) -> None:
    _holder(repo, artifact)
    run_token.mint(repo, WAITER, "scratch/warp/a.mjs", marker=True, session_id="s-w", sizing_rel="state/sizings/a.yaml")
    stage_wait.park(repo, WAITER, [HOLDER], ["a.py"], resume_action="notify")

    assert _verdict(repo).state == blocker_check.LIVE
    assert run_token.sweep_terminal_waiters(repo) == []
    assert stage_wait.read(repo, WAITER)["blockers"] == [HOLDER]


def test_the_same_shape_without_leg_artifacts_is_cleared(repo) -> None:
    _holder(repo, None)
    assert _verdict(repo).state == blocker_check.CLEARED


def test_a_worked_run_whose_owner_exited_is_released(repo, monkeypatch) -> None:
    _holder(repo, run_write_prints.AGENT_RUNS_FILE)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: True)
    assert _verdict(repo).state == blocker_check.CLEARED


def test_an_unreadable_artifact_reads_as_present(repo, monkeypatch) -> None:
    _holder(repo, None)
    real = Path.stat

    def stat(self, *args, **kwargs):
        if self.name in ARTIFACTS:
            raise PermissionError(self.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    assert blocker_check._leg_artifacts(repo, HOLDER) is True
