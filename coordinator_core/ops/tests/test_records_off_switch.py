"""`records-off.json` and a running pause each keep every automatic clean-up route out of a repo."""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from coordinator_core import sidecar_reap
from coordinator_core.distill import warp_consumed
from coordinator_core.ops import prune_claude_temp, repo_byproduct_prune, repo_scratch_sweep, state_run_prune
from coordinator_core.ops.fleet import prune_emitted, scratch_hygiene
from coordinator_core.ops.records_off_switch import hold_reason, prune_held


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


def _pause(repo, until: float):
    stamp = repo / ".coordinator-local" / "scratch-hygiene-trigger.stamp"
    stamp.write_text("", encoding="utf-8")
    os.utime(stamp, (until, until))


def _release(repo):
    for name in ("records-off.json", "scratch-hygiene-trigger.stamp"):
        (repo / ".coordinator-local" / name).unlink(missing_ok=True)


@pytest.fixture(params=["records-off", "paused"])
def held(request, repo):
    if request.param == "paused":
        _pause(repo, time.time() + 7 * 86400)
    else:
        _hold(repo)
    return request.param


def test_a_pause_ends_by_itself_and_an_ordinary_stamp_is_none(repo):
    _pause(repo, time.time() + 3600)
    assert hold_reason(repo) == "paused"
    for age in (0, 3600):
        _pause(repo, time.time() - age)
        assert not prune_held(repo)


def test_presence_alone_holds(repo):
    assert not prune_held(repo)
    _hold(repo)
    assert prune_held(repo)


def test_a_directory_in_its_place_holds(repo):
    (repo / ".coordinator-local" / "records-off.json").mkdir()
    assert prune_held(repo)


def test_scratch_sweep_stops_only_while_held(repo, held):
    assert repo_scratch_sweep.sweep_repo_scratch(repo)["deleted"] == 0
    assert (repo / "scratch" / "old.txt").exists()
    for marker in (repo / ".coordinator-local").iterdir():
        marker.unlink()
    assert repo_scratch_sweep.sweep_repo_scratch(repo)["deleted"] == 1


def _never(*_args, **_kwargs):
    raise AssertionError("a held repo was read")


def test_the_other_routes_never_look_into_a_held_repo(repo, held, monkeypatch):
    monkeypatch.setattr(scratch_hygiene, "ordered_candidate_scan", _never)
    monkeypatch.setattr(prune_emitted, "_scan_state", _never)
    monkeypatch.setattr(prune_emitted, "_plan_members", _never)
    monkeypatch.setattr(warp_consumed, "distill_read_runs", _never)
    out = scratch_hygiene.run_hygiene({"repo_root": str(repo), "cadence": "workday_complete", "apply": True})
    assert (out["exit_code"], out["held"]) == (0, held)
    assert prune_emitted.prune_emitted_output(repo, repo / ".git", dry_run=False)["pruned"] == []
    assert state_run_prune.prune(repo) == {"files": 0, "runs": 0}


def test_a_session_start_launches_no_prune_in_a_held_repo(repo, held, monkeypatch):
    assert not repo_byproduct_prune.spawn_if_due(str(repo), spawn=_never)
    monkeypatch.setattr(repo_byproduct_prune, "_deps", _never)
    for force in (False, True):
        assert repo_byproduct_prune.run_prune(repo, force=force) == {"ran": False, "held": True}


def test_a_session_start_launches_the_prune_when_nothing_holds(repo):
    assert repo_byproduct_prune.spawn_if_due(str(repo), spawn=lambda *_a: True)


def test_the_temp_prune_keeps_a_held_repos_spaces_and_is_not_due_for_them(repo, tmp_path, held):
    outside = tmp_path / "outside"
    for root in (outside, repo / "scratch"):
        (root / "unit").mkdir(parents=True)
        os.utime(root / "unit", (1, 1))
    (repo / ".git").mkdir()
    (repo / ".git" / "index").write_bytes(b"DIRC" + (2).to_bytes(4, "big") + bytes(4))
    roots = [(outside, 1, 7), (repo / "scratch", 1, 7)]
    prune_claude_temp.prune(roots=roots, repo_root=str(repo))
    assert not (outside / "unit").exists()
    assert (repo / "scratch" / "unit").exists() and (repo / "scratch" / "old.txt").exists()
    assert not prune_claude_temp.roots_due(roots, repo_root=str(repo))
    _release(repo)
    assert prune_claude_temp.roots_due(roots, repo_root=str(repo))
    prune_claude_temp.prune(roots=roots, repo_root=str(repo))
    assert not (repo / "scratch" / "unit").exists()


def test_the_timed_sidecar_reap_waits_for_the_hold_to_end(repo, held):
    side = repo / ".coordinator-local" / "subagent-share" / "dead-sid" / "review.md"
    side.parent.mkdir(parents=True)
    side.write_text("---\nstatus: complete\n---\n", encoding="utf-8")
    os.utime(side, (1e9, 1e9))
    assert sidecar_reap.reap_untracked_if_due(str(repo), lambda sid, cwd=None: False) == 0
    assert side.exists() and sidecar_reap.reap_is_due(str(repo))
    _release(repo)
    assert sidecar_reap.reap_untracked_if_due(str(repo), lambda sid, cwd=None: False) == 1


def test_the_session_reap_at_session_start_waits_for_the_hold_to_end(repo, held, monkeypatch):
    from coordinator_core.git import git_dir
    from coordinator_core.hooks import sweep_boot
    from coordinator_core.ops.session import reap

    ran: list = []

    async def handler(params, repo_root=None):
        ran.append(repo_root)

    monkeypatch.delenv(sweep_boot._SESSION_REAP_OFF, raising=False)
    monkeypatch.setattr(sweep_boot, "_quiet_window_holds_reap", lambda: False)
    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: root)
    monkeypatch.setattr(reap, "_handler", handler)
    asyncio.run(sweep_boot._reap_sessions(str(repo), "startup"))
    assert ran == []
    _release(repo)
    asyncio.run(sweep_boot._reap_sessions(str(repo), "startup"))
    assert ran == [str(repo)]
