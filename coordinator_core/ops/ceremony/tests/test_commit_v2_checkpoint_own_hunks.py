"""A wave checkpoint through `ceremony.commit_v2` lands the run's own hunks only and withholds
paths whose hunks no baseline attributes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, run_hunk_claims, run_write_prints
from coordinator_core.ops.dispatch_emit.run_hunk_claims import HunkSplit
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REAL_RUN_ID = checkpoint_hunks.checkpoint_run_id
SELF = "cko-self"
PLAN = "state/mise-inventory/run.spine.md"
BASE_TEXT = "".join(f"line{i}\n" for i in range(1, 11))


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _call(repo: Path, params: dict) -> dict:
    return commit_v2._handler(params, repo_root=repo / ".git")


def _message(base: str) -> str:
    return f"checkpoint(wave 1): 1 rows — r1\n\nCheckpoint-Plan: {PLAN}\nCheckpoint-Base: {base}\n"


def _params(repo: Path, paths: list) -> dict:
    base = _git(["rev-parse", "HEAD"], repo).strip()
    return {
        "paths": paths, "skip_missing": True, "gone_tracked_as_deleted": True,
        "message": _message(base),
    }


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "shared.txt").write_bytes(BASE_TEXT.encode())
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda root, message, sid: "run1")
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(
        run_write_prints, "read", lambda r, run: {"shared.txt": "recorded", "mine.txt": "recorded"},
    )
    return root


def _edit_shared(repo: Path) -> None:
    lines = BASE_TEXT.splitlines(keepends=True)
    lines[1], lines[8] = "OWN\n", "FOREIGN\n"
    (repo / "shared.txt").write_bytes("".join(lines).encode())


def test_checkpoint_lands_own_hunk_and_leaves_foreign_hunk_in_worktree(repo, monkeypatch):
    _edit_shared(repo)
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(own=[h for h in hunks if h.old_start == 2]),
    )

    result = _call(repo, _params(repo, ["shared.txt"]))

    assert result["committed"] is True, result
    landed = _git(["show", "HEAD:shared.txt"], repo)
    assert "OWN" in landed and "FOREIGN" not in landed
    assert "FOREIGN" in (repo / "shared.txt").read_text()
    assert "checkpoint_withheld_paths" not in result


def test_checkpoint_withholds_path_with_unattributed_hunk(repo, monkeypatch):
    _edit_shared(repo)
    (repo / "mine.txt").write_bytes(b"mine\n")
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(own=hunks[:1], unattributed=hunks[1:]),
    )

    result = _call(repo, _params(repo, ["shared.txt", "mine.txt"]))

    assert result["committed"] is True, result
    assert result["checkpoint_withheld_paths"] == ["shared.txt"]
    assert set(_git(["show", "--name-only", "--format=", "HEAD"], repo).split()) == {"mine.txt"}
    assert "FOREIGN" in (repo / "shared.txt").read_text()


def test_checkpoint_with_every_path_withheld_commits_nothing(repo, monkeypatch):
    _edit_shared(repo)
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(unattributed=list(hunks)),
    )
    head = _git(["rev-parse", "HEAD"], repo).strip()

    result = _call(repo, _params(repo, ["shared.txt"]))

    assert result.get("committed") is not True
    assert result["checkpoint_withheld_paths"] == ["shared.txt"]
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def _params_no_ids(repo: Path, paths: list, subject: str = "checkpoint(wave 0): 5 rows") -> dict:
    base = _git(["rev-parse", "HEAD"], repo).strip()
    return {
        "paths": paths, "skip_missing": True, "gone_tracked_as_deleted": True,
        "message": f"{subject}\n\nCheckpoint-Plan: {PLAN}\nCheckpoint-Base: {base}\n",
    }


@pytest.mark.parametrize("subject", ["checkpoint(wave 0): 5 rows", "wave 0 rows landed"])
def test_checkpoint_without_the_id_list_still_lands_only_own_hunks(repo, monkeypatch, subject):
    _edit_shared(repo)
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(own=[h for h in hunks if h.old_start == 2]),
    )

    result = _call(repo, _params_no_ids(repo, ["shared.txt"], subject))

    assert result["committed"] is True, result
    landed = _git(["show", "HEAD:shared.txt"], repo)
    assert "OWN" in landed and "FOREIGN" not in landed
    assert "FOREIGN" in (repo / "shared.txt").read_text()


def test_checkpoint_without_the_id_list_and_unresolved_run_never_commits_whole(repo, monkeypatch):
    _edit_shared(repo)
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda root, message, sid: None)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    result = _call(repo, _params_no_ids(repo, ["shared.txt"]))

    assert result.get("committed") is not True
    assert result["checkpoint_withheld_paths"] == ["shared.txt"]
    assert "run unresolved" in result["error"]
    assert _git(["rev-parse", "HEAD"], repo).strip() == head
    assert "FOREIGN" in (repo / "shared.txt").read_text()


def test_plan_reemit_run_lands_its_wave_checkpoint(repo, monkeypatch):
    """A plan re-emit's live token binds no sizing; the run resolves through its emission receipt."""
    import json

    from coordinator_core.ops.dispatch_emit import run_token

    _edit_shared(repo)
    script = "scratch/gnmi-reemit.workflow.mjs"
    (repo / "scratch").mkdir()
    (repo / f"{script}.emitted.json").write_text(json.dumps({"plan_relpath": PLAN}), encoding="utf-8")
    run_token.mint(repo, "warp-reemit-1", script, session_id=SELF)
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", _REAL_RUN_ID)
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(own=[h for h in hunks if h.old_start == 2]),
    )

    result = _call(repo, _params_no_ids(repo, ["shared.txt"]))

    assert result["committed"] is True, result
    landed = _git(["show", "HEAD:shared.txt"], repo)
    assert "OWN" in landed and "FOREIGN" not in landed


