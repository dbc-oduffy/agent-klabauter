"""Behavior pins for message_status.lookup: one test per route and per DoE acceptance rule."""
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status as ms  # noqa: E402
from _unimatrix import observed_state  # noqa: E402
from _unimatrix.adapters import vibe  # noqa: E402
from _unimatrix.adapters.vibe import drain, spool_append  # noqa: E402

SID = "1f0e6d2e-8a41-4c66-9b2e-000000000004"
DIGEST = "d" * 64


@pytest.fixture
def home(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _deliveries(home, rows):
    _write(ms.deliveries_path(home), rows)


def _codex(home, rows):
    _write(ms.codex_outcomes_path(home), rows)


def test_codex_outcomes_path_is_under_the_settings_home(home):
    assert ms.codex_outcomes_path() == home / "unimatrix" / "codex-outcomes.jsonl"
    assert ms.codex_outcomes_path(home / "x") == home / "x" / "unimatrix" / "codex-outcomes.jsonl"


def test_vibe_queued_and_drained_are_both_queued_until_a_seen_receipt_exists(home):
    mid = spool_append(SID, "hello", settings_home=home)["msg_id"]
    queued = ms.lookup(mid)
    assert (queued["state"], queued["route"]) == ("queued", "vibe")
    assert "queue.jsonl" in queued["evidence"]
    drain(SID, home)
    drained = ms.lookup(mid)
    assert (drained["state"], drained["route"]) == ("queued", "vibe")
    assert "drained.jsonl" in drained["evidence"]
    assert observed_state.write_seen(mid, "vibe", SID, home)
    seen = ms.lookup(mid)
    assert (seen["state"], seen["route"]) == ("seen", "vibe")
    assert "seen.jsonl" in seen["evidence"]


def test_vibe_watermark_preserves_native_identity_and_resumes(home, monkeypatch):
    hi = 1 << 63
    journal = vibe.journal_path(SID, home)
    first = {"id": "first", "text": "synthetic", "drained_at": "first-stamp"}
    later = {"id": "later", "text": "synthetic", "drained_at": "later-stamp"}
    _write(journal, [first])
    _write(vibe.spool_path(SID, home), [first, later])

    def poll(entry, dev, ino, generation, storage_types):
        stat = SimpleNamespace(st_dev=dev, st_ino=ino, st_size=journal.stat().st_size)
        with monkeypatch.context() as scoped:
            scoped.setattr(vibe.os, "fstat", lambda fd: stat)
            assert vibe.message_status(entry["id"], home) == {
                "state": "drained", "session": SID, "drained_at": entry["drained_at"],
            }
        with closing(sqlite3.connect(journal.parent / "drained-receipts.sqlite")) as conn:
            mark = vibe._read_marks(conn)[SID]
            assert (*mark[:3], mark[4]) == (dev, ino, stat.st_size, generation)
            assert conn.execute("SELECT typeof(dev), typeof(ino) FROM watermark").fetchone() == storage_types

    identities = [
        (7, 11, ("integer", "integer")),
        (hi + 7, 11, ("text", "integer")),  # Only the device changes, with matching low bits.
        (hi + 7, (1 << 127) + 11, ("text", "text")),  # Only the inode changes, with matching low bits.
        (hi - 1, -hi, ("integer", "integer")),
        (hi, hi, ("text", "text")),
        ((1 << 64) - 1, (1 << 128) - 1, ("text", "text")),
    ]
    for generation, (dev, ino, storage_types) in enumerate(identities, 1):
        poll(first, dev, ino, generation, storage_types)
        poll(first, dev, ino, generation, storage_types)

    with journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(later) + "\n")
    poll(later, dev, ino, generation, storage_types)
    poll(later, dev, ino, generation, storage_types)


def test_vibe_watermark_resumes_from_legacy_integer_row(home, monkeypatch):
    journal = vibe.journal_path(SID, home)
    _write(journal, [{"id": "first", "text": "already indexed"}])
    prefix = journal.read_bytes()
    with closing(vibe._receipt_conn(home)) as conn:
        conn.execute("INSERT INTO watermark VALUES (?, ?, ?, ?, ?, ?)",
                     (SID, 7, 11, len(prefix), prefix[-64:], 9))
        conn.execute("INSERT INTO receipts VALUES (?, ?, ?)", ("first", SID, None))
    with journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"id": "later", "text": "new receipt"}) + "\n")
    size = journal.stat().st_size
    monkeypatch.setattr(vibe.os, "fstat", lambda fd: SimpleNamespace(st_dev=7, st_ino=11, st_size=size))

    assert vibe.message_status("later", home)["state"] == "drained"
    assert vibe.message_status("first", home)["state"] == "drained"
    with closing(sqlite3.connect(journal.parent / "drained-receipts.sqlite")) as conn:
        assert conn.execute("SELECT dev, ino, off, gen FROM watermark").fetchone() == (7, 11, size, 9)


