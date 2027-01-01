"""halted_withheld_index: per-run files, replace-not-merge, malformed tolerance, sentinel backfill."""

import json
import os

import pytest

from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
from pathlib import Path


def _marker(root, run, status, withheld=None) -> None:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True)
    body = {"status": status}
    if withheld is not None:
        body["run_artifacts"] = {"withheld": withheld}
    (d / "halted.json").write_text(json.dumps(body), encoding="utf-8")


def test_add_read_remove(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py", ".\\sub\\b.py"])
    assert idx.withheld_by_path(tmp_path) == {"a.py": "run-a", "sub/b.py": "run-a"}
    idx.remove_run(tmp_path, "run-a")
    assert idx.withheld_by_path(tmp_path) == {}
    idx.remove_run(tmp_path, "run-a")


def test_entries_and_fresh_entry_share_one_parse_per_run_file_within_a_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import call_io_scope

    _marker(tmp_path, "run-a", "halted", {"a.py": "x"})
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"], at_ns=2**62)
    parses = []
    real = idx._parse_file
    monkeypatch.setattr(idx, "_parse_file", lambda file: parses.append(str(file)) or real(file))
    with call_io_scope.call_io_scope():
        assert list(idx.entries(tmp_path)) == ["run-a"]
        assert idx.fresh_entry(tmp_path, "run-a") is not None
    assert len(parses) == 1


def test_fresh_entry_is_decided_once_per_scope_until_a_marker_or_entry_is_rewritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import halted_run

    _marker(tmp_path, "run-a", "halted", {"a.py": "x"})
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"], at_ns=2**62)
    decided = []
    real = idx._fresh_entry
    monkeypatch.setattr(idx, "_fresh_entry", lambda root, run: decided.append(run) or real(root, run))
    with call_io_scope.call_io_scope():
        assert [idx.fresh_entry(tmp_path, "run-a") is not None for _ in range(3)] == [True] * 3
        assert len(decided) == 1
        halted_run._write(tmp_path / "state" / "warp" / "run-a", {"status": "landed"})
        assert idx.fresh_entry(tmp_path, "run-a") is not None
        assert len(decided) == 2
        idx.remove_run(tmp_path, "run-a")
        assert idx.fresh_entry(tmp_path, "run-a") is None
        assert len(decided) == 3
    assert idx.fresh_entry(tmp_path, "run-a") is None and len(decided) == 4  # outside a scope nothing is held


def test_second_listing_reads_no_run_file_and_a_rewrite_rereads_exactly_that_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    idx.rebuild(tmp_path)
    for i in range(20):
        idx.add_run(tmp_path, f"run-{i:02d}", [f"f{i}.py"])
    idx._STAT_CACHE.clear()
    reads = []
    real = idx._parse_file
    monkeypatch.setattr(idx, "_parse_file", lambda file: reads.append(str(file)) or real(file))
    assert len(idx.entries(tmp_path)) == 20 and len(reads) == 20
    reads.clear()
    assert len(idx.entries(tmp_path)) == 20 and len(idx.run_ids(tmp_path)) == 20
    assert reads == []
    idx.add_run(tmp_path, "run-03", ["changed.py"])
    reads.clear()
    got = idx.entries(tmp_path)
    assert got["run-03"].paths == ("changed.py",)
    assert idx.run_ids(tmp_path) == sorted(got)
    assert [os.path.basename(r) for r in reads] == ["run-03.json"]
    # an out-of-band rewrite (another process) changes size/mtime: only that file is re-read
    (tmp_path / idx.INDEX_DIR / "run-07.json").write_text(json.dumps({"paths": ["other-process-longer.py"]}), encoding="utf-8")
    reads.clear()
    assert idx.entries(tmp_path)["run-07"].paths == ("other-process-longer.py",)
    assert [os.path.basename(r) for r in reads] == ["run-07.json"]
    idx.remove_run(tmp_path, "run-07")
    assert "run-07" not in idx.entries(tmp_path)


def test_out_of_band_deleted_run_file_is_evicted_from_the_stat_cache(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    idx.add_run(tmp_path, "run-b", ["b.py"])
    idx.entries(tmp_path)
    gone = str(tmp_path / idx.INDEX_DIR / "run-a.json")
    assert gone in idx._STAT_CACHE
    os.remove(gone)
    assert list(idx.entries(tmp_path)) == ["run-b"]
    assert gone not in idx._STAT_CACHE


def test_add_replaces_and_empty_removes(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "r", ["old.py"])
    idx.add_run(tmp_path, "r", ["new.py"])
    assert idx.withheld_by_path(tmp_path) == {"new.py": "r"}
    idx.add_run(tmp_path, "r", [])
    assert idx.withheld_by_path(tmp_path) == {}


def test_two_runs_are_separate_files(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "r1", ["a.py"])
    idx.add_run(tmp_path, "r2", ["b.py"])
    idx.remove_run(tmp_path, "r1")
    assert idx.withheld_by_path(tmp_path) == {"b.py": "r2"}


def test_malformed_run_file_reads_empty(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "good", ["g.py"])
    (tmp_path / idx.INDEX_DIR / "bad.json").write_text("{nope", encoding="utf-8")
    assert idx.withheld_by_path(tmp_path) == {"g.py": "good"}


def test_unsafe_run_id_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        idx.add_run(tmp_path, "../x", ["a.py"])


def test_sentinel_absent_triggers_rebuild_once(tmp_path: Path) -> None:
    _marker(tmp_path, "h1", "halted", {"a.py": "targeted-tests-failed"})
    _marker(tmp_path, "h2", "halted", None)
    _marker(tmp_path, "r1", "resumed", {"z.py": "x"})
    _marker(tmp_path, "l1", "landed", {"y.py": "x"})
    assert not (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()
    assert idx.withheld_by_path(tmp_path) == {"a.py": "h1"}
    assert (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()
    assert not (tmp_path / idx.INDEX_DIR / "h2.json").exists()
    _marker(tmp_path, "h3", "halted", {"c.py": "x"})
    assert idx.withheld_by_path(tmp_path) == {"a.py": "h1"}


def test_rebuild_without_warp_dir(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    assert idx.withheld_by_path(tmp_path) == {}


def test_add_run_records_fields_and_entries_reads_them(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(
        tmp_path, "r", ["a.py", "b.py"],
        sizing_rel="state\\sizings\\s.yaml", prints={"a.py": "11", "gone.py": "22"}, declared=["./d.py"], at_ns=5,
    )
    got = idx.entries(tmp_path)
    assert got == {"r": idx.RunEntry(("a.py", "b.py"), "state/sizings/s.yaml", {"a.py": "11"}, ("d.py",), 5)}
    assert idx.withheld_by_path(tmp_path) == {"a.py": "r", "b.py": "r"}


def test_add_run_without_fields_keeps_them_and_replaces_paths(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "r", ["a.py"], sizing_rel="s.yaml", prints={"a.py": "1"}, declared=["d.py"])
    idx.add_run(tmp_path, "r", ["b.py"])
    entry = idx.entries(tmp_path)["r"]
    assert (entry.paths, entry.sizing_rel, entry.prints, entry.declared) == (("b.py",), "s.yaml", {}, ("d.py",))


def test_declared_only_entry_is_not_a_withheld_run(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.record_declared(tmp_path, "live", ["x.py"], sizing_rel="s.yaml")
    idx.add_run(tmp_path, "held", ["h.py"])
    assert idx.entries(tmp_path)["live"].declared == ("x.py",)
    assert idx.withheld_by_path(tmp_path) == {"h.py": "held"}
    assert idx.run_ids(tmp_path) == ["held"]
    idx.record_declared(tmp_path, "live", [])
    assert "live" not in idx.entries(tmp_path)


def test_record_declared_keeps_paths_and_prints(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "r", ["a.py"], prints={"a.py": "1"})
    idx.record_declared(tmp_path, "r", ["d.py"])
    entry = idx.entries(tmp_path)["r"]
    assert (entry.paths, entry.prints, entry.declared) == (("a.py",), {"a.py": "1"}, ("d.py",))
    idx.add_run(tmp_path, "r", [])
    assert idx.entries(tmp_path)["r"].declared == ("d.py",)
    idx.record_declared(tmp_path, "r", [])
    assert idx.entries(tmp_path) == {}


def test_rebuild_backfills_sizing_prints_and_declared(tmp_path: Path) -> None:
    _marker(tmp_path, "h1", "halted", {"a.py": "x"})
    rec = tmp_path / "state" / "warp" / "h1"
    body = json.loads((rec / "halted.json").read_text(encoding="utf-8"))
    (rec / "halted.json").write_text(json.dumps({**body, "sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
    (rec / "withheld-prints.json").write_text(json.dumps({"a.py": "abc"}), encoding="utf-8")
    (rec / "manifest.json").write_text(
        json.dumps({"rows": [{"writes": ["w.py"]}], "review_declared_paths": ["r.py"]}), encoding="utf-8"
    )
    _marker(tmp_path, "h2", "halted", None)
    (tmp_path / "state" / "warp" / "h2" / "manifest.json").write_text(
        json.dumps({"rows": [{"writes": ["only.py"]}]}), encoding="utf-8"
    )
    got = idx.entries(tmp_path)
    assert got["h1"].paths == ("a.py",)
    assert got["h1"].sizing_rel == "state/sizings/s.yaml"
    assert got["h1"].prints == {"a.py": "abc"}
    assert got["h1"].declared == ("r.py", "w.py")
    assert got["h1"].at_ns > 0
    assert got["h2"].paths == () and got["h2"].declared == ("only.py",)
    assert idx.withheld_by_path(tmp_path) == {"a.py": "h1"}


def test_record_withheld_mirrors_sizing_and_prints_into_index(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    (tmp_path / "a.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "state" / "warp").mkdir(parents=True)
    idx.rebuild(tmp_path)
    rec = tmp_path / "state" / "warp" / "h1"
    halted_run.write_halt_marker(rec, halted="x", sizing_rel="state/sizings/s.yaml")
    assert halted_run.record_withheld(rec, {"a.py": "reason", "missing.py": "reason"})
    entry = idx.entries(tmp_path)["h1"]
    assert entry.paths == ("a.py", "missing.py")
    assert entry.sizing_rel == "state/sizings/s.yaml"
    assert list(entry.prints) == ["a.py"] and len(entry.prints["a.py"]) == 40
    halted_run.mark_resumed(rec)
    assert idx.entries(tmp_path) == {}


def test_reasons_none_is_distinct_from_empty_kept_when_none_and_pruned_to_paths(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "r", ["a.py", "b.py"])
    assert idx.entries(tmp_path)["r"].reasons is None
    idx.add_run(tmp_path, "r", ["a.py", "b.py"], reasons={"a.py": "why a", "b.py": "why b", "gone.py": "x"})
    assert idx.entries(tmp_path)["r"].reasons == {"a.py": "why a", "b.py": "why b"}
    idx.add_run(tmp_path, "r", ["a.py"])
    assert idx.entries(tmp_path)["r"].reasons == {"a.py": "why a"}
    idx.add_run(tmp_path, "r", ["a.py"], reasons={})
    assert idx.entries(tmp_path)["r"].reasons == {}


def test_rebuild_backfills_reasons_from_the_marker(tmp_path: Path) -> None:
    _marker(tmp_path, "h1", "halted", {"a.py": "dirty"})
    idx.rebuild(tmp_path)
    assert idx.entries(tmp_path)["h1"].reasons == {"a.py": "dirty"}


def test_halted_withheld_strict_answers_a_fresh_entry_with_its_recorded_reasons_never_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    (tmp_path / "state" / "warp").mkdir(parents=True)
    idx.rebuild(tmp_path)
    rec = tmp_path / "state" / "warp" / "h1"
    halted_run.write_halt_marker(rec, halted="x", sizing_rel="state/sizings/s.yaml")
    assert halted_run.record_withheld(rec, {"a.py": "hunks outside run", "b.py": "test exercises withheld code"})
    assert halted_run.fresh_index_entry(rec) is not None

    def no_marker_read(_record_dir):
        raise AssertionError("the fresh entry answers without opening the marker")

    monkeypatch.setattr(halted_run, "read_strict_run", no_marker_read)
    got = halted_run.halted_withheld_strict(rec)
    assert got == {"a.py": "hunks outside run", "b.py": "test exercises withheld code"}
    assert all(got.values())


def test_halted_withheld_strict_reads_the_marker_when_the_fresh_entry_recorded_no_reasons(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    (tmp_path / "state" / "warp").mkdir(parents=True)
    idx.rebuild(tmp_path)
    rec = tmp_path / "state" / "warp" / "h1"
    halted_run.write_halt_marker(rec, halted="x", sizing_rel="state/sizings/s.yaml")
    halted_run.record_withheld(rec, {"a.py": "marker reason"})
    idx.add_run(tmp_path, "h1", ["a.py"], reasons=None)  # keeps; force an entry with no reasons below
    idx._store(tmp_path, "h1", idx.run_entry(tmp_path, "h1")._replace(reasons=None))
    assert idx.run_entry(tmp_path, "h1").reasons is None
    assert halted_run.halted_withheld_strict(rec) == {"a.py": "marker reason"}


def test_a_flush_over_the_cap_drops_past_ttl_rows_and_never_a_row_inside_the_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    def run_id(age: timedelta, n: int) -> str:
        return f"plan-{(datetime.now(timezone.utc) - age).strftime('%Y%m%dT%H%M%S')}-{n:06x}"

    inside = [run_id(timedelta(hours=1), i) for i in range(3)]
    past = [run_id(timedelta(days=3), i) for i in range(3, 6)]
    (tmp_path / ".coordinator-local").mkdir()
    monkeypatch.setattr(idx, "_CLAIMS_CAP", 4)

    def flush(ids: list) -> list:
        idx._CLAIM_PENDING[str(tmp_path)] = {r: {"g": []} for r in ids}
        idx.claims_flush(tmp_path)
        return list(json.loads((tmp_path / idx._CLAIMS_FILE).read_text(encoding="utf-8")))

    assert flush([*inside, *past]) == [*inside, past[-1]]  # the in-TTL rows are the oldest inserted
    more = [run_id(timedelta(minutes=5), i) for i in range(6, 9)]
    assert flush(more) == [*inside, *more]


def _settled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(idx, "_SNAPSHOT_SETTLE_NS", -1)


def test_a_settled_listing_is_kept_and_an_add_or_remove_drops_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _settled(monkeypatch)
    (tmp_path / "state" / "warp").mkdir(parents=True)  # only a finished rebuild's listing is kept
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    assert list(idx.entries(tmp_path)) == ["run-a"]
    scans = []
    real = idx._scan
    monkeypatch.setattr(idx, "_scan", lambda index, state=None: scans.append(1) or real(index, state))
    assert list(idx.entries(tmp_path)) == ["run-a"]
    assert scans == []
    idx.add_run(tmp_path, "run-b", ["b.py"])
    assert sorted(idx.entries(tmp_path)) == ["run-a", "run-b"]
    idx.remove_run(tmp_path, "run-a")
    assert list(idx.entries(tmp_path)) == ["run-b"]


def test_a_listing_inside_the_settle_window_is_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(idx, "_SNAPSHOT_SETTLE_NS", 10**15)
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    idx.entries(tmp_path)
    assert os.fspath(idx._dir(tmp_path)) not in idx._SNAPSHOT


def test_a_truncated_scan_is_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _settled(monkeypatch)
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    monkeypatch.setattr(idx, "READ_DEADLINE_SECS", -1.0)
    assert idx.entries(tmp_path) == {}
    assert os.fspath(idx._dir(tmp_path)) not in idx._SNAPSHOT


def test_rebuild_names_every_halted_run_and_a_file_a_peer_created_mid_scan_keeps_its_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _marker(tmp_path, "run-a", "halted", {"a.py": "x"})
    _marker(tmp_path, "run-b", "halted", {"b.py": "y"})
    real = idx._publish_bare

    def peer_first(file: str, data: bytes):
        if file.endswith("run-a.json"):
            idx.add_run(tmp_path, "run-a", ["peer.py"])  # a peer's halt lands between the listing and the write
        return real(file, data)

    monkeypatch.setattr(idx, "_publish_bare", peer_first)
    idx.rebuild(tmp_path)
    got = idx.entries(tmp_path)
    assert sorted(got) == ["run-a", "run-b"]
    assert set(got["run-a"].paths) == {"a.py", "peer.py"}


def test_publish_bare_never_removes_a_file_it_did_not_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = tmp_path / "run-a.json"
    peer.write_bytes(b'{"paths":["peer.py"]}\n')

    def refuse(*_a, **_k):
        raise PermissionError("open refused")

    monkeypatch.setattr(os, "open", refuse)
    assert idx._publish_bare(os.fspath(peer), b"{}") is None
    monkeypatch.undo()
    assert peer.read_bytes() == b'{"paths":["peer.py"]}\n'


def test_publish_bare_writes_the_whole_body_and_reports_its_stat(tmp_path: Path) -> None:
    target = tmp_path / "run-a.json"
    data = b"x" * 200_000
    st = idx._publish_bare(os.fspath(target), data)
    assert st is not None and st.st_size == len(data) == target.stat().st_size


def test_a_stalled_cache_write_is_retried_by_the_next_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    _marker(tmp_path, "run-a", "halted", {"a.py": "x"})
    idx.rebuild(tmp_path)
    real = halt_resume_record.bounded_write
    outcomes = [halt_resume_record.STALLED]

    def bw(path, data, deadline_ms, **kw):
        if Path(path).name == "halt-withheld-cache.json" and outcomes:
            return outcomes.pop()
        return real(path, data, deadline_ms, **kw)

    monkeypatch.setattr(halt_resume_record, "bounded_write", bw)
    idx._persist(os.fspath(tmp_path), os.fspath(idx._dir(tmp_path)))
    assert str(tmp_path) in idx._PERSIST_DIRTY
    idx._SNAPSHOT.clear()
    idx.entries(tmp_path)
    assert str(tmp_path) not in idx._PERSIST_DIRTY
    assert (tmp_path / idx._CACHE_FILE).is_file()
