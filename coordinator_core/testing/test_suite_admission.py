"""coordinator_core.testing.test_suite_admission -- scoped tests for ``suite_admission``.

Purpose: per-resource exclusion (different resources together, the same resource excludes), the
legacy machine-wide holder blocking every resource, measured shortage naming its axis with no lock
held, the fail-closed audit, the unmeasured fallback, atomic visibility of lock and booking, peak
recording on release, and the DR-344 enter+exit cost.

Negative-spec:
    - Never touches the real settings home: every test repoints ``COORDINATOR_SETTINGS_HOME`` at a
      ``tmp_path``.
    - Does not assert on sleep durations.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import capacity_admit, capacity_record, job_peaks
from coordinator_core.testing import suite_admission as sa
from coordinator_core.telemetry import host_sampler
from coordinator_core.testing import suite_mutex

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

JOB = "suite:repo:collection"
FREE_RAM_MB = 40000.0


@pytest.fixture(autouse=True)
def sandboxed_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(sa, "_SAMPLE_INTERVAL_S", 0.05)
    monkeypatch.setattr(sa, "_live_free_ram_mb", lambda: FREE_RAM_MB)
    return home


def _stamp(ram_avail_mb: float = FREE_RAM_MB) -> None:
    ok = capacity_record.stamp(
        {
            "cores_logical": 16,
            "cores_physical": 8,
            "load_pct": 10.0,
            "ram_total_mb": 65536.0,
            "ram_avail_mb": ram_avail_mb,
            "gpus": [],
        }
    )
    assert ok


def _measure(ram_mb: float = 100.0, job: str = JOB) -> None:
    assert job_peaks.record(job, {"ram_mb": ram_mb})


def _held(owner: str, resources, **kw):
    kw.setdefault("job_type", JOB)
    kw.setdefault("pid", os.getpid())
    return sa.held(owner, "pytest", resources=resources, **kw)


def _legacy_meta(owner: str) -> None:
    path = suite_mutex.lock_path()
    path.mkdir(parents=True, exist_ok=True)
    (path / "meta.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "owner": owner,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "cmd": "legacy",
                "heartbeat_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        ),
        encoding="utf-8",
    )


def test_resource_key_same_tree_same_key_and_different_trees_differ(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for repo in (a, b):
        (repo / "sub").mkdir(parents=True)
        (repo / ".git").mkdir()
    assert sa.resource_key(a) == sa.resource_key(a / "sub")
    assert set(sa.resource_key(a)).isdisjoint(sa.resource_key(b))


@pytest.mark.parametrize(
    "argv",
    [
        ["C:/UE/Engine/Binaries/Win64/UnrealEditor-Cmd.exe", "Proj.uproject"],
        ["x", "/opt/ue/UnrealEditor"],
        ["run", "C:\\UE\\UNREALEDITOR.EXE"],
        ["unrealeditor.sh"],
    ],
)
def test_class_resources_infers_editor_from_argv(argv: list) -> None:
    assert sa.class_resources(argv) == ("class:editor",)


def test_class_resources_plain_pytest_holds_no_class_and_declared_adds_sorted() -> None:
    assert sa.class_resources(["python", "-m", "pytest", "unrealeditor_notes.txt/x.py"]) == ()
    assert sa.class_resources(["pytest"], declared=["gpu"]) == ("class:gpu",)
    assert sa.class_resources(["UnrealEditor.exe"], declared=["gpu", "editor"]) == ("class:editor", "class:gpu")
    assert "class_resources" in sa.__all__ and sa.RESOURCE_CLASSES == ("editor", "gpu")


def test_class_resources_rejects_an_unknown_declared_class_naming_it() -> None:
    with pytest.raises(ValueError, match="tpu"):
        sa.class_resources(["pytest"], declared=["tpu"])


def test_different_resources_admit_together() -> None:
    _stamp()
    _measure()
    with _held("a", ["res-a"]) as one, _held("b", ["res-b"]) as two:
        assert one.admitted and two.admitted
        assert sa.holder_for(["res-a"])["owner"] == "a"
        assert sa.holder_for(["res-b"])["owner"] == "b"
    assert sa.holder_for(["res-a", "res-b"]) is None


def test_same_resource_excludes_and_names_the_holder() -> None:
    _stamp()
    _measure()
    with _held("a", ["res"]) as first:
        assert first.admitted
        with _held("b", ["res"]) as second:
            assert not second.admitted
            assert second.holders and second.holders[0]["owner"] == "a"
            assert second.holders[0]["resource"] == "res"
    assert sa.holder_for(["res"]) is None


def test_holder_for_free_returns_none_and_sees_a_multi_resource_holder() -> None:
    _stamp()
    _measure()
    assert sa.holder_for(["x", "y"]) is None
    with _held("a", ["x", "y"]) as got:
        assert got.admitted
        assert sa.holder_for(["y"])["resource"] == "y"
        assert sa.holder_for(["x"])["resource"] == "x"


def test_legacy_holder_blocks_every_resource_but_not_its_own_owner() -> None:
    _stamp()
    _measure()
    _legacy_meta("old-install")
    assert sa.holder_for(["any"])["legacy"] is True
    with _held("new", ["any"]) as blocked:
        assert not blocked.admitted
        assert blocked.holders[0]["legacy"] is True and blocked.holders[0]["owner"] == "old-install"
    with _held("old-install", ["any"]) as own:
        assert own.admitted


def test_measured_shortage_queues_names_axis_and_holds_no_lock() -> None:
    _stamp(ram_avail_mb=500.0)
    _measure(ram_mb=9000.0)
    with _held("a", ["res"]) as got:
        assert not got.admitted
        assert got.wait is not None
        assert got.wait["short"][0]["resource"] == "ram"
        assert got.wait["short"][0]["need"] == 9000.0
        assert sa.holder_for(["res"]) is None
    assert capacity_admit.read_booked() == []


def test_shortage_does_not_delay_an_independent_run_with_its_own_peak() -> None:
    _stamp(ram_avail_mb=5000.0)
    _measure(ram_mb=9000.0, job="suite:big:c")
    _measure(ram_mb=100.0, job="suite:small:c")
    with _held("big", ["r1"], job_type="suite:big:c") as big:
        assert not big.admitted
        with _held("small", ["r2"], job_type="suite:small:c") as small:
            assert small.admitted


def test_admitted_run_is_pid_booked_and_booking_outlives_ttl_while_pid_lives() -> None:
    _stamp()
    _measure()
    with _held("a", ["res"]) as got:
        assert got.admitted
        rows = capacity_admit.read_booked()
        assert [r["run"] for r in rows] == ["a:res"]
        assert rows[0]["pid"] == os.getpid() and rows[0]["owner_sid"] == "a"
    rows = capacity_admit.read_booked()
    assert rows and capacity_admit._booked_alive(rows[0])
    much_later = rows[0]["granted_at"] + capacity_admit.GRANT_TTL_S + 60
    assert rows[0]["pid"] == os.getpid()
    assert capacity_admit.retained(rows, {}, much_later) == rows
    assert capacity_admit.read_booked()


def test_atomic_visibility_lock_is_never_missing_when_a_booking_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _measure()
    real = capacity_admit.admit
    seen: dict = {}

    def probing(*args, **kwargs):
        seen["lock_before"] = sa.holder_for(["res"])
        seen["booked_before"] = capacity_admit.read_booked()
        reply = real(*args, **kwargs)
        seen["lock_after"] = sa.holder_for(["res"])
        seen["booked_after"] = capacity_admit.read_booked()
        return reply

    monkeypatch.setattr(capacity_admit, "admit", probing)
    with _held("a", ["res"]) as got:
        assert got.admitted
    assert seen["lock_before"] is not None and seen["booked_before"] == []
    assert seen["lock_after"] is not None and len(seen["booked_after"]) == 1


def test_refused_admit_releases_locks_before_backing_off_then_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _measure()
    real = capacity_admit.admit
    calls = {"n": 0}
    held_during_backoff: list = []

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "grant": False,
                "box_id": "local",
                "headroom": {},
                "short": [{"resource": "ram", "need": 1, "free": 0}],
                "peak_basis": "measured",
                "recorded": True,
            }
        return real(*args, **kwargs)

    monkeypatch.setattr(capacity_admit, "admit", flaky)
    monkeypatch.setattr(sa.time, "sleep", lambda s: held_during_backoff.append(sa.holder_for(["res"])))
    with _held("a", ["res"], timeout=30.0) as got:
        assert got.admitted
    assert calls["n"] == 2
    assert held_during_backoff == [None]


@pytest.mark.parametrize(
    "reply",
    [
        {"grant": False, "short": [{"resource": "measurement", "reason": "ledger_unavailable"}], "recorded": False},
        {"grant": True, "short": [], "recorded": False},
    ],
)
def test_fail_closed_ledger_unavailable_is_a_shortage_never_a_grant(monkeypatch: pytest.MonkeyPatch, reply: dict) -> None:
    _stamp()
    _measure()
    monkeypatch.setattr(capacity_admit, "admit", lambda *a, **k: dict(reply))
    with _held("a", ["res"]) as got:
        assert not got.admitted
        assert got.wait["short"][0]["reason"] == "ledger_unavailable"
        assert sa.holder_for(["res"]) is None


def test_admit_raising_is_a_shortage_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _measure()

    def boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(capacity_admit, "admit", boom)
    with _held("a", ["res"]) as got:
        assert not got.admitted and got.wait["short"][0]["reason"] == "ledger_unavailable"
        assert sa.holder_for(["res"]) is None


SHARE_MB = float(sa.UNKNOWN_RUN_RAM_MB)


def _slots(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    monkeypatch.setattr(sa, "unmeasured_slot_count", lambda: count)


def _free_ram(monkeypatch: pytest.MonkeyPatch, mb) -> None:
    monkeypatch.setattr(sa, "_live_free_ram_mb", lambda: mb)


def _unmeasured(owner: str, resource: str, **kw):
    return _held(owner, [resource], job_type="suite:%s:c" % resource, **kw)


def test_unmeasured_runs_overlap_up_to_the_slot_count(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _slots(monkeypatch, 2)
    with _unmeasured("a", "r1") as first, _unmeasured("b", "r2") as second:
        assert first.admitted and second.admitted
        assert [r["ram_mb"] for r in capacity_admit.read_booked()] == [SHARE_MB, SHARE_MB]
        with _unmeasured("c", "r3") as third:
            assert not third.admitted
            assert third.holders[0]["resource"].startswith(sa.UNMEASURED_RESOURCE)
            assert sa.holder_for(["r3"]) is None
    assert sa.holder_for([sa.UNMEASURED_RESOURCE, sa.UNMEASURED_RESOURCE + "#1"]) is None


def test_second_unmeasured_run_short_on_ram_is_refused_holding_no_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _slots(monkeypatch, 3)
    _free_ram(monkeypatch, 8000.0)
    with _unmeasured("a", "r1") as first:
        assert first.admitted
        with _unmeasured("b", "r2") as second:
            assert not second.admitted
            assert second.wait["short"][0]["resource"] == "ram"
            assert sa.holder_for(["r2"]) is None
            assert sa.holder_for([sa.UNMEASURED_RESOURCE + "#1"]) is None


def test_lone_unmeasured_run_below_one_share_books_half_the_free_ram(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _free_ram(monkeypatch, 6000.0)
    with _unmeasured("a", "r1") as got:
        assert got.admitted
        assert capacity_admit.read_booked()[0]["ram_mb"] == 3000.0


def test_lone_unmeasured_run_never_books_more_than_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A booking beside it makes the first try fail; half the free RAM would then block every other build."""
    _stamp()
    monkeypatch.setattr(sa, "_live_free_ram_mb", lambda: 16000.0)
    capacity_admit.admit(
        "build", "build", {"box_id": sa._local_sample().get("box_id"), "ram_avail_mb": 1e15}, None,
        declared={"ram_mb": 12000.0}, pid=os.getpid(), owner_sid="b",
    )
    with _unmeasured("a", "r1") as got:
        assert got.admitted
        assert {r["run"]: r["ram_mb"] for r in capacity_admit.read_booked() if r["run"] != "build"}.popitem()[1] == SHARE_MB


