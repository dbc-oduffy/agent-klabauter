"""print_log.jsonl: distinct prints append in order, a window is recorded per write, and a tailer logs codex writes as they arrive."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import kept_work, run_token, run_write_prints as rwp
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "runL"
OTHER = "runM"


def _sha(text: str) -> str:
    return kept_work.blob_sha(text.encode())


def _stream(path: Path, *changed: str, tail: str = "") -> Path:
    events = [
        json.dumps({"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                                       "changes": [{"path": p, "kind": "update"}]}})
        for p in changed
    ]
    path.write_text("".join(e + "\n" for e in events) + tail, encoding="utf-8")
    return path


def _log(root: Path, run_id: str = RUN) -> list[tuple[str, str, bool]]:
    return [(e["path"], e["sha"], e["dropped"]) for e in rwp.print_log(root, run_id)]


def test_distinct_prints_append_in_order_and_a_held_sha_does_not(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    for text in ("one\n", "two\n", "one\n", "two\n"):
        f.write_text(text, encoding="utf-8")
        rwp.record(tmp_path, RUN, ["a.txt"])

    assert _log(tmp_path) == [("a.txt", _sha("one\n"), False), ("a.txt", _sha("two\n"), False)]
    assert rwp.read(tmp_path, RUN) == {"a.txt": _sha("two\n")}
    assert (record_dir(tmp_path, RUN) / "print_log.jsonl").read_bytes().count(b"\n") == 2


def test_an_absent_file_logs_nothing_but_keeps_its_print(tmp_path: Path) -> None:
    rwp.record(tmp_path, RUN, ["gone.txt"])

    assert rwp.print_log(tmp_path, RUN) == []
    assert rwp.read(tmp_path, RUN) == {"gone.txt": None}


def test_a_call_without_a_window_records_null_and_one_with_it_records_it(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("bee\n", encoding="utf-8")
    before = time.time()

    rwp.record(tmp_path, RUN, ["a.txt"])
    rwp.record(tmp_path, RUN, ["b.txt"], window_start=12.5)

    a, b = rwp.print_log(tmp_path, RUN)
    assert a["window_start"] is None and before <= a["at"] <= time.time()
    assert b["window_start"] == 12.5


def test_a_dropped_print_stays_in_the_log_marked_dropped_and_a_reprint_counts_again(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    rwp.record(tmp_path, RUN, ["a.txt"])

    rwp.drop(tmp_path, RUN, "a.txt")

    assert rwp.read(tmp_path, RUN) == {}
    assert _log(tmp_path) == [("a.txt", _sha("one\n"), True)]
    rwp.record(tmp_path, RUN, ["a.txt"])
    assert _log(tmp_path) == [("a.txt", _sha("one\n"), True), ("a.txt", _sha("one\n"), False)]


def test_a_drop_with_no_json_print_is_still_marked(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    rwp.log_prints(tmp_path, RUN, {"a.txt": _sha("one\n")}, window_start=1.0)

    rwp.drop(tmp_path, RUN, "a.txt")

    assert _log(tmp_path) == [("a.txt", _sha("one\n"), True)]


def test_a_bad_record_reads_empty(tmp_path: Path) -> None:
    assert rwp.print_log(tmp_path, RUN) == []
    assert rwp.print_log(tmp_path, "../escape") == []
    sink = record_dir(tmp_path, RUN) / "print_log.jsonl"
    sink.parent.mkdir(parents=True)
    sink.write_bytes(b"\xff\xfe not json\n[1]\n{\"path\": 3}\n{\"path\": \"a\", \"sha\": 4}\n")

    assert rwp.print_log(tmp_path, RUN) == []


def test_a_torn_ledger_line_is_skipped_until_its_end_arrives(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    rwp.record(tmp_path, RUN, ["a.txt"])
    sink = record_dir(tmp_path, RUN) / "print_log.jsonl"
    whole = json.dumps({"path": "b.txt", "sha": "abc", "at": 1.0, "window_start": None}).encode()
    with sink.open("ab") as handle:
        handle.write(whole[:20])

    assert [e["path"] for e in rwp.print_log(tmp_path, RUN)] == ["a.txt"]
    with sink.open("ab") as handle:
        handle.write(whole[20:] + b"\n")
    assert [e["path"] for e in rwp.print_log(tmp_path, RUN)] == ["a.txt", "b.txt"]


def test_the_ledger_is_read_once_per_scope_and_an_append_refreshes_it(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    rwp.record(tmp_path, RUN, ["a.txt"])

    with call_io_scope.call_io_scope():
        first = rwp.print_log(tmp_path, RUN)
        assert rwp.print_log(tmp_path, RUN) is first
        (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
        rwp.record(tmp_path, RUN, ["a.txt"])
        assert len(rwp.print_log(tmp_path, RUN)) == 2


def _live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": RUN, "session_id": "S1"}]))


def test_a_unique_edit_logs_its_own_time_and_any_other_write_logs_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live(monkeypatch)
    rwp.bind_leg(tmp_path, RUN, "ag")
    (tmp_path / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("gamma\n", encoding="utf-8")
    before = time.time()

    assert rwp.record_write(tmp_path, "S1", "ag", "a.txt", {"old_string": "x\n", "new_string": "beta\n"}) == RUN
    assert rwp.record_write(tmp_path, "S1", "ag", "b.txt") == RUN
    (tmp_path / "c.txt").write_text("dup\ndup\n", encoding="utf-8")
    assert rwp.record_write(tmp_path, "S1", "ag", "c.txt", {"old_string": "x", "new_string": "dup\n"}) == RUN

    by_path = {e["path"]: e["window_start"] for e in rwp.print_log(tmp_path, RUN)}
    assert before - rwp.WINDOW_SLACK_S <= by_path["a.txt"] <= time.time() - rwp.WINDOW_SLACK_S
    assert by_path["b.txt"] is None
    assert by_path["c.txt"] is None


def _tailer(root: Path, stream: Path, clock, run_id: str = RUN) -> rwp.CodexWriteTailer:
    return rwp.CodexWriteTailer(root, run_id, stream, clock=clock)


def test_overlapping_codex_legs_record_a_window_per_event(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a1\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b1\n", encoding="utf-8")
    one, two = tmp_path / "leg1.jsonl", tmp_path / "leg2.jsonl"
    now = [100.0]
    leg1, leg2 = _tailer(tmp_path, one, lambda: now[0]), _tailer(tmp_path, two, lambda: now[0])

    _stream(one, "a.txt")
    leg1._drain()
    now[0] = 101.0
    _stream(two, "b.txt")
    leg2._drain()
    now[0] = 105.0
    (tmp_path / "a.txt").write_text("a2\n", encoding="utf-8")
    _stream(one, "a.txt", "a.txt")
    leg1._drain()
    leg1._drain()

    got = [(e["path"], e["sha"], e["window_start"]) for e in rwp.print_log(tmp_path, RUN)]
    assert got == [
        ("a.txt", _sha("a1\n"), 100.0 - rwp.WINDOW_SLACK_S),
        ("b.txt", _sha("b1\n"), 101.0 - rwp.WINDOW_SLACK_S),
        ("a.txt", _sha("a2\n"), 105.0 - rwp.WINDOW_SLACK_S),
    ]
    assert rwp.read(tmp_path, RUN) is None


def test_a_torn_stream_line_waits_for_its_end(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a1\n", encoding="utf-8")
    stream = tmp_path / "s.jsonl"
    event = json.dumps({"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                                           "changes": [{"path": "a.txt"}]}})
    stream.write_text(event[:30], encoding="utf-8")
    tail = _tailer(tmp_path, stream, lambda: 50.0)

    tail._drain()
    assert rwp.print_log(tmp_path, RUN) == []
    with stream.open("a", encoding="utf-8") as handle:
        handle.write(event[30:] + "\n")
    tail._drain()

    assert [(e["path"], e["window_start"]) for e in rwp.print_log(tmp_path, RUN)] == [("a.txt", 49.0)]


def test_stop_reads_what_arrived_last_and_joins(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a1\n", encoding="utf-8")
    stream = tmp_path / "s.jsonl"
    tail = rwp.CodexWriteTailer(tmp_path, RUN, stream, poll_s=30.0, clock=lambda: 7.0).start()

    _stream(stream, "a.txt")
    tail.stop()

    assert not tail._thread.is_alive() and tail.error is None
    assert _log(tmp_path) == [("a.txt", _sha("a1\n"), False)]
    assert rwp.read(tmp_path, RUN) is None


def test_a_tailer_error_leaves_the_fallback_print(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_text("a1\n", encoding="utf-8")
    stream = _stream(tmp_path / "s.jsonl", "a.txt")

    with monkeypatch.context() as patched:
        def boom(*_a, **_k) -> None:
            raise RuntimeError("tailer broke")

        patched.setattr(rwp, "log_prints", boom)
        tail = rwp.CodexWriteTailer(tmp_path, RUN, stream, poll_s=0.01).start()
        tail.stop()
        assert isinstance(tail.error, RuntimeError)
    assert rwp.print_log(tmp_path, RUN) == []

    assert rwp.record_codex_writes(tmp_path, RUN, stream, window_start=3.0) == ["a.txt"]

    assert rwp.read(tmp_path, RUN) == {"a.txt": _sha("a1\n")}
    assert [(e["path"], e["window_start"]) for e in rwp.print_log(tmp_path, RUN)] == [("a.txt", 3.0)]


def test_the_fallback_keeps_the_finer_window_a_tailer_already_logged(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a1\n", encoding="utf-8")
    stream = _stream(tmp_path / "s.jsonl", "a.txt")
    _tailer(tmp_path, stream, lambda: 40.0)._drain()

    rwp.record_codex_writes(tmp_path, RUN, stream, window_start=3.0)

    assert [(e["path"], e["window_start"]) for e in rwp.print_log(tmp_path, RUN)] == [("a.txt", 39.0)]
    assert rwp.read(tmp_path, RUN) == {"a.txt": _sha("a1\n")}


def test_two_runs_keep_separate_ledgers(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a1\n", encoding="utf-8")
    rwp.record(tmp_path, RUN, ["a.txt"], window_start=1.0)
    rwp.record(tmp_path, OTHER, ["a.txt"], window_start=2.0)

    assert [e["window_start"] for e in rwp.print_log(tmp_path, RUN)] == [1.0]
    assert [e["window_start"] for e in rwp.print_log(tmp_path, OTHER)] == [2.0]


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_a_headless_codex_leg_tails_its_stdout_and_stops_the_tailer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.workflow_fire import headless

    source = tmp_path / "run.mjs"
    source.write_text("export const meta={};\nawait agent('write',{label:'A'}); return {};", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps({
        "fire_id": "test", "script_path": str(source),
        "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "repo_root": str(tmp_path), "artifact_dir": str(artifacts), "backend": "codex", "run_id": RUN,
        "journal_path": str(artifacts / "journal.jsonl"), "timeout_s": 10}), encoding="utf-8")
    started: list[rwp.CodexWriteTailer] = []
    real = rwp.CodexWriteTailer

    def tail(root: Path, run_id: str, stdout_path: Path):
        tailer = real(root, run_id, stdout_path, poll_s=30.0, clock=lambda: 1000.0).start()
        started.append(tailer)
        return tailer

    monkeypatch.setattr(rwp, "tail_codex_writes", tail)
    (tmp_path / "x.txt").write_text("x1\n", encoding="utf-8")

    def worker(prompt, options, **kwargs):
        kwargs["artifact_dir"].mkdir(parents=True, exist_ok=True)
        _stream(kwargs["artifact_dir"] / "stdout.jsonl", "x.txt")
        return "done"

    result = headless.execute(record_path, agent_runner=worker)

    assert result["exit_code"] == 0
    assert len(started) == 1 and not started[0]._thread.is_alive()
    assert [(e["path"], e["window_start"]) for e in rwp.print_log(tmp_path, RUN)] == [("x.txt", 999.0)]
    assert rwp.read(tmp_path, RUN) == {"x.txt": _sha("x1\n")}
