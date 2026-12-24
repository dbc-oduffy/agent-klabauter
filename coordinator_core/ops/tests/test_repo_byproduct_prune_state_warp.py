"""The byproduct prune runs the state/warp prune and reports its census before and after."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from coordinator_core.ops import repo_byproduct_prune as prune
from coordinator_core.testing import git_setup
from coordinator_core.ops import state_run_prune

NOW = time.time()


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    _git(root, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "root")
    return root


def _run(root: Path, name: str, days: float, read: bool = True) -> Path:
    d = root / "state" / "warp" / name
    d.mkdir(parents=True)
    if read:
        (root / "state" / "distillation-log.md").write_text(
            f"## Run d1\n- state/warp/{name}/ -> EPHEMERAL, harvested (run: d1)\n", encoding="utf-8"
        )
        _git(root, "add", "--", "state/distillation-log.md")
        _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "harvest")
    marker = {"status": "landed", "sha": _git(root, "rev-parse", "HEAD")}
    (d / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    for i in range(4):
        (d / f"junk{i}.txt").write_text("x", encoding="utf-8")
    t = NOW - days * 86400
    for p in [d, *d.iterdir()]:
        os.utime(p, (t, t))
    return d


def test_run_prunes_aged_untracked_state_warp(tmp_path):
    root = _repo(tmp_path)
    old = _run(root, "old-run", 60)
    result = prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert result["ran"] is True
    sw = result["state_warp"]
    assert sw["census_before"]["untracked_files"] == 5
    assert sw["pruned"]["files"] >= 1
    assert sw["census_after"]["untracked_files"] < sw["census_before"]["untracked_files"]
    assert not (old / "junk0.txt").exists()


def test_an_aged_run_distill_has_not_read_is_kept(tmp_path):
    root = _repo(tmp_path)
    unread = _run(root, "unread-run", 60, read=False)
    result = prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert result["state_warp"]["pruned"]["files"] == 0
    assert (unread / "junk0.txt").exists()


def test_fresh_run_is_kept(tmp_path):
    root = _repo(tmp_path)
    fresh = _run(root, "fresh-run", 0)
    result = prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert result["ran"] is True
    assert (fresh / "junk0.txt").exists()
    assert result["state_warp"]["pruned"]["files"] == 0


def test_dry_run_deletes_nothing(tmp_path):
    root = _repo(tmp_path)
    old = _run(root, "old-run", 60)
    result = prune.run_prune(root, now=NOW, force=True, apply=False, budget=5.0)
    assert (old / "junk0.txt").exists()
    assert result["state_warp"]["census_after"] == result["state_warp"]["census_before"]


def test_prune_runs_before_stamp_and_failure_still_stamps(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    seen = {}

    def boom(*a, **k):
        seen["stamp_at_call"] = prune._local_path(str(root), prune.STAMP_NAME)
        seen["existed"] = os.path.exists(seen["stamp_at_call"])
        raise RuntimeError("nope")

    monkeypatch.setattr(state_run_prune, "prune", boom)
    result = prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert seen["existed"] is False
    assert "error" in result["state_warp"]
    assert os.path.exists(seen["stamp_at_call"])
