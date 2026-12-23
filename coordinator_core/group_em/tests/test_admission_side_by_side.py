"""Jobs that fit measured RAM and VRAM are admitted side by side, and a grant counts until its job ends.

Drives the registered ``groupem.capacity_admit`` and ``groupem.job_progress`` handlers over a tmp settings
home with a stamped sample and an injected clock.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core import ipc
from coordinator_core.group_em import box_registry, capacity_admit, capacity_record, session_registry
from coordinator_core.ops import group_em_fleet_capacity as _op  # noqa: F401 -- registers the handlers

NOW = 1_000_000.0
RAM_MB = 50_000


class _Box:
    def __init__(self, home: Path) -> None:
        self.home, self.now, self.box_id = home, NOW, box_registry.ensure_identity(home)

    def stamp(self, load: float = 10.0, jobs: list | None = None, ram: int = RAM_MB, used: int = 0) -> None:
        assert capacity_record.stamp({
            "os": "Windows", "cores_physical": 8, "cores_logical": 16, "load_pct": load, "ram_total_mb": 131072,
            "ram_avail_mb": ram, "jobs": jobs or [],
            "gpus": [{"index": 0, "name": "g", "vram_total_mib": 32000, "vram_used_mib": used, "util_pct": 1.0}],
        }, self.home, now=self.now)

    def later(self, seconds: float, **sample) -> None:
        self.now = NOW + seconds
        self.stamp(**sample)

    def admit(self, run: str, ram_mb: float = 20_000, **params) -> dict:
        declared = params.pop("declared", {"ram_mb": ram_mb})
        return ipc.get_op_handler("groupem.capacity_admit")(
            {"job_type": "side-by-side", "run": run, "declared": declared, **params}
        )

    def progress(self, **params) -> dict:
        return ipc.get_op_handler("groupem.job_progress")(params)


@pytest.fixture()
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Box:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    made = _Box(home)
    clock = SimpleNamespace(time=lambda: made.now)
    monkeypatch.setattr(capacity_admit, "time", clock)
    monkeypatch.setattr(capacity_record, "time", clock)
    monkeypatch.setattr(capacity_admit, "_observed_usage", lambda pid, now: {"ram_mb": 0.0})
    made.stamp()
    return made


def test_two_fitting_jobs_both_grant_on_a_fully_loaded_cpu(box: _Box) -> None:
    box.stamp(load=100.0)
    declared = {"ram_mb": 20_000, "vram_mib": 10_000, "cores": 8}
    assert box.admit("a", declared=declared)["grant"] is True
    assert box.admit("b", declared=declared)["grant"] is True


def test_no_reply_carries_a_cores_key(box: _Box) -> None:
    for reply in (box.admit("a", declared={"ram_mb": 1, "cores": 2}), box.admit("b", ram_mb=10**9), box.admit("c", declared=None)):
        assert "cores" not in json.dumps(reply)


@pytest.mark.parametrize(
    "booking, after_s",
    [({"pid": os.getpid()}, 601), ({"pid": os.getpid()}, 6 * 3600), ({}, 601), ({}, capacity_admit.UNSEEN_GRANT_S - 1)],
)
def test_a_grant_still_counts_long_after_ten_minutes(box: _Box, monkeypatch, booking: dict, after_s: int) -> None:
    from coordinator_core.ask_spool import record

    monkeypatch.setattr(record, "pid_create_time", lambda pid: NOW - 5)
    assert box.admit("a", ram_mb=30_000, **booking)["grant"] is True
    box.later(after_s)
    refused = box.admit("b", ram_mb=30_000)
    assert refused["grant"] is False
    assert refused["short"] == [{"resource": "ram", "need": 30_000.0, "free": 20_000.0}]


def test_an_unstarted_grant_counts_in_full(box: _Box) -> None:
    assert box.admit("a", ram_mb=30_000)["grant"] is True
    assert box.admit("b", ram_mb=1)["headroom"]["ram_mb"] == RAM_MB - 30_000


def test_done_frees_the_grant_at_once(box: _Box) -> None:
    box.admit("a", ram_mb=30_000)
    assert box.admit("b", ram_mb=30_000)["grant"] is False
    assert box.progress(run="a", done=True) == {"updated": True, "run": "a"}
    assert box.admit("b", ram_mb=30_000)["grant"] is True


def test_a_refusal_names_the_runs_that_hold_the_short_axis(box: _Box) -> None:
    box.admit("ram-1", ram_mb=20_000)
    box.admit("ram-2", ram_mb=15_000)
    box.admit("vram-only", declared={"vram_mib": 1000})
    refused = box.admit("big", ram_mb=20_000)
    assert [(h["run"], h["ram_mb"]) for h in refused["held_by"]] == [("ram-1", 20_000), ("ram-2", 15_000)]
    assert {h["basis"] for h in refused["held_by"]} == {"not-started"}


def test_a_running_job_is_charged_once_and_ends_when_the_sample_drops_it(box: _Box) -> None:
    job = {"run": "a", "job_type": "side-by-side", "peak_ram_mb": 28_000}
    box.admit("a", ram_mb=30_000)
    box.later(60, jobs=[job], ram=RAM_MB - 28_000)
    assert box.admit("b", ram_mb=1)["headroom"]["ram_mb"] == RAM_MB - 30_000
    box.later(7200, jobs=[job], ram=RAM_MB - 28_000)
    assert box.admit("c", ram_mb=RAM_MB)["held_by"][0]["basis"] == "running"
    box.later(7260)
    assert "a" not in {h["run"] for h in box.admit("d", ram_mb=10**9)["held_by"]}
    assert "a" not in {r["run"] for r in capacity_admit.read_held(home=box.home)}


def test_a_grant_ends_with_its_owner_session_and_lapses_when_no_session_is_registered(
    box: _Box, tmp_path: Path, monkeypatch
) -> None:
    box.admit("known", ram_mb=1000, requester_sid="s-known")
    box.admit("unknown", ram_mb=1000, requester_sid="s-unknown")
    rows = tmp_path / "claude" / "sessions"
    rows.mkdir(parents=True)
    (rows / "1.json").write_text(json.dumps({"sessionId": "s-known", "pid": 4242}), encoding="utf-8")
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    box.later(900)
    assert {r["run"] for r in capacity_admit.read_held(home=box.home)} == {"known", "unknown"}
    box.later(7200)
    assert {r["run"] for r in capacity_admit.read_held(home=box.home)} == {"known"}
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    assert {r["run"] for r in capacity_admit.read_held(home=box.home)} == set()


def test_admit_and_progress_start_no_process(box: _Box, monkeypatch) -> None:
    def refuse(*_a, **_k):
        raise AssertionError("admission must not start a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert box.admit("a", pid=os.getpid(), requester_sid="s")["grant"] is True
    assert box.admit("b", ram_mb=10**9)["grant"] is False
    assert box.progress(run="a", progress=1)["updated"] is True
