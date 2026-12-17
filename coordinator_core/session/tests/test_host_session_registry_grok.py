"""Tests for Grok host_session_registry + agent_role parity."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.session import agent_role, core
from coordinator_core.session import host_session_registry as registry
from coordinator_core.session import harness_registry

SID_GROK = "01a205b1-1111-4222-8333-444455556666"


def _proc(name: str, cmdline: list[str] | None = None, pid: int = 401, create_time: float = 1700000000.0):
    return SimpleNamespace(
        pid=pid,
        name=lambda: name,
        cmdline=lambda: cmdline if cmdline is not None else [name],
        create_time=lambda: create_time,
    )


def test_observed_grok_audience_distinguishes_interactive_vs_headless():
    assert agent_role.observed_grok_audience(["grok"]) == "em"
    assert agent_role.observed_grok_audience(["grok", "--model", "grok-4"]) == "em"
    assert agent_role.observed_grok_audience(["grok", "-p", "hello"]) == "unknown"
    assert agent_role.observed_grok_audience(["grok", "--print", "hello"]) == "unknown"
    assert agent_role.observed_grok_audience(["grok", "login"]) == "unknown"
    assert agent_role.observed_grok_audience([]) == "unknown"


def test_adopt_grok_session_writes_a_row_only_for_a_live_interactive_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    home = tmp_path / "grok-home"
    home.mkdir()
    (home / "active_sessions.json").write_text(
        json.dumps([{"session_id": SID_GROK, "pid": 77, "cwd": str(tmp_path)}]), encoding="utf-8")

    def host(argv):
        proc = _proc("grok", argv, pid=77)
        proc.is_running = lambda: True
        monkeypatch.setattr(psutil, "Process", lambda pid: proc)

    host(["grok", "-p", "task"])
    assert registry.adopt_grok_session(SID_GROK, {}, grok_home_dir=home) is None
    assert registry.lookup(SID_GROK) is None
    host(["grok", "--dangerously-skip-permissions"])
    row = registry.adopt_grok_session(SID_GROK, {}, grok_home_dir=home)
    assert row is not None and row["provider"] == "grok" and row["role"] == "em" and row["pid"] == 77
    assert agent_role.role_for_caller({}, SID_GROK) == "em"
    assert registry.adopt_grok_session("00000000-0000-4000-8000-000000000001", {}, grok_home_dir=home) is None


def test_main_accepts_provider_grok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import io
    import json

    seen = []
    monkeypatch.setattr(registry, "register_current", lambda payload, *a, **k: seen.append(payload))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID_GROK, "cwd": str(tmp_path)})))
    assert registry.main(["--event", "SessionStart", "--provider", "grok"]) == 0
    assert seen and seen[0]["provider"] == "grok"


def test_grok_register_lookup_snapshot_and_unregister(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: None)

    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir()

    grok_parents = [_proc("zsh", pid=400), _proc("grok", ["grok"], pid=401)]
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(
        parents=lambda: grok_parents,
        create_time=lambda: 1700000000.0,
        is_running=lambda: True,
    ))
    grok_name = "grok-agent-klabauter-01a205b1-on-mac-mini"
    rec = registry.register_current({
        "session_id": SID_GROK,
        "cwd": str(cwd),
        "provider": "grok",
        "name": grok_name,
        "hook_event_name": "SessionStart",
        "source": "startup",
    })
    assert rec["provider"] == "grok"
    assert rec["role"] == "em"
    assert rec["name"] == grok_name
    assert rec["address_version"] == 1
    assert (tmp_path / "host-sessions" / "grok" / f"{SID_GROK}.json").is_file()

    found = registry.lookup(SID_GROK)
    assert found is not None and found["provider"] == "grok" and found["name"] == grok_name
    snap = registry.snapshot()
    assert SID_GROK in snap

    hsnap = harness_registry.snapshot()
    assert SID_GROK in hsnap
    assert hsnap[SID_GROK].provider == "grok"
    assert hsnap[SID_GROK].name == grok_name

    registry.unregister(SID_GROK)
    assert registry.is_ended(SID_GROK) is True
    assert registry.lookup(SID_GROK) is None


def test_host_gone_reads_a_written_grok_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    folder = tmp_path / "host-sessions" / "grok"
    folder.mkdir(parents=True)
    (folder / f"{SID_GROK}.json").write_text(json.dumps({
        "schema_version": 1, "provider": "grok", "session_id": SID_GROK, "pid": 401,
        "start_epoch": 1700000000.0, "cwd": str(tmp_path)}), encoding="utf-8")
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: False)
    assert registry.host_gone(SID_GROK) is True
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    assert registry.host_gone(SID_GROK) is False


def test_host_gone_is_false_when_another_provider_row_for_the_sid_is_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for provider, pid in (("grok", 401), ("codex", 402)):
        folder = tmp_path / "host-sessions" / provider
        folder.mkdir(parents=True)
        (folder / f"{SID_GROK}.json").write_text(json.dumps({
            "schema_version": 1, "provider": provider, "session_id": SID_GROK, "pid": pid,
            "start_epoch": 1700000000.0, "cwd": str(tmp_path)}), encoding="utf-8")
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid == 402)
    assert registry.host_gone(SID_GROK) is False
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: False)
    assert registry.host_gone(SID_GROK) is True


def test_host_gone_answers_false_for_a_placeholder_sid_without_a_fail_open_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert registry.host_gone("pending-oracle") is False
    assert "failed open" not in capsys.readouterr().err


def test_host_gone_still_fails_open_loudly_on_a_genuine_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(registry, "_search_dirs", lambda directory: (_ for _ in ()).throw(OSError("boom")))
    assert registry.host_gone(SID_GROK) is False
    assert "failed open" in capsys.readouterr().err
