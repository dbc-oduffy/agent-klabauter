"""An auto-titled live Claude EM resolves to its router agents row, so --list never prints it unregistered."""
import importlib.util
import os
from types import SimpleNamespace
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
SID = "7f441137-d197-47b2-9b8f-5740218c6b21"
TITLE = "Machine-a codex native skill discovery recovery"
MINTED = "agent-klabauter-7f44"
ROW_NAME = "agent-klabauter-7f44-machine-a"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _entry(**over):
    return {"pid": 54824, "sessionId": SID, "cwd": "D:\\agent-klabauter", "name": TITLE, "nameSource": "auto",
            "messagingSocketPath": "\\\\.\\pipe\\LOCAL\\cc-msg-test", **over}


def test_router_roster_row_is_keyed_by_the_minted_name(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    router = _load("auto_titled_router", "unimatrix-peer-router.py")
    protocol = _load("auto_titled_protocol", "_unimatrix/protocol.py")
    rows = router.Router._minted_rows.__get__(SimpleNamespace(state_dir=tmp_path / "state"))([_entry()])
    assert rows[0]["name"] == MINTED
    assert protocol.agent_row(rows[0], "machine-a")["name"] == ROW_NAME


def test_send_finds_the_agents_row_of_an_auto_titled_session(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    send = _load("auto_titled_send", "unimatrix-send.py")
    agents = {ROW_NAME: {"name": ROW_NAME, "box": "machine-a", "vendor": "claude", "this_box": True}}
    row = send._router_row_for(MINTED, agents, lambda: [_entry()], "machine-a")
    assert row == agents[ROW_NAME]


def test_send_still_leaves_an_unbacked_name_unregistered(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    send = _load("auto_titled_send_miss", "unimatrix-send.py")
    agents = {ROW_NAME: {"name": ROW_NAME, "box": "machine-a", "vendor": "claude", "this_box": True}}
    other = _entry(sessionId="aaaa1111-0000-0000-0000-000000000000")
    assert send._router_row_for("agent-klabauter-7f44", agents, lambda: [other], "machine-a") == {}
    assert send._router_row_for("agent-klabauter-ffff", agents, lambda: [_entry()], "machine-a") == {}


CHILD_SID = "573f2f78-b2b8-4f96-84da-dee4cb0e6fcd"


def _child(**over):
    """Shaped like the harness file of the engine-fired `claude -p` driver (31108.json)."""
    return {"pid": 31108, "sessionId": CHILD_SID, "cwd": "D:\\agent-klabauter", "name": "agent-klabauter-30",
            "kind": "interactive", "entrypoint": "sdk-cli", "messagingSocketPath": "\\\\.\\pipe\\LOCAL\\cc-msg-child",
            **over}


def test_router_mints_no_name_for_a_child_session(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    router = _load("auto_titled_router_child", "unimatrix-peer-router.py")
    protocol = _load("auto_titled_protocol_child", "_unimatrix/protocol.py")
    fake = SimpleNamespace(state_dir=tmp_path / "state")
    mint = router.Router._minted_rows.__get__(fake)
    top = _entry(name="agent-klabauter-7f44", nameSource="derived")
    mint([_child(), top, _child(sessionId="aaaa1111-0000-0000-0000-000000000000", nameSource="auto")], record=True)
    memo = protocol.read_minted_memo(tmp_path / "state")
    assert {k: v for k, v in memo.items() if not k.startswith("proc:")} == {SID: "agent-klabauter-7f44"}
    assert not any(k.startswith("proc:31108") for k in memo)  # invariant: the top row's own process key is no child alias
    retitled = _child(nameSource="auto")
    assert mint([retitled]) == [retitled]
    assert mint([_entry()])[0]["name"] == MINTED


def _roster_names(router, tmp_path, monkeypatch, entries):
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda endpoint: True)
    fake = SimpleNamespace(state_dir=tmp_path / "state", peers={}, pending_legs=set(), codex_home=tmp_path,
                           mirror_routes={}, stale_mirror_markers=lambda: {}, peer_stale=lambda name: False,
                           peer_readiness=lambda: {}, transport_sources={})
    fake._misrouted_mirror = lambda entry: False
    fake.external_codex_sendable = router.Router.external_codex_sendable.__get__(fake)
    fake._host_session_snapshot = router.Router._host_session_snapshot.__get__(fake)
    fake._session_rows = lambda: entries
    fake._cycle_rows = lambda: [dict(row) for row in entries]
    fake._minted_rows = router.Router._minted_rows.__get__(fake)
    names, rows = router.Router.roster_rows.__get__(fake)("cli")
    return names, rows


def test_roster_lists_the_auto_titled_em_and_never_the_child(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    router = _load("auto_titled_router_roster", "unimatrix-peer-router.py")
    live = {**_entry(), "pid": os.getpid()}
    child = {**_child(), "pid": os.getpid()}
    names, rows = _roster_names(router, tmp_path, monkeypatch, [live, child])
    assert [r["vendor"] for r in rows] == ["claude"] and rows[0]["name"].startswith(MINTED)
    assert not any("agent-klabauter-30" in n for n in names)


def test_host_role_evidence_never_drops_the_em_agents_row(tmp_path, monkeypatch):
    """session_role colours the --roles column only: an EM the host gave no positive evidence for still has its row."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    router = _load("auto_titled_router_role", "unimatrix-peer-router.py")
    session_role = router._core_module("session_role")
    monkeypatch.setattr(session_role, "classify", lambda *a, **k: "agent", raising=False)
    names, rows = _roster_names(router, tmp_path, monkeypatch, [{**_entry(), "pid": os.getpid()}])
    assert len(rows) == 1 and rows[0]["name"].startswith(MINTED)


def test_lapsed_registration_lease_never_drops_the_em_agents_row(tmp_path, monkeypatch):
    """A host-sessions row that is ended (a lapsed lease) is read by --roles only, never by the roster listing."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    row = tmp_path / "settings" / "host-sessions" / "claude" / f"{SID}.json"
    row.parent.mkdir(parents=True)
    row.write_text('{"schema_version": 1, "session_id": "%s", "provider": "claude", "role": "em", "ended_at": 1}' % SID)
    router = _load("auto_titled_router_lease", "unimatrix-peer-router.py")
    names, rows = _roster_names(router, tmp_path, monkeypatch, [{**_entry(), "pid": os.getpid()}])
    assert len(rows) == 1 and rows[0]["name"].startswith(MINTED)
