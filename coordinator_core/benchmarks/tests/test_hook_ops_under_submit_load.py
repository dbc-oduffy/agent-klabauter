"""hook_ops_under_submit_load: verdict both sides, reply codes, dry submit shape, log path, exit codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import hook_ops_under_submit_load as mod


def _row(op, process_ms=10.0, wait=20.0, codes=None, calls=5):
    return {"op": op, "calls": calls, "process_ms": process_ms, "dispatch_wait_ms": wait,
            "wall_ms_max": 30.0, "codes": codes or {"ok": calls}, "telemetry_rows": calls}


def _green():
    return [_row(op) for op in mod.BENCH_OPS]


def test_green_run_has_no_reasons():
    assert mod.verdict(_green(), []) == []


def test_over_budget_process_fails():
    rows = _green()
    rows[0]["process_ms"] = mod.PROCESS_BUDGET_MS
    assert any("process" in r for r in mod.verdict(rows, []))


def test_near_zero_cpu_but_long_dispatch_wait_still_fails():
    rows = _green()
    rows[2].update(process_ms=0.4, dispatch_wait_ms=mod.WAIT_BUDGET_MS + 1)
    reasons = mod.verdict(rows, [])
    assert len(reasons) == 1 and "dispatch wait" in reasons[0]


def test_unmeasured_wait_fails_not_passes():
    rows = _green()
    rows[1]["dispatch_wait_ms"] = None
    assert any("unmeasured" in r for r in mod.verdict(rows, []))


def test_indeterminate_reply_and_new_fail_open_row_fail():
    rows = _green()
    rows[2]["codes"] = {"ok": 4, "-32004": 1}
    reasons = mod.verdict(rows, ["ts=x op=hooks.preuse_bash_dispatch leg=connect"])
    assert any("-32004" in r for r in reasons) and any("fail-open" in r for r in reasons)


def test_reply_codes():
    assert mod.reply_code('{"error":{"code":-32004,"message":"x"}}', 0) == "-32004"
    assert mod.reply_code("guard not evaluated", 0) == "fail_open"
    assert mod.reply_code("", 0) == "empty"
    assert mod.reply_code('{"hookSpecificOutput":{}}', 0) == "ok"


def test_summarise_reads_wait_as_non_cpu_time():
    tele = [{"op": mod.BENCH_OPS[0], "enqueue_ts": 10.0, "end_ts": 10.9, "cpu_ms": 100.0}]
    calls = [{"op": mod.BENCH_OPS[0], "wall_ms": 950.0, "door_cpu_ms": None, "code": "ok", "stdout": ""}]
    row = mod.summarise(calls, tele)[0]
    assert row["dispatch_wait_ms"] == 800.0 and row["process_ms"] == 100.0
    assert mod.summarise(calls, [])[0]["dispatch_wait_ms"] is None


def test_dry_submit_mints_nothing(tmp_path: Path):
    from coordinator_core.hooks import submit_engine_ask as hook

    def boom(*_a, **_k):
        raise AssertionError("a dry submit reached emit, fanout or launch")

    out = hook.evaluate(mod.dry_submit_payload(tmp_path, 1), emit=boom, fanout=boom, launch=boom)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_fail_open_log_path_uses_settings_home(monkeypatch, tmp_path: Path):
    from coordinator_core import _settings_home

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path)
    assert mod.fail_open_log_path() == tmp_path / "state" / "door-fail-open.log"


def test_lines_since_reads_only_the_appended_tail(tmp_path: Path):
    log = tmp_path / "l.log"
    log.write_text("old\n", encoding="utf-8")
    off = mod.log_size(log)
    log.write_text("old\nnew1\nnew2\n", encoding="utf-8")
    assert mod.lines_since(log, off) == ["new1", "new2"]
    assert mod.lines_since(tmp_path / "absent.log", 0) == []


def test_main_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(mod, "declare_benchmark_origin", lambda: None)
    monkeypatch.setattr(mod, "installed_door", lambda: None)
    assert mod.main([]) == 3
    monkeypatch.setattr(mod, "installed_door", lambda: Path("door"))
    base = {"door": "d", "submits": 8, "rounds": 5, "submits_fired": 9, "process_budget_ms": 200.0,
            "wait_budget_ms": 500.0, "ops": _green(), "fail_open_log": "l", "fail_open_rows": []}
    monkeypatch.setattr(mod, "run", lambda *a, **k: {**base, "reasons": []})
    assert mod.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reasons"] == []
    monkeypatch.setattr(mod, "run", lambda *a, **k: {**base, "reasons": ["x: -32004"]})
    assert mod.main([]) == 2
    assert "RED" in capsys.readouterr().out
