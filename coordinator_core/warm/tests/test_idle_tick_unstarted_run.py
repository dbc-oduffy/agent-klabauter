"""In a repo no request reaches, the idle tick has a run that was made and never started noticed and started, once."""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core._settings_home import settings_home
from coordinator_core.ask_spool import drain, notice
from coordinator_core.ask_spool.record import MINTED_SUFFIX, entry_path as record_entry
from coordinator_core.ask_spool.tests.test_minted_never_launched import GEM, OWNER, _ask
from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit import auto_resume_gate, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at
from coordinator_core.warm import idle_watch, recovery_roots, server


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "quiet"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset({path}))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": GEM, "live": True})
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    idle_watch.GATE.reset_for_test()
    return path


@pytest.fixture
def clock() -> Clock:
    clock = Clock()
    clock.now = time.time()
    return clock


@pytest.fixture
def drained(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: calls.append(root))
    return calls


def _made(repo: Path, clock: Clock, age: float, **kw) -> str:
    run_id = _ask(repo, **kw)
    _aged(repo, run_id, clock.now - age)
    return run_id


def _aged(repo: Path, run_id: str, at: float) -> None:
    os.utime(repo / RECORD_DIR_ROOT / run_id, (at, at))
    os.utime(repo / RECORD_DIR_ROOT, (at, at))


def _told(repo: Path, session: str) -> list:
    path = Path(notice.notice_path(str(repo), session))
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_the_owner_is_told_and_the_run_started_once_with_no_request(repo, clock, monkeypatch):
    run_id = _made(repo, clock, 1000)
    fired: list = []

    def fire(root, name, **_kw):
        fired.append(name)
        return {"fire_id": "fire-1", "state": "running"}

    monkeypatch.setattr(drain, "_default_fire", fire)
    trigger = server._DrainTrigger(clock)
    for _ in range(3):
        trigger.pending_tick([repo])
        clock.now += 4000
    assert fired == [run_id]
    for session in (OWNER, GEM):
        assert [(n["run_id"], n["action"]) for n in _told(repo, session)] == [(run_id, "refired")]


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("why", ["held-json", "before-switch-on"])
def test_the_real_drain_leaves_a_held_or_older_run_alone(repo, clock, monkeypatch, why):
    run_id = _made(repo, clock, 1000)
    if why == "held-json":
        hold = {"holder_session": OWNER, "pm_turn_ref": "turn-1", "release_condition": "made up", "held_at": "2026-12-25T00:00:00Z"}
        (repo / RECORD_DIR_ROOT / run_id / "held.json").write_text(json.dumps(hold), encoding="utf-8")
    else:
        path = settings_home().joinpath(*auto_resume_gate.SINCE_PARTS)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"since": datetime.fromtimestamp(clock.now + 60, timezone.utc).isoformat()}), encoding="utf-8")
        assert auto_resume_gate.barred(repo, run_id) == auto_resume_gate.OLD_CAUSE
    _aged(repo, run_id, clock.now - 1000)
    fired, ended = [], []
    monkeypatch.setattr(drain, "_default_fire", lambda _root, name, **_kw: fired.append(name))
    real = server._run_ask_spool_drain
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: (real(root), ended.append(root)))
    trigger = server._DrainTrigger(clock)
    for _ in range(3):
        trigger.pending_tick([repo])
        clock.now += 4000
    assert ended and fired == [] and _told(repo, OWNER) == [] and _told(repo, GEM) == []


def test_the_drain_waits_for_the_bound_and_then_starts_without_a_file_changing(repo, clock, drained):
    _made(repo, clock, 600)
    trigger = server._DrainTrigger(clock)
    assert trigger.pending_tick([repo]) is False
    clock.now += drain.NEVER_LAUNCHED_SECONDS - 600 + 1
    assert trigger.pending_tick([repo]) is True
    clock.now += 20
    assert trigger.pending_tick([repo]) is False
    assert drained == [repo]


def test_a_second_run_coming_due_drains_again_though_the_spool_did_not_change(repo, clock, drained):
    _made(repo, clock, 1000)
    trigger = server._DrainTrigger(clock)
    trigger.pending_tick([repo])
    _made(repo, clock, 880, n=2)
    clock.now += 30
    assert trigger.pending_tick([repo]) is True
    assert len(drained) == 2


