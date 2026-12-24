"""A drain fire carries the run's escrowed token and a named live custodian, else an inherited run fires staged-only."""

from __future__ import annotations

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.benchmarks.drain_fire_land_replay import OWNER, RUN_ID, SOURCE, World
from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger


@pytest.fixture(autouse=True)
def _settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _routed_world(tmp_path, monkeypatch, *, live: bool) -> World:
    """A `World` whose queued spec and run record carry the authenticated route the drain verifies before firing."""
    world = World(tmp_path, monkeypatch, live=live)
    route = {"version": 1, "session_id": SOURCE, "provider": "codex"}
    ledger.bind_verified_route(world.root, RUN_ID, route)
    world.header["fire"]["verified_em_route"] = route
    return world


def test_a_live_owner_is_the_custodian_and_the_token_rides_the_fire(tmp_path, monkeypatch):
    world = _routed_world(tmp_path, monkeypatch, live=True)
    params = world.fire()
    assert params["custodian"] == OWNER
    assert params["run_token"] == world.token
    assert "land_mode" not in params
    assert world.start_kwargs["custodian"] == OWNER and "land_mode" not in world.start_kwargs


def test_an_inherited_run_with_no_live_owner_fires_staged_only(tmp_path, monkeypatch):
    world = _routed_world(tmp_path, monkeypatch, live=False)
    params = world.fire()
    assert params["land_mode"] == drain.STAGED_ONLY
    assert "custodian" not in params
    assert world.start_kwargs["land_mode"] == drain.STAGED_ONLY and "custodian" not in world.start_kwargs


def test_a_run_that_is_not_inherited_keeps_its_land_with_no_live_owner(tmp_path, monkeypatch):
    world = _routed_world(tmp_path, monkeypatch, live=False)
    world.header["session_id"] = "some-submitting-session"
    params = world.fire()
    assert "land_mode" not in params and "custodian" not in params


def test_an_unreadable_owner_reads_as_no_custodian_and_never_raises(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, live=True)
    monkeypatch.setattr("coordinator_core.session.liveness.live_session_ids", lambda cwd=None: 1 / 0)
    got = drain._land_authority(world.root, {"session_id": SOURCE}, RUN_ID)
    assert got["land_mode"] == drain.STAGED_ONLY and "custodian" not in got


def test_a_missing_escrow_carries_no_token(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, live=True)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.run_token.escrowed", lambda root, run_id: None)
    got = drain._land_authority(world.root, world.header, RUN_ID)
    assert "run_token" not in got and got["custodian"] == OWNER
