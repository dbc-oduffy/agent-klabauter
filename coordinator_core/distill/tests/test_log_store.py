"""Contracts of coordinator_core.distill.log_store, the shared distillation-log reader."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.distill import log_store
from coordinator_core.distill._common import NO_RUN_MARKER, parse_distillation_log


def _row(run_id: str, path: str) -> str:
    return f"## Run {run_id}\n- {path} -> SKIP, fate (run: {run_id})\n"


def _log(tmp_path: Path) -> Path:
    return tmp_path / "distillation-log.md"


def _shard(log: Path, name: str, text: str) -> Path:
    directory = log_store.shard_dir(log)
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def test_shard_dir_and_names(tmp_path):
    assert log_store.shard_dir(_log(tmp_path)) == tmp_path / "distillation-log"
    assert log_store.shard_name("2026-12", 1) == "2026-12.md"
    assert log_store.shard_name("2026-12", 2) == "2026-12-02.md"
    assert log_store.parse_shard_name("2026-12.md") == ("2026-12", 1)
    assert log_store.parse_shard_name("2026-12-10.md") == ("2026-12", 10)
    for name in ("notes.md", "2026-13.md", "2026-12-01.md", "2026-12-002.md", "2026-12 (1).md", "2026-12.md\n"):
        assert log_store.parse_shard_name(name) is None


@pytest.mark.parametrize("name", ["2026-12 (conflicted copy).md", "2026-12.sync-conflict.md", "stray.md", "2026-13.md"])
def test_a_file_that_is_no_shard_adds_no_rows(tmp_path, name):
    log = _log(tmp_path)
    _shard(log, "2026-12.md", _row("r1", "current.md"))
    before = log_store.log_signature(log)
    _shard(log, name, _row("r0", "stale.md"))
    assert [r.path for r in parse_distillation_log(log_store.read_log_text(log))] == ["current.md"]
    assert log_store.log_signature(log) == before


def test_rows_before_a_shards_first_header_belong_to_no_run(tmp_path):
    log = _log(tmp_path)
    log.write_text(_row("r0", "old.md"), encoding="utf-8")
    _shard(log, "2026-12.md", "\n- headless.md -> DISTILLED, fate (run: r9)\n" + _row("r1", "owned.md"))
    rows = parse_distillation_log(log_store.read_log_text(log))
    assert [(r.run_id, r.path) for r in rows] == [("r0", "old.md"), ("r1", "owned.md")]


def test_a_log_of_headers_only_gains_no_marker(tmp_path):
    log = _log(tmp_path)
    log.write_text("## Run r0\n", encoding="utf-8")
    _shard(log, "2026-12.md", "\n## Run r1\n")
    assert NO_RUN_MARKER not in log_store.read_log_text(log)


def test_absent_log(tmp_path):
    log = _log(tmp_path)
    assert log_store.log_files(log) == []
    assert log_store.read_log_text(log) is None
    assert log_store.log_signature(log) == []


def test_order_is_old_file_then_month_and_number(tmp_path):
    log = _log(tmp_path)
    log.write_text(_row("r0", "a"), encoding="utf-8")
    for name in ("2027-01.md", "2026-12-10.md", "2026-12-02.md", "2026-12.md"):
        _shard(log, name, _row(name, "p"))
    _shard(log, "ignored.txt", "x")
    assert [p.name for p in log_store.log_files(log)] == [
        "distillation-log.md",
        "2026-12.md",
        "2026-12-02.md",
        "2026-12-10.md",
        "2027-01.md",
    ]


def test_read_concatenates_all_rows_and_shards_alone(tmp_path):
    log = _log(tmp_path)
    _shard(log, "2026-12.md", _row("r1", "only/shard.md"))
    assert [r.path for r in parse_distillation_log(log_store.read_log_text(log))] == ["only/shard.md"]
    log.write_text(_row("r0", "old.md").rstrip("\n"), encoding="utf-8")
    assert [r.path for r in parse_distillation_log(log_store.read_log_text(log))] == [
        "old.md",
        "only/shard.md",
    ]


def test_undecodable_shard_raises_unless_errors_replace(tmp_path):
    log = _log(tmp_path)
    _shard(log, "2026-12.md", "").write_bytes(b"\xff\xfe")
    with pytest.raises(UnicodeDecodeError):
        log_store.read_log_text(log)
    assert log_store.read_log_text(log, errors="replace")


def test_vanished_shard_raises_plain_oserror(tmp_path, monkeypatch):
    log = _log(tmp_path)
    ghost = log_store.shard_dir(log) / "2026-12.md"
    monkeypatch.setattr(log_store, "log_files", lambda _p: [ghost])
    for call in (log_store.read_log_text, log_store.log_signature):
        with pytest.raises(OSError) as caught:
            call(log)
        assert not isinstance(caught.value, FileNotFoundError)


def test_listing_error_other_than_missing_propagates(tmp_path):
    log = _log(tmp_path)
    log_store.shard_dir(log).write_text("a file, not a directory", encoding="utf-8")
    with pytest.raises(OSError):
        log_store.log_files(log)


def test_signature_shape_and_change_on_new_shard(tmp_path):
    log = _log(tmp_path)
    log.write_text("abc", encoding="utf-8")
    first = log_store.log_signature(log)
    assert json.loads(json.dumps(first)) == first
    assert first == [os.stat(log).st_mtime_ns, 3, [[log.name, os.stat(log).st_mtime_ns, 3]]]
    _shard(log, "2026-12.md", "de")
    second = log_store.log_signature(log)
    assert second != first
    assert second[1] == 5


@pytest.mark.parametrize(
    "rel,expected",
    [
        ("state/distillation-log.md", True),
        ("state/distillation-log/2026-12.md", True),
        ("state/distillation-log/stray.md", False),
        ("state\\distillation-log\\2026-12-02.md", True),
        ("state/distillation-log/sub/2026-12.md", False),
        ("state/distillation-log/notes.txt", False),
        ("state/other.md", False),
        ("docs/distillation-log.md", False),
    ],
)
def test_is_log_path(rel, expected):
    assert log_store.is_log_path(rel) is expected


def test_path_constants():
    assert log_store.CANONICAL_LOG_RELPATH == "state/distillation-log.md"
    assert log_store.shard_dir(Path(log_store.CANONICAL_LOG_RELPATH)).as_posix() == log_store.SHARD_DIR_RELPATH
