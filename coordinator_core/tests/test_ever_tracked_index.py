"""Tests for coordinator_core.ever_tracked_index and the dag.rebuild_ever_tracked_index op."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import ever_tracked_index as eti
from coordinator_core.ops import dag_ever_tracked_index as op_mod
from coordinator_core.tests._fixtures import GIT_ENV, init_repo, run_git

_REPO_ROOT = Path(__file__).resolve().parents[2]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:
    import resource
except ImportError:
    resource = None


def _cpu() -> float:
    total = time.process_time()
    if resource is not None:
        total += resource.getrusage(resource.RUSAGE_CHILDREN).ru_utime
        total += resource.getrusage(resource.RUSAGE_CHILDREN).ru_stime
    return total


def _fast_commits(repo: Path, count: int, prefix: str) -> None:
    parent = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    branch = run_git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
    base = int(time.time()) + 3600
    out = []
    for i in range(count):
        msg = "c%d" % i
        out.append("commit refs/heads/%s\ncommitter t <t@t> %d +0000\ndata %d\n%s\n" % (branch, base + i, len(msg), msg))
        if i == 0:
            out.append("from %s\n" % parent)
        body = "x%d" % i
        out.append("M 100644 inline %s/f%d.txt\ndata %d\n%s\n\n" % (prefix, i, len(body), body))
    subprocess.run(
        ["git", "-C", str(repo), "fast-import", "--quiet"],
        input="".join(out).encode(), check=True, env=GIT_ENV, creationflags=_NO_WINDOW,
    )
    run_git(repo, "reset", "--hard", "-q")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    init_repo(root)
    (root / "gone.md").write_text("g\n", encoding="utf-8")
    run_git(root, "add", "gone.md")
    run_git(root, "commit", "-m", "add gone")
    run_git(root, "rm", "gone.md")
    run_git(root, "commit", "-m", "remove gone")
    return root


@pytest.fixture
def spawns(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    real = eti.run_git

    def counting(args, **kw):
        calls.append(list(args))
        return real(args, **kw)

    monkeypatch.setattr(eti, "run_git", counting)
    return calls


def test_rebuild_contains_once_tracked_and_excludes_never_tracked(repo: Path) -> None:
    idx = eti.rebuild(repo)
    assert idx is not None and idx.complete
    assert "gone.md" in idx and "README.md" in idx
    assert "never-there.md" not in idx
    assert eti.load(repo) is not None and eti.load(repo).tips == eti.current_tips(repo)


def test_load_absent_and_torn_files_read_as_none(repo: Path) -> None:
    assert eti.load(repo) is None
    eti.rebuild(repo)
    path = Path(eti.index_path(repo))
    good = path.read_bytes()
    path.write_bytes(good[: len(good) - 6])
    assert eti.load(repo) is None
    path.write_bytes(good.replace(b"count ", b"count 9", 1))
    assert eti.load(repo) is None


def test_refresh_with_equal_tips_spawns_one_git_and_does_not_rewrite(repo: Path, spawns: list) -> None:
    eti.rebuild(repo)
    path = Path(eti.index_path(repo))
    before = path.stat().st_mtime_ns
    spawns.clear()
    idx = eti.refresh(repo)
    assert idx is not None and idx.complete and "gone.md" in idx
    assert [c[0] for c in spawns] == ["for-each-ref"]
    assert path.stat().st_mtime_ns == before


def test_delta_update_appends_new_paths_and_keeps_complete(repo: Path, spawns: list) -> None:
    eti.rebuild(repo)
    (repo / "fresh.md").write_text("f\n", encoding="utf-8")
    run_git(repo, "add", "fresh.md")
    run_git(repo, "commit", "-m", "fresh")
    assert "fresh.md" not in eti.load(repo)
    spawns.clear()
    idx = eti.refresh(repo)
    assert idx.complete and "fresh.md" in idx and "gone.md" in idx
    assert [c[0] for c in spawns] == ["for-each-ref", "rev-list", "log"]
    stored = eti.load(repo)
    assert "fresh.md" in stored and stored.tips == eti.current_tips(repo)
    assert list(stored.iter_paths()) == sorted(stored.iter_paths(), key=lambda p: p.encode())


def test_non_descendant_tip_change_reads_incomplete(repo: Path) -> None:
    eti.rebuild(repo)
    run_git(repo, "commit", "--amend", "-m", "rewritten", "--allow-empty")
    idx = eti.refresh(repo)
    assert idx is not None and not idx.complete
    assert "gone.md" in idx
    assert not eti.load(repo).tips == eti.current_tips(repo)


def test_no_stored_index_yields_incomplete_without_walking(repo: Path, spawns: list) -> None:
    idx = eti.refresh(repo)
    assert idx is not None and not idx.complete and "README.md" not in idx
    assert [c[0] for c in spawns] == ["for-each-ref"]
    assert eti.load(repo) is None


def test_shallow_clone_rebuild_is_incomplete(repo: Path, tmp_path: Path) -> None:
    clone = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--quiet", "--depth", "1", repo.as_uri(), str(clone)],
        check=True, env=GIT_ENV, creationflags=_NO_WINDOW,
    )
    idx = eti.rebuild(clone)
    assert idx is not None and not idx.complete


def test_delta_over_100_commits_under_200ms_process_time(repo: Path) -> None:
    eti.rebuild(repo)
    _fast_commits(repo, 100, "bulk")
    start = _cpu()
    idx = eti.refresh(repo)
    elapsed = _cpu() - start
    assert idx.complete and "bulk/f99.txt" in idx and "bulk/f0.txt" in idx
    assert elapsed < 0.2, elapsed


def test_complete_current_index_with_20k_paths_costs_one_spawn_under_50ms(repo: Path, spawns: list) -> None:
    tips = eti.current_tips(repo)
    paths = sorted(("d%d/file-%d.md" % (i % 50, i)).encode() for i in range(20000))
    path = Path(eti.index_path(repo))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(eti._serialize(tips, True, paths))
    spawns.clear()
    start = _cpu()
    idx = eti.refresh(repo)
    hit = "d7/file-7.md" in idx
    miss = "d7/file-8.md" in idx
    elapsed = _cpu() - start
    assert idx.complete and hit and not miss
    assert len(spawns) == 1
    assert elapsed < 0.05, elapsed


def test_reader_during_paused_writer_sees_old_or_absent_never_partial(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    eti.rebuild(repo)
    old_tips = eti.load(repo).tips
    (repo / "later.md").write_text("l\n", encoding="utf-8")
    run_git(repo, "add", "later.md")
    run_git(repo, "commit", "-m", "later")
    seen: list = []
    real_replace = os.replace

    def paused(src, dst):
        seen.append(eti.load(repo))
        assert os.path.exists(src)
        return real_replace(src, dst)

    monkeypatch.setattr(eti.os, "replace", paused)
    eti.refresh(repo)
    monkeypatch.undo()
    assert len(seen) == 1
    assert seen[0] is not None and seen[0].tips == old_tips and "later.md" not in seen[0]
    assert "later.md" in eti.load(repo)


def test_linked_worktree_resolves_to_the_common_dir(repo: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    run_git(repo, "worktree", "add", "-q", "--detach", str(linked))
    git_dir, common = eti.git_dirs(linked)
    assert os.path.samefile(common, repo / ".git")
    assert not os.path.samefile(git_dir, common)
    idx = eti.rebuild(linked)
    assert idx is not None and idx.complete
    assert os.path.samefile(eti.index_path(linked), eti.index_path(repo))
    assert "gone.md" in eti.load(repo)
    assert eti.current_tips(linked) is not None


def test_cli_rebuild_builds_and_releases_the_lock(repo: Path) -> None:
    lock = Path(eti.lock_path(repo))
    lock.parent.mkdir(parents=True, exist_ok=True)
    env = {**GIT_ENV, "PYTHONPATH": str(_REPO_ROOT)}
    code = (
        "import os, sys; from coordinator_core import ever_tracked_index as e; "
        f"open({str(lock)!r}, 'w').write(str(os.getpid())); "
        f"sys.exit(e.main(['rebuild', '--repo', {str(repo)!r}]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=str(repo), timeout=60, creationflags=_NO_WINDOW,
    )
    assert out.returncode == 0, out.stderr
    assert '"complete": true' in out.stdout
    assert not lock.exists()
    assert "gone.md" in eti.load(repo)


def test_cli_rebuild_leaves_a_lock_held_by_another_pid(repo: Path) -> None:
    lock = Path(eti.lock_path(repo))
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()), encoding="ascii")
    env = {**GIT_ENV, "PYTHONPATH": str(_REPO_ROOT)}
    out = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ever_tracked_index", "rebuild", "--repo", str(repo)],
        capture_output=True, text=True, env=env, cwd=str(repo), timeout=60, creationflags=_NO_WINDOW,
    )
    assert out.returncode == 0, out.stderr
    assert lock.read_text(encoding="ascii") == str(os.getpid())


class _FakeChild:
    def __init__(self, pid: int) -> None:
        self.pid = pid


def test_op_two_calls_start_one_child(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list = []
    monkeypatch.setattr(op_mod.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)) or _FakeChild(os.getpid()))
    first = op_mod._rebuild_ever_tracked_index({"root": str(repo)})
    second = op_mod._rebuild_ever_tracked_index({"root": str(repo)})
    assert first["started"] is True and first["pid"] == os.getpid()
    assert second == {"started": False, "pid": os.getpid(), "index_path": first["index_path"]}
    assert len(started) == 1
    assert started[0][0][-4:] == ["coordinator_core.ever_tracked_index", "rebuild", "--repo", str(repo)]
    assert started[0][0][1:3] == ["-P", "-m"]
    assert started[0][1]["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(_REPO_ROOT)
    assert not Path(first["index_path"]).exists()


def test_op_replaces_a_stale_lock(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=_NO_WINDOW)
    dead.wait()
    lock = Path(eti.lock_path(repo))
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(dead.pid), encoding="ascii")
    started: list = []
    monkeypatch.setattr(op_mod.subprocess, "Popen", lambda argv, **kw: started.append(argv) or _FakeChild(os.getpid()))
    result = op_mod._rebuild_ever_tracked_index({"root": str(repo)})
    assert result["started"] is True and len(started) == 1
    assert lock.read_text(encoding="ascii") == str(os.getpid())


def test_op_is_registered_with_its_module() -> None:
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP["dag.rebuild_ever_tracked_index"] == "coordinator_core.ops.dag_ever_tracked_index"
