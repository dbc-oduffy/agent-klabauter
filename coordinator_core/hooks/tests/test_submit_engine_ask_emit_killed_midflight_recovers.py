"""An emit killed mid-flight leaves a state the next submit of the same sizing completes in one call."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import emit_failure, halted_run, minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, record_dir

repo = real.repo
REL = real.REL


@pytest.fixture(autouse=True)
def _reset_emit_kind():
    minted_run.set_emit_kind(None)
    yield
    minted_run.set_emit_kind(None)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


@pytest.fixture(autouse=True)
def _emit_at_the_hand_off(monkeypatch):
    """A sizing's emit leaves the hook; run it in place so there is a script for the kill to take."""

    def emit(root, params, run_id):
        _HANDED.append(run_id)
        mod._default_emit({**params, "preminted_run_id": run_id}, root)
        return True

    _HANDED.clear()
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", emit)


_HANDED: list = []


def _assert_recovered(root: Path, env: dict, dead: str, *, same_id: bool = True) -> None:
    """One more hand-off after the dead emit's; the reply names its run and the script is written.

    The submitting session keeps the dead run's id (abandoned, then re-armed); another session mints."""
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    assert Path(hso["updatedInput"]["scriptPath"]).name.startswith("minted-notice-"), env
    assert len(_HANDED) == 2 and _HANDED[0] == dead and (_HANDED[1] == dead) is same_id, _HANDED
    assert {p.name for p in real._run_dirs(root)} == set(_HANDED)
    assert not minted_run._emit_record_path(root, _HANDED[1]).exists()
    assert f"as run {_HANDED[1]}." in hso["additionalContext"], env
    assert (root / RUN_DIR_ROOT / f"{_HANDED[1]}.workflow.mjs").is_file()


def _kill_emit_midflight(root: Path, monkeypatch) -> str:
    """Run the real emit once, then rewind it to the state a kill mid-write leaves: no script, the
    emit's liveness record held by a gone pid."""
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-real-emit")
    real._put_sizing(root)
    env = mod.evaluate(real._payload(root, {"sizing": REL}))
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    (run_dir,) = real._run_dirs(root)
    run_id = run_dir.name
    scripts = list((root / RUN_DIR_ROOT).glob(f"{run_id}*.workflow.mjs"))
    assert scripts
    for script in scripts:
        script.unlink()
    record = minted_run._emit_record_path(root, run_id)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": _dead_pid(), "tid": 1, "run_id": run_id, "token": "t"}), encoding="utf-8")
    return run_id


def test_a_dead_emit_of_the_sizing_is_abandoned_and_re_emitted_in_the_next_submit(repo, monkeypatch):
    dead = _kill_emit_midflight(repo, monkeypatch)
    assert not list((repo / RUN_DIR_ROOT).glob(f"{dead}*.workflow.mjs"))

    env = mod.evaluate(real._payload(repo, {"sizing": REL}))

    _assert_recovered(repo, env, dead)
    marker = halted_run._read(record_dir(repo, dead)) or {}
    assert marker.get("halted") == "abandoned"
    assert not minted_run._emit_record_path(repo, dead).exists()


def test_a_chained_second_handoff_resubmit_from_another_session_recovers_the_dead_emit(repo, monkeypatch):
    dead = _kill_emit_midflight(repo, monkeypatch)
    chained = real._payload(repo, {"sizing": REL})
    chained["session_id"] = "sess-chained-second-handoff"
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-chained-second-handoff")

    env = mod.evaluate(chained)

    _assert_recovered(repo, env, dead, same_id=False)
    assert (halted_run._read(record_dir(repo, dead)) or {}).get("halted") == "abandoned"


def test_a_live_emit_of_the_sizing_is_never_abandoned(repo, monkeypatch):
    import os

    real._put_sizing(repo)
    env = mod.evaluate(real._payload(repo, {"sizing": REL}))
    (run_dir,) = real._run_dirs(repo)
    run_id = run_dir.name
    for script in (repo / RUN_DIR_ROOT).glob(f"{run_id}*.workflow.mjs"):
        script.unlink()
    record = minted_run._emit_record_path(repo, run_id)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": os.getpid(), "tid": 1, "run_id": run_id, "token": "t"}), encoding="utf-8")

    mod.evaluate(real._payload(repo, {"sizing": REL}))

    marker = halted_run._read(record_dir(repo, run_id)) or {}
    assert marker.get("halted") != "abandoned"


def test_a_dead_emit_already_recorded_failed_recovers_in_the_next_submit(repo, monkeypatch):
    dead = _kill_emit_midflight(repo, monkeypatch)
    assert minted_run.emit_live(repo, dead) is False
    assert emit_failure.read(repo, dead)

    env = mod.evaluate(real._payload(repo, {"sizing": REL}))

    _assert_recovered(repo, env, dead)


def _dead_record(root: Path, run_id: str, **extra) -> None:
    record = minted_run._emit_record_path(root, run_id)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": _dead_pid(), "tid": 1, "run_id": run_id, "token": "t", **extra}), encoding="utf-8")


def test_a_killed_first_submit_emit_is_recorded_as_first_submit_with_an_unobserved_cause(repo, monkeypatch):
    dead = _kill_emit_midflight(repo, monkeypatch)
    _dead_record(repo, dead, kind="first-submit")

    assert minted_run.emit_live(repo, dead) is False

    text = emit_failure.read(repo, dead)
    assert "first-submit emit" in text and "exit-cause-unobserved" in text
    assert "hook budget" not in text


def test_a_killed_refire_emit_is_recorded_as_refire_with_the_observed_signal(repo, monkeypatch):
    dead = _kill_emit_midflight(repo, monkeypatch)
    _dead_record(repo, dead, kind="refire", exit={"code": 143, "signal": "SIGTERM", "error": None})

    assert minted_run.emit_live(repo, dead) is False

    text = emit_failure.read(repo, dead)
    assert "refire emit" in text and "signal SIGTERM" in text and "code 143" in text
    assert "exit-cause-unobserved" not in text


def test_the_resubmit_after_a_dead_emit_runs_as_a_refire_and_a_plain_submit_as_first_submit(repo, monkeypatch):
    dead = _kill_emit_midflight(repo, monkeypatch)
    assert minted_run.emit_kind() == "first-submit"
    mod.evaluate(real._payload(repo, {"sizing": REL}))

    assert (halted_run._read(record_dir(repo, dead)) or {}).get("halted") == "abandoned"
    assert minted_run.emit_kind() == "refire"


def test_an_emit_exiting_through_systemexit_without_a_script_keeps_its_record_with_the_exit(repo):
    run_id = "warp-exit-record-20261208T200000-aaaaaa"
    run_token.mint(repo, run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs", session_id=None)
    with pytest.raises(SystemExit):
        with minted_run.emit_scope(repo, run_id):
            raise SystemExit(7)

    held = minted_run._read_emit_record(minted_run._emit_record_path(repo, run_id))
    assert held["exit"]["code"] == 7 and held["kind"] == "first-submit"
    assert "code 7" in minted_run.observed_exit_cause(held)
