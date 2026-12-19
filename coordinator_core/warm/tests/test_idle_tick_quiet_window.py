"""An open quiet window holds the idle tick's automatic arms and not its requested arms; it lapses with the clock."""

from __future__ import annotations

import importlib
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core import quiet_window
from coordinator_core.git import maintenance_tick
from coordinator_core.warm import breadcrumb, idle, lifecycle, server


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


class _Clock:
    """A registry-free quiet window: open until `expires`, judged against the injected `now`."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        self.expires = self.now + timedelta(minutes=30)

    def held(self, work: str, now=None):
        if self.now >= self.expires:
            return None
        return f"quiet window: {work} waits (owner o, reason r, until {self.expires.isoformat()})"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "served"
    path.mkdir()
    return path


@pytest.fixture
def ctx(tmp_path: Path, repo, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [repo])
    yield server._ServerContext(
        name="pipe-qw", sid="sid-qw", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


@pytest.fixture
def arms(monkeypatch: pytest.MonkeyPatch, ctx):
    """Spy on the held arms (atlas, land-resume, maintenance, push sweep) and one requested arm (held_tick)."""
    calls: list[str] = []
    catchup = importlib.import_module("coordinator_core.cartography.atlas_catchup")
    from coordinator_core.ask_spool import drain

    monkeypatch.setattr(catchup, "on_idle_tick", lambda repos: calls.append("atlas") or False)
    monkeypatch.setattr(maintenance_tick, "on_idle_tick", lambda repos: calls.append("maintenance") or False)
    monkeypatch.setattr(server._ServerContext, "_land_resume_tick", lambda self: calls.append("land-resume") or False)
    monkeypatch.setattr(drain, "held_tick", lambda repos, kick, now=None: calls.append("held_tick") or False)
    sweep = server._push_cadence()
    monkeypatch.setattr(sweep, "on_idle_tick", lambda **kw: calls.append("push-sweep"))
    return calls


def test_an_open_window_holds_the_automatic_arms_and_runs_the_requested_one(ctx, arms, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(quiet_window, "held", clock.held)
    ctx._idle_tick()
    assert arms == ["held_tick"]


def test_the_held_arms_start_on_the_next_tick_once_the_clock_passes_the_expiry(ctx, arms, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(quiet_window, "held", clock.held)
    ctx._idle_tick()
    clock.now = clock.expires + timedelta(seconds=1)
    arms.clear()
    ctx._idle_tick()
    assert {"atlas", "land-resume", "maintenance", "push-sweep", "held_tick"} <= set(arms)


def test_the_window_is_logged_once_not_once_per_tick(ctx, arms, monkeypatch, caplog):
    monkeypatch.setattr(quiet_window, "held", _Clock().held)
    with caplog.at_level(logging.INFO, logger=server.__name__):
        for _ in range(3):
            ctx._idle_tick()
    assert sum("quiet window" in r.getMessage() for r in caplog.records) == 1


def test_a_boot_test_index_warm_left_owed_starts_after_the_window(ctx, arms, monkeypatch):
    from coordinator_core.ops import review_tripwires

    warmed: list = []
    monkeypatch.setattr(review_tripwires, "warm_recent_indexes", lambda root: warmed.append(root))
    clock = _Clock()
    monkeypatch.setattr(quiet_window, "held", clock.held)
    ctx._boot_warm_test_index()
    assert warmed == [] and ctx.__dict__.get("_boot_warm_owed") is True
    clock.now = clock.expires + timedelta(seconds=1)
    ctx._idle_tick()
    for _ in range(100):
        if warmed:
            break
        import time

        time.sleep(0.05)
    assert warmed == [ctx.engine_root]
