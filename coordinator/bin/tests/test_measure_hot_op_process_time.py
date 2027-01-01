"""Tests for coordinator/bin/measure-hot-op-process-time.py."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_SCRIPT = Path(__file__).resolve().parent.parent / "measure-hot-op-process-time.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("measure_hot_op_process_time", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fake_runner(cpu_ms, wall_ms, rc=0, output="", timed_out=False):
    def runner(op):
        return {
            "rc": rc,
            "cpu_ms": cpu_ms,
            "wall_ms": wall_ms,
            "spawn_count": 0,
            "output": output,
            "timed_out": timed_out,
        }

    return runner


def test_classify_row_passes_under_limit_and_fails_at_limit(mod):
    assert mod.classify_row(120.0, 40.0, 0, False, False, 500.0) == []
    assert mod.classify_row(500.0, 40.0, 0, False, False, 500.0) == ["process-time>=500ms"]
    assert mod.classify_row(120.0, 500.0, 0, False, False, 500.0) == ["dispatch-wait>=500ms"]


def test_classify_row_fails_indeterminate_timeout_and_nonzero_rc(mod):
    assert "warm-dispatch-indeterminate" in mod.classify_row(10.0, 1.0, 1, True, False, 500.0)
    assert mod.classify_row(None, None, None, False, True, 500.0) == ["timed-out"]
    assert mod.classify_row(10.0, 1.0, 2, False, False, 500.0) == ["rc=2"]


def test_parked_pool_wait_burns_no_cpu_but_the_row_fails_on_wait(mod):
    row = mod.measure_op(
        "hooks.guard_turn_intent",
        runner=_fake_runner(cpu_ms=30.0, wall_ms=8300.0),
        wait_reader=lambda op, since: None,
    )
    assert row.process_ms == 30.0
    assert row.wait_source == "off-cpu"
    assert row.wait_ms == pytest.approx(8270.0)
    assert not row.ok and row.failures == ["dispatch-wait>=500ms"]


def test_server_telemetry_wait_wins_over_off_cpu(mod):
    row = mod.measure_op(
        "hooks.guard_turn_intent",
        runner=_fake_runner(cpu_ms=30.0, wall_ms=90.0),
        wait_reader=lambda op, since: 4200.0,
    )
    assert row.wait_source == "server-telemetry"
    assert not row.ok


def test_fast_op_passes(mod):
    row = mod.measure_op(
        "groupem.fleet_capacity",
        runner=_fake_runner(cpu_ms=120.0, wall_ms=180.0),
        wait_reader=lambda op, since: 2.0,
    )
    assert row.ok and row.wait_source == "server-telemetry"


def test_indeterminate_output_fails_the_row(mod):
    row = mod.measure_op(
        "hooks.guard_turn_intent",
        runner=_fake_runner(cpu_ms=10.0, wall_ms=20.0, rc=0, output="WARM DISPATCH INDETERMINATE"),
        wait_reader=lambda op, since: 1.0,
    )
    assert row.indeterminate and "warm-dispatch-indeterminate" in row.failures


def test_is_guard_op_needs_hook_lane_prefix_and_guard_shape(mod):
    lane = ("hooks.", "session.", "warm_guard.", "bash_guards.")
    assert mod.is_guard_op("hooks.guard_turn_intent", lane)
    assert mod.is_guard_op("hooks.preuse_bash_dispatch", lane)
    assert mod.is_guard_op("warm_guard.evaluate", lane)
    assert not mod.is_guard_op("hooks.nudge_em_code_dispatch", lane)
    assert not mod.is_guard_op("groupem.fleet_capacity", lane)
    assert not mod.is_guard_op("hooks.guard_turn_intent", ("session.",))


def test_enumerate_ops_reads_the_registry_not_a_hand_list(mod):
    ops = mod.enumerate_ops()
    assert ops[0] == "groupem.fleet_capacity"
    guards = ops[1:]
    assert guards == sorted(guards)
    assert "warm_guard.evaluate" in guards
    assert all(g.startswith(("hooks.guard_", "hooks.preuse_", "warm_guard.", "bash_guards.")) for g in guards)
    from coordinator_core import ipc

    assert set(ops) <= set(ipc._REGISTRY)


def test_shas_match_is_prefix_equal_and_none_safe(mod):
    assert mod.shas_match("7cb084f0b94e1111", "7cb084f0b94e")
    assert not mod.shas_match("7cb084f0b94e", "60b7777c7aee")
    assert not mod.shas_match(None, "7cb084f0b94e")
    assert not mod.shas_match("7cb08", "7cb08")


def test_read_queue_wait_ms_takes_newest_matching_row_since(mod, tmp_path):
    path = tmp_path / "request-telemetry.jsonl"
    rows = [
        {"op": "a.b", "end_ts": 10.0, "queue_wait_ms": 1.0},
        {"op": "a.b", "end_ts": 100.0, "queue_wait_ms": 7.5},
        {"op": "c.d", "end_ts": 100.0, "queue_wait_ms": 99.0},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    assert mod.read_queue_wait_ms("a.b", 50.0, path) == 7.5
    assert mod.read_queue_wait_ms("a.b", 200.0, path) is None
    assert mod.read_queue_wait_ms("a.b", 0.0, tmp_path / "missing.jsonl") is None


def _git(root: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    import os

    done = git_setup.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, env={**os.environ, **env}
    )
    return done.stdout.strip()


def test_publish_source_head_is_read_from_the_subject_stamp(mod, tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "f").write_text("1", encoding="utf-8")
    _git(tmp_path, "add", "f")
    _git(tmp_path, "commit", "-q", "-m", "publish round [source-head 60b7777c7aee]")
    (tmp_path / "f").write_text("2", encoding="utf-8")
    _git(tmp_path, "commit", "-q", "-am", "unstamped follow-up")
    assert mod.read_publish_source_head(tmp_path) == "60b7777c7aee"


def test_publish_source_head_none_when_no_stamp(mod, tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "f").write_text("1", encoding="utf-8")
    _git(tmp_path, "add", "f")
    _git(tmp_path, "commit", "-q", "-m", "plain commit")
    assert mod.read_publish_source_head(tmp_path) is None


def test_run_door_reports_cpu_wall_and_rc_for_a_real_child(mod, tmp_path, monkeypatch):
    fake_door = tmp_path / "door.py"
    fake_door.write_text("import sys\nprint('op', sys.argv[1], sys.argv[2])\n", encoding="utf-8")
    monkeypatch.setattr(mod, "_DOOR", fake_door)
    result = mod.run_door("some.op")
    assert result["rc"] == 0 and not result["timed_out"]
    assert "op some.op {}" in result["output"]
    assert result["wall_ms"] > 0
    assert result["cpu_ms"] is not None and result["cpu_ms"] >= 0


def test_run_door_kills_a_hung_child_and_reports_timeout(mod, tmp_path, monkeypatch):
    fake_door = tmp_path / "door.py"
    fake_door.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    monkeypatch.setattr(mod, "_DOOR", fake_door)
    result = mod.run_door("some.op", timeout_s=0.5)
    assert result["timed_out"] and result["rc"] is None


def _stamp(mod, match):
    return mod.StampRow("7cb084f0b94e", "7cb084f0b94e" if match else "60b7777c7aee", match)


def _row(mod, ok):
    return mod.OpRow("x.y", 0, 1.0, 2.0, 0.5, "off-cpu", 0, False, False, [] if ok else ["process-time>=500ms"])


def test_main_exit_code_is_zero_only_when_all_rows_and_stamp_pass(mod, monkeypatch, capsys):
    cases = [(True, True, 0), (False, True, 1), (True, False, 1)]
    for rows_ok, stamp_ok, expected in cases:
        monkeypatch.setattr(mod, "measure_op", lambda op, limit, ok=rows_ok: _row(mod, ok))
        monkeypatch.setattr(mod, "measure_stamp", lambda ok=stamp_ok: _stamp(mod, ok))
        assert mod.main(["--ops", "x.y"]) == expected
    out = capsys.readouterr().out
    assert "MISMATCH" in out and "FAIL" in out


def test_main_json_output_carries_rows_and_stamp(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "measure_op", lambda op, limit: _row(mod, True))
    monkeypatch.setattr(mod, "measure_stamp", lambda: _stamp(mod, True))
    assert mod.main(["--ops", "x.y", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"][0]["op"] == "x.y" and payload["stamp"]["match"] is True


def test_run_door_held_admission_spawns_nothing(mod, tmp_path, monkeypatch):
    from coordinator_core.bash_guards import _heavy_command_class as hcc

    monkeypatch.setattr(hcc, "admit_before_spawn", lambda key, peak: hcc.SpawnAdmission(False, "HOLD memory", key, peak))
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned despite a held admission"))
    result = mod.run_door("some.op")
    assert result["rc"] is None and result["timed_out"] is False
    assert "not admitted: HOLD memory" in result["output"]
