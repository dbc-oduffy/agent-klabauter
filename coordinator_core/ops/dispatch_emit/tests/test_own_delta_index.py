"""own_delta_index append/read: round-trip, torn tail as absent, missing file flagged unread."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import own_delta_index as odi
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "runX"
SHA = "a" * 40


def test_missing_file_reads_as_empty_unread(tmp_path: Path) -> None:
    index = odi.read(tmp_path / "nope")
    assert index.unread is True
    assert index.entries_by_path == {}
    assert index.state == odi.STATE_UNREAD


@pytest.mark.parametrize("kind", odi.KINDS)
def test_append_then_read_round_trips_path_kind_blob(tmp_path: Path, kind: str) -> None:
    rdir = record_dir(tmp_path, RUN)
    assert odi.append(rdir, [odi.Entry("a\\b.py", kind, SHA, "writer", 12.5)]) is True
    assert (rdir / "own-delta-index.jsonl").is_file()

    index = odi.read(rdir)

    assert index.unread is False
    assert index.state == odi.STATE_READ
    (entry,) = index.entries_by_path["a/b.py"]
    assert (entry.path, entry.kind, entry.blob, entry.source, entry.at) == ("a/b.py", kind, SHA, "writer", 12.5)


def test_entries_keep_append_order_per_path(tmp_path: Path) -> None:
    odi.append(tmp_path, [odi.Entry("p", "declared"), odi.Entry("q", "written", SHA)])
    odi.append(tmp_path, [odi.Entry("p", "deleted")])

    index = odi.read(tmp_path)

    assert [e.kind for e in index.entries_by_path["p"]] == ["declared", "deleted"]
    assert index.entries_by_path["p"][1].blob is None
    assert list(index.entries_by_path) == ["p", "q"]


def test_torn_last_line_reads_as_absent_and_next_append_survives(tmp_path: Path) -> None:
    odi.append(tmp_path, [odi.Entry("a", "written", SHA)])
    path = odi.index_path(tmp_path)
    with open(path, "ab") as handle:
        handle.write(b'{"path":"b","kind":"writ')

    torn = odi.read(tmp_path)
    assert set(torn.entries_by_path) == {"a"}
    assert torn.unread is False

    odi.append(tmp_path, [odi.Entry("c", "recorded", SHA)])
    after = odi.read(tmp_path)
    assert set(after.entries_by_path) == {"a", "c"}


def test_garbage_and_unknown_kind_lines_are_skipped(tmp_path: Path) -> None:
    odi.index_path(tmp_path).write_bytes(
        b'not json\n[1]\n{"path":"x","kind":"bogus"}\n{"path":"","kind":"written"}\n'
        b'{"path":"ok","kind":"adopted","blob":null}\n\xff\xfe\n'
    )

    index = odi.read(tmp_path)

    assert list(index.entries_by_path) == ["ok"]


def test_file_with_no_valid_entry_is_empty_but_read(tmp_path: Path) -> None:
    odi.index_path(tmp_path).write_bytes(b"junk\n")

    index = odi.read(tmp_path)

    assert index.state == odi.STATE_EMPTY
    assert index.unread is False


def test_bad_entry_raises_before_any_write(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        odi.append(tmp_path, [odi.Entry("ok", "written"), odi.Entry("bad", "nonsense")])
    assert not odi.index_path(tmp_path).exists()
    with pytest.raises(ValueError):
        odi.append(tmp_path, [odi.Entry("", "written")])


def test_append_failure_is_advisory(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")

    assert odi.append(blocker / "sub", [odi.Entry("a", "written")]) is False


def test_empty_append_writes_nothing(tmp_path: Path) -> None:
    assert odi.append(tmp_path, []) is True
    assert not odi.index_path(tmp_path).exists()


def _append_many(rdir: str, tag: str, count: int) -> None:
    for i in range(count):
        assert odi.append(Path(rdir), [odi.Entry(f"{tag}/{i}.py", "written", SHA, tag, 1.0)]) is True


def test_concurrent_processes_lose_no_line_on_one_file(tmp_path: Path) -> None:
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_append_many, args=(str(tmp_path), f"w{k}", 25)) for k in range(4)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=120)
        assert proc.exitcode == 0

    index = odi.read(tmp_path)

    assert sum(len(v) for v in index.entries_by_path.values()) == 100
    assert len([ln for ln in odi.index_path(tmp_path).read_bytes().split(b"\n") if ln]) == 100


def test_peers_never_raises_and_names_nothing_for_an_unknown_root(tmp_path: Path) -> None:
    assert odi.peers(tmp_path / "absent", RUN, ["a"]) == {}
    assert odi.live_named(tmp_path / "absent", RUN, ["a"]) == {}
    assert odi.live_holders(tmp_path / "absent", RUN, ["a"]) == {}


def test_seed_document_merges_with_appended_lines_and_is_read_not_unread(tmp_path: Path) -> None:
    assert odi.write_seed(tmp_path, "sig1", [odi.Entry(path="a.py", kind="declared")], ["write prints"]) is True
    assert odi.append(tmp_path, [odi.Entry(path="b.py", kind="written", blob="abc")]) is True

    index = odi.read(tmp_path)

    assert not index.unread and index.seed_sig == "sig1" and index.unread_sources == ("write prints",)
    assert index.paths() == ["a.py", "b.py"] and index.paths("written") == ["b.py"]


def test_a_dir_with_neither_seed_nor_index_reads_unread(tmp_path: Path) -> None:
    assert odi.read(tmp_path).unread


def _seed_run(root: Path, run_id: str, *, resumed_from: str = "", adopted: dict | None = None) -> Path:
    import json

    home = record_dir(root, run_id)
    home.mkdir(parents=True, exist_ok=True)
    run: dict = {}
    if resumed_from:
        run["resumed_from"] = resumed_from
    if adopted:
        run["adopted_draft"] = adopted
    (home / "run.json").write_text(json.dumps(run), encoding="utf-8")
    return home


def _full_run(root: Path, run_id: str, **kw) -> Path:
    import json

    from coordinator_core.ops.dispatch_emit import in_run_widen, own_edit_journal

    home = _seed_run(root, run_id, **kw)
    (home / "write_prints.json").write_text(json.dumps({"p.py": SHA, "gone.py": None}), encoding="utf-8")
    own_edit_journal.append(home, "j.py", "write", "", "hello\n")
    own_edit_journal.append(home, "k.py", "edit", "a", "b")
    in_run_widen.record_widen(home, "r1", "w.py")
    return home


def _kinds(entries: list) -> list:
    return sorted((e.path, e.kind) for e in entries)


def test_write_time_entries_reads_prints_journal_widen_and_adopted(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import kept_work

    _full_run(tmp_path, RUN, adopted={"ad.py": SHA})

    entries, unread = odi.write_time_entries(tmp_path, RUN)

    assert unread == []
    assert _kinds(entries) == [
        ("ad.py", "adopted"), ("gone.py", "deleted"), ("j.py", "written"), ("k.py", "written"),
        ("p.py", "written"), ("w.py", "widened"),
    ]
    blobs = {e.path: e.blob for e in entries}
    assert blobs["p.py"] == SHA and blobs["ad.py"] == SHA and blobs["k.py"] is None and blobs["w.py"] is None
    assert blobs["j.py"] == kept_work.blob_sha(b"hello\n")


def test_write_time_entries_opens_no_blob_and_spawns_no_git(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from coordinator_core.git import call_io_scope

    _full_run(tmp_path, RUN, adopted={"ad.py": SHA})

    def boom(*a, **k):
        raise AssertionError("write_time_entries must not spawn or read a blob")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(call_io_scope, "read_bytes", boom)

    entries, unread = odi.write_time_entries(tmp_path, RUN)

    assert entries and unread == []


def test_write_time_entries_walks_the_resumed_from_chain_oldest_first(tmp_path: Path) -> None:
    import json

    _full_run(tmp_path, "old")
    (record_dir(tmp_path, "old") / "write_prints.json").write_text(json.dumps({"p.py": "b" * 40}), encoding="utf-8")
    _full_run(tmp_path, RUN, resumed_from="old")

    entries, unread = odi.write_time_entries(tmp_path, RUN)

    assert unread == []
    prints = [e.blob for e in entries if e.path == "p.py"]
    assert prints == ["b" * 40, SHA]


def test_write_time_entries_flags_missing_and_torn_sources_without_raising(tmp_path: Path) -> None:
    home = _seed_run(tmp_path, RUN)
    (home / "own-edits.jsonl").write_bytes(b'{"path":"a","kind":"write","old":"","new":"x","replace_all":false}\n{"pa')

    entries, unread = odi.write_time_entries(tmp_path, RUN)

    assert [e.path for e in entries] == ["a"]
    assert sorted(unread) == [f"{RUN}:own-edits.jsonl", f"{RUN}:widened-paths.jsonl", f"{RUN}:write_prints.json"]


def test_write_time_entries_unknown_run_is_all_unread(tmp_path: Path) -> None:
    entries, unread = odi.write_time_entries(tmp_path, RUN)
    assert entries == [] and len(unread) == 4
    assert odi.write_time_entries(tmp_path, "../bad") == ([], ["../bad:record dir"])


def test_a_tombstoned_widen_row_is_dropped_and_a_later_record_lifts_it(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import in_run_widen

    home = _seed_run(tmp_path, RUN)
    in_run_widen.record_widen(home, "r1", "w.py")
    in_run_widen.record_unwiden(home, "r1")
    in_run_widen.record_widen(home, "r2", "x.py")

    entries, _ = odi.write_time_entries(tmp_path, RUN)
    assert [e.path for e in entries if e.kind == "widened"] == ["x.py"]

    in_run_widen.record_widen(home, "r1", "w.py")
    entries, _ = odi.write_time_entries(tmp_path, RUN)
    assert sorted(e.path for e in entries if e.kind == "widened") == ["w.py", "x.py"]


def test_write_time_entries_lists_a_moved_path_after_the_source_is_unwidened(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import in_run_widen

    home = _seed_run(tmp_path, RUN)
    in_run_widen.record_widen(home, "W1", "./m.py")
    in_run_widen.record_move(home, "m.py", "W1", "C2", reason="r", witness="w")
    in_run_widen.record_unwiden(home, "W1")

    entries, _ = odi.write_time_entries(tmp_path, RUN)

    assert [e.path for e in entries if e.kind == "widened"] == ["m.py"]


def test_the_journal_carries_no_merge_tag_so_merge_hunks_have_no_write_time_source() -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    assert own_edit_journal.KINDS == ("edit", "write")
