"""Relay-session parsing, classification and reaping, all over injected inputs."""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "unimatrix_relay_sessions_under_test",
    Path(__file__).resolve().parents[1] / "lib" / "unimatrix_relay_sessions.py")
rs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rs)

PS = """  PID  PPID STARTED                      COMMAND
  101   100 Wed Nov 11 21:38:02 2026 /opt/homebrew/bin/python3 unimatrix/unimatrix-relay.py
  102     1 Thu Nov 12 04:43:10 2026 /opt/homebrew/bin/python3 unimatrix/unimatrix-relay.py
  103   100 Thu Nov 12  6:00:00 2026 /opt/homebrew/bin/python3 unimatrix/unimatrix-file-relay.py --peer b
  104   100 Thu Nov 12  6:00:00 2026 vim unimatrix-relay.py
  105   100 Thu Nov 12  6:00:00 2026 /usr/bin/python3 other.py
garbage line
"""


def _ts(s):
    return time.mktime(time.strptime(s, "%a %b %d %H:%M:%S %Y"))


def test_list_picks_only_relay_argv_and_parses_padded_day():
    got = rs.list_relay_sessions(PS)
    assert [s.pid for s in got] == [101, 102, 103]
    assert got[2].script == "unimatrix-file-relay.py"
    assert got[2].started == _ts("Thu Nov 12 06:00:00 2026")


def test_classify_mismatched_stale_live():
    sessions = rs.list_relay_sessions(PS)
    script = _ts("Thu Nov 12 05:00:00 2026")
    out = rs.classify_relay_sessions(sessions, script, lambda ppid: ppid == 100)
    assert [s.pid for s in out[rs.MISMATCHED]] == [101]
    assert [s.pid for s in out[rs.STALE]] == [102]
    assert [s.pid for s in out[rs.LIVE]] == [103]


def test_dead_parent_is_stale_and_mapping_stamp_is_per_script():
    sessions = rs.list_relay_sessions(PS)
    out = rs.classify_relay_sessions(
        sessions, {"unimatrix-relay.py": 0.0}, lambda ppid: False)
    assert len(out[rs.STALE]) == 3
    out = rs.classify_relay_sessions(sessions, {"unimatrix-relay.py": 0.0}, lambda ppid: True)
    assert [s.pid for s in out[rs.LIVE]] == [101, 103]


def test_reap_kills_only_given_and_tolerates_gone_and_denied():
    sessions = rs.list_relay_sessions(PS)
    seen = []

    def kill(pid):
        seen.append(pid)
        if pid == 102:
            raise ProcessLookupError
        if pid == 103:
            raise PermissionError

    reaped, failed = rs.reap(sessions, kill)
    assert seen == [101, 102, 103]
    assert reaped == [101, 102] and failed == [103]
    assert rs.reap([], kill) == ([], [])


def test_same_key_successor_makes_the_older_session_stale():
    sessions = rs.list_relay_sessions(PS)
    out = rs.classify_relay_sessions(sessions, 0.0, lambda ppid: True,
                                     key=lambda s: s.ppid)
    assert [s.pid for s in out[rs.STALE]] == [101, 102]  # 102 is orphaned (ppid 1) regardless
    assert [s.pid for s in out[rs.LIVE]] == [103]
    # without a key nothing is superseded
    out = rs.classify_relay_sessions(sessions, 0.0, lambda ppid: True)
    assert out[rs.STALE] == [sessions[1]]


def test_distinct_or_none_keys_never_supersede():
    sessions = rs.list_relay_sessions(PS)
    out = rs.classify_relay_sessions(sessions, 0.0, lambda ppid: True, key=lambda s: s.pid)
    assert [s.pid for s in out[rs.STALE]] == [102]
    out = rs.classify_relay_sessions(sessions, 0.0, lambda ppid: True, key=lambda s: None)
    assert [s.pid for s in out[rs.STALE]] == [102]


