"""stage_dirt_snapshot reuses one parsed index view per index identity and stats directories in parallel."""

from __future__ import annotations

import os
import struct
import time
from pathlib import Path

import pytest

from coordinator_core.git import git_index
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap

ENTRIES = 200_000
PER_DIR = 500


def _write_index(repo: Path, names, size: int = 0, mtime: int = 1_700_000_000) -> None:
    out = [b"DIRC", struct.pack(">II", 2, len(names))]
    for name in names:
        raw = name.encode()
        fixed = struct.pack(">IIIIIIIII", mtime, 0, mtime, 0, 0, 0, 0o100644, 0, 0) + struct.pack(">I", size)
        fixed += b"\x11" * 20 + struct.pack(">H", min(len(raw), 0xFFF))
        body = fixed + raw + b"\x00"
        out.append(body + b"\x00" * ((8 - len(body) % 8) % 8))
    index = repo / ".git" / "index"
    index.write_bytes(b"".join(out) + b"\x00" * 20)
    settled = time.time_ns() - 10_000_000_000
    os.utime(index, ns=(settled, settled))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _names(count: int):
    return sorted(f"src/d{i // PER_DIR:04d}/f{i % PER_DIR:03d}.py" for i in range(count))


def test_second_call_on_a_200k_entry_index_does_not_reparse(repo, monkeypatch) -> None:
    _write_index(repo, _names(ENTRIES))
    parses = []
    real = git_index.parse_index_identity

    def counting(*a, **k):
        parses.append(1)
        return real(*a, **k)

    monkeypatch.setattr(git_index, "parse_index_identity", counting)
    first, by_dir = snap._index_view(repo)
    assert len(first) == ENTRIES and len(by_dir) == ENTRIES // PER_DIR
    again, _ = snap._index_view(repo)
    assert again is first and len(parses) == 1


def test_undeclared_edits_on_a_200k_entry_index_costs_the_touched_count_under_budget(
    repo, monkeypatch, tmp_path
) -> None:
    names = _names(ENTRIES)
    _write_index(repo, names, size=2)
    touched = ["src/d0007/f001.py", "src/d0007/f002.py", "src/d0100/f499.py", "src/d0399/f000.py"]
    for rel in touched:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n", encoding="utf-8")
    bystander = repo / "src" / "d0007" / "f003.py"
    bystander.write_text("never touched by the run\n", encoding="utf-8")
    record = tmp_path / "rec"
    record.mkdir()
    assert snap.write_snapshot(repo, record) is not None
    old_dir = 1_700_000_000
    os.utime(repo / "src" / "d0007", (old_dir, old_dir))
    future = time.time_ns() + 5_000_000_000
    for rel in touched:
        (repo / rel).write_text("rewritten in place\n", encoding="utf-8")
        os.utime(repo / rel, ns=(future, future))
    os.utime(repo / "src" / "d0007", (old_dir, old_dir))
    os.utime(bystander, ns=(future, future))
    stats = []
    real_stat = os.stat

    def counting(path, *a, **k):
        stats.append(str(path))
        return real_stat(path, *a, **k)

    def no_full_parse(*a, **k):
        raise AssertionError("the touched path must not parse the whole index")

    monkeypatch.setattr(git_index, "parse_index_identity", no_full_parse)
    monkeypatch.setattr(snap.os, "stat", counting)
    found = snap.undeclared_edits(repo, record, ["src/d0100/f499.py"], touched=touched)
    monkeypatch.setattr(snap.os, "stat", real_stat)
    assert found == ["src/d0007/f001.py", "src/d0007/f002.py", "src/d0399/f000.py"]
    src_stats = [s for s in stats if s.startswith(str(repo / "src"))]
    assert len(src_stats) <= len(touched) and str(bystander) not in src_stats


