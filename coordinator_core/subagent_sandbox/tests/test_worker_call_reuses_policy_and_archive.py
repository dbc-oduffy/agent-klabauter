"""A worker's shell call reuses the parsed policy and the archive listing, and never a stale one."""

from __future__ import annotations

import os

import pytest
import yaml

from coordinator_core.subagent_sandbox import engine

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _cold(monkeypatch):
    monkeypatch.setattr(engine, "_PARSED_POLICY", None)
    monkeypatch.setattr(engine, "_ARCHIVED_SESSION_DIRS", {})


def test_policy_is_parsed_once_per_text_and_an_edit_is_seen(tmp_path, monkeypatch):
    parses = []
    real = yaml.safe_load
    monkeypatch.setattr(yaml, "safe_load", lambda raw: parses.append(1) or real(raw))
    path = tmp_path / "policy.yaml"
    path.write_text("report_sidecar: [a]\n", encoding="utf-8")
    stamp = path.stat()
    assert engine.load_policy(str(path)).report_sidecar == {"a"}
    assert engine.load_policy(str(path)).report_sidecar == {"a"}
    assert len(parses) == 1
    path.write_text("report_sidecar: [b]\n", encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert engine.load_policy(str(path)).report_sidecar == {"b"}


def test_a_callers_change_to_one_policy_does_not_reach_the_next(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("report_sidecar: [a]\nbash_policy:\n  t: {allow: [x]}\n", encoding="utf-8")
    first = engine.load_policy(str(path))
    first.report_sidecar.add("z")
    first.bash_policy.pop("t")
    second = engine.load_policy(str(path))
    assert second.report_sidecar == {"a"} and "t" in second.bash_policy


def test_malformed_policy_is_empty_and_the_repair_is_seen(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("[unclosed", encoding="utf-8")
    assert engine.load_policy(str(path)).is_empty
    path.write_text("report_sidecar: [a]\n", encoding="utf-8")
    assert engine.load_policy(str(path)).report_sidecar == {"a"}


def _archive(base, name, rows="x\n"):
    folder = base / ".archive" / name
    folder.mkdir(parents=True)
    if rows is not None:
        (folder / "dispatched-agents.txt").write_text(rows, encoding="utf-8")
    return folder


def test_archive_is_listed_once_until_it_changes(tmp_path, monkeypatch):
    first = _archive(tmp_path, f"{SID}-2026-12-01")
    _archive(tmp_path, "99999999-2222-3333-4444-555555555555-2026-12-01")
    listings = []
    real = os.listdir
    monkeypatch.setattr(engine.os, "listdir", lambda p: listings.append(1) or real(p))
    want = [first / "dispatched-agents.txt"]
    assert engine._dispatch_files_for_session(tmp_path, SID) == want
    assert engine._dispatch_files_for_session(tmp_path, SID) == want
    assert len(listings) == 1
    archive = tmp_path / ".archive"
    before = archive.stat().st_mtime_ns
    second = _archive(tmp_path, f"{SID}-2026-12-02")
    if archive.stat().st_mtime_ns == before:
        os.utime(archive, ns=(before + 10**9, before + 10**9))
    assert engine._dispatch_files_for_session(tmp_path, SID) == want + [second / "dispatched-agents.txt"]


def test_rows_written_into_an_already_listed_folder_are_found(tmp_path):
    folder = _archive(tmp_path, f"{SID}-2026-12-01", rows=None)
    assert engine._dispatch_files_for_session(tmp_path, SID) == []
    (folder / "dispatched-agents.txt").write_text("x\n", encoding="utf-8")
    assert engine._dispatch_files_for_session(tmp_path, SID) == [folder / "dispatched-agents.txt"]


def test_no_archive_means_the_live_file_alone(tmp_path):
    live = tmp_path / SID / "dispatched-agents.txt"
    live.parent.mkdir()
    live.write_text("x\n", encoding="utf-8")
    assert engine._dispatch_files_for_session(tmp_path, SID) == [live]
