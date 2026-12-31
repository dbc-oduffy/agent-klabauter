"""upstream_behind.remedy_for / check_cached: one recompute per (HEAD, upstream, index) key change, none on an unchanged key."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import upstream_behind
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


def commit(root: Path, name: str) -> str:
    (root / name).write_text(name + "\n", encoding="utf-8", newline="\n")
    git(root, "add", name)
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", name)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def diverged(tmp_path: Path) -> Path:
    """A repo whose branch is one ahead and one behind its upstream, with the shared file dirty so no self-merge happens."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    commit(root, "seed")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(root, "remote", "add", "origin", str(origin))
    git(root, "push", "-q", "-u", "origin", "HEAD")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    commit(other, "shared.txt")
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")
    commit(root, "mine.txt")
    (root / "shared.txt").write_text("dirty\n", encoding="utf-8", newline="\n")
    upstream_behind._MEMO.clear()
    upstream_behind._INDEX_PATHS.clear()
    return root


def count_git(monkeypatch) -> list:
    calls: list = []
    real = upstream_behind._git

    def counting(root, args, **kw):
        calls.append(list(args))
        return real(root, args, **kw)

    monkeypatch.setattr(upstream_behind, "_git", counting)
    return calls


def test_unchanged_key_spawns_nothing_after_the_first_pass(diverged, monkeypatch) -> None:
    calls = count_git(monkeypatch)
    first = upstream_behind.remedy_for(diverged, "run-1")
    assert first.state == upstream_behind.DIVERGED and first.remedy["collisions"] == {"shared.txt": []}
    assert any(a[:2] == ["--no-optional-locks", "status"] for a in calls)
    calls.clear()
    for _ in range(2):
        assert upstream_behind.remedy_for(diverged, "run-1") == first
        assert upstream_behind.check_cached(diverged, "run-1") == first
    assert calls == []


def test_the_tick_probe_never_passes_untracked_all_but_the_land_probe_does(diverged, monkeypatch) -> None:
    calls = count_git(monkeypatch)
    upstream_behind.remedy_for(diverged, "run-1")
    statuses = [a for a in calls if "status" in a]
    assert statuses and all("-uall" not in a and "--untracked-files=all" not in a for a in statuses)
    assert all(a[0] == "--no-optional-locks" for a in statuses)
    calls.clear()
    upstream_behind._dirty_paths(diverged)
    assert calls == [["status", "--porcelain=v1", "-z", "-uall"]]


def test_each_key_input_change_recomputes_exactly_once(diverged, monkeypatch) -> None:
    calls = count_git(monkeypatch)
    upstream_behind.remedy_for(diverged, "run-1")

    def recomputes() -> int:
        """Recompute count over a pair of calls: each full `check` runs exactly one `rev-list --left-right --count`."""
        calls.clear()
        upstream_behind.remedy_for(diverged, "run-1")
        upstream_behind.remedy_for(diverged, "run-1")
        return sum(1 for a in calls if "rev-list" in a)

    assert recomputes() == 0
    (diverged / "x.txt").write_text("x\n", encoding="utf-8")
    git(diverged, "add", "x.txt")
    assert recomputes() == 1
    assert recomputes() == 0
    commit(diverged, "more.txt")
    assert recomputes() == 1
    assert recomputes() == 0
    git(diverged, "update-ref", "refs/remotes/origin/" + git(diverged, "rev-parse", "--abbrev-ref", "HEAD"), git(diverged, "rev-parse", "HEAD~1"))
    assert recomputes() == 1
    assert recomputes() == 0


def test_a_dirty_untracked_directory_entry_covers_the_paths_under_it(diverged, monkeypatch) -> None:
    other_dir = diverged / "pkg"
    other_dir.mkdir()
    (other_dir / "a.txt").write_text("a\n", encoding="utf-8")
    monkeypatch.setattr(upstream_behind, "_names", lambda root, args: frozenset({"pkg/a.txt"}))
    remedy = upstream_behind.diverged_remedy(diverged, "refs/heads/none", "up", "run-1", untracked_all=False)
    assert list(remedy["collisions"]) == ["pkg/a.txt"] and "shared-tree" not in remedy["routes"]
    assert upstream_behind._covered("pkg/a.txt", frozenset({"pkg/"})) is True
    assert upstream_behind._covered("pkgx/a.txt", frozenset({"pkg/"})) is False


def test_an_unreadable_key_is_not_memoised(tmp_path, monkeypatch) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    assert upstream_behind.state_key(root) is None
    assert upstream_behind.remedy_for(root, "r").state == upstream_behind.NONE
