"""N stall dumps (or in-memory stall marks) in the window make the server exit itself once, log one line, and respect holds."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from coordinator_core.warm import breadcrumb, hang_restart, server

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _no_ambient_progress_or_replacer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hang_restart, "_progress_last", None)
    monkeypatch.setattr(hang_restart, "_worker_replacer", None)
    monkeypatch.setattr(hang_restart, "_first_suppress", {})


def _stamp(epoch: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(epoch))


def _dumps(stall_dir, n, *, end=NOW, pid: int = 111) -> None:
    stall_dir.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (stall_dir / f"{_stamp(end - i)}-{pid}-k{i}.txt").write_text("x")


def _run(tmp_path, **kw):
    exits = []
    stall = tmp_path / "stall-dumps"
    out = hang_restart.maybe_restart(stall, server_pid=777, now=NOW, exit_fn=exits.append, **kw)
    return out, exits, tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME


def _lines(log):
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_n_dumps_exit_once_and_log_one_line_with_evidence(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    out, exits, log = _run(tmp_path)
    assert out == "restart" and exits == [777]
    (line,) = _lines(log)
    assert "pid=777 action=restart" in line
    assert line.startswith(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW)))
    assert f"count={hang_restart.HANG_DUMP_THRESHOLD}" in line and "window_s=60" in line
    assert "-k0.txt" in line and "+3-more" in line


def test_below_threshold_writes_nothing_and_does_not_exit(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD - 1)
    out, exits, log = _run(tmp_path)
    assert out is None and exits == [] and not log.exists()


def test_dumps_outside_the_window_do_not_count(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=NOW - 3600)
    out, exits, log = _run(tmp_path)
    assert out is None and exits == []


def test_recycle_lines_do_not_count(tmp_path: Path) -> None:
    stall = tmp_path / "stall-dumps"
    stall.mkdir()
    for i in range(hang_restart.HANG_DUMP_THRESHOLD):
        (stall / f"{_stamp(NOW - i)}-1-recycle.txt").write_text("x")
    out, exits, _ = _run(tmp_path)
    assert out is None and exits == []


def test_io_wait_records_do_not_count_but_hung_records_still_restart(tmp_path: Path) -> None:
    stall = tmp_path / "stall-dumps"
    stall.mkdir()
    header = f"pid: 1\nstall-class: {hang_restart.IO_WAIT_STALL_CLASS}\n"
    for i in range(hang_restart.HANG_DUMP_THRESHOLD):
        (stall / f"{_stamp(NOW - i)}-1-io{i}.txt").write_text(header + "body")
    out, exits, log = _run(tmp_path)
    assert out == "io-stall" and exits == []
    _dumps(stall, hang_restart.HANG_DUMP_THRESHOLD, pid=2)
    out, exits, _ = _run(tmp_path)
    assert out == "restart" and exits == [777]


def test_io_wait_records_below_threshold_write_no_io_stall_line(tmp_path: Path) -> None:
    stall = tmp_path / "stall-dumps"
    stall.mkdir()
    header = f"pid: 1\nstall-class: {hang_restart.IO_WAIT_STALL_CLASS}\n"
    for i in range(hang_restart.HANG_DUMP_THRESHOLD - 1):
        (stall / f"{_stamp(NOW - i)}-1-io{i}.txt").write_text(header + "body")
    out, exits, log = _run(tmp_path)
    assert out is None and exits == [] and not log.exists()


def _trigger(tmp_path, at, pid: int = 1):
    stall = tmp_path / "stall-dumps"
    _dumps(stall, hang_restart.HANG_DUMP_THRESHOLD, end=at, pid=pid)
    exits = []
    out = hang_restart.maybe_restart(stall, server_pid=pid, now=at, exit_fn=exits.append)
    return out, exits


def _log_lines(tmp_path):
    return _lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)


def test_each_consecutive_restart_waits_twice_as_long_up_to_the_cap(tmp_path: Path) -> None:
    base = hang_restart.RESTART_MIN_INTERVAL_SECS
    t = NOW
    assert _trigger(tmp_path, t)[0] == "restart"
    for n in range(1, 4):
        wait = base * 2 ** (n - 1)
        assert _trigger(tmp_path, t + wait - 1, pid=n)[0] == "suppressed", n
        t += wait
        out, exits = _trigger(tmp_path, t, pid=100 + n)
        assert out == "restart" and exits == [100 + n], n
    lines = _log_lines(tmp_path)
    assert any("action=suppressed reason=backoff" in line for line in lines)
    restarts = [line for line in lines if "action=restart" in line]
    assert [line.split("backoff_s=")[1].split()[0] for line in restarts] == ["0", "90", "180", "360"]


def test_the_backoff_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hang_restart, "RESTART_BACKOFF_CAP_SECS", 200.0)
    t = NOW
    for n in range(4):
        assert _trigger(tmp_path, t, pid=n)[0] == "restart"
        t += 200.0
    assert _log_lines(tmp_path)[-1].count("backoff_s=200") == 1
    assert _trigger(tmp_path, t - 1, pid=9)[0] == "suppressed"


def test_a_quiet_window_resets_the_chain(tmp_path: Path) -> None:
    t = NOW
    for n in range(3):
        assert _trigger(tmp_path, t, pid=n)[0] == "restart"
        t += hang_restart.RESTART_MIN_INTERVAL_SECS * 2**n
    t += hang_restart.RESTART_QUIET_WINDOW_SECS
    assert _trigger(tmp_path, t, pid=50)[0] == "restart"
    # n is 1 again: the base floor, not the grown wait, applies.
    later = t + hang_restart.RESTART_MIN_INTERVAL_SECS + 1
    assert _trigger(tmp_path, later, pid=51)[0] == "restart"
    assert "backoff_s=0 " in _log_lines(tmp_path)[-2]


def test_every_log_line_carries_backoff_s(tmp_path: Path) -> None:
    assert _trigger(tmp_path, NOW)[0] == "restart"
    assert _trigger(tmp_path, NOW + 20, pid=2)[0] == "suppressed"
    lines = _log_lines(tmp_path)
    assert len(lines) == 2 and all(" backoff_s=" in line for line in lines)
    assert "backoff_s=90 " in lines[1]


def test_decide_shares_the_log_the_holds_and_the_backoff(tmp_path: Path) -> None:
    assert hang_restart.decide(tmp_path, server_pid=5, source="client", now=NOW) == "restart"
    assert hang_restart.decide(tmp_path, server_pid=5, source="client", now=NOW + 10) == "suppressed"
    assert hang_restart.decide(tmp_path, server_pid=5, source="client", now=NOW + 91) == "restart"
    # The next wait is the doubled one, for decide and for the dump-counting path alike.
    assert _trigger(tmp_path, NOW + 91 + 100, pid=6)[0] == "suppressed"
    lines = _log_lines(tmp_path)
    assert all("source=client" in line for line in lines[:3])
    (tmp_path / breadcrumb.HANDOVER_PENDING_FILENAME).write_text(json.dumps({"expires_at": NOW + 10_000}))
    assert hang_restart.decide(tmp_path, server_pid=5, source="client", now=NOW + 1000) == "suppressed"
    assert "reason=handover-hold" in _log_lines(tmp_path)[-1]


def test_note_stall_honours_the_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    exits = []
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=7, exit_fn=exits.append)
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        out = hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=8, exit_fn=exits.append)
    assert exits == [7] and out == "suppressed"
    assert "reason=backoff" in _log_lines(tmp_path)[-1]


def test_second_trigger_inside_rate_limit_is_suppressed_without_exit(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    _run(tmp_path)
    # Fresh dumps after the restart line, still inside the rate-limit interval.
    stall = tmp_path / "stall-dumps"
    later = NOW + hang_restart.RESTART_MIN_INTERVAL_SECS / 2
    _dumps(stall, hang_restart.HANG_DUMP_THRESHOLD, end=later, pid=222)
    exits = []
    out = hang_restart.maybe_restart(stall, server_pid=888, now=later, exit_fn=exits.append)
    assert out == "suppressed" and exits == []
    lines = _lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)
    assert len(lines) == 2 and "action=suppressed reason=backoff" in lines[1]
    # A third trigger the same second adds no duplicate suppressed line.
    hang_restart.maybe_restart(stall, server_pid=888, now=later, exit_fn=exits.append)
    assert len(_lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)) == 2


def test_a_wedged_replacement_is_restarted_within_a_minute_not_held_for_minutes(tmp_path: Path) -> None:
    assert hang_restart.RESTART_MIN_INTERVAL_SECS <= 120.0
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    _run(tmp_path)
    later = NOW + hang_restart.RESTART_MIN_INTERVAL_SECS + 5
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=later, pid=44)
    exits = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=44, now=later, exit_fn=exits.append)
    assert out == "restart" and exits == [44]


def test_old_dumps_before_the_last_restart_never_retrigger(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    _run(tmp_path)
    exits = []
    later = NOW + hang_restart.RESTART_MIN_INTERVAL_SECS + 1
    out = hang_restart.maybe_restart(
        tmp_path / "stall-dumps", server_pid=5, now=later, exit_fn=exits.append, window=10_000
    )
    assert out is None and exits == []


def test_restart_allowed_again_after_the_interval(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    _run(tmp_path)
    later = NOW + hang_restart.RESTART_MIN_INTERVAL_SECS + 5
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=later, pid=9)
    exits = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=9, now=later, exit_fn=exits.append)
    assert out == "restart" and exits == [9]


def test_publish_marker_suppresses_with_a_publish_hold_line(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    (tmp_path / breadcrumb.PUBLISH_MARKER_FILENAME).write_text("not json")
    out, exits, log = _run(tmp_path)
    # The marker's mtime is real time, so judge it at real time.
    exits.clear()
    now = time.time()
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=now, pid=3)
    log.unlink(missing_ok=True)
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=1, now=now, exit_fn=exits.append)
    assert out == "suppressed" and exits == []
    (line,) = _lines(log)
    assert "action=suppressed reason=publish-hold" in line


def test_handover_pending_suppresses_and_expired_does_not(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    pending = tmp_path / breadcrumb.HANDOVER_PENDING_FILENAME
    pending.write_text(json.dumps({"expires_at": NOW + 100}))
    out, exits, log = _run(tmp_path)
    assert out == "suppressed" and exits == []
    assert "reason=handover-hold" in _lines(log)[0]

    pending.write_text(json.dumps({"expires_at": NOW - 1}))
    log.unlink()
    out, exits, _ = _run(tmp_path)
    assert out == "restart" and exits == [777]


def test_exit_fn_failure_never_raises(tmp_path: Path) -> None:
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)

    def boom(_pid):
        raise OSError("no")

    assert hang_restart.maybe_restart(tmp_path / "stall-dumps", now=NOW, exit_fn=boom) is None


def test_write_stall_record_calls_the_trigger_with_its_own_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(hang_restart, "maybe_restart", lambda d, **kw: seen.append((d, kw)))
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", None)
    record = server._write_stall_record(tmp_path / "stall-dumps", None, key="k")
    assert record is not None and record.exists()
    assert seen == [(tmp_path / "stall-dumps", {"server_pid": os.getpid()})]


def test_pool_worker_writes_its_record_and_makes_no_restart_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    exits = []
    monkeypatch.setattr(hang_restart, "maybe_restart", lambda d, **kw: seen.append(kw))
    monkeypatch.setattr(hang_restart, "note_stall", lambda d, **kw: seen.append(kw))
    monkeypatch.setattr(hang_restart, "exit_server", exits.append)
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", tmp_path / "stall-dumps")
    record = server._write_stall_record(tmp_path / "stall-dumps", None, key="k")
    server._note_stall_in_memory(tmp_path / "stall-dumps")
    assert record is not None and record.exists()
    assert seen == [] and exits == []


def test_the_server_counts_a_workers_records_and_restarts_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stall = tmp_path / "stall-dumps"
    _dumps(stall, hang_restart.HANG_DUMP_THRESHOLD, end=time.time(), pid=4242)
    exits = []
    monkeypatch.setattr(hang_restart, "exit_server", exits.append)
    monkeypatch.setattr(hang_restart, "_progress_last", None)
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", None)
    server._restart_check(stall)
    assert exits == [os.getpid()]


def test_exit_server_signals_a_verified_foreign_pid_and_exits_own_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            pid=pid,
            children=lambda **kwargs: [],
            is_running=lambda: True,
            kill=lambda: calls.append(("kill", pid)),
        ),
    )
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(("exit", code)))
    hang_restart.exit_server(os.getpid() + 1)
    hang_restart.exit_server(os.getpid())
    assert calls == [("kill", os.getpid() + 1), ("exit", 0)]


def _fresh_marks(monkeypatch) -> None:
    monkeypatch.setattr(hang_restart, "_stall_marks", {})


def test_note_stall_below_threshold_never_exits_and_touches_no_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    monkeypatch.setattr(hang_restart, "_disk_decision", lambda *a: pytest.fail("disk read below threshold"))
    exits = []
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD - 1):
        assert hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=7, exit_fn=exits.append) is None
    assert exits == []


@pytest.mark.deliberate_wall_clock(reason="hang bound: the restart must not wait on a disk leg that never returns")
def test_note_stall_exits_at_threshold_even_when_the_disk_leg_never_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    release = threading.Event()
    monkeypatch.setattr(hang_restart, "_disk_decision", lambda *a: release.wait(30))
    exits = []
    t0 = time.monotonic()
    out = None
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        out = hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=7, exit_fn=exits.append, deadline=0.2)
    release.set()
    assert out == "restart" and exits == [7]
    assert time.monotonic() - t0 < 5


@pytest.mark.deliberate_wall_clock(reason="hang bound: the unfinished-leg verdict is read after a real helper-thread deadline")
@pytest.mark.parametrize(
    ("age_secs", "expected", "expected_exits"),
    [(1.0, "suppressed", []), (hang_restart.IO_SATURATED_MAX_DEFER_SECS + 1, "restart", [7])],
)
def test_an_unfinished_leg_suppresses_inside_the_defer_bound_and_restarts_past_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age_secs: float, expected: str, expected_exits: list
) -> None:
    _fresh_marks(monkeypatch)
    release = threading.Event()
    monkeypatch.setattr(hang_restart, "_disk_decision", lambda *a: release.wait(30))
    stall = tmp_path / "stall-dumps"
    monkeypatch.setattr(hang_restart, "_first_suppress", {str(stall): time.monotonic() - age_secs})
    exits = []
    out = None
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        out = hang_restart.note_stall(stall, server_pid=7, exit_fn=exits.append, deadline=0.2)
    release.set()
    assert out == expected and exits == expected_exits


def test_a_finished_suppression_stamps_the_first_suppress_mark_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    monkeypatch.setattr(hang_restart, "_disk_decision", lambda *a: "suppressed")
    stall = tmp_path / "stall-dumps"
    exits = []
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        hang_restart.note_stall(stall, server_pid=7, exit_fn=exits.append)
    first = hang_restart._first_suppress[str(stall)]
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        hang_restart.note_stall(stall, server_pid=7, exit_fn=exits.append)
    assert exits == [] and hang_restart._first_suppress[str(stall)] == first


def test_note_stall_honours_a_publish_hold_and_logs_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    (tmp_path / breadcrumb.PUBLISH_MARKER_FILENAME).write_text("not json")
    exits = []
    out = None
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        out = hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=7, exit_fn=exits.append)
    assert out == "suppressed" and exits == []
    assert "action=suppressed reason=publish-hold" in _lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)[0]


def test_note_stall_logs_a_restart_line_when_the_disk_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    exits = []
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=7, exit_fn=exits.append)
    assert exits == [7]
    assert "pid=7 action=restart" in _lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)[0]


def test_accept_stall_watcher_counts_before_it_touches_the_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(hang_restart, "note_stall", lambda d, **kw: seen.append(d))
    blocked = threading.Event()

    class _Claim:
        def exists(self) -> bool:
            assert seen, "the stall was not counted before the claim stat"
            blocked.set()
            return True

    disarm = server._arm_accept_stall(tmp_path / "stall-dumps", 0.05, _Claim(), "k", ["submit"])
    assert blocked.wait(5)
    disarm()
    assert seen == [tmp_path / "stall-dumps"]


def test_a_replacement_survives_its_own_cold_start_import_stalls(tmp_path: Path) -> None:
    """The 2026-11-11 loop: a fresh server's workers stall importing under the backlog, 8 stalls
    land within ~15s, and a 20s rate limit let it exit before it warmed."""
    assert hang_restart.RESTART_MIN_INTERVAL_SECS >= 60.0
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD)
    _run(tmp_path)
    later = NOW + 20
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=later, pid=55)
    exits = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=55, now=later, exit_fn=exits.append)
    assert out == "suppressed" and exits == []


PEER_PID = 4_000_001


def _sampled_dumps(stall_dir, n, *, top_pid: int, mbps: float = 55.0, end=NOW) -> None:
    stall_dir.mkdir(parents=True, exist_ok=True)
    body = (
        "stall-class: hung\nbox-sample: ok window-s=2.000\n"
        f"box-io-read-top5: robocopy.exe pid={top_pid} {mbps:.2f}MB/s | other pid=1 0.10MB/s\n"
        "box-msmpeng-cpu-pct: absent\n--- threads ---\nbody\n"
    )
    for i in range(n):
        (stall_dir / f"{_stamp(end - i)}-111-s{i}.txt").write_text(body)


def test_a_peer_saturating_the_box_io_suppresses_the_restart_and_logs_why(tmp_path: Path) -> None:
    _sampled_dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, top_pid=PEER_PID)
    out, exits, log = _run(tmp_path)
    assert out == "suppressed" and exits == []
    (line,) = _lines(log)
    assert "action=suppressed reason=io-saturated-by-peer" in line


def test_the_engines_own_reader_or_a_quiet_box_still_restarts(tmp_path: Path) -> None:
    stall = tmp_path / "stall-dumps"
    _sampled_dumps(stall, hang_restart.HANG_DUMP_THRESHOLD, top_pid=777)
    out, exits, _ = _run(tmp_path)
    assert out == "restart" and exits == [777]
    quiet = tmp_path / "quiet"
    _sampled_dumps(quiet / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, top_pid=PEER_PID, mbps=0.5)
    out, exits, _ = _run(quiet)
    assert out == "restart" and exits == [777]


def test_a_saturated_box_defers_the_restart_only_up_to_the_bound(tmp_path: Path) -> None:
    _sampled_dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, top_pid=PEER_PID)
    began = NOW - hang_restart.IO_SATURATED_MAX_DEFER_SECS - 5
    stamp = time.strftime(hang_restart._LINE_STAMP_FMT, time.gmtime(began))
    log = tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME
    log.write_text(
        f"{stamp} pid=777 action=suppressed reason=io-saturated-by-peer count=8 window_s=60 backoff_s=0 dumps=\n"
    )
    out, exits, _ = _run(tmp_path)
    assert out == "restart" and exits == [777]


def test_note_stall_is_suppressed_while_a_peer_saturates_the_box_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_marks(monkeypatch)
    _sampled_dumps(tmp_path / "stall-dumps", 1, top_pid=PEER_PID, end=time.time())
    exits = []
    out = None
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        out = hang_restart.note_stall(tmp_path / "stall-dumps", server_pid=7, exit_fn=exits.append)
    assert out == "suppressed" and exits == []
    assert "reason=io-saturated-by-peer" in _lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)[0]


def _peers_serving(monkeypatch: pytest.MonkeyPatch, replacer) -> None:
    monkeypatch.setattr(hang_restart, "_progress_last", time.monotonic())
    monkeypatch.setattr(hang_restart, "_progress_excuses", lambda *a, **k: False)
    monkeypatch.setattr(hang_restart, "_worker_replacer", replacer)


def test_a_held_worker_is_replaced_in_place_before_any_whole_engine_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    _peers_serving(monkeypatch, lambda: calls.append(1) or True)
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=time.time())
    exits = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=777, exit_fn=exits.append)
    assert out == "suppressed" and exits == [] and calls == [1]
    assert "reason=worker-replaced" in _lines(tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME)[0]


def test_a_replacement_that_retires_nothing_falls_through_to_the_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _peers_serving(monkeypatch, lambda: False)
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=time.time())
    exits = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=777, exit_fn=exits.append)
    assert out == "restart" and exits == [777]


def test_no_peer_serving_means_no_replacement_attempt_and_the_restart_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hang_restart, "_progress_last", None)
    monkeypatch.setattr(hang_restart, "_worker_replacer", lambda: pytest.fail("replaced with no peer serving"))
    _dumps(tmp_path / "stall-dumps", hang_restart.HANG_DUMP_THRESHOLD, end=time.time())
    exits = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=777, exit_fn=exits.append)
    assert out == "restart" and exits == [777]


def test_stall_watchers_hold_no_lazy_hang_restart_import() -> None:
    """A lazy import in a stall watcher blocks on the importlib module lock when the server is
    imported-from-cold; the watchers must reach hang_restart through a module-level binding."""
    import inspect

    for fn in (server._write_stall_record, server._note_stall_in_memory):
        assert "import hang_restart" not in inspect.getsource(fn)
    assert server.hang_restart is hang_restart
