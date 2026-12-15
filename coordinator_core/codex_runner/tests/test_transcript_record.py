"""transcript_record: per-host transcript path resolution and the run index writer."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from coordinator_core.codex_runner import transcript_record as tr


def _rows(artifact_dir):
    return [json.loads(x) for x in tr.index_path(artifact_dir).read_text(encoding="utf-8").splitlines()]


def _leg(tmp_path, name="scout-A"):
    d = tmp_path / "agents" / name
    d.mkdir(parents=True)
    return d


@pytest.mark.parametrize("backend", ["codex", "grok", "muse", "mistral", "claude-headless"])
def test_stdout_leg_row_records_absolute_path(tmp_path, monkeypatch, backend):
    d = _leg(tmp_path)
    (d / "stdout.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    relative_dir = d.relative_to(tmp_path)
    t = tr.host_transcript_path(backend, relative_dir)
    assert t == relative_dir / "stdout.jsonl"
    tr.record(relative_dir, backend=backend, label="Inventory for A", transcript=t, chunk_key="A")
    assert tr.index_path(d) == tmp_path / "agents" / tr.INDEX_NAME
    assert _rows(d) == [{"chunk_label": "Inventory for A", "chunk_key": "A", "host": backend,
                         "backend": backend, "transcript_path": str(d / "stdout.jsonl"), "exists": True}]


def test_missing_file_exists_false(tmp_path):
    d = _leg(tmp_path)
    t = tr.host_transcript_path("grok", d)
    tr.record(d, backend="grok", label="scout:B", transcript=t, chunk_key="B")
    row = _rows(d)[0]
    assert row["exists"] is False and row["transcript_path"] == str(t)
    assert row["host"] == "grok" and row["chunk_key"] == "B"


def test_agy_uses_native_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "agy"))
    d = _leg(tmp_path)
    native = tmp_path / "agy" / "brain" / "conv1" / ".system_generated" / "logs" / "transcript.jsonl"
    native.parent.mkdir(parents=True)
    native.write_text("{}\n", encoding="utf-8")
    t = tr.host_transcript_path("agy", d, "conv1")
    assert t == native
    tr.record(d, backend="agy", label="scout:C", transcript=t)
    assert _rows(d)[0]["exists"] is True
    assert tr.host_transcript_path("agy", d) is None
    assert tr.host_transcript_path("unknown", d) is None


def test_none_transcript_recorded_and_rows_append(tmp_path):
    d = _leg(tmp_path)
    tr.record(d, backend="agy", label="scout:A", transcript=None, chunk_key="A")
    tr.record(d, backend="agy", label="retry", transcript=d / "stdout.jsonl", chunk_key="A")
    tr.record(d, backend="codex", label="scout:A", transcript=None)
    rows = _rows(d)
    assert [r["chunk_label"] for r in rows] == ["scout:A", "retry", "scout:A"]
    assert [r["chunk_key"] for r in rows] == ["A", "A", None]
    assert rows[0]["transcript_path"] is None and rows[0]["exists"] is False
    assert rows[0]["host"] == "agy"


def test_concurrent_legs_append_complete_rows(tmp_path):
    legs = [_leg(tmp_path, f"scout-{i}") for i in range(8)]
    start = Barrier(len(legs))
    labels = {d.name: f"Inventory for {d.name}\n" + "é" * 2000 for d in legs}

    def complete(d: Path) -> None:
        start.wait(timeout=5)
        tr.record(d, backend="codex", label=labels[d.name], transcript=None, chunk_key=d.name)

    with ThreadPoolExecutor(max_workers=len(legs)) as pool:
        list(pool.map(complete, legs))

    rows = _rows(legs[0])
    assert len(rows) == len(legs)
    assert {r["chunk_key"]: r["chunk_label"] for r in rows} == labels


def test_oserror_writes_error_file_and_does_not_raise(tmp_path):
    d = _leg(tmp_path)
    tr.index_path(d).mkdir()  # a directory where the index file belongs
    tr.record(d, backend="codex", label="scout:A", transcript=None)
    assert "Error:" in (d / tr.ERROR_NAME).read_text(encoding="utf-8")


def test_unconfirmed_append_writes_error_file_and_does_not_raise(tmp_path, monkeypatch):
    d = _leg(tmp_path)
    monkeypatch.setattr(tr, "append_line", lambda path, line: False)
    tr.record(d, backend="codex", label="scout:A", transcript=None, chunk_key="A")
    assert "completion unconfirmed" in (d / tr.ERROR_NAME).read_text(encoding="utf-8")
