"""Tests for Muse external_registry support."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.session import core
from coordinator_core.session import external_registry as registry
from coordinator_core.session import harness_registry

SID_MUSE = "5a1c0de2-1111-4222-8333-444455556666"


def _proc(name: str, cmdline: list[str] | None = None, pid: int = 601, create_time: float = 1700000000.0):
    return SimpleNamespace(
        pid=pid,
        name=lambda: name,
        cmdline=lambda: cmdline if cmdline is not None else [name],
        create_time=lambda: create_time,
    )


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parents: list) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: None)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(
        parents=lambda: parents, create_time=lambda: 1700000000.0, is_running=lambda: True))


def test_muse_is_a_registry_provider() -> None:
    assert "muse" in registry.PROVIDERS


def test_is_muse_host_matches_the_launcher_and_versioned_binary_only() -> None:
    assert registry._is_muse_host(_proc("muse"))
    assert registry._is_muse_host(_proc("muse.exe"))
    assert registry._is_muse_host(_proc("muse-bin-1.2.3"))
    assert registry._is_muse_host(_proc("muse-bin-1.2.3.exe"))
    assert not registry._is_muse_host(_proc("museum"))
    assert not registry._is_muse_host(_proc("node", ["node", "/x/muse.js"]))
    assert not registry._is_muse_host(_proc("vibe"))


def test_muse_address_names() -> None:
    assert registry._valid_address_name("muse-agent-klabauter-5a1c0de2", "muse")
    assert registry._valid_address_name("agent-klabauter-muse-mac-mini-7", "muse")
    assert not registry._valid_address_name("agent-klabauter-codex-mac-mini-7", "muse")
    assert not registry._valid_address_name("muse-agent-klabauter-5a1c0de2", "mistral")


def test_main_accepts_provider_muse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(registry, "register_current", lambda payload, *a, **k: seen.append(payload))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID_MUSE, "cwd": str(tmp_path)})))
    assert registry.main(["--event", "SessionStart", "--provider", "muse"]) == 0
    assert seen and seen[0]["provider"] == "muse"


def test_muse_register_lookup_snapshot_and_unregister(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("zsh", pid=600), _proc("muse-bin-1.2.3", pid=601)])
    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir()
    name = "muse-agent-klabauter-5a1c0de2"
    rec = registry.register_current({
        "session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse", "name": name,
        "hook_event_name": "SessionStart", "source": "startup",
    })
    assert rec["provider"] == "muse" and rec["role"] == "em"
    assert rec["name"] == name and rec["address_version"] == 1
    assert (tmp_path / "host-sessions" / "muse" / f"{SID_MUSE}.json").is_file()

    found = registry.lookup(SID_MUSE)
    assert found is not None and found["provider"] == "muse" and found["name"] == name
    assert SID_MUSE in registry.snapshot()
    hsnap = harness_registry.snapshot()
    assert SID_MUSE in hsnap and hsnap[SID_MUSE].provider == "muse"

    registry.unregister(SID_MUSE)
    assert registry.is_ended(SID_MUSE) is True
    assert registry.lookup(SID_MUSE) is None


def test_muse_allocates_a_muse_address_without_a_preferred_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("muse", pid=602)])
    cwd = tmp_path / "repo"
    cwd.mkdir()
    rec = registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse"})
    assert registry._MUSE_ADDRESS.fullmatch(rec["name"]) is not None


def test_muse_without_a_muse_ancestor_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("zsh", pid=600), _proc("vibe", pid=603)])
    cwd = tmp_path / "repo"
    cwd.mkdir()
    with pytest.raises(ValueError, match="no observed Muse ancestor"):
        registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse"})
