"""Codex host detection: the native binary shapes and the node launcher qualify, nothing else does."""
import re
from types import SimpleNamespace

import pytest

from coordinator_core.session import host_session_registry as registry
from pathlib import Path

SID = "00000000-0000-4000-8000-0000000000aa"


def proc(name, cmdline=(), pid: int = 123) -> SimpleNamespace:
    return SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(cmdline), create_time=lambda: 456)


@pytest.mark.parametrize("name,cmdline", [
    ("codex", ["codex"]),
    ("codex.exe", ["codex.exe"]),
    ("Codex.EXE", []),
    ("codex-aarch64-apple-darwin", ["/x/vendor/aarch64-apple-darwin/codex/codex-aarch64-apple-darwin"]),
    ("codex-x86_64-unknown-linux-musl", []),
    ("node", ["/opt/homebrew/bin/node", "/opt/homebrew/lib/node_modules/@openai/codex/bin/codex.js", "--model", "x"]),
    ("node.exe", ["node.exe", "..\\npm\\node_modules\\@openai\\codex\\bin\\codex.js"]),
])
def test_codex_host_shapes_qualify(name, cmdline) -> None:
    assert registry._is_codex_host(proc(name, cmdline))


@pytest.mark.parametrize("name,cmdline", [
    ("node", ["node", "server.js"]),
    ("node", ["node", "server.js", "codex.js"]),
    ("node", ["node"]),
    ("codex-helper", ["codex-helper"]),
    ("codexd", []),
    ("codex-aarch64-apple-darwin-evil", []),
    ("python", ["python", "codex.js"]),
    ("zsh", []),
])
def test_non_codex_processes_are_refused(name, cmdline) -> None:
    assert not registry._is_codex_host(proc(name, cmdline))


def test_unreadable_process_is_not_a_host() -> None:
    def boom():
        raise OSError("gone")
    assert not registry._is_codex_host(SimpleNamespace(name=boom, cmdline=boom))


def _start(tmp_path, monkeypatch, parents):
    from coordinator_core.session import core
    import psutil
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: parents))
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "unknown")
    cwd = tmp_path / "repo"
    cwd.mkdir(exist_ok=True)
    return registry.register_current(
        {"session_id": SID, "cwd": str(cwd), "hook_event_name": "SessionStart"}, tmp_path)


def test_darwin_launcher_ancestor_gets_an_engine_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parents = [proc("zsh"), proc("node", ["node", "/x/@openai/codex/bin/codex.js", "exec", "-"], pid=77)]
    record = _start(tmp_path, monkeypatch, parents)
    assert record["pid"] == 77
    assert re.fullmatch(r"repo-codex-[a-z0-9-]+-[1-9][0-9]*", record["name"])


def test_no_codex_ancestor_still_raises_with_a_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="no observed Codex ancestor"):
        _start(tmp_path, monkeypatch, [proc("zsh"), proc("node", ["node", "server.js"])])


HOST_PID = 4242
HOST_EPOCH = 1_700_000_000


def _write_row(folder: Path, sid: str = SID, provider: str = "codex") -> None:
    import json
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.json").write_text(json.dumps({
        "schema_version": 1, "session_id": sid, "provider": provider, "pid": HOST_PID,
        "start_epoch": HOST_EPOCH, "cwd": str(folder), "role": "em", "observed_at": 1.0}) + "\n")


def _caller(monkeypatch, parents, alive: bool = True) -> None:
    from coordinator_core.session import core
    import psutil
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: alive)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: parents))


def _host(pid: int = HOST_PID, epoch: int = HOST_EPOCH) -> SimpleNamespace:
    return SimpleNamespace(pid=pid, name=lambda: "codex", cmdline=lambda: ["codex"], create_time=lambda: epoch)


def test_session_id_maps_to_registered_thread_under_its_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_row(tmp_path)
    _caller(monkeypatch, [proc("zsh"), _host()])
    assert registry.codex_thread_for_session(SID.upper(), 999, tmp_path) == SID


def test_unregistered_session_id_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_row(tmp_path)
    _caller(monkeypatch, [_host()])
    foreign = "00000000-0000-4000-8000-0000000000bb"
    assert registry.codex_thread_for_session(foreign, 999, tmp_path) is None


@pytest.mark.parametrize("value", ["not-a-uuid", "", None, 7])
def test_non_uuid_value_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value) -> None:
    _write_row(tmp_path)
    _caller(monkeypatch, [_host()])
    assert registry.codex_thread_for_session(value, 999, tmp_path) is None


def test_dead_host_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_row(tmp_path)
    _caller(monkeypatch, [_host()], alive=False)
    assert registry.codex_thread_for_session(SID, 999, tmp_path) is None


@pytest.mark.parametrize("parents", [
    [proc("zsh")],
    [_host(pid=HOST_PID + 1)],
    [_host(epoch=HOST_EPOCH + 5)],
])
def test_host_not_the_callers_ancestor_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parents) -> None:
    _write_row(tmp_path)
    _caller(monkeypatch, parents)
    assert registry.codex_thread_for_session(SID, 999, tmp_path) is None


def test_non_codex_row_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_row(tmp_path, provider="claude")
    _caller(monkeypatch, [_host()])
    assert registry.codex_thread_for_session(SID, 999, tmp_path) is None


def test_process_lookup_error_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil
    from coordinator_core.session import core
    _write_row(tmp_path)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)

    def gone(pid):
        raise psutil.NoSuchProcess(pid)
    monkeypatch.setattr(psutil, "Process", gone)
    assert registry.codex_thread_for_session(SID, 999, tmp_path) is None
