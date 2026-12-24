"""gem_home_sync against a bare-repo remote under tmp_path and two clones."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.group_em import gem_home, gem_home_sync
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd: Path, *args: str) -> str:
    res = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd), capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.stdout.strip()


def _clone(remote: Path, dest: Path) -> Path:
    _git(dest.parent, "clone", "-q", str(remote), str(dest))
    _git(dest, "config", "user.name", "t")
    _git(dest, "config", "user.email", "t@t")
    _git(dest, "config", "commit.gpgsign", "false")
    _git(dest, "checkout", "-q", "-B", "main")
    return dest


@pytest.fixture(autouse=True)
def _no_gh(monkeypatch):
    monkeypatch.setattr(gem_home, "remote_status", lambda: (None, "gh-absent"))


@pytest.fixture
def remote(tmp_path):
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    return bare


@pytest.fixture
def seeded(tmp_path, remote):
    a = _clone(remote, tmp_path / "a")
    (a / "f.txt").write_text("base\n")
    (a / "g.txt").write_text("g\n")
    _git(a, "add", "-A")
    _git(a, "commit", "-q", "-m", "base")
    _git(a, "push", "-q", "-u", "origin", "main")
    return a


def test_no_remote_is_noop_for_both_legs(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _git(home, "init", "-q")
    (home / "x.txt").write_text("x")
    for rep in (gem_home_sync.pull_on_entry(home), gem_home_sync.push_leg(home, "m")):
        assert rep["sync"] == "noop"
        assert rep["remote_opt_out"] == "gh-absent"
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(home), capture_output=True, **no_console_creationflags()).returncode != 0


def test_push_leg_commits_and_pushes(tmp_path, remote, seeded):
    (seeded / "new.txt").write_text("n")
    rep = gem_home_sync.push_leg(seeded, "handoff")
    assert rep == {"sync": "ok", "paths": [], "remote_opt_out": None}
    b = _clone(remote, tmp_path / "b")
    assert (b / "new.txt").read_text() == "n"
    assert _git(b, "log", "-1", "--format=%s") == "handoff"


def test_push_leg_first_push_to_empty_remote(tmp_path, remote):
    a = _clone(remote, tmp_path / "a")
    (a / "f.txt").write_text("x")
    assert gem_home_sync.push_leg(a, "first")["sync"] == "ok"
    assert _git(tmp_path, "--git-dir", str(remote), "log", "-1", "--format=%s", "main") == "first"


def test_pull_on_entry_brings_peer_work_on_a_clean_home(tmp_path, remote, seeded):
    b = _clone(remote, tmp_path / "b")
    (b / "peer.txt").write_text("p")
    gem_home_sync.push_leg(b, "peer")
    rep = gem_home_sync.pull_on_entry(seeded)
    assert rep["sync"] == "ok"
    assert (seeded / "peer.txt").read_text() == "p"


def test_pull_on_entry_on_a_dirty_home_refuses_and_touches_nothing(tmp_path, remote, seeded):
    b = _clone(remote, tmp_path / "b")
    (b / "peer.txt").write_text("p")
    gem_home_sync.push_leg(b, "peer")
    (seeded / "g.txt").write_text("dirty\n")
    (seeded / "f.txt").write_text("dirty-f\n")
    for name in ("g.txt", "f.txt"):
        os.utime(seeded / name, ns=(10**18, 10**18))
    before = {n: ((seeded / n).read_bytes(), (seeded / n).stat().st_mtime_ns) for n in ("g.txt", "f.txt")}
    head = _git(seeded, "rev-parse", "HEAD")

    rep = gem_home_sync.pull_on_entry(seeded)

    assert rep["sync"] == "refused"
    assert sorted(rep["paths"]) == ["f.txt", "g.txt"]
    assert not (seeded / "peer.txt").exists()
    assert {n: ((seeded / n).read_bytes(), (seeded / n).stat().st_mtime_ns) for n in before} == before
    assert _git(seeded, "rev-parse", "HEAD") == head
    assert _git(seeded, "stash", "list") == ""


def test_push_leg_refuses_when_the_commit_leaves_residue(tmp_path, remote, seeded, monkeypatch):
    b = _clone(remote, tmp_path / "b")
    (b / "peer.txt").write_text("p")
    gem_home_sync.push_leg(b, "peer")
    (seeded / "g.txt").write_text("dirty\n")
    os.utime(seeded / "g.txt", ns=(10**18, 10**18))
    before = ((seeded / "g.txt").read_bytes(), (seeded / "g.txt").stat().st_mtime_ns)
    monkeypatch.setattr(gem_home_sync, "_has_origin", lambda cwd: True)
    real = gem_home_sync.run_git

    def no_commit(args, **kw):
        if args[:1] in (["add"], ["commit"]):
            return real(["--version"], **kw)
        return real(args, **kw)

    monkeypatch.setattr(gem_home_sync, "run_git", no_commit)
    rep = gem_home_sync.push_leg(seeded, "m")

    assert rep["sync"] == "refused"
    assert rep["paths"] == ["g.txt"]
    assert ((seeded / "g.txt").read_bytes(), (seeded / "g.txt").stat().st_mtime_ns) == before
    assert not (seeded / "peer.txt").exists()


def test_push_leg_conflict_aborts_and_leaves_head(tmp_path, remote, seeded):
    b = _clone(remote, tmp_path / "b")
    (b / "f.txt").write_text("from-b\n")
    assert gem_home_sync.push_leg(b, "b")["sync"] == "ok"
    (seeded / "f.txt").write_text("from-a\n")
    rep = gem_home_sync.push_leg(seeded, "a")
    assert rep["sync"] == "conflict"
    assert rep["paths"] == ["f.txt"]
    assert not (seeded / ".git" / "rebase-merge").exists()
    assert (seeded / "f.txt").read_text() == "from-a\n"
    assert _git(seeded, "log", "-1", "--format=%s") == "a"
    assert _git(tmp_path, "--git-dir", str(remote), "log", "-1", "--format=%s", "main") == "b"


def test_pull_on_entry_conflict_does_not_move_head(tmp_path, remote, seeded):
    b = _clone(remote, tmp_path / "b")
    (b / "f.txt").write_text("from-b\n")
    gem_home_sync.push_leg(b, "b")
    (seeded / "f.txt").write_text("from-a\n")
    _git(seeded, "commit", "-q", "-am", "a-local")
    head = _git(seeded, "rev-parse", "HEAD")
    rep = gem_home_sync.pull_on_entry(seeded)
    assert rep["sync"] == "conflict"
    assert rep["paths"] == ["f.txt"]
    assert _git(seeded, "rev-parse", "HEAD") == head
    assert _git(seeded, "status", "--porcelain") == ""
