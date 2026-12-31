"""SessionStart names a structural-index refresh that failed, never finished or is old, and stays silent otherwise."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.hooks import project_orientation as po


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _render(root: Path, last=None, checked_hours=None, env=None) -> str:
    index = root / ".structural-index"
    index.mkdir()
    if last is not None:
        (index / "refresh-last.json").write_text(json.dumps(last), encoding="utf-8")
    if checked_hours is not None:
        (index / "status.json").write_text(json.dumps({"checked_at": _ago(checked_hours)}), encoding="utf-8")
    out: list[str] = []
    po._structural_index_banner(out, env or {}, str(root))
    return "".join(out)


def _pushed(monkeypatch, hours_ago) -> None:
    moved = None if hours_ago is None else time.time() - hours_ago * 3600
    monkeypatch.setattr(po, "_pushed_branch_moved_at", lambda root: moved)


FAILED = {"started_at": _ago(1), "finished_at": _ago(1), "exit_code": 1,
          "stderr_tail": ["  File x", "ModuleNotFoundError: No module named 'tree_sitter'"]}


def test_failed_refresh_is_named_with_its_reason_and_the_last_good_age(tmp_path):
    text = _render(tmp_path, FAILED, checked_hours=50)
    assert "failed (exit 1: ModuleNotFoundError: No module named 'tree_sitter')" in text
    assert "last good one 50h ago" in text and text.count("\n") == 1


def test_failed_refresh_without_any_good_one_says_so(tmp_path):
    assert "no good one on record" in _render(tmp_path, FAILED)


def test_unfinished_refresh_is_named_only_after_three_hours(tmp_path):
    pending = {"started_at": _ago(5), "finished_at": None, "exit_code": None, "pending": True}
    assert "started 5h ago never finished" in _render(tmp_path, pending, checked_hours=30)


def test_running_refresh_is_silent(tmp_path):
    assert _render(tmp_path, {"started_at": _ago(1), "exit_code": None, "pending": True}, checked_hours=30) == ""


@pytest.mark.parametrize("last", [None, {"exit_code": 0}, {"exit_code": 3}, {"exit_code": None, "deferred": "memory"}])
def test_index_older_than_the_last_push_is_stale_whatever_the_last_receipt(tmp_path, monkeypatch, last):
    _pushed(monkeypatch, 5)
    assert "stale, last good one 30h ago" in _render(tmp_path, last, checked_hours=30)


@pytest.mark.parametrize("pushed", [40, None])
def test_old_index_is_silent_when_nothing_was_pushed_since(tmp_path, monkeypatch, pushed):
    _pushed(monkeypatch, pushed)
    assert _render(tmp_path, {"exit_code": 0}, checked_hours=30) == ""


def test_push_time_is_read_from_the_branchs_ref_log(tmp_path):
    git = tmp_path / ".git"
    log = git / "logs" / "refs" / "remotes" / "origin" / "day" / "one"
    log.parent.mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/day/one\n", encoding="utf-8", newline="\n")
    (git / "objects").mkdir()
    (git / "refs").mkdir()
    log.write_text(
        f"{'0' * 40} {'a' * 40} A B <a@example.invalid> 1700000000 +0000\tfetch\n"
        f"{'a' * 40} {'b' * 40} A B <a@example.invalid> 1700000500 -0500\tupdate by push\n",
        encoding="utf-8", newline="\n",
    )
    assert po._pushed_branch_moved_at(str(tmp_path)) == 1700000500.0
    log.unlink()
    assert po._pushed_branch_moved_at(str(tmp_path)) is None


def test_current_index_is_silent(tmp_path):
    assert _render(tmp_path, {"exit_code": 0}, checked_hours=2) == ""


def test_repository_without_an_index_is_silent(tmp_path):
    out: list[str] = []
    po._structural_index_banner(out, {}, str(tmp_path))
    po._structural_index_banner(out, {}, None)
    assert out == []


def test_unreadable_files_are_silent(tmp_path):
    (tmp_path / ".structural-index").mkdir()
    (tmp_path / ".structural-index" / "refresh-last.json").write_text("{", encoding="utf-8")
    (tmp_path / ".structural-index" / "status.json").write_text("[]", encoding="utf-8")
    out: list[str] = []
    po._structural_index_banner(out, {}, str(tmp_path))
    assert out == []


def test_switched_off_refresh_is_silent(tmp_path):
    assert _render(tmp_path, FAILED, checked_hours=50, env={"COORDINATOR_STRUCTURAL_INDEX_REFRESH_OFF": "1"}) == ""
