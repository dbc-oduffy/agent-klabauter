"""Tests for Mistral (Vibe) host_session_registry support."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.session import core
from coordinator_core.session import host_session_registry as registry
from coordinator_core.session import harness_registry

SID_VIBE = "02a205b1-1111-4222-8333-444455556666"


def _proc(name: str, cmdline: list[str] | None = None, pid: int = 501, create_time: float = 1700000000.0):
    return SimpleNamespace(
        pid=pid,
        name=lambda: name,
        cmdline=lambda: cmdline if cmdline is not None else [name],
        create_time=lambda: create_time,
    )


def _seed_vibe_home(home: Path, *, pid: int | None = 77, session_id: str = SID_VIBE, cwd: Path | None = None) -> Path:
    unified = home / "logs" / "session" / "unified" / session_id
    unified.mkdir(parents=True)
    meta = {
        "session_id": session_id,
        "parent_session_id": None,
        "environment": {"working_directory": str(cwd or home.parent)},
        "origin_directory": str(cwd or home.parent),
    }
    (unified / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if pid is not None:
        active = home / "logs" / "session" / "active"
        active.mkdir(parents=True, exist_ok=True)
        (active / f"{session_id}.lock.json").write_text(
            json.dumps({"acquired_at": "2026-01-01T00:00:00.000Z", "lease_version": 1,
                        "process_id": pid, "session_id": session_id}), encoding="utf-8")
    return home


def test_is_vibe_host_accepts_shim_and_python_launcher_only_with_vibe_argv():
    assert registry._is_vibe_host(_proc("vibe", ["vibe"]))
    assert registry._is_vibe_host(_proc("vibe.exe", ["vibe.exe"]))
    assert registry._is_vibe_host(_proc("vibe-rs", ["/x/vibe/_bin/vibe-rs", "--auto-approve"]))
    assert not registry._is_vibe_host(_proc("python3.14", ["vibe-app-server", ""]))
    assert not registry._is_vibe_host(_proc("vibe-coordinator", ["vibe-coordinator"]))
    python = "/Users/u/.local/share/uv/tools/mistral-vibe/bin/python"
    entry = "/Users/u/.local/share/uv/tools/mistral-vibe/bin/vibe"
    assert registry._is_vibe_host(_proc("Python", [python, entry]))
    assert not registry._is_vibe_host(_proc("python3", [python, "-c", "print(1)"]))
    assert not registry._is_vibe_host(_proc("node", ["node", "/x/codex.js"]))


def test_adopt_vibe_session_writes_a_row_only_for_a_live_interactive_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    home = _seed_vibe_home(tmp_path / "vibe-home", cwd=cwd)

    def host(argv):
        proc = _running(_proc("Python", argv, pid=77))
        monkeypatch.setattr(psutil, "Process", lambda pid: proc)

    python = "/tools/mistral-vibe/bin/python"
    entry = "/tools/mistral-vibe/bin/vibe"
    host([python, entry, "exec", "--json"])
    assert registry.adopt_vibe_session(SID_VIBE, {}, vibe_home_dir=home) is None
    assert registry.lookup(SID_VIBE) is None
    host([python, entry])
    row = registry.adopt_vibe_session(SID_VIBE, {}, vibe_home_dir=home)
    assert row is not None and row["provider"] == "mistral" and row["role"] == "em" and row["pid"] == 77
    assert registry.adopt_vibe_session("00000000-0000-4000-8000-000000000002", {}, vibe_home_dir=home) is None

    no_lock = _seed_vibe_home(tmp_path / "vibe-home-2", pid=None, cwd=cwd)
    assert registry.adopt_vibe_session(SID_VIBE, {}, vibe_home_dir=no_lock) is None


def test_main_accepts_provider_mistral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(registry, "register_current", lambda payload, *a, **k: seen.append(payload))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID_VIBE, "cwd": str(tmp_path)})))
    assert registry.main(["--event", "SessionStart", "--provider", "mistral"]) == 0
    assert seen and seen[0]["provider"] == "mistral"


def test_mistral_register_lookup_snapshot_and_unregister(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: None)

    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir()

    parents = [_proc("zsh", pid=500),
               _proc("Python", ["/tools/mistral-vibe/bin/python", "/tools/mistral-vibe/bin/vibe"], pid=501)]
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(
        parents=lambda: parents,
        create_time=lambda: 1700000000.0,
        is_running=lambda: True,
    ))
    vibe_name = "mistral-agent-klabauter-02a205b1-on-mac-mini"
    rec = registry.register_current({
        "session_id": SID_VIBE,
        "cwd": str(cwd),
        "provider": "mistral",
        "name": vibe_name,
        "hook_event_name": "SessionStart",
        "source": "startup",
    })
    assert rec["provider"] == "mistral"
    assert rec["role"] == "em"
    assert rec["name"] == vibe_name
    assert rec["address_version"] == 1
    assert (tmp_path / "host-sessions" / "mistral" / f"{SID_VIBE}.json").is_file()

    found = registry.lookup(SID_VIBE)
    assert found is not None and found["provider"] == "mistral" and found["name"] == vibe_name
    assert SID_VIBE in registry.snapshot()

    hsnap = harness_registry.snapshot()
    assert SID_VIBE in hsnap
    assert hsnap[SID_VIBE].provider == "mistral"
    assert hsnap[SID_VIBE].name == vibe_name

    registry.unregister(SID_VIBE)
    assert registry.is_ended(SID_VIBE) is True
    assert registry.lookup(SID_VIBE) is None


def test_mistral_allocates_router_address_when_no_preferred_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: None)

    cwd = tmp_path / "repo"
    cwd.mkdir()
    parents = [_proc("vibe", ["vibe"], pid=502)]
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(
        parents=lambda: parents,
        create_time=lambda: 1700000000.0,
        is_running=lambda: True,
    ))
    rec = registry.register_current({"session_id": SID_VIBE, "cwd": str(cwd), "provider": "mistral"})
    assert registry._MISTRAL_ADDRESS.fullmatch(rec["name"]) is not None


def test_is_vibe_host_accepts_a_windows_python_launcher_naming_vibe_exe():
    python = r"tools\mistral-vibe\Scripts\python.exe"
    assert registry._is_vibe_host(_proc("python.exe", [python, r"bin\vibe.exe"]))
    assert not registry._is_vibe_host(_proc("python.exe", [python, r"bin\vibes.exe"]))


def _lock_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_proc, lock_sid: str = SID_VIBE):
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: None)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    home = tmp_path / "vibe-home"
    active = home / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{SID_VIBE}.lock.json").write_text(
        json.dumps({"process_id": 77, "session_id": lock_sid}), encoding="utf-8")
    ancestors = SimpleNamespace(parents=lambda: [_proc("zsh", pid=500)], create_time=lambda: 1.0,
                                is_running=lambda: True)
    monkeypatch.setattr(psutil, "Process", lambda pid: lock_proc if pid == 77 else ancestors)
    return ({"session_id": SID_VIBE, "cwd": str(cwd), "provider": "mistral",
             "hook_event_name": "SessionStart", "source": "startup"}, {"VIBE_HOME": str(home)})


def _running(proc, parents=()):
    proc.is_running = lambda: True
    proc.parents = lambda: list(parents)
    return proc


def test_mistral_registers_the_tui_above_the_app_server_the_lock_names(tmp_path, monkeypatch):
    tui = _running(_proc("vibe-rs", ["/x/vibe-rs", "--auto-approve"], pid=76))
    server = _running(_proc("python3.14", ["vibe-app-server", ""], pid=77), [tui])
    payload, env = _lock_world(tmp_path, monkeypatch, server)
    rec = registry.register_current(payload, env=env)
    assert rec["pid"] == 76 and rec["role"] == "em"


def test_mistral_registers_from_the_active_lock_when_no_ancestor_is_a_vibe_host(tmp_path, monkeypatch):
    payload, env = _lock_world(tmp_path, monkeypatch, _running(_proc("vibe", ["vibe"], pid=77)))
    rec = registry.register_current(payload, env=env)
    assert rec["pid"] == 77 and rec["role"] == "em" and registry._MISTRAL_ADDRESS.fullmatch(rec["name"])


@pytest.mark.parametrize("case", ["not-vibe", "other-session"])
def test_mistral_active_lock_fallback_still_refuses_what_is_not_this_sessions_vibe(tmp_path, monkeypatch, case):
    lock_proc = _running(_proc("vibe" if case == "other-session" else "bash", pid=77))
    payload, env = _lock_world(tmp_path, monkeypatch, lock_proc,
                               lock_sid="02a205b1-9999-4222-8333-444455556666" if case == "other-session" else SID_VIBE)
    with pytest.raises(ValueError, match="no observed Vibe ancestor"):
        registry.register_current(payload, env=env)
