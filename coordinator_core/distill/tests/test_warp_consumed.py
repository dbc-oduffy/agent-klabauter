"""Tests for coordinator_core.distill.warp_consumed.classify_runs."""

from __future__ import annotations

from coordinator_core.distill._common import DistillLogRow
from coordinator_core.distill.warp_consumed import classify_runs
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
        _row("state/warp/done-consumed/manifest.json"),
        _row("state/warp/done-dir-row"),
        _row("state/warp/live-but-named/manifest.json"),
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


def test_backslash_and_dot_prefix_rows_match(tmp_path):
    _run(tmp_path, "a", True)
    _run(tmp_path, "b", True)
    rows = [_row("state\\warp\\a\\x.json"), _row("./state/warp/b/")]
    assert classify_runs(str(tmp_path), rows) == {"a": "consumed", "b": "consumed"}


def test_missing_warp_home_and_loose_files(tmp_path):
    assert classify_runs(str(tmp_path), []) == {}
    (tmp_path / "state" / "warp").mkdir(parents=True)
    (tmp_path / "state" / "warp" / "stray.md").write_text("x")
    assert classify_runs(str(tmp_path), []) == {}
