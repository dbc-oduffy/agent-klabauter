"""A held run left at stage `minted` with no recent activity releases its declared paths to another
run's `review_prep.declared_paths_for_run` and records a halted outcome; a run with recent activity
still withholds them."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep, warp_run_deliverable
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
from coordinator_core.session import core as session_core

SELF = "5e1f0000-0000-4000-8000-0000000000a1"
PEER = "5e1f0000-0000-4000-8000-0000000000b2"
PATH = "src/held.py"


def _stamp(age_seconds: float) -> str:
    return datetime.fromtimestamp(time.time() - age_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    session_core.init(SELF, cwd=str(root))
    session_core.init(PEER, cwd=str(root))
    own = record_dir(root, "run-own")
    own.mkdir(parents=True)
    (own / "manifest.json").write_text(json.dumps({"review_declared_paths": [PATH]}), encoding="utf-8")
    return root


def _peer(repo: Path, *, stage: str | None, age: float = 0.0) -> Path:
    """Run `run-peer`: a live token held by PEER, its manifest declaring PATH, and (when `stage`) a
    run-stage record last active `age` seconds ago."""
    peer = record_dir(repo, "run-peer")
    peer.mkdir(parents=True)
    (peer / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": [PATH]}], "doc_writes": []}), encoding="utf-8"
    )
    run_token.mint(repo, "run-peer", "peer.mjs", session_id=PEER)
    if stage:
        write_run_stage_at(peer, stage, now=_stamp(age))
    _age_files(peer, age)
    return peer


def _age_files(directory: Path, age: float) -> None:
    """Back-date every file in `directory` so only an explicit launcher write reads as fresh."""
    when = time.time() - age
    for entry in directory.iterdir():
        os.utime(entry, (when, when))


def _paths(repo: Path):
    return review_prep.declared_paths_for_run(repo, "run-own", own_session=SELF)


def test_a_peer_stale_at_minted_releases_its_paths_and_is_halted(repo):
    peer = _peer(repo, stage="minted", age=warp_run_deliverable.MINTED_STALE_SECONDS + 600)
    assert _paths(repo) == [PATH]
    assert warp_run_deliverable._halted(repo, "run-peer")
    marker = json.loads((peer / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == warp_run_deliverable.ABANDONED_AT_MINTED
    assert "minted" in marker["reason"]


def test_a_stale_stamp_with_fresh_launcher_artifact_is_live_and_not_halted(repo):
    peer = _peer(repo, stage="minted", age=warp_run_deliverable.MINTED_STALE_SECONDS + 600)
    (peer / "resume.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)
    assert not (peer / "halted.json").exists()


def test_a_stale_stamp_with_fresh_scratch_run_dir_write_is_live(repo):
    peer = _peer(repo, stage="minted", age=warp_run_deliverable.MINTED_STALE_SECONDS + 600)
    scratch = repo / warp_run_deliverable.RUN_DIR_ROOT / "run-peer"
    scratch.mkdir(parents=True)
    (scratch / "submission.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)
    assert not (peer / "halted.json").exists()


def test_a_peer_with_recent_activity_at_minted_still_withholds(repo):
    peer = _peer(repo, stage="minted", age=60)
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)
    assert not (peer / "halted.json").exists()


def test_a_staged_peer_idle_past_the_minted_bound_still_withholds(repo):
    _peer(repo, stage="staged", age=warp_run_deliverable.MINTED_STALE_SECONDS + 600)
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)


def test_a_staged_peer_idle_past_the_staged_bound_releases_its_paths_and_is_halted(repo):
    peer = _peer(repo, stage="staged", age=warp_run_deliverable.STAGED_STALE_SECONDS + 600)
    assert _paths(repo) == [PATH]
    marker = json.loads((peer / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == warp_run_deliverable.ABANDONED_AT_STAGED
    assert "staged" in marker["reason"]


def test_a_staged_peer_with_recent_activity_still_withholds(repo):
    peer = _peer(repo, stage="staged", age=60)
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)
    assert not (peer / "halted.json").exists()


def test_a_stale_staged_peer_with_a_fresh_artifact_is_released_by_the_wall_timeout_not_abandonment(repo):
    peer = _peer(repo, stage="staged", age=warp_run_deliverable.STAGED_STALE_SECONDS + 600)
    stage_file = peer / "run-stage.json"
    data = json.loads(stage_file.read_text(encoding="utf-8"))
    data["started_at"] = _stamp(warp_run_deliverable.RUN_WALL_TIMEOUT_SECONDS + 600)
    stage_file.write_text(json.dumps(data), encoding="utf-8")
    (peer / "resume.json").write_text("{}", encoding="utf-8")
    assert _paths(repo) == [PATH]
    marker = json.loads((peer / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == warp_run_deliverable.WALL_TIMEOUT


def test_a_staged_peer_with_a_fresh_artifact_under_the_wall_bound_still_withholds(repo):
    peer = _peer(repo, stage="staged", age=warp_run_deliverable.RUN_WALL_TIMEOUT_SECONDS - 600)
    (peer / "resume.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)
    assert not (peer / "halted.json").exists()


def test_a_peer_with_no_stage_record_still_withholds(repo):
    _peer(repo, stage=None)
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)


def test_a_minted_peer_with_no_parseable_stamp_still_withholds(repo):
    peer = _peer(repo, stage="minted", age=0)
    stage_file = peer / "run-stage.json"
    data = json.loads(stage_file.read_text(encoding="utf-8"))
    data["last_activity_at"] = "not-a-time"
    data.pop("started_at", None)
    stage_file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="no reviewable paths"):
        _paths(repo)


def _stale_minted_peer(repo: Path) -> Path:
    return _peer(repo, stage="minted", age=warp_run_deliverable.MINTED_STALE_SECONDS + 600)


def test_a_plan_started_minted_peer_is_not_stale_at_minted(repo):
    peer = _stale_minted_peer(repo)
    assert warp_run_deliverable._stale_at_minted(repo, "run-peer")
    stage_file = peer / "run-stage.json"
    data = json.loads(stage_file.read_text(encoding="utf-8"))
    data["plan_started_at"] = _stamp(0)
    stage_file.write_text(json.dumps(data), encoding="utf-8")
    _age_files(peer, warp_run_deliverable.MINTED_STALE_SECONDS + 600)
    assert not warp_run_deliverable._stale_at_minted(repo, "run-peer")


def _log_refire(peer: Path, script: Path) -> None:
    line = {"script_path": str(script), "launched_at": time.time(), "kind": "refire"}
    (peer / "refire-launches.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    _age_files(peer, warp_run_deliverable.MINTED_STALE_SECONDS + 600)


def test_a_refire_launched_minted_peer_with_its_script_is_not_stale_at_minted(repo):
    peer = _stale_minted_peer(repo)
    script = repo / "launch.mjs"
    script.write_text("", encoding="utf-8")
    _log_refire(peer, script)
    assert not warp_run_deliverable._stale_at_minted(repo, "run-peer")


def test_a_refire_launch_whose_script_is_gone_is_still_stale_at_minted(repo):
    peer = _stale_minted_peer(repo)
    _log_refire(peer, repo / "gone.mjs")
    assert warp_run_deliverable._stale_at_minted(repo, "run-peer")


def test_a_same_reason_rehalt_abandonment_exits_to_revise_not_refire(repo, monkeypatch):
    peer = _stale_minted_peer(repo)
    (peer / "run.json").write_text(json.dumps({"sizing_rel": "plans/x.md"}), encoding="utf-8")
    from coordinator_core.ops.dispatch_emit import refire_noop

    monkeypatch.setattr(refire_noop, "same_reason_rehalt", lambda root, run_id, resume_ledger=None: "run-earlier")
    spooled = []
    monkeypatch.setattr(warp_run_deliverable, "_spool_retry", lambda *a, **k: spooled.append(a))
    warp_run_deliverable._halt_abandoned(repo, "run-peer")
    marker = json.loads((peer / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == warp_run_deliverable.ABANDONED_AT_MINTED
    assert "same_reason_rehalt" in json.dumps(marker["next_action"])
    assert "workflow.revise" in json.dumps(marker["next_action"])
    assert spooled == []


def test_a_first_abandonment_with_no_same_reason_lineage_still_spools_the_retry(repo, monkeypatch):
    peer = _stale_minted_peer(repo)
    (peer / "run.json").write_text(json.dumps({"sizing_rel": "plans/x.md"}), encoding="utf-8")
    from coordinator_core.ops.dispatch_emit import refire_noop

    monkeypatch.setattr(refire_noop, "same_reason_rehalt", lambda root, run_id, resume_ledger=None: None)
    spooled = []
    monkeypatch.setattr(warp_run_deliverable, "_spool_retry", lambda *a, **k: spooled.append(a))
    warp_run_deliverable._halt_abandoned(repo, "run-peer")
    assert len(spooled) == 1