def test_seen_only_from_a_receiver_written_row_for_that_id(home):
    assert observed_state.write_seen("other", "vibe", SID, home)
    assert ms.lookup("m1", home)["state"] == "unknown"
    assert ms.lookup("other", home)["state"] == "seen"


def test_relay_row_by_msg_id_is_handed_never_seen(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "m1", "digest": DIGEST, "ok": True,
                        "injected": True, "reached_session": "s"}])
    got = ms.lookup("m1", home)
    assert (got["state"], got["route"]) == ("handed", "relay")
    assert "deliveries.jsonl" in got["evidence"]


def test_relay_row_by_wire_digest_is_handed(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "m1", "digest": DIGEST, "ok": True,
                        "injected": True, "reached_session": "s"}])
    assert ms.lookup(DIGEST, home)["state"] == "handed"


def test_relay_ok_without_injection_and_mirror_out_are_handed(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "a", "ok": True, "queued": True},
                       {"side": "mirror-out", "at": 2, "msg_id": "b", "reached": "peer"}])
    assert ms.lookup("a", home)["state"] == "handed"
    assert ms.lookup("b", home)["state"] == "handed"


def test_a_far_box_bridge_row_renders_handed_to_the_box_with_seen_not_observable(home):
    _deliveries(home, [{"at": 1, "msg_id": "f1", "ok": True, "box": "machine-a", "transport": "ssh",
                        "injected": True, "reached_session": "s"}])
    got = ms.lookup("f1", home)
    assert (got["state"], got["far_box"]) == ("handed", "machine-a")
    assert ms.describe(got) == "handed to machine-a, seen not observable from this box, no app receipt"
    assert "queued, not seen" not in ms.describe(got)
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "l1", "ok": True, "box": "mac-mini"}])
    local = ms.lookup("l1", home)
    assert local["far_box"] is None and ms.describe(local) == "handed to a session on this box, seen not observable"


def test_enqueue_state_returns_observed_names():
    assert ms.enqueue_state({"ok": True}) == "handed"
    assert ms.enqueue_state(None) == "unknown"
    assert ms.enqueue_state({"ok": False, "error": "far router refused"}) == "not_handed"
    assert ms.enqueue_state({"ok": False, "unconfirmed": True, "error": "ssh broke"}) == "unknown"


def test_relay_refusal_is_not_handed_but_unconfirmed_failure_is_unknown(home):
    _deliveries(home, [
        {"side": "relay-in", "at": 1, "msg_id": "refused", "ok": False, "error": "far router refused"},
        {"side": "relay-in", "at": 2, "msg_id": "maybe", "ok": False, "error": "ssh broke", "unconfirmed": True},
        {"side": "relay-in", "at": 3, "msg_id": "noreceipt", "ok": False,
         "error": "leg returned no native receipt"},
    ])
    assert ms.lookup("refused", home)["state"] == "not_handed"
    assert ms.lookup("maybe", home)["state"] == "unknown"
    assert ms.lookup("noreceipt", home)["state"] == "unknown"


@pytest.mark.parametrize("event,state", [("enqueued", "queued"), ("held", "queued"),
                                         ("injected", "queued"), ("harvested", "replied"),
                                         ("failed", "not_handed")])
def test_codex_event_maps_to_state(home, event, state):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": event}])
    got = ms.lookup("c1", home)
    assert (got["state"], got["route"]) == (state, "codex")
    assert f"codex-outcomes.jsonl ({event})" in got["evidence"]


def test_codex_harvest_beats_earlier_rows_and_a_failed_row_in_any_order(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "harvested"},
                  {"at": 2, "peer": "p", "msg_id": "c1", "event": "failed"},
                  {"at": 3, "peer": "p", "msg_id": "c1", "event": "enqueued"}])
    got = ms.lookup("c1", home)
    assert got["state"] == "replied"
    assert got["evidence"].endswith("(harvested)")


