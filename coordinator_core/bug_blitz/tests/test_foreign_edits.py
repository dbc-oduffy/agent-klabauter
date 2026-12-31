"""foreign_edits: foreign dirty paths and holder naming in the shared tree."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.bug_blitz import foreign_edits
from coordinator_core.testing import git_setup
from coordinator_core.bug_blitz.foreign_edits import UNATTRIBUTED, foreign_dirty, holders_of
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        **no_console_creationflags(),
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "own.py").write_text("OWN = 'head'\n")
    (root / "pkg" / "other.py").write_text("OTHER = 'head'\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_foreign_dirty_excludes_own_and_counts_untracked(repo):
    (repo / "pkg" / "own.py").write_text("OWN = 'edited'\n")
    (repo / "pkg" / "other.py").write_text("OTHER = 'edited'\n")
    (repo / "pkg" / "new.py").write_text("NEW = 1\n")
    assert sorted(foreign_dirty(repo, ["pkg/own.py"])) == ["pkg/new.py", "pkg/other.py"]
    assert foreign_dirty(repo, [str(repo / "pkg" / "own.py")]) != foreign_dirty(repo, [])
    assert "pkg/own.py" not in foreign_dirty(repo, [str(repo / "pkg" / "own.py")])


def test_foreign_dirty_clean_tree_is_empty(repo):
    assert foreign_dirty(repo, []) == []


def test_foreign_dirty_reports_the_shared_tree_with_one_git_spawn(repo, monkeypatch):
    (repo / "pkg" / "other.py").write_text("OTHER = 'peer dirt'\n")
    spawns = []
    real = foreign_edits.run_git
    monkeypatch.setattr(foreign_edits, "run_git", lambda *a, **k: spawns.append(a[0]) or real(*a, **k))
    assert foreign_dirty(repo, []) == ["pkg/other.py"]
    assert len(spawns) == 1 and spawns[0][0] == "status"


def test_foreign_dirty_git_failure_is_empty_by_default_and_raises_when_strict(tmp_path):
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    assert foreign_dirty(not_a_repo, []) == []
    with pytest.raises(RuntimeError):
        foreign_dirty(not_a_repo, [], strict=True)


def test_foreign_dirty_rename_source_is_not_a_path(repo):
    _git(repo, "mv", "pkg/other.py", "pkg/moved.py")
    assert sorted(foreign_dirty(repo, [])) == ["pkg/moved.py"]


def test_holders_of_maps_contested_and_unattributed(repo, monkeypatch):
    import coordinator_core.session.scope as scope

    monkeypatch.setattr(
        scope, "contested_by_live_peers", lambda paths, sid, cwd=None: {"pkg/a.py": ["peer-1", "peer-2"]}
    )
    got = holders_of(repo, ["pkg/a.py", "pkg/b.py"], "me")
    assert got == {"pkg/a.py": ["peer-1", "peer-2"], "pkg/b.py": [UNATTRIBUTED]}


def test_holders_of_none_is_unattributed_everywhere(repo, monkeypatch):
    import coordinator_core.session.scope as scope

    monkeypatch.setattr(scope, "contested_by_live_peers", lambda paths, sid, cwd=None: None)
    assert holders_of(repo, ["pkg/a.py", "pkg/b.py"], "") == {
        "pkg/a.py": [UNATTRIBUTED],
        "pkg/b.py": [UNATTRIBUTED],
    }
