"""The router-backed --list resolves an IP-literal box stamp to the member's box and lists one row per session id."""
import importlib.util
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


us = _load("unimatrix-send.py", "unimatrix_send_single_box")
LOCAL = "mac-mini"
IP = "192.168.0.192"
SID = "5a5a5a5a-0000-4000-8000-000000000001"


def _setup(monkeypatch, entries, agents):
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "_minted_memo", lambda: {})
    monkeypatch.setattr(us, "_member_ip_hosts", lambda: {IP: "machine-a.local"})
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: LOCAL)
    resp = {"ok": True, "reachable": [a["name"] for a in agents], "agents": agents, "peers": []}
    return us._resolve_roster(resp)


def test_ip_literal_box_stamp_lists_under_the_members_box(monkeypatch):
    agents = [{"name": "far-x", "box": IP, "vendor": "codex", "this_box": False}]
    roster = _setup(monkeypatch, [], agents)
    assert roster["owners"]["far-x"] == "machine-a"


def test_unmapped_ip_literal_stays_whole(monkeypatch):
    agents = [{"name": "far-x", "box": "10.9.9.9", "vendor": "codex", "this_box": False}]
    assert _setup(monkeypatch, [], agents)["owners"]["far-x"] == "10.9.9.9"


def test_two_names_for_one_session_list_once_keeping_the_this_box_row(monkeypatch):
    entries = [{"name": "s-one", "sessionId": SID, "pid": 1},
               {"name": "s-one.gipsy", "sessionId": SID, "pid": 2, "unimatrixMirror": True,
                "unimatrixMirrorName": "s-one.gipsy"}]
    agents = [{"name": "s-one.gipsy", "box": "gipsy", "vendor": "codex", "this_box": False},
              {"name": "s-one", "box": LOCAL, "vendor": "codex", "this_box": True}]
    roster = _setup(monkeypatch, entries, agents)
    assert roster["reachable"] == ["s-one"]
    assert set(roster["owners"]) == {"s-one"}


def test_distinct_sessions_and_sessionless_names_are_never_collapsed(monkeypatch):
    entries = [{"name": "a", "sessionId": "sid-a", "pid": 1}, {"name": "b", "sessionId": "sid-b", "pid": 2}]
    agents = [{"name": n, "box": LOCAL, "vendor": "codex", "this_box": True} for n in ("a", "b", "c", "d")]
    assert _setup(monkeypatch, entries, agents)["reachable"] == ["a", "b", "c", "d"]
