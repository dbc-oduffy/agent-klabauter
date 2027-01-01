"""`dispatch.land_blobs` of a shared file commits HEAD plus the run's own hunks, never the worktree file."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_blobs, own_edit_journal, run_token
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_blobs_contract as contract
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

X = "pkg/shared.py"
OWN_RUN = "ask-20261114T100000-aaaaaa"
PEER_RUN = "ask-20261114T100001-bbbbbb"
LINES = 120


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


def _body(**edits: str) -> bytes:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return ("\n".join(rows) + "\n").encode("utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "pkg").mkdir()
    (root / X).write_bytes(_body())
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setattr(
        run_token, "live_records", lambda r: iter([{"run_id": OWN_RUN, "session_id": "S"}, {"run_id": PEER_RUN, "session_id": "S2"}])
    )
    return root


def _journal(root: Path, run_id: str, old: str, new: str) -> None:
    own_edit_journal.append(record_dir(root, run_id), X, "edit", old, new, run_id=run_id, agent_id="executor")


def _fire(root: Path) -> dict:
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=(X,)),))
    (root / "run.mjs").write_text(render_marker(request) + "\n", encoding="utf-8")
    params = {"script_path": "run.mjs", "run_id": OWN_RUN, "inline_review": reviewed(), "incomplete_chunks": []}
    return land_blobs._handler(params, repo_root=root / ".git")


def test_run_a_lands_only_its_hunks_and_run_b_hunks_stay_uncommitted(repo):
    both = _body(l5="x_5 = 'PEER'", l115="x_115 = 'OWN'")
    (repo / X).write_bytes(both)
    _journal(repo, OWN_RUN, "x_115 = 115", "x_115 = 'OWN'")
    _journal(repo, PEER_RUN, "x_5 = 5", "x_5 = 'PEER'")

    out = _fire(repo)

    assert out["committed"] is True, out
    committed = _git(["show", f"HEAD:{X}"], repo).splitlines()
    assert committed[114] == "x_115 = 'OWN'"
    assert committed[4] == "x_5 = 5"
    assert (repo / X).read_bytes() == both
    assert "+x_5 = 'PEER'" in _git(["diff", "HEAD", "--", X], repo)


def test_a_sibling_hunk_with_no_replayable_own_delta_refuses(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    (repo / X).write_bytes(_body(l5="x_5 = 'PEER'", l115="x_115 = 'OWN'"))
    _journal(repo, PEER_RUN, "x_5 = 5", "x_5 = 'PEER'")

    out = _fire(repo)

    assert out["committed"] is False
    assert out["refused"] == contract.FOREIGN_HUNK
    assert out["foreign_runs"] == [PEER_RUN]
    assert _git(["rev-parse", "HEAD"], repo) == head


def test_without_a_live_sibling_holding_the_path_the_worktree_file_lands(repo):
    own = _body(l115="x_115 = 'OWN'")
    (repo / X).write_bytes(own)
    _journal(repo, OWN_RUN, "x_115 = 115", "x_115 = 'OWN'")

    out = _fire(repo)

    assert out["committed"] is True, out
    assert _git(["show", f"HEAD:{X}"], repo).encode() + b"\n" == own
