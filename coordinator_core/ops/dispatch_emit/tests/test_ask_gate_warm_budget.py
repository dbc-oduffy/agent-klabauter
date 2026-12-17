"""The warm gate's deferred-halt drain reads no per-run JSON when no deferral record exists."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, land_run_halt
from coordinator_core.ops.dispatch_emit import peer_merge_hold as pmh
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

DEFERRED = "warp-deferred-run"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _fail(*_a, **_k):
    raise AssertionError("pending_deferral_sites read the run dirs")


def test_no_deferral_record_skips_the_json_scan(repo, monkeypatch) -> None:
    for i in range(50):
        (repo / RECORD_DIR_ROOT / f"warp-run-{i}").mkdir(parents=True)
    monkeypatch.setattr(pmh, "pending_deferral_sites", _fail)
    assert ask_gate._drain_one_deferred_halt(repo, repo, None) == {}


def test_missing_record_dir_skips_the_json_scan(repo, monkeypatch) -> None:
    monkeypatch.setattr(pmh, "pending_deferral_sites", _fail)
    assert ask_gate._drain_one_deferred_halt(repo, repo, repo / "absent") == {}


def test_a_deferral_record_still_drains(repo, monkeypatch) -> None:
    for i in range(20):
        (repo / RECORD_DIR_ROOT / f"warp-run-{i}").mkdir(parents=True)
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})
    monkeypatch.setattr(land_run_halt, "land", lambda *a: {"committed": True, "sha": "abc123"})
    out = ask_gate._drain_one_deferred_halt(repo, repo, None)
    assert out["deferred_halts_landed"] == [{"run_id": DEFERRED, "sha": "abc123"}]
    assert pmh.pending_deferrals(repo) == []


def test_a_deferral_in_the_main_root_alone_is_found(repo, tmp_path, monkeypatch) -> None:
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    pmh.write_deferral(main, DEFERRED, {"run_id": DEFERRED, "worktree_root": str(main), "repo_root": str(main)})
    monkeypatch.setattr(land_run_halt, "land", lambda *a: {"committed": True, "sha": "def456"})
    out = ask_gate._drain_one_deferred_halt(repo, repo, main)
    assert out["deferred_halts_landed"] == [{"run_id": DEFERRED, "sha": "def456"}]
