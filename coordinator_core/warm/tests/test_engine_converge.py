"""Background engine convergence: a clean behind clone is fast-forwarded and its
stamp changes; a dirty clone is refused with the reason recorded; scheduling
returns without running git."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest

from coordinator_core.warm import engine_converge, push_cadence
from coordinator_core.testing import git_setup

_REPO_LIB = Path(__file__).resolve().parents[3] / "coordinator" / "lib"


@pytest.fixture(autouse=True)
def _no_real_install_refresh(monkeypatch):
    from coordinator_core.warm import engine_roll

    monkeypatch.setattr(engine_roll, "refresh_installs", lambda clone: {"stubbed": True})


@pytest.fixture(autouse=True)
def _hold_path(monkeypatch, tmp_path):
    from coordinator_core.warm import engine_roll

    path = tmp_path / "hold-home" / "engine-roll-hold.json"
    monkeypatch.setattr(engine_roll, "hold_path", lambda: path)
    return path


@pytest.mark.parametrize("handover_held", [False, True])
def test_a_set_roll_hold_stops_fast_forward_and_roll(tmp_path, _hold_path, monkeypatch, handover_held):
    from coordinator_core.warm import engine_roll

    _hold_path.parent.mkdir(parents=True)
    _hold_path.write_text('{"reason": "Held-9"}', encoding="utf-8")
    if handover_held:
        monkeypatch.setattr(engine_roll, "live_fire_pids", lambda: [])
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)

    def _forbidden(*a, **k):
        raise AssertionError("a held box must neither fast-forward nor roll")

    payload = engine_converge.run_convergence_pass(
        clone=clone, fast_forward=_forbidden, start_roll=_forbidden, record_to=tmp_path / "rec.json"
    )
    assert payload["outcome"] == "roll_held"
    assert "Held-9" in payload["reason"]
    assert "roll_started" not in payload


def test_a_convergence_pass_signals_no_process(tmp_path, monkeypatch):
    from coordinator_core.warm import pair_stop

    def _forbidden(*a, **k):
        raise AssertionError("convergence must not stop or reap any process")

    for name in ("stop_warm_pair", "reap_pairs_outside", "_terminate_pid", "_terminate_with_reason"):
        monkeypatch.setattr(pair_stop, name, _forbidden)
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)

    class _Result:
        ok = True
        fast_forwarded = True

    payload = engine_converge.run_convergence_pass(
        clone=clone, fast_forward=lambda c: _Result(), record_to=tmp_path / "rec.json"
    )
    assert payload["outcome"] == "fast_forwarded"


def test_a_self_advanced_clone_refreshes_installs_once(tmp_path):
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    seen = []

    class _Ff:
        ok = True
        fast_forwarded = True

    payload = engine_converge.run_convergence_pass(
        clone=clone, fast_forward=lambda c: _Ff(), record_to=tmp_path / "r.json",
        refresh=lambda c: seen.append(c) or {"launcher": "rebuilt"},
    )
    assert seen == [clone] and payload["installs"] == {"launcher": "rebuilt"}


def test_a_level_clone_and_a_raising_refresh_are_safe(tmp_path):
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)

    class _Level:
        ok = True
        fast_forwarded = False

    class _Ff(_Level):
        fast_forwarded = True

    def _boom(c):
        raise RuntimeError("x")

    level = engine_converge.run_convergence_pass(
        clone=clone, fast_forward=lambda c: _Level(), record_to=tmp_path / "r.json",
        refresh=lambda c: pytest.fail("level must not refresh"),
    )
    assert "installs" not in level
    boom = engine_converge.run_convergence_pass(
        clone=clone, fast_forward=lambda c: _Ff(), record_to=tmp_path / "r.json", refresh=_boom,
    )
    assert boom["outcome"] == "fast_forwarded" and "RuntimeError" in boom["installs"]["error"]


def test_non_git_clone_is_recorded_not_raised(tmp_path):
    payload = engine_converge.run_convergence_pass(
        clone=tmp_path / "nogit", fast_forward=lambda c: pytest.fail("no git"),
        record_to=tmp_path / "r.json",
    )
    assert payload["outcome"] == "not_a_git_clone"


def test_default_clone_resolves_through_skew(monkeypatch, tmp_path):
    from coordinator_core.warm import skew

    monkeypatch.setattr(skew, "_default_engine_clone", lambda: tmp_path / "resolved")
    payload = engine_converge.run_convergence_pass(record_to=tmp_path / "r.json")
    assert payload["clone"] == str(tmp_path / "resolved")


@pytest.fixture(autouse=True)
def _reset():
    engine_converge.reset_converge_for_test()
    push_cadence.reset_cadence_for_test()
    yield
    engine_converge.reset_converge_for_test()


def test_scheduling_returns_without_running_the_pass():
    gate = threading.Event()
    ran = threading.Event()

    def blocked_pass():
        ran.set()
        gate.wait(5)

    started: list = []
    try:
        ok = engine_converge.schedule_convergence(
            pass_fn=blocked_pass, start=lambda t: (started.append(t), t.start())
        )
        assert ok is True
        assert ran.wait(2)  # the pass is running on its own thread...
        # ...and a second schedule neither blocks on it nor starts another.
        assert engine_converge.schedule_convergence(pass_fn=blocked_pass) is False
    finally:
        gate.set()
        started[0].join(2)


def test_schedule_is_interval_gated_and_first_call_is_due():
    clock = [0.0]
    calls: list = []

    def run_inline(t):
        t.start()
        t.join(2)

    kwargs = dict(clock=lambda: clock[0], interval_secs=600.0, pass_fn=lambda: calls.append(1), start=run_inline)
    assert engine_converge.schedule_convergence(**kwargs) is True
    clock[0] = 599.0
    assert engine_converge.schedule_convergence(**kwargs) is False
    clock[0] = 601.0
    assert engine_converge.schedule_convergence(**kwargs) is True
    assert len(calls) == 2


def test_default_schedule_is_inert_under_pytest():
    assert engine_converge.schedule_convergence() is False


def test_idle_tick_schedules_convergence(monkeypatch):
    seen: list = []
    monkeypatch.setattr(engine_converge, "schedule_convergence", lambda: seen.append(1) or True)
    push_cadence.on_idle_tick(served_repos=lambda: [], sweep_fn=lambda *a, **k: None)
    assert seen == [1]


def test_idle_tick_survives_a_scheduler_failure(monkeypatch):
    def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(engine_converge, "schedule_convergence", boom)
    assert push_cadence.on_idle_tick(served_repos=lambda: [], sweep_fn=lambda *a, **k: None) is False


def test_a_pinned_back_source_head_does_not_block_the_fast_forward(tmp_path):
    import shutil
    import subprocess

    from coordinator_core.warm import engine_converge

    def git(cwd, *args):
        git_setup.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    upstream, clone = tmp_path / "upstream", tmp_path / "clone"
    core = upstream / "coordinator_core"
    core.mkdir(parents=True)
    git(upstream, "init", "-q", "-b", "main")
    git(upstream, "config", "user.email", "t@t")
    git(upstream, "config", "user.name", "t")
    for name in ("_engine_stamp", "_engine_source_head", "_engine_published_at"):
        (core / name).write_text("sha:old\n")
    git(upstream, "add", "-A")
    git(upstream, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(upstream), str(clone))
    shutil.copytree(Path(engine_converge.__file__).resolve().parents[2] / "coordinator" / "lib" / "percolate",
                    clone / "coordinator" / "lib" / "percolate")
    (clone / ".git" / "info" / "exclude").write_text("coordinator/\n")
    for name in ("_engine_stamp", "_engine_source_head", "_engine_published_at"):
        (core / name).write_text("sha:new\n")
    git(upstream, "commit", "-qam", "two")
    (clone / "coordinator_core" / "_engine_source_head").write_text("sha:older-pinned-back\n")
    (clone / "coordinator_core" / "_engine_published_at").write_text("then\n")

    result = engine_converge._default_fast_forward(clone)

    assert result.ok and result.fast_forwarded, result
    assert (clone / "coordinator_core" / "_engine_source_head").read_text() == "sha:new\n"
