"""The spool drain hands a Claude EM's minted run to the EM as a native Workflow call; it never fires it headless."""

from __future__ import annotations

import os

import pytest

from coordinator_core.agent_pipe import bridge, roster
from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain_held import (  # noqa: F401 - fixtures and helpers
    Engine, Start, _hold, _isolated, _read, _spec, gate,
)
from coordinator_core.ops.dispatch_emit import blocker_check
from coordinator_core.ops.workflow_fire import headless, headless_agents, native_route, op, queue_grant


def _bind(monkeypatch, bindings):
    monkeypatch.setattr(roster, "resolve", lambda name: bindings.get(name))


def _delivery(status, reason=None):
    return bridge.Delivery(status, reason, bridge.make_message("workflow.fire", "peer", "x"))


@pytest.fixture
def notices(monkeypatch):
    class Calls(list):
        answer = {"status": "delivered"}

    calls = Calls()

    def handoff(run_id, script_path, args, notify_to):
        calls.append({"run_id": run_id, "script_path": script_path, "args": args, "notify_to": notify_to})
        status = calls.answer["status"]
        return _delivery(status, None if status == "delivered" else "no live em")

    monkeypatch.setattr(native_route, "handoff_notice", handoff)
    return calls


def _no_headless(monkeypatch):
    fired: list = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: fired.append(k) or {"fire_id": "x", "state": "running"})
    monkeypatch.setattr(op, "_fire_authorized", lambda *a, **k: fired.append(a) or {"fire_id": "x", "state": "running"})
    return fired


def _spec_claude(**extra):
    return _spec(backend="claude", **extra)


def test_a_claude_em_entry_is_handed_off_not_fired_and_its_grant_revoked(tmp_path, gate, monkeypatch, notices):
    gate["state"] = blocker_check.CLEARED
    fired = _no_headless(monkeypatch)
    _bind(monkeypatch, {"peer": {"kind": "claude", "id": "s", "token": None, "argv": None}})
    sid = _hold(tmp_path, fire=_spec_claude())
    token = _read(tmp_path, sid, record.PENDING_SUFFIX)["fire"]["token"]
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert fired == []
    assert len(notices) == 1 and notices[0]["notify_to"] == "peer"
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["fired"] == f"native-handoff:{minted['run_id']}"
    assert minted["native_handoff"]["notify_to"] == "peer" and minted["native_handoff"]["at"] > 0
    assert "no_native_path" not in minted
    assert not queue_grant._grant_file(token).exists()
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert len(notices) == 1 and fired == []


def test_the_handoff_notice_the_drain_sends_leads_with_the_start_command_for_the_minted_run(
    tmp_path, gate, monkeypatch
):
    gate["state"] = blocker_check.CLEARED
    _no_headless(monkeypatch)
    sent: list = []
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    def route(msg, *, workflow_only):
        assert workflow_only
        sent.append(msg)
        return bridge.Delivery("delivered", None, msg)

    monkeypatch.setattr(bridge, "route", route)
    _bind(monkeypatch, {"peer": {"kind": "claude", "id": "s", "token": None, "argv": None}})
    sid = _hold(tmp_path, fire=_spec_claude())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    run_id = _read(tmp_path, sid, record.MINTED_SUFFIX)["run_id"]
    assert len(sent) == 1
    assert sent[0].content.split("Start it with: ", 1)[1].startswith(native_route.minted_start_command(run_id))
    assert f'"run_id":"{run_id}","action":"start"' in sent[0].content


def test_a_native_handoff_appends_the_follow_notice_once_and_marks_it_delivered(tmp_path, gate, monkeypatch, notices):
    gate["state"] = blocker_check.CLEARED
    _no_headless(monkeypatch)
    followed: list = []
    monkeypatch.setattr(drain.notice, "append_follow_notice", lambda *a: followed.append(a))
    _bind(monkeypatch, {"peer": {"kind": "claude", "id": "s", "token": None, "argv": None}})
    sid = _hold(tmp_path, fire=_spec_claude())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert len(followed) == 1 and followed[0][-1] == minted["fired"]
    assert minted["follow_notice"] == "delivered"
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert len(followed) == 1


def test_a_windows_host_claude_em_entry_is_handed_off_with_no_headless_worker_or_allowlist(
    tmp_path, gate, monkeypatch, notices
):
    gate["state"] = blocker_check.CLEARED
    fired = _no_headless(monkeypatch)
    _bind(monkeypatch, {"peer": {"kind": "claude", "id": "s", "token": None, "argv": None}})
    sid = _hold(tmp_path, fire=_spec_claude())
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: "nt")
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert fired == []
    assert len(notices) == 1 and notices[0]["notify_to"] == "peer"
    assert "Workflow(" in native_route.native_call(notices[0]["script_path"], notices[0]["args"], notices[0]["run_id"])
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["fired"].startswith("native-handoff:") and "no_native_path" not in minted


def test_an_undelivered_notice_keeps_the_entry_owed_and_never_fires_headless(tmp_path, gate, monkeypatch, notices):
    gate["state"] = blocker_check.CLEARED
    fired = _no_headless(monkeypatch)
    _bind(monkeypatch, {"peer": {"kind": "claude", "id": "s", "token": None, "argv": None}})
    notices.answer["status"] = "unroutable"
    sid = _hold(tmp_path, fire=_spec_claude())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert fired == [] and "fired" not in minted and "native_handoff" not in minted
    assert "undelivered" in minted["fire_failed"]
    assert os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_an_unresolved_submitter_fires_headless_and_stamps_the_named_reason(tmp_path, gate, monkeypatch, notices):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    _bind(monkeypatch, {})
    sid = _hold(tmp_path, fire=_spec_claude())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert len(start.calls) == 1 and notices == []
    assert minted["fired"] == "fire-1" and minted["no_native_path"] == "no_native_path: unresolved-host"
    assert "native_handoff" not in minted


def test_an_explicit_non_claude_backend_stays_headless_naming_the_backend(tmp_path, gate, monkeypatch, notices):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    _bind(monkeypatch, {"peer": {"kind": "claude", "id": "s", "token": None, "argv": None}})
    sid = _hold(tmp_path, fire=_spec("codex"))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert len(start.calls) == 1 and notices == []
    assert minted["no_native_path"] == "no_native_path: codex"


def test_a_no_workflow_host_submitter_fires_headless_naming_its_host(tmp_path, gate, monkeypatch, notices):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    _bind(monkeypatch, {"peer": {"kind": "muse", "id": "t", "token": None, "argv": None}})
    sid = _hold(tmp_path, fire=_spec_claude())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert len(start.calls) == 1 and notices == []
    assert minted["no_native_path"] == "no_native_path: muse"