def test_touched_path_stat_count_is_the_same_on_a_small_and_a_200k_index(repo, tmp_path, monkeypatch) -> None:
    def measure(count: int) -> int:
        _write_index(repo, _names(count), size=2)
        rel = "src/d0000/f001.py"
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n", encoding="utf-8")
        record = tmp_path / f"rec{count}"
        record.mkdir()
        snap.write_snapshot(repo, record)
        (repo / rel).write_text("changed\n", encoding="utf-8")
        os.utime(repo / rel, ns=(time.time_ns() + 5_000_000_000,) * 2)
        stats = []
        real_stat = os.stat

        def counting(path, *a, **k):
            stats.append(str(path))
            return real_stat(path, *a, **k)

        monkeypatch.setattr(git_index, "parse_index_identity", _no_full_parse)
        monkeypatch.setattr(snap.os, "stat", counting)
        try:
            assert snap.undeclared_edits(repo, record, [], touched=[rel]) == [rel]
        finally:
            monkeypatch.setattr(snap.os, "stat", real_stat)
        return len([s for s in stats if s.startswith(str(repo / "src"))])

    small, large = measure(1_000), measure(ENTRIES)
    assert large == small


def _no_full_parse(*a, **k):
    raise AssertionError("the touched path must not parse the whole index")


def test_an_untouched_dirty_file_is_not_examined_when_touched_is_given(repo, tmp_path) -> None:
    _write_index(repo, ["src/a/f.py", "src/a/g.py"], size=2)
    (repo / "src" / "a").mkdir(parents=True)
    record = tmp_path / "rec"
    record.mkdir()
    snap.write_snapshot(repo, record)
    for n in ("f.py", "g.py"):
        (repo / "src" / "a" / n).write_text("changed bytes\n", encoding="utf-8")
    assert snap.undeclared_edits(repo, record, [], touched=["src/a/g.py", "src/a/untracked.py"]) == ["src/a/g.py"]
    assert snap.undeclared_edits(repo, record, []) == ["src/a/f.py", "src/a/g.py"]
    assert snap.undeclared_edits(repo, record, ["src/a"], touched=["src/a/g.py"]) == []


def test_locate_identities_matches_the_full_parse_and_ignores_lookalike_suffixes(repo) -> None:
    names = sorted(["a/b.py", "b.py", "x/a/b.py", "src/long_name.py", "z.py"])
    _write_index(repo, names, size=7)
    full = git_index.parse_index_identity(repo)
    got = git_index.locate_identities(repo, ["b.py", "a/b.py", "nope.py", "x/a/b.py"])
    assert got == {p: full[p] for p in ("b.py", "a/b.py", "x/a/b.py")}
    assert git_index.locate_identities(repo, []) == {}


def test_locate_identities_ignores_needle_bytes_inside_another_entrys_sha(repo) -> None:
    raw = b"q.py"
    fixed = struct.pack(">IIIIIIIII", 1, 0, 1, 0, 0, 0, 0o100644, 0, 0) + struct.pack(">I", 3)
    fixed += b"\x11" * 8 + raw + b"\x00" + b"\x22" * 7 + struct.pack(">H", 9)
    body = fixed + b"other.txt\x00"
    body += b"\x00" * ((8 - len(body) % 8) % 8)
    (repo / ".git" / "index").write_bytes(b"DIRC" + struct.pack(">II", 2, 1) + body + b"\x00" * 20)
    assert git_index.locate_identities(repo, ["q.py"]) == {}
    assert set(git_index.locate_identities(repo, ["other.txt"])) == {"other.txt"}


def test_a_rewritten_index_is_reparsed(repo) -> None:
    _write_index(repo, _names(10))
    before, _ = snap._index_view(repo)
    _write_index(repo, _names(12))
    after, _ = snap._index_view(repo)
    assert len(before) == 10 and len(after) == 12


def test_parallel_and_serial_stat_scans_agree(repo, monkeypatch) -> None:
    names = _names(60)
    for name in names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    _write_index(repo, names, size=2)
    old = 1_700_000_000
    for name in names[:5]:
        os.utime(repo / name, (old, old))
    serial = snap._stat_dirty(repo)
    monkeypatch.setattr(snap, "_PARALLEL_FLOOR", 1)
    monkeypatch.setattr(snap, "_STAT_WORKERS", 4)
    parallel = snap._stat_dirty(repo)
    assert set(serial[0]) == set(parallel[0]) and set(serial[0]) == set(names[5:])
    assert serial[1] is parallel[1]


