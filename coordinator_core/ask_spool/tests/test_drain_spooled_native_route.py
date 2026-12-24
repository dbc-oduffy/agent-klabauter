"""A spec-less spooled entry routes by the host of the session that spooled it: a Claude EM gets a native handoff, any other host fires headless."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.agent_pipe import bridge, contract
from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain_held import Engine, _isolated, _read, gate  # noqa: F401 - fixtures and helpers
from coordinator_core.ops.workflow_fire import fire, headless, native_route, op

REAL_DEFAULT_FIRE = drain._default_fire

UUID = "0f6c2b1e-1111-4222-8333-444455556666"


def _peer(vendor, name="peer", target=UUID):
    path = contract.peers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"peers": [{"name": name, "vendor": vendor, "target": target}]}), encoding="utf-8")


def _spool(root, session=UUID):
    payload = json.dumps({"session_id": session, "tool_use_id": "tu1", "tool_input": {"name": "ask"}}).encode()
    sid, _ = record.spool_ask(str(root), payload, session_id=session, tool_use_id="tu1", reason="engine_unreachable")
    return sid


@pytest.fixture
def notices(monkeypatch):
    class Calls(list):
        status = "delivered"

    calls = Calls()

    def handoff(run_id, script_path, args, notify_to):
        calls.append({"run_id": run_id, "notify_to": notify_to})
        return bridge.Delivery(calls.status, None if calls.status == "delivered" else "no live em", bridge.make_message("workflow.fire", "peer", "x"))

    monkeypatch.setattr(native_route, "handoff_notice", handoff)
    return calls


@pytest.fixture
def fired(monkeypatch):
    calls: list = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: calls.append(k) or {"fire_id": "x", "state": "running"})
    monkeypatch.setattr(op, "_fire_authorized", lambda *a, **k: calls.append(a) or {"fire_id": "x", "state": "running"})
    monkeypatch.setattr(drain, "_default_fire", REAL_DEFAULT_FIRE)
    monkeypatch.setattr(fire, "fire_workflow", lambda *a, **k: calls.append(k) or {"fire_id": "d", "state": "running"})
    return calls


def test_a_claude_session_uuid_is_handed_off_to_its_roster_name_never_fired(tmp_path, gate, notices, fired):
    _peer("claude")
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert fired == []
    assert len(notices) == 1 and notices[0]["notify_to"] == "peer"
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["fired"] == f"native-handoff:{minted['run_id']}"
    assert minted["native_handoff"]["notify_to"] == "peer" and "no_native_path" not in minted


@pytest.mark.parametrize("vendor,reason", [("codex", "no_native_path: codex"), (None, "no_native_path: unresolved-host")])
def test_a_non_claude_or_unbound_session_still_fires_headless_with_the_named_reason(
    tmp_path, gate, notices, fired, vendor, reason
):
    if vendor:
        _peer(vendor)
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert len(fired) == 1 and notices == []
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["no_native_path"] == reason and "native_handoff" not in minted


def test_an_undelivered_handoff_keeps_the_entry_owed_and_never_fires_headless(tmp_path, gate, notices, fired):
    _peer("claude")
    notices.status = "unroutable"
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert fired == [] and "fired" not in minted and "native_handoff" not in minted
    assert "undelivered" in minted["fire_failed"]
    assert os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_a_session_that_is_itself_a_roster_name_is_handed_off_to_that_name(tmp_path, gate, notices, fired):
    _peer("claude", name="peer", target="some-other-target")
    sid = _spool(tmp_path, session="peer")
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert fired == [] and len(notices) == 1 and notices[0]["notify_to"] == "peer"
    assert _read(tmp_path, sid, record.MINTED_SUFFIX)["native_handoff"]["notify_to"] == "peer"
