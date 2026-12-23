"""A stage-wait run_end blocker whose live token never fired proceeds; a fired, heartbeating or just-minted run stays live."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_owner, run_token

pytestmark = pytest.mark.complete

OWNER = "ask-20261211T131844-7ab0fc"
SIZING = "state/sizings/owner.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "state" / "warp" / OWNER).mkdir(parents=True)
    run_token.mint(root, OWNER, "ask.mjs", session_id=None)
    blocker_check._VERDICTS.clear()
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: False)
    return root


def _age_token(monkeypatch: pytest.MonkeyPatch, age_s: float) -> None:
    monkeypatch.setattr(run_token, "minted_at", lambda r, o: time.time() - age_s)


def _eval(root: Path):
    return blocker_check.evaluate(root, {"kind": "run_end", "ref": OWNER})


def _run_stage(root: Path, **fields: object) -> None:
    (root / "state" / "warp" / OWNER / "run-stage.json").write_text(json.dumps(fields), encoding="utf-8")


def test_old_token_with_no_run_record_at_all_is_a_dead_orphan(repo, monkeypatch) -> None:
    _age_token(monkeypatch, co_tenant_owner._HEARTBEAT_WINDOW_S + 60)
    assert run_token.is_live(repo, OWNER)
    verdict = _eval(repo)
    assert (verdict.state, verdict.payload) == ("dead", {"basis": "unfired-orphan"})
    assert "never-fired" not in blocker_check._POSITIVE_DEAD_BASES


def test_old_token_with_a_fresh_heartbeat_stays_live(repo, monkeypatch) -> None:
    _age_token(monkeypatch, co_tenant_owner._HEARTBEAT_WINDOW_S + 60)
    _run_stage(repo, stage="halted", last_activity_at=datetime.now(timezone.utc).isoformat())
    assert _eval(repo).state == "live"


def test_old_token_with_a_stale_heartbeat_is_cleared(repo, monkeypatch) -> None:
    _age_token(monkeypatch, co_tenant_owner._HEARTBEAT_WINDOW_S + 60)
    _run_stage(repo, stage="halted", last_activity_at="2020-01-01T00:00:00+00:00")
    assert _eval(repo).state == "cleared"


def test_old_token_with_an_executing_workflow_stays_live(repo, monkeypatch) -> None:
    _age_token(monkeypatch, co_tenant_owner._HEARTBEAT_WINDOW_S + 60)
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: True)
    assert _eval(repo).state == "live"


def test_just_minted_token_with_nothing_else_stays_live(repo) -> None:
    assert _eval(repo).state == "live"


def test_token_with_no_minted_at_stays_live(repo, monkeypatch) -> None:
    monkeypatch.setattr(run_token, "minted_at", lambda r, o: None)
    assert _eval(repo).state == "live"


@pytest.mark.parametrize("record", ["none", "stale heartbeat"])
def test_a_waiter_behind_a_token_that_never_fired_starts(repo, monkeypatch, record) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait, stranded_wait

    _age_token(monkeypatch, co_tenant_owner._HEARTBEAT_WINDOW_S + 60)
    if record == "stale heartbeat":
        _run_stage(repo, stage="halted", last_activity_at="2020-01-01T00:00:00+00:00")
    stage_wait.park(repo, "waiter", [OWNER], ["a.py"], session_id="s1")
    stranded_wait.sweep(repo)
    assert stage_wait.read(repo, "waiter")["started"] is True
