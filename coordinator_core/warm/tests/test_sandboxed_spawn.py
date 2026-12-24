"""Tests for `coordinator_core.warm.sandboxed_spawn`: probe delegation and the warm forward outcomes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.warm import client, sandboxed_spawn as ss


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    spawned = []
    monkeypatch.setattr(client, "_spawn_once", lambda: spawned.append(1))
    monkeypatch.setattr(client, "is_warm_enabled", lambda: True)
    monkeypatch.setattr(client, "_cold_reason", None)
    return spawned


def _dispatch(monkeypatch, reply, seen=None):
    def fake(msg, **kw):
        if seen is not None:
            seen.append(msg)
        return reply

    monkeypatch.setattr(client, "try_warm_dispatch_no_spawn", fake)


@pytest.mark.parametrize("restricted", [True, False])
def test_caller_is_sandboxed_mirrors_probe(monkeypatch, restricted):
    monkeypatch.setattr(ss, "_process_token_is_restricted", lambda: restricted)
    assert ss.caller_is_sandboxed() is restricted


def test_served_result_returned(monkeypatch):
    seen = []
    _dispatch(monkeypatch, {"jsonrpc": "2.0", "id": 1, "result": {"run_id": "r1"}}, seen)
    assert ss.forward_spawn_to_warm("workflow.fire", {"a": 1}, "repo-token") == {"run_id": "r1"}
    assert seen[0]["method"] == "workflow.fire"
    assert seen[0]["params"] == {"a": 1}
    assert seen[0]["_origin_worktree"] == "repo-token"


def _detail_log(tmp_path) -> str:
    return (tmp_path / "settings-home" / "state" / "engine-unreachable.log").read_text(encoding="utf-8")


def test_miss_refused_names_sandbox_and_reason_and_never_spawns_server(monkeypatch, _isolate, tmp_path):
    def no_server(msg, read_deadline_secs=None, hook_path=False):
        client._warm_attempt.spawn_wanted = True

    monkeypatch.setattr(client, "_try_warm_dispatch_inner", no_server)
    monkeypatch.setattr(client, "_record_cold_fallback", lambda op=None: None)
    with pytest.raises(ss.SandboxedSpawnRefused) as exc:
        ss.forward_spawn_to_warm("workflow.fire", {}, "r")
    text = str(exc.value)
    assert text.count("engine route:") == 1
    assert "workflow.fire did not run" in text and "sandbox denied the connection" in text
    assert "The work did not run." in text
    assert "No warm engine is running; publish or restart it." in text
    assert "<settings-home>/state/engine-unreachable.log" in text
    assert "no_server" not in text and "warm engine unreachable" not in text
    assert "no_server" in _detail_log(tmp_path)
    assert _isolate == []


def test_dispatching_door_spawns_on_the_same_miss(monkeypatch, _isolate):
    def no_server(msg, read_deadline_secs=None, hook_path=False):
        client._warm_attempt.spawn_wanted = True

    monkeypatch.setattr(client, "_try_warm_dispatch_inner", no_server)
    monkeypatch.setattr(client, "_record_cold_fallback", lambda op=None: None)
    assert client.try_warm_dispatch({"method": "x"}) is None
    assert _isolate == [1]


@pytest.mark.parametrize("reason", ["pipe open denied (winerror 5)", "warm Unix socket connect denied (EPERM)"])
def test_miss_prefers_permanent_cold_reason(monkeypatch, tmp_path, reason):
    monkeypatch.setattr(client, "_cold_reason", reason)
    _dispatch(monkeypatch, None)
    with pytest.raises(ss.SandboxedSpawnRefused) as exc:
        ss.forward_spawn_to_warm("workflow.fire", {}, "r")
    assert reason in _detail_log(tmp_path)
    assert reason not in str(exc.value)
    assert "restart" not in str(exc.value)


def test_miss_with_warm_disabled_says_so(monkeypatch):
    monkeypatch.setattr(client, "is_warm_enabled", lambda: False)
    _dispatch(monkeypatch, None)
    with pytest.raises(ss.SandboxedSpawnRefused, match="Warm serving is switched off"):
        ss.forward_spawn_to_warm("workflow.fire", {}, "r")


def test_error_envelope_raised_as_that_error_not_refusal(monkeypatch):
    err = {"code": -32602, "message": "bad params"}
    _dispatch(monkeypatch, {"jsonrpc": "2.0", "id": 1, "error": err})
    with pytest.raises(ss.WarmServerError) as exc:
        ss.forward_spawn_to_warm("workflow.fire", {}, "r")
    assert exc.value.error == err
    assert not isinstance(exc.value, ss.SandboxedSpawnRefused)


def test_indeterminate_names_run_id_and_is_not_a_refusal(monkeypatch):
    err = {"code": client.WARM_DISPATCH_INDETERMINATE, "message": "unanswered", "data": {"dispatch_key": "dk1"}}
    _dispatch(monkeypatch, {"jsonrpc": "2.0", "id": 1, "error": err})
    with pytest.raises(ss.SpawnIndeterminate) as exc:
        ss.forward_spawn_to_warm("workflow.fire", {"run_id": "run-9"}, "r")
    assert exc.value.run_id == "run-9"
    assert "run-9" in str(exc.value) and "reconcile" in str(exc.value)
    assert not isinstance(exc.value, ss.SandboxedSpawnRefused)


def test_indeterminate_without_run_id_falls_back_to_dispatch_key(monkeypatch):
    err = {"code": client.WARM_DISPATCH_INDETERMINATE, "message": "m", "data": {"dispatch_key": "dk1"}}
    _dispatch(monkeypatch, {"jsonrpc": "2.0", "id": 1, "error": err})
    with pytest.raises(ss.SpawnIndeterminate) as exc:
        ss.forward_spawn_to_warm("workflow.fire", {}, "r")
    assert exc.value.run_id == "dk1"


def test_probe_is_a_bool_and_false_off_windows(monkeypatch):
    assert isinstance(ss._process_token_is_restricted(), bool)
    monkeypatch.setattr(ss.sys, "platform", "linux")
    assert ss._process_token_is_restricted() is False

@pytest.mark.spawns_process
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sandbox-exec"), reason="Darwin Seatbelt")
def test_native_seatbelt_marker_requires_a_sandboxed_process(tmp_path):
    marker = tmp_path / "seatbelt-control"
    marker.write_text("readable outside the test sandbox", encoding="utf-8")
    probe = [sys.executable, "-c",
             "from coordinator_core.warm.sandboxed_spawn import caller_is_sandboxed;"
             "print(caller_is_sandboxed())"]
    env = dict(os.environ, CODEX_SANDBOX="seatbelt")
    root = Path(ss.__file__).resolve().parents[2]
    stock = subprocess.check_output(probe, cwd=root, env=env, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if stock.strip() == "True":
        pytest.skip("parent already runs under Seatbelt")

    profile = "(version 1)(allow default)(deny file-read* (literal " + json.dumps(str(marker)) + "))"
    sandboxed = subprocess.check_output(["sandbox-exec", "-p", profile, *probe], cwd=root, env=env, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert stock.strip() == "False"
    assert sandboxed.strip() == "True"


def test_warm_miss_is_not_reset_by_a_concurrent_dispatch(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    missed = Event()
    served = Event()
    spawned = []
    monkeypatch.setattr(client, "_record_cold_fallback", lambda op: None)
    monkeypatch.setattr(client, "_spawn_once", lambda: spawned.append(True))

    def dispatch(msg, read_deadline_secs, hook_path):
        if msg["method"] == "missing":
            client._warm_attempt.spawn_wanted = True
            missed.set()
            assert served.wait(timeout=1)
            return None
        assert missed.wait(timeout=1)
        return {"result": {}}

    monkeypatch.setattr(client, "_try_warm_dispatch_inner", dispatch)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.try_warm_dispatch, {"method": "missing"})
        try:
            assert client.try_warm_dispatch_no_spawn({"method": "available"}) == {"result": {}}
            assert not client.spawn_wanted()
        finally:
            served.set()
        assert pending.result(timeout=1) is None
    assert spawned == [True]
