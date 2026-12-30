"""A disposal commit leaves the shared index equal to HEAD, or commits nothing, however it is cut off."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.ops import distill_apply_disposal as mod
from coordinator_core.ops import warp_consumed_cleanup as wcc
from coordinator_core.ops.distill_stamp_disposal import manifest_path_for_run
from coordinator_core.ops.tests.test_distill_apply_disposal import (
    _SID,
    _eligible_row,
    _init_repo_with_warp_runs,
    _manifest,
    _stamped,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_CANDIDATE = "archive/handoffs/eligible.md"
_FOREIGN = "foreign.txt"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SID)
    harvest = _init_repo_with_warp_runs(tmp_path)
    (tmp_path / _FOREIGN).write_text("unrelated\n", encoding="utf-8")
    _git(tmp_path, "add", "--", _FOREIGN)
    return tmp_path, harvest, _git(tmp_path, "rev-parse", "HEAD")


def _cleanup(root: Path, harvest: str):
    return wcc.cleanup_consumed_runs(root, dry_run=False, harvest_committed_sha=harvest)


def _committed_paths(root: Path, before: str) -> list[str]:
    return _git(root, "log", "--no-renames", "--name-only", "--pretty=format:", f"{before}..HEAD").split()


def _assert_index_matches_head(root: Path) -> None:
    """Only the foreign file is staged: every other index entry reads as HEAD does."""
    assert _git(root, "diff", "--cached", "--name-only").split() == [_FOREIGN]


def _assert_nothing_landed(root: Path, before: str) -> None:
    assert _git(root, "rev-parse", "HEAD") == before
    _assert_index_matches_head(root)
    assert (root / "state/warp/ask-consumed/spine.md").is_file()
    assert _git(root, "status", "--porcelain", "--untracked-files=no") == f"A  {_FOREIGN}"


async def _cancelled(coro, reached: threading.Event, release: threading.Event | None = None):
    task = asyncio.ensure_future(coro)
    assert await asyncio.to_thread(reached.wait, 60)
    task.cancel()
    if release is not None:
        await asyncio.sleep(0)
        task.cancel()
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_cancel_before_the_landing_restores_the_removed_files(repo, monkeypatch) -> None:
    root, harvest, before = repo
    real_run_git = mod._run_git
    reached = threading.Event()

    async def stall_after_rm(*args, **kwargs):
        result = await real_run_git(*args, **kwargs)
        if args[0] == "rm":
            reached.set()
            await asyncio.sleep(60)
        return result

    monkeypatch.setattr(mod, "_run_git", stall_after_rm)
    asyncio.run(_cancelled(_cleanup(root, harvest), reached))

    _assert_nothing_landed(root, before)


def test_cancel_inside_git_rm_waits_for_the_child_then_restores(repo, monkeypatch) -> None:
    root, harvest, before = repo
    real_exec = asyncio.create_subprocess_exec

    async def main() -> None:
        task: asyncio.Task | None = None

        async def cancel_on_rm(*args, **kwargs):
            proc = await real_exec(*args, **kwargs)
            if args[1] == "rm":
                task.cancel()
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", cancel_on_rm)
        task = asyncio.ensure_future(_cleanup(root, harvest))
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())

    _assert_nothing_landed(root, before)


@pytest.mark.parametrize("ignores_terminate", [False, True])
def test_a_cancelled_call_stops_a_git_child_that_never_ends(repo, monkeypatch, ignores_terminate) -> None:
    root, _harvest, _before = repo
    monkeypatch.setattr(mod, "_CHILD_GRACE_S", 0.3)
    monkeypatch.setattr(mod, "_CHILD_KILL_S", 0.3)
    real_exec = asyncio.create_subprocess_exec
    script = "import signal,sys,time;"
    if ignores_terminate:
        script += "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    script += "open(sys.argv[1],'w').close();time.sleep(60)"
    started = root / "started"
    children = []

    async def hang(*_args, **kwargs):
        children.append(await real_exec(sys.executable, "-c", script, str(started), **kwargs))
        return children[0]

    async def main() -> float:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", hang)
        task = asyncio.ensure_future(mod._run_git("rm", cwd=root, env=dict(os.environ)))
        while not started.exists():
            await asyncio.sleep(0.02)
        begun = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - begun

    assert asyncio.run(main()) < 10
    assert children[0].returncode not in (None, 0)


@pytest.mark.deliberate_wall_clock(reason="the restore sleeps for ever; the limit must cut it off")
def test_a_restore_that_never_ends_is_cut_off(repo, monkeypatch) -> None:
    root, harvest, before = repo
    monkeypatch.setattr(mod, "_RESTORE_LIMIT_S", 0.2)

    async def never(*_args, **_kwargs):
        await asyncio.sleep(60)

    def refuse(*_args, **_kwargs):
        monkeypatch.setattr(mod, "_restore_from_head", never)
        raise asyncio.CancelledError

    monkeypatch.setattr(mod, "_landing_failure", refuse)
    monkeypatch.setattr(mod, "commit_paths", lambda *a, **k: None)
    begun = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_cleanup(root, harvest))
    assert time.monotonic() - begun < 20
    assert _git(root, "rev-parse", "HEAD") == before


def test_the_disposal_commit_is_never_signed(repo, monkeypatch) -> None:
    from coordinator_core.git import commit

    root, harvest, before = repo
    _git(root, "config", "commit.gpgsign", "true")

    def signer(*_args, **_kwargs):
        raise AssertionError("asked a signer")

    monkeypatch.setattr(commit, "_sign_commit_tree", signer)
    asyncio.run(_cleanup(root, harvest))

    assert _git(root, "rev-parse", "HEAD") != before
    assert "gpgsig" not in _git(root, "cat-file", "commit", "HEAD")


@pytest.mark.parametrize("ref_moved", [False, True])
def test_cancel_during_or_after_the_ref_move_leaves_index_equal_to_head(
    repo, monkeypatch, ref_moved
) -> None:
    root, harvest, before = repo
    real_commit_paths = mod.commit_paths
    reached, release = threading.Event(), threading.Event()

    def stalling_commit_paths(*args, **kwargs):
        outcome = real_commit_paths(*args, **kwargs) if ref_moved else None
        reached.set()
        assert release.wait(60)
        return outcome if ref_moved else real_commit_paths(*args, **kwargs)

    monkeypatch.setattr(mod, "commit_paths", stalling_commit_paths)
    asyncio.run(_cancelled(_cleanup(root, harvest), reached, release))

    assert _git(root, "rev-parse", "HEAD") != before
    assert "state/warp/ask-consumed/spine.md" in _committed_paths(root, before)
    assert not (root / "state/warp/ask-consumed/spine.md").exists()
    _assert_index_matches_head(root)
    assert _FOREIGN not in _committed_paths(root, before)


def test_an_error_after_the_ref_moved_is_reported_as_committed(repo, monkeypatch) -> None:
    root, harvest, _before = repo
    real_commit_paths = mod.commit_paths

    def land_then_raise(*args, **kwargs):
        real_commit_paths(*args, **kwargs)
        raise OSError("after the ref moved")

    monkeypatch.setattr(mod, "commit_paths", land_then_raise)
    out = asyncio.run(_cleanup(root, harvest))

    assert out["removed_tracked"] == ["ask-consumed"] and out["failed"] == []
    assert not (root / "state/warp/ask-consumed/spine.md").exists()


@pytest.mark.parametrize(
    ("on_disk", "carried"),
    [(b"one\ntwo\n", True), (b"one\r\ntwo\r\n", True), (b"one\r\nTWO\r\n", False)],
)
def test_head_carries_an_lf_blob_checked_out_as_crlf(repo, on_disk, carried) -> None:
    root, _harvest, before = repo
    (root / "crlf.txt").write_bytes(b"one\ntwo\n")
    _git(root, "-c", "core.autocrlf=false", "add", "--", "crlf.txt")
    _git(root, "commit", "-q", "-m", "add crlf", "--", "crlf.txt")
    (root / "crlf.txt").write_bytes(on_disk)

    assert mod._head_carries(root, before, ["crlf.txt"], []) is carried


def test_a_held_index_lock_refuses_and_restores_while_still_held(repo) -> None:
    root, harvest, before = repo
    lock = root / ".git/index.lock"
    with open(lock, "wb"):  # held open: an unheld ownerless lock would be reclaimed
        out = asyncio.run(_cleanup(root, harvest))

        assert lock.exists()
    assert out["removed_paths"] == [] and "index.lock" in out["failed"][0]["reason"]
    lock.unlink()
    _assert_nothing_landed(root, before)


def test_apply_commits_a_mixed_set_and_a_later_commit_keeps_the_deletes(repo) -> None:
    """Deletes, a log append and a rewritten tracked parent, through the production dispatch."""
    root, harvest, _ = repo
    child, parent = "archive/handoffs/child.md", "state/handoffs/parent.md"
    terminal = "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\nrealized_by: inline\n"
    (root / parent).parent.mkdir(parents=True)
    (root / parent).write_text("---\ndeployment_state: open\n---\nparent body\n", encoding="utf-8")
    (root / child).write_text(terminal + f"predecessor: {parent}\n---\nbody\n", encoding="utf-8")
    _git(root, "add", "--", parent, child)
    _git(root, "commit", "-q", "-m", "add pair", "--", parent, child)
    (root / "state" / "cross-repo-commitments").mkdir(parents=True)  # else commitment-closure blocks
    before = _git(root, "rev-parse", "HEAD")
    run_id = "2026-07-23-11h00"
    manifest_file = manifest_path_for_run(root, run_id)
    manifest_file.parent.mkdir(parents=True)
    manifest_file.write_text(
        mod.json.dumps(_stamped(_manifest([_eligible_row(_CANDIDATE), _eligible_row(child)], run_id))),
        encoding="utf-8",
    )

    response = asyncio.run(ipc.dispatch_message({
        "jsonrpc": "2.0", "id": 1, "method": "distill.apply_disposal",
        "params": {"run_id": run_id, "harvest_committed_sha": harvest},
        "_origin_worktree": str(root / ".git"),
    }))

    assert "result" in response, response.get("error")
    result = response["result"]
    assert result["failed"] == [] and result["newly_blocked"] == [], (result["failed"], result["newly_blocked"])
    assert sorted(result["deleted_tracked"]) == [child, _CANDIDATE], result["already_deleted"]
    committed = _committed_paths(root, before)
    assert {_CANDIDATE, child, parent, "state/warp/ask-consumed/spine.md"} <= set(committed), response["result"]
    assert any(p.startswith("state/distillation-log") for p in committed)
    assert _FOREIGN not in committed
    assert _FOREIGN in _git(root, "diff", "--cached", "--name-only").split()
    assert not _git(root, "diff", "--cached", "--name-only", "--", *committed)

    _git(root, "commit", "-q", "-m", "later commit from the shared index")

    assert _git(root, "show", "--name-only", "--pretty=format:", "HEAD").split() == [_FOREIGN]
    assert _CANDIDATE not in _git(root, "ls-tree", "-r", "--name-only", "HEAD").split()
