"""The headless land reaches the wrapper's one accepted op with an admitted run token, or a staged_only fire stops at staged."""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks.drain_fire_land_replay import RUN_ID, TRACKER, _World
from coordinator_core.ops.workflow_fire import headless


@pytest.fixture(autouse=True)
def _settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _action(op="dispatch.terminal_commit", **params):
    return {"next_action": {"op": op, "params": {"run_id": RUN_ID, **params}}}


def test_a_private_engine_fire_sends_land_run_with_the_escrowed_token(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, live=True)
    world.fire()
    assert world.land() is None
    operation, params = world.invoked[0]
    assert operation == "dispatch.land_run" and params["run_token"] == world.token


def test_a_token_the_run_does_not_admit_is_refused_naming_the_run_and_nothing_is_sent(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, live=True)
    world.fire()
    with pytest.raises(headless.LandRefused, match=RUN_ID):
        headless._land(_action(run_token="0" * 32), str(world.script), world.root, artifacts=world.art, record=world.record())
    assert world.invoked == []


def test_a_fire_with_no_private_engine_relays_the_action_verbatim(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, live=True)
    world.fire()
    record = {k: v for k, v in world.record().items() if k != "private_engine"}
    headless._land(_action(), str(world.script), world.root, artifacts=world.art, record=record)
    operation, params = world.invoked[0]
    assert operation == "dispatch.terminal_commit" and "run_token" not in params


def test_a_staged_only_fire_lands_nothing_and_names_each_write_against_the_baseline(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, live=False)
    world.fire()
    with pytest.raises(headless.StagedStop) as stop:
        headless._land(_action(), str(world.script), world.root, artifacts=world.art, record=world.record())
    text = str(stop.value)
    assert world.invoked == []
    assert TRACKER in text and "baseline" in text and "staged" in text


def test_the_staged_report_reads_the_baseline_with_one_git_call(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, live=False)
    calls = []
    from coordinator_core.git import run as git_run

    real = git_run.run_git
    monkeypatch.setattr(git_run, "run_git", lambda args, **kw: calls.append(list(args)) or real(args, **kw))
    report = headless._staged_report(world.root, RUN_ID)
    assert len(calls) == 1 and calls[0][0] == "ls-tree" and TRACKER in report


def test_a_staged_only_fire_never_prepares_a_private_commit(tmp_path):
    from coordinator_core.ops.workflow_fire import finalizer

    event = {"options": {"phase": "commit", "label": "commit", "agentType": "coordinator:git-commit-agent"}, "prompt": "", "id": "1"}
    with pytest.raises(finalizer.FinalizerRefused, match="staged"):
        headless._prepare_private_commit(None, event, "s", {"land_mode": "staged_only"})


def test_the_staged_report_chunks_a_large_write_set_across_git_calls(tmp_path, monkeypatch):
    from coordinator_core.git import run as git_run
    from coordinator_core.ops.dispatch_emit import run_write_prints

    paths = [f"pkg/f{i}.py" for i in range(450)]
    monkeypatch.setattr(run_write_prints, "read", lambda repo, run_id: {p: "a" * 40 for p in paths})
    calls = []

    class _Out:
        ok, stdout = True, ""

    monkeypatch.setattr(git_run, "run_git", lambda args, **kw: calls.append(list(args)) or _Out())
    report = headless._staged_report(tmp_path, RUN_ID)
    assert len(calls) == 3 and all(len(c) - 4 <= 200 for c in calls)
    assert all(p in report for p in paths)
