"""A superseded run's withheld path is not a hold: the index names no holder, and release_path accepts the run."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
from coordinator_core.ops.dispatch_emit import release_halted_path

PATH = "src/new_run_changes.py"


def _marker(root: Path, run: str, status: str) -> None:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True)
    body = {"status": status, "run_artifacts": {"withheld": {PATH: "peer-held"}}}
    (d / "halted.json").write_text(json.dumps(body), encoding="utf-8")


def test_rebuild_skips_a_superseded_marker_but_still_indexes_a_halted_one(tmp_path: Path) -> None:
    _marker(tmp_path, "old-superseded", "superseded")
    _marker(tmp_path, "other-halted", "halted")

    held = idx.withheld_by_path(tmp_path)

    assert held == {PATH: "other-halted"}
    assert "old-superseded" not in idx.entries(tmp_path)


def test_a_superseded_marker_alone_leaves_the_path_unheld(tmp_path: Path) -> None:
    _marker(tmp_path, "old-superseded", "superseded")

    assert idx.withheld_by_path(tmp_path) == {}
    assert idx.owners_for(tmp_path, [PATH]) == {}


def test_rebuild_drops_a_stale_entry_of_a_run_now_superseded(tmp_path: Path) -> None:
    _marker(tmp_path, "old-superseded", "superseded")
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "old-superseded", [PATH])
    assert idx.withheld_by_path(tmp_path) == {PATH: "old-superseded"}

    idx.rebuild(tmp_path)

    assert idx.withheld_by_path(tmp_path) == {}


def test_release_path_on_a_superseded_run_is_ok_and_released_false(tmp_path: Path) -> None:
    _marker(tmp_path, "old-superseded", "superseded")
    marker_file = tmp_path / "state" / "warp" / "old-superseded" / "halted.json"
    before = marker_file.read_text(encoding="utf-8")

    out = release_halted_path.release_path(tmp_path, "old-superseded", PATH, "superseded; work landed")

    assert out["ok"] is True and out["released"] is False
    assert out["reason"] == release_halted_path.RELEASE_RECORDED_SUPERSEDED
    assert marker_file.read_text(encoding="utf-8") == before


def test_release_path_still_refuses_a_resumed_run(tmp_path: Path) -> None:
    _marker(tmp_path, "r1", "resumed")

    out = release_halted_path.release_path(tmp_path, "r1", PATH, "why")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]


def test_release_path_on_a_superseded_run_accepts_any_path_and_writes_nothing(tmp_path: Path) -> None:
    _marker(tmp_path, "old-superseded", "superseded")
    marker_file = tmp_path / "state" / "warp" / "old-superseded" / "halted.json"
    before = marker_file.read_text(encoding="utf-8")

    out = release_halted_path.release_path(tmp_path, "old-superseded", "never/withheld.py", "why")

    assert out["ok"] is True and out["released"] is False
    assert marker_file.read_text(encoding="utf-8") == before


def test_blocker_check_reads_a_superseded_run_without_successor_as_dead(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    d = tmp_path / "state" / "warp" / "old-superseded"
    d.mkdir(parents=True)
    body = {"status": "superseded", "sizing_rel": "docs/plans/p.md", "run_artifacts": {"withheld": {PATH: "x"}}}
    (d / "halted.json").write_text(json.dumps(body), encoding="utf-8")

    assert blocker_check._run_end(tmp_path, "old-superseded").state == blocker_check.DEAD
    assert idx.withheld_by_path(tmp_path) == {}
