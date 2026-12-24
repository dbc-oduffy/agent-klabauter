"""The warm idle tick's low-disk leg: one alert per live session, none on a demoting tick, never a raise.
The send and the session registry are faked here; nothing reaches a real session."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core import quiet_window
from coordinator_core.agent_pipe import session_socket
from coordinator_core.group_em import low_disk
from coordinator_core.session import core, harness_registry
from coordinator_core.warm import breadcrumb, idle, lifecycle, server

_GB = 1024**3


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


def _record(pid: int) -> harness_registry.RegistryRecord:
    return harness_registry.RegistryRecord(
        pid=pid, start_epoch=1.0, cwd=None, name=None, messaging_socket_path="s.sock",
        status=None, waiting_for=None, stable_pid_capture=None,
    )


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A low drive and two fake live sessions; records disk probes and pushes."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    for name in ("_stamp_cache", "_held_stamps", "_stuck"):
        monkeypatch.setattr(low_disk, name, {})
    monkeypatch.setattr(low_disk, "_samples", low_disk.deque())
    state = SimpleNamespace(probes=0, pushed=[], home=tmp_path / "home")

    def _usage(path):
        state.probes += 1
        return SimpleNamespace(free=50 * _GB)

    monkeypatch.setattr(low_disk, "shutil", SimpleNamespace(disk_usage=_usage))
    monkeypatch.setattr(low_disk, "_holders", lambda root, cap: "pytest-entries=0")
    monkeypatch.setattr(harness_registry, "snapshot", lambda: {"sid-a": _record(11), "sid-b": _record(12)})
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a: True)
    monkeypatch.setattr(
        session_socket, "push", lambda sid, record, text, sender, timeout_s=2.0: state.pushed.append((sid, text))
        or "socket"
    )
    return state


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [])
    yield server._ServerContext(
        name="pipe-ld", sid="sid-ld", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def _tick(ctx) -> None:
    before = set(threading.enumerate())
    ctx._idle_tick()
    for thread in set(threading.enumerate()) - before:
        if thread.name == "low-disk-fan-out":
            thread.join(timeout=5.0)


def test_one_alert_per_live_session_with_one_probe_and_no_spawn(ctx, box, monkeypatch):
    spawned: list = []
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda self, *a, **k: spawned.append(a))
    monkeypatch.setattr(server, "_push_cadence", lambda: SimpleNamespace(
        registry_sweep_repos=lambda served: [], on_idle_tick=lambda **kw: None
    ))
    _tick(ctx)
    assert sorted(sid for sid, _ in box.pushed) == ["sid-a", "sid-b"]
    assert all(text.startswith("LOW-DISK free=50GB") for _, text in box.pushed)
    assert box.probes == 1
    assert spawned == []
    _tick(ctx)
    assert len(box.pushed) == 2


def test_a_demoting_tick_makes_no_claim(ctx, box, monkeypatch):
    def _exit(**kwargs):
        raise SystemExit(0)

    monkeypatch.setattr(idle, "demote_if_idle", _exit)
    with pytest.raises(SystemExit):
        ctx._idle_tick()
    assert box.probes == 0 and box.pushed == []
    assert not (box.home / "group-em" / "low-disk.stamp").exists()


def test_the_leg_runs_in_a_quiet_window(ctx, box, monkeypatch):
    monkeypatch.setattr(quiet_window, "held", lambda work, now=None: f"quiet window: {work} waits")
    _tick(ctx)
    assert len(box.pushed) == 2


def test_an_alert_does_not_keep_the_engine_alive(ctx, box, monkeypatch):
    marked: list = []
    monkeypatch.setattr(idle, "mark_invocation", lambda: marked.append(1))
    _tick(ctx)
    assert box.pushed and marked == []


def test_a_raising_leg_never_escapes_the_tick(ctx, box, monkeypatch):
    called: list = []

    def _boom():
        called.append(1)
        raise RuntimeError("low disk broke")

    monkeypatch.setattr(low_disk, "on_idle_tick", _boom)
    ctx._idle_tick()
    assert called == [1]
