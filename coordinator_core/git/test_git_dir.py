
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.git.git_dir import (  # noqa: E402
    checkout_is_shallow,
    resolve_git_common_dir,
)


def _git_dir(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return path


def test_shallow_file_in_plain_clone_is_shallow(tmp_path):
    dot_git = _git_dir(tmp_path / ".git")
    assert checkout_is_shallow(tmp_path) is False
    (dot_git / "shallow").write_text("0" * 40 + "\n", encoding="utf-8")
    assert checkout_is_shallow(tmp_path) is True


def test_linked_worktree_reads_the_common_dir_shallow_file(tmp_path):
    common = _git_dir(tmp_path / "main" / ".git")
    private = _git_dir(common / "worktrees" / "wt")
    (private / "commondir").write_text("../..\n", encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {private}\n", encoding="utf-8")

    assert checkout_is_shallow(worktree) is False
    (common / "shallow").write_text("0" * 40 + "\n", encoding="utf-8")
    assert checkout_is_shallow(worktree) is True


def test_no_git_dir_is_unknown_not_full(tmp_path):
    assert checkout_is_shallow(tmp_path) is None
    assert checkout_is_shallow(tmp_path / "missing") is None
    (tmp_path / ".git").write_text("not a pointer\n", encoding="utf-8")
    assert checkout_is_shallow(tmp_path) is None


def test_plain_clone_dot_git_dir_returned_as_is(tmp_path):
    repo_root = tmp_path
    dot_git = repo_root / ".git"
    dot_git.mkdir()

    assert resolve_git_common_dir(repo_root) == dot_git


def test_linked_worktree_absolute_gitdir_with_commondir_resolves_to_common(tmp_path):
    common_dir = tmp_path / "main" / ".git"
    private_gitdir = common_dir / "worktrees" / "wt"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    repo_root = tmp_path / "wt"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == common_dir


def test_linked_worktree_relative_commondir_returns_lexically_clean_path(tmp_path):
    """Regression pin: `resolve_git_common_dir` now runs its relative-
    `commondir` join through `os.path.normpath` (added alongside this
    test), so the returned `Path` carries no unresolved `..` segments — a
    bare `==` against `common_dir` must hold with NO normalization wrapper
    on either side. Explicit `".." not in result.parts` check below, on top
    of the sibling test above (now tightened to the same bare `==`), pins
    the collapse itself rather than relying on equality alone.

    This gap let a real defect ship: `lifecycle.main_worktree_root` derives
    the main worktree root via a bare `common_dir.parent` (its own
    negative-spec forbids `.resolve()`, assuming a lexically clean
    absolute path), so an unresolved `<main>/.git/worktrees/<name>/../..`
    silently mis-resolved the main worktree root by one directory level for
    every linked-worktree caller — including `compute_addressee_gate`'s
    own-repo self-identity check, which read MISMATCH for a legitimate
    own-repo memo pickup run from a worktree."""
    common_dir = tmp_path / "main" / ".git"
    private_gitdir = common_dir / "worktrees" / "wt"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    repo_root = tmp_path / "wt"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    result = resolve_git_common_dir(repo_root)
    assert result == common_dir
    assert ".." not in result.parts


def test_linked_worktree_commondir_absolute_form(tmp_path):
    common_dir = tmp_path / "main" / ".git"
    private_gitdir = tmp_path / "main" / ".git" / "worktrees" / "wt"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text(f"{common_dir}\n", encoding="utf-8")

    repo_root = tmp_path / "wt"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == common_dir


def test_separate_git_dir_absolute_no_commondir_returns_private_gitdir(tmp_path):
    gitdir = tmp_path / "elsewhere" / "repo.git"
    gitdir.mkdir(parents=True)

    repo_root = tmp_path / "worktree"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == gitdir


def test_submodule_relative_gitdir_resolves_against_repo_root(tmp_path):
    """The sharpest trap named in the brief: a RELATIVE `gitdir:` pointer
    (the submodule form) must be resolved against `repo_root`, not against
    `.git`'s own parent (which is the same thing here, but the point is the
    resolver must not treat the relative path as absolute-only)."""
    superproject = tmp_path / "super"
    modules_dir = superproject / ".git" / "modules" / "sub"
    modules_dir.mkdir(parents=True)

    repo_root = superproject / "sub"
    repo_root.mkdir()
    (repo_root / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")

    resolved = resolve_git_common_dir(repo_root)
    assert resolved == modules_dir
    assert resolved.is_absolute()


def test_submodule_relative_gitdir_no_commondir_private_is_common(tmp_path):
    superproject = tmp_path / "super"
    modules_dir = superproject / ".git" / "modules" / "sub"
    modules_dir.mkdir(parents=True)
    assert not (modules_dir / "commondir").exists()

    repo_root = superproject / "sub"
    repo_root.mkdir()
    (repo_root / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == modules_dir


def test_gitdir_pointer_tolerates_trailing_whitespace_and_newline(tmp_path):
    gitdir = tmp_path / "elsewhere" / "repo.git"
    gitdir.mkdir(parents=True)

    repo_root = tmp_path / "worktree"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {gitdir}   \n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == gitdir


def test_missing_dot_git_fails_open_to_literal_join(tmp_path):
    repo_root = tmp_path
    assert resolve_git_common_dir(repo_root) == repo_root / ".git"


def test_garbage_pointer_content_fails_open_to_literal_join(tmp_path):
    repo_root = tmp_path
    (repo_root / ".git").write_text("not a gitdir pointer at all\n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == repo_root / ".git"


def test_empty_gitdir_pointer_value_fails_open_to_literal_join(tmp_path):
    repo_root = tmp_path
    (repo_root / ".git").write_text("gitdir: \n", encoding="utf-8")

    assert resolve_git_common_dir(repo_root) == repo_root / ".git"


def test_resolver_never_raises_on_unreadable_dot_git(tmp_path):
    repo_root = tmp_path
    unreachable_root = tmp_path / "does-not-exist" / "nested"

    resolved = resolve_git_common_dir(unreachable_root)
    assert resolved == unreachable_root / ".git"
