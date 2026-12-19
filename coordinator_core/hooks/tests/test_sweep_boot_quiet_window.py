"""hooks.sweep_boot skips the session reap while a quiet window is open and leaves the other legs running (cadence marker untouched)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core import machine_resolver, quiet_window
from coordinator_core.hooks import sweep_boot
from coordinator_core.testing.registry_sandbox import sandbox_registry_dir


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch, tmp_path):
    sandbox_registry_dir(monkeypatch, tmp_path / "reg")
    monkeypatch.delenv("COORDINATOR_SESSION_REAP_OFF", raising=False)


def _window(minutes):
    expires = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    machine_resolver.registry_set(quiet_window.KEY, json.dumps({"owner": "bench", "reason": "timing", "expires_at": expires}))


def _spy_reap(monkeypatch):
    import coordinator_core.ops.session.reap as reap

    calls = []

    async def handler(params, repo_root=None):
        calls.append(repo_root)

    monkeypatch.setattr(reap, "_handler", handler)
    monkeypatch.setattr(sweep_boot, "_session_reap_due", lambda root: True)
    return calls


def test_open_window_skips_reap_and_never_asks_the_cadence(monkeypatch, tmp_path):
    _window(10)
    calls = _spy_reap(monkeypatch)
    monkeypatch.setattr(sweep_boot, "_session_reap_due", lambda root: pytest.fail("cadence consulted"))
    asyncio.run(sweep_boot._reap_sessions(str(tmp_path)))
    assert calls == []


def test_expired_window_reaps(monkeypatch, tmp_path):
    _window(-5)
    calls = _spy_reap(monkeypatch)
    asyncio.run(sweep_boot._reap_sessions(None))
    assert len(calls) == 1


def test_other_legs_still_run_while_held(monkeypatch, tmp_path):
    _window(10)
    monkeypatch.setenv("COORDINATOR_FORWARDER_SELFHEAL_OFF", "1")
    monkeypatch.setenv("COORDINATOR_ORIENTATION_SELFHEAL_OFF", "1")
    monkeypatch.setattr(sweep_boot, "_resolve_this_repo_root", lambda: str(tmp_path))
    reaps = _spy_reap(monkeypatch)
    drains = []

    async def drain(repo_root):
        drains.append(repo_root)

    monkeypatch.setattr(sweep_boot, "_drain_index_resyncs", drain)
    asyncio.run(sweep_boot._handler({}))
    assert reaps == [] and drains == [str(tmp_path)]
