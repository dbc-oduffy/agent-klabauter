"""`own_writes.paths` unions the own-edit journal, the measured touches and the session touches of one run, and names nothing a peer's journal line or an absent source holds."""
from __future__ import annotations

import json

from coordinator_core.ops import review_prep
from coordinator_core.ops.dispatch_emit import measured_rev, own_edit_journal, own_writes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "run-own-writes-1"


def _journal(root, path, run_id=RUN):
    own_edit_journal.append(record_dir(root, RUN), path, "write", "", "x\n", run_id=run_id)


def _measured(root, paths):
    target = measured_rev.touched_record_path(root, RUN)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(paths), encoding="utf-8")


def _snapshot(root, marker_ns=5):
    rdir = record_dir(root, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "stage-dirt.json").write_text(json.dumps({"schema": 3, "marker_ns": marker_ns}), encoding="utf-8")


def test_a_path_only_the_journal_names_is_an_own_write(tmp_path):
    _journal(tmp_path, "docs\\late.md")

    assert own_writes.paths(tmp_path, RUN) == frozenset({"docs/late.md"})


def test_a_path_only_the_measured_record_names_is_an_own_write(tmp_path):
    _measured(tmp_path, ["a/measured.py"])

    assert own_writes.paths(tmp_path, RUN) == frozenset({"a/measured.py"})


def test_a_journal_line_naming_another_run_is_not_the_runs_write(tmp_path):
    _journal(tmp_path, "a/mine.py")
    _journal(tmp_path, "a/peers.py", run_id="run-peer")

    assert own_writes.paths(tmp_path, RUN) == frozenset({"a/mine.py"})


def test_the_session_touch_source_is_read_only_with_a_stage_snapshot(tmp_path, monkeypatch):
    seen = []

    def fake(root, run_id, session_id, marker_ns):
        seen.append((run_id, session_id, marker_ns))
        return ["a/touched.py"]

    monkeypatch.setattr(review_prep, "run_touched_paths", fake)
    _measured(tmp_path, ["a/measured.py"])

    assert own_writes.paths(tmp_path, RUN, "sess") == frozenset({"a/measured.py"}) and seen == []

    _snapshot(tmp_path, 7)

    assert own_writes.paths(tmp_path, RUN, "sess") == frozenset({"a/measured.py", "a/touched.py"})
    assert seen == [(RUN, "sess", 7)]


def test_a_failing_source_adds_nothing_and_the_others_still_count(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("sink unreadable")

    monkeypatch.setattr(review_prep, "run_touched_paths", boom)
    _snapshot(tmp_path)
    _journal(tmp_path, "a/mine.py")

    assert own_writes.paths(tmp_path, RUN) == frozenset({"a/mine.py"})


def test_a_run_with_no_record_and_an_unsafe_run_id_have_no_own_writes(tmp_path):
    assert own_writes.paths(tmp_path, RUN) == frozenset()
    assert own_writes.paths(tmp_path, "../escape") == frozenset()
