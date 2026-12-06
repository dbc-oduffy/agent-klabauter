import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok


@pytest.fixture(autouse=True)
def root_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


def write_summary(home, cwd, sid, kind):
    path = grok.session_updates_path(home, cwd, sid).with_name("summary.json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"info": {"cwd": cwd, "id": sid}, "session_kind": kind,
                                "parent_session_id": "common-fork-ancestor"}))


@pytest.mark.parametrize("kind", ["subagent", "subagent_fork", "subagent_resume"])
def test_live_root_survives_discovery_and_child_cannot_receive_or_listen(tmp_path, monkeypatch, kind):
    cwd = str(tmp_path)
    monkeypatch.chdir(tmp_path)
    for sid, session_kind in (("user-fork", "headless"), ("child", kind)):
        write_summary(tmp_path, cwd, sid, session_kind)
    rows = [{"cwd": cwd, "pid": os.getpid(), "session_id": sid} for sid in ("user-fork", "child")]
    (tmp_path / "active_sessions.json").write_text(json.dumps(rows))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned during discovery or delivery"))
    assert [p["target"] for p in grok.discover_peers(tmp_path)] == ["user-fork"]
    assert grok.own_session(tmp_path, start=os.getpid())["target"] == "user-fork"
    assert "delivery failed" in asyncio.run(grok.deliver("child", cwd, "hello", home=tmp_path))
    grok.serve_inbox("child", tmp_path)
    assert not (tmp_path / "unimatrix-inbox").exists()


@pytest.mark.parametrize("key,value", [("COORDINATOR_AGENT_WORKER", "1"),
                                       ("COORDINATOR_AGENT_ROLE", "reviewer"),
                                       ("COORDINATOR_PARENT_SESSION_ID", "parent")])
def test_worker_wrapper_runs_grok_without_a_listener_or_peer_state(tmp_path, monkeypatch, key, value):
    spec = importlib.util.spec_from_file_location("grok_worker_launch", BIN / "grok-coordinator.py")
    wrapper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wrapper)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(wrapper, "grok_binary", lambda: "grok")
    monkeypatch.setattr(wrapper, "sweep_tmp_sessions", lambda *a: 0)
    monkeypatch.setattr(wrapper, "bind_kill_on_close", lambda pid: None)
    monkeypatch.setattr(wrapper.threading, "Thread", lambda *a, **kw: pytest.fail("worker created a watcher"))
    calls = []
    class Child:
        pid = os.getpid()
        def wait(self):
            return 7
    monkeypatch.setattr(subprocess, "Popen", lambda argv: calls.append(argv) or Child())
    assert wrapper.run_interactive([]) == 7 and len(calls) == 1
    assert grok.record_launch(tmp_path, '{"session_id":"worker"}', str(tmp_path)) is None
    assert list(tmp_path.iterdir()) == []


def test_coordinator_headless_workers_do_not_opt_into_the_grok_registry():
    from coordinator_core.codex_runner.identity_env import independent_child_env
    parent = {"GROK_TRACK_HEADLESS": "1"}
    assert "GROK_TRACK_HEADLESS" not in independent_child_env(parent, provider="xai", role="worker")
    assert parent["GROK_TRACK_HEADLESS"] == "1"


@pytest.mark.spawns_process
def test_tracked_live_worker_pid_without_summary_is_excluded(tmp_path, monkeypatch):
    pytest.importorskip("psutil")
    holder = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                              env={**os.environ, "COORDINATOR_AGENT_ROLE": "worker"},
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        cwd = str(tmp_path)
        write_summary(tmp_path, cwd, "root", "headless")
        rows = [{"session_id": "worker", "pid": holder.pid, "cwd": cwd},
                {"session_id": "root", "pid": os.getpid(), "cwd": cwd}]
        (tmp_path / "active_sessions.json").write_text(json.dumps(rows))
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned inspecting live holder"))
        assert [p["target"] for p in grok.discover_peers(tmp_path)] == ["root"]
        assert "delivery failed" in asyncio.run(grok.deliver("worker", cwd, "hello", home=tmp_path))
        assert not (tmp_path / "unimatrix-inbox").exists()
    finally:
        holder.communicate(timeout=5)
