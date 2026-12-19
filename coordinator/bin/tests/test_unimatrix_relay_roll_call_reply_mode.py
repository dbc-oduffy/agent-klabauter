"""Behavior pins for the unimatrix relay `roll-call-reply` mode."""
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

RELAY = Path(__file__).resolve().parents[1] / "unimatrix-relay.py"
REPLY = {"roll_call_id": "rc-x", "session_key": "far-sess", "eta": "2026-12-11"}


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_relay_roll_call_reply", RELAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_accepts_the_bare_verb_only():
    relay = load()
    assert relay.parse_mode("roll-call-reply") == ("roll-call-reply", None)
    assert "roll-call-reply" in relay.CAPABILITIES
    for bad in ("roll-call-reply x", "roll-call-reply rc-1", "roll-call-replyx"):
        assert relay.parse_mode(bad) is None


def test_forwarded_by_comes_from_the_peer_and_payload_routing_fields_are_dropped():
    seen = []
    payload = {**REPLY, "forwarded_by": "spoofed", "origin_box": "box-elsewhere"}
    out = load().roll_call_reply(json.dumps(payload), peer="mini", receive=lambda p: seen.append(p) or {"ok": True})
    assert out == {"ok": True}
    assert seen == [{**REPLY, "forwarded_by": "mini"}]


def test_no_peer_and_bad_payload_are_refused_before_the_receiver():
    relay = load()

    def receive(p):
        raise AssertionError("receiver reached")

    assert relay.roll_call_reply(json.dumps(REPLY), peer=None, receive=receive) == {"ok": False, "reason": "no_peer"}
    assert relay.roll_call_reply("not json", peer="mini", receive=receive) == {"ok": False, "reason": "bad_payload"}
    assert relay.roll_call_reply("[1]", peer="mini", receive=receive) == {"ok": False, "reason": "bad_payload"}


def test_a_receiver_exception_is_a_refusal_not_a_raise():
    def boom(p):
        raise ValueError("nope")

    out = load().roll_call_reply(json.dumps(REPLY), peer="mini", receive=boom)
    assert out == {"ok": False, "reason": "roll_call_reply_failed:ValueError"}


def test_a_refusal_with_its_rows_passes_through_whole():
    refusal = {"ok": False, "reason": "validation", "refusals": [{"goal_id": "g1", "why": "x"}]}
    assert load().roll_call_reply(json.dumps(REPLY), peer="mini", receive=lambda p: refusal) == refusal


def test_an_unimportable_engine_falls_back_to_the_door(monkeypatch):
    relay = load()
    monkeypatch.setitem(sys.modules, "coordinator_core.ops.group_em_roll_call", None)
    door = []
    monkeypatch.setattr(relay, "_receive_via_door", lambda env, op="x", wrap=True: door.append((env, op, wrap)) or {"ok": True})
    assert relay.roll_call_reply(json.dumps(REPLY), peer="mini") == {"ok": True}
    assert door == [({**REPLY, "forwarded_by": "mini"}, "groupem.roll_call_reply", False)]


@pytest.mark.parametrize("reply,code", [({"ok": True}, 0), ({"ok": False, "reason": "x"}, 1)])
def test_main_serves_the_mode_with_the_forced_peer_and_exits_on_ok(monkeypatch, capsys, reply, code):
    relay = load()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "roll-call-reply")
    monkeypatch.setattr("sys.argv", ["unimatrix-relay.py", "--peer", "mini"])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(REPLY) + "\n"))
    seen = []
    monkeypatch.setattr(relay, "roll_call_reply", lambda line, peer=None: seen.append((json.loads(line), peer)) or reply)
    with pytest.raises(SystemExit) as exc:
        relay.main()
    assert exc.value.code == code
    assert json.loads(capsys.readouterr().out) == reply
    assert seen == [(REPLY, "mini")]