def test_unmeasured_run_books_the_largest_peak_of_its_own_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _free_ram(monkeypatch, 64000.0)
    job_peaks.record("suite:r1:small", {"ram_mb": 900.0})
    job_peaks.record("suite:r1:other", {"ram_mb": 17000.0})
    job_peaks.record("suite:r10:other", {"ram_mb": 30000.0})
    with _unmeasured("a", "r1") as got:
        assert got.admitted
        assert capacity_admit.read_booked()[0]["ram_mb"] == 17000.0


def test_lone_run_fallback_ignores_scoped_bookings_but_not_broad_ones(
    monkeypatch: pytest.MonkeyPatch, two_slots: int
) -> None:
    _stamp()
    _measure()
    _free_ram(monkeypatch, 6000.0)
    with _held("s", ["other"], scoped=True) as scoped:
        assert scoped.admitted
        with _unmeasured("a", "r1") as beside_scoped:
            assert beside_scoped.admitted
    capacity_admit.grants_path().unlink()
    with _held("m", ["r2"]) as broad:
        assert broad.admitted
        # A fresh job key: the run above recorded a peak for r1.
        with _unmeasured("a", "r3") as beside_broad:
            assert not beside_broad.admitted and beside_broad.wait["short"][0]["resource"] == "ram"


