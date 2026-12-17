"""Tests for Muse host_session_registry support."""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.session import core
from coordinator_core.session import host_session_registry as registry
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
    name = "agent-klabauter-muse-04-testbox"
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
    assert registry._MUSE_FLEET_ADDRESS.fullmatch(rec["name"]) is not None


def _mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str = "Machine-b.local", payload_name: str | None = None) -> dict:
    _isolate(tmp_path, monkeypatch, [_proc("muse", pid=602)])
    monkeypatch.setattr(registry.socket, "gethostname", lambda: host)
    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir(exist_ok=True)
    payload = {"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse"}
    if payload_name is not None:
        payload["name"] = payload_name
    return registry.register_current(payload)


def test_muse_mint_is_repo_muse_nn_box_with_the_short_device_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _mint(tmp_path, monkeypatch)
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*-muse-[0-9]{2,}-[a-z0-9][a-z0-9-]*", rec["name"])
    assert rec["name"] == "agent-klabauter-muse-01-machine-b"
    assert len(rec["name"]) <= 64


def test_muse_mint_ignores_a_router_or_legacy_payload_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _mint(tmp_path, monkeypatch, payload_name="lilac-intruder")
    assert registry._MUSE_FLEET_ADDRESS.fullmatch(rec["name"])
    other = tmp_path / "other"
    other.mkdir()
    rec2 = _mint(other, monkeypatch, payload_name="muse-agent-klabauter-5a1c0de2")
    assert registry._MUSE_FLEET_ADDRESS.fullmatch(rec2["name"])
    other2 = tmp_path / "other2"
    other2.mkdir()
    rec3 = _mint(other2, monkeypatch, payload_name="agent-klabauter-muse-mac-mini-7")
    assert registry._MUSE_FLEET_ADDRESS.fullmatch(rec3["name"])


def test_a_legacy_muse_row_makes_the_next_mint_use_the_next_sequence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("muse", pid=602)])
    directory = tmp_path / "host-sessions" / "muse"
    directory.mkdir(parents=True)
    (directory / "5a1c0de2-9999-4222-8333-444455556666.json").write_text(
        json.dumps({"name": "agent-klabauter-muse-mac-mini-7"}), encoding="utf-8")
    rec = _mint(tmp_path, monkeypatch)
    assert rec["name"] == "agent-klabauter-muse-08-machine-b"


def test_an_existing_legacy_muse_row_keeps_its_name_on_the_next_register(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("muse", pid=602)])
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "Machine-b.local")
    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir()
    directory = tmp_path / "host-sessions" / "muse"
    directory.mkdir(parents=True)
    legacy = "agent-klabauter-muse-mac-mini-7"
    (directory / f"{SID_MUSE}.json").write_text(json.dumps(
        {"address_version": 1, "schema_version": 1, "provider": "muse", "session_id": SID_MUSE,
         "name": legacy, "box": "Machine-b.local"}), encoding="utf-8")
    rec = registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse"})
    assert rec["name"] == legacy


def test_muse_mint_past_99_is_three_digits_and_a_maximal_repo_and_box_stay_within_64(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("muse", pid=602)])
    directory = tmp_path / "host-sessions" / "muse"
    directory.mkdir(parents=True)
    (directory / "5a1c0de2-9999-4222-8333-444455556666.json").write_text(
        json.dumps({"name": "repo-muse-99-box"}), encoding="utf-8")
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "b" * 40 + ".local")
    cwd = tmp_path / ("r" * 40)
    cwd.mkdir()
    rec = registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse"})
    assert rec["name"] == f"{'r' * 20}-muse-100-{'b' * 12}"
    assert len(rec["name"]) <= 64
    assert registry._MUSE_FLEET_ADDRESS.fullmatch(rec["name"])


