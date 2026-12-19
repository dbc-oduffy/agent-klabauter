"""--list stamps a mirror row with the box its session runs on, lists a live session as <repo>-<shortid>-<box>, omits an ended session, and a send to a superseded route goes once, by the live route, with a receipt that says so."""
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


def test_a_superseded_route_resolves_to_the_live_route_name():
    entries = _far_entries()
    assert us.superseded_live_route("repo-a1.192-168-0-192", entries) == "repo-a1.machine-a-lan"
    assert us.superseded_live_route("repo-a1.gipsy", entries) == "repo-a1.machine-a-lan"


def test_the_live_route_or_an_unknown_name_resolves_to_nothing():
    entries = _far_entries() + [_entry("repo-b2", LIVE_SID)]
    assert us.superseded_live_route("repo-a1.machine-a-lan", entries) == ""
    assert us.superseded_live_route("repo-b2", entries) == ""
    assert us.superseded_live_route("nobody", entries) == ""
    assert us.superseded_live_route("sid:" + FAR_SID, entries) == ""


class _Router:
    ROUTER_ENDPOINT_SEED = "seed"

    def __init__(self, resp):
        self.resp = resp
        self.sends = []

    def endpoint_path(self, seed, d=None):
        return "ctl"

    def request_line(self, ctl, req, *timeout):
        if req.get("op") == "send":
            self.sends.append(req)
        return self.resp


def _drive(monkeypatch, tmp_path, resp, to):
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"),
                     ("COORDINATOR_SETTINGS_HOME", "settings"), ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))
    (tmp_path / "host" / "settings" / "unimatrix").mkdir(parents=True)
    (tmp_path / "host" / "settings" / "unimatrix" / "deliveries.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(us, "RELAY_SETTLE_SECONDS", 0)
    monkeypatch.setattr(us, "_session_entries", lambda: _far_entries())
    monkeypatch.setattr(us, "own_target", lambda: "cli-target")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_vibe_route", lambda t: "")
    monkeypatch.setattr(us, "_muse_route", lambda t: "")
    monkeypatch.setattr(us, "_codex_route", lambda t: "")
    watched = []

    def _outcome(mirror, started, reply):
        watched.append(mirror)
        return {"ok": True, "injected": True, "reached_session": mirror}

    monkeypatch.setattr(us, "relay_outcome", _outcome)
    router = _Router(resp)
    router.watched = watched
    monkeypatch.setattr(us, "_router", lambda: router)
    return router, us.main(["--to", to, "hi"])


def test_a_send_to_a_superseded_name_goes_once_to_the_live_name_and_the_receipt_says_so(monkeypatch, tmp_path, capsys):
    router, rc = _drive(monkeypatch, tmp_path, {"ok": True, "written": True, "msg_id": "m1"}, "repo-a1.192-168-0-192")
    out = capsys.readouterr()
    assert rc == 0 and [s["to"] for s in router.sends] == ["repo-a1.machine-a-lan"]
    assert ("sent once, by the live route repo-a1.machine-a-lan; repo-a1.192-168-0-192 is a superseded route "
            "to the same session, do not resend") in out.out.splitlines()
    assert "warning" not in out.err
    assert set(router.watched) <= {"repo-a1.machine-a-lan"}


def test_a_refused_send_by_the_live_route_names_it_and_does_not_claim_sent_once(monkeypatch, tmp_path, capsys):
    router, rc = _drive(monkeypatch, tmp_path, {"ok": False, "error": "stop here"}, "repo-a1.gipsy")
    out = capsys.readouterr()
    assert rc == 1 and [s["to"] for s in router.sends] == ["repo-a1.machine-a-lan"]
    assert "sent once" not in out.out + out.err
    assert "repo-a1.gipsy is superseded by repo-a1.machine-a-lan" in out.err


def test_a_send_to_the_live_name_prints_no_superseded_line(monkeypatch, tmp_path, capsys):
    router, rc = _drive(monkeypatch, tmp_path, {"ok": True, "written": True, "msg_id": "m1"}, "repo-a1.machine-a-lan")
    out = capsys.readouterr()
    assert rc == 0, out
    assert [s["to"] for s in router.sends] == ["repo-a1.machine-a-lan"]
    assert "sent once" not in out.out and "superseded" not in out.err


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
