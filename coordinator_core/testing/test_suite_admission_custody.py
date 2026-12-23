"""coordinator_core.testing.test_suite_admission_custody -- pinned-booking custody regression.

Purpose: a ``suite_admission.held`` booking is pid-pinned, so its grant row outlives ``GRANT_TTL_S``
while the subject pid lives and lapses once the pid dies, on the wrapper shape (a child pid) and the
direct-runner shape (``os.getpid()``); a second admit on the box charges the pinned peak; a live
legacy machine-wide holder blocks admission and books nothing.

Negative-spec:
    - Never touches the real settings home: every test repoints ``COORDINATOR_SETTINGS_HOME`` at a
      ``tmp_path``.
    - Does not assert on sleep durations; expiry is simulated by ageing the ledger row.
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
from coordinator_core.testing import suite_mutex
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

JOB = "suite:repo:custody"
PEAK_MB = 600.0


@pytest.fixture(autouse=True)
def sandboxed_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(sa, "_SAMPLE_INTERVAL_S", 0.05)
    return home


def _stamp(ram_avail_mb: float = 40000.0) -> None:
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


def _sample(ram_avail_mb: float) -> dict:
    return {
        "box_id": "box-a",
        "stale": False,
        "ram_avail_mb": ram_avail_mb,
        "cores_logical": 16,
        "load_pct": 10.0,
        "gpus": [],
    }


@pytest.fixture
def subject():
    """A live idle child process standing in for the wrapper path's suspended child."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **no_console_creationflags(),
    )
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def _age_grants(seconds: float) -> None:
    path = capacity_admit.grants_path()
    rows = capacity_admit._rows(path)
    for row in rows:
        row["granted_at"] = row["granted_at"] - seconds
    capacity_admit._write_rows(path, rows)


def _booked(run_prefix: str) -> list[dict]:
    return [r for r in capacity_admit.read_booked() if str(r.get("run", "")).startswith(run_prefix)]


@pytest.mark.parametrize("shape", ["wrapper-child-pid", "direct-own-pid"])
def test_booking_outlives_grant_ttl_while_pid_lives_and_lapses_when_it_dies(shape, request) -> None:
    _stamp()
    assert job_peaks.record(JOB, {"ram_mb": PEAK_MB})
    child = request.getfixturevalue("subject") if shape == "wrapper-child-pid" else None
    pid = child.pid if child is not None else os.getpid()

    with sa.held("owner-a", "pytest", resources=["res-custody"], job_type=JOB, pid=pid) as got:
        assert got.admitted
    rows = _booked("owner-a:")
    assert len(rows) == 1 and rows[0]["pid"] == pid and rows[0]["owner_sid"] == "owner-a"

    _age_grants(capacity_admit.GRANT_TTL_S + 60)
    sample = _sample(40000.0)
    assert [r["run"] for r in capacity_admit.read_held(sample)] == [rows[0]["run"]], "age never ends a grant"
    assert len(_booked("owner-a:")) == 1 and capacity_admit._booked_alive(rows[0])

    # Another admit rewrites the ledger; the pinned row must survive it while the pid lives.
    other = capacity_admit.admit("other:run", "suite:repo:other", sample, {"ram_mb": 1.0})
    assert other["grant"] is True and other["recorded"] is True
    assert len(_booked("owner-a:")) == 1

    if child is None:
        return
    child.kill()
    child.wait(timeout=10)
    assert not capacity_admit._booked_alive(rows[0])
    again = capacity_admit.admit("other:run2", "suite:repo:other", sample, {"ram_mb": 1.0})
    assert again["recorded"] is True
    assert _booked("owner-a:") == [], "the booking lapses once its pid is gone"


def test_second_admit_adds_the_pinned_peak_to_the_sum(subject) -> None:
    sample = _sample(1000.0)
    first = capacity_admit.admit(
        "run-1", JOB, sample, {"ram_mb": PEAK_MB}, pid=subject.pid, owner_sid="owner-1"
    )
    assert first["grant"] is True and first["recorded"] is True

    second = capacity_admit.admit(
        "run-2", JOB, sample, {"ram_mb": PEAK_MB}, pid=os.getpid(), owner_sid="owner-2"
    )
    assert second["grant"] is False, "1000 MB free cannot carry two pinned 600 MB peaks"
    ram_short = [s for s in second["short"] if s["resource"] == "ram"]
    assert ram_short and ram_short[0]["need"] == PEAK_MB
    assert second["headroom"]["ram_mb"] < 1000.0 - PEAK_MB + 200.0
    assert second["headroom"]["ram_mb"] < PEAK_MB

    roomy = _sample(1500.0)
    third = capacity_admit.admit(
        "run-3", JOB, roomy, {"ram_mb": PEAK_MB}, pid=os.getpid(), owner_sid="owner-3"
    )
    assert third["grant"] is True
    assert {r["run"] for r in capacity_admit.read_booked()} >= {"run-1", "run-3"}


def test_legacy_global_holder_blocks_admission_and_books_nothing() -> None:
    _stamp()
    assert job_peaks.record(JOB, {"ram_mb": PEAK_MB})
    legacy = suite_mutex.lock_path()
    legacy.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (legacy / "meta.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "owner": "old-install",
                "started_at": stamp,
                "cmd": "legacy",
                "heartbeat_at": stamp,
            }
        ),
        encoding="utf-8",
    )
    with sa.held("new-owner", "pytest", resources=["res-custody"], job_type=JOB, pid=os.getpid()) as got:
        assert not got.admitted
        assert got.holders and got.holders[0]["legacy"] is True
        assert got.holders[0]["owner"] == "old-install"
    assert _booked("new-owner:") == []
