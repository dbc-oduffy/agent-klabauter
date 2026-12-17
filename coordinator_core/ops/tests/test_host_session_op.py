"""host_session.handle: dispatch per event, caller-supplied env and pid, notices on registry failure."""
from __future__ import annotations

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import host_session as op

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list:
    log: list = []
    from coordinator_core.session import host_session_registry
    from coordinator_core.host_hooks import codex_lifecycle, session_context
    monkeypatch.setattr(host_session_registry, "unregister", lambda sid, **kw: log.append(("unregister", sid, kw)))
    monkeypatch.setattr(host_session_registry, "register_current", lambda payload, **kw: log.append(("register", payload, kw)))
    monkeypatch.setattr(session_context, "context", lambda payload, env, **kw: log.append(("context", payload, env, kw)) or {"ctx": 1})
    monkeypatch.setattr(codex_lifecycle, "handle", lambda payload, env, **kw: log.append(("handle", payload, env)) or {"h": 1})
    monkeypatch.setattr(op, "_observed_launch", lambda pid, ancestors=None: {"native_main": True})
    return log


def _call(event: str, payload: dict | None = None, env: dict | None = None, pid: int = 4242) -> dict:
    return op.handle({"event": event, "payload": {"session_id": SID, "cwd": "/w", **(payload or {})},
                      "env": env if env is not None else {"K": "v", "N": 3}, "caller_pid": pid})


def test_session_end_unregisters_and_renders_nothing(calls):
    assert _call("SessionEnd") == {"output": {}, "notices": []}
    assert [c[0] for c in calls] == ["unregister"] and calls[0][1] == SID


def test_top_level_session_start_registers_with_caller_pid_and_env_then_context(calls):
    assert _call("SessionStart") == {"output": {"ctx": 1}, "notices": []}
    assert [c[0] for c in calls] == ["register", "context"]
    assert calls[0][2] == {"host_pid": 4242, "env": {"K": "v"}, "ancestors": None}
    assert calls[1][2] == {"K": "v"} and calls[1][3] == {"observed": {"native_main": True}}


def test_subagent_session_start_and_subagent_start_never_register(calls):
    _call("SessionStart", {"agent_id": "a"})
    _call("SubagentStart")
    assert [c[0] for c in calls] == ["context", "context"]


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "PreCompact", "PostCompact"])
def test_other_events_go_to_the_lifecycle_handler_with_caller_env(calls, event):
    assert _call(event) == {"output": {"h": 1}, "notices": []}
    assert calls[0][0] == "handle" and calls[0][1]["hook_event_name"] == event and calls[0][2] == {"K": "v"}


def test_registry_failure_is_a_notice_and_context_still_returns(calls, monkeypatch):
    from coordinator_core.session import host_session_registry
    monkeypatch.setattr(host_session_registry, "register_current", lambda *a, **k: (_ for _ in ()).throw(ValueError("no observed Codex ancestor")))
    out = _call("SessionStart")
    assert out["output"] == {"ctx": 1}
    assert out["notices"] == ["host session registration unavailable: ValueError: no observed Codex ancestor"]


@pytest.mark.parametrize("params", [
    {"event": "Nope", "payload": {}, "env": {}, "caller_pid": 1},
    {"event": "Stop", "payload": [], "env": {}, "caller_pid": 1},
    {"event": "Stop", "payload": {}, "env": {}, "caller_pid": 0},
    {"event": "Stop", "payload": {}, "env": {}, "caller_pid": True},
    {"event": "Stop", "payload": {}, "env": {}, "caller_pid": 1, "extra": 1},
])
def test_bad_params_are_refused(calls, params):
    with pytest.raises(CallerFacingValidationError):
        op.handle(params)
    assert calls == []


def test_op_is_registered_in_every_surface():
    import json
    from pathlib import Path
    import coordinator_core.ops as ops  # noqa: F401 -- eager registration
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
    from coordinator_core.ipc import _REGISTRY
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP
    name = "host_session.handle"
    assert name in _REGISTRY and OP_MODULE_MAP[name] == "coordinator_core.ops.host_session"
    assert OP_CLASSIFICATION[name] is OpClass.MUTATING and _OP_KEY_SCOPE[name] == "none"
    catalog = json.loads((Path(op.__file__).parents[1] / "contract" / "op-catalog.json").read_text(encoding="utf-8"))
    assert name in {entry["name"] for entry in catalog["ops"]}


