"""dispatch.terminal_commit lands an untrack row (acceptance leads with `untracked`) as an index-only
removal of exactly its declared paths: the file stays on disk and an undeclared tracked sibling stays in
the index."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import terminal_commit, untrack_rows
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ACCEPTANCE = '  acceptance: "untracked: git ls-files prints nothing"\n'


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


def _build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paths: tuple, *, untrack: bool = True):
    """A repo whose HEAD tracks `paths` and sibling b.py, with a plan row C3 declaring `paths` that asks
    `untracked` when `untrack` is true; returns (repo, script)."""
    repo, script = driver.build_fixture(tmp_path)
    for rel in (*paths, "b.py"):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{rel}\n", encoding="utf-8")
    plan = repo / driver.PLAN_REL
    text = plan.read_text(encoding="utf-8")
    if untrack:
        text = text.replace("  deferred: false\n", "  deferred: false\n" + _ACCEPTANCE)
    plan.write_text(text, encoding="utf-8")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-q", "-m", "tracked")
    request = CommitRequest(
        chunks=(ChunkCommit(id="C3", title="t3", paths=tuple(paths)),), plan_path=driver.PLAN_REL
    )
    (repo / script).write_text("// emitted script\n" + render_marker(request) + "\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    noop = tmp_path / "noop.py"
    noop.write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(terminal_commit, "CLOSE_JOB_SCRIPT", str(noop))
    return repo, script


def _fire(repo: Path, tmp_path: Path, script: str, **extra) -> dict:
    params = {
        "script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
        "inline_review": copy.deepcopy(driver.INLINE_REVIEW), **extra,
    }
    path = tmp_path / "params.json"
    path.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    return terminal_commit._handler({"task_output_path": str(path)}, repo_root=repo / ".git")


def _listed(repo: Path, *paths: str) -> str:
    return _git(repo, "ls-files", "--", *paths).strip()


def test_an_untrack_row_lands_the_removal_and_keeps_the_file_and_the_sibling(tmp_path, monkeypatch) -> None:
    repo, script = _build(tmp_path, monkeypatch, ("a.py",))
    before = (repo / "a.py").read_bytes()
    out = _fire(repo, tmp_path, script)
    assert out.get("committed") is True, json.dumps(out, default=str)
    assert out["untracked_paths"] == ["a.py"]
    assert out["untrack_evidence"] == {"clean": True, "reason": None}
    assert _git(repo, "show", "--name-status", "--format=", out["sha"]).split() == ["D", "a.py"]
    assert _listed(repo, "a.py") == ""
    assert (repo / "a.py").read_bytes() == before
    assert _listed(repo, "b.py") == "b.py"
    message = _git(repo, "log", "-1", "--format=%B", out["sha"])
    assert "Untracks: a.py" in message
    assert _git(repo, "status", "--porcelain", "--", "b.py").strip() == ""


def test_a_refire_after_the_landing_does_not_add_the_file_back(tmp_path, monkeypatch) -> None:
    repo, script = _build(tmp_path, monkeypatch, ("a.py",))
    first = _fire(repo, tmp_path, script)
    assert first.get("committed") is True, json.dumps(first, default=str)
    _fire(repo, tmp_path, script)
    assert _listed(repo, "a.py") == ""
    assert "a.py" not in _git(repo, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert (repo / "a.py").is_file()


def test_a_declared_file_missing_from_disk_lands_no_deletion_and_leaves_the_row_unmet(tmp_path, monkeypatch) -> None:
    repo, script = _build(tmp_path, monkeypatch, ("a.py",))
    (repo / "a.py").unlink()
    out = _fire(repo, tmp_path, script)
    assert out.get("untracked_paths") in (None, [])
    assert not out.get("untrack_evidence", {}).get("clean", False)
    assert "a.py" in _git(repo, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert _listed(repo, "a.py") == "a.py"


def test_a_declared_state_warp_path_lands_too(tmp_path, monkeypatch) -> None:
    rel = "state/warp/run-x/blob.json"
    repo, script = _build(tmp_path, monkeypatch, (rel,))
    out = _fire(repo, tmp_path, script)
    assert out.get("committed") is True, json.dumps(out, default=str)
    assert out["untracked_paths"] == [rel]
    assert _listed(repo, rel) == ""
    assert (repo / rel).is_file()


def test_a_plan_with_no_untrack_row_still_lands_the_edit(tmp_path, monkeypatch) -> None:
    repo, script = _build(tmp_path, monkeypatch, ("a.py",), untrack=False)
    (repo / "a.py").write_text("edited\n", encoding="utf-8")
    out = _fire(repo, tmp_path, script)
    assert out.get("committed") is True, json.dumps(out, default=str)
    assert out["untracked_paths"] == []
    assert "untrack_evidence" not in out
    assert _listed(repo, "a.py") == "a.py"
    assert _git(repo, "show", "HEAD:a.py") == "edited\n"


def test_an_unreadable_untrack_spine_refuses_and_commits_nothing(tmp_path, monkeypatch) -> None:
    repo, script = _build(tmp_path, monkeypatch, ("a.py",))
    (repo / "a.py").write_text("edited\n", encoding="utf-8")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(untrack_rows, "untrack_row_paths", lambda *a, **k: None)
    out = _fire(repo, tmp_path, script)
    assert out.get("refused") == "untrack-spine-unreadable", json.dumps(out, default=str)
    assert out.get("committed") is not True
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _listed(repo, "a.py") == "a.py"
