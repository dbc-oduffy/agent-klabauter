"""hooks.postusefailure_path_fault_advisory: non-path PATH advisory, WebSearch ledger leg, SendMessage delivery-reason leg."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.hooks import postusefailure_path_fault_advisory as mod
from coordinator_core.hooks.tests import _doe_script_parity as parity

OP = "hooks.postusefailure_path_fault_advisory"
BIN_DIR = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
BAD_EVENT = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "error": "bash: foo: command not found"}


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _set_path(monkeypatch, *elements: str) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(elements))


def test_bad_path_advisory_is_a_thin_pointer_naming_at_most_three_elements(monkeypatch):
    _set_path(monkeypatch, "<a>", "<b>", "$c", "<d>")
    out = parity.run_op(OP, BAD_EVENT)["hookSpecificOutput"]
    context = out["additionalContext"]
    assert out["hookEventName"] == "PostToolUseFailure"
    assert "permissionDecision" not in out
    assert "(<a>, <b>, $c)" in context and "<d>" not in context
    assert len(context.encode("utf-8")) <= 300


def test_clean_path_and_unrelated_error_stay_silent(monkeypatch):
    _set_path(monkeypatch, "bin-a", "bin-b")
    assert parity.run_op(OP, BAD_EVENT) == {}
    _set_path(monkeypatch, "<dir>")
    assert parity.run_op(OP, {**BAD_EVENT, "error": "other failure"}) == {}


def test_bad_path_elements_skips_empty_and_relative_entries():
    assert mod.bad_path_elements(os.pathsep.join(["", ".", "node_modules/.bin", "<x>"])) == ["<x>"]


def test_websearch_failure_appends_one_ledger_row(tmp_path, monkeypatch):
    _set_path(monkeypatch, "bin-a")
    event = {"hook_event_name": "PostToolUseFailure", "session_id": "s9", "cwd": "work", "tool_name": "WebSearch", "error": "boom"}
    assert parity.run_op(OP, event) == {}
    ledger = tmp_path / "settings-home" / "state" / "websearch-ledger.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert [(r["session_id"], r["outcome"], r["cwd"]) for r in rows] == [("s9", "failure", "work")]


def test_non_websearch_failure_writes_no_ledger(tmp_path, monkeypatch):
    _set_path(monkeypatch, "bin-a")
    parity.run_op(OP, {"hook_event_name": "PostToolUseFailure", "session_id": "s9", "tool_name": "Bash", "error": "x"})
    assert not (tmp_path / "settings-home" / "state" / "websearch-ledger.jsonl").exists()


def _agy_state(tmp_path: Path) -> Path:
    state = tmp_path / "unimatrix-state"
    (state / "agy-legs").mkdir(parents=True)
    (state / "peers.json").write_text(json.dumps({"peers": [{"name": "bob", "vendor": "agy", "target": "abcdef12"}]}), encoding="utf-8")
    (state / "agy-legs" / "abcdef12.json").write_text(json.dumps({"agy_pid": 4242, "pid": 4243, "mode": "live"}), encoding="utf-8")
    return state


def _send_failure(to: str = "bob") -> dict:
    return {
        "tool_name": "SendMessage",
        "tool_input": {"to": to, "message": "hi"},
        "error": "Failed to send: No agent named bob is reachable",
    }


def test_sendmessage_receipt_for_dead_agy_peer_names_session_gone(tmp_path):
    result = mod.diagnose_delivery(
        _send_failure(), bin_dir=BIN_DIR, sessions_dir=_agy_state(tmp_path),
        pid_alive_fn=lambda pid: False, proc_start_fn=lambda pid: None, grok_home_dir=tmp_path / "grok",
    )
    assert result == {"reason": "session_gone", "evidence": "agy conversation abcdef12 leg and session are gone or replaced"}


def test_sendmessage_unknown_peer_and_non_sendmessage_return_none(tmp_path):
    state = _agy_state(tmp_path)
    kwargs = dict(bin_dir=BIN_DIR, sessions_dir=state, pid_alive_fn=lambda pid: False,
                  proc_start_fn=lambda pid: None, grok_home_dir=tmp_path / "grok")
    assert mod.diagnose_delivery(_send_failure("nobody"), **kwargs) is None
    assert mod.diagnose_delivery({**_send_failure(), "tool_name": "Bash"}, **kwargs) is None
    assert mod.diagnose_delivery(_send_failure(), bin_dir=None) is None


def test_receipt_already_carrying_a_delivery_reason_is_not_rediagnosed(tmp_path):
    payload = {**_send_failure(), "error": "Failed to send: delivery_reason session_gone"}
    assert mod.diagnose_delivery(payload, bin_dir=BIN_DIR, sessions_dir=_agy_state(tmp_path)) is None


def test_handler_fails_open_on_a_malformed_event():
    assert parity.run_op(OP, {"tool_name": "SendMessage", "tool_input": "not-a-dict", "error": 7}) == {}
