"""A live Claude EM keeps its Unimatrix alias registered in `unimatrix-send --list` across resume and compaction."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
ALIAS = "agent-klabauter-7f44"
OLD_SID = "7f441137-d197-47b2-9b8f-5740218c6b21"
NEW_SID = "c0de5eed-1111-4222-8333-444455556666"
TITLE = "Machine-a codex native skill discovery recovery"
PIPE = "\\\\.\\pipe\\LOCAL\\cc-msg-em"
NEW_PIPE = "\\\\.\\pipe\\LOCAL\\cc-msg-em-resumed"
BOX = "machine-a"

us = importlib.util.module_from_spec(importlib.util.spec_from_file_location("em_alias_send", BIN / "unimatrix-send.py"))
us.__spec__.loader.exec_module(us)
router = importlib.util.module_from_spec(importlib.util.spec_from_file_location("em_alias_router", BIN / "unimatrix-peer-router.py"))
router.__spec__.loader.exec_module(router)


def _entry(**over) -> dict:
    return {"pid": os.getpid(), "sessionId": OLD_SID, "cwd": "D:\\agent-klabauter", "name": ALIAS,
            "nameSource": "derived", "messagingSocketPath": PIPE,
            "procStart": router._core_module("proc").proc_start(os.getpid()), **over}


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, listing) -> None:
        self.listing = listing

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        return self.listing


class _Era:
    """One router + send view over the harness session records that exist at one moment."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.state = tmp_path / "settings" / "unimatrix" / "router"
        self.live_endpoints = {PIPE, NEW_PIPE}
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(router._contract(), "local_box", lambda: BOX)
        monkeypatch.setattr(router._transport(), "endpoint_exists", lambda endpoint: endpoint in self.live_endpoints)

    def listing(self, records) -> dict:
        fake = SimpleNamespace(state_dir=self.state, peers={}, pending_legs=set(), codex_home=self.state, mirror_routes={},
                               stale_mirror_markers=lambda: {}, peer_stale=lambda name: False,
                               peer_readiness=lambda: {}, transport_sources={})
        fake._misrouted_mirror = lambda entry: False
        fake.external_codex_sendable = router.Router.external_codex_sendable.__get__(fake)
        fake._host_session_snapshot = router.Router._host_session_snapshot.__get__(fake)
        fake._minted_rows = router.Router._minted_rows.__get__(fake)
        fake._session_rows = lambda: fake._minted_rows(list(records), record=True)
        fake._cycle_rows = fake._session_rows
        names, rows = router.Router.roster_rows.__get__(fake)("cli")
        return {"ok": True, "peers": [], "reachable": names, "agents": rows}

    def states(self, records, capsys) -> dict:
        """The STATE cell `unimatrix-send --list` prints for each row, keyed by printed name."""
        mp = self.monkeypatch
        contract = us._sibling("unimatrix-peer-contract.py", "em_alias_send_contract")
        mp.setattr(contract, "local_box", lambda: BOX)
        real = us._sibling
        mp.setattr(us, "_sibling", lambda f, m: contract if f == "unimatrix-peer-contract.py" else real(f, m))
        mp.setattr(us, "_session_entries", lambda: list(records))
        mp.setattr(us, "_router", lambda: _Router(self.listing(records)))
        mp.setattr(us, "_alive_cell", lambda row: "-")
        assert us.main(["--list"]) == 0
        cells = (ln.split("\t") for ln in capsys.readouterr().out.split("\n") if "\t" in ln)
        return {cell[0]: cell[4] for cell in cells}


@pytest.fixture
def era(tmp_path, monkeypatch) -> _Era:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    return _Era(tmp_path, monkeypatch)


def _alias_states(states) -> list:
    return [state for name, state in states.items() if name.startswith(ALIAS)]


def _first_listing(era, capsys) -> None:
    states = era.states([_entry()], capsys)
    assert _alias_states(states) == ["session"]


def test_fresh_derived_em_record_lists_its_alias_registered(era, capsys):
    assert [s for s in _alias_states(era.states([_entry()], capsys)) if s != "unregistered"]


def test_resumed_em_with_a_new_session_id_keeps_its_alias_registered(era, capsys):
    _first_listing(era, capsys)
    resumed = _entry(sessionId=NEW_SID, name=TITLE, nameSource="auto")
    states = _alias_states(era.states([resumed], capsys))
    assert states and "unregistered" not in states, f"original alias {ALIAS} lists {states or 'absent'} after resume"


def test_compacted_em_with_a_retitled_record_keeps_its_alias_registered(era, capsys):
    _first_listing(era, capsys)
    retitled = _entry(name=TITLE, nameSource="user")
    states = _alias_states(era.states([retitled], capsys))
    assert states and "unregistered" not in states, f"original alias {ALIAS} lists {states or 'absent'} after compaction"


def test_resumed_and_retitled_em_on_a_new_endpoint_keeps_its_alias_registered(era, capsys):
    _first_listing(era, capsys)
    resumed = _entry(sessionId=NEW_SID, name=TITLE, nameSource="user", messagingSocketPath=NEW_PIPE)
    states = _alias_states(era.states([resumed], capsys))
    assert states and "unregistered" not in states, f"original alias {ALIAS} lists {states or 'absent'} after resume"


def test_successor_record_without_a_live_endpoint_never_lists_the_alias_registered(era, capsys):
    _first_listing(era, capsys)
    era.live_endpoints.clear()
    gone = _entry(sessionId=NEW_SID, name=TITLE, nameSource="auto")
    states = _alias_states(era.states([gone], capsys))
    assert "session" not in states and "ready" not in states
