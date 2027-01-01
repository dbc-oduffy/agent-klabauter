"""Tests for the groupem.capacity_release op through the dispatch entry; every write is under tmp_path."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.group_em import box_registry, box_transport
from coordinator_core.group_em import capacity_admit as ca
from coordinator_core.group_em import capacity_release
from coordinator_core.ops import _registry_map
from coordinator_core.session import core

FAR_ROOT = "/far/settings-root"


def _call(params: dict) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "groupem.capacity_release", "params": params}
    out = asyncio.run(ipc.dispatch_message(msg))
    return out["result"]


def _row(run: str, box: str = "local", **extra) -> dict:
    return {"run": run, "job_type": "t", "box_id": box, "granted_at": time.time(), "ttl_s": 600.0,
            "ram_mb": 1000, "vram_mib": 10, "cores": 1, **extra}


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(h))
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "me")
    box_registry.ensure_identity(h)
    return h


def _put(home: Path, *rows: dict) -> Path:
    path = ca.grants_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    return path


def test_withdraw_through_dispatch_removes_the_grant_and_reads_the_box_back(home: Path) -> None:
    local = box_registry.local_box_id(home)
    _put(home, _row("go-a", local, owner_sid="me"), _row("go-b", local))
    out = _call({"box_id": local, "run": "go-a"})
    assert out["ok"] is True and out["released"] is True
    assert [r["run"] for r in out["remaining"]] == ["go-b"]
    again = _call({"box_id": local, "run": "go-a"})
    assert again["ok"] is True and again["released"] is False and again["reason"] == "already_absent"
    assert [r["run"] for r in again["remaining"]] == ["go-b"]


def test_a_caller_that_is_not_the_owner_is_refused_and_the_ledger_is_unchanged(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = box_registry.local_box_id(home)
    path = _put(home, _row("go-a", local, owner_sid="someone-else"))
    before = path.read_bytes()
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "intruder")
    out = _call({"box_id": local, "run": "go-a", "event": "withdraw"})
    assert out["ok"] is False and out["reason"] == "not_authorized"
    assert path.read_bytes() == before


def test_an_unattributed_caller_is_refused(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = box_registry.local_box_id(home)
    path = _put(home, _row("go-a", local, owner_sid="me"))
    before = path.read_bytes()
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "")
    out = _call({"box_id": local, "run": "go-a"})
    assert out["reason"] == "not_authorized" and path.read_bytes() == before


@pytest.mark.parametrize("key", ["caller_sid", "session_id", "sid", "owner_sid"])
def test_a_caller_supplied_session_param_is_refused(home: Path, key: str) -> None:
    local = box_registry.local_box_id(home)
    path = _put(home, _row("go-a", local))
    before = path.read_bytes()
    out = _call({"box_id": local, "run": "go-a", key: "me"})
    assert "error" in out and key in out["error"]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "params",
    [
        {"run": "go-a"},
        {"box_id": "x"},
        {"box_id": "", "run": "go-a"},
        {"box_id": "x", "run": 5},
        {"box_id": "x", "run": "go-a", "event": "nuke"},
        {"box_id": "x", "run": "go-a", "pids": [0]},
        {"box_id": "x", "run": "go-a", "pids": [True]},
        {"box_id": "x", "run": "go-a", "pids": "12"},
    ],
)
def test_a_bad_param_is_an_error_object(home: Path, params: dict) -> None:
    assert "error" in _call(params)


def test_an_unknown_param_is_refused_by_name(home: Path) -> None:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "groupem.capacity_release",
           "params": {"box_id": "x", "run": "go-a", "extra": 1}}
    error = asyncio.run(ipc.dispatch_message(msg))["error"]
    assert error["code"] == ipc.INVALID_PARAMS and "extra" in error["message"]


def test_an_end_with_a_live_pid_keeps_the_grant(home: Path) -> None:
    import os

    local = box_registry.local_box_id(home)
    path = _put(home, _row("go-a", local, owner_sid="me"))
    before = path.read_bytes()
    out = _call({"box_id": local, "run": "go-a", "event": "end", "pids": [os.getpid()]})
    assert out["ok"] is False and out["reason"] == "pid_alive"
    assert path.read_bytes() == before


def test_the_registered_transport_host_name_resolves_to_the_same_box(home: Path) -> None:
    box_registry.register(FAR_ROOT, {"os": "Linux"}, directory=home / "state" / "group-em", box_id="box-far",
                          transport={"kind": "ssh", "host": "far-lan"})
    by_id = _call({"box_id": "box-far", "run": "go-none"})
    by_host = _call({"box_id": "far-lan", "run": "go-none"})
    assert by_id["box_id"] == by_host["box_id"] == "box-far"
    assert by_id["reason"] == by_host["reason"] == "already_absent"


def _reaped_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def _post_start(home: Path, run: str, sid: str, pids: list, **extra) -> None:
    path = home / "state" / "group-em" / "box" / "admission.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"ts": time.time(), "phase": "START", "session_id": sid, "run": run, "pids": pids, "box_id": "local",
            **extra}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def test_the_slot_bound_start_executor_ends_but_may_not_withdraw_through_dispatch(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = box_registry.local_box_id(home)
    path = _put(home, _row("go-a", local, requester_sid="placer"))
    _post_start(home, "go-a", "exec", [_reaped_pid()], slot_id="go-a")
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "exec")
    before = path.read_bytes()
    refused = _call({"box_id": local, "run": "go-a", "event": "withdraw"})
    assert refused["ok"] is False and refused["reason"] == "not_authorized"
    assert path.read_bytes() == before
    out = _call({"box_id": local, "run": "go-a", "event": "end"})
    assert out["ok"] is True and out["released"] is True and out["reason"] == "ended"
    assert path.read_text() == ""


def test_a_start_without_the_slot_binding_does_not_let_a_stranger_end(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = box_registry.local_box_id(home)
    path = _put(home, _row("go-a", local, requester_sid="placer"))
    _post_start(home, "go-a", "exec", [_reaped_pid()])
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "exec")
    before = path.read_bytes()
    out = _call({"box_id": local, "run": "go-a", "event": "end"})
    assert out["ok"] is False and out["reason"] == "owner_mismatch"
    assert path.read_bytes() == before


def test_the_transport_host_fqdn_and_the_local_hostname_resolve_through_dispatch(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box_registry.register(FAR_ROOT, {"os": "Linux"}, directory=home / "state" / "group-em", box_id="box-far",
                          transport={"kind": "ssh", "host": "far.lan.example.net"})
    assert _call({"box_id": "far.lan.example.net", "run": "go-none"})["box_id"] == "box-far"
    local = box_registry.local_box_id(home)
    _put(home, _row("go-a", local, owner_sid="me"))
    monkeypatch.setattr(capacity_release.socket, "gethostname", lambda: "mybox.lan.example.net")
    out = _call({"box_id": "mybox.lan.example.net", "run": "go-a"})
    assert out["released"] is True and out["box_id"] == local
    assert _call({"box_id": "stranger.example.net", "run": "go-a"})["reason"] == "unknown_box"


def test_the_op_is_registered_and_not_remote_safe(home: Path) -> None:
    assert _registry_map.OP_MODULE_MAP["groupem.capacity_release"] == "coordinator_core.ops.group_em_capacity_release"
    assert box_transport._op_allowed("groupem.capacity_release") is False
