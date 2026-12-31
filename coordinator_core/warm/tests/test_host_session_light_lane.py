"""host_session.handle takes the reserved light slot and its body does no git spawn, one ancestor walk and no alias re-read."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops import host_session
from coordinator_core.session import host_session_registry
from coordinator_core.warm import pool_sizing, server
from coordinator_core.warm.tests import test_hook_lane_full_pool as rig
from coordinator_core.warm.tests.test_hook_lane_full_pool import headroom  # noqa: F401

_HEAVY = "dispatch.land_run"
_HANDLE = "host_session.handle"


def test_handle_is_light_and_a_heavy_op_is_not() -> None:
    assert server._is_light_mutating(_HANDLE)
    assert not server._is_light_mutating(_HEAVY)
    assert not server._is_light_mutating("host_session.other")


@pytest.mark.deliberate_wall_clock(reason="the one worker is held; the light slot must answer inside the hook's budget")
def test_handle_runs_on_a_light_slot_with_pool_size_one_and_the_worker_held(
    headroom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    headroom(rig._headroom(pool_sizing.RAM_RESERVE_MB // 2, ncpu=1))
    ctx, heavy = rig._ctx(tmp_path, monkeypatch, release, hook_io_blocked=False)
    assert heavy == 1 and server._dispatch_pool_size() == 1

    def _body(msg, caller):
        if msg["method"] == _HEAVY:
            release.wait(rig._HOLD_SECS)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": msg["method"]}}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    holder = rig._FakeIO(_HEAVY, 1)
    threads = [rig._serve_async(ctx, holder)]
    try:
        assert rig._wait(lambda: ctx._admission_gate()._heavy_held >= 1, 5.0), "heavy slot never held"
        queued = rig._FakeIO(_HEAVY, 2)
        threads.append(rig._serve_async(ctx, queued))
        for i in range(4):
            io = rig._FakeIO(_HANDLE, 8000 + i)
            started = time.monotonic()
            ctx._serve_queued(io, (time.time(), 0), lane="guard")
            assert time.monotonic() - started < server._HOOK_LANE_BUDGET_SECS
            reply = json.loads(io.written[0])
            assert reply.get("result", {}).get("ok") == _HANDLE, reply
        assert not holder.written and not queued.written
    finally:
        rig._shutdown(ctx, release, threads)


def test_session_start_handle_walks_ancestors_once_and_spawns_no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    walks: list = []
    seen: dict = {}
    sentinel = [object()]
    monkeypatch.setattr(host_session, "_ancestor_snapshot", lambda pid: walks.append(pid) or sentinel)
    monkeypatch.setattr(host_session_registry, "register_current",
                        lambda payload, **kw: seen.setdefault("register", kw.get("ancestors")))
    monkeypatch.setattr(host_session, "_observed_launch",
                        lambda pid, ancestors=None: seen.setdefault("launch", ancestors) and {})
    monkeypatch.setattr("coordinator_core.host_hooks.session_context.context", lambda *a, **k: {})

    def _no_spawn(*a, **k):
        raise AssertionError("host_session.handle spawned a process")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    host_session.handle({"event": "SessionStart", "payload": {"session_id": "s", "cwd": str(Path.cwd())},
                             "env": {}, "caller_pid": 4242})
    assert walks == [4242]
    assert seen["register"] is sentinel and seen["launch"] is sentinel


def test_allocation_does_not_reread_unchanged_alias_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = host_session_registry._allocate_address(tmp_path, str(tmp_path / "repo"))
    (tmp_path / "a.json").write_text(json.dumps({"name": first["name"]}), encoding="utf-8")
    reads: list = []
    real_read = Path.read_text

    def _counting(self, *a, **k):
        reads.append(self.name)
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", _counting)
    second = host_session_registry._allocate_address(tmp_path, str(tmp_path / "repo"))
    reads.clear()
    third = host_session_registry._allocate_address(tmp_path, str(tmp_path / "repo"))
    assert "a.json" not in reads
    assert all(host_session_registry.valid_codex_address(a["name"]) for a in (second, third))


def test_allocation_still_sees_a_row_written_after_the_cache_filled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host_session_registry._allocate_address(tmp_path, str(tmp_path / "repo"))
    box = host_session_registry._allocate_address(tmp_path, str(tmp_path / "repo"))["box"]
    taken = f"repo-codex-{host_session_registry._slug(box, 12, 'box')}-500"
    (tmp_path / "late.json").write_text(json.dumps({"name": taken}), encoding="utf-8")
    draws = iter(["500", "501"])
    monkeypatch.setattr(host_session_registry, "_draw_codex_suffix", lambda: next(draws))
    assert host_session_registry._allocate_address(tmp_path, str(tmp_path / "repo"))["name"].endswith("-501")
