"""roster() never exports a reply-inbox mirror that another box registered to a peer that is a third box."""
import importlib.util
import json
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture
def relay(monkeypatch):
    spec = importlib.util.spec_from_file_location("relay_no_repush", BIN / "unimatrix-relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "local_box", lambda: "machine-b")
    monkeypatch.setattr(mod, "_attest_rows", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_daemon_entries", lambda physical: [])
    monkeypatch.setattr(mod, "codex_export_refused", lambda d, cache: False)
    return mod


def inbox(name, origin):
    return {"pid": 7, "name": name, "messagingSocketPath": f"/tmp/{name}.sock", "unimatrixMirror": True,
            "unimatrixReplyInbox": True, "unimatrixClient": "10.0.0.9", "unimatrixBox": origin}


def exported(relay, monkeypatch, capsys, rows, peer):
    monkeypatch.setitem(relay._PEER, "box", peer)
    monkeypatch.setattr(relay, "entries", lambda: [(r["pid"], r, "") for r in rows])
    relay.roster()
    return [json.loads(ln)["entry"]["name"] for ln in capsys.readouterr().out.splitlines()]


def test_a_reply_inbox_from_a_third_box_is_not_exported_to_another_peer(relay, monkeypatch, capsys):
    rows = [inbox("machine-a.machine-a", "machine-a")]
    assert exported(relay, monkeypatch, capsys, rows, "mac-mini") == []


def test_a_reply_inbox_is_still_exported_to_the_box_that_registered_it(relay, monkeypatch, capsys):
    rows = [inbox("machine-a.machine-a", "Machine-a.local")]
    assert exported(relay, monkeypatch, capsys, rows, "machine-a") == ["machine-a.machine-a"]


def test_a_reply_inbox_from_this_box_or_with_no_recorded_origin_stays_exported(relay, monkeypatch, capsys):
    rows = [inbox("own.machine-b", "machine-b"), inbox("anon", None)]
    assert exported(relay, monkeypatch, capsys, rows, "mac-mini") == ["own.machine-b", "anon"]


def test_a_poll_with_no_peer_cannot_tell_a_third_box_and_exports(relay, monkeypatch, capsys):
    assert exported(relay, monkeypatch, capsys, [inbox("machine-a.machine-a", "machine-a")], None) == ["machine-a.machine-a"]
