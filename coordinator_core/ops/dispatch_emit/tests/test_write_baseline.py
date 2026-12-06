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
    (tmp_path / "a.py").write_text("pre-mutation\n")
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
    (tmp_path / "a").write_text("1")
    assert wb.stage_preimages(tmp_path, ["a", "b"], None, "r1") == {"a": wb.blob_sha(b"1"), "b": None}
