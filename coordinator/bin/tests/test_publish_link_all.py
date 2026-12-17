"""`_link_all` fills the union with hard links on a small pool, one parent mkdir each, copying only what cannot link."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.complete]

_BIN_DIR = str(Path(__file__).resolve().parent.parent)
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

import publish  # noqa: E402


def _staged(root: Path, n: int) -> list[tuple[Path, Path]]:
    pairs = []
    for i in range(n):
        src = root / "stage" / f"d{i % 5}" / f"f{i}.txt"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text(f"body {i}\n", encoding="utf-8")
        pairs.append((src, root / "union" / f"d{i % 5}" / "sub" / f"f{i}.txt"))
    return pairs


def test_every_file_lands_in_the_union_with_its_bytes_and_a_deep_parent_is_made_once(tmp_path, monkeypatch):
    pairs = _staged(tmp_path, 200)
    made: list[Path] = []
    real_mkdir = Path.mkdir

    def counting_mkdir(self, *a, **k):
        made.append(self)
        return real_mkdir(self, *a, **k)

    monkeypatch.setattr(Path, "mkdir", counting_mkdir)
    publish._link_all(pairs)
    monkeypatch.undo()
    assert all(d.read_text(encoding="utf-8") == s.read_text(encoding="utf-8") for s, d in pairs)
    leaves = [p for p in made if p.name == "sub"]
    assert len(set(leaves)) == 5 and len(leaves) <= 10  # a missing parent retries once; one call per file would be 200


def test_a_link_failure_copies_the_rest_and_an_existing_destination_is_overwritten(tmp_path, monkeypatch):
    pairs = _staged(tmp_path, 100)
    pairs[0][1].parent.mkdir(parents=True)
    pairs[0][1].write_text("stale", encoding="utf-8")
    calls = []

    def no_links(src, dst):
        calls.append(dst)
        raise OSError("cross-device link")

    monkeypatch.setattr(os, "link", no_links)
    assert publish._link_all(pairs) == 100
    assert pairs[0][1].read_text(encoding="utf-8") == "body 0\n"
    assert len(calls) <= publish._LINK_WORKERS  # the first failures stop further link attempts
    assert not any(os.path.samefile(s, d) for s, d in pairs)


def test_files_that_can_link_share_the_staged_inode(tmp_path):
    pairs = _staged(tmp_path, 100)
    assert publish._link_all(pairs) == 0
    assert all(os.path.samefile(s, d) for s, d in pairs)