def test_reap_releases_each_reaped_session_but_not_a_denied_one():
    sessions = rs.list_relay_sessions(PS)
    released = []

    def kill(pid):
        if pid == 103:
            raise PermissionError

    reaped, failed = rs.reap(sessions, kill, release=lambda s: released.append(s.pid))
    assert reaped == [101, 102] and failed == [103]
    assert released == [101, 102]

    def boom(s):
        raise OSError

    assert rs.reap(sessions[:1], kill, release=boom) == ([101], [])


def test_ps_snapshot_sets_locale_and_swallows_failure():
    calls = []

    class R:
        returncode = 0
        stdout = "out"

    def run(argv, **kw):
        calls.append((argv, kw))
        return R()

    assert rs.ps_snapshot(run) == "out"
    assert calls[0][0] == rs.PS_ARGV and calls[0][1]["env"]["LC_ALL"] == "C"

    def boom(argv, **kw):
        raise OSError

    assert rs.ps_snapshot(boom) == ""


def _relay_roster_rows(monkeypatch, capsys, entry, memo_dir):
    import json
    import types

    spec = importlib.util.spec_from_file_location(
        "unimatrix_relay_minted_under_test", Path(__file__).resolve().parents[1] / "unimatrix-relay.py")
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    helpers = types.SimpleNamespace(session_identity=lambda d: {})
    monkeypatch.setattr(relay._core_module("protocol"), "router_state_dir", lambda: memo_dir / "unimatrix" / "router")
    monkeypatch.setattr(relay, "engine_fields", lambda: {})
    monkeypatch.setattr(relay, "load_roster", lambda: helpers)
    monkeypatch.setattr(relay, "entries", lambda: iter([(1, entry, "1.k.key")]))
    monkeypatch.setattr(relay, "codex_export_refused", lambda d, cache: False)
    monkeypatch.setattr(relay, "_daemon_entries", lambda physical: [])
    monkeypatch.setattr(relay, "_attest_rows", lambda rows, inbox_rows, *_: None)
    relay.roster()
    return [json.loads(line)["entry"] for line in capsys.readouterr().out.splitlines()]


def test_a_retitled_local_claude_row_is_pushed_far_under_its_minted_name(monkeypatch, capsys, tmp_path):
    import json

    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    title = "Recovery project agent-klabauter handoff pickup"
    entry = {"name": title, "nameSource": "auto", "sessionId": sid, "pid": 1, "cwd": "/work/agent-klabauter"}
    (tmp_path / "unimatrix" / "router").mkdir(parents=True)
    assert _relay_roster_rows(monkeypatch, capsys, dict(entry), tmp_path)[0]["name"] == "agent-klabauter-2cb8"
    (tmp_path / "unimatrix" / "router" / "minted-names.json").write_text(json.dumps({sid: "agent-klabauter-1d"}))
    pushed = _relay_roster_rows(monkeypatch, capsys, dict(entry), tmp_path)[0]
    assert pushed["name"] == "agent-klabauter-1d" and title not in json.dumps(pushed)
    derived = {**entry, "name": "agent-klabauter-1d", "nameSource": "derived"}
    assert _relay_roster_rows(monkeypatch, capsys, derived, tmp_path)[0]["name"] == "agent-klabauter-1d"


def test_relay_pushes_the_projection_when_the_memo_is_unreadable(monkeypatch, capsys, tmp_path):
    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    entry = {"name": "Some title", "nameSource": "user", "sessionId": sid, "pid": 1, "cwd": "/work/agent-klabauter"}
    (tmp_path / "unimatrix" / "router").mkdir(parents=True)
    (tmp_path / "unimatrix" / "router" / "minted-names.json").write_text("not json")
    assert _relay_roster_rows(monkeypatch, capsys, dict(entry), tmp_path)[0]["name"] == "agent-klabauter-2cb8"
    assert _relay_roster_rows(monkeypatch, capsys, dict(entry), tmp_path / "absent-home")[0]["name"] == "agent-klabauter-2cb8"
