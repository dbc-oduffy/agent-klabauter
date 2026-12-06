"""A stalled successor is shielded by the restart backoff: no storm of recycles.

Drives `decide` with a fake clock against a `tmp_path` runtime dir.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.warm import hang_restart

pytestmark = pytest.mark.complete

T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(hang_restart, "_progress_last", None)
    monkeypatch.setattr(hang_restart, "_health_last", None)
    monkeypatch.setattr(hang_restart.os, "getpid", lambda: 200)


def _seed_restart(svc: Path, pid: int, at: float = T0) -> None:
    stamp = time.strftime(hang_restart._LINE_STAMP_FMT, time.gmtime(at))
    with open(svc / hang_restart.HANG_RESTART_LOG_FILENAME, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{stamp} pid={pid} action=restart count=3 window_s=10 backoff_s=0 dumps=\n")


def _log(svc: Path) -> str:
    return (svc / hang_restart.HANG_RESTART_LOG_FILENAME).read_text(encoding="utf-8")


def test_stalled_successor_is_suppressed_inside_backoff(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100)
    verdict = hang_restart.decide(tmp_path, server_pid=200, source="t", now=T0 + 5)
    assert verdict == "suppressed"
    assert "reason=backoff" in _log(tmp_path)
    assert "stalled-successor" not in _log(tmp_path)


def test_stalled_successor_restart_after_backoff_is_labelled(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100)
    after = T0 + hang_restart.RESTART_MIN_INTERVAL_SECS + 1
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=after) == "restart"
    assert "pid=200 action=restart reason=stalled-successor" in _log(tmp_path)


def test_successor_that_answered_health_is_not_labelled_stalled(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100)
    hang_restart.note_health_answered()
    after = T0 + hang_restart.RESTART_MIN_INTERVAL_SECS + 1
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=after) == "restart"
    assert "stalled-successor" not in _log(tmp_path)


def _restart_epochs(svc: Path) -> list[int]:
    return [
        hang_restart._line_epoch(line)
        for line in _log(svc).splitlines()
        if " action=restart " in line + " "
    ]


def test_seven_stalled_successor_attempts_never_exceed_the_cap_per_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hang_restart, "RESTART_MIN_INTERVAL_SECS", 10.0)
    _seed_restart(tmp_path, 100, T0)
    now = T0
    verdicts = []
    for i in range(7):
        now += 11 * 2**i if i < 4 else 11
        verdicts.append(hang_restart.decide(tmp_path, server_pid=200, source="t", now=now))
    epochs = _restart_epochs(tmp_path)
    for start in epochs:
        in_window = [e for e in epochs if start <= e < start + hang_restart.RESTART_CAP_WINDOW_SECS]
        assert len(in_window) <= hang_restart.RESTART_CAP_PER_WINDOW
    assert f"reason={hang_restart.RESTART_CAP_REASON}" in _log(tmp_path)
    assert "suppressed" in verdicts


def test_backoff_owed_grows_with_each_restart(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100, T0)
    now = T0 + 91
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=now) == "restart"
    now += 100
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=now) == "suppressed"
    owed = [float(line.split("backoff_s=")[1].split()[0]) for line in _log(tmp_path).splitlines()]
    assert owed[-1] > owed[0]


def test_cap_suppresses_even_after_backoff_expired(tmp_path: Path) -> None:
    for i in range(hang_restart.RESTART_CAP_PER_WINDOW):
        _seed_restart(tmp_path, 100 + i, T0 + i * 10)
    now = T0 + 500
    log_before = _log(tmp_path)
    assert hang_restart.RESTART_CAP_WINDOW_SECS > now - T0
    verdict = hang_restart.decide(tmp_path, server_pid=999, source="t", now=now)
    assert verdict == "suppressed"
    assert f"reason={hang_restart.RESTART_CAP_REASON}" in _log(tmp_path)[len(log_before):]


def test_same_pid_still_backs_off(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100)
    assert hang_restart.decide(tmp_path, server_pid=100, source="t", now=T0 + 5) == "suppressed"
    assert "reason=backoff" in _log(tmp_path)


def test_successor_that_progressed_still_backs_off(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100)
    hang_restart.note_progress()
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=T0 + 5) == "suppressed"
    assert "reason=backoff" in _log(tmp_path)


def test_hold_still_shields_a_stalled_successor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_restart(tmp_path, 100)
    monkeypatch.setattr(hang_restart, "_hold_reason", lambda svc, now: "publish-hold")
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=T0 + 5) == "suppressed"
    assert "reason=publish-hold" in _log(tmp_path)


def test_eager_import_stops_at_the_deadline_and_imports_all_without_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.hooks as hooks

    imported: list[str] = []
    monkeypatch.setattr(hooks.importlib, "import_module", lambda name: imported.append(name))

    hooks._eager_import_all(deadline=time.monotonic() - 1.0)
    assert imported == []

    hooks._eager_import_all()
    assert imported == hooks._EAGER_HOOK_MODULES


def test_foreign_pid_is_not_judged_by_this_process_progress(tmp_path: Path) -> None:
    _seed_restart(tmp_path, 100)
    assert hang_restart.decide(tmp_path, server_pid=300, source="t", now=T0 + 5) == "suppressed"
    assert "reason=backoff" in _log(tmp_path)