def test_a_fleet_name_with_a_digit_ending_box_reads_as_fleet_not_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "repo-muse-03-mac-mini-7"
    assert registry._muse_sequence(name) == 3
    assert registry._muse_sequence("agent-klabauter-muse-mac-mini-7") == 7
    assert registry._valid_address_name(name, "muse")
    assert not registry._valid_address_name("agent-klabauter-codex-03-box", "muse")
    _isolate(tmp_path, monkeypatch, [_proc("muse", pid=602)])
    directory = tmp_path / "host-sessions" / "muse"
    directory.mkdir(parents=True)
    (directory / "5a1c0de2-9999-4222-8333-444455556666.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    assert _mint(tmp_path, monkeypatch)["name"] == "agent-klabauter-muse-04-machine-b"


def test_muse_without_a_muse_ancestor_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch, [_proc("zsh", pid=600), _proc("vibe", pid=603)])
    cwd = tmp_path / "repo"
    cwd.mkdir()
    with pytest.raises(ValueError, match="no observed Muse ancestor"):
        registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse"})


def _live_host(name: str, argv: list[str], running: bool = True):
    return SimpleNamespace(pid=601, name=lambda: name, cmdline=lambda: list(argv),
                           create_time=lambda: 1700000000.0, is_running=lambda: running)


def _unknown_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _isolate(tmp_path, monkeypatch, [_proc("muse-bin-1.2.3", ["muse-bin-1.2.3", "-p", "task"], pid=601)])
    rec = registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse",
                                    "hook_event_name": "SessionStart", "source": "startup"})
    assert rec["role"] == "unknown"
    return cwd


def test_register_current_records_em_for_a_shimmed_interactive_muse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _isolate(tmp_path, monkeypatch, [_proc("muse-bin-1.2.3", ["muse-bin-1.2.3", "--contributor-mode", "off"], pid=601)])
    rec = registry.register_current({"session_id": SID_MUSE, "cwd": str(cwd), "provider": "muse",
                                    "hook_event_name": "SessionStart", "source": "startup"})
    assert rec["role"] == "em"


def test_adopt_muse_session_rebinds_an_unknown_row_from_a_live_interactive_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    _unknown_row(tmp_path, monkeypatch)
    host = _live_host("muse-bin-1.2.3", ["muse-bin-1.2.3", "--contributor-mode", "off"])
    monkeypatch.setattr(psutil, "Process", lambda pid: host)
    row = registry.adopt_muse_session(SID_MUSE, {})
    assert row is not None and row["role"] == "em"


@pytest.mark.parametrize("name,argv,running", [
    ("muse-bin-1.2.3", ["muse-bin-1.2.3", "-p", "task"], True),
    ("muse-bin-1.2.3", ["muse-bin-1.2.3", "exec", "task"], True),
    ("muse-bin-1.2.3", ["muse-bin-1.2.3", "--contributor-mode", "off"], False),
    ("bash", ["bash"], True),
])
def test_adopt_muse_session_leaves_a_headless_dead_or_foreign_host_unadopted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, argv: list[str], running: bool) -> None:
    import psutil

    _unknown_row(tmp_path, monkeypatch)
    host = _live_host(name, argv, running)
    monkeypatch.setattr(psutil, "Process", lambda pid: host)
    assert registry.adopt_muse_session(SID_MUSE, {}) is None


def _ancestry(monkeypatch: pytest.MonkeyPatch, nodes: list) -> None:
    """Make psutil.Process(<this pid>) a python leaf whose .parent() chain is `nodes`, nearest first."""
    import psutil

    leaf = SimpleNamespace(pid=900, name=lambda: "python", cmdline=lambda: ["python"], parent=lambda: None,
                           create_time=lambda: 1700000000.0, is_running=lambda: True)
    chain = [leaf, *nodes]
    for here, above in zip(chain, chain[1:]):
        here.parent = lambda above=above: above
    monkeypatch.setattr(psutil, "Process", lambda pid=None: leaf)