def test_unreadable_free_ram_admits_only_a_lone_run_at_the_default_share(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _measure()
    _free_ram(monkeypatch, None)
    with _unmeasured("a", "r1") as alone:
        assert alone.admitted
        assert capacity_admit.read_booked()[0]["ram_mb"] == SHARE_MB
    capacity_admit.grants_path().unlink()
    with _held("m", ["r2"]) as measured:
        assert measured.admitted
        with _unmeasured("a", "r3") as beside:
            assert not beside.admitted and beside.wait["short"][0]["reason"] == "suite_booking_live"


@pytest.mark.parametrize(("free", "resource"), [(6000.0, "ram"), (None, "unmeasured")])
def test_only_the_slot_zero_holder_may_run_below_its_reservation(
    monkeypatch: pytest.MonkeyPatch, foreign_pid: int, free, resource: str
) -> None:
    _stamp()
    _slots(monkeypatch, 2)
    _free_ram(monkeypatch, free)
    slot_zero = suite_mutex.lock_path(sa.UNMEASURED_RESOURCE)
    assert suite_mutex.acquire("holder", "pytest", pid=foreign_pid, path=slot_zero)
    with _unmeasured("a", "r1") as got:
        assert not got.admitted and got.wait["short"][0]["resource"] == resource


@pytest.mark.parametrize(("cpus", "ram_gib", "expected"), [(18, 64, 3), (8, 16, 1)])
def test_unmeasured_slot_count_follows_the_box(
    monkeypatch: pytest.MonkeyPatch, cpus: int, ram_gib: int, expected: int
) -> None:
    import psutil

    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("VM", (), {"total": ram_gib * 2**30})())
    assert sa.unmeasured_slot_count() == expected


