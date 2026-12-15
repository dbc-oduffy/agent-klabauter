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
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import capacity_admit, capacity_record, job_peaks
from coordinator_core.testing import suite_admission as sa
from coordinator_core.testing import suite_mutex

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

JOB = "suite:repo:collection"
FREE_RAM_MB = 40000.0


@pytest.fixture(autouse=True)
def sandboxed_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(sa, "_SAMPLE_INTERVAL_S", 0.05)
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
    stale_now = rows[0]["granted_at"] + capacity_admit.GRANT_TTL_S + 60
    assert rows[0]["pid"] == os.getpid()
    assert capacity_admit.live_held(rows, {}, stale_now) == []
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


def test_unmeasured_run_admits_alone_and_serializes_against_other_unmeasured_runs() -> None:
    _stamp()
    with _held("a", ["r1"], job_type="suite:new:c") as first:
        assert first.admitted
        assert [r["run"] for r in capacity_admit.read_booked()] == ["a:r1"]
        with _held("b", ["r2"], job_type="suite:new2:c") as second:
            assert not second.admitted


def test_unmeasured_run_is_refused_while_a_measured_suite_booking_is_live() -> None:
    _stamp()
    _measure()
    with _held("a", ["r1"]) as measured:
        assert measured.admitted
        with _held("b", ["r2"], job_type="suite:new:c") as unmeasured:
            assert not unmeasured.admitted
            assert unmeasured.wait["short"][0]["reason"] == "suite_booking_live"


def test_stale_sample_falls_back_to_unmeasured_admission() -> None:
    _measure()
    with _held("a", ["res"]) as got:
        assert got.admitted
        assert capacity_admit.read_booked()[0]["run"] == "a:res"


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


def test_cores_peak_above_total_cores_is_still_refused() -> None:
    _stamp_load(10.0)
    assert job_peaks.record(JOB, {"ram_mb": 100.0, "cores": 64.0})
    with _held("a", ["cpu-res3"]) as got:
        assert not got.admitted
        assert sa.holder_for(["cpu-res3"]) is None


def test_real_ram_shortfall_still_refuses_even_when_cores_are_also_short() -> None:
    _stamp_load(95.0, ram_avail_mb=500.0)
    assert job_peaks.record(JOB, {"ram_mb": 9000.0, "cores": 4.0})
    with _held("a", ["cpu-res2"]) as got:
        assert not got.admitted
        assert "ram" in [r["resource"] for r in got.wait["short"]]
        assert sa.holder_for(["cpu-res2"]) is None
