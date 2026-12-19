"""--list stamps a mirror row with the box its session runs on, lists a live session as <repo>-<shortid>-<box>, omits an ended session, and a send to a superseded route warns naming the live route."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


us = _load("unimatrix-send.py", "unimatrix_send_superseded")
LOCAL = "mac-mini"
IP = "192.168.0.192"
FAR_SID = "2eaabace-74a9-411e-9a27-046834b7f19e"
LIVE_SID = "d0b591a0-cf5a-4ec5-a326-e3503f3165a6"


def _entry(name, sid, **extra):
    return {"pid": os.getpid(), "name": name, "sessionId": sid, "nameSource": "derived", "cwd": "/x/repo", **extra}


def _far_entries():
    return [
        _entry("repo-a1.192-168-0-192", FAR_SID, unimatrixMirror=True, unimatrixMirrorName="repo-a1"),
        _entry("repo-a1.gipsy", FAR_SID, unimatrixMirror=True, unimatrixBox="gipsy",
               unimatrixMirrorName="repo-a1.192-168-0-192"),
        _entry("repo-a1.machine-a-lan", FAR_SID, unimatrixRemote="example-operator@machine-a-lan", box="machine-a", unimatrixBox="machine-a"),
    ]


def _setup(monkeypatch, entries):
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "_minted_memo", lambda: {})
    monkeypatch.setattr(us, "_member_ip_hosts", lambda: {IP: "machine-a.local"})
    monkeypatch.setattr(us, "_print_down_bridges", lambda: None)
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: LOCAL)


def _rows(capsys):
    lines = capsys.readouterr().out.splitlines()
    return {c[0]: c for c in (line.split("\t") for line in lines[1:] if "\t" in line)}


def test_a_mirror_pushed_over_an_ip_alias_lists_the_far_box_not_this_box(monkeypatch, capsys):
    _setup(monkeypatch, _far_entries() + [_entry("repo-b2", LIVE_SID)])
    us._list_from_sessions()
    rows = _rows(capsys)
    far = {name: cells[1:3] for name, cells in rows.items() if name.startswith("repo-a1")}
    assert len(far) == 3 and all(cells == ["machine-a", "no"] for cells in far.values())
    assert rows["repo-b2-mac-mini"][1:3] == [LOCAL, "yes"]


def test_an_unmapped_ip_alias_and_a_mirror_held_here_keep_their_old_attribution(monkeypatch):
    monkeypatch.setattr(us, "_member_ip_hosts", lambda: {})
    entry = _entry("repo-a1.192-168-0-192", FAR_SID, unimatrixMirror=True, unimatrixMirrorName="repo-a1")
    assert us._mirror_origin_box(entry) == IP
    plain = _entry("repo-a1.Machine-b", FAR_SID, unimatrixMirror=True, unimatrixMirrorName="repo-a1")
    assert us._mirror_origin_box(plain) == ""
    assert us._mirror_origin_box(_entry("repo-a1.192-168-0-192", FAR_SID)) == ""


def test_a_live_session_with_a_task_title_lists_as_repo_shortid_box_and_an_ended_one_is_absent(monkeypatch, capsys):
    titled = _entry("fix the unimatrix thing", LIVE_SID, nameSource="user", cwd="/Users/x/agent-klabauter")
    _setup(monkeypatch, [titled])
    us._list_from_sessions()
    assert list(_rows(capsys)) == ["agent-klabauter-d0b5-mac-mini"]


def test_an_ended_session_entry_is_not_a_live_entry(tmp_path, monkeypatch):
    sess = tmp_path / "sessions"
    sess.mkdir()
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (sess / f"{dead.pid}.json").write_text(
        '{"pid": %d, "name": "repo-ended1", "sessionId": "ffff0000-0000-4000-8000-000000000000"}' % dead.pid,
        encoding="utf-8")
    roster = us._sibling("unimatrix-roster.py", "unimatrix_roster_send")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sess))
    assert us._session_entries() == []


def test_a_send_to_a_superseded_route_warns_and_names_the_live_route():
    entries = _far_entries()
    mirror = us.superseded_route_warning("repo-a1.192-168-0-192", entries)
    assert "superseded route" in mirror and "live route is repo-a1.machine-a-lan" in mirror
    assert "live route is repo-a1.machine-a-lan" in us.superseded_route_warning("repo-a1.gipsy", entries)


def test_a_send_to_the_live_route_or_an_unknown_name_warns_nothing():
    entries = _far_entries() + [_entry("repo-b2", LIVE_SID)]
    assert us.superseded_route_warning("repo-a1.machine-a-lan", entries) == ""
    assert us.superseded_route_warning("repo-b2", entries) == ""
    assert us.superseded_route_warning("nobody", entries) == ""


def test_the_send_path_prints_the_warning_before_the_router_call(monkeypatch, capsys):
    monkeypatch.setattr(us, "_session_entries", lambda: _far_entries())
    monkeypatch.setattr(us, "own_target", lambda: "cli-target")
    monkeypatch.setattr(us, "own_session_name", lambda: "")
    monkeypatch.setattr(us, "_vibe_route", lambda t: "")
    monkeypatch.setattr(us, "_muse_route", lambda t: "")
    monkeypatch.setattr(us, "_codex_route", lambda t: "")

    class _Router:
        @staticmethod
        def request_line(ctl, req):
            return {"ok": False, "error": "stop here"}

    assert us._send_one_reply(_Router, "ctl", "repo-a1.192-168-0-192", "hi", []) == 1
    assert "live route is repo-a1.machine-a-lan" in capsys.readouterr().err


def test_the_computed_folder_hex_name_beats_a_stored_name_minted_for_another_session():
    protocol = us._core_module("protocol")
    row = _entry("fix the thing", LIVE_SID, nameSource="user", cwd="/Users/x/agent-klabauter")
    stale = {LIVE_SID: "agent-klabauter-8017", protocol._process_key(row): "agent-klabauter-8017"}
    assert protocol.minted_name(row, stale) == "agent-klabauter-d0b5"


def test_a_stored_name_for_this_session_or_without_a_foreign_hex_tail_still_wins():
    protocol = us._core_module("protocol")
    row = _entry("fix the thing", LIVE_SID, nameSource="user", cwd="/Users/x/agent-klabauter")
    assert protocol.minted_name(row, {LIVE_SID: "agent-klabauter-d0b5"}) == "agent-klabauter-d0b5"
    assert protocol.minted_name(row, {LIVE_SID: "em-alpha"}) == "em-alpha"
