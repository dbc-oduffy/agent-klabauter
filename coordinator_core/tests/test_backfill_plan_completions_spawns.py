"""Pins for scripts/backfill_plan_completions.py over a temp repo with a dated history."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core import plan_completion_ledger as led
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backfill_plan_completions.py"
_NOW = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)


def _load():
    spec = importlib.util.spec_from_file_location("backfill_plan_completions_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ago(days: int) -> str:
    return (_NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(days: int) -> str:
    return _ago(days)[:10]


def _git(repo: Path, *args: str, days_ago: int = 0) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": _ago(days_ago), "GIT_COMMITTER_DATE": _ago(days_ago)}
    res = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false",
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.stdout.strip()


def _rel(name: str) -> str:
    return f"docs/plans/{name}.md"


def _plan(repo: Path, name: str, status: str, completed: str = "") -> bytes:
    path = repo / _rel(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"completed: {completed}\n" if completed else ""
    data = f"---\ntitle: {name}\nstatus: {status}\n{extra}---\nbody of {name}\n".encode("utf-8")
    path.write_bytes(data)
    return data


def _commit(repo: Path, days_ago: int, message: str) -> str:
    _git(repo, "add", "docs", days_ago=days_ago)
    _git(repo, "commit", "-q", "-m", message, days_ago=days_ago)
    return _git(repo, "rev-parse", "HEAD")


def _rows(repo: Path) -> dict:
    lines = (repo / led.LEDGER).read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    by_plan = {r["plan"]: r for r in rows}
    assert len(by_plan) == len(rows), "a plan got two rows"
    return by_plan


def test_backfill_dates_each_completion_by_the_commit_that_made_it(tmp_path: Path) -> None:
    repo = tmp_path
    _git(repo, "init", "-q", "-b", "main")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "seed.txt", days_ago=20)
    _git(repo, "commit", "-q", "-m", "seed", days_ago=20)

    for name in ("flipped", "shadowed", "reopened"):
        _plan(repo, name, "approved")
    _commit(repo, 18, "draft plans")
    _git(repo, "branch", "side")

    flipped_bytes = _plan(repo, "flipped", "landed")
    flip_sha = _commit(repo, 15, "flip")
    _plan(repo, "shadowed", "landed")
    shadow_sha = _commit(repo, 12, "land shadowed")
    _plan(repo, "reopened", "landed")
    _commit(repo, 11, "land reopened")
    _plan(repo, "reopened", "executing")
    _commit(repo, 10, "reopen")
    closed_bytes = _plan(repo, "closed-by-close", "implemented")
    _commit(repo, 9, "close")
    _plan(repo, "late", "landed", completed=_day(30))
    late_sha = _commit(repo, 8, "late commit")
    _plan(repo, "near", "landed", completed=_day(8))
    near_sha = _commit(repo, 7, "near commit")

    _git(repo, "checkout", "-q", "side")
    _plan(repo, "shadowed", "executing")
    _plan(repo, "side-only", "approved")
    _commit(repo, 6, "older copy, later date")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-X", "ours", "-m", "merge side", "side", days_ago=5)

    _git(repo, "checkout", "-q", "--orphan", "root")
    _git(repo, "rm", "-rq", "--cached", ".")
    for path in (repo / "docs" / "plans").glob("*.md"):
        path.unlink()
    (repo / _rel("flipped")).write_bytes(flipped_bytes)
    _plan(repo, "only-through-root", "landed")
    _git(repo, "add", "docs", days_ago=3)
    _git(repo, "commit", "-q", "-m", "parentless", days_ago=3)
    _git(repo, "checkout", "-q", "-f", "main")
    _git(repo, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "merge root", "root", days_ago=2)

    led.append_row(
        repo,
        led.make_row(_rel("closed-by-close"), "implemented", _ago(9), "f" * 40, closed_bytes, None, []),
    )

    backfill = _load().backfill
    counts = backfill(repo, 45)
    rows = _rows(repo)

    assert counts["appended"] == 4
    assert set(rows) == {_rel(n) for n in ("flipped", "shadowed", "closed-by-close", "late", "near")}
    assert (rows[_rel("flipped")]["completing_sha"], rows[_rel("flipped")]["completed_at"]) == (flip_sha, _ago(15))
    assert (rows[_rel("shadowed")]["completing_sha"], rows[_rel("shadowed")]["completed_at"]) == (shadow_sha, _ago(12))
    assert rows[_rel("shadowed")]["status"] == "landed"
    assert rows[_rel("closed-by-close")]["completing_sha"] == "f" * 40
    assert rows[_rel("late")]["completing_sha"] == late_sha
    assert rows[_rel("late")]["completed_at"] == f"{_day(30)}T00:00:00Z"
    assert (rows[_rel("near")]["completing_sha"], rows[_rel("near")]["completed_at"]) == (near_sha, _ago(7))

    before = (repo / led.LEDGER).read_bytes()
    assert backfill(repo, 45)["appended"] == 0
    assert (repo / led.LEDGER).read_bytes() == before


def test_a_failed_cat_file_stops_the_backfill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load()
    failed = SimpleNamespace(ok=False, timed_out=True, stderr="")
    monkeypatch.setattr(module, "run_git", lambda *_a, **_k: failed)
    with pytest.raises(SystemExit, match="cat-file failed"):
        module.read_blobs(tmp_path, [(_rel("a"), "HEAD", "")])
