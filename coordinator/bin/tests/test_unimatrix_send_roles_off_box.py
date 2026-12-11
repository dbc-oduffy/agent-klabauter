"""`unimatrix-send.py --list --roles` shows `em` for a registered off-box Claude row and labels a router name with no row behind it."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_roles_off_box", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp) -> None:
        self.resp = resp

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


def _far_entry(name, far_name, sid, **extra) -> dict:
    return {"name": name, "sessionId": sid, "vendor": "claude", "box": "mac-mini", "nameSource": "derived",
            "unimatrixFarName": far_name, "unimatrixRemote": "u@Mac-mini.local", **extra}


@pytest.fixture
def sessions(tmp_path, monkeypatch) -> Path:
    sess = tmp_path / "claude" / "sessions"
    sess.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "ambient-parent")
    return sess


def _write(sess: Path, fname: str, entry: dict) -> None:
    (sess / fname).write_text(json.dumps(entry))


def test_far_claude_row_lists_em_from_its_mirror_entry_not_ambient_env(sessions, monkeypatch, capsys) -> None:
    _write(sessions, "a.json", _far_entry("agent-klabauter-2cb8.Mac-mini", "agent-klabauter-2cb8", "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"))
    resp = {"ok": True, "peers": [], "reachable": ["agent-klabauter-2cb8.Mac-mini"],
            "agents": [{"name": "agent-klabauter-2cb8.Mac-mini", "box": "mac-mini", "vendor": "claude", "this_box": False}]}
    monkeypatch.setattr(us, "_router", lambda: _Router(resp))
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: "machine-b")
    assert us.main(["--list", "--roles"]) == 0
    rows = [ln.split("\t") for ln in capsys.readouterr().out.split("\n") if ln.startswith("agent-klabauter-2cb8")]
    assert rows and rows[0][0] == "agent-klabauter-2cb8-mac-mini" and rows[0][-1] == "em"


def test_far_claude_row_with_a_worker_mark_is_an_agent_and_one_without_an_entry_is_dash(sessions) -> None:
    _write(sessions, "w.json", _far_entry("wrk.Mac-mini", "wrk", "w1", parent_session_id="p1"))
    assert us._role_cell("wrk.Mac-mini", "claude", "mac-mini") == "agent"
    assert us._role_cell("nobody-mac-mini", "claude", "mac-mini") == "-"
    _write(sessions, "n.json", _far_entry("nosid.Mac-mini", "nosid", ""))
    assert us._role_cell("nosid.Mac-mini", "claude", "mac-mini") == "-"


def test_non_claude_off_box_vendor_stays_dash(sessions) -> None:
    _write(sessions, "m.json", {**_far_entry("m-mac-mini", "m", "peer-m"), "vendor": "mistral"})
    assert us._role_cell("m-mac-mini", "mistral", "mac-mini") == "-"


def test_router_name_with_no_row_is_labelled_unregistered_only_when_the_router_lists_agents(sessions, monkeypatch, capsys) -> None:
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: "machine-b")
    listed = {"ok": True, "peers": [], "reachable": ["agent-klabauter-ca"], "agents": []}
    monkeypatch.setattr(us, "_router", lambda: _Router(listed))
    assert us.main(["--list", "--roles"]) == 0
    row = next(ln for ln in capsys.readouterr().out.split("\n") if ln.startswith("agent-klabauter-ca"))
    assert row.split("\t")[4] == "unregistered" and row.split("\t")[-1] == "-"
    older = {"ok": True, "peers": [], "reachable": ["agent-klabauter-ca"]}
    monkeypatch.setattr(us, "_router", lambda: _Router(older))
    assert us.main(["--list"]) == 0
    row = next(ln for ln in capsys.readouterr().out.split("\n") if ln.startswith("agent-klabauter-ca"))
    assert row.split("\t")[4] == "session"
