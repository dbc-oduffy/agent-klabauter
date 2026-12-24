"""Tests for coordinator_core.distill.warp_consumed.classify_runs."""

from __future__ import annotations

import pytest

from coordinator_core.distill import warp_consumed
from coordinator_core.distill._common import DistillLogRow
from coordinator_core.distill.warp_consumed import box_exclusion, classify_runs, cleared_boxes
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE


def _row(path: str) -> DistillLogRow:
    return DistillLogRow(run_id="r1", path=path, disposition="harvested", fate="deleted")


def _run(root, name: str, terminal: bool) -> None:
    d = root / "state" / "warp" / name
    d.mkdir(parents=True)
    (d / "manifest.json").write_text("{}")
    if terminal:
        (d / RUN_OUTCOME_FILE).write_text("{}")


def test_classification_both_sides(tmp_path):
    _run(tmp_path, "done-consumed", True)
    _run(tmp_path, "done-dir-row", True)
    _run(tmp_path, "done-unconsumed", True)
    _run(tmp_path, "live-but-named", False)
    _run(tmp_path, "live", False)
    rows = [
        _row("state/warp/done-consumed/distill-record.md"),
        _row("state/warp/done-dir-row"),
        _row("state/warp/live-but-named/distill-record.md"),
        _row("state/warp/done-unconsumed-prefix-sibling/x"),
        _row("state/other/done-unconsumed/x"),
    ]
    assert classify_runs(str(tmp_path), rows) == {
        "done-consumed": "consumed",
        "done-dir-row": "consumed",
        "done-unconsumed": "not-consumed",
        "live-but-named": "not-terminal",
        "live": "not-terminal",
    }


def test_a_halt_record_needs_an_ended_tracked_outcome(tmp_path):
    for name, state in (("open", "halted"), ("unreadable", None), ("no-record", ""), ("ended", "abandoned")):
        _run(tmp_path, name, True)
        (tmp_path / "state" / "warp" / name / "halted.json").write_text("{}")
        if state != "":
            evidence = tmp_path / "state" / "run-evidence" / name
            evidence.mkdir(parents=True)
            (evidence / "outcome.json").write_text("{" if state is None else f'{{"state": "{state}"}}')
    assert classify_runs(str(tmp_path), []) == {
        "ended": "not-consumed",
        "no-record": "not-terminal",
        "open": "not-terminal",
        "unreadable": "not-terminal",
    }


def test_backslash_and_dot_prefix_rows_match(tmp_path):
    _run(tmp_path, "a", True)
    _run(tmp_path, "b", True)
    rows = [_row("state\\warp\\a\\distill-record.md"), _row("./state/warp/b/")]
    assert classify_runs(str(tmp_path), rows) == {"a": "consumed", "b": "consumed"}


@pytest.mark.parametrize(
    ("run_json", "halted_json", "journal", "expected"),
    [
        ('{"box_id": "box-other"}', None, True, "box-not-cleared"),
        ('{"box_id": "box-ok"}', '{"writer_box": "box-other"}', True, "box-not-cleared"),
        ("{}", '{"writer_box": "box-other"}', True, "box-not-cleared"),
        ('{"box_id": "box-ok"}', None, False, None),
        ('{"box_id": "BOX-OK"}', None, False, None),
        ("{}", None, True, None),
        ("{}", '{"writer_box": "box-ok"}', False, "no-box-no-local-journal"),
        ("not json", "[]", False, "no-box-no-local-journal"),
        ('{"box_id": "local"}', None, False, "no-box-no-local-journal"),
        (None, None, False, "no-box-no-local-journal"),
    ],
)
def test_box_exclusion(tmp_path, run_json, halted_json, journal, expected):
    for name, text in (("run.json", run_json), ("halted.json", halted_json), ("own-edits.jsonl", "" if journal else None)):
        if text is not None:
            (tmp_path / name).write_text(text, encoding="utf-8")
    assert box_exclusion(tmp_path, ["box-ok"]) == expected


def test_read_box_marks_only_a_failed_read_uncacheable(tmp_path):
    record = tmp_path / "run.json"
    assert warp_consumed.read_box(record, "box_id") == (False, None)
    record.write_text("not json", encoding="utf-8")
    assert warp_consumed.read_box(record, "box_id") == (True, None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, []), ("", []), ("box-a, box-b box-c", ["box-a", "box-b", "box-c"]), ("box-a\nbox-b", ["box-a", "box-b"])],
)
def test_cleared_boxes(monkeypatch, value, expected):
    monkeypatch.setattr(warp_consumed, "registry_get", lambda key: value)
    assert cleared_boxes() == expected


def test_missing_warp_home_and_loose_files(tmp_path):
    assert classify_runs(str(tmp_path), []) == {}
    (tmp_path / "state" / "warp").mkdir(parents=True)
    (tmp_path / "state" / "warp" / "stray.md").write_text("x")
    assert classify_runs(str(tmp_path), []) == {}