def test_latest_row_within_a_rank_is_cited(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "enqueued"},
                  {"at": 2, "peer": "p", "msg_id": "c1", "event": "held"}])
    assert ms.lookup("c1", home)["evidence"].endswith("(held)")


def test_a_codex_injected_event_alone_is_queued_and_seen_needs_a_receipt_row(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c9", "event": "injected"}])
    assert ms.lookup("c9", home)["state"] == "queued"
    observed_state.write_seen("c9", "codex", "sess", home)
    assert ms.lookup("c9", home)["state"] == "seen"


def test_unknown_id_and_insufficient_evidence_report_unknown_never_not_handed(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "other", "ok": False, "error": "refused"}])
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "other", "event": "failed"}])
    for key in ("000000000000", "", "   ", None, DIGEST):
        got = ms.lookup(key, home)
        assert got["state"] == "unknown", key
        assert got["route"] is None and got["evidence"] is None


def test_unknown_with_no_journals_at_all(home):
    assert ms.lookup("m1", home)["state"] == "unknown"


def test_torn_and_foreign_rows_are_skipped(home):
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True)
    path.write_text('{"msg_id": "c1", "event": \n[1]\n{"msg_id": "c1", "event": "bogus"}\n'
                    + json.dumps({"at": 1, "peer": "p", "msg_id": "c1", "event": "injected"}) + "\n")
    assert ms.lookup("c1", home)["state"] == "queued"


def test_lookup_resolves_the_home_from_the_environment(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "harvested"}])
    assert ms.lookup("c1")["state"] == "replied"


def test_lookup_spawns_nothing(home, monkeypatch):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "harvested"}])
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "m1", "ok": True, "injected": True,
                        "reached_session": "s"}])

    def boom(*args, **kwargs):
        raise AssertionError("spawn attempted")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(os, "system", boom)
    if hasattr(os, "posix_spawn"):
        monkeypatch.setattr(os, "posix_spawn", boom)
    assert ms.lookup("c1", home)["state"] == "replied"
    assert ms.lookup("m1", home)["state"] == "handed"
    assert ms.lookup("nope", home)["state"] == "unknown"


MUSE_MID = "b521c21f-0000-4000-8000-000000000001"


def _custody(home, name, mid=MUSE_MID):
    path = home / "unimatrix" / "muse-legs" / "custody" / f"{mid}.{name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    return path


@pytest.mark.parametrize("name,state", [("queued", "queued"), ("in-model", "in-model"),
                                        ("stranded", "stranded"), ("delivered", "in-model")])
def test_muse_custody_reads_the_state_and_a_legacy_delivered_file_as_in_model(home, name, state):
    path = _custody(home, name)
    assert ms.muse_custody(MUSE_MID, home) == {"state": state, "path": str(path)}


def test_muse_custody_ignores_retired_unknown_and_path_shaped_ids(home):
    _custody(home, "retired")
    assert ms.muse_custody(MUSE_MID, home) is None
    assert ms.muse_custody("nope", home) is None
    assert ms.muse_custody("../" + MUSE_MID, home) is None
    assert ms.muse_custody("", home) is None


def test_muse_custody_furthest_state_wins_and_lookup_ranks_it(home):
    _custody(home, "queued")
    assert ms.lookup(MUSE_MID, home)["state"] == "queued"
    _custody(home, "in-model")
    assert ms.muse_custody(MUSE_MID, home)["state"] == "in-model"
    got = ms.lookup(MUSE_MID, home)
    assert "muse" not in observed_state.NO_RECEIPT_FAMILIES
    assert (got["state"], got["route"]) == ("queued", "muse")
    assert "handed to Muse adapter" in ms.describe(got)


def test_muse_legacy_custody_is_only_handoff(home):
    _custody(home, "queued")
    assert ms.lookup(MUSE_MID, home)["state"] == "queued"
    _custody(home, "in-model")
    assert ms.lookup(MUSE_MID, home)["state"] == "queued"
    assert _verdict(home, MUSE_MID) == "pending"


