"""A Codex stage whose stream is silent past the stall window is killed and retried."""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow as agents


@pytest.fixture
def stage_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "01a1b63b-acfb-78d1-86f2-a74ad6ca4572")
    host = SimpleNamespace(admission_file=lambda: "unused", read_recorded_peak=lambda *_a: None)
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn",
                        lambda key, peak, **_kw: SimpleNamespace(admitted=True, peak_gib=peak, reason="ok"))
    monkeypatch.setattr(agents.capacity, "release_spawn", lambda *a, **kw: None)
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (False, None))
    monkeypatch.setattr(agents.admission_post, "post", lambda *a, **kw: {"delivered": True})
    monkeypatch.setattr(agents.admission_post, "record_undelivered", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "_STALL_POLL_S", 0.05)
    monkeypatch.setattr(agents, "_STALL_BACKOFF_BASE_S", 0.01)
    monkeypatch.setattr(agents, "_STALL_BACKOFF_CEILING_S", 0.02)

    def install(silent_attempts: int) -> Path:
        marker = tmp_path / "attempts"
        script = tmp_path / "cli.py"
        script.write_text(
            "import sys,time,json,pathlib\n"
            f"m=pathlib.Path({str(marker)!r})\n"
            "n=int(m.read_text()) if m.exists() else 0\n"
            "m.write_text(str(n+1))\n"
            "args=sys.argv[1:]\n"
            "sys.stdin.read()\n"
            f"if n<{silent_attempts}:\n"
            "    time.sleep(60)\n"
            "open(args[args.index('-o')+1],'w',encoding='utf-8').write('{\"ok\":true}')\n"
            "print(json.dumps({'type':'turn.completed'}),flush=True)\n", encoding="utf-8")
        monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])
        return marker

    return tmp_path, install


class _WatchdogClock:
    """Stands in for `time` inside the workflow module: only the stall watchdog's reads advance it.

    Stage deadlines and stall windows then elapse by watchdog polls, never by scheduler latency."""

    def __init__(self, tick: float) -> None:
        self.now = 1000.0
        self.tick = tick

    def monotonic(self) -> float:
        if threading.current_thread().name == "stage-stall-watchdog":
            self.now += self.tick
        return self.now

    def __getattr__(self, name: str):
        return getattr(time, name)


@pytest.fixture
def watchdog_clock(monkeypatch: pytest.MonkeyPatch) -> _WatchdogClock:
    clock = _WatchdogClock(tick=1.0)
    monkeypatch.setattr(agents, "time", clock)
    return clock


