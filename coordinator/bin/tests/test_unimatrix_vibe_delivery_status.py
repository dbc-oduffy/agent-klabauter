"""Behavior pins for per-message Vibe delivery status: spool id, journal carry-over, --status verb."""
import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix.adapters.vibe import drain, journal_rows, message_status, spool_append, spool_path  # noqa: E402

spec = importlib.util.spec_from_file_location("unimatrix_send_status", BIN / "unimatrix-send.py")
send = importlib.util.module_from_spec(spec)
spec.loader.exec_module(send)

SID = "1f0e6d2e-8a41-4c66-9b2e-000000000003"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return tmp_path / "settings"


def test_returned_msg_id_is_written_into_the_spool_line_and_the_journal_row(_home):
    receipt = spool_append(SID, "hello", from_="p", settings_home=_home)
    assert f'"id": "{receipt["msg_id"]}"' in spool_path(SID, _home).read_text()
    drain(SID, _home)
    assert [r["id"] for r in journal_rows(SID, _home)] == [receipt["msg_id"]]


def test_message_status_moves_queued_to_drained_and_unknown_is_not_found(_home):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert message_status(mid, _home) == {"state": "queued", "session": SID}
    drain(SID, _home)
    st = message_status(mid, _home)
    assert st["state"] == "drained" and st["session"] == SID and st["drained_at"].endswith("Z")
    assert message_status("no-such-id", _home) == {"state": "not found"}
    assert message_status("", _home) == {"state": "not found"}


def test_status_verb_prints_queued_then_drained_then_not_found(_home, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("enqueued (vibe; evidence ")
    drain(SID, _home)
    assert send.main(["--status", mid]) == 0
    out = capsys.readouterr().out
    assert out.startswith("consumed (vibe; evidence ") and out.strip().endswith("(drained))")
    assert send.main(["--status", "unknown-id"]) == 1
    assert capsys.readouterr().out.strip() == "unknown"


class _Router:
    ROUTER_ENDPOINT_SEED = "seed"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, endpoint_dir):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


def test_status_verb_says_queued_unread_never_delivered_while_spooled(_home, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert send.main(["--status", mid]) == 0
    out = capsys.readouterr().out
    assert out.startswith("enqueued (vibe") and "delivered" not in out and "consumed" not in out


def test_vibe_send_prints_queued_unread_while_spooled_and_drained_after(_home, monkeypatch, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, unread for vibe-x: {mid}") and "delivered" not in out
    drain(SID, _home)
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"drained for vibe-x: {mid} at 20") and "queued" not in out


def test_vibe_send_with_no_spool_or_journal_row_still_says_queued_unread(_home, monkeypatch, capsys):
    mid = "0b6f2c1e-3a4d-4e5f-8a9b-1c2d3e4f5a6b"
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, unread for vibe-x: {mid}") and "delivered" not in out


def test_muse_and_agy_shaped_queued_replies_keep_bare_queued_wording(_home, monkeypatch, capsys):
    mid = "0b6f2c1e-3a4d-4e5f-8a9b-1c2d3e4f5a6b"
    for extra in ({"delivers_on": "next-prompt"}, {"spooled": True}):
        monkeypatch.setattr(send, "_router", lambda extra=extra: _Router({"ok": True, "queued": True, "msg_id": mid, **extra}))
        assert send.main(["--to", "peer-x", "hi"]) == 0
        assert capsys.readouterr().out.startswith(f"queued for peer-x: {mid}")


def test_non_vibe_queued_reply_keeps_its_wording(_home, monkeypatch, capsys):
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": "agy-m1"}))
    assert send.main(["--to", "agy-local", "ping"]) == 0
    assert capsys.readouterr().out.strip() == "queued for agy-local: agy-m1"


def test_status_verb_refuses_to_combine_with_send_arguments(_home):
    with pytest.raises(SystemExit):
        send.main(["--status", "x", "--list"])
    with pytest.raises(SystemExit):
        send.main(["--status", "x", "--to", "peer", "hi"])
