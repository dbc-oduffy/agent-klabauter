"""register_current resolves the Codex ancestor from `host_pid` and classifies against `env`, not the engine's own."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from coordinator_core.session import external_registry as registry
from coordinator_core.session import host_session_registry as host_registry

SID = "00000000-0000-4000-8000-0000000000bb"
PARENT = "00000000-0000-4000-8000-0000000000cc"


def _proc(name, cmdline=(), pid=123):
    return SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(cmdline), create_time=lambda: 456)


def _register(tmp_path, monkeypatch, **kwargs):
    import psutil
    seen = []

    def fake_process(pid):
        seen.append(pid)
        return SimpleNamespace(parents=lambda: [_proc("zsh"), _proc("codex", ["codex"], pid=77)])

    monkeypatch.setattr(psutil, "Process", fake_process)
    cwd = tmp_path / "repo"
    cwd.mkdir(exist_ok=True)
    payload = {"session_id": SID, "cwd": str(cwd), "hook_event_name": "SessionStart"}
    return registry.register_current(payload, tmp_path, **kwargs), seen


def test_host_pid_selects_the_process_whose_ancestors_are_searched(tmp_path, monkeypatch) -> None:
    record, seen = _register(tmp_path, monkeypatch, host_pid=4242, env={})
    assert seen == [4242]
    assert record["pid"] == 77


def test_default_host_pid_is_this_process(tmp_path, monkeypatch) -> None:
    import os
    _, seen = _register(tmp_path, monkeypatch)
    assert seen == [os.getpid()]


def test_env_argument_drives_role_and_parent_not_os_environ(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "00000000-0000-4000-8000-0000000000dd")
    record, _ = _register(
        tmp_path, monkeypatch, host_pid=1,
        env={"COORDINATOR_AGENT_ROLE": "reviewer", "COORDINATOR_PARENT_SESSION_ID": PARENT})
    assert record["role"] == "reviewer"
    assert record["parent_session_id"] == PARENT


def test_host_pid_and_env_are_keyword_only() -> None:
    with pytest.raises(TypeError):
        registry.register_current({}, None, 1)  # type: ignore[misc]


def test_codex_teammate_roles_map_aliases_to_two_roles() -> None:
    assert set(registry._CODEX_TEAMMATE_ROLES.values()) == {"fleet-watch", "group-em-assistant"}


def test_register_codex_teammate_ignores_an_unnamed_agent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    registry.register_codex_teammate({"agent_type": "worker", "agent_id": SID}, host_pid=1)
    assert not list(tmp_path.rglob("*.json"))


def test_close_codex_teammate_ignores_a_subagent_caller(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    registry.close_codex_teammate({"agent_id": SID, "tool_name": "close_agent"}, host_pid=1)
    assert not list(tmp_path.rglob("*.json"))


def test_codex_writers_share_allocation_through_publication(tmp_path, monkeypatch) -> None:
    import psutil

    monkeypatch.setattr(psutil, "Process", lambda _: SimpleNamespace(
        parents=lambda: [_proc("codex", ["codex"], pid=77)]))
    monkeypatch.setattr(host_registry.socket, "gethostname", lambda: "box")
    draws = iter(("u81", "u81", "8bd"))
    monkeypatch.setattr(host_registry, "_draw_codex_suffix", lambda: next(draws))
    ready, publish, second_started = Event(), Event(), Event()
    original_write = registry.atomic_write_bytes
    target = tmp_path / f"{SID}.json"

    def pause_publication(path, data, **kwargs):
        if path == target:
            ready.set()
            assert publish.wait(2)
        return original_write(path, data, **kwargs)

    def register_second():
        second_started.set()
        return host_registry.register_current({"session_id": PARENT, "cwd": str(tmp_path)}, tmp_path, env={})

    monkeypatch.setattr(registry, "atomic_write_bytes", pause_publication)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(registry.register_current, {"session_id": SID, "cwd": str(tmp_path)}, tmp_path, env={})
        try:
            assert ready.wait(2)
            with pytest.raises(host_registry.LockTimeout):
                with host_registry.codex_address_lock(tmp_path, "codex", timeout=0):
                    pytest.fail("Codex namespace unlocked before row publication")
            second = pool.submit(register_second)
            assert second_started.wait(2)
            assert list(tmp_path.glob("*.json")) == []
        finally:
            publish.set()
        rows = (first.result(), second.result())
    assert [row["name"].rsplit("-", 1)[-1] for row in rows] == ["u81", "8bd"]
    for row in rows:
        assert json.loads((tmp_path / f'{row["session_id"]}.json').read_bytes()) == row
