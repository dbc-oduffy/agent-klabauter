"""An unstarted mint reserves no files against another run's stage; a park names the overlapping paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, co_tenant_owner, halted_run, live_run_index, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_stage

pytestmark = pytest.mark.complete

BLOCKER = "ask-20261216T140000-c176e4"
WAITER = "ask-20261216T153300-f3e1de"
PATHS = [f"src/f{n}.py" for n in range(6)]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    record_dir(root, BLOCKER).mkdir(parents=True)
    record_dir(root, WAITER).mkdir(parents=True)
    run_token.mint(root, BLOCKER, "ask.mjs", session_id=None)
    run_token.mint(root, WAITER, "ask.mjs", session_id=None)
    monkeypatch.setattr(live_run_index, "claim", lambda r, rid, writes: {BLOCKER: list(PATHS)})
    monkeypatch.setattr(co_tenant_owner, "producers_dead", lambda r, rid: False)
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, rid: False)
    monkeypatch.setattr(halted_run, "fire_live", lambda r, rid, since=None: False)
    return root


def _age(monkeypatch: pytest.MonkeyPatch, minted_ago: float) -> None:
    import time

    monkeypatch.setattr(run_token, "minted_at", lambda r, rid: time.time() - minted_ago)


def test_a_mint_nobody_started_does_not_park_a_stage(repo, monkeypatch) -> None:
    _age(monkeypatch, 3600)
    stamp_run_stage(repo, BLOCKER, "minted")
    assert ask_stage._refuse_live_write_overlap(repo, WAITER, PATHS) is None
    assert stage_wait.read(repo, WAITER) is None


@pytest.mark.parametrize("held", ["young", "staged", "fired", "executing"])
def test_a_run_that_started_or_may_be_mid_stage_still_holds(repo, monkeypatch, held) -> None:
    _age(monkeypatch, 30 if held == "young" else 3600)
    stamp_run_stage(repo, BLOCKER, "staged" if held == "staged" else "minted")
    if held == "fired":
        import json

        stage_file = record_dir(repo, BLOCKER) / "run-stage.json"
        stage_file.write_text(json.dumps({**json.loads(stage_file.read_text()), "fire_id": "f1"}))
    if held == "executing":
        monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, rid: True)
    assert ask_stage._refuse_live_write_overlap(repo, WAITER, PATHS) is not None


def test_the_park_names_the_overlapping_paths_capped_with_the_rest_counted(repo) -> None:
    parked = ask_stage._refuse_live_write_overlap(repo, WAITER, PATHS)
    assert parked["overlap"][BLOCKER] == {"paths": PATHS[:3], "more": 3}
    assert PATHS[0] in parked["overlap_note"] and "and 3 more" in parked["overlap_note"] and PATHS[5] not in parked["overlap_note"]
    assert stage_wait.read(repo, WAITER)["overlap"] == parked["overlap"]
