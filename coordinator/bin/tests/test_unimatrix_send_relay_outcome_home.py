"""relay_outcome reads the bridge's deliveries row under the default settings home when the env carries none (ssh)."""
import importlib.util
import json
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def test_unset_settings_home_falls_back_to_the_default_home(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_send_home", BIN / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    rows = tmp_path / ".agent-coordinator-settings" / "unimatrix"
    rows.mkdir(parents=True)
    (rows / "deliveries.jsonl").write_text(
        json.dumps({"msg_id": "m", "target": "mac-peer (pid 5)", "ok": True, "at": 100}) + "\n", encoding="utf-8")
    outcome = send.relay_outcome("mac-peer", 50, {"msg_id": "m"}, wait=0)
    assert outcome and outcome["ok"] is True


def _send_with_rows(tmp_path, monkeypatch, rows):
    spec = importlib.util.spec_from_file_location("unimatrix_send_pushed", BIN / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    (tmp_path / "unimatrix").mkdir(parents=True)
    (tmp_path / "unimatrix" / "deliveries.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return send


def test_a_pushed_mirror_forward_counts_as_the_outcome(tmp_path, monkeypatch):
    # Mac-mini 2026-11-23: a send to agent-klabauter-0e.machine-a landed but printed "no far ingest ack":
    # a relay-pushed mirror records `mirror-out` under its bare name, never a bridge `target` row.
    send = _send_with_rows(tmp_path, monkeypatch, [
        {"msg_id": "m", "side": "mirror-out", "ok": True, "written": True, "reached": "agent-klabauter-0e", "at": 100}])
    outcome = send.relay_outcome("agent-klabauter-0e.machine-a", 50, {"msg_id": "m"}, wait=0)
    assert outcome and outcome["ok"] is True and outcome["transport"] == "push"
    assert outcome["side"] == "mirror-out"  # the marker main() reads to say "mirrored, not delivered"


def test_a_stale_or_foreign_pushed_forward_is_not_the_outcome(tmp_path, monkeypatch):
    send = _send_with_rows(tmp_path, monkeypatch, [
        {"msg_id": "m", "side": "mirror-out", "ok": True, "reached": "agent-klabauter-0e", "at": 10},
        {"msg_id": "m", "side": "mirror-out", "ok": True, "reached": "other-session", "at": 100}])
    assert send.relay_outcome("agent-klabauter-0e.machine-a", 50, {"msg_id": "m"}, wait=0) is None


def test_the_relay_marks_injection_only_for_the_live_roster_path(monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_relay_live", BIN / "unimatrix-relay.py")
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    row = {"sessionId": "S", "messagingSocketPath": "/live.sock"}
    monkeypatch.setattr(relay, "entries", lambda: [(1, row, "k")])
    assert relay._live_inbox_took("/live.sock", "S", "S") is True
    assert relay._live_inbox_took("/stale.sock", "S", "S") is False
    assert relay._live_inbox_took("/live.sock", "S", "other") is False
    assert relay._live_inbox_took("/live.sock", None, None) is False


def test_the_bridge_row_carries_injection_evidence_only_for_an_ok_injected_reply(monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_bridge_evidence", BIN / "unimatrix-bridge.py")
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    rows = []
    monkeypatch.setattr(bridge, "record_delivery", rows.append)
    monkeypatch.setattr(bridge, "notify_sender", lambda *a: None)
    monkeypatch.setattr(bridge, "ack_sender", lambda *a: None)
    line = b'{"message":{"content":"x"}}\n'
    bridge._record_outcome(line, "t", "ts", 1, None, reached="n", acked=True, injected=True, reached_session="S")
    bridge._record_outcome(line, "t", "ts", 1, None, reached="n", acked=True)
    bridge._record_outcome(line, "t", "ts", 1, "boom", reached="n", injected=True, reached_session="S")
    assert rows[0]["injected"] is True and rows[0]["reached_session"] == "S"
    assert "injected" not in rows[1] and "reached_session" not in rows[1]
    assert "injected" not in rows[2]


def test_a_failed_pushed_forward_wins(tmp_path, monkeypatch):
    send = _send_with_rows(tmp_path, monkeypatch, [
        {"msg_id": "m", "side": "mirror-out", "ok": True, "reached": "x", "at": 100},
        {"msg_id": "m", "side": "mirror-out", "ok": False, "reached": "x", "error": "broken pipe", "at": 101}])
    assert send.relay_outcome("x.machine-a", 50, {"msg_id": "m"}, wait=0)["ok"] is False