@pytest.mark.parametrize("stage,words", [
    (observed_state.MUSE_SHOWN_TO_MODEL, "shown to model"),
    (observed_state.MUSE_INBOX_READ, "read from Muse inbox"),
])
def test_muse_receipts_require_exact_destination_and_outrank_later_handoff(home, stage, words):
    generation = "pid=123;start=456"
    custody = _custody(home, "queued")
    custody.write_text(json.dumps({"id": MUSE_MID, "session": SID, "generation": generation}))
    _deliveries(home, [{"msg_id": MUSE_MID, "ok": True, "observed": "queued"}])
    write = observed_state.write_muse_receipt
    assert write(MUSE_MID, SID, "wrong", stage, home)
    assert write(MUSE_MID, "wrong", generation, stage, home)
    assert write("other-id", SID, generation, stage, home)
    assert _verdict(home, MUSE_MID) == "pending"
    assert write(MUSE_MID, SID, generation, observed_state.MUSE_HANDED_TO_ADAPTER, home)
    got = ms.lookup(MUSE_MID, home)
    assert "handed to Muse adapter" in ms.describe(got)
    assert _verdict(home, MUSE_MID) == "pending"
    assert write(MUSE_MID, SID, generation, stage, home)
    assert write(MUSE_MID, SID, generation, observed_state.MUSE_HANDED_TO_ADAPTER, home)
    _custody(home, "delivered").write_text(custody.read_text())
    verdict, got = ms.delivery_verdict(MUSE_MID, home)
    assert verdict == "delivered" and got["detail"]["stage"] == stage
    assert words in ms.describe(got) and MUSE_MID in ms.describe(got)
    assert got["detail"]["generation"] == generation


def test_muse_expired_custody_requires_correlated_receipt_pair(home):
    generation = "pid=123;start=456"
    write = observed_state.write_muse_receipt
    assert write(MUSE_MID, SID, generation, observed_state.MUSE_SHOWN_TO_MODEL, home)
    assert _verdict(home, MUSE_MID) == "pending"
    assert write(MUSE_MID, SID, generation, observed_state.MUSE_HANDED_TO_ADAPTER, home)
    assert _verdict(home, MUSE_MID) == "delivered"


def test_muse_unreadable_custody_cannot_establish_destination(home):
    custody = _custody(home, "queued")
    custody.write_text("{", encoding="utf-8")
    write = observed_state.write_muse_receipt
    assert write(MUSE_MID, SID, "old", observed_state.MUSE_HANDED_TO_ADAPTER, home)
    assert write(MUSE_MID, SID, "old", observed_state.MUSE_SHOWN_TO_MODEL, home)
    assert _verdict(home, MUSE_MID) == "pending"


@pytest.mark.parametrize("legacy_custody", [True, False])
def test_muse_existing_custody_must_correlate_typed_receipts(home, legacy_custody):
    custody = _custody(home, "queued")
    if legacy_custody:
        custody.write_text(json.dumps({"id": MUSE_MID, "pid": 123, "proc_start": "456"}))
    write = observed_state.write_muse_receipt
    for stage in (observed_state.MUSE_HANDED_TO_ADAPTER, observed_state.MUSE_SHOWN_TO_MODEL):
        assert write(MUSE_MID, SID, "pid=123;start=OLD", stage, home)
    assert _verdict(home, MUSE_MID) == "pending"
    for stage in (observed_state.MUSE_HANDED_TO_ADAPTER, observed_state.MUSE_SHOWN_TO_MODEL):
        assert write(MUSE_MID, SID, "pid=123;start=456", stage, home)
    assert _verdict(home, MUSE_MID) == ("delivered" if legacy_custody else "pending")


def test_muse_legacy_seen_and_ambiguous_claim_do_not_prove_model_input(home):
    assert observed_state.write_seen(MUSE_MID, "muse", SID, home)
    _custody(home, "claimed")
    got = ms.lookup(MUSE_MID, home)
    assert "handed to Muse adapter" in ms.describe(got)
    assert _verdict(home, MUSE_MID) == "pending"


def test_far_muse_acceptance_without_receiver_receipt_remains_pending(home):
    _deliveries(home, [{"msg_id": MUSE_MID, "box": "far", "side": "mirror-out",
                        "vendor": "muse", "ok": True, "observed": "handed"}])
    verdict, got = ms.delivery_verdict(MUSE_MID, home)
    assert verdict == "pending"
    assert "seen not observable from this box" in ms.describe(got)


def test_message_status_no_longer_imports_delivery_words():
    assert "delivery_words" not in Path(ms.__file__).read_text(encoding="utf-8")


