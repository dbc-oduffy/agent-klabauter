"""land_run halted mode over a peer-owned merge defers the halt commit instead of refusing sha-less."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import merge_owner
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_dir
from coordinator_core.ops import merge_branch_into_workstream as mbw
from coordinator_core.ops.dispatch_emit import land_run_halt, peer_merge_hold
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261015T000000-aaaaaa"
PEER = "ask-20261015T000001-bbbbbb"
HALT = {"halted": "refusal", "reason": "estimate L needs a PM touchpoint"}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, "base.txt", "base\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    _git(tmp_path, "checkout", "-q", "-b", "theirs")
    _write(tmp_path, "theirs.txt", "theirs\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "theirs")
    _git(tmp_path, "checkout", "-q", "main")
    _write(tmp_path, "ours.txt", "ours\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "ours")
    for name in ("ask.md", "run.json"):
        _write(tmp_path, f"{RECORD_DIR_ROOT}/{RUN}/{name}", f"{name}\n")
    _write(tmp_path, f"{RECORD_DIR_ROOT}/{PEER}/run.json", "run.json\n")
    return tmp_path


def _call(root: Path) -> dict:
    return land_run_halt.land(root, root, {"run_id": RUN, HALTED_RECORD_PARAM: HALT})


def test_a_peer_owned_merge_defers_the_halt_commit(repo):
    mbw.merge_branch_into_workstream("theirs", "r", repo, stage=True, run_id=PEER)
    head = _git(repo, "rev-parse", "HEAD")

    out = _call(repo)

    assert out["committed"] is False and out["sha"] is None
    assert out["deferred"] is True and out["refused"] is None
    assert out["held_by_merge"] == PEER
    assert "dispatch.ask_gate" in out["next_action"]
    assert _git(repo, "rev-parse", "HEAD") == head
    assert (resolve_git_dir(repo) / "MERGE_HEAD").exists()
    assert (repo / RECORD_DIR_ROOT / RUN / "halted.json").is_file()
    assert (repo / RECORD_DIR_ROOT / RUN / peer_merge_hold.DEFERRAL_NAME).is_file()
    pending = dict(peer_merge_hold.pending_deferrals(repo))
    assert pending[RUN]["worktree_root"] == str(repo) and pending[RUN]["repo_root"] == str(repo)


def test_an_unowned_merge_defers_as_unknown(repo):
    mbw.merge_branch_into_workstream("theirs", "r", repo, stage=True)
    assert merge_owner.owner(repo) is None

    out = _call(repo)

    assert out["deferred"] is True and out["held_by_merge"] == peer_merge_hold.UNKNOWN_OWNER


def test_no_merge_still_commits_and_writes_no_deferral(repo):
    out = _call(repo)

    assert out["committed"] is True, out
    assert not out.get("deferred")
    assert peer_merge_hold.pending_deferrals(repo) == []


def test_a_run_owned_merge_is_not_deferred(repo):
    mbw.merge_branch_into_workstream("theirs", "r", repo, stage=True, run_id=RUN)

    out = _call(repo)

    assert out["refused"] == land_run_halt.HALT_ON_RUN_OWNED_MERGE
    assert "deferred" not in out
    assert peer_merge_hold.pending_deferrals(repo) == []


def test_a_merge_opening_during_the_commit_defers_the_refusal(repo, monkeypatch):
    from coordinator_core.git import commit as git_commit

    real = git_commit.commit_paths

    def _merge_opens_then_refuses(*args, **kwargs):
        mbw.merge_branch_into_workstream("theirs", "r", repo, stage=True, run_id=PEER)
        return real(*args, **kwargs)

    monkeypatch.setattr(git_commit, "commit_paths", _merge_opens_then_refuses)

    out = _call(repo)

    assert out["deferred"] is True and out["held_by_merge"] == PEER and out["refused"] is None
    assert RUN in dict(peer_merge_hold.pending_deferrals(repo))


def test_a_refusal_with_no_merge_open_stays_a_commit_refusal(repo, monkeypatch):
    from coordinator_core.git import commit as git_commit

    def _refuse(*args, **kwargs):
        raise git_commit.CommitRefused("pathspec outside the run")

    monkeypatch.setattr(git_commit, "commit_paths", _refuse)

    out = _call(repo)

    assert out["refused"] == "commit-refused" and "deferred" not in out
    assert peer_merge_hold.pending_deferrals(repo) == []
