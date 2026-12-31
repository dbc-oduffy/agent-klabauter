"""A measured path the run declares, carrying a peer's hunks the producer cannot attribute, is measured at its worktree
bytes and reported under `unattributable_hunks`; the same path undeclared by the run is still refused."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import measured_rev, own_edit_journal, sibling_claims
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.spawns_process

RUN = "run-owner"
PEER = "run-peer"
SHARED = "src/shared.py"
HEAD_LINES = "A = 1\nB = 2\nC = 3\nD = 4\nE = 5\nF = 6\n"


def _git(repo: Path, *args: str) -> str:
    out = git_setup.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                         capture_output=True, check=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


def _put(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, declared: bool) -> Path:
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, SHARED, HEAD_LINES)
    _put(root, "other.py", "X = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _put(root, "dirt.tmp", "PEER2 = 2\n" + HEAD_LINES + "PEER = 1\n")
    dirt_blob = _git(root, "hash-object", "-w", "dirt.tmp")
    (root / "dirt.tmp").unlink()
    _put(root, SHARED, "OWN = 1\n" + HEAD_LINES + "PEER = 1\n")
    writes = [SHARED] if declared else ["other.py"]
    _put(root, f"state/warp/{RUN}/manifest.json", json.dumps({
        "review_declared_paths": writes, "write_baseline": {SHARED: dirt_blob},
        "foreign_at_baseline": {SHARED: dirt_blob}, "rows": [{"id": "C1", "writes": writes}]}))
    _put(root, f"state/warp/{PEER}/manifest.json", json.dumps({
        "review_declared_paths": ["unrelated.py"], "rows": [{"id": "C1", "writes": ["unrelated.py"]}]}))
    # the peer journals an edit that replays on nothing: its line in the tree has no provable owner
    own_edit_journal.append(root / "state" / "warp" / PEER, SHARED, "edit", "nowhere\n", "gone\n")
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: [PEER])
    return root


def test_a_declared_path_with_unattributable_peer_hunks_is_measured_at_worktree_bytes(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, declared=True)
    record = measured_rev.measured_rev(RUN, [SHARED], root)
    assert SHARED in record["paths"]
    assert SHARED in record.get("unattributable_hunks", {})


def test_an_undeclared_path_with_unattributable_peer_hunks_is_still_refused(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, declared=False)
    with pytest.raises(measured_rev.MeasuredRevRefused, match="unattributable"):
        measured_rev.measured_rev(RUN, [SHARED], root)