def test_relay_observed_key_wins_and_a_row_without_one_is_inferred(home):
    _deliveries(home, [
        {"at": 1, "msg_id": "o1", "ok": True, "observed": "queued", "injected": True, "reached_session": "s"},
        {"at": 1, "msg_id": "o2", "ok": False, "observed": "not_handed", "error": "refused"},
        {"at": 1, "msg_id": "o3", "ok": True, "observed": "seen"},
        {"at": 1, "msg_id": "o4", "ok": True, "injected": True, "reached_session": "s"},
    ])
    assert ms.lookup("o1", home)["state"] == "queued"
    assert ms.lookup("o2", home)["state"] == "not_handed"
    assert ms.lookup("o3", home)["state"] == "handed"
    assert ms.lookup("o4", home)["state"] == "handed"


def test_lookup_only_returns_states_of_the_observed_vocabulary(home):
    assert ms.RANK is observed_state.RANK
    assert set(ms.CODEX_EVENT_STATE.values()) <= set(observed_state.STATES)
    assert all("delivered" not in state for state in ms.RANK)


def test_lookup_reads_a_stranded_muse_custody_as_not_handed_not_unknown(home):
    _custody(home, "stranded")
    got = ms.lookup(MUSE_MID, home)
    assert (got["state"], got["route"]) == ("not_handed", "muse")


SENT_MID = "68a7c802-af9d-47b7-9543-c1a2f663dc5a"


def _router_log(home, lines):
    path = ms.router_log_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def test_a_message_with_a_router_sent_record_reports_sent_not_unknown(home):
    _router_log(home, [f"19:28:31 SENT local-peer -> 8c {SENT_MID}"])
    got = ms.lookup(SENT_MID, home)
    assert (got["state"], got["route"]) == ("handed", "router-log")
    assert "SENT" in got["evidence"]
    assert got["detail"]["to"] == "8c"
    words = ms.describe(got)
    assert "unknown" not in words and "8c" in words


def _verdict(home, key):
    return ms.delivery_verdict(key, home)[0]


def _after_ack(home, rows):
    _write(ms.after_ack_outcomes_path(home), rows)


@pytest.mark.parametrize("event", ["enqueued", "held", "woken"])
def test_verdict_codex_unproven_stages_are_pending(home, event):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": event}])
    assert _verdict(home, "c1") == "pending"


@pytest.mark.parametrize("row", [
    {"event": "held", "outcome": "inflight-aged-5s"},
    {"event": "held", "outcome": "holder-gone"},
])
def test_verdict_codex_aged_and_gone_are_pending(home, row):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", **row}])
    assert _verdict(home, "c1") == "pending"


@pytest.mark.parametrize("row", [
    {"event": "injected"},
    {"event": "injected", "outcome": "queued-late"},
    {"event": "delivered-hook"},
    {"event": "harvested", "forwarded": False},
    {"event": "harvested"},
])
def test_verdict_codex_echoed_late_drained_harvested_are_delivered(home, row):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", **row}])
    assert _verdict(home, "c1") == "delivered"


def test_verdict_seen_is_delivered(home):
    observed_state.write_seen("s1", "codex", "sess", home)
    assert _verdict(home, "s1") == "delivered"


def test_verdict_codex_failed_and_expired_are_lost(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "failed"}])
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "failed", "outcome": ms.HELD_EXPIRED_RESTART}])
    assert _verdict(home, "c1") == "lost"


def test_verdict_held_then_a_plain_failed_is_lost_though_lookup_says_held(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "held"},
                  {"at": 2, "peer": "p", "msg_id": "c1", "event": "failed"}])
    assert ms.lookup("c1", home)["state"] == "queued"
    verdict, result = ms.delivery_verdict("c1", home)
    assert verdict == "lost"
    assert result["evidence"].endswith("(failed)")


def test_verdict_held_failed_then_enqueued_is_pending(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "held"},
                  {"at": 2, "peer": "p", "msg_id": "c1", "event": "failed"},
                  {"at": 3, "peer": "p", "msg_id": "c1", "event": "enqueued"}])
    assert _verdict(home, "c1") == "pending"


def test_verdict_router_sent_is_pending_and_handed_on_send_and_injected_are_delivered(home):
    _router_log(home, [f"19:28:31 SENT local-peer -> 8c {SENT_MID}"])
    assert _verdict(home, SENT_MID) == "pending"
    _router_log(home, [f"19:28:31 HANDED-ON-SEND local-peer {SENT_MID}"])
    assert _verdict(home, SENT_MID) == "delivered"
    _router_log(home, [f"19:28:31 INJECTED local-peer {SENT_MID}"])
    assert _verdict(home, SENT_MID) == "delivered"


