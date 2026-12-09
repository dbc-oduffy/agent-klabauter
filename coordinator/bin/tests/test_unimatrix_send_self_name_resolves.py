"""A Codex session whose repo name exceeds the registration cap is reachable by its full self-name, its capped
registered name and an unambiguous prefix; all resolve to the same row, and an ambiguous or unknown name refuses.

Default path: the router's resolve_send_target and resolve_relay_target over a tmp_path registry of far mirror rows
shaped like the roster writes them. Pure string matching; no host name is read.
"""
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


router = _load("unimatrix-peer-router.py", "self_name_router")
roster = _load("unimatrix-roster.py", "self_name_roster")

FULL = "example-game-workbench-repo-codex-gipsy-4"
CAPPED = "claude-unreal-holode-codex-gipsy-4"
SID = "01a1fab0-66ce-7073-b564-27f8c32fc2a7"
SID2 = "01a1fab0-66ce-7073-b564-27f8c32fc2a8"


def codex_row(stem, sid, ep):
    pid = os.getpid()
    return {"pid": pid, "name": f"{stem}.gipsy", "unimatrixFarName": stem, "messagingSocketPath": ep,
            "macSocketPath": f"/tmp/cc-socks/{sid}.sock", "farPid": 4242, "unimatrixRemote": "example-operator@Gipsy.local",
            "box": "Gipsy.local", "unimatrixBox": "gipsy", "vendor": "codex", "sessionId": f"peer-{stem}-1",
            "target": sid, "session_id": sid, "provider": "codex", "schema_version": 1, "address_version": 1,
            "aliases": [], "codexHolder": "live", "farPidDomain": "darwin", "startedAt": 1,
            **roster.supervisor_fields(), **roster.far_seen_fields(),
            "procStart": roster.proc_start(pid), "pidDomain": roster.pid_domain()}


def make_router(tmp_path, rows):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for key, row in rows.items():
        (sessions / f"{key}.json").write_text(json.dumps(row), encoding="utf-8")
    return router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")


@pytest.fixture(autouse=True)
def _endpoints_exist(monkeypatch):
    monkeypatch.setattr(router._contract(), "local_box", lambda: "machine-a")
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)


def test_capped_codex_name_cuts_only_an_over_cap_repo_component():
    cut = router._contract().capped_codex_name
    assert cut(FULL) == CAPPED
    assert cut(CAPPED) == CAPPED
    assert cut("short-codex-box-1") == "short-codex-box-1"
    assert cut("not-a-codex-shaped") == "not-a-codex-shaped"


def test_full_self_name_and_listed_name_resolve_to_the_same_row(tmp_path):
    row = codex_row(CAPPED, SID, "/tmp/cc-socks/mirror-a.sock")
    r = make_router(tmp_path, {"a": row})
    listed = r.resolve_send_target(f"{CAPPED}.gipsy")
    assert listed["ok"] and listed["endpoint"] == row["messagingSocketPath"]
    for query in (FULL, f"{FULL}.gipsy", "example-game-workbench-repo-codex-gipsy"):
        got = r.resolve_send_target(query)
        assert got["ok"], query
        assert got["endpoint"] == listed["endpoint"]
        assert got["name"] == f"{CAPPED}.gipsy" == listed["name"]


def test_relay_target_resolves_the_full_self_name_to_the_canonical_row(tmp_path):
    row = codex_row(CAPPED, SID, "/tmp/cc-socks/mirror-a.sock")
    r = make_router(tmp_path, {"a": row})
    got = r.resolve_relay_target(FULL)
    assert got["ok"] and got["endpoint"] == row["messagingSocketPath"] and got["name"] == f"{CAPPED}.gipsy"


