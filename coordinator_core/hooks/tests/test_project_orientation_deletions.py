"""What session start tells a repo about the files the automatic deleters removed."""

from __future__ import annotations

import json
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import coordinator_core.hooks.project_orientation  # noqa: F401 -- registers the op
from coordinator_core.testing import git_setup
from coordinator_core.ipc import _REGISTRY
from coordinator_core.ops import deletion_log
from coordinator_core.win_portability import no_console_creationflags


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    po = coordinator_core.hooks.project_orientation
    monkeypatch.setattr(po, "_launch_scratch_hygiene", lambda root, params: False)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=root, check=True, capture_output=True, **no_console_creationflags(),
    )


def _commit(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    _git(root, "add", "-f", "--", *names)
    _git(root, "commit", "-q", "-m", "add")


def _row(path: str, *, age_days: float = 0, **fields) -> dict:
    ts = datetime.now(timezone.utc) - timedelta(days=age_days)
    return {
        "ts": ts.isoformat(), "event": "deleting", "path": path, "named_by": [],
        "lookup_error": None, "tracked": [], "tracked_changed": [], **fields,
    }


def _log(root, *rows) -> None:
    assert deletion_log.append_rows(root, rows)


def _context(root: Path) -> str:
    handler = _REGISTRY["hooks.project_orientation"]
    res = handler({"payload": {"cwd": str(root), "env": {}, "source": "startup"}})
    return res["hookSpecificOutput"]["additionalContext"]


def _deletion_lines(root: Path) -> "list[str]":
    return [x for x in _context(root).splitlines() if "Scratch cleanup" in x]


def test_an_entry_tracked_code_names_is_reported_with_file_and_line(repo):
    _log(repo, _row("scratch/likeness", named_by=["tools/run.py:3"]))
    (line,) = _deletion_lines(repo)
    assert "scratch/likeness (tools/run.py:3)" in line
    assert deletion_log.LOG_RELPATH in line


def test_more_than_five_names_are_counted_newest_first(repo):
    _log(repo, *[_row(f"scratch/e{i}", age_days=1 - i / 10, named_by=["a.py:1"]) for i in range(7)])
    (line,) = _deletion_lines(repo)
    assert "deleted 7 entries" in line and "and 2 more" in line
    assert line.index("scratch/e6") < line.index("scratch/e2")
    assert "scratch/e1 " not in line


def test_tracked_files_get_the_restore_command_and_edits_are_named_apart(repo):
    names = ["scratch/likeness/a.py", "scratch/likeness/b c.py"]
    _commit(repo, *names)
    for name in names:
        (repo / name).unlink()
    _log(repo, _row("scratch/likeness", tracked=names, tracked_changed=[names[1]]))
    (line,) = _deletion_lines(repo)
    assert "uncommitted" in line and "move them out of scratch/" in line
    assert "restore -- scratch/likeness (then" in line
    assert line.split("Edits that git cannot restore: ")[1].startswith(names[1])


def test_a_file_back_on_disk_is_left_out_and_not_restored_over(repo):
    names = ["scratch/likeness/a.py", "scratch/likeness/b c.py"]
    _commit(repo, *names)
    (repo / names[1]).unlink()
    _log(repo, _row("scratch/likeness", tracked=names))
    (line,) = _deletion_lines(repo)
    assert "a.py" not in line
    assert f"restore -- {shlex.quote(names[1])} (then" in line


def test_a_committed_deletion_is_left_out(repo):
    names = ["scratch/likeness/a.py", "scratch/gone/c.py"]
    _commit(repo, *names)
    (repo / names[0]).unlink()
    _git(repo, "rm", "-q", "--", names[1])
    _git(repo, "commit", "-q", "-m", "rm")
    _log(repo, _row("scratch/likeness", tracked=[names[0]]), _row("scratch/gone", tracked=[names[1]]))
    (line,) = _deletion_lines(repo)
    assert "scratch/gone" not in line and "restore -- scratch/likeness (then" in line


def test_an_unreadable_index_shows_the_paths_without_the_command(repo):
    _log(repo, _row("scratch/likeness", tracked=["scratch/likeness/a.py"]))
    (repo / ".git" / "index").write_bytes(b"not an index")
    (line,) = _deletion_lines(repo)
    assert "scratch/likeness/a.py" in line and "restore --" not in line and "Restore:" not in line


def test_unchecked_deletions_are_counted_and_named(repo):
    _log(repo, _row("scratch/x", lookup_error="timeout"), _row("scratch/y", tracked="unknown"))
    (line,) = _deletion_lines(repo)
    assert "2 deletions could not be checked" in line
    assert "scratch/x" in line and "scratch/y" in line


def test_a_settings_home_row_is_counted_as_not_logged(repo, tmp_path):
    _log(None, _row("scratch/x", repo=str(repo)), _row("scratch/other", repo=str(tmp_path / "elsewhere")))
    (line,) = _deletion_lines(repo)
    assert "1 deletion could not be logged here: scratch/x" in line


def test_an_old_row_and_a_quiet_row_add_nothing(repo):
    _log(repo, _row("scratch/old", age_days=8, named_by=["a.py:1"]), _row("scratch/quiet"))
    assert _deletion_lines(repo) == []


def test_a_missing_log_adds_nothing(repo):
    assert _deletion_lines(repo) == []
