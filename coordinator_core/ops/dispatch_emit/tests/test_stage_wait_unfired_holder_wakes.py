"""A stage-wait parked on a live run token whose run never fired resumes on the idle tick."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    blocker_check, co_tenant_owner, live_run_writes, pending_oracle, run_token, stage_wait,
)

pytestmark = pytest.mark.complete

ORPHAN = "ask-20261210T115030-61ee31"
WAITER = "ask-20261210T121000-b2b336"
ORPHAN_SIZING = "state/sizings/orphan.yaml"
WAITER_SIZING = "state/sizings/waiter.yaml"
SHARED = "coordinator_core/shared.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: False)
    blocker_check._VERDICTS.clear()
    pending_oracle._last_tick.clear()
    return root


def _mint_orphan(root: Path, age_s: float) -> None:
    run_token.mint(root, ORPHAN, "o.mjs", marker=True, session_id="s-orphan", sizing_rel=ORPHAN_SIZING)
    path = run_token._record_path(root, ORPHAN)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = record["minted_at"] - age_s
    path.write_text(json.dumps(record), encoding="utf-8")


def _stage_footprint(root: Path) -> None:
    run_dir = root / "state" / "warp" / ORPHAN
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"rows": [{"writes": [SHARED]}]}
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    live_run_writes.index_stage(root, ORPHAN, manifest, run_token.minted_at(root, ORPHAN))


def _park(root: Path) -> None:
    stage_wait.park(root, WAITER, [ORPHAN], [SHARED], session_id="s-waiter", sizing_rel=WAITER_SIZING, reason="co-tenant-wait")


def test_a_waiter_parked_on_an_unfired_orphan_past_the_bound_resumes_on_the_idle_tick(repo) -> None:
    _mint_orphan(repo, blocker_check.UNFIRED_ORPHAN_BOUND_S + 60)
    _stage_footprint(repo)
    _park(repo)
    assert stage_wait.read(repo, WAITER)["started"] is False

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is True

    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True
    assert ORPHAN in record["proceeded_without"]


def test_the_same_token_inside_the_bound_stays_parked(repo) -> None:
    _mint_orphan(repo, 5.0)
    _stage_footprint(repo)
    _park(repo)

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is False

    assert stage_wait.read(repo, WAITER)["started"] is False


def test_a_token_whose_workflow_is_executing_stays_parked_past_the_bound(repo, monkeypatch) -> None:
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: True)
    _mint_orphan(repo, blocker_check.UNFIRED_ORPHAN_BOUND_S + 60)
    _stage_footprint(repo)
    _park(repo)

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is False

    assert stage_wait.read(repo, WAITER)["started"] is False


SPOOLED = "ask-20261210T110000-382b0a"


def _hold_refire_behind_waiter(monkeypatch, behind: str) -> None:
    from coordinator_core.ask_spool import held

    monkeypatch.setattr(held, "waiting_on", lambda root, run_id: (behind,) if run_id == SPOOLED else ())


def _park_on_spooled(root: Path) -> None:
    run_token.mint(root, SPOOLED, "s.mjs", marker=True, session_id="s-spooled", sizing_rel=ORPHAN_SIZING)
    stage_wait.park(root, WAITER, [SPOOLED], [SHARED], session_id="s-waiter", sizing_rel=WAITER_SIZING, reason="co-tenant-wait")


def test_a_waiter_parked_on_a_token_whose_refire_is_spooled_behind_it_resumes(repo, monkeypatch) -> None:
    _hold_refire_behind_waiter(monkeypatch, WAITER)
    _park_on_spooled(repo)

    assert blocker_check.evaluate(repo, {"kind": "run_end", "ref": SPOOLED}).payload == {"basis": "spooled-behind-waiter"}
    assert pending_oracle.on_idle_tick([repo], now=1000.0) is True

    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True
    assert SPOOLED in record["proceeded_without"]


def test_a_refire_spooled_behind_an_unrelated_run_leaves_the_waiter_parked(repo, monkeypatch) -> None:
    _hold_refire_behind_waiter(monkeypatch, "ask-20261210T100000-ffffff")
    _park_on_spooled(repo)

    assert blocker_check.evaluate(repo, {"kind": "run_end", "ref": SPOOLED}).state == blocker_check.LIVE
    assert pending_oracle.on_idle_tick([repo], now=1000.0) is False
    assert stage_wait.read(repo, WAITER)["started"] is False


def test_an_executing_workflow_keeps_its_token_even_with_a_refire_spooled_behind_the_waiter(repo, monkeypatch) -> None:
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: True)
    _hold_refire_behind_waiter(monkeypatch, WAITER)
    _park_on_spooled(repo)

    assert blocker_check.evaluate(repo, {"kind": "run_end", "ref": SPOOLED}).state == blocker_check.LIVE
