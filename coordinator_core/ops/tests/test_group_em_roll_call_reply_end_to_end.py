"""End to end: an EM's groupem.roll_call_reply records against a live roll call through ipc dispatch.

Pins the three refusals that kept every EM from replying: session_key required, the per-goal
payload, and a forward with no invoke path.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core import ipc
import importlib.util

from coordinator_core.group_em import (
    box_registry,
    box_transport,
    gem_home,
    member_box,
    remote_roster,
    roll_call,
    roll_call_deliver,
)
from coordinator_core.ops import group_em_roll_call  # noqa: F401 -- registers the three ops
from coordinator_core.session import peer_roster

ISSUER, FAR = "boxa", "boxb"
EM_SID = "sid-em"
FAR_SID = "sess-far"
FAR_KEY = f"{FAR}:{FAR_SID}"


def _peer(session_id: str, name: str, is_self: bool = False) -> peer_roster.PeerRow:
    return peer_roster.PeerRow(
        session_id=session_id, address=None, name=name, ref=None, cwd=None, status=None,
        running_seconds=1.0, is_self=is_self, self_determination="test", messaging_available=True,
        kind="claude",
    )


def _dispatch(method: str, params: dict) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    with ThreadPoolExecutor(max_workers=1) as pool:
        resp = pool.submit(lambda: asyncio.run(ipc.dispatch_message(msg))).result()
    assert "error" not in resp, resp
    return resp["result"]


@pytest.fixture
def live(monkeypatch, tmp_path):
    home = tmp_path / ISSUER
    box_registry._write(
        box_registry._identity_path(home),
        {"schema_version": box_registry.SCHEMA_VERSION, "box_id": ISSUER, "minted_at": 0},
    )
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(gem_home, "resolve_home", lambda: home / "gem")
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": "sid-caller", "live": True})
    issuer_dir = box_registry._group_em_dir(home)
    box_registry.register(
        tmp_path / FAR, {}, directory=issuer_dir, box_id=FAR,
        transport={"kind": "ssh", "host": "192.0.2.1"},
    )
    remote_roster._write_snapshot(issuer_dir, FAR, True, [{"session_id": FAR_SID, "name": "far-em"}], time.time())
    monkeypatch.setattr(
        peer_roster, "build_roster",
        lambda *a, **k: [_peer("sid-caller", "caller", True), _peer(EM_SID, "em-one")],
    )
    monkeypatch.setattr(roll_call_deliver, "launch", lambda path, **k: {"launched": True, "pid": 1})
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", EM_SID)
    return home


def _open() -> str:
    return _dispatch("groupem.roll_call", {"caller_session_id": "sid-caller"})["roll_call_id"]


def test_em_replies_with_no_session_key_and_no_goals_and_status_shows_it(live):
    rc = _open()
    jobs = [{"id": "run-1", "pid": 4242, "cores": 4, "hard_stop": "2026-11-28T06:00:00Z"}]
    out = _dispatch("groupem.roll_call_reply", {"roll_call_id": rc, "jobs": jobs, "queued": ["plan-a"], "eta": "2026-11-28"})
    assert out["ok"] is True and out["result"] == "stored"

    status = _dispatch("groupem.roll_call_status", {"roll_call_id": rc})
    assert EM_SID in status["replied"]
    assert EM_SID not in {row["key"] for row in status["missing"]}
    assert status["reports"] == [
        {"session_key": EM_SID, "late": False, "jobs": jobs, "queued": ["plan-a"], "eta": "2026-11-28"}
    ]


def test_scout_reply_is_stored_beside_the_checkin_and_status_shows_both_phases(live):
    rc = _open()
    report = {
        "goal": "g", "slice_evidence": "e", "remaining_distance": "d", "next_action": "n",
        "blocker_owner": "none", "pause_changed": "no",
    }
    checkin = _dispatch("groupem.roll_call_reply", {"roll_call_id": rc, "eta": "2026-11-28"})
    assert checkin["result"] == "stored"
    scout = _dispatch("groupem.roll_call_reply", {"roll_call_id": rc, "phase": "scout", "report": report})
    assert scout["ok"] is True and scout["result"] == "stored"
    again = _dispatch("groupem.roll_call_reply", {"roll_call_id": rc, "phase": "scout", "report": report})
    assert again["result"] == "unchanged"

    phases = _dispatch("groupem.roll_call_status", {"roll_call_id": rc})["phases"]
    assert EM_SID in phases["checkin"]["replied"] and EM_SID in phases["scout"]["replied"]
    stored = roll_call.load_record(rc)["replies"][EM_SID]
    assert set(stored) == {"checkin", "scout"}


def test_a_phase_outside_checkin_and_scout_is_refused(live):
    rc = _open()
    msg = {"jsonrpc": "2.0", "id": 1, "method": "groupem.roll_call_reply",
           "params": {"roll_call_id": rc, "phase": "later", "eta": "2026-11-28"}}
    with ThreadPoolExecutor(max_workers=1) as pool:
        resp = pool.submit(lambda: asyncio.run(ipc.dispatch_message(msg))).result()
    assert "error" in resp
    assert roll_call.load_record(rc)["replies"] == {}


def test_goals_reply_still_records_and_a_bad_goal_is_still_refused(live):
    rc = _open()
    goal = {
        "goal_id": "G1", "target": "t", "measured_now": "m", "gap": "g", "next_lever": "n",
        "expected_gain": "e", "owner": "o", "eta": "2026-12-01",
    }
    ok = _dispatch("groupem.roll_call_reply", {"roll_call_id": rc, "goals": [goal], "priority_goal_id": "G1"})
    assert ok["result"] == "stored"
    refused = _dispatch(
        "groupem.roll_call_reply",
        {"roll_call_id": rc, "session_key": "other", "goals": [{**goal, "gap": ""}], "priority_goal_id": "G1"},
    )
    assert refused["error"] == "RollCallReplyRefused"


def test_reply_naming_an_origin_box_with_no_invoke_path_is_stored_locally(live, monkeypatch, no_membership):
    real = box_transport.shutil.which
    monkeypatch.setattr(
        box_transport.shutil, "which", lambda name, *a, **k: "ssh-stub" if name == "ssh" else real(name, *a, **k)
    )
    out = _dispatch(
        "groupem.roll_call_reply",
        {"roll_call_id": "rc-minted-elsewhere", "session_key": FAR_KEY, "eta": "2026-11-28", "origin_box": FAR},
    )
    assert out["ok"] is False and out["result"] == "stored" and out["stored_locally"] is True
    assert out["forward_reason"] == "forward_failed:no_invoke_path"
    stored = json.loads(
        (Path(gem_home.resolve_home()) / "roll-call" / "rc-minted-elsewhere.json").read_text(encoding="utf-8")
    )
    assert FAR_KEY in stored["replies"]
    assert stored["replies"][FAR_KEY]["checkin"]["origin_box"] == FAR


@pytest.fixture
def no_membership(monkeypatch):
    monkeypatch.setattr(member_box, "member_for_issuer", lambda *a, **k: None)
    monkeypatch.setattr(member_box, "member_box_id", lambda *a, **k: None)
    monkeypatch.setattr(
        member_box, "resolve_member_box", lambda *a, **k: {"ok": False, "reason": member_box.BOX_UNKNOWN}
    )


def test_reply_naming_an_unregistered_origin_box_is_stored_with_origin_kept(live, no_membership):
    out = _dispatch(
        "groupem.roll_call_reply",
        {"roll_call_id": "rc-unregistered-origin", "session_key": FAR_KEY, "eta": "2026-12-03", "origin_box": "box-931c698e"},
    )
    assert out["ok"] is False and out["stored_locally"] is True
    assert out["forward_reason"] == "forward_unknown_origin_box"
    stored = json.loads(
        (Path(gem_home.resolve_home()) / "roll-call" / "rc-unregistered-origin.json").read_text(encoding="utf-8")
    )
    assert stored["replies"][FAR_KEY]["checkin"]["origin_box"] == "box-931c698e"


def _load_relay():
    path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-relay.py"
    spec = importlib.util.spec_from_file_location("unimatrix_relay_for_reply_e2e", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def two_homes(live, monkeypatch, tmp_path):
    """The replying box (empty registry, membership lists machine-a) beside the issuing home `live` built."""
    issuer_home = live
    reply_home = tmp_path / FAR
    box_registry._write(
        box_registry._identity_path(reply_home),
        {"schema_version": box_registry.SCHEMA_VERSION, "box_id": FAR, "minted_at": 0},
    )
    where = {"now": FAR}
    homes = {ISSUER: issuer_home, FAR: reply_home}

    def gem():
        return homes[where["now"]] / "gem"

    monkeypatch.setattr(gem_home, "resolve_home", gem)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(reply_home))
    real = box_registry.read_boxes
    assert real(box_registry._group_em_dir(reply_home)) == []

    def resolve(token, *a, **k):
        if token != "machine-a":
            return {"ok": False, "reason": member_box.BOX_UNKNOWN}
        directory = box_registry._group_em_dir(reply_home)
        row = box_registry.register(
            reply_home, {}, directory=directory, box_id="machine-a",
            transport={"kind": "ssh", "host": "member@machine-a.invalid", "relay_key": "/keys/relay"},
        )
        return {"ok": True, "box": row}

    monkeypatch.setattr(member_box, "resolve_member_box", resolve)
    monkeypatch.setattr(member_box, "member_for_issuer", lambda *a, **k: None)
    monkeypatch.setattr(member_box, "member_box_id", lambda *a, **k: None)
    real_which = box_transport.shutil.which
    monkeypatch.setattr(
        box_transport.shutil, "which", lambda name, *a, **k: "ssh-stub" if name == "ssh" else real_which(name, *a, **k)
    )
    relay = _load_relay()
    calls: list = []

    def run_relay(argv, timeout, stdin_text=""):
        calls.append(argv[-1])
        assert argv[-1] == "roll-call-reply"
        previous = os.environ["COORDINATOR_SETTINGS_HOME"]
        where["now"] = ISSUER
        os.environ["COORDINATOR_SETTINGS_HOME"] = str(issuer_home)
        try:
            out = relay.roll_call_reply(stdin_text, peer=FAR)
        finally:
            where["now"] = FAR
            os.environ["COORDINATOR_SETTINGS_HOME"] = previous
        return subprocess.CompletedProcess(argv, 0 if out.get("ok") else 1, json.dumps(out), "")

    monkeypatch.setattr(box_transport, "_run_relay", run_relay)
    box_transport._reset_limits()
    yield type("Homes", (), {"calls": calls, "where": where, "issuer": issuer_home, "reply": reply_home})
    box_transport._reset_limits()


def test_reply_from_an_empty_registry_reaches_the_issuing_record_over_the_member_route(two_homes):
    two_homes.where["now"] = ISSUER
    os.environ["COORDINATOR_SETTINGS_HOME"] = str(two_homes.issuer)
    rc = _open()
    os.environ["COORDINATOR_SETTINGS_HOME"] = str(two_homes.reply)
    two_homes.where["now"] = FAR

    out = _dispatch(
        "groupem.roll_call_reply",
        {"roll_call_id": rc, "session_key": FAR_KEY, "eta": "2026-12-20", "origin_box": "box-1301cee8,machine-a"},
    )
    assert out["ok"] is True and out["result"] == "stored" and "stored_locally" not in out
    assert two_homes.calls == ["roll-call-reply"]
    assert not (two_homes.reply / "gem" / "roll-call").exists()
    issuing = json.loads((two_homes.issuer / "gem" / "roll-call" / f"{rc}.json").read_text(encoding="utf-8"))
    assert issuing["replies"][FAR_KEY]["checkin"]["forwarded_by"] == FAR
    assert issuing["replies"][FAR_KEY]["checkin"]["eta"] == "2026-12-20"


def test_unroutable_origin_leaves_a_held_reply_a_later_call_delivers(two_homes, monkeypatch):
    two_homes.where["now"] = ISSUER
    os.environ["COORDINATOR_SETTINGS_HOME"] = str(two_homes.issuer)
    rc = _open()
    os.environ["COORDINATOR_SETTINGS_HOME"] = str(two_homes.reply)
    two_homes.where["now"] = FAR
    params = {"roll_call_id": rc, "session_key": FAR_KEY, "eta": "2026-12-20"}

    held = _dispatch("groupem.roll_call_reply", {**params, "origin_box": "box-1301cee8,nowhere"})
    assert held["ok"] is False and held["stored_locally"] is True
    assert two_homes.calls == []
    assert roll_call.is_orphan(roll_call.load_record(rc))

    scout = {"roll_call_id": rc, "session_key": FAR_KEY, "phase": "scout", "report": {
        "goal": "g", "slice_evidence": "e", "remaining_distance": "d", "next_action": "n",
        "blocker_owner": "none", "pause_changed": "no"}}
    out = _dispatch("groupem.roll_call_reply", {**scout, "origin_box": "box-1301cee8,machine-a"})
    assert out["ok"] is True and out["held_delivered"] == 1
    issuing = json.loads((two_homes.issuer / "gem" / "roll-call" / f"{rc}.json").read_text(encoding="utf-8"))
    assert set(issuing["replies"][FAR_KEY]) == {"checkin", "scout"}
    assert roll_call.held_replies() == []

    again = _dispatch("groupem.roll_call_reply", {**scout, "origin_box": "box-1301cee8,machine-a"})
    assert again["ok"] is True and "held_delivered" not in again
