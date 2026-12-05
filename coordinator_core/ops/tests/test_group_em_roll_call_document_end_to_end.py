"""End to end: groupem.roll_call -> two-phase replies -> groupem.roll_call_document through ipc dispatch."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.group_em import box_registry, gem_home, remote_roster, roll_call, roll_call_deliver
from coordinator_core.ops import group_em_roll_call, group_em_roll_call_document  # noqa: F401 -- registers the ops
from coordinator_core.session import peer_roster

ISSUER, FAR = "boxa", "boxb"
HOLDER = "sid-caller"
EM_ONE, EM_TWO = "sid-em-one", "sid-em-two"
REPORT = {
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
        lambda *a, **k: [
            _peer(HOLDER, "caller", True), _peer(EM_ONE, "em-one"), _peer(EM_TWO, "em-two"),
        ],
    )
    monkeypatch.setattr(roll_call_deliver, "launch", lambda path, **k: {"launched": True, "pid": 1})
    return home


def _reply(rc: str, session_key: str, **fields) -> dict:
    return _dispatch(
        "groupem.roll_call_reply",
        {"roll_call_id": rc, "session_key": session_key, "eta": "2026-12-05", **fields},
    )


def _open() -> str:
    out = _dispatch("groupem.roll_call", {"caller_session_id": HOLDER, "dry_run": True})
    assert {row["session_id"] for row in out["local"]} == {EM_ONE, EM_TWO}
    return out["roll_call_id"]


def test_document_then_exec_rewrite_through_dispatch(live):
    rc = _open()
    assert _reply(rc, EM_ONE)["result"] == "stored"
    assert _reply(rc, EM_ONE, phase="scout", report=REPORT)["result"] == "stored"
    assert _reply(rc, EM_TWO)["result"] == "stored"

    out = _dispatch("groupem.roll_call_document", {"roll_call_id": rc, "caller_session_id": HOLDER})
    assert out["ok"] is True and out["roll_call_id"] == rc
    assert out["rewrite"]["agent_type"] == "coordinator:lean-reader"
    assert out["phases"]["scout"]["replied"] == [EM_ONE]
    assert [row["key"] for row in out["phases"]["scout"]["missing"]] == [EM_TWO]
    document = Path(out["document_path"])
    text = document.read_text(encoding="utf-8")
    scout_table = text.split("### Scout coverage", 1)[1].split("\n## ", 1)[0]
    assert "| em-two | missing |" in scout_table and "em-one" not in scout_table
    assert "No reply received." in text
    brief = Path(out["rewrite"]["brief_path"])
    assert brief.is_file() and str(document) in brief.read_text(encoding="utf-8")

    first = document.read_bytes()
    _dispatch("groupem.roll_call_document", {"roll_call_id": rc, "caller_session_id": HOLDER})
    assert document.read_bytes() == first

    exec_out = _dispatch(
        "groupem.roll_call_document",
        {"roll_call_id": rc, "caller_session_id": HOLDER, "exec_text": "Exec summary"},
    )
    assert exec_out["ok"] is True
    assert exec_out["exec_path"] == out["rewrite"]["output_path"]
    assert Path(exec_out["exec_path"]).read_text(encoding="utf-8") == "Exec summary\n"


def test_non_holder_writes_nothing_and_an_unknown_id_is_named(live):
    rc = _open()
    for extra in ({}, {"exec_text": "x"}):
        out = _dispatch("groupem.roll_call_document", {"roll_call_id": rc, "caller_session_id": EM_ONE, **extra})
        assert out == {"ok": False, "reason": "not_group_em"}
    record = roll_call.record_path(rc)
    assert sorted(p.name for p in record.parent.iterdir() if p.suffix != ".lock") == [record.name]

    missing = _dispatch("groupem.roll_call_document", {"roll_call_id": "rc-nope", "caller_session_id": EM_ONE})
    assert missing == {"ok": False, "reason": "unknown_roll_call"}
