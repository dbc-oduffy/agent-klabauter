"""An unchanged, non-racy index is parsed once across sequential `index_read_cache_scope()` blocks (warm ops)."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.git import git_index, git_state
from coordinator_core.testing import git_setup
from coordinator_core.git.git_index import parse_index_identity
from coordinator_core.git.git_state import index_read_cache_scope

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True, creationflags=_NO_WINDOW,
    )


def _age_index(repo: Path, seconds: int = 60) -> None:
    old = time.time_ns() - seconds * 1_000_000_000
    os.utime(repo / ".git" / "index", ns=(old, old))


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    for name in ("a.txt", "dir/b.txt"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(name)
    _git(tmp_path, "add", "-A")
    _age_index(tmp_path)
    git_state._INDEX_PROCESS_LRU.clear()
    return tmp_path


@pytest.fixture()
def parses(monkeypatch):
    count = {"n": 0}
    real_state, real_index = git_state._parse_index_bytes, git_index._parse_index_bytes

    def state_parse(*a, **k):
        count["n"] += 1
        return real_state(*a, **k)

    def index_parse(*a, **k):
        count["n"] += 1
        return real_index(*a, **k)

    monkeypatch.setattr(git_state, "_parse_index_bytes", state_parse)
    monkeypatch.setattr(git_index, "_parse_index_bytes", index_parse)
    return count


def test_two_sequential_scopes_over_an_unchanged_index_parse_once(repo, parses):
    with index_read_cache_scope():
        first = parse_index_identity(repo, wanted={"a.txt"})
    with index_read_cache_scope():
        second = parse_index_identity(repo, wanted={"a.txt", "dir/b.txt"})
    assert parses["n"] == 1
    assert set(first) == {"a.txt"} and set(second) == {"a.txt", "dir/b.txt"}


def test_rewriting_the_index_forces_a_reparse(repo, parses):
    with index_read_cache_scope():
        parse_index_identity(repo, wanted={"a.txt"})
    (repo / "c.txt").write_text("c")
    _git(repo, "add", "c.txt")
    _age_index(repo)
    with index_read_cache_scope():
        got = parse_index_identity(repo, wanted={"c.txt"})
    assert parses["n"] == 2
    assert set(got) == {"c.txt"}


def test_a_racy_index_is_never_carried_across_scopes(repo, parses):
    (repo / "c.txt").write_text("c")
    _git(repo, "add", "c.txt")  # fresh mtime: inside RACY_WINDOW_NS
    with index_read_cache_scope():
        parse_index_identity(repo, wanted={"c.txt"})
    with index_read_cache_scope():
        parse_index_identity(repo, wanted={"c.txt"})
    assert parses["n"] == 2


def test_index_scope_drop_clears_the_process_cache(repo, parses):
    with index_read_cache_scope():
        parse_index_identity(repo, wanted={"a.txt"})
    git_state.index_scope_drop()
    with index_read_cache_scope():
        parse_index_identity(repo, wanted={"a.txt"})
    assert parses["n"] == 2


def test_the_process_cache_is_bounded(repo, parses):
    for i in range(git_state._INDEX_PROCESS_LRU_MAX + 3):
        git_state.index_scope_put("walk", repo / f"idx{i}", None, object())
    assert len(git_state._INDEX_PROCESS_LRU) <= git_state._INDEX_PROCESS_LRU_MAX
    with index_read_cache_scope():
        for i in range(git_state._INDEX_PROCESS_LRU_MAX + 3):
            path = repo / f"idx{i}"
            path.write_text("x")
            old = time.time_ns() - 60_000_000_000
            os.utime(path, ns=(old, old))
            git_state.index_scope_put("walk", path, git_state.index_scope_stat_key(path), (i,))
    assert len(git_state._INDEX_PROCESS_LRU) == git_state._INDEX_PROCESS_LRU_MAX
