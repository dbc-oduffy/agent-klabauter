"""Pins the sha-keyed `_needs_copy`: an unchanged second sync reads no bytes, a changed file is still copied."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

_COORDINATOR_LIB = Path(__file__).resolve().parents[2]
if str(_COORDINATOR_LIB) not in sys.path:
    sys.path.insert(0, str(_COORDINATOR_LIB))

from percolate import publish_sync  # noqa: E402


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class _NoIgnore:
    def matches(self, _rel: str) -> bool:
        return False


@pytest.fixture(autouse=True)
def _cache_dir(tmp_path, monkeypatch):
    cache = tmp_path / "durable-cache"
    monkeypatch.setattr(publish_sync, "_sha_cache_dir", lambda: cache)
    publish_sync.reset_full_compares()
    return cache


def _tree(root: Path, files: "dict[str, bytes]") -> "dict[str, str]":
    shas = {}
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        shas[rel] = _blob_sha(data)
    return shas


def _sync(src, dst, shas, dest_id="dest-A", **kw):
    return publish_sync.sync_mirror(
        src, dst, _NoIgnore(), False, src_blob_shas=shas, dest_cache_id=dest_id, **kw
    )


def test_second_sync_over_unchanged_tree_reads_no_bytes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"top.txt": b"hello", "plug/a.txt": b"alpha", "plug/sub/b.txt": b"bravo"})
    _tree(dst, {"top.txt": b"hello", "plug/a.txt": b"alpha", "plug/sub/b.txt": b"bravo"})
    _sync(src, dst, shas)
    first = publish_sync.FULL_COMPARES
    assert first == 3  # cold cache: byte-compares, then records
    publish_sync.reset_full_compares()
    synced, removed = _sync(src, dst, shas)
    assert (synced, removed) == (0, 0)
    assert publish_sync.FULL_COMPARES == 0


def test_copy_then_unchanged_sync_reads_no_bytes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    assert _sync(src, dst, shas)[0] == 1
    assert (dst / "plug/a.txt").read_bytes() == b"alpha"
    assert _sync(src, dst, shas)[0] == 0
    assert publish_sync.FULL_COMPARES == 0


def test_cache_survives_a_fresh_staging_root(tmp_path):
    src = tmp_path / "src"
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    stage1 = tmp_path / "stage1"
    stage1.mkdir()
    _sync(src, stage1, shas)
    publish_sync.reset_full_compares()
    # Hardlink-seeded staging root: same inode and mtime carry over.
    stage2 = tmp_path / "stage2"
    (stage2 / "plug").mkdir(parents=True)
    os.link(stage1 / "plug/a.txt", stage2 / "plug/a.txt")
    assert _sync(src, stage2, shas)[0] == 0
    assert publish_sync.FULL_COMPARES == 0


def test_size_change_copies(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _sync(src, dst, shas)
    shas = _tree(src, {"plug/a.txt": b"alpha-longer"})
    assert _sync(src, dst, shas)[0] == 1
    assert (dst / "plug/a.txt").read_bytes() == b"alpha-longer"


def test_same_size_content_change_copies(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _sync(src, dst, shas)
    publish_sync.reset_full_compares()
    shas = _tree(src, {"plug/a.txt": b"bravo"})
    assert _sync(src, dst, shas)[0] == 1
    assert (dst / "plug/a.txt").read_bytes() == b"bravo"
    assert publish_sync.FULL_COMPARES == 0  # decided by the sha, no byte read


def test_dest_edited_in_place_is_detected_via_stat(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _sync(src, dst, shas)
    target = dst / "plug/a.txt"
    target.write_bytes(b"ALPHA")
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    assert _sync(src, dst, shas)[0] == 1
    assert target.read_bytes() == b"alpha"


@pytest.mark.parametrize("junk", [b"{not json", b'{"v": 1, "entries": 7}', b'{"v": 99, "entries": {}}', b""])
def test_corrupt_cache_falls_back_to_byte_compare(tmp_path, _cache_dir, junk):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _tree(dst, {"plug/a.txt": b"alpha"})
    _sync(src, dst, shas)
    (cache_file,) = list(_cache_dir.glob("*.json"))
    cache_file.write_bytes(junk)
    publish_sync.reset_full_compares()
    assert _sync(src, dst, shas)[0] == 0
    assert publish_sync.FULL_COMPARES == 1


def test_corrupt_cache_never_masks_a_difference(tmp_path, _cache_dir):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _tree(dst, {"plug/a.txt": b"bravo"})
    _sync(src, dst, shas)
    for f in _cache_dir.glob("*.json"):
        f.write_bytes(b"\x00garbage")
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    (dst / "plug/a.txt").write_bytes(b"bravo")
    assert _sync(src, dst, shas)[0] == 1
    assert (dst / "plug/a.txt").read_bytes() == b"alpha"


def test_missing_sha_falls_back_to_byte_compare(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    _tree(src, {"plug/a.txt": b"alpha"})
    _tree(dst, {"plug/a.txt": b"alpha"})
    _sync(src, dst, {})
    assert publish_sync.FULL_COMPARES == 1
    publish_sync.reset_full_compares()
    _sync(src, dst, {})
    assert publish_sync.FULL_COMPARES == 1  # nothing recorded without a sha


def test_no_shas_argument_keeps_todays_byte_compare(tmp_path, _cache_dir):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    _tree(src, {"plug/a.txt": b"alpha"})
    _tree(dst, {"plug/a.txt": b"alpha"})
    publish_sync.sync_mirror(src, dst, _NoIgnore(), False)
    publish_sync.sync_mirror(src, dst, _NoIgnore(), False)
    assert publish_sync.FULL_COMPARES == 2
    assert not _cache_dir.exists()


def test_dry_run_persists_nothing(tmp_path, _cache_dir):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _tree(dst, {"plug/a.txt": b"alpha"})
    publish_sync.sync_mirror(src, dst, _NoIgnore(), True, src_blob_shas=shas, dest_cache_id="x")
    assert not _cache_dir.exists()


def test_custom_copier_records_nothing_after_copy(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})

    def rewriting_copier(s, d, dry):
        if not dry:
            d.write_bytes(b"ALPHA")

    _sync(src, dst, shas, copy_file=rewriting_copier)
    publish_sync.reset_full_compares()
    assert _sync(src, dst, shas, copy_file=rewriting_copier)[0] == 1
    assert publish_sync.FULL_COMPARES == 1


def test_flat_mirror_second_sync_reads_no_bytes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"a.txt": b"alpha", "b.txt": b"bravo"})
    kw = dict(src_blob_shas=shas, dest_cache_id="flat")
    assert publish_sync.sync_flat_mirror(src, dst, _NoIgnore(), False, **kw)[0] == 2
    assert publish_sync.sync_flat_mirror(src, dst, _NoIgnore(), False, **kw)[0] == 0
    assert publish_sync.FULL_COMPARES == 0
    shas = _tree(src, {"a.txt": b"ALPHA"})
    kw = dict(src_blob_shas={**shas, "b.txt": _blob_sha(b"bravo")}, dest_cache_id="flat")
    assert publish_sync.sync_flat_mirror(src, dst, _NoIgnore(), False, **kw)[0] == 1


def test_only_paths_second_sync_reads_no_bytes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    kw = dict(src_blob_shas=shas, dest_cache_id="only", only_paths=["plug/a.txt"])
    assert publish_sync.sync_mirror(src, dst, _NoIgnore(), False, **kw)[0] == 1
    assert publish_sync.sync_mirror(src, dst, _NoIgnore(), False, **kw)[0] == 0
    assert publish_sync.FULL_COMPARES == 0


def test_cache_unreadable_dir_degrades_to_in_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(publish_sync, "_sha_cache_dir", lambda: None)
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    shas = _tree(src, {"plug/a.txt": b"alpha"})
    _tree(dst, {"plug/a.txt": b"alpha"})
    assert _sync(src, dst, shas)[0] == 0
