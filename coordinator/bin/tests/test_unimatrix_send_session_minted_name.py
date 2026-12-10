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


def test_send_session_still_refuses_another_sessions_name(relay):
    with pytest.raises(SystemExit) as refused:
        relay._session_path(11, expected_name_digest=relay.name_digest("agent-klabauter-c6"))
    assert str(refused.value).startswith("target mismatch")
