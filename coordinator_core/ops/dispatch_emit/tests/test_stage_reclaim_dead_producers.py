"""Stage reclaims a blocker whose every producer is dead; who-claims-path reports the same liveness."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token
from coordinator_core.ops.dispatch_emit.ask_stage import AskStageError, StageWaiting, stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_live_overlap import SCRIPT, repo  # noqa: F401

DEAD_PID = 2147480000
PEER = "peer"
BIN_DIR = Path(__file__).resolve().parents[4] / "coordinator" / "bin"


def _peer(root: Path, *, pid_alive: bool, monkeypatch: pytest.MonkeyPatch, writes=("pkg/b.py",)) -> None:
    """A token-held, index-claimed peer with no halt marker and launcher pid `DEAD_PID`."""
    from coordinator_core.ops.dispatch_emit import live_run_writes
    from coordinator_core.session import core

    run_token.mint(root, PEER, SCRIPT, session_id="s-peer", launcher_pid=DEAD_PID)
    d = root / "scratch" / "warp" / PEER
    d.mkdir(parents=True, exist_ok=True)
    manifest = {"rows": [{"id": "P1", "writes": list(writes)}]}
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    live_run_writes.index_stage(root, PEER, manifest)
    monkeypatch.setattr(core, "pid_alive", lambda pid: True if pid != DEAD_PID else pid_alive)


def _is_live(root: Path, run_id: str) -> bool:
    return any(r["run_id"] == run_id for r in run_token.live_records(root))


def _cli():
    loader = importlib.machinery.SourceFileLoader("session_claim_cli_reclaim", str(BIN_DIR / "session-claim-cli.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("session_claim_cli_reclaim", loader))
    loader.exec_module(mod)
    return mod


def test_dead_producer_hit_is_reclaimed_and_flagged(repo, monkeypatch) -> None:  # noqa: F811
    _peer(repo, pid_alive=False, monkeypatch=monkeypatch)
    run_token.mint(repo, "mine", SCRIPT, session_id=None)
    report: dict = {}
    assert stage(repo, run_id="mine", plan_rel=PLAN_REL, family_report=report).rows
    assert [r["run_id"] for r in report["reclaimed"]] == [PEER]
    assert report["reclaimed"][0]["paths"] == ["pkg/b.py"]
    assert "last_activity" in report["reclaimed"][0]
    assert not _is_live(repo, PEER)
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    lines = [json.loads(x) for x in (record_dir(repo, "mine") / "notes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(x.get("stage_reclaim") == PEER and x.get("run") == "mine" for x in lines)


def test_live_pid_blocker_is_not_reclaimed_and_parks_as_today(repo, monkeypatch) -> None:  # noqa: F811
    _peer(repo, pid_alive=True, monkeypatch=monkeypatch)
    run_token.mint(repo, "mine", SCRIPT, session_id=None)
    report: dict = {}
    with pytest.raises(StageWaiting):
        stage(repo, run_id="mine", plan_rel=PLAN_REL, family_report=report)
    assert "reclaimed" not in report
    assert _is_live(repo, PEER)


def test_unreadable_verdict_keeps_the_hold(repo, monkeypatch) -> None:  # noqa: F811
    _peer(repo, pid_alive=False, monkeypatch=monkeypatch)

    def boom(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr(co_tenant_owner, "producers_dead", boom)
    run_token.mint(repo, "mine", SCRIPT, session_id=None)
    with pytest.raises(StageWaiting):
        stage(repo, run_id="mine", plan_rel=PLAN_REL)
    assert _is_live(repo, PEER)


def test_failed_consume_keeps_the_hold(repo, monkeypatch) -> None:  # noqa: F811
    _peer(repo, pid_alive=False, monkeypatch=monkeypatch)

    def boom(*_a, **_k):
        raise OSError("consume failed")

    monkeypatch.setattr(run_token, "consume", boom)
    run_token.mint(repo, "mine", SCRIPT, session_id=None)
    with pytest.raises(StageWaiting):
        stage(repo, run_id="mine", plan_rel=PLAN_REL)
    assert _is_live(repo, PEER)


def test_who_claims_path_run_row_reads_the_same_verdict_as_stage(repo, monkeypatch) -> None:  # noqa: F811
    cli = _cli()
    _peer(repo, pid_alive=False, monkeypatch=monkeypatch)
    assert cli._run_producers_dead(PEER, str(repo)) is True
    assert co_tenant_owner.producers_dead(repo, PEER) is True
    from coordinator_core.session import core

    monkeypatch.setattr(core, "pid_alive", lambda _pid: True)
    assert cli._run_producers_dead(PEER, str(repo)) is False
    assert co_tenant_owner.producers_dead(repo, PEER) is False
