"""The per-tool-call hook path re-reads a record only when it changed.

Each store here grows with the fleet (session files, run-output declarations, archived sessions), so one
read per record per tool call is a cost every session pays for every other session's leftovers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.bash_guards import guard_em_post_fire_shell_write as guard
from coordinator_core.group_em import session_registry
from coordinator_core.session import core


def _row(directory: Path, sid: str, pid: int) -> Path:
    path = directory / f"{sid}.json"
    path.write_text(json.dumps({"sessionId": sid, "pid": pid}), encoding="utf-8")
    return path


def _counted(monkeypatch: pytest.MonkeyPatch, owner, name: str) -> list:
    calls: list = []
    real = getattr(owner, name)

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, counting)
    return calls


def test_session_rows_parse_only_the_file_that_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(5):
        _row(tmp_path, f"s{i}", 100 + i)
    parsed = _counted(monkeypatch, session_registry, "parse_row")
    first = session_registry.read_rows(tmp_path)
    assert len(first) == 5 and len(parsed) == 5
    assert session_registry.read_rows(tmp_path) == first
    assert len(parsed) == 5

    _row(tmp_path, "s3", 99999)
    (tmp_path / "s0.json").unlink()
    rows = {r.session_id: r.pid for r in session_registry.read_rows(tmp_path)}
    assert rows == {"s1": 101, "s2": 102, "s3": 99999, "s4": 104}
    assert len(parsed) == 6


def test_a_same_size_rewrite_of_a_session_file_is_read(tmp_path: Path) -> None:
    path = _row(tmp_path, "s1", 111)
    session_registry.read_rows(tmp_path)
    _row(tmp_path, "s1", 222)
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000))
    assert [r.pid for r in session_registry.read_rows(tmp_path)] == [222]


def test_an_unparseable_session_file_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "half.json").write_text('{"sessionId": "ha', encoding="utf-8")
    parsed = _counted(monkeypatch, session_registry, "parse_row")
    assert session_registry.read_rows(tmp_path) == [] == session_registry.read_rows(tmp_path)
    assert len(parsed) == 2


def test_a_declared_output_root_is_opened_once_and_a_new_or_expired_one_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "registry"
    monkeypatch.setattr(applicability, "registry_dir", lambda: home)
    monkeypatch.setattr(applicability, "_DECLARED_ROOTS", {})
    for i in range(4):
        applicability.declare_run_output_root(f"run-{i}", str(tmp_path / f"out{i}"))
    loads = _counted(monkeypatch, applicability.json, "load")
    under = applicability.target_is_under_declared_run_output_root
    assert under(str(tmp_path / "out2" / "a.md")) and not under(str(tmp_path / "elsewhere.md"))
    assert len(loads) == 4

    expired = applicability.run_output_roots_dir() / "run-2.json"
    os.utime(expired, (1, 1))
    assert not under(str(tmp_path / "out2" / "a.md"))
    declared = applicability.declare_run_output_root("run-9", str(tmp_path / "out9"))
    assert declared.is_file() and under(str(tmp_path / "out9" / "a.md"))
    assert len(loads) == 5


def test_the_session_archive_is_listed_once_until_it_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / ".archive"
    for name in ("abc-2026-08-29", "abc-2026-08-30", "abcd-2026-08-31", "_agents-abc-2026-08-31"):
        (archive / name).mkdir(parents=True)
    monkeypatch.setattr(core, "sessions_dir", lambda cwd=None: str(tmp_path))
    listings = _counted(monkeypatch, core.os, "listdir")
    assert core.archived_session_dir("abc") == str(archive / "abc-2026-08-30")
    assert core.archived_session_dir("abcd") == str(archive / "abcd-2026-08-31")
    assert core.archived_session_dir("nobody") is None
    assert len(listings) == 1

    (archive / "abc-2026-09-01").mkdir()
    stamp = archive.stat().st_mtime_ns + 1_000_000
    os.utime(archive, ns=(stamp, stamp))
    assert core.archived_session_dir("abc") == str(archive / "abc-2026-09-01")
    assert len(listings) == 2


def test_one_bash_guard_call_holds_one_listing_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    seen: list = []
    monkeypatch.setattr(guard, "_prefire_check", lambda *a: seen.append(warp_live._LISTING_SCOPE.get()))
    monkeypatch.setattr(guard, "_check", lambda *a: seen.append(warp_live._LISTING_SCOPE.get()))
    guard.check("git status", "sess-1", "/tmp", {"session_id": "sess-1"})
    assert len(seen) == 2 and seen[0] is not None and seen[0] is seen[1]
    assert warp_live._LISTING_SCOPE.get() is None