def test_verdict_after_ack_handed_is_delivered_and_failed_is_lost(home):
    _after_ack(home, [{"at": 1, "msg_id": "a1", "event": "turn-ok"}])
    assert _verdict(home, "a1") == "delivered"
    _after_ack(home, [{"at": 1, "msg_id": "a2", "event": "turn-failed", "error": "boom"}])
    assert _verdict(home, "a2") == "lost"


def test_verdict_muse_after_ack_admission_is_pending_and_refusal_is_lost(home):
    _after_ack(home, [{"at": 1, "msg_id": "a1", "event": "turn-ok", "vendor": "muse", "target": SID},
                      {"at": 1, "msg_id": "a2", "event": "turn-failed", "vendor": "muse", "error": "not enrolled"}])
    assert _verdict(home, "a1") == "pending"
    assert "receiver observation unknown" in ms.describe(ms.lookup("a1", home))
    assert _verdict(home, "a2") == "lost"


def test_verdict_vibe_queued_is_pending_and_drained_is_delivered(home):
    mid = spool_append(SID, "hello", settings_home=home)["msg_id"]
    assert _verdict(home, mid) == "pending"
    drain(SID, home)
    assert _verdict(home, mid) == "delivered"


def test_verdict_muse_stranded_is_lost(home):
    _custody(home, "stranded")
    assert _verdict(home, MUSE_MID) == "lost"


def test_verdict_unknown_and_blank_keys_are_pending(home):
    assert _verdict(home, "000000000000") == "pending"
    assert _verdict(home, "") == "pending"
    assert _verdict(home, None) == "pending"


def test_a_router_sent_record_for_another_id_or_a_malformed_line_stays_unknown(home):
    _router_log(home, [
        "19:28:31 SENT local-peer -> 8c 00000000-0000-0000-0000-000000000000",
        f"19:28:32 SENT local-peer {SENT_MID}",
        f"19:28:33 POST-FAILED local-peer -> 8c {SENT_MID}",
    ])
    assert ms.lookup(SENT_MID, home)["state"] == "unknown"


def test_a_seen_receipt_outranks_a_router_sent_record(home):
    _router_log(home, [f"19:28:31 SENT local-peer -> 8c {SENT_MID}"])
    observed_state.write_seen(SENT_MID, "claude", "s1", home)
    assert ms.lookup(SENT_MID, home)["state"] == "seen"


FIFA_239 = "cb3bc725-782e-46bf-aefe-14a2c5d9ddb6"


