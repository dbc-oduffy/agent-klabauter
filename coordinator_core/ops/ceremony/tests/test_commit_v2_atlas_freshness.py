"""`ceremony.commit_v2` lands corrected atlas page counts in the commit that changes them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.cartography import atlas_catchup, atlas_freshness
from coordinator_core.testing import git_setup
from coordinator_core.cartography.atlas_freshness import ACTED_LEDGER_RELPATH
from coordinator_core.git import commit as git_commit
from coordinator_core.git import index_write
from coordinator_core.git.commit import commit_paths
from coordinator_core.git.git_objects import PackReadDeadline
from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.win_portability import no_console_creationflags
from .fixtures.real_git import real_git_repo

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_PAGE = "docs/architecture/systems/cartography.md"
_OPS_PAGE = "docs/architecture/systems/ops-flat.md"
_FILE_INDEX = """\
---
last_mapped: 2026-08-06
---

# File index

## Directory → system

### cartography — atlas tooling

`coordinator_core/cartography/`
"""
_OLD = "coordinator_core/cartography/old.py"
_NEW = "coordinator_core/cartography/new_mod.py"
_OP = "coordinator_core/ops/op.py"


def _page(system: str, files: int) -> str:
    return f"---\nsystem: {system}\nfiles: {files}\nlines: 10\n---\n\n# {system}\n\nbody\n"


def _git(args: list[str], cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="")


def _repo(tmp_path: Path, *, cartography: int = 1, ops: int = 1) -> Path:
    repo = real_git_repo(tmp_path)
    _git(["config", "core.autocrlf", "false"], repo)
    _write(repo, "docs/architecture/file-index.md", _FILE_INDEX)
    _write(repo, _PAGE, _page("cartography", cartography))
    _write(repo, _OPS_PAGE, _page("ops-flat", ops))
    _write(repo, _OLD, "x = 0\n")
    _write(repo, _OP, "x = 0\n")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "atlas"], repo)
    return repo


def _commit(repo: Path, **params) -> dict:
    params.setdefault("message", "change\n")
    return commit_v2._handler(params, repo_root=repo / ".git")


def _head(repo: Path) -> str:
    return _git(["rev-parse", "HEAD"], repo).strip()


def _count(repo: Path, page: str = _PAGE) -> int:
    return atlas_freshness.recorded_files_count(_git(["show", f"HEAD:{page}"], repo).encode())


def _committed(repo: Path) -> list[str]:
    return sorted(_git(["show", "--name-only", "--pretty=format:", "HEAD"], repo).split())


def _state(repo: Path, relpath: str) -> Path:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _queue(repo: Path, pending: dict) -> None:
    _state(repo, atlas_catchup.PENDING_RELPATH).write_text(json.dumps(pending), encoding="utf-8")


def _watermark(repo: Path, sha: str) -> None:
    _state(repo, atlas_catchup.WATERMARK_RELPATH).write_text(
        json.dumps({"sha": sha, "folded": []}), encoding="utf-8"
    )


def _rows(repo: Path) -> list[dict]:
    text = (repo / ACTED_LEDGER_RELPATH).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_added_file_lands_with_its_corrected_page(tmp_path):
    repo = _repo(tmp_path)
    _watermark(repo, _head(repo))
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert reply["atlas_pages"] == [_PAGE]
    assert _committed(repo) == sorted([_NEW, _PAGE])
    assert _count(repo) == 2
    assert (repo / _PAGE).read_text(encoding="utf-8") == _page("cartography", 2)
    assert _git(["status", "--porcelain", "--", "docs", "coordinator_core"], repo) == ""
    assert any(r["kind"] == "repaired" and r["sha"] == _head(repo) for r in _rows(repo))
    wm = json.loads((repo / atlas_catchup.WATERMARK_RELPATH).read_text(encoding="utf-8"))
    assert wm == {"sha": _head(repo), "folded": [_head(repo)]}


@pytest.mark.parametrize("key", ["deleted_paths", "untracked_paths"])
def test_removed_or_untracked_file_lowers_the_count(tmp_path, key):
    repo = _repo(tmp_path)
    if key == "deleted_paths":
        (repo / _OLD).unlink()
    reply = _commit(repo, message=f"delete {_OLD}\n", **{key: [_OLD]})
    assert reply["committed"], reply
    assert _count(repo) == 0


def test_queue_corrects_every_wrong_page_and_ignores_its_numbers(tmp_path):
    repo = _repo(tmp_path, cartography=7, ops=4)
    _queue(repo, {_PAGE: 99, _OPS_PAGE: -3})
    _write(repo, "notes.txt", "n\n")
    reply = _commit(repo, paths=["notes.txt"])
    assert reply["committed"], reply
    assert (_count(repo), _count(repo, _OPS_PAGE)) == (1, 1)
    assert atlas_catchup.read_pending(repo) == {}


def test_added_then_removed_file_leaves_the_original_count(tmp_path):
    repo = _repo(tmp_path)
    _write(repo, _NEW, "x = 1\n")
    assert _commit(repo, paths=[_NEW])["committed"]
    (repo / _NEW).unlink()
    reply = _commit(repo, message=f"delete {_NEW}\n", deleted_paths=[_NEW])
    assert reply["committed"], reply
    assert _count(repo) == 1
    assert atlas_catchup.read_pending(repo) == {}


def test_peer_prose_edit_survives_beside_the_corrected_count(tmp_path):
    repo = _repo(tmp_path)
    _write(repo, _PAGE, _page("cartography", 1) + "\npeer prose\n")
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _count(repo) == 2
    assert "peer prose" not in _git(["show", f"HEAD:{_PAGE}"], repo)
    assert "peer prose" in (repo / _PAGE).read_text(encoding="utf-8")


def test_peer_edit_to_the_files_line_keeps_the_peer_bytes(tmp_path):
    repo = _repo(tmp_path)
    peer = _page("cartography", 50)
    _write(repo, _PAGE, peer)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _count(repo) == 2
    assert (repo / _PAGE).read_text(encoding="utf-8") == peer
    assert "sync_incomplete" not in reply and "worktree_sync_refused" not in reply, reply


@pytest.mark.parametrize("staged", ["edit", "removal"])
def test_peer_staged_page_is_left_alone_and_stays_queued(tmp_path, staged):
    repo = _repo(tmp_path)
    _watermark(repo, _head(repo))
    if staged == "edit":
        _write(repo, _PAGE, _page("cartography", 1) + "\nstaged prose\n")
        _git(["add", _PAGE], repo)
        _write(repo, _PAGE, _page("cartography", 1))
    else:
        _git(["rm", "-q", "--cached", _PAGE], repo)
    entry = _git(["ls-files", "-s", "--", _PAGE], repo)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _committed(repo) == [_NEW]
    assert _git(["ls-files", "-s", "--", _PAGE], repo) == entry
    assert atlas_catchup.read_pending(repo) == {_PAGE: 1}


def _unmerge(repo: Path, rel: str) -> str:
    sha = _git(["rev-parse", f"HEAD:{rel}"], repo).strip()
    rows = f"0 {'0' * 40}\t{rel}\n" + "".join(f"100644 {sha} {n}\t{rel}\n" for n in (1, 2, 3))
    subprocess.run(
        ["git", "update-index", "--index-info"], cwd=str(repo), input=rows.encode(), check=True,
        **no_console_creationflags(),
    )
    return _git(["ls-files", "-s", "--", rel], repo)


def test_unmerged_page_adds_no_refusal_of_its_own(tmp_path):
    # The index splice refuses any unmerged entry, atlas or not; the recount must not get there first.
    repo = _repo(tmp_path)
    head = _head(repo)
    stages = _unmerge(repo, _PAGE)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert "refusing to splice a mid-conflict index" in reply["error"], reply
    assert _head(repo) == head
    assert _git(["ls-files", "-s", "--", _PAGE], repo) == stages


def test_head_moving_after_the_listing_commits_without_pages(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _watermark(repo, _head(repo))
    real = atlas_freshness.page_corrections
    listings = []

    def _then_peer_commits(*args, **kwargs):
        found = real(*args, **kwargs)
        listings.append(args)
        _git(["commit", "-q", "--allow-empty", "-m", "peer"], repo)
        return found

    monkeypatch.setattr(atlas_freshness, "page_corrections", _then_peer_commits)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply.get("committed"), reply
    assert len(listings) == 1
    assert _git(["log", "-1", "--format=%s", "HEAD~1"], repo).strip() == "peer"
    assert _committed(repo) == [_NEW]
    atlas_catchup.catch_up(repo)
    assert atlas_catchup.read_pending(repo) == {_PAGE: 1}


def test_refused_commit_leaves_pages_queue_and_watermark(tmp_path):
    repo = _repo(tmp_path, cartography=7)
    _queue(repo, {_PAGE: -6})
    head = _head(repo)
    _watermark(repo, head)
    watermark = (repo / atlas_catchup.WATERMARK_RELPATH).read_bytes()
    reply = _commit(repo, paths=[_OLD])
    assert reply.get("nothing_to_commit"), reply
    assert _head(repo) == head
    assert (repo / _PAGE).read_text(encoding="utf-8") == _page("cartography", 7)
    assert atlas_catchup.read_pending(repo) == {_PAGE: -6}
    assert (repo / atlas_catchup.WATERMARK_RELPATH).read_bytes() == watermark


def test_failed_recount_lands_the_commit_and_keeps_the_queue(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _queue(repo, {_PAGE: 5})
    monkeypatch.setattr(atlas_freshness, "page_corrections", lambda *a, **k: None)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _committed(repo) == [_NEW]
    assert atlas_catchup.read_pending(repo) == {_PAGE: 5}
    assert "fold_error" in [r["kind"] for r in _rows(repo)]


def test_count_returning_to_an_old_value_is_not_a_rollback(tmp_path):
    repo = _repo(tmp_path)
    _write(repo, _NEW, "x = 1\n")
    assert _commit(repo, paths=[_NEW])["committed"]
    (repo / _NEW).unlink()
    assert _commit(repo, message=f"delete {_NEW}\n", deleted_paths=[_NEW])["committed"]
    _write(repo, _NEW, "x = 2\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _count(repo) == 2


def test_caller_named_page_keeps_its_text_and_stays_queued(tmp_path):
    repo = _repo(tmp_path)
    mine = _page("cartography", 9)
    _write(repo, _PAGE, mine)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW, _PAGE])
    assert reply["committed"], reply
    assert _count(repo) == 9
    assert atlas_catchup.read_pending(repo) == {_PAGE: -7}


def test_mixed_call_settles_both_commits(tmp_path):
    repo = _repo(tmp_path)
    _watermark(repo, _head(repo))
    _queue(repo, {_PAGE: 1})
    _write(repo, _NEW, "x = 1\n")
    _write(repo, "state/note.md", "n\n")
    reply = _commit(repo, paths=[_NEW, "state/note.md"])
    assert reply["committed"] and reply["process_sha"], reply
    wm = json.loads((repo / atlas_catchup.WATERMARK_RELPATH).read_text(encoding="utf-8"))
    # The product half recounted and settled; the process half did not, so catch-up reads it.
    assert wm["sha"] == reply["sha"]
    assert wm["folded"] == [reply["sha"]]
    assert atlas_catchup.read_pending(repo) == {}


def test_direct_commit_paths_addition_is_corrected_by_the_next_commit(tmp_path):
    repo = _repo(tmp_path)
    atlas_catchup.catch_up(repo)
    _write(repo, _NEW, "x = 1\n")
    commit_paths(repo, [_NEW], "landed directly\n")
    assert _count(repo) == 1
    atlas_catchup.catch_up(repo)
    assert atlas_catchup.read_pending(repo) == {_PAGE: 1}
    _write(repo, "notes.txt", "n\n")
    reply = _commit(repo, paths=["notes.txt"])
    assert reply["committed"], reply
    assert _count(repo) == 2
    assert atlas_catchup.read_pending(repo) == {}


def test_crlf_page_keeps_its_line_endings(tmp_path):
    repo = _repo(tmp_path)
    _write(repo, _PAGE, _page("cartography", 1).replace("\n", "\r\n"))
    _git(["commit", "-q", "-am", "crlf page"], repo)
    _write(repo, _NEW, "x = 1\n")
    assert _commit(repo, paths=[_NEW])["committed"]
    assert (repo / _PAGE).read_bytes() == _page("cartography", 2).replace("\n", "\r\n").encode()


def test_commit_carrying_new_mapping_rules_is_left_to_catch_up(tmp_path):
    repo = _repo(tmp_path)
    parent = _head(repo)
    _watermark(repo, parent)
    _queue(repo, {_PAGE: 5})
    _write(repo, "docs/architecture/file-index.md", _FILE_INDEX + "\nnote\n")
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW, "docs/architecture/file-index.md"])
    assert reply["committed"], reply
    wm = json.loads((repo / atlas_catchup.WATERMARK_RELPATH).read_text(encoding="utf-8"))
    assert wm == {"sha": parent, "folded": []}
    assert atlas_catchup.read_pending(repo) == {_PAGE: 5}


def test_repo_without_atlas_commits_exactly_its_paths(tmp_path):
    repo = real_git_repo(tmp_path)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _committed(repo) == [_NEW]
    assert not (repo / ".coordinator-local/freshness").exists()


def test_page_staged_after_the_check_keeps_its_index_entry(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    real = git_commit._prepare_index_splice
    staged = []

    def _peer_stages_first(*args, **kwargs):
        _write(repo, _PAGE, _page("cartography", 1) + "\nstaged prose\n")
        _git(["add", _PAGE], repo)
        staged.append(_git(["ls-files", "-s", "--", _PAGE], repo))
        return real(*args, **kwargs)

    monkeypatch.setattr(git_commit, "_prepare_index_splice", _peer_stages_first)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert _count(repo) == 2
    assert _git(["ls-files", "-s", "--", _PAGE], repo) == staged[0]
    assert (repo / _PAGE).read_text(encoding="utf-8") == _page("cartography", 1) + "\nstaged prose\n"
    assert _git(["ls-files", "--", _NEW], repo).strip() == _NEW


def test_recount_failing_before_the_parent_is_known_is_recorded(tmp_path, monkeypatch):
    repo = _repo(tmp_path)

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(atlas_catchup, "atlas_recount_needed", _boom)
    _write(repo, _NEW, "x = 1\n")
    reply = _commit(repo, paths=[_NEW])
    assert reply["committed"], reply
    assert any(r["kind"] == "fold_error" and r["sha"] == _head(repo) for r in _rows(repo))


def test_stalled_object_read_after_landing_does_not_raise(tmp_path, monkeypatch):
    def _stall(*args, **kwargs):
        raise PackReadDeadline("stall")

    monkeypatch.setattr(git_commit, "read_object", _stall)
    plan = {_PAGE: ((0o100644, "0" * 40), (0o100644, "1" * 40))}
    assert git_commit._write_untouched(tmp_path, tmp_path, plan) == ()


def test_index_info_publish_leaves_a_moved_entry_alone(tmp_path):
    repo = _repo(tmp_path)
    parent = _git(["rev-parse", f"HEAD:{_PAGE}"], repo).strip()
    other = _git(["rev-parse", f"HEAD:{_OPS_PAGE}"], repo).strip()
    _write(repo, _PAGE, "staged\n")
    _git(["add", _PAGE], repo)
    entry = _git(["ls-files", "-s", "--", _PAGE], repo)
    writer = index_write.GitIndexInfoPublish(
        repo, {_PAGE: (0o100644, other)}, {_PAGE: (0o100644, parent)}
    )
    writer.publish()
    assert writer.kept == (_PAGE,)
    assert _git(["ls-files", "-s", "--", _PAGE], repo) == entry
