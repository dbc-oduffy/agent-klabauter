import json

from coordinator_core.ops.dispatch_emit import row_returns as r
from pathlib import Path


def test_round_trip_utf8_lf_sorted(tmp_path: Path) -> None:
    assert r.write(tmp_path, {}) is None
    assert not (tmp_path / r.RETURNS_FILE).exists()
    path = r.write(tmp_path, {"C2": "DONE: 960449 B µ", "C1": "DONE: a\nb"})
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert list(json.loads(raw)) == ["C1", "C2"]
    got = r.read(tmp_path)
    assert got["C2"]["text"] == "DONE: 960449 B µ"
    assert got["C1"]["sha256"] == r.digest("DONE: a\nb")


def test_cap_marker_names_cut_and_report(tmp_path: Path) -> None:
    r.write(tmp_path, {"C1": "x" * (r.RETURN_CAP_CHARS + 5)}, {"C1": ".coordinator-local/rep/C1.md"})
    text = r.read(tmp_path)["C1"]["text"]
    assert text.startswith("x" * r.RETURN_CAP_CHARS)
    last = text.splitlines()[-1]
    assert str(r.RETURN_CAP_CHARS) in last and ".coordinator-local/rep/C1.md" in last
    r.write(tmp_path, {"C1": "x" * r.RETURN_CAP_CHARS})
    assert r.read(tmp_path)["C1"]["text"] == "x" * r.RETURN_CAP_CHARS


def test_sha_mismatch_and_malformed_dropped(tmp_path: Path) -> None:
    assert r.read(tmp_path) == {}
    f = tmp_path / r.RETURNS_FILE
    f.write_text(
        json.dumps({"C1": {"text": "DONE", "sha256": "bad"}, "C2": {"text": "DONE", "sha256": r.digest("DONE")}, "C3": 1}),
        encoding="utf-8",
    )
    assert list(r.read(tmp_path)) == ["C2"]
    f.write_text("{nope", encoding="utf-8")
    assert r.read(tmp_path) == {}


def test_read_absent_is_empty_and_stall_propagates(tmp_path: Path, monkeypatch) -> None:
    import threading

    import pytest

    from coordinator_core import bounded_io

    assert r.read(tmp_path) == {}
    r.write(tmp_path, {"C1": "DONE"})
    assert list(r.read(tmp_path)) == ["C1"]
    release = threading.Event()
    real = bounded_io._read_registered
    monkeypatch.setattr(bounded_io, "_read_registered", lambda p: (release.wait(10), real(p))[1])
    try:
        with pytest.raises(bounded_io.IoIndeterminate):
            r.read(tmp_path, bounded=True)
    finally:
        release.set()


def test_is_done_and_persisted_path() -> None:
    assert r.is_done("DONE: x") and r.is_done("  done")
    assert not r.is_done("BLOCKED: x") and not r.is_done(None)
    assert r.persisted_path("state/runs/a\\b/") == "state/runs/a/b/returns.json"


_REFUSAL = "This subagent's parent bg session hasn't isolated yet, so writes to the shared checkout are blocked."


def _consumed(**replies: str) -> dict:
    return {r.CONSUMED_RETURNS_PARAM: replies}


def test_inband_reports_keeps_status_head_and_report_for_a_done_row() -> None:
    reply = "DONE: C3\nREPORT-INBAND:\nfiles: a.py\n"
    out = r.inband_reports(_consumed(C3=reply, C4="DONE: C4\n"))
    assert out == {"C3": "DONE: C3\nfiles: a.py"}
    assert r.inband_done(_consumed(C3=reply, C4="DONE: C4\n")) == frozenset({"C3"})


def test_inband_status_is_the_head_never_a_line_the_report_quotes() -> None:
    quoting = "DONE: C3\nREPORT-INBAND:\nBLOCKED: older note\nstatus: PARTIAL\n"
    assert r.inband_done(_consumed(C3=quoting)) == frozenset({"C3"})
    blocked = "BLOCKED: C3\nBG-ISOLATION-REFUSED: a.py\nREPORT-INBAND:\nDONE: quoted\n"
    out = r.inband_reports(_consumed(C3=blocked))
    assert out == {"C3": "BLOCKED: C3\nBG-ISOLATION-REFUSED: a.py\n"}
    assert r.inband_done(_consumed(C3=blocked)) == frozenset()


def test_inband_reports_takes_a_done_reply_quoting_the_refusal_whole() -> None:
    reply = f"DONE: C3\n{_REFUSAL}\n"
    assert r.inband_reports(_consumed(C3=reply)) == {"C3": reply}
    assert r.inband_done(_consumed(C3=reply)) == frozenset({"C3"})
    assert r.inband_reports(_consumed(C3=f"BLOCKED: C3\n{_REFUSAL}\n")) == {}


def test_inband_reports_malformed_input_is_empty() -> None:
    for params in (None, [], {}, {r.CONSUMED_RETURNS_PARAM: "x"}, {r.CONSUMED_RETURNS_PARAM: {1: "DONE", "C1": 5}}):
        assert r.inband_reports(params) == {}
        assert r.inband_done(params) == frozenset()


