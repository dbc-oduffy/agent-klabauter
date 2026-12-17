"""The running engine is moved by a roll: hold, drain, fast-forward, swap; a refusal moves nothing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinator_core.warm import breadcrumb, engine_converge, engine_roll, handover, live_runs, pair_stop


def _result(**kw):
    base = dict(ok=False, reason="", behind=1, ahead=0, dirty=False, fast_forwarded=False, deferred_to_roll=False)
    return SimpleNamespace(**{**base, **kw})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    monkeypatch.delenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, raising=False)
    clone = tmp_path / "clone"
    (clone / "coordinator_core").mkdir(parents=True)
    (clone / "coordinator_core" / "_engine_source_head").write_text("sha:old\n")
    state = SimpleNamespace(clone=clone, calls=[], swaps=[], waiting=[], answered=True)

    def held():
        return breadcrumb.publish_marker_held(breadcrumb.svc_dir(clone)), breadcrumb.handover_pending_held(clone)

    def ff(root, *, own_hold=False):
        state.calls.append((own_hold, held()))
        if not own_hold:
            return _result(deferred_to_roll=True, reason="deferred to roll")
        (clone / "coordinator_core" / "_engine_source_head").write_text("sha:new\n")
        return _result(ok=True, behind=0, fast_forwarded=True)

    def swap(root, **kw):
        state.swaps.append((held(), kw))
        return state.answered

    state.ff, state.held = ff, held
    monkeypatch.setattr(live_runs, "drain_for_handover", lambda root, **k: (state.waiting, k["bound_s"]))
    monkeypatch.setattr(pair_stop, "probe_pair_terminable", lambda root, **k: [])
    monkeypatch.setattr(handover, "start_successor_pair_in_hold", swap)
    state.fires = []
    monkeypatch.setattr(engine_roll, "live_fire_pids", lambda: list(state.fires))
    monkeypatch.setattr(engine_roll, "hold_path", lambda: tmp_path / "hold.json")
    return state


def test_a_behind_running_engine_is_moved_and_swapped_under_both_holds(env):
    out = engine_roll.roll(env.clone, fast_forward=env.ff)
    assert out["outcome"] == "rolled" and out["ok"] is True, out
    assert env.calls == [(False, (False, False)), (True, (True, True))]
    (holds, kw), = env.swaps
    assert holds == (True, True)
    assert kw["old_source_head"].strip() == b"sha:old"
    assert env.held() == (False, False)


def test_a_leg_still_in_flight_moves_nothing_and_releases_the_hold(env):
    env.waiting = [live_runs.LiveRun("repo", "run-x", "staged", "t")]
    out = engine_roll.roll(env.clone, fast_forward=env.ff)
    assert out["outcome"] == "roll_waiting" and "run-x" in out["reason"]
    assert env.calls == [(False, (False, False))] and env.swaps == []
    assert env.held() == (False, False)


def test_a_dirty_clone_is_reported_without_a_hold(env):
    out = engine_roll.roll(env.clone, fast_forward=lambda root, **k: _result(dirty=True, reason="dirty"))
    assert out["outcome"] == "refused_dirty" and env.swaps == []


def test_a_clone_moved_by_someone_else_inside_the_hold_starts_no_successor(env):
    def ff(root, *, own_hold=False):
        return _result(ok=True, behind=0) if own_hold else _result(deferred_to_roll=True)

    out = engine_roll.roll(env.clone, fast_forward=ff)
    assert out["outcome"] == "level" and env.swaps == [] and env.held() == (False, False)


def test_a_second_roll_stands_down_for_a_live_hold(env):
    with breadcrumb.hold_handover_pending(env.clone):
        out = engine_roll.roll(env.clone, fast_forward=env.ff)
    assert out["outcome"] == "roll_busy" and env.swaps == []


def test_an_unanswered_successor_is_reported_and_then_retried_on_a_level_clone(env, monkeypatch):
    env.answered = False
    assert engine_roll.roll(env.clone, fast_forward=env.ff)["outcome"] == "successor_unanswered"
    env.answered = True
    monkeypatch.setattr(engine_roll, "pinned_back", lambda clone: b"sha:new\n")
    out = engine_roll.roll(env.clone, fast_forward=lambda root, **k: _result(ok=True, behind=0))
    assert out["outcome"] == "rolled"
    assert env.swaps[-1][1]["new_source_head"] == b"sha:new\n"


def test_the_updater_starts_a_roll_when_the_running_engine_is_behind(tmp_path):
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    started: list = []
    out = engine_converge.run_convergence_pass(
        clone=clone,
        fast_forward=lambda c: _result(deferred_to_roll=True, reason="deferred to roll"),
        record_to=tmp_path / "r.json",
        start_roll=lambda c: started.append(c) or True,
    )
    assert started == [clone] and out["outcome"] == "roll_due" and out["roll_started"] is True


def test_a_level_clone_gets_heads_stamp_back(env):
    import subprocess

    def git(*a):
        subprocess.run(["git", "-C", str(env.clone), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)

    stamp = env.clone / "coordinator_core" / "_engine_stamp"
    stamp.write_bytes(b"sha:new\n")
    git("init", "-q")
    git("add", "coordinator_core/_engine_stamp", "coordinator_core/_engine_source_head")
    git("commit", "-qm", "x")
    stamp.write_bytes(b"sha:old\n")
    out = engine_roll.roll(env.clone, fast_forward=lambda root, **k: _result(ok=True, behind=0))
    assert out["outcome"] == "level" and env.swaps == []
    assert stamp.read_bytes().strip() == b"sha:new"


def test_a_live_fire_keeps_the_checkout_still_until_it_ends(env):
    env.fires = [4242]
    out = engine_roll.roll(env.clone, fast_forward=env.ff)
    assert out["outcome"] == "roll_waiting_fires" and "4242" in out["reason"] and out["ok"] is False
    assert env.calls == [] and env.swaps == []
    env.fires = []
    assert engine_roll.roll(env.clone, fast_forward=env.ff)["outcome"] == "rolled"


def test_a_fire_started_after_the_first_check_still_stops_the_move(env):
    def ff(root, *, own_hold=False):
        env.fires = [77]
        return env.ff(root, own_hold=own_hold)

    out = engine_roll.roll(env.clone, fast_forward=ff)
    assert out["outcome"] == "roll_waiting_fires"
    assert [own for own, _ in env.calls] == [False] and env.swaps == [] and env.held() == (False, False)


def test_a_set_hold_stops_a_roll_even_with_now_until_released(env):
    assert engine_roll.main(["--hold", "Gipsy busy"]) == 0
    out = engine_roll.roll(env.clone, fast_forward=env.ff, now=True)
    assert out["outcome"] == "roll_held" and "Gipsy busy" in out["reason"] and env.calls == []
    assert engine_roll.main(["--release-hold"]) == 0
    assert engine_roll.roll(env.clone, fast_forward=env.ff)["outcome"] == "rolled"


def test_now_moves_past_a_live_fire(env):
    env.fires = [4242]
    assert engine_roll.roll(env.clone, fast_forward=env.ff, now=True)["outcome"] == "rolled"


def test_the_scan_finds_a_real_headless_driver_process():
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)", "-m", engine_roll._FIRE_MODULE],
        stdout=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        proc.stdout.readline()
        assert proc.pid in engine_roll.live_fire_pids()
    finally:
        proc.kill()
        proc.wait()


def test_a_session_macos_will_not_start_the_server_from_moves_nothing(env, monkeypatch):
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "desktop_session_refused", lambda: True)
    out = engine_roll.roll(env.clone, fast_forward=env.ff)
    assert out["outcome"] == "roll_needs_desktop_session" and out["ok"] is False
    assert env.calls == [] and env.swaps == []


@pytest.mark.parametrize("code, refused", [(1, True), (0, False)])
def test_the_session_probe_reads_what_launchctl_answers(monkeypatch, code, refused):
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: True)
    monkeypatch.setattr(detached_spawn, "_darwin_launchctl_exe", lambda: "launchctl")
    monkeypatch.setattr(detached_spawn.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(detached_spawn.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=code))
    assert detached_spawn.desktop_session_refused() is refused
