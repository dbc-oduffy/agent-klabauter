"""`ceremony.commit_v2` spawns no git on the common landing shapes.

Pins the full path's commit leg at zero `run_git` calls: its three sites (`ls-tree`, `check-ignore`,
`log`) run only for untracked directories, declared deletions that are ignored, and a retried
landing. A landing that adds a spawn to the plain shape fails here.
"""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _git(repo, *args):
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **_NOWIN
    ).stdout


def _w(path, text) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "work/p")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "commit.gpgsign", "false")
    _w(r / "a.txt", "one\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def test_two_plain_landings_make_zero_run_git_calls(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    real = commit_v2.run_git

    def counting(argv, *args, **kwargs):
        calls.append(list(argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(commit_v2, "run_git", counting)

    _w(repo / "a.txt", "two\n")
    first = commit_v2._handler({"paths": ["a.txt"], "message": "edit a"}, repo_root=repo / ".git")
    _w(repo / "b.txt", "new\n")
    _git(repo, "add", "b.txt")
    second = commit_v2._handler(
        {"paths": ["b.txt"], "message": "add b", "ignored_untracked": []},
        repo_root=repo / ".git",
    )

    assert first["committed"] is True, first
    assert second["committed"] is True, second
    assert calls == []


def test_a_new_file_held_by_the_index_needs_no_check_ignore(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    real = commit_v2.run_git

    def counting(argv, *args, **kwargs):
        calls.append(list(argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(commit_v2, "run_git", counting)

    _w(repo / "c.txt", "new\n")
    _git(repo, "add", "c.txt")
    out = commit_v2._handler({"paths": ["c.txt"], "message": "add c"}, repo_root=repo / ".git")

    assert out["committed"] is True, out
    assert calls == []


def test_a_new_file_outside_the_index_the_matcher_decides_needs_no_check_ignore(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    real = commit_v2.run_git

    def counting(argv, *args, **kwargs):
        calls.append(list(argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(commit_v2, "run_git", counting)

    _w(repo / "d.txt", "new\n")
    out = commit_v2._handler({"paths": ["d.txt"], "message": "add d"}, repo_root=repo / ".git")

    assert out["committed"] is True, out
    assert calls == []


def test_a_new_file_the_matcher_declines_costs_exactly_one_check_ignore(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    real = commit_v2.run_git

    def counting(argv, *args, **kwargs):
        calls.append(list(argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(commit_v2, "run_git", counting)

    # A POSIX character class is a shape the in-process ignore matcher declines (a gap).
    _w(repo / ".gitignore", "[[:digit:]]*.log\n")
    _w(repo / "d.txt", "new\n")
    out = commit_v2._handler({"paths": ["d.txt"], "message": "add d"}, repo_root=repo / ".git")

    assert out["committed"] is True, out
    assert [c[c.index("--no-optional-locks") + 1] for c in calls] == ["check-ignore"]
