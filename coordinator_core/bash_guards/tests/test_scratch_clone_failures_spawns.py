"""scratch_clone_failures with an injected git runner: UNREADABLE on rc != 0 or a raised OSError,
[] for a clean repo."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from coordinator_core.bash_guards._unborn_scratch_repo import UNPUSHED, clone_failure, clone_failures, scratch_clone_failures
from coordinator_core.testing import git_setup
from pathlib import Path

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


def _real_git(args, cwd) -> tuple[int, str]:
    out = git_setup.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.returncode, out.stdout


def _g(cwd, *args) -> str:
    rc, out = _real_git(
        ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "-c", "tag.gpgsign=false", *args], str(cwd))
    assert rc == 0, args
    return out.strip()


def _origin_and_clone(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _g(origin, "init", "-q", "-b", "main")
    _g(origin, "commit", "-q", "--allow-empty", "-m", "one")
    (tmp_path / ".git").mkdir()
    clone = tmp_path / "scratch" / "c"
    clone.parent.mkdir()
    _g(tmp_path, "clone", "-q", str(origin), str(clone))
    return origin, clone


def test_detached_head_at_pushed_commit_is_recoverable(tmp_path: Path) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _g(clone, "checkout", "-q", "--detach", "HEAD")
    assert scratch_clone_failures(str(clone), _real_git) == []


def test_local_tag_on_remote_but_not_under_remotes_is_recoverable(tmp_path: Path) -> None:
    origin, clone = _origin_and_clone(tmp_path)
    _g(clone, "checkout", "-q", "--detach", "HEAD")
    _g(clone, "commit", "-q", "--allow-empty", "-m", "side")
    _g(clone, "tag", "backup/x")
    _g(clone, "push", "-q", "origin", "refs/tags/backup/x")
    _g(clone, "checkout", "-q", "main")
    assert _g(clone, "rev-list", "--max-count=1", "--tags", "--not", "--remotes")
    assert scratch_clone_failures(str(clone), _real_git) == []


def test_unpushed_commit_stays_unpushed(tmp_path: Path) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _g(clone, "commit", "-q", "--allow-empty", "-m", "local")
    assert scratch_clone_failures(str(clone), _real_git) == [UNPUSHED]


def test_unpushed_tag_stays_unpushed(tmp_path: Path) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _g(clone, "checkout", "-q", "--detach", "HEAD")
    _g(clone, "commit", "-q", "--allow-empty", "-m", "side")
    _g(clone, "tag", "lost")
    _g(clone, "checkout", "-q", "main")
    assert scratch_clone_failures(str(clone), _real_git) == [UNPUSHED]


def test_annotated_tag_on_remote_is_recoverable(tmp_path: Path) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _g(clone, "checkout", "-q", "--detach", "HEAD")
    _g(clone, "commit", "-q", "--allow-empty", "-m", "side")
    _g(clone, "tag", "-a", "-m", "ann", "backup/ann")
    _g(clone, "push", "-q", "origin", "refs/tags/backup/ann")
    _g(clone, "checkout", "-q", "main")
    assert scratch_clone_failures(str(clone), _real_git) == []


def test_unreachable_origin_stays_unpushed(tmp_path: Path) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _g(clone, "checkout", "-q", "--detach", "HEAD")
    _g(clone, "commit", "-q", "--allow-empty", "-m", "side")
    _g(clone, "tag", "lost")
    _g(clone, "checkout", "-q", "main")
    _g(clone, "remote", "set-url", "origin", str(tmp_path / "gone"))
    assert scratch_clone_failures(str(clone), _real_git) == [UNPUSHED]


def _committed(clone: Path) -> None:
    (clone / "src" / "deep").mkdir(parents=True)
    (clone / "src" / "deep" / "f.txt").write_text("one\n", encoding="utf-8")
    (clone / "top.txt").write_text("one\n", encoding="utf-8")
    (clone / ".gitignore").write_text("*.log\nbuild/\n", encoding="utf-8")
    _g(clone, "add", "-A")
    _g(clone, "commit", "-q", "-m", "files")
    _g(clone, "push", "-q", "origin", "HEAD:refs/heads/kept")
    _g(clone, "fetch", "-q", "origin")


def _write(path: Path, text: str = "two\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _stash(clone: Path) -> None:
    _write(clone / "top.txt", "stashed\n")
    _g(clone, "stash", "-q")


def _stage(clone: Path) -> None:
    _write(clone / "top.txt")
    _g(clone, "add", "top.txt")


def _nested(clone: Path) -> None:
    _write(clone / "src" / "inner" / "x.txt")
    _g(clone / "src" / "inner", "init", "-q")


def _commit(clone: Path) -> None:
    _g(clone, "commit", "-q", "--allow-empty", "-m", "local")


def _detached_commit(clone: Path) -> None:
    _g(clone, "checkout", "-q", "--detach", "HEAD")
    _commit(clone)


_LOSES_NOTHING = {
    "clean": lambda clone: None,
    "detached": lambda clone: _g(clone, "checkout", "-q", "--detach", "HEAD"),
    "ignored file": lambda clone: _write(clone / "a.log"),
    "ignored folder": lambda clone: _write(clone / "src" / "build" / "o.bin"),
    "packed refs": lambda clone: _g(clone, "pack-refs", "--all"),
    "pushed tag": lambda clone: _g(clone, "tag", "same"),
}
_LOSES_WORK = {
    "untracked": lambda clone: _write(clone / "new.txt"),
    "untracked below": lambda clone: _write(clone / "src" / "deep" / "new.txt"),
    "untracked folder": lambda clone: _write(clone / "other" / "a" / "new.txt"),
    "nested repository": _nested,
    "modified": lambda clone: _write(clone / "src" / "deep" / "f.txt"),
    "deleted folder": lambda clone: ((clone / "src" / "deep" / "f.txt").unlink(), (clone / "src" / "deep").rmdir(), (clone / "src").rmdir()),
    "staged": _stage,
    "stash": _stash,
    "local commit": _commit,
    "detached commit": _detached_commit,
    "local tag": lambda clone: (_detached_commit(clone), _g(clone, "tag", "lost"), _g(clone, "checkout", "-q", "main")),
    "no remote": lambda clone: _g(clone, "remote", "remove", "origin"),
}


@pytest.mark.parametrize("case", [*_LOSES_NOTHING, *_LOSES_WORK])
def test_the_files_alone_prove_only_what_git_says_too(tmp_path: Path, case: str) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _committed(clone)
    (_LOSES_NOTHING | _LOSES_WORK)[case](clone)
    root = str(clone)
    assert (clone_failure(root, _real_git) == []) is (case in _LOSES_NOTHING)
    assert clone_failures([root]) == ({root: []} if case in _LOSES_NOTHING else {})


def test_a_repository_that_shows_no_ref_or_an_unreadable_one_is_left_to_git(tmp_path: Path) -> None:
    _, clone = _origin_and_clone(tmp_path)
    _committed(clone)
    link = clone / ".git" / "refs" / "heads" / "linked"
    link.symlink_to(clone / ".git" / "HEAD")
    assert clone_failures([str(clone)]) == {}
    link.unlink()
    assert clone_failures([str(clone)]) == {str(clone): []}
    for folder in ("heads", "tags", "remotes"):
        shutil.rmtree(clone / ".git" / "refs" / folder, ignore_errors=True)
    (clone / ".git" / "packed-refs").unlink(missing_ok=True)
    assert clone_failures([str(clone)]) == {}
