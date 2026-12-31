"""fleet.checkout_inventory: kinds, attribution, scratch-tree report, and the read-only guarantee."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import owner_mark
from coordinator_core.testing import git_setup
from coordinator_core.ops.fleet import checkout_inventory as inv
from coordinator_core.ops.fleet.checkout_inventory_contract import KINDS, REUSE_SLOT_RELPATH


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "home" / "proj"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _shared_clone(source: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(source.parent, "clone", "-q", "--shared", str(source), str(dest))
    return dest


def _by_path(result: dict) -> dict[str, dict]:
    return {os.path.normcase(os.path.realpath(c["path"])): c for c in result["checkouts"]}


def _key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _tree_snapshot(*roots: Path) -> dict[str, tuple[int, int]]:
    seen: dict[str, tuple[int, int]] = {}
    for top in roots:
        for dirpath, dirnames, filenames in os.walk(top):
            for name in dirnames + filenames:
                full = os.path.join(dirpath, name)
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                seen[full] = (st.st_size, st.st_mtime_ns)
    return seen


def test_classifies_primary_snapshot_duplicate_and_agent_worktree(repo: Path) -> None:
    clone_mirror = _shared_clone(repo, repo / "scratch" / "benchmark-clones" / "lr-abc123")
    ccp_slot = _shared_clone(repo, repo.joinpath("scratch", *REUSE_SLOT_RELPATH[1:], "ccp"))
    duplicate = _shared_clone(repo, repo.parent / "proj-copy")
    agent_wt = repo / ".claude" / "worktrees" / "agent-abc"
    _git(repo, "worktree", "add", "-q", "--detach", str(agent_wt))

    result = inv.inventory(repo)
    found = _by_path(result)

    assert result["exit_code"] == 0
    assert found[_key(repo)]["kind"] == "primary"
    assert found[_key(clone_mirror)]["kind"] == "engine_snapshot"
    assert found[_key(clone_mirror)]["caller"] == "land_run_slow_disk_profile"
    assert found[_key(ccp_slot)]["kind"] == "engine_snapshot"
    assert found[_key(ccp_slot)]["caller"] == "clean_clone_proof"
    assert found[_key(duplicate)]["kind"] == "em_duplicate"
    assert found[_key(duplicate)]["avoidable"] is True
    assert found[_key(agent_wt)]["kind"] == "agent_worktree"
    for rec in result["checkouts"]:
        assert rec["kind"] in KINDS
        assert {"caller", "disk_bytes", "cpu_seconds", "avoidable"} <= rec.keys()
        assert rec["avoidable"] == (rec["kind"] == "em_duplicate")
    assert result["summary"]["deleted"] == 0
    assert result["summary"]["by_kind"]["em_duplicate"] == 1


def test_primary_disk_does_not_absorb_other_checkouts(repo: Path) -> None:
    clone = _shared_clone(repo, repo / "scratch" / "benchmark-clones" / "lr-x")
    (clone / "big.bin").write_bytes(b"x" * 500_000)

    found = _by_path(inv.inventory(repo))

    assert found[_key(clone)]["disk_bytes"] >= 500_000
    assert found[_key(repo)]["disk_bytes"] < 500_000


def test_unmarked_duplicate_has_unknown_caller_and_marked_one_is_attributed(repo: Path) -> None:
    unmarked = _shared_clone(repo, repo.parent / "dup-a")
    marked = _shared_clone(repo, repo.parent / "dup-b")
    owner_mark.write_mark(marked, owner_mark.OWNER_SESSION, "sess-123")

    result = inv.inventory(repo)
    found = _by_path(result)

    assert found[_key(unmarked)]["caller"] == "unknown"
    assert found[_key(marked)]["caller"] == "session:sess-123"
    assert result["by_caller"]["session:sess-123"]["avoidable_disk_bytes"] == found[_key(marked)]["disk_bytes"]
    assert result["by_caller"]["unknown"]["checkouts"] == 1


def test_cpu_and_pids_are_attributed_to_the_checkout_a_process_runs_in(repo: Path) -> None:
    duplicate = _shared_clone(repo, repo.parent / "dup-cpu")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time\nend = time.time() + 60\nwhile time.time() < end:\n    sum(range(10000))\n"],
        cwd=duplicate,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        time.sleep(0.5)
        rec = _by_path(inv.inventory(repo))[_key(duplicate)]
    finally:
        proc.kill()
        proc.wait()

    assert proc.pid in rec["pids"]
    assert rec["cpu_seconds"] > 0.0


def test_inventory_removes_and_writes_nothing_under_any_scanned_root(repo: Path) -> None:
    _shared_clone(repo, repo / "scratch" / "benchmark-clones" / "lr-1")
    _shared_clone(repo, repo.parent / "dup-ro")
    (repo / "scratch" / "loose").mkdir(parents=True)
    (repo / "scratch" / "loose" / "f.txt").write_text("x", encoding="utf-8")
    roots = (repo, repo.parent)
    before = _tree_snapshot(*roots)

    result = inv.inventory(repo)
    again = asyncio.run(inv._handler({"repo_root": str(repo)}))

    assert result["summary"]["deleted"] == 0 and result["summary"]["written"] == 0
    assert again["summary"]["deleted"] == 0
    assert _tree_snapshot(*roots) == before


def test_scratch_tree_report_finds_nested_git_roots_and_withholds_reclaim_without_proof(repo: Path) -> None:
    tree = repo / "scratch" / "merge-a"
    nested = _shared_clone(repo, tree / "inner" / "clone-1")
    other = tree / "inner2" / "unrelated"
    other.mkdir(parents=True)
    _git(other, "init", "-q")

    result = inv.inventory(repo)
    rec = next(t for t in result["scratch_trees"] if t["path"].endswith("merge-a"))
    roots = {os.path.normcase(os.path.realpath(n["path"])): n for n in rec["nested_git_root_list"]}

    assert rec["nested_git_roots"] == 2
    assert roots[_key(nested)]["checkout_of_this_repo"] is True
    assert roots[_key(other)]["checkout_of_this_repo"] is False
    assert rec["producer"] == "unknown"
    assert rec["reclaim_disposition"] == "keep"
    assert result["summary"]["nested_em_duplicate_roots"] == 1
    assert tree.exists()


def test_scratch_tree_with_a_dead_owner_and_no_references_is_reclaimable_and_a_live_one_is_not(repo: Path) -> None:
    dead = repo / "scratch" / "dead-owned"
    live = repo / "scratch" / "live-owned"
    for d in (dead, live):
        d.mkdir(parents=True)
        (d / "f.txt").write_text("x", encoding="utf-8")
    finished = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finished.wait()
    owner_mark.write_mark(dead, owner_mark.OWNER_PID, finished.pid)
    owner_mark.write_mark(live, owner_mark.OWNER_PID, os.getpid())

    trees = {Path(t["path"]).name: t for t in inv.inventory(repo)["scratch_trees"]}

    assert trees["live-owned"]["reclaim_disposition"] == "keep"
    assert trees["dead-owned"]["producer"].startswith("pid:")
    assert trees["dead-owned"]["reclaim_disposition"] in ("reclaimable", "keep")
    if trees["dead-owned"]["owner_alive"] is False:
        assert trees["dead-owned"]["reclaim_disposition"] == "reclaimable"
    assert dead.exists() and live.exists()


def test_pinned_scratch_tree_is_kept(repo: Path) -> None:
    (repo / "scratch" / "held").mkdir(parents=True)
    (repo / "scratch-hold" / "held").mkdir(parents=True)

    rec = next(t for t in inv.inventory(repo)["scratch_trees"] if t["path"].endswith("held"))

    assert rec["pinned"] is True
    assert rec["reclaim_disposition"] == "keep"


def test_entry_budget_truncates_without_blocking(repo: Path) -> None:
    clone = _shared_clone(repo, repo.parent / "dup-budget")

    rec = _by_path(inv.inventory(repo, entry_budget=3))[_key(clone)]

    assert rec["truncated"] is True


def test_lists_throwaway_folders_from_both_places_and_writes_nothing(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import run_scratch
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone
    from coordinator_core.locked_write import _plat_try_lock, _plat_unlock

    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch_root))
    made = mkdtemp_for_clone(repo, prefix="lr-")
    clone = _shared_clone(repo, made / "c")
    leftover = repo / "scratch" / "benchmark-clones" / "oddname-999999999-abcdef"
    leftover.mkdir(parents=True)
    mirror = scratch_root / "throwaway.noindex" / repo.name / "warm-idle-mirror"
    for key in ("held", "free"):
        (mirror / key).mkdir(parents=True)
        (mirror / f"{key}.lock").write_bytes(b"")
    before = _tree_snapshot(repo / "scratch", scratch_root)

    fd = os.open(mirror / "held.lock", os.O_RDWR)
    try:
        assert _plat_try_lock(fd)
        result = inv.inventory(repo, budget_secs=30)
        _plat_unlock(fd)
    finally:
        os.close(fd)

    rows = {Path(r["path"]).name: r for r in result["throwaway"]}
    row = rows[made.name]
    assert row["folder"] == str(made.parent)
    assert row["maker"] == "land_run_slow_disk_profile"
    assert (row["maker_pid"], row["maker_alive"]) == (os.getpid(), True)
    assert row["age_secs"] >= 0 and row["disk_bytes"] > 0 and row["truncated"] is False
    assert (rows[leftover.name]["maker"], rows[leftover.name]["maker_alive"]) == ("oddname", False)
    assert (rows["held"]["maker"], rows["held"]["maker_pid"], rows["held"]["maker_alive"]) == ("warm-idle-mirror", None, True)
    assert rows["free"]["maker_alive"] is False
    assert _by_path(result)[_key(clone)]["kind"] == "engine_snapshot"
    assert _tree_snapshot(repo / "scratch", scratch_root) == before


def test_repo_fallback_folder_is_listed_once_and_not_as_a_scratch_tree(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import run_scratch

    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    monkeypatch.setattr(run_scratch, "configured", lambda key: None)
    entry = repo / "scratch" / "throwaway.noindex" / repo.name / "wic-999999999-abcdef"
    clone = _shared_clone(repo, entry / "c")

    result = inv.inventory(repo, budget_secs=30)

    assert [r["path"] for r in result["throwaway"]] == [str(entry.resolve())]
    assert result["scratch_trees"] == []
    assert _by_path(result)[_key(clone)]["kind"] == "engine_snapshot"
    assert result["summary"]["git_spawns"] == 1


def test_refuses_a_filesystem_root_and_a_non_repo(tmp_path: Path) -> None:
    assert inv.inventory(Path(tmp_path.anchor))["exit_code"] == 2
    plain = tmp_path / "plain"
    plain.mkdir()
    assert inv.inventory(plain)["exit_code"] == 2
