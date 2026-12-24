"""An offer handed to a far box, over ssh or a mirror socket, never reads as delivered or seen without a receipt from the receiving app."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status as ms  # noqa: E402
from _unimatrix import observed_state  # noqa: E402

_spec = importlib.util.spec_from_file_location("unimatrix_send_offer_receipt", BIN / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

MID = "m-offer"
DIGEST = "d" * 64
BOX = "machine-a"
SEEN_WORDS = "seen at hook"
OVERCLAIMS = re.compile(r"\b(delivered|confirmed:|undelivered)")


def _bridge_module():
    spec = importlib.util.spec_from_file_location("unimatrix_bridge_offer_receipt", BIN / "unimatrix-bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Conn:
    def __init__(self, chunks) -> None:
        self.chunks = list(chunks) + [b""]

    def read(self):
        return self.chunks.pop(0)

    def write(self, data) -> None:
        pass

    def close(self) -> None:
        pass


class _Sock:
    def __init__(self) -> None:
        self.sent = []

    def sendall(self, data) -> None:
        self.sent.append(data)

    def shutdown(self, how) -> None:
        pass


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = _bridge_module()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / f"{os.getpid()}.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": "far", "messagingSocketPath": "/m.sock", "macSocketPath": "/far/9.sock",
         "unimatrixRemote": "lan", "unimatrixFarName": "far", "sessionId": "sid-far", "unimatrixBox": BOX}))
    monkeypatch.setattr(mod, "SESSIONS", str(sessions))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    mod.cfg = types.SimpleNamespace(endpoint="/m.sock", key="k", remote="lan", tunnel_remote=None, port=None)
    mod.log = open(tmp_path / "b.log", "a", encoding="utf-8")
    monkeypatch.setattr(mod, "pick_remote", lambda lan, tun, key=None: lan)
    mux = mod._box_mux()
    mux._FAR_PLATFORM.clear()
    far = tmp_path / "settings" / "unimatrix" / "control-far"
    far.mkdir(parents=True)
    (far / "lan.json").write_text(json.dumps({"platform": "linux"}))
    monkeypatch.setattr(mux, "IS_WIN", False)
    monkeypatch.setattr(mod, "notify_sender", lambda line, target, error: None)
    monkeypatch.setattr(mod, "ack_sender", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_tell_sender", lambda line, text: None)
    yield mod
    mod.log.close()
    mux._FAR_PLATFORM.clear()


def _rows(bridge) -> list:
    return [json.loads(line) for line in bridge.deliveries_path().read_text().splitlines()]


def _frame() -> bytes:
    return json.dumps({"from": "uds:/s.sock", "message": "hi", "msg_id": MID}).encode()


def test_an_ssh_leg_that_exits_zero_with_no_digest_ack_is_recorded_unconfirmed_and_not_ok(bridge, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, b"", b""))
    bridge.serve_one(_Conn([_frame() + b"\n"]))
    row = _rows(bridge)[-1]
    assert row["ok"] is False and row["unconfirmed"] is True and row["observed"] == "unknown"
    assert ms.describe(ms.lookup(MID)) == "delivery unconfirmed"
    assert bridge.delivery_status()[-1].startswith("FAILED")


def test_a_mirror_socket_write_is_recorded_ok_but_unconfirmed_and_never_handed(bridge):
    sock = _Sock()
    bridge.pump_local_to_sock(_Conn([_frame() + b"\n"]), sock)
    assert sock.sent
    row = _rows(bridge)[-1]
    assert row["ok"] is True and row["unconfirmed"] is True and row["observed"] == "unknown"
    assert row["transport"] == "socket"
    status = bridge.delivery_status()[-1]
    assert not status.startswith("handed") and "unconfirmed" in status
    got = ms.lookup(MID)
    assert got["state"] == "unknown" and got["far_box"] is None
    assert ms.describe(got) == "delivery unconfirmed"


def test_a_failed_mirror_socket_write_still_records_not_ok(bridge):
    class Broken(_Sock):
        def sendall(self, data) -> None:
            raise OSError("broken pipe")

    with pytest.raises(OSError):
        bridge.pump_local_to_sock(_Conn([_frame() + b"\n"]), Broken())
    row = _rows(bridge)[-1]
    assert row["ok"] is False and "socket write failed" in row["error"]


def test_enqueue_state_of_an_ok_unconfirmed_row_is_unknown_in_the_sender_and_the_status_module():
    row = {"ok": True, "unconfirmed": True}
    assert us.enqueue_state(row) == "unknown" and ms.enqueue_state(row) == "unknown"
    assert us.enqueue_state({"ok": True}) == "handed" and ms.enqueue_state({"ok": True}) == "handed"


def test_a_resolved_far_confirm_row_reads_as_a_hand_off_not_a_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    path = ms.deliveries_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"kind": ms.FAR_CONFIRM_PENDING, "msg_id": MID, "wire_digest": DIGEST, "box": BOX, "started": 1.0},
            {"kind": ms.FAR_CONFIRM_RESOLVED, "msg_id": MID, "wire_digest": DIGEST, "box": BOX, "outcome": "confirmed"}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    words = ms.describe(ms.lookup(MID, tmp_path))
    assert words.startswith(f"handed to {BOX}") and "no app receipt" in words
    assert "confirmed" not in words and SEEN_WORDS not in words


def _lookup_words(home, rows) -> str:
    path = ms.deliveries_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return ms.describe(ms.lookup(MID, home))


@pytest.mark.parametrize(("row", "expected"), [
    ({"ok": True, "box": BOX, "transport": "ssh", "observed": "handed", "reached": "fe"}, "no app receipt"),
    ({"ok": True, "box": BOX, "transport": "ssh", "observed": "queued", "queued": True}, "queued, not seen"),
    ({"ok": False, "box": BOX, "transport": "ssh", "unconfirmed": True, "observed": "unknown",
      "error": "far write unconfirmed; check the far inbox before resending"}, "delivery unconfirmed"),
    ({"ok": True, "box": BOX, "transport": "socket", "unconfirmed": True, "observed": "unknown"}, "delivery unconfirmed"),
])
def test_a_far_bridge_row_never_reads_as_delivered_or_seen(tmp_path, monkeypatch, row, expected):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    words = _lookup_words(tmp_path, [{"at": 1, "msg_id": MID, **row}])
    assert expected in words
    assert SEEN_WORDS not in words and not OVERCLAIMS.search(words)


def test_only_a_seen_row_reads_as_seen(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _lookup_words(tmp_path, [{"at": 1, "msg_id": MID, "ok": True, "box": BOX, "transport": "ssh", "observed": "handed"}])
    assert observed_state.write_seen(MID, "vibe", "sid", tmp_path)
    assert SEEN_WORDS in ms.describe(ms.lookup(MID, tmp_path))


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp) -> None:
        self.resp = resp

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req, *timeout):
        return self.resp


def _send(monkeypatch, capsys, resp, outcome, to="fe"):
    monkeypatch.setattr(us, "_router", lambda: _Router(resp))
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: outcome)
    rc = us.main(["--to", to, "hi"])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


SENT = {"ok": True, "msg_id": MID, "written": True}
FOLDED = {**SENT, "resolved_to": "fe"}


@pytest.mark.parametrize("resp", [SENT, FOLDED], ids=["direct", "folded"])
@pytest.mark.parametrize(("outcome", "word"), [
    (None, "unconfirmed: fe"),
    ({"ok": True, "unconfirmed": True, "transport": "socket", "box": BOX}, "unconfirmed: fe"),
    ({"ok": True, "queued": True, "box": BOX, "transport": "ssh"}, "queued, not seen"),
    ({"ok": True, "injected": True, "reached_session": "s1", "box": BOX, "transport": "ssh"}, "handed to fe"),
], ids=["lost-reply", "mirror-socket-write", "queued-reply", "reply-naming-the-session"])
def test_a_far_send_prints_only_what_its_evidence_proves(monkeypatch, capsys, resp, outcome, word):
    to = "Fe" if resp is FOLDED else "fe"
    rc, out, err = _send(monkeypatch, capsys, resp, outcome, to=to)
    printed = out + err
    assert word in printed
    assert SEEN_WORDS not in printed and not OVERCLAIMS.search(printed)
    if word.startswith("unconfirmed"):
        assert "handed to fe: " not in printed


def test_a_far_send_with_a_bare_ok_reply_and_no_msg_id_is_unconfirmed(monkeypatch, capsys):
    monkeypatch.setattr(us, "_router", lambda: _Router({"ok": True}))
    rc = us.main(["--to", "fe", "hi"])
    printed = capsys.readouterr()
    assert rc == 0 and printed.out == "" and "unconfirmed: router gave no delivery receipt for fe" in printed.err


def test_a_refused_far_send_keeps_its_wording_and_exit_code(monkeypatch, capsys):
    rc, out, err = _send(monkeypatch, capsys, SENT, {"ok": False, "error": "target mismatch: refused", "box": BOX, "transport": "ssh"})
    assert rc == 1 and err.startswith("undelivered: fe: target mismatch: refused")