def _status_cli(key, cwd):
    result = subprocess.run(
        [sys.executable, "-B", str(BIN / "unimatrix-send.py"), "--status", key],
        cwd=cwd, capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("destination", ["Machine-b", None, "unknown"])
def test_status_cli_keeps_fifa_239_local_acceptance_and_far_attempt_outcomes(home, tmp_path, destination):
    local = {"at": 1, "msg_id": FIFA_239, "side": "router-sent", "target": "peer.Machine-b", "box": "Machine-b",
             "ok": True, "observed": "handed"}
    far = {"at": 2, "msg_id": FIFA_239, "digest": DIGEST,
           "transport": "ssh", "ok": False, "observed": "not_handed",
           "error": "ssh exit 255: Connection refused"}
    if destination is not None:
        far["box"] = destination
    later = {**far, "at": 3, "box": "Machine-b", "ok": True, "observed": "handed", "error": ""}
    _deliveries(home, [local, far])
    first = _status_cli(FIFA_239, tmp_path)
    assert "handed to Machine-b" not in first
    assert "Local router accepted" in first
    leg = "ssh to Machine-b" if destination == "Machine-b" else "ssh"
    failure = f"Far attempt 1 ({leg}) failed: ssh exit 255: Connection refused"
    assert failure in first

    _deliveries(home, [local, far, later])
    retried = _status_cli(FIFA_239, tmp_path)
    assert "Local router accepted" in retried
    assert failure in retried
    assert "Far attempt 2 (ssh to Machine-b) handed to Machine-b" in retried

    # Negotiation failed before the send. Only the successful plain SSH outcome is journaled.
    _router_log(home, [f"14:17:00 SENT local-peer -> peer.machine-a {FIFA_239}"])
    _deliveries(home, [{**local, "target": "peer.machine-a"}, {**later, "box": "machine-a"}])
    fallback = _status_cli(FIFA_239, tmp_path)
    assert "Far attempt 1 (ssh to machine-a) handed to machine-a" in fallback
    assert "failed" not in fallback


def test_status_cli_does_not_infer_attempts_from_legacy_or_unrelated_rows(home, tmp_path):
    _router_log(home, [f"14:16:59 SENT local-peer -> peer.Machine-b {FIFA_239}"])
    _deliveries(home, [
        {"msg_id": FIFA_239, "ok": False, "transport": "ssh", "box": "Machine-b", "error": "legacy"},
        {"msg_id": FIFA_239, "ok": False, "transport": "ssh", "error": "boxless legacy"},
        {"msg_id": FIFA_239, "ok": True, "transport": "ssh", "observed": "handed"},
        {"msg_id": "other", "ok": False, "transport": "ssh", "box": "Machine-b",
         "observed": "not_handed", "target": FIFA_239},
    ])
    status = _status_cli(FIFA_239, tmp_path)
    assert "by the router (SENT)" in status
    assert "Far attempt" not in status


def test_a_router_sent_journal_row_reports_handed_after_the_log_window_rolls_past_it(home):
    _router_log(home, ["19:40:00 SENT other -> someone-else 00000000-0000-0000-0000-000000000000"])
    _deliveries(home, [{"side": "router-sent", "at": 1.0, "ok": True, "observed": "handed",
                        "msg_id": SENT_MID, "from": "local-peer", "target": "8c"}])
    got = ms.lookup(SENT_MID, home)
    assert got["state"] == "handed" and got["route"] == "relay"
    assert "unknown" not in ms.describe(got)


def _far_rows(*extra):
    pending = {"kind": ms.FAR_CONFIRM_PENDING, "msg_id": "m-far", "wire_digest": DIGEST, "box": "machine-a", "started": 1.0}
    return [pending, *extra]


def test_a_pending_far_confirm_row_reads_delivery_unconfirmed_never_a_relay_failure(home):
    _deliveries(home, _far_rows())
    got = ms.lookup("m-far", home)
    assert got["route"] == "far-confirm" and got["state"] == "unknown" and "far_attempts" not in got
    assert ms.describe(got).startswith("delivery unconfirmed")


def test_a_resolved_far_confirm_row_outranks_its_pending_row_by_id_and_digest(home):
    _deliveries(home, _far_rows({"kind": ms.FAR_CONFIRM_RESOLVED, "msg_id": "m-far", "wire_digest": DIGEST,
                                 "box": "machine-a", "outcome": "confirmed"}))
    for key in ("m-far", DIGEST):
        words = ms.describe(ms.lookup(key, home))
        assert words.startswith("handed to machine-a") and "no app receipt" in words and "confirmed" not in words


def test_an_ok_unconfirmed_socket_row_reads_delivery_unconfirmed_never_handed_or_undelivered(home):
    _deliveries(home, [{"at": 1, "msg_id": "s1", "ok": True, "unconfirmed": True, "observed": "unknown",
                        "box": "machine-a", "transport": "socket", "target": "far-session (pid 9)"}])
    got = ms.lookup("s1", home)
    assert got["state"] == "unknown" and got["far_box"] is None
    assert ms.describe(got) == "delivery unconfirmed"
    assert [a["state"] for a in got["far_attempts"]] == ["unknown"]


def test_an_ok_unconfirmed_row_without_a_known_box_still_reads_delivery_unconfirmed(home):
    _deliveries(home, [{"at": 1, "msg_id": "s2", "ok": True, "unconfirmed": True, "box": "unknown", "transport": "socket"}])
    assert ms.describe(ms.lookup("s2", home)) == "delivery unconfirmed"


def test_enqueue_state_reads_an_ok_unconfirmed_row_as_unknown_and_a_plain_ok_row_as_handed():
    assert ms.enqueue_state({"ok": True, "unconfirmed": True}) == "unknown"
    assert ms.enqueue_state({"ok": True}) == "handed"
    assert ms.enqueue_state({"ok": False, "error": "refused"}) == "not_handed"


def test_a_failed_far_confirm_row_reads_failed(home):
    _deliveries(home, _far_rows({"kind": ms.FAR_CONFIRM_RESOLVED, "msg_id": "m-far", "wire_digest": DIGEST,
                                 "box": "machine-a", "outcome": "failed", "deadline": 300}))
    got = ms.lookup("m-far", home)
    assert got["state"] == "not_handed" and ms.describe(got).startswith("failed")


GROK_MID = "ab" * 16  # a 32-hex Grok pending-file id


def _grok_pending(tmp_path, monkeypatch, queued_at, msg_id=GROK_MID, session="sess-1"):
    grok_home = tmp_path / "grok"
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    pending = grok_home / "unimatrix-inbox" / session / "pending"
    pending.mkdir(parents=True)
    record = {"msg_id": msg_id, "role": "agent", "text": "hi", "sender": "peer"}
    if queued_at is not None:
        record["queued_at"] = queued_at
    (pending / f"{msg_id}.json").write_text(json.dumps(record))
    return grok_home


def test_grok_pending_within_bound_reads_queued_not_shown_yet(home, tmp_path, monkeypatch):
    import time
    _grok_pending(tmp_path, monkeypatch, time.time() - 5)
    got = ms.lookup(GROK_MID, home)
    assert (got["state"], got["route"]) == ("queued", "grok")
    assert ms.describe(got) == "waiting, not shown yet"


def test_grok_pending_past_bound_reads_not_shown_never_delivered(home, tmp_path, monkeypatch):
    import time
    from _unimatrix.adapters import grok
    _grok_pending(tmp_path, monkeypatch, time.time() - grok.SHOWN_BOUND_S - 120)
    got = ms.lookup(GROK_MID, home)
    text = ms.describe(got)
    assert text.startswith("waiting: no turn has carried it in 12m; ")
    assert text.endswith("still pending, tried again at the session's next turn")


def test_router_sent_row_cannot_hide_a_grok_pending_message(home, tmp_path, monkeypatch):
    import time
    _grok_pending(tmp_path, monkeypatch, time.time() - 5)
    log = ms.router_log_path(home)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"1 SENT me -> grok-x {GROK_MID}\n")
    got = ms.lookup(GROK_MID, home)
    assert (got["state"], got["route"]) == ("queued", "grok")


