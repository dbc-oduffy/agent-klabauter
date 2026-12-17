"""An id with INJECTED, HANDED-ON-SEND or HARVESTED evidence reads delivered in --status, the send tail and --list; the tail names only the caller's ids."""
import importlib.util
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status  # noqa: E402

spec = importlib.util.spec_from_file_location("unimatrix_send_delivered_evidence", BIN / "unimatrix-send.py")
send = importlib.util.module_from_spec(spec)
spec.loader.exec_module(send)

LATE = "queued-late-after-timeout"
PEER = "claude-unreal-holode-codex-machine-a-194"
MSG = "0945062de816"


def _log(home, lines):
    path = message_status.router_log_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


@pytest.mark.parametrize("event", ["INJECTED", "HARVESTED"])
def test_status_of_an_evidenced_id_reads_delivered_never_not_seen(tmp_path, event):
    _log(tmp_path, [f"20:51:00 {event} {PEER} {MSG},other"])
    words = message_status.describe(message_status.lookup(MSG, tmp_path))
    assert words.startswith(f"delivered to {PEER} by the router ({event})")
    assert "not seen" not in words


def test_an_inflight_aged_only_log_reads_unknown(tmp_path):
    _log(tmp_path, [f"20:41:20 INFLIGHT-AGED {PEER} {MSG}"])
    assert message_status.describe(message_status.lookup(MSG, tmp_path)) == "unknown"


def test_status_without_delivery_evidence_still_reads_queued_not_seen(tmp_path):
    _log(tmp_path, [f"20:41:20 INFLIGHT-AGED {PEER} {MSG}"])
    rows = tmp_path / "unimatrix"
    rows.mkdir(parents=True, exist_ok=True)
    (rows / "codex-outcomes.jsonl").write_text(
        f'{{"event": "held", "msg_id": "{MSG}", "peer": "{PEER}", "outcome": "held"}}\n', encoding="utf-8")
    assert "queued, not seen" in message_status.describe(message_status.lookup(MSG, tmp_path))


def test_held_line_omits_an_evidenced_id_and_an_id_another_sender_sent():
    resp = {"pending": 0, "oldest_age_s": 0,
            "outcomes": {"mine": LATE, "evid": LATE, "theirs": LATE},
            "evidence": {"evid": "HARVESTED"},
            "senders": {"mine": "caller-a", "evid": "caller-a", "theirs": "gipsy-26"}}
    line = send.held_line(PEER, resp, {"caller-a"})
    assert "mine queued late, not seen" in line
    assert "evid" not in line and "theirs" not in line
    assert "theirs queued late" in send.held_line(PEER, resp)


def test_held_line_never_names_an_evidenced_late_id_even_from_an_old_router():
    resp = {"pending": 0, "oldest_age_s": 0, "outcomes": {"a": LATE}, "evidence": {"a": "INJECTED"}}
    assert send.held_line(PEER, resp) == f"held for {PEER}: 0 pending, oldest 0s"


def test_undelivered_counts_a_truly_undelivered_late_id_and_skips_evidenced_ones():
    entry = {"pending": 0, "oldest_age_s": 0.0,
             "outcomes": {"gone": LATE, "ok1": LATE, "ok2": send._DELIVERED_AFTER_TIMEOUT, "ok3": "inflight-aged-undelivered"},
             "evidence": {"ok1": "HANDED-ON-SEND", "ok3": "HARVESTED"},
             "late_age_s": {"gone": 50.0, "ok1": 5000.0}}
    assert send._undelivered(entry) == (1, 50.0, 1)
    assert send._pending_cell(entry) == f"1, oldest {send._age(50.0)}"
    assert send._held_overdue_cell(entry).startswith("mid-turn/held")


def test_a_peer_whose_late_ids_are_all_evidenced_is_ready_and_pending_zero():
    entry = {"pending": 0, "oldest_age_s": 0.0, "outcomes": {"a": LATE, "b": LATE},
             "evidence": {"a": "INJECTED", "b": "HARVESTED"}, "late_age_s": {"a": 2000.0, "b": 1187.0}}
    assert send._pending_cell(entry) == "0"
    assert send._held_overdue_cell(entry) == ""


def test_caller_names_prefers_the_session_name_over_the_generic_cli():
    assert send._caller_names({"as": "cli", "as_session": "caller-a"}) == {"caller-a"}
    assert send._caller_names({"as": "cli"}) == set()
