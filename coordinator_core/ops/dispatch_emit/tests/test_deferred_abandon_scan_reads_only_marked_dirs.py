"""`unreconciled_deferred_abandon_of_sizing` opens only the markers in the marker dir and lists no run dir."""

from __future__ import annotations

import json
import os
from pathlib import Path

from coordinator_core.ops.dispatch_emit import minted_run

SIZING = "state/sizings/2026-12-01-scan.yaml"
MARKED = "warp-2026-12-01-scan-20261201T235959-aaaaaa"


def _repo(tmp_path: Path, unmarked: int) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    for i in range(unmarked):
        (tmp_path / "state" / "warp" / f"warp-2026-12-01-scan-20261201T0000{i:02d}-bbbbbb").mkdir(parents=True)
    (tmp_path / "state" / "warp" / MARKED).mkdir(parents=True)
    home = minted_run._deferred_dir(tmp_path)
    home.mkdir(parents=True)
    (home / f"{MARKED}.json").write_text(
        json.dumps({"run_id": MARKED, "witness": "live-workflow", "sizing_rel": SIZING}), encoding="utf-8"
    )
    return tmp_path


def test_only_the_marked_run_is_read_and_it_still_blocks(tmp_path, monkeypatch):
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


def test_no_marker_dir_answers_none_without_listing_the_run_root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    for i in range(5):
        (tmp_path / "state" / "warp" / f"warp-2026-12-01-scan-20261201T0000{i:02d}-bbbbbb").mkdir(parents=True)
    listed: list = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p=".": listed.append(str(p)) or real(p))
    assert minted_run.unreconciled_deferred_abandon_of_sizing(tmp_path, SIZING) is None
    assert not any("state" in p and "warp" in p for p in listed)


def test_a_missing_record_root_answers_none(tmp_path):
    assert not os.path.exists(tmp_path / "state" / "warp")
    assert minted_run.unreconciled_deferred_abandon_of_sizing(tmp_path, SIZING) is None
