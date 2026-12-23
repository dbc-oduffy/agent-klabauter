"""warp_live: a live headless fire is a proven runner; the placeholder call's end never retires the token."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core import launch_records, warp_live
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.warm import owner_liveness

SIZING = "state/sizings/mine.yaml"
SCRIPT = "scratch/warp/x.mjs"
DEAD_PID = 2**22 + 12345


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    managed = tmp_path / "managed"
    legacy = tmp_path / "legacy"
    managed.mkdir()
    legacy.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: legacy / name)
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    directory = config / "sessions"
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def placeholder_run(repo, sessions):
    """A run whose submission names no call and no transcript, and whose owner session is gone."""
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    warp_live.record_submission(
        repo, "r1", session_id="s1", transcript_path=None, script_path=SCRIPT, sizing_rel=SIZING, tool_use_id=None
    )
    (sessions / f"{DEAD_PID}.json").write_text(json.dumps({"sessionId": "s1", "pid": DEAD_PID}), encoding="utf-8")
    return next(r for r in run_token.live_records(repo) if r["run_id"] == "r1")


def _fire(repo, *, state, pid, run_id="r1", birth_offset=0.0):
    """A fire record as a launch writes it: `pid_birth` names the driver; without it the pid proves nothing."""
    birth = fire._pid_birth(pid)
    registry = hub_for_common(repo / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "f1.json").write_text(
        json.dumps({"fire_id": "f1", "run_id": run_id, "state": state, "pid": pid,
                    "pid_birth": None if birth is None else birth + birth_offset}), encoding="utf-8"
    )


def _late(record):
    return record["minted_at"] + warp_live.MINTED_RUNNER_GRACE_SECONDS + 5


def test_a_live_fire_proves_the_runner(repo, placeholder_run):
    _fire(repo, state="running", pid=os.getpid())
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is False


def test_without_a_fire_the_runner_stays_unproven(repo, placeholder_run):
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is True


def test_a_fire_whose_driver_is_dead_proves_nothing(repo, placeholder_run):
    _fire(repo, state="running", pid=DEAD_PID)
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is True


def test_a_fire_whose_pid_now_names_another_process_proves_nothing(repo, placeholder_run, monkeypatch):
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)
    _fire(repo, state="running", pid=os.getpid(), birth_offset=-100.0)
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is True


def test_an_exited_fire_proves_nothing(repo, placeholder_run):
    _fire(repo, state="exited", pid=os.getpid())
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is True


def test_a_live_fire_for_another_run_proves_nothing(repo, placeholder_run):
    _fire(repo, state="running", pid=os.getpid(), run_id="other")
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is True


def test_a_terminal_placeholder_does_not_end_a_run_hosted_by_a_live_fire(repo, placeholder_run):
    _fire(repo, state="running", pid=os.getpid())
    ended = warp_live._run_ended(
        "s1", SCRIPT, None, float(placeholder_run["minted_at"]), warp_live._launch_dirs(None), None,
        None, "r1", repo,
    )
    assert ended is None


def test_the_liveness_sweep_keeps_the_token_while_the_fire_runs(repo, placeholder_run):
    _fire(repo, state="running", pid=os.getpid())
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id="s1") == "r1"
    assert run_token.is_live(repo, "r1")
    assert warp_live.run_ended_on_evidence(repo, placeholder_run) is False
    assert run_token.is_live(repo, "r1")


def test_the_sweep_spends_the_token_once_the_fire_is_gone(repo, placeholder_run):
    _fire(repo, state="exited", pid=DEAD_PID)
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id="s1") is None
    assert not run_token.is_live(repo, "r1")


def test_the_sweep_spends_the_token_when_the_fire_driver_died(repo, placeholder_run):
    _fire(repo, state="running", pid=DEAD_PID)
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id="s1") is None
    assert not run_token.is_live(repo, "r1")


def test_a_launch_record_keeps_proving_a_runner_without_a_fire(repo, placeholder_run, sessions):
    managed = warp_live.managed_tempdir()
    Path(launch_records.record_path(str(managed), "s1", "w1")).write_text(
        json.dumps({"scriptPath": SCRIPT, "fired_at": placeholder_run["minted_at"] + 1}), encoding="utf-8"
    )
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is False


def test_the_runner_check_reads_its_token_by_name_never_by_listing(repo, placeholder_run, monkeypatch):
    # invariant: a landing weighs every live sibling, so a token listing per run is quadratic (8.33s co_declared_peer_holds).
    def listed(root):
        raise AssertionError("runner_unproven listed the token dir")

    monkeypatch.setattr(run_token, "live_records", listed)
    assert warp_live.runner_unproven(repo, "r1", now=_late(placeholder_run)) is True
    assert warp_live.minted_only_stranded(repo, "r1", now=_late(placeholder_run)) is False
