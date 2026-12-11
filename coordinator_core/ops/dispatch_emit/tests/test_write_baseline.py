from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import write_baseline as wb
from pathlib import Path


def test_unchanged_dirty_path_is_unwritten(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("dirty")
    base = wb.capture(tmp_path, ["a.py"])
    assert wb.unwritten(tmp_path, base, ["a.py"]) == ["a.py"]


def test_edited_path_is_not_unwritten(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("dirty")
    base = wb.capture(tmp_path, ["a.py"])
    (tmp_path / "a.py").write_text("edited")
    assert wb.unwritten(tmp_path, base, ["a.py"]) == []


def test_absent_then_created_is_not_unwritten(tmp_path: Path) -> None:
    base = wb.capture(tmp_path, ["new.py"])
    assert base == {"new.py": None}
    assert wb.unwritten(tmp_path, base, ["new.py"]) == ["new.py"]
    (tmp_path / "new.py").write_text("x")
    assert wb.unwritten(tmp_path, base, ["new.py"]) == []


def test_path_missing_from_baseline_is_never_unwritten(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x")
    assert wb.unwritten(tmp_path, {}, ["a.py", "gone.py"]) == []


def test_declared_order_and_dedupe(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("1")
    (tmp_path / "b").write_text("2")
    base = wb.capture(tmp_path, ["b", "a"])
    assert wb.unwritten(tmp_path, base, ["b", "a", "b"]) == ["b", "a"]


def test_constants() -> None:
    assert wb.NO_CHANGE_REFUSAL == "no-change"
    assert wb.NON_REFIRE_REFUSALS == ("unreviewed", "no-change")
    assert wb.MEANT_TO_LAND_KEY == "meant_to_land"
    assert wb.DIRTY_BEFORE_RUN_KEY == "dirty_before_run"


def test_dirt_foreign_path_is_flagged(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("dirty")
    base = wb.capture(tmp_path, ["a.py"])
    assert wb.pre_existing_dirt(tmp_path, base, ["a.py"]) == ["a.py"]


def test_dirt_absent_path_is_not_flagged(tmp_path: Path) -> None:
    base = wb.capture(tmp_path, ["gone.py"])
    assert wb.unwritten(tmp_path, base, ["gone.py"]) == ["gone.py"]
    assert wb.pre_existing_dirt(tmp_path, base, ["gone.py"]) == []


def test_dirt_own_pass_path_is_not_flagged(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("dirty")
    (tmp_path / "b.py").write_text("dirty")
    base = wb.capture(tmp_path, ["a.py", "b.py"])
    assert wb.pre_existing_dirt(tmp_path, base, ["a.py", "b.py"], own_written=["a.py"]) == ["b.py"]


def test_dirt_edited_path_is_not_flagged(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("dirty")
    base = wb.capture(tmp_path, ["a.py"])
    (tmp_path / "a.py").write_text("edited")
    assert wb.pre_existing_dirt(tmp_path, base, ["a.py"]) == []


def _crlf_worktree(tmp_path, monkeypatch, head_sha):
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    (tmp_path / "a.py").write_bytes(b"x\r\ny\r\n")
    base = wb.capture(tmp_path, ["a.py"])
    monkeypatch.setattr(git_state, "head_blobs", lambda root, cand: {"a.py": (0o100644, head_sha(blob_sha))})
    monkeypatch.setattr(wb, "checkin_form", lambda root, rel, data: data.replace(b"\r\n", b"\n"))
    return base


def test_dirt_crlf_worktree_equal_to_head_in_checkin_form_is_not_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _crlf_worktree(tmp_path, monkeypatch, lambda blob_sha: blob_sha(b"x\ny\n"))
    assert wb.pre_existing_dirt(tmp_path, base, ["a.py"]) == []


def test_dirt_crlf_worktree_differing_from_head_in_checkin_form_is_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _crlf_worktree(tmp_path, monkeypatch, lambda blob_sha: blob_sha(b"other\n"))
    assert wb.pre_existing_dirt(tmp_path, base, ["a.py"]) == ["a.py"]


def test_zero_spawns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "Popen", boom)
    (tmp_path / "a").write_text("1")
    base = wb.capture(tmp_path, ["a", "b"])
    assert wb.unwritten(tmp_path, base, ["a", "b"]) == ["a", "b"]


def test_foreign_at_baseline_marks_only_paths_dirty_against_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state

    (tmp_path / "clean.py").write_text("same\n")
    (tmp_path / "dirty.py").write_text("peer edit\n")
    clean_sha = wb.blob_sha(b"same\n")
    monkeypatch.setattr(
        git_state, "head_blobs",
        lambda root, paths: {"clean.py": (0o100644, clean_sha), "dirty.py": (0o100644, "0" * 40)},
    )
    base = wb.capture(tmp_path, ["clean.py", "dirty.py", "gone.py"])
    assert wb.foreign_at_baseline(tmp_path, base) == {"dirty.py": base["dirty.py"]}


def test_stage_preimages_freezes_the_view_before_the_stage_can_collide(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"pre-mutation\n")
    frozen = wb.stage_preimages(tmp_path, ["a.py", "new.py"], "state/sizings/x.yaml", "r1")
    assert frozen == {"a.py": wb.blob_sha(b"pre-mutation\n"), "new.py": None}
    # later stage-owned mutations of the tree never move the frozen view
    (tmp_path / "a.py").write_text("stage rewrote it\n")
    (tmp_path / "new.py").write_text("stage created it\n")
    assert frozen == {"a.py": wb.blob_sha(b"pre-mutation\n"), "new.py": None}


def test_stage_preimages_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "Popen", boom)
    (tmp_path / "a").write_bytes(b"1")
    assert wb.stage_preimages(tmp_path, ["a", "b"], None, "r1") == {"a": wb.blob_sha(b"1"), "b": None}


def _cold_repo(root: Path, run_dirs: int) -> None:
    import json

    warp = root / "state" / "warp"
    for i in range(run_dirs):
        d = warp / f"ask-20261211T000000-{i:06x}"
        d.mkdir(parents=True)
        (d / "halted.json").write_text(json.dumps({"run_artifacts": {"withheld": {"pkg/a.py": "x"}}}), encoding="utf-8")


def test_exclude_halted_withheld_on_a_cold_2000_run_dir_repo_never_rebuilds_or_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time

    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    _cold_repo(tmp_path, 2000)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("dirty")
    monkeypatch.setattr(idx, "rebuild", lambda *a, **k: pytest.fail("the stage path must not rebuild"))
    monkeypatch.setattr(idx, "entries", lambda *a, **k: pytest.fail("the stage path must not list the index"))
    real_open = open
    opened: list = []
    monkeypatch.setattr("builtins.open", lambda f, *a, **k: opened.append(os.fspath(f)) or real_open(f, *a, **k))
    captured = wb.capture(tmp_path, ["pkg/a.py"])
    notes: list = []
    t0 = time.process_time()
    got = wb.exclude_halted_withheld(tmp_path, captured, "state/sizings/x.yaml", "r1", notes)
    assert time.process_time() - t0 < 0.5
    assert got == captured
    assert not any(p.endswith("halted.json") for p in opened)
    assert not (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()
    assert len(notes) == 1 and notes[0].startswith("index_cold") and idx.REBUILD_COMMAND in notes[0]


def test_exclude_halted_withheld_still_excludes_a_foreign_run_the_index_names(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    (tmp_path / "a.py").write_text("hunk\n", encoding="utf-8", newline="\n")
    idx.add_run(tmp_path, "other", ["a.py"], sizing_rel="state/sizings/o.yaml", prints={"a.py": fingerprint(tmp_path, "a.py")})
    captured = wb.capture(tmp_path, ["a.py"])
    notes: list = []
    assert wb.exclude_halted_withheld(tmp_path, captured, "state/sizings/x.yaml", "r1", notes) == {}
    assert notes and notes[0].startswith("index_cold")


def _checkout_with_halted_runs(root: Path, total: int, withholding: dict) -> None:
    import json
    from datetime import datetime, timezone

    subprocess.run(
        ["git", "init", "-q", str(root)], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    for i in range(total):
        d = root / "state" / "warp" / f"ask-{stamp}-{i:06x}"
        d.mkdir(parents=True)
        body: dict = {"status": "halted", "sizing_rel": "state/sizings/o.yaml"}
        if i in withholding:
            body["run_artifacts"] = {"withheld": {withholding[i]: "x"}}
        (d / "halted.json").write_text(json.dumps(body), encoding="utf-8")


def _local_state(root: Path) -> dict:
    local = root / ".coordinator-local"
    return {
        p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.stat().st_size) for p in local.rglob("*") if p.is_file()
    } if local.exists() else {}


def test_exclude_halted_withheld_writes_no_file_for_runs_without_withheld_paths(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    _checkout_with_halted_runs(tmp_path, 20, {3: "other/x.py", 11: "other/y.py"})
    assert idx.migrate_compact(tmp_path) == 2
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("dirty")
    captured = wb.capture(tmp_path, ["pkg/a.py"])
    before = _local_state(tmp_path)
    notes: list = []
    assert wb.exclude_halted_withheld(tmp_path, captured, "state/sizings/x.yaml", "r1", notes) == captured
    assert _local_state(tmp_path) == before
    assert not (tmp_path / idx.INDEX_DIR).exists()
    assert notes == []


def test_exclude_halted_withheld_with_no_compact_file_writes_nothing_and_returns_captured(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    idx._COMPACT_SAID.clear()
    _checkout_with_halted_runs(tmp_path, 20, {3: "pkg/a.py"})
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("dirty")
    captured = wb.capture(tmp_path, ["pkg/a.py"])
    before = _local_state(tmp_path)
    assert wb.exclude_halted_withheld(tmp_path, captured, "state/sizings/x.yaml", "r1") == captured
    assert wb.exclude_halted_withheld(tmp_path, captured, "state/sizings/x.yaml", "r1") == captured
    assert _local_state(tmp_path) == before
    assert not (tmp_path / ".coordinator-local").exists()
    named = [line for line in capsys.readouterr().err.splitlines() if idx.COMPACT_FILE in line]
    assert len(named) == 1 and "migrate-compact" in named[0]


def test_exclude_halted_withheld_reads_a_migrated_foreign_hunk_from_the_compact_file(tmp_path: Path) -> None:
    import json

    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    _checkout_with_halted_runs(tmp_path, 4, {2: "pkg/a.py"})
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("hunk\n", encoding="utf-8", newline="\n")
    run_dir = next(p for p in (tmp_path / "state" / "warp").iterdir() if p.name.endswith("-000002"))
    (run_dir / "withheld-prints.json").write_text(
        json.dumps({"pkg/a.py": fingerprint(tmp_path, "pkg/a.py")}), encoding="utf-8"
    )
    idx.migrate_compact(tmp_path)
    captured = wb.capture(tmp_path, ["pkg/a.py"])
    before = _local_state(tmp_path)
    assert wb.exclude_halted_withheld(tmp_path, captured, "state/sizings/x.yaml", "r1") == {}
    assert _local_state(tmp_path) == before