def _node(name, argv, *, pid, cwd, denied=False):
    import psutil

    def deny():
        raise psutil.AccessDenied(pid)

    return SimpleNamespace(pid=pid, name=deny if denied else (lambda: name), cmdline=deny if denied else (lambda: list(argv)),
                           cwd=deny if denied else (lambda: cwd), create_time=lambda: 1700000000.0,
                           is_running=lambda: True, parent=lambda: None)


_EM_ARGV = ["muse-bin-1.4.25-R9361.1", "--contributor-mode", "off"]


def _bootstrap_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nodes_for) -> Path:
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _isolate(tmp_path, monkeypatch, [])
    _ancestry(monkeypatch, nodes_for(str(cwd)))
    return cwd


def test_adopt_muse_session_bootstraps_a_missing_row_from_the_live_muse_ancestor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd = _bootstrap_setup(tmp_path, monkeypatch, lambda c: [
        _node("sh", ["sh"], pid=814261, cwd=c),
        _node("systemd", [], pid=1, cwd=c, denied=True),
        _node("muse-bin-1.4.25-R9361.1", _EM_ARGV, pid=334265, cwd=c),
        _node("muse-coordinator", ["muse-coordinator"], pid=334253, cwd=c)])
    row = registry.adopt_muse_session(SID_MUSE, {"MUSE_SESSION_ID": SID_MUSE})
    assert row is not None and row["role"] == "em" and row["pid"] == 334265
    assert row["cwd"] == str(cwd.resolve())
    found = registry.lookup(SID_MUSE)
    assert found is not None and found["role"] == "em"


@pytest.mark.parametrize("argv", [["muse-bin-1.4.25", "-p", "task"], ["muse-bin-1.4.25", "exec", "task"]])
def test_adopt_muse_session_does_not_bootstrap_from_a_headless_host(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    _bootstrap_setup(tmp_path, monkeypatch, lambda c: [_node("muse-bin-1.4.25", argv, pid=601, cwd=c)])
    assert registry.adopt_muse_session(SID_MUSE, {"MUSE_SESSION_ID": SID_MUSE}) is None
    assert registry.lookup(SID_MUSE) is None


def test_adopt_muse_session_does_not_bootstrap_without_a_muse_ancestor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bootstrap_setup(tmp_path, monkeypatch, lambda c: [_node("bash", ["bash"], pid=601, cwd=c)])
    assert registry.adopt_muse_session(SID_MUSE, {"MUSE_SESSION_ID": SID_MUSE}) is None


@pytest.mark.parametrize("env", [{}, {"MUSE_SESSION_ID": "00000000-0000-4000-8000-000000000001"}])
def test_adopt_muse_session_does_not_bootstrap_for_a_session_id_not_carried_as_musess_own(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict) -> None:
    _bootstrap_setup(tmp_path, monkeypatch, lambda c: [_node("muse-bin-1.4.25", _EM_ARGV, pid=601, cwd=c)])
    assert registry.adopt_muse_session(SID_MUSE, env) is None


def test_adopt_muse_session_nearest_muse_host_wins_over_an_outer_interactive_one(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bootstrap_setup(tmp_path, monkeypatch, lambda c: [
        _node("muse-bin-1.4.25", ["muse-bin-1.4.25", "-p", "task"], pid=601, cwd=c),
        _node("muse-bin-1.4.25", _EM_ARGV, pid=602, cwd=c)])
    assert registry.adopt_muse_session(SID_MUSE, {"MUSE_SESSION_ID": SID_MUSE}) is None


def test_adopt_muse_session_host_cwd_denied_binds_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    def deny():
        raise psutil.AccessDenied(601)

    host = _node("muse-bin-1.4.25", _EM_ARGV, pid=601, cwd="")
    host.cwd = deny
    _bootstrap_setup(tmp_path, monkeypatch, lambda c: [host])
    assert registry.adopt_muse_session(SID_MUSE, {"MUSE_SESSION_ID": SID_MUSE}) is None
