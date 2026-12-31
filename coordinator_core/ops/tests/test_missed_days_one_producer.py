"""The weekly brief and changelog.backfill_gaps report the same missed days from one producer."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import changelog_ops
from coordinator_core.testing import git_setup
from coordinator_core.workweek_complete import brief as wwc_brief
from coordinator_core.workweek_complete.brief_inputs import BriefInputs

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TODAY = datetime.date.today()


def _day(ago: int) -> str:
    return (TODAY - datetime.timedelta(days=ago)).isoformat()


def _git(repo: Path, *args: str, when: str | None = None) -> None:
    env = dict(os.environ)
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{when}T12:00:00"
    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _commit(repo: Path, subject: str, ago: int) -> None:
    _git(repo, "commit", "-q", "--allow-empty", "-m", subject, when=_day(ago))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    monkeypatch.setenv("COORDINATOR_MACHINE", "probe")
    monkeypatch.setattr(wwc_brief, "resolve_operator_config", lambda env=None: None)
    monkeypatch.setattr(
        wwc_brief, "compute_brief_inputs", lambda *a, **k: BriefInputs(repo_root=root.as_posix())
    )
    return root


@pytest.fixture
def gappy(repo: Path) -> Path:
    """HEADER this week; a gap older than it, a covered day and a side-branch day."""
    week = repo / "state" / "week-changelog"
    week.mkdir(parents=True)
    (week / "HEADER.md").write_text(f"**Week starting:** {_day(6)}\n", encoding="utf-8")
    _commit(repo, "old work", 30)
    _commit(repo, "covered", 4)
    (week / f"{_day(4)}.md").write_text("block, no daily summary\n", encoding="utf-8")
    _commit(repo, "chore(week-changelog): daily block 2026-01-01", 3)
    _git(repo, "switch", "-q", "-c", "side")
    _commit(repo, "side work", 2)
    _git(repo, "switch", "-q", "main")
    return repo


def _backfill(repo: Path, **params) -> dict:
    return asyncio.run(
        changelog_ops._backfill_gaps_handler(params, repo_root=repo / ".git")
    )


def _brief(capsys) -> dict:
    assert wwc_brief.main([]) == 0
    return json.loads(capsys.readouterr().out)


def _days_of(paths: list[str]) -> list[str]:
    return sorted(re.match(r"\d{4}-\d{2}-\d{2}", Path(p).name).group() for p in paths)


def _tree(repo: Path) -> dict[str, bytes]:
    return {
        p.relative_to(repo).as_posix(): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }


def test_brief_and_default_dry_run_agree_and_write_nothing(gappy: Path, capsys) -> None:
    before = _tree(gappy)
    envelope = _brief(capsys)
    result = _backfill(gappy, dry_run=True)
    assert envelope["missed_days"] == [_day(30), _day(2)]
    assert _days_of(result["backfilled"]) == envelope["missed_days"]
    assert _tree(gappy) == before


def test_a_real_backfill_clears_every_reported_day(gappy: Path, capsys) -> None:
    written = _backfill(gappy)["backfilled"]
    assert _days_of(written) == [_day(30), _day(2)]
    side = next(p for p in written if _day(2) in p)
    assert "side work" in Path(side).read_text(encoding="utf-8")
    assert _backfill(gappy)["backfilled"] == []
    assert _brief(capsys)["missed_days"] == []


def test_a_day_of_an_archived_week_is_written_into_that_directory(gappy: Path) -> None:
    week = gappy / "archive" / "week-changelogs" / _day(32)
    week.mkdir(parents=True)
    written = _backfill(gappy)["backfilled"]
    assert week / f"{_day(30)}-probe-backfill.md" in map(Path, written)
    assert gappy / "state" / "week-changelog" / f"{_day(2)}-probe-backfill.md" in map(Path, written)


def test_through_bounds_the_days(gappy: Path) -> None:
    assert _days_of(_backfill(gappy, dry_run=True, through=_day(10))["backfilled"]) == [_day(30)]


def test_no_header_and_no_dated_file_is_empty(repo: Path, capsys) -> None:
    _commit(repo, "work", 3)
    assert _brief(capsys)["missed_days"] == []
    assert _backfill(repo, dry_run=True)["backfilled"] == []


def test_explicit_windows_need_no_header(repo: Path) -> None:
    _commit(repo, "work", 3)
    result = _backfill(repo, dry_run=True, **{"from": _day(5)})
    assert _days_of(result["backfilled"]) == [_day(3)]


def test_one_git_log_covers_the_window(gappy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real = changelog_ops._run_git_log
    monkeypatch.setattr(
        changelog_ops, "_run_git_log", lambda *a: calls.append(a) or real(*a)
    )
    _backfill(gappy, dry_run=True)
    assert len(calls) == 1


def test_a_failed_read_is_reported_not_emptied(
    gappy: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def boom(*args):
        raise OSError("no git")

    monkeypatch.setattr(changelog_ops, "_run_git_log", boom)
    envelope = _brief(capsys)
    assert envelope["missed_days"] is None and "no git" in envelope["missed_days_error"]
    assert "no git" in _backfill(gappy, dry_run=True)["error"]
