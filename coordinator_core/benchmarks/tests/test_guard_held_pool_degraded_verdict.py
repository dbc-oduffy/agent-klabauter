"""The held-guard-pool falsifier: pure verdict logic, plus one real scratch-server run that must leave nothing behind."""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

from coordinator_core.benchmarks import guard_held_pool_degraded_verdict as bench

_NOT_RUN_REPLY = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {"systemMessage": "coordinator: guard did not run -- the engine is busy", "suppressOutput": False},
}


def _call(reply_ms: float = 10.0, judged: bool = True, connect_timeout: bool = False) -> bench.Call:
    return bench.Call("hooks.preuse_bash_dispatch", "ok", reply_ms, judged, connect_timeout)


def _report(calls: list, guard_workers: int = 0, held_workers: int = 0) -> bench.Report:
    return bench.Report(calls=calls, guard_workers=guard_workers, held_workers=held_workers)


_JUDGED_REPLY = {"jsonrpc": "2.0", "id": 1, "result": {"hookSpecificOutput": {"permissionDecision": "allow"}}}


def test_a_verdict_counts_as_judged() -> None:
    assert bench.is_judged(_JUDGED_REPLY)
    assert bench.is_judged({"result": {}})


def test_the_dr402_allow_an_error_and_silence_do_not() -> None:
    assert not bench.is_judged(_NOT_RUN_REPLY)
    assert not bench.is_judged({"result": {"stderr": "hook-held"}})
    assert not bench.is_judged({"error": {"code": -32007, "message": "runs cold"}})
    assert not bench.is_judged(None)


def test_connect_timeout_is_a_timeout_or_pipe_busy_only() -> None:
    assert bench.is_connect_timeout(TimeoutError("x"))
    busy = OSError("busy")
    busy.winerror = 231  # type: ignore[attr-defined]
    assert bench.is_connect_timeout(busy)
    assert not bench.is_connect_timeout(ConnectionRefusedError("refused"))


def test_call_row_names_a_reply_or_the_exception_a_frame_raised() -> None:
    ok = bench.call_row("hooks.x", _JUDGED_REPLY, 12.0, None)
    assert ok.judged and not ok.connect_timeout and ok.outcome == "ok"
    failed = bench.call_row("hooks.x", None, 250.0, TimeoutError("no connect"))
    assert failed.connect_timeout and not failed.judged and failed.outcome == "error:TimeoutError"


def test_verdict_holds_when_every_hook_is_answered_fast_and_judged() -> None:
    assert bench.verdict(_report([_call() for _ in range(20)], guard_workers=5, held_workers=5)) == []


def test_verdict_refuses_each_clause_it_pins() -> None:
    slow = bench.verdict(_report([_call(), _call(reply_ms=4000.0)]))
    assert any("verdict_ms_p100" in r for r in slow)
    timed_out = bench.verdict(_report([_call(connect_timeout=True, judged=False)]))
    assert any("connect timeouts" in r for r in timed_out)
    unjudged = bench.verdict(_report([_call(), _call(judged=False)]))
    assert any("judged 1/2" in r for r in unjudged)
    assert any("no guard hook frame ran" in r for r in bench.verdict(_report([])))
    partial = bench.verdict(_report([_call()], guard_workers=5, held_workers=3))
    assert any("only 3 of 5 guard workers held" in r for r in partial)


def test_verdict_bar_is_inclusive_at_500_ms() -> None:
    assert bench.verdict(_report([_call(reply_ms=500.0)])) == []
    assert bench.verdict(_report([_call(reply_ms=500.1)]))


def test_format_line_carries_every_field_the_falsifier_names() -> None:
    report = _report([_call(reply_ms=42.0), _call(reply_ms=7.0, judged=False)])
    report.boot_threads = 97
    report.boot_cpu_s_60 = 32.5
    assert bench.format_line(report) == (
        "verdict_ms_p100=42 connect_timeouts=0 judged=1/2 boot_threads=97 boot_cpu_s_60=32.50"
    )
    assert "boot_threads=n/a boot_cpu_s_60=n/a" in bench.format_line(_report([_call()]))


def test_real_run_holds_every_guard_worker_and_leaves_no_settings_home_or_scratch(monkeypatch, tmp_path) -> None:
    from coordinator_core import temp_layout

    if sys.platform != "win32":
        # trap: a unix socket path is capped near 100 bytes; a pytest tmp_path is too deep for it.
        short = Path(tempfile.mkdtemp(prefix="gh", dir="/tmp"))
        monkeypatch.setattr(temp_layout, "scratch_root", lambda repo_root=None: short)
    else:
        short = tmp_path
    home_before = os.environ.get("COORDINATOR_SETTINGS_HOME")
    report = bench.run(probes=4, footprint_secs=2.0, read_deadline_secs=8.0)
    leftovers = list(short.iterdir())
    if short is not tmp_path:
        short.rmdir()
    assert leftovers == []

    assert report.missing == [], report.missing
    assert report.guard_workers >= 1 and report.held_workers == report.guard_workers
    assert len(report.calls) == 4
    assert {c.op for c in report.calls} == set(bench.PROBE_OPS)
    assert report.boot_threads and report.boot_cpu_s_60 is not None
    assert re.fullmatch(
        r"verdict_ms_p100=\d+ connect_timeouts=\d+ judged=\d+/4 boot_threads=\d+ boot_cpu_s_60=\d+\.\d\d",
        bench.format_line(report),
    )
    assert os.environ.get("COORDINATOR_SETTINGS_HOME") == home_before
