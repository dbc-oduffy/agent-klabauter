import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path

import psutil
import pytest

BIN = Path(__file__).resolve().parents[1]
WORKER = "11111111-1111-4111-8111-111111111111"
ROOT = "22222222-2222-4222-8222-222222222222"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), BIN / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = load("unimatrix-peer-router")
roster = router._roster()
relay = load("unimatrix-relay")


def test_local_export_uses_live_exact_host_role_and_preserves_native_files(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(relay, "SESS", str(sessions))
    hosts = tmp_path / "host-sessions" / "claude"
    hosts.mkdir(parents=True)
    pid = os.getpid()
    record = {"pid": pid, "provider": "claude", "schema_version": 1, "session_id": WORKER,
              "role": "worker", "start_epoch": int(psutil.Process(pid).create_time())}
    host = hosts / (WORKER + ".json")
    host.write_text(json.dumps(record))
    native = sessions / f"{pid}.json"
    key = sessions / f"{pid}.test.key"
    key.write_text("test")
    entry = {"pid": pid, "sessionId": WORKER, "name": "shared", "messagingSocketPath": "/native"}
    native.write_text(json.dumps(entry))
    assert not roster.entry_listed(entry)
    assert list(relay.entries()) == []
    assert not router.Router.external_codex_sendable(None, entry)
    assert native.exists() and key.exists()
    root = {**entry, "sessionId": ROOT, "agent": "release-reviewer", "hostSessionId": WORKER}
    native.write_text(json.dumps(root))
    assert roster.entry_listed(root)
    assert [d for _, d, _ in relay.entries()] == [root]
    assert router.Router.external_codex_sendable(None, root)
    assert not roster.claude_worker(entry, remote=True)
    for diff in ({"session_id": ROOT}, {"pid": pid + 1}, {"start_epoch": record["start_epoch"] - 1},
                 {"ended_at": 123}, {"provider": "codex"}, {"role": "unknown"}, {"role": "em"}):
        host.write_text(json.dumps({**record, **diff}))
        assert roster.entry_listed(entry), diff


def _headless_fixture(tmp_path, monkeypatch, worker_entry, host_row=None):
    """Worker = this process, EM = its parent. Fixtures are ASSUMED shapes: no headless `claude -p`
    sessions/<pid>.json was readable on the box, so the worker entry carries no role/agentId/isSidechain."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(relay, "SESS", str(sessions))
    worker_pid, em_pid = os.getpid(), os.getppid()
    em = {"pid": em_pid, "sessionId": ROOT, "name": "em-session", "kind": "interactive",
          "messagingSocketPath": "/native/em"}
    worker = {"pid": worker_pid, "messagingSocketPath": "/native/worker", **worker_entry}
    for entry in (em, worker):
        (sessions / f"{entry['pid']}.json").write_text(json.dumps(entry))
        (sessions / f"{entry['pid']}.test.key").write_text("test")
    if host_row is not None:
        hosts = tmp_path / "host-sessions" / "claude"
        hosts.mkdir(parents=True)
        (hosts / (host_row["session_id"] + ".json")).write_text(json.dumps(host_row))
    return em, worker


def _only_em_is_delivered(em, worker):
    assert roster.entry_listed(em)
    assert not roster.entry_listed(worker)
    assert [d["sessionId"] for _, d, _ in relay.entries()] == [ROOT]
    assert not router.Router.external_codex_sendable(None, worker)


def test_run_worker_headless_with_em_name_and_no_host_row_yet(tmp_path, monkeypatch):
    """Case (a), assumed fixture: worker entry shares the EM's name, its host row is not yet written."""
    em, worker = _headless_fixture(
        tmp_path, monkeypatch,
        {"sessionId": WORKER, "name": "em-session", "kind": "sdk-cli", "entrypoint": "sdk-cli"})
    _only_em_is_delivered(em, worker)


def test_run_worker_headless_with_workflow_agent_row_and_stale_start_epoch(tmp_path, monkeypatch):
    """Case (b), assumed fixture: host row says workflow-agent for this pid but its start_epoch is off by
    one second. The entry is excluded by its sdk kind/entrypoint, not by the row, so this does not pin the
    start_epoch handling."""
    row = {"pid": os.getpid(), "provider": "claude", "schema_version": 1, "session_id": WORKER,
           "role": "workflow-agent", "start_epoch": int(psutil.Process().create_time()) + 1}
    em, worker = _headless_fixture(
        tmp_path, monkeypatch,
        {"sessionId": WORKER, "name": "em-session", "kind": "sdk-cli", "entrypoint": "sdk-cli"}, row)
    _only_em_is_delivered(em, worker)


def test_run_worker_headless_inheriting_em_session_id_through_env(tmp_path, monkeypatch):
    """Case (c), assumed fixture: the worker entry carries the EM's sessionId; the host row for that
    session id belongs to the EM's pid, so the worker's pid matches no row."""
    row = {"pid": os.getppid(), "provider": "claude", "schema_version": 1, "session_id": ROOT,
           "role": "em", "start_epoch": int(psutil.Process(os.getppid()).create_time())}
    em, worker = _headless_fixture(
        tmp_path, monkeypatch,
        {"sessionId": ROOT, "name": "em-session", "kind": "sdk-cli", "entrypoint": "sdk-cli"}, row)
    assert roster.entry_listed(em)
    assert not roster.entry_listed(worker)
    assert [d["pid"] for _, d, _ in relay.entries()] == [em["pid"]]


@pytest.mark.parametrize("kind", ["interactive", "future-interactive-like", ""])
def test_non_sdk_kind_stays_listed(tmp_path, monkeypatch, kind):
    em, worker = _headless_fixture(tmp_path, monkeypatch, {"sessionId": WORKER, "name": "w", "kind": kind})
    assert roster.entry_listed(worker)
    assert roster.entry_listed(em)


@pytest.mark.parametrize("delta,excluded", [(0, True), (1, False)])
def test_host_row_alone_excludes_only_with_matching_start_epoch(tmp_path, monkeypatch, delta, excluded):
    row = {"pid": os.getpid(), "provider": "claude", "schema_version": 1, "session_id": WORKER,
           "role": "workflow-agent", "start_epoch": int(psutil.Process().create_time()) + delta}
    _, worker = _headless_fixture(tmp_path, monkeypatch, {"sessionId": WORKER, "name": "w"}, row)
    assert roster.entry_listed(worker) is not excluded


@pytest.mark.parametrize("evidence", [{"agentId": "child"}, {"agent_id": "child"}, {"isSidechain": True},
                                     {"role": "reviewer"}, {"role": "workflow-agent"}])
def test_older_far_rows_with_explicit_child_evidence_are_filtered(evidence):
    def far(sid, sock, **extra):
        return {"entry": {"sessionId": sid, "messagingSocketPath": sock, "name": "same", **extra}}
    root = far(ROOT, "/root", agent="configured-profile")
    child = far(WORKER, "/child", **evidence)
    assert roster.mirrorable([root, child], set(), set()) == {"/root": root}
    assert not roster.claude_worker({**child["entry"], "vendor": "grok"}, remote=True)


def test_old_mirror_control_excludes_worker_without_touching_other_sessions(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    owner = roster.supervisor_fields()

    def record(sock, sid):
        return {**owner, roster.FAR_SOCKET_FIELD: sock, "sessionId": sid, "farPid": 45,
                "name": "remote", "unimatrixFarName": "remote", "unimatrixRemote": "remote"}
    root = record("/far/root", ROOT)
    child = {**record("/far/child", WORKER), "agentId": "child"}
    request = {"remote": "remote", "key": "unused", "owner": owner, "routes": [root, child]}

    async def check(endpoint_dir):
        hub = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoint_dir)
        try:
            await hub.start()
            foreign = sessions / "12345.json"
            foreign.write_text('{"foreign": true}')
            assert (await hub._sync_mirrors(request))["ok"]
            assert set(hub.mirror_routes) == {("remote", "/far/root")}
            assert foreign.read_text() == '{"foreign": true}'
        finally:
            await hub.stop()

    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as endpoints:
        asyncio.run(check(Path(endpoints)))