def test_unmeasured_slot_count_fails_closed_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    def boom(*a, **k):
        raise OSError("unreadable")

    monkeypatch.setattr(os, "cpu_count", lambda: 96)
    monkeypatch.setattr(psutil, "virtual_memory", boom)
    assert sa.unmeasured_slot_count() == 1


def _unmeasured_ticket(worktree: str, pid: int) -> None:
    assert suite_mutex.take_ticket(
        "older", pid=pid, path=sa.admission_queue_path(sa.UNMEASURED_RESOURCE),
        extra={"kind": "unmeasured", "worktree": worktree},
    )


def test_an_older_waiter_is_passed_over_only_when_another_run_holds_its_checkout(
    two_slots: int, foreign_pid: int
) -> None:
    _stamp()
    _measure()
    _unmeasured_ticket("busy-wt", os.getpid())
    with _held("newer", ["wt"]) as startable:
        assert not startable.admitted and startable.wait["short"][0]["resource"] == "queue"
    path = suite_mutex.lock_path("busy-wt")
    assert suite_mutex.acquire("waiter", "pytest", pid=os.getpid(), path=path)
    with _held("newer", ["wt"]) as own_lock:
        assert not own_lock.admitted
    suite_mutex.release("waiter", path=path)
    assert suite_mutex.acquire("holder", "pytest", pid=foreign_pid, path=path)
    with _held("newer", ["wt"]) as held_elsewhere:
        assert held_elsewhere.admitted


def test_a_measured_run_passes_older_waiters_when_no_unmeasured_slot_is_free(
    monkeypatch: pytest.MonkeyPatch, foreign_pid: int
) -> None:
    _stamp()
    _measure()
    _slots(monkeypatch, 1)
    _unmeasured_ticket("idle-wt", os.getpid())
    slot = suite_mutex.lock_path(sa.UNMEASURED_RESOURCE)
    assert suite_mutex.acquire("holder", "pytest", pid=foreign_pid, path=slot)
    with _held("newer", ["wt"]) as measured:
        assert measured.admitted
    with _unmeasured("late", "r9", timeout=0.3) as unmeasured:
        assert not unmeasured.admitted and unmeasured.wait["short"][0]["resource"] == "queue"


def test_declared_peak_admits_an_unmeasured_key_as_measured_and_books_it() -> None:
    assert capacity_record.stamp(
        {
            "cores_logical": 16, "cores_physical": 8, "load_pct": 10.0,
            "ram_total_mb": 65536.0, "ram_avail_mb": FREE_RAM_MB,
            "gpus": [{"index": 0, "vram_total_mib": 24576.0, "vram_used_mib": 1024.0}],
        }
    )
    declared = {"ram_mb": 22528.0, "vram_mib": 3072.0}
    with _held("a", ["r1"], job_type="suite:new:c", declared=declared) as got:
        assert got.admitted
        booked = capacity_admit.read_booked()
        assert [r["run"] for r in booked] == ["a:r1"]
        assert booked[0]["ram_mb"] == 22528.0 and booked[0]["vram_mib"] == 3072.0
        assert sa.UNMEASURED_RESOURCE not in str(booked)
        assert sa.holder_for([sa.UNMEASURED_RESOURCE]) is None


def test_no_declared_peak_stays_unmeasured_and_books_one_share() -> None:
    _stamp()
    with _held("a", ["r1"], job_type="suite:new:c", declared=None) as got:
        assert got.admitted
        assert capacity_admit.read_booked()[0]["ram_mb"] == SHARE_MB
        assert sa.holder_for([sa.UNMEASURED_RESOURCE]) is not None


def test_measured_peak_beats_the_declared_one() -> None:
    _stamp()
    _measure(ram_mb=100.0)
    with _held("a", ["r1"], declared={"ram_mb": 22528.0}) as got:
        assert got.admitted
        assert capacity_admit.read_booked()[0]["ram_mb"] == 100.0


def test_declared_peak_above_headroom_is_still_refused_and_the_resource_lock_still_excludes() -> None:
    _stamp(ram_avail_mb=1000.0)
    with _held("a", ["r1"], job_type="suite:new:c", declared={"ram_mb": 22528.0}) as short:
        assert not short.admitted
    _stamp()
    with _held("a", ["r1"], job_type="suite:new:c", declared={"ram_mb": 100.0}) as first:
        assert first.admitted
        with _held("b", ["r1"], job_type="suite:new:c", declared={"ram_mb": 100.0}) as second:
            assert not second.admitted and second.holders


def test_stale_sample_falls_back_to_unmeasured_admission() -> None:
    _measure(ram_mb=30000.0)
    with _held("a", ["res"]) as got:
        assert got.admitted
        row = capacity_admit.read_booked()[0]
        assert row["run"] == "a:res" and row["ram_mb"] == 30000.0


