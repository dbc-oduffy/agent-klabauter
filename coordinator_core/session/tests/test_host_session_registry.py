"""register_current resolves the Codex ancestor from `host_pid` and classifies against `env`, not the engine's own."""
import json
from types import SimpleNamespace

import pytest

from coordinator_core.session import host_session_registry as registry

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


def _alias_rows(folder, count):
    import json
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"{i:08d}-0000-4000-8000-000000000000.json").write_text(
            json.dumps({"name": f"repo-grok-box-{i + 1}"}) + "\n", encoding="utf-8")


def _allocated_name(folder, monkeypatch):
    monkeypatch.setattr(registry, "_ALIAS_NAME_CACHE", {})
    return registry._allocate_address(folder, str(folder.parent / "work"), provider="grok")["name"]


@pytest.mark.parametrize("damage", ["missing", "truncated", "stale", "garbage_rows"])
def test_a_damaged_alias_index_allocates_the_same_address_as_a_full_scan(tmp_path, monkeypatch, damage) -> None:
    import json
    count = registry._ALIAS_INDEX_REBUILD_ROWS + 10
    full = tmp_path / "full"
    _alias_rows(full, count)
    expected = _allocated_name(full, monkeypatch)

    indexed = tmp_path / "indexed"
    _alias_rows(indexed, count)
    monkeypatch.setattr(registry, "_ALIAS_NAME_CACHE", {})
    registry._alias_names(indexed)
    index = indexed / registry._ALIAS_INDEX_FILE
    assert index.is_file()
    good = index.read_bytes()
    if damage == "missing":
        index.unlink()
    elif damage == "truncated":
        index.write_bytes(good[: len(good) // 2])
    elif damage == "stale":
        document = json.loads(good)
        document["rows"] = {n: [0, 0, "repo-grok-box-1"] for n in document["rows"]}
        index.write_text(json.dumps(document), encoding="utf-8")
    else:
        index.write_text(json.dumps({"rows": {"x.json": "nope", "y.json": [1]}}), encoding="utf-8")
    assert _allocated_name(indexed, monkeypatch) == expected


def test_codex_collision_exhaustion_leaves_no_row_and_can_retry(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "box")
    legacy = tmp_path / f"{PARENT}.json"
    legacy.write_text(json.dumps({"name": "repo-codex-box-293"}), encoding="utf-8")
    original = legacy.read_bytes()
    monkeypatch.setattr(registry, "_draw_codex_suffix", lambda: "293")
    with pytest.raises(registry.CodexAddressExhausted):
        _register(tmp_path, monkeypatch, env={})
    assert not (tmp_path / f"{SID}.json").exists()
    assert legacy.read_bytes() == original
    monkeypatch.setattr(registry, "_draw_codex_suffix", lambda: "abc")
    row, _ = _register(tmp_path, monkeypatch, env={})
    assert row["name"] == "repo-codex-box-abc"
    monkeypatch.setattr(registry, "_draw_codex_suffix", lambda: pytest.fail("retained name was redrawn"))
    assert _register(tmp_path, monkeypatch, env={})[0]["name"] == row["name"]


def test_codex_skips_configured_names_targets_and_aliases(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "box")
    config = tmp_path / "unimatrix" / "peers.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"peers": [{
        "name": "repo-codex-box-u81", "vendor": "codex", "target": "repo-codex-box-293",
        "aliases": ["repo-codex-box-8bd"],
    }]}), encoding="utf-8")
    draws = iter(("u81", "8bd", "293", "000"))
    monkeypatch.setattr(registry, "_draw_codex_suffix", lambda: next(draws))
    destination = registry.registry_dir()
    destination.mkdir(parents=True)
    row, _ = _register(destination, monkeypatch, env={})
    assert row["name"] == "repo-codex-box-000"