def test_parallel_scan_with_only_non_product_entries_returns_empty(repo, monkeypatch) -> None:
    _write_index(repo, sorted(f"state/x{i}.json" for i in range(5)))
    monkeypatch.setattr(snap, "_PARALLEL_FLOOR", 1)
    dirty, entries = snap._stat_dirty(repo)
    assert dirty == {} and len(entries) == 5


def test_negative_space_is_declared_minus_touched(repo, tmp_path) -> None:
    names = ["src/a/old.py", "src/a/new.py", "src/a/gone.py"]
    _write_index(repo, sorted(names + ["src/a/deleted.py"]), size=2)
    (repo / "src" / "a").mkdir(parents=True)
    for n in ("old.py", "new.py"):
        (repo / "src" / "a" / n).write_text("x\n", encoding="utf-8")
    old = 1_700_000_000
    os.utime(repo / "src" / "a" / "old.py", (old, old))
    record = tmp_path / "rec"
    record.mkdir()
    assert snap.write_snapshot(repo, record) is not None
    future = time.time_ns() + 5_000_000_000
    os.utime(repo / "src" / "a" / "new.py", ns=(future, future))
    declared = ["src/a/old.py", "src/a/new.py", "src/a/never.py", "src/a/deleted.py", "src/a"]
    assert snap.negative_space(repo, record, declared) == ["src/a/never.py", "src/a/old.py"]
    assert snap.negative_space(repo, tmp_path / "nosnap", declared) == []


def test_the_default_scan_sees_an_in_place_rewrite_under_an_unmodified_directory(repo, tmp_path) -> None:
    _write_index(repo, ["src/a/f.py"], size=2)
    (repo / "src" / "a").mkdir(parents=True)
    (repo / "src" / "a" / "f.py").write_text("changed bytes\n", encoding="utf-8")
    old = 1_700_000_000
    os.utime(repo / "src" / "a", (old, old))
    assert set(snap._stat_dirty(repo)[0]) == {"src/a/f.py"}


def test_negative_space_sees_an_in_place_rewrite_under_an_unmodified_directory(repo, tmp_path) -> None:
    _write_index(repo, ["src/a/f.py", "src/a/g.py"], size=2)
    (repo / "src" / "a").mkdir(parents=True)
    for n in ("f.py", "g.py"):
        (repo / "src" / "a" / n).write_text("x\n", encoding="utf-8")
    old = 1_700_000_000
    os.utime(repo / "src" / "a" / "g.py", (old, old))
    record = tmp_path / "rec"
    record.mkdir()
    assert snap.write_snapshot(repo, record) is not None
    marker = snap.read_snapshot(record)
    os.utime(repo / "src" / "a", ns=(marker - 10**9, marker - 10**9))
    (repo / "src" / "a" / "f.py").write_text("rewritten\n", encoding="utf-8")
    os.utime(repo / "src" / "a", ns=(marker - 10**9, marker - 10**9))
    assert snap.negative_space(repo, record, ["src/a/f.py", "src/a/g.py"]) == ["src/a/g.py"]


