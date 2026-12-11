"""halted_withheld_index: cursor-resumable rebuild, skip-by-name backfill, staleness, withheld_for_paths."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx


def _stamp(days_ago: float) -> str:
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return when.strftime("%Y%m%dT%H%M%S")


def _halted(root: Path, run: str, withheld=None) -> None:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True)
    body: dict = {"status": "halted"}
    if withheld is not None:
        body["run_artifacts"] = {"withheld": withheld}
    (d / "halted.json").write_text(json.dumps(body), encoding="utf-8")


def _count_marker_reads(monkeypatch: pytest.MonkeyPatch) -> list:
    reads: list = []
    real = idx._read_marker
    monkeypatch.setattr(idx, "_read_marker", lambda rd: reads.append(os.path.basename(rd)) or real(rd))
    return reads


@pytest.fixture(autouse=True)
def _default_horizon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(idx, "_stale_after_days_raw", lambda: None)


def test_a_rebuild_killed_mid_scan_resumes_after_its_cursor_and_ends_with_the_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"run-{i:03d}" for i in range(20)]
    for n in names:
        _halted(tmp_path, n, {f"{n}.py": "x"})
    monkeypatch.setattr(idx, "BATCH", 5)
    real = idx._read_marker
    seen: list = []

    def dying(rd: str):
        if len(seen) == 12:
            raise KeyboardInterrupt("killed")
        seen.append(os.path.basename(rd))
        return real(rd)

    monkeypatch.setattr(idx, "_read_marker", dying)
    with pytest.raises(KeyboardInterrupt):
        idx.rebuild(tmp_path)
    assert (tmp_path / idx.INDEX_DIR / idx.CURSOR_FILE).read_text(encoding="utf-8") == names[9]
    assert not (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()

    monkeypatch.setattr(idx, "_read_marker", real)
    reads = _count_marker_reads(monkeypatch)
    idx.rebuild(tmp_path)
    assert reads == names[12:]  # the unfinished batch's two indexed names are skipped by name, never re-read
    assert (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()
    assert not (tmp_path / idx.INDEX_DIR / idx.CURSOR_FILE).exists()
    assert sorted(idx.entries(tmp_path)) == names


def test_a_second_full_rebuild_on_a_built_index_opens_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(6):
        _halted(tmp_path, f"run-{i}", {f"{i}.py": "x"})
    idx.rebuild(tmp_path)
    reads = _count_marker_reads(monkeypatch)
    (tmp_path / idx.INDEX_DIR / idx.SENTINEL).unlink()
    idx.rebuild(tmp_path)
    assert reads == []
    assert len(idx.entries(tmp_path)) == 6


def test_rebuild_reads_markers_without_a_bounded_thread_per_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import call_io_scope

    _halted(tmp_path, "run-a", {"a.py": "x"})
    opened: list = []
    real = call_io_scope.read_bytes

    def recording(path, *args, **kwargs):
        if os.path.basename(str(path)) == "halted.json":
            opened.append(kwargs.get("bounded"))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(call_io_scope, "read_bytes", recording)
    idx.rebuild(tmp_path)
    assert opened == []  # halted.json is opened plainly, never through the `call_io_scope` read (bounded thread)
    assert (tmp_path / idx.INDEX_DIR / "run-a.json").exists()


def test_a_stamp_older_than_the_horizon_is_skipped_by_name_and_only_fresh_markers_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warp = tmp_path / "state" / "warp"
    warp.mkdir(parents=True)
    old_stamp, new_stamp = _stamp(60), _stamp(1)
    for i in range(700):
        d = warp / f"ask-{old_stamp}-{i:06x}"
        d.mkdir()
        (d / "halted.json").write_text(json.dumps({"status": "halted", "run_artifacts": {"withheld": {"a.py": "x"}}}))
    for i in range(10):
        _halted(tmp_path, f"ask-{new_stamp}-{i:06x}", {f"f{i}.py": "x"})
    reads = _count_marker_reads(monkeypatch)
    idx.rebuild(tmp_path)
    assert len(reads) == 10
    assert len(idx.entries(tmp_path)) == 10


def test_an_unstamped_run_is_cut_by_marker_mtime_and_at_ns_zero_keeps_it(tmp_path: Path) -> None:
    _halted(tmp_path, "old-run", {"a.py": "x"})
    marker = tmp_path / "state" / "warp" / "old-run" / "halted.json"
    long_ago = time.time() - 90 * 86400
    os.utime(marker, (long_ago, long_ago))
    _halted(tmp_path, "new-run", {"b.py": "x"})
    idx.rebuild(tmp_path)
    assert sorted(idx.entries(tmp_path)) == ["new-run"]
    cutoff, _ = idx.stale_horizon()
    assert idx._is_stale("old-run", 0, cutoff) is False  # unknown at_ns is not the epoch
    assert idx._is_stale("old-run", 5, cutoff) is True
    assert idx._is_stale(f"ask-{_stamp(1)}-aaaaaa", 5, cutoff) is False  # the stamp decides alone


def test_withheld_for_paths_returns_only_fresh_owners_of_the_asked_paths(tmp_path: Path) -> None:
    (tmp_path / "state" / "warp").mkdir(parents=True)
    idx.rebuild(tmp_path)
    old, new = f"ask-{_stamp(60)}-aaaaaa", f"ask-{_stamp(1)}-bbbbbb"
    idx.add_run(tmp_path, old, ["a.py"], prints={"a.py": "1"})
    idx.add_run(tmp_path, new, ["a.py", "b.py"], prints={"a.py": "2"})
    idx.add_run(tmp_path, "other", ["c.py"])
    got = idx.withheld_for_paths(tmp_path, ["a.py", ".\\b.py"])
    assert sorted(got) == [new]
    assert got[new].prints == {"a.py": "2"}
    assert got.cold is False and got.notes == ()


def test_withheld_for_paths_returns_every_owner_of_a_path(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    idx.add_run(tmp_path, "run-b", ["a.py"])
    assert sorted(idx.withheld_for_paths(tmp_path, ["a.py"])) == ["run-a", "run-b"]


def test_a_cold_index_stages_cold_without_a_rebuild_a_warp_listing_or_a_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(300):
        _halted(tmp_path, f"run-{i:04d}", {"a.py": "x"})
    idx.add_run(tmp_path, "indexed", ["a.py"], prints={"a.py": "1"})
    monkeypatch.setattr(idx, "rebuild", lambda *a, **k: pytest.fail("the stage path must not rebuild"))
    reads = _count_marker_reads(monkeypatch)
    listed: list = []
    real_listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p=".": listed.append(os.fspath(p)) or real_listdir(p))
    t0 = time.process_time()
    got = idx.withheld_for_paths(tmp_path, ["a.py", "b.py"])
    assert time.process_time() - t0 < 0.5
    assert sorted(got) == ["indexed"] and got.cold is True
    assert any("rebuild" in n and idx.REBUILD_COMMAND.split(" --")[0] in n for n in got.notes)
    assert reads == [] and not any(p.endswith(os.path.join("state", "warp")) for p in listed)
    assert not (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()


def test_a_truncated_index_file_is_cold_not_an_error(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    idx._run_file(tmp_path, "run-a").write_bytes(b'{"paths":["a.')
    idx._STAT_CACHE.clear()
    got = idx.withheld_for_paths(tmp_path, ["a.py"])
    assert dict(got) == {} and got.cold is True


def test_a_malformed_horizon_falls_back_to_the_default_with_a_note_naming_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(idx, "_stale_after_days_raw", lambda: "soon")
    cutoff, note = idx.stale_horizon(now_ns=100 * 86400 * 10**9)
    assert cutoff == (100 - idx.STALE_AFTER_DAYS_DEFAULT) * 86400 * 10**9
    assert idx.STALE_AFTER_DAYS_KEY in note
    idx.rebuild(tmp_path)
    assert any(idx.STALE_AFTER_DAYS_KEY in n for n in idx.withheld_for_paths(tmp_path, ["a.py"]).notes)
    monkeypatch.setattr(idx, "_stale_after_days_raw", lambda: 3)
    cutoff, note = idx.stale_horizon(now_ns=100 * 86400 * 10**9)
    assert cutoff == 97 * 86400 * 10**9 and note is None


def test_a_budget_stops_the_rebuild_between_files_with_the_cursor_banked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(8):
        _halted(tmp_path, f"run-{i}", {f"{i}.py": "x"})
    monkeypatch.setattr(idx, "BATCH", 2)
    ticks = iter(range(100))
    monkeypatch.setattr(idx, "_clock", lambda: float(next(ticks)))
    idx.rebuild(tmp_path, budget_secs=5.0)
    assert not (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()
    assert (tmp_path / idx.INDEX_DIR / idx.CURSOR_FILE).exists()
    monkeypatch.setattr(idx, "_clock", time.monotonic)
    idx.rebuild(tmp_path)
    assert len(idx.entries(tmp_path)) == 8


def test_the_rebuild_entry_point_builds_the_index(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _halted(tmp_path, "run-a", {"a.py": "x"})
    assert idx.main(["--rebuild", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["rebuilt"] is True
    assert sorted(idx.withheld_for_paths(tmp_path, ["a.py"])) == ["run-a"]