def test_peak_is_recorded_through_job_peaks_on_release() -> None:
    _stamp()
    assert job_peaks.peak("suite:fresh:c") is None
    with _held("a", ["res"], job_type="suite:fresh:c") as got:
        assert got.admitted
        time.sleep(0.2)
    peak = job_peaks.peak("suite:fresh:c")
    assert peak is not None and peak["ram_mb"] > 0


def test_enter_exit_costs_under_200ms_process_time_and_spawns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _measure()
    with _held("warm", ["warm-res"]):
        pass
    spawned: list = []
    real_popen = subprocess.Popen

    def counting(*a, **k):
        spawned.append(a)
        return real_popen(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", counting)
    start = time.process_time()
    with _held("a", ["res"]) as got:
        assert got.admitted
    assert time.process_time() - start < 0.2
    assert spawned == []


def test_job_type_is_one_key_from_the_worktree_root_even_from_a_subdirectory(tmp_path: Path) -> None:
    root = tmp_path / "My Repo"
    (root / ".git").mkdir(parents=True)
    sub = root / "pkg" / "inner"
    sub.mkdir(parents=True)
    from_root = sa.job_type(sa.resource_key(root), "validate-fast")
    from_sub = sa.job_type(sa.resource_key(sub), "validate-fast")
    assert from_root == from_sub == "suite:my-repo:validate-fast"
    assert sa.job_type(sa.resource_key(sub), "other") != from_sub


def test_refusal_text_names_the_holder_else_the_short_axis() -> None:
    holder = {"owner": "other-owner", "pid": 7, "resource": "r1", "cmd": "pytest"}
    held_text = sa.refusal_text(sa.Admission(False, None, [holder]), 5)
    assert "suite mutex held by other-owner" in held_text and "pid 7" in held_text
    short = {"short": [{"resource": "ram", "need": 10, "free": 1}]}
    short_text = sa.refusal_text(sa.Admission(False, short, []), 5)
    assert "box headroom short on ram;" in short_text and "need 10, free 1" in short_text
    assert "exit 75" in short_text


def _stamp_load(load_pct: float, ram_avail_mb: float = FREE_RAM_MB) -> None:
    assert capacity_record.stamp(
        {
            "cores_logical": 16,
            "cores_physical": 8,
            "load_pct": load_pct,
            "ram_total_mb": 65536.0,
            "ram_avail_mb": ram_avail_mb,
            "gpus": [],
        }
    )


def test_cores_above_85_percent_with_memory_fitting_admits_and_books() -> None:
    _stamp_load(95.0)
    assert job_peaks.record(JOB, {"ram_mb": 100.0, "cores": 4.0})
    with _held("a", ["cpu-res"]) as got:
        assert got.admitted
        assert sa.holder_for(["cpu-res"]) is not None
        assert [r["run"] for r in capacity_admit.read_booked()] == ["a:cpu-res"]


def test_a_recorded_cores_peak_is_not_an_admission_axis() -> None:
    _stamp_load(10.0)
    assert job_peaks.record(JOB, {"ram_mb": 100.0, "cores": 64.0})
    with _held("a", ["cpu-res3"]) as got:
        assert got.admitted


def test_real_ram_shortfall_still_refuses_even_when_cores_are_also_short() -> None:
    _stamp_load(95.0, ram_avail_mb=500.0)
    assert job_peaks.record(JOB, {"ram_mb": 9000.0, "cores": 4.0})
    with _held("a", ["cpu-res2"]) as got:
        assert not got.admitted
        assert "ram" in [r["resource"] for r in got.wait["short"]]
        assert sa.holder_for(["cpu-res2"]) is None


@pytest.fixture
def foreign_pid() -> int:
    """A live pid that is neither this process nor an ancestor, to stand in for another run's subject."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait()


@pytest.fixture
def two_slots(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(sa, "scoped_slot_count", lambda: 2)
    monkeypatch.setattr(sa, "_physical_cores", lambda: 8)
    return 2


_LIVE_FREE_RAM_MB = sa._live_free_ram_mb


def _fake_box(monkeypatch: pytest.MonkeyPatch, *, cores, avail_mb: float | None) -> None:
    import psutil

    monkeypatch.setattr(psutil, "cpu_count", lambda logical=True: cores)
    monkeypatch.setattr(sa, "_live_free_ram_mb", _LIVE_FREE_RAM_MB)
    monkeypatch.setattr(host_sampler, "avail_mb", lambda: (avail_mb, 64000))


@pytest.mark.parametrize(
    ("cores", "avail_mb", "expected"),
    [(8, 40000, 4), (8, 450, 3), (8, 100, 1), (1, 40000, 1), (None, 40000, max(1, (os.cpu_count() or 1) // 2))],
)
def test_scoped_slot_count_is_half_the_physical_cores_capped_by_150mb_each(
    monkeypatch: pytest.MonkeyPatch, cores, avail_mb: float, expected: int
) -> None:
    _fake_box(monkeypatch, cores=cores, avail_mb=avail_mb)
    assert sa.scoped_slot_count() == expected


def test_scoped_slot_count_fails_closed_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_box(monkeypatch, cores=8, avail_mb=None)
    assert sa.scoped_slot_count() == 1


def test_n_scoped_runs_in_one_worktree_admit_together_and_the_next_is_refused(two_slots: int) -> None:
    _stamp()
    _measure()
    with _held("a", ["wt"], scoped=True) as one, _held("b", ["wt"], scoped=True) as two:
        assert one.admitted and two.admitted
        assert {one.slot, two.slot} == {0, 1} and one.slots == two.slots == two_slots
        with _held("c", ["wt"], scoped=True) as third:
            assert not third.admitted
            assert third.holders and third.holders[0]["resource"].startswith("wt#scoped")
        assert {r["run"] for r in capacity_admit.read_booked()} == {"a:wt#scoped%d" % one.slot, "b:wt#scoped%d" % two.slot}
    with _held("c", ["wt"], scoped=True) as after:
        assert after.admitted


def test_same_session_siblings_take_different_slots(two_slots: int, foreign_pid: int) -> None:
    _stamp()
    _measure()
    with _held("same", ["wt"], scoped=True, pid=foreign_pid) as first:
        assert first.admitted and first.slot == 0
        with _held("same", ["wt"], scoped=True) as sibling:
            assert sibling.admitted and sibling.slot == 1


def test_a_scoped_holder_excludes_a_broad_run_and_a_broad_holder_excludes_a_scoped_run(
    two_slots: int, foreign_pid: int
) -> None:
    _stamp()
    _measure()
    with _held("scoped", ["wt"], scoped=True, pid=foreign_pid) as holder:
        assert holder.admitted
        assert sa.holder_for(["wt"])["resource"] == "wt#scoped0"
        with _held("broad", ["wt"]) as broad:
            assert not broad.admitted and broad.holders[0]["owner"] == "scoped"
        assert sa.holder_for(["wt"], scoped=True) is None
    with _held("broad", ["wt"], pid=foreign_pid) as holder:
        assert holder.admitted
        assert sa.holder_for(["wt"], scoped=True)["resource"] == "wt"
        with _held("scoped", ["wt"], scoped=True) as scoped:
            assert not scoped.admitted and scoped.holders[0]["owner"] == "broad"
        assert not [p for p in range(2) if suite_mutex.holder(path=suite_mutex.lock_path("wt#scoped%d" % p))]
    with _held("broad", ["wt"]) as free:
        assert free.admitted and free.slot is None


def test_a_scoped_run_in_another_worktree_is_not_excluded(two_slots: int, foreign_pid: int) -> None:
    _stamp()
    _measure()
    with _held("a", ["wt-a"], pid=foreign_pid) as broad:
        assert broad.admitted
        with _held("b", ["wt-b"], scoped=True) as scoped:
            assert scoped.admitted


def test_scoped_runs_never_serialize_on_the_unmeasured_lock_even_with_a_stale_sample(two_slots: int) -> None:
    _measure()
    with _held("a", ["wt"], scoped=True, job_type="suite:new:c") as one:
        assert one.admitted
        with _held("b", ["wt"], scoped=True, job_type="suite:new:c") as two:
            assert two.admitted
        assert sa.holder_for([sa.UNMEASURED_RESOURCE]) is None
        booked = capacity_admit.read_booked()
        assert booked and {r["ram_mb"] for r in booked} == {sa.SCOPED_RUN_RAM_MB}


def test_scoped_run_with_no_peak_books_the_150mb_budget(two_slots: int) -> None:
    _stamp()
    with _held("a", ["wt"], scoped=True, job_type="suite:new:c") as got:
        assert got.admitted
        assert capacity_admit.read_booked()[0]["ram_mb"] == 150


def _queue(worktree: str) -> list:
    return suite_mutex._live_tickets(suite_mutex._queue_dir(sa.admission_queue_path(worktree)))


def _older_ticket(worktree: str, kind: str, *, owner: str = "older", pid=None, path=None) -> str:
    name = suite_mutex.take_ticket(
        owner, pid=os.getpid() if pid is None else pid, path=path or sa.admission_queue_path(worktree),
        extra={"kind": kind},
    )
    assert name
    return name


def _wait_for_tickets(worktree: str, count: int) -> None:
    for _ in range(500):
        if len(_queue(worktree)) >= count:
            return
        time.sleep(0.01)
    raise AssertionError("queue never reached %d tickets" % count)


def test_an_older_broad_waiter_is_admitted_before_newer_scoped_arrivals_once_the_holder_exits(
    two_slots: int, foreign_pid: int
) -> None:
    import threading

    _stamp()
    _measure()
    admitted_evt, release_evt, result = threading.Event(), threading.Event(), {}

    def waiter() -> None:
        with _held("w", ["wt"], timeout=30) as got:
            result["admitted"] = got.admitted
            admitted_evt.set()
            release_evt.wait(30)

    thread = threading.Thread(target=waiter)
    with _held("h", ["wt"], scoped=True, pid=foreign_pid) as holder:
        assert holder.admitted
        thread.start()
        _wait_for_tickets("wt", 1)
        for index in range(4):
            with _held("s%d" % index, ["wt"], scoped=True) as later:
                assert not later.admitted
                assert later.wait["short"][0]["resource"] == "queue"
                assert later.wait["short"][0]["kind"] == "broad"
    assert admitted_evt.wait(30) and result["admitted"] is True
    release_evt.set()
    thread.join(30)
    records = suite_mutex.admitted_since(sa.admission_queue_path("wt"), 0)
    assert [r["owner"] for r in records] == ["h", "w"]
    assert _queue("wt") == []


def test_an_older_unmeasured_waiter_holds_back_every_newer_admission_box_wide(two_slots: int) -> None:
    _stamp()
    _measure()
    _older_ticket("other-wt", "unmeasured", path=sa.admission_queue_path(sa.UNMEASURED_RESOURCE))
    for scoped in (True, False):
        with _held("newer", ["wt"], scoped=scoped) as got:
            assert not got.admitted
            assert got.wait["short"][0]["kind"] == "unmeasured"
    assert "queued behind an older unmeasured waiter older" in sa.refusal_text(got, 0)


@pytest.mark.parametrize("scoped", [True, False])
def test_a_ticketed_run_never_waits_on_a_younger_unmeasured_run_queued_behind_it(two_slots: int, scoped: bool) -> None:
    _stamp()
    _measure()
    queues = sa._Queues("first", os.getpid(), "wt", "scoped" if scoped else "broad", scoped, True)
    try:
        _older_ticket("wt", "unmeasured", owner="younger")
        _older_ticket("wt", "unmeasured", owner="younger", path=sa.admission_queue_path(sa.UNMEASURED_RESOURCE))
        assert queues.blocker("wt") is None
        younger = sa._Queues("last", os.getpid(), "wt", "unmeasured", False, True)
        try:
            assert younger.blocker("wt")["short"][0]["owner"] == "first"
        finally:
            younger.drop()
    finally:
        queues.drop()


def test_two_unmeasured_runs_stand_in_the_same_order_in_both_queues(two_slots: int) -> None:
    _stamp()
    handed = suite_mutex.take_ticket(
        "first", adoptable=True, pid=os.getpid(), path=sa.admission_queue_path("wt"), extra={"kind": "broad"}
    )
    second = sa._Queues("second", os.getpid(), "wt", "unmeasured", False, True)
    first = sa._Queues("first", os.getpid(), "wt", "unmeasured", False, True)
    try:
        assert first.wt_ticket == handed
        assert first.blocker("wt") is None
        assert second.blocker("wt")["short"][0]["owner"] == "first"
        assert [m["owner"] for _, m in _queue(sa.UNMEASURED_RESOURCE)] == ["first", "second"]
    finally:
        first.drop()
        second.drop()
    assert _queue("wt") == _queue(sa.UNMEASURED_RESOURCE) == []


def test_two_runs_of_one_clock_tick_keep_their_order_when_a_ticket_is_adopted(
    two_slots: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamp()
    mine, tick = os.getpid(), time.time_ns()
    path = sa.admission_queue_path("wt")
    with monkeypatch.context() as patch:
        patch.setattr(suite_mutex.time, "time_ns", lambda: tick)
        # The wrapper that took the ticket has a lower pid than the other run, the adopting run a higher one.
        handed = suite_mutex.take_ticket("first", adoptable=True, pid=1, path=path, extra={"kind": "broad"})
        second = sa._Queues("second", mine, "wt", "unmeasured", False, True)
        first = sa._Queues("first", mine + 1, "wt", "unmeasured", False, True)
    try:
        assert first.wt_ticket == first.um_ticket == handed
        assert second.wt_ticket == second.um_ticket
        assert first.um_ticket < second.um_ticket
    finally:
        first.drop()
        second.drop()


def test_a_signed_waiter_overtakes_older_unmeasured_waiters_in_both_queues(two_slots: int) -> None:
    _stamp()
    _older_ticket("wt", "unmeasured")
    _older_ticket("other-wt", "unmeasured", path=sa.admission_queue_path(sa.UNMEASURED_RESOURCE))
    with _held("unsigned", ["wt"], job_type="suite:new:c") as unsigned:
        assert not unsigned.admitted and unsigned.wait["short"][0]["kind"] == "unmeasured"
    with _held("signed", ["wt"], job_type="suite:new:c", declared={"ram_mb": 16384.0}) as signed:
        assert signed.admitted


def test_a_signed_waiter_still_queues_behind_older_measured_scoped_and_signed_waiters(two_slots: int) -> None:
    _stamp()
    for kind in ("broad", "scoped", "signed"):
        name = _older_ticket("wt", kind)
        with _held("signed", ["wt"], job_type="suite:new:c", declared={"ram_mb": 100.0}) as got:
            assert not got.admitted
            row = got.wait["short"][0]
            assert row["kind"] == kind and row["signed"] is True
            assert "signed G-EM slot overtakes only unmeasured-peak waiters" in sa.refusal_text(got, 0)
        suite_mutex.drop_ticket(name, path=sa.admission_queue_path("wt"))


def test_an_unsigned_stream_queues_behind_an_older_signed_waiter_ticket(two_slots: int) -> None:
    _stamp()
    _older_ticket("wt", "signed")
    for index in range(3):
        with _held("u%d" % index, ["wt"], job_type="suite:new:c") as got:
            assert not got.admitted and got.wait["short"][0]["kind"] == "signed"


def test_a_dead_older_ticket_does_not_hold_the_queue(two_slots: int) -> None:
    _stamp()
    _measure()
    dead = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    dead.wait()
    _older_ticket("wt", "broad", pid=dead.pid)
    with _held("newer", ["wt"], scoped=True) as got:
        assert got.admitted


def test_scoped_backfills_an_older_scoped_waiter_only_with_surplus_free_slots(
    two_slots: int, foreign_pid: int
) -> None:
    _stamp()
    _measure()
    _older_ticket("wt", "scoped")
    with _held("newer", ["wt"], scoped=True) as free_slots:
        assert free_slots.admitted
    with _held("h", ["wt"], scoped=True, pid=foreign_pid) as busy:
        assert busy.admitted
        with _held("newer", ["wt"], scoped=True) as one_free_one_older:
            assert not one_free_one_older.admitted
            assert one_free_one_older.wait["short"][0]["kind"] == "scoped"


def test_backfill_stops_at_the_aging_bound(two_slots: int, monkeypatch: pytest.MonkeyPatch) -> None:
    _stamp()
    _measure()
    _older_ticket("wt", "scoped")
    monkeypatch.setattr(sa, "BACKFILL_AGING_SECS", 0.0)
    with _held("newer", ["wt"], scoped=True) as aged:
        assert not aged.admitted


@pytest.mark.parametrize("kind", ["broad", "unmeasured"])
def test_scoped_never_backfills_ahead_of_an_older_broad_or_unmeasured_waiter(two_slots: int, kind: str) -> None:
    _stamp()
    _measure()
    _older_ticket("wt", kind)
    with _held("newer", ["wt"], scoped=True) as got:
        assert not got.admitted and got.wait["short"][0]["kind"] == kind


def test_broad_never_backfills_ahead_of_an_older_scoped_waiter(two_slots: int) -> None:
    _stamp()
    _measure()
    _older_ticket("wt", "scoped")
    with _held("newer", ["wt"]) as got:
        assert not got.admitted


def test_timed_out_admission_reports_position_and_who_was_admitted_ahead(two_slots: int, foreign_pid: int) -> None:
    import threading

    _stamp()
    _measure()

    def overtaker() -> None:
        time.sleep(0.3)
        suite_mutex.record_admission(sa.admission_queue_path("wt"), owner="racer", pid=4242, kind="scoped")

    thread = threading.Thread(target=overtaker)
    with _held("h", ["wt"], scoped=True, pid=foreign_pid):
        thread.start()
        with _held("w", ["wt"], timeout=1.5) as got:
            assert not got.admitted
    thread.join(10)
    assert got.queue_position == 1 and got.queue_size >= 1
    assert [(r["owner"], r["pid"], r["kind"]) for r in got.admitted_ahead] == [("racer", 4242, "scoped")]
    text = sa.refusal_text(got, 1.5)
    assert "queue position 1 of" in text and "admitted ahead since queued: racer pid 4242 scoped" in text
    assert "exit 75" in text
    assert _queue("wt") == []


def test_an_unticketed_nonblocking_refusal_carries_no_queue_position(two_slots: int, foreign_pid: int) -> None:
    _stamp()
    _measure()
    with _held("h", ["wt"], pid=foreign_pid):
        with _held("n", ["wt"]) as got:
            assert not got.admitted and got.queue_position is None
    assert "queue position" not in sa.refusal_text(got, 0)
    assert _queue("wt") == []


def test_an_adoptable_ticket_of_the_same_owner_is_adopted_and_keeps_its_place(two_slots: int, foreign_pid: int) -> None:
    _stamp()
    _measure()
    handed = suite_mutex.take_ticket(
        "me", adoptable=True, pid=foreign_pid, path=sa.admission_queue_path("wt"), extra={"kind": "broad"}
    )
    other = _older_ticket("wt", "broad", owner="other")
    assert handed < other
    with _held("me", ["wt"], timeout=5) as got:
        assert got.admitted
    assert [name for name, _ in _queue("wt")] == [other]


def test_an_unreadable_queue_dir_degrades_to_unordered_admission(two_slots: int) -> None:
    _stamp()
    _measure()
    qdir = suite_mutex._queue_dir(sa.admission_queue_path("wt"))
    qdir.parent.mkdir(parents=True, exist_ok=True)
    qdir.write_text("not a directory", encoding="utf-8")
    with _held("a", ["wt"], timeout=2) as got:
        assert got.admitted
