"""A run whose only continuation is a refire spooled behind its waiter does not block that waiter's stage-wait."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held
from coordinator_core.ops.dispatch_emit import (
    ask_contract, blocker_check, co_tenant_owner, pending_oracle, run_token, stage_wait,
)

pytestmark = pytest.mark.complete

RUN_A = "ask-20261210T110000-382b0a"
RUN_B = "ask-20261210T111000-efcf31"
RUN_C = "ask-20261210T112000-cccccc"
A_SIZING = "state/sizings/a.yaml"
B_SIZING = "state/sizings/b.yaml"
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


def _run_json(root: Path, run_id: str, sizing_rel: str) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")


def _live_run_a(root: Path) -> None:
    """Run A: live token, a run-stage record (so the unfired-orphan basis cannot apply), run dir naming its sizing."""
    _run_json(root, RUN_A, A_SIZING)
    run_token.mint(root, RUN_A, "a.mjs", marker=True, session_id="s-a", sizing_rel=A_SIZING)
    ask_contract.write_run_stage(root, RUN_A, "staged")
    assert ask_contract.read_run_stage(root, RUN_A) is not None


def _spool_a_behind(root: Path, behind: str) -> None:
    payload = {
        "session_id": "s-a",
        "tool_use_id": "tu-a",
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": A_SIZING}},
    }
    held.hold(root, payload, [{"kind": "run_end", "ref": behind}], session_id="s-a")


def _park_b_on_a(root: Path) -> None:
    stage_wait.park(root, RUN_B, [RUN_A], [SHARED], session_id="s-b", sizing_rel=B_SIZING, reason="co-tenant-wait")


def test_the_two_run_cycle_resumes_the_waiter_without_em_action(repo) -> None:
    _live_run_a(repo)
    _spool_a_behind(repo, RUN_B)
    _park_b_on_a(repo)
    assert held.waiting_runs(repo) == {RUN_A: (RUN_B,)}
    assert stage_wait.read(repo, RUN_B)["started"] is False
    assert blocker_check.evaluate(repo, {"kind": "run_end", "ref": RUN_A}).payload == {"basis": "spooled-behind-waiter"}

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is True

    record = stage_wait.read(repo, RUN_B)
    assert record["started"] is True
    assert RUN_A in record["proceeded_without"]


def test_an_executing_workflow_keeps_the_waiter_parked(repo, monkeypatch) -> None:
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: True)
    _live_run_a(repo)
    _spool_a_behind(repo, RUN_B)
    _park_b_on_a(repo)

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is False

    assert stage_wait.read(repo, RUN_B)["started"] is False
    assert blocker_check.evaluate(repo, {"kind": "run_end", "ref": RUN_A}).state == blocker_check.LIVE


def test_a_refire_spooled_behind_a_third_run_keeps_the_waiter_parked(repo) -> None:
    _live_run_a(repo)
    _spool_a_behind(repo, RUN_C)
    _park_b_on_a(repo)

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is False

    assert stage_wait.read(repo, RUN_B)["started"] is False
    assert blocker_check.evaluate(repo, {"kind": "run_end", "ref": RUN_A}).state == blocker_check.LIVE


def test_an_empty_spool_never_reads_the_launch_dirs(repo, monkeypatch) -> None:
    def _boom(root, run_id):
        raise AssertionError("workflow_executing read with nothing spooled")

    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", _boom)
    _live_run_a(repo)

    assert blocker_check._spooled_behind_waiter(repo, RUN_A) is False
