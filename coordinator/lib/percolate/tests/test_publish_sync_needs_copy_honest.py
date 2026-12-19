
from __future__ import annotations

import sys
import time
from pathlib import Path

_COORDINATOR_LIB = Path(__file__).resolve().parents[2]
if str(_COORDINATOR_LIB) not in sys.path:
    sys.path.insert(0, str(_COORDINATOR_LIB))

from percolate import publish_sync  # noqa: E402


def test_needs_copy_false_when_bytes_identical_despite_newer_src_mtime(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    dst.write_text("payload", encoding="utf-8")
    time.sleep(0.05)
    src.write_text("payload", encoding="utf-8")
    assert src.stat().st_mtime >= dst.stat().st_mtime
    assert publish_sync._needs_copy(src, dst) is False


def test_needs_copy_true_when_bytes_differ(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    dst.write_text("old", encoding="utf-8")
    src.write_text("new", encoding="utf-8")
    assert publish_sync._needs_copy(src, dst) is True


def test_needs_copy_true_when_dst_missing(tmp_path):
    src = tmp_path / "src.txt"
    src.write_text("payload", encoding="utf-8")
    assert publish_sync._needs_copy(src, tmp_path / "absent.txt") is True


def test_needs_copy_false_for_identical_zero_byte_files(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("", encoding="utf-8")
    dst.write_text("", encoding="utf-8")
    assert publish_sync._needs_copy(src, dst) is False


def test_needs_copy_with_sha_miss_byte_compares_then_hits(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("payload", encoding="utf-8")
    dst.write_text("payload", encoding="utf-8")
    cache = publish_sync.DestShaCache(None)
    publish_sync.reset_full_compares()
    assert publish_sync._needs_copy(src, dst, "sha-1", cache, "r") is False
    assert publish_sync.FULL_COMPARES == 1
    assert publish_sync._needs_copy(src, dst, "sha-1", cache, "r") is False
    assert publish_sync.FULL_COMPARES == 1


def test_needs_copy_with_cached_different_sha_copies_without_reading(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("aaaa", encoding="utf-8")
    dst.write_text("bbbb", encoding="utf-8")
    cache = publish_sync.DestShaCache(None)
    cache.record("r", dst.stat(), "sha-old")
    publish_sync.reset_full_compares()
    assert publish_sync._needs_copy(src, dst, "sha-new", cache, "r") is True
    assert publish_sync.FULL_COMPARES == 0


def test_needs_copy_without_sha_ignores_the_cache(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("aaaa", encoding="utf-8")
    dst.write_text("bbbb", encoding="utf-8")
    cache = publish_sync.DestShaCache(None)
    cache.record("r", dst.stat(), "sha-x")
    assert publish_sync._needs_copy(src, dst, None, cache, "r") is True
