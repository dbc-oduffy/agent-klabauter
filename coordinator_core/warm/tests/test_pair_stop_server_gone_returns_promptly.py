"""warm-engine-stop with its server already gone returns promptly: a dead recorded server pid has
nothing to hand over from, so the default restart entry stops the leftovers and falls through cold
instead of booting a successor twice under the 60s budget."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, pair_stop

_ENTRY = b"sha:installed\n"
_PROMPT_SECS = 5.0


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@pytest.fixture
def gone_server_root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    root = tmp_path / "engine-root"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(_ENTRY)
    (root / "coordinator_core" / "_engine_source_head").write_bytes(_ENTRY)
    stale_pipe = tmp_path / "stale.sock"
    stale_pipe.write_text("", encoding="utf-8")
    breadcrumb.write_breadcrumb(
        pipe=str(stale_pipe),
        pid=_dead_pid(),
        stable_pid_start_epoch=1,
        engine_sha="installed",
        engine_root=root,
    )
    return root


def _boom(*_a, **_k):
    raise AssertionError("no successor is booted when the recorded server is already gone")


@pytest.mark.deliberate_wall_clock(reason="the server is gone; the stop must not wait for it")
def test_a_gone_server_falls_through_cold_without_booting_a_successor(gone_server_root, monkeypatch) -> None:
    survivor = pair_stop.PairProcess(pid=999999, role=pair_stop.ROLE_SUPERVISOR, cmdline="")
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda *_a, **_k: [survivor])
    stops: list = []
    monkeypatch.setattr(
        pair_stop,
        "stop_warm_pair",
        lambda root, **_k: stops.append(Path(root)) or pair_stop.PairStopResult(stopped=(survivor,), survivors=()),
    )

    started = time.monotonic()
    result = pair_stop.restart_warm_pair(gone_server_root, start_successor=_boom)

    assert result.outcome == pair_stop.RESTART_COLD_FALLTHROUGH and result.ok()
    assert stops == [gone_server_root]
    assert time.monotonic() - started < _PROMPT_SECS


def test_a_gone_server_whose_leftovers_survive_the_stop_is_not_ok(gone_server_root, monkeypatch) -> None:
    survivor = pair_stop.PairProcess(pid=999999, role=pair_stop.ROLE_SUPERVISOR, cmdline="")
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda *_a, **_k: [survivor])
    monkeypatch.setattr(
        pair_stop,
        "stop_warm_pair",
        lambda *_a, **_k: pair_stop.PairStopResult(stopped=(), survivors=(survivor,)),
    )

    result = pair_stop.restart_warm_pair(gone_server_root, start_successor=_boom)

    assert result.outcome == pair_stop.RESTART_NOT_ANSWERING and not result.ok()


def test_a_live_server_still_takes_the_make_before_break_handover(gone_server_root, monkeypatch) -> None:
    server = pair_stop.PairProcess(pid=999999, role=pair_stop.ROLE_SERVER, cmdline="")
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda *_a, **_k: [server])
    calls: list = []

    def _start(root, **kw) -> bool:
        calls.append(kw["late_budget_secs"])
        return False

    monkeypatch.setattr(
        pair_stop, "stop_warm_pair", lambda *_a, **_k: pair_stop.PairStopResult(stopped=(), survivors=())
    )

    pair_stop.restart_warm_pair(gone_server_root, start_successor=_start)

    assert calls == [pair_stop.SUCCESSOR_RETRY_BUDGET_SECS]


@pytest.mark.deliberate_wall_clock(reason="the server is dead; the stop must not wait for it")
def test_the_plain_stop_with_a_dead_server_and_a_stale_pipe_returns_promptly(gone_server_root) -> None:
    started = time.monotonic()
    result = pair_stop.stop_warm_pair(gone_server_root)

    assert result.ok()
    assert time.monotonic() - started < _PROMPT_SECS
