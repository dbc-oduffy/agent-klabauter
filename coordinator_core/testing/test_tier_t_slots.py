"""Tests for the machine-wide Tier-T slot semaphore.

The invariant these exist to hold is NOT "the bound reads K" -- that reads
correctly even when the semaphore has silently stopped counting. It is:
  1. at most K slots are ever held at once,
  2. every acquisition that succeeds occupies a DISTINCT slot, and
  3. nothing is lost -- a caller that waits eventually runs.
(2) is the one that failed during development: passing the caller's owner
string straight to ``suite_mutex.acquire`` hit that module's same-owner
re-entrancy, so one session's second acquisition returned the first slot's
index while occupying one slot. The bound still read K. Only an explicit
distinctness assertion catches it.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.testing import tier_t_slots


_REAL_START_SAMPLER = tier_t_slots._start_sampler


@pytest.fixture(autouse=True)
def isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    # One process-tree sampler per held slot is cheap in production (one slot per process) and
    # slow here, where one process holds K slots; the recording test restores the real one.
    monkeypatch.setattr(tier_t_slots, "_start_sampler", lambda subject: None)
    yield


def _take(n, owner="owner"):
    return [tier_t_slots.acquire_slot(f"{owner}-{i}", f"pytest f{i}.py") for i in range(n)]


def test_cap_is_derived_not_constant():
    assert tier_t_slots.slot_cap() >= 1


def test_cap_is_stable_under_changing_live_load(monkeypatch):
    from coordinator_core.install import derive_worker_cap

    caps = iter([19, 10, 3])
    monkeypatch.setattr(derive_worker_cap, "derive_cap", lambda: next(caps))
    assert len({tier_t_slots.slot_cap() for _ in range(3)}) == 1


def test_semaphore_admits_exactly_k_then_refuses():
    cap = tier_t_slots.slot_cap()
    slots = _take(cap)
    assert all(s is not None for s in slots)
    assert tier_t_slots.free_slots() == 0
    assert tier_t_slots.acquire_slot("over", "pytest x.py") is None


def test_concurrent_acquisitions_occupy_distinct_slots():
    cap = tier_t_slots.slot_cap()
    slots = _take(cap)
    assert len({s.index for s in slots}) == cap


def test_one_owner_may_hold_several_slots_and_each_is_counted():
    if tier_t_slots.slot_cap() < 2:
        pytest.skip("needs a cap of at least 2")
    a = tier_t_slots.acquire_slot("same", "pytest a.py")
    b = tier_t_slots.acquire_slot("same", "pytest b.py")
    assert a is not None and b is not None
    assert a.index != b.index
    assert a.token != b.token
    assert tier_t_slots.free_slots() == tier_t_slots.slot_cap() - 2


def test_release_frees_exactly_one_slot_and_it_is_reusable():
    cap = tier_t_slots.slot_cap()
    slots = _take(cap)
    target = slots[cap // 2]
    tier_t_slots.release_slot(target)
    assert tier_t_slots.free_slots() == 1
    assert tier_t_slots.acquire_slot("new", "pytest y.py").index == target.index


def test_release_by_a_foreign_lease_does_not_free_the_real_holder():
    real = tier_t_slots.acquire_slot("real", "pytest a.py")
    forged = tier_t_slots.Slot(index=real.index, token="forged#deadbeef", owner="forged")
    tier_t_slots.release_slot(forged)
    assert tier_t_slots.free_slots() == tier_t_slots.slot_cap() - 1


def test_dead_holder_is_reclaimed_so_a_crash_cannot_wedge_the_box():
    slot = tier_t_slots.acquire_slot("ghost", "pytest z.py", pid=999_999)
    assert slot is not None
    assert tier_t_slots.free_slots() == tier_t_slots.slot_cap()


def test_held_slot_releases_on_exception():
    cap = tier_t_slots.slot_cap()
    with pytest.raises(RuntimeError):
        with tier_t_slots.held_slot("cm", "pytest c.py") as slot:
            assert slot is not None
            assert tier_t_slots.free_slots() == cap - 1
            raise RuntimeError("boom")
    assert tier_t_slots.free_slots() == cap


def test_held_slot_yields_none_when_full_and_releases_nothing():
    cap = tier_t_slots.slot_cap()
    _take(cap)
    with tier_t_slots.held_slot("late", "pytest d.py") as slot:
        assert slot is None
    assert tier_t_slots.free_slots() == 0


def test_occupancy_names_who_is_holding():
    tier_t_slots.acquire_slot("session-abc", "pytest a.py")
    taken, cap, holders = tier_t_slots.occupancy()
    assert taken == 1 and cap == tier_t_slots.slot_cap()
    assert holders[0]["owner"].startswith("session-abc#")
    assert holders[0]["cmd"] == "pytest a.py"


def test_read_path_never_raises_on_a_broken_state_dir(monkeypatch):
    monkeypatch.setattr(tier_t_slots, "slot_path", lambda i: (_ for _ in ()).throw(OSError("boom")))
    assert tier_t_slots.free_slots() >= 0
    assert tier_t_slots.occupancy()[0] == 0


def _stamp_sample(ram_avail_mb=40000.0):
    from coordinator_core.group_em import capacity_record

    assert capacity_record.stamp(
        {
            "cores_logical": 16,
            "cores_physical": 8,
            "load_pct": 10.0,
            "ram_total_mb": 65536.0,
            "ram_avail_mb": ram_avail_mb,
            "gpus": [],
        }
    )


def test_measured_peak_and_fresh_sample_admit_past_k():
    from coordinator_core.group_em import capacity_admit, job_peaks

    cap = tier_t_slots.slot_cap()
    _stamp_sample()
    assert job_peaks.record(tier_t_slots.TIER_T_JOB_TYPE, {"ram_mb": 10.0})
    slots = _take(cap + 3)
    assert all(s is not None for s in slots)
    assert len({s.index for s in slots}) == cap + 3
    assert all(s.run is not None for s in slots)
    assert tier_t_slots.free_slots() == 0
    assert {s.run for s in slots} <= {r["run"] for r in capacity_admit.read_booked()}


def test_measured_shortage_refuses_and_holds_no_slot():
    from coordinator_core.group_em import job_peaks

    _stamp_sample(ram_avail_mb=50.0)
    assert job_peaks.record(tier_t_slots.TIER_T_JOB_TYPE, {"ram_mb": 9000.0})
    assert tier_t_slots.acquire_slot("big", "pytest a.py") is None
    assert tier_t_slots.occupancy()[0] == 0


def test_no_peak_stays_on_the_fixed_k_bound_even_with_a_fresh_sample():
    _stamp_sample()
    cap = tier_t_slots.slot_cap()
    slots = _take(cap)
    assert all(s is not None and s.run is None for s in slots)
    assert tier_t_slots.acquire_slot("over", "pytest x.py") is None


def test_peak_without_a_fresh_sample_stays_on_the_fixed_k_bound():
    from coordinator_core.group_em import job_peaks

    assert job_peaks.record(tier_t_slots.TIER_T_JOB_TYPE, {"ram_mb": 10.0})
    cap = tier_t_slots.slot_cap()
    slots = _take(cap)
    assert all(s is not None and s.run is None for s in slots)
    assert tier_t_slots.acquire_slot("over", "pytest x.py") is None


def test_release_records_the_measured_peak_so_tier_t_gains_one(monkeypatch):
    from coordinator_core.group_em import job_peaks

    monkeypatch.setattr(tier_t_slots, "_start_sampler", _REAL_START_SAMPLER)
    assert job_peaks.peak(tier_t_slots.TIER_T_JOB_TYPE) is None
    slot = tier_t_slots.acquire_slot("first", "pytest a.py", pid=os.getpid())
    assert slot is not None and slot.run is None
    tier_t_slots.release_slot(slot)
    peak = job_peaks.peak(tier_t_slots.TIER_T_JOB_TYPE)
    assert peak is not None and peak["ram_mb"] > 0


def test_release_drops_the_capacity_booking():
    from coordinator_core.group_em import capacity_admit, job_peaks

    _stamp_sample()
    assert job_peaks.record(tier_t_slots.TIER_T_JOB_TYPE, {"ram_mb": 10.0})
    slot = tier_t_slots.acquire_slot("booked", "pytest a.py")
    assert slot is not None and slot.run in {r["run"] for r in capacity_admit.read_booked()}
    tier_t_slots.release_slot(slot)
    assert slot.run not in {r["run"] for r in capacity_admit.read_booked()}
    assert tier_t_slots.occupancy()[0] == 0


def test_suite_mutex_holder_own_run_is_exempt():
    from coordinator_core.testing import suite_mutex

    assert suite_mutex.acquire("me", "pytest -n 4", 0.0, pid=os.getpid())
    try:
        assert tier_t_slots.acquire_slot("child-run", "pytest a.py", 0.0) is not None
    finally:
        suite_mutex.release("me")
