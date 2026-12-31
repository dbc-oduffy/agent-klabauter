"""The dead-owner reap leaves a local halted.json for each reaped non-terminal run and never commits it."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import abandoned_runs as ar
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.win_portability import no_console_creationflags

STALE = "ask-20261001T000001-aaaaaa"
MARKED = "ask-20261001T000002-bbbbbb"
ENDED = "ask-20261001T000003-cccccc"
SIZING = "state/sizings/orphan.yaml"
PRIOR = {"status": "halted", "halted": "run_failed", "sizing_rel": None, "reason": "earlier halt"}


def _git(args, cwd: Path) -> str:
    return git_setup.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
                          **no_console_creationflags()).stdout


def _record(root: Path, run_id: str, files: dict[str, str]) -> Path:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "ask.md").write_text("ask\n", encoding="utf-8")
    for name, text in files.items():
        (rec / name).write_text(text, encoding="utf-8")
    stamp = time.time() - (run_token.TTL_SECONDS + 3600)
    for f in rec.iterdir():
        os.utime(f, (stamp, stamp))
    return rec


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    (root / "state" / "sizings").mkdir(parents=True)
    (root / SIZING).write_text("a: 1\n", encoding="utf-8")
    _record(root, STALE, {"run.json": json.dumps({"sizing_rel": SIZING})})
    _record(root, MARKED, {"halted.json": json.dumps(PRIOR)})
    _record(root, ENDED, {"run-stage.json": json.dumps({"stage": "landed"})})
    return root


def _reap(root: Path, **params) -> dict:
    return ar._handler(params, repo_root=root / ".git")


def _marker(root: Path, run_id: str) -> Path:
    return root / "state" / "warp" / run_id / "halted.json"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_reaped_run_gains_an_abandoned_marker_that_the_commit_carries(repo: Path) -> None:
    out = _reap(repo)

    assert STALE in out["reaped"]
    marker = json.loads(_marker(repo, STALE).read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "abandoned"
    assert marker["sizing_rel"] == SIZING
    names = set(_git(["show", "--name-only", "--format=", "HEAD"], repo).split())
    assert f"state/run-evidence/2026-10/{STALE}/outcome.json" in names
    assert f"state/warp/{STALE}/halted.json" in names


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_existing_marker_is_never_overwritten(repo: Path) -> None:
    before = _marker(repo, MARKED).read_bytes()

    _reap(repo)

    assert _marker(repo, MARKED).read_bytes() == before


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_terminal_run_gains_no_marker(repo: Path) -> None:
    out = _reap(repo)

    assert ENDED in out["reaped"]
    assert not _marker(repo, ENDED).exists()


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("failure", ["false", "raises"])
def test_marker_write_failure_does_not_stop_the_reap(repo: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    def broken(record_dir, halt):
        if failure == "raises":
            raise RuntimeError("disk gone")
        return False

    monkeypatch.setattr(halted_run, "record_unrecorded_halt", broken)

    out = _reap(repo)

    assert out["ok"] is True and STALE in out["reaped"] and out["committed_sha"]
    assert {"run_id": STALE, "reason": "halt-marker-write-failed"} in out["skipped"]
    assert not _marker(repo, STALE).exists()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_dry_run_writes_no_marker(repo: Path) -> None:
    out = _reap(repo, dry_run=True)

    assert STALE in out["reaped"]
    assert not _marker(repo, STALE).exists()
