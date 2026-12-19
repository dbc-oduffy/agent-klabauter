"""unlanded_ask._tick over many unresolved asks: one registry snapshot, one baton scan, no re-work, a bounded budget."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask
from coordinator_core.session import harness_registry, liveness

pytestmark = pytest.mark.complete

ASKS = 200


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(epoch: float, tail: str) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + tail


def _asks(root: Path, now: float, *, halted: bool) -> list:
    ids = []
    for i in range(ASKS):
        run_id = f"ask-{_stamp(now - 7200 - i, f'{i:06x}')}"
        sizing = f"state/sizings/2026-11/2026-11-30-missing-{i:06x}.yaml"
        rd = root / "state" / "warp" / run_id
        rd.mkdir(parents=True)
        stage = {
            "stage": "minted", "last_activity_at": _iso(now - 7200), "started_at": _iso(now - 7260),
            "session_id": f"sess-{i}", "submitter_session_id": f"sess-{i}",
        }
        (rd / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
        (rd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
        if halted:
            from coordinator_core.group_em import box_registry

            (rd / "halted.json").write_text(
                json.dumps({"sizing_rel": sizing, "halt_kind": "x", "writer_box": box_registry.ensure_identity()}), encoding="utf-8"
            )
        ids.append(run_id)
    return ids


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="delivered"))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    monkeypatch.setattr(unlanded_ask, "EVAL_BUDGET", 10_000)
    monkeypatch.setattr(unlanded_ask, "SCAN_BUDGET", 10_000)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache_at", None)
    unlanded_ask.reset()
    return root


def test_the_registry_snapshot_is_taken_once_across_asks_and_ticks(repo, monkeypatch) -> None:
    now = time.time()
    _asks(repo, now, halted=False)
    snapshots: list = []
    monkeypatch.setattr(harness_registry, "snapshot", lambda: snapshots.append(1) or {})

    unlanded_ask.tick(repo, now)
    assert len(snapshots) == 1

    unlanded_ask.tick(repo, now + unlanded_ask.TICK_INTERVAL_S + 1)
    assert len(snapshots) == 1


def test_the_snapshot_ttl_is_the_default_outside_a_sweep(monkeypatch) -> None:
    snapshots: list = []
    monkeypatch.setattr(harness_registry, "snapshot", lambda: snapshots.append(1) or {})
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache_at", None)
    liveness._cached_registry_lookup("a")
    with liveness.registry_snapshot_ttl(90.0):
        liveness._cached_registry_lookup("b")
    assert len(snapshots) == 1
    monkeypatch.setattr(liveness, "_registry_snapshot_cache_at", time.monotonic() - 10.0)
    liveness._cached_registry_lookup("c")
    assert len(snapshots) == 2


def test_a_host_gone_witness_is_never_answered_from_the_cache(monkeypatch) -> None:
    from coordinator_core.session import host_session_registry
    from coordinator_core.warm import live_runs

    live_row = SimpleNamespace(pid=1, start_epoch=1)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache_at", None)
    monkeypatch.setattr(harness_registry, "snapshot", lambda: {"sess-x": live_row})
    monkeypatch.setattr(liveness.core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(liveness.core, "session_dir", lambda sid, cwd: None)
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid: True)
    with liveness.registry_snapshot_ttl(90.0):
        liveness._cached_registry_lookup("sess-x")
        assert live_runs._owner_live("sess-x") is False
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid: False)
    with liveness.registry_snapshot_ttl(90.0):
        assert live_runs._owner_live("sess-x") is True


def test_the_baton_index_is_scanned_once_per_tick(repo, monkeypatch) -> None:
    from coordinator_core import baton_index

    monkeypatch.setattr(unlanded_ask, "TICK_CPU_BUDGET_S", 60.0)
    now = time.time()
    _asks(repo, now, halted=True)
    loads: list = []
    real = baton_index.load
    monkeypatch.setattr(baton_index, "load", lambda root: loads.append(1) or real(root))

    unlanded_ask.tick(repo, now)

    assert len(next(iter(unlanded_ask._repos.values())).notified) == ASKS
    assert len(loads) == 1


def test_a_run_holding_a_no_refire_notice_is_not_evaluated_again(repo, monkeypatch) -> None:
    monkeypatch.setattr(unlanded_ask, "TICK_CPU_BUDGET_S", 60.0)
    now = time.time()
    _asks(repo, now, halted=True)
    unlanded_ask.tick(repo, now)
    evaluated: list = []
    real = unlanded_ask._fresh_stop
    monkeypatch.setattr(unlanded_ask, "_fresh_stop", lambda *a: evaluated.append(a[1]) or real(*a))

    unlanded_ask.tick(repo, now + unlanded_ask.TICK_INTERVAL_S + 1)

    assert evaluated == []


def test_the_tick_stops_at_its_process_time_budget_and_resumes_next_tick(repo, monkeypatch) -> None:
    now = time.time()
    ids = _asks(repo, now, halted=False)
    clock = {"t": 0.0}

    def cpu() -> float:
        clock["t"] += 0.5
        return clock["t"]

    monkeypatch.setattr(unlanded_ask, "_cpu_clock", cpu)
    monkeypatch.setattr(unlanded_ask, "TICK_CPU_BUDGET_S", 2.0)
    monkeypatch.setattr(liveness, "session_live", lambda *a, **k: False)
    seen: list = []
    real = unlanded_ask._fresh_stop
    monkeypatch.setattr(unlanded_ask, "_fresh_stop", lambda *a: seen.append(a[1]) or real(*a))

    unlanded_ask.tick(repo, now)
    first = list(seen)
    assert 0 < len(first) < ASKS

    unlanded_ask.tick(repo, now + unlanded_ask.TICK_INTERVAL_S + 1)
    second = seen[len(first):]
    assert second and second[0] not in first
    assert set(first).isdisjoint(second)
    assert set(first) | set(second) <= set(ids)


def test_the_tick_cpu_budget_leaves_the_warm_engine_gil_to_ops() -> None:
    assert unlanded_ask.TICK_CPU_BUDGET_S <= 0.25


def test_the_wake_pass_stops_at_its_process_time_budget_and_sends_the_rest_next_tick(repo, monkeypatch) -> None:
    from coordinator_core.agent_pipe import bridge

    now = time.time()
    _asks(repo, now, halted=True)
    clock = {"t": 0.0}
    routed: list = []

    def route(msg):
        clock["t"] += 1.0
        routed.append(msg)
        return SimpleNamespace(status="delivered")

    monkeypatch.setattr(bridge, "route", route)
    monkeypatch.setattr(unlanded_ask, "_cpu_clock", lambda: clock["t"])
    monkeypatch.setattr(unlanded_ask, "TICK_CPU_BUDGET_S", 2.0)

    unlanded_ask.tick(repo, now)
    first = len(routed)
    assert 0 < first <= 2 < unlanded_ask.WAKES_PER_TICK

    unlanded_ask.tick(repo, now + unlanded_ask.TICK_INTERVAL_S + 1)
    assert len(routed) > first