def test_seen_row_outranks_a_leftover_grok_pending_file(home, tmp_path, monkeypatch):
    import time
    _grok_pending(tmp_path, monkeypatch, time.time() - 5000)
    assert observed_state.write_seen(GROK_MID, "grok", "sess-1", home)
    got = ms.lookup(GROK_MID, home)
    assert (got["state"], got["route"]) == ("seen", "grok")
    assert ms.describe(got).startswith("shown")


def test_a_non_hex_or_short_id_never_reads_the_grok_inbox(home, tmp_path, monkeypatch):
    import time
    _grok_pending(tmp_path, monkeypatch, time.time(), msg_id="not-hex-" + "a" * 24)
    assert ms.lookup("not-hex-" + "a" * 24, home)["state"] == "unknown"
    assert ms.lookup("ab" * 8, home)["state"] == "unknown"
    assert ms.lookup("*", home)["state"] == "unknown"


def test_unimatrix_send_status_prints_not_shown_for_an_over_bound_grok_message(home, tmp_path, monkeypatch):
    import time
    from _unimatrix.adapters import grok
    _grok_pending(tmp_path, monkeypatch, time.time() - grok.SHOWN_BOUND_S - 60)
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", GROK_MID],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("waiting: no turn has carried it")


def test_agy_spooled_queue_reports_queued_not_seen_and_receipt_reports_seen(home):
    state_dir = home / "unimatrix" / "agy-legs"
    state_dir.mkdir(parents=True, exist_ok=True)
    mid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    (state_dir / "conv-1.queue.jsonl").write_text(
        json.dumps({"id": mid, "text": "hello", "from": "peer"}) + "\n", encoding="utf-8"
    )
    queued = ms.lookup(mid, home)
    assert (queued["state"], queued["route"]) == ("queued", "agy")
    assert ms.describe(queued) == "queued, not seen"

    (state_dir / "conv-1.receipts.jsonl").write_text(
        json.dumps({"id": mid, "read_at": "2026-12-23T18:00:00Z"}) + "\n", encoding="utf-8"
    )
    seen = ms.lookup(mid, home)
    assert (seen["state"], seen["route"]) == ("seen", "agy")
    assert ms.describe(seen) == "seen at hook"
