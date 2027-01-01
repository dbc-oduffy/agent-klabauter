"""A refire submit records per-leg timings on the call, and an overrun's fail-open log line names them."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence]

PROBE = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "measure-refire-submit-legs.py"


def _call() -> dict:
    return {"t0": time.monotonic(), "roots": [], "minted": [], "gates": [], "legs": []}


def test_bounded_call_records_a_leg_keyed_by_its_first_key_element():
    call = _call()
    token = mod._CALL.set(call)
    budget = mod._BUDGET_VAR.set([mod._READ_DEADLINE_MS])
    try:
        assert mod._bounded_call(("halted", "root", "rel"), lambda: 7) == 7
        assert mod._bounded_call("bare", lambda: 8) == 8
    finally:
        mod._BUDGET_VAR.reset(budget)
        mod._CALL.reset(token)
    assert [name for name, _ in call["legs"]] == ["halted", "bare"]
    assert all(isinstance(ms, int) and ms >= 0 for _, ms in call["legs"])


def test_a_stalled_bounded_call_still_records_its_leg():
    import threading

    release = threading.Event()
    call = _call()
    token = mod._CALL.set(call)
    budget = mod._BUDGET_VAR.set([50.0])
    try:
        mod._bounded_call(("slow", "k"), lambda: release.wait(5))
    finally:
        release.set()
        mod._BUDGET_VAR.reset(budget)
        mod._CALL.reset(token)
    (name, ms), = call["legs"]
    assert name == "slow" and ms >= 40


def test_the_emit_join_records_an_emit_leg():
    call = _call()
    token = mod._CALL.set(call)
    try:
        assert mod._emit_within_budget(lambda params, root: {"ok": 1}, {}, Path("."), 5.0, scan=False) == {"ok": 1}
    finally:
        mod._CALL.reset(token)
    assert [name for name, _ in call["legs"]] == ["emit"]


def test_a_read_outside_a_call_records_nothing():
    assert mod._CALL.get() is None
    mod._note_leg("x", time.monotonic())


def test_legs_text_is_the_top_five_longest_first_and_empty_without_legs():
    assert mod._legs_text(None) == "" and mod._legs_text({"legs": []}) == ""
    call = {"legs": [(f"l{i}", i * 10) for i in range(8)]}
    assert mod._legs_text(call) == "l7:70,l6:60,l5:50,l4:40,l3:30"


def test_the_overrun_log_line_carries_legs_with_the_recorded_names(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    call = _call()
    call["legs"] = [("halted", 120), ("index", 900), ("emit", 40)]
    mod._append_fail_open_line("submit hook outran its answer deadline", call)
    line = (tmp_path / "state" / "door-fail-open.log").read_text(encoding="utf-8").strip()
    assert " legs=index:900,halted:120,emit:40 cause=submit hook outran" in line


def test_the_log_line_has_no_legs_field_when_none_were_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    mod._append_fail_open_line("cause text", _call())
    line = (tmp_path / "state" / "door-fail-open.log").read_text(encoding="utf-8")
    assert "legs=" not in line and "cause=cause text" in line


def test_evaluate_of_a_refire_records_the_halted_and_index_legs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PROBE.parent))
    spec = importlib.util.spec_from_file_location("measure_refire_submit_legs", PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    row = probe.measure_once(tmp_path, "legstest")
    assert row["decision"] == "allow", row
    assert row["answer_budget_ms"] == int(mod._caller_budget_s() * mod._ANSWER_SHARE * 1000)
    assert {"total_ms", "process_ms", "legs"} <= set(row)
    assert row["legs"], row


def test_the_probe_prints_one_json_line_per_run():
    done = subprocess.run(
        [sys.executable, str(PROBE), "--runs", "2"], capture_output=True, text=True, timeout=300,
        **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    rows = [json.loads(ln) for ln in done.stdout.splitlines() if ln.strip()]
    assert len(rows) == 2
    for row in rows:
        assert {"legs", "total_ms", "process_ms", "answer_budget_ms"} <= set(row)
        assert isinstance(row["legs"], dict)