def test_undeclared_edits_for_run_on_a_200k_entry_index_stats_only_the_touched_and_declared_paths(
    repo, monkeypatch
) -> None:
    from coordinator_core.ops import review_prep as rp
    from coordinator_core.ops.dispatch_emit import run_write_set
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_id = "ask-20261201T000000-6dcfe1"
    _write_index(repo, _names(ENTRIES), size=2)
    touched = ["src/d0007/f001.py", "src/d0100/f499.py", "src/d0399/f000.py"]
    declared = ["src/d0100/f499.py"]
    for rel in touched:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n", encoding="utf-8")
    bystander = repo / "src" / "d0007" / "f003.py"
    bystander.write_text("dirty, never touched by the run\n", encoding="utf-8")
    record = record_dir(repo, run_id)
    record.mkdir(parents=True, exist_ok=True)
    assert snap.write_snapshot(repo, record) is not None
    future = time.time_ns() + 5_000_000_000
    os.utime(repo / "src" / "d0007", (1_700_000_000, 1_700_000_000))
    for rel in (*touched, "src/d0007/f003.py"):
        (repo / rel).write_text("rewritten in place\n", encoding="utf-8")
        os.utime(repo / rel, ns=(future, future))
    os.utime(repo / "src" / "d0007", (1_700_000_000, 1_700_000_000))
    monkeypatch.setattr(rp, "run_touched_paths", lambda *a, **k: list(touched))
    monkeypatch.setattr(rp, "_without_foreign_claimed", lambda root, found, sid, rid: list(found))
    monkeypatch.setattr(run_write_set, "_without_peer_held", lambda root, found, sid, rid: list(found))
    monkeypatch.setattr(git_index, "parse_index_identity", _no_full_parse)
    monkeypatch.setattr(snap, "_stat_dirty", _no_full_parse)
    stats = []
    real_stat = os.stat

    def counting(path, *a, **k):
        stats.append(str(path))
        return real_stat(path, *a, **k)

    monkeypatch.setattr(snap.os, "stat", counting)
    started = time.process_time()
    found = rp.undeclared_edits_for_run(repo, run_id, declared, "sess-own")
    elapsed = time.process_time() - started
    monkeypatch.setattr(snap.os, "stat", real_stat)
    assert found == ["src/d0007/f001.py", "src/d0399/f000.py"]
    src_stats = [s for s in stats if s.startswith(str(repo / "src"))]
    assert str(bystander) not in src_stats
    assert len(src_stats) <= len(touched) + len(declared) + 3
    assert elapsed < 0.5


def test_locate_identities_refuses_an_unmerged_match(repo) -> None:
    raw = b"c.py"
    fixed = struct.pack(">IIIIIIIII", 1, 0, 1, 0, 0, 0, 0o100644, 0, 0) + struct.pack(">I", 3)
    fixed += b"\x11" * 20 + struct.pack(">H", (2 << 12) | len(raw))
    body = fixed + raw + b"\x00"
    body += b"\x00" * ((8 - len(body) % 8) % 8)
    (repo / ".git" / "index").write_bytes(b"DIRC" + struct.pack(">II", 2, 1) + body + b"\x00" * 20)
    with pytest.raises(git_index.IndexParseError):
        git_index.locate_identities(repo, ["c.py"])


def test_run_touched_paths_reads_real_sinks_of_realistic_size_under_budget(repo, tmp_path, monkeypatch) -> None:
    from coordinator_core.ops import review_prep as rp
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.session import core, touch_record

    hub = tmp_path / "hub"
    own, agent_id = "sess-own", "agent-1"
    (hub / own).mkdir(parents=True)
    (hub / own / "dispatched-agents.txt").write_text(f"{agent_id}\tcoordinator:executor\n", encoding="utf-8")
    now = time.time()
    marker_ns = int((now - 60) * 1e9)
    rows = 5_000

    def events(session: str, agent, prefix: str, kind: str):
        return [
            {"session_id": session, "agent_id": agent, "verb": touch_record.VERB_TOUCH,
             "path": f"src/{prefix}{i // 100:03d}/f{i % 100:03d}.py", "timestamp": now - 30 + i / rows, "kind": kind}
            for i in range(rows)
        ]

    sink = touch_record.sink_path(hub / own)
    touch_record.append_events(sink, events(own, None, "w", touch_record.KIND_WRITE))
    touch_record.append_events(sink, events(own, None, "r", touch_record.KIND_READ))
    agent_sink = touch_record.sink_path(hub / ".agents" / agent_id)
    touch_record.append_events(agent_sink, events(own, agent_id, "a", touch_record.KIND_WRITE))
    monkeypatch.setattr(core, "sessions_dir", lambda *a, **k: str(hub))
    monkeypatch.setattr(land_run, "_firing_sessions", lambda *a, **k: {own})
    monkeypatch.setattr(land_run, "_prior_pass_sessions", lambda *a, **k: set())
    started = time.process_time()
    found = rp.run_touched_paths(repo, "ask-20261201T000000-6dcfe1", own, marker_ns)
    elapsed = time.process_time() - started
    assert len(found) == 2 * rows
    assert "src/w000/f000.py" in found and "src/a000/f000.py" in found
    assert not any(p.startswith("src/r") for p in found)
    assert elapsed < 1.0
