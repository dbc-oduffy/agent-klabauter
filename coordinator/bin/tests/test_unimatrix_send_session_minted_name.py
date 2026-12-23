"""send-session resolves a retitled Claude session by the minted name its far roster row published."""
import importlib.util
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
PIPE = "\\\\.\\pipe\\LOCAL\\cc-msg-claude"
SID = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
TITLE = "Muse EM C6 handoff recovery"
MINTED = "coordinator-content-repo-2cb8"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    spec = importlib.util.spec_from_file_location("send_session_minted_relay", BIN / "unimatrix-relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "local_box", lambda: "machine-b")
    monkeypatch.setattr(mod, "endpoint_kind", lambda platform=None: "pipe")
    monkeypatch.setattr(mod, "_router_resolve", lambda name: None)
    entry = {"name": TITLE, "nameSource": "user", "sessionId": SID, "messagingSocketPath": PIPE, "cwd": "/work/coordinator-content-repo"}
    monkeypatch.setattr(mod, "entries", lambda: iter([(11, entry, "11.key")]))
    return mod


def test_send_session_accepts_the_minted_name_the_roster_published(relay):
    assert relay._session_path(11, expected_name_digest=relay.name_digest(MINTED), expected_session_id=SID) == PIPE
    assert relay._REACHED["session"] == SID


def _protocol():
    import sys

    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    from _unimatrix import protocol

    return protocol


MINT_SID = "d0b591a0-cf5a-4ec5-a326-e3503f3165a6"


def _retitled_row(sid=MINT_SID):
    return {"name": "Some title", "nameSource": "user", "sessionId": sid, "cwd": "/work/agent-klabauter", "pid": 4242}


def test_a_stored_entry_minted_for_another_session_id_loses_to_the_computed_name():
    protocol = _protocol()
    row = _retitled_row()
    assert protocol.minted_name(row, {MINT_SID: "agent-klabauter-8017"}) == "agent-klabauter-d0b5"


def test_a_stored_entry_for_the_same_session_id_is_kept():
    protocol = _protocol()
    assert protocol.minted_name(_retitled_row(), {MINT_SID: "agent-klabauter-d0b5"}) == "agent-klabauter-d0b5"
    assert protocol.minted_name(_retitled_row(), {MINT_SID: "agent-klabauter-custom"}) == "agent-klabauter-custom"


def test_only_the_same_process_start_keeps_a_name_minted_under_an_earlier_session_id():
    protocol = _protocol()
    row = {**_retitled_row(), "procStart": "Tue Dec 22 10:00:00 2026"}
    memo = {protocol._process_key(row): "agent-klabauter-8017"}
    assert protocol.minted_name(row, memo) == "agent-klabauter-8017"
    recycled_pid = {**row, "procStart": "Tue Dec 22 11:00:00 2026"}
    assert protocol.minted_name(recycled_pid, memo) == "agent-klabauter-d0b5"
    bare = _retitled_row()
    assert protocol.minted_name(bare, {protocol._process_key(bare): "agent-klabauter-8017"}) == "agent-klabauter-d0b5"


def test_record_minted_never_persists_an_entry_for_a_different_session_id(tmp_path):
    protocol = _protocol()
    stale = {"name": "agent-klabauter-8017", "nameSource": "derived", "sessionId": MINT_SID, "cwd": "/work/agent-klabauter", "pid": 4242}
    assert protocol.record_minted(tmp_path, [stale]) == {}
    good = {**stale, "name": "agent-klabauter-d0b5"}
    assert protocol.record_minted(tmp_path, [good])[MINT_SID] == "agent-klabauter-d0b5"


def test_send_session_still_refuses_another_sessions_name(relay):
    with pytest.raises(SystemExit) as refused:
        relay._session_path(11, expected_name_digest=relay.name_digest("agent-klabauter-c6"))
    assert str(refused.value).startswith("target mismatch")