def test_prefix_matching_two_sessions_refuses_and_lists_both(tmp_path):
    first = codex_row(CAPPED, SID, "/tmp/cc-socks/mirror-a.sock")
    second = codex_row("claude-unreal-holode-codex-gipsy-5", SID2, "/tmp/cc-socks/mirror-b.sock")
    r = make_router(tmp_path, {"a": first, "b": second})
    got = r.resolve_send_target("example-game-workbench-repo-codex-gipsy")
    assert not got["ok"] and "ambiguous" in got["error"]
    assert f"{CAPPED}.gipsy" in got["error"] and "claude-unreal-holode-codex-gipsy-5.gipsy" in got["error"]
    relay = r.resolve_relay_target("example-game-workbench-repo-codex-gipsy")
    assert not relay["ok"] and "ambiguous" in relay["error"]
    assert r.resolve_send_target(FULL)["name"] == f"{CAPPED}.gipsy"


def test_unknown_and_short_names_still_refuse(tmp_path):
    r = make_router(tmp_path, {"a": codex_row(CAPPED, SID, "/tmp/cc-socks/mirror-a.sock")})
    for query in ("claude-unreal-other-codex-gipsy-4", "claude", ""):
        got = r.resolve_send_target(query)
        assert not got["ok"] and "no session is registered under the name" in got["error"], query
        assert not r.resolve_relay_target(query)["ok"]


def test_prefix_stops_at_a_name_boundary_not_mid_number(tmp_path):
    longer = codex_row("claude-unreal-holode-codex-gipsy-12", SID, "/tmp/cc-socks/mirror-a.sock")
    r = make_router(tmp_path, {"a": longer})
    got = r.resolve_send_target("claude-unreal-holode-codex-gipsy-1")
    assert not got["ok"] and "no session is registered under the name" in got["error"]
    assert r.resolve_send_target("claude-unreal-holode-codex-gipsy")["ok"]


TITLE = "Recovery project agent-klabauter handoff pickup"
BG_SID = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"


def _retitled_entry(name=TITLE, source="auto"):
    return {"pid": 4242, "name": name, "nameSource": source, "sessionId": BG_SID, "cwd": "/work/agent-klabauter"}


def test_own_session_name_of_a_retitled_claude_session_is_its_minted_name(monkeypatch):
    send = _load("unimatrix-send.py", "self_name_send")
    monkeypatch.setattr(send, "_minted_memo", lambda: {})
    step = {4243: 4242}.get
    assert send.own_session_name([_retitled_entry()], parent_of=lambda pid: step(pid), start=4243) == "agent-klabauter-2cb8"
    monkeypatch.setattr(send, "_minted_memo", lambda: {BG_SID: "agent-klabauter-1d"})
    assert send.own_session_name([_retitled_entry()], parent_of=lambda pid: step(pid), start=4243) == "agent-klabauter-1d"
    derived = _retitled_entry("agent-klabauter-1d", "derived")
    assert send.own_session_name([derived], parent_of=lambda pid: step(pid), start=4243) == "agent-klabauter-1d"


def test_parent_binding_names_a_retitled_session_by_its_minted_name(monkeypatch):
    send = _load("unimatrix-send.py", "self_name_send_binding")
    monkeypatch.setattr(send, "_minted_memo", lambda: {BG_SID: "agent-klabauter-1d"})
    bound = send._parent_binding({"COORDINATOR_PARENT_SESSION_ID": BG_SID}, [_retitled_entry()])
    assert bound == ("agent-klabauter-1d", BG_SID)


def test_send_minted_memo_degrades_to_empty_when_unreadable(monkeypatch, tmp_path):
    send = _load("unimatrix-send.py", "self_name_send_unreadable")
    protocol = send._core_module("protocol")
    monkeypatch.setattr(protocol, "router_state_dir", lambda: tmp_path / "unimatrix" / "router")
    (tmp_path / "unimatrix" / "router").mkdir(parents=True)
    (tmp_path / "unimatrix" / "router" / "minted-names.json").write_text("not json")
    assert send._minted_memo() == {}
    monkeypatch.setattr(protocol, "router_state_dir", lambda: (_ for _ in ()).throw(OSError("no home")))
    assert send._minted_memo() == {}
