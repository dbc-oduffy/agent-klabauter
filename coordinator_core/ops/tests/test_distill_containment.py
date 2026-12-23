"""Refusals and acceptances of the shared distill containment check, on made-up trees only."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import _distill_containment as dc
from coordinator_core.ops.distill_scope import RUN_DIR_REL


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / "docs").mkdir()
    (root / "docs" / "a.md").write_text("a")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.md").write_text("v")
    (root / "out").symlink_to(outside, target_is_directory=True)
    (root / "out-file.md").symlink_to(outside / "victim.md")
    (root / "gitlink").symlink_to(root / ".git", target_is_directory=True)
    (root / "inside").symlink_to(root / "docs", target_is_directory=True)
    (root / "self").symlink_to(root, target_is_directory=True)
    return root


HOSTILE_PATHS = [
    "/etc/passwd",
    "C:\\Windows\\x",
    "C:x",
    "\\\\server\\share\\x",
    "\\rooted",
    "../outside/victim.md",
    "docs/../../outside",
    "docs\\..\\x",
    ".git",
    ".git/config",
    "docs/.GIT/x",
    "docs\\.git\\x",
    "a\0b",
    "",
    ".",
    None,
    7,
    "out/victim.md",
    "out/new.md",
    "out",
    "out-file.md",
    "gitlink/config",
    "self",
]


def _assert_refused(excinfo: pytest.ExceptionInfo, param: str) -> None:
    error = excinfo.value
    assert isinstance(error, ValueError)
    assert error.param == param
    assert param in str(error)
    assert str(error.path) in str(error)


@pytest.mark.parametrize("value", HOSTILE_PATHS)
def test_require_contained_refuses(repo: Path, value: object) -> None:
    with pytest.raises(dc.DistillPathError) as excinfo:
        dc.require_contained(repo, "p", value)
    _assert_refused(excinfo, "p")
    assert excinfo.value.path == value


@pytest.mark.parametrize("value", ["docs/a.md", "docs/new.md", "inside/a.md", "self/docs", ".gitignore"])
def test_require_contained_accepts_and_does_not_resolve(repo: Path, value: str) -> None:
    assert dc.require_contained(repo, "p", value) == repo / value


@pytest.mark.parametrize(
    "pattern",
    ["/etc/*", "C:*", "\\\\s\\h\\*", "../*", "docs/*/../x", ".git/*", "docs/*/.git", "out/*.md", "gitlink/*", "a\0*", "", None],
)
def test_require_glob_refuses(repo: Path, pattern: object) -> None:
    with pytest.raises(dc.DistillPathError) as excinfo:
        dc.require_glob(repo, "g", pattern)
    _assert_refused(excinfo, "g")


@pytest.mark.parametrize("pattern", ["docs/*.md", "*.md", "./*.md", "**/a.md", "inside/[ab].md", "docs/a.md"])
def test_require_glob_accepts(repo: Path, pattern: str) -> None:
    dc.require_glob(repo, "g", pattern)


@pytest.mark.parametrize(
    "name", ["out-file.md", "out/victim.md", "gitlink/HEAD", ".git/HEAD", "../outside/victim.md", "self"]
)
def test_require_match_refuses(repo: Path, name: str) -> None:
    with pytest.raises(dc.DistillPathError) as excinfo:
        dc.require_match(repo, "m", repo / name)
    _assert_refused(excinfo, "m")


def test_require_match_accepts(repo: Path) -> None:
    assert dc.require_match(repo, "m", repo / "inside" / "a.md") == repo / "inside" / "a.md"


@pytest.mark.parametrize("value", ["", ".", "..", ".git", ".GIT", "a/b", "a\\b", "/abs", "C:x", "a\n", None, 3])
def test_require_run_id_refuses(value: object) -> None:
    with pytest.raises(dc.DistillPathError) as excinfo:
        dc.require_run_id("run_id", value)
    _assert_refused(excinfo, "run_id")


def test_require_run_id_accepts() -> None:
    assert dc.require_run_id("run_id", "run-2026.01_a") == "run-2026.01_a"


def test_require_run_dir(repo: Path) -> None:
    assert dc.require_run_dir(repo, "run_id", "r1") == repo / RUN_DIR_REL / "r1"
    assert dc.require_run_dir(repo, "run_id", "r1", base="docs") == repo / "docs" / "r1"
    for run_id in ("..", "../x", "/abs", ".git"):
        with pytest.raises(dc.DistillPathError):
            dc.require_run_dir(repo, "run_id", run_id)


@pytest.mark.parametrize("target", ["outside", "inside", "git"])
def test_require_run_dir_refuses_a_symlinked_run_directory(repo: Path, target: str) -> None:
    base = repo / RUN_DIR_REL
    base.mkdir(parents=True)
    destination = {"outside": repo.parent / "outside", "inside": repo / "docs", "git": repo / ".git"}[target]
    (base / "r1").symlink_to(destination, target_is_directory=True)
    with pytest.raises(dc.DistillPathError) as excinfo:
        dc.require_run_dir(repo, "run_id", "r1")
    _assert_refused(excinfo, "run_id")


@pytest.mark.parametrize("base", ["..", "/tmp", "out", ".git"])
def test_require_run_dir_refuses_a_hostile_base(repo: Path, base: str) -> None:
    with pytest.raises(dc.DistillPathError):
        dc.require_run_dir(repo, "run_id", "r1", base=base)


def test_default_base_matches_distill_scope() -> None:
    assert dc.DEFAULT_RUN_DIR_BASE == RUN_DIR_REL


def test_require_repo_root_accepts_worktree_git_folder_and_linked_worktree(repo: Path) -> None:
    linked = repo.parent / "linked"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'linked'}\n")
    for root in (repo, repo / ".git", linked):
        assert dc.require_repo_root("repo_root", str(root)) == root


def test_require_repo_root_refuses(repo: Path) -> None:
    bogus = repo.parent / "bogus"
    bogus.mkdir()
    (bogus / ".git").write_text("not a pointer")
    headless = repo.parent / "headless" / ".git"
    headless.mkdir(parents=True)
    for value in (str(repo / "docs"), str(repo.parent / "missing"), str(bogus), str(headless), "", "a\0", None):
        with pytest.raises(dc.DistillPathError) as excinfo:
            dc.require_repo_root("repo_root", value)
        _assert_refused(excinfo, "repo_root")


def test_require_absolute_root(repo: Path) -> None:
    assert dc.require_absolute_root("repo_root", str(repo)) == repo
    for value in ("relative/dir", ".", "", "a\0", None):
        with pytest.raises(dc.DistillPathError) as excinfo:
            dc.require_absolute_root("repo_root", value)
        _assert_refused(excinfo, "repo_root")


def test_refusals_touch_nothing_outside(repo: Path) -> None:
    outside = repo.parent / "outside"
    for value in ("out/new.md", "../outside/new.md", str(outside / "new.md")):
        with pytest.raises(dc.DistillPathError):
            dc.require_contained(repo, "p", value)
    assert {p.name: p.read_text() for p in outside.iterdir()} == {"victim.md": "v"}
