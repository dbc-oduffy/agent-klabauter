"""The legacy token listing skips records older than one TTL: their tokens are expired, and reading
each one through its own bounded thread cost every landing and hook ~2s CPU over ~300 dead files."""
import json
import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import run_token
from pathlib import Path


def test_legacy_listing_keeps_only_records_inside_the_ttl(tmp_path: Path) -> None:
    fresh, stale = tmp_path / "fresh.json", tmp_path / "stale.json"
    fresh.write_text("{}", encoding="utf-8")
    stale.write_text("{}", encoding="utf-8")
    old = time.time() - run_token.TTL_SECONDS - 60
    os.utime(stale, (old, old))
    (tmp_path / "note.txt").write_text("", encoding="utf-8")

    assert run_token._bounded_glob(tmp_path, 1000.0) == [fresh]


def test_missing_legacy_dir_lists_nothing(tmp_path: Path) -> None:
    assert run_token._bounded_glob(tmp_path / "absent", 1000.0) == []


def test_reap_deletes_expired_files_and_keeps_fresh_ones(tmp_path: Path) -> None:
    fresh, stale = tmp_path / "fresh.json", tmp_path / "stale.json"
    fresh.write_text("{}", encoding="utf-8")
    stale.write_text("{}", encoding="utf-8")
    old = time.time() - run_token.TTL_SECONDS - 60
    os.utime(stale, (old, old))

    assert run_token._bounded_glob(tmp_path, 1000.0, reap=True) == [fresh]
    assert not stale.exists() and fresh.exists()


def test_expired_legacy_files_are_reaped_at_reconcile_and_not_by_later_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import run_pointers

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    run_pointers._reconciled.clear()
    run_pointers._cache.clear()
    (tmp_path / ".git").mkdir()
    legacy = tmp_path / ".git" / run_token._DIR
    legacy.mkdir()
    old = time.time() - run_token.TTL_SECONDS - 60
    stale, fresh = legacy / "stale.json", legacy / "fresh.json"
    for path in (stale, fresh):
        path.write_text(json.dumps({"run_id": path.stem, "minted_at": time.time()}), encoding="utf-8")
    os.utime(stale, (old, old))
    assert [r["run_id"] for r in run_token.live_records(tmp_path)] == ["fresh"]
    assert not stale.exists()
    late = legacy / "late.json"
    late.write_text(json.dumps({"run_id": "late", "minted_at": time.time()}), encoding="utf-8")
    os.utime(late, (old, old))
    assert [r["run_id"] for r in run_token.live_records(tmp_path)] == ["fresh"]
    assert late.exists()  # a later read lists nothing, so it reaps nothing


def test_without_reap_an_expired_file_stays(tmp_path: Path) -> None:
    stale = tmp_path / "stale.json"
    stale.write_text("{}", encoding="utf-8")
    old = time.time() - run_token.TTL_SECONDS - 60
    os.utime(stale, (old, old))

    assert run_token._bounded_glob(tmp_path, 1000.0) == []
    assert stale.exists()
