"""A halted-record landing of the incident shape passes the `halted_record_commit.run_written` leg inside the per-leg bar.

UNIT: process time from the land_deadline leg marks (`land_run_leg_budget_profile`), never wall clock.
The leg folds the session's touch record on every landing, so the fixture gives the session a long record.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import halted_record_commit_full_path as bench
from coordinator_core.benchmarks import land_run_leg_budget_profile as prof
from coordinator_core.benchmarks.land_run_slow_disk_profile import _bind_session

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

PER_LEG_BAR_MS = 500.0
RUN_WRITTEN_AXIS = prof.LEG_AXIS_PREFIX + "halted_record_commit.run_written"
BASE_RUN_WRITTEN_SPAWNS = 0


@pytest.fixture(autouse=True)
def _env_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("COORDINATOR_INVOCATION_ORIGIN", "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, "x")
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    monkeypatch.setattr(process_artifact_policy, "hosts_coordinator_state", lambda root: True)


def _measured_legs(tmp_path: Path) -> dict:
    prof.declare_benchmark_origin()
    _bind_session()
    with fixture_settings_home(tmp_path):
        repo = bench.build_incident_fixture(tmp_path)
        rows = bench.measure_halted_legs(repo, bench.seed_halt_marker(repo))
    return {r.axis: r for r in rows}


def test_the_halted_record_landing_marks_the_run_written_leg(tmp_path: Path) -> None:
    legs = _measured_legs(tmp_path)
    assert RUN_WRITTEN_AXIS in legs, f"the landing never reached the leg; measured: {sorted(legs)}"


def test_run_written_leg_is_under_the_per_leg_bar_and_spawns_nothing_new(tmp_path: Path) -> None:
    legs = _measured_legs(tmp_path)
    assert RUN_WRITTEN_AXIS in legs, f"the landing never reached the leg; measured: {sorted(legs)}"
    row = legs[RUN_WRITTEN_AXIS]
    assert row.process_time_ms < PER_LEG_BAR_MS, f"{RUN_WRITTEN_AXIS}={row.process_time_ms}ms, bar {PER_LEG_BAR_MS}ms"
    assert row.spawns <= BASE_RUN_WRITTEN_SPAWNS, f"{RUN_WRITTEN_AXIS} spawned {row.spawns}, base {BASE_RUN_WRITTEN_SPAWNS}"
