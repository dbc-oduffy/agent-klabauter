"""run_id_for answers inside the bounded-io deadline when the run directory stalls."""

from __future__ import annotations

import os
import threading
import time

import pytest

from coordinator_core.ops.dispatch_emit import research_emit

PREFIX = "r-research-"
DIGEST = "abc123"
NOW = "20261130T120000"
BUDGET_SECS = 1.5


def _script(base, name, mtime):
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}{research_emit.SCRIPT_SUFFIX}"
    path.write_text("x")
    os.utime(path, (mtime, mtime))
    return path


def test_reuses_newest_unused_script_for_the_digest(tmp_path):
    base = tmp_path / "runs"
    _script(base, f"{PREFIX}20261101T000000-{DIGEST}", 1000)
    _script(base, f"{PREFIX}20261102T000000-{DIGEST}", 2000)
    _script(base, f"{PREFIX}20261103T000000-other1", 3000)
    assert research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW) == f"{PREFIX}20261102T000000-{DIGEST}"


def test_absent_directory_mints_fresh_id(tmp_path):
    assert research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW) == f"{PREFIX}{NOW}-{DIGEST}"


def test_used_script_is_skipped_for_a_fresh_id(tmp_path):
    base = tmp_path / "runs"
    used = f"{PREFIX}20261101T000000-{DIGEST}"
    _script(base, used, 1000)
    (base / used).mkdir()
    (base / used / research_emit.SUBMISSION_FILE).write_text("{}")
    assert research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW) == f"{PREFIX}{NOW}-{DIGEST}"


@pytest.mark.deliberate_wall_clock(reason="the listing stands still; the deadline must end it")
def test_stalled_listing_returns_fresh_id_inside_deadline(tmp_path, monkeypatch):
    base = tmp_path / "runs"
    base.mkdir()
    release = threading.Event()
    real = os.scandir

    def stalling(path="."):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == os.fspath(base):
            release.wait(30)
        return real(path)

    monkeypatch.setattr(research_emit.os, "scandir", stalling)
    try:
        t0 = time.monotonic()
        run_id = research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW)
        elapsed = time.monotonic() - t0
    finally:
        release.set()
    assert elapsed < BUDGET_SECS
    assert run_id.startswith(f"{PREFIX}{NOW}") and run_id.endswith(f"-{DIGEST}")
    assert run_id != f"{PREFIX}{NOW}-{DIGEST}"


@pytest.mark.deliberate_wall_clock(reason="the lookup stands still; the deadline must end it")
def test_stalled_run_id_used_returns_inside_deadline(tmp_path, monkeypatch):
    base = tmp_path / "runs"
    _script(base, f"{PREFIX}20261101T000000-{DIGEST}", 1000)
    release = threading.Event()

    def stalling(root, base_dir, run_id):
        release.wait(30)
        return False

    monkeypatch.setattr(research_emit, "_run_id_used", stalling)
    try:
        t0 = time.monotonic()
        run_id = research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW)
        elapsed = time.monotonic() - t0
    finally:
        release.set()
    assert elapsed < BUDGET_SECS
    assert run_id != f"{PREFIX}20261101T000000-{DIGEST}"
    assert run_id.endswith(f"-{DIGEST}")


def test_two_stalled_calls_mint_distinct_ids(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(research_emit, "_run_id_used", lambda *a: release.wait(30) or False)
    monkeypatch.setattr(research_emit.time, "time_ns", lambda: 1_700_000_000_000_000_000)
    (tmp_path / "runs").mkdir()
    _script(tmp_path / "runs", f"{PREFIX}20261101T000000-{DIGEST}", 1000)
    try:
        first = research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW)
        second = research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW)
    finally:
        release.set()
    assert first != second
    for minted in (first, second):
        assert minted.startswith(f"{PREFIX}{NOW}") and minted.endswith(f"-{DIGEST}")


def _state(root, run_id, *names):
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    for name in names:
        (d / name).write_text("{}")


def _assert_old_bytes_kept_and_fresh_minted(tmp_path, old_id, *state_files):
    base = tmp_path / "runs"
    script = _script(base, old_id, 1000)
    before = script.read_bytes()
    _state(tmp_path, old_id, *state_files)
    assert not (base / old_id).exists()
    run_id = research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW)
    assert run_id == f"{PREFIX}{NOW}-{DIGEST}"
    assert run_id != old_id
    assert script.read_bytes() == before
    assert not (base / old_id).exists()


def test_state_only_fire_intake_marks_run_used(tmp_path):
    _assert_old_bytes_kept_and_fresh_minted(tmp_path, f"{PREFIX}20261101T000000-{DIGEST}", "fire-intake.json")


def test_state_only_halted_marks_run_used(tmp_path):
    _assert_old_bytes_kept_and_fresh_minted(tmp_path, f"{PREFIX}20261101T000000-{DIGEST}", "halted.json")


def test_state_only_run_stage_marks_run_used(tmp_path):
    _assert_old_bytes_kept_and_fresh_minted(tmp_path, f"{PREFIX}20261101T000000-{DIGEST}", "run-stage.json")


def test_archived_011519_shape_fire_intake_and_halted_no_scratch_dir(tmp_path):
    _assert_old_bytes_kept_and_fresh_minted(
        tmp_path, f"{PREFIX}20261222T011519-{DIGEST}", "fire-intake.json", "halted.json"
    )


def test_state_dir_without_marker_files_leaves_run_reusable(tmp_path):
    old = f"{PREFIX}20261101T000000-{DIGEST}"
    _script(tmp_path / "runs", old, 1000)
    _state(tmp_path, old, "unrelated.json")
    assert research_emit.run_id_for(tmp_path, "runs", PREFIX, DIGEST, NOW) == old
