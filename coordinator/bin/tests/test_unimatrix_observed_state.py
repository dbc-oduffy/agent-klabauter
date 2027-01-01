"""Behavior pins for the observed-state vocabulary and the seen-receipt writer."""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import observed_state as os_  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def test_ranking_runs_replied_to_unknown():
    order = sorted(os_.STATES, key=os_.RANK.__getitem__, reverse=True)
    assert order == ["replied", "seen", "queued", "handed", "not_handed", "unknown"]


def test_render_words():
    assert [os_.render(s) for s in reversed(os_.STATES)] == [
        "replied", "seen at hook", "queued, not seen", "handed to", "not handed", "unknown"]


def test_render_unknown_state_raises():
    with pytest.raises(ValueError):
        os_.render("delivered")


def test_render_queued_for_no_receipt_family_says_so_and_seen_never_changes():
    assert os_.render("queued", "claude") == "queued, not seen (no receiver receipt for this family)"
    assert os_.render("queued", "muse") == "queued, not seen"
    assert os_.render("queued", "vibe") == "queued, not seen"
    assert os_.render("seen", "muse") == "seen at hook"


@pytest.mark.parametrize("family", ["claude", "codex"])
def test_families_without_a_receiver_drain_render_queued_with_no_receipt_note(family):
    assert os_.render("queued", family) == "queued, not seen (no receiver receipt for this family)"


def test_grok_has_a_receiver_receipt_so_queued_carries_no_note():
    assert "grok" not in os_.NO_RECEIPT_FAMILIES
    assert os_.render("queued", "grok") == "queued, not seen"


def test_codex_injected_event_without_a_seen_row_looks_up_queued_never_seen(home):
    from _unimatrix import message_status as ms
    outcomes = ms.codex_outcomes_path(home)
    outcomes.parent.mkdir(parents=True, exist_ok=True)
    outcomes.write_text(json.dumps({"msg_id": "cx1", "event": "injected", "at": 1}) + "\n", encoding="utf-8")
    assert os_.seen_rows("cx1", home) == []
    got = ms.lookup("cx1", home)
    assert (got["state"], got["route"]) == ("queued", "codex")
    assert ms.describe(got).startswith("queued, not seen (no receiver receipt for this family)")


def test_write_then_read_round_trip(home):
    assert os_.write_seen("m1", "vibe", "sess-a", home) is True
    assert os_.write_seen("m2", "agy", "sess-b", home) is True
    assert os_.write_seen("m1", "vibe", "sess-a", home) is True
    rows = os_.seen_rows("m1", home)
    assert [(r["msg_id"], r["family"], r["session"]) for r in rows] == [("m1", "vibe", "sess-a")] * 2
    assert os_.seen_rows("absent", home) == []
    assert (home / "unimatrix" / "seen.jsonl").is_file()


def test_missing_home_uses_env_settings_home(home):
    assert os_.write_seen("m1", "codex", "s") is True
    assert len(os_.seen_rows("m1")) == 1
    assert os_.seen_path() == home / "unimatrix" / "seen.jsonl"


