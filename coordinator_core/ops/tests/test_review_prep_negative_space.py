"""review.prep with run_id reports negative space: declared paths the run never touched, beside undeclared edits."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-own"
RUN = "ask-20261201T000000-6dcfe1"
TOUCHED = "a/one.py"
UNTOUCHED = "a/two.py"
ENTRIES = 200_000


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


@pytest.fixture(autouse=True)
def _own_session_claims(monkeypatch):
    stub_own_write_claims(monkeypatch, SESSION)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    for rel, text in (
        (TOUCHED, "x = 0\n"),
        (UNTOUCHED, "y = 0\n"),
        ("docs/plans/p.md", "---\nplan_id: pln-test-1\n---\n\n# p\n"),
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    aged = time.time() - 3600
    os.utime(tmp_path / UNTOUCHED, (aged, aged))
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    (record / "manifest.json").write_text(json.dumps({"review_declared_paths": [TOUCHED, UNTOUCHED]}), encoding="utf-8")
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": SESSION,
        },
        repo,
    )


def _record_touch(repo: Path, rel: str) -> None:
    from coordinator_core.session import core, touch_record

    sink = touch_record.sink_path(Path(core.sessions_dir(str(repo))) / SESSION)
    touch_record.append_event(
        sink, session_id=SESSION, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, kind=touch_record.KIND_WRITE
    )


def _do_work(repo: Path) -> None:
    (repo / TOUCHED).write_text("x = 1\n", encoding="utf-8")
    _record_touch(repo, TOUCHED)


def test_reply_lists_a_declared_path_the_run_never_touched(repo):
    snap.write_snapshot(repo, record_dir(repo, RUN))
    _do_work(repo)
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["negative_space"] == [UNTOUCHED]
    assert reply["undeclared_edits"] == []


def test_a_touched_declared_path_is_absent_from_negative_space(repo):
    snap.write_snapshot(repo, record_dir(repo, RUN))
    _do_work(repo)
    (repo / UNTOUCHED).write_text("y = 1\n", encoding="utf-8")
    _record_touch(repo, UNTOUCHED)
    assert _prep(repo)["negative_space"] == []


def test_a_recorded_touch_counts_even_when_the_file_mtime_predates_the_stage(repo):
    snap.write_snapshot(repo, record_dir(repo, RUN))
    _do_work(repo)
    _record_touch(repo, UNTOUCHED)
    assert rp.negative_space_for_run(repo, RUN, [TOUCHED, UNTOUCHED], SESSION) == []


def test_no_snapshot_reports_no_negative_space(repo):
    _do_work(repo)
    assert _prep(repo)["negative_space"] == []


def test_negative_space_rides_beside_undeclared_edits(repo):
    stray = "wikisrc/stray.txt"
    (repo / stray).parent.mkdir(parents=True)
    (repo / stray).write_text("stray v1\n" * 40, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "stray")
    snap.write_snapshot(repo, record_dir(repo, RUN))
    _do_work(repo)
    (repo / stray).write_text("stray v2\n", encoding="utf-8")
    _record_touch(repo, stray)
    reply = _prep(repo)
    assert reply["undeclared_edits"] == [stray]
    assert reply["negative_space"] == [UNTOUCHED]


def _write_index(repo: Path, names, size: int = 2, mtime: int = 1_700_000_000) -> None:
    out = [b"DIRC", struct.pack(">II", 2, len(names))]
    for name in names:
        raw = name.encode()
        fixed = struct.pack(">IIIIIIIII", mtime, 0, mtime, 0, 0, 0, 0o100644, 0, 0) + struct.pack(">I", size)
        fixed += b"\x11" * 20 + struct.pack(">H", min(len(raw), 0xFFF))
        body = fixed + raw + b"\x00"
        out.append(body + b"\x00" * ((8 - len(body) % 8) % 8))
    (repo / ".git" / "index").write_bytes(b"".join(out) + b"\x00" * 20)


def test_negative_space_on_a_200k_entry_index_stats_only_the_declared_paths(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _write_index(tmp_path, sorted(f"src/d{i // 500:04d}/f{i % 500:03d}.py" for i in range(ENTRIES)))
    declared = ["src/d0001/f001.py", "src/d0100/f499.py", "src/d0200/f000.py"]
    for rel in declared:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n", encoding="utf-8")
    aged = 1_700_000_000
    os.utime(tmp_path / declared[0], (aged, aged))
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    assert snap.write_snapshot(tmp_path, record) is not None
    future = time.time_ns() + 5_000_000_000
    os.utime(tmp_path / declared[1], ns=(future, future))
    monkeypatch.setattr(rp, "run_touched_paths", lambda *a, **k: [declared[2]])

    def no_full_parse(*a, **k):
        raise AssertionError("negative space must not parse the whole index")

    monkeypatch.setattr("coordinator_core.git.git_index.parse_index_identity", no_full_parse)
    stats = []
    real_stat = os.stat

    def counting(path, *a, **k):
        stats.append(str(path))
        return real_stat(path, *a, **k)

    monkeypatch.setattr(snap.os, "stat", counting)
    started = time.process_time()
    try:
        found = rp.negative_space_for_run(tmp_path, RUN, declared, SESSION)
    finally:
        monkeypatch.setattr(snap.os, "stat", real_stat)
    elapsed = time.process_time() - started
    assert found == [declared[0]]
    assert len([s for s in stats if s.startswith(str(tmp_path / "src"))]) <= len(declared)
    assert elapsed < 0.5


def test_undeclared_edits_on_a_200k_entry_index_stays_under_budget(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _write_index(tmp_path, sorted(f"src/d{i // 500:04d}/f{i % 500:03d}.py" for i in range(ENTRIES)))
    declared = ["src/d0001/f001.py"]
    stray = "src/d0100/f499.py"
    for rel in (*declared, stray):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n", encoding="utf-8")
        os.utime(tmp_path / rel, (1_700_000_000, 1_700_000_000))
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    assert snap.write_snapshot(tmp_path, record) is not None
    future = time.time_ns() + 5_000_000_000
    for rel in (*declared, stray):
        (tmp_path / rel).write_text("changed\n" * 3, encoding="utf-8")
        os.utime(tmp_path / rel, ns=(future, future))
    monkeypatch.setattr(rp, "run_touched_paths", lambda *a, **k: [stray])
    monkeypatch.setattr(rp, "_without_foreign_claimed", lambda _root, found, *a, **k: list(found))
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.run_write_set._without_peer_held", lambda _root, found, *a, **k: list(found)
    )

    def no_full_parse(*a, **k):
        raise AssertionError("undeclared edits must not parse the whole index")

    monkeypatch.setattr("coordinator_core.git.git_index.parse_index_identity", no_full_parse)
    started = time.process_time()
    found = rp.undeclared_edits_for_run(tmp_path, RUN, declared, SESSION)
    elapsed = time.process_time() - started
    assert found == [stray]
    assert elapsed < 0.5
