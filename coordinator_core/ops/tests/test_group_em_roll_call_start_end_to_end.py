"""End to end: groupem.roll_call_start through ipc dispatch at default arguments, start then resume to done."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.group_em import box_registry, gem_home, remote_roster, roll_call, roll_call_deliver, roll_call_run
from coordinator_core.ops import group_em_roll_call, group_em_roll_call_start  # noqa: F401 -- registers the ops
from coordinator_core.session import peer_roster

ISSUER, FAR = "boxa", "boxb"
HOLDER = "sid-caller"
EM_ONE, EM_TWO = "sid-em-one", "sid-em-two"
PM = "pm-turn-42"


def _report():
    return {
        "goal": "g", "slice_evidence": "e", "remaining_distance": "d", "next_action": "n",
        "blocker_owner": "none", "pause_changed": "no",
    }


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
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": HOLDER, "live": True})
    issuer_dir = box_registry._group_em_dir(home)
    box_registry.register(
        tmp_path / FAR, {}, directory=issuer_dir, box_id=FAR,
        transport={"kind": "ssh", "host": "192.0.2.1"},
    )
    remote_roster._write_snapshot(issuer_dir, FAR, False, [], time.time())
    monkeypatch.setattr(
        peer_roster, "build_roster",
        lambda *a, **k: [_peer(HOLDER, "caller", True), _peer(EM_ONE, "em-one"), _peer(EM_TWO, "em-two")],
    )
    launches = []
    monkeypatch.setattr(
        roll_call_deliver, "launch", lambda path, **k: launches.append(str(path)) or {"launched": True, "pid": 1}
    )
    return launches


def _reply(rc: str, session_key: str, **fields) -> dict:
    return _dispatch(
        "groupem.roll_call_reply",
        {"roll_call_id": rc, "session_key": session_key, "eta": "2026-12-05", **fields},
    )


def _start(**extra) -> dict:
    return _dispatch("groupem.roll_call_start", {"caller_session_id": HOLDER, "pm_invocation": PM, **extra})


def test_start_then_resume_to_a_package_through_dispatch(live, monkeypatch):
    launches = live
    started = _start()
    rc = started["roll_call_id"]
    assert started["ok"] is True and started["stage"] == "collecting"
    assert started["delivery"] == {"launched": True, "pid": 1} and len(launches) == 1
    assert {row["session_id"] for row in started["local"]} == {EM_ONE, EM_TWO}

    assert _reply(rc, EM_ONE)["result"] == "stored"
    assert _reply(rc, EM_TWO)["result"] == "stored"
    assert _reply(rc, EM_ONE, phase="scout", report=_report())["result"] == "stored"

    waiting = _dispatch("groupem.roll_call_start", {"caller_session_id": HOLDER, "roll_call_id": rc})
    assert waiting["stage"] == "collecting" and waiting["waiting"] is True
    assert waiting["coverage"]["scout"]["missing"] == ["em-two"]

    record = roll_call.load_record(rc)
    monkeypatch.setattr(roll_call_run, "_now", lambda: max(record["deadlines"].values()) + 1)
    pending = _dispatch("groupem.roll_call_start", {"caller_session_id": HOLDER, "roll_call_id": rc})
    assert pending["stage"] == "rewrite_pending"
    assert pending["rewrite"]["agent_type"] == "coordinator:lean-reader"
    assert "- Scout missing: em-two" in pending["rewrite"]["brief_text"]
    assert Path(pending["document_path"]).is_file()

    done = _dispatch(
        "groupem.roll_call_start",
        {"caller_session_id": HOLDER, "roll_call_id": rc, "exec_text": "## Achievements\n- em-one shipped"},
    )
    assert done["stage"] == "done"
    index = Path(done["package_path"])
    assert index.name == "index.html" and "em-two" in index.read_text(encoding="utf-8")
    assert Path(done["source"]["record"]).is_file() and Path(done["source"]["receipts"]).is_file()

    again = _dispatch("groupem.roll_call_start", {"caller_session_id": HOLDER, "roll_call_id": rc})
    assert again["package_path"] == done["package_path"]
    assert _start()["roll_call_id"] == rc and _start()["stage"] == "done"
    assert len(launches) == 1


def test_refusals_write_nothing(live):
    directory = roll_call.record_path("rc-x").parent
    assert _dispatch("groupem.roll_call_start", {"caller_session_id": HOLDER}) == {
        "ok": False, "reason": "not_pm_invoked",
    }
    assert _dispatch("groupem.roll_call_start", {"caller_session_id": EM_ONE, "pm_invocation": PM}) == {
        "ok": False, "reason": "not_group_em",
    }
    assert not directory.exists() or list(directory.iterdir()) == []
    assert live == []


def test_resume_gates_a_non_holder_and_names_an_unknown_id(live):
    rc = _start()["roll_call_id"]
    assert _dispatch("groupem.roll_call_start", {"caller_session_id": EM_ONE, "roll_call_id": rc}) == {
        "ok": False, "reason": "not_group_em",
    }
    assert _dispatch("groupem.roll_call_start", {"roll_call_id": "rc-witness-none"}) == {
        "ok": False, "reason": "unknown_roll_call",
    }
    early = _dispatch(
        "groupem.roll_call_start", {"caller_session_id": HOLDER, "roll_call_id": rc, "exec_text": "x"}
    )
    assert early["reason"] == "rewrite_not_ready"
