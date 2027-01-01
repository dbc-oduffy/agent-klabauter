"""A rollback returns the checkout to an ancestor with the update hold set throughout; a refusal moves nothing."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.warm import engine_converge, engine_roll, live_runs, pair_stop
from coordinator_core.testing import git_setup
from coordinator_core.warm.tests.test_engine_roll import env  # noqa: F401

pytestmark = pytest.mark.spawns_process


def _git(clone, *a):
    done = git_setup.run(
        ["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


@pytest.fixture
def two(env, monkeypatch, tmp_path):
    """`env.clone` at `new`, whose parent `old` has another server file, lacks `added.py` and has `gone.py`."""
    core = env.clone / "coordinator_core"

    def build(name, *, server):
        (core / "_engine_stamp").write_text(f"sha:{name}\n")
        (core / "_engine_source_head").write_text(f"sha:{name}\n")
        (core / "server.py").write_text(server)
        _git(env.clone, "add", "-A")
        _git(env.clone, "commit", "-qm", name)
        return _git(env.clone, "rev-parse", "HEAD")

    _git(env.clone, "init", "-q")
    (core / "gone.py").write_text("old only\n")
    env.old = build("old", server="old\n")
    (core / "gone.py").unlink()
    (core / "added.py").write_text("new only\n")
    env.new = build("new", server="new\n")
    env.core = core
    env.hold = engine_roll.hold_path()
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "desktop_session_refused", lambda: False)
    monkeypatch.setattr(engine_converge, "record_path", lambda: tmp_path / "converge.json")
    return env


def _at(two, sha, server):
    assert _git(two.clone, "rev-parse", "HEAD") == sha
    assert (two.core / "server.py").read_text() == server


def test_a_rollback_restores_files_stamps_pair_and_installs_and_leaves_the_hold_set(two):
    out = engine_roll.roll_back(two.clone, two.old, reason="guard check failed")
    assert out["outcome"] == "rolled_back" and out["ok"] is True, out
    _at(two, two.old, "old\n")
    assert (two.core / "gone.py").exists() and not (two.core / "added.py").exists()
    assert (two.core / "_engine_stamp").read_text() == "sha:old\n"
    assert _git(two.clone, "status", "--porcelain") == ""
    (holds, kw), = two.swaps
    assert holds == (True, True) and kw["old_source_head"].strip() == b"sha:new"
    assert two.refreshed == [two.clone]
    assert "guard check failed" in json.loads(two.hold.read_text())["reason"]


def test_the_updater_and_a_plain_roll_stay_stopped_after_a_rollback(two):
    engine_roll.roll_back(two.clone, two.old)
    assert engine_roll.roll(two.clone, fast_forward=two.ff)["outcome"] == "roll_held"
    moved = []
    out = engine_converge.run_convergence_pass(clone=two.clone, fast_forward=lambda c, **k: moved.append(c))
    assert moved == [] and (out or {}).get("outcome", "roll_held") == "roll_held"
    _at(two, two.old, "old\n")


def test_a_hold_set_before_the_rollback_keeps_its_reason(two):
    two.hold.write_text(json.dumps({"reason": "set by the Group EM"}))
    assert engine_roll.roll_back(two.clone, two.old)["ok"] is True
    assert json.loads(two.hold.read_text())["reason"] == "set by the Group EM"


def test_a_pinned_stamp_record_does_not_stop_a_rollback(two):
    (two.core / "_engine_source_head").write_text("sha:pinned\n")
    assert engine_roll.roll_back(two.clone, two.old)["ok"] is True
    assert (two.core / "_engine_source_head").read_text() == "sha:old\n"


def test_a_changed_file_is_kept_and_named(two):
    (two.core / "server.py").write_text("someone's edit\n")
    out = engine_roll.roll_back(two.clone, two.old)
    assert out["outcome"] == "refused_dirty" and "coordinator_core/server.py" in out["reason"]
    _at(two, two.new, "someone's edit\n")
    assert two.swaps == [] and two.hold.exists()


@pytest.mark.parametrize("target", ["side", "0" * 40])
def test_a_commit_that_is_not_an_ancestor_moves_nothing(two, target):
    unrelated = target == "side"
    if unrelated:
        tree = _git(two.clone, "rev-parse", f"{two.old}^{{tree}}")
        target = _git(two.clone, "commit-tree", tree, "-m", "side")
    out = engine_roll.roll_back(two.clone, target)
    assert out["ok"] is False and two.swaps == [] and two.refreshed == []
    assert not unrelated or "is not an ancestor of HEAD" in out["reason"]
    _at(two, two.new, "new\n")


def test_a_live_fire_or_an_undrained_leg_moves_nothing(two):
    two.fires = [4242]
    assert engine_roll.roll_back(two.clone, two.old)["outcome"] == "roll_waiting_fires"
    two.fires = []
    two.waiting = [live_runs.LiveRun("repo", "run-x", "staged", "t")]
    assert engine_roll.roll_back(two.clone, two.old)["outcome"] == "roll_waiting"
    _at(two, two.new, "new\n")
    assert two.swaps == [] and two.refreshed == []


def test_an_unanswered_old_server_puts_the_checkout_back_and_replaces_the_stale_pair(two, monkeypatch):
    stopped = []
    monkeypatch.setattr(pair_stop, "stop_warm_pair", lambda root, **k: stopped.append((root, _git(root, "rev-parse", "HEAD"))))
    two.answered = False
    out = engine_roll.roll_back(two.clone, two.old)
    assert out["outcome"] == "successor_unanswered" and out["ok"] is False
    assert two.refreshed == [] and two.hold.exists()
    assert stopped == [(two.clone, two.new)]
    _at(two, two.new, "new\n")
    assert (two.core / "_engine_stamp").read_text() == "sha:new\n"
    assert _git(two.clone, "status", "--porcelain") == ""


def test_the_command_records_what_it_did(two, capsys):
    assert engine_roll.main(["--clone", str(two.clone), "--back-to", two.old, "--reason", "drill"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["from"], out["to"], out["source_head"]) == (two.new, two.old, "sha:old")
    assert json.loads(engine_converge.record_path().read_text())["outcome"] == "rolled_back"


def test_back_to_without_a_clone_is_refused(two):
    with pytest.raises(SystemExit):
        engine_roll.main(["--release-hold", "--back-to", two.old])
    assert two.swaps == []
