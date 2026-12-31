"""The pre-pytest stages of test_leg_run (foreign-untracked scan, closure, clean export) are bounded by the leg budget."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


@pytest.fixture(autouse=True)
def _clean_state():
    tlr._PRE_PYTEST_DEADLINE.clear()
    tlr._BOUNDED_PHASES.clear()
    yield
    tlr._PRE_PYTEST_DEADLINE.clear()
    tlr._BOUNDED_PHASES.clear()


def test_no_deadline_runs_the_stage_unbounded():
    assert tlr._bounded_stage("x", lambda a, b=0: a + b, 1, b=2) == 3
    assert tlr._bounded_stage("x", lambda: 1) == 1
    assert not tlr._BOUNDED_PHASES


@pytest.mark.deliberate_wall_clock(reason="the stage stands still; its share of the deadline must end it")
def test_stalled_stage_is_a_typed_export_error_within_the_share():
    release = threading.Event()
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 0.3]
    began = time.monotonic()
    try:
        with pytest.raises(cov.ExportError, match="pre-pytest export stage timed out"):
            tlr._bounded_stage("export", release.wait, 30)
    finally:
        release.set()
    assert time.monotonic() - began < 5
    assert tlr._BOUNDED_PHASES == ["export"]


def test_expired_deadline_refuses_before_starting_the_stage():
    called = []
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() - 1]
    with pytest.raises(cov.ExportError, match="before it started"):
        tlr._bounded_stage("closure", lambda: called.append(1))
    assert not called


def test_a_stage_inside_its_share_returns_and_reraises_its_own_error():
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 30]
    assert tlr._bounded_stage("closure", lambda: ["a.py"]) == ["a.py"]

    def boom():
        raise ValueError("own")

    with pytest.raises(ValueError, match="own"):
        tlr._bounded_stage("closure", boom)
    assert not tlr._BOUNDED_PHASES


def test_stalled_foreign_scan_in_prepare_live_names_the_phase(monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    release = threading.Event()
    monkeypatch.setattr(tlr, "_dirty_closure", lambda *a, **k: ["b.py"])
    monkeypatch.setattr(co_tenant_owner, "foreign_untracked", lambda *a, **k: release.wait(30))
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 0.3]
    try:
        tlr._prepare_live(tmp_path, tmp_path / "m", "a" * 40, [], None, run_id="run-1")
    finally:
        release.set()
    assert tlr._BOUNDED_PHASES == ["foreign_untracked"]


def test_stalled_closure_in_prepare_live_names_the_phase(monkeypatch, tmp_path):
    release = threading.Event()
    monkeypatch.setattr(tlr, "_dirty_closure", lambda *a, **k: release.wait(30))
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 0.3]
    try:
        with pytest.raises(cov.ExportError, match="pre-pytest closure stage timed out"):
            tlr._prepare_live(tmp_path, tmp_path / "m", "a" * 40, [], None)
    finally:
        release.set()


def test_stalled_foreign_scan_excludes_nothing(monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    release = threading.Event()
    monkeypatch.setattr(co_tenant_owner, "foreign_untracked", lambda *a, **k: release.wait(30))
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 0.3]
    try:
        assert tlr._foreign_untracked_found(tmp_path, "run-1", ["a.py"]) == {}
    finally:
        release.set()
    assert tlr._BOUNDED_PHASES == ["foreign_untracked"]


def test_unbounded_scan_still_finds_a_foreign_path(monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    found = {"a.py": {"owner": "r2"}}
    monkeypatch.setattr(co_tenant_owner, "foreign_untracked", lambda *a, **k: found)
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 30]
    assert tlr._foreign_untracked_found(tmp_path, "run-1", ["a.py"]) == found


def test_pytest_start_lifts_the_pre_pytest_deadline(monkeypatch):
    tlr._PRE_PYTEST_DEADLINE[:] = [time.monotonic() + 30]
    with pytest.raises(subprocess.TimeoutExpired):
        tlr._pytest(["t.py"], str(Path(".")), 0)
    assert not tlr._PRE_PYTEST_DEADLINE


def test_an_export_cut_at_the_pre_pytest_deadline_is_not_re_exported(monkeypatch):
    failed = {"tests_run": 0, "over_budget": False, "failing": [], tlr.EXPORT_FAILED_KEY: "clone unavailable: timed out"}
    monkeypatch.setattr(tlr, "_BOUNDED_PHASES", ["export"])
    assert not tlr._export_retryable(failed)
    monkeypatch.setattr(tlr, "_BOUNDED_PHASES", ["closure"])
    assert tlr._export_retryable(failed)
