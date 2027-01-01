"""A park made by the live-write overlap check records what overlapped."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, ask_stage, run_token, stage_wait

PEER = "ask-20261222T140000-c176e4"
WAITER = "ask-20261222T153300-f3e1de"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for rid in (PEER, WAITER):
        ask_contract.record_dir(root, rid).mkdir(parents=True)
        run_token.mint(root, rid, "ask.mjs", session_id=None)
    ask_contract.write_run_stage(root, PEER, "staged")
    staged = root / ask_contract.RUN_DIR_ROOT / PEER
    staged.mkdir(parents=True)
    (staged / "manifest.json").write_text(json.dumps({"rows": [{"writes": ["a.py"]}]}), encoding="utf-8")
    assert ask_stage._refuse_live_write_overlap(root, PEER, ["a.py"]) is None
    return root


def test_a_park_behind_a_live_peer_records_the_overlapping_paths(repo) -> None:
    parked = ask_stage._refuse_live_write_overlap(repo, WAITER, ["a.py", "b.py"])

    assert parked["overlap"] == {PEER: {"paths": ["a.py"], "more": 0}}
    stored = stage_wait.read(repo, WAITER)
    assert stored["overlap"] == parked["overlap"]
    assert "a.py" in stored["overlap_note"]


def test_no_overlap_parks_nothing(repo) -> None:
    assert ask_stage._refuse_live_write_overlap(repo, WAITER, ["b.py"]) is None
    assert stage_wait.read(repo, WAITER) is None