def test_write_seen_never_raises_and_reports_false(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert os_.write_seen("m1", "vibe", "s", blocker) is False


def test_row_is_one_short_complete_line_even_for_huge_fields(home):
    huge = "x" * 100_000
    assert os_.write_seen(huge, huge, huge, home) is True
    raw = (home / "unimatrix" / "seen.jsonl").read_bytes()
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    assert len(raw) < 4096
    assert json.loads(raw)["msg_id"] == "x" * os_.MAX_FIELD


def test_torn_and_foreign_lines_are_skipped(home):
    os_.write_seen("m1", "vibe", "s", home)
    path = home / "unimatrix" / "seen.jsonl"
    with path.open("ab") as handle:
        handle.write(b"{not json m1\n[1, 2]\n")
    os_.write_seen("m1", "vibe", "s2", home)
    assert [r["session"] for r in os_.seen_rows("m1", home)] == ["s", "s2"]


def test_concurrent_writers_never_tear_a_row(home):
    def burst(tag):
        for index in range(50):
            os_.write_seen(f"{tag}-{index}", "claude", f"session-{tag}", home)

    threads = [threading.Thread(target=burst, args=(str(n),)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    lines = (home / "unimatrix" / "seen.jsonl").read_bytes().splitlines()
    assert len(lines) == 400
    assert all(isinstance(json.loads(line), dict) for line in lines)


def test_write_seen_hot_path_hundred_calls_under_50ms(home):
    os_.write_seen("warm", "vibe", "s", home)
    best = float("inf")
    for trial in range(5):
        start = time.perf_counter()
        for index in range(100):
            assert os_.write_seen(f"m{trial}-{index}", "vibe", "s", home)
        best = min(best, time.perf_counter() - start)
    assert best < 0.05, best


def test_seen_rows_reads_only_the_tail_of_a_large_file(home, monkeypatch):
    monkeypatch.setattr(os_, "TAIL_BYTES", 2048)
    for index in range(200):
        os_.write_seen(f"id-{index}", "vibe", "s", home)
    assert os_.seen_rows("id-0", home) == []
    assert len(os_.seen_rows("id-199", home)) == 1


def test_muse_receiver_receipts_round_trip_and_deduplicate(home):
    for stage in ("handed-to-adapter", "shown-to-model", "shown-to-model"):
        assert os_.write_muse_receipt("m1", "s", "pid=1:birth", stage, home)
    rows = os_.seen_rows("m1", home, session="s", generation="pid=1:birth")
    assert [row["stage"] for row in rows] == ["handed-to-adapter", "shown-to-model"]
    assert all(row["family"] == "muse" and row["at"] > 0 for row in rows)
    assert all(row["session"] == "s" and row["generation"] == "pid=1:birth" for row in rows)


def test_muse_receipts_filter_full_destination_identity(home):
    for msg_id, session, generation, stage in (
        ("other", "s", "g", "shown-to-model"),
        ("m1", "other", "g", "shown-to-model"),
        ("m1", "s", "old", "shown-to-model"),
        ("m1", "s", "g", "handed-to-adapter"),
        ("m1", "s", "g", "inbox-read"),
    ):
        assert os_.write_muse_receipt(msg_id, session, generation, stage, home)
    rows = os_.seen_rows("m1", home, session="s", generation="g")
    assert [row["stage"] for row in rows] == ["handed-to-adapter", "inbox-read"]
    assert os_.seen_rows("absent", home) == []


@pytest.mark.parametrize("msg_id", ["α", 'quoted"id', "😀"])
def test_muse_receipt_round_trips_json_escaped_identity(home, msg_id):
    assert os_.write_muse_receipt(msg_id, "s", "g", "shown-to-model", home)
    rows = os_.seen_rows(msg_id, home, session="s", generation="g")
    assert [row["msg_id"] for row in rows] == [msg_id]


def test_legacy_muse_receipt_proves_only_handoff_without_generation(home):
    assert os_.write_seen("m1", "muse", "s", home)
    assert os_.write_seen("m1", "vibe", "s", home)
    muse, vibe = os_.seen_rows("m1", home)
    assert muse["stage"] == "handed-to-adapter"
    assert "generation" not in muse
    assert "stage" not in vibe
    assert os_.seen_rows("m1", home, session="s", generation="g") == []


@pytest.mark.parametrize("msg_id,session,generation,stage", [
    ("", "s", "g", "shown-to-model"),
    ("m1", "", "g", "shown-to-model"),
    ("m1", "s", "", "shown-to-model"),
    ("m1", "s", "g", "queued"),
    ("x" * (os_.MAX_FIELD + 1), "s", "g", "shown-to-model"),
    ("\ud800", "s", "g", "shown-to-model"),
    ("m1", "\ud800\udc00", "g", "shown-to-model"),
    ("m1", "s", "\ud800", "shown-to-model"),
    ("m1", "s", None, "shown-to-model"),
])
def test_muse_receipts_reject_invalid_identity_or_stage(home, msg_id, session, generation, stage):
    assert not os_.write_muse_receipt(msg_id, session, generation, stage, home)
    assert not os_.seen_path(home).exists()


@pytest.mark.parametrize("cut", [20, -1])
def test_muse_receipt_short_write_is_not_evidence_and_next_append_survives(home, monkeypatch, cut):
    write = os_.os.write
    with monkeypatch.context() as patch:
        patch.setattr(os_.os, "write", lambda fd, data: write(fd, data[:cut]))
        assert not os_.write_muse_receipt("m1", "s", "g", "shown-to-model", home)
    assert os_.seen_rows("m1", home) == []
    assert os_.write_muse_receipt("m1", "s", "g", "handed-to-adapter", home)
    assert [row["stage"] for row in os_.seen_rows("m1", home)] == ["handed-to-adapter"]


def test_muse_receipt_reader_ignores_invalid_typed_rows_and_unterminated_tail(home):
    path = os_.seen_path(home)
    path.parent.mkdir(parents=True)
    row = {"msg_id": "m1", "family": "muse", "session": "s", "at": 1, "stage": "shown-to-model"}
    path.write_text(json.dumps(row) + "\n" + json.dumps({**row, "generation": "g"}), encoding="utf-8")
    assert os_.seen_rows("m1", home) == []


@pytest.mark.parametrize("msg_id", ["", " ", "x" * (os_.MAX_FIELD + 1), "\ud800"])
def test_muse_receipt_reader_rejects_invalid_message_identity(home, msg_id):
    path = os_.seen_path(home)
    path.parent.mkdir(parents=True)
    row = {"msg_id": msg_id, "family": "muse", "session": "s", "generation": "g",
           "at": 1, "stage": "shown-to-model"}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert os_.seen_rows(msg_id, home) == []


def test_muse_receipt_append_is_bounded_and_tail_lookup_preserves_exact_ids(home, monkeypatch):
    identifier = "x" * os_.MAX_FIELD
    assert os_.write_muse_receipt(identifier, identifier, identifier, "handed-to-adapter", home)
    raw = os_.seen_path(home).read_bytes()
    assert len(raw) < 4096
    assert json.loads(raw.splitlines()[-1])["msg_id"] == identifier
    assert not os_.write_muse_receipt("😀" * os_.MAX_FIELD, "😀" * os_.MAX_FIELD,
                                      "😀" * os_.MAX_FIELD, "shown-to-model", home)
    assert os_.seen_path(home).read_bytes() == raw
    assert os_.write_muse_receipt("new", "s", "g", "shown-to-model", home)
    monkeypatch.setattr(os_, "TAIL_BYTES", len(os_.seen_path(home).read_bytes()) - len(raw))
    assert os_.seen_rows(identifier, home) == []
    assert os_.seen_rows("new", home)[0]["stage"] == "shown-to-model"