def test_real_register_current_resolves_host_from_caller_pid_and_env(tmp_path, monkeypatch):
    import os
    import psutil
    from coordinator_core.session import host_session_registry as reg

    class _Host:
        pid = 777

        def name(self):
            return "codex.exe"

        def create_time(self):
            return 1700000000.0

        def cmdline(self):
            return ["codex"]

    seen = {}

    class _Proc:
        def __init__(self, pid):
            seen["pid"] = pid

        def parents(self):
            return [_Host()]

    monkeypatch.setattr(psutil, "Process", _Proc)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    parent = "99999999-2222-3333-4444-555555555555"
    work = tmp_path / "w"
    work.mkdir()
    record = reg.register_current(
        {"session_id": SID, "cwd": str(work)}, tmp_path / "reg",
        host_pid=4242, env={"COORDINATOR_PARENT_SESSION_ID": parent})
    assert seen["pid"] == 4242 and record["pid"] == 777
    assert record["parent_session_id"] == parent
    assert os.getpid() != 4242


def _seed_alias_rows(folder, count):
    import json
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"{i:08d}-0000-0000-0000-000000000000.json").write_text(
            json.dumps({"name": f"repo-codex-box-{i + 1}"}) + "\n", encoding="utf-8")


def test_a_restarted_engine_reads_the_alias_index_not_every_row(tmp_path, monkeypatch):
    from pathlib import Path
    from coordinator_core.session import host_session_registry as reg
    folder = tmp_path / "reg"
    _seed_alias_rows(folder, reg._ALIAS_INDEX_REBUILD_ROWS + 20)
    monkeypatch.setattr(reg, "_ALIAS_NAME_CACHE", {})
    first = reg._alias_names(folder)
    assert len(first) == reg._ALIAS_INDEX_REBUILD_ROWS + 20 and (folder / reg._ALIAS_INDEX_FILE).is_file()
    monkeypatch.setattr(reg, "_ALIAS_NAME_CACHE", {})  # engine restart: no in-memory cache
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: reads.append(self.name) or real(self, *a, **k))
    assert sorted(reg._alias_names(folder)) == sorted(first)
    assert reads == [reg._ALIAS_INDEX_FILE]


def test_the_alias_index_never_hides_a_changed_or_new_row(tmp_path, monkeypatch):
    import json
    from coordinator_core.session import host_session_registry as reg
    folder = tmp_path / "reg"
    _seed_alias_rows(folder, reg._ALIAS_INDEX_REBUILD_ROWS + 5)
    monkeypatch.setattr(reg, "_ALIAS_NAME_CACHE", {})
    reg._alias_names(folder)
    monkeypatch.setattr(reg, "_ALIAS_NAME_CACHE", {})
    (folder / "00000001-0000-0000-0000-000000000000.json").write_text(
        json.dumps({"name": "repo-codex-box-9000", "pad": "x"}) + "\n", encoding="utf-8")
    (folder / "ffffffff-0000-0000-0000-000000000000.json").write_text(
        json.dumps({"name": "repo-codex-box-9001"}) + "\n", encoding="utf-8")
    names = reg._alias_names(folder)
    assert "repo-codex-box-9000" in names and "repo-codex-box-9001" in names and "repo-codex-box-2" not in names


