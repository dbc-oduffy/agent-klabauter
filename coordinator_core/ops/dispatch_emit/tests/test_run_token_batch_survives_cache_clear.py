"""A full record cache clearing in the middle of a batch read never makes a live token look absent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token


@pytest.fixture
def tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    monkeypatch.setattr(run_token, "_RECORD_CACHE", {})
    monkeypatch.setattr(run_token, "_RECORD_CACHE_MAX", 2)
    paths = []
    for name in ("a", "b", "c"):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({"run_id": name}), encoding="utf-8")
        paths.append(path)
    for path in paths[1:]:
        assert run_token.read_cached(path)
    return paths


def test_named_reads_keep_every_record(tokens: list[Path]) -> None:
    assert [r and r["run_id"] for r in run_token._read_cached_many(tokens)] == ["a", "b", "c"]


def test_a_directory_scan_keeps_every_record(tokens: list[Path]) -> None:
    records, failed = run_token._scan_signed(tokens[0].parent)
    assert [stem for stem, _sig, _record in records] == ["a", "b", "c"]
    assert failed is False
