"""`deleted_history.deleted_paths` over real temporary repos: cache reuse, extension from an ancestor tip,
and the full walk for every case that cannot be extended."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from percolate import deleted_history  # noqa: E402
from coordinator_core.testing import git_setup

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T", *args],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout.strip()


def _capture(repo: Path, *args: str) -> "str | None":
    result = git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
        errors="replace", creationflags=_NO_WINDOW,
    )
    return result.stdout.strip() if result.returncode == 0 else None


class _Recorder:
    """A `git_capture` that remembers the `log` calls it served."""

    def __init__(self, fail_logs: bool = False) -> None:
        self.logs: "list[tuple[str, ...]]" = []
        self.fail_logs = fail_logs

    def __call__(self, repo: Path, *args: str) -> "str | None":
        if args and args[0] == "log":
            self.logs.append(args)
            if self.fail_logs:
                return None
        return _capture(repo, *args)


def _write(repo: Path, rel: str, text: str = "x") -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _delete(repo: Path, rel: str) -> str:
    (repo / rel).unlink()
    return _commit(repo, f"delete {rel}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for name in ("a", "b", "c"):
        _write(root, f"src/{name}.txt", name)
    _write(root, "other/z.txt", "z")
    _commit(root, "base")
    return root


SPECS = ["src"]


def _walk(repo: Path, head: str, cache_dir: Path, specs=SPECS, git=None) -> "frozenset[str]":
    return deleted_history.deleted_paths(
        repo, specs, head=head, git_capture=git or _capture, cache_dir=cache_dir
    )


def _fresh(repo: Path, head: str, tmp_path: Path, specs=SPECS) -> "frozenset[str]":
    return _walk(repo, head, tmp_path / "fresh-cache", specs)


def _direct(repo: Path, *extra: str) -> "frozenset[str]":
    out = _git(repo, "log", "--format=", "--name-only", "--no-renames", "--diff-filter=D", *extra, "--", *SPECS)
    return frozenset(line for line in out.splitlines() if line)


def test_full_walk_matches_the_direct_log_and_a_second_call_at_the_same_head_makes_no_log_call(
    repo: Path, tmp_path: Path
) -> None:
    _delete(repo, "src/a.txt")
    head = _git(repo, "rev-parse", "HEAD")
    cache = tmp_path / "cache"
    rec = _Recorder()

    assert _walk(repo, head, cache, git=rec) == _direct(repo) == {"src/a.txt"}
    assert len(rec.logs) == 1

    assert _walk(repo, head, cache, git=rec) == {"src/a.txt"}
    assert len(rec.logs) == 1


def test_linear_commits_extend_the_cache_with_a_range_log_and_equal_the_full_walk(
    repo: Path, tmp_path: Path
) -> None:
    _delete(repo, "src/a.txt")
    cache = tmp_path / "cache"
    _walk(repo, _git(repo, "rev-parse", "HEAD"), cache)
    _write(repo, "src/d.txt")
    _commit(repo, "add d")
    new_head = _delete(repo, "src/b.txt")
    cached_head = _git(repo, "rev-parse", "HEAD~2")
    rec = _Recorder()

    got = _walk(repo, new_head, cache, git=rec)

    assert got == _fresh(repo, new_head, tmp_path) == {"src/a.txt", "src/b.txt"}
    assert len(rec.logs) == 1 and f"{cached_head}..{new_head}" in rec.logs[0]
    rec2 = _Recorder()
    assert _walk(repo, new_head, cache, git=rec2) == got and rec2.logs == []


def test_a_re_added_path_stays_deleted_and_equals_the_full_walk(repo: Path, tmp_path: Path) -> None:
    _delete(repo, "src/a.txt")
    cache = tmp_path / "cache"
    _walk(repo, _git(repo, "rev-parse", "HEAD"), cache)
    _write(repo, "src/a.txt", "back")
    head = _commit(repo, "re-add a")

    assert _walk(repo, head, cache) == _fresh(repo, head, tmp_path) == {"src/a.txt"}


def test_an_ordinary_merge_equals_the_full_walk(repo: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _walk(repo, _git(repo, "rev-parse", "HEAD"), cache)
    _git(repo, "checkout", "-q", "-b", "side")
    _delete(repo, "src/b.txt")
    _git(repo, "checkout", "-q", "main")
    _write(repo, "src/e.txt")
    _commit(repo, "main work")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    head = _git(repo, "rev-parse", "HEAD")

    assert _walk(repo, head, cache) == _fresh(repo, head, tmp_path) == {"src/b.txt"}


def test_a_merge_that_kept_one_side_contains_the_full_walk_and_every_extra_is_a_real_deletion(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    side_tip = _delete(repo, "src/c.txt")
    cache = tmp_path / "cache"
    assert _walk(repo, side_tip, cache) == {"src/c.txt"}
    _git(repo, "checkout", "-q", "main")
    _write(repo, "src/f.txt")
    _commit(repo, "main work")
    _git(repo, "merge", "-q", "-s", "ours", "--no-ff", "-m", "keep ours", "side")
    head = _git(repo, "rev-parse", "HEAD")

    got = _walk(repo, head, cache)

    assert got >= _fresh(repo, head, tmp_path)
    assert got - _fresh(repo, head, tmp_path) <= _direct(repo, "--full-history")
    assert got == {"src/c.txt"}


def test_a_rewritten_history_does_the_full_walk(repo: Path, tmp_path: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    old_head = _delete(repo, "src/a.txt")
    cache = tmp_path / "cache"
    assert _walk(repo, old_head, cache) == {"src/a.txt"}
    _git(repo, "reset", "-q", "--hard", base)
    new_head = _delete(repo, "src/b.txt")
    rec = _Recorder()

    got = _walk(repo, new_head, cache, git=rec)

    assert got == {"src/b.txt"}
    assert len(rec.logs) == 1 and ".." not in " ".join(rec.logs[0])


@pytest.mark.parametrize("content", ["not json", '{"version": 99, "head": "x", "paths": []}', "[]", ""])
def test_a_corrupt_or_foreign_cache_does_the_full_walk(repo: Path, tmp_path: Path, content: str) -> None:
    head = _delete(repo, "src/a.txt")
    cache = tmp_path / "cache"
    _walk(repo, head, cache)
    (cache_file,) = list(cache.glob("deleted-history-*.json"))
    cache_file.write_text(content, encoding="utf-8")
    rec = _Recorder()

    assert _walk(repo, head, cache, git=rec) == {"src/a.txt"}
    assert len(rec.logs) == 1
    assert deleted_history._read_cache(cache_file) is not None


def test_a_failed_log_returns_the_empty_set_and_leaves_the_cache_unchanged(repo: Path, tmp_path: Path) -> None:
    first = _delete(repo, "src/a.txt")
    cache = tmp_path / "cache"
    _walk(repo, first, cache)
    (cache_file,) = list(cache.glob("deleted-history-*.json"))
    before = cache_file.read_bytes()
    new_head = _delete(repo, "src/b.txt")

    assert _walk(repo, new_head, cache, git=_Recorder(fail_logs=True)) == frozenset()
    assert cache_file.read_bytes() == before

    empty = tmp_path / "empty-cache"
    assert _walk(repo, new_head, empty, git=_Recorder(fail_logs=True)) == frozenset()
    assert not empty.exists() or not list(empty.iterdir())


def test_no_specs_is_empty_with_no_git_call(repo: Path, tmp_path: Path) -> None:
    rec = _Recorder()
    assert _walk(repo, "HEAD", tmp_path / "cache", specs=[], git=rec) == frozenset()
    assert rec.logs == []


def test_each_spec_set_has_its_own_cache_file(repo: Path, tmp_path: Path) -> None:
    _delete(repo, "src/a.txt")
    head = _git(repo, "rev-parse", "HEAD")
    cache = tmp_path / "cache"
    assert _walk(repo, head, cache, specs=["src"]) == {"src/a.txt"}
    assert _walk(repo, head, cache, specs=["other"]) == frozenset()
    assert len(list(cache.glob("deleted-history-*.json"))) == 2
    assert _walk(repo, head, cache, specs=["src"]) == {"src/a.txt"}


def test_the_cache_write_leaves_no_temp_file(repo: Path, tmp_path: Path) -> None:
    head = _delete(repo, "src/a.txt")
    cache = tmp_path / "cache"
    _walk(repo, head, cache)
    assert [p.suffix for p in cache.iterdir()] == [".json"]