def test_a_corrupt_alias_index_falls_back_to_reading_rows_and_a_small_registry_writes_none(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry as reg
    folder = tmp_path / "reg"
    _seed_alias_rows(folder, 3)
    monkeypatch.setattr(reg, "_ALIAS_NAME_CACHE", {})
    assert sorted(reg._alias_names(folder)) == ["repo-codex-box-1", "repo-codex-box-2", "repo-codex-box-3"]
    assert not (folder / reg._ALIAS_INDEX_FILE).exists()
    (folder / reg._ALIAS_INDEX_FILE).write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(reg, "_ALIAS_NAME_CACHE", {})
    assert len(reg._alias_names(folder)) == 3


def test_a_session_start_binding_is_readable_by_the_next_lifecycle_event(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry as reg
    from coordinator_core.host_hooks import session_context

    import os
    import psutil
    me = psutil.Process(os.getpid())

    class _Host:
        pid = me.pid

        def name(self):
            return "codex.exe"

        def create_time(self):
            return me.create_time()

        def cmdline(self):
            return ["codex"]

    monkeypatch.setattr(reg, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(op, "_ancestor_snapshot", lambda pid: [_Host()])
    monkeypatch.setattr(session_context, "context", lambda payload, env, **kw: {"ctx": 1})
    work = tmp_path / "w"
    work.mkdir()
    out = op.handle({"event": "SessionStart", "payload": {"session_id": SID, "cwd": str(work), "model": "m"},
                     "env": {}, "caller_pid": 4242})
    assert out["notices"] == [] and out["output"] == {"ctx": 1}
    row = reg.lookup(SID)
    assert row is not None and row["pid"] == me.pid and row["session_id"] == SID


@pytest.mark.parametrize("change", [{}, {"role": "worker"}, {"ended_at": 1},
                                    {"provider": "claude"}, {"box": "other-host"},
                                    {"start_epoch": 1}, {"session_id": "wrong-thread"}])
def test_recurring_lifecycle_recovers_only_the_live_local_em(tmp_path, monkeypatch, change):
    import json
    import os
    import socket
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    import psutil
    from coordinator_core.host_hooks import codex_lifecycle, session_context
    from coordinator_core.session import host_session_registry

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(session_context, "load_adapter", lambda _: SimpleNamespace(event_advisory=lambda *_: ""))
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: pytest.fail("recovery spawned a child"))
    pid = os.getppid()
    name = "agent-klabauter-codex-local-126"
    identity = {"schema_version": 1, "address_version": 1, "provider": "codex", "session_id": SID,
                "box": socket.gethostname(), "name": name, "role": "em", "pid": pid,
                "start_epoch": psutil.Process(pid).create_time(), "cwd": str(tmp_path), **change}
    registry = host_session_registry.registry_dir()
    registry.mkdir(parents=True)
    record = registry / f"{SID}.json"
    record.write_text(json.dumps(identity), encoding="utf-8")
    state = tmp_path / "unimatrix"
    state.mkdir()
    disabled = state / "DISABLED"
    peers = state / "peers.json"

    def event(**kwargs):
        return _call("UserPromptSubmit", {"cwd": str(tmp_path), **kwargs}, pid=os.getpid())

    disabled.touch()
    assert event() == {"output": {}, "notices": []}
    assert not peers.exists()
    disabled.unlink()
    assert event(agent_id="a-child") == {"output": {}, "notices": []}
    assert not peers.exists()
    if change:
        assert event() == {"output": {}, "notices": []}
        assert not peers.exists()
        return
    publisher = codex_lifecycle._codex_peer_publisher()
    with publisher._peers_lock(peers):
        assert event() == {"output": {}, "notices": []}
        assert not peers.exists()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(event) for _ in range(2)]
        assert all(future.result() == {"output": {}, "notices": []} for future in results)
    row, = json.loads(peers.read_text(encoding="utf-8"))
    assert (row["vendor"], row["target"], row["box"], row["name"], row["codexPid"]) == (
        "codex", SID, socket.gethostname(), name, pid)
    assert row["codexProcStart"]
    stamp = peers.stat().st_mtime_ns
    assert event() == {"output": {}, "notices": []}
    assert peers.stat().st_mtime_ns == stamp
    assert json.loads(record.read_text(encoding="utf-8")) == identity


CHILD = "aaaaaaaa-2222-4333-8444-555555555555"
OWNER = "bbbbbbbb-2222-4333-8444-555555555555"


@pytest.fixture
def teammate_world(tmp_path, monkeypatch):
    import json
    import os
    from types import SimpleNamespace

    import psutil
    from coordinator_core.host_hooks import codex_lifecycle, session_context
    from coordinator_core.session import host_session_registry

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(session_context, "context", lambda *a, **k: {})
    monkeypatch.setattr(codex_lifecycle, "handle", lambda *a, **k: {})
    monkeypatch.setattr(codex_lifecycle, "recover_peer", lambda *a, **k: None)
    me = psutil.Process(os.getpid())
    host = SimpleNamespace(pid=me.pid, name=lambda: "codex", cmdline=lambda: ["codex"],
                           create_time=lambda: me.create_time())
    real_process = psutil.Process
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host])
                        if pid == 4242 else real_process(pid))
    work = tmp_path / "w"
    work.mkdir()
    folder = host_session_registry.registry_dir()
    folder.mkdir(parents=True)
    (folder / f"{OWNER}.json").write_text(json.dumps({
        "schema_version": 1, "provider": "codex", "session_id": OWNER, "role": "em", "pid": me.pid,
        "start_epoch": me.create_time(), "cwd": str(work)}), encoding="utf-8")
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": CHILD, "cwd": str(work),
        "source": {"subagent": {"thread_spawn": {"parent_thread_id": OWNER, "agent_role": "fleet-watch"}}}}}) + "\n",
        encoding="utf-8")
    start = {"session_id": OWNER, "cwd": str(work), "agent_id": CHILD, "agent_type": "fleet-watch",
             "transcript_path": str(rollout)}
    return SimpleNamespace(folder=folder, start=start, row=folder / f"{CHILD}.json")


