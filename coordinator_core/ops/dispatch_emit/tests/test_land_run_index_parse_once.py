"""One dispatch.land_run parses the full index at most once per distinct settled index state, however large the index."""

from __future__ import annotations

import os

import pytest

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

TRACKED = 3_000


def test_land_run_parses_each_settled_index_state_at_most_once(tmp_path):
    with fixture_settings_home(tmp_path):
        row = bench.measure_land_run(tmp_path / "fx", TRACKED)
    assert row.full_index_parses > 0, "the land_run made no counted parse: the counters are not wired"
    assert row.max_parses_per_index_state <= 1, row.parse_sites


def _entry(sha: str) -> tuple:
    return (0o100644, sha * 20, 2, 1_700_000_000, 0)


def _repo(tmp_path, entries, *, aged=True):
    (tmp_path / ".git").mkdir()
    bench.write_index(tmp_path, entries)
    if aged:
        bench.age_index(tmp_path)
    return tmp_path


def test_a_settled_index_is_parsed_once_across_every_reader_in_a_scope(tmp_path):
    from coordinator_core.git import git_index, git_state

    repo = _repo(tmp_path, {"a.txt": _entry("11"), "b.txt": _entry("22")})
    with bench.counting(repo) as c, git_state.index_read_cache_scope():
        assert set(git_index.scoped_index_identity(repo)) == {"a.txt", "b.txt"}
        assert set(git_index.scoped_index_identity(repo, {"a.txt"})) == {"a.txt"}
        assert set(git_state.read_index(repo)) == {"a.txt", "b.txt"}
        assert git_state.read_index_paths(repo) == frozenset({"a.txt", "b.txt"})
    assert 0 < c.max_per_state <= 1, c.sites


def test_a_write_between_two_reads_in_a_scope_is_read_fresh(tmp_path):
    from coordinator_core.git import git_state

    repo = _repo(tmp_path, {"a.txt": _entry("11")})
    with git_state.index_read_cache_scope():
        assert git_state.read_index_paths(repo) == frozenset({"a.txt"})
        bench.write_index(repo, {"a.txt": _entry("11"), "b.txt": _entry("22")})
        assert git_state.read_index_paths(repo) == frozenset({"a.txt", "b.txt"})
        assert "b.txt" in git_state.read_index(repo)


def test_a_same_identity_in_place_rewrite_is_read_fresh(tmp_path):
    from coordinator_core.git import git_state

    repo = _repo(tmp_path, {"a.txt": _entry("11")})
    index = repo / ".git" / "index"
    before = os.stat(index)
    with git_state.index_read_cache_scope():
        assert git_state.read_index(repo)["a.txt"].sha == "11" * 20
        bench.write_index(repo, {"a.txt": _entry("33")})
        os.utime(index, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert os.stat(index).st_size == before.st_size
        assert git_state.read_index(repo)["a.txt"].sha == "33" * 20


def test_an_index_inside_the_racy_window_is_reparsed_on_every_read(tmp_path):
    from coordinator_core.git import git_state

    repo = _repo(tmp_path, {"a.txt": _entry("11")}, aged=False)
    with bench.counting(repo) as c, git_state.index_read_cache_scope():
        git_state.read_index(repo)
        git_state.read_index(repo)
    assert len(c.parses) == 2, c.sites
