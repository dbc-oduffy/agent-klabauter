"""head_red_ids reads only clean-tree suite-run records at exactly the current HEAD."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from coordinator_core.ops.dispatch_emit.retest_head_baseline import head_red_ids

SHA = "a" * 40
OTHER = "b" * 40
X = "tests/test_a.py::test_x"


def _repo(tmp_path: Path, sha: str | None = SHA) -> Path:
    (tmp_path / ".git").mkdir()
    if sha:
        (tmp_path / ".git" / "HEAD").write_text(sha + "\n", encoding="utf-8")
    return tmp_path


def _slot(root: Path, collection: str, slot: str, **fields) -> None:
    d = root / ".coordinator-local" / "suite-runs" / collection
    d.mkdir(parents=True, exist_ok=True)
    rec = {"head_sha": SHA, "dirty_paths": [], "failed_ids": [X]}
    rec.update(fields)
    rec = {k: v for k, v in rec.items() if v is not ...}
    (d / f"{slot}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_hit_returns_id_and_sha(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current")
    assert head_red_ids(root, [X, "tests/other.py::t"]) == ({X}, SHA, True)


def test_previous_and_main_slots_count(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "previous")
    _slot(root, "full", "main", failed_ids=["tests/m.py::t"])
    assert head_red_ids(root, [X, "tests/m.py::t"]) == ({X, "tests/m.py::t"}, SHA, True)


def test_sha_mismatch_not_credited(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current", head_sha=OTHER)
    assert head_red_ids(root, [X]) == (set(), SHA, False)


def test_dirty_paths_not_credited(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current", dirty_paths=["a.py"])
    assert head_red_ids(root, [X]) == (set(), SHA, False)


def test_missing_dirty_paths_key_is_unknown_not_clean(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current", dirty_paths=...)
    assert head_red_ids(root, [X]) == (set(), SHA, False)


def test_a_clean_head_slot_not_listing_the_id_is_measured_green(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current")
    assert head_red_ids(root, ["tests/other.py::t"]) == (set(), SHA, True)


def test_missing_dir_returns_head_with_no_reds(tmp_path):
    root = _repo(tmp_path)
    assert head_red_ids(root, [X]) == (set(), SHA, False)


def test_unreadable_head(tmp_path):
    root = _repo(tmp_path, sha=None)
    _slot(root, "fast", "current")
    assert head_red_ids(root, [X]) == (set(), None, False)


def test_corrupt_json_skipped_other_slot_still_read(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current")
    (root / ".coordinator-local" / "suite-runs" / "fast" / "current.json").write_text("{nope", encoding="utf-8")
    _slot(root, "fast", "previous")
    assert head_red_ids(root, [X]) == ({X}, SHA, True)


def test_bad_collection_name_skipped(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "Bad Name", "current")
    assert head_red_ids(root, [X]) == (set(), SHA, False)


def test_ids_normalised_both_sides(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current", failed_ids=["./tests\\test_a.py::test_x"])
    assert head_red_ids(root, ["./tests/test_a.py::test_x"]) == ({X}, SHA, True)
    assert head_red_ids(root, ["tests\\test_a.py::test_x"]) == ({X}, SHA, True)


def test_null_failed_ids_ok(tmp_path):
    root = _repo(tmp_path)
    _slot(root, "fast", "current", failed_ids=None)
    assert head_red_ids(root, [X]) == (set(), SHA, True)


def test_no_spawn_and_within_process_time_budget(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _slot(root, "fast", "current")

    def boom(*_a, **_k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    start = time.process_time()
    assert head_red_ids(root, [X]) == ({X}, SHA, True)
    assert time.process_time() - start < 0.5
