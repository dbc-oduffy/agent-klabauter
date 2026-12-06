"""A refire that binds a halted `co_tenant_cycle` run starts the cycle's joint landing instead of staging a re-run."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, co_tenant_cycle, halted_run, joint_land_receipt, land_run_joint
from coordinator_core.ops.dispatch_emit.halt_refire import refire_applied, refire_next_action

A = "ask-20261203T100000-aaaaaa"
B = "ask-20261203T101000-bbbbbb"
NEW = "ask-20261203T102000-cccccc"


def _marker(halted: str) -> dict:
    return {"status": halted_run.STATUS_HALTED, "halted": halted}


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake_start(root, ids, leg_key=None, spawn=None):
        calls.append(list(ids))
        return {"status": "started", "ids": sorted(ids), "receipt": "r.json"}

    monkeypatch.setattr(joint_land_receipt, "start", fake_start)
    monkeypatch.setattr(co_tenant_cycle, "needs", lambda root, run_id: (B,))
    monkeypatch.setattr(co_tenant_cycle, "cycle_through", lambda root, needer, owner: (needer, owner))
    monkeypatch.setattr(ask_stage, "_refire_prior", lambda record, snap: A)
    return calls


def test_cycle_halt_refire_starts_the_joint_land(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list) -> None:
    monkeypatch.setattr(halted_run, "read_strict", lambda rd: _marker("co_tenant_cycle"))
    with pytest.raises(ask_stage.JointLandStarted) as err:
        ask_stage.stage(tmp_path, run_id=NEW, plan_rel="docs/plans/x.md")
    assert started == [[A, B]]
    assert err.value.receipt["status"] == "started"
    assert err.value.applied == refire_applied(A, "co_tenant_cycle", None)
    assert "joint landing" in err.value.applied[0]


@pytest.mark.parametrize("halted", ["co_tenant_wait", "co_tenant_dependency", "test_infra_failure"])
def test_other_halts_do_not_start_a_joint_land(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list, halted: str
) -> None:
    monkeypatch.setattr(halted_run, "read_strict", lambda rd: _marker(halted))
    assert ask_stage._co_tenant_cycle_landing(tmp_path, NEW, A) is None
    assert started == []


def test_cycle_halt_with_no_closing_cycle_stages_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list
) -> None:
    monkeypatch.setattr(halted_run, "read_strict", lambda rd: _marker("co_tenant_cycle"))
    monkeypatch.setattr(co_tenant_cycle, "cycle_through", lambda root, needer, owner: None)
    assert ask_stage._co_tenant_cycle_landing(tmp_path, NEW, A) is None
    assert started == []


def test_fresh_run_without_a_prior_starts_nothing(tmp_path: Path, started: list) -> None:
    assert ask_stage._co_tenant_cycle_landing(tmp_path, NEW, "") is None
    assert started == []


def test_envelope_applied_names_the_joint_landing_and_keeps_its_shape() -> None:
    env = refire_next_action(call="c", run_id=A, sizing="s.yaml", halted="co_tenant_cycle", host="claude")
    assert "joint landing" in env["applied"][0]
    assert set(env) == set(
        refire_next_action(call="c", run_id=A, sizing="s.yaml", halted="co_tenant_wait", host="claude")
    )
    other = refire_next_action(call="c", run_id=A, sizing="s.yaml", halted="co_tenant_wait", host="claude")
    assert "re-arm" in other["applied"][0]


def test_refire_after_a_refused_receipt_passes_the_current_leg_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list
) -> None:
    keys: list = []
    monkeypatch.setattr(halted_run, "read_strict", lambda rd: _marker("co_tenant_cycle"))
    monkeypatch.setattr(joint_land_receipt, "read", lambda root, ids: {"status": "refused", "leg_key": "old"})
    monkeypatch.setattr(land_run_joint, "current_leg_key", lambda root, ids: ("new", None))
    monkeypatch.setattr(
        joint_land_receipt, "start", lambda root, ids, leg_key=None, spawn=None: keys.append(leg_key) or {"status": "started"}
    )
    ask_stage._co_tenant_cycle_landing(tmp_path, NEW, A)
    assert keys == ["new"]


def test_refire_without_a_stored_refusal_passes_no_leg_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list
) -> None:
    keys: list = []
    monkeypatch.setattr(halted_run, "read_strict", lambda rd: _marker("co_tenant_cycle"))
    monkeypatch.setattr(joint_land_receipt, "read", lambda root, ids: {"status": "running"})
    monkeypatch.setattr(
        land_run_joint, "current_leg_key", lambda root, ids: pytest.fail("key computed without a refused receipt")
    )
    monkeypatch.setattr(
        joint_land_receipt, "start", lambda root, ids, leg_key=None, spawn=None: keys.append(leg_key) or {"status": "running"}
    )
    ask_stage._co_tenant_cycle_landing(tmp_path, NEW, A)
    assert keys == [None]
