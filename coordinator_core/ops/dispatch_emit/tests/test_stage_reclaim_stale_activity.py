"""Stage reclaims a staged blocker with no halted.json whose activity is past the staged wall."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import StageWaiting, stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_live_overlap import SCRIPT, repo  # noqa: F401
from coordinator_core.ops.warp_run_deliverable import STAGED_STALE_SECONDS

PEER = "peer"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _staged_peer(root: Path, monkeypatch: pytest.MonkeyPatch, *, age_s: float) -> None:
    """A live-pid, token-held, index-claimed peer at stage `staged` with no halted.json, quiet for `age_s`."""
    from coordinator_core.ops.dispatch_emit import live_run_writes
    from coordinator_core.session import core

    run_token.mint(root, PEER, SCRIPT, session_id="s-peer", launcher_pid=4242)
    monkeypatch.setattr(core, "pid_alive", lambda pid: True)
    scratch = root / "scratch" / "warp" / PEER
    scratch.mkdir(parents=True, exist_ok=True)
    manifest = {"rows": [{"id": "P1", "writes": ["pkg/b.py"]}]}
    (scratch / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    live_run_writes.index_stage(root, PEER, manifest)
    seen = time.time() - age_s
    rec = record_dir(root, PEER)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "started_at": _iso(seen), "last_activity_at": _iso(seen)}), encoding="utf-8"
    )
    for path in [scratch, scratch / "manifest.json", rec, *rec.iterdir()]:
        if path.name != "run-stage.json":
            os.utime(path, (seen, seen))


def test_staged_blocker_past_the_wall_is_reclaimed(repo, monkeypatch) -> None:  # noqa: F811
    _staged_peer(repo, monkeypatch, age_s=STAGED_STALE_SECONDS + 3600)
    run_token.mint(repo, "mine", SCRIPT, session_id=None)
    report: dict = {}
    assert stage(repo, run_id="mine", plan_rel=PLAN_REL, family_report=report).rows
    assert [r["run_id"] for r in report["reclaimed"]] == [PEER]
    lines = [json.loads(x) for x in (record_dir(repo, "mine") / "notes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(x.get("stage_reclaim") == PEER and x.get("run") == "mine" for x in lines)
    assert not any(r["run_id"] == PEER for r in run_token.live_records(repo))


def test_staged_blocker_inside_the_wall_still_parks(repo, monkeypatch) -> None:  # noqa: F811
    _staged_peer(repo, monkeypatch, age_s=STAGED_STALE_SECONDS - 3600)
    run_token.mint(repo, "mine", SCRIPT, session_id=None)
    report: dict = {}
    with pytest.raises(StageWaiting):
        stage(repo, run_id="mine", plan_rel=PLAN_REL, family_report=report)
    assert "reclaimed" not in report
    assert any(r["run_id"] == PEER for r in run_token.live_records(repo))
