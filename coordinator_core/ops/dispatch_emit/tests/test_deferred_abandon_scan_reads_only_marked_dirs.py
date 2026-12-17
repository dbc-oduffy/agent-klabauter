"""`unreconciled_deferred_abandon_of_sizing` opens a marker only in run dirs that hold one."""

from __future__ import annotations

import json
import os
from pathlib import Path

from coordinator_core.ops.dispatch_emit import minted_run

SIZING = "state/sizings/2026-12-01-scan.yaml"
MARKED = "warp-2026-12-01-scan-20261201T235959-aaaaaa"


def _repo(tmp_path: Path, unmarked: int) -> Path:
    for i in range(unmarked):
        (tmp_path / "state" / "warp" / f"warp-2026-12-01-scan-20261201T0000{i:02d}-bbbbbb").mkdir(parents=True)
    marked = tmp_path / "state" / "warp" / MARKED
    marked.mkdir(parents=True)
    (marked / minted_run.DEFERRED_MARKER).write_text(
        json.dumps({"run_id": MARKED, "witness": "live-workflow", "sizing_rel": SIZING}), encoding="utf-8"
    )
    (tmp_path / "state" / "warp" / "stray-file.txt").write_text("x", encoding="utf-8")
    return tmp_path


def test_only_the_marked_dir_is_read_and_it_still_blocks(tmp_path, monkeypatch):
    root = _repo(tmp_path, 12)
    monkeypatch.setattr(minted_run, "_stage_live", lambda r, run_id: True)
    read: list = []
    real = minted_run.read_deferred_abandon
    monkeypatch.setattr(minted_run, "read_deferred_abandon", lambda r, run_id: read.append(run_id) or real(r, run_id))
    held = minted_run.unreconciled_deferred_abandon_of_sizing(root, SIZING)
    assert held is not None and held["run_id"] == MARKED and "remedy" in held
    assert set(read) == {MARKED}


def test_a_marker_naming_another_sizing_is_passed_over(tmp_path):
    root = _repo(tmp_path, 3)
    assert minted_run.unreconciled_deferred_abandon_of_sizing(root, "state/sizings/2026-12-02-other.yaml") is None


def test_a_missing_record_root_answers_none(tmp_path):
    assert not os.path.exists(tmp_path / "state" / "warp")
    assert minted_run.unreconciled_deferred_abandon_of_sizing(tmp_path, SIZING) is None
