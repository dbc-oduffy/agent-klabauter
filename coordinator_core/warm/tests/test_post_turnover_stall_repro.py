"""Red repro: a chain of stalled successors is recycled one after another with nothing bounding it.

Drives `hang_restart.decide` with a fake clock against a `tmp_path` runtime dir, one server pid
per recycle, none of which ever completes an op (a cold pool still importing).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.warm import hang_restart

pytestmark = pytest.mark.complete

T0 = 1_800_000_000.0
STORM_WINDOW_SECS = 120.0
RECYCLES_ALLOWED_IN_WINDOW = 3


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(hang_restart, "_progress_last", None)


def _seed_restart(svc: Path, pid: int) -> None:
    stamp = time.strftime(hang_restart._LINE_STAMP_FMT, time.gmtime(T0))
    (svc / hang_restart.HANG_RESTART_LOG_FILENAME).write_text(
        f"{stamp} pid={pid} action=restart count=3 window_s=10 backoff_s=0 dumps=\n", encoding="utf-8"
    )


def _recycle_chain(svc: Path, monkeypatch: pytest.MonkeyPatch, successors: int, step_secs: float) -> list:
    """Verdicts for `successors` consecutive server pids, each asking for a restart `step_secs` after the last."""
    _seed_restart(svc, 100)
    verdicts = []
    for i in range(1, successors + 1):
        pid = 100 + i
        monkeypatch.setattr(hang_restart.os, "getpid", lambda pid=pid: pid)
        verdicts.append(hang_restart.decide(svc, server_pid=pid, source="t", now=T0 + step_secs * i))
    return verdicts


def test_stalled_successor_chain_is_bounded_inside_the_storm_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdicts = _recycle_chain(tmp_path, monkeypatch, successors=7, step_secs=15.0)
    recycles = verdicts.count("restart")
    assert recycles <= RECYCLES_ALLOWED_IN_WINDOW, (
        f"{recycles} of {len(verdicts)} stalled successors were recycled inside {STORM_WINDOW_SECS:g}s "
        f"(hang_restart._gate returns stalled-successor and _record_decision restarts it, with no cap): "
        f"{verdicts}"
    )


def test_a_recycle_after_the_storm_window_is_still_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_restart(tmp_path, 100)
    monkeypatch.setattr(hang_restart.os, "getpid", lambda: 101)
    verdict = hang_restart.decide(
        tmp_path, server_pid=101, source="t", now=T0 + hang_restart.RESTART_BACKOFF_CAP_SECS + 1.0
    )
    assert verdict == "restart"
