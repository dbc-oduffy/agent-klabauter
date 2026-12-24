"""prune_claude_temp per-repo scratch roots: gitignore gate, tracked skip, link skip."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.codex_runner import roster
from coordinator_core.hooks import sessionstart_async_dispatch as disp
from coordinator_core.ops import deletion_log
from coordinator_core.ops import prune_claude_temp as pct

DAY = 86400


def _age(path, days):
    t = time.time() - days * DAY
    os.utime(path, (t, t))


def _repo(tmp_path, ignore="scratch/\ntasks/\n.coordinator-local/\n", index=b"DIRC"):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "index").write_bytes(index)
    (repo / ".gitignore").write_text(ignore)
    return repo


def _unit(space, name, days):
    d = space / name
    d.mkdir(parents=True)
    f = d / "f.txt"
    f.write_text("x")
    _age(f, days)
    _age(d, days)
    return d


def _prune(repo):
    # default_roots also lists the machine's live temp roots; pruning those here deletes real files.
    roots = [row for row in pct.default_roots(str(repo)) if row[0].is_relative_to(repo)]
    return pct.prune(repo_root=str(repo), roots=roots)


def test_stale_unit_removed_fresh_kept_all_three_spaces(tmp_path):
    repo = _repo(tmp_path)
    spaces = [repo / "scratch", repo / "tasks", repo / ".coordinator-local" / "subagent-share"]
    stale, fresh = [], []
    for s in spaces:
        stale.append(_unit(s, "old", 10))
        fresh.append(_unit(s, "new", 0.5))
    assert _prune(repo) == 3
    assert not any(p.exists() for p in stale)
    assert all(p.exists() for p in fresh)
    assert all(s.exists() for s in spaces)


def test_unit_with_fresh_nested_file_kept(tmp_path):
    repo = _repo(tmp_path)
    d = _unit(repo / "scratch", "u", 10)
    (d / "new.txt").write_text("x")
    assert _prune(repo) == 0 and d.exists()


def test_space_not_gitignored_is_skipped(tmp_path):
    repo = _repo(tmp_path, ignore="tasks/\n")
    d = _unit(repo / "scratch", "old", 10)
    roots = [r for r, _d, _n in pct.default_roots(str(repo))]
    assert repo / "scratch" not in roots
    assert d.exists()


def test_absent_space_not_listed(tmp_path):
    repo = _repo(tmp_path)
    # Machine-wide roots are listed regardless; no root inside the repo may be.
    assert not [r for r, _d, _n in pct.default_roots(str(repo)) if repo in Path(r).parents or Path(r) == repo]


def test_tracked_unit_skipped(tmp_path):
    repo = _repo(tmp_path, index=b"DIRC\0scratch/keep/f.txt\0")
    keep = _unit(repo / "scratch", "keep", 10)
    gone = _unit(repo / "scratch", "gone", 10)
    assert _prune(repo) == 1
    assert keep.exists() and not gone.exists()


def test_unreadable_index_prunes_nothing(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".git" / "index").unlink()
    d = _unit(repo / "scratch", "old", 10)
    assert _prune(repo) == 0 and d.exists()


def test_root_itself_never_deleted_and_stamp_kept(tmp_path):
    repo = _repo(tmp_path)
    _unit(repo / "scratch", "old", 10)
    _prune(repo)
    assert (repo / "scratch").is_dir()
    assert (repo / "scratch" / pct.STAMP_NAME).exists()
    assert pct.stamp_is_fresh(repo / "scratch")


def test_symlink_unit_not_followed(tmp_path):
    repo = _repo(tmp_path)
    target = _unit(tmp_path / "outside", "t", 10)
    (repo / "scratch").mkdir()
    link = repo / "scratch" / "lnk"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink privilege unavailable")
    _age(target, 10)
    _prune(repo)
    assert (target / "f.txt").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_junction_unit_not_followed(tmp_path):
    repo = _repo(tmp_path)
    target = _unit(tmp_path / "outside", "t", 10)
    (repo / "scratch").mkdir()
    link = repo / "scratch" / "jct"
    import _winapi

    try:
        _winapi.CreateJunction(str(target), str(link))
    except OSError:
        pytest.skip("junction creation failed")
    _prune(repo)
    assert (target / "f.txt").exists()


def test_symlinked_root_is_skipped(tmp_path):
    repo = _repo(tmp_path)
    target = _unit(tmp_path / "outside", "t", 10)
    try:
        os.symlink(target.parent, repo / "scratch", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink privilege unavailable")
    # Machine-wide roots are listed regardless; no root inside the repo may be.
    assert not [r for r, _d, _n in pct.default_roots(str(repo)) if repo in Path(r).parents or Path(r) == repo]


def test_find_repo_root_walks_up_and_none(tmp_path):
    repo = _repo(tmp_path)
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    assert pct.find_repo_root(str(sub)) == str(repo.resolve())
    assert pct.find_repo_root("") == ""


def test_leg_passes_repo_root_to_spawn(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "scratch").mkdir()
    monkeypatch.setattr(pct, "claude_temp_root", lambda: tmp_path / "no-claude")
    spawned = []
    monkeypatch.setattr(disp, "spawn_detached", lambda *a, **k: spawned.append(a))
    disp._prune_claude_temp_leg({"payload": {"session_id": "s", "cwd": str(repo)}})
    assert len(spawned) == 1
    assert spawned[0][2] == ["s", str(repo.resolve()), "--trigger", "session-start:startup"]


def test_fresh_tombstone_child_reaped_fresh_sibling_and_tombstone_dir_kept(tmp_path):
    from coordinator_core.ops.scratch_delete import TOMBSTONE_DIRNAME

    repo = _repo(tmp_path)
    tomb = repo / "scratch" / TOMBSTONE_DIRNAME
    dead = _unit(tomb, "baseline-1", 0)
    fresh = _unit(repo / "scratch", "new", 1)
    stale = _unit(repo / "scratch", "old", 10)
    assert _prune(repo) == 2
    assert not dead.exists() and not stale.exists()
    assert fresh.exists() and tomb.is_dir()


def test_tombstone_link_child_unlinked_not_followed(tmp_path):
    from coordinator_core.ops.scratch_delete import TOMBSTONE_DIRNAME

    repo = _repo(tmp_path)
    target = _unit(tmp_path / "outside", "keep", 0)
    tomb = repo / "scratch" / TOMBSTONE_DIRNAME
    tomb.mkdir(parents=True)
    try:
        os.symlink(target, tomb / "lnk", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    _prune(repo)
    assert not (tomb / "lnk").is_symlink()
    assert (target / "f.txt").exists()


def _share(repo):
    return repo / ".coordinator-local" / "subagent-share"


def test_share_live_session_survives_dead_session_deleted_and_tombstoned(tmp_path, monkeypatch):
    from coordinator_core.review_trail.sweep_tombstone import swept_sidecars
    from coordinator_core.session import liveness

    repo = _repo(tmp_path)
    live = _unit(_share(repo), "live-peer", 8)
    dead = _unit(_share(repo), "dead-peer", 8)
    (dead / "review.md").write_text("r")
    _age(dead / "review.md", 8)
    _age(dead, 8)
    pre = _unit(_share(repo), ".pre-review", 8)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid == "live-peer")
    assert _prune(repo) == 2
    assert live.exists() and not dead.exists() and not pre.exists()
    recs = swept_sidecars(str(repo), "dead-peer")
    assert [r["path"].endswith("review.md") for r in recs] == [True]
    assert swept_sidecars(str(repo), ".pre-review") == ()


def test_share_session_live_not_called_for_fresh_or_non_session(tmp_path, monkeypatch):
    from coordinator_core.session import liveness

    repo = _repo(tmp_path)
    _unit(_share(repo), "fresh", 0.5)
    _unit(_share(repo), ".pre-review", 8)
    _unit(_share(repo), "x.lock", 8)
    calls = []
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: calls.append(sid) or False)
    _prune(repo)
    assert calls == []


def test_scratch_unchanged_by_liveness(tmp_path, monkeypatch):
    from coordinator_core.session import liveness

    repo = _repo(tmp_path)
    old = _unit(repo / "scratch", "old", 10)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)
    _prune(repo)
    assert not old.exists()


def _rows(repo_root):
    path = deletion_log.log_path(repo_root)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines() if line]


@pytest.fixture
def _no_codex(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(roster, "live_records", lambda: [])


def test_row_is_on_disk_before_a_unit_is_removed(tmp_path, monkeypatch, _no_codex):
    repo = _repo(tmp_path)
    old = _unit(repo / "scratch", "old", 10)
    seen = []
    real = pct._rmtree_tolerant
    monkeypatch.setattr(pct, "_rmtree_tolerant", lambda p: (seen.append(_rows(repo)), real(p)))
    _prune(repo)
    (row,) = seen[0]
    assert (row["path"], row["deleter"]) == ("scratch/old", "prune_claude_temp")
    assert not old.exists()


def test_row_is_on_disk_before_a_tombstone_link_is_unlinked(tmp_path, monkeypatch, _no_codex):
    from coordinator_core.ops.scratch_delete import TOMBSTONE_DIRNAME

    repo = _repo(tmp_path)
    target = _unit(tmp_path / "outside", "keep", 0)
    tomb = repo / "scratch" / TOMBSTONE_DIRNAME
    tomb.mkdir(parents=True)
    try:
        os.symlink(target, tomb / "lnk", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    seen = []
    real = os.unlink

    def unlink(path, *a, **k):
        if os.path.basename(os.fspath(path)) == "lnk":
            seen.append(_rows(repo))
        real(path, *a, **k)

    monkeypatch.setattr(os, "unlink", unlink)
    _prune(repo)
    assert [r["path"] for r in seen[0]] == [f"scratch/{TOMBSTONE_DIRNAME}/lnk"]
    assert (target / "f.txt").exists()


def test_unwritable_log_does_not_stop_the_pruner(tmp_path, _no_codex):
    repo = _repo(tmp_path)
    old = _unit(repo / "scratch", "old", 10)
    (repo / ".coordinator-local").write_text("")
    assert _prune(repo) == 1
    assert not old.exists()


@pytest.mark.parametrize("name", ["codex-home", "codex-tmp"])
def test_codex_unit_stays_while_a_worker_is_live(tmp_path, monkeypatch, _no_codex, name):
    repo = _repo(tmp_path)
    folder = _unit(repo / "scratch", name, 10)
    live = [{"cwd": str(repo), "pid": os.getpid(), "start_epoch": time.time()}]
    monkeypatch.setattr(roster, "live_records", lambda: live)
    assert _prune(repo) == 0 and folder.exists()
    monkeypatch.setattr(roster, "live_records", lambda: [])
    (repo / "scratch" / pct.STAMP_NAME).unlink()
    assert _prune(repo) == 1 and not folder.exists()
