"""A post-mint emit that outran the hook budget is handed to a detached owned child, never left on the hook's daemon thread."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import session_registry
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import detached_emit, minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE

repo = real.repo

RUN = "warp-real-emit-20261208T200000-e3414a"
HOOK_PID = 515151
OTHER_PID = 525252


def _mint(root: Path, params: dict) -> None:
    run_token.mint(root, RUN, f"{RUN_DIR_ROOT}/{RUN}.workflow.mjs", session_id=params.get("session_id") or None)
    d = root / RECORD_DIR_ROOT / RUN
    d.mkdir(parents=True)
    (d / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")


def _overrun(repo, monkeypatch, **evaluate_kwargs):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()

    def slow_emit(params, root):
        _mint(root, params)
        release.wait(30)
        return {}

    if "emit" not in evaluate_kwargs:
        monkeypatch.setattr(mod, "_mint_run", slow_emit)
    else:
        evaluate_kwargs["emit"] = slow_emit
    try:
        real._put_sizing(repo)
        return mod.evaluate(real._payload(repo, {"sizing": real.REL}), **evaluate_kwargs)
    finally:
        release.set()


def test_minted_overrun_of_the_default_emit_hands_the_run_to_a_detached_child(repo, monkeypatch):
    handed: list = []
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: handed.append((root, params, run_id)) or True)
    env = _overrun(repo, monkeypatch)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert RUN in json.dumps(env) and mod._MINTED_OP in json.dumps(env)
    assert [(h[0], h[2]) for h in handed] == [(repo, RUN)]
    assert real.REL in json.dumps(handed[0][1], default=str)


def test_a_caller_supplied_emit_is_never_handed_off(repo, monkeypatch):
    handed: list = []
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: handed.append(run_id) or True)
    env = _overrun(repo, monkeypatch, emit=True)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert handed == []


def test_an_overrun_that_minted_nothing_is_not_handed_off(repo, monkeypatch):
    handed: list = []
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: handed.append(run_id) or True)
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()
    monkeypatch.setattr(mod, "_mint_run", lambda params, root: release.wait(30) and {})
    real._put_sizing(repo)
    try:
        mod.evaluate(real._payload(repo, {"sizing": real.REL}))
    finally:
        release.set()
    assert handed == []


def test_without_a_seam_the_default_hand_off_spawns_one_detached_child(repo, monkeypatch):
    spawned: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: spawned.append(a) or True)
    env = _overrun(repo, monkeypatch)
    assert len(spawned) == 1 and "did not start" not in json.dumps(env)


def test_a_hand_off_that_did_not_start_is_disclosed_in_the_answer(repo, monkeypatch):
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: False)
    env = _overrun(repo, monkeypatch)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert "hand-off" in json.dumps(env) and "did not start" in json.dumps(env)


def test_hand_off_spills_the_params_and_spawns_the_child_with_the_hook_pid(tmp_path, monkeypatch):
    from coordinator_core.ops.ceremony import detached_spawn

    calls: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda root, script, args, **k: calls.append((root, script, list(args), k)) or True)
    assert mod._hand_off_emit(tmp_path, {"ask": "x", "session_id": "s"}, RUN) is True
    (root, script, args, kwargs), = calls
    assert root == str(tmp_path) and Path(script).name == "detached_emit.py" and Path(script).is_file()
    assert args[:3] == [str(tmp_path), RUN, str(os.getpid())]
    assert float(args[4]) == minted_run.process_birth(os.getpid())
    spilled = json.loads(Path(args[3]).read_text(encoding="utf-8"))
    assert spilled["preminted_run_id"] == RUN and spilled["ask"] == "x" and spilled["target_root"] == tmp_path.as_posix()
    assert Path(args[3]).parent == tmp_path / "scratch" / "warp" and Path(args[3]).name.startswith("defer-params-")


def test_a_spawned_hand_off_spill_carries_the_hand_off_suffix_and_emit_kind(tmp_path, monkeypatch):
    from coordinator_core.ops.ceremony import detached_spawn

    calls: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda root, script, args, **k: calls.append(list(args)) or True)
    assert mod._hand_off_emit(tmp_path, {"ask": "x"}, RUN) is True
    spill = Path(calls[0][3])
    assert spill.name.endswith(detached_emit.HAND_OFF_SUFFIX)
    assert "emit_kind" in json.loads(spill.read_text(encoding="utf-8"))


@pytest.mark.parametrize("outcome", ["refused", "raised"])
def test_a_hand_off_that_did_not_start_keeps_a_spill_the_resume_call_can_read(tmp_path, monkeypatch, outcome):
    from coordinator_core.ops.ceremony import detached_spawn

    def spawn(*a, **k):
        if outcome == "raised":
            raise OSError("no fork")
        return False

    monkeypatch.setattr(detached_spawn, "spawn_detached", spawn)
    assert mod._hand_off_emit(tmp_path, {"ask": "x"}, RUN) is False
    (spill,) = (tmp_path / "scratch" / "warp").glob("defer-params-*.json")
    assert spill.name.endswith(detached_emit.HAND_OFF_SUFFIX)
    kept = json.loads(spill.read_text(encoding="utf-8"))
    assert kept["preminted_run_id"] == RUN and kept["ask"] == "x" and "emit_kind" not in kept


def test_a_failed_spawn_is_logged_and_never_raises(tmp_path, monkeypatch):
    from coordinator_core.ops.ceremony import detached_spawn

    def boom(*a, **k):
        raise OSError("no fork")

    monkeypatch.setattr(detached_spawn, "spawn_detached", boom)
    assert mod._hand_off_emit(tmp_path, {"ask": "x"}, RUN) is False
    assert "SPAWN FAILED" in (tmp_path / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")


@pytest.fixture
def child_root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _params_file(root: Path) -> Path:
    path = root / "scratch" / "warp" / "defer-params-abc.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ask": "build the thing", "preminted_run_id": RUN}), encoding="utf-8")
    return path


def _script(root: Path) -> Path:
    path = root / RUN_DIR_ROOT / f"{RUN}{minted_run.RUN_SCRIPT_SUFFIX}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// script\n", encoding="utf-8")
    return path


def _hold(root: Path, pid: int) -> None:
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "tid": 1, "run_id": RUN, "token": "t"}), encoding="utf-8")


def test_the_child_waits_for_the_hook_pid_then_claims_the_record_under_its_own_pid(child_root, monkeypatch):
    _hold(child_root, HOOK_PID)
    polls = {"n": 0}

    def alive(pid):
        if pid == HOOK_PID:
            polls["n"] += 1
            return polls["n"] <= 3
        return False

    monkeypatch.setattr(session_registry, "pid_alive", alive)
    seen: dict = {}

    def emit(params, root):
        seen["polls"] = polls["n"]
        seen["holder"] = minted_run._read_emit_record(minted_run._emit_record_path(root, RUN))["pid"]
        seen["run"] = params["preminted_run_id"]
        _script(root)
        return {"run_id": RUN}

    assert detached_emit.run(child_root, RUN, HOOK_PID, _params_file(child_root), emit=emit, poll_s=0.0) == 0
    assert seen["polls"] >= 4 and seen["holder"] == os.getpid() and seen["run"] == RUN
    assert not minted_run._emit_record_path(child_root, RUN).exists()


def test_the_child_finding_the_script_present_never_emits_again(child_root, monkeypatch):
    _script(child_root)
    _hold(child_root, HOOK_PID)
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == HOOK_PID)
    calls: list = []
    assert detached_emit.run(child_root, RUN, HOOK_PID, _params_file(child_root), emit=lambda p, r: calls.append(p), poll_s=0.0) == 0
    assert calls == []


def test_a_claim_another_live_holder_keeps_is_a_flag_never_a_halt_or_an_unmarked_emit(child_root, monkeypatch):
    _hold(child_root, OTHER_PID)
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == OTHER_PID)
    calls: list = []
    assert detached_emit.run(
        child_root, RUN, HOOK_PID, _params_file(child_root), emit=lambda p, r: calls.append(p), poll_s=0.0,
        live_holder_cap_s=0.05,
    ) == 1
    assert calls == []
    log = (child_root / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    assert "live holder of the emit record" in log and "owns the outcome" in log
    assert not (child_root / RECORD_DIR_ROOT / RUN / "halted.json").exists()
    assert minted_run._read_emit_record(minted_run._emit_record_path(child_root, RUN))["pid"] == OTHER_PID


def test_an_emit_that_raises_is_a_recorded_failure_and_releases_the_record(child_root, monkeypatch):
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)

    def emit(params, root):
        raise RuntimeError("compose blew up")

    assert detached_emit.run(child_root, RUN, HOOK_PID, _params_file(child_root), emit=emit, poll_s=0.0) == 1
    assert "compose blew up" in (child_root / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    assert not minted_run._emit_record_path(child_root, RUN).exists()


def test_a_hook_that_never_exits_is_a_recorded_failure_at_the_cap(child_root, monkeypatch):
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    calls: list = []
    assert detached_emit.run(
        child_root, RUN, HOOK_PID, _params_file(child_root), emit=lambda p, r: calls.append(p), wait_cap_s=0.0, poll_s=0.0
    ) == 1
    assert calls == []
    assert "still held the emit" in (child_root / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")


@pytest.mark.deliberate_wall_clock(reason="nobody holds the emit; the child must not wait out its cap")
def test_a_child_with_no_holder_identity_emits_at_once_without_the_cap_wait(child_root):
    started = time.monotonic()

    def emit(params, root):
        _script(root)
        return {"run_id": RUN}

    assert detached_emit.run(child_root, RUN, 0, _params_file(child_root), emit=emit, wait_cap_s=30.0, poll_s=0.05) == 0
    assert time.monotonic() - started < 5.0
