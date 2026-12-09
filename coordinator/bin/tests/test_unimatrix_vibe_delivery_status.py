"""Behavior pins for per-message Vibe delivery status: spool id, journal carry-over, --status verb."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import observed_state  # noqa: E402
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


def test_message_status_moves_queued_to_seen_and_unknown_is_not_found(_home):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert message_status(mid, _home) == {"state": "queued", "session": SID}
    drain(SID, _home)
    st = message_status(mid, _home)
    assert st["state"] == "drained" and st["session"] == SID and st["drained_at"].endswith("Z")
    assert message_status("no-such-id", _home) == {"state": "not found"}
    assert message_status("", _home) == {"state": "not found"}


def test_status_verb_prints_queued_then_seen_then_unknown(_home, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("queued, not seen [vibe; evidence ")
    drain(SID, _home)
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("queued, not seen [vibe; evidence ")
    observed_state.write_seen(mid, "vibe", SID, _home)
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("seen at hook [vibe; evidence ")
    assert send.main(["--status", "unknown-id"]) == 0
    assert capsys.readouterr().out.strip() == "unknown"


hook_spec = importlib.util.spec_from_file_location("vibe_drain_seen", BIN / "unimatrix-vibe-hook-preagent-drain.py")
hook = importlib.util.module_from_spec(hook_spec)
hook_spec.loader.exec_module(hook)


def _payload():
    return json.dumps({"hook_event_name": "pre_agent", "session_id": SID}).encode()


def test_the_drain_hook_writes_one_vibe_seen_receipt_per_drained_id(_home):
    ids = [spool_append(SID, text, from_="p", settings_home=_home)["msg_id"] for text in ("one", "two")]
    assert all(not observed_state.seen_rows(mid, _home) for mid in ids)
    out = json.loads(hook.drain_for_payload(_payload()))
    assert "one" in out["hook_specific_output"]["additional_context"]
    for mid in ids:
        rows = observed_state.seen_rows(mid, _home)
        assert len(rows) == 1 and rows[0]["family"] == "vibe" and rows[0]["session"] == SID


def test_a_spooled_undrained_message_has_no_seen_receipt(_home):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert observed_state.seen_rows(mid, _home) == []
    assert hook.drain_for_payload(json.dumps({"session_id": "no-such-session-xyz"}).encode()) is None
    assert observed_state.seen_rows(mid, _home) == [] and message_status(mid, _home)["state"] == "queued"


def test_the_seen_receipt_follows_the_journal_row_and_the_built_payload(_home, monkeypatch):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    trail = []
    real_render = hook.render
    monkeypatch.setattr(hook, "render", lambda messages: trail.append("render") or real_render(messages))
    monkeypatch.setattr(observed_state, "write_seen", lambda msg_id, family, session, settings_home=None: trail.append(
        ("seen", msg_id, bool(journal_rows(SID, _home)))))
    assert hook.drain_for_payload(_payload())
    assert trail == ["render", ("seen", mid, True)]


def test_a_render_failure_leaves_the_journal_row_but_no_seen_receipt(_home, monkeypatch):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(hook, "render", lambda messages: (_ for _ in ()).throw(ValueError("boom")))
    monkeypatch.setattr(hook, "_log_error", lambda exc: None)
    assert hook.drain_for_payload(_payload()) is None
    assert [r["id"] for r in journal_rows(SID, _home)] == [mid] and observed_state.seen_rows(mid, _home) == []


class _Router:
    ROUTER_ENDPOINT_SEED = "seed"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, endpoint_dir):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


def test_status_verb_says_queued_not_seen_never_delivered_while_spooled(_home, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert send.main(["--status", mid]) == 0
    out = capsys.readouterr().out
    assert out.startswith("queued, not seen") and "delivered" not in out and "consumed" not in out


def test_vibe_send_prints_queued_not_seen_while_spooled(_home, monkeypatch, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, not seen for vibe-x: {mid}") and "delivered" not in out


def test_vibe_send_with_no_spool_or_journal_row_still_says_queued_not_seen(_home, monkeypatch, capsys):
    mid = "0b6f2c1e-3a4d-4e5f-8a9b-1c2d3e4f5a6b"
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, not seen for vibe-x: {mid}") and "delivered" not in out


def test_vibe_send_says_seen_only_after_the_drain_hook_wrote_its_receipt(_home, monkeypatch, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    drain(SID, _home)
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, not seen for vibe-x: {mid}") and "no seen receipt yet" in out
    observed_state.write_seen(mid, "vibe", SID, _home)
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    assert capsys.readouterr().out.startswith(f"seen at hook for vibe-x: {mid} at ")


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
