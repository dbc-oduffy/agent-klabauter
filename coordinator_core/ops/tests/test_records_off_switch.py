"""`.coordinator-local/records-off.json` keeps every automatic clean-up route out of a repo."""

from __future__ import annotations

import os
import time

import pytest

from coordinator_core.distill import warp_consumed
from coordinator_core.ops import repo_scratch_sweep, state_run_prune
from coordinator_core.ops.fleet import prune_emitted, scratch_hygiene
from coordinator_core.ops.records_off_switch import prune_held


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".coordinator-local").mkdir(parents=True)
    old = root / "scratch" / "old.txt"
    old.parent.mkdir()
    old.write_text("x", encoding="utf-8")
    stamp = time.time() - 60 * 86400
    os.utime(old, (stamp, stamp))
    return root


def _hold(repo):
    (repo / ".coordinator-local" / "records-off.json").write_text("not json", encoding="utf-8")


def test_presence_alone_holds(repo):
    assert not prune_held(repo)
    _hold(repo)
    assert prune_held(repo)


def test_a_directory_in_its_place_holds(repo):
    (repo / ".coordinator-local" / "records-off.json").mkdir()
    assert prune_held(repo)


def test_scratch_sweep_stops_only_with_the_marker(repo):
    _hold(repo)
    assert repo_scratch_sweep.sweep_repo_scratch(repo)["deleted"] == 0
    assert (repo / "scratch" / "old.txt").exists()
    (repo / ".coordinator-local" / "records-off.json").unlink()
    assert repo_scratch_sweep.sweep_repo_scratch(repo)["deleted"] == 1


def _never(*_args, **_kwargs):
    raise AssertionError("a held repo was read")


def test_the_other_routes_never_look_into_a_held_repo(repo, monkeypatch):
    _hold(repo)
    monkeypatch.setattr(scratch_hygiene, "ordered_candidate_scan", _never)
    monkeypatch.setattr(prune_emitted, "_scan_state", _never)
    monkeypatch.setattr(prune_emitted, "_plan_members", _never)
    monkeypatch.setattr(warp_consumed, "distill_read_runs", _never)
    out = scratch_hygiene.run_hygiene({"repo_root": str(repo), "cadence": "workday_complete", "apply": True})
    assert (out["exit_code"], out["held"]) == (0, "records-off")
    assert prune_emitted.prune_emitted_output(repo, repo / ".git", dry_run=False)["pruned"] == []
    assert state_run_prune.prune(repo) == {"files": 0, "runs": 0}
