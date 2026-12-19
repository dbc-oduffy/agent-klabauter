"""Agy external_registry, harness_registry, and agent_role parity pins."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.session import agent_role, core, external_registry as registry, harness_registry

SID_AGY = "5f30ae34-9887-4080-8d72-e61aaac0cedb"
SID_CODEX = "00000000-0000-4000-8000-0000000000bb"


def proc(name: str, cmdline=(), pid: int = 234) -> SimpleNamespace:
    return SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(cmdline), create_time=lambda: 789)


@pytest.mark.parametrize("name", ["agy", "agy.exe", "agy-daemon", "agy_daemon", "antigravity-ls"])
def test_agy_host_shapes_qualify(name: str) -> None:
    assert registry._is_agy_host(proc(name))


@pytest.mark.parametrize("name", ["codex", "node", "python3", "zsh", "ragy"])
def test_non_agy_processes_are_refused(name: str) -> None:
    assert not registry._is_agy_host(proc(name))


def test_find_agy_host_prefers_cli_over_daemon() -> None:
    daemon = proc("antigravity-ls", ["antigravity-ls"], pid=10)
    cli = proc("agy", ["agy"], pid=20)
    assert registry._find_agy_host([proc("zsh"), daemon, cli]) is cli
    assert registry._find_agy_host([proc("zsh"), daemon]) is daemon


@pytest.mark.parametrize("argv,expected", [
    (["agy"], "em"),
    (["agy", "chat"], "em"),
    (["agy-daemon"], "em"),
    (["agy", "-p", "do work"], "unknown"),
    (["agy", "--print", "do work"], "unknown"),
    (["agy", "--print=json", "do work"], "unknown"),
    (["agy", "plugin", "list"], "unknown"),
    (["agy", "--help"], "unknown"),
    ([], "unknown"),
])
def test_observed_agy_audience_classifies_interactive_vs_headless(argv, expected) -> None:
    assert agent_role.observed_agy_audience(argv) == expected
    payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": SID_AGY}
    assert agent_role.classify(payload, {}, **agent_role.observed_agy_launch(argv)) == expected


def test_agy_worker_env_and_subagent_override_interactive_em() -> None:
    payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": SID_AGY}
    launch = agent_role.observed_agy_launch(["agy"])
    assert agent_role.classify(payload, {"COORDINATOR_AGENT_WORKER": "1"}, **launch) == "worker"
    assert agent_role.classify(payload, {"COORDINATOR_AGENT_ROLE": "worker"}, **launch) == "worker"
    assert agent_role.classify({**payload, "agent_id": "sub-1"}, {}, **launch) == "worker"


def test_agy_register_lookup_snapshot_harness_and_unregister(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: None)

    cwd = tmp_path / "alpha-repo"
    cwd.mkdir()

    # Register Agy with fleet-shaped preferred name
    agy_parents = [proc("zsh"), proc("agy", ["agy"], pid=301)]
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: agy_parents))
    agy_name = "fleet-claude-agy-04-hostb"
    agy_rec = registry.register_current({
        "session_id": SID_AGY,
        "cwd": str(cwd),
        "provider": "agy",
        "name": agy_name,
        "hook_event_name": "SessionStart",
        "source": "startup",
    })
    assert agy_rec["provider"] == "agy"
    assert agy_rec["role"] == "em"
    assert agy_rec["name"] == agy_name
    assert agy_rec["address_version"] == 1
    assert (tmp_path / "host-sessions" / "agy" / f"{SID_AGY}.json").is_file()

    # Register Codex beside it
    codex_parents = [proc("zsh"), proc("codex", ["codex"], pid=302)]
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: codex_parents))
    codex_rec = registry.register_current({
        "session_id": SID_CODEX,
        "cwd": str(cwd),
        "hook_event_name": "SessionStart",
        "source": "startup",
    })
    assert codex_rec["provider"] == "codex"

    # Multi-provider lookup + snapshot + harness_registry + role_for_caller
    assert registry.lookup(SID_AGY)["name"] == agy_name
    assert registry.lookup(SID_CODEX)["provider"] == "codex"
    snap = registry.snapshot()
    assert set(snap) == {SID_AGY, SID_CODEX}
    assert agent_role.role_for_caller({}, SID_AGY) == "em"

    hsnap = harness_registry.snapshot()
    assert hsnap[SID_AGY].provider == "agy"
    assert hsnap[SID_AGY].name == agy_name
    assert hsnap[SID_CODEX].provider == "codex"

    # Unregister marks Agy ended without touching Codex
    registry.unregister(SID_AGY)
    assert registry.is_ended(SID_AGY) is True
    assert registry.lookup(SID_AGY) is None
    assert registry.lookup(SID_CODEX) is not None


def test_agy_without_preferred_name_allocates_sequence_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [proc("agy", ["agy"], pid=401)]))
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "Machine-b.local")
    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir()
    rec = registry.register_current({
        "conversationId": SID_AGY,
        "cwd": str(cwd),
        "provider": "agy",
        "hook_event_name": "SessionStart",
        "source": "startup",
    })
    assert registry._AGY_FLEET_ADDRESS.fullmatch(rec["name"]) is not None
    assert rec["name"] == "agent-klabauter-agy-01-machine-b"


def test_agy_mint_ignores_router_or_legacy_payload_name_and_advances_legacy_sequence(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [proc("agy", ["agy"], pid=401)]))
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "Machine-b.local")
    folder = tmp_path / "host-sessions" / "agy"
    folder.mkdir(parents=True)
    (folder / "5f30ae34-9999-4080-8d72-e61aaac0cedb.json").write_text(
        json.dumps({"name": "agent-klabauter-agy-mac-mini-7"}), encoding="utf-8")
    (folder / "5f30ae34-8888-4080-8d72-e61aaac0cedb.json").write_text(
        json.dumps({"name": "agent-klabauter-agy-03-mac-mini-7"}), encoding="utf-8")
    cwd = tmp_path / "agent-klabauter"
    cwd.mkdir()
    rec = registry.register_current({
        "session_id": SID_AGY,
        "cwd": str(cwd),
        "provider": "agy",
        "name": "agy-session-69964664ef-on-machine-b",
        "hook_event_name": "SessionStart",
        "source": "startup",
    })
    assert rec["name"] == "agent-klabauter-agy-08-machine-b"

    # Retained legacy row keeps its existing name on re-register rather than renaming mid-session.
    sid_legacy = "5f30ae34-7777-4080-8d72-e61aaac0cedb"
    legacy_name = "agy-agent-klabauter-69964664ef-on-machine-b"
    (folder / f"{sid_legacy}.json").write_text(json.dumps({
        "address_version": 1, "schema_version": 1, "provider": "agy", "session_id": sid_legacy,
        "name": legacy_name, "box": "Machine-b.local"}), encoding="utf-8")
    kept = registry.register_current({
        "session_id": sid_legacy, "cwd": str(cwd), "provider": "agy",
        "hook_event_name": "SessionStart", "source": "startup"})
    assert kept["name"] == legacy_name


_LAUNCHES = {
    "windows": ("agy.exe", ["agy.exe", "--dangerously-skip-permissions"]),
    "macos": ("agy", ["agy", "--dangerously-skip-permissions"]),
}


def _leg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, argv, *, pid: int = 501, created: float = 1.0):
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    cwd = tmp_path / "work"
    cwd.mkdir()
    legs = tmp_path / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True)
    (legs / f"{SID_AGY}.json").write_text(
        '{"pid": 9, "conversation": "%s", "agy_pid": %d, "cwd": %s}' % (SID_AGY, pid, __import__("json").dumps(str(cwd))),
        encoding="utf-8")
    host = SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(argv), create_time=lambda: created)
    monkeypatch.setattr(psutil, "Process", lambda p: host)
    return legs


@pytest.mark.parametrize("shape", ["windows", "macos"])
def test_adopt_agy_leg_binds_an_interactive_conversation_whose_hook_never_registered(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    name, argv = _LAUNCHES[shape]
    _leg(tmp_path, monkeypatch, name, argv)
    assert registry.lookup(SID_AGY) is None
    assert agent_role.role_for_caller({}, SID_AGY) == "unknown"
    row = registry.adopt_agy_leg(SID_AGY, {})
    assert row is not None and row["provider"] == "agy" and row["role"] == "em" and row["pid"] == 501
    assert agent_role.role_for_caller({}, SID_AGY) == "em"


@pytest.mark.parametrize("name,argv,created", [
    ("agy", ["agy", "-p", "do work"], 1.0),            # headless run is classified unknown, never em
    ("python", ["python"], 1.0),                        # pid reused by a non-agy process
    ("agy", ["agy"], 4102444800.0),                     # process born after the leg record: reused pid
])
def test_adopt_agy_leg_refuses_unobserved_or_headless_evidence(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name, argv, created) -> None:
    _leg(tmp_path, monkeypatch, name, argv, created=created)
    row = registry.adopt_agy_leg(SID_AGY, {})
    assert row is None or row["role"] != "em"
    assert agent_role.role_for_caller({}, SID_AGY) != "em"


def _register_em_then(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless_argv) -> dict:
    import json
    import psutil

    legs = _leg(tmp_path, monkeypatch, "agy", ["agy"], pid=601)
    cwd = str(tmp_path / "work")
    em_host = proc("agy", ["agy"], pid=601)
    registry.register_current({"session_id": SID_AGY, "cwd": cwd, "provider": "agy", "hook_event_name": "SessionStart",
                               "source": "startup"}, host_process=em_host)
    assert registry.lookup(SID_AGY)["role"] == "em"
    headless = proc("agy", headless_argv, pid=602)
    monkeypatch.setattr(psutil, "Process", lambda p: headless)
    (legs / f"{SID_AGY}.json").write_text(
        json.dumps({"conversation": SID_AGY, "agy_pid": 602, "cwd": cwd}), encoding="utf-8")
    return {"cwd": cwd, "headless": headless}


def test_headless_register_never_demotes_a_live_em_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _register_em_then(tmp_path, monkeypatch, ["agy", "-p", "notice"])
    row = registry.register_current({"session_id": SID_AGY, "cwd": ctx["cwd"], "provider": "agy",
                                     "hook_event_name": "SessionStart", "source": "startup"},
                                    host_process=ctx["headless"])
    assert row["role"] == "em" and row["pid"] == 601
    assert registry.lookup(SID_AGY)["role"] == "em"


def test_adopt_agy_leg_never_demotes_a_live_em_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _register_em_then(tmp_path, monkeypatch, ["agy", "-p", "notice"])
    registry.adopt_agy_leg(SID_AGY, {})
    assert registry.lookup(SID_AGY)["role"] == "em"


def test_headless_register_over_a_dead_em_row_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _register_em_then(tmp_path, monkeypatch, ["agy", "-p", "notice"])
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: False)
    row = registry.register_current({"session_id": SID_AGY, "cwd": ctx["cwd"], "provider": "agy",
                                     "hook_event_name": "SessionStart", "source": "startup"},
                                    host_process=ctx["headless"])
    assert row["role"] == "unknown" and row["pid"] == 602


def test_lookup_heals_a_clobbered_row_whose_live_host_is_interactive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import psutil

    _leg(tmp_path, monkeypatch, "agy", ["agy"], pid=701)
    folder = tmp_path / "host-sessions" / "agy"
    folder.mkdir(parents=True)
    (folder / f"{SID_AGY}.json").write_text(json.dumps({
        "schema_version": 1, "session_id": SID_AGY, "provider": "agy", "pid": 701, "start_epoch": 1,
        "cwd": str(tmp_path), "name": "n", "role": "unknown", "observed_at": 1.0}), encoding="utf-8")
    assert registry.lookup(SID_AGY)["role"] == "em"
    monkeypatch.setattr(psutil, "Process", lambda p: proc("agy", ["agy", "-p", "x"], pid=701))
    assert registry.lookup(SID_AGY)["role"] == "unknown"


def test_adopt_agy_leg_without_a_leg_record_registers_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert registry.adopt_agy_leg(SID_AGY, {}) is None
    assert registry.lookup(SID_AGY) is None


def test_agy_register_without_agy_ancestor_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [proc("zsh"), proc("codex")]))
    cwd = tmp_path / "repo"
    cwd.mkdir()
    with pytest.raises(ValueError, match="no observed Agy ancestor"):
        registry.register_current({"session_id": SID_AGY, "cwd": str(cwd), "provider": "agy"}, tmp_path)


def _idle_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    settings = tmp_path / "settings"
    agy_root = tmp_path / "agy-root"
    (agy_root / "presence").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(agy_root))
    for var in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID",
                "COORDINATOR_JOB_MODE", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "Machine-b.local")
    return settings, agy_root


def _idle_host(name: str, argv, *, pid: int = 801, open_files=(), cwd: str | None = None):
    return SimpleNamespace(
        pid=pid,
        name=lambda: name,
        cmdline=lambda: list(argv),
        create_time=lambda: 789,
        open_files=lambda: [SimpleNamespace(path=str(p)) for p in open_files],
        cwd=lambda: cwd or "",
    )


@pytest.mark.parametrize("shape", ["windows", "macos"])
def test_adopt_idle_agy_session_enrolls_and_retains_fleet_address(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    import psutil

    _settings, agy_root = _idle_env(tmp_path, monkeypatch)
    name, argv = _LAUNCHES[shape]
    lock = agy_root / "presence" / f"{SID_AGY}.lock"
    lock.write_bytes(b"")
    repo = tmp_path / "experiments"
    repo.mkdir()
    host = _idle_host(name, argv, open_files=[lock], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [proc("zsh"), host]))

    row = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert row is not None
    assert row["session_id"] == SID_AGY
    assert row["role"] == "em"
    assert row["address_version"] == 1
    assert row["name"] == "experiments-agy-01-machine-b"
    assert registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}}) == row

    later = registry.register_current({
        "session_id": SID_AGY,
        "cwd": str(repo),
        "provider": "agy",
        "hook_event_name": "SessionStart",
        "source": "startup",
    }, host_process=host)
    assert later["name"] == "experiments-agy-01-machine-b"


def test_adopt_idle_agy_session_resolves_cwd_from_summaries_db_and_host_cwd(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    import psutil

    _settings, agy_root = _idle_env(tmp_path, monkeypatch)
    lock = agy_root / "presence" / f"{SID_AGY}.lock"
    lock.write_bytes(b"")
    repo = tmp_path / "experiments"
    repo.mkdir()
    summaries_db = agy_root / "conversation_summaries.db"
    con = sqlite3.connect(summaries_db)
    con.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, agent_name TEXT, workspace_uris TEXT)"
    )
    con.execute("INSERT INTO conversation_summaries VALUES (?, '', 0, '', ?)", (SID_AGY, f'["{repo.as_uri()}"]'))
    con.commit()
    con.close()

    host = _idle_host("agy", ["agy"], open_files=[lock], cwd=str(tmp_path / ".gemini" / "antigravity-cli"))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host]))
    row = registry.adopt_idle_agy_session({})
    assert row is not None and row["cwd"] == str(repo.resolve())

    # Without summaries db, falls back to host.cwd() outside ~/.gemini, and refuses ~/.gemini cwd.
    summaries_db.unlink()
    sid2 = "6f30ae34-9887-4080-8d72-e61aaac0cedb"
    lock2 = agy_root / "presence" / f"{sid2}.lock"
    lock.unlink()
    lock2.write_bytes(b"")
    gemini_dir = Path.home() / ".gemini" / "antigravity-cli"
    host_bad = _idle_host("agy", ["agy"], pid=802, open_files=[lock2], cwd=str(gemini_dir))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host_bad]))
    assert registry.adopt_idle_agy_session({}) is None


def test_adopt_idle_agy_session_fallback_probes_presence_locks_when_unambiguous(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    _settings, agy_root = _idle_env(tmp_path, monkeypatch)
    lock1 = agy_root / "presence" / f"{SID_AGY}.lock"
    lock2 = agy_root / "presence" / "6f30ae34-9887-4080-8d72-e61aaac0cedb.lock"
    lock1.write_bytes(b"")
    repo = tmp_path / "experiments"
    repo.mkdir()
    host = _idle_host("agy.exe", ["agy.exe"], open_files=[], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host]))
    monkeypatch.setattr(registry, "_presence_lock_held", lambda p: p == lock1)
    row = registry.adopt_idle_agy_session({})
    assert row is not None and row["session_id"] == SID_AGY

    # Two held locks -> ambiguous -> fail closed.
    lock2.write_bytes(b"")
    monkeypatch.setattr(registry, "_presence_lock_held", lambda p: True)
    assert registry.adopt_idle_agy_session({}, env={**__import__("os").environ}) is None


def test_adopt_idle_agy_session_fail_closed_exclusions(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    import psutil

    settings, agy_root = _idle_env(tmp_path, monkeypatch)
    lock1 = agy_root / "presence" / f"{SID_AGY}.lock"
    lock2 = agy_root / "presence" / "6f30ae34-9887-4080-8d72-e61aaac0cedb.lock"
    lock1.write_bytes(b"")
    repo = tmp_path / "experiments"
    repo.mkdir()

    # 1. Headless -p ancestor -> None
    headless = _idle_host("agy", ["agy", "-p", "prompt"], open_files=[lock1], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [headless]))
    assert registry.adopt_idle_agy_session({}) is None

    # 2. No agy ancestor -> None
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [proc("zsh")]))
    assert registry.adopt_idle_agy_session({}) is None

    # 3. Worker env markers -> None
    em_host = _idle_host("agy", ["agy"], open_files=[lock1], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [em_host]))
    for env_override in (
        {"COORDINATOR_AGENT_WORKER": "1"},
        {"COORDINATOR_AGENT_ROLE": "worker"},
        {"COORDINATOR_PARENT_SESSION_ID": "00000000-0000-4000-8000-000000000001"},
        {"ANTIGRAVITY_CONVERSATION_ID": SID_AGY, "ANTIGRAVITY_ROOT_CONVERSATION_ID": "00000000-0000-4000-8000-000000000001"},
    ):
        assert registry.adopt_idle_agy_session({}, env=env_override) is None

    # 4. Zero held locks -> reserves .idle-seats; multiple held locks -> None
    empty_host = _idle_host("agy", ["agy"], open_files=[], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [empty_host]))
    monkeypatch.setattr(registry, "_presence_lock_held", lambda p: False)
    reserved = registry.adopt_idle_agy_session({})
    assert reserved is not None and reserved["name"] == "experiments-agy-01-machine-b"
    (settings / "host-sessions" / "agy" / ".idle-seats" / f"{empty_host.pid}-{int(empty_host.create_time())}.json").unlink()

    multi_host = _idle_host("agy", ["agy"], open_files=[lock1, lock2], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [multi_host]))
    assert registry.adopt_idle_agy_session({}) is None

    # 5. Child conversation DB (parent_cascade_id) -> None
    convs = agy_root / "conversations"
    convs.mkdir()
    db = convs / f"{SID_AGY}.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"\n\x11parent_cascade_id\x12$parent",))
    con.commit()
    con.close()
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [em_host]))
    assert registry.adopt_idle_agy_session({}) is None
    db.unlink()

    # 6. Child conversation_summaries.db -> None
    sdb = agy_root / "conversation_summaries.db"
    con = sqlite3.connect(sdb)
    con.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, agent_name TEXT, workspace_uris TEXT)"
    )
    con.execute("INSERT INTO conversation_summaries VALUES (?, 'parent-1', 1, 'sub', '[]')", (SID_AGY,))
    con.commit()
    con.close()
    assert registry.adopt_idle_agy_session({}) is None
    assert not (settings / "host-sessions" / "agy" / f"{SID_AGY}.json").exists()


def test_adopt_idle_agy_session_reserves_idle_seat_on_missing_presence_and_claims_on_turn_1(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import shutil
    import psutil

    settings, agy_root = _idle_env(tmp_path, monkeypatch)
    shutil.rmtree(agy_root / "presence")
    repo = tmp_path / "experiments"
    repo.mkdir()
    host = _idle_host("agy", ["agy"], pid=901, open_files=[], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host]))

    first = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert first is not None
    assert first["name"] == "experiments-agy-01-machine-b"
    assert "session_id" not in first
    seat_file = settings / "host-sessions" / "agy" / ".idle-seats" / f"{host.pid}-{int(host.create_time())}.json"
    assert seat_file.is_file()
    assert json.loads(seat_file.read_text(encoding="utf-8"))["name"] == "experiments-agy-01-machine-b"

    # Idempotent across repeated idle ticks.
    second = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert second == first

    # Turn-1 registration claims the reserved fleet name and unlinks .idle-seats.
    registered = registry.register_current({
        "session_id": SID_AGY,
        "cwd": str(repo),
        "provider": "agy",
        "hook_event_name": "SessionStart",
        "source": "startup",
    }, host_process=host)
    assert registered["name"] == "experiments-agy-01-machine-b"
    assert not seat_file.exists()


def test_adopt_idle_agy_session_idle_seats_prevent_sequence_reuse_across_windows(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    _settings, _agy_root = _idle_env(tmp_path, monkeypatch)
    repo = tmp_path / "experiments"
    repo.mkdir()
    host1 = _idle_host("agy", ["agy"], pid=911, open_files=[], cwd=str(repo))
    host2 = _idle_host("agy", ["agy"], pid=912, open_files=[], cwd=str(repo))

    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host1]))
    seat1 = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert seat1 is not None and seat1["name"] == "experiments-agy-01-machine-b"

    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host2]))
    seat2 = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert seat2 is not None and seat2["name"] == "experiments-agy-02-machine-b"


def test_adopt_idle_agy_session_zero_locks_prefers_unique_live_host_row_and_fails_on_ambiguity(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    settings, _agy_root = _idle_env(tmp_path, monkeypatch)
    repo = tmp_path / "experiments"
    repo.mkdir()
    host = _idle_host("agy", ["agy"], pid=921, open_files=[], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host]))

    row1 = registry.register_current({
        "session_id": SID_AGY,
        "cwd": str(repo),
        "provider": "agy",
        "hook_event_name": "SessionStart",
        "source": "startup",
    }, host_process=host)
    adopted = registry.adopt_idle_agy_session({})
    assert adopted is not None
    assert adopted["session_id"] == SID_AGY
    assert adopted["name"] == row1["name"]
    assert not (settings / "host-sessions" / "agy" / ".idle-seats").exists()

    # Second live un-ended row for the same (pid, start_epoch) -> fail closed (None).
    sid2 = "6f30ae34-9887-4080-8d72-e61aaac0cedb"
    registry.register_current({
        "session_id": sid2,
        "cwd": str(repo),
        "provider": "agy",
        "hook_event_name": "SessionStart",
        "source": "startup",
    }, host_process=host)
    assert registry.adopt_idle_agy_session({}) is None


def test_adopt_idle_agy_session_fallback_skips_foreign_pid_locks(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    _settings, agy_root = _idle_env(tmp_path, monkeypatch)
    repo = tmp_path / "experiments"
    repo.mkdir()
    foreign_sid = "6f30ae34-9887-4080-8d72-e61aaac0cedb"
    foreign_lock = agy_root / "presence" / f"{foreign_sid}.lock"
    foreign_lock.write_bytes(b"")

    foreign_host = _idle_host("agy.exe", ["agy.exe"], pid=931, open_files=[foreign_lock], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [foreign_host]))
    foreign_row = registry.register_current({
        "session_id": foreign_sid,
        "cwd": str(repo),
        "provider": "agy",
        "hook_event_name": "SessionStart",
        "source": "startup",
    }, host_process=foreign_host)

    # New window with 0 own locks must skip foreign_lock and reserve an idle seat instead of stealing.
    new_host = _idle_host("agy.exe", ["agy.exe"], pid=932, open_files=[], cwd=str(repo))
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [new_host]))
    monkeypatch.setattr(registry, "_presence_lock_held", lambda p: True)
    seat = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert seat is not None
    assert "session_id" not in seat
    assert seat["pid"] == 932
    assert seat["name"] != foreign_row["name"]

    # If new_host also has its own unbound lock, foreign_lock is skipped so no multi-lock collision occurs.
    own_lock = agy_root / "presence" / f"{SID_AGY}.lock"
    own_lock.write_bytes(b"")
    adopted = registry.adopt_idle_agy_session({"workspace": {"project_dir": str(repo)}})
    assert adopted is not None
    assert adopted["session_id"] == SID_AGY

