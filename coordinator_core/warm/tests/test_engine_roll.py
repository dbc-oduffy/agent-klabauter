"""The running engine is moved by a roll: hold, drain, fast-forward, swap; a refusal moves nothing."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import os
import shutil
from pathlib import Path

import pytest

from coordinator_core import content_root
from coordinator_core.testing import git_setup
from coordinator_core.warm import breadcrumb, engine_converge, engine_roll, handover, live_runs, pair_stop

NO_FLOOR = "engine floor not decided: no content root"


@pytest.fixture(autouse=True)
def _no_real_content_root(monkeypatch):
    monkeypatch.setattr(content_root, "read_content_root", lambda: "")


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
    monkeypatch.setattr(engine_roll, "server_alive", lambda root: True)
    state.refreshed = []
    monkeypatch.setattr(
        engine_roll, "refresh_installs", lambda root: state.refreshed.append(root) or {"unimatrix": "current"}
    )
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
        git_setup.run(["git", "-C", str(env.clone), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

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


def test_a_rolled_engine_has_its_installs_refreshed_after_the_swap(env):
    out = engine_roll.roll(env.clone, fast_forward=env.ff)
    assert out["outcome"] == "rolled" and out["installs"] == {"unimatrix": "current"}
    assert env.refreshed == [env.clone] and len(env.swaps) == 1


def test_a_level_engine_still_has_its_installs_refreshed(env):
    out = engine_roll.roll(env.clone, fast_forward=lambda root, **k: _result(ok=True, behind=0))
    assert out["outcome"] == "level" and env.refreshed == [env.clone]


@pytest.mark.parametrize("first", [_result(ok=False, dirty=True, reason="dirty"), _result(ok=False, reason="diverged")])
def test_a_refused_roll_refreshes_no_installs(env, first):
    out = engine_roll.roll(env.clone, fast_forward=lambda root, **k: first)
    assert out["ok"] is False and env.refreshed == [] and "installs" not in out


def test_refresh_installs_runs_the_unimatrix_refresh_and_rebuilds_a_drifted_launcher(tmp_path, monkeypatch):
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, klabauter_freshness_apply as kfa

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(kfa, "refresh_installer_copies", lambda co, home: [])
    seen = []
    monkeypatch.setattr(
        kfa, "refresh_unimatrix_if_stale", lambda co, home: seen.append(("unimatrix", co, home)) or {"copied": ["a"], "router": None}
    )
    drift = ["built for 000b3b0f"]
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: drift[0] if drift else None)
    monkeypatch.setattr(door_install, "install_door", lambda b, e, check_only: seen.append(("door", b, e)) or drift.clear())

    out = engine_roll.refresh_installs(tmp_path / "clone")

    assert seen == [("unimatrix", tmp_path / "clone", tmp_path / "home"), ("door", tmp_path / "home" / "bin", tmp_path / "clone")]
    assert out == {
        "unimatrix": "refreshed 1 file(s), router kept",
        "vibe": "current",
        "launcher": "rebuilt",
        "engine_floor": NO_FLOOR,
    }


@pytest.mark.parametrize("job, want", [("loaded", "loaded"), (None, None), (OSError("x"), "error: OSError: x")])
def test_refresh_installs_loads_the_link_job_and_reports_it(tmp_path, monkeypatch, job, want):
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, klabauter_freshness_apply as kfa

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(kfa, "refresh_installer_copies", lambda co, home: [])
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: None)

    def ensure(checkout, home):
        if isinstance(job, Exception):
            raise job
        return job

    monkeypatch.setattr(kfa, "refresh_unimatrix_if_stale", lambda co, home: None)
    monkeypatch.setattr(kfa, "ensure_link_job", ensure)
    out = engine_roll.refresh_installs(tmp_path / "clone")
    assert out.get("link_job") == want and out["unimatrix"] == "current"


def test_refresh_installs_leaves_a_current_launcher_alone_and_reports_a_failed_leg(tmp_path, monkeypatch):
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, klabauter_freshness_apply as kfa

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "home")

    def boom(co, home):
        raise OSError("disk")

    monkeypatch.setattr(kfa, "refresh_unimatrix_if_stale", boom)
    monkeypatch.setattr(kfa, "refresh_installer_copies", lambda co, home: [])
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: None)
    monkeypatch.setattr(door_install, "install_door", lambda *a, **k: pytest.fail("a current launcher is not rebuilt"))

    out = engine_roll.refresh_installs(tmp_path / "clone")

    assert out == {"unimatrix": "error: OSError: disk", "vibe": "current", "launcher": "current", "engine_floor": NO_FLOOR}


@pytest.mark.spawns_process
def test_refresh_installs_reports_the_deciders_line_and_a_failed_decider_leaves_the_other_legs(tmp_path, monkeypatch):
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, engine_floor_decide, klabauter_freshness_apply as kfa

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(kfa, "refresh_unimatrix_if_stale", lambda co, home: None)
    monkeypatch.setattr(kfa, "refresh_installer_copies", lambda co, home: [])
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: None)
    script = tmp_path / "plugin" / "bin" / engine_floor_decide.SCRIPT_NAME
    script.parent.mkdir(parents=True)
    script.write_text("print('clean: engine e stamp s floor f')\n", encoding="utf-8")
    monkeypatch.setattr(content_root, "read_content_root", lambda: str(tmp_path / "plugin"))
    others = {"unimatrix": "current", "vibe": "current", "launcher": "current"}

    out = engine_roll.refresh_installs(tmp_path / "clone")
    assert out == {**others, "engine_floor": "clean: engine e stamp s floor f"}

    def boom(*a, **k):
        raise RuntimeError("floor")

    monkeypatch.setattr(engine_floor_decide, "decide_engine_floor", boom)
    out = engine_roll.refresh_installs(tmp_path / "clone")
    assert out == {**others, "engine_floor": "error: RuntimeError: floor"}


def test_refresh_unimatrix_if_stale_runs_only_for_a_stale_copy_or_router(tmp_path, monkeypatch):
    from coordinator_core.install import klabauter_freshness_apply as kfa

    ran = []
    monkeypatch.setattr(kfa, "_run_unimatrix", lambda co, home, root: ran.append(co) or {"copied": [], "router": None})
    for stale, router, expect in [((), False, None), (("x",), False, {"copied": [], "router": None}), ((), True, {"copied": [], "router": None})]:
        monkeypatch.setattr(kfa, "unimatrix_stale", lambda co, home, s=stale: s)
        monkeypatch.setattr(kfa, "_router_stale", lambda co, home, r=router: r)
        assert kfa.refresh_unimatrix_if_stale(tmp_path, tmp_path) == expect
    assert len(ran) == 2


REAL_INSTALLER = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-install.py"
OLD_MARK = b"\n# shipped earlier\n"


def _installer_checkout(root):
    src = root / "coordinator" / "bin"
    src.mkdir(parents=True)
    shutil.copy(REAL_INSTALLER, src / "unimatrix-install.py")
    shutil.copytree(
        REAL_INSTALLER.parent / "_unimatrix", src / "_unimatrix",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return root


def _isolate_vibe_home(monkeypatch, kfa, home):
    module = kfa._load_unimatrix_installer
    monkeypatch.setattr(kfa, "_load_unimatrix_installer", lambda co: _patched(module(co), home))


def _patched(module, home):
    registry = SimpleNamespace(home=lambda spec: home, spec=lambda name: name)
    module._load_host_registry = lambda: registry
    module._engine_holds_blob = lambda src, data: data.endswith(OLD_MARK)
    return module


def test_refresh_installs_brings_a_stale_vibe_installer_copy_level_and_leaves_a_missing_one_alone(tmp_path, monkeypatch):
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, klabauter_freshness_apply as kfa

    clone = _installer_checkout(tmp_path / "clone")
    vibe = tmp_path / "vibe"
    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(kfa, "refresh_unimatrix_if_stale", lambda co, home: None)
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: None)
    _isolate_vibe_home(monkeypatch, kfa, vibe)

    monkeypatch.setattr(kfa, "ensure_link_job", lambda co, home: None)
    assert engine_roll.refresh_installs(clone)["vibe"] == "current"
    assert not vibe.exists()

    copy = vibe / "coordinator" / "unimatrix-install.py"
    copy.parent.mkdir(parents=True)
    shipped = (clone / "coordinator" / "bin" / "unimatrix-install.py").read_bytes()
    copy.write_bytes(shipped + OLD_MARK)
    assert engine_roll.refresh_installs(clone)["vibe"] == "refreshed 1 installer copy(ies)"
    assert copy.read_bytes() == shipped
    assert engine_roll.refresh_installs(clone)["vibe"] == "current"

    copy.write_bytes(shipped + b"\n# edited locally\n")
    assert engine_roll.refresh_installs(clone)["vibe"] == "current"
    assert copy.read_bytes().endswith(b"# edited locally\n")


@pytest.mark.parametrize("answers_after, ok", [(2, True), (None, False)])
def test_a_roll_is_ok_only_once_the_front_door_answers(tmp_path, monkeypatch, answers_after, ok) -> None:
    from coordinator_core.warm import engine_converge, front_door

    asked = []

    def door(_clone):
        asked.append(1)
        return "http://door" if answers_after and len(asked) >= answers_after else None

    monkeypatch.setattr(front_door, "ensure_front_door", door)
    monkeypatch.setattr(engine_roll, "roll", lambda clone, now=False: {"outcome": "rolled", "ok": True, "reason": ""})
    monkeypatch.setattr(engine_roll.wait_for_front_door, "__defaults__", (0.6,))
    monkeypatch.setattr(engine_converge, "record_path", lambda: tmp_path / "engine-converge.json")
    payload = engine_roll._run_roll(tmp_path, True)
    assert payload["ok"] is ok
    assert payload["outcome"] == ("rolled" if ok else "front_door_unanswered")


@pytest.mark.parametrize("router, ok", [
    ("pid 5, unimatrix-peer-router.py", True),
    (None, True),
    ("error: routed by pid 7, the native engine's server, not by unimatrix-peer-router.py", False),
])
def test_a_roll_is_ok_only_while_the_installed_router_routes(tmp_path, monkeypatch, router, ok) -> None:
    from coordinator_core.warm import engine_converge, front_door

    installs = {"unimatrix": "current"} if router is None else {"unimatrix": "current", "router": router}
    monkeypatch.setattr(front_door, "ensure_front_door", lambda _clone: "http://door")
    monkeypatch.setattr(
        engine_roll, "roll", lambda clone, now=False: {"outcome": "rolled", "ok": True, "reason": "", "installs": installs}
    )
    monkeypatch.setattr(engine_converge, "record_path", lambda: tmp_path / "engine-converge.json")
    payload = engine_roll._run_roll(tmp_path, True)
    assert payload["ok"] is ok and payload["outcome"] == ("rolled" if ok else "router_not_ours")
    assert ok or router in payload["reason"]


def test_refresh_installs_names_who_routes_and_reports_a_failure_to_ask(tmp_path, monkeypatch) -> None:
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, klabauter_freshness_apply as kfa

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(kfa, "refresh_installer_copies", lambda co, home: [])
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: None)
    monkeypatch.setattr(kfa, "refresh_unimatrix_if_stale", lambda co, home: None)
    monkeypatch.setattr(kfa, "ensure_link_job", lambda co, home: None)
    monkeypatch.setattr(kfa, "settle_router", lambda co, home: "pid 5, unimatrix-peer-router.py")
    assert engine_roll.refresh_installs(tmp_path / "clone")["router"] == "pid 5, unimatrix-peer-router.py"

    def boom(co, home):
        raise OSError("disk")

    monkeypatch.setattr(kfa, "settle_router", boom)
    assert engine_roll.refresh_installs(tmp_path / "clone")["router"] == "error: OSError: disk"


def test_refresh_installs_levels_stale_claude_author_copies_and_only_those(tmp_path, monkeypatch):
    """The copy in ~/.local/bin comes first on PATH: left stale, a release never reaches new sessions."""
    from coordinator_core import _settings_home
    from coordinator_core.install import door_install, klabauter_freshness_apply as kfa

    home = tmp_path / "u" / ".agent-coordinator-settings"
    monkeypatch.setattr(_settings_home, "settings_home", lambda: home)
    monkeypatch.setattr(kfa, "refresh_unimatrix_if_stale", lambda co, home: None)
    monkeypatch.setattr(kfa, "ensure_link_job", lambda co, home: None)
    monkeypatch.setattr(kfa, "refresh_installer_copies", lambda co, home: [])
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda b, e: None)
    clone = tmp_path / "clone"
    src = clone / "coordinator" / "bin" / "claude-author.py"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"new\n")
    first, second = tmp_path / "u" / ".local" / "bin" / "claude-author", home / "bin" / "claude-author"

    assert "claude_author" not in engine_roll.refresh_installs(clone)
    assert not first.exists() and not second.exists()

    for copy in (first, second):
        copy.parent.mkdir(parents=True)
    first.write_bytes(b"old\n")
    forwarder = b'exec_cli("claude-author.py")\n'
    second.write_bytes(forwarder)
    assert engine_roll.refresh_installs(clone)["claude_author"] == f"refreshed {first}"
    assert first.read_bytes() == b"new\n" and second.read_bytes() == forwarder
    if os.name != "nt":
        assert os.access(first, os.X_OK)
    assert engine_roll.refresh_installs(clone)["claude_author"] == "current"

    second.write_bytes(b"old\n")
    assert engine_roll.refresh_installs(clone)["claude_author"] == f"refreshed {second}"
    assert second.read_bytes() == b"new\n"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_a_linked_claude_author_is_never_replaced(tmp_path):
    from coordinator_core.install import klabauter_freshness_apply as kfa

    home = tmp_path / "u" / ".agent-coordinator-settings"
    src = tmp_path / "clone" / "coordinator" / "bin" / "claude-author.py"
    link, body = tmp_path / "u" / ".local" / "bin" / "claude-author", home / "bin" / "claude-author"
    for p in (src, link, body):
        p.parent.mkdir(parents=True)
    src.write_bytes(b"new\n")
    body.write_bytes(b'exec_cli("claude-author.py")\n')
    link.symlink_to(body)
    assert kfa.refresh_claude_author_copies(tmp_path / "clone", home) is None
    assert link.is_symlink() and body.read_bytes() == b'exec_cli("claude-author.py")\n'


def test_the_shipped_claude_author_does_not_look_like_a_forwarder():
    src = Path(engine_roll.__file__).resolve().parents[2] / "coordinator" / "bin" / "claude-author.py"
    assert b"exec_cli(" not in src.read_bytes()
