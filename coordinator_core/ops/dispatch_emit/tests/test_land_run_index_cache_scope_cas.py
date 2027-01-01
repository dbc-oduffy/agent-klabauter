"""dispatch.land_run's handler parses a 20k-entry index at most once per distinct index state, a nested scope joins the outer cache, and a rewritten index or a CAS read is never served stale."""

from __future__ import annotations

import subprocess
import os
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from coordinator_core.git import git_index, git_state
from coordinator_core.testing import git_setup
from coordinator_core.git.git_state import RACY_WINDOW_NS, index_read_cache_scope, read_index, read_index_paths

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SETTLED_AGE_NS = 60 * 1_000_000_000


def age_index(root: Path) -> None:
    """Back-date `.git/index` past the racy window, as a settled production index is."""
    old = time.time_ns() - SETTLED_AGE_NS
    os.utime(root / ".git" / "index", ns=(old, old))

ENTRIES = 20_000
ADDED = "synth/added/file_000.py"
ADDED_SWAP = "synth/added/file_001.py"


class Tally:
    """Real index walks (`git_state._parse_index_bytes`, and `git_index._parse_index_bytes` under `parse_index_identity`) per distinct `.git/index` stat identity."""

    def __init__(self, root: Path) -> None:
        self.index = root / ".git" / "index"
        self.paused = False
        self.by_state: dict = {"parser": {}}
        self.racy: set = set()

    def settled(self) -> dict:
        """Parses per index state whose mtime was older than the racy window when read; a racy state reparses on every read by design."""
        return {k: v for k, v in self.by_state["parser"].items() if k not in self.racy}

    def state(self) -> tuple:
        st = os.stat(self.index)
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def hit(self, kind: str) -> None:
        if not self.paused:
            key = self.state()
            self.by_state[kind][key] = self.by_state[kind].get(key, 0) + 1
            if key[0] >= time.time_ns() - RACY_WINDOW_NS:
                self.racy.add(key)

    @property
    def parser_walks(self) -> int:
        return sum(self.by_state["parser"].values())

    @property
    def max_per_state(self) -> int:
        return max(self.by_state["parser"].values(), default=0)


@contextmanager
def tallying(monkeypatch, root: Path):
    tally = Tally(root)
    real_state, real_index = git_state._parse_index_bytes, git_index._parse_index_bytes

    def state_parse(*a, **k):
        tally.hit("parser")
        return real_state(*a, **k)

    def index_parse(*a, **k):
        tally.hit("parser")
        return real_index(*a, **k)

    monkeypatch.setattr(git_state, "_parse_index_bytes", state_parse)
    monkeypatch.setattr(git_index, "_parse_index_bytes", index_parse)
    yield tally


def _entries(root: Path) -> dict:
    real = git_index.parse_index_identity(root, _uncached=True)
    return {n: (e.mode, e.sha, e.size, e.mtime, e.mtime_nsec) for n, e in real.items()}


def rewrite_by_rename(root: Path, entries: dict) -> None:
    """Replace `.git/index` the way git does: a new file renamed over it (new inode)."""
    from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench

    index = root / ".git" / "index"
    staged = root / ".git" / "index.rewrite"
    staged.write_bytes(bench.index_bytes(entries))
    os.replace(staged, index)
    age_index(root)


def _run_op(tmp_path_factory, *, outer_scope: bool) -> dict:
    """One real `dispatch.land_run._handler` over a 20k-entry index. With ``outer_scope`` the op
    returns into its own scope, where the index is rewritten by rename and read through every reader;
    without it the handler runs `_dispatch` with no `index_read_cache_scope`."""
    from unittest import mock

    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
    from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench
    from coordinator_core.benchmarks.land_run_slow_disk_profile import _bind_session, _call_land, build_land_fixture
    from coordinator_core.git import commit
    from coordinator_core.ops.ceremony import git_native
    from coordinator_core.ops.dispatch_emit import land_run

    from coordinator_core.git.call_io_scope import call_io_scope

    out: dict = {"scopes": []}
    tmp = tmp_path_factory.mktemp("land-cas" if outer_scope else "land-bare")
    with pytest.MonkeyPatch.context() as mp, mock.patch.dict(os.environ), ExitStack() as stack:
        stack.enter_context(fixture_settings_home(tmp))
        declare_benchmark_origin()
        _bind_session()
        mp.setattr(land_run, "_launch_close_job", land_run._launch_close_job)
        root, base = build_land_fixture(tmp / "fx", mode="clean", tracked=50, chain=2, stack=stack)
        bench.inflate_index(root, ENTRIES)
        age_index(root)
        out["root"] = root

        real_scope = git_state.index_read_cache_scope

        def probing(label):
            @contextmanager
            def wrapped():
                outer = git_state._INDEX_CALL_CACHE.get()
                with real_scope():
                    out["scopes"].append((label, outer is not None, git_state._INDEX_CALL_CACHE.get() is outer))
                    yield

            return wrapped

        mp.setattr(git_state, "index_read_cache_scope", probing("git_state"))
        mp.setattr(commit, "index_read_cache_scope", probing("commit"))
        mp.setattr(git_native, "index_read_cache_scope", probing("git_native"))

        real_dispatch = land_run._dispatch

        def dispatch_then_probe(params, repo_root):
            result = real_dispatch(params, repo_root)
            tally = out["tally"]
            out["op_by_state"] = tally.settled()
            out["op_all_states"] = dict(tally.by_state["parser"])
            if not outer_scope:
                return result
            tally.paused = True
            before = git_index.scoped_index_identity(root, wanted={ADDED})
            entries = _entries(root)
            entries[ADDED] = (0o100644, "33" * 20, 2, 1_700_000_000, 0)
            rewrite_by_rename(root, entries)
            tally.paused = False
            walks = tally.parser_walks
            out["rewrite"] = {
                "before_has": ADDED in before,
                "identity_has": ADDED in git_index.scoped_index_identity(root, wanted={ADDED}),
                "paths_has": ADDED in read_index_paths(root),
                "snapshot_has": ADDED in read_index(root),
                "walks_for_new_state": tally.parser_walks - walks,
            }
            walks = tally.parser_walks
            read_index(root, fresh=True)
            read_index(root, fresh=True)
            out["fresh_walks"] = tally.parser_walks - walks
            return result

        mp.setattr(land_run, "_dispatch", dispatch_then_probe)
        if not outer_scope:

            def bare(params, repo_root=None):
                with call_io_scope():
                    return land_run._dispatch(params, repo_root)

            mp.setattr(land_run, "_handler", bare)
        with tallying(mp, root) as tally:
            out["tally"] = tally
            out["reply"] = _call_land(root, base)
    return out


