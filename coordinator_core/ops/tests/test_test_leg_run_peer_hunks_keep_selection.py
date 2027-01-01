"""A measured test leg whose run shares a file with a peer's unattributed hunk still tests the run's product: the
leg never falls back to git HEAD (`measured_rev_refused`) and never reports a pass with nothing run because of it.
Drives `test_leg_run.main --measured` through the real measured-rev producer, not a hand-written record."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_edit_journal, sibling_claims

pytestmark = pytest.mark.spawns_process

RUN = "run-owner"
PEER = "run-peer"
TEST = "tests/test_new.py"
SHARED = "src/shared.py"
HEAD_LINES = "A = 1\nB = 2\nC = 3\nD = 4\nE = 5\nF = 6\n"
PEER_BLOCK = "PEER = 1\n"
OWN_BLOCK = "OWN = 1\n"
TEST_TEXT = "def test_new():\n    assert True\n"


def _git(repo: Path, *args: str) -> str:
    out = git_setup.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                         capture_output=True, check=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


def _put(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, peer_declares: bool, extra_peer_block: str) -> Path:
    """A repo whose SHARED file carries dirt that predates the run's baseline (the peer's `PEER_BLOCK`, plus
    `extra_peer_block` the worktree no longer holds) beside the run's own edit; the run's product is a new
    test file TEST that HEAD lacks. A live peer run is listed unlanded."""
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, SHARED, HEAD_LINES)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _put(root, "dirt.tmp", extra_peer_block + HEAD_LINES + PEER_BLOCK)
    dirt_blob = _git(root, "hash-object", "-w", "dirt.tmp")
    (root / "dirt.tmp").unlink()
    _put(root, SHARED, OWN_BLOCK + HEAD_LINES + PEER_BLOCK)
    _put(root, TEST, TEST_TEXT)
    _put(root, f"state/warp/{RUN}/manifest.json", json.dumps({
        "review_declared_paths": [TEST, SHARED], "declared_test_targets": [TEST],
        "write_baseline": {SHARED: dirt_blob}, "foreign_at_baseline": {SHARED: dirt_blob},
        "rows": [{"id": "C1", "writes": [TEST, SHARED]}]}))
    peer_writes = [SHARED] if peer_declares else ["unrelated.py"]
    _put(root, f"state/warp/{PEER}/manifest.json", json.dumps({
        "review_declared_paths": peer_writes, "rows": [{"id": "C1", "writes": peer_writes}]}))
    if peer_declares:
        own_edit_journal.append(root / "state" / "warp" / PEER, SHARED, "edit", "F = 6\n", "F = 6\n" + PEER_BLOCK)
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: [PEER])
    monkeypatch.chdir(root)
    return root


def _measured_leg(root: Path, out: Path) -> dict:
    tlr.main(["--repo-root", str(root), "--measured", "--run-id", RUN, "--out", str(out), "--", TEST])
    return json.loads(out.read_text(encoding="utf-8"))


def test_a_peer_hunk_the_producer_cannot_attribute_never_sends_the_leg_to_git_head(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, peer_declares=False, extra_peer_block="PEER2 = 2\n")
    data = _measured_leg(root, tmp_path / "leg.json")
    assert "measured_rev_refused" not in data, data.get("measured_rev_refused")
    assert data.get("measured_rev_source") != "git-head", data
    assert data["tests_run"] >= 1, data
    assert data.get("zero_run_cause") is None, data
    assert data["status"] == "pass", data


def test_an_attributable_peer_hunk_keeps_the_measured_revision_and_runs_the_test(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, peer_declares=True, extra_peer_block="")
    data = _measured_leg(root, tmp_path / "leg.json")
    assert "measured_rev_refused" not in data, data
    assert data["tests_run"] >= 1, data
    assert data["status"] == "pass", data
