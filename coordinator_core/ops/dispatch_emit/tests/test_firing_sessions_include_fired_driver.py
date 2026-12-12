"""A run's own engine-fired driver is its own hand: its path claims are never a shared-path sibling's."""
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run, shared_path_landing, staged_stall
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.session import harness_registry

RUN = "warp-2026-12-11-review-prep-bind-0addc8-20261211T191320-7dabb8"
OTHER_RUN = "warp-2026-12-11-other-run-111111-20261211T191320-7dabb8"
DRIVER = "573f2f78-b2b8-4f96-84da-dee4cb0e6fcd"
STRANGER = "9c1d2e3f-0000-4000-8000-000000000000"
PID = 31108
PATH = "coordinator/bin/tests/test_review_prep_bind_check.py"


@pytest.fixture
def fires(monkeypatch: pytest.MonkeyPatch):
    """fire_records_for_run answers per run id; the harness registry knows the driver's pid."""
    records: dict = {}
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: records.get(run_id, []))
    monkeypatch.setattr(harness_registry, "record_for_pid", lambda pid: (DRIVER, object()) if pid == PID else None)
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: True)
    return records


def _live_fire(**over) -> tuple:
    return Path("fire.json"), {"fire_id": "f1", "pid": PID, "pid_birth": 1.0, "state": "running", "run_id": RUN, **over}


def _sibling_held(root: Path, run_id: str) -> list:
    own = land_run._firing_sessions(root, run_id, None)
    return shared_path_landing.sibling_held_product(
        [("C1", PATH, "peer-held")], {PATH: [DRIVER]}, own_run_id=run_id, own_sessions=own)


def test_live_driver_without_a_recorded_session_is_own_hand(tmp_path, fires) -> None:
    fires[RUN] = [_live_fire()]
    assert DRIVER in land_run._firing_sessions(tmp_path, RUN, None)
    assert _sibling_held(tmp_path, RUN) == []


def test_recorded_driver_session_id_is_own_hand_once_the_driver_exited(tmp_path, fires) -> None:
    fires[RUN] = [_live_fire(state="exited", driver_session_id=DRIVER, pid=1)]
    assert DRIVER in land_run._firing_sessions(tmp_path, RUN, None)


def test_a_different_runs_driver_is_still_a_sibling(tmp_path, fires) -> None:
    fires[OTHER_RUN] = [_live_fire(run_id=OTHER_RUN)]
    assert DRIVER not in land_run._firing_sessions(tmp_path, RUN, None)
    assert _sibling_held(tmp_path, RUN) == [("C1", PATH, [DRIVER])]


def test_a_reused_pid_or_a_dead_driver_names_nobody(tmp_path, fires, monkeypatch) -> None:
    fires[RUN] = [_live_fire(state="exited")]
    assert DRIVER not in land_run._firing_sessions(tmp_path, RUN, None)
    fires[RUN] = [_live_fire()]
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: False)
    assert DRIVER not in land_run._firing_sessions(tmp_path, RUN, None)


def test_an_unrelated_holder_is_still_a_sibling_beside_the_own_driver(tmp_path, fires) -> None:
    fires[RUN] = [_live_fire()]
    own = land_run._firing_sessions(tmp_path, RUN, None)
    held = shared_path_landing.sibling_held_product(
        [("C1", PATH, "peer-held")], {PATH: [DRIVER, STRANGER]}, own_run_id=RUN, own_sessions=own)
    assert held == [("C1", PATH, [STRANGER])]