def test_run_of_another_plan_still_withholds_the_checkpoint(repo, monkeypatch):
    import json

    from coordinator_core.ops.dispatch_emit import run_token

    _edit_shared(repo)
    script = "scratch/other.workflow.mjs"
    (repo / "scratch").mkdir()
    (repo / f"{script}.emitted.json").write_text(json.dumps({"plan_relpath": "docs/plans/other.md"}), encoding="utf-8")
    run_token.mint(repo, "warp-other-1", script, session_id=SELF)
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", _REAL_RUN_ID)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    result = _call(repo, _params_no_ids(repo, ["shared.txt"]))

    assert result.get("committed") is not True
    assert "run unresolved" in result["error"]
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_withheld_file_names_the_foreign_hunk(repo, monkeypatch):
    _edit_shared(repo)
    (repo / "mine.txt").write_bytes(b"mine\n")
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(
            own=[h for h in hunks if h.old_start == 2], unattributed=[h for h in hunks if h.old_start == 9]
        ),
    )

    result = _call(repo, _params_no_ids(repo, ["shared.txt", "mine.txt"]))

    assert result["committed"] is True, result
    assert result["checkpoint_withheld_paths"] == ["shared.txt"]
    assert "@@ -9,1 @@" in result["checkpoint_withheld_reasons"]["shared.txt"]


def test_withheld_reasons_cover_every_path_and_name_the_site_when_unrecorded():
    got = commit_v2._withheld_reasons(
        ["a.py", "sub\\b.py", "c.py"], {"a.py": "recorded", "sub/b.py": "  ", "other.py": "stray"}, "site-x"
    )
    assert got == {"a.py": "recorded", "sub/b.py": "unrecorded: site-x", "c.py": "unrecorded: site-x"}


def test_name_withheld_names_an_unrecorded_path_loudly_and_keys_every_path():
    out = commit_v2._name_withheld(
        {"error": "nothing", "nothing_to_commit": True}, ["a.py", "b.py"], {"a.py": "why a"}
    )
    assert out["checkpoint_withheld_reasons"] == {"a.py": "why a", "b.py": "unrecorded: _name_withheld"}
    assert "b.py: unrecorded: _name_withheld" in out["error"]
    assert "withheld'" not in out["error"]


def test_non_checkpoint_commit_lands_the_file_whole(repo):
    _edit_shared(repo)

    result = _call(repo, {"paths": ["shared.txt"], "message": "plain"})

    assert result["committed"] is True, result
    assert "FOREIGN" in _git(["show", "HEAD:shared.txt"], repo)
    assert "checkpoint_withheld_paths" not in result


def test_unresolved_run_still_commits_a_new_file_and_the_reply_says_why_no_run(repo, monkeypatch):
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda root, message, sid: None)
    (repo / "fresh.txt").write_bytes(b"fresh\n")

    result = _call(repo, _params_no_ids(repo, ["fresh.txt"]))

    assert result["committed"] is True, result
    assert _git(["show", "HEAD:fresh.txt"], repo) == "fresh\n"
    unresolved = result["checkpoint_run_unresolved"]
    assert unresolved["condition"] == "no live run record in this repo"
    assert unresolved["candidates"] == []
    assert unresolved["reason"].startswith("run unresolved: ") and "candidate runs: none" in unresolved["reason"]
    assert "checkpoint_withheld_paths" not in result


def test_unresolved_run_commits_the_new_file_and_withholds_the_tracked_edit_with_the_reason(repo, monkeypatch):
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda root, message, sid: None)
    _edit_shared(repo)
    (repo / "fresh.txt").write_bytes(b"fresh\n")

    result = _call(repo, _params_no_ids(repo, ["shared.txt", "fresh.txt"]))

    assert result["committed"] is True, result
    assert set(_git(["show", "--name-only", "--format=", "HEAD"], repo).split()) == {"fresh.txt"}
    assert result["checkpoint_withheld_paths"] == ["shared.txt"]
    assert result["checkpoint_withheld_reasons"]["shared.txt"] == result["checkpoint_run_unresolved"]["reason"]
    assert "FOREIGN" in (repo / "shared.txt").read_text()


def test_all_withheld_error_reply_carries_the_unresolved_run(repo, monkeypatch):
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda root, message, sid: None)
    _edit_shared(repo)

    result = _call(repo, _params_no_ids(repo, ["shared.txt"]))

    assert result.get("committed") is not True
    assert result["checkpoint_run_unresolved"]["condition"] == "no live run record in this repo"
    assert result["checkpoint_run_unresolved"]["reason"] in result["error"]


def test_a_resolved_run_adds_no_unresolved_key(repo, monkeypatch):
    _edit_shared(repo)
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda r, run, path, hunks, holders: HunkSplit(own=[h for h in hunks if h.old_start == 2]),
    )

    result = _call(repo, _params_no_ids(repo, ["shared.txt"]))

    assert result["committed"] is True, result
    assert "checkpoint_run_unresolved" not in result