@pytest.fixture(scope="module")
def op(tmp_path_factory):
    return _run_op(tmp_path_factory, outer_scope=True)


@pytest.fixture(scope="module")
def op_without_outer_scope(tmp_path_factory):
    return _run_op(tmp_path_factory, outer_scope=False)


def test_land_run_parses_each_index_state_at_most_once(op):
    assert op["reply"].get("committed") is True, op["reply"]
    assert op["tally"].parser_walks, "no parse counted at all: the counters are not wired"
    # The op reads the index by path only, so it makes no full entry walk of any state.
    assert op["op_all_states"] == {}, op["op_all_states"]


def test_the_parse_counter_fails_when_the_scope_is_removed(tmp_path, monkeypatch):
    import subprocess

    from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench

    root = tmp_path / "repo"
    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (root / "a.py").write_text("x")
    git_setup.run(["git", "-C", str(root), "add", "a.py"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    bench.inflate_index(root, 2_000)
    with tallying(monkeypatch, root) as tally:
        read_index_paths(root)
        read_index_paths(root)
        unscoped = tally.max_per_state
        with index_read_cache_scope():
            read_index_paths(root)
            read_index_paths(root)
    assert unscoped == 2, unscoped
    assert tally.max_per_state == unscoped + 1, "two reads inside one scope must add exactly one parse"


def test_the_op_reached_the_commit_leg_and_its_scopes_joined_the_outer_cache(op):
    labels = [label for label, _outer_open, _joined in op["scopes"]]
    assert labels[0] == "git_state" and "commit" in labels, (op["reply"], op["scopes"])
    assert not op["scopes"][0][1], "the op's own scope must be the outermost"
    assert all(outer_open and joined for _l, outer_open, joined in op["scopes"][1:]), op["scopes"]


def test_a_rewrite_by_rename_inside_the_op_is_read_fresh_by_every_reader(op):
    r = op["rewrite"]
    assert r["before_has"] is False
    assert r["paths_has"] and r["snapshot_has"] and r["identity_has"], r
    assert r["walks_for_new_state"] == 1, r


def test_a_fresh_read_reparses_every_time_inside_the_scope(op):
    assert op["fresh_walks"] == 2


def test_scoped_reads_after_a_write_by_the_ops_own_staging_reparse(op):
    assert op["reply"].get("committed") is True, op["reply"]
    assert op["tally"].by_state["parser"], "the read after the op's staging was served from its cache"
    assert op["rewrite"]["walks_for_new_state"] == 1, op["rewrite"]


def test_fresh_read_never_serves_a_cached_snapshot(tmp_path, monkeypatch):
    from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench

    (tmp_path / ".git").mkdir()
    entries = {n: (0o100644, "11" * 20, 2, 1_700_000_000, 0) for n in bench.synthetic_names(300)}
    bench.write_index(tmp_path, entries)
    age_index(tmp_path)
    with tallying(monkeypatch, tmp_path) as tally, index_read_cache_scope():
        read_index(tmp_path)
        read_index(tmp_path)
        assert tally.parser_walks == 1
        read_index(tmp_path, fresh=True)
        read_index(tmp_path, fresh=True)
        assert tally.parser_walks == 3
        read_index(tmp_path)
        assert tally.parser_walks == 3


def test_a_same_identity_in_place_rewrite_is_read_fresh(tmp_path, monkeypatch):
    from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench

    (tmp_path / ".git").mkdir()
    entries = {n: (0o100644, "11" * 20, 2, 1_700_000_000, 0) for n in bench.synthetic_names(300)}
    entries[ADDED]= (0o100644, "33" * 20, 2, 1_700_000_000, 0)
    bench.write_index(tmp_path, entries)
    index = tmp_path / ".git" / "index"
    with index_read_cache_scope():
        assert ADDED in read_index_paths(tmp_path)
        before = index.stat()
        del entries[ADDED]
        entries[ADDED_SWAP] = (0o100644, "33" * 20, 2, 1_700_000_000, 0)
        data = bench.index_bytes(entries)
        assert len(data) == before.st_size
        with open(index, "r+b") as handle:
            handle.write(data)
        os.utime(index, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = index.stat()
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
        paths = read_index_paths(tmp_path)
    assert ADDED_SWAP in paths and ADDED not in paths
