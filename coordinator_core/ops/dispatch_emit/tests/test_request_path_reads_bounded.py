"""Request-path reads in the halted-withheld index stop at the read deadline."""
from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
from pathlib import Path
import pytest


class _Clock:
    """Advances `step` per reading; expiry is deterministic."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def _seed_index(tmp_path, n: int = 3) -> None:
    index = tmp_path / idx.INDEX_DIR
    index.mkdir(parents=True)
    (index / idx.SENTINEL).write_bytes(b"")
    for i in range(n):
        (index / f"run{i}.json").write_text(json.dumps({"paths": [f"p{i}"], "at_ns": 1}), encoding="utf-8")


def test_entries_read_every_file_when_healthy(tmp_path: Path) -> None:
    _seed_index(tmp_path)
    assert sorted(idx.entries(tmp_path)) == ["run0", "run1", "run2"]


def test_entries_stop_parsing_once_the_deadline_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_index(tmp_path)
    parsed: list = []
    real = idx._parse_file

    def slow(file):
        parsed.append(file)
        return real(file)

    monkeypatch.setattr(idx, "_parse_file", slow)
    monkeypatch.setattr(idx, "_clock", _Clock(idx.READ_DEADLINE_SECS * 0.6))
    got = idx.entries(tmp_path)
    assert len(parsed) < 3
    assert len(got) == len(parsed)


def test_run_ids_stop_at_the_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_index(tmp_path)
    monkeypatch.setattr(idx, "_clock", _Clock(idx.READ_DEADLINE_SECS * 10))
    assert idx.run_ids(tmp_path) == []