def test_silent_stage_is_killed_and_retried(stage_env) -> None:
    tmp_path, install = stage_env
    marker = install(silent_attempts=1)
    value = agents.run_agent("x", {"stallWindowS": 0.5}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert value == '{"ok":true}'
    assert marker.read_text() == "2"


def test_stage_silent_past_the_old_retry_count_still_runs_to_success(stage_env) -> None:
    tmp_path, install = stage_env
    marker = install(silent_attempts=3)
    value = agents.run_agent("x", {"stallWindowS": 0.3}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert value == '{"ok":true}'
    assert marker.read_text() == "4"


def test_stage_silent_on_every_attempt_is_held_at_the_wall_deadline_not_a_count(stage_env, watchdog_clock) -> None:
    import json

    tmp_path, install = stage_env
    marker = install(silent_attempts=99)
    with pytest.raises(agents.StageStalled):
        agents.run_agent("x", {"stallWindowS": 3.0}, repo_root=tmp_path, artifact_dir=tmp_path / "agent",
                         timeout_s=30.0)
    assert int(marker.read_text()) > 2
    notice = json.loads((tmp_path / "agent" / "stage-idle-timeout.json").read_text())
    assert notice["held"] is True and notice["attempts"] == int(marker.read_text())


def test_stall_kills_descendants(tmp_path: Path) -> None:
    import subprocess
    import time

    import psutil

    parent = subprocess.Popen([sys.executable, "-c",
                               "import subprocess,sys,time;"
                               "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);time.sleep(60)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        deadline = time.monotonic() + 10
        while not psutil.Process(parent.pid).children() and time.monotonic() < deadline:
            time.sleep(0.05)
        kids = psutil.Process(parent.pid).children(recursive=True)
        assert kids
        agents._kill_descendants(parent.pid)
        psutil.wait_procs(kids, timeout=5)
        # A killed descendant whose parent never waits on it lingers as a zombie; psutil's
        # is_running() is True for a zombie, so liveness means running and not reaped-dead.
        assert not any(k.is_running() and k.status() != psutil.STATUS_ZOMBIE for k in kids)
        assert parent.poll() is None
    finally:
        parent.kill()
        parent.wait()


def test_speaking_stage_is_not_retried(stage_env) -> None:
    tmp_path, install = stage_env
    marker = install(silent_attempts=0)
    agents.run_agent("x", {"stallWindowS": 0.5}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert marker.read_text() == "1"


def _silent_agy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    (Path.home() / ".gemini" / "antigravity-cli" / "brain").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", str(tmp_path / "agy-scratch"))
    (tmp_path / "local-app-data").mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    marker = tmp_path / "agy-attempts"
    script = tmp_path / "agy.py"
    script.write_text(
        "import pathlib,sys,time\n"
        f"m=pathlib.Path({str(marker)!r})\n"
        "m.write_text(str(int(m.read_text())+1 if m.exists() else 1))\n"
        "sys.stdin.read()\n"
        "time.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(agents, "resolve_agy", lambda: [sys.executable, str(script)])
    monkeypatch.setattr(agents, "_AGY_STARTUP_SETTLE_S", 0.05)
    return marker


def test_silent_agy_stage_is_killed_retried_and_fails_stalled(stage_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path, _install = stage_env
    marker = _silent_agy(monkeypatch, tmp_path)
    with pytest.raises(agents.StageStalled):
        agents.run_agent("x", {"stallWindowS": 0.3}, repo_root=tmp_path, artifact_dir=tmp_path / "agent",
                         backend="agy", timeout_s=3.0)
    assert int(marker.read_text()) > 2
    assert (tmp_path / "agent" / "stage-idle-timeout.json").is_file()


def test_agy_stage_without_option_gets_the_default_window(stage_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path, _install = stage_env
    _silent_agy(monkeypatch, tmp_path)
    seen: list[float | None] = []

    def fake_run(*_a, stall_window_s=None, **_kw):
        seen.append(stall_window_s)
        raise agents.AgentFailed("stop")

    monkeypatch.setattr(agents, "_run_admitted", fake_run)
    with pytest.raises(agents.AgentFailed):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="agy")
    assert seen == [agents.STALL_WINDOW_S]


def test_grok_stage_stays_without_a_stall_window(stage_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path, _install = stage_env
    seen: list[float | None] = []

    def fake_run(*_a, stall_window_s=None, **_kw):
        seen.append(stall_window_s)
        raise agents.AgentFailed("stop")

    monkeypatch.setattr(agents, "resolve_grok", lambda: ["grok"])
    monkeypatch.setattr(agents, "_run_admitted", fake_run)
    with pytest.raises(agents.AgentFailed):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="grok")
    assert seen == [None]


def test_agy_popen_runs_under_the_startup_lock_and_other_backends_do_not(
    stage_env, watchdog_clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.locked_write import LockTimeout, held_lock as real_lock

    tmp_path, _install = stage_env
    monkeypatch.setattr(agents, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(agents, "held_lock", lambda target, **kw: real_lock(target, anchor_root=tmp_path, **kw))
    _silent_agy(monkeypatch, tmp_path)
    real_popen = agents.subprocess.Popen
    held: list[bool] = []

    def probing_popen(*a, **kw):
        try:
            with real_lock(tmp_path / "home" / agents._AGY_STARTUP_LOCK, anchor_root=tmp_path, timeout=0.1):
                held.append(False)
        except LockTimeout:
            held.append(True)
        return real_popen(*a, **kw)

    monkeypatch.setattr(agents.subprocess, "Popen", probing_popen)
    with pytest.raises(agents.StageStalled):
        agents.run_agent("x", {"stallWindowS": 3.0}, repo_root=tmp_path, artifact_dir=tmp_path / "agent",
                         backend="agy", timeout_s=30.0)
    assert held and all(held)
