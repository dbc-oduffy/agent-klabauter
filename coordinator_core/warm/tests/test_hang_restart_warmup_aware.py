"""The hang watchdog does not recycle a warming server, excuses the idle tick's own stalls, and backs off."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, hang_restart

pytestmark = pytest.mark.complete

T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(hang_restart, "_progress_last", None)
    monkeypatch.setattr(hang_restart, "_health_last", None)
    monkeypatch.setattr(hang_restart, "_stall_marks", {})
    monkeypatch.setattr(hang_restart, "_first_suppress", {})
    monkeypatch.setattr(hang_restart, "_progress_excused_since", {})
    monkeypatch.setattr(hang_restart, "_idle_excused_since", {})


def _stamp(at: float) -> str:
    return time.strftime(hang_restart._LINE_STAMP_FMT, time.gmtime(at))


def _boot(svc: Path, pid: int, at: float) -> None:
    (svc / breadcrumb.BREADCRUMB_FILENAME).write_text(
        json.dumps({"pid": pid, "started_at": _stamp(at)}), encoding="utf-8"
    )


def _log(svc: Path) -> str:
    path = svc / hang_restart.HANG_RESTART_LOG_FILENAME
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _seed_restart(svc: Path, pid: int, at: float) -> None:
    with open(svc / hang_restart.HANG_RESTART_LOG_FILENAME, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{_stamp(at)} pid={pid} action=restart count=18 window_s=60 backoff_s=0 dumps=\n")


def test_decide_suppresses_a_server_inside_its_warmup_window(tmp_path: Path) -> None:
    _boot(tmp_path, 200, T0)
    verdict = hang_restart.decide(tmp_path, server_pid=200, source="t", now=T0 + hang_restart.WARMUP_GRACE_SECS - 1)
    assert verdict == "suppressed"
    assert "reason=warming" in _log(tmp_path)


def test_decide_restarts_a_server_past_its_warmup_window(tmp_path: Path) -> None:
    _boot(tmp_path, 200, T0)
    verdict = hang_restart.decide(tmp_path, server_pid=200, source="t", now=T0 + hang_restart.WARMUP_GRACE_SECS + 1)
    assert verdict == "restart"
    assert "warming" not in _log(tmp_path)


def test_another_pids_breadcrumb_grants_no_grace(tmp_path: Path) -> None:
    _boot(tmp_path, 100, T0)
    assert hang_restart.decide(tmp_path, server_pid=200, source="t", now=T0 + 5) == "restart"


def test_a_restart_whose_successor_reproduces_the_condition_owes_a_longer_backoff(tmp_path: Path) -> None:
    base = hang_restart.RESTART_MIN_INTERVAL_SECS
    _seed_restart(tmp_path, 100, T0)
    _seed_restart(tmp_path, 200, T0 + base + 1)
    now = T0 + base + 1 + base + 1
    assert hang_restart.decide(tmp_path, server_pid=300, source="t", now=now) == "suppressed"
    assert "reason=backoff" in _log(tmp_path)
    later = T0 + base + 1 + 2 * base + 1
    assert hang_restart.decide(tmp_path, server_pid=300, source="t", now=later) == "restart"


def _park_idle_tick(release: threading.Event, entered: threading.Event) -> threading.Thread:
    ns: dict = {"__file__": "server.py"}
    exec(
        compile(
            "def _idle_tick(entered, release):\n    entered.set()\n    release.wait(10)\n",
            str(Path("warm") / "server.py"),
            "exec",
        ),
        ns,
    )
    thread = threading.Thread(target=ns["_idle_tick"], args=(entered, release), daemon=True)
    thread.start()
    assert entered.wait(5)
    return thread


def test_stalls_during_the_idle_tick_never_reach_a_restart(tmp_path: Path) -> None:
    release, entered = threading.Event(), threading.Event()
    thread = _park_idle_tick(release, entered)
    try:
        exits: list = []
        verdicts = [
            hang_restart.note_stall(tmp_path / "stalls", server_pid=999, exit_fn=exits.append, threshold=3)
            for _ in range(12)
        ]
    finally:
        release.set()
        thread.join(5)
    assert exits == []
    assert set(verdicts) == {"suppressed"}


def test_the_same_stalls_without_an_idle_tick_restart(tmp_path: Path) -> None:
    exits: list = []
    verdicts = [
        hang_restart.note_stall(tmp_path / "stalls", server_pid=999, exit_fn=exits.append, threshold=3)
        for _ in range(3)
    ]
    assert verdicts[-1] == "restart"
    assert exits == [999]


def test_an_idle_tick_that_never_ends_stops_excusing_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, entered = threading.Event(), threading.Event()
    thread = _park_idle_tick(release, entered)
    clock = {"t": 1000.0}
    monkeypatch.setattr(hang_restart.time, "monotonic", lambda: clock["t"])
    try:
        exits: list = []
        verdicts = []
        for _ in range(4):
            verdicts.append(
                hang_restart.note_stall(tmp_path / "stalls", server_pid=999, exit_fn=exits.append, threshold=1)
            )
            clock["t"] += 50.0
    finally:
        release.set()
        thread.join(5)
    assert verdicts[:3] == ["suppressed"] * 3
    assert verdicts[3] == "restart"
    assert exits == [999]


def test_maybe_restart_excuses_disk_stalls_while_the_idle_tick_runs(tmp_path: Path) -> None:
    stall_dir = tmp_path / "stalls"
    stall_dir.mkdir()
    for i in range(8):
        (stall_dir / f"{time.strftime(hang_restart._STAMP_FMT, time.gmtime(T0 + i))}-1-k{i}.txt").write_text(
            "leg: x\n--- threads ---\n", encoding="utf-8"
        )
    release, entered = threading.Event(), threading.Event()
    thread = _park_idle_tick(release, entered)
    exits: list = []
    try:
        verdict = hang_restart.maybe_restart(stall_dir, server_pid=999, now=T0 + 10, exit_fn=exits.append)
    finally:
        release.set()
        thread.join(5)
    assert verdict == "suppressed"
    assert exits == []
    assert "reason=idle-tick" in _log(tmp_path)
    again = hang_restart.maybe_restart(stall_dir, server_pid=999, now=T0 + 20, exit_fn=exits.append)
    assert again == "restart"
    assert exits == [999]


def test_the_idle_tick_excuse_names_a_function_the_server_defines() -> None:
    import inspect

    from coordinator_core.warm import server

    owner = next(
        cls for cls in vars(server).values() if inspect.isclass(cls) and hang_restart._IDLE_TICK_FUNC in vars(cls)
    )
    assert inspect.getsourcefile(owner).endswith("server.py")
