"""One warm idle tick reads each host-session-registry row file at most once."""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import completion, fire
from coordinator_core.session import host_session_registry
from coordinator_core.warm import breadcrumb, idle, lifecycle, server

_REAL_COMPLETION_ON_IDLE_TICK = completion.on_idle_tick
_PROVIDER_BY_INDEX = ("codex", "agy", "grok", "vibe", "muse")
_ROW_COUNT = 5
_MARKER_COUNT = 3
_CLIENT_SID = "00000000-0000-4000-8000-0000000000{:02d}"


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


def _row(sid: str, provider: str, *, ended: bool) -> dict:
    row = {
        "schema_version": 1,
        "provider": provider,
        "session_id": sid,
        "pid": 4242,
        "start_epoch": 1_700_000_000.0,
        "cwd": str(Path(os.path.abspath(os.sep)) / "work"),
    }
    if ended:
        row["ended_at"] = time.time()
    return row


def _write_rows(home: Path, *, ended: bool) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for index in range(_ROW_COUNT):
        provider = _PROVIDER_BY_INDEX[index]
        sid = _CLIENT_SID.format(index + 1)
        folder = home / "host-sessions" / provider
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{sid}.json"
        path.write_text(json.dumps(_row(sid, provider, ended=ended)), encoding="utf-8")
        paths[sid] = path
    return paths


def _write_markers(settings: Path, rows: dict[str, Path]) -> None:
    runs = settings / "ceremony-runs"
    pending = runs / "pending-notifications"
    pending.mkdir(parents=True)
    for index, sid in enumerate(list(rows)[:_MARKER_COUNT]):
        run_dir = runs / f"{index:032x}"
        run_dir.mkdir()
        (run_dir / "result.json").write_text(json.dumps({"state": "done"}), encoding="utf-8")
        (pending / f"{run_dir.name}.json").write_text(
            json.dumps({"run_dir": str(run_dir), "target": sid}), encoding="utf-8"
        )


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "settings"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _count_row_reads(monkeypatch: pytest.MonkeyPatch, row_paths) -> Counter:
    watched = {str(p) for p in row_paths}
    reads: Counter = Counter()
    real = Path.read_text

    def counting(self, *args, **kwargs):
        if str(self) in watched:
            reads[str(self)] += 1
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    return reads


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coordinator_core import session_ceremonies

    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [])
    monkeypatch.setattr(server._ServerContext, "_land_resume_tick", lambda self: False)
    monkeypatch.setattr(completion, "on_idle_tick", lambda repos: False)
    monkeypatch.setattr(session_ceremonies, "_pending_scan", None)
    monkeypatch.setattr(session_ceremonies, "_pending_active", {})
    push_cadence = server._push_cadence()
    monkeypatch.setattr(push_cadence, "registry_sweep_repos", lambda repos: repos)
    monkeypatch.setattr(push_cadence, "on_idle_tick", lambda **kwargs: None)
    monkeypatch.setattr(server.telemetry, "record_worker_pool_depth", lambda **kwargs: None)
    monkeypatch.setattr(server.telemetry, "flush_requests", lambda *a, **k: None)
    import importlib

    for name in (
        "coordinator_core.cartography.atlas_catchup",
        "coordinator_core.ops.dispatch_emit.staged_stall",
        "coordinator_core.ops.dispatch_emit.stranded_wait",
        "coordinator_core.ops.dispatch_emit.pending_oracle",
        "coordinator_core.git.maintenance_tick",
    ):
        monkeypatch.setattr(importlib.import_module(name), "on_idle_tick", lambda *a, **k: False)
    yield server._ServerContext(
        name="pipe-reads", sid="sid-reads", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


@pytest.fixture
def real_completion(ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    registry = tmp_path / "workflow-fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    monkeypatch.setattr(completion, "on_idle_tick", _REAL_COMPLETION_ON_IDLE_TICK)
    monkeypatch.setattr(completion, "_scans", {})
    monkeypatch.setattr(completion, "_scan_stamps", {})
    monkeypatch.setattr(completion, "_active", {})
    monkeypatch.setattr(completion, "_repo_cursor", 0)
    monkeypatch.setattr(completion, "_next_tick", 0.0)
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [tmp_path / "repo"])
    return registry


def test_idle_tick_registry_opens_each_row_file_at_most_once(
    ctx, settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _write_rows(settings, ended=True)
    _write_markers(settings, rows)
    reads = _count_row_reads(monkeypatch, rows.values())

    ctx._idle_tick()

    per_row = {Path(p).stem: reads.get(p, 0) for p in map(str, rows.values())}
    assert max(per_row.values()) <= 1, f"opens per row file in one tick: {per_row}"


def test_idle_tick_registry_with_real_completion_opens_each_row_file_at_most_once(
    ctx, real_completion: Path, settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _write_rows(settings, ended=True)
    _write_markers(settings, rows)
    sid = next(iter(rows))
    (real_completion / "fire-exited.json").write_text(
        json.dumps({"state": "exited", "notify_to": sid}), encoding="utf-8"
    )
    reads = _count_row_reads(monkeypatch, rows.values())

    ctx._idle_tick()

    per_row = {Path(p).stem: reads.get(p, 0) for p in map(str, rows.values())}
    assert max(per_row.values()) <= 1, f"opens per row file in one tick: {per_row}"
    assert per_row[sid] >= 1, f"the exited record's recipient row was never consulted: {per_row}"


def test_registry_write_through_inside_a_tick_scope(settings: Path) -> None:
    rows = _write_rows(settings, ended=False)
    sid = next(iter(rows))

    with host_session_registry.tick_scope():
        assert host_session_registry.is_ended(sid) is False
        with host_session_registry.tick_scope():
            assert host_session_registry.is_ended(sid) is False
            host_session_registry.unregister(sid)
        assert host_session_registry.is_ended(sid) is True
    assert host_session_registry.is_ended(sid) is True


def test_registry_scope_holds_no_cache_across_ticks(settings: Path) -> None:
    rows = _write_rows(settings, ended=False)
    sid, path = next(iter(rows.items()))

    with host_session_registry.tick_scope():
        assert host_session_registry.is_ended(sid) is False
    path.write_text(json.dumps(_row(sid, "codex", ended=True)), encoding="utf-8")
    with host_session_registry.tick_scope():
        assert host_session_registry.is_ended(sid) is True


def test_registry_scope_memoises_one_read_per_file(settings: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _write_rows(settings, ended=True)
    reads = _count_row_reads(monkeypatch, rows.values())
    sid = next(iter(rows))

    with host_session_registry.tick_scope():
        for _ in range(4):
            host_session_registry.is_ended(sid)
            host_session_registry.snapshot()

    assert max(reads.values()) <= 1, dict(reads)
