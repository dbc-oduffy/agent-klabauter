"""research.close: a run already closed at HEAD re-closes after its scratch_dir is gone, without a new commit or research."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.research_close import _handler
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    s = tmp_path / "scratch"
    s.mkdir()
    (s / "digest-a.md").write_text("alpha\n")
    (s / "digest-b.md").write_text("beta\n")
    return s


def _close(repo: Path, scratch: Path, run_id: str = "r1", **extra) -> dict:
    params = {"scratch_dir": str(scratch), "tier": "scouts", "run_id": run_id, "topic_slug": "topic"}
    params.update(extra)
    return asyncio.run(_handler(params, repo / ".git"))


def _count(repo: Path) -> int:
    return int(_git(repo, "rev-list", "--count", "HEAD"))


def test_a_closed_run_recloses_with_its_scratch_gone_and_commits_nothing(repo, scratch):
    first = _close(repo, scratch)
    assert first["exit_code"] == 0 and first["committed"] is True, first
    shutil.rmtree(scratch)
    head, count = _git(repo, "rev-parse", "HEAD"), _count(repo)

    again = _close(repo, scratch)

    assert again["ok"] is True and again["exit_code"] == 0 and again["reclosed"] is True, again
    assert again["sha"] == first["sha"] and again["trail"] == first["trail"]
    assert _git(repo, "rev-parse", "HEAD") == head and _count(repo) == count
    assert _git(repo, "status", "--porcelain") == ""
    assert not scratch.exists()


def test_a_reclose_with_no_scratch_param_at_all_is_answered_from_the_landed_close(repo, scratch):
    first = _close(repo, scratch)
    shutil.rmtree(scratch)
    out = asyncio.run(_handler({"tier": "scouts", "run_id": "r1", "topic_slug": "topic"}, repo / ".git"))
    assert out["ok"] is True and out["sha"] == first["sha"]


def test_an_unclosed_run_with_its_scratch_gone_is_still_refused(repo, tmp_path):
    gone = tmp_path / "gone"
    head = _git(repo, "rev-parse", "HEAD")
    out = _close(repo, gone)
    assert out["exit_code"] == 1 and out["committed"] is False
    assert "scratch_dir is not a directory" in out["error"]
    assert "ok" not in out and "reclosed" not in out
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_trail_with_no_landed_close_commit_is_still_refused(repo, scratch):
    first = _close(repo, scratch)
    shutil.rmtree(scratch)
    other = _close(repo, scratch, run_id="r2")
    assert other["exit_code"] == 1 and "scratch_dir is not a directory" in other["error"]

    trail = repo / first["trail"]
    stray = repo / "docs/research/topic/2026-01-01-other/trail.yaml"
    stray.parent.mkdir(parents=True)
    stray.write_text(f"run_id: {json.dumps('r3')}\n")
    out = _close(repo, scratch, run_id="r3")
    assert out["exit_code"] == 1 and "scratch_dir is not a directory" in out["error"]
    assert trail.is_file()


def test_an_unsafe_run_id_never_reaches_the_trail_lookup(repo, scratch):
    shutil.rmtree(scratch)
    out = _close(repo, scratch, run_id="../x")
    assert out["exit_code"] == 1 and "ok" not in out
