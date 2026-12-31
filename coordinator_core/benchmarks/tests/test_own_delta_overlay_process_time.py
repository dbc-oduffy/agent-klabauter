"""The own-delta overlay benchmark: run selection, summary shape and a fresh-process run on a tmp git repo."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from coordinator_core.benchmarks import own_delta_overlay_process_time as bench
from coordinator_core.testing import git_setup

SCRIPT = Path(bench.__file__).resolve()


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _run_dir(root: Path, name: str, *, halted: bool, manifest: bool, mtime: int) -> Path:
    d = root / "state" / "warp" / name
    d.mkdir(parents=True)
    if halted:
        (d / "halted.json").write_text("{}", encoding="utf-8")
    if manifest:
        (d / "manifest.json").write_text("{}", encoding="utf-8")
    os.utime(d, (mtime, mtime))
    return d


def test_newest_halted_run_picks_newest_with_manifest(tmp_path):
    _run_dir(tmp_path, "old", halted=True, manifest=True, mtime=1000)
    _run_dir(tmp_path, "new", halted=True, manifest=True, mtime=2000)
    _run_dir(tmp_path, "newer-no-manifest", halted=True, manifest=False, mtime=3000)
    _run_dir(tmp_path, "newest-live", halted=False, manifest=True, mtime=4000)
    assert bench.newest_halted_run(tmp_path) == "new"


def test_newest_halted_run_none_without_candidates(tmp_path):
    assert bench.newest_halted_run(tmp_path) is None
    _run_dir(tmp_path, "live", halted=False, manifest=True, mtime=1000)
    assert bench.newest_halted_run(tmp_path) is None


def test_summarize_reports_max_and_flags_any_unread():
    out = bench.summarize("r", [
        {"process_s": 1.5, "spawns": 3, "reads": 9, "unread": False},
        {"process_s": 1.7, "spawns": 3, "reads": 9, "unread": True},
    ])
    assert out["max_process_s"] == 1.7 and out["process_s"] == [1.5, 1.7]
    assert out["unread"] is True and out["spawns"] == 3 and out["reads"] == 9


def test_summarize_empty_is_unread():
    assert bench.summarize("r", [])["unread"] is True


def test_script_runs_fresh_children_on_tmp_git_repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "commit", "-q", "-m", "init")
    run_id = "warp-2026-01-01-fixture-aaaaaa-20260101T000000-bbbbbb"
    _run_dir(tmp_path, run_id, halted=True, manifest=True, mtime=1000)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(tmp_path), "--repeat", "2"],
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["run_id"] == run_id
    assert len(out["process_s"]) == 2 and out["max_process_s"] == max(out["process_s"])
    assert isinstance(out["spawns"], int) and isinstance(out["reads"], int)
    assert out["unread"] is True


def test_enforce_bar_refuses_an_unread_index(tmp_path):
    _git(tmp_path, "init", "-q")
    run_id = "warp-2026-01-01-fixture-aaaaaa-20260101T000000-bbbbbb"
    _run_dir(tmp_path, run_id, halted=True, manifest=True, mtime=1000)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(tmp_path), "--repeat", "1", "--enforce-bar"],
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 2
