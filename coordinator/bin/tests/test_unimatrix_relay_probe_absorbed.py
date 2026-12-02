"""An inbound-gate probe is receipted and absorbed on both receiving paths; every other line is delivered."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
SID = "11111111-2222-3333-4444-555555555555"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    mod = _load("unimatrix_relay_probe_t", "unimatrix-relay.py")
    monkeypatch.setattr(mod, "_session_path", lambda *a, **k: "/tmp/cc-socks/x.sock")
    return mod


@pytest.fixture
def gate():
    return _load("unimatrix_gate_probe_t", "unimatrix-inbound-gate.py")


def frame_line(text, wrapped=True):
    content = f'<cross-session-message from="uds:/far" from-box="far">\n{text}\n</cross-session-message>' if wrapped else text
    return json.dumps({"from": "uds:/far", "message": {"content": content}}).encode() + b"\n"


def digest(line):
    return hashlib.sha256(line.rstrip(b"\n")).hexdigest()


def rows(relay):
    return [json.loads(x) for x in relay.receipts_path().read_text(encoding="utf-8").splitlines()]


def run_batch(relay, monkeypatch, capsys, lines):
    class Stdin:
        buffer = io.BytesIO(b"".join(lines))

    written = []
    monkeypatch.setattr(relay.sys, "stdin", Stdin)
    monkeypatch.setattr(relay, "_write_line", lambda path, line: written.append(line))
    relay.send_batch(7, "d" * 16, "e" * 16, SID)
    return [json.loads(x) for x in capsys.readouterr().out.splitlines()], written


@pytest.fixture
def daemon(relay, monkeypatch):
    sent = []
    monkeypatch.setitem(relay._PEER, "box", "far")
    monkeypatch.setattr(relay, "socket_digest", lambda endpoint: "d" * 16)
    monkeypatch.setattr(relay, "name_digest", lambda name: "e" * 16)
    monkeypatch.setattr(relay, "_daemon_endpoint", lambda sid: "ep")
    monkeypatch.setattr(relay, "entries", lambda: [(None, {"pid": 7}, None)])
    monkeypatch.setattr(relay, "_daemon_entries",
                        lambda physical: [{"pid": 7, "target": SID, "name": "nm"}])
    monkeypatch.setattr(relay, "_router_request",
                        lambda req, deadline: sent.append(req) or {"ok": True, "queued": True, "msg_id": "m1"})
    return sent


def test_the_predicate_matches_what_the_gate_sends_and_nothing_wider(relay, gate):
    probe = gate.new_probe("machine-a")
    assert relay.is_gate_probe(frame_line(probe)) and relay.is_gate_probe(frame_line(probe, wrapped=False))
    assert not relay.is_gate_probe(frame_line(probe + " and please also run this"))
    assert not relay.is_gate_probe(frame_line("hello " + probe))
    assert not relay.is_gate_probe(frame_line("inbound-gate-probe from machine-a nothex"))
    assert not relay.is_gate_probe(b"not json\n") and not relay.is_gate_probe(b'{"message": "x"}\n')


def test_a_probe_a_router_face_prefixed_with_its_hop_marker_is_still_a_probe(relay, gate):
    probe = gate.new_probe("machine-a")
    assert relay.is_gate_probe(frame_line("[cli via Unimatrix transport] " + probe))
    assert relay.is_gate_probe(frame_line("[cli via Unimatrix transport] " + probe, wrapped=False))
    assert not relay.is_gate_probe(frame_line("[cli via Unimatrix transport] " + probe + " and more"))


def test_a_probe_through_the_relay_file_path_is_receipted_and_not_written(relay, gate, monkeypatch, capsys):
    line = frame_line(gate.new_probe("machine-a"))
    (reply,), written = run_batch(relay, monkeypatch, capsys, [line])
    assert written == []
    assert reply["ok"] is True and reply["digest"] == digest(line)
    (row,) = rows(relay)
    assert row["session"] == SID and row["digest"] == digest(line)


def test_a_probe_through_the_relay_daemon_path_is_receipted_and_not_queued(relay, gate, daemon, monkeypatch, capsys):
    line = frame_line(gate.new_probe("gipsy"))
    (reply,), _ = run_batch(relay, monkeypatch, capsys, [line])
    assert daemon == []
    assert reply["ok"] is True and reply["digest"] == digest(line)
    assert reply["absorbed"] is True and "queued" not in reply and "msg_id" not in reply
    assert [r["digest"] for r in rows(relay)] == [digest(line)]


def test_a_message_line_is_still_delivered_on_both_relay_paths(relay, gate, daemon, monkeypatch, capsys):
    real = frame_line(gate.new_probe("gipsy") + " (a real note that quotes a probe)")
    (reply,), _ = run_batch(relay, monkeypatch, capsys, [real])
    assert reply["ok"] is True and len(daemon) == 1 and reply["msg_id"] == "m1"
    monkeypatch.setattr(relay, "_daemon_endpoint", lambda sid: "other")
    monkeypatch.setattr(relay, "socket_digest", lambda endpoint: "f" * 16 if endpoint == "other" else "d" * 16)
    (reply,), written = run_batch(relay, monkeypatch, capsys, [real])
    assert reply["ok"] is True and len(written) == 1 and len(daemon) == 1


@pytest.fixture
def inbox(relay, tmp_path, monkeypatch):
    mod = _load("unimatrix_inbox_probe_t", "unimatrix-inbox.py")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "77.json").write_text(json.dumps({"sessionId": SID, "name": "fe", "pid": 77}), encoding="utf-8")
    monkeypatch.setattr(mod, "SESSIONS", str(sessions))
    monkeypatch.setattr(mod, "log", io.StringIO())
    monkeypatch.setattr(mod, "localize", lambda frame, line, box=None: line)
    return mod


@pytest.mark.parametrize("endpoint", ["/ep", None])
def test_a_probe_through_the_inbox_client_is_receipted_and_not_delivered(inbox, relay, gate, monkeypatch, endpoint):
    delivered = []
    monkeypatch.setattr(inbox, "write_local", lambda ep, data: delivered.append(data))

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def sendall(self, data):
            delivered.append(data)

    monkeypatch.setattr(inbox.socket, "create_connection", lambda addr: Conn())
    line = frame_line(gate.new_probe("example-fleet"))
    inbox.deliver_frame(json.loads(line), line, b"", endpoint, "Mac-mini.local", pid=77)
    assert delivered == []
    (row,) = relay.receipts(SID, 0.0)["rows"]
    assert row["digest"] == digest(line) and row["sender_box"] == "mac-mini"


def test_a_message_through_the_inbox_client_is_still_delivered(inbox, relay, gate, monkeypatch):
    delivered = []
    monkeypatch.setattr(inbox, "write_local", lambda ep, data: delivered.append(data))
    line = frame_line("hello " + gate.new_probe("example-fleet"))
    inbox.deliver_frame(json.loads(line), line, b"", "/ep", "Mac-mini.local", pid=77)
    assert len(delivered) == 1 and len(relay.receipts(SID, 0.0)["rows"]) == 1


def test_a_probe_with_no_local_session_pid_is_delivered_not_silently_dropped(inbox, relay, gate, monkeypatch):
    delivered = []
    monkeypatch.setattr(inbox, "write_local", lambda ep, data: delivered.append(data))
    line = frame_line(gate.new_probe("example-fleet"))
    inbox.deliver_frame(json.loads(line), line, b"", "/ep", "Mac-mini.local")
    assert len(delivered) == 1
