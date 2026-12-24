"""The scope-bound index parse cache serves a hit only while the index stat identity is unchanged, across read_index, read_index_paths and parse_index_identity."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.git import git_index, git_state
from coordinator_core.testing import git_setup
from coordinator_core.git.git_index import parse_index_identity
from coordinator_core.git.git_state import (
    index_read_cache_scope,
    read_index,
    read_index_paths,
)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True, creationflags=_NO_WINDOW,
    )


def _age_index(repo: Path, seconds: int = 60) -> None:
    """Move the index mtime older than the racy window so the scope may cache it."""
    index = repo / ".git" / "index"
    old = time.time_ns() - seconds * 1_000_000_000
    os.utime(index, ns=(old, old))


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    for name in ("a.txt", "dir/b.txt", "dir/c.txt"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(name)
    _git(tmp_path, "add", "-A")
    _age_index(tmp_path)
    return tmp_path


@pytest.fixture()
def parses(monkeypatch):
    """Full-index parses by the two parsers; a cache hit makes none."""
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


def test_unchanged_index_parses_once_across_all_three_readers(repo, parses):
    with index_read_cache_scope():
        ids = parse_index_identity(repo, wanted={"a.txt"})
        flagged = parse_index_identity(repo, prefixes=["dir"], with_flags=True)
        paths = read_index_paths(repo)
        snap = read_index(repo)
        again = parse_index_identity(repo, wanted={"a.txt"})
    assert parses["n"] == 1
    assert set(ids) == {"a.txt"} and again == ids
    assert set(flagged) == {"dir/b.txt", "dir/c.txt"}
    assert paths == frozenset({"a.txt", "dir/b.txt", "dir/c.txt"}) == frozenset(snap)


def test_a_write_between_two_reads_yields_the_fresh_content(repo, parses):
    with index_read_cache_scope():
        before = read_index_paths(repo)
        old_sha = parse_index_identity(repo, wanted={"a.txt"})["a.txt"].sha
        (repo / "d.txt").write_text("d")
        (repo / "a.txt").write_text("changed")
        _git(repo, "add", "-A")
        after = read_index_paths(repo)
        new_sha = parse_index_identity(repo, wanted={"a.txt"})["a.txt"].sha
        snap = read_index(repo)
    assert "d.txt" not in before and "d.txt" in after
    assert old_sha != new_sha
    assert "d.txt" in snap and snap["a.txt"].sha == new_sha


def test_a_rename_replace_changes_the_key_for_every_reader(repo, parses):
    with index_read_cache_scope():
        read_index(repo)
        first = parses["n"]
        (repo / "e.txt").write_text("e")
        _git(repo, "add", "e.txt")
        assert "e.txt" in read_index_paths(repo)
        assert "e.txt" in parse_index_identity(repo, wanted={"e.txt"})
    assert parses["n"] > first


def test_no_scope_means_every_read_parses(repo, parses):
    read_index_paths(repo)
    read_index_paths(repo)
    parse_index_identity(repo, wanted={"a.txt"})
    parse_index_identity(repo, wanted={"a.txt"})
    assert parses["n"] == 4


def test_fresh_read_ignores_an_open_scope(repo, parses):
    with index_read_cache_scope():
        read_index(repo)
        read_index(repo, fresh=True)
    assert parses["n"] == 2


def test_nested_scope_joins_the_outer_cache(repo, parses):
    with index_read_cache_scope():
        read_index(repo)
        with index_read_cache_scope():
            read_index(repo)
            parse_index_identity(repo, wanted={"a.txt"})
    assert parses["n"] == 2


def test_scope_does_not_outlive_its_block(repo, parses):
    with index_read_cache_scope():
        read_index_paths(repo)
    read_index_paths(repo)
    assert parses["n"] == 2


def test_prefix_and_wanted_union_matches_an_uncached_walk(repo):
    expected = parse_index_identity(repo, {"a.txt"}, prefixes=["dir/"], with_flags=True)
    with index_read_cache_scope():
        got = parse_index_identity(repo, {"a.txt"}, prefixes=["dir/"], with_flags=True)
    assert got == expected and set(got) == {"a.txt", "dir/b.txt", "dir/c.txt"}


def test_an_index_inside_the_racy_window_reparses_on_every_read(repo, parses):
    index = repo / ".git" / "index"
    now = time.time_ns()
    os.utime(index, ns=(now, now))
    with index_read_cache_scope():
        read_index_paths(repo)
        read_index_paths(repo)
        parse_index_identity(repo, wanted={"a.txt"})
        parse_index_identity(repo, wanted={"a.txt"})
    assert parses["n"] == 4


def test_an_index_older_than_the_window_is_served_from_cache(repo, parses):
    with index_read_cache_scope():
        read_index_paths(repo)
        read_index_paths(repo)
    assert parses["n"] == 1


def _rewrite_in_place_keeping_mtime(index: Path, old: bytes, new: bytes) -> None:
    before = index.stat()
    data = index.read_bytes()
    assert old in data and len(old) == len(new)
    with open(index, "r+b") as handle:
        handle.write(data.replace(old, new))
    os.utime(index, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = index.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)


@pytest.mark.skipif(sys.platform == "win32", reason="external-constraint: os.stat st_ctime is the creation time on Windows, so an in-place write never moves it")
def test_an_in_place_rewrite_keeping_mtime_size_and_inode_moves_ctime_and_reparses(repo, parses):
    index = repo / ".git" / "index"
    with index_read_cache_scope():
        old = parse_index_identity(repo, wanted={"a.txt"})["a.txt"]
        _rewrite_in_place_keeping_mtime(index, bytes.fromhex(old.sha), b"\x7e" * 20)
        new = parse_index_identity(repo, wanted={"a.txt"})["a.txt"]
    assert new.sha == "7e" * 20 != old.sha
    assert parses["n"] == 2


def test_a_commit_module_index_write_drops_the_scope_cache(repo, parses):
    from coordinator_core.git import commit

    (repo / "f.txt").write_text("f")
    with index_read_cache_scope():
        read_index_paths(repo)
        assert git_state._INDEX_CALL_CACHE.get()
        commit.stage_paths_in_process(repo, ["f.txt"])
        assert not git_state._INDEX_CALL_CACHE.get()
        assert "f.txt" in read_index_paths(repo)


def _truncate_index_tail(repo: Path, drop: int = 40) -> None:
    """Cut the checksum trailer and part of the last-sorting entry; the early entries stay intact."""
    index = repo / ".git" / "index"
    raw = index.read_bytes()
    index.write_bytes(raw[:-drop])
    _age_index(repo)


def test_locate_entries_does_not_see_a_late_truncation(repo):
    _truncate_index_tail(repo)
    found = git_index.locate_entries(repo, ["a.txt"])
    assert found is not None and set(found) == {"a.txt"}


def test_a_full_walk_refuses_the_truncated_index(repo):
    _truncate_index_tail(repo)
    with pytest.raises(git_index.IndexParseError):
        parse_index_identity(repo)


def test_scoped_identity_raises_on_a_truncation_past_an_early_exit_wanted(repo):
    _truncate_index_tail(repo)
    with index_read_cache_scope():
        with pytest.raises(git_index.IndexParseError):
            git_index.scoped_index_identity(repo, ["a.txt"])


def test_locate_entries_answers_none_past_the_hit_cap_and_the_walk_still_answers(repo, monkeypatch):
    monkeypatch.setattr(git_index, "_LOCATE_MAX_HITS", 0)
    assert git_index.locate_entries(repo, ["a.txt"]) is None
    assert set(parse_index_identity(repo, {"a.txt"})) == {"a.txt"}


def test_locate_entries_answers_none_for_the_root_prefix(repo):
    assert git_index.locate_entries(repo, prefixes=[""]) is None


def test_locate_selective_answers_none_past_the_name_cap_and_inside_it_matches_the_walk(repo, monkeypatch):
    monkeypatch.setattr(git_index, "_SELECTIVE_MAX_NAMES", 1)
    assert git_index.locate_selective(repo, ["a.txt", "dir/b.txt"]) is None
    assert git_index.locate_selective(repo) is None
    one = git_index.locate_selective(repo, ["a.txt"])
    assert one is not None and set(one) == {"a.txt"}
    assert one == parse_index_identity(repo, {"a.txt"})


def test_locate_entries_matches_the_walk_for_many_unsorted_and_missing_paths(tmp_path):
    _git(tmp_path, "init", "-q")
    names = [f"d{i % 7}/f{i:03d}.txt" for i in range(120)]
    for name in names:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(name, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    wanted = [*reversed(names[::3]), "zz/missing.txt", "a0/missing.txt", names[1]]
    found = git_index.locate_entries(tmp_path, wanted)
    assert found == parse_index_identity(tmp_path, set(wanted))
    assert set(found) == {*names[::3], names[1]}
