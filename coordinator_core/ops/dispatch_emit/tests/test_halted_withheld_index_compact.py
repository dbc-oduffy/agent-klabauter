"""halted_withheld_index compact file: the write-time record, the off-emit migration and the one-file reader."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core import locked_write
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git_setup.run(
        ["git", "init", "-q", str(tmp_path)], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return tmp_path


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(idx, "_stale_after_days_raw", lambda: None)
    idx._STAT_CACHE.clear()
    idx._COMPACT_MEMO.clear()
    idx._COMPACT_SAID.clear()


_NOW = datetime.now(timezone.utc)  # fixed once: a run id must read the same across a second boundary


def _stamp(days_ago: float = 0) -> str:
    return (_NOW - timedelta(days=days_ago)).strftime("%Y%m%dT%H%M%S")


def _run(i: int, days_ago: float = 0) -> str:
    return f"ask-{_stamp(days_ago)}-{i:06x}"


def _halted(root: Path, run: str, withheld: dict | None = None, *, prints: dict | None = None) -> Path:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True)
    body: dict = {"status": "halted", "sizing_rel": "state/sizings/s.yaml"}
    if withheld is not None:
        body["run_artifacts"] = {"withheld": withheld}
    (d / "halted.json").write_text(json.dumps(body), encoding="utf-8")
    (d / "manifest.json").write_text("{not json", encoding="utf-8")
    if prints is not None:
        (d / "withheld-prints.json").write_text(json.dumps(prints), encoding="utf-8")
    return d


def _compact(root: Path) -> dict:
    return json.loads((root / idx.COMPACT_FILE).read_text(encoding="utf-8"))


def test_add_run_with_paths_puts_exactly_one_record_and_the_file_it_creates_is_incomplete(repo: Path) -> None:
    idx.add_run(repo, _run(1), ["a.py"], sizing_rel="state/sizings/s.yaml", prints={"a.py": "blob1"})
    data = _compact(repo)
    assert data["complete"] is False
    assert data["runs"] == {_run(1): {"paths": ["a.py"], "sizing_rel": "state/sizings/s.yaml", "prints": {"a.py": "blob1"}}}


def test_a_declared_only_add_run_and_remove_run_leave_no_record(repo: Path) -> None:
    idx.add_run(repo, _run(1), ["a.py"])
    idx.add_run(repo, _run(2), [], declared=["pkg/x.py"])
    assert list(_compact(repo)["runs"]) == [_run(1)]
    idx.add_run(repo, _run(1), [], declared=["pkg/y.py"])  # the paths are replaced by none
    assert _compact(repo)["runs"] == {}
    idx.add_run(repo, _run(3), ["c.py"])
    idx.remove_run(repo, _run(3))
    assert _compact(repo)["runs"] == {}


def test_a_root_that_is_no_git_checkout_keeps_no_compact_file(tmp_path: Path) -> None:
    idx.add_run(tmp_path, _run(1), ["a.py"])
    assert idx.run_entry(tmp_path, _run(1)).paths == ("a.py",)
    assert not (tmp_path / idx.COMPACT_FILE).exists()


def test_two_threads_adding_different_runs_lose_neither_record(repo: Path) -> None:
    barrier = threading.Barrier(2)
    errors: list = []

    def work(i: int) -> None:
        try:
            barrier.wait()
            for n in range(5):
                idx.add_run(repo, _run(i * 100 + n), [f"p{i}_{n}.py"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sorted(_compact(repo)["runs"]) == sorted(_run(i * 100 + n) for i in (1, 2) for n in range(5))


def test_migrate_compact_over_20_halted_runs_records_the_2_that_withhold_and_never_opens_a_manifest(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(18):
        _halted(repo, _run(i))
    _halted(repo, _run(18), {"a.py": "x"}, prints={"a.py": "blob-a", "other.py": "dropped"})
    _halted(repo, _run(19), {"b.py": "x", "c.py": "x"})
    opened: list = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: opened.append(os.fspath(f)) or real_open(f, *a, **k))
    monkeypatch.setattr(idx, "_manifest_declared", lambda *a, **k: pytest.fail("migrate_compact read a manifest"))
    assert idx.migrate_compact(repo) == 2
    assert not any(p.endswith("manifest.json") for p in opened)
    data = _compact(repo)
    assert data["complete"] is True
    assert data["runs"] == {
        _run(18): {"paths": ["a.py"], "sizing_rel": "state/sizings/s.yaml", "prints": {"a.py": "blob-a"}},
        _run(19): {"paths": ["b.py", "c.py"], "sizing_rel": "state/sizings/s.yaml"},
    }


def test_migrate_compact_skips_a_stale_run_and_one_that_is_not_halted(repo: Path) -> None:
    _halted(repo, _run(1, days_ago=60), {"old.py": "x"})
    d = _halted(repo, _run(2), {"live.py": "x"})
    (d / "halted.json").write_text(json.dumps({"status": "resumed", "run_artifacts": {"withheld": {"live.py": "x"}}}), encoding="utf-8")
    _halted(repo, _run(3), {"keep.py": "x"})
    assert idx.migrate_compact(repo) == 1
    assert list(_compact(repo)["runs"]) == [_run(3)]


def test_main_migrate_compact_prints_the_count(repo: Path, capsys: pytest.CaptureFixture) -> None:
    _halted(repo, _run(1), {"a.py": "x"})
    assert idx.main(["migrate-compact", "--repo", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out) == {"runs_with_withheld": 1}


def test_an_absent_compact_file_reads_no_withholding_run_names_the_file_once_and_creates_nothing(
    repo: Path, capsys: pytest.CaptureFixture
) -> None:
    _halted(repo, _run(1), {"a.py": "x"})
    assert idx.withheld_entries(repo, ["a.py"]) == {}
    assert idx.withheld_entries(repo, ["a.py"]) == {}
    named = [line for line in capsys.readouterr().err.splitlines() if idx.COMPACT_FILE in line]
    assert len(named) == 1 and "migrate-compact" in named[0]
    assert not (repo / ".coordinator-local").exists()


def test_the_first_add_run_on_a_missing_file_is_incomplete_and_the_reader_falls_back_until_migrate_completes_it(
    repo: Path, capsys: pytest.CaptureFixture
) -> None:
    _halted(repo, _run(1), {"old.py": "x"}, prints={"old.py": "blob-old"})
    idx.add_run(repo, _run(2), ["new.py"], sizing_rel="state/sizings/n.yaml", prints={"new.py": "blob-new"})
    assert _compact(repo)["complete"] is False
    cold = idx.withheld_entries(repo, ["old.py", "new.py"])
    assert sorted(cold) == [_run(2)] and cold.cold  # the per-run index answers; the unmigrated run is not seen
    (idx._dir(repo) / idx.SENTINEL).write_bytes(b"")
    got = idx.withheld_entries(repo, ["old.py", "new.py"])
    assert sorted(got) == [_run(2)] and not got.cold
    assert idx.migrate_compact(repo) == 1
    assert _compact(repo)["complete"] is True
    idx._COMPACT_MEMO.clear()
    done = idx.withheld_entries(repo, ["old.py", "new.py"])
    assert sorted(done) == [_run(1), _run(2)]
    assert done[_run(1)].prints == {"old.py": "blob-old"}
    assert done[_run(2)].sizing_rel == "state/sizings/n.yaml" and done[_run(2)].prints == {"new.py": "blob-new"}
    capsys.readouterr()


def test_a_complete_file_answers_without_listing_state_or_the_index(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halted(repo, _run(1), {"a.py": "x"})
    _halted(repo, _run(2), {"b.py": "x"})
    idx.migrate_compact(repo)
    monkeypatch.setattr(idx, "withheld_for_paths", lambda *a, **k: pytest.fail("fell back"))
    monkeypatch.setattr(idx, "entries", lambda *a, **k: pytest.fail("listed the index"))
    monkeypatch.setattr(idx, "rebuild", lambda *a, **k: pytest.fail("rebuilt"))
    got = idx.withheld_entries(repo, ["a.py"])
    assert list(got) == [_run(1)]
    assert not got.cold and got.notes == ()
    assert idx.withheld_entries(repo, ["zzz.py"]) == {}


def test_a_complete_file_does_not_return_a_run_older_than_the_stale_horizon(repo: Path) -> None:
    idx.add_run(repo, _run(1, days_ago=60), ["a.py"])
    idx.add_run(repo, _run(2), ["a.py"])
    path = repo / idx.COMPACT_FILE
    data = _compact(repo)
    data["complete"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    assert list(idx.withheld_entries(repo, ["a.py"])) == [_run(2)]


def test_record_declared_for_a_run_with_no_paths_and_no_record_takes_no_lock(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idx.add_run(repo, _run(9), ["other.py"])
    monkeypatch.setattr(locked_write, "locked_rmw", lambda *a, **k: pytest.fail("a no-op compact change took the lock"))
    idx.record_declared(repo, _run(1), ["pkg/a.py"], sizing_rel="state/sizings/s.yaml")
    idx.record_declared(repo, _run(1), ["pkg/b.py"])
    idx.add_run(repo, _run(9), ["other.py"])  # the identical record


def test_a_changed_record_does_take_the_lock(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    idx.add_run(repo, _run(1), ["a.py"])
    calls: list = []
    real = locked_write.locked_rmw
    monkeypatch.setattr(locked_write, "locked_rmw", lambda *a, **k: calls.append(1) or real(*a, **k))
    idx.add_run(repo, _run(1), ["a.py", "b.py"])
    assert calls == [1] and _compact(repo)["runs"][_run(1)]["paths"] == ["a.py", "b.py"]


def test_a_failed_compact_write_is_named_on_stderr_and_never_fails_the_halt(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def boom(*a, **k):
        raise locked_write.LockTimeout("busy")

    monkeypatch.setattr(locked_write, "locked_rmw", boom)
    idx.add_run(repo, _run(1), ["a.py"])
    assert idx.run_entry(repo, _run(1)).paths == ("a.py",)
    assert idx.COMPACT_FILE in capsys.readouterr().err


def test_an_unparseable_compact_file_is_restarted_incomplete_and_said_on_stderr(
    repo: Path, capsys: pytest.CaptureFixture
) -> None:
    (repo / ".coordinator-local").mkdir()
    (repo / idx.COMPACT_FILE).write_text("{torn", encoding="utf-8")
    idx.add_run(repo, _run(1), ["a.py"])
    assert _compact(repo)["complete"] is False and list(_compact(repo)["runs"]) == [_run(1)]
    assert "unparseable" in capsys.readouterr().err


def test_rebuild_ends_by_completing_the_compact_file_once(repo: Path) -> None:
    _halted(repo, _run(1), {"a.py": "x"})
    idx.rebuild(repo)
    data = _compact(repo)
    assert data["complete"] is True and list(data["runs"]) == [_run(1)]