def test_a_run_the_drain_left_alone_is_asked_again_once_an_hour(repo, clock, drained):
    _made(repo, clock, 1000)
    trigger = server._DrainTrigger(clock)
    for _ in range(180):
        trigger.pending_tick([repo])
        clock.now += 60
    assert len(drained) == 3


@pytest.mark.parametrize("state", ["started", "fired", "stage-only", "landed", "too-old"])
def test_a_run_that_needs_no_start_begins_no_drain(repo, clock, drained, state):
    run_id = _made(repo, clock, 1000)
    record = repo / RECORD_DIR_ROOT / run_id
    if state == "started":
        write_run_stage_at(record, "staged")
    if state == "fired":
        (record / drain._NEVER_LAUNCHED_FILE).write_text(json.dumps({"fired": "fire-1"}), encoding="utf-8")
    if state == "stage-only":
        path = repo / RUN_DIR_ROOT / run_id / drain._SUBMISSION
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"stage_only": True}), encoding="utf-8")
    if state == "landed":
        (record / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    age = drain.MINTED_SWEEP_LOOKBACK_SECONDS + 60 if state == "too-old" else 1000
    _aged(repo, run_id, clock.now - age)
    assert server._DrainTrigger(clock).pending_tick([repo]) is False
    assert drained == []


def test_a_held_repo_is_left_alone(repo, clock, drained):
    _made(repo, clock, 1000)
    hold = repo / ".coordinator-local" / "automatic-recovery.hold"
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.write_text("", encoding="utf-8")
    assert server._DrainTrigger(clock).pending_tick([repo]) is False
    assert drained == []


def test_an_unchanged_repo_is_not_listed_again_and_nothing_is_spawned(repo, clock, drained, monkeypatch):
    _made(repo, clock, 100)
    trigger = server._DrainTrigger(clock)
    trigger.pending_tick([repo])

    def forbidden(*_a, **_k):
        raise AssertionError("read or spawned again")

    monkeypatch.setattr(drain, "_dir_listing", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    clock.now += 60
    assert trigger.pending_tick([repo]) is False


def _resume(repo: Path, clock: Clock, **submission) -> str:
    """A run as the engine mints it to resume another: a live token, and pinned files in its run folder from the start."""
    run_id = _made(repo, clock, 1000)
    script = f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs"
    run_token.mint(repo, run_id, script)
    folder = repo / RUN_DIR_ROOT / run_id
    (folder / "run-base").mkdir(parents=True)
    record = {"session_id": OWNER, "script_path": script, "tool_use_id": json.dumps([str(repo), "ask-old"]), **submission}
    (folder / drain._SUBMISSION).write_text(json.dumps(record), encoding="utf-8")
    token = run_token._record_path(repo, run_id)
    aged = {**json.loads(token.read_text(encoding="utf-8")), "minted_at": clock.now - 1000}
    token.write_text(json.dumps(aged), encoding="utf-8")
    os.utime(token, (clock.now - 1000, clock.now - 1000))
    _aged(repo, run_id, clock.now - 1000)
    return run_id


def test_a_resume_with_pinned_files_in_its_folder_is_started(repo, clock, monkeypatch):
    run_id = _resume(repo, clock)
    fired: list = []
    monkeypatch.setattr(drain, "_default_fire", lambda _root, name, **_kw: fired.append(name) or {"fire_id": "f", "state": "running"})
    server._DrainTrigger(clock).pending_tick([repo])
    assert fired == [run_id]


def test_a_folder_a_submitted_call_filled_is_no_unstarted_run(repo, clock, drained):
    _resume(repo, clock, tool_use_id="toolu_1")
    assert server._DrainTrigger(clock).pending_tick([repo]) is False
    assert drained == []


def test_a_start_the_gate_turned_down_is_not_made_by_the_tick(repo, clock, drained):
    _resume(repo, clock, spool_id="spool1")
    path = Path(record_entry(str(repo), "spool1", MINTED_SUFFIX))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"spool_id": "spool1", "recovery_retired": "recovery_witness_void"}) + "\n{}", encoding="utf-8")
    assert server._DrainTrigger(clock).pending_tick([repo]) is False
    assert drained == []