def test_persist_inband_merges_and_names_no_other_copy(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit

    rec = tmp_path / "rec"
    r.write(rec, {"C1": "DONE: older"})
    chunks = [ChunkCommit(id="C3", title="C3", paths=("a.py",), report="reports/C3.md")]
    big = "DONE: C3\nREPORT-INBAND:\n" + "x" * (r.RETURN_CAP_CHARS + 5)
    rel = r.persist_inband(tmp_path, "rec", _consumed(C3=big), chunks)
    assert rel == "rec/returns.json"
    got = r.read(rec)
    assert got["C1"]["text"] == "DONE: older"
    assert got["C3"]["text"].splitlines()[-1].endswith("no other copy exists]")
    assert r.persist_inband(tmp_path, "rec", {}, chunks) is None
    assert r.persist_inband(tmp_path, None, _consumed(C3=big), chunks) is None


def test_persist_inband_with_a_report_file_names_it_not_sole_copy(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit

    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "C3.md").write_text("DONE\n", encoding="utf-8")
    chunks = [ChunkCommit(id="C3", title="C3", paths=("a.py",), report="reports/C3.md")]
    big = "DONE: C3\nREPORT-INBAND:\n" + "x" * (r.RETURN_CAP_CHARS + 5)
    r.persist_inband(tmp_path, "rec", _consumed(C3=big), chunks)
    assert "no other copy" not in r.read(tmp_path / "rec")["C3"]["text"]


def test_worker_reply_receipt_digests_and_quotes_the_complete_original() -> None:
    text = "DONE: line one\nline two µ"
    receipt = r.worker_reply_receipt({"C1": {"attempt": 2, "text": text, "status": "DONE", "reask": True}})
    assert receipt["C1"]["sha256"] == r.digest(text)
    assert receipt["C1"]["quote"] == text
    assert receipt["C1"]["attempt"] == 2 and receipt["C1"]["reask"] is True


def test_worker_reply_receipt_keeps_oversized_text_and_bounds_the_quote() -> None:
    text = "x" * (r.WORKER_QUOTE_CAP_CHARS + 10)
    receipt = r.worker_reply_receipt({"C1": {"attempt": 1, "text": text}})
    assert receipt["C1"]["text"] == text and receipt["C1"]["sha256"] == r.digest(text)
    assert receipt["C1"]["quote"].startswith("x" * r.WORKER_QUOTE_CAP_CHARS)
    assert str(r.WORKER_QUOTE_CAP_CHARS) in receipt["C1"]["quote"] and "truncated" in receipt["C1"]["quote"]


def test_worker_reply_receipt_drops_malformed_rows_and_gap_maps() -> None:
    assert r.worker_reply_receipt(None) == {}
    assert r.worker_reply_receipt({"gap": "no worker reply receipt captured"}) == {}
    assert r.worker_reply_receipt({"C1": {"attempt": 1}, "C2": {"text": 3}, 3: {"text": "x"}, "": {"text": "y"}}) == {}


def test_worker_replies_round_trip_utf8_lf_sorted_leaves_no_tmp(tmp_path: Path) -> None:
    assert r.write_worker_replies(tmp_path, {}) is None
    assert not (tmp_path / r.WORKER_REPLIES_FILE).exists()
    originals = {
        "C2": {"attempt": 3, "text": "PARTIAL: kept going", "status": "PARTIAL", "reask": False},
        "C1": {"attempt": 1, "text": "DONE: ok\nsecond µ", "status": "DONE", "reask": True},
    }
    path = r.write_worker_replies(tmp_path, originals)
    assert path is not None and path.name == r.WORKER_REPLIES_FILE
    assert not list(tmp_path.glob("*.tmp"))
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert list(json.loads(raw)) == ["C1", "C2"]
    got = r.read_worker_replies(tmp_path)
    assert got["C1"]["text"] == "DONE: ok\nsecond µ" and got["C1"]["sha256"] == r.digest("DONE: ok\nsecond µ")
    assert got["C1"]["attempt"] == 1 and got["C1"]["reask"] is True
    assert got["C2"]["attempt"] == 3 and got["C2"]["status"] == "PARTIAL"


def test_worker_replies_sha_mismatch_dropped_and_absent_empty(tmp_path: Path) -> None:
    assert r.read_worker_replies(tmp_path) == {}
    f = tmp_path / r.WORKER_REPLIES_FILE
    f.write_text(
        json.dumps({"C1": {"text": "DONE", "sha256": "bad"}, "C2": {"text": "DONE", "sha256": r.digest("DONE")}, "C3": 1}),
        encoding="utf-8",
    )
    assert list(r.read_worker_replies(tmp_path)) == ["C2"]
    f.write_text("{nope", encoding="utf-8")
    assert r.read_worker_replies(tmp_path) == {}


def test_worker_reply_control_characters_survive_the_receipt(tmp_path: Path) -> None:
    text = "DONE: ok\x01tab\there\n\x7f"
    r.write_worker_replies(tmp_path, {"C1": {"attempt": 1, "text": text, "status": "DONE", "reask": True}})
    got = r.read_worker_replies(tmp_path)["C1"]
    assert got["text"] == text and got["sha256"] == r.digest(text) and got["reask"] is True