def test_subagent_start_binds_the_named_teammate_under_its_parent(teammate_world):
    import json
    out = op.handle({"event": "SubagentStart", "payload": teammate_world.start, "env": {}, "caller_pid": 4242})
    assert out["notices"] == []
    row = json.loads(teammate_world.row.read_text(encoding="utf-8"))
    assert (row["session_id"], row["parent_session_id"], row["name"]) == (CHILD, OWNER, "fleet-watch")


def test_subagent_start_from_a_foreign_host_binds_nothing(teammate_world, monkeypatch):
    from types import SimpleNamespace

    import psutil
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: []))
    op.handle({"event": "SubagentStart", "payload": teammate_world.start, "env": {}, "caller_pid": 4242})
    assert not teammate_world.row.exists()


def test_post_tool_use_close_agent_retires_the_bound_teammate(teammate_world):
    import json
    op.handle({"event": "SubagentStart", "payload": teammate_world.start, "env": {}, "caller_pid": 4242})
    close = {"session_id": OWNER, "cwd": teammate_world.start["cwd"], "tool_name": "close_agent",
             "tool_input": {"target": CHILD}, "tool_response": json.dumps({"previous_status": "running"})}
    op.handle({"event": "PostToolUse", "payload": close, "env": {}, "caller_pid": 4242})
    assert "ended_at" in json.loads(teammate_world.row.read_text(encoding="utf-8"))


def test_a_close_that_was_not_successful_keeps_the_teammate(teammate_world):
    import json
    op.handle({"event": "SubagentStart", "payload": teammate_world.start, "env": {}, "caller_pid": 4242})
    close = {"session_id": OWNER, "cwd": teammate_world.start["cwd"], "tool_name": "close_agent",
             "tool_input": {"target": CHILD}, "tool_response": json.dumps({"error": "x"})}
    op.handle({"event": "PostToolUse", "payload": close, "env": {}, "caller_pid": 4242})
    assert "ended_at" not in json.loads(teammate_world.row.read_text(encoding="utf-8"))


@pytest.mark.parametrize("event", ["SubagentStart", "PostToolUse"])
def test_teammate_binding_failure_is_a_notice(teammate_world, monkeypatch, event):
    from coordinator_core.session import host_session_registry
    name = "register_codex_teammate" if event == "SubagentStart" else "close_codex_teammate"
    monkeypatch.setattr(host_session_registry, name, lambda *a, **k: (_ for _ in ()).throw(OSError("locked")))
    out = op.handle({"event": event, "payload": teammate_world.start, "env": {}, "caller_pid": 4242})
    assert out["notices"] == ["host session registration unavailable: OSError: locked"]


class _FakeProc:
    def __init__(self, pid):
        self.pid = pid


def _stub_psutil(monkeypatch, ppids, gone=()):
    import psutil

    class _Gone(psutil.Error):
        pass

    def _process(pid):
        if pid in gone:
            raise _Gone(pid)
        return _FakeProc(pid)

    monkeypatch.setattr(psutil, "_psplatform", type("P", (), {"ppid_map": staticmethod(lambda: dict(ppids))}))
    monkeypatch.setattr(psutil, "Process", _process)


def test_ancestor_snapshot_walks_one_ppid_snapshot_root_ward(monkeypatch):
    _stub_psutil(monkeypatch, {30: 20, 20: 10, 10: 0})
    assert [p.pid for p in op._ancestor_snapshot(30)] == [20, 10]


def test_ancestor_snapshot_absent_caller_is_none(monkeypatch):
    _stub_psutil(monkeypatch, {20: 10})
    assert op._ancestor_snapshot(30) is None


def test_ancestor_snapshot_cycle_terminates(monkeypatch):
    _stub_psutil(monkeypatch, {30: 20, 20: 30})
    assert [p.pid for p in op._ancestor_snapshot(30)] == [20]


def test_ancestor_snapshot_stops_at_a_vanished_ancestor(monkeypatch):
    _stub_psutil(monkeypatch, {30: 20, 20: 10, 10: 1}, gone={10})
    assert [p.pid for p in op._ancestor_snapshot(30)] == [20]


def test_ancestor_snapshot_falls_back_to_per_hop_parents_when_ppid_map_fails(monkeypatch):
    import psutil

    def _boom():
        raise OSError("no snapshot")

    monkeypatch.setattr(psutil, "_psplatform", type("P", (), {"ppid_map": staticmethod(_boom)}))
    monkeypatch.setattr(psutil, "Process", lambda pid: type("Q", (), {"parents": lambda self: [_FakeProc(7)]})())
    assert [p.pid for p in op._ancestor_snapshot(30)] == [7]
