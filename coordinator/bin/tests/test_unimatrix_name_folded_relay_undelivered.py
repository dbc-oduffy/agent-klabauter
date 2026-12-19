"""A name-folded send nothing took reads `undelivered` under --status, and a live local Codex face resolves by `<face>.<localbox>`.

Default path: Router._dispatch_folded over a tmp_path session registry, then message_status.lookup/describe on the
journalled msg id; Router.resolve_relay_target for the box-suffixed face. The local box is derived from the contract.
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pr = _load("unimatrix-peer-router.py", "folded_undelivered_router")
ms = pr._core_module("message_status")

FACE = "codex-fixture-face-7"
TYPED = "Fixture-Session-A"
CANON = "fixture-session-a"


class _LiveFace:
    def poll(self):
        return None


@pytest.fixture
def settings(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _router(tmp_path, *names):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    for name in names:
        (sessions / f"{name}.json").write_text(json.dumps(
            {"name": name, "pid": os.getpid(), "messagingSocketPath": str(tmp_path / f"{name}.sock"),
             "sessionId": f"sid-{name}"}))
    return pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps", adapters={})


def _fold(r, to=TYPED):
    return asyncio.run(r._dispatch_folded({"op": "send", "to": to, "as": "cli", "text": "fixture text for the fold"}))


def _described(msg_id):
    return ms.describe(ms.lookup(msg_id))


def test_fold_to_a_name_with_no_live_inbox_reads_undelivered_never_sent(tmp_path, settings, monkeypatch):
    r = _router(tmp_path, CANON)
    dispatched = []

    async def dispatch_once(req):
        dispatched.append(req["to"])
        if req["to"] == TYPED:
            return {"ok": False, "error": "no session is registered", "miss": True}
        return {"ok": True, "msg_id": "wrote-to-dead-inbox", "written": True}

    monkeypatch.setattr(r, "_dispatch_once", dispatch_once)
    monkeypatch.setattr(r, "resolve_send_target", lambda name, **kw: {"ok": False, "error": f"no live inbox for {name}"})
    out = _fold(r)
    assert out["ok"] is False and out["resolved_to"] == CANON and out["error"].startswith("undelivered")
    assert dispatched == [TYPED]  # the fold never dispatched to the dead inbox
    assert out["msg_id"] != "wrote-to-dead-inbox"
    text = _described(out["msg_id"])
    assert text.startswith("undelivered") and "SENT" not in text


def test_fold_whose_dispatch_is_refused_reads_undelivered(tmp_path, settings, monkeypatch):
    r = _router(tmp_path, CANON)

    async def dispatch_once(req):
        if req["to"] == TYPED:
            return {"ok": False, "error": "no session is registered", "miss": True}
        return {"ok": False, "error": "delivery to the session failed"}

    monkeypatch.setattr(r, "_dispatch_once", dispatch_once)
    out = _fold(r)
    assert out["ok"] is False and out["resolved_to"] == CANON
    assert _described(out["msg_id"]).startswith("undelivered: delivery to the session failed")


def test_fold_that_lands_keeps_its_own_receipt_and_journals_no_failure(tmp_path, settings, monkeypatch):
    r = _router(tmp_path, CANON)

    async def dispatch_once(req):
        if req["to"] == TYPED:
            return {"ok": False, "error": "no session is registered", "miss": True}
        return {"ok": True, "msg_id": "landed-1", "written": True}

    monkeypatch.setattr(r, "_dispatch_once", dispatch_once)
    out = _fold(r)
    assert out == {"ok": True, "msg_id": "landed-1", "written": True, "resolved_to": CANON}
    assert ms.lookup("landed-1")["state"] == "unknown"


def _face_router(tmp_path):
    r = _router(tmp_path)
    r.peers[FACE] = {"name": FACE, "vendor": "codex", "target": "t7"}
    r.faces[FACE] = _LiveFace()
    r.peer_stale = lambda name: False
    return r


def test_box_suffixed_live_codex_face_resolves_to_the_face(tmp_path):
    r = _face_router(tmp_path)
    local = pr._contract().local_box()
    out = r.resolve_relay_target(f"{FACE}.{local}")
    assert out["ok"] is True and out["endpoint"] == r.endpoint_of(FACE) and out["name"] == FACE
    assert "RELAY-TARGET" in (tmp_path / "state" / "unimatrix-peer-router.log").read_text()


def test_far_box_suffix_and_dead_face_still_refuse(tmp_path):
    r = _face_router(tmp_path)
    local = pr._contract().local_box()
    assert r.resolve_relay_target(f"{FACE}.{local}-far-fixture")["ok"] is False
    assert r.resolve_relay_target(f"unknown-stem.{local}")["ok"] is False
    del r.faces[FACE]
    assert r.resolve_relay_target(f"{FACE}.{local}")["ok"] is False
    r.faces[FACE] = _LiveFace()
    r.peer_stale = lambda name: True
    assert r.resolve_relay_target(f"{FACE}.{local}")["ok"] is False
